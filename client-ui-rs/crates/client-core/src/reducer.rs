use crate::activity::{ActivityBadgeCounts, ActivityItem, ApprovalStatus, WorkspaceActivityState};
use crate::browser_observe::{BrowserObserveState, ObserveFrameMeta, ObserveFreshness};
use crate::chat::{
    AttachmentDraft, ChatMessage, ChatTimelineState, KeysetPageInfo, StreamDeltaInput,
};
use crate::idempotency::{IdempotencyError, IdempotencyTracker, OperationKind, SessionScopeKey};
use crate::navigation::{ComposerPlacement, NavigationState, PrimarySection, RightPanel};
use crate::ports::SecretString;
use crate::product_workspace::ProductWorkspaceState;
use crate::session::{AuthMode, AuthStatus, AuthenticatedSessionInput, Capabilities, SessionState};
use crate::sse::{
    SseEventKind, SseIncomingEvent, SseIngestOutcome, SseIngestionQueue, SseRecoveryAction,
};
use crate::studio::{StudioPackageKind, StudioReleaseRecord, StudioState};
use client_theme::{ThemeSnapshot, builtin_dark};
use serde::{Deserialize, Serialize};

/// Outcome of an approval decision network call.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ApprovalSettleResult {
    ConfirmedApproved,
    ConfirmedRejected,
    Expired,
    TimedOut { reason: String },
    TransportUnknown { reason: String },
}

/// Complete platform-agnostic application state owned by `client-core`.
#[derive(Debug, Clone)]
pub struct AppState {
    pub session: SessionState,
    pub navigation: NavigationState,
    pub chat: ChatTimelineState,
    pub activity: WorkspaceActivityState,
    pub browser_observe: BrowserObserveState,
    pub studio: StudioState,
    pub idempotency: IdempotencyTracker,
    pub sse: SseIngestionQueue,
    pub active_theme: ThemeSnapshot,
    pub workspace: ProductWorkspaceState,
}

impl Default for AppState {
    fn default() -> Self {
        Self {
            session: SessionState::default(),
            navigation: NavigationState::default(),
            chat: ChatTimelineState::default(),
            activity: WorkspaceActivityState::default(),
            browser_observe: BrowserObserveState::default(),
            studio: StudioState::default(),
            idempotency: IdempotencyTracker::default(),
            sse: SseIngestionQueue::default(),
            active_theme: builtin_dark(),
            workspace: ProductWorkspaceState::default(),
        }
    }
}

/// Typed user / system / network events dispatched into [`reduce`].
#[derive(Debug, Clone)]
pub enum Action {
    // --- Session & Scope ---
    LoginSucceeded {
        auth_mode: AuthMode,
        principal_label: Option<String>,
        account_id: String,
        tenant_id: Option<String>,
        workspace_id: String,
        revocation_epoch: u64,
        capabilities: Capabilities,
        csrf_token: Option<SecretString>,
        expires_at_ms: Option<u64>,
    },
    AuthFailed {
        reason: String,
    },
    LogoutAndPurge {
        reason: Option<String>,
    },
    SwitchAccountOrWorkspace {
        account_id: String,
        tenant_id: Option<String>,
        workspace_id: String,
    },
    RevocationEpochObserved {
        session_epoch: u64,
        revocation_epoch: u64,
    },
    RegisterObjectUrl {
        url: String,
    },

    // --- Navigation ---
    OpenHome,
    SelectSpace {
        space_id: String,
    },
    SelectChannel {
        space_id: String,
        channel_id: String,
    },
    SelectPersonalChat {
        chat_id: String,
        channel_id: String,
    },
    OpenSection {
        section: PrimarySection,
    },
    OpenRightPanel {
        panel: RightPanel,
    },
    CloseRightPanel,
    HistoryHoverStart {
        now_ms: u64,
    },
    HistoryHoverTick {
        now_ms: u64,
    },
    HistoryHoverCancel,
    HistoryTapToggle,
    CloseHistoryOverlay,

    // --- Chat & IME & Keyset ---
    UpdateDraft {
        text: String,
    },
    ImeCompositionStart,
    ImeCompositionEnd {
        now_ms: u64,
    },
    SelectModel {
        model: String,
    },
    AddAttachmentDraft {
        draft: AttachmentDraft,
    },
    RemoveAttachmentDraft {
        local_id: String,
    },
    SubmitDraft {
        logical_op_id: String,
        now_ms: u64,
    },
    MessagesPageLoaded {
        session_epoch: u64,
        channel_id: String,
        items: Vec<ChatMessage>,
        page_info: KeysetPageInfo,
        preserve_older: bool,
    },
    TogglePinMessage {
        message_id: String,
    },
    DeleteMessage {
        message_id: String,
    },
    SetChatSearchQuery {
        query: String,
    },

