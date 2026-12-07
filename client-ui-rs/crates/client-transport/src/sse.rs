use crate::error::TransportError;
use client_ui_model::{MAX_GLOBAL_QUEUED_UPDATES, MAX_SNAPSHOT_BYTES_UTF8, StreamEnvelopeV1};
use serde_json::Value;
use std::collections::VecDeque;

pub const MAX_SSE_LINE_BYTES: usize = 64 * 1024;
pub const MAX_SSE_EVENT_BYTES: usize = MAX_SNAPSHOT_BYTES_UTF8;
pub const MAX_SSE_QUEUE_LEN: usize = MAX_GLOBAL_QUEUED_UPDATES;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SseFrame {
    pub id: Option<String>,
    pub event: Option<String>,
    pub data: String,
    pub retry_ms: Option<u64>,
}

/// Incremental bounded Server-Sent Events (SSE) parser.
#[derive(Debug, Clone)]
pub struct SseParser {
    line_buf: Vec<u8>,
    event_id: Option<String>,
    event_name: Option<String>,
    data_buf: String,
    retry_ms: Option<u64>,
    has_data: bool,
    last_was_cr: bool,
    max_line_bytes: usize,
    max_event_bytes: usize,
}

impl Default for SseParser {
    fn default() -> Self {
        Self::new(MAX_SSE_LINE_BYTES, MAX_SSE_EVENT_BYTES)
    }
}

impl SseParser {
    pub fn new(max_line_bytes: usize, max_event_bytes: usize) -> Self {
        Self {
            line_buf: Vec::new(),
            event_id: None,
            event_name: None,
            data_buf: String::new(),
            retry_ms: None,
            has_data: false,
            last_was_cr: false,
            max_line_bytes: max_line_bytes.max(128),
            max_event_bytes: max_event_bytes.max(256),
        }
    }

    /// Feeds raw UTF-8/byte chunk into the parser and emits any completed SSE frames.
    pub fn push_bytes(&mut self, bytes: &[u8]) -> Result<Vec<SseFrame>, TransportError> {
        let mut frames = Vec::new();
        for &b in bytes {
            if self.last_was_cr {
                self.last_was_cr = false;
                if b == b'\n' {
                    continue;
                }
            }
            if b == b'\r' {
                self.last_was_cr = true;
                if let Some(frame) = self.finish_line()? {
                    frames.push(frame);
                }
                continue;
            }
            if b == b'\n' {
                if let Some(frame) = self.finish_line()? {
                    frames.push(frame);
                }
                continue;
            }
            if self.line_buf.len() >= self.max_line_bytes {
                self.reset_event();
                self.line_buf.clear();
                return Err(TransportError::SseFrameError(format!(
                    "SSE line exceeded {} bytes",
                    self.max_line_bytes
                )));
            }
            self.line_buf.push(b);
        }
        Ok(frames)
    }

    /// Flushes any trailing buffered line/event on stream EOF.
    pub fn finish(&mut self) -> Result<Option<SseFrame>, TransportError> {
        if !self.line_buf.is_empty() {
            let _ = self.finish_line()?;
        }
        Ok(self.dispatch_event())
    }

    fn reset_event(&mut self) {
        self.event_id = None;
        self.event_name = None;
        self.data_buf.clear();
        self.retry_ms = None;
        self.has_data = false;
    }

    fn dispatch_event(&mut self) -> Option<SseFrame> {
        if !self.has_data {
            self.event_name = None;
            return None;
        }
        let frame = SseFrame {
            id: self.event_id.clone(),
            event: self.event_name.take(),
            data: std::mem::take(&mut self.data_buf),
            retry_ms: self.retry_ms.take(),
        };
        self.has_data = false;
        Some(frame)
    }

