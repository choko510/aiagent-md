//! Durable SSE client state machine, backoff+jitter policy, typed Spaces V8 chat stream events,
//! `410 Gone` cursor expiration handling, heartbeat timeout detection, and revocation-epoch fencing.
//!
//! Core types and state machine compile on both native and `wasm32` targets; the blocking
//! streaming reader [`ProductSseStream`] is enabled on native targets.

use crate::dto::MessageDto;
use crate::error::{TransportError, redact_secret_text};
use crate::sse::SseFrame;
use serde_json::Value;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SseDisconnectReason {
    EndOfStream,
    CursorExpired410,
    HeartbeatTimeout { elapsed_ms: u64, timeout_ms: u64 },
    RevocationEpochAdvanced { previous: u64, observed: u64 },
    Unauthorized,
    Cancelled,
    NetworkError(String),
}

impl SseDisconnectReason {
    /// Returns true only when automatic reconnection with backoff is safe.
    /// `CursorExpired410`, `RevocationEpochAdvanced`, `Unauthorized`, and `Cancelled`
    /// require explicit caller resync/reauth or termination rather than blind reconnect.
    pub fn should_auto_reconnect(&self) -> bool {
        matches!(
            self,
            Self::EndOfStream | Self::HeartbeatTimeout { .. } | Self::NetworkError(_)
        )
    }
}

/// Exponential backoff + deterministic jitter + heartbeat policy for durable SSE streams.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SseReconnectPolicy {
    pub base_delay_ms: u64,
    pub max_delay_ms: u64,
    pub max_attempts: u32,
    pub heartbeat_timeout_ms: u64,
    /// Jitter percentage added on top of exponential delay (0..=100).
    pub jitter_ratio_pct: u8,
}

impl Default for SseReconnectPolicy {
    fn default() -> Self {
        Self {
            base_delay_ms: 500,
            max_delay_ms: 30_000,
            max_attempts: 8,
            heartbeat_timeout_ms: 45_000,
            jitter_ratio_pct: 25,
        }
    }
}

impl SseReconnectPolicy {
    /// Computes exponential backoff + jitter in milliseconds for 0-based `attempt`.
    /// Returns `None` once `attempt >= max_attempts`.
    pub fn backoff_delay_ms(&self, attempt: u32, jitter_seed: u64) -> Option<u64> {
        if attempt >= self.max_attempts {
            return None;
        }
        let shift = attempt.min(20);
        let exp = self
            .base_delay_ms
            .saturating_mul(1u64 << shift)
            .min(self.max_delay_ms);

        let pct = u64::from(self.jitter_ratio_pct.min(100));
        if pct == 0 || exp == 0 {
            return Some(exp);
        }
        let max_jitter = (exp.saturating_mul(pct)) / 100;
        if max_jitter == 0 {
            return Some(exp);
        }
        let mixed = splitmix64(
            jitter_seed.wrapping_add(u64::from(attempt).wrapping_mul(0x9e3779b97f4a7c15)),
        );
        let jitter = mixed % (max_jitter + 1);
        Some(exp.saturating_add(jitter).min(self.max_delay_ms))
    }
}

