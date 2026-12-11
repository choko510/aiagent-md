//! Multi-server profile registry types, server discovery contracts, connectivity diagnostics,
//! and strict QR pairing payload parsing/validation (R4 & R5).

use crate::auth::{ProductOrigin, is_strict_loopback_host, normalize_user_server_url};
use crate::error::TransportError;
use serde::{Deserialize, Serialize};
use serde_json::Value;

/// Maximum allowed byte length of a scanned QR pairing payload.
pub const MAX_PAIRING_QR_BYTES: usize = 2048;

/// Connection lifecycle state tracked per [`ServerProfile`].
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ServerConnectionState {
    #[default]
    Disconnected,
    Connecting,
    Connected,
    Degraded,
    AuthRequired,
    Error,
}

/// Persisted multi-server profile metadata (strictly credential-free).
///
/// Secrets (session cookies, CSRF tokens, bearer tokens) MUST NEVER be stored in
/// `ServerProfile`; they live exclusively in the OS `SecretStore` keyed via
/// [`crate::secret_store::scoped_secret_key`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ServerProfile {
    pub profile_id: String,
    pub display_name: String,
    pub canonical_origin: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub server_identity: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub account_id: Option<String>,
    #[serde(default)]
    pub connection_state: ServerConnectionState,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_connected_at: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub protocol_version: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub explicit_ca_pem_path: Option<String>,
}

impl ServerProfile {
    pub fn new(
        profile_id: impl Into<String>,
        display_name: impl Into<String>,
        raw_origin: &str,
    ) -> Result<Self, TransportError> {
        let profile_id = profile_id.into().trim().to_string();
        let display_name = display_name.into().trim().to_string();
        let canonical_origin = normalize_user_server_url(raw_origin)?;
        let profile = Self {
            profile_id,
            display_name,
            canonical_origin,
            server_identity: None,
            account_id: None,
            connection_state: ServerConnectionState::Disconnected,
            last_connected_at: None,
            protocol_version: None,
            explicit_ca_pem_path: None,
        };
        profile.validate()?;
        Ok(profile)
    }

    /// Validates profile identifier, display name, and canonical origin.
    pub fn validate(&self) -> Result<(), TransportError> {
        if self.profile_id.is_empty()
            || self.profile_id.len() > 64
            || !self
                .profile_id
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.'))
        {
            return Err(TransportError::Protocol(
                "invalid server profile_id (must be 1..=64 safe ASCII chars)".to_string(),
            ));
        }
        if self.display_name.trim().is_empty() || self.display_name.len() > 128 {
            return Err(TransportError::Protocol(
                "invalid server profile display_name".to_string(),
            ));
        }
        let normalized = normalize_user_server_url(&self.canonical_origin)?;
        if normalized != self.canonical_origin {
            return Err(TransportError::InvalidOrigin(format!(
                "profile canonical_origin '{}' must be normalized ('{normalized}')",
                self.canonical_origin
            )));
        }
        Ok(())
    }

    /// Stable isolation scope key per `(profile_id, account_id)` used to segregate
    /// credentials, caches, history, and device identity.
    #[must_use]
    pub fn isolation_scope_key(&self) -> String {
        match self
            .account_id
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            Some(acct) => format!("{}:{acct}", self.profile_id),
            None => format!("{}:anonymous", self.profile_id),
        }
    }
}

/// Discovery document returned by `GET /.well-known/aiagent-md`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ServerDiscoveryDocument {
    pub protocol_version: String,
    pub server_identity: String,
    pub canonical_origin: String,
    pub api_base: String,
    #[serde(default)]
    pub auth_capabilities: Value,
    #[serde(default)]
    pub sse_capabilities: Value,
    #[serde(default)]
    pub device_gateway_capabilities: Value,
    #[serde(default)]
    pub client_compatibility: Value,
}

