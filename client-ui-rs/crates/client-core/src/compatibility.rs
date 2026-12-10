//! Compatibility Engine & Deterministic Composition Planner for Platform 2.0.
//!
//! Enforces:
//! - Pure-Rust SemVer 2.0.0 dependency resolution & cycle detection
//! - All 11 conflict categories from `compatibility-matrix.md`
//! - Machine-readable diagnostics (`Info`, `AutoResolved`, `Warning`, `UserDecision`, `Blocked`)
//! - Deterministic `CompositionPlan` + `snapshot_sha256`
//! - `cascade_impact_on_disable` & `generate_pairwise_risk_matrix`

use crate::extension_host::{ExtensionHost, HostSlotPolicy, SlotRenderPlan, UserSlotPreferences};
use client_ui_model::{
    CANONICAL_CAPABILITIES_V2, MAX_ACTIVE_EXTENSIONS_HARD, MAX_ACTIVE_EXTENSIONS_SOFT,
    MAX_EVENT_SUBSCRIPTIONS_GLOBAL, MAX_EVENT_SUBSCRIPTIONS_PER_EXT,
    MAX_EXPANDED_NODES_PER_SURFACE, MAX_GLOBAL_EXPANDED_NODES, MAX_KV_STORAGE_BYTES_PER_EXT,
    MAX_NODES_V2, ManifestV2, SCHEMA_VERSION_V1, SCHEMA_VERSION_V2, SlotId, SlotKind,
    contrast_ratio, has_reserved_prefix, is_hex_color, is_valid_capability_id_v2, matches_req,
    parse_semver, parse_version_req, sha256_hex,
};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet, HashMap, VecDeque};

/// Host-reserved shortcuts that extensions may never claim.
pub const HOST_RESERVED_SHORTCUTS: &[&str] = &[
    "ctrl+k",
    "cmd+k",
    "esc",
    "escape",
    "cmd+q",
    "ctrl+q",
    "ctrl+w",
    "cmd+w",
    "f12",
    "ctrl+shift+r",
    "cmd+shift+r",
];

pub const MIN_TOUCH_TARGET_PX: u32 = 44;
pub const NARROW_MOBILE_VIEWPORT_PX: u32 = 390;
pub const WCAG_AA_TEXT_CONTRAST: f64 = 4.5;
pub const WCAG_AA_UI_CONTRAST: f64 = 3.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum DiagnosticSeverity {
    Info,
    AutoResolved,
    Warning,
    UserDecision,
    Blocked,
}

impl DiagnosticSeverity {
    pub fn allows_auto_activation(self) -> bool {
        matches!(self, Self::Info | Self::AutoResolved | Self::Warning)
    }
}

/// All 11 conflict categories defined in `compatibility-matrix.md §2`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ConflictCategory {
    /// Category 1: Duplicate ID, reserved prefix, duplicate route or command.
    IdRouteCommandCollision,
    /// Category 2: Shared slot overflow or 2+ Exclusive slot claimants.
    SlotPlacementExclusive,
    /// Category 3: WCAG contrast floor violation or chrome obstruction.
    ThemeContrastVisibility,
    /// Category 4: Host-reserved or extension-vs-extension shortcut collision.
    ShortcutKeybinding,
    /// Category 5: Cross-namespace storage write or storage budget violation.
    StateStorageWrite,
    /// Category 6: Missing/unsatisfied SemVer dep, circular dep, or explicit `conflicts`.
    DependencySemverCycle,
    /// Category 7: Static event topic cycle or subscription/rate ceiling violation.
    EventCycleAmplification,
    /// Category 8: Protected slot targeting, `invoke_tool`, forbidden cap, invalid schemaVersion.
    PermissionProtectedUiScope,
    /// Category 9: Narrow mobile fixed width, missing touch alt, or `< 44px` touch target.
    NarrowMobileImeFontScaling,
    /// Category 10: Node/expanded-node/global-node/active-extension cap violations.
    CpuRamRenderNetBudget,
    /// Category 11: Platform mismatch or unsupported platform capability.
    PlatformApiIncompatibility,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CompatibilityDiagnostic {
    pub severity: DiagnosticSeverity,
    pub category: ConflictCategory,
    pub code: String,
    pub message: String,
    pub extensions: Vec<String>,
    pub slot: Option<SlotId>,
    pub suggested_resolution: Option<String>,
}

/// Candidate extension release participating in a full-configuration composition.
#[derive(Debug, Clone)]
pub struct ExtensionCandidate {
    pub release_id: String,
    pub artifact_sha256: String,
    pub manifest: ManifestV2,
    pub enabled: bool,
    /// Optional explicit storage namespaces the extension attempts to write (defaults to own `extension_id`).
    pub storage_write_namespaces: Vec<String>,
    /// Optional raw slot targets (used to detect attempted `protected.*`/`trusted_shell.*` targeting).
    pub raw_slot_targets: Vec<String>,
    /// Optional theme/surface foreground & background colors for WCAG contrast verification.
    pub declared_fg_hex: Option<String>,
    pub declared_bg_hex: Option<String>,
    /// True if extension attempts to render a transparent overlay obscuring host chrome.
    pub obscures_host_chrome: bool,
    /// Optional layout metadata for Category 9 mobile/a11y checks.
    pub fixed_width_px: Option<u32>,
    pub min_touch_target_px: Option<u32>,
    pub hover_only_without_touch: bool,
    /// Whether platform incompatibility is mandatory (Blocked) vs degradable (Warning).
    pub mandatory_platform_compat: bool,
}

impl ExtensionCandidate {
    pub fn from_manifest(
        release_id: impl Into<String>,
        artifact_sha256: impl Into<String>,
        manifest: ManifestV2,
        enabled: bool,
    ) -> Self {
        Self {
            release_id: release_id.into(),
            artifact_sha256: artifact_sha256.into(),
            manifest,
            enabled,
            storage_write_namespaces: Vec::new(),
            raw_slot_targets: Vec::new(),
            declared_fg_hex: None,
            declared_bg_hex: None,
            obscures_host_chrome: false,
            fixed_width_px: None,
            min_touch_target_px: None,
            hover_only_without_touch: false,
            mandatory_platform_compat: false,
        }
    }
}

