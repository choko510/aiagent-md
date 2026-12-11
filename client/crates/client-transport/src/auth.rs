use crate::error::TransportError;
use std::fmt;
use std::time::Duration;

#[cfg(all(not(debug_assertions), not(test), feature = "allow-loopback-http"))]
compile_error!(
    "The `allow-loopback-http` feature is forbidden in release builds; production clients must use HTTPS."
);

const MAX_ORIGIN_LEN: usize = 512;

/// In-memory secret wrapper that redacts itself in `Debug`/`Display` and zeroes memory on drop.
#[derive(Clone, PartialEq, Eq)]
pub struct SecretString {
    inner: String,
}

impl SecretString {
    pub fn new(value: impl Into<String>) -> Result<Self, TransportError> {
        let s = value.into();
        if s.chars().any(|c| c == '\r' || c == '\n' || c == '\0') {
            return Err(TransportError::Protocol(
                "secret header value contains unsafe control characters".to_string(),
            ));
        }
        Ok(Self { inner: s })
    }

    pub fn expose(&self) -> &str {
        &self.inner
    }

    pub fn is_empty(&self) -> bool {
        self.inner.is_empty()
    }
}

impl fmt::Debug for SecretString {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("<REDACTED>")
    }
}

impl fmt::Display for SecretString {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("<REDACTED>")
    }
}

impl Drop for SecretString {
    fn drop(&mut self) {
        // SAFETY: clearing UTF-8 bytes to zero before dropping the String buffer.
        unsafe {
            for b in self.inner.as_bytes_mut() {
                std::ptr::write_volatile(b, 0);
            }
        }
        self.inner.clear();
    }
}

/// Alias for a redacted token wrapper backed by zeroizing [`SecretString`].
pub type RedactedToken = SecretString;

/// Supported authentication modes for `/v1/auth/*` and `/v1/ui/*`.
#[derive(Clone, Default, PartialEq, Eq)]
pub enum AuthCredentials {
    #[default]
    None,
    Bearer(SecretString),
    SessionCookie {
        cookie: SecretString,
        csrf_token: Option<SecretString>,
    },
}

/// Compatibility alias for [`AuthCredentials`].
pub type AuthConfig = AuthCredentials;

impl AuthCredentials {
    pub fn bearer(token: impl Into<String>) -> Result<Self, TransportError> {
        let trimmed = token.into().trim().to_string();
        if trimmed.is_empty() {
            return Err(TransportError::Protocol(
                "bearer token cannot be empty".to_string(),
            ));
        }
        Ok(Self::Bearer(SecretString::new(trimmed)?))
    }

    pub fn session_cookie(
        cookie: impl Into<String>,
        csrf_token: Option<String>,
    ) -> Result<Self, TransportError> {
        let c = cookie.into().trim().to_string();
        if c.is_empty() {
            return Err(TransportError::Protocol(
                "session cookie cannot be empty".to_string(),
            ));
        }
        let csrf = match csrf_token {
            Some(t) if !t.trim().is_empty() => Some(SecretString::new(t.trim())?),
            _ => None,
        };
        Ok(Self::SessionCookie {
            cookie: SecretString::new(c)?,
            csrf_token: csrf,
        })
    }

    pub fn auth_mode_label(&self) -> &'static str {
        match self {
            Self::None => "unauthenticated",
            Self::Bearer(_) => "bearer",
            Self::SessionCookie { .. } => "session_cookie",
        }
    }
}

impl fmt::Debug for AuthCredentials {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::None => f.write_str("AuthCredentials::None"),
            Self::Bearer(_) => f.write_str("AuthCredentials::Bearer(<REDACTED>)"),
            Self::SessionCookie { csrf_token, .. } => f
                .debug_struct("AuthCredentials::SessionCookie")
                .field("cookie", &"<REDACTED>")
                .field("csrf_token", &csrf_token.as_ref().map(|_| "<REDACTED>"))
                .finish(),
        }
    }
}

