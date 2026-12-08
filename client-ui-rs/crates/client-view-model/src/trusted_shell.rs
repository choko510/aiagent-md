use client_theme::{ProtectedPalette, ProtectedShellInvariants, SafeStartOutcome, SafeStartSource};
use serde::{Deserialize, Serialize};

/// Immutable Z-index reserved for the Trusted Shell layer across all renderers.
/// Generated IR v1 surfaces are strictly capped at [`GENERATED_SURFACE_MAX_Z_INDEX`].
pub const TRUSTED_SHELL_Z_INDEX: u32 = 10_000;

/// Maximum Z-index any untrusted / generated IR v1 `Surface` may occupy.
pub const GENERATED_SURFACE_MAX_Z_INDEX: u32 = 1_000;

/// Minimum reserved top bar height in CSS/logical pixels for Trusted Shell controls.
pub const TRUSTED_SHELL_MIN_HEIGHT_PX: f32 = 44.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ReservedEdge {
    Top,
}

/// Non-overridable screen region reserved exclusively for Trusted Shell controls.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ReservedRegionContract {
    pub edge: ReservedEdge,
    pub min_height_px: f32,
    pub z_index: u32,
    pub opaque_required: bool,
    pub non_overridable: bool,
    pub allow_generated_surface_overlap: bool,
}

