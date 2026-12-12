use client_transport::MessageDto;
use std::ops::Range;

#[derive(Debug, Clone, Copy, Default)]
struct CachedHeight {
    height: f32,
    width_bucket: u16,
    measured: bool,
}

#[derive(Debug, Clone)]
pub struct ScrollAnchor {
    pub at_bottom: bool,
    pub item_index: usize,
    pub item_offset: f32,
}

/// Variable-height message cache with O(log N) visible-range lookup, O(1) incremental
/// append synchronization, and scroll-anchor preservation.
#[derive(Debug)]
pub struct MessageVirtualizer {
    entries: Vec<CachedHeight>,
    offsets: Vec<f32>,
    dirty: bool,
    width_bucket: u16,
    first_id: Option<String>,
    last_id: Option<String>,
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
            first_id: None,
            last_id: None,
            item_spacing,
        }
    }

    pub fn sync_messages(&mut self, messages: &[MessageDto], content_width: f32) {
        let bucket = (content_width.max(120.0) / 16.0).round() as u16;
        let width_changed = bucket != self.width_bucket;
        if width_changed {
            self.width_bucket = bucket;
        }

        let old_len = self.entries.len();
        let new_len = messages.len();

        let is_incremental_append = old_len > 0
            && new_len > old_len
            && self.first_id.as_deref() == Some(messages[0].id.as_str())
            && self.last_id.as_deref() == Some(messages[old_len - 1].id.as_str());

        if is_incremental_append {
            // Fast path: preserve all existing measured heights & offsets and append only new items (O(k)).
            if width_changed {
                for (i, msg) in messages[..old_len].iter().enumerate() {
                    if !self.entries[i].measured {
                        self.entries[i].height = estimate_message_height(msg, content_width);
                        self.entries[i].width_bucket = bucket;
                        self.dirty = true;
                    }
                }
            }
            self.entries.reserve(new_len - old_len);
            if !self.dirty {
                self.offsets.reserve(new_len - old_len);
            }
            for msg in &messages[old_len..] {
                let h = estimate_message_height(msg, content_width);
                self.entries.push(CachedHeight {
                    height: h,
                    width_bucket: bucket,
                    measured: false,
                });
                if !self.dirty {
                    let prev_end = *self.offsets.last().unwrap_or(&0.0);
                    let next_end = prev_end + self.item_spacing + h;
                    self.offsets.push(next_end);
                }
            }
            self.last_id = messages.last().map(|m| m.id.clone());
        } else if old_len != new_len
            || (new_len > 0
                && (self.first_id.as_deref() != Some(messages[0].id.as_str())
                    || self.last_id.as_deref() != messages.last().map(|m| m.id.as_str())))
        {
            self.entries.clear();
            self.entries.reserve(new_len);
            for msg in messages {
                self.entries.push(CachedHeight {
                    height: estimate_message_height(msg, content_width),
                    width_bucket: bucket,
                    measured: false,
                });
            }
            self.first_id = messages.first().map(|m| m.id.clone());
            self.last_id = messages.last().map(|m| m.id.clone());
            self.dirty = true;
        } else if width_changed {
            for (i, msg) in messages.iter().enumerate() {
                if !self.entries[i].measured {
                    self.entries[i].height = estimate_message_height(msg, content_width);
                    self.entries[i].width_bucket = bucket;
                    self.dirty = true;
                }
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
    ) -> f32 {
        let bucket = (content_width.max(120.0) / 16.0).round() as u16;
        let Some(entry) = self.entries.get_mut(index) else {
            return 0.0;
        };
        let clamped = measured_height.max(40.0);
        let delta = clamped - entry.height;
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
        self.entries.get(index).map_or(0.0, |e| e.height)
    }

    pub fn visible_range(
        &mut self,
        scroll_y: f32,
        viewport_h: f32,
        overscan: usize,
    ) -> Range<usize> {
        self.ensure_offsets();
        let n = self.entries.len();
        if n == 0 {
            return 0..0;
        }
        let top_y = scroll_y.max(0.0);
        let bottom_y = (top_y + viewport_h.max(1.0)).max(top_y);
        let first_visible = self.offsets[1..]
            .partition_point(|&bottom| bottom <= top_y)
            .min(n - 1);
        let past_last = self.offsets[..n].partition_point(|&top| top < bottom_y);
        let start = first_visible.saturating_sub(overscan);
        let end = (past_last + overscan).min(n);
        start..end.max(start)
    }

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

pub fn estimate_message_height(msg: &MessageDto, content_width: f32) -> f32 {
    let text_width = (content_width - 76.0).max(180.0);
    let approx_chars_per_line = (text_width / 11.5).max(14.0);
    let mut lines = 0.0f32;
    let mut in_code = false;

    for raw_line in msg.content.lines() {
        let trimmed = raw_line.trim();
        if trimmed.starts_with("```") {
            in_code = !in_code;
            lines += 1.2;
            continue;
        }
        if in_code {
            lines += 1.0;
        } else {
            let units: f32 = raw_line
                .chars()
                .map(|c| if c.is_ascii() { 0.6 } else { 1.15 })
                .sum();
            lines += (units / approx_chars_per_line).ceil().max(1.0);
        }
    }
    if lines == 0.0 {
        lines = 1.0;
    }
    let surface_h = if msg.ui_surface.is_some() { 180.0 } else { 0.0 };
    (52.0 + lines * 21.0 + surface_h).max(60.0)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mk_msg(id: &str, content: &str) -> MessageDto {
        serde_json::from_value(serde_json::json!({
            "id": id,
            "spaceId": "sp-1",
            "channelId": "ch-1",
            "role": "assistant",
            "content": content,
            "createdAt": "2026-12-12T00:00:00Z"
        }))
        .expect("valid MessageDto")
    }

    #[test]
    fn incremental_append_preserves_measured_heights_and_offsets() {
        let mut virt = MessageVirtualizer::new(8.0);
        let mut msgs = vec![mk_msg("m1", "hello"), mk_msg("m2", "world")];
        virt.sync_messages(&msgs, 640.0);
        virt.record_measured_height(0, 123.0, 640.0);
        virt.ensure_offsets();
        let h1 = virt.item_height(1);

        // Append a new message at the tail
        msgs.push(mk_msg("m3", "new message"));
        virt.sync_messages(&msgs, 640.0);

        // Measured height of m1 must be preserved (not cleared)
        assert!((virt.item_height(0) - 123.0).abs() < 0.01);
        assert!((virt.item_height(1) - h1).abs() < 0.01);
        let h2 = virt.item_height(2);
        let expected_total = 123.0 + 8.0 + h1 + 8.0 + h2;
        assert!((virt.total_height() - expected_total).abs() < 0.1);
    }
}
