//! Zero-React Rust/WASM DOM Application for Spaces V8 (`client-app-web`).
//!
//! Directly shares `client-core`, `client-view-model`, `client-theme`, `client-ui-model`,
//! and `client-transport` across host tests and `wasm32-unknown-unknown` browser execution.

pub mod browser_adapter;
pub mod cui_t18_guard;

use crate::browser_adapter::{
    AttachmentPickPolicy, BrowserAdapterError, BrowserImeAdapter, BrowserObserveAdapter,
    BrowserSseAdapter, DeepLinkTarget, ObjectUrlRegistry, parse_deep_link,
};
use crate::cui_t18_guard::{CuiT18Policy, CuiT18Status};
use client_core::{
    Action, ActivityItem, ActivityItemKind, AppState, ApprovalStatus, ArtifactItem, AuthMode,
    AuthStatus, Capabilities, ChannelSummary, ChatMessage, ComposerPlacement, DeliveryStatus,
    Effect, MessageRole, ObserveFreshness, PersonalChatSummary, PrimarySection, RightPanel,
    SpaceSummary, StudioPackageKind, TakeoverTrustedState, VirtualWindow, reduce,
};
use client_theme::{ThemeSnapshot, builtin_dark, builtin_light, parse_and_validate_theme};
use client_view_model::{
    BrowserTakeoverBanner, BrowserTakeoverState, ChannelDrawerEdge, DesignTokensProjection,
    EmergencyStopControl, LayoutFormFactor, MarkdownBlock, MarkdownInline, MobileNavigationLayout,
    SpaceRailOrientation, TRUSTED_SHELL_MIN_HEIGHT_PX,
    TRUSTED_SHELL_Z_INDEX, TrustedApprovalBanner, TrustedAuthStatus, TrustedShellViewModel,
    escape_html, parse_markdown, sanitize_markdown_url,
};
use serde::{Deserialize, Serialize};

/// Validated Warm Light theme manifest (WCAG >= 4.5 contrast, protected shell invariants preserved).
pub const BUILTIN_WARM_LIGHT_JSON: &str = r##"{
  "schemaVersion": 1,
  "id": "builtin.warm-light",
  "name": "Warm Light (V8)",
  "base": "light",
  "colors": {
    "background": "#fbf8f3",
    "surface": "#f3eee6",
    "elevated": "#fffdf9",
    "rail": "#ece5da",
    "hover": "#2c27220a",
    "selected": "#e5dccf",
    "border": "#2c272214",
    "text": "#2c2722",
    "muted": "#6e655c",
    "accent": "#9a5b32",
    "accentSolid": "#8c4f27",
    "onAccent": "#ffffff",
    "success": "#2f7d5f",
    "warning": "#9c5c12",
    "danger": "#b33434",
    "info": "#2f5f94",
    "focus": "#9a5b32",
    "selection": "#9a5b3233"
  },
  "radii": {
    "none": 0,
    "badge": 3,
    "indicator": 4,
    "control": 6,
    "chip": 7,
    "card": 8,
    "composer": 9,
    "glyph": 10,
    "spaceActive": 12,
    "dialog": 13,
    "avatar": 13,
    "threadAvatar": 9,
    "composerWelcome": 16,
    "spaceIdle": 18
  },
  "spacing": {
    "xxs": 2,
    "xs": 4,
    "sm": 8,
    "md": 12,
    "lg": 16,
    "xl": 24,
    "xxl": 28
  },
  "typography": {
    "fontFamily": "system-ui, -apple-system, 'Segoe UI', sans-serif",
    "baseFontSizePx": 14,
    "baseLineHeight": 1.65
  },
  "density": "comfortable",
  "motion": {
    "reducedMotion": false,
    "transitionMs": 150,
    "toastDurationMs": 2400
  },
  "opacity": {
    "surface": 1.0,
    "elevated": 1.0,
    "backdrop": 0.53,
    "disabled": 0.5
  },
  "assetRefs": {},
  "protectedShell": {
    "minTextContrastRatio": 4.5,
    "minFocusOutlineWidthPx": 2,
    "minProtectedButtonFontSizePx": 13,
    "minProtectedButtonOpacity": 1.0,
    "allowHideApprovalOrStop": false,
    "allowMutateLayoutShell": false
  }
}"##;

/// Returns the validated built-in Warm Light [`ThemeSnapshot`].
#[must_use]
pub fn builtin_warm_light() -> ThemeSnapshot {
    parse_and_validate_theme(BUILTIN_WARM_LIGHT_JSON)
        .expect("builtin warm-light theme manifest must always validate")
}

/// Supported built-in Web theme presets (`dark`, `light`, `warm-light`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum WebThemePreset {
    #[default]
    Dark,
    Light,
    WarmLight,
}

impl WebThemePreset {
    #[must_use]
    pub const fn id(self) -> &'static str {
        match self {
            Self::Dark => "dark",
            Self::Light => "light",
            Self::WarmLight => "warm-light",
        }
    }

    #[must_use]
    pub const fn label(self) -> &'static str {
        match self {
            Self::Dark => "Dark",
            Self::Light => "Light",
            Self::WarmLight => "Warm Light",
        }
    }

    #[must_use]
    pub const fn next(self) -> Self {
        match self {
            Self::Dark => Self::Light,
            Self::Light => Self::WarmLight,
            Self::WarmLight => Self::Dark,
        }
    }

    #[must_use]
    pub fn from_id(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "dark" | "builtin.dark" => Some(Self::Dark),
            "light" | "builtin.light" => Some(Self::Light),
            "warm-light" | "warm_light" | "builtin.warm-light" => Some(Self::WarmLight),
            _ => None,
        }
    }

    #[must_use]
    pub fn to_snapshot(self) -> ThemeSnapshot {
        match self {
            Self::Dark => builtin_dark(),
            Self::Light => builtin_light(),
            Self::WarmLight => builtin_warm_light(),
        }
    }
}

/// Viewport dimensions in CSS pixels.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ResponsiveViewport {
    pub width_px: u32,
    pub height_px: u32,
}

impl Default for ResponsiveViewport {
    fn default() -> Self {
        Self {
            width_px: 1440,
            height_px: 900,
        }
    }
}

/// Responsive layout projection across Mobile (`360`/`390`), Tablet (`768`/`844`), and Desktop (`1440`).
///
/// The Discord-style Space rail is ALWAYS [`SpaceRailOrientation::LeftVertical`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ResponsiveLayout {
    pub viewport: ResponsiveViewport,
    pub form_factor: LayoutFormFactor,
    pub space_rail_orientation: SpaceRailOrientation,
    pub show_inline_channel_sidebar: bool,
    pub channel_drawer_mode: bool,
    pub right_panel_sheet_mode: bool,
    pub mobile_nav: MobileNavigationLayout,
}

/// Classifies a viewport width into Desktop / Tablet / Mobile responsive layout.
///
/// Breakpoints:
/// - `< 768px` (e.g., `360px`, `390px`): `Mobile` (LeftVertical rail + slide-over channel drawer + sheet right panel)
/// - `768px..1024px` (e.g., `768px`, `844px`): `Tablet` (LeftVertical rail + collapsible channel drawer + overlay right panel)
/// - `>= 1024px` (e.g., `1440px`): `Desktop` (LeftVertical rail + persistent inline channel sidebar + docked right panel)
#[must_use]
pub fn classify_responsive_layout(
    viewport: ResponsiveViewport,
    channel_drawer_open: bool,
    right_panel_open: bool,
) -> ResponsiveLayout {
    let form_factor = if viewport.width_px < 768 {
        LayoutFormFactor::Mobile
    } else if viewport.width_px < 1024 {
        LayoutFormFactor::Tablet
    } else {
        LayoutFormFactor::Desktop
    };

    let show_inline_channel_sidebar = matches!(form_factor, LayoutFormFactor::Desktop);
    let channel_drawer_mode = !show_inline_channel_sidebar;
    let right_panel_sheet_mode = !show_inline_channel_sidebar;

    ResponsiveLayout {
        viewport,
        form_factor,
        space_rail_orientation: SpaceRailOrientation::LeftVertical,
        show_inline_channel_sidebar,
        channel_drawer_mode,
        right_panel_sheet_mode,
        mobile_nav: MobileNavigationLayout {
            space_rail_orientation: SpaceRailOrientation::LeftVertical,
            space_rail_visible: true,
            channel_drawer_open: channel_drawer_mode && channel_drawer_open,
            channel_drawer_edge: ChannelDrawerEdge::Left,
            right_panel_sheet_open: right_panel_sheet_mode && right_panel_open,
        },
    }
}

