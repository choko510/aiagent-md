use client_transport::{
    AuthCredentials, ClientConfig, OriginConfig, OverflowPolicy, QueuePushOutcome,
    ReadOnlyUiClient, SseCoalescingQueue, SseFrame, SseParser, TransportError,
};
use serde_json::json;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::sync::{
    Arc, Mutex,
    atomic::{AtomicBool, Ordering},
};
use std::thread;

#[derive(Debug, Clone)]
struct RecordedRequest {
    method: String,
    path: String,
    headers: Vec<(String, String)>,
}

fn spawn_mock_server<F>(handler: F) -> (String, Arc<Mutex<Vec<RecordedRequest>>>, impl FnOnce())
where
    F: Fn(&str, &str, &[(String, String)]) -> (u16, Vec<(&'static str, String)>, Vec<u8>)
        + Send
        + Sync
        + 'static,
{
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = listener.local_addr().unwrap();
    listener.set_nonblocking(true).unwrap();

    let stop = Arc::new(AtomicBool::new(false));
    let stop_clone = Arc::clone(&stop);
    let recorded = Arc::new(Mutex::new(Vec::new()));
    let rec_clone = Arc::clone(&recorded);
    let handler = Arc::new(handler);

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
                    let method = parts.next().unwrap_or("").to_string();
                    let path = parts.next().unwrap_or("").to_string();

                    let mut headers = Vec::new();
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
                            headers.push((k.trim().to_ascii_lowercase(), v.trim().to_string()));
                        }
                    }

                    rec_clone.lock().unwrap().push(RecordedRequest {
                        method: method.clone(),
                        path: path.clone(),
                        headers: headers.clone(),
                    });

                    let (status, resp_headers, body) = handler(&method, &path, &headers);
                    let reason = match status {
                        200 => "OK",
                        401 => "Unauthorized",
                        404 => "Not Found",
                        _ => "Error",
                    };
                    let mut raw_resp = format!("HTTP/1.1 {status} {reason}\r\n");
                    let has_chunked = resp_headers.iter().any(|(k, v)| {
                        k.eq_ignore_ascii_case("transfer-encoding")
                            && v.to_ascii_lowercase().contains("chunked")
                    });
                    for (k, v) in &resp_headers {
                        raw_resp.push_str(&format!("{k}: {v}\r\n"));
                    }
                    if !has_chunked
                        && !resp_headers
                            .iter()
                            .any(|(k, _)| k.eq_ignore_ascii_case("content-length"))
                    {
                        raw_resp.push_str(&format!("Content-Length: {}\r\n", body.len()));
                    }
                    raw_resp.push_str("Connection: close\r\n\r\n");
                    let _ = stream.write_all(raw_resp.as_bytes());
                    let _ = stream.write_all(&body);
                    let _ = stream.flush();
                }
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    thread::sleep(std::time::Duration::from_millis(5));
                }
                Err(_) => break,
            }
        }
    });

    let origin = format!("http://127.0.0.1:{}", addr.port());
    let shutdown = move || {
        stop.store(true, Ordering::SeqCst);
        let _ = handle.join();
    };
    (origin, recorded, shutdown)
}

#[test]
fn origin_validation_rejects_unsafe_and_unsupported_urls() {
    assert!(OriginConfig::parse("http://127.0.0.1:8080").is_ok());
    assert!(OriginConfig::parse("http://localhost:8000/api").is_ok());
    assert!(OriginConfig::parse("http://[::1]:9000").is_ok());

    for bad in [
        "",
        "https://example.com",
        "file:///etc/passwd",
        "ftp://127.0.0.1:21",
        "http://user:pass@127.0.0.1:8080",
        "http://127.0.0.1:8080?token=secret",
        "http://127.0.0.1:8080#frag",
        "http://127.0.0.1:0",
        "http://127.0.0.1:8080/ bad",
        "http://127.0.0.1:8080/..",
        "http://127.0.0.1:8080/api/../admin",
        "http://127.0.0.1:8080/api/..",
        "http://127.0.0.1:8080/api/%2e%2e/secret",
    ] {
        assert!(
            matches!(
                OriginConfig::parse(bad),
                Err(TransportError::InvalidOrigin(_))
            ),
            "expected InvalidOrigin for {bad:?}"
        );
    }
}

