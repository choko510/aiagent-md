use client_transport::MessageDto;
use serde_json::Value;
use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};
use std::ops::Range;

const MAX_SURFACE_FP_DEPTH: usize = 32;
const MAX_SURFACE_FP_NODES: usize = 2048;
const MAX_SURFACE_FP_BYTES: usize = 64 * 1024;

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
struct MessageFingerprint {
    id_len: usize,
    id_hash: u64,
    content_len: usize,
    content_hash: u64,
    has_surface: bool,
    surface_hash: u64,
}

fn hash_bytes(bytes: &[u8]) -> u64 {
    let mut hasher = DefaultHasher::new();
    bytes.hash(&mut hasher);
    hasher.finish()
}

fn hash_json_bounded(
    v: &Value,
    state: &mut DefaultHasher,
    depth: usize,
    node_budget: &mut usize,
    byte_budget: &mut usize,
) -> bool {
    if depth > MAX_SURFACE_FP_DEPTH || *node_budget == 0 {
        return false;
    }
    *node_budget -= 1;
    std::mem::discriminant(v).hash(state);
    match v {
        Value::Null => true,
        Value::Bool(b) => {
            b.hash(state);
            true
        }
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                0u8.hash(state);
                i.hash(state);
            } else if let Some(u) = n.as_u64() {
                1u8.hash(state);
                u.hash(state);
            } else if let Some(f) = n.as_f64() {
                2u8.hash(state);
                f.to_bits().hash(state);
            }
            true
        }
        Value::String(s) => {
            if s.len() > *byte_budget {
                return false;
            }
            *byte_budget -= s.len();
            s.len().hash(state);
            s.hash(state);
            true
        }
        Value::Array(arr) => {
            if arr.len() > *node_budget {
                return false;
            }
            arr.len().hash(state);
            for item in arr {
                if !hash_json_bounded(item, state, depth + 1, node_budget, byte_budget) {
                    return false;
                }
            }
            true
        }
        Value::Object(map) => {
            if map.len() > *node_budget {
                return false;
            }
            map.len().hash(state);
            for (k, val) in map {
                if k.len() > *byte_budget {
                    return false;
                }
                *byte_budget -= k.len();
                k.len().hash(state);
                k.hash(state);
                if !hash_json_bounded(val, state, depth + 1, node_budget, byte_budget) {
                    return false;
                }
            }
            true
        }
    }
}

fn fingerprint_message(msg: &MessageDto) -> Option<MessageFingerprint> {
    let (has_surface, surface_hash) = match &msg.ui_surface {
        None => (false, 0),
        Some(v) => {
            let mut hasher = DefaultHasher::new();
            let mut node_budget = MAX_SURFACE_FP_NODES;
            let mut byte_budget = MAX_SURFACE_FP_BYTES;
            if !hash_json_bounded(v, &mut hasher, 0, &mut node_budget, &mut byte_budget) {
                return None;
            }
            (true, hasher.finish())
        }
    };
    Some(MessageFingerprint {
        id_len: msg.id.len(),
        id_hash: hash_bytes(msg.id.as_bytes()),
        content_len: msg.content.len(),
        content_hash: hash_bytes(msg.content.as_bytes()),
        has_surface,
        surface_hash,
    })
}

#[derive(Debug, Clone, Copy, Default)]
struct CachedHeight {
    height: f32,
    width_bucket: u16,
    measured: bool,
    fingerprint: Option<MessageFingerprint>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct ScrollAnchor {
    pub at_bottom: bool,
    pub item_index: usize,
    pub item_offset: f32,
}

/// Variable-height message cache with O(log N) visible-range lookup, verified
/// incremental tail-append synchronization, and scroll-anchor preservation.
#[derive(Debug)]
pub struct MessageVirtualizer {
    entries: Vec<CachedHeight>,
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