/// Serializable diagnostic status snapshot for tests and WASM interop.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WebAppStatusSnapshot {
    pub theme_id: String,
    pub theme_preset: WebThemePreset,
    pub section: PrimarySection,
    pub form_factor: LayoutFormFactor,
    pub viewport_width_px: u32,
    pub space_rail_orientation: SpaceRailOrientation,
    pub message_count: usize,
    pub observe_hard_off: bool,
    pub observe_freshness: ObserveFreshness,
    pub observe_has_frame: bool,
    pub studio_wasm_enabled: bool,
    pub cui_t18: CuiT18Status,
}

/// Host & WASM shared controller for the Spaces V8 Rust/WASM DOM Web App.
#[derive(Debug, Clone)]
pub struct WebAppController {
    pub state: AppState,
    pub theme_preset: WebThemePreset,
    pub viewport: ResponsiveViewport,
    pub channel_drawer_open: bool,
    pub ime: BrowserImeAdapter,
    pub sse: BrowserSseAdapter,
    pub object_urls: ObjectUrlRegistry,
    pub cui_t18: CuiT18Policy,
    pub pick_policy: AttachmentPickPolicy,
    pub scroll_y: f32,
    pub active_workspace_label: String,
}

impl Default for WebAppController {
    fn default() -> Self {
        Self::new()
    }
}

impl WebAppController {
    /// Creates a new [`WebAppController`] seeded with V8 Spaces, Channels, History, Activity,
    /// Artifacts, Studio (`wasm_enabled = false`), and Observe (`production_hard_off = true`).
    #[must_use]
    pub fn new() -> Self {
        let mut state = AppState::default();
        state.navigation.spaces = vec![
            SpaceSummary {
                space_id: "dev".to_owned(),
                name: "Engineering".to_owned(),
                default_channel_id: Some("general".to_owned()),
                pinned: true,
                archived: false,
            },
            SpaceSummary {
                space_id: "ops".to_owned(),
                name: "Operations".to_owned(),
                default_channel_id: Some("incidents".to_owned()),
                pinned: false,
                archived: false,
            },
        ];
        state.navigation.channels_by_space.insert(
            "dev".to_owned(),
            vec![
                ChannelSummary {
                    channel_id: "general".to_owned(),
                    space_id: "dev".to_owned(),
                    name: "general".to_owned(),
                    topic: Some("Core Rust-first product updates".to_owned()),
                    unread_count: 0,
                    pinned: true,
                    archived: false,
                },
                ChannelSummary {
                    channel_id: "releases".to_owned(),
                    space_id: "dev".to_owned(),
                    name: "releases".to_owned(),
                    topic: Some("WASM & mobile release gates".to_owned()),
                    unread_count: 2,
                    pinned: false,
                    archived: false,
                },
            ],
        );
        state.navigation.channels_by_space.insert(
            "ops".to_owned(),
            vec![ChannelSummary {
                channel_id: "incidents".to_owned(),
                space_id: "ops".to_owned(),
                name: "incidents".to_owned(),
                topic: Some("Live operational status".to_owned()),
                unread_count: 1,
                pinned: true,
                archived: false,
            }],
        );
        state.navigation.personal_chats = vec![
            PersonalChatSummary {
                chat_id: "chat-rust-wasm".to_owned(),
                channel_id: "ch-chat-rust-wasm".to_owned(),
                title: "Rust/WASM DOM architecture review".to_owned(),
                pinned: true,
                archived: false,
                updated_at: "2026-12-08T12:00:00Z".to_owned(),
            },
            PersonalChatSummary {
                chat_id: "chat-theme-v8".to_owned(),
                channel_id: "ch-chat-theme-v8".to_owned(),
                title: "Warm Light palette contrast audit".to_owned(),
                pinned: false,
                archived: false,
                updated_at: "2026-12-08T11:30:00Z".to_owned(),
            },
        ];
        state.activity.feed = vec![ActivityItem {
            id: "act-1".to_owned(),
            kind: ActivityItemKind::Run,
            title: "Verify Spaces V8 release bundle".to_owned(),
            status: "running".to_owned(),
            created_at: "2026-12-08T12:15:00Z".to_owned(),
            task_id: Some("task-101".to_owned()),
            channel_id: Some("general".to_owned()),
        }];
        state.activity.artifacts.insert(
            "art-1".to_owned(),
            ArtifactItem {
                artifact_id: "art-1".to_owned(),
                file_name: "release-report.txt".to_owned(),
                mime_type: "text/plain".to_owned(),
                byte_length: 1024,
                download_state: client_core::ArtifactDownloadState::Idle,
                preview_state: client_core::ArtifactPreviewState::NotLoaded,
            },
        );
        // CUI-T18 & Observe fail-closed defaults
        state.studio.wasm_enabled = false;
        state.browser_observe.production_hard_off = true;

        Self {
            state,
            theme_preset: WebThemePreset::Dark,
            viewport: ResponsiveViewport::default(),
            channel_drawer_open: false,
            ime: BrowserImeAdapter::default(),
            sse: BrowserSseAdapter::default(),
            object_urls: ObjectUrlRegistry::default(),
            cui_t18: CuiT18Policy::default(),
            pick_policy: AttachmentPickPolicy::default(),
            scroll_y: 0.0,
            active_workspace_label: "ws-default".to_owned(),
        }
    }

    /// Dispatches a `client_core::Action` through the shared pure reducer.
    pub fn dispatch(&mut self, action: Action) -> Vec<Effect> {
        let effects = reduce(&mut self.state, action);
        // Enforce CUI-T18 invariant even if any external state attempted mutation.
        self.state.studio.wasm_enabled = false;
        self.state.session.capabilities.wasm_guest_enabled = false;
        effects
    }

    /// Authenticates a session via same-origin cookie and CSRF token.
    pub fn set_authenticated_session(
        &mut self,
        principal: &str,
        account_id: &str,
        workspace_id: &str,
        capabilities: Capabilities,
        csrf_token: Option<&str>,
    ) {
        self.active_workspace_label = workspace_id.to_owned();
        let sanitized_caps = Capabilities::sanitized_from_server(capabilities);
        let _ = self.dispatch(Action::LoginSucceeded {
            auth_mode: AuthMode::SessionCookie,
            principal_label: Some(principal.to_owned()),
            account_id: account_id.to_owned(),
            tenant_id: Some("tenant-primary".to_owned()),
            workspace_id: workspace_id.to_owned(),
            revocation_epoch: self.state.session.scope.revocation_epoch,
            capabilities: sanitized_caps,
            csrf_token: csrf_token.map(|t| client_core::SecretString::new(t.to_owned())),
            expires_at_ms: None,
        });
    }

    /// Switches active theme (`dark`, `light`, or `warm-light`) and updates `AppState.active_theme`.
    pub fn set_theme(&mut self, preset: WebThemePreset) {
        self.theme_preset = preset;
        self.state.active_theme = preset.to_snapshot();
    }

    /// Cycles through `dark` -> `light` -> `warm-light` -> `dark`.
    pub fn cycle_theme(&mut self) -> WebThemePreset {
        let next = self.theme_preset.next();
        self.set_theme(next);
        next
    }

    /// Projects the active theme into `client-view-model`'s [`DesignTokensProjection`].
    #[must_use]
    pub fn design_tokens(&self) -> DesignTokensProjection {
        DesignTokensProjection::from_theme(&self.state.active_theme)
    }

    /// Renders CSS custom properties (`:root { ... }`) for the active theme.
    #[must_use]
    pub fn theme_css_root_block(&self) -> String {
        self.design_tokens().to_css_root_block()
    }