#[test]
fn read_only_rest_endpoints_and_auth_headers_work_against_mock_server() {
    let (origin, recorded, shutdown) = spawn_mock_server(|method, path, headers| {
        assert_eq!(method, "GET");
        let auth_hdr = headers
            .iter()
            .find(|(k, _)| k == "authorization")
            .map(|(_, v)| v.as_str());
        let cookie_hdr = headers
            .iter()
            .find(|(k, _)| k == "cookie")
            .map(|(_, v)| v.as_str());
        let csrf_hdr = headers
            .iter()
            .find(|(k, _)| k == "x-csrf-token")
            .map(|(_, v)| v.as_str());

        match path {
            "/v1/auth/session" => {
                if auth_hdr == Some("Bearer aiag_test_secret_token_123") {
                    let body = serde_json::to_vec(&json!({
                        "schemaVersion": "1.0",
                        "authenticated": true,
                        "authMode": "bearer",
                        "tenantId": "t1",
                        "userId": "u1",
                        "workspaceId": "w1",
                        "csrfToken": null
                    }))
                    .unwrap();
                    (200, vec![("Content-Type", "application/json".into())], body)
                } else if cookie_hdr == Some("aiag_sess=cookie_secret_val")
                    && csrf_hdr == Some("csrf_secret_val")
                {
                    let body = serde_json::to_vec(&json!({
                        "schemaVersion": "1.0",
                        "authenticated": true,
                        "authMode": "session",
                        "tenantId": "t1",
                        "userId": "u1",
                        "workspaceId": "w1",
                        "csrfToken": "csrf_secret_val"
                    }))
                    .unwrap();
                    (200, vec![("Content-Type", "application/json".into())], body)
                } else {
                    (
                        401,
                        vec![("Content-Type", "application/json".into())],
                        b"{}".to_vec(),
                    )
                }
            }
            "/v1/ui/chats" => {
                let body = serde_json::to_vec(&json!({
                    "schemaVersion": "1.0",
                    "items": [{
                        "id": "chat-1",
                        "kind": "personal",
                        "title": "General Chat",
                        "description": "",
                        "pinned": true,
                        "archived": false,
                        "revision": 1,
                        "defaultChannelId": "ch-chat-1"
                    }]
                }))
                .unwrap();
                (200, vec![("Content-Type", "application/json".into())], body)
            }
            "/v1/ui/spaces" => {
                let body = serde_json::to_vec(&json!({
                    "schemaVersion": "1.0",
                    "items": [{
                        "id": "sp-1",
                        "kind": "space",
                        "name": "Engineering Space",
                        "description": "Core",
                        "pinned": false,
                        "archived": false,
                        "revision": 2,
                        "defaultChannelId": "ch-main",
                        "channelCount": 2
                    }]
                }))
                .unwrap();
                (200, vec![("Content-Type", "application/json".into())], body)
            }
            "/v1/ui/spaces/sp-1/channels" => {
                let body = serde_json::to_vec(&json!({
                    "schemaVersion": "1.0",
                    "items": [{
                        "id": "ch-main",
                        "spaceId": "sp-1",
                        "kind": "main",
                        "name": "general",
                        "description": "Main",
                        "isDefault": true,
                        "pinned": true,
                        "archived": false,
                        "revision": 1
                    }]
                }))
                .unwrap();
                (200, vec![("Content-Type", "application/json".into())], body)
            }
            "/v1/ui/channels/ch-main/messages?limit=50" => {
                let body = serde_json::to_vec(&json!({
                    "schemaVersion": "1.0",
                    "items": [{
                        "id": "msg-1",
                        "spaceId": "sp-1",
                        "channelId": "ch-main",
                        "role": "assistant",
                        "content": "こんにちは Spaces V8",
                        "artifactIds": [],
                        "uiSurface": null
                    }]
                }))
                .unwrap();
                (200, vec![("Content-Type", "application/json".into())], body)
            }
            "/v1/ui/activity?filter=all&limit=25" => {
                let body = serde_json::to_vec(&json!({
                    "schemaVersion": "1.0",
                    "filter": "all",
                    "badgeCounts": {
                        "pendingApprovals": 1,
                        "runningRuns": 2,
                        "activeWatches": 1
                    },
                    "items": [{
                        "id": "run-1",
                        "kind": "run",
                        "taskId": "task-1",
                        "title": "Monitor pricing",
                        "status": "RUNNING",
                        "reconciliationRequired": false,
                        "unknownEffectCount": 0,
                        "stale": false,
                        "timedOut": false
                    }]
                }))
                .unwrap();
                (200, vec![("Content-Type", "application/json".into())], body)
            }
            "/v1/ui/studio/state" => {
                let body = serde_json::to_vec(&json!({
                    "schemaVersion": "1.0",
                    "activeThemeRelease": null,
                    "activeWidgetReleases": [],
                    "lkgThemeRelease": null,
                    "revocationEpoch": 3,
                    "quarantineEvents": [],
                    "policy": {
                        "wasmEnabled": false,
                        "tier2DisabledReason": "WASM_DISABLED_WAVE5"
                    }
                }))
                .unwrap();
                (200, vec![("Content-Type", "application/json".into())], body)
            }
            _ => (
                404,
                vec![("Content-Type", "application/json".into())],
                b"{}".to_vec(),
            ),
        }
    });

    // 1. Bearer auth client
    let bearer = AuthCredentials::bearer("aiag_test_secret_token_123").unwrap();
    let client = ReadOnlyUiClient::from_origin(&origin, bearer).unwrap();

    let sess = client.get_auth_session().unwrap();
    assert!(sess.authenticated);
    assert_eq!(sess.auth_mode.as_deref(), Some("bearer"));
    assert_eq!(sess.workspace_id.as_deref(), Some("w1"));

    let chats = client.list_chats().unwrap();
    assert_eq!(chats.len(), 1);
    assert_eq!(chats[0].title, "General Chat");

    let spaces = client.list_spaces().unwrap();
    assert_eq!(spaces.len(), 1);
    assert_eq!(spaces[0].name, "Engineering Space");

    let channels = client.list_space_channels("sp-1").unwrap();
    assert_eq!(channels.len(), 1);
    assert_eq!(channels[0].id, "ch-main");

    let msgs = client.list_channel_messages("ch-main", Some(50)).unwrap();
    assert_eq!(msgs.len(), 1);
    assert_eq!(msgs[0].content, "こんにちは Spaces V8");

    let activity = client.get_activity(Some("all"), Some(25)).unwrap();
    assert_eq!(activity.badge_counts.pending_approvals, 1);
    assert_eq!(activity.badge_counts.running_runs, 2);
    assert_eq!(activity.items[0].status, "RUNNING");

    let studio = client.get_studio_state().unwrap();
    assert_eq!(studio.revocation_epoch, 3);
    assert!(!studio.policy.wasm_enabled);

    // Path traversal blocked before hitting network
    assert!(matches!(
        client.list_space_channels("../secret"),
        Err(TransportError::InvalidPathSegment(_))
    ));

    // 2. Session Cookie + X-CSRF-Token client
    let cookie_auth = AuthCredentials::session_cookie(
        "aiag_sess=cookie_secret_val",
        Some("csrf_secret_val".to_string()),
    )
    .unwrap();
    let cookie_client = ReadOnlyUiClient::from_origin(&origin, cookie_auth).unwrap();
    let cookie_sess = cookie_client.get_auth_session().unwrap();
    assert_eq!(cookie_sess.auth_mode.as_deref(), Some("session"));
    // Secret csrf_token must be redacted in Debug output
    let sess_dbg = format!("{cookie_sess:?}");
    assert!(!sess_dbg.contains("csrf_secret_val"));
    assert!(sess_dbg.contains("<REDACTED>"));

    let reqs = recorded.lock().unwrap();
    assert!(reqs.iter().all(|r| r.method == "GET"));
    assert!(reqs.iter().any(|r| r.path == "/v1/ui/spaces"));
    assert!(reqs.iter().any(|r| {
        r.headers
            .iter()
            .any(|(k, v)| k == "authorization" && v.starts_with("Bearer "))
    }));
    drop(reqs);
    shutdown();
}