/// Validates that a fetched [`ServerDiscoveryDocument`]'s `canonicalOrigin` matches
/// `expected_origin` on `(scheme, host, port)` and never redirects to an arbitrary
/// or non-HTTPS non-loopback origin.
pub fn validate_discovery_origin(
    expected_origin: &ProductOrigin,
    doc: &ServerDiscoveryDocument,
) -> Result<(), TransportError> {
    if doc.protocol_version.trim().is_empty() {
        return Err(TransportError::Protocol(
            "discovery document missing protocolVersion".to_string(),
        ));
    }
    if doc.server_identity.trim().is_empty() {
        return Err(TransportError::Protocol(
            "discovery document missing serverIdentity".to_string(),
        ));
    }

    let normalized_canonical = normalize_user_server_url(&doc.canonical_origin)?;
    let Some((scheme, rest)) = normalized_canonical.split_once("://") else {
        return Err(TransportError::InvalidOrigin(
            "discovery canonicalOrigin missing scheme".to_string(),
        ));
    };
    let authority = rest.split('/').next().unwrap_or("");
    let default_port = if scheme == "https" { 443u16 } else { 80u16 };
    let (host, port) = parse_normalized_authority(authority, default_port)?;

    if scheme != "https" && !is_strict_loopback_host(&host) {
        return Err(TransportError::InvalidOrigin(format!(
            "discovery canonicalOrigin rejected non-HTTPS non-loopback origin '{}'",
            doc.canonical_origin
        )));
    }

    if !expected_origin.same_origin(scheme, &host, port) {
        return Err(TransportError::CrossOriginRedirect {
            from_origin: expected_origin.origin().to_string(),
            to_origin: normalized_canonical,
        });
    }

    Ok(())
}

fn parse_normalized_authority(
    authority: &str,
    default_port: u16,
) -> Result<(String, u16), TransportError> {
    if let Some(rest) = authority.strip_prefix('[') {
        let Some((ipv6, tail)) = rest.split_once(']') else {
            return Err(TransportError::InvalidOrigin(
                "unclosed IPv6 literal in discovery canonicalOrigin".to_string(),
            ));
        };
        let port = if tail.is_empty() {
            default_port
        } else if let Some(p) = tail.strip_prefix(':') {
            p.parse::<u16>().map_err(|_| {
                TransportError::InvalidOrigin("invalid port in discovery canonicalOrigin".into())
            })?
        } else {
            return Err(TransportError::InvalidOrigin(
                "invalid authority in discovery canonicalOrigin".to_string(),
            ));
        };
        return Ok((ipv6.to_ascii_lowercase(), port));
    }
    match authority.rsplit_once(':') {
        Some((h, p)) => {
            let port = p.parse::<u16>().map_err(|_| {
                TransportError::InvalidOrigin("invalid port in discovery canonicalOrigin".into())
            })?;
            Ok((h.to_ascii_lowercase(), port))
        }
        None => Ok((authority.to_ascii_lowercase(), default_port)),
    }
}

/// Structured result of [`crate::ProductClient::probe_connectivity`].
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ConnectivityDiagnostics {
    pub origin: String,
    pub discovery_ok: bool,
    pub tls_ok: bool,
    pub latency_ms: u64,
    pub auth_status: String,
    pub sse_capable: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub protocol_version: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub server_identity: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

/// Strictly validated QR code server registration payload (R5).
///
/// Security invariants:
/// - NEVER carries long-lived tokens, passwords, secrets, cookies, or private keys.
/// - `server_url` is validated via [`normalize_user_server_url`] (HTTPS or loopback only).
/// - Always sets `requires_user_confirmation = true` and `grants_device_agent_permissions = false`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PairingQrPayload {
    pub protocol_version: u32,
    pub server_url: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub server_identity: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub enrollment_ref: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub display_name: Option<String>,
    pub requires_user_confirmation: bool,
    pub grants_device_agent_permissions: bool,
}

const FORBIDDEN_QR_SECRET_KEYS: &[&str] = &[
    "token",
    "access_token",
    "accesstoken",
    "refresh_token",
    "refreshtoken",
    "bearer",
    "bearer_token",
    "password",
    "passwd",
    "secret",
    "api_key",
    "apikey",
    "private_key",
    "privatekey",
    "cookie",
    "session_cookie",
    "csrf",
    "csrf_token",
    "csrftoken",
    "auth",
    "authorization",
    "credential",
    "credentials",
];

fn is_forbidden_qr_key(key: &str) -> bool {
    let lower = key.trim().to_ascii_lowercase();
    FORBIDDEN_QR_SECRET_KEYS.contains(&lower.as_str())
        || lower.contains("password")
        || lower.contains("private_key")
        || lower.contains("privatekey")
        || lower.contains("secret")
        || lower.ends_with("_token")
}