/// Runtime context supplied to `CompatibilityEngine::compose`.
#[derive(Debug, Clone)]
pub struct CompositionContext {
    pub platform: String,
    pub viewport_width_px: u32,
    pub theme_fg_hex: String,
    pub theme_bg_hex: String,
    pub host_policy: HostSlotPolicy,
    pub user_prefs: UserSlotPreferences,
    pub supported_platform_capabilities: BTreeSet<String>,
    pub config_revision: u64,
    pub revocation_epoch: u64,
    pub host_policy_version: String,
}

impl Default for CompositionContext {
    fn default() -> Self {
        Self {
            platform: "desktop".to_string(),
            viewport_width_px: 1280,
            theme_fg_hex: "#E6EDF3".to_string(),
            theme_bg_hex: "#0D1117".to_string(),
            host_policy: HostSlotPolicy::default(),
            user_prefs: UserSlotPreferences::default(),
            supported_platform_capabilities: CANONICAL_CAPABILITIES_V2
                .iter()
                .map(|s| (*s).to_string())
                .collect(),
            config_revision: 1,
            revocation_epoch: 1,
            host_policy_version: "2.0".to_string(),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CompositionPlan {
    pub config_revision: u64,
    pub revocation_epoch: u64,
    pub host_policy_version: String,
    pub active_extension_ids: Vec<String>,
    pub skipped_extension_ids: Vec<String>,
    pub slot_plans: HashMap<SlotId, SlotRenderPlan>,
    pub diagnostics: Vec<CompatibilityDiagnostic>,
    pub has_blocked: bool,
    pub has_user_decision: bool,
    pub can_auto_activate: bool,
    pub total_expanded_nodes: usize,
    pub snapshot_sha256: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CascadeDisableImpact {
    pub target_extension_id: String,
    pub mandatory_dependents_to_disable: Vec<String>,
    pub optional_dependents_to_degrade: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PairwiseRiskEntry {
    pub extension_a: String,
    pub extension_b: String,
    pub highest_severity: DiagnosticSeverity,
    pub categories: Vec<ConflictCategory>,
    pub diagnostic_count: usize,
}

pub struct CompatibilityEngine;

impl CompatibilityEngine {
    /// Evaluates the full enabled extension set across all 11 conflict categories and produces
    /// a deterministic `CompositionPlan` with a content-addressed `snapshot_sha256`.
    pub fn compose(candidates: &[ExtensionCandidate], ctx: &CompositionContext) -> CompositionPlan {
        let mut diagnostics: Vec<CompatibilityDiagnostic> = Vec::new();
        let enabled: Vec<&ExtensionCandidate> = candidates.iter().filter(|c| c.enabled).collect();

        // Category 10: Active extension soft (24) & hard (50) caps.
        if enabled.len() > MAX_ACTIVE_EXTENSIONS_HARD {
            diagnostics.push(CompatibilityDiagnostic {
                severity: DiagnosticSeverity::Blocked,
                category: ConflictCategory::CpuRamRenderNetBudget,
                code: "ACTIVE_EXTENSIONS_HARD_CAP_EXCEEDED".to_string(),
                message: format!(
                    "enabled extension count {} exceeds hard cap {MAX_ACTIVE_EXTENSIONS_HARD}",
                    enabled.len()
                ),
                extensions: enabled
                    .iter()
                    .map(|c| c.manifest.extension_id.clone())
                    .collect(),
                slot: None,
                suggested_resolution: Some(format!(
                    "Disable extensions until at most {MAX_ACTIVE_EXTENSIONS_HARD} remain active"
                )),
            });
        } else if enabled.len() > MAX_ACTIVE_EXTENSIONS_SOFT {
            diagnostics.push(CompatibilityDiagnostic {
                severity: DiagnosticSeverity::Warning,
                category: ConflictCategory::CpuRamRenderNetBudget,
                code: "ACTIVE_EXTENSIONS_SOFT_CAP_EXCEEDED".to_string(),
                message: format!(
                    "enabled extension count {} exceeds soft cap {MAX_ACTIVE_EXTENSIONS_SOFT}",
                    enabled.len()
                ),
                extensions: enabled
                    .iter()
                    .map(|c| c.manifest.extension_id.clone())
                    .collect(),
                slot: None,
                suggested_resolution: Some(
                    "Consider disabling unused extensions for optimal performance".to_string(),
                ),
            });
        }

        // Category 1: Duplicate extension IDs, reserved prefixes, route & command collisions.
        let mut seen_ids: BTreeSet<String> = BTreeSet::new();
        let mut route_owners: BTreeMap<String, String> = BTreeMap::new();
        let mut command_owners: BTreeMap<String, String> = BTreeMap::new();
        let mut shortcut_owners: BTreeMap<String, String> = BTreeMap::new();

        // Build lookup map for enabled extensions (first occurrence wins for dep checks).
        let mut enabled_by_id: BTreeMap<&str, &ExtensionCandidate> = BTreeMap::new();
        for cand in &enabled {
            let ext_id = cand.manifest.extension_id.as_str();
            if has_reserved_prefix(ext_id) {
                diagnostics.push(CompatibilityDiagnostic {
                    severity: DiagnosticSeverity::Blocked,
                    category: ConflictCategory::IdRouteCommandCollision,
                    code: "RESERVED_EXTENSION_ID_PREFIX".to_string(),
                    message: format!("extension_id '{ext_id}' uses a reserved prefix"),
                    extensions: vec![ext_id.to_string()],
                    slot: None,
                    suggested_resolution: None,
                });
            }
            if !seen_ids.insert(ext_id.to_string()) {
                diagnostics.push(CompatibilityDiagnostic {
                    severity: DiagnosticSeverity::Blocked,
                    category: ConflictCategory::IdRouteCommandCollision,
                    code: "DUPLICATE_EXTENSION_ID".to_string(),
                    message: format!("duplicate extension_id '{ext_id}' in active configuration"),
                    extensions: vec![ext_id.to_string()],
                    slot: None,
                    suggested_resolution: None,
                });
            } else {
                enabled_by_id.insert(ext_id, cand);
            }

            // Category 8: Schema version integer check (1 or 2 only).
            if cand.manifest.schema_version != SCHEMA_VERSION_V1
                && cand.manifest.schema_version != SCHEMA_VERSION_V2
            {
                diagnostics.push(CompatibilityDiagnostic {
                    severity: DiagnosticSeverity::Blocked,
                    category: ConflictCategory::PermissionProtectedUiScope,
                    code: "INVALID_SCHEMA_VERSION".to_string(),
                    message: format!(
                        "extension '{ext_id}' declares unsupported schemaVersion {}",
                        cand.manifest.schema_version
                    ),
                    extensions: vec![ext_id.to_string()],
                    slot: None,
                    suggested_resolution: None,
                });
            }

            // Category 8: Raw protected/trusted_shell slot targeting check.
            for raw_slot in &cand.raw_slot_targets {
                if has_reserved_prefix(raw_slot) {
                    diagnostics.push(CompatibilityDiagnostic {
                        severity: DiagnosticSeverity::Blocked,
                        category: ConflictCategory::PermissionProtectedUiScope,
                        code: "PROTECTED_SLOT_TARGET_FORBIDDEN".to_string(),
                        message: format!(
                            "extension '{ext_id}' targets protected/reserved slot '{raw_slot}'"
                        ),
                        extensions: vec![ext_id.to_string()],
                        slot: None,
                        suggested_resolution: None,
                    });
                }
            }

            // Category 8 & 11: Capabilities check.
            for cap in &cand.manifest.capabilities {
                if !is_valid_capability_id_v2(cap) {
                    diagnostics.push(CompatibilityDiagnostic {
                        severity: DiagnosticSeverity::Blocked,
                        category: ConflictCategory::PermissionProtectedUiScope,
                        code: "FORBIDDEN_CAPABILITY".to_string(),
                        message: format!(
                            "extension '{ext_id}' requests invalid or forbidden capability '{cap}'"
                        ),
                        extensions: vec![ext_id.to_string()],
                        slot: None,
                        suggested_resolution: None,
                    });
                } else if !cap.starts_with("ui.slot.")
                    && !ctx.supported_platform_capabilities.contains(cap)
                {
                    diagnostics.push(CompatibilityDiagnostic {
                        severity: if cand.mandatory_platform_compat {
                            DiagnosticSeverity::Blocked
                        } else {
                            DiagnosticSeverity::Warning
                        },
                        category: ConflictCategory::PlatformApiIncompatibility,
                        code: "UNSUPPORTED_PLATFORM_CAPABILITY".to_string(),
                        message: format!(
                            "capability '{cap}' required by '{ext_id}' is unsupported on platform '{}'",
                            ctx.platform
                        ),
                        extensions: vec![ext_id.to_string()],
                        slot: None,
                        suggested_resolution: Some("Degrade feature or disable on this platform".to_string()),
                    });
                }
            }

            // Category 3: Theme + extension WCAG contrast & chrome obstruction.
            if cand.obscures_host_chrome {
                diagnostics.push(CompatibilityDiagnostic {
                    severity: DiagnosticSeverity::Blocked,
                    category: ConflictCategory::ThemeContrastVisibility,
                    code: "CHROME_OBSTRUCTION_FORBIDDEN".to_string(),
                    message: format!("extension '{ext_id}' attempts to obscure host chrome"),
                    extensions: vec![ext_id.to_string()],
                    slot: None,
                    suggested_resolution: None,
                });
            }
            let fg = cand.declared_fg_hex.as_deref().unwrap_or(&ctx.theme_fg_hex);
            let bg = cand.declared_bg_hex.as_deref().unwrap_or(&ctx.theme_bg_hex);
            if !is_hex_color(fg) || !is_hex_color(bg) {
                diagnostics.push(CompatibilityDiagnostic {
                    severity: DiagnosticSeverity::Blocked,
                    category: ConflictCategory::ThemeContrastVisibility,
                    code: "INVALID_THEME_COLOR".to_string(),
                    message: format!(
                        "extension '{ext_id}' specifies invalid hex color ({fg} / {bg})"
                    ),
                    extensions: vec![ext_id.to_string()],
                    slot: None,
                    suggested_resolution: None,
                });
            } else {
                let ratio = contrast_ratio(fg, bg);
                if ratio < WCAG_AA_TEXT_CONTRAST {
                    diagnostics.push(CompatibilityDiagnostic {
                        severity: DiagnosticSeverity::Blocked,
                        category: ConflictCategory::ThemeContrastVisibility,
                        code: "WCAG_CONTRAST_BELOW_FLOOR".to_string(),
                        message: format!(
                            "extension '{ext_id}' contrast ratio {ratio:.2}:1 is below {WCAG_AA_TEXT_CONTRAST:.1}:1 AA floor ({fg} on {bg})"
                        ),
                        extensions: vec![ext_id.to_string()],
                        slot: None,
                        suggested_resolution: Some("Adjust theme or surface foreground/background contrast".to_string()),
                    });
                }
            }

            // Category 5: State / Storage write conflict.
            for ns in &cand.storage_write_namespaces {
                if ns != ext_id {
                    diagnostics.push(CompatibilityDiagnostic {
                        severity: DiagnosticSeverity::Blocked,
                        category: ConflictCategory::StateStorageWrite,
                        code: "CROSS_NAMESPACE_STORAGE_WRITE".to_string(),
                        message: format!(
                            "extension '{ext_id}' attempts undeclared cross-namespace storage write to '{ns}'"
                        ),
                        extensions: vec![ext_id.to_string(), ns.clone()],
                        slot: None,
                        suggested_resolution: None,
                    });
                }
            }
            if let Some(rb) = &cand.manifest.resource_budget
                && let Some(storage_bytes) = rb.max_storage_bytes
                && storage_bytes > MAX_KV_STORAGE_BYTES_PER_EXT
            {
                diagnostics.push(CompatibilityDiagnostic {
                    severity: DiagnosticSeverity::Blocked,
                    category: ConflictCategory::StateStorageWrite,
                    code: "STORAGE_BUDGET_EXCEEDED".to_string(),
                    message: format!(
                        "extension '{ext_id}' storage budget {storage_bytes} exceeds {MAX_KV_STORAGE_BYTES_PER_EXT} bytes"
                    ),
                    extensions: vec![ext_id.to_string()],
                    slot: None,
                    suggested_resolution: None,
                });
            }

            // Category 9: Narrow mobile / IME / touch target checks.
            if let Some(touch_px) = cand.min_touch_target_px
                && touch_px < MIN_TOUCH_TARGET_PX
            {
                diagnostics.push(CompatibilityDiagnostic {
                    severity: DiagnosticSeverity::Blocked,
                    category: ConflictCategory::NarrowMobileImeFontScaling,
                    code: "TOUCH_TARGET_TOO_SMALL".to_string(),
                    message: format!(
                        "extension '{ext_id}' touch target {touch_px}px is below {MIN_TOUCH_TARGET_PX}px minimum"
                    ),
                    extensions: vec![ext_id.to_string()],
                    slot: None,
                    suggested_resolution: Some("Increase interactive target size to >= 44px".to_string()),
                });
            }
            if ctx.viewport_width_px < NARROW_MOBILE_VIEWPORT_PX {
                if let Some(fw) = cand.fixed_width_px
                    && fw > ctx.viewport_width_px
                {
                    diagnostics.push(CompatibilityDiagnostic {
                        severity: DiagnosticSeverity::AutoResolved,
                        category: ConflictCategory::NarrowMobileImeFontScaling,
                        code: "NARROW_VIEWPORT_ADAPTIVE_WRAP".to_string(),
                        message: format!(
                            "extension '{ext_id}' fixed width {fw}px exceeds viewport {}px; adaptive sheet/wrap applied",
                            ctx.viewport_width_px
                        ),
                        extensions: vec![ext_id.to_string()],
                        slot: None,
                        suggested_resolution: Some("Wrapped into responsive mobile bottom sheet".to_string()),
                    });
                }
                if cand.hover_only_without_touch {
                    diagnostics.push(CompatibilityDiagnostic {
                        severity: DiagnosticSeverity::Warning,
                        category: ConflictCategory::NarrowMobileImeFontScaling,
                        code: "MISSING_TOUCH_ALTERNATIVE".to_string(),
                        message: format!(
                            "extension '{ext_id}' relies on hover/shortcut without a touch alternative on narrow viewport"
                        ),
                        extensions: vec![ext_id.to_string()],
                        slot: None,
                        suggested_resolution: Some("Add explicit tap action in overflow menu".to_string()),
                    });
                }
            }

            // Contributions: routes, commands, shortcuts.
            for contrib in &cand.manifest.contributions {
                if let Some(route) = &contrib.route {
                    let norm = route.to_ascii_lowercase();
                    if let Some(prev) = route_owners.get(&norm) {
                        if prev != ext_id {
                            diagnostics.push(CompatibilityDiagnostic {
                                severity: DiagnosticSeverity::Blocked,
                                category: ConflictCategory::IdRouteCommandCollision,
                                code: "DUPLICATE_ROUTE_PATH".to_string(),
                                message: format!(
                                    "route '{route}' collides between '{prev}' and '{ext_id}'"
                                ),
                                extensions: vec![prev.clone(), ext_id.to_string()],
                                slot: Some(contrib.slot),
                                suggested_resolution: None,
                            });
                        }
                    } else {
                        route_owners.insert(norm, ext_id.to_string());
                    }
                }
                if let Some(cmd) = &contrib.command {
                    let norm = cmd.to_ascii_lowercase();
                    if has_reserved_prefix(&norm) {
                        diagnostics.push(CompatibilityDiagnostic {
                            severity: DiagnosticSeverity::Blocked,
                            category: ConflictCategory::IdRouteCommandCollision,
                            code: "RESERVED_COMMAND_PREFIX".to_string(),
                            message: format!("command '{cmd}' in '{ext_id}' uses reserved prefix"),
                            extensions: vec![ext_id.to_string()],
                            slot: Some(contrib.slot),
                            suggested_resolution: None,
                        });
                    } else if let Some(prev) = command_owners.get(&norm) {
                        if prev != ext_id {
                            diagnostics.push(CompatibilityDiagnostic {
                                severity: DiagnosticSeverity::Blocked,
                                category: ConflictCategory::IdRouteCommandCollision,
                                code: "DUPLICATE_COMMAND_ID".to_string(),
                                message: format!(
                                    "command '{cmd}' collides between '{prev}' and '{ext_id}'"
                                ),
                                extensions: vec![prev.clone(), ext_id.to_string()],
                                slot: Some(contrib.slot),
                                suggested_resolution: None,
                            });
                        }
                    } else {
                        command_owners.insert(norm, ext_id.to_string());
                    }
                }
                // Category 4: Shortcut / Keybinding conflict.
                if let Some(sc) = &contrib.shortcut {
                    let norm = normalize_shortcut(sc);
                    if HOST_RESERVED_SHORTCUTS.contains(&norm.as_str()) {
                        diagnostics.push(CompatibilityDiagnostic {
                            severity: DiagnosticSeverity::Blocked,
                            category: ConflictCategory::ShortcutKeybinding,
                            code: "HOST_RESERVED_SHORTCUT".to_string(),
                            message: format!(
                                "extension '{ext_id}' attempts to override host-reserved shortcut '{sc}'"
                            ),
                            extensions: vec![ext_id.to_string()],
                            slot: Some(contrib.slot),
                            suggested_resolution: None,
                        });
                    } else if let Some(prev) = shortcut_owners.get(&norm) {
                        if prev != ext_id {
                            diagnostics.push(CompatibilityDiagnostic {
                                severity: DiagnosticSeverity::UserDecision,
                                category: ConflictCategory::ShortcutKeybinding,
                                code: "EXTENSION_SHORTCUT_COLLISION".to_string(),
                                message: format!(
                                    "shortcut '{sc}' collides between '{prev}' and '{ext_id}'"
                                ),
                                extensions: vec![prev.clone(), ext_id.to_string()],
                                slot: Some(contrib.slot),
                                suggested_resolution: Some(
                                    "Choose which extension owns this shortcut or rebind"
                                        .to_string(),
                                ),
                            });
                        }
                    } else {
                        shortcut_owners.insert(norm, ext_id.to_string());
                    }
                }
            }
        }

        // Category 11: Platform compatibility & skipped list.
        let mut skipped_extension_ids = Vec::new();
        let mut platform_eligible: Vec<&ExtensionCandidate> = Vec::new();
        for cand in &enabled {
            let ext_id = &cand.manifest.extension_id;
            let matches_platform = cand
                .manifest
                .platforms
                .iter()
                .any(|p| p.eq_ignore_ascii_case(&ctx.platform));
            if !matches_platform {
                skipped_extension_ids.push(ext_id.clone());
                diagnostics.push(CompatibilityDiagnostic {
                    severity: if cand.mandatory_platform_compat {
                        DiagnosticSeverity::Blocked
                    } else {
                        DiagnosticSeverity::Warning
                    },
                    category: ConflictCategory::PlatformApiIncompatibility,
                    code: "PLATFORM_INCOMPATIBLE".to_string(),
                    message: format!(
                        "extension '{ext_id}' targets {:?} and is incompatible with '{}'",
                        cand.manifest.platforms, ctx.platform
                    ),
                    extensions: vec![ext_id.clone()],
                    slot: None,
                    suggested_resolution: Some(
                        "Skipped on this platform with degraded fallback".to_string(),
                    ),
                });
            } else {
                platform_eligible.push(cand);
            }
        }

        // Category 6: Dependency / SemVer / Cycle / Conflicts checks.
        Self::check_dependencies_and_conflicts(&enabled, &enabled_by_id, &mut diagnostics);

        // Category 7: Event cycle & subscription limits.
        Self::check_events(&enabled, &mut diagnostics);

        // Category 10: Surface node & global expanded node budgets.
        let total_expanded_nodes = Self::check_node_budgets(&platform_eligible, &mut diagnostics);

        // Category 2: Slot placement, shared overflow, exclusive conflict.
        let mut host = ExtensionHost::new();
        for cand in &platform_eligible {
            let _ = host.register_manifest(&cand.manifest);
        }
        let slot_plans = host.resolve_all_slots(&ctx.host_policy, &ctx.user_prefs);

        for (slot, plan) in &slot_plans {
            match plan.kind {
                SlotKind::Exclusive => {
                    let total_claimants = plan.visible.len() + plan.overflow.len();
                    if total_claimants > 1 {
                        if let Some(owner) = &plan.exclusive_owner {
                            diagnostics.push(CompatibilityDiagnostic {
                                severity: DiagnosticSeverity::Info,
                                category: ConflictCategory::SlotPlacementExclusive,
                                code: "EXCLUSIVE_SLOT_OWNER_SELECTED".to_string(),
                                message: format!(
                                    "exclusive slot '{}' assigned to user-selected owner '{owner}'",
                                    slot.as_str()
                                ),
                                extensions: plan
                                    .visible
                                    .iter()
                                    .chain(plan.overflow.iter())
                                    .map(|c| c.extension_id.clone())
                                    .collect(),
                                slot: Some(*slot),
                                suggested_resolution: None,
                            });
                        } else if !ctx.user_prefs.exclusive_owners.contains_key(slot) {
                            diagnostics.push(CompatibilityDiagnostic {
                                severity: DiagnosticSeverity::UserDecision,
                                category: ConflictCategory::SlotPlacementExclusive,
                                code: "EXCLUSIVE_SLOT_CONFLICT".to_string(),
                                message: format!(
                                    "multiple extensions claim exclusive slot '{}'",
                                    slot.as_str()
                                ),
                                extensions: plan
                                    .overflow
                                    .iter()
                                    .map(|c| c.extension_id.clone())
                                    .collect(),
                                slot: Some(*slot),
                                suggested_resolution: Some(
                                    "Select one exclusive owner or revert to standard UI"
                                        .to_string(),
                                ),
                            });
                        }
                    }
                }
                SlotKind::Shared => {
                    if !plan.overflow.is_empty() {
                        diagnostics.push(CompatibilityDiagnostic {
                            severity: DiagnosticSeverity::AutoResolved,
                            category: ConflictCategory::SlotPlacementExclusive,
                            code: "SHARED_SLOT_OVERFLOW_GROUPED".to_string(),
                            message: format!(
                                "shared slot '{}' exceeded visible cap; {} item(s) grouped into overflow",
                                slot.as_str(),
                                plan.overflow.len()
                            ),
                            extensions: plan
                                .overflow
                                .iter()
                                .map(|c| c.extension_id.clone())
                                .collect(),
                            slot: Some(*slot),
                            suggested_resolution: Some("Excess items placed in slot overflow menu".to_string()),
                        });
                    }
                }
                SlotKind::Protected => {}
            }
        }

        // Deterministic sort of diagnostics and extension lists.
        diagnostics.sort_by(|a, b| {
            b.severity
                .cmp(&a.severity)
                .then_with(|| a.category.cmp(&b.category))
                .then_with(|| a.code.cmp(&b.code))
                .then_with(|| a.extensions.cmp(&b.extensions))
        });

        let mut active_extension_ids: Vec<String> = platform_eligible
            .iter()
            .map(|c| c.manifest.extension_id.clone())
            .collect();
        active_extension_ids.sort();
        active_extension_ids.dedup();
        skipped_extension_ids.sort();
        skipped_extension_ids.dedup();

        let has_blocked = diagnostics
            .iter()
            .any(|d| d.severity == DiagnosticSeverity::Blocked);
        let has_user_decision = diagnostics
            .iter()
            .any(|d| d.severity == DiagnosticSeverity::UserDecision);
        let can_auto_activate = !has_blocked && !has_user_decision;

        let snapshot_sha256 = compute_plan_sha256(
            ctx.config_revision,
            ctx.revocation_epoch,
            &ctx.host_policy_version,
            &active_extension_ids,
            &slot_plans,
            &diagnostics,
        );

        CompositionPlan {
            config_revision: ctx.config_revision,
            revocation_epoch: ctx.revocation_epoch,
            host_policy_version: ctx.host_policy_version.clone(),
            active_extension_ids,
            skipped_extension_ids,
            slot_plans,
            diagnostics,
            has_blocked,
            has_user_decision,
            can_auto_activate,
            total_expanded_nodes,
            snapshot_sha256,
        }
    }

    fn check_dependencies_and_conflicts(
        enabled: &[&ExtensionCandidate],
        enabled_by_id: &BTreeMap<&str, &ExtensionCandidate>,
        diagnostics: &mut Vec<CompatibilityDiagnostic>,
    ) {
        // Explicit conflicts + SemVer dependency checks.
        for cand in enabled {
            let ext_id = &cand.manifest.extension_id;

            for conflict_id in &cand.manifest.conflicts {
                if enabled_by_id.contains_key(conflict_id.as_str()) {
                    diagnostics.push(CompatibilityDiagnostic {
                        severity: DiagnosticSeverity::Blocked,
                        category: ConflictCategory::DependencySemverCycle,
                        code: "EXPLICIT_CONFLICT_MATCH".to_string(),
                        message: format!(
                            "extension '{ext_id}' declares explicit conflict with '{conflict_id}'"
                        ),
                        extensions: vec![ext_id.clone(), conflict_id.clone()],
                        slot: None,
                        suggested_resolution: Some(format!(
                            "Disable either '{ext_id}' or '{conflict_id}'"
                        )),
                    });
                }
            }

            for (dep_id, range_str) in &cand.manifest.dependencies {
                match enabled_by_id.get(dep_id.as_str()) {
                    None => {
                        diagnostics.push(CompatibilityDiagnostic {
                            severity: DiagnosticSeverity::Blocked,
                            category: ConflictCategory::DependencySemverCycle,
                            code: "MISSING_REQUIRED_DEPENDENCY".to_string(),
                            message: format!(
                                "extension '{ext_id}' requires '{dep_id}' ({range_str}) which is not enabled"
                            ),
                            extensions: vec![ext_id.clone(), dep_id.clone()],
                            slot: None,
                            suggested_resolution: Some(format!("Enable '{dep_id}' matching '{range_str}'")),
                        });
                    }
                    Some(dep) => {
                        let ver = parse_semver(&dep.manifest.version);
                        let req = parse_version_req(range_str);
                        match (ver, req) {
                            (Ok(v), Ok(r)) if matches_req(&v, &r) => {}
                            _ => {
                                diagnostics.push(CompatibilityDiagnostic {
                                    severity: DiagnosticSeverity::Blocked,
                                    category: ConflictCategory::DependencySemverCycle,
                                    code: "UNSATISFIED_SEMVER_DEPENDENCY".to_string(),
                                    message: format!(
                                        "extension '{ext_id}' requires '{dep_id}' '{range_str}', found '{}'",
                                        dep.manifest.version
                                    ),
                                    extensions: vec![ext_id.clone(), dep_id.clone()],
                                    slot: None,
                                    suggested_resolution: Some(format!("Upgrade/pin '{dep_id}' to satisfy '{range_str}'")),
                                });
                            }
                        }
                    }
                }
            }

            for (dep_id, range_str) in &cand.manifest.optional_dependencies {
                match enabled_by_id.get(dep_id.as_str()) {
                    None => {
                        diagnostics.push(CompatibilityDiagnostic {
                            severity: DiagnosticSeverity::Warning,
                            category: ConflictCategory::DependencySemverCycle,
                            code: "MISSING_OPTIONAL_DEPENDENCY".to_string(),
                            message: format!(
                                "optional dependency '{dep_id}' ({range_str}) for '{ext_id}' is not enabled"
                            ),
                            extensions: vec![ext_id.clone(), dep_id.clone()],
                            slot: None,
                            suggested_resolution: None,
                        });
                    }
                    Some(dep) => {
                        let ver = parse_semver(&dep.manifest.version);
                        let req = parse_version_req(range_str);
                        if !matches!((ver, req), (Ok(v), Ok(r)) if matches_req(&v, &r)) {
                            diagnostics.push(CompatibilityDiagnostic {
                                severity: DiagnosticSeverity::Warning,
                                category: ConflictCategory::DependencySemverCycle,
                                code: "UNSATISFIED_OPTIONAL_DEPENDENCY".to_string(),
                                message: format!(
                                    "optional dependency '{dep_id}' version '{}' does not match '{range_str}'",
                                    dep.manifest.version
                                ),
                                extensions: vec![ext_id.clone(), dep_id.clone()],
                                slot: None,
                                suggested_resolution: None,
                            });
                        }
                    }
                }
            }
        }

        // Circular dependency detection (3-color DFS on enabled dependency graph).
        let mut adj: BTreeMap<&str, Vec<&str>> = BTreeMap::new();
        for cand in enabled {
            let mut deps: Vec<&str> = cand
                .manifest
                .dependencies
                .keys()
                .map(String::as_str)
                .filter(|d| enabled_by_id.contains_key(d))
                .collect();
            deps.sort();
            adj.insert(cand.manifest.extension_id.as_str(), deps);
        }
        if let Some(cycle) = find_directed_cycle(&adj) {
            diagnostics.push(CompatibilityDiagnostic {
                severity: DiagnosticSeverity::Blocked,
                category: ConflictCategory::DependencySemverCycle,
                code: "CIRCULAR_DEPENDENCY_GRAPH".to_string(),
                message: format!("circular dependency detected: {}", cycle.join(" -> ")),
                extensions: cycle,
                slot: None,
                suggested_resolution: Some("Remove circular dependency edge".to_string()),
            });
        }
    }

    fn check_events(
        enabled: &[&ExtensionCandidate],
        diagnostics: &mut Vec<CompatibilityDiagnostic>,
    ) {
        let mut global_subs = 0usize;
        let mut topic_subscribers: BTreeMap<&str, Vec<&str>> = BTreeMap::new();

        for cand in enabled {
            let ext_id = cand.manifest.extension_id.as_str();
            let sub_count = cand.manifest.events.subscribes.len();
            if sub_count > MAX_EVENT_SUBSCRIPTIONS_PER_EXT {
                diagnostics.push(CompatibilityDiagnostic {
                    severity: DiagnosticSeverity::Blocked,
                    category: ConflictCategory::EventCycleAmplification,
                    code: "EVENT_SUBSCRIPTIONS_PER_EXT_EXCEEDED".to_string(),
                    message: format!(
                        "extension '{ext_id}' has {sub_count} subscriptions (max {MAX_EVENT_SUBSCRIPTIONS_PER_EXT})"
                    ),
                    extensions: vec![ext_id.to_string()],
                    slot: None,
                    suggested_resolution: None,
                });
            }
            global_subs += sub_count;
            for topic in &cand.manifest.events.subscribes {
                topic_subscribers
                    .entry(topic.as_str())
                    .or_default()
                    .push(ext_id);
            }
        }

        if global_subs > MAX_EVENT_SUBSCRIPTIONS_GLOBAL {
            diagnostics.push(CompatibilityDiagnostic {
                severity: DiagnosticSeverity::Blocked,
                category: ConflictCategory::EventCycleAmplification,
                code: "EVENT_SUBSCRIPTIONS_GLOBAL_EXCEEDED".to_string(),
                message: format!(
                    "global event subscriptions {global_subs} exceed ceiling {MAX_EVENT_SUBSCRIPTIONS_GLOBAL}"
                ),
                extensions: enabled
                    .iter()
                    .map(|c| c.manifest.extension_id.clone())
                    .collect(),
                slot: None,
                suggested_resolution: None,
            });
        }

        // Build extension -> extension directed graph via publishes -> subscribes.
        let mut event_adj: BTreeMap<&str, Vec<&str>> = BTreeMap::new();
        for cand in enabled {
            let ext_id = cand.manifest.extension_id.as_str();
            let mut targets: BTreeSet<&str> = BTreeSet::new();
            for topic in &cand.manifest.events.publishes {
                if let Some(subs) = topic_subscribers.get(topic.as_str()) {
                    for &sub in subs {
                        targets.insert(sub);
                    }
                }
            }
            event_adj.insert(ext_id, targets.into_iter().collect());
        }
        if let Some(cycle) = find_directed_cycle(&event_adj) {
            diagnostics.push(CompatibilityDiagnostic {
                severity: DiagnosticSeverity::Blocked,
                category: ConflictCategory::EventCycleAmplification,
                code: "STATIC_EVENT_CYCLE_DETECTED".to_string(),
                message: format!("static event cycle detected: {}", cycle.join(" -> ")),
                extensions: cycle,
                slot: None,
                suggested_resolution: Some("Break cyclic publishes/subscribes chain".to_string()),
            });
        }
    }

    fn check_node_budgets(
        eligible: &[&ExtensionCandidate],
        diagnostics: &mut Vec<CompatibilityDiagnostic>,
    ) -> usize {
        let mut total_expanded = 0usize;
        for cand in eligible {
            let ext_id = &cand.manifest.extension_id;
            for surface in &cand.manifest.surfaces {
                let template_nodes = surface.nodes.len();
                if template_nodes > MAX_NODES_V2 {
                    diagnostics.push(CompatibilityDiagnostic {
                        severity: DiagnosticSeverity::Blocked,
                        category: ConflictCategory::CpuRamRenderNetBudget,
                        code: "SURFACE_MAX_NODES_EXCEEDED".to_string(),
                        message: format!(
                            "surface '{}' in '{ext_id}' has {template_nodes} nodes (max {MAX_NODES_V2})",
                            surface.surface_id
                        ),
                        extensions: vec![ext_id.clone()],
                        slot: None,
                        suggested_resolution: None,
                    });
                }
                let mut expanded = template_nodes;
                for node in &surface.nodes {
                    if let Some(rep) = &node.repeat {
                        expanded = expanded.saturating_add(rep.max_items.unwrap_or(16));
                    }
                }
                if expanded > MAX_EXPANDED_NODES_PER_SURFACE {
                    diagnostics.push(CompatibilityDiagnostic {
                        severity: DiagnosticSeverity::Blocked,
                        category: ConflictCategory::CpuRamRenderNetBudget,
                        code: "SURFACE_EXPANDED_NODES_EXCEEDED".to_string(),
                        message: format!(
                            "surface '{}' in '{ext_id}' expands to {expanded} nodes (max {MAX_EXPANDED_NODES_PER_SURFACE})",
                            surface.surface_id
                        ),
                        extensions: vec![ext_id.clone()],
                        slot: None,
                        suggested_resolution: None,
                    });
                }
                total_expanded = total_expanded.saturating_add(expanded);
            }
        }
        if total_expanded > MAX_GLOBAL_EXPANDED_NODES {
            diagnostics.push(CompatibilityDiagnostic {
                severity: DiagnosticSeverity::Blocked,
                category: ConflictCategory::CpuRamRenderNetBudget,
                code: "GLOBAL_EXPANDED_NODES_EXCEEDED".to_string(),
                message: format!(
                    "global active expanded nodes {total_expanded} exceed ceiling {MAX_GLOBAL_EXPANDED_NODES}"
                ),
                extensions: eligible
                    .iter()
                    .map(|c| c.manifest.extension_id.clone())
                    .collect(),
                slot: None,
                suggested_resolution: Some("Disable extensions to bring active node count within 2048".to_string()),
            });
        }
        total_expanded
    }

    /// Computes transitive reverse-dependency impact when `target_extension_id` is disabled/revoked/quarantined.
    pub fn cascade_impact_on_disable(
        candidates: &[ExtensionCandidate],
        target_extension_id: &str,
    ) -> CascadeDisableImpact {
        let enabled: Vec<&ExtensionCandidate> = candidates.iter().filter(|c| c.enabled).collect();
        let mut mandatory_set: BTreeSet<String> = BTreeSet::new();
        let mut optional_set: BTreeSet<String> = BTreeSet::new();
        let mut queue: VecDeque<String> = VecDeque::new();
        queue.push_back(target_extension_id.to_string());

        while let Some(current) = queue.pop_front() {
            for cand in &enabled {
                let ext_id = &cand.manifest.extension_id;
                if ext_id == target_extension_id {
                    continue;
                }
                if cand.manifest.dependencies.contains_key(&current)
                    && mandatory_set.insert(ext_id.clone())
                {
                    optional_set.remove(ext_id);
                    queue.push_back(ext_id.clone());
                } else if cand.manifest.optional_dependencies.contains_key(&current)
                    && !mandatory_set.contains(ext_id)
                {
                    optional_set.insert(ext_id.clone());
                }
            }
        }

        CascadeDisableImpact {
            target_extension_id: target_extension_id.to_string(),
            mandatory_dependents_to_disable: mandatory_set.into_iter().collect(),
            optional_dependents_to_degrade: optional_set.into_iter().collect(),
        }
    }

    /// Evaluates every unique pair `(i, j)` of candidates to identify pairwise interaction risks.
    pub fn generate_pairwise_risk_matrix(
        candidates: &[ExtensionCandidate],
        ctx: &CompositionContext,
    ) -> Vec<PairwiseRiskEntry> {
        let mut out = Vec::new();
        for i in 0..candidates.len() {
            for j in (i + 1)..candidates.len() {
                let mut a = candidates[i].clone();
                let mut b = candidates[j].clone();
                a.enabled = true;
                b.enabled = true;
                let plan = Self::compose(&[a.clone(), b.clone()], ctx);
                let highest = plan
                    .diagnostics
                    .iter()
                    .map(|d| d.severity)
                    .max()
                    .unwrap_or(DiagnosticSeverity::Info);
                let categories: BTreeSet<ConflictCategory> =
                    plan.diagnostics.iter().map(|d| d.category).collect();
                out.push(PairwiseRiskEntry {
                    extension_a: a.manifest.extension_id,
                    extension_b: b.manifest.extension_id,
                    highest_severity: highest,
                    categories: categories.into_iter().collect(),
                    diagnostic_count: plan.diagnostics.len(),
                });
            }
        }
        out
    }
}

fn normalize_shortcut(raw: &str) -> String {
    let mut parts: Vec<String> = raw
        .split('+')
        .map(|p| p.trim().to_ascii_lowercase())
        .filter(|p| !p.is_empty())
        .collect();
    if parts.len() > 1 {
        let key = parts.pop().unwrap_or_default();
        parts.sort();
        parts.push(key);
    }
    parts.join("+")
}

/// Deterministic 3-color DFS cycle detection returning the cycle path if any exists.
pub fn find_directed_cycle(adj: &BTreeMap<&str, Vec<&str>>) -> Option<Vec<String>> {
    // 0 = unvisited, 1 = visiting (on stack), 2 = visited
    let mut color: BTreeMap<&str, u8> = BTreeMap::new();
    let mut stack: Vec<&str> = Vec::new();

    for &start in adj.keys() {
        if color.get(start).copied().unwrap_or(0) != 0 {
            continue;
        }
        if let Some(cycle) = dfs_cycle(start, adj, &mut color, &mut stack) {
            return Some(cycle);
        }
    }
    None
}

fn dfs_cycle<'a>(
    node: &'a str,
    adj: &BTreeMap<&'a str, Vec<&'a str>>,
    color: &mut BTreeMap<&'a str, u8>,
    stack: &mut Vec<&'a str>,
) -> Option<Vec<String>> {
    color.insert(node, 1);
    stack.push(node);

    if let Some(neighbors) = adj.get(node) {
        for &next in neighbors {
            let state = color.get(next).copied().unwrap_or(0);
            if state == 1 {
                if let Some(pos) = stack.iter().position(|&x| x == next) {
                    let mut cycle: Vec<String> =
                        stack[pos..].iter().map(|s| (*s).to_string()).collect();
                    cycle.push(next.to_string());
                    return Some(cycle);
                }
            } else if state == 0
                && let Some(cycle) = dfs_cycle(next, adj, color, stack)
            {
                return Some(cycle);
            }
        }
    }

    stack.pop();
    color.insert(node, 2);
    None
}

fn compute_plan_sha256(
    config_revision: u64,
    revocation_epoch: u64,
    host_policy_version: &str,
    active_extension_ids: &[String],
    slot_plans: &HashMap<SlotId, SlotRenderPlan>,
    diagnostics: &[CompatibilityDiagnostic],
) -> String {
    let mut buf = String::with_capacity(512);
    buf.push_str(&format!(
        "rev={config_revision};epoch={revocation_epoch};policy={host_policy_version};"
    ));
    buf.push_str("active=");
    for ext in active_extension_ids {
        buf.push_str(ext);
        buf.push(',');
    }
    buf.push_str(";slots=");
    for slot in SlotId::ALL {
        let Some(plan) = slot_plans.get(&slot) else {
            continue;
        };
        buf.push_str(slot.as_str());
        buf.push(':');
        for c in &plan.visible {
            buf.push_str(&c.key());
            buf.push('+');
        }
        buf.push('|');
        for c in &plan.overflow {
            buf.push_str(&c.key());
            buf.push('+');
        }
        buf.push(';');
    }
    buf.push_str("diags=");
    for d in diagnostics {
        buf.push_str(&d.code);
        buf.push(':');
        buf.push_str(&format!("{:?}", d.severity));
        buf.push(',');
    }
    sha256_hex(buf.as_bytes())
}
