//! Android Rust-first shared core and JNI bridge (`client-app-android`).
//!
//! Directly shares `client-core`, `client-view-model`, `client-theme`, `client-ui-model`,
//! and `client-transport` with zero React WebView wrapping.
//!
//! Enforced Mobile UX & Security Invariants:
//! - Discord-style left vertical Space rail + left-edge channel drawer (top horizontal server rail forbidden)
//! - Touch target floor `>= 48dp` (`MIN_TOUCH_TARGET_DP = 48`)
//! - `onBackground()`: immediately cancels real SSE (`AtomicBool`), disconnects Observe WS, and zeroizes/wipes Observe frames
//! - `onResume()`: enforces `requires_reauth = true` until real `GET /v1/auth/session` 200 OK verification completes
//! - Observe is default hard-off in production (`production_hard_off = true`)
//! - HTTPS-only transport origin validation (`ProductOrigin::parse`, plaintext HTTP forbidden in release)

pub mod jni_bridge;
pub mod render;
pub mod worker;

use crate::worker::{AndroidTransportWorker, WorkerCommand, WorkerEvent};
use client_core::{
    Action, AppState, ApprovalStatus, AuthStatus, Effect, ObserveFreshness, PrimarySection,
    RightPanel, SecretString, TakeoverTrustedState, reduce,
};
use client_theme::{ThemeSnapshot, builtin_dark, builtin_light, parse_and_validate_theme};
use client_transport::{
    AndroidKeystoreAdapter, AndroidKeystorePolicy, DurableSseState, OriginPolicy, ProductOrigin,
    SseReconnectPolicy, TransportError,
};
use client_ui_model::validate_surface_str;
use client_view_model::{
    BrowserTakeoverBanner, BrowserTakeoverState, ChannelDrawerEdge, EmergencyStopControl,
    ImeCompositionGuard, MobileNavigationLayout, SpaceRailOrientation, TrustedApprovalBanner,
    TrustedAuthStatus, TrustedShellViewModel,
};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock};

/// Minimum Android Material / accessibility touch target size in density-independent pixels (dp).
pub const MIN_TOUCH_TARGET_DP: u32 = 48;

/// Local bundled asset origin served by `WebViewAssetLoader`.
pub const ANDROID_LOCAL_ASSET_ORIGIN: &str = "https://appassets.androidplatform.net/assets/";

/// Built-in theme presets supported on Android.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum AndroidThemePreset {
    #[default]
    Dark,
    Light,
}

impl AndroidThemePreset {
    #[must_use]
    pub const fn id(self) -> &'static str {
        match self {
            Self::Dark => "dark",
            Self::Light => "light",
        }
    }

    #[must_use]
    pub const fn label(self) -> &'static str {
        match self {
            Self::Dark => "Dark",
            Self::Light => "Light",
        }
    }

    #[must_use]
    pub const fn next(self) -> Self {
        match self {
            Self::Dark => Self::Light,
            Self::Light => Self::Dark,
        }
    }

    #[must_use]
    pub fn to_snapshot(self) -> ThemeSnapshot {
        match self {
            Self::Dark => builtin_dark(),
            Self::Light => builtin_light(),
        }
    }
}

/// Mobile layout contract exported to Kotlin/WebView and verified by tests.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AndroidMobileLayoutContract {
    pub space_rail_orientation: SpaceRailOrientation,
    pub space_rail_visible: bool,
    pub channel_drawer_edge: ChannelDrawerEdge,
    pub channel_drawer_open: bool,
    pub right_panel_sheet_open: bool,
    pub min_touch_target_dp: u32,
}

impl AndroidMobileLayoutContract {
    #[must_use]
    pub fn from_mobile_nav(nav: MobileNavigationLayout) -> Self {
        Self {
            // Invariant: Discord-style left vertical Space rail is mandatory.
            space_rail_orientation: SpaceRailOrientation::LeftVertical,
            space_rail_visible: nav.space_rail_visible,
            channel_drawer_edge: ChannelDrawerEdge::Left,
            channel_drawer_open: nav.channel_drawer_open,
            right_panel_sheet_open: nav.right_panel_sheet_open,
            min_touch_target_dp: MIN_TOUCH_TARGET_DP,
        }
    }
}

/// JSON command dispatched from Kotlin / WebView JS bridge into Rust core.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum AndroidCommand {
    OpenHome,
    SelectSpace {
        space_id: String,
    },
    SelectChannel {
        space_id: String,
        channel_id: String,
    },
    ToggleChannelDrawer,
    CloseChannelDrawer,
    CycleTheme,
    SetThemeJson {
        theme_json: String,
    },
    UpdateDraft {
        text: String,
    },
    SubmitDraft {
        text: String,
        now_ms: u64,
    },
    CompositionStart,
    CompositionEnd {
        now_ms: u64,
    },
    BackPressed,
    SetBackendOrigin {
        origin_url: String,
    },
    /// Authenticates via real backend `POST /v1/auth/session`.
    LoginWithToken {
        token: String,
    },
    /// Verifies Keystore-stored credentials against real backend `GET /v1/auth/session`.
    VerifySessionWithServer {
        #[serde(default)]
        bearer_token: Option<String>,
        #[serde(default)]
        session_cookie: Option<String>,
        #[serde(default)]
        csrf_token: Option<String>,
    },
    /// Loads Spaces, Channels, Personal Chats, and Activity from real backend endpoints.
    LoadWorkspace,
    /// Fetches channel message page from real backend `GET /v1/ui/channels/{id}/messages`.
    FetchMessages {
        channel_id: String,
        #[serde(default)]
        before: Option<String>,
        #[serde(default)]
        after: Option<String>,
    },
    /// Submits an approval decision to real backend `POST /v1/approvals/{id}/decision`.
    SubmitApprovalDecision {
        approval_id: String,
        approved: bool,
        now_ms: u64,
    },
    /// Deprecated/forbidden local-only auth command (always rejected fail-closed).
    AuthenticateSession {
        principal: String,
        account_id: String,
        workspace_id: String,
        csrf_token: Option<String>,
    },
    /// Deprecated/forbidden local-only reauth command (always rejected fail-closed).
    ReauthorizeSession {
        principal: String,
    },
    ConnectStreams,
    OpenObservePanel {
        session_id: String,
        task_id: String,
    },
    CloseRightPanel,
    ValidateSurface {
        surface_json: String,
    },
    AttachFileMetadata {
        file_name: String,
        mime_type: String,
        byte_size: u64,
    },
    Logout,
}

