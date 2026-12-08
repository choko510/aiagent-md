use client_app_ios::{
    IOS_APP_SCHEME, IOS_KEYCHAIN_ACCESSIBILITY, IosDispatchResponse, IosLifecycleReport,
    IosPollEventsResponse, MIN_TOUCH_TARGET_PT, aiagent_ios_create_session,
    aiagent_ios_destroy_session, aiagent_ios_dispatch_json, aiagent_ios_free_string,
    aiagent_ios_on_background, aiagent_ios_on_resume, aiagent_ios_poll_events_json,
    aiagent_ios_render_shell_html, is_allowed_webview_navigation, validate_https_origin,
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
    let seed_resp: IosDispatchResponse =
        serde_json::from_str(&unsafe { take_c_string(aiagent_ios_dispatch_json(handle, seed.as_ptr())) })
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
    assert!(html.contains(r#"data-space-rail-orientation="left-vertical""#));
    assert!(html.contains(r#"data-channel-drawer-edge="left""#));
    assert!(html.contains("min-width: 44px;"));
    assert!(html.contains("min-height: 44px;"));
    assert!(html.contains("env(safe-area-inset-top"));
    assert!(html.contains("Content-Security-Policy"));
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
    let try_connect = CString::new(
        r#"{"type":"connect_streams","connect_sse":true,"connect_observe_ws":true}"#,
    )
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
    assert_eq!(frame_resp.state.security_invariants.observe_frame_bytes_len, 8);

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

    let poll_resp: IosPollEventsResponse = serde_json::from_str(&unsafe {
        take_c_string(aiagent_ios_poll_events_json(handle))
    })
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

    assert!(is_allowed_webview_navigation("aiagent-app://shell/index.html"));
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
        let mut last: IosPollEventsResponse = serde_json::from_str(&unsafe {
            take_c_string(aiagent_ios_poll_events_json(handle))
        })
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
        let ws = unsafe { poll_until(handle, Duration::from_secs(3), |r| r.state.spaces_count == 1) };
        assert_eq!(ws.state.spaces_count, 1);

        let sel_ch = CString::new(
            r#"{"type":"select_channel","space_id":"sp-ios","channel_id":"ch-ios"}"#,
        )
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
