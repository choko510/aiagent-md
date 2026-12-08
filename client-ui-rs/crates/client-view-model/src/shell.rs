use crate::markdown::MarkdownBlock;
use crate::surface::ProjectedSurface;
use crate::tokens::DesignTokensProjection;
use crate::trusted_shell::TrustedShellViewModel;
use serde::{Deserialize, Serialize};

/// Desktop hover delay in milliseconds before opening the Home history overlay.
pub const HISTORY_HOVER_DELAY_MS: u64 = 200;

/// Default Safari `compositionend` post-commit Enter guard window in milliseconds.
pub const DEFAULT_SAFARI_IME_GUARD_MS: u64 = 50;

/// Android/Web IME composition virtual key code (`VK_PROCESSKEY`).
pub const IME_PROCESS_KEY_CODE: u32 = 229;

/// Layout form factor shared across Desktop, Tablet, and Mobile targets.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum LayoutFormFactor {
    Desktop,
    Tablet,
    Mobile,
}

/// Orientation of the Space rail.
///
/// Top-horizontal server rails are intentionally unrepresentable at the type level:
/// all form factors (including Mobile) use the Discord-style left vertical Space rail.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SpaceRailOrientation {
    #[default]
    LeftVertical,
}

/// Edge from which the mobile channel drawer slides in (adjacent to the left vertical Space rail).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ChannelDrawerEdge {
    #[default]
    Left,
}

/// Mobile Discord-style navigation projection: left vertical Space rail + slide-over channel drawer.
#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct MobileNavigationLayout {
    pub space_rail_orientation: SpaceRailOrientation,
    pub space_rail_visible: bool,
    pub channel_drawer_open: bool,
    pub channel_drawer_edge: ChannelDrawerEdge,
    pub right_panel_sheet_open: bool,
}

/// Primary & utility destinations in the V8 left navigation rail.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum NavDestination {
    Home,
    Spaces,
    Activity,
    Studio,
    Console,
    Ntlint,
    Marketplace,
    Device,
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct ActivityBadgeCounts {
    pub pending_approvals: usize,
    pub running_runs: usize,
    pub active_watches: usize,
}

