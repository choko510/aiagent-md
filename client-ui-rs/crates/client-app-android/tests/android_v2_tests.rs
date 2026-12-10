//! Android Platform 2.0 Customization, Protected CSS Invariant (R09 P1-02 & P1-10),
//! Bridge Contract, Reference Extensions, and Safe Mode tests.

use client_app_android::AndroidAppSession;
use client_app_android::bridge_contract::{
    BridgeActionPrivilege, lookup_action_contract, validate_customization_v2_bridge_json,
    validate_webview_bridge_json,
};
use client_app_android::render::{
    android_reference_extensions_state, render_android_customization_v2_html,
    render_android_theme_v2_cssom_json, render_skeleton_with_customization_v2,
};
use std::path::PathBuf;

#[test]
fn android_mobile_css_enforces_r09_p1_02_and_p1_10_protected_trusted_shell_bar() {
    let css_path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../android/app/src/main/assets/mobile.css");
    let css = std::fs::read_to_string(&css_path).expect("read Android mobile.css");

    // Extract the `.trusted-shell-bar { ... }` block
    let start = css
        .find(".trusted-shell-bar {")
        .expect("mobile.css must define .trusted-shell-bar");
    let rest = &css[start..];
    let end = rest.find('}').expect("closing brace for .trusted-shell-bar");
    let block = &rest[..=end];

    assert!(
        block.contains("--aiagent-protected-bg"),
        ".trusted-shell-bar must use immutable --aiagent-protected-bg: {block}"
    );
    assert!(
        block.contains("--aiagent-protected-fg"),
        ".trusted-shell-bar must use immutable --aiagent-protected-fg: {block}"
    );
    assert!(
        !block.contains("--v8-color-surface"),
        ".trusted-shell-bar must NEVER use --v8-color-surface (R09 P1-02): {block}"
    );

    // Theme v2 --aiagent-* custom properties are wired cleanly
    assert!(css.contains("--aiagent-background"));
    assert!(css.contains("--aiagent-foreground"));
    assert!(css.contains("--aiagent-surface"));
    assert!(css.contains("--aiagent-accent"));
    assert!(css.contains(".protected-recovery-bar"));
}

#[test]
fn android_renders_all_6_reference_extensions_theme_v2_and_safe_mode() {
    let session = AndroidAppSession::new();
    let mut v2_state = android_reference_extensions_state();

    let cssom_json = render_android_theme_v2_cssom_json(&v2_state);
    let cssom: serde_json::Value = serde_json::from_str(&cssom_json).expect("valid cssom json");
    assert_eq!(cssom["properties"]["--aiagent-min-touch-target"], "48px");
    assert_eq!(cssom["properties"]["--aiagent-protected-bg"], "#0B0F19");
    assert_eq!(cssom["properties"]["--aiagent-protected-fg"], "#FFFFFF");

    let full_html = render_skeleton_with_customization_v2(&session, &v2_state);
    assert!(!full_html.contains("id=\"rust-theme-v2-tokens\""), "inline <style id=rust-theme-v2-tokens> is forbidden (P1-3)");
    assert!(full_html.contains("data-theme-v2-cssom="), "Theme v2 tokens must be delivered via CSSOM JSON attribute");
    assert!(full_html.contains("id=\"v8-customization-v2-host\""));
    assert!(full_html.contains("data-platform=\"android\""));
    assert!(full_html.contains("id=\"v8-safe-mode-bar\""));
    assert!(full_html.contains("id=\"v8-studio-v2-sheet\""));
    assert!(full_html.contains("id=\"v8-extension-manager\""));

    for ext_id in [
        "ext.context-meter",
        "ext.cost-tracker",
        "ext.message-translator",
        "ext.quick-prompts",
        "ext.agent-progress",
        "ext.custom-home",
    ] {
        assert!(
            full_html.contains(&format!("data-extension-id=\"{ext_id}\"")),
            "Android skeleton missing reference extension {ext_id}"
        );
    }

    // Enter Safe Mode: extensions suppressed, recovery bar remains reachable
    v2_state.enter_safe_mode("Android crash recovery");
    let safe_html = render_android_customization_v2_html(&v2_state);
    assert!(safe_html.contains("data-safe-mode=\"true\""));
    assert!(safe_html.contains("Android crash recovery"));
    assert!(safe_html.contains("id=\"v8-slots-suppressed\""));
    assert!(safe_html.contains("data-action=\"restore_lkg_config\""));
}

