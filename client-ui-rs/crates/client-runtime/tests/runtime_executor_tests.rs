use client_core::{AppState, Effect, reduce};
use client_runtime::{
    ArtifactPolicy, ArtifactPreviewDisposition, EffectExecutionReport, ObserveConnectRequest,
    ObservePolicy, RuntimeCommand, RuntimeCredentials, RuntimeEvent, RuntimeExecutor, RuntimeScope,
    RuntimeScopeEnvelope, StudioRuntimeCommand, build_runtime_client, is_stale_envelope,
    is_stale_epoch, validate_observe_ws_url,
};

#[test]
#[cfg(not(feature = "allow-loopback-http"))]
fn release_default_rejects_plaintext_http_and_ws() {
    let http_err = build_runtime_client("http://127.0.0.1:8080", None, None, None).unwrap_err();
    assert!(
        http_err.to_string().contains("https://"),
        "expected https-only error, got: {http_err}"
    );

    let ws_err = validate_observe_ws_url("ws://127.0.0.1:8080/v1/observe/ws").unwrap_err();
    assert!(
        ws_err.to_string().contains("wss://"),
        "expected wss-only error, got: {ws_err}"
    );
}

#[test]
fn debug_formatting_never_exposes_tokens_cookies_csrf_or_tickets() {
    let secret_bearer = "aiag_super_secret_bearer_999";
    let secret_cookie = "aiagent_session=cookie_secret_888";
    let secret_csrf = "csrf_secret_777";
    let secret_login = "login_token_666";
    let secret_ticket = "observe_ticket_555";

    let creds = RuntimeCredentials {
        bearer_token: Some(secret_bearer.to_string()),
        cookie: Some(secret_cookie.to_string()),
        csrf_token: Some(secret_csrf.to_string()),
    };
    let creds_dbg = format!("{creds:?}");
    assert!(!creds_dbg.contains(secret_bearer));
    assert!(!creds_dbg.contains(secret_cookie));
    assert!(!creds_dbg.contains(secret_csrf));
    assert!(creds_dbg.contains("[REDACTED]"));

    let connect_cmd = RuntimeCommand::ConnectAndSync {
        envelope: RuntimeScopeEnvelope::new(1, 0),
        server_url: "https://example.invalid".to_string(),
        credentials: creds,
    };
    let connect_dbg = format!("{connect_cmd:?}");
    assert!(!connect_dbg.contains(secret_bearer));
    assert!(!connect_dbg.contains(secret_cookie));
    assert!(!connect_dbg.contains(secret_csrf));

    let login_cmd = RuntimeCommand::Login {
        envelope: RuntimeScopeEnvelope::new(1, 0),
        server_url: "https://example.invalid".to_string(),
        token: secret_login.to_string(),
        ttl_seconds: Some(3600),
    };
    let login_dbg = format!("{login_cmd:?}");
    assert!(!login_dbg.contains(secret_login));
    assert!(login_dbg.contains("[REDACTED]"));

    let obs_req = ObserveConnectRequest {
        ws_url: "wss://example.invalid/v1/observe".to_string(),
        ticket: secret_ticket.to_string(),
        task_id: "t-1".to_string(),
        session_id: "s-1".to_string(),
        subscription_id: "sub-1".to_string(),
        revocation_epoch: 1,
    };
    let obs_cmd = RuntimeCommand::OpenObserveStream {
        envelope: RuntimeScopeEnvelope::new(1, 1),
        request: obs_req,
    };
    let obs_dbg = format!("{obs_cmd:?}");
    assert!(!obs_dbg.contains(secret_ticket));
    assert!(obs_dbg.contains("[REDACTED]"));
}

#[test]
fn scope_envelope_fencing_detects_stale_epoch_revocation_principal_and_tenant() {
    assert!(is_stale_epoch(2, 1));
    assert!(!is_stale_epoch(2, 2));

    let active = RuntimeScopeEnvelope::new(3, 5)
        .with_principal("alice (bearer)")
        .with_scope(RuntimeScope {
            account_id: Some("acct-1".to_string()),
            tenant_id: Some("tenant-a".to_string()),
            workspace_id: Some("ws-1".to_string()),
            channel_id: Some("ch-1".to_string()),
            task_id: None,
        });

    assert!(!is_stale_envelope(&active, &active));
    assert!(is_stale_envelope(&active, &RuntimeScopeEnvelope::new(2, 5)));
    assert!(is_stale_envelope(&active, &RuntimeScopeEnvelope::new(3, 4)));

    let wrong_principal = active.clone().with_principal("bob (bearer)");
    assert!(is_stale_envelope(&active, &wrong_principal));

    let mut wrong_tenant = active.clone();
    wrong_tenant.scope.tenant_id = Some("tenant-b".to_string());
    assert!(is_stale_envelope(&active, &wrong_tenant));
}