    fn finish_line(&mut self) -> Result<Option<SseFrame>, TransportError> {
        let raw = std::mem::take(&mut self.line_buf);
        if raw.is_empty() {
            return Ok(self.dispatch_event());
        }
        let line = std::str::from_utf8(&raw).map_err(|_| {
            self.reset_event();
            TransportError::SseFrameError("SSE line is not valid UTF-8".to_string())
        })?;
        // Strip optional UTF-8 BOM on first line if present
        let line = line.strip_prefix('\u{feff}').unwrap_or(line);

        if line.starts_with(':') {
            return Ok(None);
        }

        let (field, val) = match line.split_once(':') {
            Some((f, v)) => (f, v.strip_prefix(' ').unwrap_or(v)),
            None => (line, ""),
        };

        match field {
            "event" => {
                self.event_name = Some(val.to_string());
            }
            "data" => {
                let extra = val.len() + usize::from(self.has_data);
                if self.data_buf.len() + extra > self.max_event_bytes {
                    self.reset_event();
                    return Err(TransportError::SseFrameError(format!(
                        "SSE event data exceeded {} bytes",
                        self.max_event_bytes
                    )));
                }
                if self.has_data {
                    self.data_buf.push('\n');
                }
                self.data_buf.push_str(val);
                self.has_data = true;
            }
            "id" => {
                if !val.contains('\0') {
                    self.event_id = Some(val.to_string());
                }
            }
            "retry" => {
                if !val.is_empty()
                    && val.bytes().all(|b| b.is_ascii_digit())
                    && let Ok(ms) = val.parse::<u64>()
                {
                    self.retry_ms = Some(ms.min(300_000));
                }
            }
            _ => {}
        }

        Ok(None)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OverflowPolicy {
    Reject,
    EvictOldest,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct QueuedSseItem {
    pub frame: SseFrame,
    pub coalesce_key: Option<String>,
    pub revocation_epoch: Option<u64>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum QueuePushOutcome {
    Enqueued,
    Coalesced,
    EvictedOldestAndEnqueued,
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct SseQueueMetrics {
    pub total_pushed: u64,
    pub total_coalesced: u64,
    pub total_evicted: u64,
    pub total_revocation_fenced: u64,
    pub max_observed_len: usize,
}

/// Bounded SSE coalescing queue that enforces `revocationEpoch` fencing and caps queued frames at `<= 32`.
#[derive(Debug, Clone)]
pub struct SseCoalescingQueue {
    capacity: usize,
    overflow_policy: OverflowPolicy,
    revocation_epoch: u64,
    revocation_invalidated: bool,
    items: VecDeque<QueuedSseItem>,
    pub metrics: SseQueueMetrics,
}

impl Default for SseCoalescingQueue {
    fn default() -> Self {
        Self::new(MAX_SSE_QUEUE_LEN, 0, OverflowPolicy::Reject)
    }
}

impl SseCoalescingQueue {
    pub fn new(
        capacity: usize,
        initial_revocation_epoch: u64,
        overflow_policy: OverflowPolicy,
    ) -> Self {
        Self {
            capacity: capacity.clamp(1, MAX_SSE_QUEUE_LEN),
            overflow_policy,
            revocation_epoch: initial_revocation_epoch,
            revocation_invalidated: false,
            items: VecDeque::new(),
            metrics: SseQueueMetrics::default(),
        }
    }

    pub fn capacity(&self) -> usize {
        self.capacity
    }

    pub fn len(&self) -> usize {
        self.items.len()
    }

    pub fn is_empty(&self) -> bool {
        self.items.is_empty()
    }

    pub fn revocation_epoch(&self) -> u64 {
        self.revocation_epoch
    }

    /// Returns true if an incoming event or explicit update bumped `revocationEpoch`,
    /// indicating cached Studio themes/widgets must be invalidated and resynced.
    pub fn take_revocation_invalidation(&mut self) -> bool {
        let was = self.revocation_invalidated;
        self.revocation_invalidated = false;
        was
    }

    pub fn set_revocation_epoch(&mut self, epoch: u64) {
        if epoch > self.revocation_epoch {
            self.revocation_epoch = epoch;
            self.revocation_invalidated = true;
            self.items.clear();
        }
    }

    pub fn push_frame(&mut self, frame: SseFrame) -> Result<QueuePushOutcome, TransportError> {
        let (frame_epoch, derived_key) = inspect_sse_payload(&frame);
        self.push_with_metadata(frame, derived_key, frame_epoch)
    }

    pub fn push_with_metadata(
        &mut self,
        frame: SseFrame,
        coalesce_key: Option<String>,
        frame_epoch: Option<u64>,
    ) -> Result<QueuePushOutcome, TransportError> {
        if let Some(ep) = frame_epoch {
            if ep < self.revocation_epoch {
                self.metrics.total_revocation_fenced += 1;
                return Err(TransportError::RevocationFence {
                    observed: ep,
                    current: self.revocation_epoch,
                });
            }
            if ep > self.revocation_epoch {
                self.revocation_epoch = ep;
                self.revocation_invalidated = true;
                // Drop queued updates from earlier revocation epochs so stale artifacts cannot render.
                self.items
                    .retain(|it| it.revocation_epoch.is_some_and(|e| e >= ep));
            }
        }

        self.metrics.total_pushed += 1;

        if let Some(ref key) = coalesce_key
            && let Some(existing) = self
                .items
                .iter_mut()
                .find(|it| it.coalesce_key.as_deref() == Some(key.as_str()))
        {
            existing.frame = frame;
            existing.revocation_epoch = frame_epoch;
            self.metrics.total_coalesced += 1;
            return Ok(QueuePushOutcome::Coalesced);
        }

        let outcome = if self.items.len() >= self.capacity {
            match self.overflow_policy {
                OverflowPolicy::Reject => {
                    return Err(TransportError::QueueOverflow {
                        capacity: self.capacity,
                    });
                }
                OverflowPolicy::EvictOldest => {
                    self.items.pop_front();
                    self.metrics.total_evicted += 1;
                    QueuePushOutcome::EvictedOldestAndEnqueued
                }
            }
        } else {
            QueuePushOutcome::Enqueued
        };

        self.items.push_back(QueuedSseItem {
            frame,
            coalesce_key,
            revocation_epoch: frame_epoch,
        });
        if self.items.len() > self.metrics.max_observed_len {
            self.metrics.max_observed_len = self.items.len();
        }
        Ok(outcome)
    }

    pub fn drain_all(&mut self) -> Vec<SseFrame> {
        self.items.drain(..).map(|it| it.frame).collect()
    }

    /// Attempts to decode an SSE frame whose JSON data matches `StreamEnvelopeV1`.
    pub fn decode_surface_envelope(frame: &SseFrame) -> Option<StreamEnvelopeV1> {
        serde_json::from_str::<StreamEnvelopeV1>(&frame.data).ok()
    }
}

fn inspect_sse_payload(frame: &SseFrame) -> (Option<u64>, Option<String>) {
    let Ok(val) = serde_json::from_str::<Value>(&frame.data) else {
        return (None, None);
    };
    let Some(obj) = val.as_object() else {
        return (None, None);
    };

    let epoch = obj
        .get("revocationEpoch")
        .or_else(|| obj.get("revocation_epoch"))
        .and_then(Value::as_u64);

    let kind = obj.get("kind").and_then(Value::as_str);
    let surface_id = obj.get("surfaceId").and_then(Value::as_str);
    let key = match (kind, surface_id) {
        (Some("snapshot"), Some(sid)) => Some(format!("surface:{sid}")),
        _ => obj
            .get("coalesceKey")
            .and_then(Value::as_str)
            .map(ToString::to_string),
    };

    (epoch, key)
}
