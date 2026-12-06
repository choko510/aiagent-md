//! Bounded & coalesced streaming queue (`<= 32` queued records) for 50 updates/sec simulation.

use std::collections::VecDeque;

pub const MAX_STREAM_QUEUE_LEN: usize = 32;

#[derive(Debug, Clone)]
pub struct StreamDelta {
    pub space_id: String,
    pub channel_id: String,
    pub message_id: String,
    pub text_delta: String,
    pub is_final: bool,
    pub seq: u64,
    pub enqueued_at_us: u64,
}

#[derive(Debug, Default, Clone)]
pub struct QueueMetrics {
    pub total_pushed: u64,
    pub total_coalesced: u64,
    pub total_evicted: u64,
    pub max_observed_len: usize,
}

#[derive(Debug)]
pub struct CoalescedStreamQueue {
    cap: usize,
    items: VecDeque<StreamDelta>,
    pub metrics: QueueMetrics,
}

impl Default for CoalescedStreamQueue {
    fn default() -> Self {
        Self::new(MAX_STREAM_QUEUE_LEN)
    }
}

impl CoalescedStreamQueue {
    pub fn new(cap: usize) -> Self {
        Self {
            cap: cap.max(1),
            items: VecDeque::with_capacity(cap.max(1)),
            metrics: QueueMetrics::default(),
        }
    }

    pub fn len(&self) -> usize {
        self.items.len()
    }

    pub fn is_empty(&self) -> bool {
        self.items.is_empty()
    }

    pub fn push(&mut self, delta: StreamDelta) {
        self.metrics.total_pushed += 1;

        // 1. Coalesce into existing record for the same (space, channel, message_id)
        if let Some(existing) = self.items.iter_mut().find(|item| {
            item.space_id == delta.space_id
                && item.channel_id == delta.channel_id
                && item.message_id == delta.message_id
        }) {
            existing.text_delta.push_str(&delta.text_delta);
            existing.is_final |= delta.is_final;
            existing.seq = delta.seq;
            self.metrics.total_coalesced += 1;
            return;
        }

        // 2. Enforce strict hard bound `<= cap` (32)
        if self.items.len() >= self.cap {
            if let Some(pos) = self.items.iter().position(|item| !item.is_final) {
                self.items.remove(pos);
            } else {
                self.items.pop_front();
            }
            self.metrics.total_evicted += 1;
        }

        self.items.push_back(delta);
        if self.items.len() > self.metrics.max_observed_len {
            self.metrics.max_observed_len = self.items.len();
        }
    }

    pub fn drain_all(&mut self) -> Vec<StreamDelta> {
        self.items.drain(..).collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mk(id: &str, text: &str, seq: u64, is_final: bool) -> StreamDelta {
        StreamDelta {
            space_id: "home".into(),
            channel_id: "chat-ui".into(),
            message_id: id.into(),
            text_delta: text.into(),
            is_final,
            seq,
            enqueued_at_us: seq * 20_000,
        }
    }

    #[test]
    fn coalesces_same_message_and_never_exceeds_32() {
        let mut q = CoalescedStreamQueue::default();

        // Push 100 updates for same message -> queue len stays 1
        for seq in 0..100 {
            q.push(mk("m-1", "tok ", seq, seq == 99));
            assert!(q.len() <= MAX_STREAM_QUEUE_LEN);
        }
        assert_eq!(q.len(), 1);
        assert_eq!(q.metrics.total_coalesced, 99);

        // Push 80 distinct message IDs -> queue len strictly capped at 32
        for seq in 0..80 {
            q.push(mk(&format!("distinct-{seq}"), "delta", seq, false));
            assert!(q.len() <= MAX_STREAM_QUEUE_LEN);
        }
        assert_eq!(q.len(), MAX_STREAM_QUEUE_LEN);
        assert_eq!(q.metrics.max_observed_len, MAX_STREAM_QUEUE_LEN);
        assert_eq!(q.metrics.total_evicted, 80 - 31);

        let drained = q.drain_all();
        assert_eq!(drained.len(), MAX_STREAM_QUEUE_LEN);
        assert!(q.is_empty());
    }
}