/// Parses and strictly validates either:
/// - URI format: `aiagent://pair?v=1&url=...&server_id=...&ref=...`
/// - Versioned JSON format: `{"v":1,"url":"...","server_id":"...","ref":"..."}`
pub fn parse_pairing_qr_payload(raw: &str) -> Result<PairingQrPayload, TransportError> {
    let trimmed = raw.trim();
    if trimmed.is_empty() || trimmed.len() > MAX_PAIRING_QR_BYTES {
        return Err(TransportError::Protocol(
            "QR pairing payload must be 1..=2048 bytes".to_string(),
        ));
    }

    if trimmed.starts_with('{') {
        parse_pairing_qr_json(trimmed)
    } else if let Some(rest) = trimmed.strip_prefix("aiagent://pair") {
        parse_pairing_qr_uri(rest)
    } else {
        Err(TransportError::Protocol(
            "unsupported QR pairing payload format (expected aiagent://pair?... or versioned JSON)"
                .to_string(),
        ))
    }
}

fn parse_pairing_qr_uri(rest: &str) -> Result<PairingQrPayload, TransportError> {
    let Some(query) = rest.strip_prefix('?') else {
        return Err(TransportError::Protocol(
            "aiagent://pair URI missing query parameters".to_string(),
        ));
    };

    let mut version: Option<u32> = None;
    let mut url: Option<String> = None;
    let mut server_id: Option<String> = None;
    let mut enrollment_ref: Option<String> = None;
    let mut display_name: Option<String> = None;

    for pair in query.split('&') {
        if pair.is_empty() {
            continue;
        }
        let Some((raw_k, raw_v)) = pair.split_once('=') else {
            return Err(TransportError::Protocol(
                "malformed query parameter in QR pairing URI".to_string(),
            ));
        };
        let key = percent_decode(raw_k)?;
        let val = percent_decode(raw_v)?;

        if is_forbidden_qr_key(&key) {
            return Err(TransportError::Protocol(format!(
                "QR pairing payload must not contain secret parameter '{key}'"
            )));
        }

        match key.as_str() {
            "v" | "version" | "protocolVersion" => {
                let v = val.parse::<u32>().map_err(|_| {
                    TransportError::Protocol("invalid protocol version in QR payload".to_string())
                })?;
                version = Some(v);
            }
            "url" | "server_url" | "serverUrl" => {
                url = Some(val);
            }
            "server_id" | "serverId" | "serverIdentity" => {
                if !val.trim().is_empty() {
                    server_id = Some(val.trim().to_string());
                }
            }
            "ref" | "enrollment_ref" | "enrollmentRef" => {
                if !val.trim().is_empty() {
                    enrollment_ref = Some(val.trim().to_string());
                }
            }
            "name" | "display_name" | "displayName" => {
                if !val.trim().is_empty() {
                    display_name = Some(val.trim().to_string());
                }
            }
            "grant_device" | "grantsDeviceAgentPermissions" | "autoApprove" | "auto_approve" => {
                if val.eq_ignore_ascii_case("true") || val == "1" {
                    return Err(TransportError::Protocol(
                        "QR pairing payload cannot implicitly grant device agent permissions or auto-approve"
                            .to_string(),
                    ));
                }
            }
            _ => {
                return Err(TransportError::Protocol(format!(
                    "unknown parameter '{key}' in QR pairing URI"
                )));
            }
        }
    }

    finalize_pairing_qr(version, url, server_id, enrollment_ref, display_name)
}