fn splitmix64(mut x: u64) -> u64 {
    x = x.wrapping_add(0x9e3779b97f4a7c15);
    let mut z = x;
    z = (z ^ (z >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94d049bb133111eb);
    z ^ (z >> 31)
}

/// Typed Spaces V8 chat stream events from `GET /v1/ui/channels/{id}/stream`.
#[derive(Debug, Clone, PartialEq)]
pub enum ChatSseEvent {
    MessageDelta {
        run_id: String,
        task_id: Option<String>,
        reply_to_message_id: Option<String>,
        chunk_id: Option<String>,
        cursor: Option<String>,
        seq: Option<u64>,
        delta: String,
    },
    RunState {
        run_id: String,
        task_id: Option<String>,
        state: String,
        cursor: Option<String>,
    },
    MessageFinal {
        message: Box<MessageDto>,
    },
    Unknown {
        event: Option<String>,
        data: String,
    },
}

impl ChatSseEvent {
    pub fn from_frame(frame: &SseFrame) -> Result<Self, TransportError> {
        match frame.event.as_deref() {
            Some("message.delta") => {
                let val: Value = serde_json::from_str(&frame.data).map_err(|e| {
                    TransportError::SseFrameError(redact_secret_text(&e.to_string()))
                })?;
                let run_id = val
                    .get("runId")
                    .and_then(Value::as_str)
                    .ok_or_else(|| {
                        TransportError::SseFrameError("message.delta missing runId".to_string())
                    })?
                    .to_string();
                let delta = val
                    .get("delta")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                Ok(Self::MessageDelta {
                    run_id,
                    task_id: val
                        .get("taskId")
                        .and_then(Value::as_str)
                        .map(ToString::to_string),
                    reply_to_message_id: val
                        .get("replyToMessageId")
                        .and_then(Value::as_str)
                        .map(ToString::to_string),
                    chunk_id: val
                        .get("chunkId")
                        .and_then(Value::as_str)
                        .map(ToString::to_string),
                    cursor: val
                        .get("cursor")
                        .and_then(Value::as_str)
                        .map(ToString::to_string)
                        .or_else(|| frame.id.clone()),
                    seq: val.get("seq").and_then(Value::as_u64),
                    delta,
                })
            }
            Some("run.state") => {
                let val: Value = serde_json::from_str(&frame.data).map_err(|e| {
                    TransportError::SseFrameError(redact_secret_text(&e.to_string()))
                })?;
                let run_id = val
                    .get("runId")
                    .and_then(Value::as_str)
                    .ok_or_else(|| {
                        TransportError::SseFrameError("run.state missing runId".to_string())
                    })?
                    .to_string();
                let state = val
                    .get("state")
                    .and_then(Value::as_str)
                    .ok_or_else(|| {
                        TransportError::SseFrameError("run.state missing state".to_string())
                    })?
                    .to_string();
                Ok(Self::RunState {
                    run_id,
                    task_id: val
                        .get("taskId")
                        .and_then(Value::as_str)
                        .map(ToString::to_string),
                    state,
                    cursor: val
                        .get("cursor")
                        .and_then(Value::as_str)
                        .map(ToString::to_string)
                        .or_else(|| frame.id.clone()),
                })
            }
            Some("message.final") => {
                let val: Value = serde_json::from_str(&frame.data).map_err(|e| {
                    TransportError::SseFrameError(redact_secret_text(&e.to_string()))
                })?;
                let msg_val = val.get("message").cloned().unwrap_or(val);
                let message: MessageDto = serde_json::from_value(msg_val).map_err(|e| {
                    TransportError::SseFrameError(redact_secret_text(&e.to_string()))
                })?;
                Ok(Self::MessageFinal {
                    message: Box::new(message),
                })
            }
            _ => Ok(Self::Unknown {
                event: frame.event.clone(),
                data: frame.data.clone(),
            }),
        }
    }
}

/// Platform-agnostic durable SSE state machine tracking cursor/Last-Event-ID,
/// revocation epoch fence, heartbeat timeout, cancellation, and reconnect backoff.
#[derive(Debug, Clone)]
pub struct DurableSseState {
    last_event_id: Option<String>,
    after_cursor: Option<String>,
    revocation_epoch: u64,
    attempt: u32,
    policy: SseReconnectPolicy,
    cancelled: Arc<AtomicBool>,
}

impl DurableSseState {
    pub fn new(initial_revocation_epoch: u64, policy: SseReconnectPolicy) -> Self {
        Self {
            last_event_id: None,
            after_cursor: None,
            revocation_epoch: initial_revocation_epoch,
            attempt: 0,
            policy,
            cancelled: Arc::new(AtomicBool::new(false)),
        }
    }

    pub fn with_cursor(mut self, cursor_or_id: impl Into<String>) -> Self {
        let val = cursor_or_id.into();
        if !val.is_empty() {
            self.last_event_id = Some(val.clone());
            if !val.bytes().all(|b| b.is_ascii_digit()) {
                self.after_cursor = Some(val);
            }
        }
        self
    }

    pub fn last_event_id(&self) -> Option<&str> {
        self.last_event_id.as_deref()
    }

    pub fn after_cursor(&self) -> Option<&str> {
        self.after_cursor.as_deref()
    }

    pub fn revocation_epoch(&self) -> u64 {
        self.revocation_epoch
    }

    pub fn policy(&self) -> &SseReconnectPolicy {
        &self.policy
    }

    pub fn attempt(&self) -> u32 {
        self.attempt
    }

    pub fn reset_attempts(&mut self) {
        self.attempt = 0;
    }

    pub fn cancel_handle(&self) -> Arc<AtomicBool> {
        Arc::clone(&self.cancelled)
    }

    pub fn cancel(&self) {
        self.cancelled.store(true, Ordering::SeqCst);
    }

    pub fn is_cancelled(&self) -> bool {
        self.cancelled.load(Ordering::SeqCst)
    }

    /// Builds the `/v1/ui/channels/{channel_id}/stream` path and query with resume cursor/seq.
    pub fn build_channel_stream_endpoint(
        &self,
        channel_id: &str,
        thread_id: Option<&str>,
        task_id: Option<&str>,
    ) -> Result<String, TransportError> {
        validate_simple_id(channel_id, "channel_id")?;
        let mut params = vec!["follow=true".to_string()];
        if let Some(tid) = thread_id {
            validate_simple_id(tid, "thread_id")?;
            params.push(format!("threadId={tid}"));
        }
        if let Some(tid) = task_id {
            validate_simple_id(tid, "task_id")?;
            params.push(format!("taskId={tid}"));
        }
        if let Some(ref cursor) = self.after_cursor {
            validate_cursor_param(cursor)?;
            params.push(format!("afterCursor={cursor}"));
        } else if let Some(ref id) = self.last_event_id
            && id.bytes().all(|b| b.is_ascii_digit())
        {
            params.push(format!("afterSeq={id}"));
        }
        Ok(format!(
            "/v1/ui/channels/{channel_id}/stream?{}",
            params.join("&")
        ))
    }

    /// Records an incoming SSE frame, advancing `last_event_id` / `after_cursor` and
    /// immediately returning `Err(SseDisconnectReason::RevocationEpochAdvanced)` if
    /// `revocationEpoch` increased.
    pub fn record_frame(&mut self, frame: &SseFrame) -> Result<(), SseDisconnectReason> {
        if self.is_cancelled() {
            return Err(SseDisconnectReason::Cancelled);
        }

        if let Ok(val) = serde_json::from_str::<Value>(&frame.data)
            && let Some(obj) = val.as_object()
        {
            if let Some(observed) = obj
                .get("revocationEpoch")
                .or_else(|| obj.get("revocation_epoch"))
                .and_then(Value::as_u64)
                && observed > self.revocation_epoch
            {
                let previous = self.revocation_epoch;
                self.revocation_epoch = observed;
                return Err(SseDisconnectReason::RevocationEpochAdvanced { previous, observed });
            }
            if let Some(cursor) = obj.get("cursor").and_then(Value::as_str)
                && !cursor.is_empty()
            {
                self.after_cursor = Some(cursor.to_string());
            }
        }

        if let Some(ref id) = frame.id
            && !id.is_empty()
        {
            self.last_event_id = Some(id.clone());
            if !id.bytes().all(|b| b.is_ascii_digit()) {
                self.after_cursor = Some(id.clone());
            }
        }
        self.attempt = 0;
        Ok(())
    }

    pub fn check_heartbeat(&self, elapsed_ms: u64) -> Result<(), SseDisconnectReason> {
        if elapsed_ms > self.policy.heartbeat_timeout_ms {
            return Err(SseDisconnectReason::HeartbeatTimeout {
                elapsed_ms,
                timeout_ms: self.policy.heartbeat_timeout_ms,
            });
        }
        Ok(())
    }

    pub fn next_backoff_ms(&mut self, jitter_seed: u64) -> Option<u64> {
        let delay = self.policy.backoff_delay_ms(self.attempt, jitter_seed)?;
        self.attempt = self.attempt.saturating_add(1);
        Some(delay)
    }

    pub fn classify_http_status(status: u16, message: &str) -> SseDisconnectReason {
        match status {
            410 => SseDisconnectReason::CursorExpired410,
            401 | 403 => SseDisconnectReason::Unauthorized,
            _ => SseDisconnectReason::NetworkError(format!(
                "HTTP {status}: {}",
                redact_secret_text(message)
            )),
        }
    }
}

fn validate_simple_id(id: &str, label: &str) -> Result<(), TransportError> {
    if id.is_empty()
        || id.len() > 128
        || !id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
    {
        return Err(TransportError::InvalidPathSegment(format!(
            "invalid {label}"
        )));
    }
    Ok(())
}

fn validate_cursor_param(cursor: &str) -> Result<(), TransportError> {
    if cursor.is_empty()
        || cursor.len() > 256
        || !cursor
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'='))
    {
        return Err(TransportError::InvalidPathSegment(
            "invalid stream cursor parameter".to_string(),
        ));
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// Native blocking SSE stream reader over reqwest::blocking::Response
// ---------------------------------------------------------------------------

#[cfg(all(not(target_arch = "wasm32"), feature = "native-http"))]
pub struct ProductSseStream {
    response: reqwest::blocking::Response,
    parser: crate::sse::SseParser,
    state: DurableSseState,
    pending: std::collections::VecDeque<SseFrame>,
    last_activity: std::time::Instant,
    eof_reached: bool,
}

#[cfg(all(not(target_arch = "wasm32"), feature = "native-http"))]
impl ProductSseStream {
    pub(crate) fn new(response: reqwest::blocking::Response, state: DurableSseState) -> Self {
        Self {
            response,
            parser: crate::sse::SseParser::default(),
            state,
            pending: std::collections::VecDeque::new(),
            last_activity: std::time::Instant::now(),
            eof_reached: false,
        }
    }

    pub fn state(&self) -> &DurableSseState {
        &self.state
    }

    pub fn into_state(self) -> DurableSseState {
        self.state
    }

    pub fn cancel(&self) {
        self.state.cancel();
    }

    /// Reads the next SSE frame, updating `last_event_id` / `after_cursor` and enforcing
    /// heartbeat timeout, cancellation, and revocation-epoch immediate stop.
    pub fn next_frame(&mut self) -> Result<Option<SseFrame>, SseDisconnectReason> {
        use std::io::Read;

        loop {
            if self.state.is_cancelled() {
                return Err(SseDisconnectReason::Cancelled);
            }
            let elapsed_ms = self.last_activity.elapsed().as_millis() as u64;
            self.state.check_heartbeat(elapsed_ms)?;

            if let Some(frame) = self.pending.pop_front() {
                self.state.record_frame(&frame)?;
                return Ok(Some(frame));
            }
            if self.eof_reached {
                match self.parser.finish() {
                    Ok(Some(frame)) => {
                        self.state.record_frame(&frame)?;
                        return Ok(Some(frame));
                    }
                    Ok(None) => return Ok(None),
                    Err(e) => return Err(SseDisconnectReason::NetworkError(e.to_string())),
                }
            }

            let mut buf = [0u8; 4096];
            match self.response.read(&mut buf) {
                Ok(0) => {
                    self.eof_reached = true;
                }
                Ok(n) => {
                    self.last_activity = std::time::Instant::now();
                    match self.parser.push_bytes(&buf[..n]) {
                        Ok(frames) => self.pending.extend(frames),
                        Err(e) => return Err(SseDisconnectReason::NetworkError(e.to_string())),
                    }
                }
                Err(e)
                    if e.kind() == std::io::ErrorKind::TimedOut
                        || e.kind() == std::io::ErrorKind::WouldBlock =>
                {
                    let elapsed = self.last_activity.elapsed().as_millis() as u64;
                    self.state.check_heartbeat(elapsed)?;
                    return Err(SseDisconnectReason::HeartbeatTimeout {
                        elapsed_ms: elapsed,
                        timeout_ms: self.state.policy.heartbeat_timeout_ms,
                    });
                }
                Err(e) => {
                    return Err(SseDisconnectReason::NetworkError(redact_secret_text(
                        &e.to_string(),
                    )));
                }
            }
        }
    }
}

#[cfg(test)]
mod run_state_cursor_tests {
    use super::*;

    #[test]
    fn parses_run_state_cursor_from_json_and_frame_id_fallback() {
        let frame_json_cursor = SseFrame {
            event: Some("run.state".to_owned()),
            id: Some("frame-fallback".to_owned()),
            data: r#"{"runId":"run-1","taskId":"task-1","state":"RUNNING","cursor":"eyJzZXEiOjEwMH0"}"#
                .to_owned(),
            retry_ms: None,
        };
        let ev1 = ChatSseEvent::from_frame(&frame_json_cursor).expect("parse run.state");
        assert_eq!(
            ev1,
            ChatSseEvent::RunState {
                run_id: "run-1".to_owned(),
                task_id: Some("task-1".to_owned()),
                state: "RUNNING".to_owned(),
                cursor: Some("eyJzZXEiOjEwMH0".to_owned()),
            }
        );

        let frame_id_cursor = SseFrame {
            event: Some("run.state".to_owned()),
            id: Some("eyJzZXEiOjIwMH0".to_owned()),
            data: r#"{"runId":"run-2","state":"RUNNING"}"#.to_owned(),
            retry_ms: None,
        };
        let ev2 = ChatSseEvent::from_frame(&frame_id_cursor).expect("parse run.state fallback");
        assert_eq!(
            ev2,
            ChatSseEvent::RunState {
                run_id: "run-2".to_owned(),
                task_id: None,
                state: "RUNNING".to_owned(),
                cursor: Some("eyJzZXEiOjIwMH0".to_owned()),
            }
        );
    }
}
