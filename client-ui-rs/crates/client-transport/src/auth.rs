use crate::error::TransportError;
use std::fmt;
use std::time::Duration;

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

/// Supported read-only authentication modes for `/v1/auth/session` and `/v1/ui/*`.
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
                .field(
                    "csrf_token",
                    &csrf_token.as_ref().map(|_| "<REDACTED>"),
                )
                .finish(),
        }
    }
}

/// Validated HTTP origin configuration for the pure-Rust read-only client.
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
        if trimmed
            .chars()
            .any(|c| c.is_control() || c.is_whitespace())
        {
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

        let (host, port) = parse_host_port(authority)?;
        let base_path = path_part.trim_end_matches('/').to_string();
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

fn parse_host_port(authority: &str) -> Result<(String, u16), TransportError> {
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
            80
        } else if let Some(p_str) = after_bracket.strip_prefix(':') {
            parse_port(p_str)?
        } else {
            return Err(TransportError::InvalidOrigin(
                "invalid port after IPv6 host".to_string(),
            ));
        };
        return Ok((ipv6.to_string(), port));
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
            Ok((authority.to_ascii_lowercase(), 80))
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