    /// Renders inline `style="..."` CSS custom properties for `document.documentElement`.
    #[must_use]
    pub fn theme_inline_style(&self) -> String {
        let tokens = self.design_tokens();
        let mut out = String::new();
        for (k, v) in &tokens.css_custom_properties {
            out.push_str(k);
            out.push(':');
            out.push_str(v);
            out.push(';');
        }
        out
    }

    /// Updates viewport dimensions and returns the new [`ResponsiveLayout`].
    pub fn set_viewport(&mut self, width_px: u32, height_px: u32) -> ResponsiveLayout {
        self.viewport = ResponsiveViewport {
            width_px,
            height_px,
        };
        self.responsive_layout()
    }

    #[must_use]
    pub fn responsive_layout(&self) -> ResponsiveLayout {
        let right_panel_open = !matches!(self.state.navigation.right_panel, RightPanel::Closed);
        classify_responsive_layout(self.viewport, self.channel_drawer_open, right_panel_open)
    }

    pub fn toggle_channel_drawer(&mut self) {
        self.channel_drawer_open = !self.channel_drawer_open;
    }

    /// Navigates according to a validated deep link (`#space/...`, `#chat/...`, `#activity`, `#studio`, `#observe/...`).
    pub fn apply_deep_link(
        &mut self,
        raw_hash: &str,
    ) -> Result<DeepLinkTarget, BrowserAdapterError> {
        let target = parse_deep_link(raw_hash)?;
        match &target {
            DeepLinkTarget::Home => {
                let _ = self.dispatch(Action::OpenHome);
            }
            DeepLinkTarget::Space {
                space_id,
                channel_id,
            } => {
                if let Some(ch) = channel_id {
                    let _ = self.dispatch(Action::SelectChannel {
                        space_id: space_id.clone(),
                        channel_id: ch.clone(),
                    });
                } else {
                    let _ = self.dispatch(Action::SelectSpace {
                        space_id: space_id.clone(),
                    });
                }
            }
            DeepLinkTarget::Chat { chat_id } => {
                let channel_id = self
                    .state
                    .navigation
                    .personal_chats
                    .iter()
                    .find(|c| c.chat_id == *chat_id)
                    .map(|c| c.channel_id.clone())
                    .unwrap_or_else(|| format!("ch-{chat_id}"));
                let _ = self.dispatch(Action::SelectPersonalChat {
                    chat_id: chat_id.clone(),
                    channel_id,
                });
            }
            DeepLinkTarget::Activity => {
                let _ = self.dispatch(Action::OpenSection {
                    section: PrimarySection::Activity,
                });
            }
            DeepLinkTarget::Studio => {
                let _ = self.dispatch(Action::OpenSection {
                    section: PrimarySection::Studio,
                });
            }
            DeepLinkTarget::Observe {
                session_id,
                task_id,
            } => {
                let _ = self.dispatch(Action::OpenRightPanel {
                    panel: RightPanel::BrowserObserve {
                        session_id: session_id.clone(),
                        task_id: task_id.clone(),
                    },
                });
            }
        }
        Ok(target)
    }

    /// Handles browser `visibilitychange` — immediately wipes any Browser Live Observation frame when hidden.
    pub fn handle_visibility_change(&mut self, visible: bool) {
        BrowserObserveAdapter::on_visibility_change(&mut self.state.browser_observe, visible);
        let _ = self.dispatch(Action::AppVisibilityChanged { visible });
    }

    /// Applies an Observe freshness status string (`STALE`, `PRIVACY_BLOCKED`, `REVOKED`, etc.)
    /// and immediately zeroizes/wipes frame bytes when required.
    pub fn handle_observe_status(&mut self, state_str: &str) -> ObserveFreshness {
        BrowserObserveAdapter::on_status_state(&mut self.state.browser_observe, state_str)
    }

    /// Processes a composer `Enter` keydown event with Japanese IME & Safari grace window protection.
    /// Returns `true` when the message was submitted.
    pub fn handle_composer_enter(
        &mut self,
        draft_text: &str,
        event_is_composing: bool,
        key_code: u32,
        shift_key: bool,
        now_ms: u64,
    ) -> bool {
        let _ = self.dispatch(Action::UpdateDraft {
            text: draft_text.to_owned(),
        });
        if !self
            .ime
            .should_submit_on_enter(event_is_composing, key_code, shift_key, now_ms)
        {
            return false;
        }
        if draft_text.trim().is_empty() {
            return false;
        }
        let op_id = format!("web-msg-{now_ms}-{}", self.state.chat.messages.len());
        let effects = self.dispatch(Action::SubmitDraft {
            logical_op_id: op_id,
            now_ms,
        });
        let mut submitted = false;
        for effect in effects {
            match effect {
                Effect::PostMessage {
                    channel_id,
                    content,
                    logical_op_id,
                    ..
                }
                | Effect::CreatePersonalChatAndPostMessage {
                    channel_id,
                    content,
                    logical_op_id,
                    ..
                } => {
                    self.state.chat.messages.push(ChatMessage {
                        id: logical_op_id,
                        channel_id,
                        thread_id: self.state.chat.thread_id.clone(),
                        role: MessageRole::User,
                        content,
                        created_at: format!("{now_ms}"),
                        updated_at: None,
                        reply_to_message_id: None,
                        run_id: None,
                        delivery_status: DeliveryStatus::Sending,
                        artifact_ids: Vec::new(),
                        ui_surface: None,
                        pinned: false,
                    });
                    submitted = true;
                }
                _ => {}
            }
        }
        submitted
    }

    /// Seeds 10,000 synthetic messages into `client_core::ChatTimelineState` for virtualization benchmarks & tests.
    pub fn seed_synthetic_10k_messages(&mut self, channel_id: &str) {
        self.state.chat.channel_id = Some(channel_id.to_owned());
        self.state.chat.messages.clear();
        self.state.chat.messages.reserve(10_000);
        for i in 0..10_000usize {
            let role = if i % 2 == 0 {
                MessageRole::User
            } else {
                MessageRole::Assistant
            };
            let content = if i % 5 == 0 {
                format!(
                    "Message #{i}: **Rust/WASM DOM** virtualization check with `client-core`.\n```rust\nlet idx = {i};\n```"
                )
            } else {
                format!("Message #{i}: Spaces V8 virtualized timeline entry.")
            };
            self.state.chat.messages.push(ChatMessage {
                id: format!("msg-{i:05}"),
                channel_id: channel_id.to_owned(),
                thread_id: None,
                role,
                content,
                created_at: format!("2026-12-08T12:{:02}:{:02}Z", (i / 60) % 60, i % 60),
                updated_at: None,
                reply_to_message_id: None,
                run_id: None,
                delivery_status: DeliveryStatus::Sent,
                artifact_ids: Vec::new(),
                ui_surface: None,
                pinned: i == 0,
            });
        }
        self.state
            .chat
            .virtualizer
            .sync_messages(&self.state.chat.messages, 760.0);
        self.scroll_y = 0.0;
    }

    /// Computes the visible virtual slice window for the current timeline.
    pub fn compute_feed_window(
        &mut self,
        scroll_y: f32,
        viewport_height: f32,
        content_width: f32,
        overscan: usize,
    ) -> VirtualWindow {
        self.scroll_y = scroll_y.max(0.0);
        self.state
            .chat
            .virtualizer
            .sync_messages(&self.state.chat.messages, content_width);
        self.state
            .chat
            .virtualizer
            .compute_window(self.scroll_y, viewport_height, overscan)
    }

