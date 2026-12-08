//! Core iOS session state machine bridging `client-core`, `client-view-model`,
//! `client-theme`, `client-ui-model`, the production `AppleUrlSessionTransportQueue`,
//! and strict HTTPS / lifecycle security invariants.

use crate::dom_patch::{MobileDomPatch, MobileDomPatchTracker, build_ios_dom_snapshot};
use crate::routes::{SessionInstanceId, TransportIdentityEnvelope};
use crate::shell_html::render_ios_shell_html;
use crate::transport_policy::{
    IOS_APP_SCHEME, IosKeychainContract, is_allowed_webview_navigation, validate_session_origin,
};
use crate::worker::{
    DEFAULT_ATTACHMENT_CHUNK_BYTES, IosPollTransportRequestsResponse, IosSseChunk,
    IosTransportBackend, IosTransportResponse, IosTransportSubmitResult, IosWorkerCommand,
    IosWorkerEvent, MAX_ATTACHMENT_BYTES, MAX_ATTACHMENT_CHUNK_BYTES,
};
use client_core::{
    Action, ActivityItemKind, AppState, ApprovalItem, ApprovalStatus, AttachmentDraft,
    AttachmentUploadStatus, AuthStatus, Effect, ObserveFrameMeta, ObserveFreshness, PrimarySection,
    RightPanel, SecretString, reduce,
};
#[cfg(debug_assertions)]
use client_core::{ChannelSummary, SpaceSummary};
use client_theme::{builtin_dark, builtin_high_contrast, builtin_light, builtin_oled};
use client_ui_model::validate_surface_str;
use client_view_model::{
    ChannelDrawerEdge, LayoutFormFactor, MobileNavigationLayout, SpaceRailOrientation,
};
use serde::{Deserialize, Serialize};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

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
    /// Authenticates via real backend `POST /v1/auth/session`.
    LoginWithToken {
        token: String,
    },
    /// Verifies Keychain-stored credentials against real backend `GET /v1/auth/session`.
    VerifySessionWithServer {
        #[serde(default)]
        bearer_token: Option<String>,
        #[serde(default)]
        session_cookie: Option<String>,
        #[serde(default)]
        csrf_token: Option<String>,
    },
    /// Loads Spaces, Channels, Chats, Activity, Models, and Studio state from real backend endpoints.
    LoadWorkspace,
    /// Fetches channel message page from real backend `GET /v1/ui/channels/{id}/messages`.
    FetchMessages {
        channel_id: String,
        #[serde(default)]
        before: Option<String>,
        #[serde(default)]
        after: Option<String>,
    },
    /// Selects the active LLM model for subsequent chat messages.
    SelectModel {
        model: String,
    },
    /// Uploads an attachment via the 3-step `/v1/multimodal/uploads` pipeline (small inline Base64).
    UploadAttachment {
        local_id: String,
        filename: String,
        mime_type: String,
        byte_length: u64,
        content_base64: String,
        sha256: String,
    },
    /// Uploads an attachment up to 25 MiB via the 3-step `/v1/multimodal/uploads` pipeline using
    /// file-slice chunk streaming (zero >4 MiB Base64 JSON blowup across FFI).
    StartChunkedAttachmentUpload {
        local_id: String,
        filename: String,
        mime_type: String,
        byte_length: u64,
        sha256: String,
        file_path: String,
        #[serde(default)]
        chunk_size: Option<usize>,
        chunk_sha256s: Vec<String>,
    },
    /// Downloads an artifact preview from `GET /v1/artifacts/generated/{id}/download`.
    DownloadArtifact {
        artifact_id: String,
    },
    /// Submits an approval decision to real backend `POST /v1/approvals/{id}/decision`.
    SubmitApprovalDecision {
        approval_id: String,
        approved: bool,
        now_ms: u64,
    },
    /// Deprecated/forbidden local-only auth action (always rejected fail-closed).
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
    /// Deprecated/forbidden local-only reauth bypass (always rejected fail-closed).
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

/// Serializable state snapshot returned to Swift after any dispatch or poll.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct IosSessionSnapshot {
    pub base_url: String,
    pub session_instance_id: u64,
    pub transport_instance_id: u64,
    pub form_factor: LayoutFormFactor,
    pub auth_status: AuthStatus,
    pub session_epoch: u64,
    pub active_space_id: Option<String>,
    pub active_channel_id: Option<String>,
    pub spaces_count: usize,
    pub message_count: usize,
    pub mobile_layout: MobileNavigationLayout,
    pub safe_area_insets: SafeAreaInsets,
    pub draft_text: String,
    pub ime_composing: bool,
    pub attachments_count: usize,
    pub uploaded_artifacts_count: usize,
    pub approvals_count: usize,
    pub sse_connected: bool,
    pub observe_ws_connected: bool,
    pub observe_freshness: ObserveFreshness,
    pub reauth_required: bool,
    pub pending_reauth_on_resume: bool,
    pub observe_wipe_count: u64,
    pub active_theme_id: String,
    pub available_models: Vec<String>,
    pub selected_model: Option<String>,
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

/// Summary of an asynchronous backend event processed by `poll_events`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct IosPolledEventSummary {
    pub kind: String,
    pub detail: Option<String>,
}