#[test]
fn sse_chunked_streaming_and_coalescing_queue_with_revocation_epoch() {
    let sse_chunks = [
        "id: 1\nevent: ui.snapshot\ndata: {\"kind\":\"snapshot\",\"surfaceId\":\"s1\",\"seq\":1,\"revocationEpoch\":1,\"surface\":{}}\n\n",
        "id: 2\nevent: ui.snapshot\ndata: {\"kind\":\"snapshot\",\"surfaceId\":\"s1\",\"seq\":2,\"revocationEpoch\":1,\"surface\":{}}\n\n",
        ": keepalive comment\n\n",
        "id: 3\nevent: studio.revoke\ndata: {\"kind\":\"snapshot\",\"surfaceId\":\"s2\",\"seq\":3,\"revocationEpoch\":2,\"surface\":{}}\n\n",
        "id: 4\nevent: ui.stale\ndata: {\"kind\":\"snapshot\",\"surfaceId\":\"s1\",\"seq\":4,\"revocationEpoch\":1,\"surface\":{}}\n\n",
    ];

    let mut chunked_body = Vec::new();
    for part in sse_chunks {
        let header = format!("{:x}\r\n", part.len());
        chunked_body.extend_from_slice(header.as_bytes());
        chunked_body.extend_from_slice(part.as_bytes());
        chunked_body.extend_from_slice(b"\r\n");
    }
    chunked_body.extend_from_slice(b"0\r\n\r\n");

    let (origin, _rec, shutdown) = spawn_mock_server(move |_m, _p, _h| {
        (
            200,
            vec![
                ("Content-Type", "text/event-stream".into()),
                ("Transfer-Encoding", "chunked".into()),
            ],
            chunked_body.clone(),
        )
    });

    let client = ReadOnlyUiClient::from_origin(&origin, AuthCredentials::None).unwrap();
    let mut reader = client
        .open_sse_stream("/v1/tasks/t1/events/stream?after_offset=0", Some("0"))
        .unwrap();

    let mut received = Vec::new();
    while let Some(frame) = reader.next_frame().unwrap() {
        received.push(frame);
    }
    assert_eq!(received.len(), 4);
    assert_eq!(received[0].id.as_deref(), Some("1"));
    assert_eq!(received[0].event.as_deref(), Some("ui.snapshot"));
    assert_eq!(received[3].id.as_deref(), Some("4"));

    // Coalescing queue starts at revocationEpoch = 1
    let mut queue = SseCoalescingQueue::new(32, 1, OverflowPolicy::Reject);
    assert_eq!(
        queue.push_frame(received[0].clone()).unwrap(),
        QueuePushOutcome::Enqueued
    );
    // Same surfaceId snapshot coalesces in-place
    assert_eq!(
        queue.push_frame(received[1].clone()).unwrap(),
        QueuePushOutcome::Coalesced
    );
    assert_eq!(queue.len(), 1);
    assert_eq!(queue.metrics.total_coalesced, 1);

    // Frame with revocationEpoch=2 advances epoch, invalidates old cached frames, and sets flag
    assert_eq!(
        queue.push_frame(received[2].clone()).unwrap(),
        QueuePushOutcome::Enqueued
    );
    assert!(queue.take_revocation_invalidation());
    assert_eq!(queue.revocation_epoch(), 2);
    assert_eq!(queue.len(), 1); // old s1 frame from epoch 1 was purged

    // Stale frame from epoch 1 is fenced & rejected
    let fence_err = queue.push_frame(received[3].clone()).unwrap_err();
    assert!(matches!(
        fence_err,
        TransportError::RevocationFence {
            observed: 1,
            current: 2
        }
    ));
    assert_eq!(queue.metrics.total_revocation_fenced, 1);

    shutdown();
}