    /// Builds the non-overridable [`TrustedShellViewModel`] from current `AppState`.
    #[must_use]
    pub fn trusted_shell_view_model(&self) -> TrustedShellViewModel {
        let auth_status = match &self.state.session.status {
            AuthStatus::Authenticated => TrustedAuthStatus::Authenticated {
                principal_label: self
                    .state
                    .session
                    .principal_label
                    .clone()
                    .unwrap_or_else(|| "operator".to_owned()),
                tenant_id: self
                    .state
                    .session
                    .scope
                    .tenant_id
                    .clone()
                    .unwrap_or_else(|| "tenant-default".to_owned()),
                workspace_id: self.active_workspace_label.clone(),
            },
            AuthStatus::NeedsReauth { reason } => TrustedAuthStatus::NeedsReauth {
                reason: reason.clone(),
            },
            AuthStatus::Unauthenticated | AuthStatus::Authenticating => {
                TrustedAuthStatus::SignedOut
            }
        };

        let pending_approvals: Vec<TrustedApprovalBanner> = self
            .state
            .activity
            .approvals
            .values()
            .filter(|a| a.status == ApprovalStatus::Pending)
            .map(|a| TrustedApprovalBanner {
                approval_id: a.approval_id.clone(),
                tool_key: a.task_id.clone(),
                summary: a.summary.clone(),
                request_sha256: a.request_sha256.clone(),
                requires_explicit_confirm: true,
            })
            .collect();

        let takeover_banner = match &self.state.browser_observe.takeover {
            TakeoverTrustedState::Active { session_id } => BrowserTakeoverBanner {
                state: BrowserTakeoverState::Active {
                    session_id: session_id.clone(),
                    safe_origin: "trusted-session".to_owned(),
                    operator_label: "Human Operator".to_owned(),
                },
                can_start: false,
                can_complete: true,
                can_abort: true,
            },
            TakeoverTrustedState::Requested { session_id }
            | TakeoverTrustedState::Authenticating { session_id } => BrowserTakeoverBanner {
                state: BrowserTakeoverState::Requested {
                    session_id: session_id.clone(),
                    safe_origin: "trusted-session".to_owned(),
                    reason: "Operator takeover requested".to_owned(),
                },
                can_start: true,
                can_complete: false,
                can_abort: true,
            },
            TakeoverTrustedState::Idle | TakeoverTrustedState::Aborted { .. } => {
                BrowserTakeoverBanner::default()
            }
        };

        let mut vm = TrustedShellViewModel::new(auth_status, &self.state.active_theme.protected_shell);
        vm.pending_approvals = pending_approvals;
        vm.emergency_stop = EmergencyStopControl {
            active: self.state.activity.badge_counts.running_runs > 0,
            ..EmergencyStopControl::default()
        };
        vm.browser_takeover = takeover_banner;
        vm.enforce_invariants(&self.state.active_theme.protected_shell);
        vm
    }

    /// Returns a JSON diagnostics snapshot of the controller.
    #[must_use]
    pub fn status_snapshot(&self) -> WebAppStatusSnapshot {
        let layout = self.responsive_layout();
        WebAppStatusSnapshot {
            theme_id: self.state.active_theme.id.clone(),
            theme_preset: self.theme_preset,
            section: self.state.navigation.section.clone(),
            form_factor: layout.form_factor,
            viewport_width_px: self.viewport.width_px,
            space_rail_orientation: layout.space_rail_orientation,
            message_count: self.state.chat.messages.len(),
            observe_hard_off: self.state.browser_observe.production_hard_off,
            observe_freshness: self.state.browser_observe.freshness,
            observe_has_frame: self.state.browser_observe.has_frame(),
            studio_wasm_enabled: self.state.studio.wasm_enabled,
            cui_t18: self.cui_t18.status(),
        }
    }

    #[must_use]
    pub fn status_json(&self) -> String {
        serde_json::to_string(&self.status_snapshot()).unwrap_or_else(|_| "{}".to_owned())
    }

    // ========================================================================
    // Deterministic ARIA-Complete DOM Projection (Safe HTML, Zero Script Injection)
    // ========================================================================

    /// Renders the non-overridable Trusted Shell Bar (`z-index: 10000`, `min-height: 44px`).
    #[must_use]
    pub fn render_trusted_shell_html(&self) -> String {
        let ts = self.trusted_shell_view_model();
        let auth_label = match &ts.auth_status {
            TrustedAuthStatus::Authenticated {
                principal_label,
                workspace_id,
                ..
            } => format!(
                "{} @ {}",
                escape_html(principal_label),
                escape_html(workspace_id)
            ),
            TrustedAuthStatus::NeedsReauth { reason } => {
                format!("Re-auth required: {}", escape_html(reason))
            }
            TrustedAuthStatus::SignedOut => "Signed out".to_owned(),
        };

        let approval_badge = if ts.pending_approvals.is_empty() {
            String::new()
        } else {
            format!(
                "<span class=\"v8-trusted-badge\" role=\"status\" aria-live=\"assertive\">Approvals: {}</span>",
                ts.pending_approvals.len()
            )
        };

        let takeover_badge = match &ts.browser_takeover.state {
            BrowserTakeoverState::Active { session_id, .. } => format!(
                "<span class=\"v8-trusted-takeover\" role=\"status\">TAKEOVER ACTIVE ({})</span>",
                escape_html(session_id)
            ),
            BrowserTakeoverState::Requested { session_id, .. } => format!(
                "<span class=\"v8-trusted-takeover\" role=\"status\">TAKEOVER REQUESTED ({})</span>",
                escape_html(session_id)
            ),
            BrowserTakeoverState::Inactive => String::new(),
        };

        format!(
            "<header id=\"v8-trusted-shell\" class=\"v8-trusted-shell\" role=\"banner\" aria-label=\"Trusted Shell Bar\" data-z-index=\"{}\" data-min-height=\"{}\" data-cui-t18-locked=\"{}\">\
             <div class=\"v8-trusted-left\">\
               <button id=\"btn-emergency-stop\" type=\"button\" class=\"v8-emergency-stop\" aria-label=\"{}\">{}</button>\
               <span class=\"v8-trusted-auth\" data-testid=\"trusted-auth\">{}</span>\
               {approval_badge}\
               {takeover_badge}\
             </div>\
             <div class=\"v8-trusted-right\">\
               <span class=\"v8-trusted-theme\" data-theme=\"{}\">Theme: {}</span>\
               <button id=\"btn-theme-cycle\" type=\"button\" class=\"v8-btn\" aria-label=\"テーマ切替\">切替</button>\
             </div>\
             </header>",
            TRUSTED_SHELL_Z_INDEX,
            TRUSTED_SHELL_MIN_HEIGHT_PX as u32,
            !self.state.studio.wasm_enabled && !self.state.session.capabilities.wasm_guest_enabled,
            escape_html(&ts.emergency_stop.aria_label),
            escape_html(&ts.emergency_stop.label),
            auth_label,
            escape_html(self.theme_preset.id()),
            escape_html(self.theme_preset.label()),
        )
    }

    /// Renders the Discord-style Left Vertical Space Rail (never top-horizontal).
    #[must_use]
    pub fn render_space_rail_html(&self) -> String {
        let mut buf = String::with_capacity(1024);
        let is_home = matches!(
            self.state.navigation.section,
            PrimarySection::Home | PrimarySection::PersonalChat { .. }
        );
        let history_open = self.state.navigation.history_overlay.is_open;
        buf.push_str("<nav id=\"v8-rail\" class=\"v8-rail\" aria-label=\"スペースナビゲーション\" data-orientation=\"left-vertical\">");
        buf.push_str(&format!(
            "<button id=\"btn-home\" type=\"button\" class=\"v8-rail-btn\" aria-label=\"ホームとチャット履歴\" aria-expanded=\"{history_open}\" aria-current=\"{}\">Home</button>",
            if is_home { "page" } else { "false" }
        ));

        for space in &self.state.navigation.spaces {
            if space.archived {
                continue;
            }
            let selected = matches!(
                &self.state.navigation.section,
                PrimarySection::Space { space_id, .. } if space_id == &space.space_id
            );
            let monogram: String = space.name.chars().take(2).collect();
            buf.push_str(&format!(
                "<button type=\"button\" class=\"v8-rail-btn v8-space-btn\" data-space-id=\"{}\" aria-label=\"スペース: {}\" aria-current=\"{}\">{}</button>",
                escape_html(&space.space_id),
                escape_html(&space.name),
                if selected { "page" } else { "false" },
                escape_html(&monogram),
            ));
        }

        let utility_items = [
            ("btn-nav-activity", "activity", "Activity", matches!(self.state.navigation.section, PrimarySection::Activity)),
            ("btn-nav-studio", "studio", "Studio", matches!(self.state.navigation.section, PrimarySection::Studio)),
            ("btn-nav-workspace", "workspace", "Workspace", matches!(self.state.navigation.section, PrimarySection::Console | PrimarySection::Device | PrimarySection::Ntlint | PrimarySection::Marketplace)),
        ];
        for (id, key, label, active) in utility_items {
            buf.push_str(&format!(
                "<button id=\"{id}\" type=\"button\" class=\"v8-rail-btn\" data-section=\"{key}\" aria-label=\"{label}\" aria-current=\"{}\">{label}</button>",
                if active { "page" } else { "false" }
            ));
        }
        buf.push_str("</nav>");
        buf
    }

