#[cfg(feature = "allow-loopback-http")]
use client_core::zeroize_bytes;
use client_core::{Action, ObserveFrameMeta as CoreObserveFrameMeta, ObserveFreshness};
use client_transport::{
    DEFAULT_MAX_OBSERVE_FRAME_BYTES, ObserveFrameDecoder, ObserveFrameMeta as WireObserveFrameMeta,
    ObserveWsSubprotocolHeader, TransportError,
};
use std::fmt;
#[cfg(feature = "allow-loopback-http")]
use std::io::{BufRead, BufReader, Read, Write};
#[cfg(feature = "allow-loopback-http")]
use std::net::TcpStream;
use std::sync::{
    Arc,
    atomic::{AtomicBool, Ordering},
};
#[cfg(feature = "allow-loopback-http")]
use std::time::Duration;

/// Fail-closed policy for Browser Live Observation.
///
/// Defaults to `production_hard_off = true` so observation is disabled unless
/// explicitly opted in by verified configuration/capabilities.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ObservePolicy {
    pub production_hard_off: bool,
    pub max_frame_bytes: usize,
}

impl Default for ObservePolicy {
    fn default() -> Self {
        Self {
            production_hard_off: true,
            max_frame_bytes: DEFAULT_MAX_OBSERVE_FRAME_BYTES,
        }
    }
}

/// Request to connect to a task-scoped Browser Live Observation WebSocket.
///
/// Manual `Debug` redacts the opaque `ticket` so it never leaks into logs.
#[derive(Clone)]
pub struct ObserveConnectRequest {
    pub ws_url: String,
    pub ticket: String,
    pub task_id: String,
    pub session_id: String,
    pub subscription_id: String,
    pub revocation_epoch: u64,
}

impl fmt::Debug for ObserveConnectRequest {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ObserveConnectRequest")
            .field("ws_url", &self.ws_url)
            .field("ticket", &"[REDACTED]")
            .field("task_id", &self.task_id)
            .field("session_id", &self.session_id)
            .field("subscription_id", &self.subscription_id)
            .field("revocation_epoch", &self.revocation_epoch)
            .finish()
    }
}

/// Validates a Browser Live Observation WebSocket URL.
///
/// Always rejects query-embedded credentials. In default/release builds (without
/// `allow-loopback-http`), plaintext `ws://` is strictly rejected (only `wss://` allowed).
pub fn validate_observe_ws_url(url: &str) -> Result<(), TransportError> {
    ObserveWsSubprotocolHeader::validate_ws_url(url)?;
    #[cfg(not(feature = "allow-loopback-http"))]
    {
        if !url.to_ascii_lowercase().starts_with("wss://") {
            return Err(TransportError::InvalidOrigin(
                "observe WebSocket URL must use wss:// in release builds".to_string(),
            ));
        }
    }
    Ok(())
}

/// Maps wire status string to [`ObserveFreshness`].
#[must_use]
pub fn parse_observe_freshness(state: &str, wipe_frame: bool) -> ObserveFreshness {
    let upper = state.trim().to_ascii_uppercase();
    match upper.as_str() {
        "LIVE" | "ACTIVE" | "STREAMING" if !wipe_frame => ObserveFreshness::Live,
        "STALE" => ObserveFreshness::Stale,
        "PRIVACY_BLOCKED" | "REDACTED" | "SENSITIVE" => ObserveFreshness::PrivacyBlocked,
        "REVOKED" | "TERMINATED" => ObserveFreshness::Revoked,
        "PAUSED" | "HUMAN_TAKEOVER_ACTIVE" => ObserveFreshness::Paused,
        _ if wipe_frame => ObserveFreshness::Stale,
        _ => ObserveFreshness::Disconnected,
    }
}

