use client_app_android::{
    AndroidAppSession, AndroidCommand, AndroidDispatchResponse, AndroidLifecycleReport,
    AndroidStatusSnapshot, MIN_TOUCH_TARGET_DP, create_session, destroy_session, dispatch_json,
    get_status_json, on_lifecycle_background, on_lifecycle_resume, render_shell_html,
    should_submit_on_enter, validate_origin_https_only, with_session,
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
fn background_disconnects_streams_and_wipes_observe_frame_and_resume_requires_reauth() {
    let handle = create_session();

    // Authenticate and connect streams.
    let auth_resp: AndroidDispatchResponse = serde_json::from_str(&dispatch_json(
        handle,
        r#"{"type":"authenticate_session","principal":"alice","account_id":"acc-1","workspace_id":"ws-1","csrf_token":"csrf-123"}"#,
    ))
    .expect("auth response");
    assert!(auth_resp.ok);
    assert!(!auth_resp.status.requires_reauth);

    // Explicitly simulate an active Observe frame in a test session to prove immediate wipe on background.
    with_session(handle, |s| {
        s.state.browser_observe.production_hard_off = false;
        s.state.browser_observe.bind_scope(
            "task-obs-1".to_owned(),
            "sess-obs-1".to_owned(),
            "sub-obs-1".to_owned(),
            1,
        );
        let meta = ObserveFrameMeta {
            session_id: "sess-obs-1".to_owned(),
            subscription_id: "sub-obs-1".to_owned(),
            tab_id: "tab-1".to_owned(),
            frame_seq: 1,
            captured_at: "2026-12-08T13:30:00Z".to_owned(),
            width: 1280,
            height: 720,
            mime_type: "image/webp".to_owned(),
            session_generation: 1,
            page_generation: 1,
            safe_origin: Some("https://example.com".to_owned()),
        };
        s.state
            .browser_observe
            .ingest_frame("task-obs-1", 1, meta, vec![0xDE, 0xAD, 0xBE, 0xEF])
            .expect("frame ingested when hard_off is disabled for test");
        assert!(s.state.browser_observe.has_frame());
    })
    .expect("session exists");

    let connect_resp: AndroidDispatchResponse =
        serde_json::from_str(&dispatch_json(handle, r#"{"type":"connect_streams"}"#))
            .expect("connect response");
    assert!(connect_resp.ok);
    assert!(connect_resp.status.sse_connected);
    assert!(connect_resp.status.observe_ws_connected);

    // Background transition must disconnect SSE & Observe WS and immediately wipe Observe frame bytes.
    let bg_report: AndroidLifecycleReport =
        serde_json::from_str(&on_lifecycle_background(handle)).expect("background report");
    assert_eq!(bg_report.phase, "background");
    assert!(!bg_report.sse_connected);
    assert!(!bg_report.observe_ws_connected);
    assert!(bg_report.observe_frame_wiped);
    assert!(!bg_report.observe_has_frame);
    assert_eq!(bg_report.observe_freshness, ObserveFreshness::Disconnected);

    with_session(handle, |s| {
        assert!(s.state.browser_observe.frame_bytes().is_empty());
        assert!(!s.state.browser_observe.has_frame());
    });

    // Resume transition must require session re-authorization and block stream reconnection until re-authorized.
    let resume_report: AndroidLifecycleReport =
        serde_json::from_str(&on_lifecycle_resume(handle)).expect("resume report");
    assert_eq!(resume_report.phase, "resume");
    assert!(resume_report.requires_reauth);
    assert!(!resume_report.sse_connected);
    assert!(!resume_report.observe_ws_connected);

    let html_after_resume = render_shell_html(handle);
    assert!(html_after_resume.contains("data-requires-reauth=\"true\""));
    assert!(html_after_resume.contains("data-reauth-required=\"true\""));

    let blocked_connect: AndroidDispatchResponse =
        serde_json::from_str(&dispatch_json(handle, r#"{"type":"connect_streams"}"#))
            .expect("blocked connect response");
    assert!(!blocked_connect.ok);
    assert!(
        blocked_connect
            .error
            .as_deref()
            .unwrap_or("")
            .contains("re-authorization")
    );

    // After explicit re-authorization, SSE can reconnect.
    let reauth_resp: AndroidDispatchResponse = serde_json::from_str(&dispatch_json(
        handle,
        r#"{"type":"reauthorize_session","principal":"alice"}"#,
    ))
    .expect("reauth response");
    assert!(reauth_resp.ok);
    assert!(!reauth_resp.status.requires_reauth);

    let reconnected: AndroidDispatchResponse =
        serde_json::from_str(&dispatch_json(handle, r#"{"type":"connect_streams"}"#))
            .expect("reconnect response");
    assert!(reconnected.ok);
    assert!(reconnected.status.sse_connected);

    destroy_session(handle);
}

#[test]
fn observe_defaults_to_production_hard_off() {
    let mut session = AndroidAppSession::new();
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
        .ingest_frame("task-1", 1, meta, vec![1, 2, 3]);
    assert_eq!(res, Err(ObserveRejectReason::ProductionHardOff));
    assert!(!session.state.browser_observe.has_frame());

    // Connecting streams while observe is hard-off connects SSE but keeps Observe WS off.
    let resp = session.execute_command(AndroidCommand::ConnectStreams);
    assert!(resp.ok);
    assert!(resp.status.sse_connected);
    assert!(!resp.status.observe_ws_connected);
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

    // Active composition blocks Enter submit.
    assert!(!should_submit_on_enter(handle, true, 13, false, 1_000));
    // IME process keyCode 229 blocks Enter submit.
    assert!(!should_submit_on_enter(handle, false, 229, false, 1_000));
    // Shift+Enter inserts newline instead of submitting.
    assert!(!should_submit_on_enter(handle, false, 13, true, 1_000));

    // Composition end grace window blocks immediate Enter.
    let _ = dispatch_json(handle, r#"{"type":"composition_start"}"#);
    assert!(!should_submit_on_enter(handle, false, 13, false, 1_010));
    let _ = dispatch_json(handle, r#"{"type":"composition_end","now_ms":1020}"#);
    assert!(!should_submit_on_enter(handle, false, 13, false, 1_030));

    // Clean Enter after grace window submits.
    assert!(should_submit_on_enter(handle, false, 13, false, 1_500));

    destroy_session(handle);
}

#[test]
fn escapes_untrusted_markdown_and_validates_keystore_fail_closed_policy() {
    let handle = create_session();
    let _ = dispatch_json(
        handle,
        r#"{"type":"authenticate_session","principal":"bob","account_id":"acc-2","workspace_id":"ws-2","csrf_token":null}"#,
    );

    let submit_resp: AndroidDispatchResponse = serde_json::from_str(&dispatch_json(
        handle,
        r#"{"type":"submit_draft","text":"Hello <script>alert(1)</script> [click](javascript:alert(1))","now_ms":2000}"#,
    ))
    .expect("submit response");
    assert!(submit_resp.ok);
    assert_eq!(submit_resp.status.message_count, 1);

    let html = render_shell_html(handle);
    assert!(!html.contains("<script>alert(1)</script>"));
    assert!(!html.contains("javascript:alert(1)"));
    assert!(html.contains("&lt;script&gt;alert(1)&lt;/script&gt;"));

    // Verify Keystore policy requires backup exclusion and fails closed when unattached.
    let status: AndroidStatusSnapshot =
        serde_json::from_str(&get_status_json(handle)).expect("status JSON");
    assert!(status.keystore_backup_excluded);
    assert!(status.https_only_enforced);

    let session = AndroidAppSession::new();
    let adapter = session.unattached_keystore_adapter();
    assert!(adapter.get("aiagent.session.bearer_token").is_err());

    destroy_session(handle);
}