#[test]
fn android_bridge_contract_registers_v2_actions_as_native_only_and_validates_payloads() {
    for action in [
        "apply_customization_v2",
        "render_extensions_v2",
        "enter_safe_mode_v2",
        "exit_safe_mode_v2",
        "studio_v2_generate",
        "studio_v2_patch",
        "studio_v2_rollback",
    ] {
        let contract = lookup_action_contract(action).expect("v2 bridge contract must exist");
        assert_eq!(contract.privilege, BridgeActionPrivilege::NativeOnly);

        // Must be denied if invoked directly from untrusted WebView JS
        let web_err =
            validate_webview_bridge_json(&format!(r#"{{"type":"{action}"}}"#)).unwrap_err();
        assert!(web_err.contains("privileged_action_denied_from_webview"));
    }

    // Valid native v2 payload passes strict validation
    let valid = r#"{"loadReferenceExtensions":true,"configRevision":7,"reducedMotion":true}"#;
    let parsed = validate_customization_v2_bridge_json(valid).expect("valid v2 payload");
    assert_eq!(parsed.config_revision, Some(7));
    assert_eq!(parsed.load_reference_extensions, Some(true));

    // Duplicate JSON keys rejected
    let dup = r#"{"configRevision":1,"configRevision":2}"#;
    assert!(validate_customization_v2_bridge_json(dup).is_err());

    // Protected slot rejected
    let spoof = r#"{"contributions":[{"extensionId":"ext.bad","displayName":"Bad","contributionId":"c1","slot":"trusted_shell.auth","title":"Auth","summary":"Spoof","requiresConfirmation":false,"priority":1,"enabled":true}]}"#;
    let err = validate_customization_v2_bridge_json(spoof).unwrap_err();
    assert!(err.contains("protected_slot_rejected"));
}

#[test]
fn android_live_session_wires_customization_v2_actions_and_skeleton_render() {
    use client_app_android::{
        create_session, destroy_session, dispatch_json, render_extensions_v2_html,
        render_skeleton_html,
    };

    let handle = create_session();
    // Apply reference extensions via native dispatch_json
    let apply_cmd = serde_json::json!({
        "type": "apply_customization_v2",
        "payload_json": serde_json::json!({
            "loadReferenceExtensions": true,
            "configRevision": 4
        }).to_string()
    })
    .to_string();
    let apply_resp: serde_json::Value =
        serde_json::from_str(&dispatch_json(handle, &apply_cmd)).expect("valid json");
    assert_eq!(apply_resp["ok"], true);

    // Live render_skeleton_html must mount customization_v2 with zero inline <style id="rust-theme-v2-tokens">
    let skel = render_skeleton_html(handle);
    assert!(skel.contains("data-theme-v2-cssom="));
    assert!(!skel.contains(r#"id="rust-theme-v2-tokens""#));
    assert!(skel.contains("ext.context-meter"));
    assert!(skel.contains("cui-surface cui-v2"));

    // Dispatch remaining 6 v2 commands
    for cmd in [
        r#"{"type":"render_extensions_v2"}"#,
        r#"{"type":"studio_v2_generate","prompt":"Add cost badge"}"#,
        r#"{"type":"studio_v2_patch","base_release_id":"rel-1","prompt":"Make compact"}"#,
        r#"{"type":"enter_safe_mode_v2","reason":"watchdog"}"#,
        r#"{"type":"exit_safe_mode_v2"}"#,
        r#"{"type":"studio_v2_rollback"}"#,
    ] {
        let resp: serde_json::Value =
            serde_json::from_str(&dispatch_json(handle, cmd)).expect("valid json");
        assert_eq!(resp["ok"], true, "command failed: {cmd} -> {resp}");
    }

    let ext_html = render_extensions_v2_html(handle);
    assert!(ext_html.contains("ext.cost-tracker"));
    destroy_session(handle);
}

#[test]
fn r10_04_android_html_applies_theme_v2_cssom_and_mounts_all_16_mobile_slot_anchors() {
    let html_path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../android/app/src/main/assets/spaces_v8_mobile.html");
    let html_asset = std::fs::read_to_string(&html_path).expect("read spaces_v8_mobile.html");

    // Automatic Theme v2 CSSOM applicator + protected token block (Reviewer B P2-2)
    assert!(html_asset.contains("window.aiagentApplyThemeV2Cssom"));
    assert!(html_asset.contains("applyInitialThemeV2Cssom"));
    assert!(html_asset.contains("--aiagent-protected-"));
    // Delegated v2 event routing to AndroidBridge.postCommand
    assert!(html_asset.contains("window.AndroidBridge"));
    assert!(html_asset.contains("bridge.postCommand"));
    assert!(html_asset.contains("data-v2-action"));
    assert!(html_asset.contains("data-v2-form"));

    // All 16 stable ADR-044 slots mounted at their real mobile UI anchors
    let session = AndroidAppSession::new();
    let v2_state = android_reference_extensions_state();
    let full_html = render_skeleton_with_customization_v2(&session, &v2_state);
    for slot in client_app_android::render::ALL_16_STABLE_SLOTS {
        assert!(
            full_html.contains(&format!("data-slot-anchor=\"{slot}\"")),
            "Android skeleton missing mounted mobile slot anchor: {slot}"
        );
    }
    for anchor in [
        "data-anchor=\"chat-header\"",
        "data-anchor=\"navigation-drawer\"",
        "data-anchor=\"workspace-main\"",
        "data-anchor=\"message-feed\"",
        "data-anchor=\"composer-bar\"",
        "data-anchor=\"bottom-navigation\"",
    ] {
        assert!(
            full_html.contains(anchor),
            "Android skeleton missing product anchor: {anchor}"
        );
    }
}

#[test]
fn r10_04_android_v2_commands_queue_real_http_requests_and_reconcile_only_on_2xx() {
    use client_app_android::{
        AndroidCommand, AndroidV2TransportResponse, create_session, deliver_v2_response_json,
        destroy_session, dispatch_json, poll_v2_requests_json,
    };

    // 1. Direct session test: enter safe mode, dispatch rollback -> MUST stay in safe mode until 2xx
    let mut session = AndroidAppSession::new();
    session.customization_v2 = android_reference_extensions_state();
    session.customization_v2.enter_safe_mode("crash-loop");
    assert!(session.customization_v2.safe_mode.active);

    let rb_resp = session.execute_command(AndroidCommand::StudioV2Rollback);
    assert!(rb_resp.ok);
    // Fail-closed: safe_mode MUST NOT be cleared locally before server 2xx!
    assert!(
        session.customization_v2.safe_mode.active,
        "StudioV2Rollback must not fake local success before server 2xx"
    );

    let reqs = session.poll_requests();
    assert_eq!(reqs.len(), 1);
    assert_eq!(reqs[0].method, "POST");
    assert_eq!(reqs[0].path, "/v1/ui/v2/recovery/rollback");

    // Non-2xx response must fail closed and keep safe_mode = true
    let err = session
        .deliver_response(AndroidV2TransportResponse {
            request_id: reqs[0].request_id.clone(),
            status: 500,
            body_json: r#"{"error":"internal"}"#.to_owned(),
        })
        .unwrap_err();
    assert!(err.contains("server_http_error:500"));
    assert!(session.customization_v2.safe_mode.active);

    // Retry rollback and deliver 200 OK -> now reconciles authoritatively
    let _ = session.execute_command(AndroidCommand::StudioV2Rollback);
    let reqs2 = session.poll_requests();
    session
        .deliver_response(AndroidV2TransportResponse {
            request_id: reqs2[0].request_id.clone(),
            status: 200,
            body_json: r#"{"release_id":"rel-lkg-9","config_revision":9}"#.to_owned(),
        })
        .expect("200 OK rollback must reconcile");
    assert!(!session.customization_v2.safe_mode.active);
    assert_eq!(session.customization_v2.config_revision, 9);

    // 2. Full FFI JSON roundtrip across all 10 /v1/ui/v2/* operations
    let handle = create_session();
    let ops = [
        (r#"{"type":"studio_v2_generate","prompt":"Add cost badge"}"#, "POST", "/v1/ui/v2/studio/generate", r#"{"draft_id":"draft-1","config_revision":2}"#),
        (r#"{"type":"studio_v2_patch","base_release_id":"rel-1","prompt":"Compact"}"#, "POST", "/v1/ui/v2/studio/patch", r#"{"release_id":"rel-2","config_revision":3}"#),
        (r#"{"type":"studio_v2_approve","draft_id":"draft-1"}"#, "POST", "/v1/ui/v2/studio/drafts/draft-1/approve", r#"{"draft_id":"draft-1","config_revision":4}"#),
        (r#"{"type":"studio_v2_activate","release_id":"rel-2"}"#, "POST", "/v1/ui/v2/studio/releases/rel-2/activate", r#"{"release_id":"rel-2","loadReferenceExtensions":true,"config_revision":5}"#),
        (r#"{"type":"extension_v2_toggle","extension_id":"ext.cost-tracker","enabled":false}"#, "POST", "/v1/ui/v2/extensions/ext.cost-tracker/toggle", r#"{"extension_id":"ext.cost-tracker","enabled":false,"config_revision":6}"#),
        (r#"{"type":"extension_v2_revoke","extension_id":"ext.custom-home"}"#, "POST", "/v1/ui/v2/extensions/ext.custom-home/revoke", r#"{"extension_id":"ext.custom-home","config_revision":7}"#),
        (r#"{"type":"sync_v2","since_revision":7}"#, "GET", "/v1/ui/v2/sync?since_revision=7", r#"{"config_revision":8}"#),
        (r#"{"type":"lkg_v2_promote","release_id":"rel-2"}"#, "POST", "/v1/ui/v2/recovery/lkg/promote", r#"{"release_id":"rel-2","config_revision":9}"#),
        (r#"{"type":"capability_v2_execute","extension_id":"ext.context-meter","capability":"read_context","payload_json":"{}"}"#, "POST", "/v1/ui/v2/capabilities/execute", r#"{"capability":"read_context","config_revision":10}"#),
        (r#"{"type":"studio_v2_rollback"}"#, "POST", "/v1/ui/v2/recovery/rollback", r#"{"release_id":"rel-2","config_revision":11}"#),
    ];

    for (cmd_json, expected_method, expected_path, server_body) in ops {
        let disp: serde_json::Value =
            serde_json::from_str(&dispatch_json(handle, cmd_json)).expect("dispatch json");
        assert_eq!(disp["ok"], true, "dispatch failed for {cmd_json}: {disp}");

        let polled: Vec<serde_json::Value> =
            serde_json::from_str(&poll_v2_requests_json(handle)).expect("polled json");
        assert_eq!(polled.len(), 1, "expected 1 queued request for {cmd_json}");
        assert_eq!(polled[0]["method"], expected_method);
        assert_eq!(polled[0]["path"], expected_path);

        let req_id = polled[0]["requestId"].as_str().expect("requestId");
        let deliv_json = serde_json::json!({
            "requestId": req_id,
            "status": 200,
            "bodyJson": server_body,
        })
        .to_string();
        let deliv: serde_json::Value =
            serde_json::from_str(&deliver_v2_response_json(handle, &deliv_json))
                .expect("deliver json");
        assert_eq!(deliv["ok"], true, "deliver failed for {expected_path}: {deliv}");
    }

    destroy_session(handle);
}