#[test]
fn all_effect_variants_are_explicitly_handled_and_host_effects_never_silently_dropped() {
    let mut exec = RuntimeExecutor::new();
    exec.set_active_envelope(RuntimeScopeEnvelope::new(2, 1));

    // OS/host-specific effects MUST return RequiresHostBridge rather than silent Executed.
    let host_effects = vec![
        Effect::PurgeSecretStore,
        Effect::PurgeKvPrefix {
            prefix: "cache:".to_string(),
        },
        Effect::RevokeObjectUrls {
            urls: vec!["blob:1".to_string()],
        },
        Effect::EmitNotice {
            message: "hello".to_string(),
        },
    ];
    for eff in host_effects {
        let report = exec.execute_effect(eff.clone());
        match report {
            EffectExecutionReport::RequiresHostBridge(returned) => assert_eq!(returned, eff),
            other => panic!("expected RequiresHostBridge for {eff:?}, got {other:?}"),
        }
    }

    // Stream/cancellation effects execute locally.
    assert!(matches!(
        exec.execute_effect(Effect::CancelAllInFlightRequests {
            reason: "test".to_string()
        }),
        EffectExecutionReport::Executed { .. }
    ));
    assert!(matches!(
        exec.execute_effect(Effect::CloseSseStream),
        EffectExecutionReport::Executed { .. }
    ));
    assert!(matches!(
        exec.execute_effect(Effect::CloseBrowserObserveSocket),
        EffectExecutionReport::Executed { .. }
    ));

    // All epoch-tagged network effects with stale epoch=1 (active=2) MUST return StaleDiscarded.
    let stale_effects = vec![
        Effect::FetchChannelMessages {
            session_epoch: 1,
            channel_id: "ch-1".to_string(),
            thread_id: None,
            before: None,
            after: None,
        },
        Effect::CreatePersonalChatAndPostMessage {
            session_epoch: 1,
            chat_id: "c-1".to_string(),
            channel_id: "ch-1".to_string(),
            content: "hi".to_string(),
            model: None,
            artifact_ids: vec![],
            idempotency_key: "ik-1".to_string(),
            logical_op_id: "op-1".to_string(),
        },
        Effect::PostMessage {
            session_epoch: 1,
            channel_id: "ch-1".to_string(),
            thread_id: None,
            content: "hi".to_string(),
            model: None,
            artifact_ids: vec![],
            idempotency_key: "ik-2".to_string(),
            logical_op_id: "op-2".to_string(),
        },
        Effect::ConnectSseStream {
            session_epoch: 1,
            channel_id: "ch-1".to_string(),
            last_event_id: None,
        },
        Effect::ReloadFullSnapshot {
            session_epoch: 1,
            reason: "410".to_string(),
        },
        Effect::PostApprovalDecision {
            session_epoch: 1,
            approval_id: "ap-1".to_string(),
            decision: "approve".to_string(),
            request_sha256: "abc".to_string(),
            record_version: 1,
            goal_revision: 1,
            idempotency_key: "ik-3".to_string(),
            logical_op_id: "op-3".to_string(),
        },
        Effect::PersistStudioRelease {
            session_epoch: 1,
            draft_id: "rel-1".to_string(),
            artifact_sha256: "deadbeef".to_string(),
        },
        Effect::RollbackStudioToLkg {
            session_epoch: 1,
            release_id: Some("rel-0".to_string()),
        },
    ];
    for eff in stale_effects {
        let report = exec.execute_effect(eff.clone());
        assert!(
            matches!(
                report,
                EffectExecutionReport::StaleDiscarded {
                    effect_session_epoch: 1,
                    ..
                }
            ),
            "expected StaleDiscarded for {eff:?}, got {report:?}"
        );
    }

    // Observe production_hard_off defaults to true (fail-closed).
    assert!(exec.observe_policy().production_hard_off);
    let mut events = Vec::new();
    exec.execute_command(
        RuntimeCommand::OpenObserveStream {
            envelope: RuntimeScopeEnvelope::new(2, 1),
            request: ObserveConnectRequest {
                ws_url: "wss://example.invalid/v1/observe/ws".to_string(),
                ticket: "valid_ticket_123".to_string(),
                task_id: "task-1".to_string(),
                session_id: "sess-1".to_string(),
                subscription_id: "sub-1".to_string(),
                revocation_epoch: 1,
            },
        },
        &mut |ev| events.push(ev),
    );
    assert!(events.iter().any(|ev| matches!(
        ev,
        RuntimeEvent::ObserveRejected { reason, .. } if reason.contains("production_hard_off")
    )));

    // Keep unused imports clean in non-loopback builds.
    let _ = (
        ArtifactPolicy::default(),
        ArtifactPreviewDisposition::SizeLimitExceeded {
            artifact_id: String::new(),
            byte_length: 0,
            max_bytes: 0,
        },
        ObservePolicy::default(),
        StudioRuntimeCommand::RefreshState,
        AppState::default(),
        reduce,
        build_runtime_client,
        validate_observe_ws_url,
    );
}

#[cfg(feature = "allow-loopback-http")]
mod loopback_integration {
    use super::*;
    use client_core::{Action, ApprovalSettleResult, ObserveFreshness, SseEventKind};
    use client_runtime::{RuntimeWorker, StudioRuntimeOutcome};
    use client_transport::{
        CreateWatchRequest, ObserveFrameDecoder, ObserveFrameMeta as WireObserveFrameMeta,
        StudioGenerateRequest, StudioPreviewRequest,
    };
    use serde_json::json;
    use std::collections::HashMap;
    use std::io::{BufRead, BufReader, Read, Write};
    use std::net::TcpListener;
    use std::sync::{
        Arc, Mutex,
        atomic::{AtomicBool, AtomicUsize, Ordering},
    };
    use std::thread;
    use std::time::{Duration, Instant};

    struct RecordedRequest {
        method: String,
        path: String,
        headers: HashMap<String, String>,
        _body: Vec<u8>,
    }

    enum MockResponse {
        Json(u16, Vec<u8>),
        Raw {
            status: u16,
            content_type: &'static str,
            body: Vec<u8>,
        },
        DropConnection,
    }

    fn spawn_http_server<F>(handler: F) -> (String, Arc<Mutex<Vec<RecordedRequest>>>, impl FnOnce())
    where
        F: Fn(&RecordedRequest) -> MockResponse + Send + Sync + 'static,
    {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        listener.set_nonblocking(true).unwrap();

        let stop = Arc::new(AtomicBool::new(false));
        let stop_clone = Arc::clone(&stop);
        let handler = Arc::new(handler);
        let log: Arc<Mutex<Vec<RecordedRequest>>> = Arc::new(Mutex::new(Vec::new()));
        let log_clone = Arc::clone(&log);

        let handle = thread::spawn(move || {
            while !stop_clone.load(Ordering::SeqCst) {
                match listener.accept() {
                    Ok((mut stream, _)) => {
                        let _ = stream.set_nonblocking(false);
                        let mut reader = BufReader::new(stream.try_clone().unwrap());
                        let mut req_line = String::new();
                        if reader.read_line(&mut req_line).unwrap_or(0) == 0 {
                            continue;
                        }
                        let mut parts = req_line.split_whitespace();
                        let method = parts.next().unwrap_or("GET").to_string();
                        let path = parts.next().unwrap_or("/").to_string();
                        let mut headers = HashMap::new();
                        let mut content_len = 0usize;
                        loop {
                            let mut line = String::new();
                            if reader.read_line(&mut line).unwrap_or(0) == 0 {
                                break;
                            }
                            let trimmed = line.trim_end_matches(['\r', '\n']);
                            if trimmed.is_empty() {
                                break;
                            }
                            if let Some((k, v)) = trimmed.split_once(':') {
                                let key = k.trim().to_ascii_lowercase();
                                let val = v.trim().to_string();
                                if key == "content-length" {
                                    content_len = val.parse().unwrap_or(0);
                                }
                                headers.insert(key, val);
                            }
                        }
                        let mut body = vec![0u8; content_len];
                        if content_len > 0 {
                            let _ = reader.read_exact(&mut body);
                        }
                        let req = RecordedRequest {
                            method,
                            path,
                            headers,
                            _body: body,
                        };
                        let resp = handler(&req);
                        log_clone.lock().unwrap().push(req);

                        match resp {
                            MockResponse::Json(status, bytes) => {
                                let head = format!(
                                    "HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                                    bytes.len()
                                );
                                let _ = stream.write_all(head.as_bytes());
                                let _ = stream.write_all(&bytes);
                                let _ = stream.flush();
                            }
                            MockResponse::Raw {
                                status,
                                content_type,
                                body: bytes,
                            } => {
                                let head = format!(
                                    "HTTP/1.1 {status} OK\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                                    bytes.len()
                                );
                                let _ = stream.write_all(head.as_bytes());
                                let _ = stream.write_all(&bytes);
                                let _ = stream.flush();
                            }
                            MockResponse::DropConnection => {
                                drop(stream);
                            }
                        }
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(5));
                    }
                    Err(_) => break,
                }
            }
        });

