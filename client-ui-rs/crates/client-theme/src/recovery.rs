use crate::sha256::sha256_hex;
use client_ui_model::matches_req_str;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};

/// Authoritative ADR-044 Safe Mode & Watchdog limits.
pub const MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE: u32 = 3;
pub const MAX_LKG_RING_SIZE: usize = 4;
pub const DEFAULT_WATCHDOG_MAX_NODES: usize = 512;
pub const DEFAULT_WATCHDOG_MAX_EXPR_OPS: usize = 2048;
pub const DEFAULT_WATCHDOG_MAX_RENDER_MS: f64 = 16.0;
pub const DEFAULT_WATCHDOG_MAX_EVENTS_PER_SEC: u32 = 10;
pub const DEFAULT_WATCHDOG_MAX_CRASHES: u32 = 3;
pub const DEFAULT_GLOBAL_MAX_NODES: usize = 2048;
pub const DEFAULT_GLOBAL_MAX_RENDER_MS: f64 = 50.0;
pub const DEFAULT_GLOBAL_MAX_UPDATES_PER_SEC: u32 = 30;
pub const REVOCATION_TOMBSTONES_FILENAME: &str = "revocation_tombstones.json";
pub const DEFAULT_TELEMETRY_MIN_INTERVAL_MS: u64 = 100;
pub const DEFAULT_TELEMETRY_FRAME_STRIDE: u64 = 1;
pub const DEFAULT_GLOBAL_CASCADE_QUARANTINE_THRESHOLD: usize = 3;

// =========================================================================
// 1. Whole-Configuration Content-Addressed LKG Snapshot
// =========================================================================

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ConfigSnapshotLkg {
    pub config_revision: u64,
    pub revocation_epoch: u64,
    pub theme_release_id: String,
    pub theme_sha256: String,
    pub active_extensions: BTreeMap<String, String>,
    pub payload_json: String,
    pub snapshot_sha256: String,
}

impl ConfigSnapshotLkg {
    pub fn compute_digest(
        config_revision: u64,
        revocation_epoch: u64,
        theme_release_id: &str,
        theme_sha256: &str,
        active_extensions: &BTreeMap<String, String>,
        payload_json: &str,
    ) -> String {
        let canonical = serde_json::to_vec(&(
            config_revision,
            revocation_epoch,
            theme_release_id,
            theme_sha256,
            active_extensions,
            payload_json,
        ))
        .unwrap_or_default();
        sha256_hex(&canonical)
    }

    pub fn new(
        config_revision: u64,
        revocation_epoch: u64,
        theme_release_id: impl Into<String>,
        theme_sha256: impl Into<String>,
        active_extensions: BTreeMap<String, String>,
        payload_json: impl Into<String>,
    ) -> Self {
        let theme_release_id = theme_release_id.into();
        let theme_sha256 = theme_sha256.into();
        let payload_json = payload_json.into();
        let snapshot_sha256 = Self::compute_digest(
            config_revision,
            revocation_epoch,
            &theme_release_id,
            &theme_sha256,
            &active_extensions,
            &payload_json,
        );
        Self {
            config_revision,
            revocation_epoch,
            theme_release_id,
            theme_sha256,
            active_extensions,
            payload_json,
            snapshot_sha256,
        }
    }

    /// Recomputes SHA-256 over the canonical snapshot content and compares to `snapshot_sha256`.
    pub fn verify_integrity(&self) -> bool {
        if self.snapshot_sha256.len() != 64 {
            return false;
        }
        let expected = Self::compute_digest(
            self.config_revision,
            self.revocation_epoch,
            &self.theme_release_id,
            &self.theme_sha256,
            &self.active_extensions,
            &self.payload_json,
        );
        expected == self.snapshot_sha256
    }
}

// =========================================================================
// 2. Revocation Tombstone Store (Zero PII, Scoped, Survives Logout)
// =========================================================================

#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TombstoneScope {
    pub canonical_origin: String,
    pub principal_hash: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RevocationTombstoneStore {
    pub scope: TombstoneScope,
    pub min_revocation_epoch: u64,
    pub revoked_release_sha256s: BTreeSet<String>,
    pub revoked_extension_ids: BTreeSet<String>,
}

impl RevocationTombstoneStore {
    /// Creates a new tombstone store scoped by `(canonical_origin, principal_hash)` with zero PII.
    pub fn new(canonical_origin: impl Into<String>, principal_hash: impl Into<String>) -> Self {
        Self {
            scope: TombstoneScope {
                canonical_origin: canonical_origin.into(),
                principal_hash: principal_hash.into(),
            },
            min_revocation_epoch: 1,
            revoked_release_sha256s: BTreeSet::new(),
            revoked_extension_ids: BTreeSet::new(),
        }
    }

    pub fn advance_min_epoch(&mut self, epoch: u64) {
        if epoch > self.min_revocation_epoch {
            self.min_revocation_epoch = epoch;
        }
    }

    pub fn revoke_release_sha256(&mut self, sha256: impl Into<String>) {
        self.revoked_release_sha256s.insert(sha256.into());
    }

    pub fn revoke_extension_id(&mut self, ext_id: impl Into<String>) {
        self.revoked_extension_ids.insert(ext_id.into());
    }

    pub fn is_release_revoked(&self, sha256: &str) -> bool {
        self.revoked_release_sha256s.contains(sha256)
    }

    /// Returns `true` if the snapshot is stale relative to `min_revocation_epoch` or references
    /// any revoked snapshot, theme, or extension release.
    pub fn is_snapshot_revoked(&self, snapshot: &ConfigSnapshotLkg) -> bool {
        if snapshot.revocation_epoch < self.min_revocation_epoch {
            return true;
        }
        if self
            .revoked_release_sha256s
            .contains(&snapshot.snapshot_sha256)
            || self
                .revoked_release_sha256s
                .contains(&snapshot.theme_sha256)
        {
            return true;
        }
        for (ext_id, rel_sha) in &snapshot.active_extensions {
            if self.revoked_extension_ids.contains(ext_id)
                || self.revoked_release_sha256s.contains(rel_sha)
            {
                return true;
            }
        }
        false
    }

    pub fn to_json(&self) -> String {
        serde_json::to_string_pretty(self).unwrap_or_else(|_| "{}".to_string())
    }

    pub fn from_json(raw: &str) -> Result<Self, serde_json::Error> {
        serde_json::from_str(raw)
    }
}