    fn rebuild_all_entries(&mut self, messages: &[MessageDto], content_width: f32, bucket: u16) {
        self.entries.clear();
        self.entries.reserve(messages.len());
        for msg in messages {
            self.entries.push(CachedHeight {
                height: estimate_message_height(msg, content_width),
                width_bucket: bucket,
                measured: false,
                fingerprint: fingerprint_message(msg),
            });
        }
        self.dirty = true;
    }

    pub fn sync_messages(&mut self, messages: &[MessageDto], content_width: f32) {
        let bucket = (content_width.max(120.0) / 16.0).round() as u16;
        let width_changed = bucket != self.width_bucket;
        if width_changed {
            self.width_bucket = bucket;
        }

        let old_len = self.entries.len();
        let new_len = messages.len();

        if old_len > 0 && new_len > old_len {
            // Verify strict prefix identity before taking the incremental tail-append path.
            let prefix_exact =
                self.entries
                    .iter()
                    .zip(messages[..old_len].iter())
                    .all(
                        |(entry, msg)| match (entry.fingerprint, fingerprint_message(msg)) {
                            (Some(a), Some(b)) => a == b,
                            _ => false,
                        },
                    );

            if prefix_exact {
                // Invalidate ALL entries whose width bucket differs from the target bucket,
                // including measured ones (even if record_measured_height updated a single
                // entry's width_bucket independently of self.width_bucket).
                for (entry, msg) in self.entries.iter_mut().zip(messages[..old_len].iter()) {
                    if entry.width_bucket != bucket {
                        entry.height = estimate_message_height(msg, content_width);
                        entry.width_bucket = bucket;
                        entry.measured = false;
                        self.dirty = true;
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
                        fingerprint: fingerprint_message(msg),
                    });
                    if !self.dirty {
                        // offsets[last] currently holds the end of the previous tail item (without spacing).
                        // Adding a new item turns offsets[last] into the top of the new item, which is
                        // separated from the previous item by item_spacing; the new total_height is top + h.
                        if let Some(prev_end) = self.offsets.last_mut() {
                            *prev_end += self.item_spacing;
                            let next_end = *prev_end + h;
                            self.offsets.push(next_end);
                        } else {
                            self.dirty = true;
                        }
                    }
                }
            } else {
                // Safe fallback when prefix changed (middle insert, replace, reorder, edit).
                self.rebuild_all_entries(messages, content_width, bucket);
            }
        } else if old_len == new_len {
            // Same length: invalidate any entry whose identity or width bucket changed.
            for (entry, msg) in self.entries.iter_mut().zip(messages.iter()) {
                let fp = fingerprint_message(msg);
                let identity_changed = match (entry.fingerprint, fp) {
                    (Some(a), Some(b)) => a != b,
                    _ => true,
                };
                if identity_changed || entry.width_bucket != bucket {
                    entry.height = estimate_message_height(msg, content_width);
                    entry.width_bucket = bucket;
                    entry.measured = false;
                    entry.fingerprint = fp;
                    self.dirty = true;
                }
            }
        } else {
            // Initial population, deletion, truncation, or channel switch.
            self.rebuild_all_entries(messages, content_width, bucket);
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

    fn mk_msg_with_surface(id: &str, content: &str, surface: Option<Value>) -> MessageDto {
        let mut dto = mk_msg(id, content);
        dto.ui_surface = surface;
        dto
    }

    /// Asserts that `actual` matches a freshly rebuilt virtualizer (with the same measured
    /// heights applied where specified) across every offset, height, visible_range, and anchor.
    fn assert_matches_full_rebuild(
        actual: &mut MessageVirtualizer,
        msgs: &[MessageDto],
        width: f32,
        preserved_measured: &[(usize, f32)],
    ) {
        let mut expected = MessageVirtualizer::new(actual.item_spacing);
        expected.sync_messages(msgs, width);
        for &(idx, h) in preserved_measured {
            expected.record_measured_height(idx, h, width);
        }
        expected.ensure_offsets();

        assert_eq!(actual.entries.len(), expected.entries.len());
        assert!((actual.total_height() - expected.total_height()).abs() < 1e-3);
        for i in 0..msgs.len() {
            assert!(
                (actual.item_height(i) - expected.item_height(i)).abs() < 1e-3,
                "item_height mismatch at {i}: actual={} expected={}",
                actual.item_height(i),
                expected.item_height(i)
            );
            assert!(
                (actual.item_top(i) - expected.item_top(i)).abs() < 1e-3,
                "item_top mismatch at {i}: actual={} expected={}",
                actual.item_top(i),
                expected.item_top(i)
            );
        }
        for scroll_y in [0.0, 50.0, 150.0, 350.0, 1000.0] {
            assert_eq!(
                actual.visible_range(scroll_y, 200.0, 2),
                expected.visible_range(scroll_y, 200.0, 2),
                "visible_range mismatch at scroll_y={scroll_y}"
            );
            let a_anchor = actual.capture_anchor(scroll_y, 200.0);
            let e_anchor = expected.capture_anchor(scroll_y, 200.0);
            assert_eq!(a_anchor.at_bottom, e_anchor.at_bottom);
            assert_eq!(a_anchor.item_index, e_anchor.item_index);
            assert!((a_anchor.item_offset - e_anchor.item_offset).abs() < 1e-3);
            assert!(
                (actual.resolve_anchor(&a_anchor, 200.0)
                    - expected.resolve_anchor(&e_anchor, 200.0))
                .abs()
                    < 1e-3
            );
        }
    }

    #[test]
    fn incremental_append_preserves_measured_heights_and_offsets() {
        let mut virt = MessageVirtualizer::new(8.0);
        let mut msgs = vec![mk_msg("m1", "hello"), mk_msg("m2", "world")];
        virt.sync_messages(&msgs, 640.0);
        virt.record_measured_height(0, 123.0, 640.0);
        virt.ensure_offsets();

        // Single tail append
        msgs.push(mk_msg("m3", "new message"));
        virt.sync_messages(&msgs, 640.0);
        assert_matches_full_rebuild(&mut virt, &msgs, 640.0, &[(0, 123.0)]);

        // Multi tail append
        msgs.push(mk_msg("m4", "fourth\nline2"));
        msgs.push(mk_msg("m5", "fifth"));
        virt.sync_messages(&msgs, 640.0);
        assert_matches_full_rebuild(&mut virt, &msgs, 640.0, &[(0, 123.0)]);

        // Consecutive single appends
        for i in 6..=10 {
            msgs.push(mk_msg(&format!("m{i}"), &format!("msg {i}")));
            virt.sync_messages(&msgs, 640.0);
            assert_matches_full_rebuild(&mut virt, &msgs, 640.0, &[(0, 123.0)]);
        }

        // Dirty-state append (record_measured_height without ensure_offsets before sync)
        virt.record_measured_height(2, 185.0, 640.0);
        msgs.push(mk_msg("m11", "after dirty"));
        virt.sync_messages(&msgs, 640.0);
        assert_matches_full_rebuild(&mut virt, &msgs, 640.0, &[(0, 123.0), (2, 185.0)]);
    }

    #[test]
    fn virtualizer_invalidates_on_middle_mutations_edits_and_surface_updates() {
        let width = 640.0;
        let base = vec![
            mk_msg("m1", "first"),
            mk_msg("m2", "second"),
            mk_msg("m3", "third"),
            mk_msg("m4", "fourth"),
        ];

        // 1. Middle replacement (same len, same first & last ID)
        let mut virt = MessageVirtualizer::new(8.0);
        virt.sync_messages(&base, width);
        virt.record_measured_height(1, 222.0, width);
        let mut replaced = base.clone();
        replaced[1] = mk_msg("m2_new", "replaced middle\nline2\nline3");
        virt.sync_messages(&replaced, width);
        assert_matches_full_rebuild(&mut virt, &replaced, width, &[]);

        // 2. Middle insertion (len grows, same first & last ID)
        let mut virt = MessageVirtualizer::new(8.0);
        virt.sync_messages(&base, width);
        virt.record_measured_height(0, 150.0, width);
        virt.record_measured_height(2, 210.0, width);
        let mut inserted = base.clone();
        inserted.insert(2, mk_msg("m2_5", "inserted in middle"));
        virt.sync_messages(&inserted, width);
        assert_matches_full_rebuild(&mut virt, &inserted, width, &[]);

        // 3. Middle deletion
        let mut virt = MessageVirtualizer::new(8.0);
        virt.sync_messages(&base, width);
        virt.record_measured_height(0, 150.0, width);
        let mut deleted = base.clone();
        deleted.remove(1);
        virt.sync_messages(&deleted, width);
        assert_matches_full_rebuild(&mut virt, &deleted, width, &[]);

        // 4. Reorder (swap m2 and m3, same first & last ID)
        let mut virt = MessageVirtualizer::new(8.0);
        virt.sync_messages(&base, width);
        virt.record_measured_height(1, 190.0, width);
        virt.record_measured_height(2, 240.0, width);
        let mut reordered = base.clone();
        reordered.swap(1, 2);
        virt.sync_messages(&reordered, width);
        assert_matches_full_rebuild(&mut virt, &reordered, width, &[]);

        // 5. Same-ID content edit
        let mut virt = MessageVirtualizer::new(8.0);
        virt.sync_messages(&base, width);
        virt.record_measured_height(1, 300.0, width);
        let mut edited = base.clone();
        edited[1].content = "edited\nwith\nmany\nmore\nlines".to_string();
        virt.sync_messages(&edited, width);
        assert_matches_full_rebuild(&mut virt, &edited, width, &[]);

        // 6. Same-ID ui_surface addition / mutation / removal
        let mut virt = MessageVirtualizer::new(8.0);
        virt.sync_messages(&base, width);
        virt.record_measured_height(2, 111.0, width);
        let mut with_surface = base.clone();
        with_surface[2] = mk_msg_with_surface(
            "m3",
            "third",
            Some(serde_json::json!({"schemaVersion": 1, "root": "r"})),
        );
        virt.sync_messages(&with_surface, width);
        assert_matches_full_rebuild(&mut virt, &with_surface, width, &[]);

        // Mutate surface payload while keeping surface Some(...)
        virt.record_measured_height(2, 444.0, width);
        with_surface[2].ui_surface = Some(serde_json::json!({"schemaVersion": 1, "root": "r2"}));
        virt.sync_messages(&with_surface, width);
        assert_matches_full_rebuild(&mut virt, &with_surface, width, &[]);

        // Remove surface (Some -> None)
        virt.record_measured_height(2, 333.0, width);
        with_surface[2].ui_surface = None;
        virt.sync_messages(&with_surface, width);
        assert_matches_full_rebuild(&mut virt, &with_surface, width, &[]);

        // Independent record_measured_height with mismatched width_bucket invalidated on tail append
        virt.record_measured_height(1, 210.0, 320.0);
        with_surface.push(mk_msg("m-tail-after-mismatch", "tail"));
        virt.sync_messages(&with_surface, width);
        assert_matches_full_rebuild(&mut virt, &with_surface, width, &[]);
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
                "another message with wrapping content for width bucket tests",
            ),
        ];
        let mut virt = MessageVirtualizer::new(8.0);
        virt.sync_messages(&msgs, 800.0);
        virt.record_measured_height(0, 95.0, 800.0);
        virt.record_measured_height(1, 105.0, 800.0);
        virt.ensure_offsets();

        // Width change alone must invalidate measured heights
        virt.sync_messages(&msgs, 320.0);
        assert_matches_full_rebuild(&mut virt, &msgs, 320.0, &[]);

        // Re-measure at 320.0, then simultaneously resize to 640.0 AND append a message
        virt.record_measured_height(0, 210.0, 320.0);
        virt.record_measured_height(1, 220.0, 320.0);
        msgs.push(mk_msg("m3", "appended during resize"));
        virt.sync_messages(&msgs, 640.0);
        assert_matches_full_rebuild(&mut virt, &msgs, 640.0, &[]);
    }
}
