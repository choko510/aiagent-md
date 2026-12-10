use client_app_ios::{
    IOS_APP_SCHEME, IOS_KEYCHAIN_ACCESSIBILITY, IosDispatchResponse, IosLifecycleReport,
    IosPollEventsResponse, MIN_TOUCH_TARGET_PT, aiagent_ios_create_session,
    aiagent_ios_destroy_session, aiagent_ios_dispatch_json, aiagent_ios_free_string,
    aiagent_ios_on_background, aiagent_ios_on_resume, aiagent_ios_poll_events_json,
    aiagent_ios_render_shell_css, aiagent_ios_render_shell_html, is_allowed_webview_navigation,
    validate_https_origin,
};
use client_view_model::{ChannelDrawerEdge, SpaceRailOrientation};
use std::ffi::{CStr, CString};
use std::ptr;

unsafe fn take_c_string(ptr: *mut std::ffi::c_char) -> String {
    assert!(!ptr.is_null(), "expected non-null C string from FFI");
    // SAFETY: pointer returned by `aiagent_ios_*` is a valid NUL-terminated UTF-8 string.
    let s = unsafe { CStr::from_ptr(ptr) }
        .to_str()
        .expect("FFI string must be valid UTF-8")
        .to_owned();
    // SAFETY: reclaiming string allocated by Rust FFI.
    unsafe { aiagent_ios_free_string(ptr) };
    s
}

#[test]
fn create_session_enforces_strict_https_only() {
    let rejected = [
        "http://api.example.com",
        "ws://api.example.com",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https://user:pass@api.example.com",
        "https://api.example.com?token=secret",
        "",
    ];

    for bad in rejected {
        assert!(validate_https_origin(bad).is_err());
        let c_url = CString::new(bad).expect("no interior NUL");
        // SAFETY: valid CString pointer.
        let handle = unsafe { aiagent_ios_create_session(c_url.as_ptr()) };
        assert!(
            handle.is_null(),
            "expected non-HTTPS or unsafe origin '{bad}' to be rejected"
        );
    }

    assert!(validate_https_origin("http://127.0.0.1:8080").is_err());
    #[cfg(not(feature = "allow-loopback-http"))]
    {
        let loopback = CString::new("http://127.0.0.1:8080").unwrap();
        assert!(unsafe { aiagent_ios_create_session(loopback.as_ptr()) }.is_null());
    }

    // Null pointer must also fail cleanly.
    // SAFETY: null pointer is explicitly supported.
    assert!(unsafe { aiagent_ios_create_session(ptr::null()) }.is_null());

    // Valid HTTPS origin succeeds.
    let ok_url = CString::new("https://spaces.aiagent.example").unwrap();
    // SAFETY: valid CString pointer.
    let handle = unsafe { aiagent_ios_create_session(ok_url.as_ptr()) };
    assert!(!handle.is_null(), "valid https:// origin must succeed");
    // SAFETY: valid handle created above.
    unsafe { aiagent_ios_destroy_session(handle) };
}

