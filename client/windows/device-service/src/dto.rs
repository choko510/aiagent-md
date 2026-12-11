//! Display DTOs, status snapshots, scope binding keys, and structured error DTOs
//! for `aiagent-device-service`.
//!
//! Security boundary: DTOs NEVER expose private keys, arbitrary shell execution,
//! raw MCP/CDP channels, arbitrary file access, or generic exec APIs.

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::fmt;
use url::Url;

/// Structured error DTO returned by `DeviceService` operations instead of bricking state.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ServiceError {
    pub code: String,
    pub message: String,
    pub recoverable: bool,
}

impl ServiceError {
    pub fn recoverable(code: impl Into<String>, message: impl Into<String>) -> Self {
        Self {
            code: code.into(),
            message: message.into(),
            recoverable: true,
        }
    }

    pub fn fatal(code: impl Into<String>, message: impl Into<String>) -> Self {
        Self {
            code: code.into(),
            message: message.into(),
            recoverable: false,
        }
    }

    pub fn from_code(code: impl Into<String>) -> Self {
        let code_str = code.into();
        Self {
            message: code_str.clone(),
            code: code_str,
            recoverable: true,
        }
    }

    pub fn code(&self) -> &str {
        &self.code
    }
}

impl fmt::Display for ServiceError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        if self.message == self.code || self.message.is_empty() {
            write!(f, "{}", self.code)
        } else {
            write!(f, "{}: {}", self.code, self.message)
        }
    }
}

impl std::error::Error for ServiceError {}

/// Release-hardening guard helper: returns `Err` when `is_debug_assertions` is false.
pub fn guard_release_only_feature(
    is_debug_assertions: bool,
    feature_name: &str,
) -> Result<(), ServiceError> {
    if !is_debug_assertions {
        return Err(ServiceError::fatal(
            "DEBUG_ONLY_FEATURE_DISABLED_IN_RELEASE",
            format!("debug-only feature '{feature_name}' is disabled in release builds"),
        ));
    }
    Ok(())
}

