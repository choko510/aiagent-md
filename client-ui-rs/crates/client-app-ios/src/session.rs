//! Core iOS session state machine bridging `client-core`, `client-view-model`,
//! `client-theme`, `client-ui-model`, and strict HTTPS / lifecycle security invariants.

use crate::shell_html::render_ios_shell_html;
use crate::transport_policy::{
    IOS_APP_SCHEME, IosKeychainContract, is_allowed_webview_navigation, validate_https_origin,
};
use client_core::{
    Action, AppState, AttachmentDraft, AttachmentUploadStatus, AuthMode, AuthStatus, Capabilities,
    ChannelSummary, Effect, ObserveFrameMeta, ObserveFreshness, PrimarySection, RightPanel,
    SecretString, SpaceSummary, reduce,
};
use client_theme::{builtin_dark, builtin_high_contrast, builtin_light, builtin_oled};
use client_ui_model::validate_surface_str;
use client_view_model::{
    ChannelDrawerEdge, LayoutFormFactor, MobileNavigationLayout, SpaceRailOrientation,
};
use serde::{Deserialize, Serialize};

/// Apple HIG minimum touch target size in points (`>= 44pt`).
pub const MIN_TOUCH_TARGET_PT: u32 = 44;

/// iOS safe area insets reported from UIKit / SwiftUI.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct SafeAreaInsets {
    pub top_pt: u32,
    pub bottom_pt: u32,
    pub left_pt: u32,
    pub right_pt: u32,
}

/// Supported built-in iOS theme presets.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum IosThemePreset {
    #[default]
    Dark,
    Light,
    Oled,
    HighContrast,
}

/// JSON-serialized action envelope dispatched from Swift/WKWebView into Rust via `aiagent_ios_dispatch_json`.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum IosAction {
    GetState,
    LoginSucceeded {
        principal_label: Option<String>,
        account_id: String,
        tenant_id: Option<String>,
        workspace_id: String,
        revocation_epoch: u64,
    },
    LogoutAndPurge {
        reason: Option<String>,
    },
    AcknowledgeReauth,
    OpenHome,
    SelectSpace {
        space_id: String,
    },
    SelectChannel {
        space_id: String,
        channel_id: String,
    },
    ToggleChannelDrawer,
    SetChannelDrawer {
        open: bool,
    },
    OpenSection {
        section: PrimarySection,
    },
    OpenRightPanel {
        panel: RightPanel,
    },
    CloseRightPanel,
    UpdateDraft {
        text: String,
    },
    ImeCompositionStart,
    ImeCompositionEnd {
        now_ms: u64,
    },
    SubmitDraft {
        logical_op_id: String,
        now_ms: u64,
        text: Option<String>,
    },
    AttachFile {
        local_id: String,
        filename: String,
        mime_type: String,
        size_bytes: u64,
    },
    SetTheme {
        preset: IosThemePreset,
    },
    SetSafeAreaInsets {
        top_pt: u32,
        bottom_pt: u32,
        left_pt: u32,
        right_pt: u32,
    },
    ConnectStreams {
        connect_sse: bool,
        connect_observe_ws: bool,
    },
    EnableObserveDevOverride {
        task_id: String,
        session_id: String,
        subscription_id: String,
        revocation_epoch: u64,
    },
    IngestObserveFrame {
        task_id: String,
        revocation_epoch: u64,
        meta: ObserveFrameMeta,
        frame_bytes: Vec<u8>,
    },
    ValidateNavigationUrl {
        url: String,
    },
    ValidateSurfaceJson {
        surface_json: String,
    },
    SeedDemoWorkspace,
}

/// Security and UX invariants exposed in every snapshot for automated verification.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct IosSecurityInvariants {
    pub https_only: bool,
    pub observe_hard_off_default: bool,
    pub observe_production_hard_off: bool,
    pub observe_read_only: bool,
    pub observe_has_frame: bool,
    pub observe_frame_bytes_len: usize,
    pub min_touch_target_pt: u32,
    pub space_rail_orientation: SpaceRailOrientation,
    pub channel_drawer_edge: ChannelDrawerEdge,
    pub app_scheme: String,
    pub keychain: IosKeychainContract,
}

