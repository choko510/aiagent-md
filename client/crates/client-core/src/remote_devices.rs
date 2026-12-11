//! Cross-platform, server-mediated Remote Windows Device Management state & DTOs.
//!
//! All operations in this module route strictly through the backend `/v1/devices/*`
//! and `/v1/tasks` HTTPS REST APIs (Device Gateway + Sentinel/Approval). There is
//! zero direct device-to-device IPC and zero Windows-only crate dependency so
//! Android, iOS, Web (WASM), Linux, macOS, and Windows share identical state logic.

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fmt;

/// Exact set of capability kinds enforced by backend `device_routes.py`.
pub const ALLOWED_REMOTE_DEVICE_CAPABILITIES: &[&str] = &[
    "desktop_enumerate",
    "desktop_capture_roi",
    "desktop_ocr",
    "desktop_save",
    "desktop_cloud_send",
    "desktop_input",
    "cua_action",
    "chrome_action",
    "build_recipe",
    "android_adb",
    "workspace_read_native",
];

/// Returns `true` iff `capability_kind` is in the server-enforced allow-list.
#[must_use]
pub fn is_allowed_remote_device_capability(capability_kind: &str) -> bool {
    ALLOWED_REMOTE_DEVICE_CAPABILITIES.contains(&capability_kind)
}

/// Explicitly documents that remote device control in `client-core` is always
/// server-mediated via HTTPS REST + Sentinel/Approval, never direct local IPC.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RemoteDeviceExecutionPath {
    #[default]
    ServerMediatedRestOnly,
}

impl RemoteDeviceExecutionPath {
    #[must_use]
    pub const fn is_server_mediated(self) -> bool {
        matches!(self, Self::ServerMediatedRestOnly)
    }

    #[must_use]
    pub const fn uses_local_ipc(self) -> bool {
        false
    }
}

/// Derived lifecycle status of a registered remote device.
///
/// Precedence is fail-closed: `Revoked` > `EmergencyStopped` > `Paused` > `Online` > `Offline`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RemoteDeviceStatus {
    Online,
    Offline,
    Paused,
    EmergencyStopped,
    Revoked,
}

impl RemoteDeviceStatus {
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
    pub const fn as_label(self) -> &'static str {
        match self {
            Self::Online => "Online",
            Self::Offline => "Offline",
            Self::Paused => "Paused",
            Self::EmergencyStopped => "Emergency Stopped",
            Self::Revoked => "Revoked",
        }
    }
}

/// Server-reported `/v1/devices/capabilities` posture.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDeviceCapabilities {
    pub state: String,
    pub enabled: bool,
    pub reason: String,
    pub real_drivers_flag_enabled: bool,
    pub management_available: bool,
    pub profile: String,
    pub real_drivers_default_off: bool,
    pub real_drivers_wired: bool,
    pub mode: String,
    pub production_ready: bool,
}

/// Summary of a paired remote Windows PC returned by `GET /v1/devices` and device mutations.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDeviceSummary {
    pub device_id: String,
    pub identity_id: String,
    pub display_name: String,
    pub origin: String,
    pub device_claim_epoch: u64,
    pub connection_generation: u64,
    pub revocation_generation: u64,
    pub online: bool,
    pub paused: bool,
    pub emergency_stopped: bool,
    pub revoked: bool,
    #[serde(default)]
    pub last_seen_at: Option<String>,
    #[serde(default)]
    pub updated_at: Option<String>,
}

impl RemoteDeviceSummary {
    #[must_use]
    pub const fn status(&self) -> RemoteDeviceStatus {
        RemoteDeviceStatus::from_flags(
            self.online,
            self.paused,
            self.emergency_stopped,
            self.revoked,
        )
    }

    /// Returns `true` only when the remote device is online and not paused, stopped, or revoked.
    #[must_use]
    pub const fn can_accept_remote_task(&self) -> bool {
        self.online && !self.paused && !self.emergency_stopped && !self.revoked
    }
}