/// Lifecycle transition report returned by `nativeOnLifecycleBackground` / `nativeOnLifecycleResume`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AndroidLifecycleReport {
    pub phase: String,
    pub sse_connected: bool,
    pub observe_ws_connected: bool,
    pub observe_frame_wiped: bool,
    pub observe_has_frame: bool,
    pub observe_freshness: ObserveFreshness,
    pub requires_reauth: bool,
}

/// Serializable status snapshot for diagnostics and host/JNI assertions.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AndroidStatusSnapshot {
    pub theme_id: String,
    pub theme_preset: AndroidThemePreset,
    pub section: PrimarySection,
    pub auth_status: AuthStatus,
    pub active_space_id: Option<String>,
    pub active_channel_id: Option<String>,
    pub layout: AndroidMobileLayoutContract,
    pub message_count: usize,
    pub spaces_count: usize,
    pub sse_connected: bool,
    pub observe_ws_connected: bool,
    pub observe_hard_off: bool,
    pub observe_freshness: ObserveFreshness,
    pub observe_has_frame: bool,
    pub requires_reauth: bool,
    pub https_only_enforced: bool,
    pub backend_origin: Option<String>,
    pub keystore_backup_excluded: bool,
}

/// Dispatch response JSON returned by `nativeDispatchJson`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AndroidDispatchResponse {
    pub ok: bool,
    pub consumed: bool,
    pub error: Option<String>,
    pub effect_count: usize,
    pub status: AndroidStatusSnapshot,
}

/// Summary of an asynchronous backend event processed by `poll_events`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AndroidPolledEventSummary {
    pub kind: String,
    pub detail: Option<String>,
}

/// JSON response returned by `nativePollEventsJson`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AndroidPollEventsResponse {
    pub ok: bool,
    pub event_count: usize,
    pub events: Vec<AndroidPolledEventSummary>,
    pub status: AndroidStatusSnapshot,
}

/// Per-Activity Android session owning shared `client-core` state, background transport worker,
/// and fail-closed security guards.
#[derive(Debug)]
pub struct AndroidAppSession {
    pub state: AppState,
    pub theme_preset: AndroidThemePreset,
    pub channel_drawer_open: bool,
    pub ime_guard: ImeCompositionGuard,
    pub sse_state: DurableSseState,
    pub sse_connected: bool,
    pub observe_ws_connected: bool,
    pub requires_reauth: bool,
    pub backend_origin: Option<ProductOrigin>,
    pub keystore_policy: AndroidKeystorePolicy,
    pub attached_files: Vec<String>,
    sse_cancel_flag: Arc<AtomicBool>,
    worker: AndroidTransportWorker,
}

impl Default for AndroidAppSession {
    fn default() -> Self {
        Self::new()
    }
}

impl AndroidAppSession {
    /// Creates a new Android session with fail-closed security defaults and a live background worker.
    #[must_use]
    pub fn new() -> Self {
        let mut state = AppState::default();
        // Fail-closed defaults: Observe production hard-off, Studio WASM disabled.
        state.browser_observe.production_hard_off = true;
        state.studio.wasm_enabled = false;

        Self {
            state,
            theme_preset: AndroidThemePreset::Dark,
            channel_drawer_open: false,
            ime_guard: ImeCompositionGuard::default(),
            sse_state: DurableSseState::new(0, SseReconnectPolicy::default()),
            sse_connected: false,
            observe_ws_connected: false,
            requires_reauth: false,
            backend_origin: None,
            keystore_policy: AndroidKeystorePolicy::default(),
            attached_files: Vec::new(),
            sse_cancel_flag: Arc::new(AtomicBool::new(false)),
            worker: AndroidTransportWorker::spawn(),
        }
    }

    /// Returns the currently active Space ID, if the navigation section is a Space.
    #[must_use]
    pub fn active_space_id(&self) -> Option<String> {
        match &self.state.navigation.section {
            PrimarySection::Space { space_id, .. } => Some(space_id.clone()),
            _ => None,
        }
    }

    /// Returns the mobile layout contract enforcing Discord-style left vertical Space rail and `>= 48dp` targets.
    #[must_use]
    pub fn mobile_layout(&self) -> AndroidMobileLayoutContract {
        let nav = MobileNavigationLayout {
            space_rail_orientation: SpaceRailOrientation::LeftVertical,
            space_rail_visible: true,
            channel_drawer_open: self.channel_drawer_open,
            channel_drawer_edge: ChannelDrawerEdge::Left,
            right_panel_sheet_open: !matches!(self.state.navigation.right_panel, RightPanel::Closed),
        };
        AndroidMobileLayoutContract::from_mobile_nav(nav)
    }

