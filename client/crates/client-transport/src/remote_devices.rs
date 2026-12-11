//! Exact wire DTOs for server-mediated Remote Windows Device Management
//! (`/v1/devices/*` and `/v1/tasks`) matching `backend/packages/api/src/aiagent_api/device_routes.py`.
//!
//! Pure serde structs — compiles on all targets (`x86_64`, `wasm32-unknown-unknown`,
//! `aarch64-apple-ios`, Android) with zero OS-specific or local IPC dependencies.

use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::fmt;

/// `GET /v1/devices/capabilities`
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeviceCapabilitiesDto {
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

/// Device record serialized by `_serialize_device` in `device_routes.py`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeviceSummaryDto {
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

/// `GET /v1/devices`
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DevicesListResponseDto {
    #[serde(default)]
    pub devices: Vec<DeviceSummaryDto>,
}

/// Consent record serialized by `_serialize_consent` in `device_routes.py`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeviceConsentDto {
    pub capability_kind: String,
    pub granted: bool,
    #[serde(default)]
    pub target_scope: Value,
    pub consent_version: u64,
    #[serde(default)]
    pub expires_at: Option<String>,
    #[serde(default)]
    pub revoked_at: Option<String>,
    #[serde(default)]
    pub updated_at: Option<String>,
}

/// Dispatch record serialized by `_serialize_dispatch` in `device_routes.py`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeviceDispatchDto {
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

/// `GET /v1/devices/{device_id}`
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeviceDetailResponseDto {
    pub device: DeviceSummaryDto,
    #[serde(default)]
    pub consents: Vec<DeviceConsentDto>,
    #[serde(default)]
    pub dispatches: Vec<DeviceDispatchDto>,
    #[serde(default)]
    pub unknown_count: usize,
}

/// `GET /v1/devices/{device_id}/dispatches`
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeviceDispatchesResponseDto {
    #[serde(default)]
    pub dispatches: Vec<DeviceDispatchDto>,
    #[serde(default)]
    pub unknown_count: usize,
}

/// `POST /v1/devices/pair/start` request (`PairStartRequest`, `extra="forbid"`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DevicePairStartRequestDto {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub device_id: Option<String>,
    pub display_name: String,
    pub origin: String,
}

/// `POST /v1/devices/pair/start` response.
/// Manual `Debug` redacts `pairing_token_hex`.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DevicePairStartResponseDto {
    pub pairing_id: String,
    pub identity_id: String,
    pub device_id: String,
    pub pairing_token_hex: String,
    pub expires_at: String,
}

impl fmt::Debug for DevicePairStartResponseDto {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("DevicePairStartResponseDto")
            .field("pairing_id", &self.pairing_id)
            .field("identity_id", &self.identity_id)
            .field("device_id", &self.device_id)
            .field("pairing_token_hex", &"<REDACTED>")
            .field("expires_at", &self.expires_at)
            .finish()
    }
}

/// `POST /v1/devices/pair/attach` request (`PairAttachRequest`, `extra="forbid"`).
/// Manual `Debug` redacts `pairing_token_hex`.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DevicePairAttachRequestDto {
    pub pairing_id: String,
    pub pairing_token_hex: String,
    pub public_key_hex: String,
    pub binding_digest_hex: String,
}

impl fmt::Debug for DevicePairAttachRequestDto {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("DevicePairAttachRequestDto")
            .field("pairing_id", &self.pairing_id)
            .field("pairing_token_hex", &"<REDACTED>")
            .field("public_key_hex", &self.public_key_hex)
            .field("binding_digest_hex", &self.binding_digest_hex)
            .finish()
    }
}

/// `POST /v1/devices/pair/attach` response.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DevicePairAttachResponseDto {
    pub pairing_id: String,
    pub verification_code: String,
    pub state: String,
}

/// `POST /v1/devices/pair/approve` request (`PairApproveRequest`, `extra="forbid"`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DevicePairApproveRequestDto {
    pub pairing_id: String,
    pub verification_code: String,
}

/// `POST /v1/devices/pair/approve` response.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DevicePairApproveResponseDto {
    pub pairing_id: String,
    pub state: String,
    pub device: DeviceSummaryDto,
}

/// `POST /v1/devices/{device_id}/consents` request (`ConsentUpdateRequest`, `extra="forbid"`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeviceConsentUpdateRequestDto {
    pub capability_kind: String,
    pub granted: bool,
    pub target_scope: Value,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ttl_seconds: Option<u64>,
}

/// `POST /v1/devices/{device_id}/consents` response.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeviceConsentEnvelopeDto {
    pub consent: DeviceConsentDto,
}

/// `POST /v1/devices/{device_id}/{pause|resume|emergency-stop|revoke}` response.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeviceEnvelopeDto {
    pub device: DeviceSummaryDto,
}

/// `POST /v1/tasks` request matching `TaskSubmitCommandV1` for server-orchestrated
/// remote device task submission (governed by Sentinel + Approval).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDeviceTaskSubmitRequestDto {
    pub schema_version: String,
    pub goal: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub profile: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub deadline_at: Option<String>,
}

/// `POST /v1/tasks` response.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RemoteDeviceTaskSubmitResponseDto {
    #[serde(alias = "task_id", alias = "id")]
    pub task_id: String,
    #[serde(default, alias = "run_id")]
    pub run_id: Option<String>,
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
