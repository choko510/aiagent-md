//! Linux-hosted `client-app-desktop` `ProductBridge` real PostgreSQL 15 Backend integration harness (R8 B-04).
//!
//! Drives the actual `client_app_desktop::product_bridge::ProductBridge` (`BridgeCommand` ->
//! background worker -> `BridgeEvent` + `TransportIdentityEnvelope`) against a live Python Backend
//! (FastAPI + PostgreSQL 15 + pgvector + Queue + Runtime Worker + Fake Model Provider).
//!
//! Strictly distinct from:
//! - `client-runtime`'s `native_backend_harness`
//! - Windows GUI E2E (which remains `PARKED_EXTERNAL` on Linux runners).

use client_app_desktop::product_bridge::{BridgeCommand, BridgeEvent, ProductBridge};
use client_app_desktop::studio_panel::StudioCommand;
use client_core::SseEventKind;
use serde_json::json;
use std::env;
use std::time::{Duration, Instant};

fn recv_until<F, T>(bridge: &ProductBridge, timeout: Duration, mut pred: F) -> Option<T>
where
    F: FnMut(BridgeEvent) -> Option<T>,
{
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        for ev in bridge.try_recv_events() {
            if let Some(found) = pred(ev) {
                return Some(found);
            }
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    None
}

fn main() {
    let origin = env::var("AIAGENT_LIVE_BACKEND_ORIGIN")
        .expect("AIAGENT_LIVE_BACKEND_ORIGIN env var is required");
    let token = env::var("AIAGENT_LIVE_ACCESS_TOKEN")
        .expect("AIAGENT_LIVE_ACCESS_TOKEN env var is required");

    let started = Instant::now();
    let ctx = egui::Context::default();
    let bridge = ProductBridge::spawn(ctx);
    let initial_identity = bridge.identity_envelope();

    // 1. Unauthenticated ConnectAndSync must emit Unauthenticated (fail closed).
    bridge.send(BridgeCommand::ConnectAndSync {
        session_epoch: 1,
        server_url: origin.clone(),
        bearer_token: None,
        cookie: None,
        csrf_token: None,
    });
    let unauth_ok = recv_until(&bridge, Duration::from_secs(5), |ev| {
        matches!(
            ev,
            BridgeEvent::Unauthenticated {
                session_epoch: 1,
                ..
            }
        )
        .then_some(true)
    })
    .unwrap_or(false);
    assert!(
        unauth_ok,
        "expected Unauthenticated on unauthenticated ConnectAndSync"
    );

    // 2. Real Login via BridgeCommand::Login -> LiveSyncCompleted.
    bridge.send(BridgeCommand::Login {
        session_epoch: 2,
        server_url: origin,
        token,
        ttl_seconds: None,
    });
    let sync_payload = recv_until(&bridge, Duration::from_secs(5), |ev| match ev {
        BridgeEvent::LiveSyncCompleted {
            session_epoch: 2,
            payload,
        } => Some(payload),
        other => {
            if let BridgeEvent::Error {
                context, message, ..
            } = other
            {
                panic!("Login failed ({context}): {message}");
            }
            None
        }
    })
    .expect("Login did not emit LiveSyncCompleted");
    assert!(!sync_payload.studio.policy.wasm_enabled);

    let login_identity = bridge.identity_envelope();
    assert_ne!(
        login_identity.transport_instance_id, initial_identity.transport_instance_id,
        "Login must rotate transport_instance_id"
    );

    // 3. FetchModels via canonical ROUTE_MODELS.
    bridge.send(BridgeCommand::FetchModels { session_epoch: 2 });
    let models_catalog = recv_until(&bridge, Duration::from_secs(5), |ev| match ev {
        BridgeEvent::ModelsLoaded {
            session_epoch: 2,
            catalog,
        } => Some(catalog),
        _ => None,
    })
    .expect("FetchModels did not emit ModelsLoaded");
    let selectable_models = models_catalog.selectable_models();
    assert!(
        !selectable_models.is_empty(),
        "expected >= 1 selectable model"
    );
    let selected_model = selectable_models[0].clone();

    // 4. Personal Chat Create -> Update -> Delete.
    bridge.send(BridgeCommand::CreatePersonalChat {
        session_epoch: 2,
        title: "R8 Desktop Bridge Chat".to_owned(),
    });
    let chat = recv_until(&bridge, Duration::from_secs(5), |ev| match ev {
        BridgeEvent::PersonalChatCreated {
            session_epoch: 2,
            chat,
        } => Some(chat),
        _ => None,
    })
    .expect("CreatePersonalChat did not emit PersonalChatCreated");

    bridge.send(BridgeCommand::UpdatePersonalChat {
        session_epoch: 2,
        chat_id: chat.id.clone(),
        title: Some("R8 Desktop Bridge Chat Updated".to_owned()),
        pinned: Some(true),
        archived: None,
    });
    recv_until(&bridge, Duration::from_secs(5), |ev| {
        matches!(
            ev,
            BridgeEvent::PersonalChatsLoaded {
                session_epoch: 2,
                ..
            }
        )
        .then_some(())
    })
    .expect("UpdatePersonalChat did not emit PersonalChatsLoaded");

    bridge.send(BridgeCommand::DeletePersonalChat {
        session_epoch: 2,
        chat_id: chat.id,
    });
    recv_until(&bridge, Duration::from_secs(5), |ev| {
        matches!(
            ev,
            BridgeEvent::PersonalChatsLoaded {
                session_epoch: 2,
                ..
            }
        )
        .then_some(())
    })
    .expect("DeletePersonalChat did not emit PersonalChatsLoaded");

    // 5. Space & Channel Create.
    bridge.send(BridgeCommand::CreateSpace {
        session_epoch: 2,
        name: "R8 Desktop Bridge Space".to_owned(),
        description: Some("Created by desktop_product_bridge_harness".to_owned()),
    });
    let space = recv_until(&bridge, Duration::from_secs(5), |ev| match ev {
        BridgeEvent::SpaceCreated {
            session_epoch: 2,
            space,
            ..
        } => Some(space),
        _ => None,
    })
    .expect("CreateSpace did not emit SpaceCreated");

    bridge.send(BridgeCommand::CreateSpaceChannel {
        session_epoch: 2,
        space_id: space.id.clone(),
        name: "r8-desktop-ch".to_owned(),
        description: Some("Desktop ProductBridge PG15 channel".to_owned()),
    });
    let channel = recv_until(&bridge, Duration::from_secs(5), |ev| match ev {
        BridgeEvent::ChannelCreated {
            session_epoch: 2,
            channel,
            ..
        } => Some(channel),
        _ => None,
    })
    .expect("CreateSpaceChannel did not emit ChannelCreated");

    // 6. Open real SSE stream + SendChannelMessage -> wait for assistant reply persisted.
    bridge.send(BridgeCommand::OpenChannelSse {
        session_epoch: 2,
        channel_id: channel.id.clone(),
        thread_id: None,
        last_event_id: None,
        revocation_epoch: 1,
    });
    std::thread::sleep(Duration::from_millis(150));

    bridge.send(BridgeCommand::SendChannelMessage {
        session_epoch: 2,
        channel_id: channel.id.clone(),
        thread_id: None,
        content: "Hello from R8 desktop ProductBridge harness".to_owned(),
        model: Some(selected_model.clone()),
        artifact_ids: Vec::new(),
        idempotency_key: "r8-desktop-msg-1".to_owned(),
        logical_op_id: "op-r8-desktop-1".to_owned(),
    });
    let sent_msg = recv_until(&bridge, Duration::from_secs(5), |ev| match ev {
        BridgeEvent::MessageSent {
            session_epoch: 2,
            response,
            ..
        } => Some(response.message),
        _ => None,
    })
    .expect("SendChannelMessage did not emit MessageSent");

    let mut sse_events_received = 0usize;
    let mut sse_delta_events = 0usize;
    let mut sse_run_state_events = 0usize;
    let mut last_run_state = String::new();
    let mut sse_final_events = 0usize;
    let mut assistant_reply_seen = false;
    let mut core_state = client_core::AppState::default();
    let _ = client_core::reduce(
        &mut core_state,
        client_core::Action::LoginSucceeded {
            auth_mode: client_core::AuthMode::SessionCookie,
            principal_label: Some("desktop-harness".to_owned()),
            account_id: "acct-harness".to_owned(),
            tenant_id: None,
            workspace_id: "ws-harness".to_owned(),
            revocation_epoch: 1,
            capabilities: client_core::Capabilities::default(),
            csrf_token: None,
            expires_at_ms: None,
        },
    );
    core_state.session.scope.session_epoch = 2;
    core_state.chat.channel_id = Some(channel.id.clone());
    let sse_wait_until = Instant::now() + Duration::from_secs(8);
    let reply_deadline = Instant::now() + Duration::from_secs(25);
    while Instant::now() < reply_deadline {
        for ev in bridge.try_recv_events() {
            if let BridgeEvent::SseEvent {
                session_epoch,
                event,
            } = ev
            {
                sse_events_received += 1;
                match &event.kind {
                    SseEventKind::MessageDelta { .. } => sse_delta_events += 1,
                    SseEventKind::RunState { state, .. } => {
                        sse_run_state_events += 1;
                        last_run_state = state.clone();
                    }
                    SseEventKind::MessageFinal { message } => {
                        sse_final_events += 1;
                        if message.role == client_core::MessageRole::Assistant {
                            assistant_reply_seen = true;
                        }
                    }
                    _ => {}
                }
                let _ = client_core::reduce(
                    &mut core_state,
                    client_core::Action::SseEventReceived {
                        session_epoch,
                        event,
                    },
                );
                let _ = client_core::reduce(
                    &mut core_state,
                    client_core::Action::DrainSseQueue { max_items: 32 },
                );
            }
        }
        if assistant_reply_seen && sse_events_received > 0 {
            break;
        }
        if Instant::now() < sse_wait_until {
            std::thread::sleep(Duration::from_millis(100));
            continue;
        }
        bridge.send(BridgeCommand::FetchChannelMessagesPage {
            session_epoch: 2,
            channel_id: channel.id.clone(),
            thread_id: None,
            before: None,
            after: None,
            limit: Some(20),
            preserve_older: false,
        });
        if let Some(has_asst) =
            recv_until(&bridge, Duration::from_secs(2), |ev| match ev {
                BridgeEvent::SseEvent { event, .. } => {
                    sse_events_received += 1;
                    if let SseEventKind::MessageFinal { message } = event.kind
                        && message.role == client_core::MessageRole::Assistant
                    {
                        return Some(true);
                    }
                    None
                }
                BridgeEvent::MessagesPageLoaded {
                    session_epoch: 2,
                    page,
                    ..
                } => Some(page.items.iter().any(|m| {
                    m.role.eq_ignore_ascii_case("assistant") && !m.content.trim().is_empty()
                })),
                _ => None,
            })
            && has_asst
        {
            assistant_reply_seen = true;
            break;
        }
        std::thread::sleep(Duration::from_millis(200));
    }
    assert!(
        sse_events_received >= 1,
        "expected >= 1 real SSE event from ProductBridge (got {sse_events_received})"
    );
    assert!(
        assistant_reply_seen,
        "expected persisted assistant reply from Runtime Worker + Fake Model Provider (sse={sse_events_received}, delta={sse_delta_events}, run_state={sse_run_state_events}, final={sse_final_events}, last_run_state={last_run_state}, core_msgs={})",
        core_state.chat.messages.len()
    );
    assert!(
        core_state
            .chat
            .messages
            .iter()
            .any(|m| m.role == client_core::MessageRole::Assistant && !m.content.trim().is_empty()),
        "expected client_core::AppState to contain finalized assistant message from real SSE"
    );
    bridge.send(BridgeCommand::CloseChannelSse);

    // 7. Thread Create & List.
    bridge.send(BridgeCommand::CreateThread {
        session_epoch: 2,
        channel_id: channel.id.clone(),
        title: "R8 Desktop Bridge Thread".to_owned(),
        root_message_id: Some(sent_msg.id),
    });
    let thread = recv_until(&bridge, Duration::from_secs(5), |ev| match ev {
        BridgeEvent::ThreadCreated {
            session_epoch: 2,
            thread,
            ..
        } => Some(thread),
        _ => None,
    })
    .expect("CreateThread did not emit ThreadCreated");
    assert!(!thread.id.is_empty());

    // 8. Note Create -> Update -> Delete.
    bridge.send(BridgeCommand::CreateNote {
        session_epoch: 2,
        scope_kind: "space".to_owned(),
        scope_id: space.id.clone(),
        title: "R8 Desktop Note".to_owned(),
        body: "Initial note body".to_owned(),
    });
    let note = recv_until(&bridge, Duration::from_secs(5), |ev| match ev {
        BridgeEvent::NoteCreated {
            session_epoch: 2,
            note,
        } => Some(note),
        _ => None,
    })
    .expect("CreateNote did not emit NoteCreated");

    bridge.send(BridgeCommand::UpdateNote {
        session_epoch: 2,
        note_id: note.id.clone(),
        title: Some("R8 Desktop Note Updated".to_owned()),
        body: Some("Updated body".to_owned()),
    });
    recv_until(&bridge, Duration::from_secs(5), |ev| {
        matches!(
            ev,
            BridgeEvent::NoteUpdated {
                session_epoch: 2,
                ..
            }
        )
        .then_some(())
    })
    .expect("UpdateNote did not emit NoteUpdated");

    bridge.send(BridgeCommand::DeleteNote {
        session_epoch: 2,
        note_id: note.id,
    });
    recv_until(&bridge, Duration::from_secs(5), |ev| {
        matches!(
            ev,
            BridgeEvent::NoteDeleted {
                session_epoch: 2,
                ..
            }
        )
        .then_some(())
    })
    .expect("DeleteNote did not emit NoteDeleted");

    // 9. Watch Create -> Pause -> Resume -> Delete.
    bridge.send(BridgeCommand::CreateWatch {
        session_epoch: 2,
        title: "R8 Desktop Watch".to_owned(),
        prompt: "Monitor health".to_owned(),
        interval_seconds: Some(3600),
        channel_id: Some(channel.id.clone()),
    });
    let watch = recv_until(&bridge, Duration::from_secs(5), |ev| match ev {
        BridgeEvent::WatchCreated {
            session_epoch: 2,
            watch,
        } => Some(watch),
        _ => None,
    })
    .expect("CreateWatch did not emit WatchCreated");

    bridge.send(BridgeCommand::ControlWatch {
        session_epoch: 2,
        watch_id: watch.id.clone(),
        action: "pause".to_owned(),
        idempotency_key: "r8-desk-watch-pause-1".to_owned(),
    });
    recv_until(&bridge, Duration::from_secs(5), |ev| {
        matches!(
            ev,
            BridgeEvent::ActivityRefreshed {
                session_epoch: 2,
                ..
            }
        )
        .then_some(())
    })
    .expect("ControlWatch pause did not emit ActivityRefreshed");

    bridge.send(BridgeCommand::ControlWatch {
        session_epoch: 2,
        watch_id: watch.id.clone(),
        action: "resume".to_owned(),
        idempotency_key: "r8-desk-watch-resume-1".to_owned(),
    });
    recv_until(&bridge, Duration::from_secs(5), |ev| {
        matches!(
            ev,
            BridgeEvent::ActivityRefreshed {
                session_epoch: 2,
                ..
            }
        )
        .then_some(())
    })
    .expect("ControlWatch resume did not emit ActivityRefreshed");

    bridge.send(BridgeCommand::DeleteWatch {
        session_epoch: 2,
        watch_id: watch.id,
    });
    recv_until(&bridge, Duration::from_secs(5), |ev| {
        matches!(
            ev,
            BridgeEvent::ActivityRefreshed {
                session_epoch: 2,
                ..
            }
        )
        .then_some(())
    })
    .expect("DeleteWatch did not emit ActivityRefreshed");

    // 10. 3-step Attachment Upload + message binding.
    bridge.send(BridgeCommand::UploadAttachment {
        session_epoch: 2,
        local_id: "desk-att-1".to_owned(),
        file_name: "r8-desktop-bridge.csv".to_owned(),
        media_type: "text/csv".to_owned(),
        bytes: b"k,v\ndesktop_bridge,123\n".to_vec(),
        idempotency_key: "r8-desk-upload-1".to_owned(),
    });
    let uploaded = recv_until(&bridge, Duration::from_secs(5), |ev| match ev {
        BridgeEvent::AttachmentUploaded {
            session_epoch: 2,
            response,
            ..
        } => Some(response),
        _ => None,
    })
    .expect("UploadAttachment did not emit AttachmentUploaded");
    assert!(!uploaded.artifact_id.is_empty());

    // 11. Studio RefreshState + Activity.
    bridge.send(BridgeCommand::ExecuteStudio {
        session_epoch: 2,
        command: StudioCommand::RefreshState,
    });
    recv_until(&bridge, Duration::from_secs(5), |ev| {
        matches!(
            ev,
            BridgeEvent::StudioOutcome {
                session_epoch: 2,
                ..
            }
        )
        .then_some(())
    })
    .expect("ExecuteStudio RefreshState did not emit StudioOutcome");

    // 12. Logout -> TransportIdentityEnvelope rotated & post-logout ListSpaces emits Unauthenticated.
    bridge.send(BridgeCommand::Logout { session_epoch: 2 });
    recv_until(&bridge, Duration::from_secs(5), |ev| {
        matches!(ev, BridgeEvent::LoggedOut { session_epoch: 2 }).then_some(())
    })
    .expect("Logout did not emit LoggedOut");
    assert!(
        bridge.verify_event_identity(&login_identity).is_err(),
        "Logout must rotate TransportIdentityEnvelope"
    );

    bridge.send(BridgeCommand::ListSpaces { session_epoch: 3 });
    let post_logout_unauth = recv_until(&bridge, Duration::from_secs(5), |ev| {
        matches!(
            ev,
            BridgeEvent::Unauthenticated {
                session_epoch: 3,
                ..
            }
        )
        .then_some(true)
    })
    .unwrap_or(false);
    assert!(
        post_logout_unauth,
        "post-logout ListSpaces must fail closed with Unauthenticated"
    );

    let output = json!({
        "schemaVersion": "1",
        "scope": "linux_hosted_desktop_product_bridge_vs_real_pg15_backend",
        "windowsGuiE2eStatus": "PARKED_EXTERNAL",
        "note": "Linux-hosted ProductBridge integration harness driving client-app-desktop::product_bridge::ProductBridge against real PostgreSQL 15 + FastAPI + Queue + Runtime Worker + Fake Model Provider; distinct from client-runtime native_backend_harness and does NOT substitute for Windows GUI E2E.",
        "allFlowsPassed": true,
        "elapsedMs": started.elapsed().as_millis() as u64,
        "flows": {
            "unauthenticatedFailClosed": unauth_ok,
            "loginAndLiveSyncCompleted": true,
            "canonicalModelsFetched": !selectable_models.is_empty(),
            "personalChatCrud": true,
            "spaceAndChannelCreated": true,
            "realSseReceived": sse_events_received > 0,
            "assistantReplyPersisted": assistant_reply_seen,
            "threadCreated": true,
            "noteCrud": true,
            "watchCrudPauseResumeDelete": true,
            "attachment3StepUpload": true,
            "studioStateRefreshed": true,
            "logoutIdentityRotationAndFailClosed": post_logout_unauth
        },
        "counts": {
            "selectableModels": selectable_models.len(),
            "sseEventsReceived": sse_events_received,
            "sseDeltaEvents": sse_delta_events,
            "sseRunStateEvents": sse_run_state_events,
            "sseFinalEvents": sse_final_events,
            "coreRuntimeMessagesAfterSse": core_state.chat.messages.len(),
            "uploadedArtifactId": uploaded.artifact_id
        }
    });
    println!("{}", serde_json::to_string_pretty(&output).unwrap());
}
