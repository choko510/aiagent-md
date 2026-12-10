//! Renderer-agnostic ViewModel projection for Cross-Platform Server-Mediated
//! Remote Windows Device Management (`/v1/devices/*`).
//!
//! Clearly distinguishes server-mediated remote PC management (HTTPS REST via
//! backend Device Gateway + Sentinel/Approval) from local device execution:
//! `local_ipc_used` is always `false` and `server_approval_required` is always `true`.

use serde::{Deserialize, Serialize};

/// Explicitly identifies how remote Windows devices are observed and controlled.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RemoteManagementMode {
    /// Server-mediated HTTPS REST control via `/v1/devices/*` + Sentinel/Approval.
    #[default]
    ServerMediatedCloudRelay,
}

impl RemoteManagementMode {
    #[must_use]
    pub const fn is_local_ipc(self) -> bool {
        false
    }

    #[must_use]
    pub const fn requires_server_approval(self) -> bool {
        true
    }

    #[must_use]
    pub const fn label(self) -> &'static str {
        match self {
            Self::ServerMediatedCloudRelay => "Server-Mediated Cloud Relay (/v1/devices/*)",
        }
    }
}

/// Visual status tone for device badges across egui, Web DOM, Android, and iOS.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RemoteDeviceBadgeTone {
    Success,
    Neutral,
    Warning,
    Danger,
}

/// Derived remote device lifecycle status in the ViewModel layer.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RemoteDeviceStatusView {
    Online,
    Offline,
    Paused,
    EmergencyStopped,
    Revoked,
}

impl RemoteDeviceStatusView {
    #[must_use]
    pub const fn from_flags(
        online: bool,
        paused: bool,
        emergency_stopped: bool,
        revoked: bool,
    ) -> Self {
        if revoked {
            Self::Revoked
        } else if emergency_stopped {
            Self::EmergencyStopped
        } else if paused {
            Self::Paused
        } else if online {
            Self::Online
        } else {
            Self::Offline
        }
    }

    #[must_use]
    pub const fn label(self) -> &'static str {
        match self {
            Self::Online => "Online",
            Self::Offline => "Offline",
            Self::Paused => "Paused",
            Self::EmergencyStopped => "Emergency Stopped",
            Self::Revoked => "Revoked",
        }
    }

    #[must_use]
    pub const fn badge_tone(self) -> RemoteDeviceBadgeTone {
        match self {
            Self::Online => RemoteDeviceBadgeTone::Success,
            Self::Offline => RemoteDeviceBadgeTone::Neutral,
            Self::Paused => RemoteDeviceBadgeTone::Warning,
            Self::EmergencyStopped | Self::Revoked => RemoteDeviceBadgeTone::Danger,
        }
    }
}

/// Input row representing a registered remote device summary.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDeviceProjectionInput {
    pub device_id: String,
    pub display_name: String,
    pub origin: String,
    pub device_claim_epoch: u64,
    pub connection_generation: u64,
    pub revocation_generation: u64,
    pub online: bool,
    pub paused: bool,
    pub emergency_stopped: bool,
    pub revoked: bool,
    pub last_seen_at: Option<String>,
}

/// Input row representing a per-capability consent on the selected remote device.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDeviceConsentInput {
    pub capability_kind: String,
    pub granted: bool,
    pub consent_version: u64,
    pub expires_at: Option<String>,
    pub revoked_at: Option<String>,
}

/// Input row representing a server-tracked remote dispatch.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDeviceDispatchInput {
    pub dispatch_id: String,
    pub operation: String,
    pub status: String,
    pub receipt_ref: Option<String>,
    pub created_at: Option<String>,
}

/// Input representing active server-side pairing metadata (token intentionally excluded).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDevicePairingInput {
    pub pairing_id: String,
    pub device_id: String,
    pub display_name: String,
    pub expires_at: String,
    pub state: String,
}

