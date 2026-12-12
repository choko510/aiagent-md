use client_transport::MessageDto;
use std::ops::Range;

#[derive(Debug, Clone, Copy, Default)]
struct CachedHeight {
    height: f32,
    width_bucket: u16,
    measured: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub struct ScrollAnchor {
    pub at_bottom: bool,
    pub item_index: usize,
    pub item_offset: f32,
}

/// Variable-height message cache with O(log N) visible-range lookup and scroll-anchor preservation.
///
/// Unchanged frames (`messages.len() == entries.len()` with unchanged width bucket) run in O(1)
/// with zero hashing or heap allocations. Width-bucket changes invalidate all entries (including
/// previously measured heights) so wrapped line heights are re-estimated accurately.
#[derive(Debug)]
pub struct MessageVirtualizer {
    entries: Vec<CachedHeight>,
    offsets: Vec<f32>,
    dirty: bool,
    width_bucket: u16,
    has_mismatched_width: bool,
    pub item_spacing: f32,
}

impl Default for MessageVirtualizer {
    fn default() -> Self {
        Self::new(8.0)
    }
}

impl MessageVirtualizer {
    pub fn new(item_spacing: f32) -> Self {
        Self {
            entries: Vec::new(),
            offsets: vec![0.0],
            dirty: false,
            width_bucket: 0,
            has_mismatched_width: false,
            item_spacing,
        }
    }

    pub fn sync_messages(&mut self, messages: &[MessageDto], content_width: f32) {
        let bucket = (content_width.max(120.0) / 16.0).round() as u16;
        let width_changed = bucket != self.width_bucket;
        if width_changed {
            self.width_bucket = bucket;
        }

        if self.entries.len() != messages.len() {
            self.entries.clear();
            self.entries.reserve(messages.len());
            for msg in messages {
                self.entries.push(CachedHeight {
                    height: estimate_message_height(msg, content_width),
                    width_bucket: bucket,
                    measured: false,
                });
            }
            self.has_mismatched_width = false;
            self.dirty = true;
        } else if width_changed || self.has_mismatched_width {
            // PERF-03: Invalidate all entries whose width_bucket differs from the
            // current bucket (including previously measured heights).
            for (entry, msg) in self.entries.iter_mut().zip(messages.iter()) {
                if entry.width_bucket != bucket {
                    entry.height = estimate_message_height(msg, content_width);
                    entry.width_bucket = bucket;
                    entry.measured = false;
                    self.dirty = true;
                }
            }
            self.has_mismatched_width = false;
        }

        if self.dirty {
            self.rebuild_offsets();
        }
    }

    pub fn record_measured_height(
        &mut self,
        index: usize,
        measured_height: f32,
        content_width: f32,
    ) -> f32 {
        let bucket = (content_width.max(120.0) / 16.0).round() as u16;
        let Some(entry) = self.entries.get_mut(index) else {
            return 0.0;
        };
        let clamped = measured_height.max(40.0);
        let delta = clamped - entry.height;
        if bucket != self.width_bucket {
            self.has_mismatched_width = true;
        }
        if delta.abs() > 0.5 || !entry.measured || entry.width_bucket != bucket {
            entry.height = clamped;
            entry.width_bucket = bucket;
            entry.measured = true;
            self.dirty = true;
            return delta;
        }
        0.0
    }

    pub fn ensure_offsets(&mut self) {
        if self.dirty {
            self.rebuild_offsets();
        }
    }

    fn rebuild_offsets(&mut self) {
        self.offsets.clear();
        self.offsets.reserve(self.entries.len() + 1);
        let mut acc = 0.0f32;
        self.offsets.push(0.0);
        for (idx, e) in self.entries.iter().enumerate() {
            acc += e.height;
            if idx + 1 < self.entries.len() {
                acc += self.item_spacing;
            }
            self.offsets.push(acc);
        }
        self.dirty = false;
    }

    pub fn total_height(&mut self) -> f32 {
        self.ensure_offsets();
        *self.offsets.last().unwrap_or(&0.0)
    }

    pub fn item_top(&mut self, index: usize) -> f32 {
        self.ensure_offsets();
        self.offsets.get(index).copied().unwrap_or(0.0)
    }

    pub fn item_height(&self, index: usize) -> f32 {
        self.entries.get(index).map(|e| e.height).unwrap_or(60.0)
    }

