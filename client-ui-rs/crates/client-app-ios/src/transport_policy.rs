//! Strict HTTPS-only transport policy and custom-scheme WebView navigation guard for iOS.

use serde::{Deserialize, Serialize};

#[cfg(all(not(debug_assertions), not(test), feature = "allow-loopback-http"))]
compile_error!(
    "The `allow-loopback-http` feature is forbidden in release builds; iOS production builds must use HTTPS."
);

/// Custom WKURLSchemeHandler scheme used to serve Rust-authored local shell HTML.
pub const IOS_APP_SCHEME: &str = "aiagent-app";

/// Canonical iOS Keychain accessibility attribute required by security policy.
pub const IOS_KEYCHAIN_ACCESSIBILITY: &str = "kSecAttrAccessibleWhenUnlockedThisDeviceOnly";

/// Maximum allowed length for a backend origin URL.
#[cfg(any(target_os = "ios", test))]
const MAX_ORIGIN_LEN: usize = 512;

/// Keychain storage contract advertised by Rust to the Swift `KeychainSecretStore` bridge.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct IosKeychainContract {
    pub service_name: String,
    pub accessibility: String,
    pub synchronizable: bool,
    pub forbid_user_defaults_fallback: bool,
}

impl Default for IosKeychainContract {
    fn default() -> Self {
        #[cfg(not(target_os = "ios"))]
        let service_name = client_transport::IosKeychainPolicy::default().service_name;
        #[cfg(target_os = "ios")]
        let service_name = "aiagent.ios.keychain.session".to_string();

        Self {
            service_name,
            accessibility: IOS_KEYCHAIN_ACCESSIBILITY.to_string(),
            synchronizable: false,
            forbid_user_defaults_fallback: true,
        }
    }
}

/// Validates and normalizes an HTTPS-only backend base URL (always strict HTTPS).
///
/// Rejects plaintext `http://`, `ws://`, `file://`, `javascript:`, userinfo (`@`),
/// query strings (`?`), fragments (`#`), whitespace, and control characters.
pub fn validate_https_origin(raw: &str) -> Result<String, String> {
    #[cfg(not(target_os = "ios"))]
    {
        let origin = client_transport::ProductOrigin::parse(raw)
            .map_err(|err| format!("invalid HTTPS origin: {err}"))?;
        let base_path = origin.base_path();
        Ok(format!("{}{}", origin.origin(), base_path))
    }

    #[cfg(target_os = "ios")]
    {
        validate_https_origin_pure_rust(raw)
    }
}

/// Validates a backend base URL for session initialization:
/// strict HTTPS-only in default/release builds, allowing loopback `http://` strictly
/// when the `allow-loopback-http` feature is enabled in debug/test builds.
pub fn validate_session_origin(raw: &str) -> Result<String, String> {
    #[cfg(all(not(target_os = "ios"), feature = "allow-loopback-http"))]
    {
        let origin = client_transport::ProductOrigin::parse_allowing_loopback_http(raw)
            .map_err(|err| format!("invalid backend origin: {err}"))?;
        let base_path = origin.base_path();
        Ok(format!("{}{}", origin.origin(), base_path))
    }

    #[cfg(not(all(not(target_os = "ios"), feature = "allow-loopback-http")))]
    {
        validate_https_origin(raw)
    }
}

/// Pure-Rust strict HTTPS origin validator mirroring `client_transport::ProductOrigin::parse`.
#[cfg(any(target_os = "ios", test))]
pub(crate) fn validate_https_origin_pure_rust(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() || trimmed.len() > MAX_ORIGIN_LEN {
        return Err("base URL must be 1..=512 characters".to_string());
    }
    if trimmed.chars().any(|c| c.is_control() || c.is_whitespace()) {
        return Err("base URL must not contain whitespace or control characters".to_string());
    }
    if trimmed.contains('?') || trimmed.contains('#') {
        return Err("base URL must not include query or fragment".to_string());
    }
    let Some((scheme_raw, rest)) = trimmed.split_once("://") else {
        return Err("base URL must specify https:// scheme".to_string());
    };
    if !scheme_raw.eq_ignore_ascii_case("https") {
        return Err(format!(
            "unsupported scheme '{scheme_raw}'; only https:// is allowed"
        ));
    }
    let (authority, path_part) = match rest.find('/') {
        Some(idx) => (&rest[..idx], &rest[idx..]),
        None => (rest, ""),
    };
    if authority.is_empty() {
        return Err("missing host in base URL".to_string());
    }
    if authority.contains('@') {
        return Err("userinfo credentials are forbidden in base URL".to_string());
    }
    let host_part = authority.split(':').next().unwrap_or("");
    if host_part.is_empty() {
        return Err("missing host in base URL".to_string());
    }
    let clean_path = path_part.trim_end_matches('/');
    Ok(format!(
        "https://{}{}",
        authority.to_ascii_lowercase(),
        clean_path
    ))
}

/// Validates whether a WKWebView navigation target is allowed.
///
/// Only `aiagent-app://` local Rust-authored shell URLs are permitted inside the WebView.
/// Arbitrary external `http://`, `https://`, `file://`, `javascript:`, and `data:` navigations
/// are strictly blocked to prevent wrapping external web apps or exfiltrating session state.
#[must_use]
pub fn is_allowed_webview_navigation(url: &str) -> bool {
    let trimmed = url.trim();
    if trimmed.is_empty() || trimmed.chars().any(|c| c.is_control() || c.is_whitespace()) {
        return false;
    }
    let Some((scheme, rest)) = trimmed.split_once("://") else {
        return false;
    };
    scheme.eq_ignore_ascii_case(IOS_APP_SCHEME) && !rest.is_empty()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pure_rust_https_validator_matches_strict_https_policy() {
        assert_eq!(
            validate_https_origin_pure_rust("https://API.Example.com/v1/"),
            Ok("https://api.example.com/v1".to_string())
        );
        assert!(validate_https_origin_pure_rust("http://api.example.com").is_err());
        assert!(validate_https_origin_pure_rust("ws://api.example.com").is_err());
        assert!(validate_https_origin_pure_rust("https://user:pass@api.example.com").is_err());
        assert!(validate_https_origin_pure_rust("https://api.example.com?a=1").is_err());
        assert!(validate_https_origin_pure_rust("").is_err());
    }
}