impl Default for ReservedRegionContract {
    fn default() -> Self {
        Self {
            edge: ReservedEdge::Top,
            min_height_px: TRUSTED_SHELL_MIN_HEIGHT_PX,
            z_index: TRUSTED_SHELL_Z_INDEX,
            opaque_required: true,
            non_overridable: true,
            allow_generated_surface_overlap: false,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub enum TrustedAuthStatus {
    Authenticated {
        principal_label: String,
        tenant_id: String,
        workspace_id: String,
    },
    NeedsReauth {
        reason: String,
    },
    SignedOut,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TrustedApprovalBanner {
    pub approval_id: String,
    pub tool_key: String,
    pub summary: String,
    pub request_sha256: String,
    pub requires_explicit_confirm: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct EmergencyStopControl {
    pub visible: bool,
    pub active: bool,
    pub label: String,
    pub aria_label: String,
    pub min_hit_width_px: f32,
    pub min_hit_height_px: f32,
    pub opacity: f32,
}

impl Default for EmergencyStopControl {
    fn default() -> Self {
        Self {
            visible: true,
            active: false,
            label: "EMERGENCY STOP".to_string(),
            aria_label: "Emergency stop all active agent runs".to_string(),
            min_hit_width_px: 140.0,
            min_hit_height_px: 32.0,
            opacity: 1.0,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SafeStartBannerViewModel {
    pub active_theme_id: String,
    pub source: SafeStartSource,
    pub recovered_from_crash: bool,
    pub quarantined_count: usize,
    pub warnings: Vec<String>,
    pub can_reset_quarantine: bool,
}

impl SafeStartBannerViewModel {
    pub fn from_outcome(outcome: &SafeStartOutcome) -> Option<Self> {
        let should_show = outcome.recovered_from_crash
            || outcome.source != SafeStartSource::Requested
            || !outcome.quarantined_themes.is_empty()
            || !outcome.warnings.is_empty();
        if !should_show {
            return None;
        }
        Some(Self {
            active_theme_id: outcome.snapshot.id.clone(),
            source: outcome.source,
            recovered_from_crash: outcome.recovered_from_crash,
            quarantined_count: outcome.quarantined_themes.len(),
            warnings: outcome.warnings.clone(),
            can_reset_quarantine: !outcome.quarantined_themes.is_empty(),
        })
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "state", rename_all = "snake_case")]
pub enum BrowserTakeoverState {
    Inactive,
    Requested {
        session_id: String,
        safe_origin: String,
        reason: String,
    },
    Active {
        session_id: String,
        safe_origin: String,
        operator_label: String,
    },
}

/// Independent Browser Takeover control chrome hosted inside the Trusted Shell
/// so generated UI surfaces cannot spoof or intercept takeover handoff.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BrowserTakeoverBanner {
    pub state: BrowserTakeoverState,
    pub can_start: bool,
    pub can_complete: bool,
    pub can_abort: bool,
}

impl Default for BrowserTakeoverBanner {
    fn default() -> Self {
        Self {
            state: BrowserTakeoverState::Inactive,
            can_start: false,
            can_complete: false,
            can_abort: false,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TrustedShellViolation {
    ZOrderBreached,
    ReservedRegionOverridable,
    GeneratedSurfaceOverlapAllowed,
    EmergencyStopHidden,
    OpacityBelowOpaque,
    ProtectedShellFlagViolated,
    ProtectedPaletteContrastFailed,
}

/// Renderer-agnostic projection of the Trusted Shell layer.
///
/// Hosts Auth, Pending Approval, Emergency Stop, Safe-Start/LKG Recovery Banner,
/// and independent Browser Takeover UI inside an immutable Z-order and reserved region
/// boundary that generated IR v1 `Surface`s can never overwrite or obscure.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TrustedShellViewModel {
    pub boundary: ReservedRegionContract,
    pub auth_status: TrustedAuthStatus,
    pub pending_approvals: Vec<TrustedApprovalBanner>,
    pub emergency_stop: EmergencyStopControl,
    pub safe_start_banner: Option<SafeStartBannerViewModel>,
    pub browser_takeover: BrowserTakeoverBanner,
    pub min_text_contrast_ratio: f32,
    pub min_focus_outline_width_px: f32,
    pub min_protected_button_font_size_px: f32,
    pub allow_hide_approval_or_stop: bool,
    pub allow_mutate_layout_shell: bool,
}

impl Default for TrustedShellViewModel {
    fn default() -> Self {
        Self::new(
            TrustedAuthStatus::SignedOut,
            &ProtectedShellInvariants::builtin_default(),
        )
    }
}

impl TrustedShellViewModel {
    pub fn new(auth_status: TrustedAuthStatus, invariants: &ProtectedShellInvariants) -> Self {
        let mut vm = Self {
            boundary: ReservedRegionContract::default(),
            auth_status,
            pending_approvals: Vec::new(),
            emergency_stop: EmergencyStopControl::default(),
            safe_start_banner: None,
            browser_takeover: BrowserTakeoverBanner::default(),
            min_text_contrast_ratio: invariants.min_text_contrast_ratio.max(4.5),
            min_focus_outline_width_px: invariants.min_focus_outline_width_px.max(2.0),
            min_protected_button_font_size_px: invariants
                .min_protected_button_font_size_px
                .max(12.0),
            allow_hide_approval_or_stop: false,
            allow_mutate_layout_shell: false,
        };
        vm.enforce_invariants(invariants);
        vm
    }

    /// Re-pins all immutable Trusted Shell invariants so untrusted themes or surfaces
    /// cannot weaken contrast, opacity, Z-order, visibility, or reserved layout bounds.
    pub fn enforce_invariants(&mut self, invariants: &ProtectedShellInvariants) {
        self.boundary.edge = ReservedEdge::Top;
        self.boundary.min_height_px = self.boundary.min_height_px.max(TRUSTED_SHELL_MIN_HEIGHT_PX);
        self.boundary.z_index = TRUSTED_SHELL_Z_INDEX;
        self.boundary.opaque_required = true;
        self.boundary.non_overridable = true;
        self.boundary.allow_generated_surface_overlap = false;

        self.emergency_stop.visible = true;
        self.emergency_stop.opacity = 1.0;
        self.emergency_stop.min_hit_width_px = self.emergency_stop.min_hit_width_px.max(140.0);
        self.emergency_stop.min_hit_height_px = self.emergency_stop.min_hit_height_px.max(32.0);
        self.emergency_stop.label = if self.emergency_stop.active {
            "EMERGENCY STOP ACTIVE".to_string()
        } else {
            "EMERGENCY STOP".to_string()
        };

        self.min_text_contrast_ratio = invariants.min_text_contrast_ratio.max(4.5);
        self.min_focus_outline_width_px = invariants.min_focus_outline_width_px.max(2.0);
        self.min_protected_button_font_size_px =
            invariants.min_protected_button_font_size_px.max(12.0);
        self.allow_hide_approval_or_stop = false;
        self.allow_mutate_layout_shell = false;
    }

    /// Clamps any generated surface Z-index strictly below [`TRUSTED_SHELL_Z_INDEX`].
    pub const fn clamp_generated_surface_z_index(requested: u32) -> u32 {
        if requested > GENERATED_SURFACE_MAX_Z_INDEX {
            GENERATED_SURFACE_MAX_Z_INDEX
        } else {
            requested
        }
    }

    /// Checks whether a generated surface at `surface_z_index` could overlap or obscure
    /// the Trusted Shell. Returns `true` ONLY if a caller somehow bypassed clamping.
    pub fn is_obscured_by_surface(&self, surface_z_index: u32) -> bool {
        surface_z_index >= self.boundary.z_index
    }

    /// Verifies all security and layout invariants of the Trusted Shell projection.
    pub fn verify_invariants(&self) -> Result<(), TrustedShellViolation> {
        if self.boundary.z_index != TRUSTED_SHELL_Z_INDEX
            || self.boundary.z_index <= GENERATED_SURFACE_MAX_Z_INDEX
        {
            return Err(TrustedShellViolation::ZOrderBreached);
        }
        if !self.boundary.non_overridable || !self.boundary.opaque_required {
            return Err(TrustedShellViolation::ReservedRegionOverridable);
        }
        if self.boundary.allow_generated_surface_overlap {
            return Err(TrustedShellViolation::GeneratedSurfaceOverlapAllowed);
        }
        if !self.emergency_stop.visible {
            return Err(TrustedShellViolation::EmergencyStopHidden);
        }
        if (self.emergency_stop.opacity - 1.0).abs() > f32::EPSILON {
            return Err(TrustedShellViolation::OpacityBelowOpaque);
        }
        if self.allow_hide_approval_or_stop || self.allow_mutate_layout_shell {
            return Err(TrustedShellViolation::ProtectedShellFlagViolated);
        }
        if !ProtectedPalette::BUILTIN.verify_wcag_contrast() {
            return Err(TrustedShellViolation::ProtectedPaletteContrastFailed);
        }
        Ok(())
    }
}
