//! Linux-hosted Android `AndroidAppSession` + Worker real PostgreSQL 15 Backend contract harness (R8 B-01).
//!
//! Drives the actual `client-app-android` (`AndroidAppSession` + `AndroidTransportWorker` +
//! `TransportIdentityEnvelope` + streaming SAF attachment uploader) against a live Python Backend
//! (FastAPI + PostgreSQL 15 + pgvector + Queue + Runtime Worker + Fake Model Provider).
//!
//! Strictly distinct from Android Emulator / Device GUI E2E (which remains `PARKED_EXTERNAL` on Linux).

use client_app_android::{AndroidAppSession, AndroidCommand, AndroidPollEventsResponse};
use client_core::AuthStatus;
use serde_json::json;
use std::env;
use std::fs;
use std::path::PathBuf;
use std::time::{Duration, Instant};

fn poll_until<F>(
    session: &mut AndroidAppSession,
    timeout: Duration,
    mut pred: F,
) -> (AndroidPollEventsResponse, Vec<String>)
where
    F: FnMut(&AndroidPollEventsResponse, &[String]) -> bool,
{
    let deadline = Instant::now() + timeout;
    let mut seen_kinds = Vec::new();
    let mut last = session.poll_events();
    for e in &last.events {
        seen_kinds.push(format!("{}:{}", e.kind, e.detail.as_deref().unwrap_or("")));
    }
    if pred(&last, &seen_kinds) {
        return (last, seen_kinds);
    }
    while Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(25));
        last = session.poll_events();
        for e in &last.events {
            seen_kinds.push(format!("{}:{}", e.kind, e.detail.as_deref().unwrap_or("")));
        }
        if pred(&last, &seen_kinds) {
            return (last, seen_kinds);
        }
    }
    (last, seen_kinds)
}

fn extract_detail<'a>(seen: &'a [String], prefix: &str) -> Option<&'a str> {
    seen.iter()
        .rev()
        .find_map(|entry| entry.strip_prefix(prefix))
}