    pub fn visible_range(
        &mut self,
        scroll_y: f32,
        viewport_height: f32,
        overscan: usize,
    ) -> Range<usize> {
        self.ensure_offsets();
        let n = self.entries.len();
        if n == 0 {
            return 0..0;
        }
        let start_y = scroll_y.max(0.0);
        let end_y = start_y + viewport_height.max(1.0);

        // Binary search first index whose bottom offset > start_y
        let first = self
            .offsets
            .partition_point(|&off| off <= start_y)
            .saturating_sub(1)
            .min(n.saturating_sub(1));
        let last = self.offsets.partition_point(|&off| off < end_y).min(n);

        let start = first.saturating_sub(overscan);
        let end = (last + overscan).min(n);
        start..end
    }

    pub fn capture_anchor(&mut self, scroll_y: f32, viewport_height: f32) -> ScrollAnchor {
        self.ensure_offsets();
        let total = self.total_height();
        let at_bottom = scroll_y + viewport_height >= (total - 24.0).max(0.0);
        let range = self.visible_range(scroll_y, viewport_height, 0);
        let idx = range.start;
        let top = self.item_top(idx);
        ScrollAnchor {
            at_bottom,
            item_index: idx,
            item_offset: (scroll_y - top).max(0.0),
        }
    }