/// Response returned from `aiagent_ios_poll_events_json`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct IosPollEventsResponse {
    pub ok: bool,
    pub event_count: usize,
    pub events: Vec<IosPolledEventSummary>,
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
    pub session_instance_id: SessionInstanceId,
    pub app: AppState,
    pub mobile_layout: MobileNavigationLayout,
    pub safe_area_insets: SafeAreaInsets,
    pub sse_connected: bool,
    pub observe_ws_connected: bool,
    pub reauth_required: bool,
    pub pending_reauth_on_resume: bool,
    pub observe_wipe_count: u64,
    pub keychain_contract: IosKeychainContract,
    pub available_models: Vec<String>,
    pub pending_secret_store_purge: bool,
    pub pending_kv_purge_prefixes: Vec<String>,
    pub revoked_object_urls: Vec<String>,
    pub notices: Vec<String>,
    dom_patch_tracker: MobileDomPatchTracker,
    logged_out: bool,
    sse_cancel_flag: Arc<AtomicBool>,
    worker: IosTransportBackend,
}

impl IosSession {
    /// Creates a new iOS session, enforcing strict HTTPS-only `base_url` validation in release
    /// and fail-closed defaults (Observe hard-off, Discord left vertical Space rail,
    /// left channel drawer, >= 44pt touch targets).
    pub fn new(base_url: &str) -> Result<Self, String> {
        Self::new_internal(base_url, false)
    }

    /// Creates an iOS session unconditionally backed by [`crate::AppleUrlSessionTransportQueue`]
    /// (used by the Linux-hosted Apple Transport Queue contract harness to exercise the exact
    /// iOS request/response/SSE queue against a real loopback backend).
    pub fn new_with_url_session_queue(base_url: &str) -> Result<Self, String> {
        Self::new_internal(base_url, true)
    }

    fn new_internal(base_url: &str, force_url_session_queue: bool) -> Result<Self, String> {
        let normalized_origin = validate_session_origin(base_url)?;
        let session_instance_id = SessionInstanceId::next();
        let mut app = AppState::default();
        // Enforce production hard-off default explicitly.
        app.browser_observe.production_hard_off = true;
        app.browser_observe.wipe();
        app.studio.wasm_enabled = false;

        let mobile_layout = MobileNavigationLayout {
            space_rail_orientation: SpaceRailOrientation::LeftVertical,
            space_rail_visible: true,
            channel_drawer_open: false,
            channel_drawer_edge: ChannelDrawerEdge::Left,
            right_panel_sheet_open: false,
        };

        let mut worker = if force_url_session_queue {
            IosTransportBackend::new_url_session_queue(
                normalized_origin.clone(),
                session_instance_id,
            )
        } else {
            IosTransportBackend::new(normalized_origin.clone(), session_instance_id)
        };
        worker.sync_session_epoch(app.session.scope.session_epoch);

        Ok(Self {
            base_url: normalized_origin,
            session_instance_id,
            app,
            mobile_layout,
            safe_area_insets: SafeAreaInsets::default(),
            sse_connected: false,
            observe_ws_connected: false,
            reauth_required: false,
            pending_reauth_on_resume: false,
            observe_wipe_count: 0,
            keychain_contract: IosKeychainContract::default(),
            available_models: Vec::new(),
            pending_secret_store_purge: false,
            pending_kv_purge_prefixes: Vec::new(),
            revoked_object_urls: Vec::new(),
            notices: Vec::new(),
            dom_patch_tracker: MobileDomPatchTracker::default(),
            logged_out: false,
            sse_cancel_flag: Arc::new(AtomicBool::new(false)),
            worker,
        })
    }

    /// Returns the current transport identity envelope bound to this session instance.
    #[must_use]
    pub fn identity_envelope(&self) -> TransportIdentityEnvelope {
        self.worker
            .identity_envelope(self.session_instance_id, &self.base_url)
    }

    /// Computes minimal incremental DOM patch diffs since the last applied snapshot.
    pub fn compute_dom_patch(&mut self) -> MobileDomPatch {
        let snapshot = build_ios_dom_snapshot(self);
        self.dom_patch_tracker.diff_and_commit(snapshot)
    }

    /// Resets the incremental DOM patch tracker (e.g., on full WebView skeleton remount).
    pub fn reset_dom_patch_tracker(&mut self) {
        self.dom_patch_tracker.reset();
    }

    /// Returns the currently selected Space ID, if the active section is a Space.
    #[must_use]
    pub fn active_space_id(&self) -> Option<String> {
        match &self.app.navigation.section {
            PrimarySection::Space { space_id, .. } => Some(space_id.clone()),
            PrimarySection::Home
            | PrimarySection::PersonalChat { .. }
            | PrimarySection::Activity
            | PrimarySection::Studio
            | PrimarySection::Console
            | PrimarySection::Ntlint
            | PrimarySection::Marketplace
            | PrimarySection::Device => None,
        }
    }