#[test]
fn discord_left_vertical_space_rail_drawer_and_touch_target_invariants() {
    let url = CString::new("https://spaces.aiagent.example").unwrap();
    // SAFETY: valid CString pointer.
    let handle = unsafe { aiagent_ios_create_session(url.as_ptr()) };
    assert!(!handle.is_null());

    let seed = CString::new(r#"{"type":"seed_demo_workspace"}"#).unwrap();
    let seed_resp: IosDispatchResponse = serde_json::from_str(&unsafe {
        take_c_string(aiagent_ios_dispatch_json(handle, seed.as_ptr()))
    })
    .unwrap();
    assert!(seed_resp.ok);
    assert_eq!(
        seed_resp.state.security_invariants.space_rail_orientation,
        SpaceRailOrientation::LeftVertical
    );
    assert_eq!(
        seed_resp.state.security_invariants.channel_drawer_edge,
        ChannelDrawerEdge::Left
    );
    assert!(seed_resp.state.security_invariants.min_touch_target_pt >= 44);
    assert_eq!(
        seed_resp.state.security_invariants.min_touch_target_pt,
        MIN_TOUCH_TARGET_PT
    );
    assert_eq!(
        seed_resp.state.security_invariants.app_scheme,
        IOS_APP_SCHEME
    );
    assert_eq!(
        seed_resp.state.security_invariants.keychain.accessibility,
        IOS_KEYCHAIN_ACCESSIBILITY
    );
    assert!(!seed_resp.state.security_invariants.keychain.synchronizable);

    let select_space = CString::new(r#"{"type":"select_space","space_id":"space-ops"}"#).unwrap();
    let space_resp: IosDispatchResponse = serde_json::from_str(&unsafe {
        take_c_string(aiagent_ios_dispatch_json(handle, select_space.as_ptr()))
    })
    .unwrap();
    assert!(space_resp.ok);
    assert_eq!(
        space_resp.state.active_space_id.as_deref(),
        Some("space-ops")
    );
    assert!(space_resp.state.mobile_layout.channel_drawer_open);

    let select_ch = CString::new(
        r#"{"type":"select_channel","space_id":"space-ops","channel_id":"ch-releases"}"#,
    )
    .unwrap();
    let ch_resp: IosDispatchResponse = serde_json::from_str(&unsafe {
        take_c_string(aiagent_ios_dispatch_json(handle, select_ch.as_ptr()))
    })
    .unwrap();
    assert!(ch_resp.ok);
    assert_eq!(
        ch_resp.state.active_channel_id.as_deref(),
        Some("ch-releases")
    );
    assert!(!ch_resp.state.mobile_layout.channel_drawer_open);

    let html = unsafe { take_c_string(aiagent_ios_render_shell_html(handle)) };
    let css = unsafe { take_c_string(aiagent_ios_render_shell_css(handle)) };
    assert!(html.contains(r#"data-space-rail-orientation="left-vertical""#));
    assert!(html.contains(r#"data-channel-drawer-edge="left""#));
    assert!(css.contains("min-width: 44px;"));
    assert!(css.contains("min-height: 44px;"));
    assert!(css.contains("env(safe-area-inset-top"));
    assert!(html.contains("Content-Security-Policy"));
    assert!(!html.contains("'unsafe-inline'"));
    assert!(!html.contains("top-horizontal"));
    assert!(!html.contains("ReactDOM"));

    // SAFETY: valid handle.
    unsafe { aiagent_ios_destroy_session(handle) };
}

#[test]
fn observe_is_hard_off_by_default_and_background_wipes_frame_and_rejects_local_reauth() {
    let url = CString::new("https://spaces.aiagent.example").unwrap();
    let handle = unsafe { aiagent_ios_create_session(url.as_ptr()) };
    assert!(!handle.is_null());

    // 1. Default state: unauthenticated, Observe hard-off; connecting streams fails closed.
    let try_connect =
        CString::new(r#"{"type":"connect_streams","connect_sse":true,"connect_observe_ws":true}"#)
            .unwrap();
    let conn_resp: IosDispatchResponse = serde_json::from_str(&unsafe {
        take_c_string(aiagent_ios_dispatch_json(handle, try_connect.as_ptr()))
    })
    .unwrap();
    assert!(!conn_resp.ok);
    assert!(!conn_resp.state.sse_connected);
    assert!(!conn_resp.state.observe_ws_connected);
    assert!(
        conn_resp
            .state
            .security_invariants
            .observe_production_hard_off
    );

    // 2. Enable dev override for Observe and ingest a frame.
    let enable_obs = CString::new(
        r#"{"type":"enable_observe_dev_override","task_id":"task-1","session_id":"sess-1","subscription_id":"sub-1","revocation_epoch":1}"#,
    )
    .unwrap();
    let _ = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, enable_obs.as_ptr())) };

    let frame_action = CString::new(
        r#"{
            "type": "ingest_observe_frame",
            "task_id": "task-1",
            "revocation_epoch": 1,
            "meta": {
                "sessionId": "sess-1",
                "subscriptionId": "sub-1",
                "tabId": "tab-1",
                "frameSeq": 1,
                "capturedAt": "2026-12-08T04:00:00Z",
                "width": 390,
                "height": 844,
                "mimeType": "image/webp",
                "sessionGeneration": 1,
                "pageGeneration": 1,
                "safeOrigin": "https://example.com"
            },
            "frame_bytes": [82, 73, 70, 70, 1, 2, 3, 4]
        }"#,
    )
    .unwrap();
    let frame_resp: IosDispatchResponse = serde_json::from_str(&unsafe {
        take_c_string(aiagent_ios_dispatch_json(handle, frame_action.as_ptr()))
    })
    .unwrap();
    assert!(frame_resp.ok);
    assert!(frame_resp.state.security_invariants.observe_has_frame);
    assert_eq!(
        frame_resp.state.security_invariants.observe_frame_bytes_len,
        8
    );

    // 3. Background transition MUST disconnect SSE & Observe WS AND immediately wipe frame buffer.
    let bg_report: IosLifecycleReport =
        serde_json::from_str(&unsafe { take_c_string(aiagent_ios_on_background(handle)) }).unwrap();
    assert_eq!(bg_report.event, "background");
    assert!(!bg_report.sse_connected);
    assert!(!bg_report.observe_ws_connected);
    assert!(bg_report.observe_frame_wiped);
    assert_eq!(bg_report.observe_frame_bytes_len, 0);
    assert!(bg_report.reauth_required);
    assert!(bg_report.pending_reauth_on_resume);

    // 4. Resume transition MUST require server re-authorization and reject local acknowledge_reauth.
    let resume_report: IosLifecycleReport =
        serde_json::from_str(&unsafe { take_c_string(aiagent_ios_on_resume(handle)) }).unwrap();
    assert_eq!(resume_report.event, "resume");
    assert!(resume_report.reauth_required);
    assert!(!resume_report.sse_connected);
    assert!(!resume_report.observe_ws_connected);
    assert!(resume_report.observe_frame_wiped);

    let html_reauth = unsafe { take_c_string(aiagent_ios_render_shell_html(handle)) };
    assert!(html_reauth.contains(r#"data-reauth-required="true""#));

    let ack = CString::new(r#"{"type":"acknowledge_reauth"}"#).unwrap();
    let ack_resp: IosDispatchResponse = serde_json::from_str(&unsafe {
        take_c_string(aiagent_ios_dispatch_json(handle, ack.as_ptr()))
    })
    .unwrap();
    assert!(!ack_resp.ok, "local acknowledge_reauth must fail closed");
    assert!(ack_resp.state.reauth_required);

    let poll_resp: IosPollEventsResponse =
        serde_json::from_str(&unsafe { take_c_string(aiagent_ios_poll_events_json(handle)) })
            .unwrap();
    assert!(poll_resp.ok);

    unsafe { aiagent_ios_destroy_session(handle) };
}

#[test]
fn japanese_ime_composition_and_custom_scheme_navigation_guard() {
    let url = CString::new("https://spaces.aiagent.example").unwrap();
    let handle = unsafe { aiagent_ios_create_session(url.as_ptr()) };
    assert!(!handle.is_null());

    let start_ime = CString::new(r#"{"type":"ime_composition_start"}"#).unwrap();
    let ime_resp: IosDispatchResponse = serde_json::from_str(&unsafe {
        take_c_string(aiagent_ios_dispatch_json(handle, start_ime.as_ptr()))
    })
    .unwrap();
    assert!(ime_resp.state.ime_composing);

    let update_draft = CString::new(r#"{"type":"update_draft","text":"こんにちは"}"#).unwrap();
    let draft_resp: IosDispatchResponse = serde_json::from_str(&unsafe {
        take_c_string(aiagent_ios_dispatch_json(handle, update_draft.as_ptr()))
    })
    .unwrap();
    assert_eq!(draft_resp.state.draft_text, "こんにちは");

    let end_ime = CString::new(r#"{"type":"ime_composition_end","now_ms":1000}"#).unwrap();
    let end_resp: IosDispatchResponse = serde_json::from_str(&unsafe {
        take_c_string(aiagent_ios_dispatch_json(handle, end_ime.as_ptr()))
    })
    .unwrap();
    assert!(!end_resp.state.ime_composing);

    assert!(is_allowed_webview_navigation(
        "aiagent-app://shell/index.html"
    ));
    assert!(!is_allowed_webview_navigation("https://evil.example.com"));
    assert!(!is_allowed_webview_navigation("http://localhost:3000"));
    assert!(!is_allowed_webview_navigation("javascript:alert(1)"));
    assert!(!is_allowed_webview_navigation("file:///etc/hosts"));

    let nav_check =
        CString::new(r#"{"type":"validate_navigation_url","url":"https://react-app.example.com"}"#)
            .unwrap();
    let nav_resp: IosDispatchResponse = serde_json::from_str(&unsafe {
        take_c_string(aiagent_ios_dispatch_json(handle, nav_check.as_ptr()))
    })
    .unwrap();
    assert_eq!(nav_resp.navigation_allowed, Some(false));

    unsafe {
        aiagent_ios_destroy_session(ptr::null_mut());
        aiagent_ios_free_string(ptr::null_mut());
        aiagent_ios_destroy_session(handle);
    }
}

#[cfg(feature = "allow-loopback-http")]
mod live_loopback_tests {
    use super::*;
    use client_app_ios::{AiAgentIosSession, aiagent_ios_verify_session};
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::sync::Arc;
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
    use std::thread;
    use std::time::{Duration, Instant};

    unsafe fn poll_until<F>(
        handle: *mut AiAgentIosSession,
        timeout: Duration,
        mut pred: F,
    ) -> IosPollEventsResponse
    where
        F: FnMut(&IosPollEventsResponse) -> bool,
    {
        let start = Instant::now();
        let mut last: IosPollEventsResponse =
            serde_json::from_str(&unsafe { take_c_string(aiagent_ios_poll_events_json(handle)) })
                .unwrap();
        if pred(&last) {
            return last;
        }
        while start.elapsed() < timeout {
            thread::sleep(Duration::from_millis(15));
            last = serde_json::from_str(&unsafe {
                take_c_string(aiagent_ios_poll_events_json(handle))
            })
            .unwrap();
            if pred(&last) {
                return last;
            }
        }
        last
    }

    #[test]
    fn real_http_auth_workspace_message_sse_and_resume_reauth_over_c_ffi() {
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
                            let body = r#"{"authenticated":true,"authMode":"session_cookie","tenantId":"t-ios","userId":"ios-user","workspaceId":"ws-ios","csrfToken":"csrf-ios-1"}"#;
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nSet-Cookie: aiagent_session=sess-ios-1; Path=/; HttpOnly\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                body.len(),
                                body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        ("GET", "/v1/auth/session") => {
                            auth_cnt.fetch_add(1, Ordering::SeqCst);
                            if req.contains("Bearer ios-valid-token") {
                                let body = r#"{"authenticated":true,"authMode":"bearer","tenantId":"t-ios","userId":"ios-reauth","workspaceId":"ws-ios","csrfToken":"csrf-ios-2"}"#;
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
                            let body = r#"{"items":[{"id":"sp-ios","name":"IosSpace","defaultChannelId":"ch-ios","pinned":true,"archived":false}]}"#;
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                body.len(),
                                body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        ("GET", "/v1/ui/spaces/sp-ios/channels") => {
                            let body = r#"{"items":[{"id":"ch-ios","spaceId":"sp-ios","name":"general","description":"iOS channel","pinned":true,"archived":false}]}"#;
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
                        ("GET", p) if p.starts_with("/v1/ui/channels/ch-ios/messages") => {
                            let body = r#"{"items":[],"activeRuns":[],"pageInfo":{"limit":50,"hasMoreOlder":false,"hasMoreNewer":false}}"#;
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                body.len(),
                                body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        ("POST", "/v1/ui/channels/ch-ios/messages") => {
                            let body = r#"{"message":{"id":"msg-ios-1","spaceId":"sp-ios","channelId":"ch-ios","role":"user","content":"Hello from iOS live worker","createdAt":"2026-12-08T15:00:00Z"},"replayed":false}"#;
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                body.len(),
                                body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        ("GET", p) if p.starts_with("/v1/ui/channels/ch-ios/stream") => {
                            let headers = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nConnection: keep-alive\r\n\r\n";
                            let _ = stream.write_all(headers.as_bytes());
                            let event = "id: 1\nevent: message.final\ndata: {\"message\":{\"id\":\"msg-ios-sse\",\"spaceId\":\"sp-ios\",\"channelId\":\"ch-ios\",\"role\":\"assistant\",\"content\":\"iOS SSE reply\",\"createdAt\":\"2026-12-08T15:00:01Z\"}}\n\n";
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

        let base_url = CString::new(format!("http://127.0.0.1:{port}")).unwrap();
        let handle = unsafe { aiagent_ios_create_session(base_url.as_ptr()) };
        assert!(!handle.is_null());

        // 1. Login via POST /v1/auth/session.
        let login = CString::new(r#"{"type":"login_with_token","token":"ios-login-tok"}"#).unwrap();
        let login_resp: IosDispatchResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_dispatch_json(handle, login.as_ptr()))
        })
        .unwrap();
        assert!(login_resp.ok);

        let authed = unsafe {
            poll_until(handle, Duration::from_secs(3), |r| {
                matches!(r.state.auth_status, client_core::AuthStatus::Authenticated)
            })
        };
        assert!(matches!(
            authed.state.auth_status,
            client_core::AuthStatus::Authenticated
        ));

        // 2. LoadWorkspace + SelectChannel + SSE + SubmitDraft.
        let load_ws = CString::new(r#"{"type":"load_workspace"}"#).unwrap();
        let _ = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, load_ws.as_ptr())) };
        let ws = unsafe {
            poll_until(handle, Duration::from_secs(3), |r| {
                r.state.spaces_count == 1
            })
        };
        assert_eq!(ws.state.spaces_count, 1);

        let sel_ch =
            CString::new(r#"{"type":"select_channel","space_id":"sp-ios","channel_id":"ch-ios"}"#)
                .unwrap();
        let _ = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, sel_ch.as_ptr())) };
        let sse = unsafe { poll_until(handle, Duration::from_secs(2), |r| r.state.sse_connected) };
        assert!(sse.state.sse_connected);

        let submit = CString::new(
            r#"{"type":"submit_draft","logical_op_id":"ios-op-1","now_ms":2000,"text":"Hello from iOS live worker"}"#,
        )
        .unwrap();
        let _ = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, submit.as_ptr())) };
        let sent = unsafe {
            poll_until(handle, Duration::from_secs(3), |r| {
                r.events.iter().any(|e| e.kind == "message_sent") || r.state.message_count >= 2
            })
        };
        assert!(sent.state.message_count >= 1);

        // 3. Background cancels SSE; Resume enforces reauth_required = true.
        let bg: IosLifecycleReport =
            serde_json::from_str(&unsafe { take_c_string(aiagent_ios_on_background(handle)) })
                .unwrap();
        assert!(!bg.sse_connected);

        let resume: IosLifecycleReport =
            serde_json::from_str(&unsafe { take_c_string(aiagent_ios_on_resume(handle)) }).unwrap();
        assert!(resume.reauth_required);
        assert!(!resume.sse_connected);

        // 4. Invalid token via aiagent_ios_verify_session fails closed (401).
        let bad_tok = CString::new("ios-bad-token").unwrap();
        let _ = unsafe {
            take_c_string(aiagent_ios_verify_session(
                handle,
                bad_tok.as_ptr(),
                ptr::null(),
            ))
        };
        let failed = unsafe {
            poll_until(handle, Duration::from_secs(3), |r| {
                r.events
                    .iter()
                    .any(|e| e.kind == "session_verification_failed")
            })
        };
        assert!(failed.state.reauth_required);
        assert!(auth_calls.load(Ordering::SeqCst) >= 1);

        // 5. Valid token via aiagent_ios_verify_session succeeds (200 OK) and clears reauth_required.
        let good_tok = CString::new("ios-valid-token").unwrap();
        let _ = unsafe {
            take_c_string(aiagent_ios_verify_session(
                handle,
                good_tok.as_ptr(),
                ptr::null(),
            ))
        };
        let verified = unsafe {
            poll_until(handle, Duration::from_secs(3), |r| {
                !r.state.reauth_required
                    && matches!(r.state.auth_status, client_core::AuthStatus::Authenticated)
            })
        };
        assert!(!verified.state.reauth_required);

        // 6. Logout calls DELETE /v1/auth/session.
        let logout = CString::new(r#"{"type":"logout_and_purge","reason":"user_logout"}"#).unwrap();
        let _ = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, logout.as_ptr())) };
        let _ = unsafe {
            poll_until(handle, Duration::from_secs(3), |r| {
                r.events.iter().any(|e| e.kind == "logged_out")
            })
        };
        assert!(logout_calls.load(Ordering::SeqCst) >= 1);

        stop.store(true, Ordering::SeqCst);
        unsafe { aiagent_ios_destroy_session(handle) };
        let _ = server.join();
    }
}

// ============================================================================
// R7-A Regression Tests: FFI Lifetime Safety, Input Bounds, URLSession Adapter
// ============================================================================

mod r7_a_ffi_and_transport_tests {
    use super::*;
    use client_app_ios::{
        IosPollTransportRequestsResponse, IosTransportSubmitResult, MAX_FFI_INPUT_BYTES,
        aiagent_ios_poll_transport_requests_json, aiagent_ios_submit_sse_event_json,
        aiagent_ios_submit_transport_response_json,
    };
    use std::sync::{Arc, Barrier};
    use std::thread;

    #[test]
    fn concurrent_ffi_dispatch_poll_render_and_destroy_is_lifetime_safe() {
        let url = CString::new("https://spaces.aiagent.example").unwrap();
        let handle_addr = unsafe { aiagent_ios_create_session(url.as_ptr()) } as usize;
        assert_ne!(handle_addr, 0);

        let barrier = Arc::new(Barrier::new(5));
        let mut workers = Vec::new();

        for i in 0..4usize {
            let b = Arc::clone(&barrier);
            workers.push(thread::spawn(move || {
                let handle = handle_addr as *mut client_app_ios::AiAgentIosSession;
                b.wait();
                for iter in 0..40 {
                    let act = CString::new(format!(
                        r#"{{"type":"update_draft","text":"thread-{i}-{iter}"}}"#
                    ))
                    .unwrap();
                    let _ =
                        unsafe { take_c_string(aiagent_ios_dispatch_json(handle, act.as_ptr())) };
                    let _ = unsafe { take_c_string(aiagent_ios_poll_events_json(handle)) };
                    let _ =
                        unsafe { take_c_string(aiagent_ios_poll_transport_requests_json(handle)) };
                    let html_ptr = unsafe { aiagent_ios_render_shell_html(handle) };
                    if !html_ptr.is_null() {
                        unsafe { aiagent_ios_free_string(html_ptr) };
                    }
                }
            }));
        }

        // Destroy handle mid-flight from a concurrent thread, then call destroy again (idempotent).
        let b_destroy = Arc::clone(&barrier);
        let destroyer = thread::spawn(move || {
            let handle = handle_addr as *mut client_app_ios::AiAgentIosSession;
            b_destroy.wait();
            thread::sleep(std::time::Duration::from_millis(2));
            unsafe { aiagent_ios_destroy_session(handle) };
            // Second destroy must be a safe no-op (no double-free).
            unsafe { aiagent_ios_destroy_session(handle) };
        });

        for w in workers {
            w.join().expect("worker thread must not panic");
        }
        destroyer.join().expect("destroyer thread must not panic");

        // Delayed callbacks after destroy must fail closed without dereferencing freed memory.
        let handle = handle_addr as *mut client_app_ios::AiAgentIosSession;
        let get_state = CString::new(r#"{"type":"get_state"}"#).unwrap();
        let post_destroy =
            unsafe { take_c_string(aiagent_ios_dispatch_json(handle, get_state.as_ptr())) };
        assert!(post_destroy.contains(r#""ok":false"#));

        let late_resp = CString::new(
            r#"{"request_id":"ios-req-1","generation":1,"status":200,"headers":{},"body":"{}"}"#,
        )
        .unwrap();
        let post_resp = unsafe {
            take_c_string(aiagent_ios_submit_transport_response_json(
                handle,
                late_resp.as_ptr(),
            ))
        };
        assert!(post_resp.contains(r#""ok":false"#));

        let late_sse = CString::new(
            r#"{"request_id":"ios-sse-1","generation":1,"connected":true,"disconnected":false}"#,
        )
        .unwrap();
        let post_sse =
            unsafe { take_c_string(aiagent_ios_submit_sse_event_json(handle, late_sse.as_ptr())) };
        assert!(post_sse.contains(r#""ok":false"#));

        assert!(unsafe { aiagent_ios_render_shell_html(handle) }.is_null());
    }

    #[test]
    fn ffi_rejects_invalid_utf8_malformed_json_and_oversized_inputs() {
        let url = CString::new("https://spaces.aiagent.example").unwrap();
        let handle = unsafe { aiagent_ios_create_session(url.as_ptr()) };
        assert!(!handle.is_null());

        // 1. Invalid UTF-8 bytes
        let invalid_utf8: [u8; 4] = [0xff, 0xfe, 0xfd, 0x00];
        let resp_utf8 = unsafe {
            take_c_string(aiagent_ios_dispatch_json(
                handle,
                invalid_utf8.as_ptr().cast(),
            ))
        };
        assert!(resp_utf8.contains(r#""ok":false"#));
        assert!(resp_utf8.contains("UTF-8"));

        // 2. Malformed JSON
        let bad_json = CString::new("{not-valid-json").unwrap();
        let resp_bad =
            unsafe { take_c_string(aiagent_ios_dispatch_json(handle, bad_json.as_ptr())) };
        assert!(resp_bad.contains(r#""ok":false"#));

        let resp_bad_tr = unsafe {
            take_c_string(aiagent_ios_submit_transport_response_json(
                handle,
                bad_json.as_ptr(),
            ))
        };
        assert!(resp_bad_tr.contains(r#""ok":false"#));

        let resp_bad_sse =
            unsafe { take_c_string(aiagent_ios_submit_sse_event_json(handle, bad_json.as_ptr())) };
        assert!(resp_bad_sse.contains(r#""ok":false"#));

        // 3. Oversized input (> 4 MiB)
        let mut huge = vec![b'a'; MAX_FFI_INPUT_BYTES + 32];
        huge.push(0);
        let resp_huge =
            unsafe { take_c_string(aiagent_ios_dispatch_json(handle, huge.as_ptr().cast())) };
        assert!(resp_huge.contains(r#""ok":false"#));
        assert!(resp_huge.contains("4 MiB"));

        let resp_huge_tr = unsafe {
            take_c_string(aiagent_ios_submit_transport_response_json(
                handle,
                huge.as_ptr().cast(),
            ))
        };
        assert!(resp_huge_tr.contains(r#""ok":false"#));
        assert!(resp_huge_tr.contains("4 MiB"));

        // 4. Null pointers
        let resp_null = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, ptr::null())) };
        assert!(resp_null.contains(r#""ok":false"#));

        unsafe { aiagent_ios_destroy_session(handle) };
    }

    #[test]
    fn urlsession_adapter_full_roundtrip_login_chat_sse_410_upload_approval_logout() {
        let url = CString::new("https://spaces.aiagent.example").unwrap();
        let handle = unsafe { aiagent_ios_create_session(url.as_ptr()) };
        assert!(!handle.is_null());

        // 1. Login via URLSession transport queue
        let login = CString::new(r#"{"type":"login_with_token","token":"tok-prod-1"}"#).unwrap();
        let login_disp: IosDispatchResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_dispatch_json(handle, login.as_ptr()))
        })
        .unwrap();
        assert!(login_disp.ok);

        let polled: IosPollTransportRequestsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_transport_requests_json(handle))
        })
        .unwrap();
        assert_eq!(polled.requests.len(), 1);
        let login_req = &polled.requests[0];
        assert_eq!(login_req.method, "POST");
        assert_eq!(
            login_req.url,
            "https://spaces.aiagent.example/v1/auth/session"
        );
        assert!(!login_req.is_sse);

        let login_http_resp = serde_json::json!({
            "request_id": login_req.request_id,
            "generation": login_req.generation,
            "session_epoch": login_req.session_epoch,
            "identity": login_req.identity,
            "status": 200,
            "headers": {
                "set-cookie": "aiagent_session=sess-prod-1; Path=/; HttpOnly; Secure"
            },
            "body": r#"{"authenticated":true,"authMode":"session_cookie","tenantId":"t-1","userId":"u-1","workspaceId":"ws-1","csrfToken":"csrf-1","revocationEpoch":1}"#
        });
        let c_resp = CString::new(login_http_resp.to_string()).unwrap();
        let sub: IosTransportSubmitResult = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_submit_transport_response_json(
                handle,
                c_resp.as_ptr(),
            ))
        })
        .unwrap();
        assert!(sub.ok && !sub.ignored_stale);

        let evts: IosPollEventsResponse =
            serde_json::from_str(&unsafe { take_c_string(aiagent_ios_poll_events_json(handle)) })
                .unwrap();
        assert!(evts.events.iter().any(|e| e.kind == "session_verified"));
        assert!(matches!(
            evts.state.auth_status,
            client_core::AuthStatus::Authenticated
        ));

        // 2. LoadWorkspace -> Spaces, Chats, Activity (with Approval), Models, Studio
        let load_ws = CString::new(r#"{"type":"load_workspace"}"#).unwrap();
        let _ = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, load_ws.as_ptr())) };
        let ws_reqs: IosPollTransportRequestsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_transport_requests_json(handle))
        })
        .unwrap();
        assert!(ws_reqs.requests.len() >= 5);

        for req in &ws_reqs.requests {
            assert_eq!(
                req.headers.get("Cookie").map(String::as_str),
                Some("aiagent_session=sess-prod-1")
            );
            let body = if req.url.ends_with("/v1/ui/spaces") {
                r#"{"items":[{"id":"sp-1","name":"ProdSpace","defaultChannelId":"ch-1","pinned":true,"archived":false}]}"#
            } else if req.url.ends_with("/v1/ui/chats") {
                r#"{"items":[]}"#
            } else if req.url.contains("/v1/ui/activity") {
                r#"{"badgeCounts":{"pendingApprovals":1,"runningRuns":0,"activeWatches":0},"items":[{"id":"appr-1","kind":"approval","title":"Deploy release","status":"pending","taskId":"task-1","channelId":"ch-1"}]}"#
            } else if req.url.ends_with("/v1/models") {
                r#"{"items":[{"id":"gemini-2.5-pro"}]}"#
            } else {
                r#"{"activeReleaseId":"rel-1"}"#
            };
            let resp = serde_json::json!({
                "request_id": req.request_id,
                "generation": req.generation,
                "session_epoch": req.session_epoch,
            "identity": req.identity,
                "status": 200,
                "headers": {},
                "body": body,
            });
            let c = CString::new(resp.to_string()).unwrap();
            let _ = unsafe {
                take_c_string(aiagent_ios_submit_transport_response_json(
                    handle,
                    c.as_ptr(),
                ))
            };
        }

        // LoadSpaces auto-queued /v1/ui/spaces/sp-1/channels
        let ch_reqs: IosPollTransportRequestsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_transport_requests_json(handle))
        })
        .unwrap();
        assert_eq!(ch_reqs.requests.len(), 1);
        assert!(
            ch_reqs.requests[0]
                .url
                .ends_with("/v1/ui/spaces/sp-1/channels")
        );
        let ch_resp = serde_json::json!({
            "request_id": ch_reqs.requests[0].request_id,
            "generation": ch_reqs.requests[0].generation,
            "session_epoch": ch_reqs.requests[0].session_epoch,
            "identity": ch_reqs.requests[0].identity,
            "status": 200,
            "headers": {},
            "body": r#"{"items":[{"id":"ch-1","spaceId":"sp-1","name":"general","description":"Main","pinned":true,"archived":false}]}"#,
        });
        let c_ch = CString::new(ch_resp.to_string()).unwrap();
        let _ = unsafe {
            take_c_string(aiagent_ios_submit_transport_response_json(
                handle,
                c_ch.as_ptr(),
            ))
        };

        let ws_evts: IosPollEventsResponse =
            serde_json::from_str(&unsafe { take_c_string(aiagent_ios_poll_events_json(handle)) })
                .unwrap();
        assert_eq!(ws_evts.state.spaces_count, 1);
        assert_eq!(ws_evts.state.approvals_count, 1);
        assert_eq!(ws_evts.state.available_models, vec!["gemini-2.5-pro"]);

        // 3. SelectChannel -> queues FetchMessages + ConnectSse
        let sel_ch =
            CString::new(r#"{"type":"select_channel","space_id":"sp-1","channel_id":"ch-1"}"#)
                .unwrap();
        let _ = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, sel_ch.as_ptr())) };
        let sel_reqs: IosPollTransportRequestsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_transport_requests_json(handle))
        })
        .unwrap();
        let sse_req = sel_reqs
            .requests
            .iter()
            .find(|r| r.is_sse)
            .expect("select_channel must queue SSE request");
        assert!(sse_req.url.ends_with("/v1/ui/channels/ch-1/stream"));

        // Submit SSE connected + chunked message.final frame
        let sse_conn = serde_json::json!({
            "request_id": sse_req.request_id,
            "generation": sse_req.generation,
            "session_epoch": sse_req.session_epoch,
            "identity": sse_req.identity,
            "status": 200,
            "connected": true,
            "disconnected": false,
            "chunk": "id: ev-1\nevent: message.final\ndata: {\"message\":{\"id\":\"m-sse-1\",\"channelId\":\"ch-1\",\"role\":\"assistant\",\"content\":\"Hello over URLSession SSE\"}}\n\n"
        });
        let c_sse = CString::new(sse_conn.to_string()).unwrap();
        let sse_sub: IosTransportSubmitResult = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_submit_sse_event_json(handle, c_sse.as_ptr()))
        })
        .unwrap();
        assert!(sse_sub.ok && sse_sub.event_count >= 2);
        let sse_evts: IosPollEventsResponse =
            serde_json::from_str(&unsafe { take_c_string(aiagent_ios_poll_events_json(handle)) })
                .unwrap();
        assert!(sse_evts.state.sse_connected);

        // 4. SendMessage -> verifies Idempotency-Key & X-CSRF-Token headers
        let submit = CString::new(
            r#"{"type":"submit_draft","logical_op_id":"op-msg-1","now_ms":1000,"text":"Ping from iOS"}"#,
        )
        .unwrap();
        let _ = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, submit.as_ptr())) };
        let msg_reqs: IosPollTransportRequestsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_transport_requests_json(handle))
        })
        .unwrap();
        let post_msg = msg_reqs
            .requests
            .iter()
            .find(|r| r.method == "POST" && r.url.ends_with("/v1/ui/channels/ch-1/messages"))
            .expect("expected POST message request");
        assert!(post_msg.headers.contains_key("Idempotency-Key"));
        assert_eq!(
            post_msg.headers.get("X-CSRF-Token").map(String::as_str),
            Some("csrf-1")
        );
        let msg_resp = serde_json::json!({
            "request_id": post_msg.request_id,
            "generation": post_msg.generation,
            "session_epoch": post_msg.session_epoch,
            "identity": post_msg.identity,
            "status": 200,
            "headers": {},
            "body": r#"{"message":{"id":"m-user-1","channelId":"ch-1","role":"user","content":"Ping from iOS"}}"#,
        });
        let c_msg = CString::new(msg_resp.to_string()).unwrap();
        let _ = unsafe {
            take_c_string(aiagent_ios_submit_transport_response_json(
                handle,
                c_msg.as_ptr(),
            ))
        };
        let msg_evts: IosPollEventsResponse =
            serde_json::from_str(&unsafe { take_c_string(aiagent_ios_poll_events_json(handle)) })
                .unwrap();
        assert!(msg_evts.events.iter().any(|e| e.kind == "message_sent"));

        // 5. SSE 410 Gone -> triggers ReloadFullSnapshot (re-enqueues workspace + messages)
        let sse_410 = serde_json::json!({
            "request_id": sse_req.request_id,
            "generation": sse_req.generation,
            "session_epoch": sse_req.session_epoch,
            "identity": sse_req.identity,
            "status": 410,
            "connected": false,
            "disconnected": true,
        });
        let c_410 = CString::new(sse_410.to_string()).unwrap();
        let _ = unsafe { take_c_string(aiagent_ios_submit_sse_event_json(handle, c_410.as_ptr())) };
        let evts_410: IosPollEventsResponse =
            serde_json::from_str(&unsafe { take_c_string(aiagent_ios_poll_events_json(handle)) })
                .unwrap();
        assert!(!evts_410.state.sse_connected);
        assert!(
            evts_410
                .events
                .iter()
                .any(|e| e.kind == "sse_http_status" && e.detail.as_deref() == Some("410"))
        );
        let reload_reqs: IosPollTransportRequestsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_transport_requests_json(handle))
        })
        .unwrap();
        assert!(
            reload_reqs
                .requests
                .iter()
                .any(|r| r.url.ends_with("/v1/ui/spaces")),
            "SSE 410 must trigger ReloadFullSnapshot"
        );

        // 6. 3-Step Attachment Upload (init -> chunk -> complete)
        let upload = CString::new(
            r#"{"type":"upload_attachment","local_id":"att-1","filename":"spec.txt","mime_type":"text/plain","byte_length":5,"content_base64":"aGVsbG8=","sha256":"2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"}"#,
        )
        .unwrap();
        let _ = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, upload.as_ptr())) };
        let up_init_reqs: IosPollTransportRequestsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_transport_requests_json(handle))
        })
        .unwrap();
        let init_req = up_init_reqs
            .requests
            .iter()
            .find(|r| r.url.ends_with("/v1/multimodal/uploads"))
            .expect("upload init request");
        let init_resp = serde_json::json!({
            "request_id": init_req.request_id,
            "generation": init_req.generation,
            "session_epoch": init_req.session_epoch,
            "identity": init_req.identity,
            "status": 200,
            "headers": {},
            "body": r#"{"uploadId":"up-1"}"#,
        });
        let _ = unsafe {
            take_c_string(aiagent_ios_submit_transport_response_json(
                handle,
                CString::new(init_resp.to_string()).unwrap().as_ptr(),
            ))
        };

        let up_chunk_reqs: IosPollTransportRequestsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_transport_requests_json(handle))
        })
        .unwrap();
        let chunk_req = &up_chunk_reqs.requests[0];
        assert_eq!(chunk_req.method, "PUT");
        assert!(
            chunk_req
                .url
                .ends_with("/v1/multimodal/uploads/up-1/chunks/0")
        );
        assert!(chunk_req.headers.contains_key("X-Chunk-Sha256"));
        let chunk_resp = serde_json::json!({
            "request_id": chunk_req.request_id,
            "generation": chunk_req.generation,
            "session_epoch": chunk_req.session_epoch,
            "identity": chunk_req.identity,
            "status": 200,
            "headers": {},
            "body": "{}",
        });
        let _ = unsafe {
            take_c_string(aiagent_ios_submit_transport_response_json(
                handle,
                CString::new(chunk_resp.to_string()).unwrap().as_ptr(),
            ))
        };

        let up_done_reqs: IosPollTransportRequestsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_transport_requests_json(handle))
        })
        .unwrap();
        let done_req = &up_done_reqs.requests[0];
        assert!(
            done_req
                .url
                .ends_with("/v1/multimodal/uploads/up-1/complete")
        );
        let done_resp = serde_json::json!({
            "request_id": done_req.request_id,
            "generation": done_req.generation,
            "session_epoch": done_req.session_epoch,
            "identity": done_req.identity,
            "status": 200,
            "headers": {},
            "body": r#"{"artifactId":"art-99"}"#,
        });
        let _ = unsafe {
            take_c_string(aiagent_ios_submit_transport_response_json(
                handle,
                CString::new(done_resp.to_string()).unwrap().as_ptr(),
            ))
        };
        let up_evts: IosPollEventsResponse =
            serde_json::from_str(&unsafe { take_c_string(aiagent_ios_poll_events_json(handle)) })
                .unwrap();
        assert!(
            up_evts
                .events
                .iter()
                .any(|e| e.kind == "attachment_uploaded")
        );
        assert_eq!(up_evts.state.uploaded_artifacts_count, 1);

        // 7. SubmitApprovalDecision -> POST /v1/approvals/appr-1/decision
        let appr = CString::new(
            r#"{"type":"submit_approval_decision","approval_id":"appr-1","approved":true,"now_ms":2000}"#,
        )
        .unwrap();
        let _ = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, appr.as_ptr())) };
        let appr_reqs: IosPollTransportRequestsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_transport_requests_json(handle))
        })
        .unwrap();
        let appr_req = appr_reqs
            .requests
            .iter()
            .find(|r| r.url.ends_with("/v1/approvals/appr-1/decision"))
            .expect("approval decision request");
        assert!(appr_req.headers.contains_key("Idempotency-Key"));
        let appr_resp = serde_json::json!({
            "request_id": appr_req.request_id,
            "generation": appr_req.generation,
            "session_epoch": appr_req.session_epoch,
            "identity": appr_req.identity,
            "status": 200,
            "headers": {},
            "body": r#"{"status":"approved"}"#,
        });
        let _ = unsafe {
            take_c_string(aiagent_ios_submit_transport_response_json(
                handle,
                CString::new(appr_resp.to_string()).unwrap().as_ptr(),
            ))
        };
        let appr_evts: IosPollEventsResponse =
            serde_json::from_str(&unsafe { take_c_string(aiagent_ios_poll_events_json(handle)) })
                .unwrap();
        assert!(
            appr_evts
                .events
                .iter()
                .any(|e| e.kind == "approval_settled")
        );

        // 8. Logout -> DELETE /v1/auth/session + reconnect strictly forbidden afterwards
        let logout = CString::new(r#"{"type":"logout_and_purge","reason":"user_logout"}"#).unwrap();
        let _ = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, logout.as_ptr())) };
        let logout_reqs: IosPollTransportRequestsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_transport_requests_json(handle))
        })
        .unwrap();
        assert_eq!(logout_reqs.requests.len(), 1);
        assert_eq!(logout_reqs.requests[0].method, "DELETE");
        assert!(logout_reqs.requests[0].url.ends_with("/v1/auth/session"));

        let logout_resp = serde_json::json!({
            "request_id": logout_reqs.requests[0].request_id,
            "generation": logout_reqs.requests[0].generation,
            "session_epoch": logout_reqs.requests[0].session_epoch,
            "identity": logout_reqs.requests[0].identity,
            "status": 204,
            "headers": {},
        });
        let _ = unsafe {
            take_c_string(aiagent_ios_submit_transport_response_json(
                handle,
                CString::new(logout_resp.to_string()).unwrap().as_ptr(),
            ))
        };
        let logout_evts: IosPollEventsResponse =
            serde_json::from_str(&unsafe { take_c_string(aiagent_ios_poll_events_json(handle)) })
                .unwrap();
        assert!(logout_evts.events.iter().any(|e| e.kind == "logged_out"));

        // Attempt to reconnect SSE after logout -> MUST fail closed and queue 0 requests.
        let reconnect = CString::new(
            r#"{"type":"connect_streams","connect_sse":true,"connect_observe_ws":false}"#,
        )
        .unwrap();
        let rec_resp: IosDispatchResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_dispatch_json(handle, reconnect.as_ptr()))
        })
        .unwrap();
        assert!(!rec_resp.ok);
        let after_logout_reqs: IosPollTransportRequestsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_transport_requests_json(handle))
        })
        .unwrap();
        assert!(after_logout_reqs.requests.is_empty());

        unsafe { aiagent_ios_destroy_session(handle) };
    }

    #[test]
    fn urlsession_adapter_handles_401_403_429_5xx_backoff_and_stale_generation_discard() {
        let url = CString::new("https://spaces.aiagent.example").unwrap();
        let handle = unsafe { aiagent_ios_create_session(url.as_ptr()) };
        assert!(!handle.is_null());

        // Authenticate first
        let login = CString::new(r#"{"type":"login_with_token","token":"tok-backoff"}"#).unwrap();
        let _ = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, login.as_ptr())) };
        let reqs: IosPollTransportRequestsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_transport_requests_json(handle))
        })
        .unwrap();
        let login_ok = serde_json::json!({
            "request_id": reqs.requests[0].request_id,
            "generation": reqs.requests[0].generation,
            "session_epoch": reqs.requests[0].session_epoch,
            "identity": reqs.requests[0].identity,
            "status": 200,
            "headers": {},
            "body": r#"{"authenticated":true,"authMode":"bearer","userId":"u-b","workspaceId":"ws-b"}"#,
        });
        let _ = unsafe {
            take_c_string(aiagent_ios_submit_transport_response_json(
                handle,
                CString::new(login_ok.to_string()).unwrap().as_ptr(),
            ))
        };
        let _ = unsafe { take_c_string(aiagent_ios_poll_events_json(handle)) };

        // 1. Trigger FetchMessages -> simulate 429 with Retry-After: 2 -> must schedule retry with 2000ms
        let fetch = CString::new(r#"{"type":"fetch_messages","channel_id":"ch-retry"}"#).unwrap();
        let _ = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, fetch.as_ptr())) };
        let f_reqs: IosPollTransportRequestsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_transport_requests_json(handle))
        })
        .unwrap();
        let r429 = serde_json::json!({
            "request_id": f_reqs.requests[0].request_id,
            "generation": f_reqs.requests[0].generation,
            "session_epoch": f_reqs.requests[0].session_epoch,
            "identity": f_reqs.requests[0].identity,
            "status": 429,
            "headers": {"Retry-After": "2"},
        });
        let sub_429: IosTransportSubmitResult = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_submit_transport_response_json(
                handle,
                CString::new(r429.to_string()).unwrap().as_ptr(),
            ))
        })
        .unwrap();
        assert!(sub_429.ok && sub_429.retry_scheduled);
        assert_eq!(sub_429.retry_after_ms, Some(2000));

        // 2. Next retry receives 503 -> must schedule exponential backoff retry
        let retry_reqs: IosPollTransportRequestsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_transport_requests_json(handle))
        })
        .unwrap();
        assert_eq!(retry_reqs.requests.len(), 1);
        assert_eq!(retry_reqs.requests[0].retry_after_ms, Some(2000));
        let r503 = serde_json::json!({
            "request_id": retry_reqs.requests[0].request_id,
            "generation": retry_reqs.requests[0].generation,
            "session_epoch": retry_reqs.requests[0].session_epoch,
            "identity": retry_reqs.requests[0].identity,
            "status": 503,
            "headers": {},
        });
        let sub_503: IosTransportSubmitResult = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_submit_transport_response_json(
                handle,
                CString::new(r503.to_string()).unwrap().as_ptr(),
            ))
        })
        .unwrap();
        assert!(sub_503.ok && sub_503.retry_scheduled);
        assert_eq!(sub_503.retry_after_ms, Some(1000));

        // 3. Background cancels in-flight & bumps generation -> stale delayed response is discarded
        let stale_reqs: IosPollTransportRequestsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_transport_requests_json(handle))
        })
        .unwrap();
        let stale_req = &stale_reqs.requests[0];
        let _ = unsafe { take_c_string(aiagent_ios_on_background(handle)) };

        let late_200 = serde_json::json!({
            "request_id": stale_req.request_id,
            "generation": stale_req.generation,
            "session_epoch": stale_req.session_epoch,
            "identity": stale_req.identity,
            "status": 200,
            "headers": {},
            "body": r#"{"items":[],"pageInfo":{"limit":50}}"#,
        });
        let sub_stale: IosTransportSubmitResult = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_submit_transport_response_json(
                handle,
                CString::new(late_200.to_string()).unwrap().as_ptr(),
            ))
        })
        .unwrap();
        assert!(sub_stale.ok && sub_stale.ignored_stale);

        // 4. Resume + verify_session returning 403 -> fails closed (reauth_required = true, no retry)
        let _ = unsafe { take_c_string(aiagent_ios_on_resume(handle)) };
        let tok = CString::new("tok-forbidden").unwrap();
        let _ = unsafe {
            take_c_string(client_app_ios::aiagent_ios_verify_session(
                handle,
                tok.as_ptr(),
                ptr::null(),
            ))
        };
        let v_reqs: IosPollTransportRequestsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_transport_requests_json(handle))
        })
        .unwrap();
        let r403 = serde_json::json!({
            "request_id": v_reqs.requests[0].request_id,
            "generation": v_reqs.requests[0].generation,
            "session_epoch": v_reqs.requests[0].session_epoch,
            "identity": v_reqs.requests[0].identity,
            "status": 403,
            "headers": {},
        });
        let sub_403: IosTransportSubmitResult = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_submit_transport_response_json(
                handle,
                CString::new(r403.to_string()).unwrap().as_ptr(),
            ))
        })
        .unwrap();
        assert!(sub_403.ok && !sub_403.retry_scheduled);
        let evts_403: IosPollEventsResponse =
            serde_json::from_str(&unsafe { take_c_string(aiagent_ios_poll_events_json(handle)) })
                .unwrap();
        assert!(evts_403.state.reauth_required);
        assert!(
            evts_403
                .events
                .iter()
                .any(|e| e.kind == "session_verification_failed")
        );

        unsafe { aiagent_ios_destroy_session(handle) };
    }
}