    // --- SSE ---
    SseEventReceived {
        session_epoch: u64,
        event: SseIncomingEvent,
    },
    SseHttpStatus {
        session_epoch: u64,
        status_code: u16,
    },
    DrainSseQueue {
        max_items: usize,
    },

    // --- Activity / Approvals / Artifacts ---
    ActivityLoaded {
        session_epoch: u64,
        items: Vec<ActivityItem>,
        badge_counts: ActivityBadgeCounts,
    },
    SubmitApprovalDecision {
        approval_id: String,
        logical_op_id: String,
        approved: bool,
        now_ms: u64,
    },
    ApprovalDecisionSettled {
        session_epoch: u64,
        approval_id: String,
        logical_op_id: String,
        result: ApprovalSettleResult,
        now_ms: u64,
    },
    TickApprovals {
        now_ms: u64,
    },
    ArtifactPreviewLoaded {
        session_epoch: u64,
        artifact_id: String,
        mime_type: String,
        bytes: Vec<u8>,
    },

    // --- Browser Observe & Takeover ---
    BrowserObserveFrameReceived {
        session_epoch: u64,
        task_id: String,
        revocation_epoch: u64,
        meta: ObserveFrameMeta,
        bytes: Vec<u8>,
    },
    BrowserObserveFreshnessChanged {
        session_epoch: u64,
        freshness: ObserveFreshness,
    },
    AppVisibilityChanged {
        visible: bool,
    },
    AppBackgrounded,
    WindowMinimized,
    RequestBrowserTakeover {
        session_id: String,
    },
    ActivateBrowserTakeover {
        session_id: String,
    },

    // --- Studio ---
    StudioStartDraft {
        draft_id: String,
        package_kind: StudioPackageKind,
        prompt: String,
    },
    StudioCandidateGenerated {
        session_epoch: u64,
        raw_json: String,
    },
    StudioRepairCandidate {
        session_epoch: u64,
        raw_json: String,
    },
    StudioApproveDraft {
        expected_sha256: String,
    },
    StudioPersistApprovedDraft,
    StudioActivateRelease {
        session_epoch: u64,
        release: StudioReleaseRecord,
    },
    StudioRevokeRelease {
        release_id: String,
    },
    StudioRollbackToLkg {
        confirm_reauth: bool,
    },

    // --- Idempotency Reconciliation ---
    ReconcileOperation {
        logical_op_id: String,
        server_confirmed: bool,
        now_ms: u64,
    },
}

/// Typed side-effect commands produced by [`reduce`] for the platform shell/transport layer.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Effect {
    CancelAllInFlightRequests {
        reason: String,
    },
    CloseSseStream,
    CloseBrowserObserveSocket,
    PurgeSecretStore,
    PurgeKvPrefix {
        prefix: String,
    },
    RevokeObjectUrls {
        urls: Vec<String>,
    },
    FetchChannelMessages {
        session_epoch: u64,
        channel_id: String,
        thread_id: Option<String>,
        before: Option<String>,
        after: Option<String>,
    },
    CreatePersonalChatAndPostMessage {
        session_epoch: u64,
        chat_id: String,
        channel_id: String,
        content: String,
        model: Option<String>,
        artifact_ids: Vec<String>,
        idempotency_key: String,
        logical_op_id: String,
    },
    PostMessage {
        session_epoch: u64,
        channel_id: String,
        thread_id: Option<String>,
        content: String,
        model: Option<String>,
        artifact_ids: Vec<String>,
        idempotency_key: String,
        logical_op_id: String,
    },
    ConnectSseStream {
        session_epoch: u64,
        channel_id: String,
        last_event_id: Option<String>,
    },
    ReloadFullSnapshot {
        session_epoch: u64,
        reason: String,
    },
    PostApprovalDecision {
        session_epoch: u64,
        approval_id: String,
        decision: String,
        request_sha256: String,
        record_version: u64,
        goal_revision: u64,
        idempotency_key: String,
        logical_op_id: String,
    },
    PersistStudioRelease {
        session_epoch: u64,
        draft_id: String,
        artifact_sha256: String,
    },
    RollbackStudioToLkg {
        session_epoch: u64,
        release_id: Option<String>,
    },
    EmitNotice {
        message: String,
    },
}