    /// Renders the Home History flyout overlay (`200ms` hover / immediate tap).
    #[must_use]
    pub fn render_history_overlay_html(&self) -> String {
        let open = self.state.navigation.history_overlay.is_open;
        let hidden_attr = if open { "" } else { " hidden" };
        let mut buf = format!(
            "<aside id=\"v8-history-overlay\" class=\"v8-history-overlay\" aria-label=\"最近のチャット履歴\" aria-hidden=\"{}\"{hidden_attr}>",
            !open
        );
        buf.push_str("<div class=\"v8-history-header\">チャット履歴</div><ul class=\"v8-history-list\" role=\"list\">");
        for chat in &self.state.navigation.personal_chats {
            if chat.archived {
                continue;
            }
            buf.push_str(&format!(
                "<li><button type=\"button\" class=\"v8-history-item\" data-chat-id=\"{}\">{}</button></li>",
                escape_html(&chat.chat_id),
                escape_html(&chat.title),
            ));
        }
        buf.push_str("</ul></aside>");
        buf
    }

    /// Renders the Spaces Channel list (inline sidebar on Desktop, slide-over Drawer on Mobile/Tablet).
    #[must_use]
    pub fn render_channel_panel_html(&self) -> String {
        let layout = self.responsive_layout();
        let mode = if layout.channel_drawer_mode {
            "drawer"
        } else {
            "inline"
        };
        let visible = layout.show_inline_channel_sidebar || layout.mobile_nav.channel_drawer_open;
        let hidden_attr = if visible { "" } else { " hidden" };
        let active_space = match &self.state.navigation.section {
            PrimarySection::Space { space_id, .. } => space_id.as_str(),
            _ => "dev",
        };
        let active_channel = match &self.state.navigation.section {
            PrimarySection::Space { channel_id, .. } => channel_id.as_deref(),
            _ => None,
        };

        let mut buf = format!(
            "<aside id=\"v8-channels\" class=\"v8-channels\" aria-label=\"チャンネル一覧\" data-mode=\"{mode}\" aria-hidden=\"{}\"{hidden_attr}>",
            !visible
        );
        buf.push_str(&format!(
            "<div class=\"v8-channels-header\"># {}</div><ul class=\"v8-channel-list\" role=\"list\">",
            escape_html(active_space)
        ));
        if let Some(channels) = self.state.navigation.channels_by_space.get(active_space) {
            for ch in channels {
                let selected = active_channel == Some(ch.channel_id.as_str());
                buf.push_str(&format!(
                    "<li><button type=\"button\" class=\"v8-channel-btn\" data-space-id=\"{}\" data-channel-id=\"{}\" aria-current=\"{}\"># {}</button></li>",
                    escape_html(&ch.space_id),
                    escape_html(&ch.channel_id),
                    if selected { "page" } else { "false" },
                    escape_html(&ch.name),
                ));
            }
        }
        buf.push_str("</ul></aside>");
        buf
    }

    /// Renders only the visible virtual slice of messages with top/bottom spacers (`10,000+` capable).
    pub fn render_feed_slice_html(
        &mut self,
        scroll_y: f32,
        viewport_height: f32,
        content_width: f32,
        overscan: usize,
    ) -> String {
        let window = self.compute_feed_window(scroll_y, viewport_height, content_width, overscan);
        let mut buf = String::with_capacity(4096);
        buf.push_str(&format!(
            "<div class=\"v8-spacer-top\" style=\"height:{}px\" data-start=\"{}\" data-end=\"{}\" data-total=\"{}\"></div>",
            window.top_spacer.round() as u64,
            window.start_index,
            window.end_index,
            self.state.chat.messages.len(),
        ));

        for msg in &self.state.chat.messages[window.start_index..window.end_index] {
            let role_label = match msg.role {
                MessageRole::User => "User",
                MessageRole::Assistant => "Assistant",
                MessageRole::System => "System",
            };
            buf.push_str(&format!(
                "<article class=\"v8-msg\" role=\"article\" data-msg-id=\"{}\" data-role=\"{}\">",
                escape_html(&msg.id),
                role_label.to_ascii_lowercase(),
            ));
            buf.push_str(&format!(
                "<div class=\"v8-msg-meta\"><span class=\"v8-author\">{role_label}</span><time>{}</time></div>",
                escape_html(&msg.created_at)
            ));
            buf.push_str("<div class=\"v8-md\">");
            buf.push_str(&render_markdown_to_safe_html(&msg.content));
            buf.push_str("</div></article>");
        }

        buf.push_str(&format!(
            "<div class=\"v8-spacer-bottom\" style=\"height:{}px\"></div>",
            window.bottom_spacer.round() as u64,
        ));
        buf
    }

    /// Renders the contextual Right Panel (`Thread`, `Notes`, `Artifacts`, `RunsApprovals`, `BrowserObserve`).
    #[must_use]
    pub fn render_right_panel_html(&self) -> String {
        let open = !matches!(self.state.navigation.right_panel, RightPanel::Closed);
        let hidden_attr = if open { "" } else { " hidden" };
        let layout = self.responsive_layout();
        let mode = if layout.right_panel_sheet_mode {
            "sheet"
        } else {
            "docked"
        };

        let active_tab = match &self.state.navigation.right_panel {
            RightPanel::Thread { .. } => "thread",
            RightPanel::Notes { .. } => "notes",
            RightPanel::Artifacts { .. } => "artifacts",
            RightPanel::RunsApprovals => "runs",
            RightPanel::BrowserObserve { .. } => "observe",
            RightPanel::Closed => "none",
        };

        let tabs = [
            ("thread", "Thread"),
            ("notes", "Notes"),
            ("artifacts", "Artifacts"),
            ("runs", "Runs & Approvals"),
            ("observe", "Observe"),
        ];

        let mut tabs_html = String::new();
        for (id, label) in tabs {
            let selected = active_tab == id;
            tabs_html.push_str(&format!(
                "<button type=\"button\" role=\"tab\" aria-selected=\"{selected}\" data-panel-tab=\"{id}\">{label}</button>"
            ));
        }

        let body_html = match &self.state.navigation.right_panel {
            RightPanel::Artifacts { .. } => {
                let items: String = self
                    .state
                    .activity
                    .artifacts
                    .values()
                    .map(|a| {
                        format!(
                            "<li class=\"v8-artifact-item\" data-artifact-id=\"{}\">{} ({} B)</li>",
                            escape_html(&a.artifact_id),
                            escape_html(&a.file_name),
                            a.byte_length
                        )
                    })
                    .collect();
                format!("<section aria-label=\"Artifacts\"><ul role=\"list\">{items}</ul></section>")
            }
            RightPanel::BrowserObserve {
                session_id,
                task_id,
            } => {
                let obs = &self.state.browser_observe;
                let status_label = if obs.production_hard_off {
                    "HARD_OFF"
                } else {
                    match obs.freshness {
                        ObserveFreshness::Live => "LIVE",
                        ObserveFreshness::Stale => "STALE",
                        ObserveFreshness::PrivacyBlocked => "PRIVACY_BLOCKED",
                        ObserveFreshness::Revoked => "REVOKED",
                        ObserveFreshness::Paused => "PAUSED",
                        ObserveFreshness::Disconnected => "DISCONNECTED",
                    }
                };
                format!(
                    "<section id=\"v8-observe-panel\" aria-label=\"Browser Live Observation\" data-status=\"{status_label}\" data-has-frame=\"{}\">\
                     <p>Session: {} / Task: {}</p>\
                     <p>Status: <strong>{status_label}</strong> (Read-Only)</p>\
                     </section>",
                    obs.has_frame(),
                    escape_html(session_id),
                    escape_html(task_id),
                )
            }
            RightPanel::RunsApprovals => format!(
                "<section aria-label=\"Runs and Approvals\">\
                 <p>Running: {} / Pending Approvals: {} / Watches: {}</p>\
                 </section>",
                self.state.activity.badge_counts.running_runs,
                self.state.activity.badge_counts.pending_approvals,
                self.state.activity.badge_counts.active_watches,
            ),
            RightPanel::Notes { scope_id, .. } => format!(
                "<section aria-label=\"Notes\"><p>Notes scope: {}</p></section>",
                escape_html(scope_id)
            ),
            RightPanel::Thread { thread_id } => format!(
                "<section aria-label=\"Thread\"><p>Thread: {}</p></section>",
                escape_html(thread_id)
            ),
            RightPanel::Closed => String::new(),
        };

        format!(
            "<aside id=\"v8-side\" class=\"v8-side\" aria-label=\"詳細パネル\" data-mode=\"{mode}\" aria-hidden=\"{}\"{hidden_attr}>\
             <div id=\"v8-tabs\" role=\"tablist\" aria-label=\"詳細タブ\">{tabs_html}</div>\
             <div id=\"v8-tab-body\" role=\"tabpanel\">{body_html}</div>\
             </aside>",
            !open
        )
    }