#[must_use]
pub fn wire_meta_to_core(meta: &WireObserveFrameMeta) -> CoreObserveFrameMeta {
    CoreObserveFrameMeta {
        session_id: meta.session_id.clone(),
        subscription_id: meta.subscription_id.clone(),
        tab_id: meta.tab_id.clone().unwrap_or_default(),
        frame_seq: meta.frame_seq,
        captured_at: meta.captured_at.clone().unwrap_or_default(),
        width: meta.width,
        height: meta.height,
        mime_type: meta.mime_type.clone(),
        session_generation: meta.session_generation,
        page_generation: meta.page_generation,
        safe_origin: meta.safe_origin.clone(),
    }
}

/// Decodes a binary observation frame with security verification and converts it
/// into a typed `client_core::Action`.
///
/// On privacy-blocked, stale, or revoked frames, any sensitive bytes are
/// immediately zeroized and a freshness transition action is emitted to trigger
/// immediate wipe in `client-core`.
pub fn decode_observe_binary_to_action(
    decoder: &mut ObserveFrameDecoder,
    session_epoch: u64,
    task_id: &str,
    default_revocation_epoch: u64,
    raw_frame: &[u8],
) -> Result<Action, (ObserveFreshness, String)> {
    match decoder.decode_binary_frame(raw_frame) {
        Ok(frame) => {
            let core_meta = wire_meta_to_core(&frame.meta);
            let rev_epoch = frame
                .meta
                .revocation_epoch
                .unwrap_or(default_revocation_epoch);
            Ok(Action::BrowserObserveFrameReceived {
                session_epoch,
                task_id: task_id.to_string(),
                revocation_epoch: rev_epoch,
                meta: core_meta,
                bytes: frame.image_bytes,
            })
        }
        Err(TransportError::RevocationFence { .. }) => Err((
            ObserveFreshness::Revoked,
            "observe frame rejected by revocation fence".to_string(),
        )),
        Err(TransportError::ObserveFrameError(msg)) => {
            let lower = msg.to_ascii_lowercase();
            let freshness = if lower.contains("privacy") {
                ObserveFreshness::PrivacyBlocked
            } else if lower.contains("stale") {
                ObserveFreshness::Stale
            } else if lower.contains("revoked") {
                ObserveFreshness::Revoked
            } else {
                ObserveFreshness::Disconnected
            };
            Err((freshness, msg))
        }
        Err(other) => Err((ObserveFreshness::Disconnected, other.to_string())),
    }
}

/// Decodes a server status text frame into `Action::BrowserObserveFreshnessChanged`.
pub fn decode_observe_status_to_action(
    decoder: &mut ObserveFrameDecoder,
    session_epoch: u64,
    text: &str,
) -> Result<Action, TransportError> {
    let status = decoder.decode_status_text(text)?;
    let freshness = parse_observe_freshness(&status.state, status.wipe_frame);
    if freshness == ObserveFreshness::Revoked {
        decoder.mark_revoked(decoder.revocation_epoch().saturating_add(1));
    }
    Ok(Action::BrowserObserveFreshnessChanged {
        session_epoch,
        freshness,
    })
}

/// Cancellation and visibility handle for an active observation stream.
#[derive(Debug, Clone)]
pub struct ObserveStreamControl {
    cancel: Arc<AtomicBool>,
    visible: Arc<AtomicBool>,
}

impl Default for ObserveStreamControl {
    fn default() -> Self {
        Self::new()
    }
}

impl ObserveStreamControl {
    #[must_use]
    pub fn new() -> Self {
        Self {
            cancel: Arc::new(AtomicBool::new(false)),
            visible: Arc::new(AtomicBool::new(true)),
        }
    }

    pub fn cancel(&self) {
        self.cancel.store(true, Ordering::SeqCst);
    }

    #[must_use]
    pub fn is_cancelled(&self) -> bool {
        self.cancel.load(Ordering::SeqCst)
    }

    pub fn set_visible(&self, visible: bool) {
        self.visible.store(visible, Ordering::SeqCst);
        if !visible {
            self.cancel();
        }
    }

    #[must_use]
    pub fn is_visible(&self) -> bool {
        self.visible.load(Ordering::SeqCst)
    }
}