/// Synchronously purges ALL user/tenant/workspace state on logout or session revocation
/// and increments `session_epoch` so stale in-flight responses are discarded.
pub fn logout_and_purge(state: &mut AppState, reason: Option<String>) -> Vec<Effect> {
    let status = match reason {
        Some(r) => AuthStatus::NeedsReauth { reason: r },
        None => AuthStatus::Unauthenticated,
    };

    let object_urls = state.session.purge_and_bump_epoch(status);
    state.navigation.purge();
    state.chat.purge();
    state.activity.purge();
    state.browser_observe.purge();
    state.studio.purge();
    state.workspace.purge();
    state.idempotency.purge();
    state.sse.purge();
    state.active_theme = builtin_dark();

    let mut effects = vec![
        Effect::CancelAllInFlightRequests {
            reason: "logout_and_purge".to_owned(),
        },
        Effect::CloseSseStream,
        Effect::CloseBrowserObserveSocket,
        Effect::PurgeSecretStore,
        Effect::PurgeKvPrefix {
            prefix: "cache:".to_owned(),
        },
    ];
    if !object_urls.is_empty() {
        effects.push(Effect::RevokeObjectUrls { urls: object_urls });
    }
    effects
}

/// Synchronously purges all previous account/workspace state, bumps `session_epoch`,
/// and transitions to `Authenticating` for the target account/workspace.
pub fn switch_account_or_workspace(
    state: &mut AppState,
    account_id: String,
    tenant_id: Option<String>,
    workspace_id: String,
) -> Vec<Effect> {
    let object_urls = state
        .session
        .purge_and_bump_epoch(AuthStatus::Authenticating);
    state.session.scope.account_id = Some(account_id);
    state.session.scope.tenant_id = tenant_id;
    state.session.scope.workspace_id = Some(workspace_id);

    state.navigation.purge();
    state.chat.purge();
    state.activity.purge();
    state.browser_observe.purge();
    state.studio.purge();
    state.workspace.purge();
    state.idempotency.purge();
    state.sse.purge();
    state.active_theme = builtin_dark();

    let mut effects = vec![
        Effect::CancelAllInFlightRequests {
            reason: "switch_account_or_workspace".to_owned(),
        },
        Effect::CloseSseStream,
        Effect::CloseBrowserObserveSocket,
        Effect::PurgeKvPrefix {
            prefix: "cache:".to_owned(),
        },
    ];
    if !object_urls.is_empty() {
        effects.push(Effect::RevokeObjectUrls { urls: object_urls });
    }
    effects
}