/// Input representing `/v1/devices/capabilities`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDeviceCapabilitiesInput {
    pub state: String,
    pub enabled: bool,
    pub management_available: bool,
    pub mode: String,
    pub reason: String,
}

/// Full input bundle for [`project_remote_devices`].
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDevicesProjectionInput {
    pub loading: bool,
    pub error: Option<String>,
    pub capabilities: Option<RemoteDeviceCapabilitiesInput>,
    pub devices: Vec<RemoteDeviceProjectionInput>,
    pub selected_device_id: Option<String>,
    pub selected_consents: Vec<RemoteDeviceConsentInput>,
    pub selected_dispatches: Vec<RemoteDeviceDispatchInput>,
    pub unknown_dispatch_count: usize,
    pub active_pairing: Option<RemoteDevicePairingInput>,
    pub pending_receipt_count: usize,
    pub unknown_receipt_count: usize,
}

/// Projected view model for a single remote Windows device card/row.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDeviceItemViewModel {
    pub device_id: String,
    pub display_name: String,
    pub origin: String,
    pub status: RemoteDeviceStatusView,
    pub status_label: String,
    pub badge_tone: RemoteDeviceBadgeTone,
    pub can_pause: bool,
    pub can_resume: bool,
    pub can_emergency_stop: bool,
    pub can_revoke: bool,
    pub can_submit_server_approved_task: bool,
    pub device_claim_epoch: u64,
    pub revocation_generation: u64,
    pub last_seen_at: Option<String>,
    pub selected: bool,
}

/// Projected consent badge for the selected remote device.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDeviceConsentViewModel {
    pub capability_kind: String,
    pub granted: bool,
    pub status_label: String,
    pub consent_version: u64,
    pub expires_at: Option<String>,
}

/// Projected server dispatch item for the selected remote device.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDeviceDispatchViewModel {
    pub dispatch_id: String,
    pub operation: String,
    pub status: String,
    pub is_unknown: bool,
    pub receipt_ref: Option<String>,
    pub created_at: Option<String>,
}

/// Projected pairing banner (never exposes raw `pairingTokenHex`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDevicePairingViewModel {
    pub pairing_id: String,
    pub device_id: String,
    pub display_name: String,
    pub expires_at: String,
    pub state: String,
}

/// Complete renderer-agnostic ViewModel for the Remote Windows Devices panel.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDevicesViewModel {
    pub management_mode: RemoteManagementMode,
    pub management_mode_banner: String,
    pub local_ipc_used: bool,
    pub server_approval_required: bool,
    pub management_available: bool,
    pub real_drivers_enabled: bool,
    pub capability_state_label: String,
    pub loading: bool,
    pub error_banner: Option<String>,
    pub devices: Vec<RemoteDeviceItemViewModel>,
    pub online_count: usize,
    pub paused_count: usize,
    pub stopped_or_revoked_count: usize,
    pub selected_device_id: Option<String>,
    pub selected_consents: Vec<RemoteDeviceConsentViewModel>,
    pub selected_dispatches: Vec<RemoteDeviceDispatchViewModel>,
    pub unknown_dispatch_count: usize,
    pub active_pairing: Option<RemoteDevicePairingViewModel>,
    pub pending_receipt_count: usize,
    pub unknown_receipt_count: usize,
}