impl ActivityBadgeCounts {
    pub fn total_attention(&self) -> usize {
        self.pending_approvals + self.running_runs + self.active_watches
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SpaceRailItemViewModel {
    pub space_id: String,
    pub name: String,
    pub monogram: String,
    pub selected: bool,
    pub unread_count: usize,
    pub archived: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ChannelItemViewModel {
    pub channel_id: String,
    pub space_id: String,
    pub name: String,
    pub selected: bool,
    pub unread_count: usize,
    pub archived: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct NavRailViewModel {
    pub orientation: SpaceRailOrientation,
    pub active_destination: NavDestination,
    pub spaces: Vec<SpaceRailItemViewModel>,
    pub channels: Vec<ChannelItemViewModel>,
    pub activity_badges: ActivityBadgeCounts,
    pub console_entry_enabled: bool,
    pub ntlint_entry_enabled: bool,
    pub marketplace_entry_enabled: bool,
    pub device_entry_enabled: bool,
}

impl Default for NavRailViewModel {
    fn default() -> Self {
        Self {
            orientation: SpaceRailOrientation::LeftVertical,
            active_destination: NavDestination::Home,
            spaces: Vec::new(),
            channels: Vec::new(),
            activity_badges: ActivityBadgeCounts::default(),
            console_entry_enabled: true,
            ntlint_entry_enabled: true,
            marketplace_entry_enabled: true,
            device_entry_enabled: true,
        }
    }
}

/// How the Home personal-chat history overlay was opened.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OverlayTriggerMode {
    Hover200ms,
    Tap,
    Keyboard,
}

/// Action intents emitted from the Home history overlay.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case")]
pub enum HistoryActionIntent {
    SelectChat { chat_id: String },
    UpdateSearch { query: String },
    TogglePin { chat_id: String, pinned: bool },
    Rename { chat_id: String, new_title: String },
    Archive { chat_id: String },
    Unarchive { chat_id: String },
    Delete { chat_id: String },
    Close,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct HistoryChatItemViewModel {
    pub chat_id: String,
    pub title: String,
    pub pinned: bool,
    pub archived: bool,
    pub updated_at: String,
    pub selected: bool,
    pub preview_snippet: Option<String>,
}

/// 200ms hover (desktop) / tap (mobile) personal-chat history overlay projection.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct HistoryOverlayViewModel {
    pub open: bool,
    pub hover_delay_ms: u64,
    pub trigger_mode: Option<OverlayTriggerMode>,
    pub search_query: String,
    pub include_archived: bool,
    pub items: Vec<HistoryChatItemViewModel>,
}

impl Default for HistoryOverlayViewModel {
    fn default() -> Self {
        Self {
            open: false,
            hover_delay_ms: HISTORY_HOVER_DELAY_MS,
            trigger_mode: None,
            search_query: String::new(),
            include_archived: false,
            items: Vec::new(),
        }
    }
}

impl HistoryOverlayViewModel {
    /// Returns filtered & pinned-first items matching `search_query` and `include_archived`.
    pub fn visible_items(&self) -> Vec<&HistoryChatItemViewModel> {
        let q = self.search_query.trim().to_ascii_lowercase();
        let mut list: Vec<&HistoryChatItemViewModel> = self
            .items
            .iter()
            .filter(|item| self.include_archived || !item.archived)
            .filter(|item| {
                q.is_empty()
                    || item.title.to_ascii_lowercase().contains(&q)
                    || item
                        .preview_snippet
                        .as_deref()
                        .is_some_and(|s| s.to_ascii_lowercase().contains(&q))
            })
            .collect();
        list.sort_by_key(|item| !item.pinned);
        list
    }
}

/// Lifecycle state of the chat timeline or any async panel.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "state", rename_all = "snake_case")]
pub enum TimelineLoadState {
    Empty,
    Loading,
    Ready,
    Offline {
        cached_count: usize,
    },
    Stale {
        reason: String,
    },
    Error {
        code: String,
        message: String,
        recoverable: bool,
    },
}

/// Keyset cursor pagination projection (`before`/`after` cursors with `preserveOlder`).
#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct KeysetPaginationViewModel {
    pub has_more_older: bool,
    pub has_more_newer: bool,
    pub loading_older: bool,
    pub loading_newer: bool,
    pub next_before_cursor: Option<String>,
    pub next_after_cursor: Option<String>,
    pub preserve_older: bool,
}

/// Computed 10k-scale variable-height virtual scroll window.
#[derive(Debug, Clone, PartialEq, Default, Serialize, Deserialize)]
pub struct VirtualScrollWindow {
    pub total_items: usize,
    pub visible_start: usize,
    pub visible_end: usize,
    pub overscan: usize,
    pub top_spacer_px: f32,
    pub bottom_spacer_px: f32,
    pub total_height_px: f32,
    pub anchor_message_id: Option<String>,
    pub anchor_offset_px: f32,
}

/// Computes an $O(\log N)$ visible range over variable-height timeline items using prefix sums.
pub fn compute_virtual_window(
    item_heights: &[f32],
    scroll_top_px: f32,
    viewport_height_px: f32,
    overscan: usize,
) -> VirtualScrollWindow {
    let total_items = item_heights.len();
    if total_items == 0 {
        return VirtualScrollWindow {
            overscan,
            ..Default::default()
        };
    }

    let mut offsets = Vec::with_capacity(total_items + 1);
    offsets.push(0.0_f32);
    for &h in item_heights {
        let clamped_h = if h.is_finite() && h > 0.0 { h } else { 1.0 };
        let prev = *offsets.last().unwrap_or(&0.0);
        offsets.push(prev + clamped_h);
    }
    let total_height_px = *offsets.last().unwrap_or(&0.0);

    let clamped_scroll = scroll_top_px.clamp(0.0, total_height_px);
    let view_bottom = (clamped_scroll + viewport_height_px.max(1.0)).min(total_height_px);

    // First item whose bottom offset exceeds scroll_top
    let first_visible = offsets[1..].partition_point(|&bottom| bottom <= clamped_scroll);
    // First item whose top offset is >= view_bottom
    let last_visible_excl = offsets[..total_items]
        .partition_point(|&top| top < view_bottom)
        .max(first_visible.min(total_items));

    let visible_start = first_visible.saturating_sub(overscan).min(total_items);
    let visible_end = (last_visible_excl + overscan).min(total_items);

    let top_spacer_px = offsets[visible_start];
    let bottom_spacer_px = (total_height_px - offsets[visible_end]).max(0.0);

    VirtualScrollWindow {
        total_items,
        visible_start,
        visible_end,
        overscan,
        top_spacer_px,
        bottom_spacer_px,
        total_height_px,
        anchor_message_id: None,
        anchor_offset_px: 0.0,
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ActiveRunIndicator {
    pub run_id: String,
    pub task_id: String,
    pub state: String,
    pub reply_to_message_id: Option<String>,
    pub streamed_chars: usize,
    pub can_stop: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct StreamingIndicatorViewModel {
    pub active_runs: Vec<ActiveRunIndicator>,
}

impl StreamingIndicatorViewModel {
    pub fn is_streaming(&self) -> bool {
        !self.active_runs.is_empty()
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MessageRole {
    User,
    Assistant,
    System,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DeliveryStatus {
    Pending,
    Streaming,
    Delivered,
    Failed,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TimelineMessageViewModel {
    pub message_id: String,
    pub role: MessageRole,
    pub author_label: String,
    pub created_at: String,
    pub delivery_status: DeliveryStatus,
    pub markdown_blocks: Vec<MarkdownBlock>,
    pub projected_surface: Option<ProjectedSurface>,
    pub attachments: Vec<AttachmentChipViewModel>,
    pub reply_to_message_id: Option<String>,
    pub thread_reply_count: usize,
    pub is_streaming: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TimelineViewModel {
    pub channel_id: Option<String>,
    pub channel_title: String,
    pub load_state: TimelineLoadState,
    pub messages: Vec<TimelineMessageViewModel>,
    pub virtual_window: VirtualScrollWindow,
    pub pagination: KeysetPaginationViewModel,
    pub streaming: StreamingIndicatorViewModel,
}

impl Default for TimelineViewModel {
    fn default() -> Self {
        Self {
            channel_id: None,
            channel_title: "Home".to_string(),
            load_state: TimelineLoadState::Empty,
            messages: Vec::new(),
            virtual_window: VirtualScrollWindow::default(),
            pagination: KeysetPaginationViewModel {
                preserve_older: true,
                ..Default::default()
            },
            streaming: StreamingIndicatorViewModel::default(),
        }
    }
}

/// Composer placement: centered for an empty/new chat, pinned to bottom once messages exist.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ComposerPlacement {
    CenteredEmptyChat,
    PinnedBottom,
}

/// Cross-platform Japanese/CJK IME composition guard.
///
/// Prevents premature Enter submission during preedit, Android `keyCode=229`,
/// `Shift+Enter` newline insertion, and Safari's post-`compositionend` Enter race.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ImeCompositionGuard {
    pub composing: bool,
    pub preedit_text: String,
    pub last_composition_end_ms: Option<u64>,
    pub safari_guard_window_ms: u64,
}

impl Default for ImeCompositionGuard {
    fn default() -> Self {
        Self {
            composing: false,
            preedit_text: String::new(),
            last_composition_end_ms: None,
            safari_guard_window_ms: DEFAULT_SAFARI_IME_GUARD_MS,
        }
    }
}

impl ImeCompositionGuard {
    pub fn on_composition_start(&mut self) {
        self.composing = true;
    }

    pub fn on_composition_update(&mut self, preedit: impl Into<String>) {
        self.composing = true;
        self.preedit_text = preedit.into();
    }

    pub fn on_composition_end(&mut self, now_ms: u64) {
        self.composing = false;
        self.preedit_text.clear();
        self.last_composition_end_ms = Some(now_ms);
    }

    /// Returns `true` ONLY when pressing Enter should submit the composer message.
    pub fn should_submit_on_enter(
        &self,
        shift_held: bool,
        key_code: Option<u32>,
        now_ms: u64,
    ) -> bool {
        if shift_held || self.composing || !self.preedit_text.is_empty() {
            return false;
        }
        if key_code == Some(IME_PROCESS_KEY_CODE) {
            return false;
        }
        if let Some(ended_ms) = self.last_composition_end_ms
            && now_ms.saturating_sub(ended_ms) <= self.safari_guard_window_ms
        {
            return false;
        }
        true
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ModelOptionViewModel {
    pub model_id: String,
    pub display_name: String,
    pub provider: String,
    pub available: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct ModelSelectorViewModel {
    pub selected_model_id: Option<String>,
    pub available_models: Vec<ModelOptionViewModel>,
    pub locked_by_policy: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "state", rename_all = "snake_case")]
pub enum AttachmentUploadState {
    Pending,
    Uploading { progress_pct: u8 },
    Ready,
    Failed { reason: String },
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AttachmentChipViewModel {
    pub attachment_id: String,
    pub file_name: String,
    pub media_type: String,
    pub byte_length: u64,
    pub upload_state: AttachmentUploadState,
    pub removable: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ComposerViewModel {
    pub placement: ComposerPlacement,
    pub draft_text: String,
    pub placeholder: String,
    pub can_send: bool,
    pub is_submitting: bool,
    pub ime_guard: ImeCompositionGuard,
    pub model_selector: ModelSelectorViewModel,
    pub attachments: Vec<AttachmentChipViewModel>,
}

impl Default for ComposerViewModel {
    fn default() -> Self {
        Self {
            placement: ComposerPlacement::CenteredEmptyChat,
            draft_text: String::new(),
            placeholder: "Ask anything or start a new chat...".to_string(),
            can_send: false,
            is_submitting: false,
            ime_guard: ImeCompositionGuard::default(),
            model_selector: ModelSelectorViewModel::default(),
            attachments: Vec::new(),
        }
    }
}

impl ComposerViewModel {
    /// Updates placement according to whether the active timeline already has messages.
    pub fn sync_placement(&mut self, has_messages: bool) {
        self.placement = if has_messages {
            ComposerPlacement::PinnedBottom
        } else {
            ComposerPlacement::CenteredEmptyChat
        };
    }
}

/// Active tab of the V8 right workspace panel.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RightPanelTab {
    Thread,
    Notes,
    Artifacts,
    RunsAndApprovals,
    BrowserObservation,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
pub struct ThreadPanelViewModel {
    pub root_message_id: Option<String>,
    pub messages: Vec<TimelineMessageViewModel>,
    pub pagination: KeysetPaginationViewModel,
    pub draft_text: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct NoteItemViewModel {
    pub note_id: String,
    pub title: String,
    pub body_preview: String,
    pub updated_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct NotesPanelViewModel {
    pub scope_kind: String,
    pub scope_id: Option<String>,
    pub items: Vec<NoteItemViewModel>,
    pub load_state: TimelineLoadState,
}

impl Default for NotesPanelViewModel {
    fn default() -> Self {
        Self {
            scope_kind: "channel".to_string(),
            scope_id: None,
            items: Vec::new(),
            load_state: TimelineLoadState::Empty,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ArtifactItemViewModel {
    pub artifact_id: String,
    pub title: String,
    pub media_type: String,
    pub byte_length: u64,
    pub created_at: String,
    pub downloadable: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ArtifactsPanelViewModel {
    pub items: Vec<ArtifactItemViewModel>,
    pub selected_artifact_id: Option<String>,
    pub load_state: TimelineLoadState,
}

impl Default for ArtifactsPanelViewModel {
    fn default() -> Self {
        Self {
            items: Vec::new(),
            selected_artifact_id: None,
            load_state: TimelineLoadState::Empty,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RunSummaryViewModel {
    pub run_id: String,
    pub task_id: String,
    pub status: String,
    pub summary: String,
    pub updated_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct WatchSummaryViewModel {
    pub watch_id: String,
    pub label: String,
    pub status: String,
    pub can_trigger: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RunsAndApprovalsPanelViewModel {
    pub runs: Vec<RunSummaryViewModel>,
    pub pending_approval_ids: Vec<String>,
    pub watches: Vec<WatchSummaryViewModel>,
    pub load_state: TimelineLoadState,
}

impl Default for RunsAndApprovalsPanelViewModel {
    fn default() -> Self {
        Self {
            runs: Vec::new(),
            pending_approval_ids: Vec::new(),
            watches: Vec::new(),
            load_state: TimelineLoadState::Empty,
        }
    }
}

/// Fail-closed Browser Live Observation state.
///
/// `Stale`, `PrivacyBlocked`, `Revoked`, `TakeoverActive`, and `Idle` variants
/// structurally omit image byte buffers so stale or sensitive frames can never linger.
#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(tag = "status", rename_all = "SCREAMING_SNAKE_CASE")]
pub enum BrowserObservationState {
    #[default]
    Idle,
    Live {
        session_id: String,
        subscription_id: String,
        tab_id: String,
        safe_origin: String,
        frame_seq: u64,
        captured_at: String,
        width: u32,
        height: u32,
        mime_type: String,
        frame_bytes: Option<Vec<u8>>,
        paused: bool,
    },
    Stale {
        session_id: String,
        reason: String,
    },
    PrivacyBlocked {
        session_id: String,
        reason: String,
    },
    Revoked {
        session_id: String,
        reason: String,
    },
    TakeoverActive {
        session_id: String,
    },
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct BrowserObservationViewModel {
    pub state: BrowserObservationState,
}

impl BrowserObservationViewModel {
    /// Returns `true` only when `Live` holds non-empty frame image bytes.
    pub fn has_image_data(&self) -> bool {
        matches!(
            &self.state,
            BrowserObservationState::Live {
                frame_bytes: Some(bytes),
                ..
            } if !bytes.is_empty()
        )
    }

    /// Returns a clear fail-closed notice message whenever observation is wiped/blocked.
    pub fn fail_closed_notice(&self) -> Option<String> {
        match &self.state {
            BrowserObservationState::Stale { reason, .. } => {
                Some(format!("Observation wiped (STALE): {reason}"))
            }
            BrowserObservationState::PrivacyBlocked { reason, .. } => {
                Some(format!("Observation wiped (PRIVACY_BLOCKED): {reason}"))
            }
            BrowserObservationState::Revoked { reason, .. } => {
                Some(format!("Observation wiped (REVOKED): {reason}"))
            }
            BrowserObservationState::TakeoverActive { .. } => {
                Some("Observation wiped (HUMAN_TAKEOVER_ACTIVE): Live frames suspended".to_string())
            }
            BrowserObservationState::Idle | BrowserObservationState::Live { .. } => None,
        }
    }

    /// Transitions to a fail-closed wiped state, guaranteeing all prior frame bytes are dropped.
    pub fn wipe_stale(&mut self, session_id: impl Into<String>, reason: impl Into<String>) {
        self.state = BrowserObservationState::Stale {
            session_id: session_id.into(),
            reason: reason.into(),
        };
    }

    pub fn wipe_privacy_blocked(
        &mut self,
        session_id: impl Into<String>,
        reason: impl Into<String>,
    ) {
        self.state = BrowserObservationState::PrivacyBlocked {
            session_id: session_id.into(),
            reason: reason.into(),
        };
    }

    pub fn wipe_revoked(&mut self, session_id: impl Into<String>, reason: impl Into<String>) {
        self.state = BrowserObservationState::Revoked {
            session_id: session_id.into(),
            reason: reason.into(),
        };
    }

    pub fn wipe_takeover_active(&mut self, session_id: impl Into<String>) {
        self.state = BrowserObservationState::TakeoverActive {
            session_id: session_id.into(),
        };
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RightPanelViewModel {
    pub open: bool,
    pub active_tab: RightPanelTab,
    pub thread: ThreadPanelViewModel,
    pub notes: NotesPanelViewModel,
    pub artifacts: ArtifactsPanelViewModel,
    pub runs_and_approvals: RunsAndApprovalsPanelViewModel,
    pub browser_observation: BrowserObservationViewModel,
}

impl Default for RightPanelViewModel {
    fn default() -> Self {
        Self {
            open: false,
            active_tab: RightPanelTab::Thread,
            thread: ThreadPanelViewModel::default(),
            notes: NotesPanelViewModel::default(),
            artifacts: ArtifactsPanelViewModel::default(),
            runs_and_approvals: RunsAndApprovalsPanelViewModel::default(),
            browser_observation: BrowserObservationViewModel::default(),
        }
    }
}

/// High-level V8 shell action intents shared across Desktop, Web, Android, and iOS renderers.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "intent", rename_all = "snake_case")]
pub enum ShellActionIntent {
    SendPrompt {
        channel_id: Option<String>,
        text: String,
        model_id: Option<String>,
        attachment_ids: Vec<String>,
    },
    OpenChannel {
        space_id: String,
        channel_id: String,
    },
    OpenArtifact {
        artifact_id: String,
    },
    ApproveRequest {
        approval_id: String,
        request_sha256: String,
        approved: bool,
    },
    TriggerWatch {
        watch_id: String,
    },
    NavigateDestination {
        destination: NavDestination,
    },
    HistoryAction(HistoryActionIntent),
    EmergencyStop,
}

/// Root shared V8 Shell projection consumed by all 4 targets
/// (Windows `egui`, Web Rust DOM, Android WebView+JNI, iOS WKWebView+FFI).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct V8ShellViewModel {
    pub form_factor: LayoutFormFactor,
    pub tokens: DesignTokensProjection,
    pub trusted_shell: TrustedShellViewModel,
    pub nav_rail: NavRailViewModel,
    pub mobile_layout: MobileNavigationLayout,
    pub history_overlay: HistoryOverlayViewModel,
    pub timeline: TimelineViewModel,
    pub composer: ComposerViewModel,
    pub right_panel: RightPanelViewModel,
}

impl V8ShellViewModel {
    pub fn new(
        form_factor: LayoutFormFactor,
        tokens: DesignTokensProjection,
        trusted_shell: TrustedShellViewModel,
    ) -> Self {
        let mobile_layout = MobileNavigationLayout {
            space_rail_orientation: SpaceRailOrientation::LeftVertical,
            space_rail_visible: true,
            channel_drawer_open: false,
            channel_drawer_edge: ChannelDrawerEdge::Left,
            right_panel_sheet_open: false,
        };
        Self {
            form_factor,
            tokens,
            trusted_shell,
            nav_rail: NavRailViewModel::default(),
            mobile_layout,
            history_overlay: HistoryOverlayViewModel::default(),
            timeline: TimelineViewModel::default(),
            composer: ComposerViewModel::default(),
            right_panel: RightPanelViewModel::default(),
        }
    }
}