        let origin = format!("http://127.0.0.1:{port}");
        let shutdown = move || {
            stop.store(true, Ordering::SeqCst);
            let _ = handle.join();
        };
        (origin, log, shutdown)
    }

    fn write_ws_server_frame(stream: &mut impl Write, opcode: u8, payload: &[u8]) {
        let mut header = vec![0x80 | (opcode & 0x0F)];
        if payload.len() <= 125 {
            header.push(payload.len() as u8);
        } else if payload.len() <= u16::MAX as usize {
            header.push(126);
            header.extend_from_slice(&(payload.len() as u16).to_be_bytes());
        } else {
            header.push(127);
            header.extend_from_slice(&(payload.len() as u64).to_be_bytes());
        }
        let _ = stream.write_all(&header);
        let _ = stream.write_all(payload);
        let _ = stream.flush();
    }

    #[test]
    fn full_product_lifecycle_auth_crud_models_send_cursor_upload_studio_artifacts() {
        let (origin, log, shutdown) = spawn_http_server(|req| {
            match (req.method.as_str(), req.path.as_str()) {
                ("POST", "/v1/auth/session") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "schemaVersion": "1.0",
                        "authenticated": true,
                        "authMode": "session",
                        "userId": "u-r6a",
                        "tenantId": "t-r6a",
                        "workspaceId": "ws-r6a"
                    }))
                    .unwrap(),
                ),
                ("GET", "/v1/auth/session") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "schemaVersion": "1.0",
                        "authenticated": true,
                        "authMode": "bearer",
                        "userId": "u-r6a",
                        "tenantId": "t-r6a",
                        "workspaceId": "ws-r6a"
                    }))
                    .unwrap(),
                ),
                ("DELETE", "/v1/auth/session") => MockResponse::Json(200, b"{}".to_vec()),
                ("GET", "/v1/models") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "schemaVersion": "1.0",
                        "gatewayConnected": true,
                        "catalogRevision": "rev-1",
                        "models": [
                            { "model": "gemini-2.5-pro", "enabled": true, "selectable": true },
                            { "model": "disabled-model", "enabled": false, "selectable": false }
                        ]
                    }))
                    .unwrap(),
                ),
                ("GET", "/v1/ui/chats") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "schemaVersion": "1.0",
                        "items": [{ "id": "chat-1", "title": "Main", "defaultChannelId": "ch-chat-1" }]
                    }))
                    .unwrap(),
                ),
                ("POST", "/v1/ui/chats") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "chat": { "id": "chat-2", "title": "Created Chat", "defaultChannelId": "ch-chat-2" }
                    }))
                    .unwrap(),
                ),
                ("PATCH", "/v1/ui/chats/chat-2") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "chat": { "id": "chat-2", "title": "Renamed Chat", "pinned": true }
                    }))
                    .unwrap(),
                ),
                ("DELETE", "/v1/ui/chats/chat-2") => MockResponse::Json(200, b"{}".to_vec()),
                ("GET", "/v1/ui/spaces") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "schemaVersion": "1.0",
                        "items": [{ "id": "sp-1", "name": "Core", "defaultChannelId": "ch-1" }]
                    }))
                    .unwrap(),
                ),
                ("POST", "/v1/ui/spaces") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "space": { "id": "sp-2", "name": "R6 Space", "defaultChannelId": "ch-2" },
                        "defaultChannel": { "id": "ch-2", "spaceId": "sp-2", "name": "general", "isDefault": true }
                    }))
                    .unwrap(),
                ),
                ("GET", "/v1/ui/spaces/sp-1/channels") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "schemaVersion": "1.0",
                        "items": [{ "id": "ch-1", "spaceId": "sp-1", "name": "general" }]
                    }))
                    .unwrap(),
                ),
                ("POST", "/v1/ui/spaces/sp-1/channels") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "channel": { "id": "ch-new", "spaceId": "sp-1", "name": "dev" }
                    }))
                    .unwrap(),
                ),
                ("GET", p) if p.starts_with("/v1/ui/channels/ch-1/messages") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "schemaVersion": "1.0",
                        "items": [{
                            "id": "m-old",
                            "spaceId": "sp-1",
                            "channelId": "ch-1",
                            "role": "assistant",
                            "content": "older message"
                        }],
                        "pageInfo": {
                            "limit": 20,
                            "hasMoreOlder": true,
                            "hasMoreNewer": false,
                            "nextBeforeCursor": "cur-prev-1"
                        }
                    }))
                    .unwrap(),
                ),
                ("POST", "/v1/ui/channels/ch-1/messages") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "schemaVersion": "1.0",
                        "message": {
                            "id": "m-sent-1",
                            "spaceId": "sp-1",
                            "channelId": "ch-1",
                            "role": "user",
                            "content": "run task please",
                            "taskId": "task-1",
                            "runId": "run-1"
                        },
                        "taskId": "task-1",
                        "runId": "run-1"
                    }))
                    .unwrap(),
                ),
                ("GET", "/v1/ui/channels/ch-1/threads") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "schemaVersion": "1.0",
                        "items": [{ "id": "th-1", "channelId": "ch-1", "title": "Thread 1" }]
                    }))
                    .unwrap(),
                ),
                ("POST", "/v1/ui/channels/ch-1/threads") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "thread": { "id": "th-2", "channelId": "ch-1", "title": "Thread 2" }
                    }))
                    .unwrap(),
                ),
                ("GET", "/v1/ui/notes?scopeKind=channel&scopeId=ch-1") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "schemaVersion": "1.0",
                        "items": [{ "id": "n-1", "scopeKind": "channel", "scopeId": "ch-1", "title": "N1", "body": "B1" }]
                    }))
                    .unwrap(),
                ),
                ("POST", "/v1/ui/notes") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "note": { "id": "n-2", "scopeKind": "channel", "scopeId": "ch-1", "title": "N2", "body": "B2" }
                    }))
                    .unwrap(),
                ),
                ("PATCH", "/v1/ui/notes/n-2") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "note": { "id": "n-2", "scopeKind": "channel", "scopeId": "ch-1", "title": "N2-upd", "body": "B2-upd" }
                    }))
                    .unwrap(),
                ),
                ("DELETE", "/v1/ui/notes/n-2") => MockResponse::Json(200, b"{}".to_vec()),
                ("GET", p) if p.starts_with("/v1/ui/activity") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "schemaVersion": "1.0",
                        "filter": "all",
                        "badgeCounts": { "pendingApprovals": 1, "runningRuns": 1, "activeWatches": 1 },
                        "items": []
                    }))
                    .unwrap(),
                ),
                ("GET", "/v1/watches") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({ "schemaVersion": "1.0", "items": [] })).unwrap(),
                ),
                ("POST", "/v1/watches") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "id": "w-1",
                        "title": "CI Watch",
                        "status": "active"
                    }))
                    .unwrap(),
                ),
                ("POST", "/v1/tasks/task-1/stop") => MockResponse::Json(200, b"{}".to_vec()),
                // 3-step attachment upload
                ("POST", "/v1/multimodal/uploads") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "uploadId": "up-1",
                        "chunkSizeBytes": 1024
                    }))
                    .unwrap(),
                ),
                ("PUT", "/v1/multimodal/uploads/up-1/chunks/0") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "uploadId": "up-1",
                        "index": 0,
                        "receivedBytes": 11
                    }))
                    .unwrap(),
                ),
                ("POST", "/v1/multimodal/uploads/up-1/complete") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "artifactId": "art-up-1",
                        "sha256": "abc123",
                        "sizeBytes": 11
                    }))
                    .unwrap(),
                ),
                // Artifacts: safe text, raw HTML, oversized
                ("GET", "/v1/artifacts/generated/art-safe/download") => MockResponse::Raw {
                    status: 200,
                    content_type: "text/plain",
                    body: b"safe preview text".to_vec(),
                },
                ("GET", "/v1/artifacts/generated/art-html/download") => MockResponse::Raw {
                    status: 200,
                    content_type: "text/html",
                    body: b"<!doctype html><script>alert(1)</script>".to_vec(),
                },
                ("GET", "/v1/artifacts/generated/art-big/download") => MockResponse::Raw {
                    status: 200,
                    content_type: "text/plain",
                    body: vec![b'x'; 2048],
                },
                // Studio
                ("GET", "/v1/ui/studio/state") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "schemaVersion": "1.0",
                        "activeThemeRelease": null,
                        "activeWidgetReleases": [],
                        "lkgThemeRelease": null,
                        "revocationEpoch": 2,
                        "quarantineEvents": [],
                        "policy": { "wasmEnabled": false }
                    }))
                    .unwrap(),
                ),
                ("POST", "/v1/ui/studio/generate") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "schemaVersion": "1.0",
                        "release": {
                            "id": "rel-1",
                            "packageKind": "client-theme",
                            "extensionId": "ext-1",
                            "version": "1.0.0",
                            "title": "Nord",
                            "status": "draft",
                            "artifactSha256": "sha-rel-1",
                            "revocationEpoch": 2
                        }
                    }))
                    .unwrap(),
                ),
                ("POST", "/v1/ui/studio/space-proposal") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "schemaVersion": "1.0",
                        "valid": true,
                        "errors": [],
                        "artifactSha256": "sha-rel-1"
                    }))
                    .unwrap(),
                ),
                ("POST", "/v1/ui/studio/releases/rel-1/approve")
                | ("POST", "/v1/ui/studio/releases/rel-1/install")
                | ("POST", "/v1/ui/studio/releases/rel-1/activate")
                | ("POST", "/v1/ui/studio/releases/rel-1/revoke")
                | ("POST", "/v1/ui/studio/rollback") => MockResponse::Json(
                    200,
                    serde_json::to_vec(&json!({
                        "schemaVersion": "1.0",
                        "release": {
                            "id": "rel-1",
                            "packageKind": "client-theme",
                            "extensionId": "ext-1",
                            "version": "1.0.0",
                            "title": "Nord",
                            "status": "active",
                            "artifactSha256": "sha-rel-1",
                            "revocationEpoch": 2
                        }
                    }))
                    .unwrap(),
                ),
                _ => MockResponse::Json(404, b"{}".to_vec()),
            }
        });

        let mut exec = RuntimeExecutor::new();
        exec.set_artifact_policy(ArtifactPolicy {
            max_preview_bytes: 512,
            max_download_bytes: 1024,
        });

        let env = RuntimeScopeEnvelope::new(1, 0);
        let mut events = Vec::new();
        exec.execute_command(
            RuntimeCommand::ConnectAndSync {
                envelope: env.clone(),
                server_url: origin.clone(),
                credentials: RuntimeCredentials::bearer("tok-r6a"),
            },
            &mut |e| events.push(e),
        );
        assert!(matches!(
            events.last(),
            Some(RuntimeEvent::LiveSyncCompleted { .. })
        ));
        let active_env = exec.active_envelope().clone();
        assert_eq!(active_env.revocation_epoch, 2);

        // Model catalog
        events.clear();
        exec.execute_command(
            RuntimeCommand::FetchModels {
                envelope: active_env.clone(),
            },
            &mut |e| events.push(e),
        );
        match events.pop() {
            Some(RuntimeEvent::ModelsLoaded { catalog, .. }) => {
                assert_eq!(catalog.selectable_models(), vec!["gemini-2.5-pro"]);
            }
            other => panic!("expected ModelsLoaded, got {other:?}"),
        }

        // CRUD: Chat, Space, Channel, Thread, Note
        events.clear();
        exec.execute_command(
            RuntimeCommand::CreatePersonalChat {
                envelope: active_env.clone(),
                title: "Created Chat".to_string(),
            },
            &mut |e| events.push(e),
        );
        exec.execute_command(
            RuntimeCommand::UpdatePersonalChat {
                envelope: active_env.clone(),
                chat_id: "chat-2".to_string(),
                title: Some("Renamed Chat".to_string()),
                pinned: Some(true),
                archived: None,
            },
            &mut |e| events.push(e),
        );
        exec.execute_command(
            RuntimeCommand::DeletePersonalChat {
                envelope: active_env.clone(),
                chat_id: "chat-2".to_string(),
            },
            &mut |e| events.push(e),
        );
        exec.execute_command(
            RuntimeCommand::CreateSpace {
                envelope: active_env.clone(),
                name: "R6 Space".to_string(),
                description: None,
            },
            &mut |e| events.push(e),
        );
        exec.execute_command(
            RuntimeCommand::CreateSpaceChannel {
                envelope: active_env.clone(),
                space_id: "sp-1".to_string(),
                name: "dev".to_string(),
                description: None,
            },
            &mut |e| events.push(e),
        );
        exec.execute_command(
            RuntimeCommand::CreateThread {
                envelope: active_env.clone(),
                channel_id: "ch-1".to_string(),
                title: "Thread 2".to_string(),
                root_message_id: None,
            },
            &mut |e| events.push(e),
        );
        exec.execute_command(
            RuntimeCommand::CreateNote {
                envelope: active_env.clone(),
                scope_kind: "channel".to_string(),
                scope_id: "ch-1".to_string(),
                title: "N2".to_string(),
                body: "B2".to_string(),
            },
            &mut |e| events.push(e),
        );
        exec.execute_command(
            RuntimeCommand::UpdateNote {
                envelope: active_env.clone(),
                note_id: "n-2".to_string(),
                title: Some("N2-upd".to_string()),
                body: Some("B2-upd".to_string()),
            },
            &mut |e| events.push(e),
        );
        exec.execute_command(
            RuntimeCommand::DeleteNote {
                envelope: active_env.clone(),
                note_id: "n-2".to_string(),
            },
            &mut |e| events.push(e),
        );
        assert!(
            events
                .iter()
                .any(|e| matches!(e, RuntimeEvent::PersonalChatCreated { .. }))
        );
        assert!(
            events
                .iter()
                .any(|e| matches!(e, RuntimeEvent::SpaceCreated { .. }))
        );
        assert!(
            events
                .iter()
                .any(|e| matches!(e, RuntimeEvent::ChannelCreated { .. }))
        );
        assert!(
            events
                .iter()
                .any(|e| matches!(e, RuntimeEvent::ThreadCreated { .. }))
        );
        assert!(
            events.iter().any(
                |e| matches!(e, RuntimeEvent::NoteDeleted { note_id, .. } if note_id == "n-2")
            )
        );

        // Cursor paging via Effect::FetchChannelMessages
        let page_report = exec.execute_effect(Effect::FetchChannelMessages {
            session_epoch: active_env.session_epoch,
            channel_id: "ch-1".to_string(),
            thread_id: None,
            before: Some("cur-1".to_string()),
            after: None,
        });
        match page_report {
            EffectExecutionReport::Executed { actions, .. } => {
                assert!(matches!(
                    actions.first(),
                    Some(Action::MessagesPageLoaded {
                        preserve_older: true,
                        ..
                    })
                ));
            }
            other => panic!("expected Executed for FetchChannelMessages, got {other:?}"),
        }

        // Send message with Idempotency-Key
        let send_report = exec.execute_effect(Effect::PostMessage {
            session_epoch: active_env.session_epoch,
            channel_id: "ch-1".to_string(),
            thread_id: None,
            content: "run task please".to_string(),
            model: Some("gemini-2.5-pro".to_string()),
            artifact_ids: vec![],
            idempotency_key: "idem-msg-42".to_string(),
            logical_op_id: "op-msg-42".to_string(),
        });
        assert!(matches!(
            send_report,
            EffectExecutionReport::Executed { .. }
        ));

        // 3-step Attachment upload
        events.clear();
        exec.execute_command(
            RuntimeCommand::UploadAttachment {
                envelope: active_env.clone(),
                local_id: "loc-1".to_string(),
                file_name: "notes.txt".to_string(),
                media_type: "text/plain".to_string(),
                bytes: b"hello world".to_vec(),
                idempotency_key: "idem-up-1".to_string(),
            },
            &mut |e| events.push(e),
        );
        assert!(matches!(
            events.last(),
            Some(RuntimeEvent::AttachmentUploaded { response, .. }) if response.artifact_id == "art-up-1"
        ));

        // Watch & Task stop
        events.clear();
        exec.execute_command(
            RuntimeCommand::CreateWatch {
                envelope: active_env.clone(),
                request: CreateWatchRequest {
                    title: "CI Watch".to_string(),
                    prompt: "check".to_string(),
                    channel_id: Some("ch-1".to_string()),
                    interval_seconds: Some(300),
                },
            },
            &mut |e| events.push(e),
        );
        exec.execute_command(
            RuntimeCommand::ControlTask {
                envelope: active_env.clone(),
                task_id: "task-1".to_string(),
                action: "stop".to_string(),
                idempotency_key: "idem-stop-1".to_string(),
            },
            &mut |e| events.push(e),
        );
        assert!(
            events
                .iter()
                .any(|e| matches!(e, RuntimeEvent::WatchCreated { .. }))
        );

        // Artifact preview: safe text, raw HTML blocked, oversized blocked
        events.clear();
        exec.execute_command(
            RuntimeCommand::FetchArtifactPreview {
                envelope: active_env.clone(),
                artifact_id: "art-safe".to_string(),
            },
            &mut |e| events.push(e),
        );
        assert!(events.iter().any(|e| matches!(
            e,
            RuntimeEvent::ArtifactPreviewReady {
                disposition: ArtifactPreviewDisposition::SafePreview { .. },
                ..
            }
        )));

        events.clear();
        exec.execute_command(
            RuntimeCommand::FetchArtifactPreview {
                envelope: active_env.clone(),
                artifact_id: "art-html".to_string(),
            },
            &mut |e| events.push(e),
        );
        assert!(events.iter().any(|e| matches!(
            e,
            RuntimeEvent::ArtifactPreviewReady {
                disposition: ArtifactPreviewDisposition::RawHtmlExecutionRejected { .. },
                ..
            }
        )));
        assert!(!events.iter().any(|e| matches!(
            e,
            RuntimeEvent::CoreAction { action, .. } if matches!(action.as_ref(), Action::ArtifactPreviewLoaded { .. })
        )));

        events.clear();
        exec.execute_command(
            RuntimeCommand::FetchArtifactPreview {
                envelope: active_env.clone(),
                artifact_id: "art-big".to_string(),
            },
            &mut |e| events.push(e),
        );
        assert!(events.iter().any(|e| matches!(
            e,
            RuntimeEvent::ArtifactPreviewReady {
                disposition: ArtifactPreviewDisposition::SizeLimitExceeded { .. },
                ..
            }
        )));

        // Studio full lifecycle + rollback reauth gate
        for studio_cmd in [
            StudioRuntimeCommand::Generate(StudioGenerateRequest {
                package_kind: "client-theme".to_string(),
                prompt: "Nord dark".to_string(),
                generation_mode: Some("template".to_string()),
                model: None,
                requested_capabilities: vec![],
            }),
            StudioRuntimeCommand::Preview(StudioPreviewRequest {
                prompt: "Nord dark".to_string(),
                space_id: Some("sp-1".to_string()),
                model: None,
            }),
            StudioRuntimeCommand::Approve {
                release_id: "rel-1".to_string(),
                expected_artifact_sha256: Some("sha-rel-1".to_string()),
            },
            StudioRuntimeCommand::Install {
                release_id: "rel-1".to_string(),
                expected_artifact_sha256: Some("sha-rel-1".to_string()),
            },
            StudioRuntimeCommand::Activate {
                release_id: "rel-1".to_string(),
                expected_artifact_sha256: Some("sha-rel-1".to_string()),
            },
            StudioRuntimeCommand::Revoke {
                release_id: "rel-1".to_string(),
                expected_artifact_sha256: Some("sha-rel-1".to_string()),
            },
            StudioRuntimeCommand::Rollback {
                confirm_reauth: true,
                target_release_id: None,
            },
        ] {
            events.clear();
            exec.execute_command(
                RuntimeCommand::ExecuteStudio {
                    envelope: active_env.clone(),
                    command: studio_cmd,
                },
                &mut |e| events.push(e),
            );
            assert!(
                matches!(events.last(), Some(RuntimeEvent::StudioOutcome { .. })),
                "studio command failed: {events:?}"
            );
        }

        // Studio rollback without confirm_reauth must fail-closed
        events.clear();
        exec.execute_command(
            RuntimeCommand::ExecuteStudio {
                envelope: active_env.clone(),
                command: StudioRuntimeCommand::Rollback {
                    confirm_reauth: false,
                    target_release_id: None,
                },
            },
            &mut |e| events.push(e),
        );
        assert!(matches!(
            events.last(),
            Some(RuntimeEvent::Error { context, .. }) if context == "studio"
        ));

        // ValidateSession & Logout
        events.clear();
        exec.execute_command(
            RuntimeCommand::ValidateSession {
                envelope: active_env.clone(),
            },
            &mut |e| events.push(e),
        );
        assert!(matches!(
            events.last(),
            Some(RuntimeEvent::SessionValidated { .. })
        ));

        events.clear();
        exec.execute_command(
            RuntimeCommand::Logout {
                envelope: active_env,
            },
            &mut |e| events.push(e),
        );
        assert!(matches!(
            events.last(),
            Some(RuntimeEvent::LoggedOut { .. })
        ));

        // Verify Idempotency-Key header was sent on message POST
        let recorded = log.lock().unwrap();
        let msg_post = recorded
            .iter()
            .find(|r| r.method == "POST" && r.path == "/v1/ui/channels/ch-1/messages")
            .expect("expected POST /v1/ui/channels/ch-1/messages");
        assert_eq!(
            msg_post.headers.get("idempotency-key").map(String::as_str),
            Some("idem-msg-42")
        );
        let _ = StudioRuntimeOutcome::Generated;
        shutdown();
    }

    #[test]
    fn sse_receives_frames_with_last_event_id_and_handles_410_gone() {
        let sse_body = concat!(
            "id: ev-1\n",
            "event: message.delta\n",
            "data: {\"runId\":\"run-1\",\"taskId\":\"task-1\",\"seq\":1,\"delta\":\"Hello \"}\n\n",
            "id: ev-2\n",
            "event: run.state\n",
            "data: {\"runId\":\"run-1\",\"taskId\":\"task-1\",\"state\":\"completed\"}\n\n",
            "id: ev-3\n",
            "event: message.final\n",
            "data: {\"message\":{\"id\":\"m-final\",\"spaceId\":\"sp-1\",\"channelId\":\"ch-1\",\"role\":\"assistant\",\"content\":\"Hello world\"}}\n\n"
        );

        let (origin, log, shutdown) = spawn_http_server(move |req| match req.path.as_str() {
            p if p.starts_with("/v1/ui/channels/ch-sse/stream") => MockResponse::Raw {
                status: 200,
                content_type: "text/event-stream",
                body: sse_body.as_bytes().to_vec(),
            },
            p if p.starts_with("/v1/ui/channels/ch-410/stream") => MockResponse::Raw {
                status: 410,
                content_type: "application/json",
                body: b"{\"error\":\"cursor_expired\"}".to_vec(),
            },
            _ => MockResponse::Json(404, b"{}".to_vec()),
        });

        let client = Arc::new(
            build_runtime_client(&origin, Some("tok-sse".to_string()), None, None).unwrap(),
        );
        let mut exec = RuntimeExecutor::new().with_client(client);
        exec.set_active_envelope(RuntimeScopeEnvelope::new(1, 0));

        // 1. Live SSE stream with Last-Event-ID
        let report = exec.execute_effect(Effect::ConnectSseStream {
            session_epoch: 1,
            channel_id: "ch-sse".to_string(),
            last_event_id: Some("ev-0".to_string()),
        });
        match report {
            EffectExecutionReport::Executed { actions, .. } => {
                assert_eq!(actions.len(), 3);
                assert!(matches!(
                    &actions[0],
                    Action::SseEventReceived { event, .. }
                        if matches!(event.kind, SseEventKind::MessageDelta { ref delta, .. } if delta == "Hello ")
                ));
                assert!(matches!(
                    &actions[1],
                    Action::SseEventReceived { event, .. }
                        if matches!(event.kind, SseEventKind::RunState { ref state, .. } if state == "completed")
                ));
                assert!(matches!(
                    &actions[2],
                    Action::SseEventReceived { event, .. }
                        if matches!(event.kind, SseEventKind::MessageFinal { ref message } if message.content == "Hello world")
                ));
            }
            other => panic!("expected Executed SSE report, got {other:?}"),
        }

        // Verify Last-Event-ID header reached server
        {
            let recorded = log.lock().unwrap();
            let sse_req = recorded
                .iter()
                .find(|r| r.path.starts_with("/v1/ui/channels/ch-sse/stream"))
                .unwrap();
            assert_eq!(
                sse_req.headers.get("last-event-id").map(String::as_str),
                Some("ev-0")
            );
        }

        // 2. 410 Gone -> Action::SseHttpStatus { status_code: 410 } -> triggers ReloadFullSnapshot in client-core
        let report_410 = exec.execute_effect(Effect::ConnectSseStream {
            session_epoch: 1,
            channel_id: "ch-410".to_string(),
            last_event_id: Some("expired-cursor".to_string()),
        });
        match report_410 {
            EffectExecutionReport::Executed { actions, .. } => {
                assert_eq!(actions.len(), 1);
                assert!(matches!(
                    actions[0],
                    Action::SseHttpStatus {
                        session_epoch: 1,
                        status_code: 410
                    }
                ));
                let mut state = AppState::default();
                state.session.scope.session_epoch = 1;
                let follow_ups = reduce(&mut state, actions.into_iter().next().unwrap());
                assert!(
                    follow_ups
                        .iter()
                        .any(|e| matches!(e, Effect::ReloadFullSnapshot { .. })),
                    "410 Gone must trigger ReloadFullSnapshot in client-core"
                );
            }
            other => panic!("expected Executed 410 report, got {other:?}"),
        }

        shutdown();
    }

    #[test]
    fn approval_outcome_unknown_never_blindly_retries_and_routes_to_reconcile() {
        let attempts = Arc::new(AtomicUsize::new(0));
        let attempts_clone = Arc::clone(&attempts);

        let (origin, _log, shutdown) = spawn_http_server(move |req| {
            if req.method == "POST" && req.path == "/v1/approvals/ap-99/decision" {
                attempts_clone.fetch_add(1, Ordering::SeqCst);
                return MockResponse::DropConnection;
            }
            MockResponse::Json(404, b"{}".to_vec())
        });

        let client = Arc::new(
            build_runtime_client(&origin, Some("tok-ap".to_string()), None, None).unwrap(),
        );
        let mut exec = RuntimeExecutor::new().with_client(client);
        exec.set_active_envelope(RuntimeScopeEnvelope::new(1, 0));

        let report = exec.execute_effect(Effect::PostApprovalDecision {
            session_epoch: 1,
            approval_id: "ap-99".to_string(),
            decision: "approve".to_string(),
            request_sha256: "sha-ap-99".to_string(),
            record_version: 1,
            goal_revision: 1,
            idempotency_key: "idem-ap-99".to_string(),
            logical_op_id: "op-ap-99".to_string(),
        });

        assert_eq!(
            attempts.load(Ordering::SeqCst),
            1,
            "approval submission MUST NEVER blindly retry on OutcomeUnknown"
        );
        match report {
            EffectExecutionReport::Executed {
                actions, events, ..
            } => {
                assert!(actions.iter().any(|a| matches!(
                    a,
                    Action::ApprovalDecisionSettled {
                        approval_id,
                        result: ApprovalSettleResult::TransportUnknown { .. },
                        ..
                    } if approval_id == "ap-99"
                )));
                assert!(events.iter().any(|e| matches!(
                    e,
                    RuntimeEvent::ApprovalOutcomeUnknown { approval_id, .. } if approval_id == "ap-99"
                )));
            }
            other => panic!("expected Executed with TransportUnknown, got {other:?}"),
        }
        shutdown();
    }

    #[test]
    fn observe_ws_decodes_binary_frame_and_wipes_on_privacy_blocked() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let observed_subprotocol = Arc::new(Mutex::new(String::new()));
        let sub_clone = Arc::clone(&observed_subprotocol);

        let server_handle = thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            loop {
                let mut line = String::new();
                if reader.read_line(&mut line).unwrap_or(0) == 0 {
                    break;
                }
                if line
                    .to_ascii_lowercase()
                    .starts_with("sec-websocket-protocol:")
                {
                    *sub_clone.lock().unwrap() = line
                        .split_once(':')
                        .map(|(_, v)| v.trim().to_string())
                        .unwrap_or_default();
                }
                if line.trim_end_matches(['\r', '\n']).is_empty() {
                    break;
                }
            }
            let upgrade = "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\nSec-WebSocket-Protocol: aiagent-observe-v1\r\n\r\n";
            stream.write_all(upgrade.as_bytes()).unwrap();
            stream.flush().unwrap();

            // 1. Send valid binary JPEG frame
            let meta = WireObserveFrameMeta {
                frame_type: "frame".to_string(),
                session_id: "obs-sess-1".to_string(),
                subscription_id: "sub-obs-sess-1".to_string(),
                tab_id: Some("tab-1".to_string()),
                frame_seq: 1,
                captured_at: Some("2026-12-08T00:00:00Z".to_string()),
                width: 800,
                height: 600,
                mime_type: "image/jpeg".to_string(),
                session_generation: 1,
                page_generation: 1,
                privacy_state: Some("CLEAR".to_string()),
                privacy_blocked: false,
                revocation_epoch: Some(1),
                safe_origin: Some("https://docs.example.com".to_string()),
            };
            let jpeg_bytes = vec![0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0xFF, 0xD9];
            let encoded = ObserveFrameDecoder::encode_binary_frame(&meta, &jpeg_bytes).unwrap();
            write_ws_server_frame(&mut stream, 0x2, &encoded);

            // 2. Send PRIVACY_BLOCKED status frame
            let status_json = json!({
                "type": "status",
                "sessionId": "obs-sess-1",
                "subscriptionId": "sub-obs-sess-1",
                "state": "PRIVACY_BLOCKED",
                "wipeFrame": true,
                "sessionGeneration": 1,
                "pageGeneration": 2
            })
            .to_string();
            write_ws_server_frame(&mut stream, 0x1, status_json.as_bytes());

            // 3. Send Close frame
            write_ws_server_frame(&mut stream, 0x8, &[]);
        });

        let mut exec = RuntimeExecutor::new();
        exec.set_active_envelope(RuntimeScopeEnvelope::new(1, 1));
        exec.set_observe_policy(ObservePolicy {
            production_hard_off: false,
            ..ObservePolicy::default()
        });

        let mut events = Vec::new();
        exec.execute_command(
            RuntimeCommand::OpenObserveStream {
                envelope: RuntimeScopeEnvelope::new(1, 1),
                request: ObserveConnectRequest {
                    ws_url: format!("ws://127.0.0.1:{port}/v1/observe/ws"),
                    ticket: "opaque_ticket_abc123".to_string(),
                    task_id: "task-obs-1".to_string(),
                    session_id: "obs-sess-1".to_string(),
                    subscription_id: "sub-obs-sess-1".to_string(),
                    revocation_epoch: 1,
                },
            },
            &mut |ev| events.push(ev),
        );
        server_handle.join().unwrap();

        // Subprotocol header MUST carry aiagent-observe-v1 and observe-ticket.<opaque>
        let sub = observed_subprotocol.lock().unwrap().clone();
        assert_eq!(
            sub,
            "aiagent-observe-v1, observe-ticket.opaque_ticket_abc123"
        );

        // Feed resulting Observe actions into client-core AppState and verify frame then wipe!
        let mut core = AppState::default();
        core.session.scope.session_epoch = 1;
        core.session.scope.revocation_epoch = 1;
        core.browser_observe.production_hard_off = false;
        core.browser_observe.bind_scope(
            "task-obs-1".to_string(),
            "obs-sess-1".to_string(),
            "sub-obs-sess-1".to_string(),
            1,
        );

        let observe_actions: Vec<Action> = events
            .into_iter()
            .filter_map(|ev| match ev {
                RuntimeEvent::ObserveAction { action, .. } => Some(*action),
                _ => None,
            })
            .collect();
        assert!(observe_actions.len() >= 2);

        // First action: live frame received
        let _ = reduce(&mut core, observe_actions[0].clone());
        assert!(core.browser_observe.has_frame());
        assert_eq!(core.browser_observe.freshness, ObserveFreshness::Live);

        // Second action: PRIVACY_BLOCKED -> immediate wipe
        let _ = reduce(&mut core, observe_actions[1].clone());
        assert!(!core.browser_observe.has_frame());
        assert!(core.browser_observe.frame_bytes().is_empty());
        assert_eq!(
            core.browser_observe.freshness,
            ObserveFreshness::PrivacyBlocked
        );
    }

    #[test]
    fn runtime_worker_is_non_blocking_and_discards_stale_epoch_commands() {
        let (origin, _log, shutdown) = spawn_http_server(|req| {
            match (req.method.as_str(), req.path.as_str()) {
            ("GET", "/v1/auth/session") => MockResponse::Json(
                200,
                serde_json::to_vec(&json!({
                    "schemaVersion": "1.0",
                    "authenticated": true,
                    "authMode": "bearer",
                    "userId": "u-worker",
                    "workspaceId": "ws-worker"
                }))
                .unwrap(),
            ),
            ("GET", "/v1/ui/chats") | ("GET", "/v1/ui/spaces") => MockResponse::Json(
                200,
                serde_json::to_vec(&json!({ "schemaVersion": "1.0", "items": [] })).unwrap(),
            ),
            ("GET", p) if p.starts_with("/v1/ui/activity") => MockResponse::Json(
                200,
                serde_json::to_vec(&json!({
                    "schemaVersion": "1.0",
                    "filter": "all",
                    "badgeCounts": { "pendingApprovals": 0, "runningRuns": 0, "activeWatches": 0 },
                    "items": []
                }))
                .unwrap(),
            ),
            ("GET", "/v1/ui/studio/state") => MockResponse::Json(
                200,
                serde_json::to_vec(&json!({
                    "schemaVersion": "1.0",
                    "revocationEpoch": 1,
                    "policy": { "wasmEnabled": false }
                }))
                .unwrap(),
            ),
            _ => MockResponse::Json(404, b"{}".to_vec()),
        }
        });

        let wakeups = Arc::new(AtomicUsize::new(0));
        let wakeups_clone = Arc::clone(&wakeups);
        let worker = RuntimeWorker::spawn(Some(Arc::new(move || {
            wakeups_clone.fetch_add(1, Ordering::SeqCst);
        })));

        let t0 = Instant::now();
        worker.send(RuntimeCommand::ConnectAndSync {
            envelope: RuntimeScopeEnvelope::new(1, 0),
            server_url: origin,
            credentials: RuntimeCredentials::bearer("tok-worker"),
        });
        assert!(t0.elapsed() < Duration::from_millis(20));

        let deadline = Instant::now() + Duration::from_secs(3);
        let mut synced = false;
        while Instant::now() < deadline {
            for ev in worker.try_recv_events() {
                if matches!(ev, RuntimeEvent::LiveSyncCompleted { .. }) {
                    synced = true;
                }
            }
            if synced {
                break;
            }
            thread::sleep(Duration::from_millis(10));
        }
        assert!(synced);
        assert!(wakeups.load(Ordering::SeqCst) >= 1);

        // Advance active epoch to 2, then send stale epoch 1 command -> StaleDiscarded
        worker.send(RuntimeCommand::UpdateActiveEnvelope {
            envelope: RuntimeScopeEnvelope::new(2, 1),
        });
        worker.send(RuntimeCommand::ListSpaces {
            envelope: RuntimeScopeEnvelope::new(1, 1),
        });

        let deadline2 = Instant::now() + Duration::from_secs(3);
        let mut saw_stale = false;
        while Instant::now() < deadline2 {
            for ev in worker.try_recv_events() {
                if matches!(ev, RuntimeEvent::StaleDiscarded { context, .. } if context == "list_spaces")
                {
                    saw_stale = true;
                }
            }
            if saw_stale {
                break;
            }
            thread::sleep(Duration::from_millis(10));
        }
        assert!(saw_stale);
        shutdown();
    }
}

