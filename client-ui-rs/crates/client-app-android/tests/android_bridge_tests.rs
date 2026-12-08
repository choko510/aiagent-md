use client_app_android::{
    AndroidAppSession, AndroidCommand, AndroidDispatchResponse, AndroidLifecycleReport,
    AndroidStatusSnapshot, MIN_TOUCH_TARGET_DP, create_session, destroy_session, dispatch_json,
    get_status_json, on_lifecycle_background, on_lifecycle_resume, poll_events_json,
    render_shell_html, should_submit_on_enter, validate_origin_https_only, with_session,
};
use client_core::{ObserveFrameMeta, ObserveFreshness, ObserveRejectReason};
use client_transport::SecretStore;
use client_view_model::{ChannelDrawerEdge, SpaceRailOrientation};

#[test]
fn session_lifecycle_create_dispatch_render_and_destroy() {
    let handle = create_session();
    assert!(handle > 0);

    let html = render_shell_html(handle);
    assert!(html.contains("data-platform=\"android\""));
    assert!(html.contains("data-rail-orientation=\"left-vertical\""));
    assert!(html.contains("data-drawer-edge=\"left\""));
    assert!(html.contains("data-min-touch-dp=\"48\""));
    assert!(html.contains("class=\"space-rail-left\""));
    assert!(!html.contains("react-dom"), "React must never be present");

    let toggle_resp: AndroidDispatchResponse = serde_json::from_str(&dispatch_json(
        handle,
        r#"{"type":"toggle_channel_drawer"}"#,
    ))
    .expect("valid toggle response JSON");
    assert!(toggle_resp.ok);
    assert!(toggle_resp.status.layout.channel_drawer_open);

    let back_resp: AndroidDispatchResponse =
        serde_json::from_str(&dispatch_json(handle, r#"{"type":"back_pressed"}"#))
            .expect("valid back response JSON");
    assert!(back_resp.ok);
    assert!(back_resp.consumed);
    assert!(!back_resp.status.layout.channel_drawer_open);

    let back_again: AndroidDispatchResponse =
        serde_json::from_str(&dispatch_json(handle, r#"{"type":"back_pressed"}"#))
            .expect("valid second back response JSON");
    assert!(back_again.ok);
    assert!(!back_again.consumed);

    destroy_session(handle);
    let after_destroy = get_status_json(handle);
    assert!(after_destroy.contains("unknown_session_handle"));
}

#[test]
fn enforces_discord_left_vertical_space_rail_and_48dp_touch_targets() {
    let session = AndroidAppSession::new();
    let layout = session.mobile_layout();

    assert_eq!(layout.space_rail_orientation, SpaceRailOrientation::LeftVertical);
    assert_eq!(layout.channel_drawer_edge, ChannelDrawerEdge::Left);
    assert!(layout.space_rail_visible);
    assert!(layout.min_touch_target_dp >= 48);
    assert_eq!(layout.min_touch_target_dp, MIN_TOUCH_TARGET_DP);

    let html = client_app_android::render::render_shell_html(&session);
    assert!(html.contains("class=\"touch-target space-pill"));
    assert!(html.contains("class=\"touch-target drawer-toggle\""));
    assert!(html.contains("class=\"touch-target send-btn\""));
}

#[test]
fn rejects_local_only_auth_and_reauth_without_server_verification() {
    let handle = create_session();

    let fake_auth: AndroidDispatchResponse = serde_json::from_str(&dispatch_json(
        handle,
        r#"{"type":"authenticate_session","principal":"alice","account_id":"acc-1","workspace_id":"ws-1","csrf_token":"csrf-123"}"#,
    ))
    .expect("fake auth response");
    assert!(!fake_auth.ok, "local-only authenticate_session must fail closed");

    let fake_reauth: AndroidDispatchResponse = serde_json::from_str(&dispatch_json(
        handle,
        r#"{"type":"reauthorize_session","principal":"alice"}"#,
    ))
    .expect("fake reauth response");
    assert!(!fake_reauth.ok, "local-only reauthorize_session must fail closed");

    // Streams cannot connect without server verification.
    let blocked_connect: AndroidDispatchResponse =
        serde_json::from_str(&dispatch_json(handle, r#"{"type":"connect_streams"}"#))
            .expect("blocked connect");
    assert!(!blocked_connect.ok);
    assert!(!blocked_connect.status.sse_connected);
    assert!(!blocked_connect.status.observe_ws_connected);

    destroy_session(handle);
}

#[test]
fn observe_defaults_to_production_hard_off_and_background_wipes_frames() {
    let handle = create_session();
    with_session(handle, |session| {
        assert!(session.state.browser_observe.production_hard_off);
        session.state.browser_observe.bind_scope(
            "task-1".to_owned(),
            "sess-1".to_owned(),
            "sub-1".to_owned(),
            1,
        );
        let meta = ObserveFrameMeta {
            session_id: "sess-1".to_owned(),
            subscription_id: "sub-1".to_owned(),
            tab_id: "tab-1".to_owned(),
            frame_seq: 1,
            captured_at: "2026-12-08T13:30:00Z".to_owned(),
            width: 800,
            height: 600,
            mime_type: "image/webp".to_owned(),
            session_generation: 1,
            page_generation: 1,
            safe_origin: Some("https://example.com".to_owned()),
        };
        let res = session
            .state
            .browser_observe
            .ingest_frame("task-1", 1, meta.clone(), vec![1, 2, 3]);
        assert_eq!(res, Err(ObserveRejectReason::ProductionHardOff));
        assert!(!session.state.browser_observe.has_frame());

        // Simulate active observe frame in a test session to verify background wipe.
        session.state.browser_observe.production_hard_off = false;
        session
            .state
            .browser_observe
            .ingest_frame("task-1", 1, meta, vec![0xDE, 0xAD, 0xBE, 0xEF])
            .expect("frame ingested in test override");
        assert!(session.state.browser_observe.has_frame());
    })
    .expect("session exists");

    let bg_report: AndroidLifecycleReport =
        serde_json::from_str(&on_lifecycle_background(handle)).expect("background report");
    assert_eq!(bg_report.phase, "background");
    assert!(!bg_report.sse_connected);
    assert!(!bg_report.observe_ws_connected);
    assert!(bg_report.observe_frame_wiped);
    assert!(!bg_report.observe_has_frame);
    assert_eq!(bg_report.observe_freshness, ObserveFreshness::Disconnected);

    let resume_report: AndroidLifecycleReport =
        serde_json::from_str(&on_lifecycle_resume(handle)).expect("resume report");
    assert_eq!(resume_report.phase, "resume");
    assert!(resume_report.requires_reauth);
    assert!(!resume_report.sse_connected);
    assert!(!resume_report.observe_ws_connected);

    let html_after_resume = render_shell_html(handle);
    assert!(html_after_resume.contains("data-requires-reauth=\"true\""));
    assert!(html_after_resume.contains("data-reauth-required=\"true\""));

    destroy_session(handle);
}

#[test]
fn enforces_https_only_origins_and_rejects_plaintext_http() {
    assert!(validate_origin_https_only("https://api.aiagent.example.com").is_ok());
    assert!(validate_origin_https_only("http://api.aiagent.example.com").is_err());
    assert!(validate_origin_https_only("http://127.0.0.1:8080").is_err());
    assert!(validate_origin_https_only("javascript:alert(1)").is_err());

    let mut session = AndroidAppSession::new();
    let bad = session.execute_command(AndroidCommand::SetBackendOrigin {
        origin_url: "http://insecure.example.com".to_owned(),
    });
    assert!(!bad.ok);
    assert!(bad.status.backend_origin.is_none());

    #[cfg(not(feature = "allow-loopback-http"))]
    {
        let bad_loopback = session.execute_command(AndroidCommand::SetBackendOrigin {
            origin_url: "http://127.0.0.1:8080".to_owned(),
        });
        assert!(!bad_loopback.ok);
    }

    let good = session.execute_command(AndroidCommand::SetBackendOrigin {
        origin_url: "https://spaces.example.com".to_owned(),
    });
    assert!(good.ok);
    assert_eq!(
        good.status.backend_origin.as_deref(),
        Some("https://spaces.example.com")
    );
}

#[test]
fn japanese_ime_composition_guard_prevents_premature_submit() {
    let handle = create_session();

    assert!(!should_submit_on_enter(handle, true, 13, false, 1_000));
    assert!(!should_submit_on_enter(handle, false, 229, false, 1_000));
    assert!(!should_submit_on_enter(handle, false, 13, true, 1_000));

    let _ = dispatch_json(handle, r#"{"type":"composition_start"}"#);
    assert!(!should_submit_on_enter(handle, false, 13, false, 1_010));
    let _ = dispatch_json(handle, r#"{"type":"composition_end","now_ms":1020}"#);
    assert!(!should_submit_on_enter(handle, false, 13, false, 1_030));

    assert!(should_submit_on_enter(handle, false, 13, false, 1_500));

    destroy_session(handle);
}

#[test]
fn validates_keystore_fail_closed_policy_and_empty_poll() {
    let handle = create_session();
    let status: AndroidStatusSnapshot =
        serde_json::from_str(&get_status_json(handle)).expect("status JSON");
    assert!(status.keystore_backup_excluded);

    let poll_raw = poll_events_json(handle);
    let poll_val: serde_json::Value = serde_json::from_str(&poll_raw).expect("valid poll JSON");
    assert_eq!(poll_val["ok"], true);
    assert_eq!(poll_val["eventCount"], 0);

    let session = AndroidAppSession::new();
    let adapter = session.unattached_keystore_adapter();
    assert!(adapter.get("aiagent.session.bearer_token").is_err());

    destroy_session(handle);
}

#[cfg(feature = "allow-loopback-http")]
mod live_loopback_tests {
    use super::*;
    use client_app_android::AndroidPollEventsResponse;
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::sync::Arc;
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
    use std::thread;
    use std::time::{Duration, Instant};

    fn poll_until<F>(handle: u64, timeout: Duration, mut pred: F) -> AndroidPollEventsResponse
    where
        F: FnMut(&AndroidPollEventsResponse) -> bool,
    {
        let start = Instant::now();
        let mut last: AndroidPollEventsResponse =
            serde_json::from_str(&poll_events_json(handle)).expect("valid poll JSON");
        if pred(&last) {
            return last;
        }
        while start.elapsed() < timeout {
            thread::sleep(Duration::from_millis(15));
            last = serde_json::from_str(&poll_events_json(handle)).expect("valid poll JSON");
            if pred(&last) {
                return last;
            }
        }
        last
    }

    #[test]
    fn real_http_auth_workspace_message_sse_background_resume_reauth_and_logout() {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let port = listener.local_addr().unwrap().port();
        let stop = Arc::new(AtomicBool::new(false));
        let stop_srv = Arc::clone(&stop);
        let auth_calls = Arc::new(AtomicUsize::new(0));
        let auth_calls_srv = Arc::clone(&auth_calls);
        let logout_calls = Arc::new(AtomicUsize::new(0));
        let logout_calls_srv = Arc::clone(&logout_calls);

        listener.set_nonblocking(true).unwrap();

        let server = thread::spawn(move || {
            while !stop_srv.load(Ordering::SeqCst) {
                let Ok((mut stream, _)) = listener.accept() else {
                    thread::sleep(Duration::from_millis(5));
                    continue;
                };
                let stop_conn = Arc::clone(&stop_srv);
                let auth_cnt = Arc::clone(&auth_calls_srv);
                let logout_cnt = Arc::clone(&logout_calls_srv);
                thread::spawn(move || {
                    let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
                    let mut buf = [0u8; 8192];
                    let n = stream.read(&mut buf).unwrap_or(0);
                    if n == 0 {
                        return;
                    }
                    let req = String::from_utf8_lossy(&buf[..n]);
                    let first_line = req.lines().next().unwrap_or("");
                    let mut parts = first_line.split_whitespace();
                    let method = parts.next().unwrap_or("");
                    let path = parts.next().unwrap_or("");

                    match (method, path) {
                        ("POST", "/v1/auth/session") => {
                            let body = r#"{"authenticated":true,"authMode":"session_cookie","tenantId":"t-live","userId":"alice-live","workspaceId":"ws-live","csrfToken":"csrf-live-1"}"#;
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nSet-Cookie: aiagent_session=sess-live-1; Path=/; HttpOnly\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                body.len(),
                                body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        ("GET", "/v1/auth/session") => {
                            auth_cnt.fetch_add(1, Ordering::SeqCst);
                            let is_valid = req.contains("Bearer valid-token")
                                || req.contains("aiagent_session=sess-live-1");
                            if is_valid {
                                let body = r#"{"authenticated":true,"authMode":"bearer","tenantId":"t-live","userId":"alice-reauth","workspaceId":"ws-live","csrfToken":"csrf-live-2"}"#;
                                let resp = format!(
                                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                    body.len(),
                                    body
                                );
                                let _ = stream.write_all(resp.as_bytes());
                            } else {
                                let body = r#"{"error":"unauthorized"}"#;
                                let resp = format!(
                                    "HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                    body.len(),
                                    body
                                );
                                let _ = stream.write_all(resp.as_bytes());
                            }
                        }
                        ("DELETE", "/v1/auth/session") => {
                            logout_cnt.fetch_add(1, Ordering::SeqCst);
                            let _ = stream.write_all(
                                b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                            );
                        }
                        ("GET", "/v1/ui/spaces") => {
                            let body = r#"{"items":[{"id":"sp-1","name":"LiveSpace","defaultChannelId":"ch-1","pinned":true,"archived":false}]}"#;
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                body.len(),
                                body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        ("GET", "/v1/ui/spaces/sp-1/channels") => {
                            let body = r#"{"items":[{"id":"ch-1","spaceId":"sp-1","name":"general","description":"Live channel","pinned":true,"archived":false}]}"#;
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                body.len(),
                                body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        ("GET", "/v1/ui/chats") => {
                            let body = r#"{"items":[]}"#;
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                body.len(),
                                body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        ("GET", p) if p.starts_with("/v1/ui/activity") => {
                            let body = r#"{"filter":"all","badgeCounts":{"pendingApprovals":0,"runningRuns":0,"activeWatches":0},"items":[]}"#;
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                body.len(),
                                body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        ("GET", p) if p.starts_with("/v1/ui/channels/ch-1/messages") => {
                            let body = r#"{"items":[],"activeRuns":[],"pageInfo":{"limit":50,"hasMoreBefore":false,"hasMoreAfter":false}}"#;
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                body.len(),
                                body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        ("POST", "/v1/ui/channels/ch-1/messages") => {
                            let body = r#"{"message":{"id":"msg-live-1","spaceId":"sp-1","channelId":"ch-1","role":"user","content":"Hello <script>alert(1)</script> [click](javascript:alert(1))","createdAt":"2026-12-08T15:00:00Z"},"replayed":false}"#;
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                body.len(),
                                body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        ("GET", p) if p.starts_with("/v1/ui/channels/ch-1/stream") => {
                            let headers = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nConnection: keep-alive\r\n\r\n";
                            let _ = stream.write_all(headers.as_bytes());
                            let event = "id: 1\nevent: message.final\ndata: {\"message\":{\"id\":\"msg-sse-1\",\"spaceId\":\"sp-1\",\"channelId\":\"ch-1\",\"role\":\"assistant\",\"content\":\"Live SSE reply\",\"createdAt\":\"2026-12-08T15:00:01Z\"}}\n\n";
                            let _ = stream.write_all(event.as_bytes());
                            let _ = stream.flush();
                            for _ in 0..40 {
                                if stop_conn.load(Ordering::SeqCst) {
                                    break;
                                }
                                thread::sleep(Duration::from_millis(25));
                            }
                        }
                        _ => {
                            let _ = stream.write_all(
                                b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                            );
                        }
                    }
                });
            }
        });

        let handle = create_session();
        let origin_cmd = format!(
            r#"{{"type":"set_backend_origin","origin_url":"http://127.0.0.1:{port}"}}"#
        );
        let origin_resp: AndroidDispatchResponse =
            serde_json::from_str(&dispatch_json(handle, &origin_cmd)).unwrap();
        assert!(origin_resp.ok);

        // 1. Real POST /v1/auth/session login.
        let login_resp: AndroidDispatchResponse = serde_json::from_str(&dispatch_json(
            handle,
            r#"{"type":"login_with_token","token":"valid-login-tok"}"#,
        ))
        .unwrap();
        assert!(login_resp.ok);

        let polled = poll_until(handle, Duration::from_secs(3), |r| {
            matches!(r.status.auth_status, client_core::AuthStatus::Authenticated)
        });
        assert!(matches!(
            polled.status.auth_status,
            client_core::AuthStatus::Authenticated
        ));
        assert!(!polled.status.requires_reauth);

        // 2. Real LoadWorkspace + SelectChannel + SendMessage.
        let _ = dispatch_json(handle, r#"{"type":"load_workspace"}"#);
        let ws_polled = poll_until(handle, Duration::from_secs(3), |r| {
            r.status.spaces_count == 1
        });
        assert_eq!(ws_polled.status.spaces_count, 1);

        let _ = dispatch_json(
            handle,
            r#"{"type":"select_channel","space_id":"sp-1","channel_id":"ch-1"}"#,
        );
        let _ = poll_until(handle, Duration::from_secs(2), |r| r.status.sse_connected);

        let send_resp: AndroidDispatchResponse = serde_json::from_str(&dispatch_json(
            handle,
            r#"{"type":"submit_draft","text":"Hello <script>alert(1)</script> [click](javascript:alert(1))","now_ms":2000}"#,
        ))
        .unwrap();
        assert!(send_resp.ok);

        let msg_polled = poll_until(handle, Duration::from_secs(3), |r| {
            r.events.iter().any(|e| e.kind == "message_sent") || r.status.message_count >= 2
        });
        assert!(msg_polled.status.message_count >= 1);

        let html = render_shell_html(handle);
        assert!(!html.contains("<script>alert(1)</script>"));
        assert!(!html.contains("javascript:alert(1)"));
        assert!(html.contains("&lt;script&gt;alert(1)&lt;/script&gt;"));

        // 3. Background cancels real SSE immediately; Resume requires server verification.
        let bg: AndroidLifecycleReport =
            serde_json::from_str(&on_lifecycle_background(handle)).unwrap();
        assert!(!bg.sse_connected);

        let resume: AndroidLifecycleReport =
            serde_json::from_str(&on_lifecycle_resume(handle)).unwrap();
        assert!(resume.requires_reauth);
        assert!(!resume.sse_connected);

        // 4. Invalid credential fails closed on GET /v1/auth/session (401).
        let _ = dispatch_json(
            handle,
            r#"{"type":"verify_session_with_server","bearer_token":"invalid-token"}"#,
        );
        let failed = poll_until(handle, Duration::from_secs(3), |r| {
            r.events
                .iter()
                .any(|e| e.kind == "session_verification_failed")
        });
        assert!(failed.status.requires_reauth);
        assert!(auth_calls.load(Ordering::SeqCst) >= 1);

        // 5. Valid credential succeeds on GET /v1/auth/session (200 OK) and clears requires_reauth.
        let _ = dispatch_json(
            handle,
            r#"{"type":"verify_session_with_server","bearer_token":"valid-token"}"#,
        );
        let verified = poll_until(handle, Duration::from_secs(3), |r| {
            !r.status.requires_reauth
                && matches!(r.status.auth_status, client_core::AuthStatus::Authenticated)
        });
        assert!(!verified.status.requires_reauth);

        // 6. Logout calls DELETE /v1/auth/session.
        let _ = dispatch_json(handle, r#"{"type":"logout"}"#);
        let _ = poll_until(handle, Duration::from_secs(3), |r| {
            r.events.iter().any(|e| e.kind == "logged_out")
        });
        assert!(logout_calls.load(Ordering::SeqCst) >= 1);

        stop.store(true, Ordering::SeqCst);
        destroy_session(handle);
        let _ = server.join();
    }
}