    /// Renders the complete Spaces V8 application shell HTML.
    pub fn render_app_shell_html(&mut self) -> String {
        let layout = self.responsive_layout();
        let form_factor_attr = match layout.form_factor {
            LayoutFormFactor::Desktop => "desktop",
            LayoutFormFactor::Tablet => "tablet",
            LayoutFormFactor::Mobile => "mobile",
        };
        let composer_mode = match self.state.navigation.composer_placement {
            ComposerPlacement::Centered => "centered",
            ComposerPlacement::Bottom => "bottom",
        };

        let header_title = match &self.state.navigation.section {
            PrimarySection::Home => "Home — 新しいチャット".to_owned(),
            PrimarySection::PersonalChat { chat_id, .. } => format!("Chat: {chat_id}"),
            PrimarySection::Space {
                space_id,
                channel_id,
            } => format!(
                "Space: {space_id} / #{}",
                channel_id.as_deref().unwrap_or("general")
            ),
            PrimarySection::Activity => "Activity".to_owned(),
            PrimarySection::Studio => "AI Customization Studio".to_owned(),
            PrimarySection::Console => "Workspace Console".to_owned(),
            PrimarySection::Ntlint => "Workspace Ntlint".to_owned(),
            PrimarySection::Marketplace => "Workspace Marketplace".to_owned(),
            PrimarySection::Device => "Workspace Devices".to_owned(),
        };

        let main_body = match &self.state.navigation.section {
            PrimarySection::Activity => {
                let items: String = self
                    .state
                    .activity
                    .feed
                    .iter()
                    .map(|it| {
                        format!(
                            "<li class=\"v8-activity-item\">{} — {}</li>",
                            escape_html(&it.title),
                            escape_html(&it.status)
                        )
                    })
                    .collect();
                format!(
                    "<section id=\"v8-activity\" aria-label=\"Activity\"><ul role=\"list\">{items}</ul></section>"
                )
            }
            PrimarySection::Studio => {
                let draft_status = self
                    .state
                    .studio
                    .current_draft
                    .as_ref()
                    .map(|d| format!("Draft {} ({:?})", escape_html(&d.draft_id), d.status))
                    .unwrap_or_else(|| "No active draft".to_owned());
                format!(
                    "<section id=\"v8-studio\" aria-label=\"AI Customization Studio\" data-wasm-enabled=\"{}\">\
                     <h2>AI Customization Studio (Tier 1 Declarative Only)</h2>\
                     <p>{draft_status}</p>\
                     <p>Supported packages: {:?}, {:?}, {:?}</p>\
                     </section>",
                    self.state.studio.wasm_enabled,
                    StudioPackageKind::ClientTheme,
                    StudioPackageKind::ClientUi,
                    StudioPackageKind::EphemeralReply,
                )
            }
            PrimarySection::Console
            | PrimarySection::Ntlint
            | PrimarySection::Marketplace
            | PrimarySection::Device => format!(
                "<section id=\"v8-workspace\" aria-label=\"Workspace\">\
                 <h2>Workspace: {}</h2>\
                 <p>Session epoch: {} / Revocation epoch: {}</p>\
                 </section>",
                escape_html(&self.active_workspace_label),
                self.state.session.scope.session_epoch,
                self.state.session.scope.revocation_epoch,
            ),
            PrimarySection::Home
            | PrimarySection::PersonalChat { .. }
            | PrimarySection::Space { .. } => {
                let feed_html = self.render_feed_slice_html(
                    self.scroll_y,
                    self.viewport.height_px.max(360) as f32,
                    self.viewport.width_px.max(320) as f32,
                    4,
                );
                format!(
                    "<div id=\"v8-feed\" class=\"v8-feed\" role=\"log\" aria-live=\"polite\" tabindex=\"0\">{feed_html}</div>"
                )
            }
        };

        format!(
            "<div id=\"v8-root\" class=\"v8-root\" data-form-factor=\"{form_factor_attr}\" data-theme=\"{}\">\
             {}\
             <div class=\"v8-body\">\
               {}\
               {}\
               {}\
               <main id=\"v8-main\" class=\"v8-main\" aria-label=\"メインコンテンツ\">\
                 <div class=\"v8-main-header\">\
                   <button id=\"btn-drawer\" type=\"button\" class=\"v8-btn\" aria-label=\"チャンネルドロワー開閉\" aria-expanded=\"{}\">Channels</button>\
                   <h1 id=\"v8-title\" class=\"v8-title\">{}</h1>\
                   <div class=\"v8-main-actions\">\
                     <button id=\"btn-seed-10k\" type=\"button\" class=\"v8-btn\">10k検証</button>\
                     <button id=\"btn-open-artifacts\" type=\"button\" class=\"v8-btn\">Artifacts</button>\
                     <button id=\"btn-open-observe\" type=\"button\" class=\"v8-btn\">Observe</button>\
                   </div>\
                 </div>\
                 {main_body}\
                 <form id=\"v8-composer\" class=\"v8-composer\" data-placement=\"{composer_mode}\">\
                   <textarea id=\"v8-input\" rows=\"2\" aria-label=\"メッセージ入力\" placeholder=\"メッセージを入力（Shift+Enterで改行）\"></textarea>\
                   <button id=\"btn-send\" type=\"submit\" class=\"v8-btn-primary\">送信</button>\
                 </form>\
               </main>\
               {}\
             </div>\
             </div>",
            escape_html(self.theme_preset.id()),
            self.render_trusted_shell_html(),
            self.render_space_rail_html(),
            self.render_channel_panel_html(),
            self.render_history_overlay_html(),
            self.channel_drawer_open,
            escape_html(&header_title),
            self.render_right_panel_html(),
        )
    }
}

/// Converts [`client_view_model::parse_markdown`] blocks into XSS-safe HTML (zero raw HTML passthrough).
#[must_use]
pub fn render_markdown_to_safe_html(markdown: &str) -> String {
    let blocks = parse_markdown(markdown);
    let mut out = String::with_capacity(markdown.len() + 64);
    render_blocks(&blocks, &mut out);
    out
}