/// Pure, deterministic state transition function.
pub fn reduce(state: &mut AppState, action: Action) -> Vec<Effect> {
    match action {
        Action::LoginSucceeded {
            auth_mode,
            principal_label,
            account_id,
            tenant_id,
            workspace_id,
            revocation_epoch,
            capabilities,
            csrf_token,
            expires_at_ms,
        } => {
            state
                .session
                .apply_authenticated_session(AuthenticatedSessionInput {
                    auth_mode,
                    principal_label,
                    account_id,
                    tenant_id,
                    workspace_id,
                    revocation_epoch,
                    capabilities,
                    csrf_token,
                    expires_at_ms,
                });
            state.studio.revocation_epoch = state.studio.revocation_epoch.max(revocation_epoch);
            Vec::new()
        }

        Action::AuthFailed { reason } => logout_and_purge(state, Some(reason)),

        Action::LogoutAndPurge { reason } => logout_and_purge(state, reason),

        Action::SwitchAccountOrWorkspace {
            account_id,
            tenant_id,
            workspace_id,
        } => switch_account_or_workspace(state, account_id, tenant_id, workspace_id),

        Action::RevocationEpochObserved {
            session_epoch,
            revocation_epoch,
        } => {
            if state.session.scope.is_stale_response(session_epoch, None) {
                return Vec::new();
            }
            if state
                .session
                .scope
                .advance_revocation_epoch(revocation_epoch)
            {
                state.browser_observe.on_revocation_epoch(revocation_epoch);
                state.studio.revocation_epoch = state.studio.revocation_epoch.max(revocation_epoch);
                return logout_and_purge(
                    state,
                    Some(format!("session revoked (epoch {revocation_epoch})")),
                );
            }
            Vec::new()
        }

        Action::RegisterObjectUrl { url } => {
            state.session.register_object_url(url);
            Vec::new()
        }

        Action::OpenHome => {
            state.navigation.open_home();
            state.session.scope.channel_id = None;
            state.chat.channel_id = None;
            state.chat.thread_id = None;
            state.chat.clear_messages();
            state.chat.active_streams.clear();
            Vec::new()
        }

        Action::SelectSpace { space_id } => {
            let main_channel = state.navigation.select_space(&space_id);
            state.session.scope.channel_id = main_channel.clone();
            state.chat.channel_id = main_channel.clone();
            state.chat.thread_id = None;
            state.chat.clear_messages();
            state.chat.active_streams.clear();
            if let Some(channel_id) = main_channel {
                let epoch = state.session.scope.session_epoch;
                vec![
                    Effect::FetchChannelMessages {
                        session_epoch: epoch,
                        channel_id: channel_id.clone(),
                        thread_id: None,
                        before: None,
                        after: None,
                    },
                    Effect::ConnectSseStream {
                        session_epoch: epoch,
                        channel_id,
                        last_event_id: None,
                    },
                ]
            } else {
                Vec::new()
            }
        }

        Action::SelectChannel {
            space_id,
            channel_id,
        } => {
            state
                .navigation
                .select_channel(space_id, channel_id.clone());
            state.session.scope.channel_id = Some(channel_id.clone());
            state.chat.channel_id = Some(channel_id.clone());
            state.chat.thread_id = None;
            state.chat.clear_messages();
            state.chat.active_streams.clear();
            let epoch = state.session.scope.session_epoch;
            vec![
                Effect::FetchChannelMessages {
                    session_epoch: epoch,
                    channel_id: channel_id.clone(),
                    thread_id: None,
                    before: None,
                    after: None,
                },
                Effect::ConnectSseStream {
                    session_epoch: epoch,
                    channel_id,
                    last_event_id: None,
                },
            ]
        }

        Action::SelectPersonalChat {
            chat_id,
            channel_id,
        } => {
            state
                .navigation
                .select_personal_chat(chat_id, channel_id.clone());
            state.session.scope.channel_id = Some(channel_id.clone());
            state.chat.channel_id = Some(channel_id.clone());
            state.chat.thread_id = None;
            state.chat.clear_messages();
            state.chat.active_streams.clear();
            let epoch = state.session.scope.session_epoch;
            vec![
                Effect::FetchChannelMessages {
                    session_epoch: epoch,
                    channel_id: channel_id.clone(),
                    thread_id: None,
                    before: None,
                    after: None,
                },
                Effect::ConnectSseStream {
                    session_epoch: epoch,
                    channel_id,
                    last_event_id: None,
                },
            ]
        }

        Action::OpenSection { section } => {
            state.navigation.open_section(section);
            Vec::new()
        }

        Action::OpenRightPanel { panel } => {
            if let RightPanel::BrowserObserve {
                ref session_id,
                ref task_id,
            } = panel
            {
                state.session.scope.task_id = Some(task_id.clone());
                state.browser_observe.bind_scope(
                    task_id.clone(),
                    session_id.clone(),
                    format!("sub-{session_id}"),
                    state.session.scope.revocation_epoch,
                );
            }
            state.navigation.open_right_panel(panel);
            Vec::new()
        }

        Action::CloseRightPanel => {
            if matches!(
                state.navigation.right_panel,
                RightPanel::BrowserObserve { .. }
            ) {
                state.browser_observe.wipe();
            }
            state.navigation.close_right_panel();
            Vec::new()
        }

        Action::HistoryHoverStart { now_ms } => {
            state.navigation.start_history_hover(now_ms);
            Vec::new()
        }

        Action::HistoryHoverTick { now_ms } => {
            state.navigation.tick_history_hover(now_ms);
            Vec::new()
        }

        Action::HistoryHoverCancel => {
            state.navigation.cancel_history_hover();
            Vec::new()
        }

        Action::HistoryTapToggle => {
            state.navigation.toggle_history_tap();
            Vec::new()
        }

        Action::CloseHistoryOverlay => {
            state.navigation.close_history_overlay();
            Vec::new()
        }

        Action::UpdateDraft { text } => {
            state.chat.draft_text = text;
            Vec::new()
        }

        Action::ImeCompositionStart => {
            state.chat.ime_guard.on_composition_start();
            Vec::new()
        }

        Action::ImeCompositionEnd { now_ms } => {
            state.chat.ime_guard.on_composition_end(now_ms);
            Vec::new()
        }

        Action::SelectModel { model } => {
            state.chat.selected_model = Some(model);
            Vec::new()
        }

        Action::AddAttachmentDraft { draft } => {
            if let Some(ref url) = draft.preview_object_url {
                state.session.register_object_url(url.clone());
            }
            state.chat.attachments.push(draft);
            Vec::new()
        }

        Action::RemoveAttachmentDraft { local_id } => {
            state.chat.attachments.retain(|a| a.local_id != local_id);
            Vec::new()
        }

        Action::SubmitDraft {
            logical_op_id,
            now_ms,
        } => {
            if !state.session.is_authenticated() || !state.session.capabilities.can_send_messages {
                return vec![Effect::EmitNotice {
                    message: "cannot send message without server-granted permission".to_owned(),
                }];
            }
            if !state.chat.can_submit_draft(now_ms) {
                return Vec::new();
            }

            let content = state.chat.draft_text.trim().to_owned();
            let artifact_ids: Vec<String> = state
                .chat
                .attachments
                .iter()
                .filter_map(|a| a.artifact_id.clone())
                .collect();
            let model = state.chat.selected_model.clone();
            let sc = &state.session.scope;
            let epoch = sc.session_epoch;
            let idem_scope = SessionScopeKey {
                tenant_id: sc.tenant_id.clone().unwrap_or_default(),
                account_id: sc.account_id.clone().unwrap_or_default(),
                workspace_id: sc.workspace_id.clone().unwrap_or_default(),
                session_epoch: 0,
                revocation_epoch: sc.revocation_epoch,
            };

            let base_op_id = logical_op_id
                .rsplit_once(":attempt=")
                .map_or(logical_op_id.as_str(), |(base, _)| base);
            if let Some(existing) = state.idempotency.find_unresolved_for_base(base_op_id)
                && existing.logical_op_id != logical_op_id
            {
                let message = match existing.outcome {
                    crate::idempotency::OperationOutcome::Pending => format!(
                        "operation '{}' is already in flight (key {})",
                        existing.logical_op_id, existing.idempotency_key
                    ),
                    crate::idempotency::OperationOutcome::ProtocolErrorAfterPossibleCommit {
                        http_status,
                        ..
                    } => format!(
                        "operation '{}' encountered HTTP {} after possible commit; reconciliation required (key {})",
                        existing.logical_op_id, http_status, existing.idempotency_key
                    ),
                    _ => "message delivery status is UNKNOWN; reconciliation required before retry"
                        .to_owned(),
                };
                return vec![Effect::EmitNotice { message }];
            }

            let payload = format!(
                "{}|{}|{}",
                content,
                model.as_deref().unwrap_or(""),
                artifact_ids.join(",")
            );
            let idempotency_key = match state.idempotency.begin_scoped(
                &logical_op_id,
                OperationKind::SendMessage,
                payload.as_bytes(),
                &idem_scope,
                now_ms,
            ) {
                Ok(key) => key,
                Err(IdempotencyError::LockedUnknown { .. }) => {
                    return vec![Effect::EmitNotice {
                        message: "message delivery status is UNKNOWN; reconciliation required before retry".to_owned(),
                    }];
                }
                Err(err) => {
                    return vec![Effect::EmitNotice {
                        message: err.to_string(),
                    }];
                }
            };

            state.chat.draft_text.clear();
            state.chat.attachments.clear();

            if state.navigation.section == PrimarySection::Home
                && state.navigation.composer_placement == ComposerPlacement::Centered
            {
                let chat_id = format!("chat-{logical_op_id}");
                let channel_id = format!("ch-{logical_op_id}");
                state
                    .navigation
                    .transition_home_to_chat(chat_id.clone(), channel_id.clone());
                state.session.scope.channel_id = Some(channel_id.clone());
                state.chat.channel_id = Some(channel_id.clone());
                return vec![Effect::CreatePersonalChatAndPostMessage {
                    session_epoch: epoch,
                    chat_id,
                    channel_id,
                    content,
                    model,
                    artifact_ids,
                    idempotency_key,
                    logical_op_id,
                }];
            }

            let Some(channel_id) = state
                .chat
                .channel_id
                .clone()
                .or_else(|| state.navigation.active_channel_id().map(str::to_owned))
            else {
                return Vec::new();
            };

            vec![Effect::PostMessage {
                session_epoch: epoch,
                channel_id,
                thread_id: state.chat.thread_id.clone(),
                content,
                model,
                artifact_ids,
                idempotency_key,
                logical_op_id,
            }]
        }

        Action::MessagesPageLoaded {
            session_epoch,
            channel_id,
            items,
            page_info,
            preserve_older,
        } => {
            if state.session.scope.is_stale_response(session_epoch, None) {
                return Vec::new();
            }
            if state.chat.channel_id.as_deref() != Some(channel_id.as_str()) {
                return Vec::new();
            }
            state.chat.merge_page(items, page_info, preserve_older);
            Vec::new()
        }

        Action::TogglePinMessage { message_id } => {
            state.chat.toggle_pin_message(&message_id);
            Vec::new()
        }

        Action::DeleteMessage { message_id } => {
            state.chat.delete_message(&message_id);
            Vec::new()
        }

        Action::SetChatSearchQuery { query } => {
            state.chat.set_search_query(query);
            Vec::new()
        }

        Action::SseEventReceived {
            session_epoch,
            event,
        } => {
            if state.session.scope.is_stale_response(session_epoch, None) {
                return Vec::new();
            }
            if let SseIngestOutcome::RevocationFenceTriggered { new_epoch } =
                state.sse.ingest(event)
            {
                state.session.scope.advance_revocation_epoch(new_epoch);
                state.browser_observe.on_revocation_epoch(new_epoch);
                return logout_and_purge(
                    state,
                    Some(format!(
                        "SSE revocation fence triggered (epoch {new_epoch})"
                    )),
                );
            }
            Vec::new()
        }

        Action::SseHttpStatus {
            session_epoch,
            status_code,
        } => {
            if state.session.scope.is_stale_response(session_epoch, None) {
                return Vec::new();
            }
            if status_code == 401 || status_code == 403 {
                return logout_and_purge(
                    state,
                    Some(format!("SSE authentication rejected ({status_code})")),
                );
            }
            if let Some(SseRecoveryAction::FullSnapshotReload { reason }) =
                state.sse.on_http_status(status_code)
            {
                state.chat.begin_full_snapshot_resync();
                return vec![Effect::ReloadFullSnapshot {
                    session_epoch: state.session.scope.session_epoch,
                    reason,
                }];
            }
            Vec::new()
        }

        Action::DrainSseQueue { max_items } => {
            let drained = state.sse.drain_ready(max_items);
            let mut needs_authoritative_snapshot = false;
            for ev in drained {
                match ev.kind {
                    SseEventKind::MessageDelta {
                        run_id,
                        task_id,
                        reply_to_message_id,
                        chunk_id,
                        cursor,
                        seq,
                        delta,
                    } => {
                        state.chat.apply_stream_delta(StreamDeltaInput {
                            run_id,
                            task_id,
                            reply_to_message_id,
                            chunk_id,
                            cursor: Some(cursor),
                            seq,
                            delta,
                        });
                    }
                    SseEventKind::RunState {
                        run_id,
                        task_id,
                        state: run_state,
                        cursor,
                    } => {
                        let outcome = state.chat.apply_run_state_with_cursor(
                            run_id,
                            task_id,
                            run_state,
                            cursor.or(ev.event_id),
                        );
                        if outcome == crate::chat::RunStateApplyOutcome::NeedsAuthoritativeSnapshot
                        {
                            needs_authoritative_snapshot = true;
                        }
                    }
                    SseEventKind::MessageFinal { message } => {
                        state.chat.apply_message_final(*message);
                    }
                    SseEventKind::RevocationEpoch { .. } | SseEventKind::Heartbeat => {}
                }
            }
            if needs_authoritative_snapshot && !state.chat.authoritative_resync_pending {
                state.chat.authoritative_resync_pending = true;
                let epoch = state.session.scope.session_epoch;
                if let Some(channel_id) = state
                    .chat
                    .channel_id
                    .clone()
                    .or_else(|| state.navigation.active_channel_id().map(str::to_owned))
                {
                    return vec![Effect::FetchChannelMessages {
                        session_epoch: epoch,
                        channel_id,
                        thread_id: state.chat.thread_id.clone(),
                        before: None,
                        after: None,
                    }];
                }
                return vec![Effect::ReloadFullSnapshot {
                    session_epoch: epoch,
                    reason: "cursor-less run.state after Layer-2 eviction requires authoritative snapshot"
                        .to_owned(),
                }];
            }
            Vec::new()
        }

        Action::ActivityLoaded {
            session_epoch,
            items,
            badge_counts,
        } => {
            if state.session.scope.is_stale_response(session_epoch, None) {
                return Vec::new();
            }
            state.activity.feed = items;
            state.activity.badge_counts = badge_counts;
            Vec::new()
        }

        Action::SubmitApprovalDecision {
            approval_id,
            logical_op_id,
            approved,
            now_ms,
        } => {
            if !state.session.is_authenticated() || !state.session.capabilities.can_approve {
                return vec![Effect::EmitNotice {
                    message: "approval permission not granted by server".to_owned(),
                }];
            }
            let Some(approval) = state.activity.approvals.get_mut(&approval_id) else {
                return Vec::new();
            };
            if approval.expire_if_past(now_ms) || !approval.is_actionable(now_ms) {
                state.activity.recompute_badges();
                return vec![Effect::EmitNotice {
                    message: format!("approval '{approval_id}' is not actionable (fail-closed)"),
                }];
            }

            let decision = if approved { "APPROVED" } else { "REJECTED" }.to_owned();
            let payload = format!(
                "{}:{}:{}:{}",
                approval_id, decision, approval.request_sha256, approval.record_version
            );
            let sc = &state.session.scope;
            let epoch = sc.session_epoch;
            let idem_scope = SessionScopeKey {
                tenant_id: sc.tenant_id.clone().unwrap_or_default(),
                account_id: sc.account_id.clone().unwrap_or_default(),
                workspace_id: sc.workspace_id.clone().unwrap_or_default(),
                session_epoch: 0,
                revocation_epoch: sc.revocation_epoch,
            };
            let idempotency_key = match state.idempotency.begin_scoped(
                &logical_op_id,
                OperationKind::ApprovalDecision,
                payload.as_bytes(),
                &idem_scope,
                now_ms,
            ) {
                Ok(key) => key,
                Err(err) => {
                    return vec![Effect::EmitNotice {
                        message: err.to_string(),
                    }];
                }
            };

            approval.status = ApprovalStatus::Submitting;
            approval.idempotency_key = Some(idempotency_key.clone());
            let request_sha256 = approval.request_sha256.clone();
            let record_version = approval.record_version;
            let goal_revision = approval.goal_revision;
            state.activity.recompute_badges();

            vec![Effect::PostApprovalDecision {
                session_epoch: epoch,
                approval_id,
                decision,
                request_sha256,
                record_version,
                goal_revision,
                idempotency_key,
                logical_op_id,
            }]
        }

        Action::ApprovalDecisionSettled {
            session_epoch,
            approval_id,
            logical_op_id,
            result,
            now_ms,
        } => {
            if state.session.scope.is_stale_response(session_epoch, None) {
                return Vec::new();
            }
            if let Some(approval) = state.activity.approvals.get_mut(&approval_id) {
                match result {
                    ApprovalSettleResult::ConfirmedApproved => {
                        approval.status = ApprovalStatus::Approved;
                        approval.last_error = None;
                        let _ = state.idempotency.mark_succeeded(&logical_op_id, now_ms);
                    }
                    ApprovalSettleResult::ConfirmedRejected => {
                        approval.status = ApprovalStatus::Rejected;
                        approval.last_error = None;
                        let _ = state.idempotency.mark_succeeded(&logical_op_id, now_ms);
                    }
                    ApprovalSettleResult::Expired => {
                        approval.status = ApprovalStatus::Expired;
                        approval.last_error = Some("approval expired on server".to_owned());
                        let _ = state.idempotency.mark_failed_definitive(
                            &logical_op_id,
                            Some(409),
                            Some("APPROVAL_EXPIRED".to_owned()),
                            "expired".to_owned(),
                            now_ms,
                        );
                    }
                    ApprovalSettleResult::TimedOut { reason } => {
                        approval.mark_timed_out(reason.clone());
                        let _ = state
                            .idempotency
                            .mark_unknown(&logical_op_id, reason, now_ms);
                    }
                    ApprovalSettleResult::TransportUnknown { reason } => {
                        approval.mark_unknown_requires_reconcile(reason.clone());
                        let _ = state
                            .idempotency
                            .mark_unknown(&logical_op_id, reason, now_ms);
                    }
                }
                state.activity.recompute_badges();
            }
            Vec::new()
        }

        Action::TickApprovals { now_ms } => {
            state.activity.tick_expirations(now_ms);
            Vec::new()
        }

        Action::ArtifactPreviewLoaded {
            session_epoch,
            artifact_id,
            mime_type,
            bytes,
        } => {
            if state.session.scope.is_stale_response(session_epoch, None) {
                return Vec::new();
            }
            state
                .activity
                .apply_artifact_preview(&artifact_id, mime_type, bytes);
            Vec::new()
        }

        Action::BrowserObserveFrameReceived {
            session_epoch,
            task_id,
            revocation_epoch,
            meta,
            bytes,
        } => {
            if state
                .session
                .scope
                .is_stale_response(session_epoch, Some(revocation_epoch))
            {
                return Vec::new();
            }
            let _ = state
                .browser_observe
                .ingest_frame(&task_id, revocation_epoch, meta, bytes);
            Vec::new()
        }

        Action::BrowserObserveFreshnessChanged {
            session_epoch,
            freshness,
        } => {
            if state.session.scope.is_stale_response(session_epoch, None) {
                return Vec::new();
            }
            state.browser_observe.set_freshness(freshness);
            Vec::new()
        }

        Action::AppVisibilityChanged { visible } => {
            state.browser_observe.on_visibility_changed(visible);
            Vec::new()
        }

        Action::AppBackgrounded => {
            state.browser_observe.on_app_backgrounded();
            Vec::new()
        }

        Action::WindowMinimized => {
            state.browser_observe.on_window_minimized();
            Vec::new()
        }

        Action::RequestBrowserTakeover { session_id } => {
            if !state.session.capabilities.can_takeover_browser {
                return vec![Effect::EmitNotice {
                    message: "browser takeover not permitted".to_owned(),
                }];
            }
            state.browser_observe.request_takeover(session_id);
            Vec::new()
        }

        Action::ActivateBrowserTakeover { session_id } => {
            if !state.session.capabilities.can_takeover_browser {
                return Vec::new();
            }
            state.browser_observe.activate_takeover(session_id);
            Vec::new()
        }

        Action::StudioStartDraft {
            draft_id,
            package_kind,
            prompt,
        } => {
            state.studio.start_draft(draft_id, package_kind, prompt);
            Vec::new()
        }

        Action::StudioCandidateGenerated {
            session_epoch,
            raw_json,
        } => {
            if state.session.scope.is_stale_response(session_epoch, None) {
                return Vec::new();
            }
            if let Err(err) = state.studio.apply_generated_candidate(raw_json) {
                return vec![Effect::EmitNotice {
                    message: err.to_string(),
                }];
            }
            Vec::new()
        }

        Action::StudioRepairCandidate {
            session_epoch,
            raw_json,
        } => {
            if state.session.scope.is_stale_response(session_epoch, None) {
                return Vec::new();
            }
            if let Err(err) = state.studio.apply_repair_candidate(raw_json) {
                return vec![Effect::EmitNotice {
                    message: err.to_string(),
                }];
            }
            Vec::new()
        }

        Action::StudioApproveDraft { expected_sha256 } => {
            if !state.session.capabilities.can_manage_studio {
                return vec![Effect::EmitNotice {
                    message: "studio management permission not granted by server".to_owned(),
                }];
            }
            if let Err(err) = state.studio.approve_draft(&expected_sha256) {
                return vec![Effect::EmitNotice {
                    message: err.to_string(),
                }];
            }
            Vec::new()
        }

        Action::StudioPersistApprovedDraft => match state.studio.mark_persisted() {
            Ok((draft_id, artifact_sha256)) => vec![Effect::PersistStudioRelease {
                session_epoch: state.session.scope.session_epoch,
                draft_id,
                artifact_sha256,
            }],
            Err(err) => vec![Effect::EmitNotice {
                message: err.to_string(),
            }],
        },

        Action::StudioActivateRelease {
            session_epoch,
            release,
        } => {
            if state.session.scope.is_stale_response(session_epoch, None) {
                return Vec::new();
            }
            if let Err(err) = state.studio.activate_release(release) {
                return vec![Effect::EmitNotice {
                    message: err.to_string(),
                }];
            }
            Vec::new()
        }

        Action::StudioRevokeRelease { release_id } => {
            let new_epoch = state.studio.revoke_release(&release_id);
            state.session.scope.advance_revocation_epoch(new_epoch);
            Vec::new()
        }

        Action::StudioRollbackToLkg { confirm_reauth } => {
            match state.studio.rollback_to_lkg(confirm_reauth) {
                Ok(lkg) => vec![Effect::RollbackStudioToLkg {
                    session_epoch: state.session.scope.session_epoch,
                    release_id: lkg.map(|r| r.release_id),
                }],
                Err(err) => vec![Effect::EmitNotice {
                    message: err.to_string(),
                }],
            }
        }

        Action::ReconcileOperation {
            logical_op_id,
            server_confirmed,
            now_ms,
        } => {
            let _ = state
                .idempotency
                .reconcile(&logical_op_id, server_confirmed, now_ms);
            Vec::new()
        }
    }
}