#[test]
fn sse_parser_and_queue_enforce_safe_bounds() {
    let mut parser = SseParser::new(128, 256);
    let oversized_line = vec![b'a'; 200];
    assert!(matches!(
        parser.push_bytes(&oversized_line),
        Err(TransportError::SseFrameError(_))
    ));

    let mut queue = SseCoalescingQueue::new(64, 0, OverflowPolicy::Reject);
    // Clamped to MAX_SSE_QUEUE_LEN = 32
    assert_eq!(queue.capacity(), 32);
    for i in 0..32 {
        let f = SseFrame {
            id: Some(i.to_string()),
            event: Some("tick".into()),
            data: format!("{{\"n\":{i}}}"),
            retry_ms: None,
        };
        assert!(queue.push_frame(f).is_ok());
    }
    let overflow = queue.push_frame(SseFrame {
        id: Some("32".into()),
        event: Some("tick".into()),
        data: "{\"n\":32}".into(),
        retry_ms: None,
    });
    assert!(matches!(
        overflow,
        Err(TransportError::QueueOverflow { capacity: 32 })
    ));
}

#[test]
fn secrets_never_appear_in_debug_or_error_output() {
    let bearer_secret = "aiag_super_secret_token_xyz_999";
    let cookie_secret = "aiag_sess=cookie_secret_abc";
    let csrf_secret = "csrf_secret_987";

    let creds_b = AuthCredentials::bearer(bearer_secret).unwrap();
    let creds_c = AuthCredentials::session_cookie(cookie_secret, Some(csrf_secret.into())).unwrap();
    let cfg = ClientConfig::new(
        OriginConfig::parse("http://127.0.0.1:8080").unwrap(),
        creds_b.clone(),
    );

    for formatted in [
        format!("{creds_b:?}"),
        format!("{creds_c:?}"),
        format!("{cfg:?}"),
    ] {
        assert!(!formatted.contains(bearer_secret));
        assert!(!formatted.contains(cookie_secret));
        assert!(!formatted.contains(csrf_secret));
        assert!(formatted.contains("<REDACTED>"));
    }

    // Even if a server echoes a secret back in an HTTP 401/500 body, TransportError redacts it
    let err = TransportError::HttpStatus {
        status: 401,
        code: Some("UNAUTHENTICATED".into()),
        message: format!(
            "rejected Authorization: Bearer {bearer_secret} and Cookie: {cookie_secret}"
        ),
    };
    let dbg = format!("{err:?}");
    let disp = format!("{err}");
    assert!(!dbg.contains(bearer_secret));
    assert!(!dbg.contains(cookie_secret));
    assert!(!disp.contains(bearer_secret));
    assert!(!disp.contains(cookie_secret));
    assert!(disp.contains("<REDACTED>"));
}

