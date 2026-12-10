//! Browser Live Observation Media WebSocket framing (`aiagent-observe-v1`).
//!
//! Wire contract (`backend/packages/api/src/aiagent_api/browser_observe_routes.py`):
//! - Subprotocol: `Sec-WebSocket-Protocol: aiagent-observe-v1, observe-ticket.<opaque>`
//!   (URL query token embedding is strictly forbidden).
//! - Binary frame: `[4-byte big-endian u32 meta_len][UTF-8 JSON meta][raw JPEG/PNG image bytes]`
//! - Server status text frame: JSON `{ type: "status", ... }`
//! - Client control text frame (read-only): `pause` | `resume` | `ping` | `close`

use crate::auth::SecretString;
use crate::error::TransportError;
use serde::{Deserialize, Serialize};
use std::fmt;

pub const OBSERVE_WS_SUBPROTOCOL: &str = "aiagent-observe-v1";
pub const OBSERVE_TICKET_SUBPROTOCOL_PREFIX: &str = "observe-ticket.";
pub const DEFAULT_MAX_OBSERVE_FRAME_BYTES: usize = 4 * 1024 * 1024;
pub const MAX_OBSERVE_META_BYTES: usize = 64 * 1024;

/// WebSocket handshake protocol header for Browser Live Observation.
/// Redacts the opaque observe ticket in `Debug` and `Display`.
#[derive(Clone)]
pub struct ObserveWsSubprotocolHeader {
    ticket: SecretString,
}

impl ObserveWsSubprotocolHeader {
    pub fn new(ticket: impl Into<String>) -> Result<Self, TransportError> {
        let raw = ticket.into();
        let trimmed = raw.trim();
        if trimmed.is_empty()
            || trimmed.len() > 256
            || !trimmed
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.'))
        {
            return Err(TransportError::ObserveFrameError(
                "invalid observe ticket format".to_string(),
            ));
        }
        Ok(Self {
            ticket: SecretString::new(trimmed)?,
        })
    }

    /// Formats the `Sec-WebSocket-Protocol` header value:
    /// `aiagent-observe-v1, observe-ticket.<opaque>`.
    pub fn header_value(&self) -> String {
        format!(
            "{OBSERVE_WS_SUBPROTOCOL}, {OBSERVE_TICKET_SUBPROTOCOL_PREFIX}{}",
            self.ticket.expose()
        )
    }

    /// Validates that a WebSocket URL never embeds tickets/tokens in query parameters.
    pub fn validate_ws_url(url: &str) -> Result<(), TransportError> {
        let lower = url.to_ascii_lowercase();
        if !lower.starts_with("wss://")
            && !lower.starts_with("ws://127.0.0.1")
            && !lower.starts_with("ws://localhost")
            && !lower.starts_with("ws://[::1]")
        {
            return Err(TransportError::InvalidOrigin(
                "observe WebSocket URL must use wss:// (or loopback ws:// in dev)".to_string(),
            ));
        }
        if let Some((_, query)) = lower.split_once('?') {
            for forbidden in [
                "ticket=",
                "token=",
                "auth=",
                "authorization=",
                "key=",
                "secret=",
            ] {
                if query.contains(forbidden) {
                    return Err(TransportError::Protocol(
                        "observe WebSocket URL must not embed credentials in query string"
                            .to_string(),
                    ));
                }
            }
        }
        Ok(())
    }
}

impl fmt::Debug for ObserveWsSubprotocolHeader {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ObserveWsSubprotocolHeader")
            .field("subprotocol", &OBSERVE_WS_SUBPROTOCOL)
            .field("ticket", &"<REDACTED>")
            .finish()
    }
}

/// JSON metadata section of a binary observation frame.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ObserveFrameMeta {
    #[serde(rename = "type")]
    pub frame_type: String,
    pub session_id: String,
    pub subscription_id: String,
    #[serde(default)]
    pub tab_id: Option<String>,
    #[serde(default)]
    pub frame_seq: u64,
    #[serde(default)]
    pub captured_at: Option<String>,
    #[serde(default)]
    pub width: u32,
    #[serde(default)]
    pub height: u32,
    #[serde(default)]
    pub mime_type: String,
    #[serde(default)]
    pub session_generation: u64,
    #[serde(default)]
    pub page_generation: u64,
    #[serde(default)]
    pub privacy_state: Option<String>,
    #[serde(default)]
    pub privacy_blocked: bool,
    #[serde(default)]
    pub revocation_epoch: Option<u64>,
    #[serde(default)]
    pub safe_origin: Option<String>,
}

impl ObserveFrameMeta {
    pub fn is_privacy_blocked(&self) -> bool {
        if self.privacy_blocked {
            return true;
        }
        match self.privacy_state.as_deref() {
            Some(state) => {
                let upper = state.to_ascii_uppercase();
                upper != "CLEAR" && upper != "OK" && upper != "VISIBLE" && !upper.is_empty()
            }
            None => false,
        }
    }
}