fn parse_pairing_qr_json(raw: &str) -> Result<PairingQrPayload, TransportError> {
    let val: Value = serde_json::from_str(raw)
        .map_err(|e| TransportError::Parse(format!("invalid QR pairing JSON: {e}")))?;
    let Some(obj) = val.as_object() else {
        return Err(TransportError::Protocol(
            "QR pairing JSON must be an object".to_string(),
        ));
    };

    reject_forbidden_keys_recursive(&val)?;

    if obj
        .get("grantsDeviceAgentPermissions")
        .and_then(Value::as_bool)
        .unwrap_or(false)
        || obj
            .get("grants_device_agent_permissions")
            .and_then(Value::as_bool)
            .unwrap_or(false)
        || obj
            .get("autoApprove")
            .and_then(Value::as_bool)
            .unwrap_or(false)
    {
        return Err(TransportError::Protocol(
            "QR pairing payload cannot implicitly grant device agent permissions or auto-approve"
                .to_string(),
        ));
    }

    let version = obj
        .get("v")
        .or_else(|| obj.get("protocolVersion"))
        .or_else(|| obj.get("protocol_version"))
        .and_then(Value::as_u64)
        .and_then(|n| u32::try_from(n).ok());

    let url = obj
        .get("url")
        .or_else(|| obj.get("serverUrl"))
        .or_else(|| obj.get("server_url"))
        .and_then(Value::as_str)
        .map(ToString::to_string);

    let server_id = obj
        .get("server_id")
        .or_else(|| obj.get("serverId"))
        .or_else(|| obj.get("serverIdentity"))
        .or_else(|| obj.get("server_identity"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToString::to_string);

    let enrollment_ref = obj
        .get("ref")
        .or_else(|| obj.get("enrollmentRef"))
        .or_else(|| obj.get("enrollment_ref"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToString::to_string);

    let display_name = obj
        .get("name")
        .or_else(|| obj.get("displayName"))
        .or_else(|| obj.get("display_name"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToString::to_string);

    finalize_pairing_qr(version, url, server_id, enrollment_ref, display_name)
}

fn reject_forbidden_keys_recursive(val: &Value) -> Result<(), TransportError> {
    match val {
        Value::Object(map) => {
            for (k, v) in map {
                if is_forbidden_qr_key(k) {
                    return Err(TransportError::Protocol(format!(
                        "QR pairing payload must not contain secret field '{k}'"
                    )));
                }
                reject_forbidden_keys_recursive(v)?;
            }
        }
        Value::Array(arr) => {
            for item in arr {
                reject_forbidden_keys_recursive(item)?;
            }
        }
        _ => {}
    }
    Ok(())
}

fn finalize_pairing_qr(
    version: Option<u32>,
    url: Option<String>,
    server_identity: Option<String>,
    enrollment_ref: Option<String>,
    display_name: Option<String>,
) -> Result<PairingQrPayload, TransportError> {
    let protocol_version = version.ok_or_else(|| {
        TransportError::Protocol("QR pairing payload missing protocol version (v=1)".to_string())
    })?;
    if protocol_version != 1 {
        return Err(TransportError::Protocol(format!(
            "unsupported QR pairing protocol version {protocol_version}; expected 1"
        )));
    }

    let raw_url = url.ok_or_else(|| {
        TransportError::Protocol("QR pairing payload missing server url".to_string())
    })?;
    let server_url = normalize_user_server_url(&raw_url)?;

    if let Some(ref sid) = server_identity
        && (sid.len() > 128 || sid.chars().any(char::is_control))
    {
        return Err(TransportError::Protocol(
            "invalid server_id in QR pairing payload".to_string(),
        ));
    }
    if let Some(ref r) = enrollment_ref
        && (r.len() > 128 || r.chars().any(|c| c.is_control() || c.is_whitespace()))
    {
        return Err(TransportError::Protocol(
            "invalid enrollment ref in QR pairing payload".to_string(),
        ));
    }

    Ok(PairingQrPayload {
        protocol_version,
        server_url,
        server_identity,
        enrollment_ref,
        display_name,
        requires_user_confirmation: true,
        grants_device_agent_permissions: false,
    })
}

fn percent_decode(input: &str) -> Result<String, TransportError> {
    let bytes = input.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        match bytes[i] {
            b'+' => {
                out.push(b' ');
                i += 1;
            }
            b'%' => {
                if i + 2 >= bytes.len() {
                    return Err(TransportError::Protocol(
                        "truncated percent-encoding in QR URI".to_string(),
                    ));
                }
                let hi = hex_val(bytes[i + 1]).ok_or_else(|| {
                    TransportError::Protocol("invalid percent-encoding in QR URI".to_string())
                })?;
                let lo = hex_val(bytes[i + 2]).ok_or_else(|| {
                    TransportError::Protocol("invalid percent-encoding in QR URI".to_string())
                })?;
                out.push((hi << 4) | lo);
                i += 3;
            }
            b => {
                out.push(b);
                i += 1;
            }
        }
    }
    String::from_utf8(out)
        .map_err(|_| TransportError::Protocol("non-UTF-8 percent-encoded QR URI".to_string()))
}

fn hex_val(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}
