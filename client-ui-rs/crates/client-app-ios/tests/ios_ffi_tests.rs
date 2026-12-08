use client_app_ios::{
    IOS_APP_SCHEME, IOS_KEYCHAIN_ACCESSIBILITY, IosDispatchResponse, IosLifecycleReport,
    MIN_TOUCH_TARGET_PT, aiagent_ios_create_session, aiagent_ios_destroy_session,
    aiagent_ios_dispatch_json, aiagent_ios_free_string, aiagent_ios_on_background,
    aiagent_ios_on_resume, aiagent_ios_render_shell_html, is_allowed_webview_navigation,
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
        "http://127.0.0.1:8080",
        "ws://api.example.com",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https://user:pass@api.example.com",
        "https://api.example.com?token=secret",
        "",
    ];

    for bad in rejected {
        let c_url = CString::new(bad).expect("no interior NUL");
        // SAFETY: valid CString pointer.
        let handle = unsafe { aiagent_ios_create_session(c_url.as_ptr()) };
        assert!(
            handle.is_null(),
            "expected non-HTTPS or unsafe origin '{bad}' to be rejected"
        );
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

    // Seed spaces and channels, then select a space (which opens the left channel drawer).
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

    // Selecting a channel closes the drawer while keeping left vertical Space rail.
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

    // Verify rendered HTML enforces left vertical rail, left drawer, >= 44px touch targets,
    // strict CSP, safe-area insets, and zero React references.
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
fn observe_is_hard_off_by_default_and_background_wipes_frame_and_requires_reauth_on_resume() {
    let url = CString::new("https://spaces.aiagent.example").unwrap();
    let handle = unsafe { aiagent_ios_create_session(url.as_ptr()) };
    assert!(!handle.is_null());

    // 1. Default state: Observe is hard-off; attempting to connect Observe WS fails closed.
    let try_connect = CString::new(
        r#"{"type":"connect_streams","connect_sse":true,"connect_observe_ws":true}"#,
    )
    .unwrap();
    let conn_resp: IosDispatchResponse = serde_json::from_str(&unsafe {
        take_c_string(aiagent_ios_dispatch_json(handle, try_connect.as_ptr()))
    })
    .unwrap();
    assert!(!conn_resp.ok);
    assert!(conn_resp.state.sse_connected);
    assert!(!conn_resp.state.observe_ws_connected);
    assert!(
        conn_resp
            .state
            .security_invariants
            .observe_production_hard_off
    );

    // 2. Enable dev override for Observe, connect WS, and ingest a frame.
    let enable_obs = CString::new(
        r#"{"type":"enable_observe_dev_override","task_id":"task-1","session_id":"sess-1","subscription_id":"sub-1","revocation_epoch":1}"#,
    )
    .unwrap();
    let _ = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, enable_obs.as_ptr())) };

    let conn_ok: IosDispatchResponse = serde_json::from_str(&unsafe {
        take_c_string(aiagent_ios_dispatch_json(handle, try_connect.as_ptr()))
    })
    .unwrap();
    assert!(conn_ok.ok);
    assert!(conn_ok.state.sse_connected);
    assert!(conn_ok.state.observe_ws_connected);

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

    // 4. Resume transition MUST require re-authorization and keep streams disconnected fail-closed.
    let resume_report: IosLifecycleReport =
        serde_json::from_str(&unsafe { take_c_string(aiagent_ios_on_resume(handle)) }).unwrap();
    assert_eq!(resume_report.event, "resume");
    assert!(resume_report.reauth_required);
    assert!(!resume_report.sse_connected);
    assert!(!resume_report.observe_ws_connected);
    assert!(resume_report.observe_frame_wiped);

    // Attempting to reconnect streams before reauth must fail closed.
    let blocked_conn: IosDispatchResponse = serde_json::from_str(&unsafe {
        take_c_string(aiagent_ios_dispatch_json(handle, try_connect.as_ptr()))
    })
    .unwrap();
    assert!(!blocked_conn.ok);
    assert!(!blocked_conn.state.sse_connected);
    assert!(!blocked_conn.state.observe_ws_connected);

    // HTML shell should display re-authorization alert banner while reauth_required is true.
    let html_reauth = unsafe { take_c_string(aiagent_ios_render_shell_html(handle)) };
    assert!(html_reauth.contains(r#"data-reauth-required="true""#));

    // Acknowledging reauth clears the gate and allows reconnecting SSE.
    let ack = CString::new(r#"{"type":"acknowledge_reauth"}"#).unwrap();
    let ack_resp: IosDispatchResponse = serde_json::from_str(&unsafe {
        take_c_string(aiagent_ios_dispatch_json(handle, ack.as_ptr()))
    })
    .unwrap();
    assert!(ack_resp.ok);
    assert!(!ack_resp.state.reauth_required);

    unsafe { aiagent_ios_destroy_session(handle) };
}

#[test]
fn japanese_ime_composition_and_custom_scheme_navigation_guard() {
    let url = CString::new("https://spaces.aiagent.example").unwrap();
    let handle = unsafe { aiagent_ios_create_session(url.as_ptr()) };
    assert!(!handle.is_null());

    // Start Japanese IME composition -> composing = true; submit during composition must be blocked.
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

    // End IME composition at t=1000ms.
    let end_ime = CString::new(r#"{"type":"ime_composition_end","now_ms":1000}"#).unwrap();
    let end_resp: IosDispatchResponse = serde_json::from_str(&unsafe {
        take_c_string(aiagent_ios_dispatch_json(handle, end_ime.as_ptr()))
    })
    .unwrap();
    assert!(!end_resp.state.ime_composing);

    // Custom scheme navigation guard: only aiagent-app:// is permitted.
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

    // Null pointer safety on destroy & free.
    unsafe {
        aiagent_ios_destroy_session(ptr::null_mut());
        aiagent_ios_free_string(ptr::null_mut());
        aiagent_ios_destroy_session(handle);
    }
}
