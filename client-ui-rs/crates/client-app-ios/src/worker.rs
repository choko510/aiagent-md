//! Non-blocking background transport worker (`std::thread` + `std::sync::mpsc`)
//! for iOS (`client-app-ios`), backed by `client_transport::ProductClient` on non-iOS hosts.

use client_core::{
    ActivityBadgeCounts, ActivityItem, ApprovalSettleResult, AuthMode, Capabilities,
    ChannelSummary, ChatMessage, KeysetPageInfo, PersonalChatSummary, SpaceSummary,
    SseIncomingEvent,
};
use std::collections::BTreeMap;
use std::sync::Arc;
use std::sync::atomic::AtomicBool;
use std::sync::mpsc::{self, Receiver, Sender};
use std::thread::{self, JoinHandle};

/// Commands sent from the iOS session into the background network worker.
#[derive(Debug)]
pub enum IosWorkerCommand {
    LoginWithToken {
        token: String,
        session_epoch: u64,
    },
    VerifySession {
        bearer_token: Option<String>,
        session_cookie: Option<String>,
        csrf_token: Option<String>,
        session_epoch: u64,
    },
    LoadWorkspace {
        session_epoch: u64,
    },
    LoadSpaceChannels {
        session_epoch: u64,
        space_id: String,
    },
    FetchMessages {
        session_epoch: u64,
        channel_id: String,
        before: Option<String>,
        after: Option<String>,
    },
    SendMessage {
        session_epoch: u64,
        channel_id: String,
        content: String,
        model: Option<String>,
        artifact_ids: Vec<String>,
        idempotency_key: String,
        logical_op_id: String,
    },
    SubmitApprovalDecision {
        session_epoch: u64,
        approval_id: String,
        decision: String,
        request_sha256: String,
        record_version: u64,
        goal_revision: u64,
        idempotency_key: String,
        logical_op_id: String,
        now_ms: u64,
    },
    ConnectSse {
        session_epoch: u64,
        channel_id: String,
        last_event_id: Option<String>,
        revocation_epoch: u64,
        cancel_flag: Arc<AtomicBool>,
    },
    Logout {
        session_epoch: u64,
    },
    Shutdown,
}

/// Asynchronous results emitted by the background network worker and polled via `aiagent_ios_poll_events_json`.
#[derive(Debug)]
pub enum IosWorkerEvent {
    SessionVerified {
        session_epoch: u64,
        auth_mode: AuthMode,
        principal_label: Option<String>,
        account_id: String,
        tenant_id: Option<String>,
        workspace_id: String,
        revocation_epoch: u64,
        capabilities: Capabilities,
        csrf_token: Option<String>,
    },
    SessionVerificationFailed {
        session_epoch: u64,
        reason: String,
    },
    WorkspaceLoaded {
        session_epoch: u64,
        spaces: Vec<SpaceSummary>,
        channels_by_space: BTreeMap<String, Vec<ChannelSummary>>,
        chats: Vec<PersonalChatSummary>,
        activity_items: Vec<ActivityItem>,
        badge_counts: ActivityBadgeCounts,
    },
    SpaceChannelsLoaded {
        session_epoch: u64,
        space_id: String,
        channels: Vec<ChannelSummary>,
    },
    MessagesLoaded {
        session_epoch: u64,
        channel_id: String,
        items: Vec<ChatMessage>,
        page_info: KeysetPageInfo,
        preserve_older: bool,
    },
    MessageSent {
        session_epoch: u64,
        channel_id: String,
        logical_op_id: String,
        message: Box<ChatMessage>,
    },
    MessageSendFailed {
        session_epoch: u64,
        logical_op_id: String,
        reason: String,
        outcome_unknown: bool,
    },
    ApprovalSettled {
        session_epoch: u64,
        approval_id: String,
        logical_op_id: String,
        result: ApprovalSettleResult,
        now_ms: u64,
    },
    SseConnected {
        session_epoch: u64,
        channel_id: String,
    },
    SseEvent {
        session_epoch: u64,
        event: SseIncomingEvent,
    },
    SseHttpStatus {
        session_epoch: u64,
        status_code: u16,
    },
    SseDisconnected {
        session_epoch: u64,
        reason: String,
    },
    LoggedOut {
        session_epoch: u64,
    },
    TransportError {
        session_epoch: u64,
        operation: String,
        message: String,
    },
}