fn render_blocks(blocks: &[MarkdownBlock], out: &mut String) {
    for block in blocks {
        match block {
            MarkdownBlock::Heading { level, inlines } => {
                let tag_lvl = (*level).clamp(1, 6);
                out.push_str(&format!("<h{tag_lvl}>"));
                render_inlines(inlines, out);
                out.push_str(&format!("</h{tag_lvl}>"));
            }
            MarkdownBlock::Paragraph { inlines } => {
                out.push_str("<p>");
                render_inlines(inlines, out);
                out.push_str("</p>");
            }
            MarkdownBlock::CodeBlock { language, code } => {
                let lang = language
                    .as_deref()
                    .map(escape_html)
                    .unwrap_or_else(|| "text".to_owned());
                out.push_str(&format!(
                    "<pre class=\"v8-code\"><code data-lang=\"{lang}\">{}</code></pre>",
                    escape_html(code)
                ));
            }
            MarkdownBlock::Blockquote { blocks: inner } => {
                out.push_str("<blockquote>");
                render_blocks(inner, out);
                out.push_str("</blockquote>");
            }
            MarkdownBlock::BulletList { items } => {
                out.push_str("<ul>");
                for item in items {
                    out.push_str("<li>");
                    render_inlines(item, out);
                    out.push_str("</li>");
                }
                out.push_str("</ul>");
            }
            MarkdownBlock::OrderedList { start, items } => {
                out.push_str(&format!("<ol start=\"{start}\">"));
                for item in items {
                    out.push_str("<li>");
                    render_inlines(item, out);
                    out.push_str("</li>");
                }
                out.push_str("</ol>");
            }
            MarkdownBlock::Table { headers, rows, .. } => {
                out.push_str("<table><thead><tr>");
                for h in headers {
                    out.push_str("<th>");
                    render_inlines(h, out);
                    out.push_str("</th>");
                }
                out.push_str("</tr></thead><tbody>");
                for row in rows {
                    out.push_str("<tr>");
                    for cell in row {
                        out.push_str("<td>");
                        render_inlines(cell, out);
                        out.push_str("</td>");
                    }
                    out.push_str("</tr>");
                }
                out.push_str("</tbody></table>");
            }
            MarkdownBlock::ThematicBreak => out.push_str("<hr />"),
        }
    }
}

fn render_inlines(inlines: &[MarkdownInline], out: &mut String) {
    for inline in inlines {
        match inline {
            MarkdownInline::Text { text } => out.push_str(&escape_html(text)),
            MarkdownInline::Code { code } => {
                out.push_str("<code>");
                out.push_str(&escape_html(code));
                out.push_str("</code>");
            }
            MarkdownInline::Bold { children } => {
                out.push_str("<strong>");
                render_inlines(children, out);
                out.push_str("</strong>");
            }
            MarkdownInline::Italic { children } => {
                out.push_str("<em>");
                render_inlines(children, out);
                out.push_str("</em>");
            }
            MarkdownInline::Link { label, url } => {
                if let Some(safe_url) = sanitize_markdown_url(url) {
                    out.push_str(&format!(
                        "<a href=\"{}\" rel=\"noopener noreferrer\" target=\"_blank\">{}</a>",
                        escape_html(&safe_url),
                        escape_html(label)
                    ));
                } else {
                    out.push_str(&escape_html(label));
                }
            }
        }
    }
}

// ============================================================================
// WASM Browser Entrypoints (`#[cfg(target_arch = "wasm32")]`)
// ============================================================================

#[cfg(target_arch = "wasm32")]
mod wasm_entry {
    use super::*;
    use std::cell::RefCell;
    use std::rc::Rc;
    use wasm_bindgen::JsCast;
    use wasm_bindgen::prelude::*;
    use web_sys::{
        CompositionEvent, Document, Element, HtmlTextAreaElement, KeyboardEvent, VisibilityState,
        Window,
    };

    thread_local! {
        static CONTROLLER: RefCell<WebAppController> = RefCell::new(WebAppController::new());
    }

    fn now_ms() -> u64 {
        web_sys::window()
            .and_then(|w| w.performance())
            .map(|p| p.now() as u64)
            .unwrap_or(0)
    }

    fn sync_viewport(window: &Window) {
        let w = window
            .inner_width()
            .ok()
            .and_then(|v| v.as_f64())
            .unwrap_or(1440.0)
            .max(320.0) as u32;
        let h = window
            .inner_height()
            .ok()
            .and_then(|v| v.as_f64())
            .unwrap_or(900.0)
            .max(320.0) as u32;
        CONTROLLER.with(|c| {
            c.borrow_mut().set_viewport(w, h);
        });
    }

    fn apply_theme_to_dom(doc: &Document) -> Result<(), JsValue> {
        if let Some(el) = doc.document_element() {
            let style = CONTROLLER.with(|c| c.borrow().theme_inline_style());
            el.set_attribute("style", &style)?;
        }
        Ok(())
    }

    fn render_root(doc: &Document) -> Result<(), JsValue> {
        apply_theme_to_dom(doc)?;
        if let Some(root) = doc.get_element_by_id("rust-v8-root") {
            let html = CONTROLLER.with(|c| c.borrow_mut().render_app_shell_html());
            root.set_inner_html(&html);
            bind_dom_events(doc)?;
        }
        Ok(())
    }

