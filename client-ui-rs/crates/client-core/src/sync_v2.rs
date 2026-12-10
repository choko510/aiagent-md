//! Sync v2: DesiredConfig vs AppliedConfig reconciliation, visual/layout-only
//! DeviceOverrides, monotonic revocation fence + tombstones, and LogoutPurgeReport.

use crate::capability_engine::{ActionEngine, EventBusV2, ExtensionKvStore};
use crate::extension_host::ExtensionHost;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::fmt;

/// Forbidden key substrings in `DeviceOverrides` — device overrides may ONLY adjust
/// visual/layout ergonomics and must NEVER weaken permissions, approvals, or policy.
const FORBIDDEN_OVERRIDE_KEYWORDS: &[&str] = &[
    "permission",
    "capability",
    "policy",
    "approval",
    "revocation",
    "security",
    "auth",
    "protected",
    "trusted_shell",
    "wasm",
    "csp",
    "quarantine",
    "bypass",
];

/// Visual/layout-only per-device overrides.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeviceOverrides {
    pub density_scale: Option<f32>,
    pub font_scale: Option<f32>,
    pub reduced_motion: Option<bool>,
    pub high_contrast: Option<bool>,
    pub compact_toolbar: Option<bool>,
    /// Extra layout hints (strictly validated against forbidden permission/policy keys).
    #[serde(default)]
    pub layout_hints: BTreeMap<String, String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SyncV2Error {
    ForbiddenDeviceOverride { key: String },
    InvalidOverrideScale { field: String },
    StaleRevocationEpoch { desired: u64, min_required: u64 },
    RevokedReleaseBlocked { release_id: String },
    RevokedArtifactHashBlocked { sha256: String },
    InvalidSnapshotSha256,
}

impl fmt::Display for SyncV2Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::ForbiddenDeviceOverride { key } => {
                write!(
                    f,
                    "device override key '{key}' is forbidden (visual/layout only)"
                )
            }
            Self::InvalidOverrideScale { field } => {
                write!(
                    f,
                    "device override '{field}' must be finite and within safe bounds"
                )
            }
            Self::StaleRevocationEpoch {
                desired,
                min_required,
            } => {
                write!(
                    f,
                    "desired revocation_epoch {desired} is older than tombstone floor {min_required}"
                )
            }
            Self::RevokedReleaseBlocked { release_id } => {
                write!(
                    f,
                    "snapshot references tombstoned revoked release '{release_id}'"
                )
            }
            Self::RevokedArtifactHashBlocked { sha256 } => {
                write!(
                    f,
                    "snapshot references tombstoned artifact sha256 '{sha256}'"
                )
            }
            Self::InvalidSnapshotSha256 => {
                f.write_str("snapshot_sha256 must be a 64-character lowercase hex string")
            }
        }
    }
}

impl std::error::Error for SyncV2Error {}

impl DeviceOverrides {
    pub fn validate(&self) -> Result<(), SyncV2Error> {
        if let Some(d) = self.density_scale
            && (!d.is_finite() || !(0.75..=1.5).contains(&d))
        {
            return Err(SyncV2Error::InvalidOverrideScale {
                field: "densityScale".to_string(),
            });
        }
        if let Some(fs) = self.font_scale
            && (!fs.is_finite() || !(0.75..=2.0).contains(&fs))
        {
            return Err(SyncV2Error::InvalidOverrideScale {
                field: "fontScale".to_string(),
            });
        }
        for key in self.layout_hints.keys() {
            let lower = key.to_ascii_lowercase();
            if FORBIDDEN_OVERRIDE_KEYWORDS
                .iter()
                .any(|bad| lower.contains(bad))
            {
                return Err(SyncV2Error::ForbiddenDeviceOverride { key: key.clone() });
            }
        }
        Ok(())
    }
}

/// Desired whole-configuration snapshot pushed from backend (`ui_config_snapshots`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DesiredConfig {
    pub config_revision: u64,
    pub revocation_epoch: u64,
    pub snapshot_id: String,
    pub snapshot_sha256: String,
    pub active_release_ids: Vec<String>,
    pub active_release_hashes: Vec<String>,
    #[serde(default)]
    pub newly_revoked_release_ids: Vec<String>,
    #[serde(default)]
    pub newly_revoked_hashes: Vec<String>,
}

/// Last applied whole-configuration state on the local device (`ui_device_sync_state`).
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AppliedConfig {
    pub config_revision: u64,
    pub revocation_epoch: u64,
    pub snapshot_id: Option<String>,
    pub snapshot_sha256: Option<String>,
    pub safe_mode_active: bool,
    pub device_overrides: DeviceOverrides,
}

/// Persistent revocation tombstone ledger retained across logout (scoped by `(canonical_origin, principal_hash)`,
/// zero PII or secrets) so offline re-login can never resurrect a revoked release.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RevocationTombstoneStore {
    pub canonical_origin: String,
    pub principal_hash: String,
    pub min_revocation_epoch: u64,
    pub revoked_release_ids: BTreeSet<String>,
    pub revoked_artifact_hashes: BTreeSet<String>,
}

impl RevocationTombstoneStore {
    pub fn new(canonical_origin: impl Into<String>, principal_hash: impl Into<String>) -> Self {
        Self {
            canonical_origin: canonical_origin.into(),
            principal_hash: principal_hash.into(),
            min_revocation_epoch: 0,
            revoked_release_ids: BTreeSet::new(),
            revoked_artifact_hashes: BTreeSet::new(),
        }
    }