/// Serializable state snapshot returned to Swift after any dispatch.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct IosSessionSnapshot {
    pub base_url: String,
    pub form_factor: LayoutFormFactor,
    pub auth_status: AuthStatus,
    pub active_space_id: Option<String>,
    pub active_channel_id: Option<String>,
    pub mobile_layout: MobileNavigationLayout,
    pub safe_area_insets: SafeAreaInsets,
    pub draft_text: String,
    pub ime_composing: bool,
    pub attachments_count: usize,
    pub sse_connected: bool,
    pub observe_ws_connected: bool,
    pub observe_freshness: ObserveFreshness,
    pub reauth_required: bool,
    pub pending_reauth_on_resume: bool,
    pub observe_wipe_count: u64,
    pub active_theme_id: String,
    pub security_invariants: IosSecurityInvariants,
}

/// Response returned from `aiagent_ios_dispatch_json`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct IosDispatchResponse {
    pub ok: bool,
    pub error: Option<String>,
    pub navigation_allowed: Option<bool>,
    pub surface_valid: Option<bool>,
    pub effect_count: usize,
    pub state: IosSessionSnapshot,
}

/// Lifecycle transition report returned from `aiagent_ios_on_background` and `aiagent_ios_on_resume`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct IosLifecycleReport {
    pub event: String,
    pub sse_connected: bool,
    pub observe_ws_connected: bool,
    pub observe_frame_wiped: bool,
    pub observe_frame_bytes_len: usize,
    pub observe_production_hard_off: bool,
    pub reauth_required: bool,
    pub pending_reauth_on_resume: bool,
    pub observe_wipe_count: u64,
}

/// Complete iOS application session owned behind the opaque C-FFI handle.
#[derive(Debug)]
pub struct IosSession {
    pub base_url: String,
    pub app: AppState,
    pub mobile_layout: MobileNavigationLayout,
    pub safe_area_insets: SafeAreaInsets,
    pub sse_connected: bool,
    pub observe_ws_connected: bool,
    pub reauth_required: bool,
    pub pending_reauth_on_resume: bool,
    pub observe_wipe_count: u64,
    pub keychain_contract: IosKeychainContract,
}

impl IosSession {
    /// Creates a new iOS session, enforcing strict HTTPS-only `base_url` validation
    /// and fail-closed defaults (Observe hard-off, Discord left vertical Space rail,
    /// left channel drawer, >= 44pt touch targets).
    pub fn new(base_url: &str) -> Result<Self, String> {
        let normalized_origin = validate_https_origin(base_url)?;
        let mut app = AppState::default();
        // Enforce production hard-off default explicitly.
        app.browser_observe.production_hard_off = true;
        app.browser_observe.wipe();

        let mobile_layout = MobileNavigationLayout {
            space_rail_orientation: SpaceRailOrientation::LeftVertical,
            space_rail_visible: true,
            channel_drawer_open: false,
            channel_drawer_edge: ChannelDrawerEdge::Left,
            right_panel_sheet_open: false,
        };

        Ok(Self {
            base_url: normalized_origin,
            app,
            mobile_layout,
            safe_area_insets: SafeAreaInsets::default(),
            sse_connected: false,
            observe_ws_connected: false,
            reauth_required: false,
            pending_reauth_on_resume: false,
            observe_wipe_count: 0,
            keychain_contract: IosKeychainContract::default(),
        })
    }

    /// Returns the currently selected Space ID, if the active section is a Space.
    #[must_use]
    pub fn active_space_id(&self) -> Option<String> {
        match &self.app.navigation.section {
            PrimarySection::Space { space_id, .. } => Some(space_id.clone()),
            _ => None,
        }
    }

    /// Captures a serializable snapshot of the current session and security invariants.
    #[must_use]
    pub fn snapshot(&self) -> IosSessionSnapshot {
        IosSessionSnapshot {
            base_url: self.base_url.clone(),
            form_factor: LayoutFormFactor::Mobile,
            auth_status: self.app.session.status.clone(),
            active_space_id: self.active_space_id(),
            active_channel_id: self.app.navigation.active_channel_id().map(str::to_owned),
            mobile_layout: self.mobile_layout.clone(),
            safe_area_insets: self.safe_area_insets,
            draft_text: self.app.chat.draft_text.clone(),
            ime_composing: self.app.chat.ime_guard.is_composing,
            attachments_count: self.app.chat.attachments.len(),
            sse_connected: self.sse_connected,
            observe_ws_connected: self.observe_ws_connected,
            observe_freshness: self.app.browser_observe.freshness,
            reauth_required: self.reauth_required,
            pending_reauth_on_resume: self.pending_reauth_on_resume,
            observe_wipe_count: self.observe_wipe_count,
            active_theme_id: self.app.active_theme.id.clone(),
            security_invariants: IosSecurityInvariants {
                https_only: self.base_url.starts_with("https://"),
                observe_hard_off_default: true,
                observe_production_hard_off: self.app.browser_observe.production_hard_off,
                observe_read_only: self.app.browser_observe.is_read_only(),
                observe_has_frame: self.app.browser_observe.has_frame(),
                observe_frame_bytes_len: self.app.browser_observe.frame_bytes().len(),
                min_touch_target_pt: MIN_TOUCH_TARGET_PT,
                space_rail_orientation: self.mobile_layout.space_rail_orientation,
                channel_drawer_edge: self.mobile_layout.channel_drawer_edge,
                app_scheme: IOS_APP_SCHEME.to_string(),
                keychain: self.keychain_contract.clone(),
            },
        }
    }

