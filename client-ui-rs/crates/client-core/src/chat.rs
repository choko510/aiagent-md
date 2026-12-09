use client_ui_model::CanonicalUiSurfaceV1;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet, VecDeque};

/// Post-IME-composition grace window (ms) to suppress stray Enter key events.
pub const DEFAULT_IME_GRACE_MS: u64 = 50;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MessageRole {
    User,
    Assistant,
    System,
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DeliveryStatus {
    Sending,
    #[default]
    Sent,
    Streaming,
    Failed {
        reason: String,
    },
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ChatMessage {
    pub id: String,
    pub channel_id: String,
    pub thread_id: Option<String>,
    pub role: MessageRole,
    pub content: String,
    /// ISO-8601 UTC timestamp string used together with `id` for stable ordering.
    pub created_at: String,
    pub updated_at: Option<String>,
    pub reply_to_message_id: Option<String>,
    pub run_id: Option<String>,
    pub delivery_status: DeliveryStatus,
    pub artifact_ids: Vec<String>,
    pub ui_surface: Option<CanonicalUiSurfaceV1>,
    pub pinned: bool,
}

/// Server-returned keyset cursor page metadata (`UiMessagePageInfoDto`).
#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct KeysetPageInfo {
    pub limit: u32,
    pub has_more_before: bool,
    pub has_more_after: bool,
    pub oldest_cursor: Option<String>,
    pub newest_cursor: Option<String>,
    pub next_before_cursor: Option<String>,
    pub next_after_cursor: Option<String>,
}

/// Active keyset cursor state for a timeline.
#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct KeysetCursorState {
    pub before: Option<String>,
    pub after: Option<String>,
    pub oldest_cursor: Option<String>,
    pub newest_cursor: Option<String>,
    pub has_more_before: bool,
    pub has_more_after: bool,
    pub loading_before: bool,
    pub loading_after: bool,
}

/// Per-run live streaming accumulation buffer supporting concurrent multi-run responses.
use crate::activity::RunStatus;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct StreamingRunBuffer {
    pub run_id: String,
    pub task_id: Option<String>,
    pub reply_to_message_id: Option<String>,
    pub state: String,
    pub accumulated_text: String,
    pub seen_chunk_ids: BTreeSet<String>,
    pub last_seq: u64,
    pub last_cursor: Option<String>,
}

/// Input payload for [`ChatTimelineState::apply_stream_delta`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StreamDeltaInput {
    pub run_id: String,
    pub task_id: Option<String>,
    pub reply_to_message_id: Option<String>,
    pub chunk_id: String,
    pub cursor: Option<String>,
    pub seq: u64,
    pub delta: String,
}

/// Guards Enter-to-submit during and immediately after IME composition.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ImeCompositionGuard {
    pub is_composing: bool,
    pub last_composition_end_ms: Option<u64>,
    pub grace_window_ms: u64,
}

impl Default for ImeCompositionGuard {
    fn default() -> Self {
        Self {
            is_composing: false,
            last_composition_end_ms: None,
            grace_window_ms: DEFAULT_IME_GRACE_MS,
        }
    }
}

impl ImeCompositionGuard {
    pub fn on_composition_start(&mut self) {
        self.is_composing = true;
    }

    pub fn on_composition_end(&mut self, now_ms: u64) {
        self.is_composing = false;
        self.last_composition_end_ms = Some(now_ms);
    }