    /// Builds the non-overridable [`TrustedShellViewModel`].
    #[must_use]
    pub fn trusted_shell_view_model(&self) -> TrustedShellViewModel {
        let auth_status = match &self.state.session.status {
            AuthStatus::Authenticated if !self.requires_reauth => {
                TrustedAuthStatus::Authenticated {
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
                    workspace_id: self
                        .state
                        .session
                        .scope
                        .workspace_id
                        .clone()
                        .unwrap_or_else(|| "ws-default".to_owned()),
                }
            }
            AuthStatus::NeedsReauth { reason } => TrustedAuthStatus::NeedsReauth {
                reason: reason.clone(),
            },
            _ if self.requires_reauth => TrustedAuthStatus::NeedsReauth {
                reason: "android_resume_reauth_required".to_owned(),
            },
            _ => TrustedAuthStatus::SignedOut,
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

    /// Dispatches a `client_core::Action` through the shared pure reducer.
    pub fn dispatch_core(&mut self, action: Action) -> Vec<Effect> {
        let effects = reduce(&mut self.state, action);
        // Re-assert fail-closed Studio WASM invariant.
        self.state.studio.wasm_enabled = false;
        self.state.session.capabilities.wasm_guest_enabled = false;
        effects
    }

    fn cancel_active_sse_stream(&mut self) {
        self.sse_cancel_flag.store(true, Ordering::SeqCst);
        self.sse_state.cancel();
        self.sse_connected = false;
    }

    /// Handles Android `Activity.onStop()` / background transition:
    /// - Sets `AtomicBool` SSE cancel flag to interrupt the real SSE reader immediately
    /// - Disconnects SSE and Observe WebSocket immediately
    /// - Zeroizes and wipes Observe frame/texture buffer immediately
    pub fn on_background(&mut self) -> AndroidLifecycleReport {
        self.cancel_active_sse_stream();
        self.observe_ws_connected = false;
        self.state.browser_observe.on_app_backgrounded();
        self.state.browser_observe.freshness = ObserveFreshness::Disconnected;
        let _ = self.dispatch_core(Action::AppBackgrounded);

        AndroidLifecycleReport {
            phase: "background".to_owned(),
            sse_connected: self.sse_connected,
            observe_ws_connected: self.observe_ws_connected,
            observe_frame_wiped: !self.state.browser_observe.has_frame(),
            observe_has_frame: self.state.browser_observe.has_frame(),
            observe_freshness: self.state.browser_observe.freshness,
            requires_reauth: self.requires_reauth,
        }
    }

    /// Handles Android `Activity.onResume()` / foreground transition:
    /// - Enforces `requires_reauth = true` until real server `GET /v1/auth/session` 200 OK completes
    /// - Keeps SSE and Observe WS disconnected fail-closed until re-authorization succeeds
    pub fn on_resume(&mut self) -> AndroidLifecycleReport {
        self.requires_reauth = true;
        self.cancel_active_sse_stream();
        self.observe_ws_connected = false;
        if matches!(self.state.session.status, AuthStatus::Authenticated) {
            self.state.session.status = AuthStatus::NeedsReauth {
                reason: "android_resume_reauth_required".to_owned(),
            };
        }
        let _ = self.dispatch_core(Action::AppVisibilityChanged { visible: true });

        AndroidLifecycleReport {
            phase: "resume".to_owned(),
            sse_connected: self.sse_connected,
            observe_ws_connected: self.observe_ws_connected,
            observe_frame_wiped: !self.state.browser_observe.has_frame(),
            observe_has_frame: self.state.browser_observe.has_frame(),
            observe_freshness: self.state.browser_observe.freshness,
            requires_reauth: self.requires_reauth,
        }
    }

    fn is_authenticated_and_ready(&self) -> bool {
        !self.requires_reauth
            && matches!(self.state.session.status, AuthStatus::Authenticated)
            && self.backend_origin.is_some()
    }

    fn execute_effects(&mut self, effects: &[Effect], now_ms: u64) {
        for effect in effects {
            match effect {
                Effect::CloseSseStream => {
                    self.cancel_active_sse_stream();
                }
                Effect::CloseBrowserObserveSocket => {
                    self.observe_ws_connected = false;
                    self.state.browser_observe.wipe();
                }
                Effect::FetchChannelMessages {
                    session_epoch,
                    channel_id,
                    before,
                    after,
                    ..
                } => {
                    if self.is_authenticated_and_ready() {
                        let _ = self.worker.send(WorkerCommand::FetchMessages {
                            session_epoch: *session_epoch,
                            channel_id: channel_id.clone(),
                            before: before.clone(),
                            after: after.clone(),
                        });
                    }
                }
                Effect::PostMessage {
                    session_epoch,
                    channel_id,
                    content,
                    model,
                    artifact_ids,
                    idempotency_key,
                    logical_op_id,
                    ..
                }
                | Effect::CreatePersonalChatAndPostMessage {
                    session_epoch,
                    channel_id,
                    content,
                    model,
                    artifact_ids,
                    idempotency_key,
                    logical_op_id,
                    ..
                } => {
                    if self.is_authenticated_and_ready() {
                        let _ = self.worker.send(WorkerCommand::SendMessage {
                            session_epoch: *session_epoch,
                            channel_id: channel_id.clone(),
                            content: content.clone(),
                            model: model.clone(),
                            artifact_ids: artifact_ids.clone(),
                            idempotency_key: idempotency_key.clone(),
                            logical_op_id: logical_op_id.clone(),
                        });
                    }
                }
                Effect::ConnectSseStream {
                    session_epoch,
                    channel_id,
                    last_event_id,
                } => {
                    if self.is_authenticated_and_ready() {
                        self.start_real_sse_stream(
                            *session_epoch,
                            channel_id.clone(),
                            last_event_id.clone(),
                        );
                    }
                }
                Effect::PostApprovalDecision {
                    session_epoch,
                    approval_id,
                    decision,
                    request_sha256,
                    record_version,
                    goal_revision,
                    idempotency_key,
                    logical_op_id,
                } => {
                    if self.is_authenticated_and_ready() {
                        let _ = self.worker.send(WorkerCommand::SubmitApprovalDecision {
                            session_epoch: *session_epoch,
                            approval_id: approval_id.clone(),
                            decision: decision.clone(),
                            request_sha256: request_sha256.clone(),
                            record_version: *record_version,
                            goal_revision: *goal_revision,
                            idempotency_key: idempotency_key.clone(),
                            logical_op_id: logical_op_id.clone(),
                            now_ms,
                        });
                    }
                }
                Effect::ReloadFullSnapshot { session_epoch, .. }
                    if self.is_authenticated_and_ready() =>
                {
                    let _ = self.worker.send(WorkerCommand::LoadWorkspace {
                        session_epoch: *session_epoch,
                    });
                }
                _ => {}
            }
        }
    }

    fn start_real_sse_stream(
        &mut self,
        session_epoch: u64,
        channel_id: String,
        last_event_id: Option<String>,
    ) {
        self.cancel_active_sse_stream();
        let cancel_flag = Arc::new(AtomicBool::new(false));
        self.sse_cancel_flag = Arc::clone(&cancel_flag);
        self.sse_state = DurableSseState::new(
            self.state.session.scope.revocation_epoch,
            SseReconnectPolicy::default(),
        );
        let _ = self.worker.send(WorkerCommand::ConnectSse {
            session_epoch,
            channel_id,
            last_event_id,
            revocation_epoch: self.state.session.scope.revocation_epoch,
            cancel_flag,
        });
    }

    /// Executes an [`AndroidCommand`] and returns a structured [`AndroidDispatchResponse`].
    pub fn execute_command(&mut self, cmd: AndroidCommand) -> AndroidDispatchResponse {
        match cmd {
            AndroidCommand::OpenHome => {
                let effects = self.dispatch_core(Action::OpenHome);
                self.channel_drawer_open = false;
                self.execute_effects(&effects, 0);
                self.ok_response(true, effects.len())
            }
            AndroidCommand::SelectSpace { space_id } => {
                let effects = self.dispatch_core(Action::SelectSpace {
                    space_id: space_id.clone(),
                });
                self.execute_effects(&effects, 0);
                if self.is_authenticated_and_ready() {
                    let _ = self.worker.send(WorkerCommand::LoadSpaceChannels {
                        session_epoch: self.state.session.scope.session_epoch,
                        space_id,
                    });
                }
                self.ok_response(true, effects.len())
            }
            AndroidCommand::SelectChannel {
                space_id,
                channel_id,
            } => {
                let effects = self.dispatch_core(Action::SelectChannel {
                    space_id,
                    channel_id,
                });
                self.channel_drawer_open = false;
                self.execute_effects(&effects, 0);
                self.ok_response(true, effects.len())
            }
            AndroidCommand::ToggleChannelDrawer => {
                self.channel_drawer_open = !self.channel_drawer_open;
                self.ok_response(true, 0)
            }
            AndroidCommand::CloseChannelDrawer => {
                let was_open = self.channel_drawer_open;
                self.channel_drawer_open = false;
                self.ok_response(was_open, 0)
            }
            AndroidCommand::CycleTheme => {
                self.theme_preset = self.theme_preset.next();
                self.state.active_theme = self.theme_preset.to_snapshot();
                self.ok_response(true, 0)
            }
            AndroidCommand::SetThemeJson { theme_json } => {
                match parse_and_validate_theme(&theme_json) {
                    Ok(snapshot) => {
                        self.state.active_theme = snapshot;
                        self.ok_response(true, 0)
                    }
                    Err(err) => self.err_response(format!("invalid theme manifest: {err:?}")),
                }
            }
            AndroidCommand::UpdateDraft { text } => {
                let effects = self.dispatch_core(Action::UpdateDraft { text });
                self.ok_response(true, effects.len())
            }
            AndroidCommand::SubmitDraft { text, now_ms } => {
                if !self.is_authenticated_and_ready() {
                    return self.err_response(
                        "session must be server-verified before sending messages".to_owned(),
                    );
                }
                let _ = self.dispatch_core(Action::UpdateDraft { text: text.clone() });
                if text.trim().is_empty() {
                    return self.err_response("message cannot be empty".to_owned());
                }
                let op_id = format!("android-msg-{now_ms}-{}", self.state.chat.messages.len());
                let effects = self.dispatch_core(Action::SubmitDraft {
                    logical_op_id: op_id,
                    now_ms,
                });
                let effect_count = effects.len();
                self.execute_effects(&effects, now_ms);
                self.ok_response(true, effect_count)
            }
            AndroidCommand::CompositionStart => {
                self.ime_guard.on_composition_start();
                self.ok_response(true, 0)
            }
            AndroidCommand::CompositionEnd { now_ms } => {
                self.ime_guard.on_composition_end(now_ms);
                self.ok_response(true, 0)
            }
            AndroidCommand::BackPressed => {
                if !matches!(self.state.navigation.right_panel, RightPanel::Closed) {
                    let effects = self.dispatch_core(Action::CloseRightPanel);
                    return self.ok_response(true, effects.len());
                }
                if self.channel_drawer_open {
                    self.channel_drawer_open = false;
                    return self.ok_response(true, 0);
                }
                self.ok_response(false, 0)
            }
            AndroidCommand::SetBackendOrigin { origin_url } => {
                match parse_backend_origin(&origin_url) {
                    Ok(origin) => {
                        self.backend_origin = Some(origin.clone());
                        if let Err(err) = self.worker.send(WorkerCommand::ConfigureOrigin { origin })
                        {
                            return self.err_response(err);
                        }
                        self.ok_response(true, 0)
                    }
                    Err(err) => self.err_response(err.to_string()),
                }
            }
            AndroidCommand::LoginWithToken { token } => {
                if self.backend_origin.is_none() {
                    return self.err_response("backend origin must be configured first".to_owned());
                }
                if token.trim().is_empty() {
                    return self.err_response("login token cannot be empty".to_owned());
                }
                self.state.session.status = AuthStatus::Authenticating;
                if let Err(err) = self.worker.send(WorkerCommand::LoginWithToken {
                    token,
                    session_epoch: self.state.session.scope.session_epoch,
                }) {
                    return self.err_response(err);
                }
                self.ok_response(true, 1)
            }
            AndroidCommand::VerifySessionWithServer {
                bearer_token,
                session_cookie,
                csrf_token,
            } => {
                if self.backend_origin.is_none() {
                    return self.err_response("backend origin must be configured first".to_owned());
                }
                let has_cred = bearer_token
                    .as_deref()
                    .is_some_and(|s| !s.trim().is_empty())
                    || session_cookie
                        .as_deref()
                        .is_some_and(|s| !s.trim().is_empty());
                if !has_cred {
                    return self.err_response(
                        "credentials required to verify session with server".to_owned(),
                    );
                }
                if let Err(err) = self.worker.send(WorkerCommand::VerifySession {
                    bearer_token,
                    session_cookie,
                    csrf_token,
                    session_epoch: self.state.session.scope.session_epoch,
                }) {
                    return self.err_response(err);
                }
                self.ok_response(true, 1)
            }
            AndroidCommand::LoadWorkspace => {
                if !self.is_authenticated_and_ready() {
                    return self.err_response(
                        "session must be server-verified before loading workspace".to_owned(),
                    );
                }
                if let Err(err) = self.worker.send(WorkerCommand::LoadWorkspace {
                    session_epoch: self.state.session.scope.session_epoch,
                }) {
                    return self.err_response(err);
                }
                self.ok_response(true, 1)
            }
            AndroidCommand::FetchMessages {
                channel_id,
                before,
                after,
            } => {
                if !self.is_authenticated_and_ready() {
                    return self.err_response(
                        "session must be server-verified before fetching messages".to_owned(),
                    );
                }
                if let Err(err) = self.worker.send(WorkerCommand::FetchMessages {
                    session_epoch: self.state.session.scope.session_epoch,
                    channel_id,
                    before,
                    after,
                }) {
                    return self.err_response(err);
                }
                self.ok_response(true, 1)
            }
            AndroidCommand::SubmitApprovalDecision {
                approval_id,
                approved,
                now_ms,
            } => {
                if !self.is_authenticated_and_ready() {
                    return self.err_response(
                        "session must be server-verified before submitting approvals".to_owned(),
                    );
                }
                let op_id = format!("android-approval-{approval_id}-{now_ms}");
                let effects = self.dispatch_core(Action::SubmitApprovalDecision {
                    approval_id,
                    logical_op_id: op_id,
                    approved,
                    now_ms,
                });
                let count = effects.len();
                self.execute_effects(&effects, now_ms);
                self.ok_response(true, count)
            }
            AndroidCommand::AuthenticateSession { .. }
            | AndroidCommand::ReauthorizeSession { .. } => self.err_response(
                "local authentication/reauthorization without server verification is forbidden; use login_with_token or verify_session_with_server"
                    .to_owned(),
            ),
            AndroidCommand::ConnectStreams => {
                if self.requires_reauth {
                    return self.err_response(
                        "session re-authorization required before connecting SSE/Observe"
                            .to_owned(),
                    );
                }
                if !matches!(self.state.session.status, AuthStatus::Authenticated) {
                    return self.err_response(
                        "server-verified session required before connecting SSE/Observe".to_owned(),
                    );
                }
                if self.backend_origin.is_none() {
                    return self.err_response(
                        "backend origin must be configured before connecting SSE/Observe"
                            .to_owned(),
                    );
                }
                let Some(channel_id) = self
                    .state
                    .navigation
                    .active_channel_id()
                    .map(str::to_owned)
                    .or_else(|| self.state.chat.channel_id.clone())
                else {
                    return self.err_response(
                        "active channel required before connecting SSE stream".to_owned(),
                    );
                };
                self.start_real_sse_stream(
                    self.state.session.scope.session_epoch,
                    channel_id,
                    self.state.sse.last_event_id().map(str::to_owned),
                );
                // Observe WS remains fail-closed when production_hard_off is true.
                self.observe_ws_connected = false;
                self.ok_response(true, 1)
            }
            AndroidCommand::OpenObservePanel {
                session_id,
                task_id,
            } => {
                let effects = self.dispatch_core(Action::OpenRightPanel {
                    panel: RightPanel::BrowserObserve {
                        session_id,
                        task_id,
                    },
                });
                self.ok_response(true, effects.len())
            }
            AndroidCommand::CloseRightPanel => {
                let effects = self.dispatch_core(Action::CloseRightPanel);
                self.ok_response(true, effects.len())
            }
            AndroidCommand::ValidateSurface { surface_json } => {
                let res = validate_surface_str(&surface_json);
                if res.valid {
                    self.ok_response(true, 0)
                } else {
                    self.err_response(format!(
                        "surface rejected: {:?} ({})",
                        res.reject_code,
                        res.message.unwrap_or_default()
                    ))
                }
            }
            AndroidCommand::AttachFileMetadata {
                file_name,
                mime_type,
                byte_size,
            } => {
                if file_name.trim().is_empty() || byte_size == 0 {
                    return self.err_response("invalid attachment metadata".to_owned());
                }
                self.attached_files
                    .push(format!("{file_name} ({mime_type}, {byte_size} bytes)"));
                self.ok_response(true, 0)
            }
            AndroidCommand::Logout => {
                let current_epoch = self.state.session.scope.session_epoch;
                self.cancel_active_sse_stream();
                self.observe_ws_connected = false;
                self.requires_reauth = false;
                self.state.browser_observe.purge();
                let _ = self.worker.send(WorkerCommand::Logout {
                    session_epoch: current_epoch,
                });
                let effects = self.dispatch_core(Action::LogoutAndPurge {
                    reason: Some("android_user_logout".to_owned()),
                });
                self.ok_response(true, effects.len())
            }
        }
    }

    /// Drains asynchronous worker events without blocking, reduces them into `client-core::AppState`,
    /// and returns a structured poll report.
    pub fn poll_events(&mut self) -> AndroidPollEventsResponse {
        let raw_events = self.worker.drain_events();
        let mut summaries = Vec::with_capacity(raw_events.len());

        for evt in raw_events {
            let current_epoch = self.state.session.scope.session_epoch;
            match evt {
                WorkerEvent::SessionVerified {
                    session_epoch,
                    auth_mode,
                    principal_label,
                    account_id,
                    tenant_id,
                    workspace_id,
                    revocation_epoch,
                    capabilities,
                    csrf_token,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    self.requires_reauth = false;
                    let _ = self.dispatch_core(Action::LoginSucceeded {
                        auth_mode,
                        principal_label: principal_label.clone(),
                        account_id,
                        tenant_id,
                        workspace_id,
                        revocation_epoch,
                        capabilities,
                        csrf_token: csrf_token.map(SecretString::new),
                        expires_at_ms: None,
                    });
                    summaries.push(AndroidPolledEventSummary {
                        kind: "session_verified".to_owned(),
                        detail: principal_label,
                    });
                }
                WorkerEvent::SessionVerificationFailed {
                    session_epoch,
                    reason,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    self.cancel_active_sse_stream();
                    self.observe_ws_connected = false;
                    self.requires_reauth = true;
                    let _ = self.dispatch_core(Action::AuthFailed {
                        reason: reason.clone(),
                    });
                    summaries.push(AndroidPolledEventSummary {
                        kind: "session_verification_failed".to_owned(),
                        detail: Some(reason),
                    });
                }
                WorkerEvent::WorkspaceLoaded {
                    session_epoch,
                    spaces,
                    channels_by_space,
                    chats,
                    activity_items,
                    badge_counts,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    self.state.navigation.spaces = spaces;
                    self.state.navigation.channels_by_space = channels_by_space;
                    self.state.navigation.personal_chats = chats;
                    let _ = self.dispatch_core(Action::ActivityLoaded {
                        session_epoch,
                        items: activity_items,
                        badge_counts,
                    });
                    summaries.push(AndroidPolledEventSummary {
                        kind: "workspace_loaded".to_owned(),
                        detail: Some(format!("spaces={}", self.state.navigation.spaces.len())),
                    });
                }
                WorkerEvent::SpaceChannelsLoaded {
                    session_epoch,
                    space_id,
                    channels,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    let count = channels.len();
                    self.state
                        .navigation
                        .channels_by_space
                        .insert(space_id.clone(), channels);
                    summaries.push(AndroidPolledEventSummary {
                        kind: "space_channels_loaded".to_owned(),
                        detail: Some(format!("{space_id}:{count}")),
                    });
                }
                WorkerEvent::MessagesLoaded {
                    session_epoch,
                    channel_id,
                    items,
                    page_info,
                    preserve_older,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    let count = items.len();
                    let _ = self.dispatch_core(Action::MessagesPageLoaded {
                        session_epoch,
                        channel_id: channel_id.clone(),
                        items,
                        page_info,
                        preserve_older,
                    });
                    summaries.push(AndroidPolledEventSummary {
                        kind: "messages_loaded".to_owned(),
                        detail: Some(format!("{channel_id}:{count}")),
                    });
                }
                WorkerEvent::MessageSent {
                    session_epoch,
                    channel_id,
                    logical_op_id,
                    message,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    let msg_id = message.id.clone();
                    if self.state.chat.channel_id.as_deref() == Some(channel_id.as_str())
                        || self.state.chat.channel_id.is_none()
                    {
                        self.state.chat.channel_id = Some(channel_id);
                        if !self.state.chat.messages.iter().any(|m| m.id == msg_id) {
                            self.state.chat.messages.push(*message);
                        }
                    }
                    let _ = self.dispatch_core(Action::ReconcileOperation {
                        logical_op_id,
                        server_confirmed: true,
                        now_ms: 0,
                    });
                    summaries.push(AndroidPolledEventSummary {
                        kind: "message_sent".to_owned(),
                        detail: Some(msg_id),
                    });
                }
                WorkerEvent::MessageSendFailed {
                    session_epoch,
                    logical_op_id,
                    reason,
                    outcome_unknown,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    if !outcome_unknown {
                        let _ = self.dispatch_core(Action::ReconcileOperation {
                            logical_op_id,
                            server_confirmed: false,
                            now_ms: 0,
                        });
                    }
                    summaries.push(AndroidPolledEventSummary {
                        kind: "message_send_failed".to_owned(),
                        detail: Some(reason),
                    });
                }
                WorkerEvent::ApprovalSettled {
                    session_epoch,
                    approval_id,
                    logical_op_id,
                    result,
                    now_ms,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    let _ = self.dispatch_core(Action::ApprovalDecisionSettled {
                        session_epoch,
                        approval_id: approval_id.clone(),
                        logical_op_id,
                        result,
                        now_ms,
                    });
                    summaries.push(AndroidPolledEventSummary {
                        kind: "approval_settled".to_owned(),
                        detail: Some(approval_id),
                    });
                }
                WorkerEvent::SseConnected {
                    session_epoch,
                    channel_id,
                } => {
                    if session_epoch != current_epoch || self.requires_reauth {
                        continue;
                    }
                    self.sse_connected = true;
                    summaries.push(AndroidPolledEventSummary {
                        kind: "sse_connected".to_owned(),
                        detail: Some(channel_id),
                    });
                }
                WorkerEvent::SseEvent {
                    session_epoch,
                    event,
                } => {
                    if session_epoch != current_epoch || self.requires_reauth {
                        continue;
                    }
                    let effects = self.dispatch_core(Action::SseEventReceived {
                        session_epoch,
                        event,
                    });
                    self.execute_effects(&effects, 0);
                    let _ = self.dispatch_core(Action::DrainSseQueue { max_items: 32 });
                    summaries.push(AndroidPolledEventSummary {
                        kind: "sse_event".to_owned(),
                        detail: None,
                    });
                }
                WorkerEvent::SseHttpStatus {
                    session_epoch,
                    status_code,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    let effects = self.dispatch_core(Action::SseHttpStatus {
                        session_epoch,
                        status_code,
                    });
                    self.execute_effects(&effects, 0);
                    summaries.push(AndroidPolledEventSummary {
                        kind: "sse_http_status".to_owned(),
                        detail: Some(status_code.to_string()),
                    });
                }
                WorkerEvent::SseDisconnected {
                    session_epoch,
                    reason,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    self.sse_connected = false;
                    summaries.push(AndroidPolledEventSummary {
                        kind: "sse_disconnected".to_owned(),
                        detail: Some(reason),
                    });
                }
                WorkerEvent::LoggedOut { .. } => {
                    self.sse_connected = false;
                    self.observe_ws_connected = false;
                    summaries.push(AndroidPolledEventSummary {
                        kind: "logged_out".to_owned(),
                        detail: None,
                    });
                }
                WorkerEvent::TransportError {
                    operation, message, ..
                } => {
                    summaries.push(AndroidPolledEventSummary {
                        kind: "transport_error".to_owned(),
                        detail: Some(format!("{operation}: {message}")),
                    });
                }
            }
        }

        AndroidPollEventsResponse {
            ok: true,
            event_count: summaries.len(),
            events: summaries,
            status: self.status_snapshot(),
        }
    }

    /// Evaluates Gboard / Android WebView IME Enter key submission guard.
    #[must_use]
    pub fn should_submit_on_enter(
        &self,
        event_is_composing: bool,
        key_code: u32,
        shift_key: bool,
        now_ms: u64,
    ) -> bool {
        if shift_key {
            return false;
        }
        self.ime_guard
            .should_submit_on_enter(event_is_composing, Some(key_code), now_ms)
    }

    /// Returns a serializable [`AndroidStatusSnapshot`].
    #[must_use]
    pub fn status_snapshot(&self) -> AndroidStatusSnapshot {
        AndroidStatusSnapshot {
            theme_id: self.state.active_theme.id.clone(),
            theme_preset: self.theme_preset,
            section: self.state.navigation.section.clone(),
            auth_status: self.state.session.status.clone(),
            active_space_id: self.active_space_id(),
            active_channel_id: self
                .state
                .navigation
                .active_channel_id()
                .map(str::to_owned)
                .or_else(|| self.state.chat.channel_id.clone()),
            layout: self.mobile_layout(),
            message_count: self.state.chat.messages.len(),
            spaces_count: self.state.navigation.spaces.len(),
            sse_connected: self.sse_connected,
            observe_ws_connected: self.observe_ws_connected,
            observe_hard_off: self.state.browser_observe.production_hard_off,
            observe_freshness: self.state.browser_observe.freshness,
            observe_has_frame: self.state.browser_observe.has_frame(),
            requires_reauth: self.requires_reauth,
            https_only_enforced: !cfg!(feature = "allow-loopback-http"),
            backend_origin: self
                .backend_origin
                .as_ref()
                .map(|o| o.origin().to_owned()),
            keystore_backup_excluded: self.keystore_policy.require_backup_excluded,
        }
    }

    /// Returns an unattached fail-closed [`AndroidKeystoreAdapter`] reflecting this session's policy.
    #[must_use]
    pub fn unattached_keystore_adapter(&self) -> AndroidKeystoreAdapter {
        AndroidKeystoreAdapter::unattached(self.keystore_policy.clone())
    }

    fn ok_response(&self, consumed: bool, effect_count: usize) -> AndroidDispatchResponse {
        AndroidDispatchResponse {
            ok: true,
            consumed,
            error: None,
            effect_count,
            status: self.status_snapshot(),
        }
    }

    fn err_response(&self, message: String) -> AndroidDispatchResponse {
        AndroidDispatchResponse {
            ok: false,
            consumed: false,
            error: Some(message),
            effect_count: 0,
            status: self.status_snapshot(),
        }
    }
}

/// Validates a backend origin strictly under HTTPS-only policy (plaintext HTTP always forbidden).
pub fn validate_origin_https_only(raw_url: &str) -> Result<ProductOrigin, TransportError> {
    ProductOrigin::parse_with_policy(raw_url, OriginPolicy::StrictHttps)
}

/// Parses a backend origin using strict HTTPS-only in release/default builds,
/// and allowing loopback-only HTTP strictly when `allow-loopback-http` feature is enabled.
pub fn parse_backend_origin(raw_url: &str) -> Result<ProductOrigin, TransportError> {
    #[cfg(feature = "allow-loopback-http")]
    {
        ProductOrigin::parse_allowing_loopback_http(raw_url)
    }
    #[cfg(not(feature = "allow-loopback-http"))]
    {
        ProductOrigin::parse_with_policy(raw_url, OriginPolicy::StrictHttps)
    }
}

// ============================================================================
// Global Session Registry (used by JNI entrypoints & host tests)
// ============================================================================

static NEXT_SESSION_ID: AtomicU64 = AtomicU64::new(1);
static SESSIONS: OnceLock<Mutex<BTreeMap<u64, AndroidAppSession>>> = OnceLock::new();

fn session_map() -> &'static Mutex<BTreeMap<u64, AndroidAppSession>> {
    SESSIONS.get_or_init(|| Mutex::new(BTreeMap::new()))
}

/// Allocates a new [`AndroidAppSession`] and returns its numeric handle.
#[must_use]
pub fn create_session() -> u64 {
    let handle = NEXT_SESSION_ID.fetch_add(1, Ordering::Relaxed);
    let mut guard = session_map()
        .lock()
        .expect("android session registry poisoned");
    guard.insert(handle, AndroidAppSession::new());
    handle
}

/// Executes a closure against an existing session handle if present.
pub fn with_session<F, R>(handle: u64, f: F) -> Option<R>
where
    F: FnOnce(&mut AndroidAppSession) -> R,
{
    let mut guard = session_map()
        .lock()
        .expect("android session registry poisoned");
    guard.get_mut(&handle).map(f)
}

/// Dispatches a JSON [`AndroidCommand`] to the given session and returns serialized JSON.
#[must_use]
pub fn dispatch_json(handle: u64, command_json: &str) -> String {
    let parsed: Result<AndroidCommand, _> = serde_json::from_str(command_json);
    match parsed {
        Ok(cmd) => with_session(handle, |session| {
            let resp = session.execute_command(cmd);
            serde_json::to_string(&resp).unwrap_or_else(|_| "{\"ok\":false}".to_owned())
        })
        .unwrap_or_else(|| "{\"ok\":false,\"error\":\"unknown_session_handle\"}".to_owned()),
        Err(err) => serde_json::json!({
            "ok": false,
            "consumed": false,
            "error": format!("invalid_command_json: {err}"),
        })
        .to_string(),
    }
}

/// Drains pending background transport events for the session and returns serialized JSON.
#[must_use]
pub fn poll_events_json(handle: u64) -> String {
    with_session(handle, |session| {
        let resp = session.poll_events();
        serde_json::to_string(&resp).unwrap_or_else(|_| "{\"ok\":false}".to_owned())
    })
    .unwrap_or_else(|| "{\"ok\":false,\"error\":\"unknown_session_handle\"}".to_owned())
}

/// Renders the local Rust-authored DOM HTML/CSS for the given session handle.
#[must_use]
pub fn render_shell_html(handle: u64) -> String {
    with_session(handle, |session| render::render_shell_html(session))
        .unwrap_or_else(|| "<div class=\"v8-error\">Session unavailable</div>".to_owned())
}

/// Handles `Activity.onStop()` background transition for the given session handle.
#[must_use]
pub fn on_lifecycle_background(handle: u64) -> String {
    with_session(handle, |session| {
        let report = session.on_background();
        serde_json::to_string(&report).unwrap_or_else(|_| "{}".to_owned())
    })
    .unwrap_or_else(|| "{\"error\":\"unknown_session_handle\"}".to_owned())
}

/// Handles `Activity.onResume()` foreground transition for the given session handle.
#[must_use]
pub fn on_lifecycle_resume(handle: u64) -> String {
    with_session(handle, |session| {
        let report = session.on_resume();
        serde_json::to_string(&report).unwrap_or_else(|_| "{}".to_owned())
    })
    .unwrap_or_else(|| "{\"error\":\"unknown_session_handle\"}".to_owned())
}

/// Destroys and purges the given session handle, cancelling SSE and zeroizing Observe frames.
pub fn destroy_session(handle: u64) {
    let mut guard = session_map()
        .lock()
        .expect("android session registry poisoned");
    if let Some(mut session) = guard.remove(&handle) {
        session.cancel_active_sse_stream();
        session.state.browser_observe.purge();
        session.observe_ws_connected = false;
    }
}

/// Returns the current JSON [`AndroidStatusSnapshot`] for the given session handle.
#[must_use]
pub fn get_status_json(handle: u64) -> String {
    with_session(handle, |session| {
        serde_json::to_string(&session.status_snapshot()).unwrap_or_else(|_| "{}".to_owned())
    })
    .unwrap_or_else(|| "{\"error\":\"unknown_session_handle\"}".to_owned())
}

/// Evaluates IME Enter key submission guard for the given session handle.
#[must_use]
pub fn should_submit_on_enter(
    handle: u64,
    event_is_composing: bool,
    key_code: u32,
    shift_key: bool,
    now_ms: u64,
) -> bool {
    with_session(handle, |session| {
        session.should_submit_on_enter(event_is_composing, key_code, shift_key, now_ms)
    })
    .unwrap_or(false)
}