/// Runtime guard ensuring debug-only features (test CA, simulator recovery, mock actions)
/// fail closed in release builds.
pub fn ensure_debug_only_feature_allowed(feature_name: &str) -> Result<(), ServiceError> {
    guard_release_only_feature(cfg!(debug_assertions), feature_name)
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct StartupPreferences {
    pub launch_at_login: bool,
    pub background_resident: bool,
    #[serde(default)]
    pub tray_enabled: bool,
    #[serde(default)]
    pub auto_reconnect: bool,
    #[serde(default)]
    pub lifecycle_mode: Option<String>,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DevicePermissions {
    pub desktop_enumerate: bool,
    pub desktop_capture_roi: bool,
    pub desktop_ocr: bool,
    pub desktop_save: bool,
    pub desktop_cloud_send: bool,
    #[serde(default)]
    pub desktop_input: bool,
    pub cua_action: bool,
    pub chrome_action: bool,
    pub build_recipe: bool,
    pub android_adb: bool,
    pub workspace_read_native: bool,
    pub native_workspace_id: Option<String>,
    pub native_cache_enabled: bool,
    pub native_cache_max_bytes: usize,
    pub allowed_desktop_apps: Vec<String>,
    pub allowed_browser_origins: Vec<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TargetWindowDto {
    pub window_identity: String,
    pub window_generation: String,
    pub process_name: String,
    pub title: String,
    pub expires_at_ms: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct JournalEntryDto {
    pub intent_id: String,
    pub state: String,
    pub requires_reconfirmation: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeviceSnapshot {
    pub mode: String,
    pub build_channel: String,
    pub connection: String,
    pub phase: String,
    pub server_endpoint: String,
    pub ca_pin_sha256: Option<String>,
    pub device_id: String,
    pub device_identity_id: String,
    pub tenant_id: String,
    pub owner_user_id: String,
    pub capabilities: Vec<String>,
    pub capability_revision: u64,
    pub active_permissions: DevicePermissions,
    pub target_windows: Vec<TargetWindowDto>,
    pub grant_expires_at_ms: Option<String>,
    pub journal_history: Vec<JournalEntryDto>,
    pub unknown_count: usize,
    pub pending_action: String,
    pub paused: bool,
    pub revoked: bool,
    pub stopped: bool,
    pub persisted: bool,
    pub audit: Vec<String>,
    pub cloud_authorized: bool,
    pub real_device_io_enabled: bool,
    pub startup_prefs: StartupPreferences,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionBootstrapDto {
    pub ipc_token: String,
    pub snapshot: DeviceSnapshot,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PairingChallengeDto {
    pub verification_code: String,
    pub snapshot: DeviceSnapshot,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PairingStartRequest {
    pub pair_url: String,
    pub connect_url: String,
    pub tenant_id: String,
    pub owner_user_id: String,
    pub device_identity_id: String,
    pub device_id: String,
    pub workspace_id: String,
    pub task_id: String,
    pub server_verifying_key_hex: String,
    pub pairing_id_hex: String,
    pub nonce_hex: String,
    pub issued_ms: u64,
    pub expires_ms: u64,
    pub token_hex: String,
    pub real_drivers_enabled: bool,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct LocalPolicyInput {
    pub allowed_desktop_apps: Vec<String>,
    pub allowed_browser_origins: Vec<String>,
    pub allow_mock_build: bool,
    pub allow_mock_android: bool,
    #[serde(default)]
    pub allow_file_read: bool,
    #[serde(default)]
    pub allow_file_write: bool,
    #[serde(default)]
    pub allow_browser_relay: bool,
    #[serde(default)]
    pub require_confirmation_for_destructive: bool,
    #[serde(default)]
    pub allowed_workspace_roots: Vec<String>,
    #[serde(default)]
    pub allow_screen_capture_opt_in: bool,
    #[serde(default)]
    pub allow_desktop_input_opt_in: bool,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NativeExecConfigInput {
    pub enabled: bool,
    pub workspace_id: Option<String>,
    pub workspace_root: Option<String>,
    pub cache_enabled: bool,
    pub max_cache_bytes: Option<usize>,
    #[serde(default)]
    pub allowed_operations: Vec<String>,
    #[serde(default)]
    pub allowlisted_profiles: Vec<String>,
    #[serde(default)]
    pub cache_max_entries: Option<u32>,
    #[serde(default)]
    pub watch_filesystem: Option<bool>,
    #[serde(default)]
    pub max_concurrent_jobs: Option<u32>,
    #[serde(default)]
    pub timeout_secs: Option<u64>,
    #[serde(default)]
    pub max_output_bytes: Option<u64>,
    #[serde(default)]
    pub encoding_mode: Option<String>,
}

/// Canonical account/origin scope binding tuple:
/// `(canonical_server_origin, os_user, tenant_id, owner_id, device_id)`.
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ScopeBindingKey {
    pub canonical_server_origin: String,
    pub os_user: String,
    pub tenant_id: String,
    pub owner_id: String,
    pub device_id: String,
}

impl ScopeBindingKey {
    pub fn new(
        server_origin: &str,
        os_user: &str,
        tenant_id: &str,
        owner_id: &str,
        device_id: &str,
    ) -> Result<Self, ServiceError> {
        let parsed = Url::parse(server_origin.trim()).map_err(|_| {
            ServiceError::recoverable("INVALID_SERVER_ORIGIN", "server origin must be a valid URL")
        })?;
        if parsed.scheme() != "https"
            || parsed.host_str().is_none()
            || !parsed.username().is_empty()
            || parsed.password().is_some()
            || parsed.path() != "/"
            || parsed.query().is_some()
            || parsed.fragment().is_some()
        {
            return Err(ServiceError::recoverable(
                "INVALID_SERVER_ORIGIN",
                "server origin must be a canonical https:// origin without path/query/credentials",
            ));
        }
        let canonical = parsed.origin().ascii_serialization();
        for (name, val) in [
            ("os_user", os_user),
            ("tenant_id", tenant_id),
            ("owner_id", owner_id),
            ("device_id", device_id),
        ] {
            let trimmed = val.trim();
            if trimmed.is_empty()
                || trimmed.len() > 256
                || trimmed.chars().any(char::is_control)
                || trimmed != val
            {
                return Err(ServiceError::recoverable(
                    "INVALID_SCOPE_BINDING",
                    format!("invalid scope binding field: {name}"),
                ));
            }
        }
        Ok(Self {
            canonical_server_origin: canonical,
            os_user: os_user.to_owned(),
            tenant_id: tenant_id.to_owned(),
            owner_id: owner_id.to_owned(),
            device_id: device_id.to_owned(),
        })
    }

    /// Deterministic SHA-256 hex storage key isolating persisted state per scope tuple.
    pub fn storage_key(&self) -> String {
        let mut h = Sha256::new();
        h.update(b"aiagent-device-scope-binding-v1");
        for part in [
            &self.canonical_server_origin,
            &self.os_user,
            &self.tenant_id,
            &self.owner_id,
            &self.device_id,
        ] {
            h.update((part.len() as u64).to_be_bytes());
            h.update(part.as_bytes());
        }
        let digest = h.finalize();
        aiagent_device_core::protocol::hex_digest(&digest)
    }

    /// Converts to `aiagent_device_core::Scope` for SQLite journal namespace isolation.
    pub fn to_core_scope(&self, device_identity_id: String) -> aiagent_device_core::Scope {
        aiagent_device_core::Scope {
            os_user: self.os_user.clone(),
            tenant_id: format!("{}|{}", self.canonical_server_origin, self.tenant_id),
            owner_user_id: self.owner_id.clone(),
            device_identity_id,
            device_id: self.device_id.clone(),
        }
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AuditQueryFilter {
    pub contains: Option<String>,
    pub limit: Option<usize>,
    pub only_unresolved_unknown: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AuditQueryResult {
    pub audit_entries: Vec<String>,
    pub journal_entries: Vec<JournalEntryDto>,
    pub total_audit_count: usize,
    pub unresolved_unknown_count: usize,
}