/// Granular per-capability consent record returned by `GET /v1/devices/{device_id}`
/// and `POST /v1/devices/{device_id}/consents`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDeviceConsent {
    pub capability_kind: String,
    pub granted: bool,
    #[serde(default)]
    pub target_scope_json: String,
    pub consent_version: u64,
    #[serde(default)]
    pub expires_at: Option<String>,
    #[serde(default)]
    pub revoked_at: Option<String>,
    #[serde(default)]
    pub updated_at: Option<String>,
}

/// Server-tracked remote dispatch record returned by `GET /v1/devices/{device_id}`
/// and `GET /v1/devices/{device_id}/dispatches`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDeviceDispatch {
    pub dispatch_id: String,
    pub tool_intent_id: String,
    pub operation: String,
    pub status: String,
    #[serde(default)]
    pub window_identity: Option<String>,
    #[serde(default, deserialize_with = "deserialize_opt_string_or_u64")]
    pub window_generation: Option<String>,
    #[serde(default)]
    pub receipt_ref: Option<String>,
    #[serde(default)]
    pub expires_at: Option<String>,
    #[serde(default)]
    pub created_at: Option<String>,
    #[serde(default)]
    pub updated_at: Option<String>,
}

/// Full detail snapshot for a single remote device from `GET /v1/devices/{device_id}`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDeviceDetail {
    pub device: RemoteDeviceSummary,
    #[serde(default)]
    pub consents: Vec<RemoteDeviceConsent>,
    #[serde(default)]
    pub dispatches: Vec<RemoteDeviceDispatch>,
    #[serde(default)]
    pub unknown_count: usize,
}

/// Active server-side pairing session initiated via `POST /v1/devices/pair/start`.
///
/// Manual `Debug` implementation redacts `pairing_token_hex` so secrets never leak to logs.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDevicePairingSession {
    pub pairing_id: String,
    pub identity_id: String,
    pub device_id: String,
    pub display_name: String,
    pub origin: String,
    pub pairing_token_hex: String,
    pub expires_at: String,
    pub state: String,
}

impl fmt::Debug for RemoteDevicePairingSession {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RemoteDevicePairingSession")
            .field("pairing_id", &self.pairing_id)
            .field("identity_id", &self.identity_id)
            .field("device_id", &self.device_id)
            .field("display_name", &self.display_name)
            .field("origin", &self.origin)
            .field("pairing_token_hex", &"<REDACTED>")
            .field("expires_at", &self.expires_at)
            .field("state", &self.state)
            .finish()
    }
}

/// Lifecycle control command sent to `/v1/devices/{device_id}/{action}`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RemoteDeviceControlAction {
    Pause,
    Resume,
    EmergencyStop,
    Revoke,
}

impl RemoteDeviceControlAction {
    #[must_use]
    pub const fn as_route_action(self) -> &'static str {
        match self {
            Self::Pause => "pause",
            Self::Resume => "resume",
            Self::EmergencyStop => "emergency-stop",
            Self::Revoke => "revoke",
        }
    }

    #[must_use]
    pub const fn operation_name(self) -> &'static str {
        match self {
            Self::Pause => "device.pause",
            Self::Resume => "device.resume",
            Self::EmergencyStop => "device.emergency_stop",
            Self::Revoke => "device.revoke",
        }
    }
}

/// Request to submit a remote Windows device action strictly through server-side
/// orchestration and Sentinel/Approval (never direct device-to-device IPC).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDeviceActionRequest {
    pub device_id: String,
    pub capability_kind: String,
    pub goal: String,
    #[serde(default)]
    pub profile: Option<String>,
    #[serde(default)]
    pub model: Option<String>,
    /// MUST be `true`: client-core fails closed if any caller attempts to bypass
    /// server-side Sentinel/Approval.
    pub require_server_approval: bool,
    pub logical_op_id: String,
}