#[test]
fn transport_identity_envelope_rejects_a_to_b_to_a_and_missing_identity() {
    use client_runtime::{SessionInstanceId, TransportIdentityEnvelope, TransportInstanceId};

    let s1 = SessionInstanceId::next();
    let s2 = SessionInstanceId::next();
    let t1 = TransportInstanceId::next();
    let t2 = TransportInstanceId::next();
    let t3 = TransportInstanceId::next();

    let origin_a = "https://alpha.example.invalid";
    let origin_b = "https://beta.example.invalid";

    let env_a1 = RuntimeScopeEnvelope::new(1, 0)
        .with_transport_identity(TransportIdentityEnvelope::new(s1, t1, 1, origin_a));
    let env_b = RuntimeScopeEnvelope::new(1, 0)
        .with_transport_identity(TransportIdentityEnvelope::new(s1, t2, 2, origin_b));
    let env_a2 = RuntimeScopeEnvelope::new(1, 0)
        .with_transport_identity(TransportIdentityEnvelope::new(s1, t3, 3, origin_a));
    let env_new_session = RuntimeScopeEnvelope::new(1, 0)
        .with_transport_identity(TransportIdentityEnvelope::new(s2, t3, 3, origin_a));

    assert!(!is_stale_envelope(&env_a1, &env_a1));
    assert!(is_stale_envelope(&env_b, &env_a1));
    // Returning to origin A still rejects stale responses from earlier A session!
    assert!(is_stale_envelope(&env_a2, &env_a1));
    assert!(is_stale_envelope(&env_a2, &env_b));
    assert!(is_stale_envelope(&env_new_session, &env_a2));

    // Missing transport_identity on incoming response fails closed when active has one.
    let no_identity = RuntimeScopeEnvelope::new(1, 0);
    assert!(is_stale_envelope(&env_a2, &no_identity));
}

#[test]
fn security_no_query_token_in_origin_or_observe_ws_url() {
    let origin_with_token =
        build_runtime_client("https://example.invalid/?token=secret123", None, None, None);
    assert!(
        origin_with_token.is_err(),
        "origin URL with query token must be rejected"
    );

    let ws_with_token =
        validate_observe_ws_url("wss://example.invalid/v1/observe/ws?access_token=secret123");
    assert!(
        ws_with_token.is_err(),
        "Observe WS URL with query token must be rejected"
    );
}