/// Returns true only for strict loopback hosts (`127.0.0.1`, `localhost`, `::1`).
pub fn is_strict_loopback_host(host: &str) -> bool {
    let bare = host.trim_start_matches('[').trim_end_matches(']');
    bare.eq_ignore_ascii_case("localhost") || bare == "127.0.0.1" || bare == "::1"
}

/// Origin scheme policy for [`ProductOrigin`].
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum OriginPolicy {
    /// Fail-closed production policy: HTTPS only, no plaintext HTTP fallback.
    #[default]
    StrictHttps,
    /// Debug/test-only policy allowing `http://` strictly for loopback hosts
    /// (`127.0.0.1`, `localhost`, `[::1]`).
    #[cfg(feature = "allow-loopback-http")]
    AllowLoopbackHttp,
}

/// Redirect handling policy for [`ProductClientConfig`].
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum RedirectPolicy {
    /// Reject all HTTP 3xx redirects (safest default; prevents credential leakage).
    #[default]
    Forbid,
    /// Allow redirects strictly within the exact same `(scheme, host, port)` origin.
    SameOriginOnly { max_redirects: usize },
}

/// TLS root CA trust policy for [`ProductClientConfig`].
///
/// Certificate and hostname verification are ALWAYS enabled (fail-closed).
/// There is intentionally no option to disable certificate validation.
#[derive(Clone, PartialEq, Eq, Default)]
pub enum TlsTrustPolicy {
    /// Trust OS native root CAs (via `rustls-tls-native-roots`) plus bundled WebPKI roots.
    #[default]
    SystemRoots,
    /// Trust OS native root CAs plus an explicit private CA certificate in PEM format.
    ExplicitCaPem { pem_bytes: Vec<u8> },
}

impl fmt::Debug for TlsTrustPolicy {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::SystemRoots => f.write_str("TlsTrustPolicy::SystemRoots"),
            Self::ExplicitCaPem { pem_bytes } => f
                .debug_struct("TlsTrustPolicy::ExplicitCaPem")
                .field("pem_bytes_len", &pem_bytes.len())
                .finish(),
        }
    }
}

/// Normalizes a user-entered server URL or bare hostname into a canonical origin URL.
///
/// Rules:
/// - Defaults bare hostnames (e.g. `spaces.example.com` or `spaces.example.com:8443`) to `https://`.
/// - Allows `http://` ONLY for strict loopback hosts (`127.0.0.1`, `localhost`, `[::1]`).
/// - Rejects non-loopback `http://`, unsupported schemes, userinfo (`@`), query (`?`), fragment (`#`),
///   whitespace/control characters, and `..` path traversal.
/// - Lowercases scheme and host, omits default ports (`:443` / `:80`), and strips trailing `/`.
pub fn normalize_user_server_url(raw: &str) -> Result<String, TransportError> {
    let trimmed = raw.trim();
    if trimmed.is_empty() || trimmed.len() > MAX_ORIGIN_LEN {
        return Err(TransportError::InvalidOrigin(
            "server URL must be 1..=512 characters".to_string(),
        ));
    }
    if trimmed.chars().any(|c| c.is_control() || c.is_whitespace()) {
        return Err(TransportError::InvalidOrigin(
            "server URL must not contain whitespace or control characters".to_string(),
        ));
    }
    if trimmed.contains('?') || trimmed.contains('#') {
        return Err(TransportError::InvalidOrigin(
            "server URL must not include query or fragment".to_string(),
        ));
    }
    if trimmed.starts_with('/') || trimmed.starts_with(':') {
        return Err(TransportError::InvalidOrigin(
            "server URL must start with a valid scheme or hostname".to_string(),
        ));
    }

    let (scheme, rest) = if let Some((scheme_raw, after)) = trimmed.split_once("://") {
        let s = scheme_raw.to_ascii_lowercase();
        if s != "https" && s != "http" {
            return Err(TransportError::InvalidOrigin(format!(
                "unsupported scheme '{scheme_raw}'; only https:// (or loopback http://) is allowed"
            )));
        }
        (s, after)
    } else {
        ("https".to_string(), trimmed)
    };

    let (authority, path_part) = match rest.find('/') {
        Some(idx) => (&rest[..idx], &rest[idx..]),
        None => (rest, ""),
    };
    if authority.is_empty() {
        return Err(TransportError::InvalidOrigin(
            "missing host in server URL".to_string(),
        ));
    }
    if authority.contains('@') {
        return Err(TransportError::InvalidOrigin(
            "userinfo credentials are forbidden in server URL".to_string(),
        ));
    }

    let default_port = if scheme == "https" { 443u16 } else { 80u16 };
    let (host, port) = parse_host_port_with_default(authority, default_port)?;

    if scheme == "http" && !is_strict_loopback_host(&host) {
        return Err(TransportError::InvalidOrigin(format!(
            "plaintext http:// is only allowed for loopback hosts (127.0.0.1, localhost, [::1]); rejected '{host}'"
        )));
    }

    let base_path = path_part.trim_end_matches('/');
    validate_base_path(base_path)?;

    let host_fmt = if host.contains(':') && !host.starts_with('[') {
        format!("[{host}]")
    } else {
        host
    };
    let origin = if port == default_port {
        format!("{scheme}://{host_fmt}")
    } else {
        format!("{scheme}://{host_fmt}:{port}")
    };

    if base_path.is_empty() {
        Ok(origin)
    } else {
        Ok(format!("{origin}{base_path}"))
    }
}