    /// Returns `true` when Enter must NOT submit the message (active composition or within grace window).
    #[must_use]
    pub fn should_suppress_enter_submit(&self, now_ms: u64) -> bool {
        if self.is_composing {
            return true;
        }
        if let Some(ended_at) = self.last_composition_end_ms
            && now_ms.saturating_sub(ended_at) <= self.grace_window_ms
        {
            return true;
        }
        false
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AttachmentUploadStatus {
    Pending,
    Uploading,
    Completed,
    Failed { reason: String },
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AttachmentDraft {
    pub local_id: String,
    pub file_name: String,
    pub media_type: String,
    pub byte_length: u64,
    pub sha256: Option<String>,
    pub upload_id: Option<String>,
    pub artifact_id: Option<String>,
    pub progress_bytes: u64,
    pub status: AttachmentUploadStatus,
    pub preview_object_url: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ChatManagementState {
    pub search_query: String,
    pub search_matches: Vec<String>,
    pub pinned_message_ids: BTreeSet<String>,
    pub rename_draft: Option<String>,
    pub archived: bool,
    pub deleted_message_ids: BTreeSet<String>,
}

/// Computed visible range and spacers for variable-height message virtualization.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct VirtualWindow {
    pub start_index: usize,
    pub end_index: usize,
    pub total_height: f32,
    pub top_spacer: f32,
    pub bottom_spacer: f32,
}

/// Scroll anchor used to keep viewport stable when prepending older pages.
#[derive(Debug, Clone, PartialEq)]
pub struct ScrollAnchor {
    pub at_bottom: bool,
    pub message_id: Option<String>,
    pub item_offset: f32,
}

#[derive(Debug, Clone, Copy)]
struct CachedHeight {
    height: f32,
    measured: bool,
}

/// O(log N) variable-height timeline virtualizer capable of 10k+ messages.
#[derive(Debug, Clone)]
pub struct VirtualizerState {
    entries: Vec<CachedHeight>,
    prefix_offsets: Vec<f32>,
    dirty: bool,
    width_bucket: u16,
    pub item_spacing: f32,
}

impl Default for VirtualizerState {
    fn default() -> Self {
        Self::new(8.0)
    }
}

impl VirtualizerState {
    #[must_use]
    pub fn new(item_spacing: f32) -> Self {
        Self {
            entries: Vec::new(),
            prefix_offsets: vec![0.0],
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
            self.entries.clear();
            self.entries.reserve(messages.len());
            for msg in messages {
                self.entries.push(CachedHeight {
                    height: estimate_message_height(msg, content_width),
                    measured: false,
                });
            }
            self.dirty = true;
        } else if width_changed {
            for (entry, msg) in self.entries.iter_mut().zip(messages.iter()) {
                if !entry.measured {
                    entry.height = estimate_message_height(msg, content_width);
                    self.dirty = true;
                }
            }
        }

        if self.dirty {
            self.rebuild_offsets();
        }
    }

    pub fn record_measured_height(&mut self, index: usize, measured_height: f32) -> f32 {
        let Some(entry) = self.entries.get_mut(index) else {
            return 0.0;
        };
        let clamped = measured_height.max(40.0);
        let delta = clamped - entry.height;
        if delta.abs() > 0.5 || !entry.measured {
            entry.height = clamped;
            entry.measured = true;
            self.dirty = true;
            return delta;
        }
        0.0
    }

    fn ensure_offsets(&mut self) {
        if self.dirty {
            self.rebuild_offsets();
        }
    }

    fn rebuild_offsets(&mut self) {
        self.prefix_offsets.clear();
        self.prefix_offsets.reserve(self.entries.len() + 1);
        let mut acc = 0.0f32;
        self.prefix_offsets.push(0.0);
        for (idx, entry) in self.entries.iter().enumerate() {
            acc += entry.height;
            if idx + 1 < self.entries.len() {
                acc += self.item_spacing;
            }
            self.prefix_offsets.push(acc);
        }
        self.dirty = false;
    }

    #[must_use]
    pub fn total_height(&mut self) -> f32 {
        self.ensure_offsets();
        *self.prefix_offsets.last().unwrap_or(&0.0)
    }

    #[must_use]
    pub fn compute_window(
        &mut self,
        scroll_y: f32,
        viewport_height: f32,
        overscan: usize,
    ) -> VirtualWindow {
        self.ensure_offsets();
        let n = self.entries.len();
        let total_height = *self.prefix_offsets.last().unwrap_or(&0.0);
        if n == 0 {
            return VirtualWindow {
                start_index: 0,
                end_index: 0,
                total_height: 0.0,
                top_spacer: 0.0,
                bottom_spacer: 0.0,
            };
        }

        let top_y = scroll_y.max(0.0);
        let bottom_y = (top_y + viewport_height.max(1.0)).max(top_y);
        let first_visible = self.prefix_offsets[1..]
            .partition_point(|&bottom| bottom <= top_y)
            .min(n - 1);
        let past_last = self.prefix_offsets[..n].partition_point(|&top| top < bottom_y);

        let start_index = first_visible.saturating_sub(overscan);
        let end_index = (past_last + overscan).min(n).max(start_index);
        let top_spacer = self.prefix_offsets[start_index];
        let end_offset = self.prefix_offsets[end_index];
        let bottom_spacer = (total_height - end_offset).max(0.0);

        VirtualWindow {
            start_index,
            end_index,
            total_height,
            top_spacer,
            bottom_spacer,
        }
    }

    pub fn capture_anchor(
        &mut self,
        messages: &[ChatMessage],
        scroll_y: f32,
        viewport_height: f32,
    ) -> ScrollAnchor {
        self.ensure_offsets();
        let total = self.total_height();
        let at_bottom =
            total <= viewport_height + 4.0 || (scroll_y + viewport_height + 24.0 >= total);
        if self.entries.is_empty() || messages.is_empty() {
            return ScrollAnchor {
                at_bottom: true,
                message_id: None,
                item_offset: 0.0,
            };
        }
        let idx = self.prefix_offsets[1..]
            .partition_point(|&bottom| bottom <= scroll_y.max(0.0))
            .min(self.entries.len() - 1);
        let item_top = self.prefix_offsets[idx];
        ScrollAnchor {
            at_bottom,
            message_id: messages.get(idx).map(|m| m.id.clone()),
            item_offset: (scroll_y - item_top).max(0.0),
        }
    }

    pub fn resolve_anchor(
        &mut self,
        messages: &[ChatMessage],
        anchor: &ScrollAnchor,
        viewport_height: f32,
    ) -> f32 {
        self.ensure_offsets();
        let total = self.total_height();
        if total <= viewport_height {
            return 0.0;
        }
        if anchor.at_bottom {
            return (total - viewport_height).max(0.0);
        }
        if let Some(ref target_id) = anchor.message_id
            && let Some(idx) = messages.iter().position(|m| m.id == *target_id)
        {
            let new_top = self.prefix_offsets.get(idx).copied().unwrap_or(0.0);
            return (new_top + anchor.item_offset).clamp(0.0, (total - viewport_height).max(0.0));
        }
        0.0
    }

    pub fn purge(&mut self) {
        self.entries.clear();
        self.prefix_offsets.clear();
        self.prefix_offsets.push(0.0);
        self.dirty = false;
        self.width_bucket = 0;
    }
}

#[must_use]
pub fn estimate_message_height(msg: &ChatMessage, content_width: f32) -> f32 {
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

/// Complete chat timeline state with keyset paging, streaming, IME guard, and 10k+ virtualization.
#[derive(Debug, Clone, Default)]
pub struct ChatTimelineState {
    pub channel_id: Option<String>,
    pub thread_id: Option<String>,
    /// Deduplicated messages in strict ascending `(created_at, id)` order.
    pub messages: Vec<ChatMessage>,
    index_by_id: BTreeMap<String, usize>,
    pub cursor: KeysetCursorState,
    pub active_streams: BTreeMap<String, StreamingRunBuffer>,
    /// Bounded FIFO set of recently finalized run IDs so delayed out-of-order `stream_delta`
    /// or `run_state` events never resurrect a completed stream buffer (chronological eviction,
    /// never lexicographic).
    finalized_run_ids: BTreeSet<String>,
    finalized_run_order: VecDeque<String>,
    /// Eviction-advancing monotonic watermark for finalized runs evicted past 256.
    /// Prevents delayed/replayed deltas or states for old UUIDv7/ordered runs (>256, >1000)
    /// from resurrecting phantom streams while keeping tombstone memory O(1) bounded.
    pub evicted_finalized_watermark_run_id: Option<String>,
    /// Monotonic stream epoch incremented on channel clear/switch or full snapshot resync.
    pub stream_epoch: u64,
    pub draft_text: String,
    pub ime_guard: ImeCompositionGuard,
    pub selected_model: Option<String>,
    pub available_models: Vec<String>,
    pub attachments: Vec<AttachmentDraft>,
    pub management: ChatManagementState,
    pub virtualizer: VirtualizerState,
}

impl ChatTimelineState {
    /// Merges a keyset-paged batch of messages with ID deduplication and stable `(created_at, id)` ordering.
    ///
    /// When `preserve_older` is `true`, already-loaded older messages are retained alongside the
    /// newly fetched page (preserving canonical deduplication and ordering contract).
    pub fn merge_page(
        &mut self,
        incoming: Vec<ChatMessage>,
        page_info: KeysetPageInfo,
        preserve_older: bool,
    ) {
        let incoming_empty = incoming.is_empty();
        let prev_oldest_key = self
            .messages
            .first()
            .map(|m| (m.created_at.clone(), m.id.clone()));
        if !preserve_older {
            self.messages.clear();
            self.index_by_id.clear();
        }

        let mut merged_by_id: BTreeMap<String, ChatMessage> = BTreeMap::new();
        for existing in self.messages.drain(..) {
            if !self.management.deleted_message_ids.contains(&existing.id) {
                merged_by_id.insert(existing.id.clone(), existing);
            }
        }
        for msg in incoming {
            if !self.management.deleted_message_ids.contains(&msg.id) {
                merged_by_id.insert(msg.id.clone(), msg);
            }
        }

        let mut ordered: Vec<ChatMessage> = merged_by_id.into_values().collect();
        ordered.sort_by(|a, b| {
            a.created_at
                .cmp(&b.created_at)
                .then_with(|| a.id.cmp(&b.id))
        });

        self.index_by_id.clear();
        for (idx, msg) in ordered.iter().enumerate() {
            self.index_by_id.insert(msg.id.clone(), idx);
        }
        self.messages = ordered;

        if preserve_older {
            let extended_older = match (prev_oldest_key.as_ref(), self.messages.first()) {
                (None, Some(_)) => true,
                (Some((prev_ts, prev_id)), Some(curr)) => {
                    (curr.created_at.as_str(), curr.id.as_str())
                        < (prev_ts.as_str(), prev_id.as_str())
                }
                _ => false,
            };
            if self.cursor.oldest_cursor.is_none() || extended_older {
                self.cursor.oldest_cursor = page_info.oldest_cursor;
                self.cursor.before = page_info.next_before_cursor;
                self.cursor.has_more_before = page_info.has_more_before;
            } else if !page_info.has_more_before && incoming_empty {
                self.cursor.has_more_before = false;
            }
            if page_info.newest_cursor.is_some() {
                self.cursor.newest_cursor = page_info.newest_cursor;
                self.cursor.after = page_info.next_after_cursor;
                self.cursor.has_more_after = page_info.has_more_after;
            }
        } else {
            self.cursor.before = page_info.next_before_cursor;
            self.cursor.after = page_info.next_after_cursor;
            self.cursor.oldest_cursor = page_info.oldest_cursor;
            self.cursor.newest_cursor = page_info.newest_cursor;
            self.cursor.has_more_before = page_info.has_more_before;
            self.cursor.has_more_after = page_info.has_more_after;
        }
        self.cursor.loading_before = false;
        self.cursor.loading_after = false;
        self.refresh_search_matches();
    }

    /// Clears all loaded messages and keeps `index_by_id` and `search_matches` synchronized.
    pub fn clear_messages(&mut self) {
        self.messages.clear();
        self.index_by_id.clear();
        self.management.search_matches.clear();
        self.finalized_run_ids.clear();
        self.finalized_run_order.clear();
        self.evicted_finalized_watermark_run_id = None;
        self.stream_epoch = self.stream_epoch.saturating_add(1);
    }

    fn resolve_index_by_id(&mut self, message_id: &str) -> Option<usize> {
        if let Some(&idx) = self.index_by_id.get(message_id) {
            if self.messages.get(idx).is_some_and(|m| m.id == message_id) {
                return Some(idx);
            }
            self.rebuild_index();
            return self.index_by_id.get(message_id).copied();
        }
        if self.index_by_id.len() != self.messages.len() {
            self.rebuild_index();
            return self.index_by_id.get(message_id).copied();
        }
        None
    }

    /// Upserts a single message while keeping `(created_at, id)` ascending order and deduplication.
    /// Removes a message (e.g. optimistic or streaming placeholder) and rebuilds `index_by_id`
    /// so subsequent `upsert_message` calls never observe stale indices.
    pub fn remove_message_by_id(&mut self, message_id: &str) {
        let before = self.messages.len();
        self.messages.retain(|m| m.id != message_id);
        if self.messages.len() != before {
            self.rebuild_index();
            self.management.search_matches.retain(|id| id != message_id);
        }
    }

    pub fn upsert_message(&mut self, msg: ChatMessage) {
        if self.management.deleted_message_ids.contains(&msg.id) {
            return;
        }
        let search_query = self.management.search_query.trim().to_lowercase();
        if let Some(idx) = self.resolve_index_by_id(&msg.id) {
            let order_unchanged = self.messages[idx].created_at == msg.created_at;
            let was_matching = !search_query.is_empty()
                && self.messages[idx]
                    .content
                    .to_lowercase()
                    .contains(&search_query);
            let now_matching =
                !search_query.is_empty() && msg.content.to_lowercase().contains(&search_query);
            self.messages[idx] = msg;
            if order_unchanged {
                if was_matching != now_matching {
                    self.refresh_search_matches();
                }
                return;
            }
        } else {
            let is_strictly_newer = self
                .messages
                .last()
                .is_none_or(|last| (&last.created_at, &last.id) < (&msg.created_at, &msg.id));
            let idx = self.messages.len();
            let id = msg.id.clone();
            let matches_search =
                !search_query.is_empty() && msg.content.to_lowercase().contains(&search_query);
            self.messages.push(msg);
            if is_strictly_newer {
                self.index_by_id.insert(id.clone(), idx);
                if matches_search {
                    self.management.search_matches.push(id);
                }
                return;
            }
        }

        self.messages.sort_by(|a, b| {
            a.created_at
                .cmp(&b.created_at)
                .then_with(|| a.id.cmp(&b.id))
        });
        self.rebuild_index();
        self.refresh_search_matches();
    }

    fn is_run_finalized_or_below_watermark(&self, run_id: &str) -> bool {
        if self.finalized_run_ids.contains(run_id) {
            return true;
        }
        if !self.active_streams.contains_key(run_id)
            && let Some(ref wm) = self.evicted_finalized_watermark_run_id
            && run_id <= wm.as_str()
        {
            return true;
        }
        false
    }

    fn record_finalized_run(&mut self, run_id: &str) {
        if self.finalized_run_ids.contains(run_id) {
            return;
        }
        while self.finalized_run_order.len() >= 256 {
            if let Some(oldest) = self.finalized_run_order.pop_front() {
                self.finalized_run_ids.remove(&oldest);
                let advance = match &self.evicted_finalized_watermark_run_id {
                    None => true,
                    Some(cur) => oldest.as_str() > cur.as_str(),
                };
                if advance {
                    self.evicted_finalized_watermark_run_id = Some(oldest);
                }
            }
        }
        self.finalized_run_ids.insert(run_id.to_owned());
        self.finalized_run_order.push_back(run_id.to_owned());
    }

    /// Applies a stream delta only when `expected_stream_epoch` matches `self.stream_epoch`,
    /// fencing stale SSE chunks emitted prior to `clear_messages()` or `purge()`.
    pub fn apply_stream_delta_with_epoch(
        &mut self,
        expected_stream_epoch: u64,
        input: StreamDeltaInput,
    ) {
        if expected_stream_epoch != self.stream_epoch {
            return;
        }
        self.apply_stream_delta(input);
    }

    pub fn apply_stream_delta(&mut self, input: StreamDeltaInput) {
        if self.is_run_finalized_or_below_watermark(&input.run_id) {
            return;
        }
        let entry = self
            .active_streams
            .entry(input.run_id.clone())
            .or_insert_with(|| StreamingRunBuffer {
                run_id: input.run_id,
                task_id: input.task_id.clone(),
                reply_to_message_id: input.reply_to_message_id.clone(),
                state: "STREAMING".to_owned(),
                accumulated_text: String::new(),
                seen_chunk_ids: BTreeSet::new(),
                last_seq: 0,
                last_cursor: None,
            });

        if input.seq > 0 && entry.last_seq > 0 && input.seq <= entry.last_seq {
            return;
        }
        if !entry.seen_chunk_ids.insert(input.chunk_id) {
            return;
        }
        if entry.task_id.is_none() {
            entry.task_id = input.task_id;
        }
        if entry.reply_to_message_id.is_none() {
            entry.reply_to_message_id = input.reply_to_message_id;
        }
        entry.accumulated_text.push_str(&input.delta);
        if input.seq > entry.last_seq {
            entry.last_seq = input.seq;
        }
        if input.cursor.is_some() {
            entry.last_cursor = input.cursor;
        }
    }

    /// Applies a run state transition only when `expected_stream_epoch` matches `self.stream_epoch`.
    pub fn apply_run_state_with_epoch(
        &mut self,
        expected_stream_epoch: u64,
        run_id: String,
        task_id: Option<String>,
        state: String,
    ) {
        if expected_stream_epoch != self.stream_epoch {
            return;
        }
        self.apply_run_state(run_id, task_id, state);
    }

    pub fn apply_run_state(&mut self, run_id: String, task_id: Option<String>, state: String) {
        let parsed = RunStatus::parse(&state);
        if self.is_run_finalized_or_below_watermark(&run_id) {
            return;
        }
        if parsed.is_terminal() {
            if let Some(existing) = self.active_streams.get(&run_id)
                && existing.accumulated_text.is_empty()
            {
                self.active_streams.remove(&run_id);
                self.record_finalized_run(&run_id);
                return;
            }
            if !self.active_streams.contains_key(&run_id) {
                self.record_finalized_run(&run_id);
                return;
            }
        }
        let normalized_state = if parsed == RunStatus::Unknown {
            state
        } else {
            parsed.as_canonical_str().to_owned()
        };
        let entry = self
            .active_streams
            .entry(run_id.clone())
            .or_insert_with(|| StreamingRunBuffer {
                run_id: run_id.clone(),
                task_id: task_id.clone(),
                reply_to_message_id: None,
                state: normalized_state.clone(),
                accumulated_text: String::new(),
                seen_chunk_ids: BTreeSet::new(),
                last_seq: 0,
                last_cursor: None,
            });
        if entry.task_id.is_none() {
            entry.task_id = task_id;
        }
        entry.state = normalized_state;
        if parsed.is_terminal() {
            self.record_finalized_run(&run_id);
        }
    }

    pub fn apply_message_final(&mut self, message: ChatMessage) {
        if let Some(ref run_id) = message.run_id {
            self.active_streams.remove(run_id);
            self.record_finalized_run(run_id);
        }
        self.upsert_message(message);
    }

    #[must_use]
    pub fn can_submit_draft(&self, now_ms: u64) -> bool {
        if self.ime_guard.should_suppress_enter_submit(now_ms) {
            return false;
        }
        !self.draft_text.trim().is_empty() || !self.attachments.is_empty()
    }

    pub fn toggle_pin_message(&mut self, message_id: &str) {
        if let Some(idx) = self.resolve_index_by_id(message_id) {
            let pinned = !self.messages[idx].pinned;
            self.messages[idx].pinned = pinned;
            if pinned {
                self.management
                    .pinned_message_ids
                    .insert(message_id.to_owned());
            } else {
                self.management.pinned_message_ids.remove(message_id);
            }
        }
    }

    pub fn delete_message(&mut self, message_id: &str) {
        self.management
            .deleted_message_ids
            .insert(message_id.to_owned());
        self.management.pinned_message_ids.remove(message_id);
        self.messages.retain(|m| m.id != message_id);
        self.rebuild_index();
        self.refresh_search_matches();
    }

    pub fn set_search_query(&mut self, query: String) {
        self.management.search_query = query;
        self.refresh_search_matches();
    }

    fn refresh_search_matches(&mut self) {
        let q = self.management.search_query.trim().to_lowercase();
        if q.is_empty() {
            self.management.search_matches.clear();
            return;
        }
        self.management.search_matches = self
            .messages
            .iter()
            .filter(|m| m.content.to_lowercase().contains(&q))
            .map(|m| m.id.clone())
            .collect();
    }

    fn rebuild_index(&mut self) {
        self.index_by_id.clear();
        for (idx, msg) in self.messages.iter().enumerate() {
            self.index_by_id.insert(msg.id.clone(), idx);
        }
    }

    pub fn purge(&mut self) {
        self.channel_id = None;
        self.thread_id = None;
        self.messages.clear();
        self.index_by_id.clear();
        self.cursor = KeysetCursorState::default();
        self.active_streams.clear();
        self.finalized_run_ids.clear();
        self.finalized_run_order.clear();
        self.evicted_finalized_watermark_run_id = None;
        self.stream_epoch = self.stream_epoch.saturating_add(1);
        self.draft_text.clear();
        self.ime_guard = ImeCompositionGuard::default();
        self.selected_model = None;
        self.available_models.clear();
        self.attachments.clear();
        self.management = ChatManagementState::default();
        self.virtualizer.purge();
    }

}

#[cfg(test)]
mod r11_chat_tests {
    use super::*;

    #[test]
    fn finalized_run_ids_evicts_chronologically_fifo_not_lexicographically() {
        let mut timeline = ChatTimelineState::default();
        // Finalize 255 runs with lexicographically larger IDs ("run_z_000".."run_z_254")
        for i in 0..255u32 {
            let rid = format!("run_z_{i:03}");
            timeline.apply_run_state(rid, None, "SUCCEEDED".to_owned());
        }
        // Now finalize "run_a_newest" (lexicographically SMALLEST, but chronologically NEWEST)
        timeline.apply_run_state("run_a_newest".to_owned(), None, "SUCCEEDED".to_owned());
        // Finalize one more run to trigger eviction of the oldest ("run_z_000"), NOT "run_a_newest"!
        timeline.apply_run_state("run_z_255".to_owned(), None, "SUCCEEDED".to_owned());

        // Delayed delta for "run_a_newest" MUST be rejected (not resurrected)
        timeline.apply_stream_delta(StreamDeltaInput {
            run_id: "run_a_newest".to_owned(),
            task_id: None,
            reply_to_message_id: None,
            chunk_id: "late-chunk".to_owned(),
            delta: "zombie".to_owned(),
            seq: 99,
            cursor: None,
        });
        assert!(!timeline.active_streams.contains_key("run_a_newest"));
    }

    #[test]
    fn r11_final_07a_over_1000_finalized_runs_never_resurrect_while_bounded_and_concurrent_active_survives() {
        let mut tl = ChatTimelineState::default();
        tl.apply_stream_delta(StreamDeltaInput {
            run_id: "01900000-0000-7000-8000-000000000000".to_owned(),
            task_id: None,
            reply_to_message_id: None,
            chunk_id: "c-live-1".to_owned(),
            seq: 1,
            delta: "still running".to_owned(),
            cursor: None,
        });

        for i in 1..=1050usize {
            let rid = format!("01900000-0000-7000-8000-{i:012}");
            tl.apply_run_state(rid, None, "SUCCEEDED".to_owned());
        }
        assert_eq!(tl.finalized_run_ids.len(), 256);
        assert!(tl.evicted_finalized_watermark_run_id.is_some());

        for old_i in [1usize, 42, 257, 500, 794] {
            let old_rid = format!("01900000-0000-7000-8000-{old_i:012}");
            tl.apply_stream_delta(StreamDeltaInput {
                run_id: old_rid.clone(),
                task_id: None,
                reply_to_message_id: None,
                chunk_id: format!("stale-{old_i}"),
                seq: 99,
                delta: "ghost resurrection".to_owned(),
                cursor: None,
            });
            tl.apply_run_state(old_rid.clone(), None, "RUNNING".to_owned());
            assert!(
                !tl.active_streams.contains_key(&old_rid),
                "Evicted finalized run {old_rid} resurrected!"
            );
        }

        tl.apply_stream_delta(StreamDeltaInput {
            run_id: "01900000-0000-7000-8000-000000000000".to_owned(),
            task_id: None,
            reply_to_message_id: None,
            chunk_id: "c-live-2".to_owned(),
            seq: 2,
            delta: " + more".to_owned(),
            cursor: None,
        });
        assert_eq!(
            tl.active_streams["01900000-0000-7000-8000-000000000000"].accumulated_text,
            "still running + more"
        );

        let prev_epoch = tl.stream_epoch;
        tl.clear_messages();
        assert_eq!(tl.stream_epoch, prev_epoch + 1);
        assert!(tl.evicted_finalized_watermark_run_id.is_none());

        // Stale epoch delta/state must be dropped after clear_messages()
        tl.apply_stream_delta_with_epoch(
            prev_epoch,
            StreamDeltaInput {
                run_id: "stale-run-after-clear".to_owned(),
                task_id: None,
                reply_to_message_id: None,
                chunk_id: "c1".to_owned(),
                delta: "should not resurrect".to_owned(),
                seq: 1,
                cursor: None,
            },
        );
        tl.apply_run_state_with_epoch(
            prev_epoch,
            "stale-run-after-clear".to_owned(),
            None,
            "RUNNING".to_owned(),
        );
        assert!(!tl.active_streams.contains_key("stale-run-after-clear"));
    }
}