    /// Captures a serializable snapshot of the current session and security invariants.
    #[must_use]
    pub fn snapshot(&self) -> IosSessionSnapshot {
        let uploaded_artifacts_count = self
            .app
            .chat
            .attachments
            .iter()
            .filter(|a| a.artifact_id.is_some())
            .count();
        let identity = self.identity_envelope();
        IosSessionSnapshot {
            base_url: self.base_url.clone(),
            session_instance_id: identity.session_instance_id.as_u64(),
            transport_instance_id: identity.transport_instance_id.as_u64(),
            form_factor: LayoutFormFactor::Mobile,
            auth_status: self.app.session.status.clone(),
            session_epoch: self.app.session.scope.session_epoch,
            active_space_id: self.active_space_id(),
            active_channel_id: self
                .app
                .navigation
                .active_channel_id()
                .map(str::to_owned)
                .or_else(|| self.app.chat.channel_id.clone()),
            spaces_count: self.app.navigation.spaces.len(),
            message_count: self.app.chat.messages.len(),
            mobile_layout: self.mobile_layout.clone(),
            safe_area_insets: self.safe_area_insets,
            draft_text: self.app.chat.draft_text.clone(),
            ime_composing: self.app.chat.ime_guard.is_composing,
            attachments_count: self.app.chat.attachments.len(),
            uploaded_artifacts_count,
            approvals_count: self.app.activity.approvals.len(),
            sse_connected: self.sse_connected,
            observe_ws_connected: self.observe_ws_connected,
            observe_freshness: self.app.browser_observe.freshness,
            reauth_required: self.reauth_required,
            pending_reauth_on_resume: self.pending_reauth_on_resume,
            observe_wipe_count: self.observe_wipe_count,
            active_theme_id: self.app.active_theme.id.clone(),
            available_models: self.available_models.clone(),
            selected_model: self.app.chat.selected_model.clone(),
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

    /// Polls queued HTTP/SSE requests for execution by Swift `URLSession`.
    pub fn poll_transport_requests(&mut self) -> IosPollTransportRequestsResponse {
        self.worker.poll_transport_requests()
    }

    /// Submits a raw HTTP response from Swift `URLSession` into Rust.
    pub fn submit_transport_response(
        &mut self,
        resp: IosTransportResponse,
    ) -> IosTransportSubmitResult {
        self.worker.submit_transport_response(resp)
    }

    /// Submits a raw SSE chunk / lifecycle update from Swift `URLSessionDataDelegate` into Rust.
    pub fn submit_sse_chunk(&mut self, sse: IosSseChunk) -> IosTransportSubmitResult {
        self.worker.submit_sse_chunk(sse)
    }

    pub(crate) fn cancel_active_sse_stream(&mut self) {
        self.sse_cancel_flag.store(true, Ordering::SeqCst);
        self.sse_connected = false;
        self.worker.cancel_sse_streams();
    }

    pub(crate) fn cancel_all_transport(&mut self) {
        self.sse_cancel_flag.store(true, Ordering::SeqCst);
        self.sse_connected = false;
        self.worker.cancel_all_in_flight();
    }

    fn is_authenticated_and_ready(&self) -> bool {
        !self.logged_out
            && !self.reauth_required
            && matches!(self.app.session.status, AuthStatus::Authenticated)
    }

    fn start_real_sse_stream(
        &mut self,
        session_epoch: u64,
        channel_id: String,
        last_event_id: Option<String>,
    ) {
        if !self.is_authenticated_and_ready() {
            return;
        }
        self.cancel_active_sse_stream();
        let cancel_flag = Arc::new(AtomicBool::new(false));
        self.sse_cancel_flag = Arc::clone(&cancel_flag);
        let _ = self.worker.send(IosWorkerCommand::ConnectSse {
            session_epoch,
            channel_id,
            last_event_id,
            revocation_epoch: self.app.session.scope.revocation_epoch,
            cancel_flag,
        });
    }

    fn execute_effects(&mut self, effects: &[Effect], now_ms: u64) {
        for effect in effects {
            match effect {
                Effect::CancelAllInFlightRequests { .. } => {
                    self.cancel_all_transport();
                }
                Effect::CloseSseStream => {
                    self.cancel_active_sse_stream();
                }
                Effect::CloseBrowserObserveSocket => {
                    self.observe_ws_connected = false;
                    self.app.browser_observe.wipe();
                }
                Effect::FetchChannelMessages {
                    session_epoch,
                    channel_id,
                    before,
                    after,
                    ..
                } => {
                    if self.is_authenticated_and_ready() {
                        let _ = self.worker.send(IosWorkerCommand::FetchMessages {
                            session_epoch: *session_epoch,
                            channel_id: channel_id.clone(),
                            before: before.clone(),
                            after: after.clone(),
                        });
                    }
                }
                Effect::PurgeSecretStore => {
                    self.pending_secret_store_purge = true;
                }
                Effect::PurgeKvPrefix { prefix } => {
                    self.pending_kv_purge_prefixes.push(prefix.clone());
                }
                Effect::RevokeObjectUrls { urls } => {
                    self.revoked_object_urls.extend(urls.iter().cloned());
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
                } => {
                    if self.is_authenticated_and_ready() {
                        let _ = self.worker.send(IosWorkerCommand::SendMessage {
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
                Effect::CreatePersonalChatAndPostMessage {
                    session_epoch,
                    chat_id,
                    channel_id,
                    content,
                    model,
                    artifact_ids,
                    idempotency_key,
                    logical_op_id,
                } => {
                    if self.is_authenticated_and_ready() {
                        let _ =
                            self.worker
                                .send(IosWorkerCommand::CreatePersonalChatAndSendMessage {
                                    session_epoch: *session_epoch,
                                    chat_id: chat_id.clone(),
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
                        let _ = self.worker.send(IosWorkerCommand::SubmitApprovalDecision {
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
                Effect::ReloadFullSnapshot { session_epoch, .. } => {
                    if self.is_authenticated_and_ready() {
                        let _ = self.worker.send(IosWorkerCommand::LoadWorkspace {
                            session_epoch: *session_epoch,
                        });
                        if let Some(ch_id) = self
                            .app
                            .navigation
                            .active_channel_id()
                            .map(str::to_owned)
                            .or_else(|| self.app.chat.channel_id.clone())
                        {
                            let _ = self.worker.send(IosWorkerCommand::FetchMessages {
                                session_epoch: *session_epoch,
                                channel_id: ch_id,
                                before: None,
                                after: None,
                            });
                        }
                    }
                }
                Effect::PersistStudioRelease { draft_id, .. } => {
                    // Studio WASM release publishing is hard-off on iOS; surface an explicit notice.
                    self.notices.push(format!(
                        "Studio release persistence is disabled on iOS (draft={draft_id})"
                    ));
                }
                Effect::RollbackStudioToLkg {
                    session_epoch,
                    release_id,
                } => {
                    if self.is_authenticated_and_ready() {
                        let _ = self.worker.send(IosWorkerCommand::RollbackStudioToLkg {
                            session_epoch: *session_epoch,
                            release_id: release_id.clone(),
                        });
                    }
                }
                Effect::EmitNotice { message } => {
                    self.notices.push(message.clone());
                }
            }
        }
    }

    /// Handles iOS `.background` lifecycle transition:
    /// - Cancels all in-flight HTTP & SSE requests immediately and advances generation fence
    /// - Disconnects SSE and Observe WebSocket immediately
    /// - Immediately wipes Observe frame/texture buffer and metadata
    /// - Requires server re-verification upon next `.active` resume
    pub fn on_background(&mut self) -> IosLifecycleReport {
        let _ = reduce(&mut self.app, Action::AppBackgrounded);
        let _ = reduce(
            &mut self.app,
            Action::AppVisibilityChanged { visible: false },
        );

        self.cancel_all_transport();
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
    /// - Keeps SSE and Observe WS disconnected fail-closed until `GET /v1/auth/session` 200 OK completes
    /// - Requires re-authorization (`reauth_required = true`)
    pub fn on_resume(&mut self) -> IosLifecycleReport {
        let _ = reduce(
            &mut self.app,
            Action::AppVisibilityChanged { visible: true },
        );

        self.cancel_active_sse_stream();
        self.observe_ws_connected = false;
        self.reauth_required = true;
        if matches!(self.app.session.status, AuthStatus::Authenticated) {
            self.app.session.status = AuthStatus::NeedsReauth {
                reason: "ios_resume_reauth_required".to_owned(),
            };
        }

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

    /// Triggers real server session verification (`GET /v1/auth/session`) with Keychain credentials.
    pub fn verify_session_with_server(
        &mut self,
        bearer_token: Option<String>,
        session_cookie: Option<String>,
        csrf_token: Option<String>,
    ) -> IosDispatchResponse {
        let has_cred = bearer_token
            .as_deref()
            .is_some_and(|s| !s.trim().is_empty())
            || session_cookie
                .as_deref()
                .is_some_and(|s| !s.trim().is_empty());
        if !has_cred {
            return IosDispatchResponse {
                ok: false,
                error: Some("credentials required for server session verification".to_owned()),
                navigation_allowed: None,
                surface_valid: None,
                effect_count: 0,
                state: self.snapshot(),
            };
        }
        self.logged_out = false;
        self.app.session.status = AuthStatus::Authenticating;
        let epoch = self.app.session.scope.session_epoch;
        self.worker.sync_session_epoch(epoch);
        if let Err(err) = self.worker.send(IosWorkerCommand::VerifySession {
            bearer_token,
            session_cookie,
            csrf_token,
            session_epoch: epoch,
        }) {
            return IosDispatchResponse {
                ok: false,
                error: Some(err),
                navigation_allowed: None,
                surface_valid: None,
                effect_count: 0,
                state: self.snapshot(),
            };
        }
        IosDispatchResponse {
            ok: true,
            error: None,
            navigation_allowed: None,
            surface_valid: None,
            effect_count: 1,
            state: self.snapshot(),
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
            IosAction::LoginWithToken { token } => {
                if token.trim().is_empty() {
                    error = Some("login token cannot be empty".to_owned());
                } else {
                    self.logged_out = false;
                    self.app.session.status = AuthStatus::Authenticating;
                    let epoch = self.app.session.scope.session_epoch;
                    self.worker.sync_session_epoch(epoch);
                    if let Err(err) = self.worker.send(IosWorkerCommand::LoginWithToken {
                        token,
                        session_epoch: epoch,
                    }) {
                        error = Some(err);
                    }
                }
            }
            IosAction::VerifySessionWithServer {
                bearer_token,
                session_cookie,
                csrf_token,
            } => {
                return self.verify_session_with_server(bearer_token, session_cookie, csrf_token);
            }
            IosAction::LoadWorkspace => {
                if !self.is_authenticated_and_ready() {
                    error =
                        Some("session must be server-verified before loading workspace".to_owned());
                } else if let Err(err) = self.worker.send(IosWorkerCommand::LoadWorkspace {
                    session_epoch: self.app.session.scope.session_epoch,
                }) {
                    error = Some(err);
                }
            }
            IosAction::FetchMessages {
                channel_id,
                before,
                after,
            } => {
                if !self.is_authenticated_and_ready() {
                    error =
                        Some("session must be server-verified before fetching messages".to_owned());
                } else if let Err(err) = self.worker.send(IosWorkerCommand::FetchMessages {
                    session_epoch: self.app.session.scope.session_epoch,
                    channel_id,
                    before,
                    after,
                }) {
                    error = Some(err);
                }
            }
            IosAction::SelectModel { model } => {
                effects = reduce(&mut self.app, Action::SelectModel { model });
            }
            IosAction::UploadAttachment {
                local_id,
                filename,
                mime_type,
                byte_length,
                content_base64,
                sha256,
            } => {
                if !self.is_authenticated_and_ready() {
                    error = Some(
                        "session must be server-verified before uploading attachments".to_owned(),
                    );
                } else {
                    let draft = AttachmentDraft {
                        local_id: local_id.clone(),
                        file_name: filename.clone(),
                        media_type: mime_type.clone(),
                        byte_length,
                        sha256: Some(sha256.clone()),
                        upload_id: None,
                        artifact_id: None,
                        progress_bytes: 0,
                        status: AttachmentUploadStatus::Uploading,
                        preview_object_url: None,
                    };
                    let _ = reduce(&mut self.app, Action::AddAttachmentDraft { draft });
                    if let Err(err) = self.worker.send(IosWorkerCommand::UploadAttachment {
                        session_epoch: self.app.session.scope.session_epoch,
                        local_id,
                        filename,
                        mime_type,
                        byte_length,
                        content_base64,
                        sha256,
                    }) {
                        error = Some(err);
                    }
                }
            }
            IosAction::StartChunkedAttachmentUpload {
                local_id,
                filename,
                mime_type,
                byte_length,
                sha256,
                file_path,
                chunk_size,
                chunk_sha256s,
            } => {
                let resolved_chunk_size = chunk_size
                    .unwrap_or(DEFAULT_ATTACHMENT_CHUNK_BYTES)
                    .clamp(1, MAX_ATTACHMENT_CHUNK_BYTES);
                let expected_chunks = byte_length.div_ceil(resolved_chunk_size as u64) as usize;
                if !self.is_authenticated_and_ready() {
                    error = Some(
                        "session must be server-verified before uploading attachments".to_owned(),
                    );
                } else if byte_length == 0 || byte_length > MAX_ATTACHMENT_BYTES {
                    error = Some(format!(
                        "attachment byte_length must be 1..={MAX_ATTACHMENT_BYTES} bytes (25 MiB cap)"
                    ));
                } else if file_path.trim().is_empty() || file_path.chars().any(char::is_control) {
                    error = Some("invalid attachment file_path".to_owned());
                } else if chunk_sha256s.len() != expected_chunks
                    || chunk_sha256s.iter().any(|h| h.trim().len() != 64)
                {
                    error = Some(format!(
                        "chunk_sha256s count ({}) must equal expected chunks ({expected_chunks}) with 64-hex digests",
                        chunk_sha256s.len()
                    ));
                } else {
                    let draft = AttachmentDraft {
                        local_id: local_id.clone(),
                        file_name: filename.clone(),
                        media_type: mime_type.clone(),
                        byte_length,
                        sha256: Some(sha256.clone()),
                        upload_id: None,
                        artifact_id: None,
                        progress_bytes: 0,
                        status: AttachmentUploadStatus::Uploading,
                        preview_object_url: None,
                    };
                    let _ = reduce(&mut self.app, Action::AddAttachmentDraft { draft });
                    let idempotency_key = format!("ios-upload-{local_id}");
                    if let Err(err) =
                        self.worker
                            .send(IosWorkerCommand::StartChunkedAttachmentUpload {
                                session_epoch: self.app.session.scope.session_epoch,
                                local_id,
                                filename,
                                mime_type,
                                byte_length,
                                sha256,
                                file_path,
                                chunk_size: resolved_chunk_size,
                                chunk_sha256s,
                                idempotency_key,
                            })
                    {
                        error = Some(err);
                    }
                }
            }
            IosAction::DownloadArtifact { artifact_id } => {
                if !self.is_authenticated_and_ready() {
                    error = Some(
                        "session must be server-verified before downloading artifacts".to_owned(),
                    );
                } else if let Err(err) = self.worker.send(IosWorkerCommand::DownloadArtifact {
                    session_epoch: self.app.session.scope.session_epoch,
                    artifact_id,
                }) {
                    error = Some(err);
                }
            }
            IosAction::SubmitApprovalDecision {
                approval_id,
                approved,
                now_ms,
            } => {
                if !self.is_authenticated_and_ready() {
                    error = Some(
                        "session must be server-verified before submitting approvals".to_owned(),
                    );
                } else {
                    let op_id = format!("ios-approval-{approval_id}-{now_ms}");
                    effects = reduce(
                        &mut self.app,
                        Action::SubmitApprovalDecision {
                            approval_id,
                            logical_op_id: op_id,
                            approved,
                            now_ms,
                        },
                    );
                    self.execute_effects(&effects, now_ms);
                }
            }
            IosAction::LoginSucceeded { .. } | IosAction::AcknowledgeReauth => {
                error = Some(
                    "local authentication/reauthorization without server verification is forbidden; use login_with_token or verify_session_with_server"
                        .to_owned(),
                );
            }
            IosAction::LogoutAndPurge { reason } => {
                let current_epoch = self.app.session.scope.session_epoch;
                self.logged_out = true;
                self.cancel_all_transport();
                let _ = self.worker.send(IosWorkerCommand::Logout {
                    session_epoch: current_epoch,
                });
                effects = reduce(&mut self.app, Action::LogoutAndPurge { reason });
                self.worker
                    .sync_session_epoch(self.app.session.scope.session_epoch);
                self.observe_ws_connected = false;
                self.reauth_required = true;
                self.pending_reauth_on_resume = true;
                self.available_models.clear();
                self.app.browser_observe.wipe();
                self.observe_wipe_count = self.observe_wipe_count.saturating_add(1);
            }
            IosAction::OpenHome => {
                effects = reduce(&mut self.app, Action::OpenHome);
                self.mobile_layout.channel_drawer_open = false;
                self.execute_effects(&effects, 0);
            }
            IosAction::SelectSpace { space_id } => {
                effects = reduce(
                    &mut self.app,
                    Action::SelectSpace {
                        space_id: space_id.clone(),
                    },
                );
                self.mobile_layout.space_rail_orientation = SpaceRailOrientation::LeftVertical;
                self.mobile_layout.channel_drawer_edge = ChannelDrawerEdge::Left;
                self.mobile_layout.channel_drawer_open = true;
                self.execute_effects(&effects, 0);
                if self.is_authenticated_and_ready() {
                    let _ = self.worker.send(IosWorkerCommand::LoadSpaceChannels {
                        session_epoch: self.app.session.scope.session_epoch,
                        space_id,
                    });
                }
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
                self.execute_effects(&effects, 0);
            }
            IosAction::ToggleChannelDrawer => {
                self.mobile_layout.channel_drawer_open = !self.mobile_layout.channel_drawer_open;
            }
            IosAction::SetChannelDrawer { open } => {
                self.mobile_layout.channel_drawer_open = open;
            }
            IosAction::OpenSection { section } => {
                effects = reduce(&mut self.app, Action::OpenSection { section });
                self.execute_effects(&effects, 0);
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
                if !self.is_authenticated_and_ready() {
                    error =
                        Some("session must be server-verified before sending messages".to_owned());
                } else {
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
                    self.execute_effects(&effects, now_ms);
                }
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
                if self.logged_out {
                    error = Some("cannot reconnect streams after logout".to_string());
                } else if self.reauth_required {
                    error = Some(
                        "cannot connect streams while re-authorization is required".to_string(),
                    );
                } else if !matches!(self.app.session.status, AuthStatus::Authenticated) {
                    error = Some(
                        "server-verified session required before connecting streams".to_string(),
                    );
                } else {
                    if connect_sse {
                        if let Some(channel_id) = self
                            .app
                            .navigation
                            .active_channel_id()
                            .map(str::to_owned)
                            .or_else(|| self.app.chat.channel_id.clone())
                        {
                            self.start_real_sse_stream(
                                self.app.session.scope.session_epoch,
                                channel_id,
                                self.app.sse.last_event_id().map(str::to_owned),
                            );
                        } else {
                            error = Some(
                                "active channel required before connecting SSE stream".to_string(),
                            );
                        }
                    }
                    if connect_observe_ws {
                        if self.app.browser_observe.production_hard_off {
                            error = Some(
                                "browser observation is hard-off by default in production"
                                    .to_string(),
                            );
                            self.observe_ws_connected = false;
                        } else {
                            self.observe_ws_connected = false;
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
                #[cfg(debug_assertions)]
                {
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
                #[cfg(not(debug_assertions))]
                {
                    error = Some("seed_demo_workspace is disabled in release builds".to_string());
                }
            }
        }

        // Re-assert fail-closed Studio WASM invariant.
        self.app.studio.wasm_enabled = false;
        self.app.session.capabilities.wasm_guest_enabled = false;

        IosDispatchResponse {
            ok: error.is_none(),
            error,
            navigation_allowed,
            surface_valid,
            effect_count: effects.len(),
            state: self.snapshot(),
        }
    }

    /// Drains asynchronous worker events without blocking and applies them to `client-core::AppState`.
    pub fn poll_events(&mut self) -> IosPollEventsResponse {
        let raw_events = self.worker.drain_events();
        let mut summaries = Vec::with_capacity(raw_events.len());

        for evt in raw_events {
            let current_epoch = self.app.session.scope.session_epoch;
            match evt {
                IosWorkerEvent::SessionVerified {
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
                    if session_epoch != current_epoch || self.logged_out {
                        continue;
                    }
                    self.reauth_required = false;
                    self.pending_reauth_on_resume = false;
                    let _ = reduce(
                        &mut self.app,
                        Action::LoginSucceeded {
                            auth_mode,
                            principal_label: principal_label.clone(),
                            account_id,
                            tenant_id,
                            workspace_id,
                            revocation_epoch,
                            capabilities,
                            csrf_token: csrf_token.map(SecretString::new),
                            expires_at_ms: None,
                        },
                    );
                    self.worker
                        .sync_session_epoch(self.app.session.scope.session_epoch);
                    summaries.push(IosPolledEventSummary {
                        kind: "session_verified".to_owned(),
                        detail: principal_label,
                    });
                }
                IosWorkerEvent::SessionVerificationFailed {
                    session_epoch,
                    reason,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    self.cancel_active_sse_stream();
                    self.observe_ws_connected = false;
                    self.app.browser_observe.wipe();
                    self.reauth_required = true;
                    let _ = reduce(
                        &mut self.app,
                        Action::AuthFailed {
                            reason: reason.clone(),
                        },
                    );
                    summaries.push(IosPolledEventSummary {
                        kind: "session_verification_failed".to_owned(),
                        detail: Some(reason),
                    });
                }
                IosWorkerEvent::WorkspaceLoaded {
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
                    self.app.navigation.spaces = spaces;
                    self.app.navigation.channels_by_space = channels_by_space;
                    self.app.navigation.personal_chats = chats;
                    self.sync_approvals_from_activity(&activity_items);
                    let _ = reduce(
                        &mut self.app,
                        Action::ActivityLoaded {
                            session_epoch,
                            items: activity_items,
                            badge_counts,
                        },
                    );
                    summaries.push(IosPolledEventSummary {
                        kind: "workspace_loaded".to_owned(),
                        detail: Some(format!("spaces={}", self.app.navigation.spaces.len())),
                    });
                }
                IosWorkerEvent::SpacesLoaded {
                    session_epoch,
                    spaces,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    let count = spaces.len();
                    self.app.navigation.spaces = spaces;
                    summaries.push(IosPolledEventSummary {
                        kind: "spaces_loaded".to_owned(),
                        detail: Some(format!("spaces={count}")),
                    });
                }
                IosWorkerEvent::SpaceChannelsLoaded {
                    session_epoch,
                    space_id,
                    channels,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    let count = channels.len();
                    self.app
                        .navigation
                        .channels_by_space
                        .insert(space_id.clone(), channels);
                    summaries.push(IosPolledEventSummary {
                        kind: "space_channels_loaded".to_owned(),
                        detail: Some(format!("{space_id}:{count}")),
                    });
                }
                IosWorkerEvent::ChatsLoaded {
                    session_epoch,
                    chats,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    let count = chats.len();
                    self.app.navigation.personal_chats = chats;
                    summaries.push(IosPolledEventSummary {
                        kind: "chats_loaded".to_owned(),
                        detail: Some(format!("chats={count}")),
                    });
                }
                IosWorkerEvent::ActivityLoaded {
                    session_epoch,
                    items,
                    badge_counts,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    let count = items.len();
                    self.sync_approvals_from_activity(&items);
                    let _ = reduce(
                        &mut self.app,
                        Action::ActivityLoaded {
                            session_epoch,
                            items,
                            badge_counts,
                        },
                    );
                    summaries.push(IosPolledEventSummary {
                        kind: "activity_loaded".to_owned(),
                        detail: Some(format!("items={count}")),
                    });
                }
                IosWorkerEvent::ModelsLoaded {
                    session_epoch,
                    models,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    let count = models.len();
                    self.available_models = models;
                    summaries.push(IosPolledEventSummary {
                        kind: "models_loaded".to_owned(),
                        detail: Some(format!("models={count}")),
                    });
                }
                IosWorkerEvent::StudioStateLoaded {
                    session_epoch,
                    active_release_id,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    self.app.studio.wasm_enabled = false;
                    summaries.push(IosPolledEventSummary {
                        kind: "studio_state_loaded".to_owned(),
                        detail: active_release_id,
                    });
                }
                IosWorkerEvent::MessagesLoaded {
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
                    let _ = reduce(
                        &mut self.app,
                        Action::MessagesPageLoaded {
                            session_epoch,
                            channel_id: channel_id.clone(),
                            items,
                            page_info,
                            preserve_older,
                        },
                    );
                    summaries.push(IosPolledEventSummary {
                        kind: "messages_loaded".to_owned(),
                        detail: Some(format!("{channel_id}:{count}")),
                    });
                }
                IosWorkerEvent::MessageSent {
                    session_epoch,
                    channel_id,
                    logical_op_id,
                    message,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    let msg_id = message.id.clone();
                    if self.app.chat.channel_id.as_deref() == Some(channel_id.as_str())
                        || self.app.chat.channel_id.is_none()
                    {
                        self.app.chat.channel_id = Some(channel_id);
                        if !self.app.chat.messages.iter().any(|m| m.id == msg_id) {
                            self.app.chat.messages.push(*message);
                        }
                    }
                    let _ = reduce(
                        &mut self.app,
                        Action::ReconcileOperation {
                            logical_op_id,
                            server_confirmed: true,
                            now_ms: 0,
                        },
                    );
                    summaries.push(IosPolledEventSummary {
                        kind: "message_sent".to_owned(),
                        detail: Some(msg_id),
                    });
                }
                IosWorkerEvent::MessageSendFailed {
                    session_epoch,
                    logical_op_id,
                    reason,
                    outcome_unknown,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    if !outcome_unknown {
                        let _ = reduce(
                            &mut self.app,
                            Action::ReconcileOperation {
                                logical_op_id,
                                server_confirmed: false,
                                now_ms: 0,
                            },
                        );
                    }
                    summaries.push(IosPolledEventSummary {
                        kind: "message_send_failed".to_owned(),
                        detail: Some(reason),
                    });
                }
                IosWorkerEvent::PersonalChatCreated {
                    session_epoch,
                    chat,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    let chat_id = chat.chat_id.clone();
                    let channel_id = chat.channel_id.clone();
                    if !self
                        .app
                        .navigation
                        .personal_chats
                        .iter()
                        .any(|c| c.chat_id == chat_id)
                    {
                        self.app.navigation.personal_chats.push(chat);
                    }
                    self.app.navigation.section = PrimarySection::PersonalChat {
                        chat_id: chat_id.clone(),
                        channel_id: channel_id.clone(),
                    };
                    self.app.chat.channel_id = Some(channel_id.clone());
                    summaries.push(IosPolledEventSummary {
                        kind: "personal_chat_created".to_owned(),
                        detail: Some(format!("{chat_id}:{channel_id}")),
                    });
                }
                IosWorkerEvent::AttachmentUploadProgress {
                    session_epoch,
                    local_id,
                    upload_id,
                    uploaded_bytes,
                    total_bytes,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    if let Some(att) = self
                        .app
                        .chat
                        .attachments
                        .iter_mut()
                        .find(|a| a.local_id == local_id)
                    {
                        att.upload_id = Some(upload_id);
                        att.progress_bytes = uploaded_bytes.min(total_bytes);
                        att.status = AttachmentUploadStatus::Uploading;
                    }
                    summaries.push(IosPolledEventSummary {
                        kind: "attachment_upload_progress".to_owned(),
                        detail: Some(format!("{uploaded_bytes}/{total_bytes}")),
                    });
                }
                IosWorkerEvent::AttachmentUploaded {
                    session_epoch,
                    local_id,
                    upload_id,
                    artifact_id,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    if let Some(att) = self
                        .app
                        .chat
                        .attachments
                        .iter_mut()
                        .find(|a| a.local_id == local_id)
                    {
                        att.upload_id = Some(upload_id);
                        att.artifact_id = Some(artifact_id.clone());
                        att.progress_bytes = att.byte_length;
                        att.status = AttachmentUploadStatus::Completed;
                    }
                    summaries.push(IosPolledEventSummary {
                        kind: "attachment_uploaded".to_owned(),
                        detail: Some(artifact_id),
                    });
                }
                IosWorkerEvent::AttachmentUploadFailed {
                    session_epoch,
                    local_id,
                    reason,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    if let Some(att) = self
                        .app
                        .chat
                        .attachments
                        .iter_mut()
                        .find(|a| a.local_id == local_id)
                    {
                        att.status = AttachmentUploadStatus::Failed {
                            reason: reason.clone(),
                        };
                    }
                    summaries.push(IosPolledEventSummary {
                        kind: "attachment_upload_failed".to_owned(),
                        detail: Some(reason),
                    });
                }
                IosWorkerEvent::ArtifactDownloaded {
                    session_epoch,
                    artifact_id,
                    mime_type,
                    bytes,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    let _ = reduce(
                        &mut self.app,
                        Action::ArtifactPreviewLoaded {
                            session_epoch,
                            artifact_id: artifact_id.clone(),
                            mime_type,
                            bytes,
                        },
                    );
                    summaries.push(IosPolledEventSummary {
                        kind: "artifact_downloaded".to_owned(),
                        detail: Some(artifact_id),
                    });
                }
                IosWorkerEvent::ApprovalSettled {
                    session_epoch,
                    approval_id,
                    logical_op_id,
                    result,
                    now_ms,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    let _ = reduce(
                        &mut self.app,
                        Action::ApprovalDecisionSettled {
                            session_epoch,
                            approval_id: approval_id.clone(),
                            logical_op_id,
                            result,
                            now_ms,
                        },
                    );
                    summaries.push(IosPolledEventSummary {
                        kind: "approval_settled".to_owned(),
                        detail: Some(approval_id),
                    });
                }
                IosWorkerEvent::SseConnected {
                    session_epoch,
                    channel_id,
                } => {
                    if session_epoch != current_epoch || self.reauth_required || self.logged_out {
                        continue;
                    }
                    self.sse_connected = true;
                    summaries.push(IosPolledEventSummary {
                        kind: "sse_connected".to_owned(),
                        detail: Some(channel_id),
                    });
                }
                IosWorkerEvent::SseEvent {
                    session_epoch,
                    event,
                } => {
                    if session_epoch != current_epoch || self.reauth_required || self.logged_out {
                        continue;
                    }
                    let effects = reduce(
                        &mut self.app,
                        Action::SseEventReceived {
                            session_epoch,
                            event,
                        },
                    );
                    self.execute_effects(&effects, 0);
                    let _ = reduce(&mut self.app, Action::DrainSseQueue { max_items: 32 });
                    summaries.push(IosPolledEventSummary {
                        kind: "sse_event".to_owned(),
                        detail: None,
                    });
                }
                IosWorkerEvent::SseHttpStatus {
                    session_epoch,
                    status_code,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    let effects = reduce(
                        &mut self.app,
                        Action::SseHttpStatus {
                            session_epoch,
                            status_code,
                        },
                    );
                    self.execute_effects(&effects, 0);
                    summaries.push(IosPolledEventSummary {
                        kind: "sse_http_status".to_owned(),
                        detail: Some(status_code.to_string()),
                    });
                }
                IosWorkerEvent::SseDisconnected {
                    session_epoch,
                    reason,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    self.sse_connected = false;
                    summaries.push(IosPolledEventSummary {
                        kind: "sse_disconnected".to_owned(),
                        detail: Some(reason),
                    });
                }
                IosWorkerEvent::LoggedOut { .. } => {
                    self.sse_connected = false;
                    self.observe_ws_connected = false;
                    self.logged_out = true;
                    summaries.push(IosPolledEventSummary {
                        kind: "logged_out".to_owned(),
                        detail: None,
                    });
                }
                IosWorkerEvent::RetryScheduled {
                    session_epoch,
                    operation,
                    status,
                    attempt,
                    delay_ms,
                } => {
                    if session_epoch != current_epoch {
                        continue;
                    }
                    summaries.push(IosPolledEventSummary {
                        kind: "retry_scheduled".to_owned(),
                        detail: Some(format!(
                            "{operation}:status={status}:attempt={attempt}:delay_ms={delay_ms}"
                        )),
                    });
                }
                IosWorkerEvent::TransportError {
                    operation, message, ..
                } => {
                    summaries.push(IosPolledEventSummary {
                        kind: "transport_error".to_owned(),
                        detail: Some(format!("{operation}: {message}")),
                    });
                }
            }
        }

        self.app.studio.wasm_enabled = false;
        self.app.session.capabilities.wasm_guest_enabled = false;

        IosPollEventsResponse {
            ok: true,
            event_count: summaries.len(),
            events: summaries,
            state: self.snapshot(),
        }
    }

    fn sync_approvals_from_activity(&mut self, items: &[client_core::ActivityItem]) {
        for item in items {
            if item.kind == ActivityItemKind::Approval {
                self.app
                    .activity
                    .approvals
                    .entry(item.id.clone())
                    .or_insert_with(|| ApprovalItem {
                        approval_id: item.id.clone(),
                        task_id: item.task_id.clone().unwrap_or_else(|| "task-0".to_owned()),
                        summary: item.title.clone(),
                        request_sha256: format!("sha256:{}", item.id),
                        record_version: 1,
                        goal_revision: 1,
                        expires_at_ms: None,
                        status: ApprovalStatus::Pending,
                        idempotency_key: None,
                        last_error: None,
                    });
            }
        }
    }
}