    /// Renders the zero-React Rust-authored HTML shell for `aiagent-app://`.
    #[must_use]
    pub fn render_shell_html(&self) -> String {
        render_ios_shell_html(self)
    }

    /// Handles iOS `.background` lifecycle transition:
    /// - Disconnects SSE and Observe WebSocket immediately
    /// - Immediately wipes Observe frame/texture buffer and metadata
    /// - Requires re-authorization upon next `.active` resume
    pub fn on_background(&mut self) -> IosLifecycleReport {
        let _ = reduce(&mut self.app, Action::AppBackgrounded);
        let _ = reduce(&mut self.app, Action::AppVisibilityChanged { visible: false });

        self.sse_connected = false;
        self.observe_ws_connected = false;
        self.app.browser_observe.wipe();
        self.app.browser_observe.freshness = ObserveFreshness::Disconnected;
        self.observe_wipe_count = self.observe_wipe_count.saturating_add(1);
        self.pending_reauth_on_resume = true;
        self.reauth_required = true;

        IosLifecycleReport {
            event: "background".to_string(),
            sse_connected: self.sse_connected,
            observe_ws_connected: self.observe_ws_connected,
            observe_frame_wiped: !self.app.browser_observe.has_frame()
                && self.app.browser_observe.frame_bytes().is_empty(),
            observe_frame_bytes_len: self.app.browser_observe.frame_bytes().len(),
            observe_production_hard_off: self.app.browser_observe.production_hard_off,
            reauth_required: self.reauth_required,
            pending_reauth_on_resume: self.pending_reauth_on_resume,
            observe_wipe_count: self.observe_wipe_count,
        }
    }

    /// Handles iOS `.active` resume lifecycle transition:
    /// - Marks surface visible in `client-core`
    /// - Keeps SSE and Observe WS disconnected fail-closed until re-authorization completes
    /// - Requires re-authorization (`reauth_required = true`)
    pub fn on_resume(&mut self) -> IosLifecycleReport {
        let _ = reduce(&mut self.app, Action::AppVisibilityChanged { visible: true });

        // Fail-closed: streams remain disconnected and re-authorization is required on resume.
        self.sse_connected = false;
        self.observe_ws_connected = false;
        self.reauth_required = true;

        IosLifecycleReport {
            event: "resume".to_string(),
            sse_connected: self.sse_connected,
            observe_ws_connected: self.observe_ws_connected,
            observe_frame_wiped: !self.app.browser_observe.has_frame()
                && self.app.browser_observe.frame_bytes().is_empty(),
            observe_frame_bytes_len: self.app.browser_observe.frame_bytes().len(),
            observe_production_hard_off: self.app.browser_observe.production_hard_off,
            reauth_required: self.reauth_required,
            pending_reauth_on_resume: self.pending_reauth_on_resume,
            observe_wipe_count: self.observe_wipe_count,
        }
    }

