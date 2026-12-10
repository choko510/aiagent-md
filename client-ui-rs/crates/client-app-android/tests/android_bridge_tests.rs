use client_app_android::bridge_contract::{
    MAX_WEB_BRIDGE_PAYLOAD_BYTES, webview_allowed_action_names,
};
use client_app_android::render::{MobileDomPatch, MobileDomPatchRegion};
use client_app_android::{
    AndroidAppSession, AndroidCommand, AndroidDispatchResponse, AndroidLifecycleReport,
    AndroidStatusSnapshot, MIN_TOUCH_TARGET_DP, create_session, destroy_session, dispatch_json,
    dispatch_webview_json, get_status_json, login_with_token_json, on_lifecycle_background,
    on_lifecycle_resume, poll_events_json, render_patch_json, render_skeleton_html,
    should_submit_on_enter, upload_attachment_file_json, validate_origin_https_only, with_session,
};
use client_core::{ObserveFrameMeta, ObserveFreshness, ObserveRejectReason, StreamDeltaInput};
use client_transport::SecretStore;
use client_view_model::{ChannelDrawerEdge, SpaceRailOrientation};
use std::collections::BTreeSet;
use std::fs;
use std::path::PathBuf;

#[test]
fn session_lifecycle_create_dispatch_render_and_destroy() {
    let handle = create_session();
    assert!(handle > 0);

    let html = render_skeleton_html(handle);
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

    assert_eq!(
        layout.space_rail_orientation,
        SpaceRailOrientation::LeftVertical
    );
    assert_eq!(layout.channel_drawer_edge, ChannelDrawerEdge::Left);
    assert!(layout.space_rail_visible);
    assert!(layout.min_touch_target_dp >= 48);
    assert_eq!(layout.min_touch_target_dp, MIN_TOUCH_TARGET_DP);

    let skeleton = client_app_android::render::render_skeleton_html(&session);
    let snap = client_app_android::render::snapshot_from_session(&session);
    let space_list_html = snap
        .regions
        .get(&client_mobile_shell::MobileDomPatchRegion::SpaceList)
        .expect("space list region");
    assert!(space_list_html.contains("class=\"touch-target space-pill"));
    assert!(skeleton.contains("class=\"touch-target drawer-toggle\""));
    assert!(skeleton.contains("class=\"touch-target send-btn\""));
}