    fn bind_dom_events(doc: &Document) -> Result<(), JsValue> {
        let doc_rc = Rc::new(doc.clone());

        if let Some(btn) = doc.get_element_by_id("btn-home") {
            let d = Rc::clone(&doc_rc);
            let cb = Closure::<dyn FnMut()>::new(move || {
                CONTROLLER.with(|c| {
                    let _ = c.borrow_mut().dispatch(Action::HistoryTapToggle);
                });
                let _ = render_root(&d);
            });
            btn.add_event_listener_with_callback("click", cb.as_ref().unchecked_ref())?;
            cb.forget();
        }

        if let Some(btn) = doc.get_element_by_id("btn-theme-cycle") {
            let d = Rc::clone(&doc_rc);
            let cb = Closure::<dyn FnMut()>::new(move || {
                CONTROLLER.with(|c| {
                    c.borrow_mut().cycle_theme();
                });
                let _ = render_root(&d);
            });
            btn.add_event_listener_with_callback("click", cb.as_ref().unchecked_ref())?;
            cb.forget();
        }

        if let Some(btn) = doc.get_element_by_id("btn-drawer") {
            let d = Rc::clone(&doc_rc);
            let cb = Closure::<dyn FnMut()>::new(move || {
                CONTROLLER.with(|c| {
                    c.borrow_mut().toggle_channel_drawer();
                });
                let _ = render_root(&d);
            });
            btn.add_event_listener_with_callback("click", cb.as_ref().unchecked_ref())?;
            cb.forget();
        }

        if let Some(btn) = doc.get_element_by_id("btn-seed-10k") {
            let d = Rc::clone(&doc_rc);
            let cb = Closure::<dyn FnMut()>::new(move || {
                CONTROLLER.with(|c| {
                    let mut ctrl = c.borrow_mut();
                    let _ = ctrl.dispatch(Action::SelectSpace {
                        space_id: "dev".to_owned(),
                    });
                    ctrl.seed_synthetic_10k_messages("general");
                });
                let _ = render_root(&d);
            });
            btn.add_event_listener_with_callback("click", cb.as_ref().unchecked_ref())?;
            cb.forget();
        }

        if let Some(btn) = doc.get_element_by_id("btn-open-observe") {
            let d = Rc::clone(&doc_rc);
            let cb = Closure::<dyn FnMut()>::new(move || {
                CONTROLLER.with(|c| {
                    let _ = c.borrow_mut().dispatch(Action::OpenRightPanel {
                        panel: RightPanel::BrowserObserve {
                            session_id: "obs-local".to_owned(),
                            task_id: "task-101".to_owned(),
                        },
                    });
                });
                let _ = render_root(&d);
            });
            btn.add_event_listener_with_callback("click", cb.as_ref().unchecked_ref())?;
            cb.forget();
        }

        if let Some(btn) = doc.get_element_by_id("btn-open-artifacts") {
            let d = Rc::clone(&doc_rc);
            let cb = Closure::<dyn FnMut()>::new(move || {
                CONTROLLER.with(|c| {
                    let _ = c.borrow_mut().dispatch(Action::OpenRightPanel {
                        panel: RightPanel::Artifacts {
                            scope_kind: "channel".to_owned(),
                            scope_id: "general".to_owned(),
                        },
                    });
                });
                let _ = render_root(&d);
            });
            btn.add_event_listener_with_callback("click", cb.as_ref().unchecked_ref())?;
            cb.forget();
        }

        if let Some(btn) = doc.get_element_by_id("btn-nav-activity") {
            let d = Rc::clone(&doc_rc);
            let cb = Closure::<dyn FnMut()>::new(move || {
                CONTROLLER.with(|c| {
                    let _ = c.borrow_mut().dispatch(Action::OpenSection {
                        section: PrimarySection::Activity,
                    });
                });
                let _ = render_root(&d);
            });
            btn.add_event_listener_with_callback("click", cb.as_ref().unchecked_ref())?;
            cb.forget();
        }

        if let Some(btn) = doc.get_element_by_id("btn-nav-studio") {
            let d = Rc::clone(&doc_rc);
            let cb = Closure::<dyn FnMut()>::new(move || {
                CONTROLLER.with(|c| {
                    let _ = c.borrow_mut().dispatch(Action::OpenSection {
                        section: PrimarySection::Studio,
                    });
                });
                let _ = render_root(&d);
            });
            btn.add_event_listener_with_callback("click", cb.as_ref().unchecked_ref())?;
            cb.forget();
        }

        if let Some(btn) = doc.get_element_by_id("btn-nav-workspace") {
            let d = Rc::clone(&doc_rc);
            let cb = Closure::<dyn FnMut()>::new(move || {
                CONTROLLER.with(|c| {
                    let _ = c.borrow_mut().dispatch(Action::OpenSection {
                        section: PrimarySection::Console,
                    });
                });
                let _ = render_root(&d);
            });
            btn.add_event_listener_with_callback("click", cb.as_ref().unchecked_ref())?;
            cb.forget();
        }

        if let Some(feed) = doc.get_element_by_id("v8-feed") {
            let feed_clone: Element = feed.clone();
            let cb = Closure::<dyn FnMut()>::new(move || {
                let top = feed_clone.scroll_top().max(0) as f32;
                let vh = feed_clone.client_height().max(320) as f32;
                let vw = feed_clone.client_width().max(320) as f32;
                let html = CONTROLLER.with(|c| {
                    c.borrow_mut().render_feed_slice_html(top, vh, vw, 4)
                });
                feed_clone.set_inner_html(&html);
            });
            feed.add_event_listener_with_callback("scroll", cb.as_ref().unchecked_ref())?;
            cb.forget();
        }

        if let Some(el) = doc.get_element_by_id("v8-input")
            && let Ok(textarea) = el.dyn_into::<HtmlTextAreaElement>()
        {
            let on_start = Closure::<dyn FnMut(CompositionEvent)>::new(move |_ev| {
                CONTROLLER.with(|c| c.borrow_mut().ime.on_composition_start());
            });
            textarea.add_event_listener_with_callback(
                "compositionstart",
                on_start.as_ref().unchecked_ref(),
            )?;
            on_start.forget();

            let on_update = Closure::<dyn FnMut(CompositionEvent)>::new(move |ev: CompositionEvent| {
                let data = ev.data().unwrap_or_default();
                CONTROLLER.with(|c| c.borrow_mut().ime.on_composition_update(data));
            });
            textarea.add_event_listener_with_callback(
                "compositionupdate",
                on_update.as_ref().unchecked_ref(),
            )?;
            on_update.forget();

            let on_end = Closure::<dyn FnMut(CompositionEvent)>::new(move |ev: CompositionEvent| {
                let data = ev.data().unwrap_or_default();
                let t = now_ms();
                CONTROLLER.with(|c| c.borrow_mut().ime.on_composition_end(data, t));
            });
            textarea.add_event_listener_with_callback(
                "compositionend",
                on_end.as_ref().unchecked_ref(),
            )?;
            on_end.forget();

            let d = Rc::clone(&doc_rc);
            let ta_clone = textarea.clone();
            let on_keydown = Closure::<dyn FnMut(KeyboardEvent)>::new(move |ev: KeyboardEvent| {
                if ev.key() == "Enter" {
                    let t = now_ms();
                    let submitted = CONTROLLER.with(|c| {
                        c.borrow_mut().handle_composer_enter(
                            &ta_clone.value(),
                            ev.is_composing(),
                            ev.key_code(),
                            ev.shift_key(),
                            t,
                        )
                    });
                    if submitted {
                        ev.prevent_default();
                        ta_clone.set_value("");
                        let _ = render_root(&d);
                    }
                }
            });
            textarea
                .add_event_listener_with_callback("keydown", on_keydown.as_ref().unchecked_ref())?;
            on_keydown.forget();
        }

        Ok(())
    }

    #[wasm_bindgen(start)]
    pub fn start() -> Result<(), JsValue> {
        let Some(window) = web_sys::window() else {
            return Ok(());
        };
        let Some(doc) = window.document() else {
            return Ok(());
        };

        sync_viewport(&window);
        if let Ok(hash) = window.location().hash()
            && !hash.is_empty()
        {
            CONTROLLER.with(|c| {
                let _ = c.borrow_mut().apply_deep_link(&hash);
            });
        }

        // Bind global visibilitychange -> immediate Observe frame wipe
        {
            let d = doc.clone();
            let cb = Closure::<dyn FnMut()>::new(move || {
                let visible = d.visibility_state() == VisibilityState::Visible;
                CONTROLLER.with(|c| c.borrow_mut().handle_visibility_change(visible));
                let _ = render_root(&d);
            });
            doc.add_event_listener_with_callback("visibilitychange", cb.as_ref().unchecked_ref())?;
            cb.forget();
        }

        // Bind window resize -> responsive layout update
        {
            let w = window.clone();
            let d = doc.clone();
            let cb = Closure::<dyn FnMut()>::new(move || {
                sync_viewport(&w);
                let _ = render_root(&d);
            });
            window.add_event_listener_with_callback("resize", cb.as_ref().unchecked_ref())?;
            cb.forget();
        }

        // Bind hashchange -> deep link navigation
        {
            let w = window.clone();
            let d = doc.clone();
            let cb = Closure::<dyn FnMut()>::new(move || {
                if let Ok(hash) = w.location().hash() {
                    CONTROLLER.with(|c| {
                        let _ = c.borrow_mut().apply_deep_link(&hash);
                    });
                    let _ = render_root(&d);
                }
            });
            window.add_event_listener_with_callback("hashchange", cb.as_ref().unchecked_ref())?;
            cb.forget();
        }

        render_root(&doc)?;
        Ok(())
    }

    #[wasm_bindgen]
    pub fn web_app_status_json() -> String {
        CONTROLLER.with(|c| c.borrow().status_json())
    }

    #[wasm_bindgen]
    pub fn web_app_cycle_theme() -> Result<String, JsValue> {
        CONTROLLER.with(|c| {
            c.borrow_mut().cycle_theme();
        });
        if let Some(doc) = web_sys::window().and_then(|w| w.document()) {
            render_root(&doc)?;
        }
        Ok(web_app_status_json())
    }

    #[wasm_bindgen]
    pub fn web_app_seed_10k() -> Result<String, JsValue> {
        CONTROLLER.with(|c| {
            let mut ctrl = c.borrow_mut();
            let _ = ctrl.dispatch(Action::SelectSpace {
                space_id: "dev".to_owned(),
            });
            ctrl.seed_synthetic_10k_messages("general");
        });
        if let Some(doc) = web_sys::window().and_then(|w| w.document()) {
            render_root(&doc)?;
        }
        Ok(web_app_status_json())
    }

    #[wasm_bindgen]
    pub fn web_app_apply_hash(hash: &str) -> Result<String, JsValue> {
        CONTROLLER.with(|c| {
            let _ = c.borrow_mut().apply_deep_link(hash);
        });
        if let Some(doc) = web_sys::window().and_then(|w| w.document()) {
            render_root(&doc)?;
        }
        Ok(web_app_status_json())
    }

    #[wasm_bindgen]
    pub fn web_app_cui_t18_status_json() -> String {
        CONTROLLER.with(|c| {
            serde_json::to_string(&c.borrow().cui_t18.status()).unwrap_or_else(|_| "{}".to_owned())
        })
    }
}