// =========================================================================
// 3. Whole-Config Safe Start (3-Failure Ladder + Anti-Unquarantine Sync Fence)
// =========================================================================

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum BootSource {
    Desired,
    LkgPrimary,
    LkgSecondary,
    SafeMode,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RecoveryBlockReason {
    CorruptedIntegrity,
    RevokedByTombstone,
    QuarantinedCannotAutoRestore,
}

/// Optional deep validation context supplied when restoring an LKG snapshot so restore
/// re-verifies artifact digests, active SemVer dependencies, and approved capability grants.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct LkgRestoreValidationContext {
    /// Expected SHA-256 digests keyed by `"theme"` or `extension_id`.
    pub expected_artifact_digests: BTreeMap<String, String>,
    /// Installed/known SemVer version per `extension_id` (e.g. `"ext.shared" -> "1.2.0"`).
    pub extension_versions: BTreeMap<String, String>,
    /// Required SemVer dependencies per `extension_id` (`ext_id -> { dep_id -> "^1.0.0" }`).
    pub extension_dependencies: BTreeMap<String, BTreeMap<String, String>>,
    /// Required capabilities per `extension_id`.
    pub extension_required_capabilities: BTreeMap<String, BTreeSet<String>>,
    /// Currently approved capabilities per `extension_id`.
    pub approved_capabilities: BTreeMap<String, BTreeSet<String>>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub enum LkgRestoreRejectReason {
    CorruptedIntegrity,
    RevokedByTombstone,
    QuarantinedRelease {
        sha256: String,
    },
    ArtifactDigestMismatch {
        target: String,
        expected: String,
        actual: String,
    },
    UnsatisfiedDependency {
        extension_id: String,
        dependency_id: String,
        reason: String,
    },
    UnapprovedCapability {
        extension_id: String,
        capability: String,
    },
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BootDecision {
    pub source: BootSource,
    pub snapshot: Option<ConfigSnapshotLkg>,
    pub consecutive_failures: u32,
    pub warnings: Vec<String>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WholeConfigSafeStart {
    pub lkg_ring: Vec<ConfigSnapshotLkg>,
    pub consecutive_failures: u32,
    pub quarantined_releases: BTreeSet<String>,
    pub in_safe_mode: bool,
    pub pending_candidate: Option<ConfigSnapshotLkg>,
}

impl WholeConfigSafeStart {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn is_quarantined(&self, sha256: &str) -> bool {
        self.quarantined_releases.contains(sha256)
    }

    pub fn quarantine_release(&mut self, sha256: impl Into<String>) {
        self.quarantined_releases.insert(sha256.into());
    }

    /// Explicit user action to clear a quarantine entry (never called automatically by sync).
    pub fn explicit_user_unquarantine(&mut self, sha256: &str) -> bool {
        self.quarantined_releases.remove(sha256)
    }

    /// Guards incoming desired config from remote sync so sync can NEVER un-quarantine a
    /// crashed/quarantined release or resurrect a revoked release.
    pub fn validate_sync_desired(
        &self,
        desired: &ConfigSnapshotLkg,
        tombstones: &RevocationTombstoneStore,
    ) -> Result<(), RecoveryBlockReason> {
        if !desired.verify_integrity() {
            return Err(RecoveryBlockReason::CorruptedIntegrity);
        }
        if tombstones.is_snapshot_revoked(desired) {
            return Err(RecoveryBlockReason::RevokedByTombstone);
        }
        if self.quarantined_releases.contains(&desired.snapshot_sha256)
            || self.quarantined_releases.contains(&desired.theme_sha256)
            || desired
                .active_extensions
                .values()
                .any(|sha| self.quarantined_releases.contains(sha))
        {
            return Err(RecoveryBlockReason::QuarantinedCannotAutoRestore);
        }
        Ok(())
    }

    /// Purges ephemeral boot/pending state on logout while preserving `tombstones` externally.
    pub fn purge_ephemeral_on_logout(&mut self) {
        self.lkg_ring.clear();
        self.quarantined_releases.clear();
        self.pending_candidate = None;
        self.consecutive_failures = 0;
        self.in_safe_mode = false;
    }

    /// Full fail-closed LKG restore re-validation (R10-06):
    /// 1. Snapshot SHA-256 digest integrity (`verify_integrity`).
    /// 2. Current `revocation_epoch` & `RevocationTombstoneStore` (snapshot, theme, extensions).
    /// 3. `quarantined_releases` (snapshot, theme, extensions).
    /// 4. Optional `LkgRestoreValidationContext`: expected `artifact_sha256` digests,
    ///    active SemVer dependencies, and approved capability grants.
    pub fn validate_lkg_candidate_for_restore(
        &self,
        candidate: &ConfigSnapshotLkg,
        tombstones: &RevocationTombstoneStore,
        ctx: Option<&LkgRestoreValidationContext>,
    ) -> Result<(), LkgRestoreRejectReason> {
        if !candidate.verify_integrity() {
            return Err(LkgRestoreRejectReason::CorruptedIntegrity);
        }
        if tombstones.is_snapshot_revoked(candidate) {
            return Err(LkgRestoreRejectReason::RevokedByTombstone);
        }
        if self
            .quarantined_releases
            .contains(&candidate.snapshot_sha256)
        {
            return Err(LkgRestoreRejectReason::QuarantinedRelease {
                sha256: candidate.snapshot_sha256.clone(),
            });
        }
        if self.quarantined_releases.contains(&candidate.theme_sha256) {
            return Err(LkgRestoreRejectReason::QuarantinedRelease {
                sha256: candidate.theme_sha256.clone(),
            });
        }
        for rel_sha in candidate.active_extensions.values() {
            if self.quarantined_releases.contains(rel_sha) {
                return Err(LkgRestoreRejectReason::QuarantinedRelease {
                    sha256: rel_sha.clone(),
                });
            }
        }
        if let Some(ctx) = ctx {
            if let Some(expected_theme) = ctx.expected_artifact_digests.get("theme")
                && expected_theme != &candidate.theme_sha256
            {
                return Err(LkgRestoreRejectReason::ArtifactDigestMismatch {
                    target: "theme".to_string(),
                    expected: expected_theme.clone(),
                    actual: candidate.theme_sha256.clone(),
                });
            }
            for (ext_id, rel_sha) in &candidate.active_extensions {
                if let Some(expected_sha) = ctx.expected_artifact_digests.get(ext_id)
                    && expected_sha != rel_sha
                {
                    return Err(LkgRestoreRejectReason::ArtifactDigestMismatch {
                        target: ext_id.clone(),
                        expected: expected_sha.clone(),
                        actual: rel_sha.clone(),
                    });
                }
                if let Some(deps) = ctx.extension_dependencies.get(ext_id) {
                    for (dep_id, req) in deps {
                        if !candidate.active_extensions.contains_key(dep_id) {
                            return Err(LkgRestoreRejectReason::UnsatisfiedDependency {
                                extension_id: ext_id.clone(),
                                dependency_id: dep_id.clone(),
                                reason: "dependency not active in LKG snapshot".to_string(),
                            });
                        }
                        if tombstones.revoked_extension_ids.contains(dep_id) {
                            return Err(LkgRestoreRejectReason::UnsatisfiedDependency {
                                extension_id: ext_id.clone(),
                                dependency_id: dep_id.clone(),
                                reason: "dependency is revoked".to_string(),
                            });
                        }
                        if let Some(dep_ver) = ctx.extension_versions.get(dep_id) {
                            match matches_req_str(dep_ver, req) {
                                Ok(true) => {}
                                Ok(false) => {
                                    return Err(LkgRestoreRejectReason::UnsatisfiedDependency {
                                        extension_id: ext_id.clone(),
                                        dependency_id: dep_id.clone(),
                                        reason: format!("version {dep_ver} does not satisfy {req}"),
                                    });
                                }
                                Err(e) => {
                                    return Err(LkgRestoreRejectReason::UnsatisfiedDependency {
                                        extension_id: ext_id.clone(),
                                        dependency_id: dep_id.clone(),
                                        reason: format!("invalid semver/range: {e}"),
                                    });
                                }
                            }
                        }
                    }
                }
                if let Some(required_caps) = ctx.extension_required_capabilities.get(ext_id) {
                    let approved = ctx.approved_capabilities.get(ext_id);
                    for cap in required_caps {
                        if !approved.is_some_and(|set| set.contains(cap)) {
                            return Err(LkgRestoreRejectReason::UnapprovedCapability {
                                extension_id: ext_id.clone(),
                                capability: cap.clone(),
                            });
                        }
                    }
                }
            }
        }
        Ok(())
    }

    pub fn select_lkg_for_restore(
        &self,
        start_idx: usize,
        tombstones: &RevocationTombstoneStore,
        ctx: Option<&LkgRestoreValidationContext>,
        warnings: &mut Vec<String>,
    ) -> Option<(usize, ConfigSnapshotLkg)> {
        for (offset, candidate) in self.lkg_ring.iter().enumerate().skip(start_idx) {
            match self.validate_lkg_candidate_for_restore(candidate, tombstones, ctx) {
                Ok(()) => return Some((offset, candidate.clone())),
                Err(reason) => {
                    warnings.push(format!(
                        "LKG[{offset}] ({}) rejected for restore ({reason:?}); skipped",
                        candidate.snapshot_sha256
                    ));
                }
            }
        }
        None
    }

    /// Executes the deterministic ADR-044 startup recovery ladder:
    /// - Unfinished previous boot -> increments `consecutive_failures` and quarantines crashed candidate.
    /// - `failure 0`: try `desired` (if valid, unrevoked, unquarantined), else LKG[0], else SafeMode.
    /// - `failure 1`: `LKG[0]` (or next valid LKG, else SafeMode).
    /// - `failure 2`: `LKG[1]` (or next valid LKG, else SafeMode).
    /// - `failure >= 3`: `SafeMode` (standard built-in UI, zero extensions).
    pub fn begin_boot(
        &mut self,
        desired: Option<&ConfigSnapshotLkg>,
        tombstones: &RevocationTombstoneStore,
    ) -> BootDecision {
        self.begin_boot_with_context(desired, tombstones, None)
    }

    /// Executes the deterministic ADR-044 startup recovery ladder with optional full
    /// `LkgRestoreValidationContext` re-validation (artifact digest, host SemVer, and
    /// capability allowlist checks) for both desired and LKG candidates.
    pub fn begin_boot_with_context(
        &mut self,
        desired: Option<&ConfigSnapshotLkg>,
        tombstones: &RevocationTombstoneStore,
        ctx: Option<&LkgRestoreValidationContext>,
    ) -> BootDecision {
        let mut warnings = Vec::new();

        if let Some(crashed) = self.pending_candidate.take() {
            self.consecutive_failures = self.consecutive_failures.saturating_add(1);
            self.quarantined_releases
                .insert(crashed.snapshot_sha256.clone());
            warnings.push(format!(
                "previous boot crashed on snapshot {} (consecutive failures: {}); quarantined",
                crashed.snapshot_sha256, self.consecutive_failures
            ));
        }

        if self.consecutive_failures >= MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE {
            self.in_safe_mode = true;
            return BootDecision {
                source: BootSource::SafeMode,
                snapshot: None,
                consecutive_failures: self.consecutive_failures,
                warnings,
            };
        }

        if self.consecutive_failures == 0
            && let Some(req) = desired
        {
            match self.validate_lkg_candidate_for_restore(req, tombstones, ctx) {
                Ok(()) => {
                    self.in_safe_mode = false;
                    self.pending_candidate = Some(req.clone());
                    return BootDecision {
                        source: BootSource::Desired,
                        snapshot: Some(req.clone()),
                        consecutive_failures: self.consecutive_failures,
                        warnings,
                    };
                }
                Err(reason) => {
                    warnings.push(format!(
                        "desired snapshot {} blocked ({reason:?}); falling back to LKG",
                        req.snapshot_sha256
                    ));
                }
            }
        }

        let start_idx = match self.consecutive_failures {
            0 | 1 => 0,
            2 => 1,
            _ => self.lkg_ring.len(),
        };

        if let Some((idx, snap)) =
            self.select_lkg_for_restore(start_idx, tombstones, ctx, &mut warnings)
        {
            self.in_safe_mode = false;
            self.pending_candidate = Some(snap.clone());
            let source = if idx == 0 {
                BootSource::LkgPrimary
            } else {
                BootSource::LkgSecondary
            };
            return BootDecision {
                source,
                snapshot: Some(snap),
                consecutive_failures: self.consecutive_failures,
                warnings,
            };
        }

        self.in_safe_mode = true;
        BootDecision {
            source: BootSource::SafeMode,
            snapshot: None,
            consecutive_failures: self.consecutive_failures,
            warnings,
        }
    }

    /// Promotes the active boot candidate to `LKG[0]` ONLY after the app renders & runs healthy.
    pub fn mark_healthy(&mut self) -> bool {
        self.consecutive_failures = 0;
        self.in_safe_mode = false;
        let Some(candidate) = self.pending_candidate.take() else {
            return false;
        };
        if !candidate.verify_integrity() {
            return false;
        }
        self.lkg_ring
            .retain(|existing| existing.snapshot_sha256 != candidate.snapshot_sha256);
        self.lkg_ring.insert(0, candidate);
        if self.lkg_ring.len() > MAX_LKG_RING_SIZE {
            self.lkg_ring.truncate(MAX_LKG_RING_SIZE);
        }
        true
    }
}

// =========================================================================
// 4. Extension Watchdog (Per-Extension Quotas, Global Fairness, Escalation)
// =========================================================================

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WatchdogState {
    #[default]
    Healthy,
    Throttled,
    Quarantined,
    FallbackToLkg,
    SafeMode,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionQuota {
    pub max_nodes: usize,
    pub max_expr_ops: usize,
    pub max_render_ms: f64,
    pub max_events_per_sec: u32,
    pub max_crashes: u32,
}

impl Default for ExtensionQuota {
    fn default() -> Self {
        Self {
            max_nodes: DEFAULT_WATCHDOG_MAX_NODES,
            max_expr_ops: DEFAULT_WATCHDOG_MAX_EXPR_OPS,
            max_render_ms: DEFAULT_WATCHDOG_MAX_RENDER_MS,
            max_events_per_sec: DEFAULT_WATCHDOG_MAX_EVENTS_PER_SEC,
            max_crashes: DEFAULT_WATCHDOG_MAX_CRASHES,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct GlobalWatchdogBudget {
    pub max_global_nodes: usize,
    pub max_global_render_ms: f64,
    pub max_global_updates_per_sec: u32,
}

impl Default for GlobalWatchdogBudget {
    fn default() -> Self {
        Self {
            max_global_nodes: DEFAULT_GLOBAL_MAX_NODES,
            max_global_render_ms: DEFAULT_GLOBAL_MAX_RENDER_MS,
            max_global_updates_per_sec: DEFAULT_GLOBAL_MAX_UPDATES_PER_SEC,
        }
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionUsageSample {
    pub nodes: usize,
    pub expr_ops: usize,
    pub render_ms: f64,
    pub events_per_sec: u32,
    pub crashed: bool,
    pub is_foreground: bool,
}

/// Per-extension real render timing split by execution phase (R12-05).
///
/// Eliminates equal-split (`total_ms / n_extensions`) attribution across extensions
/// sharing a slot or frame: when `ir_or_html_ms + dom_apply_ms > 0.0`, only this
/// extension's own measured work is attributed, never another extension's stall in `frame_ms`.
#[derive(Debug, Clone, Copy, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct ExtensionRenderPhaseTiming {
    pub ir_or_html_ms: f64,
    pub dom_apply_ms: f64,
    pub frame_ms: f64,
}

impl ExtensionRenderPhaseTiming {
    #[must_use]
    pub const fn new(ir_or_html_ms: f64, dom_apply_ms: f64, frame_ms: f64) -> Self {
        Self {
            ir_or_html_ms,
            dom_apply_ms,
            frame_ms,
        }
    }

    /// Computes the real render time attributed strictly to this extension.
    #[must_use]
    pub fn effective_render_ms(&self) -> f64 {
        if !self.ir_or_html_ms.is_finite()
            || !self.dom_apply_ms.is_finite()
            || !self.frame_ms.is_finite()
        {
            return f64::MAX;
        }
        let own_phase_ms = self.ir_or_html_ms.max(0.0) + self.dom_apply_ms.max(0.0);
        if own_phase_ms > 0.0 {
            own_phase_ms
        } else {
            self.frame_ms.max(0.0)
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionHealthRecord {
    pub state: WatchdogState,
    pub consecutive_violations: u32,
    pub crash_count: u32,
    pub last_nodes: usize,
    pub last_render_ms: f64,
    pub last_events_per_sec: u32,
    pub background_suspended: bool,
    #[serde(default)]
    pub last_phase_timing: ExtensionRenderPhaseTiming,
}

impl Default for ExtensionHealthRecord {
    fn default() -> Self {
        Self {
            state: WatchdogState::Healthy,
            consecutive_violations: 0,
            crash_count: 0,
            last_nodes: 0,
            last_render_ms: 0.0,
            last_events_per_sec: 0,
            background_suspended: false,
            last_phase_timing: ExtensionRenderPhaseTiming::default(),
        }
    }
}

#[derive(Debug, Clone, Default)]
pub struct ExtensionWatchdog {
    pub quota: ExtensionQuota,
    pub global_budget: GlobalWatchdogBudget,
    pub records: BTreeMap<String, ExtensionHealthRecord>,
    pub global_state: WatchdogState,
    pub app_visible: bool,
}

impl ExtensionWatchdog {
    pub fn new(quota: ExtensionQuota, global_budget: GlobalWatchdogBudget) -> Self {
        Self {
            quota,
            global_budget,
            records: BTreeMap::new(),
            global_state: WatchdogState::Healthy,
            app_visible: true,
        }
    }

    pub fn set_app_visibility(&mut self, visible: bool) {
        self.app_visible = visible;
        for rec in self.records.values_mut() {
            rec.background_suspended = !visible;
        }
    }

    /// Records a runtime resource/crash sample for `ext_id` and escalates state cleanly:
    /// `Healthy -> Throttled -> Quarantined -> FallbackToLkg -> SafeMode`.
    pub fn record_sample(&mut self, ext_id: &str, sample: ExtensionUsageSample) -> WatchdogState {
        let rec = self.records.entry(ext_id.to_string()).or_default();
        rec.last_nodes = sample.nodes;
        rec.last_render_ms = if sample.render_ms.is_finite() {
            sample.render_ms
        } else {
            f64::MAX
        };
        rec.last_events_per_sec = sample.events_per_sec;
        rec.background_suspended = !self.app_visible || !sample.is_foreground;

        let quota_breached = sample.nodes > self.quota.max_nodes
            || sample.expr_ops > self.quota.max_expr_ops
            || !sample.render_ms.is_finite()
            || sample.render_ms > self.quota.max_render_ms
            || sample.events_per_sec > self.quota.max_events_per_sec;

        if sample.crashed {
            rec.crash_count = rec.crash_count.saturating_add(1);
            rec.consecutive_violations = rec.consecutive_violations.saturating_add(1);
        } else if quota_breached {
            rec.consecutive_violations = rec.consecutive_violations.saturating_add(1);
        } else {
            rec.consecutive_violations = 0;
            if rec.state == WatchdogState::Throttled {
                rec.state = WatchdogState::Healthy;
            }
            return rec.state;
        }

        // Deterministic escalation ladder
        rec.state = match rec.state {
            WatchdogState::Healthy => {
                if rec.crash_count >= self.quota.max_crashes {
                    WatchdogState::Quarantined
                } else {
                    WatchdogState::Throttled
                }
            }
            WatchdogState::Throttled => {
                if rec.crash_count >= self.quota.max_crashes || rec.consecutive_violations >= 2 {
                    WatchdogState::Quarantined
                } else {
                    WatchdogState::Throttled
                }
            }
            // Single-extension isolation: cap individual extension escalation at Quarantined
            // so one misbehaving extension can never force the entire host into LKG or SafeMode.
            WatchdogState::Quarantined => WatchdogState::Quarantined,
            WatchdogState::FallbackToLkg => WatchdogState::Quarantined,
            WatchdogState::SafeMode => WatchdogState::Quarantined,
        };

        if rec.state > self.global_state && rec.state <= WatchdogState::Quarantined {
            self.global_state = rec.state;
        }
        rec.state
    }

    /// Enforces global node & render-time fairness across all active extensions.
    /// Suspends/throttles highest-cost extensions deterministically until within budget.
    pub fn enforce_global_fairness(&mut self) -> Vec<String> {
        let mut total_nodes: usize = self
            .records
            .values()
            .filter(|r| !r.background_suspended && r.state < WatchdogState::Quarantined)
            .map(|r| r.last_nodes)
            .sum();
        let mut total_ms: f64 = self
            .records
            .values()
            .filter(|r| !r.background_suspended && r.state < WatchdogState::Quarantined)
            .map(|r| r.last_render_ms)
            .sum();
        let mut total_updates_per_sec: u32 = self
            .records
            .values()
            .filter(|r| !r.background_suspended && r.state < WatchdogState::Quarantined)
            .map(|r| r.last_events_per_sec)
            .fold(0u32, u32::saturating_add);

        if total_nodes <= self.global_budget.max_global_nodes
            && total_ms <= self.global_budget.max_global_render_ms
            && total_updates_per_sec <= self.global_budget.max_global_updates_per_sec
        {
            return Vec::new();
        }

        let rate_only_exceeded = total_nodes <= self.global_budget.max_global_nodes
            && total_ms <= self.global_budget.max_global_render_ms
            && total_updates_per_sec > self.global_budget.max_global_updates_per_sec;

        let mut ranked: Vec<(String, usize, f64, u32)> = self
            .records
            .iter()
            .filter(|(_, r)| !r.background_suspended && r.state < WatchdogState::Quarantined)
            .map(|(id, r)| {
                (
                    id.clone(),
                    r.last_nodes,
                    r.last_render_ms,
                    r.last_events_per_sec,
                )
            })
            .collect();
        if rate_only_exceeded {
            ranked.sort_by(|a, b| {
                b.3.cmp(&a.3)
                    .then_with(|| b.1.cmp(&a.1))
                    .then_with(|| b.2.total_cmp(&a.2))
                    .then_with(|| a.0.cmp(&b.0))
            });
        } else {
            ranked.sort_by(|a, b| {
                b.1.cmp(&a.1)
                    .then_with(|| b.2.total_cmp(&a.2))
                    .then_with(|| b.3.cmp(&a.3))
                    .then_with(|| a.0.cmp(&b.0))
            });
        }

        let mut throttled = Vec::new();
        for (id, nodes, ms, rate) in ranked {
            if total_nodes <= self.global_budget.max_global_nodes
                && total_ms <= self.global_budget.max_global_render_ms
                && total_updates_per_sec <= self.global_budget.max_global_updates_per_sec
            {
                break;
            }
            if let Some(rec) = self.records.get_mut(&id) {
                rec.state = WatchdogState::Throttled;
                rec.background_suspended = true;
                total_nodes = total_nodes.saturating_sub(nodes);
                total_ms = (total_ms - ms).max(0.0);
                total_updates_per_sec = total_updates_per_sec.saturating_sub(rate);
                throttled.push(id);
            }
        }
        throttled
    }

    /// Records a runtime sample while honoring environment exclusion flags
    /// (`is_background`, `is_low_power`, `is_os_stall`). When any exclusion flag is set
    /// (or the host is not visible / sample is not foreground), the extension is NEVER
    /// blamed or escalated toward quarantine.
    pub fn record_sample_with_flags(
        &mut self,
        ext_id: &str,
        sample: ExtensionUsageSample,
        flags: TelemetryContextFlags,
    ) -> WatchdogState {
        if flags.should_skip_blame() || !self.app_visible || !sample.is_foreground {
            let rec = self.records.entry(ext_id.to_string()).or_default();
            rec.background_suspended =
                !self.app_visible || flags.is_background || !sample.is_foreground;
            return rec.state;
        }
        self.record_sample(ext_id, sample)
    }

    /// Records a per-extension real phase timing sample (`ir_or_html_ms`, `dom_apply_ms`, `frame_ms`)
    /// into the watchdog while excluding background, low-power, and OS-stall frames from blame (R12-05).
    pub fn record_extension_phase_sample(
        &mut self,
        ext_id: &str,
        timing: ExtensionRenderPhaseTiming,
        flags: TelemetryContextFlags,
    ) -> WatchdogState {
        self.record_extension_phase_sample_with_counts(ext_id, timing, 1, 0, flags)
    }

    /// Records a per-extension real phase timing sample along with actual rendered node and
    /// expression-op counts for that specific extension (R12-05).
    pub fn record_extension_phase_sample_with_counts(
        &mut self,
        ext_id: &str,
        timing: ExtensionRenderPhaseTiming,
        nodes: usize,
        expr_ops: usize,
        flags: TelemetryContextFlags,
    ) -> WatchdogState {
        let rec = self.records.entry(ext_id.to_string()).or_default();
        rec.last_phase_timing = timing;
        let sample = ExtensionUsageSample {
            nodes,
            expr_ops,
            render_ms: timing.effective_render_ms(),
            events_per_sec: 0,
            crashed: false,
            is_foreground: !flags.is_background,
        };
        self.record_sample_with_flags(ext_id, sample, flags)
    }

    /// Returns `true` if `ext_id` is currently quarantined by the watchdog.
    pub fn is_extension_quarantined(&self, ext_id: &str) -> bool {
        self.records
            .get(ext_id)
            .is_some_and(|r| r.state == WatchdogState::Quarantined)
    }

    /// Returns all currently quarantined extension IDs in deterministic sorted order.
    pub fn quarantined_extension_ids(&self) -> Vec<String> {
        self.records
            .iter()
            .filter(|(_, r)| r.state == WatchdogState::Quarantined)
            .map(|(id, _)| id.clone())
            .collect()
    }

    /// Returns `true` only when global Safe Mode has been escalated (never by a single extension).
    pub fn is_global_safe_mode(&self) -> bool {
        self.global_state == WatchdogState::SafeMode
    }

    /// Explicitly recovers / re-enables a single quarantined or throttled extension.
    pub fn recover_extension(&mut self, ext_id: &str) -> bool {
        let Some(rec) = self.records.get_mut(ext_id) else {
            return false;
        };
        let was_degraded = rec.state != WatchdogState::Healthy;
        rec.state = WatchdogState::Healthy;
        rec.consecutive_violations = 0;
        rec.crash_count = 0;
        rec.background_suspended = !self.app_visible;
        // Recompute global_state from remaining records (unless already in explicit global SafeMode).
        if self.global_state != WatchdogState::SafeMode {
            self.global_state = self
                .records
                .values()
                .map(|r| r.state)
                .max()
                .unwrap_or(WatchdogState::Healthy);
        }
        was_degraded
    }

    /// Evaluates whether a multi-extension cascade or repeated boot failure justifies
    /// escalating to global Safe Mode. A single quarantined extension NEVER triggers Safe Mode.
    pub fn evaluate_global_cascade(
        &mut self,
        multi_extension_threshold: usize,
        repeated_boot_failures: u32,
    ) -> WatchdogState {
        let threshold = multi_extension_threshold.max(2);
        let quarantined_count = self
            .records
            .values()
            .filter(|r| r.state == WatchdogState::Quarantined)
            .count();
        if repeated_boot_failures >= MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE
            || quarantined_count >= threshold
        {
            self.global_state = WatchdogState::SafeMode;
        }
        self.global_state
    }
}

/// Environment flags passed with live render telemetry so background tabs, low-power mode,
/// and OS-level scheduling stalls never trigger false extension quarantine.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TelemetryContextFlags {
    pub is_background: bool,
    pub is_low_power: bool,
    pub is_os_stall: bool,
}

impl TelemetryContextFlags {
    #[must_use]
    pub const fn foreground() -> Self {
        Self {
            is_background: false,
            is_low_power: false,
            is_os_stall: false,
        }
    }

    #[must_use]
    pub const fn should_skip_blame(&self) -> bool {
        self.is_background || self.is_low_power || self.is_os_stall
    }
}

/// Outcome returned by [`WatchdogTelemetrySampler::record_if_due`].
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TelemetrySampleOutcome {
    ThrottledSkipped,
    SkippedNonForegroundOrStall,
    Recorded(WatchdogState),
}

/// Lightweight throttled telemetry sampler that gates watchdog measurements by minimum
/// wall-clock interval (default `>= 100ms`) and/or frame stride so telemetry never adds
/// measurable render-loop overhead.
#[derive(Debug, Clone)]
pub struct WatchdogTelemetrySampler {
    pub min_interval_ms: u64,
    pub frame_stride: u64,
    last_sample_ms_by_ext: BTreeMap<String, u64>,
    frame_counter_by_ext: BTreeMap<String, u64>,
    pub total_recorded: u64,
    pub total_throttled_skipped: u64,
    pub total_env_skipped: u64,
}

impl Default for WatchdogTelemetrySampler {
    fn default() -> Self {
        Self::new(
            DEFAULT_TELEMETRY_MIN_INTERVAL_MS,
            DEFAULT_TELEMETRY_FRAME_STRIDE,
        )
    }
}

impl WatchdogTelemetrySampler {
    #[must_use]
    pub fn new(min_interval_ms: u64, frame_stride: u64) -> Self {
        Self {
            min_interval_ms: min_interval_ms.max(1),
            frame_stride: frame_stride.max(1),
            last_sample_ms_by_ext: BTreeMap::new(),
            frame_counter_by_ext: BTreeMap::new(),
            total_recorded: 0,
            total_throttled_skipped: 0,
            total_env_skipped: 0,
        }
    }

    /// Returns `true` if `ext_id` is due for a telemetry sample at `now_ms` according to
    /// `frame_stride` and `min_interval_ms`.
    pub fn should_sample(&mut self, ext_id: &str, now_ms: u64) -> bool {
        let count = self
            .frame_counter_by_ext
            .entry(ext_id.to_string())
            .or_insert(0);
        let current_idx = *count;
        *count = count.saturating_add(1);

        if self.frame_stride > 1 && !current_idx.is_multiple_of(self.frame_stride) {
            return false;
        }
        if let Some(&last_ms) = self.last_sample_ms_by_ext.get(ext_id)
            && now_ms.saturating_sub(last_ms) < self.min_interval_ms
        {
            return false;
        }
        self.last_sample_ms_by_ext
            .insert(ext_id.to_string(), now_ms);
        true
    }

    /// Records a render sample into `watchdog` if environment flags allow blaming and the
    /// sampling throttle permits this frame.
    pub fn record_if_due(
        &mut self,
        watchdog: &mut ExtensionWatchdog,
        ext_id: &str,
        now_ms: u64,
        sample: ExtensionUsageSample,
        flags: TelemetryContextFlags,
    ) -> TelemetrySampleOutcome {
        if flags.should_skip_blame() || !sample.is_foreground || !watchdog.app_visible {
            self.total_env_skipped = self.total_env_skipped.saturating_add(1);
            let _ = watchdog.record_sample_with_flags(ext_id, sample, flags);
            return TelemetrySampleOutcome::SkippedNonForegroundOrStall;
        }
        if !self.should_sample(ext_id, now_ms) {
            self.total_throttled_skipped = self.total_throttled_skipped.saturating_add(1);
            return TelemetrySampleOutcome::ThrottledSkipped;
        }
        self.total_recorded = self.total_recorded.saturating_add(1);
        let state = watchdog.record_sample_with_flags(ext_id, sample, flags);
        TelemetrySampleOutcome::Recorded(state)
    }

    /// Records a throttled per-extension real phase timing sample into `watchdog` (R12-05).
    pub fn record_extension_phase_sample(
        &mut self,
        watchdog: &mut ExtensionWatchdog,
        ext_id: &str,
        now_ms: u64,
        timing: ExtensionRenderPhaseTiming,
        flags: TelemetryContextFlags,
    ) -> TelemetrySampleOutcome {
        self.record_extension_phase_sample_with_counts(
            watchdog, ext_id, now_ms, timing, 1, 0, flags,
        )
    }

    /// Records a throttled per-extension real phase timing sample with explicit node/op counts (R12-05).
    #[allow(clippy::too_many_arguments)]
    pub fn record_extension_phase_sample_with_counts(
        &mut self,
        watchdog: &mut ExtensionWatchdog,
        ext_id: &str,
        now_ms: u64,
        timing: ExtensionRenderPhaseTiming,
        nodes: usize,
        expr_ops: usize,
        flags: TelemetryContextFlags,
    ) -> TelemetrySampleOutcome {
        if flags.should_skip_blame() || !watchdog.app_visible {
            self.total_env_skipped = self.total_env_skipped.saturating_add(1);
            let _ = watchdog
                .record_extension_phase_sample_with_counts(ext_id, timing, nodes, expr_ops, flags);
            return TelemetrySampleOutcome::SkippedNonForegroundOrStall;
        }
        if !self.should_sample(ext_id, now_ms) {
            self.total_throttled_skipped = self.total_throttled_skipped.saturating_add(1);
            return TelemetrySampleOutcome::ThrottledSkipped;
        }
        self.total_recorded = self.total_recorded.saturating_add(1);
        let state = watchdog
            .record_extension_phase_sample_with_counts(ext_id, timing, nodes, expr_ops, flags);
        TelemetrySampleOutcome::Recorded(state)
    }

    pub fn reset_extension(&mut self, ext_id: &str) {
        self.last_sample_ms_by_ext.remove(ext_id);
        self.frame_counter_by_ext.remove(ext_id);
    }

    pub fn clear(&mut self) {
        self.last_sample_ms_by_ext.clear();
        self.frame_counter_by_ext.clear();
        self.total_recorded = 0;
        self.total_throttled_skipped = 0;
        self.total_env_skipped = 0;
    }
}

/// Lightweight per-extension render timing guard usable in Desktop (`egui`), Android, iOS, and Web.
#[derive(Debug, Clone)]
pub struct FrameTelemetryGuard {
    pub extension_id: String,
    pub flags: TelemetryContextFlags,
    #[cfg(not(target_arch = "wasm32"))]
    started_at: Option<std::time::Instant>,
    started_ms: u64,
}

impl FrameTelemetryGuard {
    #[cfg(not(target_arch = "wasm32"))]
    #[must_use]
    pub fn start(
        extension_id: impl Into<String>,
        now_ms: u64,
        flags: TelemetryContextFlags,
    ) -> Self {
        Self {
            extension_id: extension_id.into(),
            flags,
            started_at: Some(std::time::Instant::now()),
            started_ms: now_ms,
        }
    }

    #[must_use]
    pub fn start_at_ms(
        extension_id: impl Into<String>,
        started_ms: u64,
        flags: TelemetryContextFlags,
    ) -> Self {
        Self {
            extension_id: extension_id.into(),
            flags,
            #[cfg(not(target_arch = "wasm32"))]
            started_at: None,
            started_ms,
        }
    }

    #[must_use]
    pub fn elapsed_ms(&self, now_ms: u64) -> f64 {
        #[cfg(not(target_arch = "wasm32"))]
        if let Some(started) = self.started_at {
            return started.elapsed().as_secs_f64() * 1000.0;
        }
        now_ms.saturating_sub(self.started_ms) as f64
    }

    #[allow(clippy::too_many_arguments)]
    pub fn finish(
        self,
        sampler: &mut WatchdogTelemetrySampler,
        watchdog: &mut ExtensionWatchdog,
        now_ms: u64,
        nodes: usize,
        expr_ops: usize,
        events_per_sec: u32,
        crashed: bool,
    ) -> TelemetrySampleOutcome {
        let render_ms = self.elapsed_ms(now_ms);
        let sample = ExtensionUsageSample {
            nodes,
            expr_ops,
            render_ms,
            events_per_sec,
            crashed,
            is_foreground: !self.flags.is_background,
        };
        sampler.record_if_due(watchdog, &self.extension_id, now_ms, sample, self.flags)
    }
}

// =========================================================================
// 5. Extension Bisect (Single-Fault Binary Search, Zero Side-Effects)
// =========================================================================

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProbeResult {
    Pass,
    Fail,
    Indeterminate,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionCandidate {
    pub id: String,
    pub recently_changed: bool,
    pub changed_at_epoch: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub enum BisectOutcome {
    Isolated {
        culprit_id: String,
        steps_used: usize,
    },
    MultiExtensionInteraction {
        steps_used: usize,
        remaining_candidates: Vec<String>,
    },
    NonReproducible {
        steps_used: usize,
    },
    Inconclusive {
        steps_used: usize,
        reason: String,
    },
}

#[derive(Debug, Clone)]
pub struct ExtensionBisect {
    pub max_steps: usize,
    pub side_effects_disabled: bool,
}

impl Default for ExtensionBisect {
    fn default() -> Self {
        Self {
            max_steps: 32,
            side_effects_disabled: true,
        }
    }
}

impl ExtensionBisect {
    pub fn new(max_steps: usize) -> Self {
        Self {
            max_steps: max_steps.max(1),
            side_effects_disabled: true,
        }
    }

    /// Runs side-effect-free binary search over `candidates`, prioritizing recently changed
    /// extensions first. Honestly reports `NonReproducible`, `Inconclusive`, or
    /// `MultiExtensionInteraction` (which can be handed off to [`DeltaDebugger`]).
    pub fn run<F>(&self, candidates: &[ExtensionCandidate], mut oracle: F) -> BisectOutcome
    where
        F: FnMut(&[String]) -> ProbeResult,
    {
        if !self.side_effects_disabled {
            return BisectOutcome::Inconclusive {
                steps_used: 0,
                reason: "bisect requires side_effects_disabled = true".to_string(),
            };
        }
        if candidates.is_empty() {
            return BisectOutcome::NonReproducible { steps_used: 0 };
        }

        let mut ordered = candidates.to_vec();
        ordered.sort_by(|a, b| {
            b.recently_changed
                .cmp(&a.recently_changed)
                .then_with(|| b.changed_at_epoch.cmp(&a.changed_at_epoch))
                .then_with(|| a.id.cmp(&b.id))
        });
        let mut active: Vec<String> = ordered.into_iter().map(|c| c.id).collect();
        let mut steps = 0usize;

        // Baseline check: full set must fail
        steps += 1;
        match oracle(&active) {
            ProbeResult::Pass => return BisectOutcome::NonReproducible { steps_used: steps },
            ProbeResult::Indeterminate => {
                return BisectOutcome::Inconclusive {
                    steps_used: steps,
                    reason: "baseline probe returned indeterminate".to_string(),
                };
            }
            ProbeResult::Fail => {}
        }

        // Baseline check: empty set must pass
        if steps >= self.max_steps {
            return BisectOutcome::Inconclusive {
                steps_used: steps,
                reason: "max_steps exhausted before baseline empty probe".to_string(),
            };
        }
        steps += 1;
        match oracle(&[]) {
            ProbeResult::Fail => {
                return BisectOutcome::Inconclusive {
                    steps_used: steps,
                    reason: "fault reproduces with zero extensions enabled (host fault)"
                        .to_string(),
                };
            }
            ProbeResult::Indeterminate => {
                return BisectOutcome::Inconclusive {
                    steps_used: steps,
                    reason: "empty baseline probe returned indeterminate".to_string(),
                };
            }
            ProbeResult::Pass => {}
        }

        while active.len() > 1 {
            if steps >= self.max_steps {
                return BisectOutcome::Inconclusive {
                    steps_used: steps,
                    reason: format!(
                        "max_steps ({}) exhausted with {} candidates remaining",
                        self.max_steps,
                        active.len()
                    ),
                };
            }
            let mid = active.len() / 2;
            let left = &active[..mid];
            let right = &active[mid..];

            steps += 1;
            match oracle(left) {
                ProbeResult::Fail => {
                    active = left.to_vec();
                    continue;
                }
                ProbeResult::Indeterminate => {
                    return BisectOutcome::Inconclusive {
                        steps_used: steps,
                        reason: "left-half probe returned indeterminate".to_string(),
                    };
                }
                ProbeResult::Pass => {}
            }

            if steps >= self.max_steps {
                return BisectOutcome::Inconclusive {
                    steps_used: steps,
                    reason: format!("max_steps ({}) exhausted", self.max_steps),
                };
            }
            steps += 1;
            match oracle(right) {
                ProbeResult::Fail => {
                    active = right.to_vec();
                }
                ProbeResult::Indeterminate => {
                    return BisectOutcome::Inconclusive {
                        steps_used: steps,
                        reason: "right-half probe returned indeterminate".to_string(),
                    };
                }
                ProbeResult::Pass => {
                    return BisectOutcome::MultiExtensionInteraction {
                        steps_used: steps,
                        remaining_candidates: active,
                    };
                }
            }
        }

        BisectOutcome::Isolated {
            culprit_id: active.remove(0),
            steps_used: steps,
        }
    }
}

// =========================================================================
// 6. Zeller's Delta Debugging (ddmin) for Multi-Extension / Theme+Ext Faults
// =========================================================================

#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(tag = "kind", content = "id", rename_all = "snake_case")]
pub enum ConfigElement {
    Theme(String),
    Extension(String),
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub enum DdminOutcome {
    MinimalSubset {
        subset: Vec<ConfigElement>,
        probes_used: usize,
    },
    NonReproducible {
        probes_used: usize,
    },
    Inconclusive {
        probes_used: usize,
        reason: String,
    },
    BudgetExhausted {
        best_subset: Vec<ConfigElement>,
        probes_used: usize,
    },
}

#[derive(Debug, Clone)]
pub struct DeltaDebugger {
    pub max_probes: usize,
    pub side_effects_disabled: bool,
}

impl Default for DeltaDebugger {
    fn default() -> Self {
        Self {
            max_probes: 128,
            side_effects_disabled: true,
        }
    }
}

impl DeltaDebugger {
    pub fn new(max_probes: usize) -> Self {
        Self {
            max_probes: max_probes.max(1),
            side_effects_disabled: true,
        }
    }

    /// Zeller's `ddmin` minimizing a failing set of `ConfigElement`s (e.g. `A + B` or `Theme + A`)
    /// to a 1-minimal failing subset within `max_probes`.
    pub fn minimize<F>(&self, elements: &[ConfigElement], mut oracle: F) -> DdminOutcome
    where
        F: FnMut(&[ConfigElement]) -> ProbeResult,
    {
        if !self.side_effects_disabled {
            return DdminOutcome::Inconclusive {
                probes_used: 0,
                reason: "ddmin requires side_effects_disabled = true".to_string(),
            };
        }
        if elements.is_empty() {
            return DdminOutcome::NonReproducible { probes_used: 0 };
        }

        let mut probes = 0usize;
        probes += 1;
        match oracle(elements) {
            ProbeResult::Pass => {
                return DdminOutcome::NonReproducible {
                    probes_used: probes,
                };
            }
            ProbeResult::Indeterminate => {
                return DdminOutcome::Inconclusive {
                    probes_used: probes,
                    reason: "initial configuration probe returned indeterminate".to_string(),
                };
            }
            ProbeResult::Fail => {}
        }

        // Baseline empty-set probe: if empty config also fails, fault is in host, not extensions.
        if probes >= self.max_probes {
            return DdminOutcome::BudgetExhausted {
                best_subset: elements.to_vec(),
                probes_used: probes,
            };
        }
        probes += 1;
        match oracle(&[]) {
            ProbeResult::Fail => {
                return DdminOutcome::Inconclusive {
                    probes_used: probes,
                    reason: "fault reproduces with empty configuration (host fault)".to_string(),
                };
            }
            ProbeResult::Indeterminate => {
                return DdminOutcome::Inconclusive {
                    probes_used: probes,
                    reason: "empty baseline probe returned indeterminate".to_string(),
                };
            }
            ProbeResult::Pass => {}
        }

        let mut current = elements.to_vec();
        let mut n = 2usize;

        while current.len() >= 2 {
            let chunk_size = current.len().div_ceil(n);
            let mut reduced = false;

            // 1. Try each chunk (subset)
            let mut idx = 0usize;
            while idx < current.len() {
                let end = (idx + chunk_size).min(current.len());
                let subset = current[idx..end].to_vec();
                if probes >= self.max_probes {
                    return DdminOutcome::BudgetExhausted {
                        best_subset: current,
                        probes_used: probes,
                    };
                }
                probes += 1;
                match oracle(&subset) {
                    ProbeResult::Fail => {
                        current = subset;
                        n = 2;
                        reduced = true;
                        break;
                    }
                    ProbeResult::Indeterminate => {
                        return DdminOutcome::Inconclusive {
                            probes_used: probes,
                            reason: "subset probe returned indeterminate".to_string(),
                        };
                    }
                    ProbeResult::Pass => {}
                }
                idx = end;
            }
            if reduced {
                continue;
            }

            // 2. Try each complement (current \ chunk)
            let mut idx = 0usize;
            while idx < current.len() {
                let end = (idx + chunk_size).min(current.len());
                let mut complement = Vec::with_capacity(current.len() - (end - idx));
                complement.extend_from_slice(&current[..idx]);
                complement.extend_from_slice(&current[end..]);
                if !complement.is_empty() {
                    if probes >= self.max_probes {
                        return DdminOutcome::BudgetExhausted {
                            best_subset: current,
                            probes_used: probes,
                        };
                    }
                    probes += 1;
                    match oracle(&complement) {
                        ProbeResult::Fail => {
                            current = complement;
                            n = (n.saturating_sub(1)).max(2);
                            reduced = true;
                            break;
                        }
                        ProbeResult::Indeterminate => {
                            return DdminOutcome::Inconclusive {
                                probes_used: probes,
                                reason: "complement probe returned indeterminate".to_string(),
                            };
                        }
                        ProbeResult::Pass => {}
                    }
                }
                idx = end;
            }
            if reduced {
                continue;
            }

            // 3. Increase granularity or terminate at 1-minimal subset
            if n < current.len() {
                n = (n * 2).min(current.len());
            } else {
                break;
            }
        }

        DdminOutcome::MinimalSubset {
            subset: current,
            probes_used: probes,
        }
    }
}

// =========================================================================
// 7. Real Diagnostic Probe & Interactive Step-by-Step Bisect Session (R10-06)
// =========================================================================

/// Structured diagnostic signals collected from the real host pipeline (composition,
/// WCAG/theme validation, surface rendering, and watchdog health) so Bisect and `ddmin`
/// never rely on a fixed `ProbeResult::Pass` placeholder.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DiagnosticProbeSignals {
    pub composition_blocked: bool,
    pub wcag_contrast_failed: bool,
    pub render_error: bool,
    pub watchdog_violated: bool,
    pub probe_indeterminate: bool,
}

/// Evaluates real host diagnostic signals into a deterministic [`ProbeResult`].
pub fn evaluate_diagnostic_probe(signals: &DiagnosticProbeSignals) -> ProbeResult {
    if signals.probe_indeterminate {
        return ProbeResult::Indeterminate;
    }
    if signals.composition_blocked
        || signals.wcag_contrast_failed
        || signals.render_error
        || signals.watchdog_violated
    {
        ProbeResult::Fail
    } else {
        ProbeResult::Pass
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum BisectUserVerdict {
    Good,
    Bad,
    Indeterminate,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub enum BisectSessionStep {
    PendingProbe {
        candidate_ids: Vec<String>,
        step_number: usize,
        side_effects_disabled: bool,
    },
    Finished {
        outcome: BisectOutcome,
    },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum InteractivePhase {
    BaselineFull,
    BaselineEmpty,
    LeftHalf,
    RightHalf,
    Done,
}

/// Interactive, non-blocking, side-effect-free Bisect state machine for UI surfaces
/// (Desktop, Web, Android, iOS). Each step yields the exact extension subset to mount
/// in read-only diagnostic mode and waits for either an automated diagnostic verdict or
/// an explicit user `Good` / `Bad` verdict.
#[derive(Debug, Clone)]
pub struct InteractiveBisectSession {
    pub max_steps: usize,
    pub side_effects_disabled: bool,
    active: Vec<String>,
    steps_used: usize,
    phase: InteractivePhase,
    finished_outcome: Option<BisectOutcome>,
}

impl InteractiveBisectSession {
    pub fn start(
        candidates: &[ExtensionCandidate],
        max_steps: usize,
        side_effects_disabled: bool,
    ) -> (Self, BisectSessionStep) {
        if !side_effects_disabled {
            let outcome = BisectOutcome::Inconclusive {
                steps_used: 0,
                reason: "interactive bisect requires side_effects_disabled = true".to_string(),
            };
            let session = Self {
                max_steps: max_steps.max(1),
                side_effects_disabled: false,
                active: Vec::new(),
                steps_used: 0,
                phase: InteractivePhase::Done,
                finished_outcome: Some(outcome.clone()),
            };
            return (session, BisectSessionStep::Finished { outcome });
        }
        if candidates.is_empty() {
            let outcome = BisectOutcome::NonReproducible { steps_used: 0 };
            let session = Self {
                max_steps: max_steps.max(1),
                side_effects_disabled: true,
                active: Vec::new(),
                steps_used: 0,
                phase: InteractivePhase::Done,
                finished_outcome: Some(outcome.clone()),
            };
            return (session, BisectSessionStep::Finished { outcome });
        }

        let mut ordered = candidates.to_vec();
        ordered.sort_by(|a, b| {
            b.recently_changed
                .cmp(&a.recently_changed)
                .then_with(|| b.changed_at_epoch.cmp(&a.changed_at_epoch))
                .then_with(|| a.id.cmp(&b.id))
        });
        let active: Vec<String> = ordered.into_iter().map(|c| c.id).collect();
        let step = BisectSessionStep::PendingProbe {
            candidate_ids: active.clone(),
            step_number: 1,
            side_effects_disabled: true,
        };
        let session = Self {
            max_steps: max_steps.max(1),
            side_effects_disabled: true,
            active,
            steps_used: 0,
            phase: InteractivePhase::BaselineFull,
            finished_outcome: None,
        };
        (session, step)
    }

    pub fn submit_verdict(&mut self, verdict: BisectUserVerdict) -> BisectSessionStep {
        if let Some(outcome) = self.finished_outcome.clone() {
            return BisectSessionStep::Finished { outcome };
        }
        if !self.side_effects_disabled {
            return self.finish(BisectOutcome::Inconclusive {
                steps_used: self.steps_used,
                reason: "interactive bisect requires side_effects_disabled = true".to_string(),
            });
        }

        self.steps_used += 1;

        match self.phase {
            InteractivePhase::Done => {
                let outcome =
                    self.finished_outcome
                        .clone()
                        .unwrap_or(BisectOutcome::Inconclusive {
                            steps_used: self.steps_used,
                            reason: "session already finished".to_string(),
                        });
                BisectSessionStep::Finished { outcome }
            }
            InteractivePhase::BaselineFull => match verdict {
                BisectUserVerdict::Good => self.finish(BisectOutcome::NonReproducible {
                    steps_used: self.steps_used,
                }),
                BisectUserVerdict::Indeterminate => self.finish(BisectOutcome::Inconclusive {
                    steps_used: self.steps_used,
                    reason: "baseline probe returned indeterminate".to_string(),
                }),
                BisectUserVerdict::Bad => {
                    if self.steps_used >= self.max_steps {
                        return self.finish(BisectOutcome::Inconclusive {
                            steps_used: self.steps_used,
                            reason: "max_steps exhausted before baseline empty probe".to_string(),
                        });
                    }
                    self.phase = InteractivePhase::BaselineEmpty;
                    BisectSessionStep::PendingProbe {
                        candidate_ids: Vec::new(),
                        step_number: self.steps_used + 1,
                        side_effects_disabled: true,
                    }
                }
            },
            InteractivePhase::BaselineEmpty => match verdict {
                BisectUserVerdict::Bad => self.finish(BisectOutcome::Inconclusive {
                    steps_used: self.steps_used,
                    reason: "fault reproduces with zero extensions enabled (host fault)"
                        .to_string(),
                }),
                BisectUserVerdict::Indeterminate => self.finish(BisectOutcome::Inconclusive {
                    steps_used: self.steps_used,
                    reason: "empty baseline probe returned indeterminate".to_string(),
                }),
                BisectUserVerdict::Good => self.advance_to_split_or_isolate(),
            },
            InteractivePhase::LeftHalf => match verdict {
                BisectUserVerdict::Bad => {
                    let mid = self.active.len() / 2;
                    self.active.truncate(mid);
                    self.advance_to_split_or_isolate()
                }
                BisectUserVerdict::Indeterminate => self.finish(BisectOutcome::Inconclusive {
                    steps_used: self.steps_used,
                    reason: "left-half probe returned indeterminate".to_string(),
                }),
                BisectUserVerdict::Good => {
                    if self.steps_used >= self.max_steps {
                        return self.finish(BisectOutcome::Inconclusive {
                            steps_used: self.steps_used,
                            reason: format!("max_steps ({}) exhausted", self.max_steps),
                        });
                    }
                    let mid = self.active.len() / 2;
                    self.phase = InteractivePhase::RightHalf;
                    BisectSessionStep::PendingProbe {
                        candidate_ids: self.active[mid..].to_vec(),
                        step_number: self.steps_used + 1,
                        side_effects_disabled: true,
                    }
                }
            },
            InteractivePhase::RightHalf => match verdict {
                BisectUserVerdict::Bad => {
                    let mid = self.active.len() / 2;
                    self.active = self.active[mid..].to_vec();
                    self.advance_to_split_or_isolate()
                }
                BisectUserVerdict::Indeterminate => self.finish(BisectOutcome::Inconclusive {
                    steps_used: self.steps_used,
                    reason: "right-half probe returned indeterminate".to_string(),
                }),
                BisectUserVerdict::Good => self.finish(BisectOutcome::MultiExtensionInteraction {
                    steps_used: self.steps_used,
                    remaining_candidates: self.active.clone(),
                }),
            },
        }
    }

    fn advance_to_split_or_isolate(&mut self) -> BisectSessionStep {
        if self.active.len() <= 1 {
            let culprit = self.active.first().cloned().unwrap_or_default();
            return self.finish(BisectOutcome::Isolated {
                culprit_id: culprit,
                steps_used: self.steps_used,
            });
        }
        if self.steps_used >= self.max_steps {
            return self.finish(BisectOutcome::Inconclusive {
                steps_used: self.steps_used,
                reason: format!(
                    "max_steps ({}) exhausted with {} candidates remaining",
                    self.max_steps,
                    self.active.len()
                ),
            });
        }
        let mid = self.active.len() / 2;
        self.phase = InteractivePhase::LeftHalf;
        BisectSessionStep::PendingProbe {
            candidate_ids: self.active[..mid].to_vec(),
            step_number: self.steps_used + 1,
            side_effects_disabled: true,
        }
    }

    fn finish(&mut self, outcome: BisectOutcome) -> BisectSessionStep {
        self.phase = InteractivePhase::Done;
        self.finished_outcome = Some(outcome.clone());
        BisectSessionStep::Finished { outcome }
    }
}
