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

/// Profile-bound QR pairing bundle scanned or imported from the paired UI.
///
/// SECURITY INVARIANT:
/// - Strictly separate from UI login credentials/cookies (no auth tokens allowed).
/// - Never grants PC control or bypasses local consent (`real_drivers_enabled` is always `false`).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields, rename_all = "camelCase")]
pub struct QrPairingBundle {
    pub version: String,
    pub profile_id: String,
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
    #[serde(default)]
    pub ca_pin_sha256: Option<String>,
}

/// Validated profile-bound enrollment plan produced from a `QrPairingBundle`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ProfileBoundEnrollmentPlan {
    pub profile_id: String,
    pub ca_pin_sha256: Option<String>,
    pub request: PairingStartRequest,
}

fn validate_clean_id(val: &str, field: &str, max_len: usize) -> Result<String, ServiceError> {
    let trimmed = val.trim();
    if trimmed.is_empty() || trimmed.len() > max_len || trimmed.bytes().any(|b| b < 32 || b == 127)
    {
        return Err(ServiceError::recoverable(
            "INVALID_QR_PAIRING_BUNDLE",
            format!("{field} is empty, too long, or contains control characters"),
        ));
    }
    Ok(trimmed.to_owned())
}

fn validate_hex_len(val: &str, expected_chars: usize, field: &str) -> Result<String, ServiceError> {
    let trimmed = val.trim().to_ascii_lowercase();
    if trimmed.len() != expected_chars || !trimmed.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(ServiceError::recoverable(
            "INVALID_QR_PAIRING_BUNDLE",
            format!("{field} must be {expected_chars} hex characters"),
        ));
    }
    Ok(trimmed)
}