    pub fn record_revocation(
        &mut self,
        release_id: impl Into<String>,
        artifact_sha256: impl Into<String>,
        revocation_epoch: u64,
    ) {
        self.revoked_release_ids.insert(release_id.into());
        self.revoked_artifact_hashes.insert(artifact_sha256.into());
        if revocation_epoch > self.min_revocation_epoch {
            self.min_revocation_epoch = revocation_epoch;
        }
    }

    pub fn is_revoked(&self, release_id: &str, artifact_sha256: &str) -> bool {
        self.revoked_release_ids.contains(release_id)
            || self.revoked_artifact_hashes.contains(artifact_sha256)
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct LogoutPurgeReport {
    pub purged_host_items: usize,
    pub purged_pending_intents: usize,
    pub purged_event_bus_items: usize,
    pub purged_kv_entries: usize,
    pub applied_config_reset: bool,
    pub tombstones_retained: usize,
    pub min_revocation_epoch_retained: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SyncReconcileOutcome {
    UpToDate,
    Applied {
        config_revision: u64,
        revocation_epoch: u64,
    },
}

/// Manages Desired vs Applied configuration sync with revocation fencing and logout purge.
#[derive(Debug, Clone)]
pub struct SyncEngineV2 {
    pub applied: AppliedConfig,
    pub tombstones: RevocationTombstoneStore,
}

impl SyncEngineV2 {
    pub fn new(canonical_origin: impl Into<String>, principal_hash: impl Into<String>) -> Self {
        Self {
            applied: AppliedConfig::default(),
            tombstones: RevocationTombstoneStore::new(canonical_origin, principal_hash),
        }
    }

    /// Updates visual/layout-only device overrides, rejecting any permission or policy key.
    pub fn set_device_overrides(&mut self, overrides: DeviceOverrides) -> Result<(), SyncV2Error> {
        overrides.validate()?;
        self.applied.device_overrides = overrides;
        Ok(())
    }

    /// Reconciles `DesiredConfig` against `AppliedConfig` under strict revocation fencing.
    pub fn reconcile(
        &mut self,
        desired: &DesiredConfig,
    ) -> Result<SyncReconcileOutcome, SyncV2Error> {
        if desired.snapshot_sha256.len() != 64
            || !desired
                .snapshot_sha256
                .bytes()
                .all(|b| b.is_ascii_hexdigit())
        {
            return Err(SyncV2Error::InvalidSnapshotSha256);
        }

        // First ingest any newly announced revocations into the tombstone store.
        for rid in &desired.newly_revoked_release_ids {
            self.tombstones.revoked_release_ids.insert(rid.clone());
        }
        for hash in &desired.newly_revoked_hashes {
            self.tombstones.revoked_artifact_hashes.insert(hash.clone());
        }

        // Enforce monotonic revocation epoch fence.
        let floor = self
            .tombstones
            .min_revocation_epoch
            .max(self.applied.revocation_epoch);
        if desired.revocation_epoch < floor {
            return Err(SyncV2Error::StaleRevocationEpoch {
                desired: desired.revocation_epoch,
                min_required: floor,
            });
        }

        // Block any snapshot referencing a tombstoned release ID or artifact hash.
        for rid in &desired.active_release_ids {
            if self.tombstones.revoked_release_ids.contains(rid) {
                return Err(SyncV2Error::RevokedReleaseBlocked {
                    release_id: rid.clone(),
                });
            }
        }
        for hash in &desired.active_release_hashes {
            if self.tombstones.revoked_artifact_hashes.contains(hash) {
                return Err(SyncV2Error::RevokedArtifactHashBlocked {
                    sha256: hash.clone(),
                });
            }
        }

        if desired.config_revision == self.applied.config_revision
            && desired.revocation_epoch == self.applied.revocation_epoch
            && self.applied.snapshot_sha256.as_deref() == Some(desired.snapshot_sha256.as_str())
        {
            return Ok(SyncReconcileOutcome::UpToDate);
        }

        self.applied.config_revision = desired.config_revision;
        self.applied.revocation_epoch = desired.revocation_epoch;
        self.applied.snapshot_id = Some(desired.snapshot_id.clone());
        self.applied.snapshot_sha256 = Some(desired.snapshot_sha256.clone());
        if desired.revocation_epoch > self.tombstones.min_revocation_epoch {
            self.tombstones.min_revocation_epoch = desired.revocation_epoch;
        }

        Ok(SyncReconcileOutcome::Applied {
            config_revision: desired.config_revision,
            revocation_epoch: desired.revocation_epoch,
        })
    }

    /// Executes the Threat Model §3 Logout / Account-Switch / 401 Purge Matrix:
    /// purges host state, pending intents, event bus queues/dedup, KV caches, and applied config,
    /// while strictly retaining `RevocationTombstoneStore` so offline re-login cannot resurrect
    /// a revoked release.
    pub fn logout_and_purge(
        &mut self,
        host: &mut ExtensionHost,
        actions: &mut ActionEngine,
        event_bus: &mut EventBusV2,
        kv_store: &mut ExtensionKvStore,
    ) -> LogoutPurgeReport {
        let purged_host_items = host.purge_on_logout();
        let purged_pending_intents = actions.purge_on_logout();
        let purged_event_bus_items = event_bus.purge_on_logout();
        let purged_kv_entries = kv_store.purge_on_logout();

        self.applied = AppliedConfig::default();

        LogoutPurgeReport {
            purged_host_items,
            purged_pending_intents,
            purged_event_bus_items,
            purged_kv_entries,
            applied_config_reset: true,
            tombstones_retained: self.tombstones.revoked_release_ids.len()
                + self.tombstones.revoked_artifact_hashes.len(),
            min_revocation_epoch_retained: self.tombstones.min_revocation_epoch,
        }
    }
}