    pub fn resolve_anchor(&mut self, anchor: &ScrollAnchor, viewport_height: f32) -> f32 {
        self.ensure_offsets();
        if anchor.at_bottom {
            return (self.total_height() - viewport_height).max(0.0);
        }
        let idx = anchor.item_index.min(self.entries.len().saturating_sub(1));
        (self.item_top(idx) + anchor.item_offset).max(0.0)
    }
}

pub fn estimate_message_height(msg: &MessageDto, content_width: f32) -> f32 {
    let chars_per_line = ((content_width - 48.0).max(160.0) / 7.5).max(20.0);
    let mut lines = 0usize;
    for raw_line in msg.content.lines() {
        let wrapped = ((raw_line.chars().count() as f32) / chars_per_line).ceil() as usize;
        lines += wrapped.max(1);
    }
    let text_h = (lines.max(1) as f32) * 19.0;
    let surface_h = if msg.ui_surface.is_some() { 180.0 } else { 0.0 };
    (44.0 + text_h + surface_h).clamp(64.0, 960.0)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mk_msg(id: &str, content: &str) -> MessageDto {
        mk_msg_with_surface(id, content, None)
    }

    fn mk_msg_with_surface(
        id: &str,
        content: &str,
        surface: Option<serde_json::Value>,
    ) -> MessageDto {
        serde_json::from_value(serde_json::json!({
            "id": id,
            "spaceId": "sp-1",
            "channelId": "ch-1",
            "role": "assistant",
            "content": content,
            "uiSurface": surface,
            "createdAt": "2026-12-12T00:00:00Z"
        }))
        .expect("valid MessageDto")
    }

    fn assert_matches_full_rebuild(virt: &mut MessageVirtualizer, msgs: &[MessageDto], width: f32) {
        let mut fresh = MessageVirtualizer::new(virt.item_spacing);
        fresh.sync_messages(msgs, width);
        assert_eq!(virt.total_height(), fresh.total_height());
        for i in 0..msgs.len() {
            assert_eq!(virt.item_height(i), fresh.item_height(i));
            assert_eq!(virt.item_top(i), fresh.item_top(i));
        }
        assert_eq!(
            virt.visible_range(0.0, 400.0, 2),
            fresh.visible_range(0.0, 400.0, 2)
        );
        let mid_y = (fresh.total_height() * 0.5).max(0.0);
        assert_eq!(
            virt.visible_range(mid_y, 400.0, 2),
            fresh.visible_range(mid_y, 400.0, 2)
        );
        let anchor_v = virt.capture_anchor(mid_y, 400.0);
        let anchor_f = fresh.capture_anchor(mid_y, 400.0);
        assert_eq!(anchor_v, anchor_f);
        assert_eq!(
            virt.resolve_anchor(&anchor_v, 400.0),
            fresh.resolve_anchor(&anchor_f, 400.0)
        );
    }

    #[test]
    fn offset_invariants_hold_across_single_multi_consecutive_and_dirty_appends() {
        let width = 800.0;
        let mut virt = MessageVirtualizer::new(8.0);
        let mut msgs = vec![mk_msg("m1", "first"), mk_msg("m2", "second\nline2")];
        virt.sync_messages(&msgs, width);
        assert_matches_full_rebuild(&mut virt, &msgs, width);

        // Single append
        msgs.push(mk_msg("m3", "third"));
        virt.sync_messages(&msgs, width);
        assert_matches_full_rebuild(&mut virt, &msgs, width);

        // Multi append
        msgs.push(mk_msg("m4", "fourth"));
        msgs.push(mk_msg("m5", "fifth"));
        virt.sync_messages(&msgs, width);
        assert_matches_full_rebuild(&mut virt, &msgs, width);

        // Dirty state before append (measured height recorded without ensure_offsets)
        virt.record_measured_height(1, 210.0, width);
        msgs.push(mk_msg("m6", "sixth"));
        virt.sync_messages(&msgs, width);
        assert_matches_full_rebuild(&mut virt, &msgs, width);
    }

    #[test]
    fn unchanged_frame_preserves_measured_heights_and_skips_rebuild() {
        let width = 800.0;
        let mut virt = MessageVirtualizer::new(8.0);
        let msgs: Vec<MessageDto> = (0..1_000)
            .map(|i| {
                let surface = if i % 100 == 0 {
                    // Deeply nested / large surface must NOT cause per-frame invalidation
                    Some(serde_json::json!({"schemaVersion": 1, "big": "x".repeat(8192)}))
                } else {
                    None
                };
                mk_msg_with_surface(&format!("m{i}"), "hello world", surface)
            })
            .collect();
        virt.sync_messages(&msgs, width);
        virt.record_measured_height(0, 180.0, width);
        virt.record_measured_height(100, 320.0, width);
        virt.ensure_offsets();
        assert!(!virt.dirty);

        // Unchanged frame keeps measured heights and stays clean (no rebuild)
        virt.sync_messages(&msgs, width);
        assert!(!virt.dirty);
        assert_eq!(virt.item_height(0), 180.0);
        assert_eq!(virt.item_height(100), 320.0);
    }

    #[test]
    fn width_bucket_change_invalidates_measured_heights_including_during_append() {
        let mut msgs = vec![
            mk_msg(
                "m1",
                "a long line of text that wraps differently when resized",
            ),
            mk_msg(
                "m2",
                "another message whose measured height depends on viewport width",
            ),
        ];
        let mut virt = MessageVirtualizer::new(8.0);
        virt.sync_messages(&msgs, 800.0);
        virt.record_measured_height(0, 195.0, 800.0);
        virt.record_measured_height(1, 240.0, 800.0);

        // Width change on same length invalidates measured entries
        virt.sync_messages(&msgs, 320.0);
        assert_matches_full_rebuild(&mut virt, &msgs, 320.0);

        // Record measured height at mismatched width, then sync at 320.0
        virt.record_measured_height(0, 250.0, 960.0);
        virt.sync_messages(&msgs, 320.0);
        assert_matches_full_rebuild(&mut virt, &msgs, 320.0);

        // Simultaneous width change + tail append
        virt.record_measured_height(0, 260.0, 320.0);
        msgs.push(mk_msg("m3", "appended on resize"));
        virt.sync_messages(&msgs, 960.0);
        assert_matches_full_rebuild(&mut virt, &msgs, 960.0);
    }

    #[test]
    #[ignore = "Release micro-benchmark for 1k/10k sync_messages + visible_range (R2-01/R2-06); run with: cargo test -p client-app-desktop --release bench_virtualizer_unchanged_and_scroll_1k_10k -- --ignored --nocapture"]
    fn bench_virtualizer_unchanged_and_scroll_1k_10k() {
        use std::time::Instant;

        fn measure(label: &str, iters: usize, mut f: impl FnMut()) {
            for _ in 0..20 {
                f();
            }
            let mut samples = Vec::with_capacity(iters);
            for _ in 0..iters {
                let t0 = Instant::now();
                f();
                samples.push(t0.elapsed().as_secs_f64() * 1e6);
            }
            samples.sort_by(|a, b| a.partial_cmp(b).unwrap());
            let p50 = samples[samples.len() / 2];
            let p95 = samples[(samples.len() * 95) / 100];
            let p99 = samples[(samples.len() * 99) / 100];
            println!("{label}: iters={iters} p50={p50:.2}us p95={p95:.2}us p99={p99:.2}us");
        }

        for &n in &[1_000usize, 10_000usize] {
            let msgs: Vec<MessageDto> = (0..n)
                .map(|i| {
                    let surf = if i % 50 == 0 {
                        Some(serde_json::json!({"schemaVersion": 1, "root": "n1", "idx": i}))
                    } else {
                        None
                    };
                    mk_msg_with_surface(
                        &format!("msg-{i:05}"),
                        "Sample message line one
second line 日本語",
                        surf,
                    )
                })
                .collect();
            let mut virt = MessageVirtualizer::new(8.0);
            virt.sync_messages(&msgs, 800.0);
            let total = virt.total_height().max(1.0);
            let mut y = 0.0f32;
            measure(&format!("virt_unchanged_sync_and_visible_{n}"), 500, || {
                virt.sync_messages(&msgs, 800.0);
                y = (y + 320.0) % total;
                std::hint::black_box(virt.visible_range(y, 800.0, 5));
            });
        }
    }
}