/// Decoded binary observation frame (`[4-byte BE meta_len][JSON meta][JPEG/PNG bytes]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ObserveBinaryFrame {
    pub meta: ObserveFrameMeta,
    pub image_bytes: Vec<u8>,
}

/// Server-to-client status text frame.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ObserveStatusMessage {
    #[serde(rename = "type")]
    pub message_type: String,
    pub session_id: String,
    pub subscription_id: String,
    pub state: String,
    #[serde(default)]
    pub reason: Option<String>,
    #[serde(default)]
    pub tab_id: Option<String>,
    #[serde(default)]
    pub safe_origin: Option<String>,
    #[serde(default)]
    pub session_generation: u64,
    #[serde(default)]
    pub page_generation: u64,
    #[serde(default)]
    pub wipe_frame: bool,
    #[serde(default)]
    pub timestamp: Option<String>,
}

/// Read-only client-to-server observation control commands (no CDP/input injection allowed).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ObserveClientCommand {
    Pause,
    Resume,
    Ping,
    Close,
}

impl ObserveClientCommand {
    pub fn to_json_text(self) -> &'static str {
        match self {
            Self::Pause => "{\"type\":\"pause\"}",
            Self::Resume => "{\"type\":\"resume\"}",
            Self::Ping => "{\"type\":\"ping\"}",
            Self::Close => "{\"type\":\"close\"}",
        }
    }
}

/// Stateful binary frame decoder & security verifier for `aiagent-observe-v1`.
///
/// Enforces:
/// - `max_frame_bytes` limit before allocating payload copy
/// - 4-byte big-endian metadata length header + UTF-8 JSON parsing
/// - `privacy_blocked` / non-clear `privacy_state` fail-closed rejection (wipes frame)
/// - `session_generation` and `page_generation` monotonicity (rejects stale generation)
/// - `revocation_epoch` fencing (rejects stale/revoked frames)
/// - JPEG/PNG magic byte verification
#[derive(Debug, Clone)]
pub struct ObserveFrameDecoder {
    max_frame_bytes: usize,
    min_session_generation: u64,
    min_page_generation: u64,
    revocation_epoch: u64,
    revoked: bool,
}

impl Default for ObserveFrameDecoder {
    fn default() -> Self {
        Self::new(DEFAULT_MAX_OBSERVE_FRAME_BYTES, 0)
    }
}

impl ObserveFrameDecoder {
    pub fn new(max_frame_bytes: usize, initial_revocation_epoch: u64) -> Self {
        Self {
            max_frame_bytes: max_frame_bytes.max(1024),
            min_session_generation: 0,
            min_page_generation: 0,
            revocation_epoch: initial_revocation_epoch,
            revoked: false,
        }
    }

    pub fn max_frame_bytes(&self) -> usize {
        self.max_frame_bytes
    }

    pub fn revocation_epoch(&self) -> u64 {
        self.revocation_epoch
    }

    pub fn is_revoked(&self) -> bool {
        self.revoked
    }

    pub fn mark_revoked(&mut self, new_epoch: u64) {
        if new_epoch > self.revocation_epoch {
            self.revocation_epoch = new_epoch;
        }
        self.revoked = true;
    }

    pub fn advance_generation(&mut self, session_generation: u64, page_generation: u64) {
        if session_generation > self.min_session_generation {
            self.min_session_generation = session_generation;
            self.min_page_generation = page_generation;
        } else if session_generation == self.min_session_generation
            && page_generation > self.min_page_generation
        {
            self.min_page_generation = page_generation;
        }
    }

    /// Encodes a metadata + image payload into the wire binary format `[u32 BE meta_len][JSON][image]`.
    pub fn encode_binary_frame(
        meta: &ObserveFrameMeta,
        image_bytes: &[u8],
    ) -> Result<Vec<u8>, TransportError> {
        let meta_json = serde_json::to_vec(meta)
            .map_err(|e| TransportError::ObserveFrameError(e.to_string()))?;
        if meta_json.len() > MAX_OBSERVE_META_BYTES {
            return Err(TransportError::ObserveFrameError(
                "observe metadata exceeds maximum allowed size".to_string(),
            ));
        }
        let meta_len = u32::try_from(meta_json.len()).map_err(|_| {
            TransportError::ObserveFrameError("observe metadata length overflow".to_string())
        })?;
        let mut out = Vec::with_capacity(4 + meta_json.len() + image_bytes.len());
        out.extend_from_slice(&meta_len.to_be_bytes());
        out.extend_from_slice(&meta_json);
        out.extend_from_slice(image_bytes);
        Ok(out)
    }