/// Validated origin for the production HTTPS/TLS transport (`product_http`).
///
/// Enforces fail-closed HTTPS by default. Plaintext `http://` is rejected for all
/// non-loopback hosts, and is only accepted for strict loopback hosts when
/// `allow-loopback-http` is enabled and explicitly selected via [`OriginPolicy::AllowLoopbackHttp`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProductOrigin {
    scheme: String,
    host: String,
    port: u16,
    base_path: String,
    normalized_origin: String,
}

impl ProductOrigin {
    /// Parses a base URL under the strict production HTTPS-only policy.
    pub fn parse(raw: &str) -> Result<Self, TransportError> {
        Self::parse_with_policy(raw, OriginPolicy::StrictHttps)
    }

    /// Parses a base URL allowing plaintext `http://` strictly for loopback hosts
    /// (`127.0.0.1`, `localhost`, `[::1]`) when `allow-loopback-http` is enabled.
    #[cfg(feature = "allow-loopback-http")]
    pub fn parse_allowing_loopback_http(raw: &str) -> Result<Self, TransportError> {
        Self::parse_with_policy(raw, OriginPolicy::AllowLoopbackHttp)
    }

    pub fn parse_with_policy(raw: &str, policy: OriginPolicy) -> Result<Self, TransportError> {
        let trimmed = raw.trim();
        if trimmed.is_empty() || trimmed.len() > MAX_ORIGIN_LEN {
            return Err(TransportError::InvalidOrigin(
                "base URL must be 1..=512 characters".to_string(),
            ));
        }
        if trimmed.chars().any(|c| c.is_control() || c.is_whitespace()) {
            return Err(TransportError::InvalidOrigin(
                "base URL must not contain whitespace or control characters".to_string(),
            ));
        }
        if trimmed.contains('?') || trimmed.contains('#') {
            return Err(TransportError::InvalidOrigin(
                "base URL must not include query or fragment".to_string(),
            ));
        }

        let Some((scheme_raw, rest)) = trimmed.split_once("://") else {
            return Err(TransportError::InvalidOrigin(
                "base URL must specify https:// scheme".to_string(),
            ));
        };
        let scheme = scheme_raw.to_ascii_lowercase();
        let default_port = match scheme.as_str() {
            "https" => 443u16,
            "http" => 80u16,
            _ => {
                return Err(TransportError::InvalidOrigin(format!(
                    "unsupported scheme '{scheme_raw}'; only https:// is allowed"
                )));
            }
        };

        let (authority, path_part) = match rest.find('/') {
            Some(idx) => (&rest[..idx], &rest[idx..]),
            None => (rest, ""),
        };
        if authority.is_empty() {
            return Err(TransportError::InvalidOrigin(
                "missing host in base URL".to_string(),
            ));
        }
        if authority.contains('@') {
            return Err(TransportError::InvalidOrigin(
                "userinfo credentials are forbidden in base URL".to_string(),
            ));
        }

        let (host, port) = parse_host_port_with_default(authority, default_port)?;

        if scheme == "http" {
            match policy {
                OriginPolicy::StrictHttps => {
                    return Err(TransportError::InvalidOrigin(
                        "plaintext http:// is forbidden; use https://".to_string(),
                    ));
                }
                #[cfg(feature = "allow-loopback-http")]
                OriginPolicy::AllowLoopbackHttp => {
                    if !is_strict_loopback_host(&host) {
                        return Err(TransportError::InvalidOrigin(format!(
                            "plaintext http:// is only allowed for strict loopback hosts (127.0.0.1, localhost, [::1]); rejected '{host}'"
                        )));
                    }
                }
            }
        }

        let base_path = path_part.trim_end_matches('/').to_string();
        validate_base_path(&base_path)?;

        let host_fmt = if host.contains(':') && !host.starts_with('[') {
            format!("[{host}]")
        } else {
            host.clone()
        };
        let normalized_origin = if port == default_port {
            format!("{scheme}://{host_fmt}")
        } else {
            format!("{scheme}://{host_fmt}:{port}")
        };

        Ok(Self {
            scheme,
            host,
            port,
            base_path,
            normalized_origin,
        })
    }