    /// Dispatches a JSON-encoded [`IosAction`] and returns a structured [`IosDispatchResponse`].
    pub fn dispatch_json(&mut self, action_json: &str) -> IosDispatchResponse {
        let action: IosAction = match serde_json::from_str(action_json) {
            Ok(parsed) => parsed,
            Err(err) => {
                return IosDispatchResponse {
                    ok: false,
                    error: Some(format!("invalid action JSON: {err}")),
                    navigation_allowed: None,
                    surface_valid: None,
                    effect_count: 0,
                    state: self.snapshot(),
                };
            }
        };

        let mut effects: Vec<Effect> = Vec::new();
        let mut navigation_allowed: Option<bool> = None;
        let mut surface_valid: Option<bool> = None;
        let mut error: Option<String> = None;

        match action {
            IosAction::GetState => {}
            IosAction::LoginSucceeded {
                principal_label,
                account_id,
                tenant_id,
                workspace_id,
                revocation_epoch,
            } => {
                effects = reduce(
                    &mut self.app,
                    Action::LoginSucceeded {
                        auth_mode: AuthMode::BearerToken,
                        principal_label,
                        account_id,
                        tenant_id,
                        workspace_id,
                        revocation_epoch,
                        capabilities: Capabilities::default(),
                        csrf_token: Some(SecretString::new("ios-keychain-bound")),
                        expires_at_ms: None,
                    },
                );
                self.reauth_required = false;
                self.pending_reauth_on_resume = false;
            }
            IosAction::LogoutAndPurge { reason } => {
                effects = reduce(&mut self.app, Action::LogoutAndPurge { reason });
                self.sse_connected = false;
                self.observe_ws_connected = false;
                self.reauth_required = true;
                self.pending_reauth_on_resume = true;
                self.app.browser_observe.wipe();
                self.observe_wipe_count = self.observe_wipe_count.saturating_add(1);
            }
            IosAction::AcknowledgeReauth => {
                self.reauth_required = false;
                self.pending_reauth_on_resume = false;
            }
            IosAction::OpenHome => {
                effects = reduce(&mut self.app, Action::OpenHome);
                self.mobile_layout.channel_drawer_open = false;
            }
            IosAction::SelectSpace { space_id } => {
                effects = reduce(&mut self.app, Action::SelectSpace { space_id });
                self.mobile_layout.space_rail_orientation = SpaceRailOrientation::LeftVertical;
                self.mobile_layout.channel_drawer_edge = ChannelDrawerEdge::Left;
                self.mobile_layout.channel_drawer_open = true;
            }
            IosAction::SelectChannel {
                space_id,
                channel_id,
            } => {
                effects = reduce(
                    &mut self.app,
                    Action::SelectChannel {
                        space_id,
                        channel_id,
                    },
                );
                self.mobile_layout.channel_drawer_open = false;
            }
            IosAction::ToggleChannelDrawer => {
                self.mobile_layout.channel_drawer_open = !self.mobile_layout.channel_drawer_open;
            }
            IosAction::SetChannelDrawer { open } => {
                self.mobile_layout.channel_drawer_open = open;
            }
            IosAction::OpenSection { section } => {
                effects = reduce(&mut self.app, Action::OpenSection { section });
            }
            IosAction::OpenRightPanel { panel } => {
                effects = reduce(&mut self.app, Action::OpenRightPanel { panel });
                self.mobile_layout.right_panel_sheet_open = true;
            }
            IosAction::CloseRightPanel => {
                effects = reduce(&mut self.app, Action::CloseRightPanel);
                self.mobile_layout.right_panel_sheet_open = false;
            }
            IosAction::UpdateDraft { text } => {
                effects = reduce(&mut self.app, Action::UpdateDraft { text });
            }
            IosAction::ImeCompositionStart => {
                effects = reduce(&mut self.app, Action::ImeCompositionStart);
            }
            IosAction::ImeCompositionEnd { now_ms } => {
                effects = reduce(&mut self.app, Action::ImeCompositionEnd { now_ms });
            }
            IosAction::SubmitDraft {
                logical_op_id,
                now_ms,
                text,
            } => {
                if let Some(t) = text {
                    let _ = reduce(&mut self.app, Action::UpdateDraft { text: t });
                }
                effects = reduce(
                    &mut self.app,
                    Action::SubmitDraft {
                        logical_op_id,
                        now_ms,
                    },
                );
            }
            IosAction::AttachFile {
                local_id,
                filename,
                mime_type,
                size_bytes,
            } => {
                let draft = AttachmentDraft {
                    local_id,
                    file_name: filename,
                    media_type: mime_type,
                    byte_length: size_bytes,
                    sha256: None,
                    upload_id: None,
                    artifact_id: None,
                    progress_bytes: 0,
                    status: AttachmentUploadStatus::Pending,
                    preview_object_url: None,
                };
                effects = reduce(&mut self.app, Action::AddAttachmentDraft { draft });
            }
            IosAction::SetTheme { preset } => {
                self.app.active_theme = match preset {
                    IosThemePreset::Dark => builtin_dark(),
                    IosThemePreset::Light => builtin_light(),
                    IosThemePreset::Oled => builtin_oled(),
                    IosThemePreset::HighContrast => builtin_high_contrast(),
                };
            }
            IosAction::SetSafeAreaInsets {
                top_pt,
                bottom_pt,
                left_pt,
                right_pt,
            } => {
                self.safe_area_insets = SafeAreaInsets {
                    top_pt,
                    bottom_pt,
                    left_pt,
                    right_pt,
                };
            }
            IosAction::ConnectStreams {
                connect_sse,
                connect_observe_ws,
            } => {
                if self.reauth_required {
                    error = Some(
                        "cannot connect streams while re-authorization is required".to_string(),
                    );
                } else {
                    if connect_sse {
                        self.sse_connected = true;
                    }
                    if connect_observe_ws {
                        if self.app.browser_observe.production_hard_off {
                            error = Some(
                                "browser observation is hard-off by default in production"
                                    .to_string(),
                            );
                            self.observe_ws_connected = false;
                        } else {
                            self.observe_ws_connected = true;
                        }
                    }
                }
            }
            IosAction::EnableObserveDevOverride {
                task_id,
                session_id,
                subscription_id,
                revocation_epoch,
            } => {
                #[cfg(debug_assertions)]
                {
                    self.app.browser_observe.production_hard_off = false;
                    self.app.browser_observe.bind_scope(
                        task_id,
                        session_id,
                        subscription_id,
                        revocation_epoch,
                    );
                }
                #[cfg(not(debug_assertions))]
                {
                    let _ = (task_id, session_id, subscription_id, revocation_epoch);
                    return IosDispatchResponse {
                        ok: false,
                        error: Some("Observe dev override is disabled in release builds (production hard-off enforced)".to_string()),
                        navigation_allowed: None,
                        surface_valid: None,
                        effect_count: 0,
                        state: self.snapshot(),
                    };
                }
            }
            IosAction::IngestObserveFrame {
                task_id,
                revocation_epoch,
                meta,
                frame_bytes,
            } => {
                let session_epoch = self.app.session.scope.session_epoch;
                effects = reduce(
                    &mut self.app,
                    Action::BrowserObserveFrameReceived {
                        session_epoch,
                        task_id,
                        revocation_epoch,
                        meta,
                        bytes: frame_bytes,
                    },
                );
            }
            IosAction::ValidateNavigationUrl { url } => {
                navigation_allowed = Some(is_allowed_webview_navigation(&url));
            }
            IosAction::ValidateSurfaceJson { surface_json } => {
                let res = validate_surface_str(&surface_json);
                surface_valid = Some(res.valid);
                if !res.valid {
                    error = Some(format!(
                        "surface rejected: {:?} ({})",
                        res.reject_code,
                        res.message.unwrap_or_default()
                    ));
                }
            }
            IosAction::SeedDemoWorkspace => {
                self.app.navigation.spaces = vec![
                    SpaceSummary {
                        space_id: "space-core".to_string(),
                        name: "Core".to_string(),
                        default_channel_id: Some("ch-general".to_string()),
                        pinned: true,
                        archived: false,
                    },
                    SpaceSummary {
                        space_id: "space-ops".to_string(),
                        name: "Ops".to_string(),
                        default_channel_id: Some("ch-releases".to_string()),
                        pinned: false,
                        archived: false,
                    },
                ];
                self.app.navigation.channels_by_space.insert(
                    "space-core".to_string(),
                    vec![ChannelSummary {
                        channel_id: "ch-general".to_string(),
                        space_id: "space-core".to_string(),
                        name: "general".to_string(),
                        topic: Some("Core discussion".to_string()),
                        unread_count: 0,
                        pinned: true,
                        archived: false,
                    }],
                );
                self.app.navigation.channels_by_space.insert(
                    "space-ops".to_string(),
                    vec![ChannelSummary {
                        channel_id: "ch-releases".to_string(),
                        space_id: "space-ops".to_string(),
                        name: "releases".to_string(),
                        topic: Some("Release status".to_string()),
                        unread_count: 0,
                        pinned: false,
                        archived: false,
                    }],
                );
                self.app.navigation.section = PrimarySection::Space {
                    space_id: "space-core".to_string(),
                    channel_id: Some("ch-general".to_string()),
                };
            }
        }

        IosDispatchResponse {
            ok: error.is_none(),
            error,
            navigation_allowed,
            surface_valid,
            effect_count: effects.len(),
            state: self.snapshot(),
        }
    }
}