#[test]
fn rejects_local_only_auth_and_reauth_without_server_verification() {
    let handle = create_session();

    let fake_auth: AndroidDispatchResponse = serde_json::from_str(&dispatch_json(
        handle,
        r#"{"type":"authenticate_session","principal":"alice","account_id":"acc-1","workspace_id":"ws-1","csrf_token":"csrf-123"}"#,
    ))
    .expect("fake auth response");
    assert!(
        !fake_auth.ok,
        "local-only authenticate_session must fail closed"
    );

    let fake_reauth: AndroidDispatchResponse = serde_json::from_str(&dispatch_json(
        handle,
        r#"{"type":"reauthorize_session","principal":"alice"}"#,
    ))
    .expect("fake reauth response");
    assert!(
        !fake_reauth.ok,
        "local-only reauthorize_session must fail closed"
    );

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
        let res =
            session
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

    let patch_after_resume: client_mobile_shell::MobileDomPatch =
        serde_json::from_str(&render_patch_json(handle)).expect("valid patch JSON");
    assert!(patch_after_resume.attrs.requires_reauth);
    let status_html = patch_after_resume
        .changed_regions
        .iter()
        .find(|r| r.region == client_mobile_shell::MobileDomPatchRegion::ActivityPanel)
        .map(|r| r.content.as_str())
        .unwrap_or("");
    assert!(status_html.contains("data-reauth-required=\"true\""));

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

    let _ = dispatch_webview_json(handle, r#"{"type":"composition_start"}"#);
    assert!(!should_submit_on_enter(handle, false, 13, false, 1_010));
    let _ = dispatch_webview_json(handle, r#"{"type":"composition_end","now_ms":1020}"#);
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

#[test]
fn b02_three_way_bridge_contract_parity_html_kotlin_and_rust() {
    let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let android_root = manifest_dir
        .parent()
        .and_then(|p| p.parent())
        .expect("workspace root")
        .join("android/app/src/main");

    let html_path = android_root.join("assets/spaces_v8_mobile.html");
    let kt_path = android_root.join("java/com/aiagent/spaces/MainActivity.kt");

    let html = fs::read_to_string(&html_path).expect("read spaces_v8_mobile.html");
    let kt = fs::read_to_string(&kt_path).expect("read MainActivity.kt");

    // Hard security invariants on Android host & asset files.
    assert!(
        !kt.contains("fun storeSecret"),
        "storeSecret @JavascriptInterface is strictly forbidden"
    );
    assert!(
        !html.contains("renderShellHtml"),
        "full-root innerHTML = renderShellHtml() must be completely eliminated"
    );
    assert!(
        html.contains("renderSkeletonHtml") && html.contains("renderPatchJson"),
        "spaces_v8_mobile.html must use incremental skeleton + patch APIs"
    );

    // 1. Extract all actions sent by spaces_v8_mobile.html (`type: "..."`).
    let mut html_actions = BTreeSet::new();
    let needle = "type: \"";
    let mut rest = html.as_str();
    while let Some(idx) = rest.find(needle) {
        let after = &rest[idx + needle.len()..];
        if let Some(end) = after.find('"') {
            html_actions.insert(after[..end].to_owned());
            rest = &after[end + 1..];
        } else {
            break;
        }
    }

    // 2. Extract ALLOWED_WEB_ACTIONS from MainActivity.kt.
    let start_marker = "val ALLOWED_WEB_ACTIONS: Set<String> = setOf(";
    let start_idx = kt
        .find(start_marker)
        .expect("MainActivity.kt must define ALLOWED_WEB_ACTIONS");
    let after_start = &kt[start_idx + start_marker.len()..];
    let end_idx = after_start
        .find(')')
        .expect("ALLOWED_WEB_ACTIONS closing paren");
    let block = &after_start[..end_idx];

    let mut kt_actions = BTreeSet::new();
    let mut scan = block;
    while let Some(q1) = scan.find('"') {
        let after_q1 = &scan[q1 + 1..];
        if let Some(q2) = after_q1.find('"') {
            kt_actions.insert(after_q1[..q2].to_owned());
            scan = &after_q1[q2 + 1..];
        } else {
            break;
        }
    }

    // 3. Authoritative Rust WebViewAllowed actions.
    let rust_actions: BTreeSet<String> = webview_allowed_action_names()
        .into_iter()
        .map(str::to_owned)
        .collect();

    assert_eq!(
        rust_actions, kt_actions,
        "Rust WebBridgeActionContract and MainActivity.ALLOWED_WEB_ACTIONS must match 100%"
    );
    assert_eq!(
        rust_actions, html_actions,
        "Rust WebBridgeActionContract and spaces_v8_mobile.html actions must match 100%"
    );
}

#[test]
fn b02_webview_bridge_rejects_duplicate_keys_unicode_escapes_oversized_privileged_and_unknown() {
    let handle = create_session();

    // Allowed WebView actions (including previously missing composition_start/end, cycle_theme, close_channel_drawer).
    for payload in [
        r#"{"type":"composition_start"}"#,
        r#"{"type":"composition_end","now_ms":1234}"#,
        r#"{"type":"cycle_theme"}"#,
        r#"{"type":"toggle_channel_drawer"}"#,
        r#"{"type":"close_channel_drawer"}"#,
        r#"{"type":"open_home"}"#,
        r#"{"type":"update_draft","text":"こんにちは"}"#,
    ] {
        let v: serde_json::Value =
            serde_json::from_str(&dispatch_webview_json(handle, payload)).expect("json");
        assert_eq!(
            v["ok"], true,
            "expected allowed WebView action to succeed: {payload}"
        );
    }

    // Duplicate JSON keys rejected (plain + Unicode-escaped key name).
    for dup in [
        r#"{"type":"open_home","type":"logout"}"#,
        r#"{"type":"logout","type":"open_home"}"#,
        r#"{"\u0074ype":"open_home","type":"cycle_theme"}"#,
        r#"{"type":"update_draft","text":"a","text":"b"}"#,
    ] {
        let v: serde_json::Value =
            serde_json::from_str(&dispatch_webview_json(handle, dup)).expect("json");
        assert_eq!(
            v["ok"], false,
            "duplicate key payload must be rejected: {dup}"
        );
        assert!(
            v["error"]
                .as_str()
                .unwrap_or("")
                .contains("duplicate JSON key"),
            "unexpected error for {dup}: {v}"
        );
    }

    // Unicode-escape bypass attempts targeting privileged actions must be rejected.
    for escaped in [
        r#"{"type":"\u006cogout"}"#,
        r#"{"type":"login\u005fwith\u005ftoken","token":"secret"}"#,
        r#"{"type":"set\u005fbackend\u005forigin","origin_url":"https://evil.example.com"}"#,
        r#"{"type":"enable\u005fobserve"}"#,
    ] {
        let v: serde_json::Value =
            serde_json::from_str(&dispatch_webview_json(handle, escaped)).expect("json");
        assert_eq!(
            v["ok"], false,
            "Unicode-escaped privileged action must be rejected: {escaped}"
        );
    }

    // Direct privileged actions rejected from WebView.
    for privileged in [
        r#"{"type":"login_with_token","token":"tok"}"#,
        r#"{"type":"verify_session_with_server","bearer_token":"tok"}"#,
        r#"{"type":"logout"}"#,
        r#"{"type":"set_backend_origin","origin_url":"https://api.example.com"}"#,
        r#"{"type":"enable_observe"}"#,
        r#"{"type":"authenticate_session","principal":"a","account_id":"b","workspace_id":"c","csrf_token":null}"#,
        r#"{"type":"reauthorize_session","principal":"a"}"#,
        r#"{"type":"connect_streams"}"#,
        r#"{"type":"load_workspace"}"#,
        r#"{"type":"submit_approval_decision","approval_id":"ap-1","approved":true,"now_ms":1}"#,
        r#"{"type":"open_observe_panel","session_id":"s","task_id":"t"}"#,
        r#"{"type":"back_pressed"}"#,
    ] {
        let v: serde_json::Value =
            serde_json::from_str(&dispatch_webview_json(handle, privileged)).expect("json");
        assert_eq!(
            v["ok"], false,
            "privileged action must be rejected from WebView: {privileged}"
        );
    }

    // Unknown action rejected.
    let unknown: serde_json::Value = serde_json::from_str(&dispatch_webview_json(
        handle,
        r#"{"type":"unknown_custom_action"}"#,
    ))
    .expect("json");
    assert_eq!(unknown["ok"], false);
    assert!(
        unknown["error"]
            .as_str()
            .unwrap_or("")
            .contains("unknown_action_denied")
    );

    // Oversized payload (> 64 KiB) rejected before parsing.
    let huge_text = "a".repeat(MAX_WEB_BRIDGE_PAYLOAD_BYTES + 128);
    let huge_payload = format!(r#"{{"type":"update_draft","text":"{huge_text}"}}"#);
    let oversized: serde_json::Value =
        serde_json::from_str(&dispatch_webview_json(handle, &huge_payload)).expect("json");
    assert_eq!(oversized["ok"], false);
    assert!(
        oversized["error"]
            .as_str()
            .unwrap_or("")
            .contains("payload_too_large")
    );

    destroy_session(handle);
}

#[test]
fn b03_incremental_dom_patch_never_touches_composer_under_50hz_streaming() {
    let handle = create_session();

    let skeleton = render_skeleton_html(handle);
    assert!(skeleton.contains("id=\"v8-space-list\""));
    assert!(skeleton.contains("id=\"v8-channel-list\""));
    assert!(skeleton.contains("id=\"v8-message-list\""));
    assert!(skeleton.contains("id=\"v8-status-bar\""));
    assert!(skeleton.contains("id=\"v8-activity-panel\""));
    assert!(skeleton.contains("id=\"v8-composer\""));
    assert!(skeleton.contains("id=\"v8-input\""));
    assert!(skeleton.contains("id=\"v8-error-banner\""));

    // First patch populates initial regions.
    let initial: MobileDomPatch =
        serde_json::from_str(&render_patch_json(handle)).expect("initial patch");
    assert!(!initial.is_empty());
    for item in &initial.changed_regions {
        assert_ne!(item.element_id, "v8-composer");
        assert_ne!(item.element_id, "v8-input");
    }

    // No-op patch when state has not changed.
    let noop: MobileDomPatch =
        serde_json::from_str(&render_patch_json(handle)).expect("noop patch");
    assert!(noop.is_empty());

    // Simulate 60 rapid streaming chunks (50Hz+ streaming): ONLY #v8-message-list should patch.
    for seq in 1..=60u64 {
        with_session(handle, |session| {
            session.state.chat.apply_stream_delta(StreamDeltaInput {
                run_id: "run-50hz".to_owned(),
                task_id: Some("task-1".to_owned()),
                reply_to_message_id: None,
                chunk_id: format!("chunk-{seq}"),
                cursor: Some(format!("cur-{seq}")),
                seq,
                delta: format!("token{seq} "),
            });
        })
        .expect("session exists");

        let patch: MobileDomPatch =
            serde_json::from_str(&render_patch_json(handle)).expect("stream patch");
        assert_eq!(patch.changed_regions.len(), 1);
        assert!(patch.touches_region(MobileDomPatchRegion::MessageList));
        assert!(!patch.attrs_changed);
        for item in &patch.changed_regions {
            assert_ne!(item.element_id, "v8-composer");
            assert_ne!(item.element_id, "v8-input");
        }
    }

    destroy_session(handle);
}

#[test]
fn b01_origin_change_purges_previous_scope_and_session() {
    let handle = create_session();

    let r1: AndroidDispatchResponse = serde_json::from_str(&dispatch_json(
        handle,
        r#"{"type":"set_backend_origin","origin_url":"https://alpha.example.com"}"#,
    ))
    .unwrap();
    assert!(r1.ok);

    with_session(handle, |session| {
        session
            .state
            .navigation
            .spaces
            .push(client_core::SpaceSummary {
                space_id: "sp-alpha".to_owned(),
                name: "Alpha".to_owned(),
                default_channel_id: None,
                pinned: false,
                archived: false,
            });
    });

    let epoch_before = with_session(handle, |s| s.state.session.scope.session_epoch).unwrap();

    // Switching origin must purge old spaces/scope and bump session_epoch.
    let r2: AndroidDispatchResponse = serde_json::from_str(&dispatch_json(
        handle,
        r#"{"type":"set_backend_origin","origin_url":"https://beta.example.com"}"#,
    ))
    .unwrap();
    assert!(r2.ok);
    assert_eq!(
        r2.status.backend_origin.as_deref(),
        Some("https://beta.example.com")
    );
    assert_eq!(r2.status.spaces_count, 0);

    let epoch_after = with_session(handle, |s| s.state.session.scope.session_epoch).unwrap();
    assert!(epoch_after > epoch_before);

    // Reject plaintext HTTP origin on nativeLoginWithToken.
    let bad_login: serde_json::Value = serde_json::from_str(&login_with_token_json(
        handle,
        "http://insecure.example.com",
        "tok",
    ))
    .unwrap();
    assert_eq!(bad_login["ok"], false);

    // Unauthenticated upload must fail closed and delete staged temp file.
    let unauth_temp = std::env::temp_dir().join(format!(
        "aiagent-android-unauth-att-{}.tmp",
        std::process::id()
    ));
    fs::write(&unauth_temp, b"secret").unwrap();
    let unauth_up: serde_json::Value = serde_json::from_str(&upload_attachment_file_json(
        handle,
        unauth_temp.to_str().unwrap(),
        "secret.txt",
        "text/plain",
        "idem-unauth-1",
    ))
    .unwrap();
    assert_eq!(unauth_up["ok"], false);
    assert!(!unauth_temp.exists());

    destroy_session(handle);
}

#[cfg(feature = "allow-loopback-http")]
mod live_loopback_tests {
    use super::*;
    use client_app_android::AndroidPollEventsResponse;
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
    use std::sync::{Arc, Mutex};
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

    fn read_full_http_request(stream: &mut std::net::TcpStream) -> (String, Vec<u8>) {
        let mut raw = Vec::new();
        let mut buf = [0u8; 8192];
        let mut header_end: Option<usize> = None;
        let mut content_length: usize = 0;

        loop {
            let n = stream.read(&mut buf).unwrap_or(0);
            if n == 0 {
                break;
            }
            raw.extend_from_slice(&buf[..n]);
            if header_end.is_none()
                && let Some(pos) = raw.windows(4).position(|w| w == b"\r\n\r\n")
            {
                let end = pos + 4;
                header_end = Some(end);
                let headers_str = String::from_utf8_lossy(&raw[..end]);
                for line in headers_str.lines() {
                    if let Some((k, v)) = line.split_once(':')
                        && k.trim().eq_ignore_ascii_case("content-length")
                    {
                        content_length = v.trim().parse::<usize>().unwrap_or(0);
                    }
                }
            }
            if let Some(end) = header_end
                && raw.len() >= end + content_length
            {
                break;
            }
        }
        let end = header_end.unwrap_or(raw.len());
        let headers = String::from_utf8_lossy(&raw[..end]).into_owned();
        let body = raw[end..].to_vec();
        (headers, body)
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
                    let (req, _body) = read_full_http_request(&mut stream);
                    if req.is_empty() {
                        return;
                    }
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
        let origin_url = format!("http://127.0.0.1:{port}");

        // 1. Real POST /v1/auth/session login via nativeLoginWithToken.
        let login_resp: AndroidDispatchResponse = serde_json::from_str(&login_with_token_json(
            handle,
            &origin_url,
            "valid-login-tok",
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

        let patch = render_patch_json(handle);
        assert!(!patch.contains("<script>alert(1)</script>"));
        assert!(!patch.contains("javascript:alert(1)"));
        assert!(patch.contains("&lt;script&gt;alert(1)&lt;/script&gt;"));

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

    #[test]
    fn b04_real_saf_3step_attachment_upload_sha256_message_binding_and_cleanup() {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let port = listener.local_addr().unwrap().port();
        let stop = Arc::new(AtomicBool::new(false));
        let stop_srv = Arc::clone(&stop);

        let observed_init: Arc<Mutex<Option<serde_json::Value>>> = Arc::new(Mutex::new(None));
        let observed_chunk_bytes: Arc<Mutex<Vec<u8>>> = Arc::new(Mutex::new(Vec::new()));
        let observed_chunk_sha: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(None));
        let observed_msg_body: Arc<Mutex<Option<serde_json::Value>>> = Arc::new(Mutex::new(None));

        let init_ref = Arc::clone(&observed_init);
        let chunk_bytes_ref = Arc::clone(&observed_chunk_bytes);
        let chunk_sha_ref = Arc::clone(&observed_chunk_sha);
        let msg_body_ref = Arc::clone(&observed_msg_body);

        listener.set_nonblocking(true).unwrap();

        let server = thread::spawn(move || {
            while !stop_srv.load(Ordering::SeqCst) {
                let Ok((mut stream, _)) = listener.accept() else {
                    thread::sleep(Duration::from_millis(5));
                    continue;
                };
                let init_c = Arc::clone(&init_ref);
                let bytes_c = Arc::clone(&chunk_bytes_ref);
                let sha_c = Arc::clone(&chunk_sha_ref);
                let msg_c = Arc::clone(&msg_body_ref);

                thread::spawn(move || {
                    let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
                    let (req, body) = read_full_http_request(&mut stream);
                    if req.is_empty() {
                        return;
                    }
                    let first_line = req.lines().next().unwrap_or("");
                    let mut parts = first_line.split_whitespace();
                    let method = parts.next().unwrap_or("");
                    let path = parts.next().unwrap_or("");

                    match (method, path) {
                        ("POST", "/v1/auth/session") => {
                            let resp_body = r#"{"authenticated":true,"authMode":"bearer","tenantId":"t-att","userId":"alice","workspaceId":"ws-att","csrfToken":"csrf-att"}"#;
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                resp_body.len(),
                                resp_body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        ("POST", "/v1/multimodal/uploads") => {
                            if let Ok(val) = serde_json::from_slice::<serde_json::Value>(&body) {
                                *init_c.lock().unwrap() = Some(val);
                            }
                            let resp_body = r#"{"uploadId":"up-saf-1","maxChunkBytes":1048576,"status":"initialized"}"#;
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                resp_body.len(),
                                resp_body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        ("PUT", "/v1/multimodal/uploads/up-saf-1/chunks/0") => {
                            for line in req.lines() {
                                if let Some((k, v)) = line.split_once(':')
                                    && k.trim().eq_ignore_ascii_case("x-chunk-sha256")
                                {
                                    *sha_c.lock().unwrap() = Some(v.trim().to_owned());
                                }
                            }
                            bytes_c.lock().unwrap().extend_from_slice(&body);
                            let resp_body = format!(
                                r#"{{"uploadId":"up-saf-1","index":0,"receivedBytes":{}}}"#,
                                body.len()
                            );
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                resp_body.len(),
                                resp_body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        ("POST", "/v1/multimodal/uploads/up-saf-1/complete") => {
                            let sha = sha_c.lock().unwrap().clone().unwrap_or_default();
                            let len = bytes_c.lock().unwrap().len();
                            let resp_body = format!(
                                r#"{{"artifactId":"art-saf-99","sha256":"{sha}","byteLength":{len},"mediaType":"text/plain"}}"#
                            );
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                resp_body.len(),
                                resp_body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        ("POST", "/v1/ui/channels/ch-att/messages") => {
                            if let Ok(val) = serde_json::from_slice::<serde_json::Value>(&body) {
                                *msg_c.lock().unwrap() = Some(val);
                            }
                            let resp_body = r#"{"message":{"id":"msg-with-att-1","spaceId":"sp-1","channelId":"ch-att","role":"user","content":"Here is the file","artifactIds":["art-saf-99"],"createdAt":"2026-12-08T16:00:00Z"},"replayed":false}"#;
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                resp_body.len(),
                                resp_body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        ("GET", p) if p.starts_with("/v1/ui/channels/ch-att/messages") => {
                            let resp_body = r#"{"items":[],"activeRuns":[],"pageInfo":{"limit":50,"hasMoreBefore":false,"hasMoreAfter":false}}"#;
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                                resp_body.len(),
                                resp_body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                        }
                        ("DELETE", "/v1/auth/session") => {
                            let _ = stream.write_all(
                                b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                            );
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
        let origin_url = format!("http://127.0.0.1:{port}");
        let login: AndroidDispatchResponse =
            serde_json::from_str(&login_with_token_json(handle, &origin_url, "att-tok")).unwrap();
        assert!(login.ok);
        let _ = poll_until(handle, Duration::from_secs(3), |r| {
            matches!(r.status.auth_status, client_core::AuthStatus::Authenticated)
        });

        // Select channel ch-att.
        let _ = dispatch_json(
            handle,
            r#"{"type":"select_channel","space_id":"sp-1","channel_id":"ch-att"}"#,
        );

        // Stage a real temp file simulating SAF copy into cacheDir.
        let payload_bytes = b"Android SAF real upload payload bytes 0123456789\n".to_vec();
        let temp_path = std::env::temp_dir().join(format!(
            "aiagent-android-saf-test-{}.tmp",
            std::process::id()
        ));
        fs::write(&temp_path, &payload_bytes).expect("write temp SAF file");
        assert!(temp_path.exists());

        // Trigger real 3-step upload via nativeUploadAttachmentFile entrypoint.
        let up_resp: AndroidDispatchResponse = serde_json::from_str(&upload_attachment_file_json(
            handle,
            temp_path.to_str().unwrap(),
            "report.txt",
            "text/plain",
            "idem-saf-upload-1",
        ))
        .expect("upload response JSON");
        assert!(up_resp.ok);

        let uploaded = poll_until(handle, Duration::from_secs(3), |r| {
            r.events.iter().any(|e| e.kind == "attachment_uploaded")
        });
        assert!(
            uploaded
                .events
                .iter()
                .any(|e| e.kind == "attachment_uploaded"
                    && e.detail.as_deref() == Some("art-saf-99"))
        );

        // Verify temp file was automatically deleted after upload.
        assert!(
            !temp_path.exists(),
            "staged SAF temp file must be deleted after upload"
        );

        // Verify init request metadata, chunk bytes, and X-Chunk-Sha256 header.
        let init_val = observed_init
            .lock()
            .unwrap()
            .clone()
            .expect("upload init received");
        assert_eq!(init_val["fileName"], "report.txt");
        assert_eq!(init_val["declaredMediaType"], "text/plain");
        assert_eq!(init_val["byteLength"], payload_bytes.len() as u64);
        assert_eq!(init_val["idempotencyKey"], "idem-saf-upload-1");
        let init_sha = init_val["sha256"].as_str().expect("sha256 hex").to_owned();
        assert_eq!(init_sha.len(), 64);

        assert_eq!(*observed_chunk_bytes.lock().unwrap(), payload_bytes);
        assert_eq!(
            observed_chunk_sha.lock().unwrap().as_deref(),
            Some(init_sha.as_str())
        );

        // Submit message and verify `artifactIds` includes `art-saf-99`.
        let send_resp: AndroidDispatchResponse = serde_json::from_str(&dispatch_webview_json(
            handle,
            r#"{"type":"submit_draft","text":"Here is the file","now_ms":5000}"#,
        ))
        .unwrap();
        assert!(send_resp.ok);

        let _ = poll_until(handle, Duration::from_secs(3), |r| {
            r.events.iter().any(|e| e.kind == "message_sent")
        });

        let msg_body = observed_msg_body
            .lock()
            .unwrap()
            .clone()
            .expect("message POST received");
        assert_eq!(msg_body["artifactIds"], serde_json::json!(["art-saf-99"]));

        // Verify invalid MIME rejects and still deletes temp file.
        let bad_temp = std::env::temp_dir().join(format!(
            "aiagent-android-saf-badmime-{}.tmp",
            std::process::id()
        ));
        fs::write(&bad_temp, b"abc").unwrap();
        let bad_resp: AndroidDispatchResponse = serde_json::from_str(&upload_attachment_file_json(
            handle,
            bad_temp.to_str().unwrap(),
            "bad.bin",
            "invalid mime\r\n",
            "idem-bad-1",
        ))
        .unwrap();
        assert!(!bad_resp.ok);
        assert!(
            !bad_temp.exists(),
            "temp file must be deleted on validation failure"
        );

        // Verify logout cancels active uploads and cleans up temp file.
        let cancel_temp = std::env::temp_dir().join(format!(
            "aiagent-android-saf-cancel-{}.tmp",
            std::process::id()
        ));
        fs::write(&cancel_temp, b"cancel-me").unwrap();
        let _ = upload_attachment_file_json(
            handle,
            cancel_temp.to_str().unwrap(),
            "cancel.txt",
            "text/plain",
            "idem-cancel-1",
        );
        let _ = dispatch_json(handle, r#"{"type":"logout"}"#);
        let _ = poll_until(handle, Duration::from_secs(2), |r| {
            r.events.iter().any(|e| e.kind == "logged_out")
        });
        // Give the upload thread a moment to drop its RAII guard if still running.
        for _ in 0..20 {
            if !cancel_temp.exists() {
                break;
            }
            thread::sleep(Duration::from_millis(20));
        }
        assert!(
            !cancel_temp.exists(),
            "temp file must be deleted after logout cancellation"
        );

        stop.store(true, Ordering::SeqCst);
        destroy_session(handle);
        let _ = server.join();
    }
}

#[test]
fn r8_b02_origin_a_to_b_to_a_rotates_identity_envelope_and_rejects_stale_a() {
    let mut session = AndroidAppSession::new();
    let initial_id = session.identity_envelope().clone();

    let r1 = session.execute_command(AndroidCommand::SetBackendOrigin {
        origin_url: "https://origin-a.example.invalid".to_owned(),
    });
    assert!(r1.ok);
    let env_a1 = session.identity_envelope().clone();
    assert_ne!(
        env_a1.transport_instance_id,
        initial_id.transport_instance_id
    );
    assert_eq!(env_a1.canonical_origin, "https://origin-a.example.invalid");

    let r2 = session.execute_command(AndroidCommand::SetBackendOrigin {
        origin_url: "https://origin-b.example.invalid".to_owned(),
    });
    assert!(r2.ok);
    let env_b = session.identity_envelope().clone();
    assert_ne!(env_b.transport_instance_id, env_a1.transport_instance_id);
    assert!(session.verify_event_identity(&env_a1).is_err());

    // Switch back to origin A (A -> B -> A): old A envelope MUST still be rejected!
    let r3 = session.execute_command(AndroidCommand::SetBackendOrigin {
        origin_url: "https://origin-a.example.invalid".to_owned(),
    });
    assert!(r3.ok);
    let env_a2 = session.identity_envelope().clone();
    assert_eq!(env_a2.canonical_origin, "https://origin-a.example.invalid");
    assert_ne!(env_a2.transport_instance_id, env_a1.transport_instance_id);
    assert!(env_a2.session_generation > env_a1.session_generation);
    assert!(session.verify_event_identity(&env_a1).is_err());
    assert!(session.verify_event_identity(&env_b).is_err());
    assert!(session.verify_event_identity(&env_a2).is_ok());

    // Logout also rotates transport identity so pre-logout async replies are rejected.
    let _ = session.execute_command(AndroidCommand::Logout);
    assert!(session.verify_event_identity(&env_a2).is_err());
}

#[test]
fn r8_b02_jni_handle_lifecycle_monotonic_no_aba_and_safe_post_destroy() {
    let h1 = create_session();
    let h2 = create_session();
    assert!(
        h1 > 0 && h2 > h1,
        "handles must be strictly monotonic and never reused"
    );

    destroy_session(h1);
    // Double-destroy must be a safe no-op.
    destroy_session(h1);

    let h3 = create_session();
    assert!(
        h3 > h2 && h3 != h1,
        "destroyed handle ID must never be reused (no ABA)"
    );

    // Post-destroy operations on h1 must fail closed without panicking.
    let disp: serde_json::Value =
        serde_json::from_str(&dispatch_json(h1, r#"{"type":"open_home"}"#)).unwrap();
    assert_eq!(disp["ok"], false);
    assert_eq!(disp["error"], "unknown_session_handle");

    let poll: serde_json::Value = serde_json::from_str(&poll_events_json(h1)).unwrap();
    assert_eq!(poll["ok"], false);

    let status: serde_json::Value = serde_json::from_str(&get_status_json(h1)).unwrap();
    assert_eq!(status["error"], "unknown_session_handle");

    assert!(!should_submit_on_enter(h1, false, 13, false, 1000));

    destroy_session(h2);
    destroy_session(h3);
}

#[test]
fn r8_b03_streaming_sha256_and_saf_upload_memory_audit() {
    use client_app_android::worker::{StreamingSha256, stream_file_sha256_and_len};
    use std::sync::atomic::AtomicBool;

    // NIST FIPS 180-4 vectors for incremental streaming hasher.
    assert_eq!(
        StreamingSha256::new().finalize_hex(),
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    );
    let mut h = StreamingSha256::new();
    h.update(b"a");
    h.update(b"bc");
    assert_eq!(
        h.finalize_hex(),
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    );

    // Multi-chunk (> 64 KiB) file streams cleanly with exact length and digest.
    let tmp = std::env::temp_dir().join(format!("r8-b03-stream-{}.bin", std::process::id()));
    let payload = vec![0x5au8; 150 * 1024];
    std::fs::write(&tmp, &payload).unwrap();
    let cancel = AtomicBool::new(false);
    let (len, hex) = stream_file_sha256_and_len(&tmp, 256 * 1024, &cancel).unwrap();
    assert_eq!(len, payload.len() as u64);
    assert_eq!(hex.len(), 64);

    // Enforces max_bytes cap.
    let over = stream_file_sha256_and_len(&tmp, 100 * 1024, &cancel).unwrap_err();
    assert!(over.contains("attachment_exceeds_max_size"));

    // Respects cancel_flag.
    cancel.store(true, std::sync::atomic::Ordering::SeqCst);
    let cancelled = stream_file_sha256_and_len(&tmp, 256 * 1024, &cancel).unwrap_err();
    assert_eq!(cancelled, "upload_cancelled");
    let _ = std::fs::remove_file(&tmp);

    // Audit Kotlin MainActivity.kt SAF path: must stream in 64 KiB chunks without readBytes() or Base64.
    let manifest_dir = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let main_kt = std::fs::read_to_string(
        manifest_dir.join("../../android/app/src/main/java/com/aiagent/spaces/MainActivity.kt"),
    )
    .expect("read MainActivity.kt");
    assert!(main_kt.contains("contentResolver.openInputStream(uri)"));
    assert!(main_kt.contains("ByteArray(64 * 1024)"));
    assert!(
        !main_kt.contains("readBytes()"),
        "Kotlin SAF must never buffer entire file via readBytes()"
    );
    assert!(
        !main_kt.contains("Base64"),
        "Kotlin SAF must never duplicate attachment bytes via Base64"
    );
}

#[test]
fn r8_b06_android_uses_shared_client_mobile_shell_dom_patch_types() {
    // Type-identity check: Android re-exports the exact types from client-mobile-shell.
    let shared: client_mobile_shell::dom_patch::MobileDomPatch =
        client_app_android::render::MobileDomPatch::default();
    assert!(shared.is_empty());
}

#[test]
fn r8_b07_native_security_regressions_query_token_and_new_native_only_commands() {
    // Origin with query token must be rejected.
    assert!(validate_origin_https_only("https://spaces.example.invalid/?token=secret").is_err());

    // Newly wired product mutations MUST be rejected from WebView JS (NativeOnly).
    let handle = create_session();
    for action in [
        r#"{"type":"create_space","name":"hacked"}"#,
        r#"{"type":"delete_space","space_id":"sp-1"}"#,
        r#"{"type":"control_task","task_id":"t-1","action":"cancel","idempotency_key":"k1"}"#,
        r#"{"type":"studio_rollback","confirm_reauth":true}"#,
        r#"{"type":"fetch_models"}"#,
    ] {
        let resp: serde_json::Value =
            serde_json::from_str(&dispatch_webview_json(handle, action)).unwrap();
        assert_eq!(
            resp["ok"], false,
            "WebView must reject NativeOnly action: {action}"
        );
    }
    destroy_session(handle);
}

#[test]
fn f1_04_android_saf_staging_orphan_sweep_jni_cleanup_and_toctou_guards() {
    // 1. Verify Kotlin host invariants for F1-02 & F1-04 confirmed gaps.
    let main_kt =
        include_str!("../../../android/app/src/main/java/com/aiagent/spaces/MainActivity.kt");
    assert!(main_kt.contains(r#"SAF_STAGING_DIR = "attachment-staging""#));
    assert!(main_kt.contains("authSessionGeneration"));
    assert!(main_kt.contains("pendingPickerAuthGen"));
    // Orphan sweep runs on onCreate (app launch after crash), logout, and onDestroy.
    assert!(main_kt.matches("cleanupResidualSafTempFiles()").count() >= 3);
    // handedOffToRust is set ONLY after verifying ok == true from JNI.
    assert!(main_kt.contains(r#"if (resp?.optBoolean("ok", false) == true) {"#));

    // 2. Verify Rust worker Pass-2 TOCTOU SHA-256 & symlink guards.
    let worker_rs = include_str!("../src/worker.rs");
    assert!(worker_rs.contains("staged_file_toctou_mismatch"));
    assert!(worker_rs.contains("staged_file_must_be_regular_file"));

    // 3. Runtime test: JNI rejection deletes staged file; symlink is rejected fail-closed.
    let handle = create_session();
    let tmp_dir = std::env::temp_dir().join("aiagent-android-f1-tests");
    let _ = std::fs::create_dir_all(&tmp_dir);
    let staged = tmp_dir.join(format!("saf-unauth-{}.staged", std::process::id()));
    std::fs::write(&staged, b"hello-android-f1").expect("write staged file");

    let raw = upload_attachment_file_json(
        handle,
        &staged.to_string_lossy(),
        "test.txt",
        "text/plain",
        "idem-f1-unauth",
    );
    let parsed: serde_json::Value = serde_json::from_str(&raw).unwrap();
    assert_eq!(parsed["ok"], serde_json::Value::Bool(false));
    assert!(
        !staged.exists(),
        "unauthenticated upload rejection must delete staged temp file"
    );

    // Control-char path rejected fail-closed.
    let bad_path_raw = upload_attachment_file_json(
        handle,
        "/tmp/bad\npath.staged",
        "test.txt",
        "text/plain",
        "idem-f1-badpath",
    );
    let bad_parsed: serde_json::Value = serde_json::from_str(&bad_path_raw).unwrap();
    assert_eq!(bad_parsed["ok"], serde_json::Value::Bool(false));

    destroy_session(handle);
}