    pub fn scheme(&self) -> &str {
        &self.scheme
    }

    pub fn is_https(&self) -> bool {
        self.scheme == "https"
    }

    pub fn host(&self) -> &str {
        &self.host
    }

    pub fn port(&self) -> u16 {
        self.port
    }

    pub fn base_path(&self) -> &str {
        &self.base_path
    }

    pub fn origin(&self) -> &str {
        &self.normalized_origin
    }

    pub fn full_path(&self, endpoint: &str) -> String {
        if self.base_path.is_empty() {
            endpoint.to_string()
        } else {
            format!("{}{}", self.base_path, endpoint)
        }
    }

    pub fn url_for(&self, endpoint_and_query: &str) -> String {
        format!(
            "{}{}",
            self.normalized_origin,
            self.full_path(endpoint_and_query)
        )
    }

    pub fn same_origin(&self, scheme: &str, host: &str, port: u16) -> bool {
        let host_bare = host
            .trim_start_matches('[')
            .trim_end_matches(']')
            .to_ascii_lowercase();
        let self_bare = self
            .host
            .trim_start_matches('[')
            .trim_end_matches(']')
            .to_ascii_lowercase();
        self.scheme.eq_ignore_ascii_case(scheme) && self_bare == host_bare && self.port == port
    }
}

/// Configuration for the production HTTPS/TLS [`crate::product_http::ProductClient`].
#[derive(Clone)]
pub struct ProductClientConfig {
    pub origin: ProductOrigin,
    pub auth: AuthCredentials,
    pub connect_timeout: Duration,
    pub read_timeout: Duration,
    pub overall_timeout: Duration,
    pub max_response_bytes: usize,
    pub max_download_bytes: usize,
    pub redirect_policy: RedirectPolicy,
    pub tls_trust_policy: TlsTrustPolicy,
    pub profile_id: Option<String>,
}

impl ProductClientConfig {
    pub fn new(origin: ProductOrigin, auth: AuthCredentials) -> Self {
        Self {
            origin,
            auth,
            connect_timeout: Duration::from_secs(5),
            read_timeout: Duration::from_secs(15),
            overall_timeout: Duration::from_secs(30),
            max_response_bytes: 4 * 1024 * 1024,
            max_download_bytes: 32 * 1024 * 1024,
            redirect_policy: RedirectPolicy::Forbid,
            tls_trust_policy: TlsTrustPolicy::SystemRoots,
            profile_id: None,
        }
    }

    #[must_use]
    pub fn with_tls_trust_policy(mut self, policy: TlsTrustPolicy) -> Self {
        self.tls_trust_policy = policy;
        self
    }