impl RemoteDeviceActionRequest {
    /// Fail-closed validation enforcing server-side approval and backend capability allow-list.
    pub fn validate(&self) -> Result<(), String> {
        if !self.require_server_approval {
            return Err(
                "server-side Sentinel/Approval is mandatory for remote device actions; direct execution is forbidden"
                    .to_owned(),
            );
        }
        if self.device_id.trim().is_empty() {
            return Err("remote device_id must not be empty".to_owned());
        }
        if self.logical_op_id.trim().is_empty() {
            return Err("remote device logical_op_id must not be empty".to_owned());
        }
        if self.goal.trim().is_empty() {
            return Err("remote device action goal must not be empty".to_owned());
        }
        if !is_allowed_remote_device_capability(self.capability_kind.trim()) {
            return Err(format!(
                "unsupported remote device capability_kind '{}'",
                self.capability_kind
            ));
        }
        Ok(())
    }
}

/// Lifecycle state of an idempotent remote device operation receipt.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RemoteDeviceReceiptStatus {
    Pending,
    Confirmed { receipt_ref: Option<String> },
    OutcomeUnknown { reason: String },
    Failed { reason: String },
}

/// Tracks a single idempotent remote device mutation or task submission.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDeviceOperationReceipt {
    pub logical_op_id: String,
    pub idempotency_key: String,
    pub device_id: Option<String>,
    pub operation: String,
    pub status: RemoteDeviceReceiptStatus,
    pub updated_at_ms: u64,
}

/// Complete remote Windows device management state owned by `client-core`.
#[derive(Debug, Clone, Default)]
pub struct RemoteDevicesState {
    pub execution_path: RemoteDeviceExecutionPath,
    pub loading: bool,
    pub error: Option<String>,
    pub capabilities: Option<RemoteDeviceCapabilities>,
    pub devices: Vec<RemoteDeviceSummary>,
    pub selected_device_id: Option<String>,
    pub selected_detail: Option<RemoteDeviceDetail>,
    pub active_pairing: Option<RemoteDevicePairingSession>,
    pub receipts: BTreeMap<String, RemoteDeviceOperationReceipt>,
    pub last_refreshed_at_ms: Option<u64>,
}

impl RemoteDevicesState {
    /// Synchronously clears all remote device state, pairing tokens, and receipts on
    /// logout or account/workspace switch.
    pub fn purge(&mut self) {
        self.loading = false;
        self.error = None;
        self.capabilities = None;
        self.devices.clear();
        self.selected_device_id = None;
        self.selected_detail = None;
        self.active_pairing = None;
        self.receipts.clear();
        self.last_refreshed_at_ms = None;
    }

    #[must_use]
    pub fn find_device(&self, device_id: &str) -> Option<&RemoteDeviceSummary> {
        self.devices.iter().find(|d| d.device_id == device_id)
    }

    /// Inserts or replaces a device summary while keeping `selected_detail` synchronized.
    pub fn upsert_device(&mut self, device: RemoteDeviceSummary) {
        if let Some(existing) = self
            .devices
            .iter_mut()
            .find(|d| d.device_id == device.device_id)
        {
            *existing = device.clone();
        } else {
            self.devices.push(device.clone());
        }
        if let Some(detail) = self.selected_detail.as_mut()
            && detail.device.device_id == device.device_id
        {
            detail.device = device;
        }
    }

    pub fn upsert_consent(&mut self, device_id: &str, consent: RemoteDeviceConsent) {
        if let Some(detail) = self.selected_detail.as_mut()
            && detail.device.device_id == device_id
        {
            if let Some(existing) = detail
                .consents
                .iter_mut()
                .find(|c| c.capability_kind == consent.capability_kind)
            {
                *existing = consent;
            } else {
                detail.consents.push(consent);
            }
        }
    }

    #[must_use]
    pub fn has_unknown_dispatches(&self) -> bool {
        self.selected_detail
            .as_ref()
            .is_some_and(|d| d.unknown_count > 0)
    }
}

fn deserialize_opt_string_or_u64<'de, D>(deserializer: D) -> Result<Option<String>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    use serde::Deserialize;
    #[derive(Deserialize)]
    #[serde(untagged)]
    enum StringOrInt {
        Str(String),
        Int(u64),
    }
    Option::<StringOrInt>::deserialize(deserializer).map(|opt| {
        opt.map(|v| match v {
            StringOrInt::Str(s) => s,
            StringOrInt::Int(n) => n.to_string(),
        })
    })
}