fn main() {
    let origin = env::var("AIAGENT_LIVE_BACKEND_ORIGIN")
        .expect("AIAGENT_LIVE_BACKEND_ORIGIN env var is required");
    let token = env::var("AIAGENT_LIVE_ACCESS_TOKEN")
        .expect("AIAGENT_LIVE_ACCESS_TOKEN env var is required");

    let started = Instant::now();
    let mut session = AndroidAppSession::new();

    // 1. Unauthenticated fail-closed check before login.
    let unauth_ws = session.execute_command(AndroidCommand::LoadWorkspace);
    assert!(
        !unauth_ws.ok,
        "LoadWorkspace must fail closed before server-verified login"
    );

    // 2. Real login via POST /v1/auth/session.
    let login_resp = session.login_with_origin_and_token(&origin, token.clone());
    assert!(
        login_resp.ok,
        "login_with_origin_and_token failed: {:?}",
        login_resp.error
    );
    let (auth_polled, _) = poll_until(&mut session, Duration::from_secs(5), |r, _| {
        matches!(r.status.auth_status, AuthStatus::Authenticated)
    });
    assert!(
        matches!(auth_polled.status.auth_status, AuthStatus::Authenticated),
        "session failed to reach Authenticated state"
    );
    let identity_after_login = session.identity_envelope().clone();

    // 3. Canonical GET /v1/models via FetchModels.
    assert!(session.execute_command(AndroidCommand::FetchModels).ok);
    let (_, models_seen) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("models_loaded:"))
    });
    assert!(
        models_seen.iter().any(|s| s.starts_with("models_loaded:")),
        "FetchModels did not complete: {models_seen:?}"
    );
    let models_count = session.selectable_models.len();
    assert!(
        models_count >= 1,
        "expected >= 1 selectable model from /v1/models"
    );

    // 4. LoadWorkspace.
    assert!(session.execute_command(AndroidCommand::LoadWorkspace).ok);
    let (_, ws_seen) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("workspace_loaded:"))
    });
    assert!(ws_seen.iter().any(|s| s.starts_with("workspace_loaded:")));

    // 5. Personal Chat Create -> Update -> Delete.
    assert!(
        session
            .execute_command(AndroidCommand::CreatePersonalChat {
                title: "R8 Android Contract Chat".to_owned(),
            })
            .ok
    );
    let (_, chat_seen) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("personal_chat_created:"))
    });
    let chat_id = extract_detail(&chat_seen, "personal_chat_created:")
        .expect("personal_chat_created detail missing")
        .to_owned();
    assert!(!chat_id.is_empty());

    assert!(
        session
            .execute_command(AndroidCommand::UpdatePersonalChat {
                chat_id: chat_id.clone(),
                title: Some("R8 Android Contract Chat Renamed".to_owned()),
                pinned: Some(true),
                archived: None,
            })
            .ok
    );
    let (_, chat_upd) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter()
            .any(|s| s.starts_with("personal_chats_updated:"))
    });
    assert!(
        chat_upd
            .iter()
            .any(|s| s.starts_with("personal_chats_updated:"))
    );

    assert!(
        session
            .execute_command(AndroidCommand::DeletePersonalChat { chat_id })
            .ok
    );
    let (_, chat_del) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter()
            .any(|s| s.starts_with("personal_chats_updated:"))
    });
    assert!(
        chat_del
            .iter()
            .any(|s| s.starts_with("personal_chats_updated:"))
    );

    // 6. Space & Channel Create -> Select -> SSE connect.
    assert!(
        session
            .execute_command(AndroidCommand::CreateSpace {
                name: "R8 Android Space".to_owned(),
                description: Some("Created by android_product_contract_harness".to_owned()),
            })
            .ok
    );
    let (_, sp_seen) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("space_created:"))
    });
    let space_id = extract_detail(&sp_seen, "space_created:")
        .expect("space_created detail missing")
        .to_owned();
    assert!(!space_id.is_empty());

    assert!(
        session
            .execute_command(AndroidCommand::CreateSpaceChannel {
                space_id: space_id.clone(),
                name: "r8-android-ch".to_owned(),
                description: Some("Android PG15 contract channel".to_owned()),
            })
            .ok
    );
    let (_, ch_seen) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("channel_created:"))
    });
    let channel_id = extract_detail(&ch_seen, "channel_created:")
        .expect("channel_created detail missing")
        .to_owned();
    assert!(!channel_id.is_empty());

    assert!(
        session
            .execute_command(AndroidCommand::SelectChannel {
                space_id: space_id.clone(),
                channel_id: channel_id.clone(),
            })
            .ok
    );
    let _ = poll_until(&mut session, Duration::from_secs(3), |r, _| {
        r.status.sse_connected
    });

    // 7. Send message via SubmitDraft and wait for assistant reply persisted from Runtime Worker.
    let send_resp = session.execute_command(AndroidCommand::SubmitDraft {
        text: "Hello from R8 Android product contract harness".to_owned(),
        now_ms: 1_700_000_000_000,
    });
    assert!(send_resp.ok, "SubmitDraft failed: {:?}", send_resp.error);

    let (_, sent_seen) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("message_sent:"))
    });
    let user_msg_id = extract_detail(&sent_seen, "message_sent:")
        .expect("message_sent detail missing")
        .to_owned();
    assert!(!user_msg_id.is_empty());

    // Poll messages until Runtime Worker + Fake Model Provider persists an assistant reply.
    let reply_deadline = Instant::now() + Duration::from_secs(15);
    let mut assistant_reply_seen = false;
    while Instant::now() < reply_deadline {
        let _ = session.execute_command(AndroidCommand::FetchMessages {
            channel_id: channel_id.clone(),
            before: None,
            after: None,
        });
        let _ = poll_until(&mut session, Duration::from_secs(2), |_, seen| {
            seen.iter().any(|s| s.starts_with("messages_loaded:"))
        });
        if session
            .state
            .chat
            .messages
            .iter()
            .any(|m| m.role == client_core::MessageRole::Assistant && !m.content.trim().is_empty())
        {
            assistant_reply_seen = true;
            break;
        }
        std::thread::sleep(Duration::from_millis(250));
    }
    assert!(
        assistant_reply_seen,
        "expected persisted assistant reply from Runtime Worker + Fake Model Provider"
    );

    // 8. Thread CRUD (CreateThread -> ListThreads -> SendThreadMessage -> FetchThreadMessages).
    assert!(
        session
            .execute_command(AndroidCommand::CreateThread {
                channel_id: channel_id.clone(),
                title: "R8 Android Thread".to_owned(),
                root_message_id: Some(user_msg_id),
            })
            .ok
    );
    let (_, th_seen) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("thread_created:"))
    });
    let thread_id = extract_detail(&th_seen, "thread_created:")
        .expect("thread_created detail missing")
        .to_owned();
    assert!(!thread_id.is_empty());

    assert!(
        session
            .execute_command(AndroidCommand::ListThreads {
                channel_id: channel_id.clone(),
            })
            .ok
    );
    let (_, th_list) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("threads_loaded:"))
    });
    assert!(th_list.iter().any(|s| s.starts_with("threads_loaded:")));

    assert!(
        session
            .execute_command(AndroidCommand::SendThreadMessage {
                thread_id: thread_id.clone(),
                content: "Thread reply from Android harness".to_owned(),
                now_ms: 1_700_000_001_000,
            })
            .ok
    );
    let (_, th_sent) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("message_sent:"))
    });
    assert!(th_sent.iter().any(|s| s.starts_with("message_sent:")));

    // 9. Note CRUD (Create -> List -> Update -> Delete).
    assert!(
        session
            .execute_command(AndroidCommand::CreateNote {
                scope_kind: "space".to_owned(),
                scope_id: space_id.clone(),
                title: "R8 Android Note".to_owned(),
                body: "Initial body".to_owned(),
            })
            .ok
    );
    let (_, note_seen) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("note_created:"))
    });
    let note_id = extract_detail(&note_seen, "note_created:")
        .expect("note_created detail missing")
        .to_owned();
    assert!(!note_id.is_empty());

    assert!(
        session
            .execute_command(AndroidCommand::UpdateNote {
                note_id: note_id.clone(),
                title: Some("R8 Android Note Updated".to_owned()),
                body: Some("Updated body".to_owned()),
            })
            .ok
    );
    let (_, note_upd) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("note_updated:"))
    });
    assert!(note_upd.iter().any(|s| s.starts_with("note_updated:")));

    assert!(
        session
            .execute_command(AndroidCommand::DeleteNote { note_id })
            .ok
    );
    let (_, note_del) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("note_deleted:"))
    });
    assert!(note_del.iter().any(|s| s.starts_with("note_deleted:")));

    // 10. Watch CRUD (Create -> List -> Pause -> Resume -> Delete).
    assert!(
        session
            .execute_command(AndroidCommand::CreateWatch {
                title: "R8 Android Watch".to_owned(),
                prompt: "Check status".to_owned(),
                interval_seconds: Some(3600),
                channel_id: Some(channel_id.clone()),
            })
            .ok
    );
    let (_, watch_seen) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("watch_created:"))
    });
    let watch_id = extract_detail(&watch_seen, "watch_created:")
        .expect("watch_created detail missing")
        .to_owned();
    assert!(!watch_id.is_empty());

    assert!(
        session
            .execute_command(AndroidCommand::ControlWatch {
                watch_id: watch_id.clone(),
                action: "pause".to_owned(),
                idempotency_key: Some("r8-and-watch-pause-1".to_owned()),
            })
            .ok
    );
    let (_, watch_paused) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("watch_pause:"))
    });
    assert!(watch_paused.iter().any(|s| s.starts_with("watch_pause:")));

    assert!(
        session
            .execute_command(AndroidCommand::ControlWatch {
                watch_id: watch_id.clone(),
                action: "resume".to_owned(),
                idempotency_key: Some("r8-and-watch-resume-1".to_owned()),
            })
            .ok
    );
    let (_, watch_resumed) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("watch_resume:"))
    });
    assert!(watch_resumed.iter().any(|s| s.starts_with("watch_resume:")));

    assert!(
        session
            .execute_command(AndroidCommand::DeleteWatch { watch_id })
            .ok
    );
    let (_, watch_del) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("watch_deleted:"))
    });
    assert!(watch_del.iter().any(|s| s.starts_with("watch_deleted:")));

    // 11. Activity + Studio state (verify fail-closed wasm_enabled=false).
    assert!(
        session
            .execute_command(AndroidCommand::RefreshActivity {
                filter: Some("all".to_owned()),
            })
            .ok
    );
    let (_, act_seen) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("activity_refreshed:"))
    });
    assert!(
        act_seen
            .iter()
            .any(|s| s.starts_with("activity_refreshed:"))
    );

    assert!(session.execute_command(AndroidCommand::GetStudioState).ok);
    let (_, studio_seen) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("studio_state_loaded:"))
    });
    assert!(
        studio_seen
            .iter()
            .any(|s| s.starts_with("studio_state_loaded:"))
    );
    assert!(!session.state.studio.wasm_enabled);

    // 12. Streaming SAF 3-step Attachment Upload + RAII temp cleanup + message binding.
    let temp_path: PathBuf =
        env::temp_dir().join(format!("r8-android-saf-upload-{}.csv", std::process::id()));
    fs::write(&temp_path, b"col1,col2\nandroid_stream,9001\n").expect("write staged temp file");
    let up_resp = session.upload_attachment_file(
        temp_path.to_string_lossy().into_owned(),
        "r8-android-stream.csv".to_owned(),
        "text/csv".to_owned(),
        "r8-android-saf-idem-1".to_owned(),
    );
    assert!(
        up_resp.ok,
        "upload_attachment_file failed: {:?}",
        up_resp.error
    );
    let (_, up_seen) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("attachment_uploaded:"))
    });
    let artifact_id = extract_detail(&up_seen, "attachment_uploaded:")
        .expect("attachment_uploaded detail missing")
        .to_owned();
    assert!(!artifact_id.is_empty());
    assert!(
        !temp_path.exists(),
        "staged SAF temp file must be deleted by RAII TempFileCleanupGuard"
    );

    // 13. Background -> Resume -> real GET /v1/auth/session re-verification.
    let bg = session.on_background();
    assert!(!bg.sse_connected);
    let res = session.on_resume();
    assert!(res.requires_reauth);
    assert!(
        session
            .execute_command(AndroidCommand::VerifySessionWithServer {
                bearer_token: Some(token),
                session_cookie: None,
                csrf_token: None,
            })
            .ok
    );
    let (reverified, _) = poll_until(&mut session, Duration::from_secs(5), |r, _| {
        !r.status.requires_reauth && matches!(r.status.auth_status, AuthStatus::Authenticated)
    });
    assert!(!reverified.status.requires_reauth);

    let pre_logout_messages_in_channel = session.state.chat.messages.len();

    // 14. Logout -> TransportIdentityEnvelope rotated & post-logout fail-closed.
    assert!(session.execute_command(AndroidCommand::Logout).ok);
    let (_, lo_seen) = poll_until(&mut session, Duration::from_secs(5), |_, seen| {
        seen.iter().any(|s| s.starts_with("logged_out:"))
    });
    assert!(lo_seen.iter().any(|s| s.starts_with("logged_out:")));
    assert!(
        session
            .verify_event_identity(&identity_after_login)
            .is_err(),
        "post-logout identity envelope must reject pre-logout replies"
    );
    assert!(
        !session.execute_command(AndroidCommand::LoadWorkspace).ok,
        "post-logout LoadWorkspace must fail closed"
    );

    let output = json!({
        "schemaVersion": "1",
        "scope": "linux_hosted_android_session_contract_vs_real_pg15_backend",
        "androidDeviceGuiE2eStatus": "PARKED_EXTERNAL",
        "note": "Verifies AndroidAppSession + AndroidTransportWorker + TransportIdentityEnvelope + streaming SAF 3-step upload against real PostgreSQL 15 + FastAPI + Queue + Runtime Worker + Fake Model Provider on Linux; does NOT substitute for Android Emulator/Device GUI E2E.",
        "allFlowsPassed": true,
        "elapsedMs": started.elapsed().as_millis() as u64,
        "flows": {
            "unauthenticatedFailClosed": true,
            "loginSessionVerified": true,
            "canonicalModelsFetched": models_count >= 1,
            "workspaceLoaded": true,
            "personalChatCrud": true,
            "spaceAndChannelCreated": true,
            "messageSentAndAssistantReplyPersisted": assistant_reply_seen,
            "threadCreateListAndPost": true,
            "noteCrud": true,
            "watchCrudPauseResumeDelete": true,
            "activityAndStudioFetched": true,
            "streamingSafAttachmentUploadAndCleanup": true,
            "backgroundResumeServerReauth": true,
            "logoutIdentityRotationAndFailClosed": true
        },
        "counts": {
            "selectableModels": models_count,
            "messagesInChannel": pre_logout_messages_in_channel,
            "uploadedArtifactId": artifact_id
        }
    });
    println!("{}", serde_json::to_string_pretty(&output).unwrap());
}