/// Validates policy, URL, and subprotocol header before any WebSocket dial.
pub fn prepare_observe_handshake(
    policy: ObservePolicy,
    request: &ObserveConnectRequest,
) -> Result<ObserveWsSubprotocolHeader, TransportError> {
    if policy.production_hard_off {
        return Err(TransportError::Protocol(
            "browser live observation is disabled by production_hard_off".to_string(),
        ));
    }
    validate_observe_ws_url(&request.ws_url)?;
    ObserveWsSubprotocolHeader::new(&request.ticket)
}

/// Connects to a loopback `ws://` Browser Live Observation endpoint (dev/tests only)
/// using RFC 6455 framing and streams decoded `client_core::Action`s to `on_action`.
///
/// Immediately zeroizes sensitive frame payloads and terminates on cancel,
/// background/invisible surface, `PRIVACY_BLOCKED`, `STALE`, or `REVOKED`.
#[cfg(feature = "allow-loopback-http")]
pub fn stream_loopback_observe_ws<F>(
    policy: ObservePolicy,
    request: &ObserveConnectRequest,
    session_epoch: u64,
    control: &ObserveStreamControl,
    mut on_action: F,
) -> Result<(), TransportError>
where
    F: FnMut(Action),
{
    let subprotocol = prepare_observe_handshake(policy, request)?;
    let (host_port, path) = parse_loopback_ws_url(&request.ws_url)?;

    let mut stream = TcpStream::connect(&host_port).map_err(TransportError::io)?;
    let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(2)));

    let handshake = format!(
        "GET {path} HTTP/1.1\r\n\
         Host: {host_port}\r\n\
         Upgrade: websocket\r\n\
         Connection: Upgrade\r\n\
         Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\
         Sec-WebSocket-Version: 13\r\n\
         Sec-WebSocket-Protocol: {}\r\n\r\n",
        subprotocol.header_value()
    );
    stream
        .write_all(handshake.as_bytes())
        .map_err(TransportError::io)?;
    stream.flush().map_err(TransportError::io)?;

    let mut reader = BufReader::new(stream);
    let mut status_line = String::new();
    reader
        .read_line(&mut status_line)
        .map_err(TransportError::io)?;
    if !status_line.contains(" 101 ") {
        return Err(TransportError::Protocol(format!(
            "observe WebSocket upgrade rejected: {}",
            status_line.trim()
        )));
    }
    loop {
        let mut header_line = String::new();
        let n = reader
            .read_line(&mut header_line)
            .map_err(TransportError::io)?;
        if n == 0 || header_line.trim_end_matches(['\r', '\n']).is_empty() {
            break;
        }
    }

    let mut decoder = ObserveFrameDecoder::new(policy.max_frame_bytes, request.revocation_epoch);

    while !control.is_cancelled() && control.is_visible() {
        let Some((opcode, mut payload)) = read_ws_frame(&mut reader, policy.max_frame_bytes)?
        else {
            break;
        };

        match opcode {
            0x2 => {
                // Binary frame
                match decode_observe_binary_to_action(
                    &mut decoder,
                    session_epoch,
                    &request.task_id,
                    request.revocation_epoch,
                    &payload,
                ) {
                    Ok(action) => {
                        zeroize_bytes(&mut payload);
                        on_action(action);
                    }
                    Err((freshness, _reason)) => {
                        zeroize_bytes(&mut payload);
                        on_action(Action::BrowserObserveFreshnessChanged {
                            session_epoch,
                            freshness,
                        });
                        if freshness.requires_immediate_wipe() {
                            break;
                        }
                    }
                }
            }
            0x1 => {
                // Text status frame
                let text = String::from_utf8_lossy(&payload).into_owned();
                zeroize_bytes(&mut payload);
                if let Ok(action) =
                    decode_observe_status_to_action(&mut decoder, session_epoch, &text)
                {
                    let should_stop = matches!(
                        action,
                        Action::BrowserObserveFreshnessChanged {
                            freshness: ObserveFreshness::Revoked,
                            ..
                        }
                    );
                    on_action(action);
                    if should_stop {
                        break;
                    }
                }
            }
            0x8 => {
                // Close frame
                zeroize_bytes(&mut payload);
                on_action(Action::BrowserObserveFreshnessChanged {
                    session_epoch,
                    freshness: ObserveFreshness::Disconnected,
                });
                break;
            }
            _ => {
                zeroize_bytes(&mut payload);
            }
        }
    }

    if !control.is_visible() {
        on_action(Action::BrowserObserveFreshnessChanged {
            session_epoch,
            freshness: ObserveFreshness::Disconnected,
        });
    }

    Ok(())
}