/// Handle to the iOS session's dedicated background network worker thread.
#[derive(Debug)]
pub struct IosTransportWorker {
    cmd_tx: Sender<IosWorkerCommand>,
    evt_rx: Receiver<IosWorkerEvent>,
    join_handle: Option<JoinHandle<()>>,
}

impl IosTransportWorker {
    #[must_use]
    pub fn spawn(base_url: String) -> Self {
        let (cmd_tx, cmd_rx) = mpsc::channel::<IosWorkerCommand>();
        let (evt_tx, evt_rx) = mpsc::channel::<IosWorkerEvent>();

        let join_handle = thread::Builder::new()
            .name("ios-transport-worker".to_owned())
            .spawn(move || run_worker_loop(base_url, cmd_rx, evt_tx))
            .ok();

        Self {
            cmd_tx,
            evt_rx,
            join_handle,
        }
    }

    pub fn send(&self, cmd: IosWorkerCommand) -> Result<(), String> {
        self.cmd_tx
            .send(cmd)
            .map_err(|_| "ios background transport worker channel closed".to_owned())
    }

    pub fn drain_events(&self) -> Vec<IosWorkerEvent> {
        let mut events = Vec::new();
        while let Ok(evt) = self.evt_rx.try_recv() {
            events.push(evt);
        }
        events
    }
}

impl Drop for IosTransportWorker {
    fn drop(&mut self) {
        let _ = self.cmd_tx.send(IosWorkerCommand::Shutdown);
        if let Some(handle) = self.join_handle.take() {
            let _ = handle.join();
        }
    }
}

