use std::fmt;
use std::io;

/// Redacts common bearer tokens, API tokens (`aiag_...`), cookie headers, and CSRF tokens
/// from diagnostic/error strings so secrets never leak into logs or UI labels.
pub fn redact_secret_text(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    let mut rest = input;

    while !rest.is_empty() {
        let lower = rest.to_ascii_lowercase();
        let next_hit = [
            lower.find("bearer ").map(|i| (i, 7usize, "Bearer <REDACTED>")),
            lower.find("aiag_").map(|i| (i, 5usize, "aiag_<REDACTED>")),
            lower.find("cookie:").map(|i| (i, 7usize, "Cookie: <REDACTED>")),
            lower.find("x-csrf-token:").map(|i| (i, 13usize, "X-CSRF-Token: <REDACTED>")),
            lower.find("csrftoken=").map(|i| (i, 10usize, "csrfToken=<REDACTED>")),
        ]
        .into_iter()
        .flatten()
        .min_by_key(|(idx, _, _)| *idx);

        let Some((idx, prefix_len, replacement)) = next_hit else {
            out.push_str(rest);
            break;
        };

        out.push_str(&rest[..idx]);
        out.push_str(replacement);

        let after_prefix = &rest[idx + prefix_len..];
        let trimmed = after_prefix.trim_start_matches([' ', '\t']);
        let tok_len = trimmed
            .find(|c: char| c.is_whitespace() || matches!(c, ';' | ',' | '"' | '\'' | ')'))
            .unwrap_or(trimmed.len());
        let consumed = (after_prefix.len() - trimmed.len()) + tok_len;
        rest = &after_prefix[consumed..];
    }

    out
}

#[derive(Clone, PartialEq, Eq)]
pub enum TransportError {
    InvalidOrigin(String),
    InvalidPathSegment(String),
    Io(String),
    Protocol(String),
    HttpStatus {
        status: u16,
        code: Option<String>,
        message: String,
    },
    Parse(String),
    ResponseTooLarge {
        limit_bytes: usize,
    },
    SseFrameError(String),
    RevocationFence {
        observed: u64,
        current: u64,
    },
    QueueOverflow {
        capacity: usize,
    },
}

impl TransportError {
    pub fn io(err: io::Error) -> Self {
        Self::Io(redact_secret_text(&err.to_string()))
    }
}

impl fmt::Debug for TransportError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidOrigin(msg) => f
                .debug_tuple("InvalidOrigin")
                .field(&redact_secret_text(msg))
                .finish(),
            Self::InvalidPathSegment(msg) => f
                .debug_tuple("InvalidPathSegment")
                .field(&redact_secret_text(msg))
                .finish(),
            Self::Io(msg) => f.debug_tuple("Io").field(&redact_secret_text(msg)).finish(),
            Self::Protocol(msg) => f
                .debug_tuple("Protocol")
                .field(&redact_secret_text(msg))
                .finish(),
            Self::HttpStatus {
                status,
                code,
                message,
            } => f
                .debug_struct("HttpStatus")
                .field("status", status)
                .field("code", code)
                .field("message", &redact_secret_text(message))
                .finish(),
            Self::Parse(msg) => f
                .debug_tuple("Parse")
                .field(&redact_secret_text(msg))
                .finish(),
            Self::ResponseTooLarge { limit_bytes } => f
                .debug_struct("ResponseTooLarge")
                .field("limit_bytes", limit_bytes)
                .finish(),
            Self::SseFrameError(msg) => f
                .debug_tuple("SseFrameError")
                .field(&redact_secret_text(msg))
                .finish(),
            Self::RevocationFence { observed, current } => f
                .debug_struct("RevocationFence")
                .field("observed", observed)
                .field("current", current)
                .finish(),
            Self::QueueOverflow { capacity } => f
                .debug_struct("QueueOverflow")
                .field("capacity", capacity)
                .finish(),
        }
    }
}

impl fmt::Display for TransportError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidOrigin(msg) => write!(f, "invalid origin: {}", redact_secret_text(msg)),
            Self::InvalidPathSegment(msg) => {
                write!(f, "invalid path segment: {}", redact_secret_text(msg))
            }
            Self::Io(msg) => write!(f, "transport I/O error: {}", redact_secret_text(msg)),
            Self::Protocol(msg) => write!(f, "HTTP protocol error: {}", redact_secret_text(msg)),
            Self::HttpStatus {
                status,
                code,
                message,
            } => match code {
                Some(c) => write!(
                    f,
                    "HTTP {status} ({c}): {}",
                    redact_secret_text(message)
                ),
                None => write!(f, "HTTP {status}: {}", redact_secret_text(message)),
            },
            Self::Parse(msg) => write!(f, "response parse error: {}", redact_secret_text(msg)),
            Self::ResponseTooLarge { limit_bytes } => {
                write!(f, "response exceeded limit of {limit_bytes} bytes")
            }
            Self::SseFrameError(msg) => {
                write!(f, "SSE frame error: {}", redact_secret_text(msg))
            }
            Self::RevocationFence { observed, current } => write!(
                f,
                "revocation epoch fence rejected stale epoch {observed} (< {current})"
            ),
            Self::QueueOverflow { capacity } => {
                write!(f, "SSE coalescing queue full (capacity {capacity})")
            }
        }
    }
}

impl std::error::Error for TransportError {}