#[test]
fn chunked_rest_json_and_unclosed_mock_read_work() {
    // Keep unused Read import happy if needed
    let _ = std::mem::size_of::<TcpListener>();
    fn _ensure_read_trait<R: Read>(_r: R) {}

    let json_payload = serde_json::to_vec(&json!({
        "schemaVersion": "1.0",
        "items": []
    }))
    .unwrap();
    let mut chunked = Vec::new();
    let mid = json_payload.len() / 2;
    for part in [&json_payload[..mid], &json_payload[mid..]] {
        chunked.extend_from_slice(format!("{:x}\r\n", part.len()).as_bytes());
        chunked.extend_from_slice(part);
        chunked.extend_from_slice(b"\r\n");
    }
    chunked.extend_from_slice(b"0\r\n\r\n");

    let (origin, _rec, shutdown) = spawn_mock_server(move |_m, _p, _h| {
        (
            200,
            vec![
                ("Content-Type", "application/json".into()),
                ("Transfer-Encoding", "chunked".into()),
            ],
            chunked.clone(),
        )
    });

    let client = ReadOnlyUiClient::from_origin(&origin, AuthCredentials::None).unwrap();
    let spaces = client.list_spaces().unwrap();
    assert!(spaces.is_empty());
    shutdown();
}

#[test]
fn chunked_body_rejects_huge_hex_chunk_lengths_without_overflow() {
    for hex_len in ["ffffffffffffffff", "7fffffffffffffff"] {
        let body_bytes = format!("{hex_len}\r\nhello\r\n0\r\n\r\n").into_bytes();
        let (origin, _rec, shutdown) = spawn_mock_server(move |_m, _p, _h| {
            (
                200,
                vec![
                    ("Content-Type", "application/json".into()),
                    ("Transfer-Encoding", "chunked".into()),
                ],
                body_bytes.clone(),
            )
        });

        // Default max_response_bytes (4 MiB) -> clean ResponseTooLarge
        let client = ReadOnlyUiClient::from_origin(&origin, AuthCredentials::None).unwrap();
        let err = client.list_spaces().unwrap_err();
        assert!(
            matches!(err, TransportError::ResponseTooLarge { .. }),
            "expected ResponseTooLarge for {hex_len}, got {err:?}"
        );

        // Even with max_response_bytes = usize::MAX, ffffffffffffffff triggers checked_add(2) cleanly
        if hex_len == "ffffffffffffffff" {
            let mut cfg =
                ClientConfig::new(OriginConfig::parse(&origin).unwrap(), AuthCredentials::None);
            cfg.max_response_bytes = usize::MAX;
            let max_client = ReadOnlyUiClient::new(cfg);
            let err2 = max_client.list_spaces().unwrap_err();
            assert!(
                matches!(err2, TransportError::Protocol(_)),
                "expected Protocol overflow error for {hex_len} with usize::MAX limit, got {err2:?}"
            );
        }

        shutdown();
    }
}