    /// Decodes and validates a binary observation frame.
    pub fn decode_binary_frame(
        &mut self,
        payload: &[u8],
    ) -> Result<ObserveBinaryFrame, TransportError> {
        if self.revoked {
            return Err(TransportError::RevocationFence {
                observed: self.revocation_epoch,
                current: self.revocation_epoch,
            });
        }
        if payload.len() > self.max_frame_bytes {
            return Err(TransportError::ObserveFrameError(format!(
                "observe frame exceeded max size of {} bytes",
                self.max_frame_bytes
            )));
        }
        if payload.len() < 4 {
            return Err(TransportError::ObserveFrameError(
                "observe frame shorter than 4-byte length header".to_string(),
            ));
        }

        let meta_len =
            u32::from_be_bytes([payload[0], payload[1], payload[2], payload[3]]) as usize;
        if meta_len == 0 || meta_len > MAX_OBSERVE_META_BYTES {
            return Err(TransportError::ObserveFrameError(format!(
                "invalid observe metadata length {meta_len}"
            )));
        }
        let body_offset = 4usize.checked_add(meta_len).ok_or_else(|| {
            TransportError::ObserveFrameError("observe metadata length overflow".to_string())
        })?;
        if body_offset > payload.len() {
            return Err(TransportError::ObserveFrameError(
                "observe frame truncated before metadata end".to_string(),
            ));
        }

        let meta_slice = &payload[4..body_offset];
        let meta: ObserveFrameMeta = serde_json::from_slice(meta_slice).map_err(|e| {
            TransportError::ObserveFrameError(format!("invalid frame meta JSON: {e}"))
        })?;

        if meta.frame_type != "frame" {
            return Err(TransportError::ObserveFrameError(format!(
                "unexpected observe binary frame type '{}'",
                meta.frame_type
            )));
        }

        // Revocation epoch check
        if let Some(ep) = meta.revocation_epoch {
            if ep < self.revocation_epoch {
                return Err(TransportError::RevocationFence {
                    observed: ep,
                    current: self.revocation_epoch,
                });
            }
            if ep > self.revocation_epoch {
                self.revocation_epoch = ep;
                self.revoked = true;
                return Err(TransportError::RevocationFence {
                    observed: ep,
                    current: self.revocation_epoch,
                });
            }
        }

        // Privacy gate: fail closed and never expose image bytes when privacy_blocked
        if meta.is_privacy_blocked() {
            return Err(TransportError::ObserveFrameError(
                "frame rejected: privacy_blocked".to_string(),
            ));
        }

        // Generation monotonicity check
        if meta.session_generation < self.min_session_generation
            || (meta.session_generation == self.min_session_generation
                && meta.page_generation < self.min_page_generation)
        {
            return Err(TransportError::ObserveFrameError(format!(
                "stale observation generation ({}, {}) < ({}, {})",
                meta.session_generation,
                meta.page_generation,
                self.min_session_generation,
                self.min_page_generation
            )));
        }
        self.advance_generation(meta.session_generation, meta.page_generation);

        let image_slice = &payload[body_offset..];
        if image_slice.is_empty() {
            return Err(TransportError::ObserveFrameError(
                "observe binary frame has empty image payload".to_string(),
            ));
        }

        // Verify JPEG/PNG signature when declared
        match meta.mime_type.to_ascii_lowercase().as_str() {
            "" | "image/jpeg" | "image/jpg" => {
                if image_slice.len() < 3 || &image_slice[..3] != b"\xff\xd8\xff" {
                    return Err(TransportError::ObserveFrameError(
                        "observe frame image payload is not a valid JPEG".to_string(),
                    ));
                }
            }
            "image/png" => {
                if image_slice.len() < 8 || &image_slice[..8] != b"\x89PNG\r\n\x1a\n" {
                    return Err(TransportError::ObserveFrameError(
                        "observe frame image payload is not a valid PNG".to_string(),
                    ));
                }
            }
            other => {
                return Err(TransportError::ObserveFrameError(format!(
                    "unsupported observe image mime_type '{other}'"
                )));
            }
        }

        Ok(ObserveBinaryFrame {
            meta,
            image_bytes: image_slice.to_vec(),
        })
    }

    pub fn decode_status_text(
        &mut self,
        text: &str,
    ) -> Result<ObserveStatusMessage, TransportError> {
        let status: ObserveStatusMessage = serde_json::from_str(text).map_err(|e| {
            TransportError::ObserveFrameError(format!("invalid status text JSON: {e}"))
        })?;
        if status.message_type != "status" {
            return Err(TransportError::ObserveFrameError(format!(
                "unexpected status message type '{}'",
                status.message_type
            )));
        }
        self.advance_generation(status.session_generation, status.page_generation);
        Ok(status)
    }
}
