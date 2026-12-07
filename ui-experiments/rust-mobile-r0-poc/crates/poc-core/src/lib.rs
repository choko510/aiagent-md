use client_theme::{ThemeSnapshot, builtin_dark, builtin_light};
use client_ui_model::{
    MAX_AGGREGATE_UPDATES_PER_SEC, RejectCode, StreamApplyResult, SurfaceUpdateQueue,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;

/// Safari emits `keydown(Enter)` right after `compositionend` in some Japanese IME flows.
pub const SAFARI_POST_COMMIT_GUARD_MS: u64 = 50;
/// V8 spec: Home icon hover opens the history flyout after 200ms on desktop.
pub const HOME_FLYOUT_HOVER_MS: u64 = 200;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SpaceMode {
    Home,
    Space(String),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RightPanelTab {
    Threads,
    Notes,
    Artifacts,
    Runs,
}

impl RightPanelTab {
    pub const ALL: [Self; 4] = [Self::Threads, Self::Notes, Self::Artifacts, Self::Runs];

    pub fn label_ja(self) -> &'static str {
        match self {
            Self::Threads => "スレッド",
            Self::Notes => "共有メモ",
            Self::Artifacts => "成果物",
            Self::Runs => "実行履歴",
        }
    }

    pub fn id(self) -> &'static str {
        match self {
            Self::Threads => "threads",
            Self::Notes => "notes",
            Self::Artifacts => "artifacts",
            Self::Runs => "runs",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ChannelInfo {
    pub id: String,
    pub name: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SpaceInfo {
    pub id: String,
    pub name: String,
    pub channels: Vec<ChannelInfo>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ChatMessage {
    pub id: String,
    pub author: String,
    pub markdown: String,
    pub estimated_height_px: u32,
}

/// Japanese IME / Mobile composition guard shared across Web DOM and Mobile WebView/JNI.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ImeComposerState {
    pub draft: String,
    pub preedit: String,
    pub composing: bool,
    pub last_commit_ms: Option<u64>,
}

impl ImeComposerState {
    pub fn on_composition_start(&mut self) {
        self.composing = true;
        self.preedit.clear();
    }

    pub fn on_composition_update(&mut self, text: impl Into<String>) {
        self.composing = true;
        self.preedit = text.into();
    }

    pub fn on_composition_end(&mut self, committed: impl Into<String>, now_ms: u64) {
        self.composing = false;
        self.preedit.clear();
        let committed_text = committed.into();
        if !committed_text.is_empty() && !self.draft.ends_with(&committed_text) {
            self.draft.push_str(&committed_text);
        }
        self.last_commit_ms = Some(now_ms);
    }

    pub fn set_draft(&mut self, text: impl Into<String>) {
        self.draft = text.into();
    }

    /// Returns `true` iff pressing Enter should submit the message.
    /// Guards against:
    /// - active composition (`is_composing` or internal `composing`),
    /// - Android Gboard / legacy WebKit IME keycode (`229`),
    /// - `Shift+Enter` multiline insertion,
    /// - Safari immediate post-`compositionend` Enter within `SAFARI_POST_COMMIT_GUARD_MS`.
    pub fn should_submit_on_enter(
        &self,
        event_is_composing: bool,
        key_code: u32,
        shift_key: bool,
        now_ms: u64,
    ) -> bool {
        if shift_key || event_is_composing || self.composing || key_code == 229 {
            return false;
        }
        if let Some(commit_ms) = self.last_commit_ms
            && now_ms.saturating_sub(commit_ms) <= SAFARI_POST_COMMIT_GUARD_MS
        {
            return false;
        }
        !self.draft.trim().is_empty()
    }

    pub fn insert_newline(&mut self) {
        self.draft.push('\n');
    }

    pub fn take_submitted(&mut self) -> Option<String> {
        let trimmed = self.draft.trim();
        if trimmed.is_empty() {
            return None;
        }
        let submitted = self.draft.clone();
        self.draft.clear();
        self.preedit.clear();
        self.composing = false;
        Some(submitted)
    }
}

/// O(log N) variable-height virtual scroller for 10,000+ chat messages with 0px prepend drift.
#[derive(Debug, Clone, Default)]
pub struct VariableHeightVirtualList {
    messages: Vec<ChatMessage>,
    /// prefix_offsets[i] = sum of heights of messages[0..i]; len == messages.len() + 1
    prefix_offsets: Vec<u64>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct VirtualWindow {
    pub start_index: usize,
    pub end_index: usize,
    pub top_spacer_px: u64,
    pub bottom_spacer_px: u64,
    pub total_height_px: u64,
}

impl VariableHeightVirtualList {
    pub fn new() -> Self {
        Self {
            messages: Vec::new(),
            prefix_offsets: vec![0],
        }
    }

    pub fn len(&self) -> usize {
        self.messages.len()
    }

    pub fn is_empty(&self) -> bool {
        self.messages.is_empty()
    }

    pub fn total_height_px(&self) -> u64 {
        *self.prefix_offsets.last().unwrap_or(&0)
    }

    pub fn messages(&self) -> &[ChatMessage] {
        &self.messages
    }

    pub fn push(&mut self, msg: ChatMessage) {
        let h = u64::from(msg.estimated_height_px.max(24));
        let next = self.total_height_px() + h;
        self.messages.push(msg);
        self.prefix_offsets.push(next);
    }

    /// Prepends older messages and returns the exact pixel delta to add to `scrollTop`
    /// so the previously visible anchor message stays at the exact same viewport offset (0px drift).
    pub fn prepend(&mut self, older: Vec<ChatMessage>) -> u64 {
        if older.is_empty() {
            return 0;
        }
        let mut added_height = 0u64;
        for m in &older {
            added_height += u64::from(m.estimated_height_px.max(24));
        }
        let mut combined = Vec::with_capacity(older.len() + self.messages.len());
        combined.extend(older);
        combined.append(&mut self.messages);
        self.messages = combined;
        self.rebuild_prefix();
        added_height
    }

    pub fn update_measured_height(&mut self, index: usize, height_px: u32) {
        if let Some(m) = self.messages.get_mut(index) {
            let clamped = height_px.max(24);
            if m.estimated_height_px != clamped {
                m.estimated_height_px = clamped;
                self.rebuild_prefix();
            }
        }
    }

    fn rebuild_prefix(&mut self) {
        self.prefix_offsets.clear();
        self.prefix_offsets.reserve(self.messages.len() + 1);
        let mut acc = 0u64;
        self.prefix_offsets.push(0);
        for m in &self.messages {
            acc += u64::from(m.estimated_height_px.max(24));
            self.prefix_offsets.push(acc);
        }
    }

    pub fn visible_range(
        &self,
        scroll_top: u64,
        viewport_height: u64,
        overscan: usize,
    ) -> VirtualWindow {
        let count = self.messages.len();
        if count == 0 {
            return VirtualWindow {
                start_index: 0,
                end_index: 0,
                top_spacer_px: 0,
                bottom_spacer_px: 0,
                total_height_px: 0,
            };
        }

        // First index whose bottom edge > scroll_top.
        let first_visible = self
            .prefix_offsets
            .partition_point(|&offset| offset <= scroll_top)
            .saturating_sub(1)
            .min(count.saturating_sub(1));

        let viewport_bottom = scroll_top.saturating_add(viewport_height);
        let last_visible = self
            .prefix_offsets
            .partition_point(|&offset| offset < viewport_bottom)
            .min(count);

        let start_index = first_visible.saturating_sub(overscan);
        let end_index = (last_visible + overscan).min(count);
        let top_spacer_px = self.prefix_offsets[start_index];
        let total_height_px = self.total_height_px();
        let bottom_spacer_px = total_height_px.saturating_sub(self.prefix_offsets[end_index]);

        VirtualWindow {
            start_index,
            end_index,
            top_spacer_px,
            bottom_spacer_px,
            total_height_px,
        }
    }

    pub fn seed_synthetic_10k(&mut self) {
        self.messages.clear();
        self.prefix_offsets.clear();
        self.prefix_offsets.push(0);
        self.messages.reserve(10_000);
        self.prefix_offsets.reserve(10_001);

        let mut acc = 0u64;
        for i in 0..10_000u32 {
            let (author, markdown, height) = match i % 4 {
                0 => (
                    "User",
                    format!("メッセージ #{i}: **設計確認**と `client-ui-model` の共有テスト"),
                    56u32,
                ),
                1 => (
                    "Assistant",
                    format!(
                        "応答 #{i}: 日本語 IME・仮想スクロール検証中。\n- 10,000件可変長\n- 50 updates/s キュー"
                    ),
                    108u32,
                ),
                2 => (
                    "Assistant",
                    format!(
                        "```rust\n// item {i}\nlet q = SurfaceUpdateQueue::default();\n```"
                    ),
                    136u32,
                ),
                _ => (
                    "User",
                    format!("了解です #{i}。右パネルの成果物タブも確認します。"),
                    64u32,
                ),
            };
            acc += u64::from(height);
            self.messages.push(ChatMessage {
                id: format!("msg-{i:05}"),
                author: author.to_string(),
                markdown,
                estimated_height_px: height,
            });
            self.prefix_offsets.push(acc);
        }
    }
}

/// Safe, XSS-free pure-Rust Markdown-to-HTML subset renderer for selectable DOM text.
pub fn render_safe_markdown_html(input: &str) -> String {
    let mut out = String::with_capacity(input.len() + 64);
    let mut in_code_block = false;
    let mut in_list = false;

    for line in input.lines() {
        let trimmed = line.trim_start();
        if trimmed.starts_with("```") {
            if in_list {
                out.push_str("</ul>");
                in_list = false;
            }
            if in_code_block {
                out.push_str("</code></pre>");
                in_code_block = false;
            } else {
                out.push_str("<pre class=\"md-code\"><code>");
                in_code_block = true;
            }
            continue;
        }
        if in_code_block {
            push_escaped_html(&mut out, line);
            out.push('\n');
            continue;
        }
        if let Some(rest) = trimmed.strip_prefix("- ") {
            if !in_list {
                out.push_str("<ul class=\"md-list\">");
                in_list = true;
            }
            out.push_str("<li>");
            push_inline_markdown(&mut out, rest);
            out.push_str("</li>");
            continue;
        }
        if in_list {
            out.push_str("</ul>");
            in_list = false;
        }
        if let Some(rest) = trimmed.strip_prefix("# ") {
            out.push_str("<h4 class=\"md-h\">");
            push_inline_markdown(&mut out, rest);
            out.push_str("</h4>");
        } else if !trimmed.is_empty() {
            out.push_str("<p>");
            push_inline_markdown(&mut out, line);
            out.push_str("</p>");
        }
    }
    if in_list {
        out.push_str("</ul>");
    }
    if in_code_block {
        out.push_str("</code></pre>");
    }
    out
}

fn push_escaped_html(out: &mut String, s: &str) {
    for ch in s.chars() {
        match ch {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\'' => out.push_str("&#39;"),
            _ => out.push(ch),
        }
    }
}

fn push_inline_markdown(out: &mut String, line: &str) {
    let bytes = line.as_bytes();
    let mut i = 0;
    let mut bold_open = false;
    let mut code_open = false;
    while i < bytes.len() {
        if !code_open && bytes[i..].starts_with(b"**") {
            out.push_str(if bold_open { "</strong>" } else { "<strong>" });
            bold_open = !bold_open;
            i += 2;
            continue;
        }
        if bytes[i] == b'`' {
            out.push_str(if code_open { "</code>" } else { "<code>" });
            code_open = !code_open;
            i += 1;
            continue;
        }
        let ch = line[i..].chars().next().unwrap();
        match ch {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\'' => out.push_str("&#39;"),
            _ => out.push(ch),
        }
        i += ch.len_utf8();
    }
    if code_open {
        out.push_str("</code>");
    }
    if bold_open {
        out.push_str("</strong>");
    }
}

/// Main shared V8 vertical slice state machine.
pub struct V8AppState {
    pub theme_id: String,
    pub theme: ThemeSnapshot,
    pub mode: SpaceMode,
    pub active_channel_id: String,
    pub new_chat: bool,
    pub home_flyout_open: bool,
    pub flyout_query: String,
    pub nav_drawer_open: bool,
    pub right_panel_open: bool,
    pub right_panel_tab: RightPanelTab,
    pub home_chats: Vec<String>,
    pub spaces: Vec<SpaceInfo>,
    pub composer: ImeComposerState,
    pub feed: VariableHeightVirtualList,
    pub surface_queue: SurfaceUpdateQueue,
    pub applied_surface_updates: usize,
}

impl Default for V8AppState {
    fn default() -> Self {
        Self::new()
    }
}

impl V8AppState {
    pub fn new() -> Self {
        let theme = builtin_dark();
        let spaces = vec![SpaceInfo {
            id: "dev".to_string(),
            name: "開発スペース".to_string(),
            channels: vec![
                ChannelInfo {
                    id: "main".to_string(),
                    name: "メインチャット".to_string(),
                },
                ChannelInfo {
                    id: "ui-design".to_string(),
                    name: "UI・デザイン".to_string(),
                },
                ChannelInfo {
                    id: "declarative-ui".to_string(),
                    name: "宣言型UI・拡張".to_string(),
                },
                ChannelInfo {
                    id: "perf".to_string(),
                    name: "性能・ベンチマーク".to_string(),
                },
            ],
        }];

        Self {
            theme_id: theme.id.clone(),
            theme,
            mode: SpaceMode::Home,
            active_channel_id: "home-new".to_string(),
            new_chat: true,
            home_flyout_open: false,
            flyout_query: String::new(),
            nav_drawer_open: false,
            right_panel_open: false,
            right_panel_tab: RightPanelTab::Threads,
            home_chats: vec![
                "プリウスの燃費比較".to_string(),
                "Rust Mobile レンダラ検証".to_string(),
                "週次タスク整理".to_string(),
            ],
            spaces,
            composer: ImeComposerState::default(),
            feed: VariableHeightVirtualList::new(),
            surface_queue: SurfaceUpdateQueue::default(),
            applied_surface_updates: 0,
        }
    }

    pub fn toggle_theme(&mut self) {
        if self.theme_id.contains("dark") {
            self.theme = builtin_light();
        } else {
            self.theme = builtin_dark();
        }
        self.theme_id = self.theme.id.clone();
    }

    pub fn theme_css_vars(&self) -> String {
        let p = &self.theme.palette;
        format!(
            "--bg:{};--surface:{};--elevated:{};--rail:{};--border:{};--text:{};--muted:{};--accent:{};--on-accent:{};",
            p.background.to_opaque_hex(),
            p.surface.to_opaque_hex(),
            p.elevated.to_opaque_hex(),
            p.rail.to_opaque_hex(),
            p.border.to_opaque_hex(),
            p.text.to_opaque_hex(),
            p.muted.to_opaque_hex(),
            p.accent_solid.to_opaque_hex(),
            p.on_accent.to_opaque_hex(),
        )
    }

    pub fn on_home_hover(&mut self, hovered_ms: u64) {
        if hovered_ms >= HOME_FLYOUT_HOVER_MS {
            self.home_flyout_open = true;
        }
    }

    pub fn toggle_home_flyout_tap(&mut self) {
        self.home_flyout_open = !self.home_flyout_open;
    }

    pub fn filtered_home_chats(&self) -> Vec<&str> {
        let q = self.flyout_query.trim().to_lowercase();
        self.home_chats
            .iter()
            .filter(|title| q.is_empty() || title.to_lowercase().contains(&q))
            .map(String::as_str)
            .collect()
    }

    pub fn select_home_new_chat(&mut self) {
        self.mode = SpaceMode::Home;
        self.active_channel_id = "home-new".to_string();
        self.new_chat = true;
        self.home_flyout_open = false;
        self.nav_drawer_open = false;
        self.feed = VariableHeightVirtualList::new();
    }

    pub fn select_space(&mut self, space_id: &str) {
        if let Some(space) = self.spaces.iter().find(|s| s.id == space_id) {
            self.mode = SpaceMode::Space(space.id.clone());
            self.new_chat = false;
            self.home_flyout_open = false;
            if let Some(first_ch) = space.channels.first() {
                self.active_channel_id = first_ch.id.clone();
            }
        }
    }

    pub fn select_channel(&mut self, channel_id: &str) {
        self.active_channel_id = channel_id.to_string();
        self.new_chat = false;
        self.nav_drawer_open = false;
    }

    pub fn toggle_right_panel(&mut self) {
        self.right_panel_open = !self.right_panel_open;
    }

    pub fn select_right_panel_tab(&mut self, tab: RightPanelTab) {
        self.right_panel_tab = tab;
        self.right_panel_open = true;
    }

    pub fn on_escape(&mut self) {
        if self.home_flyout_open {
            self.home_flyout_open = false;
        } else if self.nav_drawer_open {
            self.nav_drawer_open = false;
        } else if self.right_panel_open {
            self.right_panel_open = false;
        }
    }

    /// Submits the current composer text; if in Home empty state, spawns an independent chat.
    pub fn submit_composer(&mut self) -> Option<ChatMessage> {
        let text = self.composer.take_submitted()?;
        if self.mode == SpaceMode::Home && self.new_chat {
            self.new_chat = false;
            let title: String = text.chars().take(32).collect();
            self.home_chats.insert(0, title);
            self.active_channel_id = format!("home-chat-{}", self.home_chats.len());
        }
        let next_idx = self.feed.len() + 1;
        let line_count = text.lines().count().max(1) as u32;
        let msg = ChatMessage {
            id: format!("user-{next_idx}"),
            author: "User".to_string(),
            markdown: text,
            estimated_height_px: 44 + line_count * 22,
        };
        self.feed.push(msg.clone());
        Some(msg)
    }

    /// Enqueues a declarative UI surface update frame into the shared 50 updates/s bounded queue.
    pub fn enqueue_surface_frame(&mut self, frame: &Value) -> Result<(), RejectCode> {
        self.surface_queue.enqueue(frame)
    }

    /// Drains ready surface updates respecting `MAX_AGGREGATE_UPDATES_PER_SEC` (50/s).
    pub fn drain_surface_queue(&mut self, now_ms: u64) -> Vec<StreamApplyResult> {
        let results = self.surface_queue.drain(now_ms);
        self.applied_surface_updates += results.iter().filter(|r| r.accepted).count();
        results
    }

    pub fn status_json(&self) -> String {
        let summary = serde_json::json!({
            "theme_id": self.theme_id,
            "mode": self.mode,
            "active_channel_id": self.active_channel_id,
            "new_chat": self.new_chat,
            "home_flyout_open": self.home_flyout_open,
            "right_panel_open": self.right_panel_open,
            "right_panel_tab": self.right_panel_tab,
            "home_chats_count": self.home_chats.len(),
            "feed_count": self.feed.len(),
            "feed_total_height_px": self.feed.total_height_px(),
            "queue_max_per_sec": MAX_AGGREGATE_UPDATES_PER_SEC,
            "queue_pending": self.surface_queue.queued_count(),
            "queue_coalesced": self.surface_queue.coalesced_count,
            "queue_applied": self.applied_surface_updates,
        });
        summary.to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn v8_independent_chat_and_home_flyout() {
        let mut app = V8AppState::new();
        assert!(app.new_chat);
        assert_eq!(app.home_chats.len(), 3);

        // Hover < 200ms should not open flyout; >= 200ms opens it.
        app.on_home_hover(150);
        assert!(!app.home_flyout_open);
        app.on_home_hover(200);
        assert!(app.home_flyout_open);
        app.flyout_query = "プリウス".to_string();
        assert_eq!(app.filtered_home_chats(), vec!["プリウスの燃費比較"]);
        app.on_escape();
        assert!(!app.home_flyout_open);

        // First submit transitions Home empty state into an independent chat.
        app.composer.set_draft("R0-B 設計確認");
        let sent = app.submit_composer().expect("submitted");
        assert!(!app.new_chat);
        assert_eq!(app.home_chats.len(), 4);
        assert_eq!(app.home_chats[0], "R0-B 設計確認");
        assert_eq!(sent.author, "User");
    }

    #[test]
    fn v8_japanese_ime_preedit_commit_and_multiline_guard() {
        let mut ime = ImeComposerState::default();
        ime.on_composition_start();
        ime.on_composition_update("にほんご");
        // Enter during composition MUST NOT submit.
        assert!(!ime.should_submit_on_enter(true, 13, false, 1_000));
        // Android Gboard keyCode 229 MUST NOT submit.
        assert!(!ime.should_submit_on_enter(false, 229, false, 1_000));

        // Commit Japanese text.
        ime.on_composition_end("日本語", 1_050);
        assert_eq!(ime.draft, "日本語");
        // Safari post-compositionend immediate Enter (within 50ms) MUST NOT submit.
        assert!(!ime.should_submit_on_enter(false, 13, false, 1_070));
        // Shift+Enter MUST NOT submit (multiline).
        assert!(!ime.should_submit_on_enter(false, 13, true, 1_200));
        ime.insert_newline();
        ime.draft.push_str("2行目");
        // Regular Enter after guard window submits.
        assert!(ime.should_submit_on_enter(false, 13, false, 1_200));
        assert_eq!(ime.take_submitted().as_deref(), Some("日本語\n2行目"));
    }

    #[test]
    fn v8_safe_markdown_escapes_xss_and_formats_subset() {
        let html = render_safe_markdown_html(
            "# 見出し\n**太字** と `code` <script>alert(1)</script>\n- 項目1",
        );
        assert!(!html.contains("<script>"));
        assert!(html.contains("&lt;script&gt;alert(1)&lt;/script&gt;"));
        assert!(html.contains("<strong>太字</strong>"));
        assert!(html.contains("<code>code</code>"));
        assert!(html.contains("<ul class=\"md-list\"><li>項目1</li></ul>"));
    }

    #[test]
    fn v8_space_channel_and_right_panel() {
        let mut app = V8AppState::new();
        app.select_space("dev");
        assert_eq!(app.mode, SpaceMode::Space("dev".to_string()));
        assert_eq!(app.active_channel_id, "main");
        app.select_channel("ui-design");
        assert_eq!(app.active_channel_id, "ui-design");

        assert!(!app.right_panel_open);
        app.select_right_panel_tab(RightPanelTab::Artifacts);
        assert!(app.right_panel_open);
        assert_eq!(app.right_panel_tab, RightPanelTab::Artifacts);
        app.on_escape();
        assert!(!app.right_panel_open);
    }

    #[test]
    fn v8_virtual_scroll_10k_and_zero_prepend_drift() {
        let mut list = VariableHeightVirtualList::new();
        list.seed_synthetic_10k();
        assert_eq!(list.len(), 10_000);

        let w = list.visible_range(250_000, 800, 3);
        let rendered = w.end_index - w.start_index;
        assert!(rendered > 0 && rendered <= 25, "rendered={rendered}");
        assert_eq!(
            w.top_spacer_px
                + (w.start_index..w.end_index)
                    .map(|i| u64::from(list.messages()[i].estimated_height_px))
                    .sum::<u64>()
                + w.bottom_spacer_px,
            w.total_height_px
        );

        // Prepend 25 older messages and verify exact scrollTop compensation.
        let older: Vec<ChatMessage> = (0..25)
            .map(|i| ChatMessage {
                id: format!("old-{i}"),
                author: "User".to_string(),
                markdown: format!("older {i}"),
                estimated_height_px: 60 + (i % 3) * 15,
            })
            .collect();
        let anchor_id = list.messages()[w.start_index].id.clone();
        let anchor_offset_before = w.top_spacer_px;
        let delta = list.prepend(older);
        let new_w = list.visible_range(anchor_offset_before + delta, 800, 0);
        assert_eq!(list.messages()[new_w.start_index].id, anchor_id);
        assert_eq!(new_w.top_spacer_px, anchor_offset_before + delta);
    }

    #[test]
    fn v8_surface_queue_50_updates_per_sec_coalescing() {
        let mut app = V8AppState::new();
        // Enqueue 60 updates within 1 second across 2 surfaces to verify bounded coalescing.
        for seq in 1..=60u64 {
            let sid = if seq % 2 == 0 { "surf-a" } else { "surf-b" };
            let frame = json!({
                "kind": "snapshot",
                "surfaceId": sid,
                "seq": seq,
                "revision": seq,
                "surface": {
                    "schemaVersion": 1,
                    "catalog": "aiagent.basic.v1",
                    "surfaceId": sid,
                    "revision": seq,
                    "root": "r",
                    "fallbackText": format!("rev {seq}"),
                    "actions": [],
                    "nodes": [{
                        "id": "r",
                        "kind": "Text",
                        "props": { "text": format!("Update #{seq}") }
                    }]
                }
            });
            app.enqueue_surface_frame(&frame).expect("enqueue ok");
        }
        // Coalesced per surfaceId so pending queue stays bounded (<= 2).
        assert!(app.surface_queue.queued_count() <= 2);
        assert!(app.surface_queue.coalesced_count >= 58);

        let applied = app.drain_surface_queue(1_000);
        assert!(!applied.is_empty());
        assert!(applied.iter().all(|r| r.accepted));
        assert!(app.applied_surface_updates <= MAX_AGGREGATE_UPDATES_PER_SEC);
    }
}