#[cfg(not(target_os = "ios"))]
fn run_worker_loop(
    base_url: String,
    cmd_rx: Receiver<IosWorkerCommand>,
    evt_tx: Sender<IosWorkerEvent>,
) {
    use client_core::{ActivityItemKind, DeliveryStatus, MessageRole, SseEventKind};
    use client_transport::{
        ApprovalDecisionRequest, AuthCredentials, AuthSessionDto, ChatSseEvent, DurableSseState,
        LoginRequestDto, MessageDto, MessagePageQuery, ProductClient, ProductClientConfig,
        ProductOrigin, SendMessageRequest, SseDisconnectReason, SseReconnectPolicy, TransportError,
    };
    use std::sync::atomic::Ordering;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn now_unix_ms() -> u64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis() as u64)
            .unwrap_or(0)
    }

    fn map_message_dto(dto: MessageDto) -> ChatMessage {
        let role = match dto.role.to_ascii_lowercase().as_str() {
            "user" => MessageRole::User,
            "assistant" => MessageRole::Assistant,
            _ => MessageRole::System,
        };
        ChatMessage {
            id: dto.id,
            channel_id: dto.channel_id,
            thread_id: dto.thread_id,
            role,
            content: dto.content,
            created_at: dto.created_at.unwrap_or_default(),
            updated_at: None,
            reply_to_message_id: None,
            run_id: dto.run_id,
            delivery_status: DeliveryStatus::Sent,
            artifact_ids: dto.artifact_ids,
            ui_surface: None,
            pinned: false,
        }
    }

    fn map_activity_kind(raw: &str) -> ActivityItemKind {
        match raw.to_ascii_lowercase().as_str() {
            "run" => ActivityItemKind::Run,
            "watch" => ActivityItemKind::Watch,
            "approval" => ActivityItemKind::Approval,
            "completed" => ActivityItemKind::Completed,
            _ => ActivityItemKind::System,
        }
    }

    fn map_sse_event(event_id: Option<String>, chat_evt: ChatSseEvent) -> Option<SseIncomingEvent> {
        let now = now_unix_ms();
        let kind = match chat_evt {
            ChatSseEvent::MessageDelta {
                run_id,
                task_id,
                reply_to_message_id,
                chunk_id,
                cursor,
                seq,
                delta,
            } => SseEventKind::MessageDelta {
                run_id,
                task_id,
                reply_to_message_id,
                chunk_id: chunk_id.unwrap_or_else(|| format!("chunk-{}", seq.unwrap_or(0))),
                cursor: cursor.unwrap_or_default(),
                seq: seq.unwrap_or(0),
                delta,
            },
            ChatSseEvent::RunState {
                run_id,
                task_id,
                state,
            } => SseEventKind::RunState {
                run_id,
                task_id,
                state,
            },
            ChatSseEvent::MessageFinal { message } => SseEventKind::MessageFinal {
                message: Box::new(map_message_dto(message)),
            },
            ChatSseEvent::Unknown { event, .. } => {
                if event.as_deref() == Some("heartbeat") || event.as_deref() == Some("ping") {
                    SseEventKind::Heartbeat
                } else {
                    return None;
                }
            }
        };
        Some(SseIncomingEvent {
            event_id,
            received_at_ms: now,
            kind,
        })
    }

    fn emit_auth_session_event(
        evt_tx: &Sender<IosWorkerEvent>,
        session_epoch: u64,
        dto: AuthSessionDto,
    ) {
        if !dto.authenticated {
            let _ = evt_tx.send(IosWorkerEvent::SessionVerificationFailed {
                session_epoch,
                reason: "server_reported_unauthenticated".to_owned(),
            });
            return;
        }
        let auth_mode = match dto.auth_mode.as_deref() {
            Some(m)
                if m.eq_ignore_ascii_case("session_cookie")
                    || m.eq_ignore_ascii_case("cookie") =>
            {
                AuthMode::SessionCookie
            }
            _ => AuthMode::BearerToken,
        };
        let account_id = dto
            .user_id
            .clone()
            .filter(|s| !s.trim().is_empty())
            .unwrap_or_else(|| "verified-user".to_owned());
        let workspace_id = dto
            .workspace_id
            .clone()
            .filter(|s| !s.trim().is_empty())
            .unwrap_or_else(|| "ws-default".to_owned());
        let capabilities = Capabilities::sanitized_from_server(Capabilities {
            can_send_messages: true,
            can_approve: true,
            ..Capabilities::default()
        });
        let _ = evt_tx.send(IosWorkerEvent::SessionVerified {
            session_epoch,
            auth_mode,
            principal_label: dto.user_id,
            account_id,
            tenant_id: dto.tenant_id,
            workspace_id,
            revocation_epoch: 1,
            capabilities,
            csrf_token: dto.csrf_token,
        });
    }

    #[cfg(feature = "allow-loopback-http")]
    let parsed_origin = ProductOrigin::parse_allowing_loopback_http(&base_url);
    #[cfg(not(feature = "allow-loopback-http"))]
    let parsed_origin = ProductOrigin::parse(&base_url);

    let client: Option<Arc<ProductClient>> = parsed_origin
        .ok()
        .and_then(|origin| ProductClient::new(ProductClientConfig::new(origin, AuthCredentials::None)).ok())
        .map(Arc::new);

    while let Ok(cmd) = cmd_rx.recv() {
        match cmd {
            IosWorkerCommand::Shutdown => break,
            IosWorkerCommand::LoginWithToken {
                token,
                session_epoch,
            } => {
                let Some(ref prod) = client else {
                    let _ = evt_tx.send(IosWorkerEvent::SessionVerificationFailed {
                        session_epoch,
                        reason: "transport_client_unavailable".to_owned(),
                    });
                    continue;
                };
                let req = LoginRequestDto {
                    token,
                    ttl_seconds: None,
                };
                match prod.create_session(&req) {
                    Ok(dto) => emit_auth_session_event(&evt_tx, session_epoch, dto),
                    Err(err) => {
                        let _ = evt_tx.send(IosWorkerEvent::SessionVerificationFailed {
                            session_epoch,
                            reason: err.to_string(),
                        });
                    }
                }
            }
            IosWorkerCommand::VerifySession {
                bearer_token,
                session_cookie,
                csrf_token,
                session_epoch,
            } => {
                let Some(ref prod) = client else {
                    let _ = evt_tx.send(IosWorkerEvent::SessionVerificationFailed {
                        session_epoch,
                        reason: "transport_client_unavailable".to_owned(),
                    });
                    continue;
                };
                let cred_result = if let Some(cookie) = session_cookie.filter(|s| !s.trim().is_empty())
                {
                    AuthCredentials::session_cookie(cookie, csrf_token)
                } else if let Some(token) = bearer_token.filter(|s| !s.trim().is_empty()) {
                    AuthCredentials::bearer(token)
                } else {
                    Err(TransportError::Protocol(
                        "missing credentials for server session verification".to_owned(),
                    ))
                };
                match cred_result {
                    Ok(creds) => {
                        if let Err(err) = prod.set_credentials(creds) {
                            let _ = evt_tx.send(IosWorkerEvent::SessionVerificationFailed {
                                session_epoch,
                                reason: err.to_string(),
                            });
                            continue;
                        }
                    }
                    Err(err) => {
                        let _ = evt_tx.send(IosWorkerEvent::SessionVerificationFailed {
                            session_epoch,
                            reason: err.to_string(),
                        });
                        continue;
                    }
                }
                match prod.get_auth_session() {
                    Ok(dto) => emit_auth_session_event(&evt_tx, session_epoch, dto),
                    Err(err) => {
                        let _ = evt_tx.send(IosWorkerEvent::SessionVerificationFailed {
                            session_epoch,
                            reason: err.to_string(),
                        });
                    }
                }
            }
            IosWorkerCommand::LoadWorkspace { session_epoch } => {
                let Some(ref prod) = client else {
                    let _ = evt_tx.send(IosWorkerEvent::TransportError {
                        session_epoch,
                        operation: "load_workspace".to_owned(),
                        message: "transport_client_unavailable".to_owned(),
                    });
                    continue;
                };
                match prod.list_spaces() {
                    Ok(space_dtos) => {
                        let mut spaces = Vec::with_capacity(space_dtos.len());
                        let mut channels_by_space = BTreeMap::new();
                        for s in space_dtos {
                            let space_id = s.id.clone();
                            spaces.push(SpaceSummary {
                                space_id: s.id,
                                name: s.name,
                                default_channel_id: s.default_channel_id,
                                pinned: s.pinned,
                                archived: s.archived,
                            });
                            if let Ok(ch_dtos) = prod.list_space_channels(&space_id) {
                                let mapped = ch_dtos
                                    .into_iter()
                                    .map(|c| ChannelSummary {
                                        channel_id: c.id,
                                        space_id: c.space_id,
                                        name: c.name,
                                        topic: if c.description.is_empty() {
                                            None
                                        } else {
                                            Some(c.description)
                                        },
                                        unread_count: 0,
                                        pinned: c.pinned,
                                        archived: c.archived,
                                    })
                                    .collect();
                                channels_by_space.insert(space_id, mapped);
                            }
                        }
                        let chats = prod
                            .list_chats()
                            .unwrap_or_default()
                            .into_iter()
                            .map(|c| PersonalChatSummary {
                                chat_id: c.id.clone(),
                                channel_id: c.default_channel_id.unwrap_or(c.id),
                                title: c.title,
                                pinned: c.pinned,
                                archived: c.archived,
                                updated_at: c.updated_at.unwrap_or_default(),
                            })
                            .collect();
                        let (activity_items, badge_counts) = match prod.get_activity(Some("all"), Some(100)) {
                            Ok(act) => (
                                act.items
                                    .into_iter()
                                    .map(|item| ActivityItem {
                                        id: item.id,
                                        kind: map_activity_kind(&item.kind),
                                        title: item.title,
                                        status: item.status,
                                        created_at: item.created_at.unwrap_or_default(),
                                        task_id: item.task_id,
                                        channel_id: item.channel_id,
                                    })
                                    .collect(),
                                ActivityBadgeCounts {
                                    pending_approvals: act.badge_counts.pending_approvals as u32,
                                    running_runs: act.badge_counts.running_runs as u32,
                                    active_watches: act.badge_counts.active_watches as u32,
                                },
                            ),
                            Err(_) => (Vec::new(), ActivityBadgeCounts::default()),
                        };
                        let _ = evt_tx.send(IosWorkerEvent::WorkspaceLoaded {
                            session_epoch,
                            spaces,
                            channels_by_space,
                            chats,
                            activity_items,
                            badge_counts,
                        });
                    }
                    Err(err) => {
                        let _ = evt_tx.send(IosWorkerEvent::TransportError {
                            session_epoch,
                            operation: "load_workspace".to_owned(),
                            message: err.to_string(),
                        });
                    }
                }
            }
            IosWorkerCommand::LoadSpaceChannels {
                session_epoch,
                space_id,
            } => {
                let Some(ref prod) = client else {
                    continue;
                };
                match prod.list_space_channels(&space_id) {
                    Ok(ch_dtos) => {
                        let channels = ch_dtos
                            .into_iter()
                            .map(|c| ChannelSummary {
                                channel_id: c.id,
                                space_id: c.space_id,
                                name: c.name,
                                topic: if c.description.is_empty() {
                                    None
                                } else {
                                    Some(c.description)
                                },
                                unread_count: 0,
                                pinned: c.pinned,
                                archived: c.archived,
                            })
                            .collect();
                        let _ = evt_tx.send(IosWorkerEvent::SpaceChannelsLoaded {
                            session_epoch,
                            space_id,
                            channels,
                        });
                    }
                    Err(err) => {
                        let _ = evt_tx.send(IosWorkerEvent::TransportError {
                            session_epoch,
                            operation: "load_space_channels".to_owned(),
                            message: err.to_string(),
                        });
                    }
                }
            }
            IosWorkerCommand::FetchMessages {
                session_epoch,
                channel_id,
                before,
                after,
            } => {
                let Some(ref prod) = client else {
                    continue;
                };
                let preserve_older = before.is_some();
                let query = MessagePageQuery {
                    before,
                    after,
                    limit: Some(50),
                };
                match prod.list_channel_messages_page(&channel_id, &query) {
                    Ok(page) => {
                        let items = page.items.into_iter().map(map_message_dto).collect();
                        let page_info = KeysetPageInfo {
                            limit: page.page_info.limit as u32,
                            has_more_before: page.page_info.has_more_older,
                            has_more_after: page.page_info.has_more_newer,
                            oldest_cursor: page.page_info.oldest_cursor,
                            newest_cursor: page.page_info.newest_cursor,
                            next_before_cursor: page.page_info.next_before_cursor,
                            next_after_cursor: page.page_info.next_after_cursor,
                        };
                        let _ = evt_tx.send(IosWorkerEvent::MessagesLoaded {
                            session_epoch,
                            channel_id,
                            items,
                            page_info,
                            preserve_older,
                        });
                    }
                    Err(err) => {
                        let _ = evt_tx.send(IosWorkerEvent::TransportError {
                            session_epoch,
                            operation: "fetch_messages".to_owned(),
                            message: err.to_string(),
                        });
                    }
                }
            }
            IosWorkerCommand::SendMessage {
                session_epoch,
                channel_id,
                content,
                model,
                artifact_ids,
                idempotency_key,
                logical_op_id,
            } => {
                let Some(ref prod) = client else {
                    let _ = evt_tx.send(IosWorkerEvent::MessageSendFailed {
                        session_epoch,
                        logical_op_id,
                        reason: "transport_client_unavailable".to_owned(),
                        outcome_unknown: false,
                    });
                    continue;
                };
                let req = SendMessageRequest {
                    content,
                    model,
                    artifact_ids,
                    idempotency_key: Some(idempotency_key),
                    dispatch_task: Some(true),
                    reply_to_message_id: None,
                };
                match prod.send_channel_message(&channel_id, &req) {
                    Ok(resp) => {
                        let _ = evt_tx.send(IosWorkerEvent::MessageSent {
                            session_epoch,
                            channel_id,
                            logical_op_id,
                            message: Box::new(map_message_dto(resp.message)),
                        });
                    }
                    Err(err) => {
                        let outcome_unknown = matches!(err, TransportError::OutcomeUnknown { .. });
                        let _ = evt_tx.send(IosWorkerEvent::MessageSendFailed {
                            session_epoch,
                            logical_op_id,
                            reason: err.to_string(),
                            outcome_unknown,
                        });
                    }
                }
            }
            IosWorkerCommand::SubmitApprovalDecision {
                session_epoch,
                approval_id,
                decision,
                request_sha256,
                record_version,
                goal_revision,
                idempotency_key,
                logical_op_id,
                now_ms,
            } => {
                let Some(ref prod) = client else {
                    continue;
                };
                let req = ApprovalDecisionRequest {
                    schema_version: "1".to_owned(),
                    decision: decision.clone(),
                    request_sha256,
                    record_version: record_version as i64,
                    goal_revision: goal_revision as i64,
                    idempotency_key,
                    reason: None,
                };
                let result = match prod.submit_approval_decision(&approval_id, &req) {
                    Ok(resp) => {
                        let st = resp.status.to_ascii_lowercase();
                        if st.contains("approv") || decision.eq_ignore_ascii_case("approve") {
                            ApprovalSettleResult::ConfirmedApproved
                        } else if st.contains("expir") {
                            ApprovalSettleResult::Expired
                        } else {
                            ApprovalSettleResult::ConfirmedRejected
                        }
                    }
                    Err(TransportError::OutcomeUnknown { message, .. }) => {
                        ApprovalSettleResult::TransportUnknown { reason: message }
                    }
                    Err(err) => ApprovalSettleResult::TransportUnknown {
                        reason: err.to_string(),
                    },
                };
                let _ = evt_tx.send(IosWorkerEvent::ApprovalSettled {
                    session_epoch,
                    approval_id,
                    logical_op_id,
                    result,
                    now_ms,
                });
            }
            IosWorkerCommand::ConnectSse {
                session_epoch,
                channel_id,
                last_event_id,
                revocation_epoch,
                cancel_flag,
            } => {
                let Some(ref prod) = client else {
                    let _ = evt_tx.send(IosWorkerEvent::SseDisconnected {
                        session_epoch,
                        reason: "transport_client_unavailable".to_owned(),
                    });
                    continue;
                };
                let prod_clone = Arc::clone(prod);
                let tx_clone = evt_tx.clone();
                let _ = thread::Builder::new()
                    .name("ios-sse-reader".to_owned())
                    .spawn(move || {
                        if cancel_flag.load(Ordering::SeqCst) {
                            let _ = tx_clone.send(IosWorkerEvent::SseDisconnected {
                                session_epoch,
                                reason: "cancelled_before_connect".to_owned(),
                            });
                            return;
                        }
                        let mut sse_state =
                            DurableSseState::new(revocation_epoch, SseReconnectPolicy::default());
                        if let Some(id) = last_event_id {
                            sse_state = sse_state.with_cursor(id);
                        }
                        match prod_clone.open_channel_sse(&channel_id, None, None, sse_state) {
                            Ok(mut stream) => {
                                if cancel_flag.load(Ordering::SeqCst) {
                                    stream.cancel();
                                    let _ = tx_clone.send(IosWorkerEvent::SseDisconnected {
                                        session_epoch,
                                        reason: "cancelled".to_owned(),
                                    });
                                    return;
                                }
                                let _ = tx_clone.send(IosWorkerEvent::SseConnected {
                                    session_epoch,
                                    channel_id,
                                });
                                loop {
                                    if cancel_flag.load(Ordering::SeqCst) {
                                        stream.cancel();
                                        let _ = tx_clone.send(IosWorkerEvent::SseDisconnected {
                                            session_epoch,
                                            reason: "cancelled".to_owned(),
                                        });
                                        break;
                                    }
                                    match stream.next_frame() {
                                        Ok(Some(frame)) => {
                                            if cancel_flag.load(Ordering::SeqCst) {
                                                stream.cancel();
                                                let _ = tx_clone.send(IosWorkerEvent::SseDisconnected {
                                                    session_epoch,
                                                    reason: "cancelled".to_owned(),
                                                });
                                                break;
                                            }
                                            if let Ok(chat_evt) = ChatSseEvent::from_frame(&frame)
                                                && let Some(incoming) =
                                                    map_sse_event(frame.id, chat_evt)
                                            {
                                                let _ = tx_clone.send(IosWorkerEvent::SseEvent {
                                                    session_epoch,
                                                    event: incoming,
                                                });
                                            }
                                        }
                                        Ok(None) => {
                                            let _ = tx_clone.send(IosWorkerEvent::SseDisconnected {
                                                session_epoch,
                                                reason: "end_of_stream".to_owned(),
                                            });
                                            break;
                                        }
                                        Err(SseDisconnectReason::CursorExpired410) => {
                                            let _ = tx_clone.send(IosWorkerEvent::SseHttpStatus {
                                                session_epoch,
                                                status_code: 410,
                                            });
                                            let _ = tx_clone.send(IosWorkerEvent::SseDisconnected {
                                                session_epoch,
                                                reason: "cursor_expired_410".to_owned(),
                                            });
                                            break;
                                        }
                                        Err(SseDisconnectReason::Unauthorized) => {
                                            let _ = tx_clone.send(IosWorkerEvent::SseHttpStatus {
                                                session_epoch,
                                                status_code: 401,
                                            });
                                            let _ = tx_clone.send(IosWorkerEvent::SseDisconnected {
                                                session_epoch,
                                                reason: "unauthorized".to_owned(),
                                            });
                                            break;
                                        }
                                        Err(SseDisconnectReason::RevocationEpochAdvanced {
                                            observed,
                                            ..
                                        }) => {
                                            let _ = tx_clone.send(IosWorkerEvent::SseEvent {
                                                session_epoch,
                                                event: SseIncomingEvent {
                                                    event_id: None,
                                                    received_at_ms: now_unix_ms(),
                                                    kind: SseEventKind::RevocationEpoch {
                                                        revocation_epoch: observed,
                                                    },
                                                },
                                            });
                                            let _ = tx_clone.send(IosWorkerEvent::SseDisconnected {
                                                session_epoch,
                                                reason: format!(
                                                    "revocation_epoch_advanced:{observed}"
                                                ),
                                            });
                                            break;
                                        }
                                        Err(other) => {
                                            let _ = tx_clone.send(IosWorkerEvent::SseDisconnected {
                                                session_epoch,
                                                reason: format!("{other:?}"),
                                            });
                                            break;
                                        }
                                    }
                                }
                            }
                            Err(TransportError::HttpStatus { status, .. }) => {
                                let _ = tx_clone.send(IosWorkerEvent::SseHttpStatus {
                                    session_epoch,
                                    status_code: status,
                                });
                                let _ = tx_clone.send(IosWorkerEvent::SseDisconnected {
                                    session_epoch,
                                    reason: format!("http_status_{status}"),
                                });
                            }
                            Err(err) => {
                                let _ = tx_clone.send(IosWorkerEvent::SseDisconnected {
                                    session_epoch,
                                    reason: err.to_string(),
                                });
                            }
                        }
                    });
            }
            IosWorkerCommand::Logout { session_epoch } => {
                if let Some(ref prod) = client {
                    let _ = prod.logout();
                }
                let _ = evt_tx.send(IosWorkerEvent::LoggedOut { session_epoch });
            }
        }
    }
}

