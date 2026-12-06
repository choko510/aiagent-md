//! Variable-height message cache, O(log N) visible range virtualization,
//! and scroll anchor preservation.

use crate::model::ChatMessage;
use std::ops::Range;

#[derive(Debug, Clone, Copy, Default)]
struct CachedHeight {
    height: f32,
    width_bucket: u16,
    revision: u64,
    measured: bool,
}

#[derive(Debug, Clone)]
pub struct ScrollAnchor {
    pub at_bottom: bool,
    pub item_index: usize,
    pub item_offset: f32,
}

#[derive(Debug)]
pub struct MessageVirtualizer {
    entries: Vec<CachedHeight>,
    /// Prefix sums of heights: `offsets.len() == entries.len() + 1`, `offsets[0] == 0.0`.
    offsets: Vec<f32>,
    dirty: bool,
    width_bucket: u16,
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
            item_spacing,
        }
    }

    pub fn sync_messages(&mut self, messages: &[ChatMessage], content_width: f32) {
        let bucket = (content_width.max(120.0) / 16.0).round() as u16;
        let width_changed = bucket != self.width_bucket;
        if width_changed {
            self.width_bucket = bucket;
        }

        if self.entries.len() != messages.len() {
            let old_len = self.entries.len();
            self.entries.resize(messages.len(), CachedHeight::default());
            for i in old_len..messages.len() {
                let est = estimate_message_height(&messages[i], content_width);
                self.entries[i] = CachedHeight {
                    height: est,
                    width_bucket: bucket,
                    revision: messages[i].revision,
                    measured: false,
                };
            }
            self.dirty = true;
        }

        for (i, msg) in messages.iter().enumerate() {
            let entry = &mut self.entries[i];
            if entry.revision != msg.revision || (width_changed && !entry.measured) {
                entry.height = estimate_message_height(msg, content_width);
                entry.revision = msg.revision;
                entry.width_bucket = bucket;
                entry.measured = false;
                self.dirty = true;
            }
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
        revision: u64,
    ) -> f32 {
        let bucket = (content_width.max(120.0) / 16.0).round() as u16;
        if index >= self.entries.len() {
            return 0.0;
        }
        let clamped = measured_height.max(36.0);
        let entry = &mut self.entries[index];
        let delta = clamped - entry.height;
        if delta.abs() > 0.5 || !entry.measured || entry.width_bucket != bucket || entry.revision != revision {
            entry.height = clamped;
            entry.width_bucket = bucket;
            entry.revision = revision;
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
        self.entries.get(index).map_or(0.0, |e| e.height)
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    /// O(log N) visible range lookup with overscan items above and below.
    pub fn visible_range(&mut self, scroll_y: f32, viewport_h: f32, overscan: usize) -> Range<usize> {
        self.ensure_offsets();
        let n = self.entries.len();
        if n == 0 {
            return 0..0;
        }
        let top_y = scroll_y.max(0.0);
        let bottom_y = (top_y + viewport_h.max(1.0)).max(top_y);

        // First item whose bottom (`offsets[i + 1]`) > top_y
        let first_visible = self.offsets[1..]
            .partition_point(|&bottom| bottom <= top_y)
            .min(n - 1);
        // First item whose top (`offsets[i]`) >= bottom_y
        let past_last = self.offsets[..n].partition_point(|&top| top < bottom_y);

        let start = first_visible.saturating_sub(overscan);
        let end = (past_last + overscan).min(n);
        start..end.max(start)
    }

    /// Captures current scroll anchor before applying streaming updates or height adjustments.
    pub fn capture_anchor(&mut self, scroll_y: f32, viewport_h: f32) -> ScrollAnchor {
        self.ensure_offsets();
        let total = self.total_height();
        let at_bottom = total <= viewport_h + 4.0 || (scroll_y + viewport_h + 24.0 >= total);
        if self.entries.is_empty() {
            return ScrollAnchor {
                at_bottom: true,
                item_index: 0,
                item_offset: 0.0,
            };
        }
        let idx = self.offsets[1..]
            .partition_point(|&bottom| bottom <= scroll_y.max(0.0))
            .min(self.entries.len() - 1);
        let item_top = self.offsets[idx];
        ScrollAnchor {
            at_bottom,
            item_index: idx,
            item_offset: (scroll_y - item_top).max(0.0),
        }
    }

    /// Computes preserved `scroll_y` after height or message list changes.
    pub fn resolve_anchor(&mut self, anchor: &ScrollAnchor, viewport_h: f32) -> f32 {
        self.ensure_offsets();
        let total = self.total_height();
        if total <= viewport_h {
            return 0.0;
        }
        if anchor.at_bottom {
            return (total - viewport_h).max(0.0);
        }
        let idx = anchor.item_index.min(self.entries.len().saturating_sub(1));
        let new_top = self.offsets[idx];
        (new_top + anchor.item_offset).clamp(0.0, (total - viewport_h).max(0.0))
    }
}

/// Estimates visual height before first layout pass so scrollbar & jump-to-bottom work smoothly.
pub fn estimate_message_height(msg: &ChatMessage, content_width: f32) -> f32 {
    let text_width = (content_width - 76.0).max(180.0);
    let approx_chars_per_line = (text_width / 11.5).max(14.0);
    let mut lines = 0.0f32;
    let mut in_code = false;
    let mut table_rows = 0usize;

    for raw_line in msg.text.lines() {
        let trimmed = raw_line.trim();
        if trimmed.starts_with("```") {
            in_code = !in_code;
            lines += 1.2;
            continue;
        }
        if trimmed.starts_with('|') {
            table_rows += 1;
            continue;
        }
        if in_code {
            lines += 1.0;
        } else if trimmed.starts_with('#') {
            lines += 1.6;
        } else {
            // CJK characters are roughly 2x latin width; count display width conservatively
            let units: f32 = raw_line
                .chars()
                .map(|c| if c.is_ascii() { 0.6 } else { 1.15 })
                .sum();
            lines += (units / approx_chars_per_line).ceil().max(1.0);
        }
    }
    if lines == 0.0 && table_rows == 0 {
        lines = 1.0;
    }
    let table_h = if table_rows > 0 {
        (table_rows as f32) * 26.0 + 12.0
    } else {
        0.0
    };
    let cards_h = (msg.branches.len() + msg.channel_links.len() + usize::from(msg.space_link.is_some())) as f32 * 56.0;
    // Header (22) + body lines + padding (28) + cards
    (52.0 + lines * 22.0 + table_h + cards_h).max(58.0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fixture::generate_messages;

    #[test]
    fn virtualizes_10k_messages_to_small_visible_window() {
        let msgs = generate_messages(10_000);
        let mut virt = MessageVirtualizer::new(8.0);
        virt.sync_messages(&msgs, 780.0);

        let total = virt.total_height();
        assert!(total > 500_000.0);

        let r0 = virt.visible_range(0.0, 720.0, 4);
        assert!(r0.len() <= 24, "expected small visible slice, got {}", r0.len());
        assert_eq!(r0.start, 0);

        let mid_y = total * 0.5;
        let r_mid = virt.visible_range(mid_y, 720.0, 4);
        assert!(r_mid.len() <= 24, "expected small visible slice at mid, got {}", r_mid.len());
        assert!(r_mid.start > 3000 && r_mid.end < 7000);
    }

    #[test]
    fn preserves_scroll_anchor_when_scrolled_up_and_streaming_appends() {
        let mut msgs = generate_messages(200);
        let mut virt = MessageVirtualizer::new(8.0);
        virt.sync_messages(&msgs, 780.0);

        // User scrolls to message ~80 (not at bottom)
        let target_y = virt.item_top(80) + 12.0;
        let anchor = virt.capture_anchor(target_y, 600.0);
        assert!(!anchor.at_bottom);
        assert_eq!(anchor.item_index, 80);

        // Append streaming text to last message (index 199)
        msgs[199].text.push_str("\n追加されたストリーミング行\nさらに1行\nさらに2行");
        msgs[199].revision += 1;
        virt.sync_messages(&msgs, 780.0);

        let restored_y = virt.resolve_anchor(&anchor, 600.0);
        assert!((restored_y - target_y).abs() < 1e-3);

        // Also test height refinement above anchor shifts anchor cleanly
        let old_top_80 = virt.item_top(80);
        let delta = virt.record_measured_height(10, virt.item_height(10) + 40.0, 780.0, msgs[10].revision);
        assert!((delta - 40.0).abs() < 1e-3);
        let restored_after_above = virt.resolve_anchor(&anchor, 600.0);
        let new_top_80 = virt.item_top(80);
        assert!((new_top_80 - old_top_80 - 40.0).abs() < 1e-3);
        assert!((restored_after_above - (target_y + 40.0)).abs() < 1e-3);
    }
}