#[test]
fn http_rejects_crlf_accept_header_and_disallowed_endpoint_paths() {
    let client =
        ReadOnlyUiClient::from_origin("http://127.0.0.1:1", AuthCredentials::None).unwrap();

    for bad_accept in [
        "application/json\r\nX-Injected: evil",
        "application/json\nX-Injected: evil",
        "application/json\0",
    ] {
        assert!(
            matches!(
                client.get_raw("/v1/ui/spaces", bad_accept),
                Err(TransportError::Protocol(_))
            ),
            "expected Protocol error for bad Accept header {bad_accept:?}"
        );
    }

    for bad_path in [
        "/v1/admin/users",
        "/etc/passwd",
        "/v1/auth/session/extra",
        "/v1/ui/../admin",
        "/v1/ui/spaces#frag",
        "v1/ui/spaces",
    ] {
        assert!(
            matches!(
                client.get_raw(bad_path, "application/json"),
                Err(TransportError::InvalidPathSegment(_))
            ),
            "expected InvalidPathSegment for get_raw({bad_path:?})"
        );
        assert!(
            matches!(
                client.get_json::<serde_json::Value>(bad_path),
                Err(TransportError::InvalidPathSegment(_))
            ),
            "expected InvalidPathSegment for get_json({bad_path:?})"
        );
        assert!(
            matches!(
                client.open_sse_stream(bad_path, None),
                Err(TransportError::InvalidPathSegment(_))
            ),
            "expected InvalidPathSegment for open_sse_stream({bad_path:?})"
        );
    }
}

