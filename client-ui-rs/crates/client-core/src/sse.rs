use crate::chat::ChatMessage;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet, VecDeque};

pub const DEFAULT_SSE_MAX_QUEUE_SIZE: usize = 128;
pub const DEFAULT_SSE_DEDUP_WINDOW: usize = 2048;
pub const DEFAULT_SSE_REORDER_BUFFER_LIMIT: usize = 64;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SseEventKind {
    MessageDelta {
        run_id: String,
        task_id: Option<String>,
        reply_to_message_id: Option<String>,
        chunk_id: String,
        cursor: String,
        seq: u64,
        delta: String,
    },
    RunState {
        run_id: String,
        task_id: Option<String>,
        state: String,
        #[serde(default)]
        cursor: Option<String>,
    },
    MessageFinal {
        message: Box<ChatMessage>,
    },
    RevocationEpoch {
        revocation_epoch: u64,
    },
    Heartbeat,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SseIncomingEvent {
    pub event_id: Option<String>,
    pub received_at_ms: u64,
    pub kind: SseEventKind,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SseIngestOutcome {
    Enqueued,
    Coalesced,
    DuplicateIgnored,
    ReorderedBuffered,
    RevocationFenceTriggered { new_epoch: u64 },
    DroppedOverflow,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SseRecoveryAction {
    FullSnapshotReload { reason: String },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SseQueueMetrics {
    pub ingested: u64,
    pub coalesced: u64,
    pub duplicates_ignored: u64,
    pub reordered: u64,
    pub dropped_overflow: u64,
    pub recoveries_410: u64,
}

/// Bounded, coalescing SSE ingestion queue with `Last-Event-ID` tracking,
/// `410 Gone` full-snapshot recovery, deduplication, and per-run reorder buffering.
#[derive(Debug, Clone)]
pub struct SseIngestionQueue {
    last_event_id: Option<String>,
    max_queue_size: usize,
    dedup_window: usize,
    reorder_limit: usize,
    revocation_epoch: u64,
    seen_event_order: VecDeque<String>,
    seen_event_ids: BTreeSet<String>,
    next_expected_seq_by_run: BTreeMap<String, u64>,
    reorder_buffer_by_run: BTreeMap<String, BTreeMap<u64, SseIncomingEvent>>,
    queue: VecDeque<SseIncomingEvent>,
    pub metrics: SseQueueMetrics,
}

impl Default for SseIngestionQueue {
    fn default() -> Self {
        Self::new(DEFAULT_SSE_MAX_QUEUE_SIZE)
    }
}

impl SseIngestionQueue {
    #[must_use]
    pub fn new(max_queue_size: usize) -> Self {
        Self {
            last_event_id: None,
            max_queue_size: max_queue_size.max(4),
            dedup_window: DEFAULT_SSE_DEDUP_WINDOW,
            reorder_limit: DEFAULT_SSE_REORDER_BUFFER_LIMIT,
            revocation_epoch: 0,
            seen_event_order: VecDeque::new(),
            seen_event_ids: BTreeSet::new(),
            next_expected_seq_by_run: BTreeMap::new(),
            reorder_buffer_by_run: BTreeMap::new(),
            queue: VecDeque::new(),
            metrics: SseQueueMetrics::default(),
        }
    }

    #[must_use]
    pub fn last_event_id(&self) -> Option<&str> {
        self.last_event_id.as_deref()
    }

    #[must_use]
    pub fn len(&self) -> usize {
        self.queue.len()
    }

    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.queue.is_empty()
    }

    #[must_use]
    pub fn max_queue_size(&self) -> usize {
        self.max_queue_size
    }

    /// Handles HTTP status responses on SSE connect/reconnect.
    /// Returns `FullSnapshotReload` on `410 Gone` and clears stale cursors/buffers.
    pub fn on_http_status(&mut self, status_code: u16) -> Option<SseRecoveryAction> {
        if status_code == 410 {
            self.last_event_id = None;
            self.queue.clear();
            self.next_expected_seq_by_run.clear();
            self.reorder_buffer_by_run.clear();
            self.seen_event_order.clear();
            self.seen_event_ids.clear();
            self.metrics.recoveries_410 = self.metrics.recoveries_410.saturating_add(1);
            return Some(SseRecoveryAction::FullSnapshotReload {
                reason: "SSE cursor expired (410 Gone)".to_owned(),
            });
        }
        None
    }

    /// Ingests an incoming SSE event with deduplication, per-run sequence reordering,
    /// and bounded delta coalescing (sustains 50+ events/s without unbounded memory growth).
    pub fn ingest(&mut self, event: SseIncomingEvent) -> SseIngestOutcome {
        if let SseEventKind::RevocationEpoch { revocation_epoch } = event.kind {
            if revocation_epoch > self.revocation_epoch {
                self.revocation_epoch = revocation_epoch;
                self.queue.clear();
                self.reorder_buffer_by_run.clear();
                return SseIngestOutcome::RevocationFenceTriggered {
                    new_epoch: revocation_epoch,
                };
            }
            return SseIngestOutcome::DuplicateIgnored;
        }

        if let Some(ref eid) = event.event_id {
            // WHATWG SSE parsers carry `Last-Event-ID` forward onto subsequent frames that omit `id:`
            // (e.g. `run.state` and `message.final` following `message.delta`). Scope deduplication by
            // event kind/identity so inherited `Last-Event-ID` never drops terminal `run.state` or `message.final`.
            let dedup_key = match &event.kind {
                SseEventKind::MessageDelta { .. } => format!("delta:{eid}"),
                SseEventKind::RunState { run_id, state, .. } => {
                    format!("run_state:{run_id}:{state}:{eid}")
                }
                SseEventKind::MessageFinal { message } => {
                    format!("final:{}:{eid}", message.id)
                }
                SseEventKind::Heartbeat => format!("hb:{eid}"),
                SseEventKind::RevocationEpoch { revocation_epoch } => {
                    format!("rev:{revocation_epoch}:{eid}")
                }
            };
            if self.seen_event_ids.contains(&dedup_key) {
                self.metrics.duplicates_ignored = self.metrics.duplicates_ignored.saturating_add(1);
                return SseIngestOutcome::DuplicateIgnored;
            }
            self.record_seen_event_id(dedup_key);
            self.last_event_id = Some(eid.clone());
        }

        // Sequence reorder handling for `MessageDelta` events.
        if let SseEventKind::MessageDelta {
            ref run_id, seq, ..
        } = event.kind
        {
            let run_key = run_id.clone();
            let expected = *self
                .next_expected_seq_by_run
                .entry(run_key.clone())
                .or_insert(seq);

            if seq < expected {
                self.metrics.duplicates_ignored = self.metrics.duplicates_ignored.saturating_add(1);
                return SseIngestOutcome::DuplicateIgnored;
            }

            if seq > expected {
                let buf = self
                    .reorder_buffer_by_run
                    .entry(run_key.clone())
                    .or_default();
                if buf.contains_key(&seq) {
                    self.metrics.duplicates_ignored =
                        self.metrics.duplicates_ignored.saturating_add(1);
                    return SseIngestOutcome::DuplicateIgnored;
                }
                buf.insert(seq, event);
                self.metrics.reordered = self.metrics.reordered.saturating_add(1);

                // If reorder buffer exceeds limit, flush oldest buffered events to avoid stalling forever.
                if buf.len() > self.reorder_limit {
                    self.flush_run_reorder_buffer(&run_key, true);
                }
                return SseIngestOutcome::ReorderedBuffered;
            }

            // seq == expected
            let outcome = self.push_with_coalescing(event);
            self.next_expected_seq_by_run
                .insert(run_key.clone(), seq.saturating_add(1));
            self.flush_run_reorder_buffer(&run_key, false);
            return outcome;
        }

        // If a final message arrives for a run, flush any buffered deltas for that run first.
        if let SseEventKind::MessageFinal { ref message } = event.kind
            && let Some(ref run_id) = message.run_id
        {
            let key = run_id.clone();
            self.flush_run_reorder_buffer(&key, true);
            self.next_expected_seq_by_run.remove(&key);
            self.reorder_buffer_by_run.remove(&key);
        } else if let SseEventKind::RunState {
            ref run_id,
            ref state,
            ..
        } = event.kind
            && crate::RunStatus::parse(state).is_terminal()
        {
            let key = run_id.clone();
            self.flush_run_reorder_buffer(&key, true);
            self.next_expected_seq_by_run.remove(&key);
            self.reorder_buffer_by_run.remove(&key);
        }

        self.push_with_coalescing(event)
    }

    pub fn drain_ready(&mut self, max_items: usize) -> Vec<SseIncomingEvent> {
        let count = max_items.min(self.queue.len());
        let mut out = Vec::with_capacity(count);
        for _ in 0..count {
            if let Some(ev) = self.queue.pop_front() {
                out.push(ev);
            }
        }
        out
    }

    pub fn purge(&mut self) {
        self.last_event_id = None;
        self.seen_event_order.clear();
        self.seen_event_ids.clear();
        self.next_expected_seq_by_run.clear();
        self.reorder_buffer_by_run.clear();
        self.queue.clear();
    }

    fn flush_run_reorder_buffer(&mut self, run_id: &str, force_all: bool) {
        loop {
            let next_expected = self.next_expected_seq_by_run.get(run_id).copied();
            let next_event = {
                let Some(buf) = self.reorder_buffer_by_run.get_mut(run_id) else {
                    break;
                };
                if force_all {
                    buf.pop_first()
                } else if let Some(exp) = next_expected {
                    buf.remove(&exp).map(|ev| (exp, ev))
                } else {
                    None
                }
            };

            let Some((seq, ev)) = next_event else {
                break;
            };
            self.push_with_coalescing(ev);
            self.next_expected_seq_by_run
                .insert(run_id.to_owned(), seq.saturating_add(1));
        }

        if self
            .reorder_buffer_by_run
            .get(run_id)
            .is_some_and(BTreeMap::is_empty)
        {
            self.reorder_buffer_by_run.remove(run_id);
        }
    }

    fn push_with_coalescing(&mut self, event: SseIncomingEvent) -> SseIngestOutcome {
        self.metrics.ingested = self.metrics.ingested.saturating_add(1);

        // Coalesce consecutive MessageDelta events belonging to the same run.
        if let SseEventKind::MessageDelta {
            ref run_id,
            ref cursor,
            seq,
            ref delta,
            ..
        } = event.kind
            && let Some(back) = self.queue.back_mut()
            && let SseEventKind::MessageDelta {
                run_id: ref back_run_id,
                cursor: ref mut back_cursor,
                seq: ref mut back_seq,
                delta: ref mut back_delta,
                ..
            } = back.kind
            && back_run_id == run_id
        {
            back_delta.push_str(delta);
            *back_cursor = cursor.clone();
            *back_seq = seq;
            if event.event_id.is_some() {
                back.event_id = event.event_id;
            }
            back.received_at_ms = event.received_at_ms;
            self.metrics.coalesced = self.metrics.coalesced.saturating_add(1);
            return SseIngestOutcome::Coalesced;
        }

        if self.queue.len() >= self.max_queue_size {
            // Prefer dropping oldest Heartbeat or oldest queued event to maintain bounded memory.
            if let Some(hb_idx) = self
                .queue
                .iter()
                .position(|e| matches!(e.kind, SseEventKind::Heartbeat))
            {
                self.queue.remove(hb_idx);
            } else {
                self.queue.pop_front();
            }
            self.metrics.dropped_overflow = self.metrics.dropped_overflow.saturating_add(1);
            self.queue.push_back(event);
            return SseIngestOutcome::DroppedOverflow;
        }

        self.queue.push_back(event);
        SseIngestOutcome::Enqueued
    }

    fn record_seen_event_id(&mut self, event_id: String) {
        if self.seen_event_ids.insert(event_id.clone()) {
            self.seen_event_order.push_back(event_id);
            while self.seen_event_order.len() > self.dedup_window {
                if let Some(evicted) = self.seen_event_order.pop_front() {
                    self.seen_event_ids.remove(&evicted);
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::chat::{ChatMessage, DeliveryStatus, MessageRole};

    #[test]
    fn inherited_last_event_id_does_not_drop_run_state_or_message_final() {
        let mut q = SseIngestionQueue::default();
        let delta = SseIncomingEvent {
            event_id: Some("cur-1".to_owned()),
            received_at_ms: 10,
            kind: SseEventKind::MessageDelta {
                run_id: "r1".to_owned(),
                task_id: None,
                reply_to_message_id: None,
                chunk_id: "c1".to_owned(),
                cursor: "cur-1".to_owned(),
                seq: 1,
                delta: "Hello".to_owned(),
            },
        };
        assert_eq!(q.ingest(delta.clone()), SseIngestOutcome::Enqueued);
        // Duplicate delta with same event_id is still ignored.
        assert_eq!(q.ingest(delta), SseIngestOutcome::DuplicateIgnored);

        // Subsequent run.state and message.final inherit Last-Event-ID "cur-1" per WHATWG SSE.
        let run_state = SseIncomingEvent {
            event_id: Some("cur-1".to_owned()),
            received_at_ms: 11,
            kind: SseEventKind::RunState {
                run_id: "r1".to_owned(),
                task_id: None,
                state: "COMPLETED".to_owned(),
                cursor: None,
            },
        };
        assert_eq!(q.ingest(run_state), SseIngestOutcome::Enqueued);

        let final_ev = SseIncomingEvent {
            event_id: Some("cur-1".to_owned()),
            received_at_ms: 12,
            kind: SseEventKind::MessageFinal {
                message: Box::new(ChatMessage {
                    id: "m-final-1".to_owned(),
                    channel_id: "ch1".to_owned(),
                    thread_id: None,
                    role: MessageRole::Assistant,
                    content: "Hello world".to_owned(),
                    created_at: "2026-12-09T00:00:00Z".to_owned(),
                    run_id: Some("r1".to_owned()),
                    updated_at: None,
                    ui_surface: None,
                    reply_to_message_id: None,
                    artifact_ids: Vec::new(),
                    pinned: false,
                    delivery_status: DeliveryStatus::Sent,
                }),
            },
        };
        assert_eq!(q.ingest(final_ev), SseIngestOutcome::Enqueued);
        let drained = q.drain_ready(16);
        assert_eq!(drained.len(), 3);
        assert!(matches!(drained[2].kind, SseEventKind::MessageFinal { .. }));
    }
}
