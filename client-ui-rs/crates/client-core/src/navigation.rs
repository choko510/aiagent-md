use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// Default hover delay (ms) before opening the chat history overlay.
pub const HISTORY_HOVER_DELAY_MS: u64 = 200;

/// Primary center view destination.
#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PrimarySection {
    /// New 1-topic-1-chat landing view with centered composer.
    #[default]
    Home,
    /// Existing 1-topic-1-chat personal conversation.
    PersonalChat {
        chat_id: String,
        channel_id: String,
    },
    /// Space view with Discord-style channel list; selecting a space immediately opens its main channel.
    Space {
        space_id: String,
        channel_id: Option<String>,
    },
    Activity,
    Studio,
    Console,
    Ntlint,
    Marketplace,
    Device,
}

/// Composer placement for 1-topic-1-chat transition (centered before first send -> bottom after send).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ComposerPlacement {
    #[default]
    Centered,
    Bottom,
}

/// Right-side contextual panel state.
#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RightPanel {
    #[default]
    Closed,
    Thread {
        thread_id: String,
    },
    Notes {
        scope_kind: String,
        scope_id: String,
    },
    Artifacts {
        scope_kind: String,
        scope_id: String,
    },
    RunsApprovals,
    BrowserObserve {
        session_id: String,
        task_id: String,
    },
}

/// 200ms hover / immediate tap history overlay state.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HistoryOverlayState {
    pub is_open: bool,
    pub hover_started_ms: Option<u64>,
    pub hover_delay_ms: u64,
    pub search_query: String,
}

impl Default for HistoryOverlayState {
    fn default() -> Self {
        Self {
            is_open: false,
            hover_started_ms: None,
            hover_delay_ms: HISTORY_HOVER_DELAY_MS,
            search_query: String::new(),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SpaceSummary {
    pub space_id: String,
    pub name: String,
    pub default_channel_id: Option<String>,
    pub pinned: bool,
    pub archived: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ChannelSummary {
    pub channel_id: String,
    pub space_id: String,
    pub name: String,
    pub topic: Option<String>,
    pub unread_count: u32,
    pub pinned: bool,
    pub archived: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PersonalChatSummary {
    pub chat_id: String,
    pub channel_id: String,
    pub title: String,
    pub pinned: bool,
    pub archived: bool,
    pub updated_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ThreadSummary {
    pub thread_id: String,
    pub channel_id: String,
    pub title: String,
    pub reply_count: u32,
    pub archived: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NoteSummary {
    pub note_id: String,
    pub scope_kind: String,
    pub scope_id: String,
    pub title: String,
    pub content: String,
    pub updated_at: String,
}

/// Complete navigation tree & overlay state across Home, Spaces, Channels, Threads, Notes, and tools.
#[derive(Debug, Clone, Default)]
pub struct NavigationState {
    pub section: PrimarySection,
    pub composer_placement: ComposerPlacement,
    pub right_panel: RightPanel,
    pub history_overlay: HistoryOverlayState,
    pub spaces: Vec<SpaceSummary>,
    pub channels_by_space: BTreeMap<String, Vec<ChannelSummary>>,
    pub personal_chats: Vec<PersonalChatSummary>,
    pub threads_by_channel: BTreeMap<String, Vec<ThreadSummary>>,
    pub notes: Vec<NoteSummary>,
}

impl NavigationState {
    pub fn open_home(&mut self) {
        self.section = PrimarySection::Home;
        self.composer_placement = ComposerPlacement::Centered;
        self.right_panel = RightPanel::Closed;
    }

    /// Transitions a new 1-topic-1-chat from the centered Home composer to a bottom-docked chat.
    pub fn transition_home_to_chat(&mut self, chat_id: String, channel_id: String) {
        self.section = PrimarySection::PersonalChat {
            chat_id,
            channel_id,
        };
        self.composer_placement = ComposerPlacement::Bottom;
    }

    /// Selects a Space and immediately activates its default (main) channel if present.
    pub fn select_space(&mut self, space_id: &str) -> Option<String> {
        let default_channel = self
            .spaces
            .iter()
            .find(|s| s.space_id == space_id)
            .and_then(|s| s.default_channel_id.clone())
            .or_else(|| {
                self.channels_by_space
                    .get(space_id)
                    .and_then(|channels| channels.first().map(|c| c.channel_id.clone()))
            });

        self.section = PrimarySection::Space {
            space_id: space_id.to_owned(),
            channel_id: default_channel.clone(),
        };
        self.composer_placement = ComposerPlacement::Bottom;
        self.history_overlay.is_open = false;
        self.history_overlay.hover_started_ms = None;
        default_channel
    }

    pub fn select_channel(&mut self, space_id: String, channel_id: String) {
        self.section = PrimarySection::Space {
            space_id,
            channel_id: Some(channel_id),
        };
        self.composer_placement = ComposerPlacement::Bottom;
        self.history_overlay.is_open = false;
        self.history_overlay.hover_started_ms = None;
    }

    pub fn select_personal_chat(&mut self, chat_id: String, channel_id: String) {
        self.section = PrimarySection::PersonalChat {
            chat_id,
            channel_id,
        };
        self.composer_placement = ComposerPlacement::Bottom;
        self.history_overlay.is_open = false;
        self.history_overlay.hover_started_ms = None;
    }

    pub fn open_section(&mut self, section: PrimarySection) {
        self.composer_placement = match section {
            PrimarySection::Home => ComposerPlacement::Centered,
            _ => ComposerPlacement::Bottom,
        };
        self.section = section;
    }

    pub fn open_right_panel(&mut self, panel: RightPanel) {
        self.right_panel = panel;
    }

    pub fn close_right_panel(&mut self) {
        self.right_panel = RightPanel::Closed;
    }

    pub fn start_history_hover(&mut self, now_ms: u64) {
        if !self.history_overlay.is_open {
            self.history_overlay.hover_started_ms = Some(now_ms);
        }
    }

    /// Evaluates whether the 200ms hover threshold has elapsed and opens the history overlay.
    pub fn tick_history_hover(&mut self, now_ms: u64) -> bool {
        if let Some(started) = self.history_overlay.hover_started_ms
            && now_ms.saturating_sub(started) >= self.history_overlay.hover_delay_ms
        {
            self.history_overlay.is_open = true;
            self.history_overlay.hover_started_ms = None;
            return true;
        }
        false
    }

    pub fn cancel_history_hover(&mut self) {
        self.history_overlay.hover_started_ms = None;
    }

    pub fn toggle_history_tap(&mut self) {
        self.history_overlay.is_open = !self.history_overlay.is_open;
        self.history_overlay.hover_started_ms = None;
    }

    pub fn close_history_overlay(&mut self) {
        self.history_overlay.is_open = false;
        self.history_overlay.hover_started_ms = None;
    }

    #[must_use]
    pub fn active_channel_id(&self) -> Option<&str> {
        match &self.section {
            PrimarySection::PersonalChat { channel_id, .. } => Some(channel_id.as_str()),
            PrimarySection::Space { channel_id, .. } => channel_id.as_deref(),
            _ => None,
        }
    }

    pub fn purge(&mut self) {
        self.section = PrimarySection::Home;
        self.composer_placement = ComposerPlacement::Centered;
        self.right_panel = RightPanel::Closed;
        self.history_overlay = HistoryOverlayState::default();
        self.spaces.clear();
        self.channels_by_space.clear();
        self.personal_chats.clear();
        self.threads_by_channel.clear();
        self.notes.clear();
    }
}