    #[must_use]
    pub fn with_profile_id(mut self, profile_id: impl Into<String>) -> Self {
        self.profile_id = Some(profile_id.into());
        self
    }
}

impl fmt::Debug for ProductClientConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ProductClientConfig")
            .field("origin", &self.origin)
            .field("auth", &self.auth)
            .field("connect_timeout", &self.connect_timeout)
            .field("read_timeout", &self.read_timeout)
            .field("overall_timeout", &self.overall_timeout)
            .field("max_response_bytes", &self.max_response_bytes)
            .field("max_download_bytes", &self.max_download_bytes)
            .field("redirect_policy", &self.redirect_policy)
            .field("tls_trust_policy", &self.tls_trust_policy)
            .field("profile_id", &self.profile_id)
            .finish()
    }
}

/// Validated HTTP origin configuration for the legacy pure-Rust read-only TCP client (`http.rs`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OriginConfig {
    host: String,
    port: u16,
    base_path: String,
    normalized_origin: String,
}

impl OriginConfig {
    /// Parses and validates a base URL such as `http://127.0.0.1:8080` or `http://localhost:8000`.
    pub fn parse(raw: &str) -> Result<Self, TransportError> {
        let trimmed = raw.trim();
        if trimmed.is_empty() || trimmed.len() > MAX_ORIGIN_LEN {
            return Err(TransportError::InvalidOrigin(
                "base URL must be 1..=512 characters".to_string(),
            ));
        }
        if trimmed.chars().any(|c| c.is_control() || c.is_whitespace()) {
            return Err(TransportError::InvalidOrigin(
                "base URL must not contain whitespace or control characters".to_string(),
            ));
        }
        if trimmed.contains('?') || trimmed.contains('#') {
            return Err(TransportError::InvalidOrigin(
                "base URL must not include query or fragment".to_string(),
            ));
        }

        let Some((scheme, rest)) = trimmed.split_once("://") else {
            return Err(TransportError::InvalidOrigin(
                "base URL must specify http:// scheme".to_string(),
            ));
        };
        if scheme.eq_ignore_ascii_case("https") {
            return Err(TransportError::InvalidOrigin(
                "https:// is not supported directly by pure-Rust std::net::TcpStream; use http:// loopback or local TLS proxy".to_string(),
            ));
        }
        if !scheme.eq_ignore_ascii_case("http") {
            return Err(TransportError::InvalidOrigin(format!(
                "unsupported scheme '{scheme}'; only http:// is allowed"
            )));
        }

        let (authority, path_part) = match rest.find('/') {
            Some(idx) => (&rest[..idx], &rest[idx..]),
            None => (rest, ""),
        };
        if authority.is_empty() {
            return Err(TransportError::InvalidOrigin(
                "missing host in base URL".to_string(),
            ));
        }
        if authority.contains('@') {
            return Err(TransportError::InvalidOrigin(
                "userinfo credentials are forbidden in base URL".to_string(),
            ));
        }

        let (host, port) = parse_host_port_with_default(authority, 80)?;
        let base_path = path_part.trim_end_matches('/').to_string();
        validate_base_path(&base_path)?;
        let host_fmt = if host.contains(':') && !host.starts_with('[') {
            format!("[{host}]")
        } else {
            host.clone()
        };
        let normalized_origin = if port == 80 {
            format!("http://{host_fmt}")
        } else {
            format!("http://{host_fmt}:{port}")
        };

        Ok(Self {
            host,
            port,
            base_path,
            normalized_origin,
        })
    }

    pub fn host(&self) -> &str {
        &self.host
    }

    pub fn port(&self) -> u16 {
        self.port
    }

    pub fn base_path(&self) -> &str {
        &self.base_path
    }

    pub fn origin(&self) -> &str {
        &self.normalized_origin
    }

    pub fn host_header(&self) -> String {
        let host_fmt = if self.host.contains(':') && !self.host.starts_with('[') {
            format!("[{}]", self.host)
        } else {
            self.host.clone()
        };
        if self.port == 80 {
            host_fmt
        } else {
            format!("{host_fmt}:{}", self.port)
        }
    }

