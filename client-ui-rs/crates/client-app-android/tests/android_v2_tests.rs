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