impl QrPairingBundle {
    /// Parses a QR pairing bundle from JSON or an `aiagent-pair://v1?...` URI and validates
    /// all fields, timestamps, explicit `wss://` origins, and optional SHA-256 CA pin.
    pub fn parse_and_validate(raw: &str, now_ms: u64) -> Result<Self, ServiceError> {
        let trimmed = raw.trim();
        if trimmed.is_empty() || trimmed.len() > 8192 {
            return Err(ServiceError::recoverable(
                "INVALID_QR_PAIRING_BUNDLE",
                "QR pairing bundle is empty or exceeds 8 KiB",
            ));
        }

        let bundle: Self = if trimmed.starts_with('{') {
            serde_json::from_str(trimmed).map_err(|_| {
                ServiceError::recoverable(
                    "INVALID_QR_PAIRING_BUNDLE",
                    "malformed or unexpected fields in QR pairing JSON",
                )
            })?
        } else if trimmed.starts_with("aiagent-pair://") {
            let parsed = Url::parse(trimmed).map_err(|_| {
                ServiceError::recoverable("INVALID_QR_PAIRING_BUNDLE", "malformed aiagent-pair URI")
            })?;
            let version = parsed.host_str().unwrap_or("").trim().to_owned();
            let mut map = std::collections::BTreeMap::<String, String>::new();
            for (k, v) in parsed.query_pairs() {
                if map.insert(k.into_owned(), v.into_owned()).is_some() {
                    return Err(ServiceError::recoverable(
                        "INVALID_QR_PAIRING_BUNDLE",
                        "duplicate query parameter in QR pairing URI",
                    ));
                }
            }
            let take = |m: &mut std::collections::BTreeMap<String, String>, k: &str| {
                m.remove(k).ok_or_else(|| {
                    ServiceError::recoverable(
                        "INVALID_QR_PAIRING_BUNDLE",
                        format!("missing required QR parameter '{k}'"),
                    )
                })
            };
            let issued_ms = take(&mut map, "issuedMs")?.parse::<u64>().map_err(|_| {
                ServiceError::recoverable("INVALID_QR_PAIRING_BUNDLE", "invalid issuedMs")
            })?;
            let expires_ms = take(&mut map, "expiresMs")?.parse::<u64>().map_err(|_| {
                ServiceError::recoverable("INVALID_QR_PAIRING_BUNDLE", "invalid expiresMs")
            })?;
            let bundle = Self {
                version: if version == "v1" {
                    "1".to_owned()
                } else {
                    version
                },
                profile_id: take(&mut map, "profileId")?,
                pair_url: take(&mut map, "pairUrl")?,
                connect_url: take(&mut map, "connectUrl")?,
                tenant_id: take(&mut map, "tenantId")?,
                owner_user_id: take(&mut map, "ownerUserId")?,
                device_identity_id: take(&mut map, "deviceIdentityId")?,
                device_id: take(&mut map, "deviceId")?,
                workspace_id: take(&mut map, "workspaceId")?,
                task_id: take(&mut map, "taskId")?,
                server_verifying_key_hex: take(&mut map, "serverVerifyingKeyHex")?,
                pairing_id_hex: take(&mut map, "pairingIdHex")?,
                nonce_hex: take(&mut map, "nonceHex")?,
                issued_ms,
                expires_ms,
                token_hex: take(&mut map, "tokenHex")?,
                ca_pin_sha256: map.remove("caPinSha256"),
            };
            if !map.is_empty() {
                return Err(ServiceError::recoverable(
                    "INVALID_QR_PAIRING_BUNDLE",
                    "unexpected query parameters in QR pairing URI",
                ));
            }
            bundle
        } else {
            return Err(ServiceError::recoverable(
                "INVALID_QR_PAIRING_BUNDLE",
                "QR pairing bundle must be JSON or aiagent-pair:// URI",
            ));
        };

        if !matches!(bundle.version.trim(), "1" | "3.0") {
            return Err(ServiceError::recoverable(
                "UNSUPPORTED_QR_PAIRING_VERSION",
                "unsupported QR pairing bundle version",
            ));
        }
        let profile_id = validate_clean_id(&bundle.profile_id, "profileId", 128)?;
        let tenant_id = validate_clean_id(&bundle.tenant_id, "tenantId", 128)?;
        let owner_user_id = validate_clean_id(&bundle.owner_user_id, "ownerUserId", 128)?;
        let device_identity_id =
            validate_clean_id(&bundle.device_identity_id, "deviceIdentityId", 128)?;
        let device_id = validate_clean_id(&bundle.device_id, "deviceId", 128)?;
        let workspace_id = validate_clean_id(&bundle.workspace_id, "workspaceId", 128)?;
        let task_id = validate_clean_id(&bundle.task_id, "taskId", 128)?;

        if bundle.expires_ms <= bundle.issued_ms || now_ms >= bundle.expires_ms {
            return Err(ServiceError::recoverable(
                "QR_PAIRING_BUNDLE_EXPIRED",
                "QR pairing bundle has expired or has invalid timestamps",
            ));
        }

        let pair_parsed = Url::parse(bundle.pair_url.trim()).map_err(|_| {
            ServiceError::recoverable("INVALID_QR_PAIRING_BUNDLE", "invalid pairUrl")
        })?;
        let connect_parsed = Url::parse(bundle.connect_url.trim()).map_err(|_| {
            ServiceError::recoverable("INVALID_QR_PAIRING_BUNDLE", "invalid connectUrl")
        })?;
        if pair_parsed.scheme() != "wss"
            || connect_parsed.scheme() != "wss"
            || pair_parsed.host_str().is_none()
            || connect_parsed.host_str().is_none()
            || pair_parsed.origin() != connect_parsed.origin()
        {
            return Err(ServiceError::recoverable(
                "INVALID_QR_PAIRING_BUNDLE",
                "pairUrl and connectUrl must be explicit wss:// URLs sharing the same origin",
            ));
        }

        let server_verifying_key_hex = validate_hex_len(
            &bundle.server_verifying_key_hex,
            64,
            "serverVerifyingKeyHex",
        )?;
        let pairing_id_hex = validate_hex_len(&bundle.pairing_id_hex, 32, "pairingIdHex")?;
        let nonce_hex = validate_hex_len(&bundle.nonce_hex, 64, "nonceHex")?;
        let token_hex = validate_hex_len(&bundle.token_hex, 64, "tokenHex")?;
        let ca_pin_sha256 = match bundle.ca_pin_sha256.as_deref() {
            Some(pin) if !pin.trim().is_empty() => Some(validate_hex_len(pin, 64, "caPinSha256")?),
            _ => None,
        };

        Ok(Self {
            version: bundle.version.trim().to_owned(),
            profile_id,
            pair_url: pair_parsed.into(),
            connect_url: connect_parsed.into(),
            tenant_id,
            owner_user_id,
            device_identity_id,
            device_id,
            workspace_id,
            task_id,
            server_verifying_key_hex,
            pairing_id_hex,
            nonce_hex,
            issued_ms: bundle.issued_ms,
            expires_ms: bundle.expires_ms,
            token_hex,
            ca_pin_sha256,
        })
    }

    /// Converts into a `PairingStartRequest` with `real_drivers_enabled` strictly forced to `false`
    /// so pairing never implicitly grants PC control or bypasses local consent.
    pub fn to_pairing_start_request(&self) -> PairingStartRequest {
        PairingStartRequest {
            pair_url: self.pair_url.clone(),
            connect_url: self.connect_url.clone(),
            tenant_id: self.tenant_id.clone(),
            owner_user_id: self.owner_user_id.clone(),
            device_identity_id: self.device_identity_id.clone(),
            device_id: self.device_id.clone(),
            workspace_id: self.workspace_id.clone(),
            task_id: self.task_id.clone(),
            server_verifying_key_hex: self.server_verifying_key_hex.clone(),
            pairing_id_hex: self.pairing_id_hex.clone(),
            nonce_hex: self.nonce_hex.clone(),
            issued_ms: self.issued_ms,
            expires_ms: self.expires_ms,
            token_hex: self.token_hex.clone(),
            real_drivers_enabled: false,
        }
    }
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