#[cfg(target_os = "ios")]
fn run_worker_loop(
    _base_url: String,
    cmd_rx: Receiver<IosWorkerCommand>,
    evt_tx: Sender<IosWorkerEvent>,
) {
    while let Ok(cmd) = cmd_rx.recv() {
        match cmd {
            IosWorkerCommand::Shutdown => break,
            IosWorkerCommand::LoginWithToken { session_epoch, .. }
            | IosWorkerCommand::VerifySession { session_epoch, .. } => {
                let _ = evt_tx.send(IosWorkerEvent::SessionVerificationFailed {
                    session_epoch,
                    reason: "apple_sdk_tls_transport_required".to_owned(),
                });
            }
            IosWorkerCommand::Logout { session_epoch } => {
                let _ = evt_tx.send(IosWorkerEvent::LoggedOut { session_epoch });
            }
            IosWorkerCommand::ConnectSse { session_epoch, .. } => {
                let _ = evt_tx.send(IosWorkerEvent::SseDisconnected {
                    session_epoch,
                    reason: "apple_sdk_tls_transport_required".to_owned(),
                });
            }
            IosWorkerCommand::SendMessage {
                session_epoch,
                logical_op_id,
                ..
            } => {
                let _ = evt_tx.send(IosWorkerEvent::MessageSendFailed {
                    session_epoch,
                    logical_op_id,
                    reason: "apple_sdk_tls_transport_required".to_owned(),
                    outcome_unknown: false,
                });
            }
            IosWorkerCommand::LoadWorkspace { session_epoch }
            | IosWorkerCommand::LoadSpaceChannels { session_epoch, .. }
            | IosWorkerCommand::FetchMessages { session_epoch, .. }
            | IosWorkerCommand::SubmitApprovalDecision { session_epoch, .. } => {
                let _ = evt_tx.send(IosWorkerEvent::TransportError {
                    session_epoch,
                    operation: "ios_transport".to_owned(),
                    message: "apple_sdk_tls_transport_required".to_owned(),
                });
            }
        }
    }
}