/// Projects raw remote device management state into a cross-platform [`RemoteDevicesViewModel`].
#[must_use]
pub fn project_remote_devices(input: &RemoteDevicesProjectionInput) -> RemoteDevicesViewModel {
    let management_mode = RemoteManagementMode::ServerMediatedCloudRelay;
    let management_available = input
        .capabilities
        .as_ref()
        .is_none_or(|c| c.management_available);
    let real_drivers_enabled = input.capabilities.as_ref().is_some_and(|c| c.enabled);
    let capability_state_label = match input.capabilities.as_ref() {
        Some(c) => format!("{} ({})", c.state, c.mode),
        None => "UNKNOWN (server-mediated)".to_owned(),
    };

    let mut online_count = 0usize;
    let mut paused_count = 0usize;
    let mut stopped_or_revoked_count = 0usize;

    let devices = input
        .devices
        .iter()
        .map(|d| {
            let status = RemoteDeviceStatusView::from_flags(
                d.online,
                d.paused,
                d.emergency_stopped,
                d.revoked,
            );
            match status {
                RemoteDeviceStatusView::Online => online_count += 1,
                RemoteDeviceStatusView::Paused => paused_count += 1,
                RemoteDeviceStatusView::EmergencyStopped | RemoteDeviceStatusView::Revoked => {
                    stopped_or_revoked_count += 1;
                }
                RemoteDeviceStatusView::Offline => {}
            }

            let is_terminal = d.revoked || d.emergency_stopped;
            let can_pause = management_available && !is_terminal && !d.paused;
            let can_resume = management_available && !is_terminal && d.paused;
            let can_emergency_stop = !d.emergency_stopped && !d.revoked;
            let can_revoke = !d.revoked;
            let can_submit_server_approved_task =
                management_available && d.online && !d.paused && !is_terminal;

            RemoteDeviceItemViewModel {
                device_id: d.device_id.clone(),
                display_name: d.display_name.clone(),
                origin: d.origin.clone(),
                status,
                status_label: status.label().to_owned(),
                badge_tone: status.badge_tone(),
                can_pause,
                can_resume,
                can_emergency_stop,
                can_revoke,
                can_submit_server_approved_task,
                device_claim_epoch: d.device_claim_epoch,
                revocation_generation: d.revocation_generation,
                last_seen_at: d.last_seen_at.clone(),
                selected: input.selected_device_id.as_deref() == Some(d.device_id.as_str()),
            }
        })
        .collect();

    let selected_consents = input
        .selected_consents
        .iter()
        .map(|c| RemoteDeviceConsentViewModel {
            capability_kind: c.capability_kind.clone(),
            granted: c.granted,
            status_label: if c.granted {
                "Granted".to_owned()
            } else {
                "Revoked / Denied".to_owned()
            },
            consent_version: c.consent_version,
            expires_at: c.expires_at.clone(),
        })
        .collect();

    let selected_dispatches = input
        .selected_dispatches
        .iter()
        .map(|d| RemoteDeviceDispatchViewModel {
            dispatch_id: d.dispatch_id.clone(),
            operation: d.operation.clone(),
            status: d.status.clone(),
            is_unknown: d.status == "UNKNOWN",
            receipt_ref: d.receipt_ref.clone(),
            created_at: d.created_at.clone(),
        })
        .collect();

    let active_pairing = input
        .active_pairing
        .as_ref()
        .map(|p| RemoteDevicePairingViewModel {
            pairing_id: p.pairing_id.clone(),
            device_id: p.device_id.clone(),
            display_name: p.display_name.clone(),
            expires_at: p.expires_at.clone(),
            state: p.state.clone(),
        });

    RemoteDevicesViewModel {
        management_mode,
        management_mode_banner:
            "Remote Windows PC management via server /v1/devices/* (Sentinel approval required; no direct local IPC)"
                .to_owned(),
        local_ipc_used: management_mode.is_local_ipc(),
        server_approval_required: management_mode.requires_server_approval(),
        management_available,
        real_drivers_enabled,
        capability_state_label,
        loading: input.loading,
        error_banner: input.error.clone(),
        devices,
        online_count,
        paused_count,
        stopped_or_revoked_count,
        selected_device_id: input.selected_device_id.clone(),
        selected_consents,
        selected_dispatches,
        unknown_dispatch_count: input.unknown_dispatch_count,
        active_pairing,
        pending_receipt_count: input.pending_receipt_count,
        unknown_receipt_count: input.unknown_receipt_count,
    }
}