#[test]
fn r12_01_and_03_confirmation_preview_serde_and_idempotency_receipt_request() {
    use client_transport::{
        CapabilityConfirmChallenge, CapabilityConfirmRequest, CapabilityConfirmResponse,
        ROUTE_IDEMPOTENCY_RECEIPT_PREFIX, build_capability_receipt_request,
    };

    let ch_json = serde_json::json!({
        "challengeId": "chg-r12-1",
        "extensionId": "ext.context-meter",
        "capabilityId": "chat.context.compact",
        "releaseId": "rel-42",
        "artifactSha256": "a".repeat(64),
        "payloadSha256": "b".repeat(64),
        "configRevision": 7,
        "revocationEpoch": 2,
        "expiresAt": "2026-12-09T23:00:00Z",
        "summary": "Compact chat context",
        "authSessionBinding": "sess-bind-99",
        "operationId": "op-stable-123",
        "confirmationPreview": {
            "actionTitle": "Compact Active Chat Context",
            "summary": "Summarizes older messages in chat-1",
            "target": "chat-1",
            "destination": "Backend Context Store",
            "sideEffects": ["Compresses older turns into a summary"],
            "riskLevel": "medium",
            "structuredFields": [{"label": "Chat", "value": "chat-1"}],
            "capabilityId": "chat.context.compact",
            "extensionId": "ext.context-meter",
            "payloadSha256": "b".repeat(64)
        }
    });
    let ch: CapabilityConfirmChallenge = serde_json::from_value(ch_json).expect("parse challenge");
    assert_eq!(ch.operation_id.as_deref(), Some("op-stable-123"));
    assert_eq!(ch.auth_session_binding.as_deref(), Some("sess-bind-99"));
    let preview = ch.confirmation_preview.as_ref().expect("preview present");
    assert_eq!(preview.action_title, "Compact Active Chat Context");
    assert_eq!(preview.structured_fields.len(), 1);

    let confirm_req = CapabilityConfirmRequest::from(&ch);
    assert_eq!(confirm_req.operation_id.as_deref(), Some("op-stable-123"));

    let resp_json = serde_json::json!({
        "confirmationToken": "tok-single-use-1",
        "challengeId": "chg-r12-1",
        "expiresAt": "2026-12-09T23:05:00Z",
        "operationId": "op-stable-123",
        "authSessionBinding": "sess-bind-99"
    });
    let resp: CapabilityConfirmResponse = serde_json::from_value(resp_json).expect("parse resp");
    assert_eq!(resp.operation_id.as_deref(), Some("op-stable-123"));

    let receipt_req = build_capability_receipt_request("op-stable-123", "ext.context-meter")
        .expect("receipt req");
    assert_eq!(receipt_req.method, "GET");
    assert!(
        receipt_req
            .path
            .starts_with(ROUTE_IDEMPOTENCY_RECEIPT_PREFIX)
    );
    assert_eq!(
        receipt_req.path,
        "/v1/idempotency/receipts/op-stable-123?operationName=ui.v2.capability&extensionId=ext.context-meter"
    );

    // R12-Final: empty or injection extension_id / operation_key MUST fail closed.
    assert!(build_capability_receipt_request("op-stable-123", "").is_err());
    assert!(build_capability_receipt_request("op-stable-123", "   ").is_err());
    assert!(build_capability_receipt_request("op-stable-123", "ext&admin=1").is_err());
    assert!(build_capability_receipt_request("op-stable-123", "../etc").is_err());
    assert!(build_capability_receipt_request("", "ext.context-meter").is_err());

    // R12-Final: verify_capability_receipt_json strict fail-closed checks.
    use client_transport::{VerifiedCapabilityReceiptOutcome, verify_capability_receipt_json};
    let ok_receipt = serde_json::json!({
        "status": "COMMITTED",
        "outcomeClassification": "COMMITTED_SUCCESS",
        "operationName": "ui.v2.capability",
        "operationKey": "op-stable-123",
        "extensionId": "ext.context-meter",
        "httpStatus": 200,
        "resourceId": "res-1",
        "authoritativeProof": true,
        "absenceProvesNotExecuted": false
    });
    assert_eq!(
        verify_capability_receipt_json(&ok_receipt, "op-stable-123", "ext.context-meter").unwrap(),
        VerifiedCapabilityReceiptOutcome::CommittedSuccess {
            http_status: Some(200),
            resource_id: Some("res-1".to_string()),
        }
    );

    // Mismatched extensionId, operationKey, operationName, or authoritativeProof=false MUST reject.
    assert!(verify_capability_receipt_json(&ok_receipt, "op-stable-123", "ext.other").is_err());
    assert!(verify_capability_receipt_json(&ok_receipt, "op-other", "ext.context-meter").is_err());
    let mut no_proof = ok_receipt.clone();
    no_proof["authoritativeProof"] = serde_json::json!(false);
    assert!(
        verify_capability_receipt_json(&no_proof, "op-stable-123", "ext.context-meter").is_err()
    );

    // COMMITTED_FAILURE must NEVER be classified as CommittedSuccess.
    let mut fail_receipt = ok_receipt.clone();
    fail_receipt["outcomeClassification"] = serde_json::json!("COMMITTED_FAILURE");
    fail_receipt["httpStatus"] = serde_json::json!(422);
    assert!(matches!(
        verify_capability_receipt_json(&fail_receipt, "op-stable-123", "ext.context-meter")
            .unwrap(),
        VerifiedCapabilityReceiptOutcome::CommittedFailure {
            http_status: Some(422),
            ..
        }
    ));

    // R12-Final review hardening: COMMITTED missing outcomeClassification MUST fail closed.
    let mut missing_cls = ok_receipt.clone();
    missing_cls
        .as_object_mut()
        .unwrap()
        .remove("outcomeClassification");
    assert!(
        verify_capability_receipt_json(&missing_cls, "op-stable-123", "ext.context-meter").is_err()
    );

    // R12-Final review hardening: RECONCILED_NOT_EXECUTED MUST require authoritativeProof=true and matching extensionId.
    let mut rne_no_proof = ok_receipt.clone();
    rne_no_proof["status"] = serde_json::json!("RECONCILED_NOT_EXECUTED");
    rne_no_proof["authoritativeProof"] = serde_json::json!(false);
    assert!(
        verify_capability_receipt_json(&rne_no_proof, "op-stable-123", "ext.context-meter")
            .is_err()
    );

    let mut rne_missing_ext = ok_receipt.clone();
    rne_missing_ext["status"] = serde_json::json!("RECONCILED_NOT_EXECUTED");
    rne_missing_ext
        .as_object_mut()
        .unwrap()
        .remove("extensionId");
    assert!(
        verify_capability_receipt_json(&rne_missing_ext, "op-stable-123", "ext.context-meter")
            .is_err()
    );

    let mut rne_ok = ok_receipt.clone();
    rne_ok["status"] = serde_json::json!("RECONCILED_NOT_EXECUTED");
    assert!(matches!(
        verify_capability_receipt_json(&rne_ok, "op-stable-123", "ext.context-meter").unwrap(),
        VerifiedCapabilityReceiptOutcome::ReconciledNotExecuted { .. }
    ));
}