#[cfg(feature = "allow-loopback-http")]
fn parse_loopback_ws_url(url: &str) -> Result<(String, String), TransportError> {
    let rest = url
        .strip_prefix("ws://")
        .ok_or_else(|| TransportError::InvalidOrigin("expected ws:// loopback URL".to_string()))?;
    let (authority, path) = match rest.find('/') {
        Some(idx) => (&rest[..idx], &rest[idx..]),
        None => (rest, "/"),
    };
    let host_only = if authority.starts_with('[') {
        authority
            .split(']')
            .next()
            .map(|h| format!("{h}]"))
            .unwrap_or_default()
    } else {
        authority.split(':').next().unwrap_or("").to_string()
    };
    if !matches!(
        host_only.to_ascii_lowercase().as_str(),
        "127.0.0.1" | "localhost" | "[::1]"
    ) {
        return Err(TransportError::InvalidOrigin(
            "loopback ws:// is restricted to 127.0.0.1, localhost, or [::1]".to_string(),
        ));
    }
    Ok((authority.to_string(), path.to_string()))
}

#[cfg(feature = "allow-loopback-http")]
fn read_ws_frame<R: Read>(
    reader: &mut R,
    max_frame_bytes: usize,
) -> Result<Option<(u8, Vec<u8>)>, TransportError> {
    let mut header = [0u8; 2];
    match reader.read_exact(&mut header) {
        Ok(()) => {}
        Err(e)
            if matches!(
                e.kind(),
                std::io::ErrorKind::UnexpectedEof
                    | std::io::ErrorKind::WouldBlock
                    | std::io::ErrorKind::TimedOut
            ) =>
        {
            return Ok(None);
        }
        Err(e) => return Err(TransportError::io(e)),
    }

    let opcode = header[0] & 0x0F;
    let masked = (header[1] & 0x80) != 0;
    let len_code = (header[1] & 0x7F) as u64;
    let payload_len: usize = match len_code {
        0..=125 => len_code as usize,
        126 => {
            let mut ext = [0u8; 2];
            reader.read_exact(&mut ext).map_err(TransportError::io)?;
            u16::from_be_bytes(ext) as usize
        }
        127 => {
            let mut ext = [0u8; 8];
            reader.read_exact(&mut ext).map_err(TransportError::io)?;
            let v = u64::from_be_bytes(ext);
            usize::try_from(v).map_err(|_| TransportError::ResponseTooLarge {
                limit_bytes: max_frame_bytes,
            })?
        }
        _ => unreachable!(),
    };

    if payload_len > max_frame_bytes {
        return Err(TransportError::ResponseTooLarge {
            limit_bytes: max_frame_bytes,
        });
    }

    let mask_key = if masked {
        let mut mk = [0u8; 4];
        reader.read_exact(&mut mk).map_err(TransportError::io)?;
        Some(mk)
    } else {
        None
    };

    let mut payload = vec![0u8; payload_len];
    reader
        .read_exact(&mut payload)
        .map_err(TransportError::io)?;
    if let Some(mk) = mask_key {
        for (i, b) in payload.iter_mut().enumerate() {
            *b ^= mk[i % 4];
        }
    }

    Ok(Some((opcode, payload)))
}