    pub fn socket_addr_string(&self) -> String {
        let h = self.host.trim_start_matches('[').trim_end_matches(']');
        if h.contains(':') {
            format!("[{h}]:{}", self.port)
        } else {
            format!("{h}:{}", self.port)
        }
    }

    pub fn full_path(&self, endpoint: &str) -> String {
        if self.base_path.is_empty() {
            endpoint.to_string()
        } else {
            format!("{}{}", self.base_path, endpoint)
        }
    }
}

fn validate_base_path(base_path: &str) -> Result<(), TransportError> {
    if base_path.contains('\\')
        || base_path.split('/').any(|seg| {
            seg == ".."
                || seg.eq_ignore_ascii_case("%2e%2e")
                || seg.eq_ignore_ascii_case(".%2e")
                || seg.eq_ignore_ascii_case("%2e.")
        })
    {
        return Err(TransportError::InvalidOrigin(
            "base URL path must not contain '..' traversal segments".to_string(),
        ));
    }
    Ok(())
}

fn parse_host_port_with_default(
    authority: &str,
    default_port: u16,
) -> Result<(String, u16), TransportError> {
    if let Some(rest) = authority.strip_prefix('[') {
        let Some((ipv6, after_bracket)) = rest.split_once(']') else {
            return Err(TransportError::InvalidOrigin(
                "unclosed IPv6 literal in authority".to_string(),
            ));
        };
        if ipv6.is_empty() {
            return Err(TransportError::InvalidOrigin("empty IPv6 host".to_string()));
        }
        let port = if after_bracket.is_empty() {
            default_port
        } else if let Some(p_str) = after_bracket.strip_prefix(':') {
            parse_port(p_str)?
        } else {
            return Err(TransportError::InvalidOrigin(
                "invalid port after IPv6 host".to_string(),
            ));
        };
        return Ok((ipv6.to_ascii_lowercase(), port));
    }

    match authority.rsplit_once(':') {
        Some((h, p_str)) => {
            if h.is_empty() || h.contains(':') {
                return Err(TransportError::InvalidOrigin(
                    "invalid host/port authority".to_string(),
                ));
            }
            validate_hostname(h)?;
            Ok((h.to_ascii_lowercase(), parse_port(p_str)?))
        }
        None => {
            validate_hostname(authority)?;
            Ok((authority.to_ascii_lowercase(), default_port))
        }
    }
}

fn validate_hostname(host: &str) -> Result<(), TransportError> {
    if host.is_empty()
        || host.len() > 253
        || !host
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-' | b'_'))
    {
        return Err(TransportError::InvalidOrigin(
            "invalid host characters".to_string(),
        ));
    }
    Ok(())
}

fn parse_port(s: &str) -> Result<u16, TransportError> {
    let p: u16 = s
        .parse()
        .map_err(|_| TransportError::InvalidOrigin(format!("invalid port '{s}'")))?;
    if p == 0 {
        return Err(TransportError::InvalidOrigin(
            "port 0 is not allowed".to_string(),
        ));
    }
    Ok(p)
}

#[derive(Clone)]
pub struct ClientConfig {
    pub origin: OriginConfig,
    pub auth: AuthCredentials,
    pub connect_timeout: Duration,
    pub read_timeout: Duration,
    pub max_response_bytes: usize,
}

impl ClientConfig {
    pub fn new(origin: OriginConfig, auth: AuthCredentials) -> Self {
        Self {
            origin,
            auth,
            connect_timeout: Duration::from_secs(5),
            read_timeout: Duration::from_secs(10),
            max_response_bytes: 4 * 1024 * 1024,
        }
    }
}

impl fmt::Debug for ClientConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ClientConfig")
            .field("origin", &self.origin)
            .field("auth", &self.auth)
            .field("connect_timeout", &self.connect_timeout)
            .field("read_timeout", &self.read_timeout)
            .field("max_response_bytes", &self.max_response_bytes)
            .finish()
    }
}
