//! iOS C-FFI & WKWebView Platform 2.0 Customization, Theme v2 CSSOM, 6 Reference Extensions,
//! CUI-T18 Escaping, and Safe Mode Recovery tests.

use client_app_ios::ffi::{
    aiagent_ios_apply_customization_v2_json, aiagent_ios_create_session,
    aiagent_ios_destroy_session, aiagent_ios_enter_safe_mode, aiagent_ios_free_string,
    aiagent_ios_render_extensions_html, aiagent_ios_render_shell_html,
};
use client_app_ios::session::IosSession;
use client_app_ios::shell_html::{
    ios_reference_extensions_state, render_ios_shell_html_with_customization_v2,
};
use std::ffi::{CStr, CString, c_char};
use std::ptr;

unsafe fn take_c_string(ptr: *mut c_char) -> String {
    assert!(!ptr.is_null(), "expected non-null C string pointer");
    let s = unsafe { CStr::from_ptr(ptr) }
        .to_str()
        .expect("valid UTF-8 C string")
        .to_owned();
    unsafe { aiagent_ios_free_string(ptr) };
    s
}

#[test]
fn ios_ffi_applies_customization_v2_renders_6_reference_extensions_and_enters_safe_mode() {
    let base_url = CString::new("https://spaces.example.com").unwrap();
    let session = unsafe { aiagent_ios_create_session(base_url.as_ptr()) };
    assert!(!session.is_null());

    // 1. Apply Theme v2 + load all 6 reference extensions + open Studio 2.0
    let payload = CString::new(
        serde_json::json!({
            "themePatch": {
                "background": "#0E131F",
                "foreground": "#F8FAFC",
                "accent": "#2563EB",
                "accentForeground": "#FFFFFF"
            },
            "loadReferenceExtensions": true,
            "studioOpen": true,
            "studioPrompt": "日本語のカスタムテーマ <script>alert(1)</script>",
            "fontScale": 1.15,
            "reducedMotion": true,
            "configRevision": 4
        })
        .to_string(),
    )
    .unwrap();

    let apply_raw =
        unsafe { take_c_string(aiagent_ios_apply_customization_v2_json(session, payload.as_ptr())) };
    let apply_json: serde_json::Value =
        serde_json::from_str(&apply_raw).expect("valid apply response JSON");
    assert_eq!(apply_json["ok"], true);
    assert_eq!(apply_json["summary"]["configRevision"], 4);
    assert_eq!(apply_json["summary"]["totalExtensions"], 6);
    assert_eq!(apply_json["cssom"]["properties"]["--aiagent-background"], "#0E131F");
    assert_eq!(apply_json["cssom"]["properties"]["--aiagent-min-touch-target"], "44px");
    assert_eq!(apply_json["cssom"]["properties"]["--aiagent-protected-bg"], "#0B0F19");
    assert_eq!(apply_json["cssom"]["properties"]["--aiagent-protected-fg"], "#FFFFFF");
    assert_eq!(apply_json["cssom"]["properties"]["--aiagent-motion-duration"], "0ms");

    // 2. Render extensions HTML via C-FFI
    let html = unsafe { take_c_string(aiagent_ios_render_extensions_html(session)) };
    assert!(html.contains("data-platform=\"ios\""));
    assert!(html.contains("id=\"v8-safe-mode-bar\""));
    assert!(html.contains("id=\"v8-studio-v2-sheet\""));
    assert!(html.contains("data-ime-safe=\"true\""));
    // Strict CUI-T18 escaping of Studio prompt
    assert!(!html.contains("<script>"));
    assert!(html.contains("日本語のカスタムテーマ &lt;script&gt;alert(1)&lt;/script&gt;"));

    for (ext_id, display_name) in [
        ("ext.context-meter", "Context Meter"),
        ("ext.cost-tracker", "Cost Tracker"),
        ("ext.message-translator", "Message Translator"),
        ("ext.quick-prompts", "Quick Prompts"),
        ("ext.agent-progress", "Agent Progress"),
        ("ext.custom-home", "Custom Home"),
    ] {
        assert!(
            html.contains(&format!("data-extension-id=\"{ext_id}\"")),
            "iOS FFI HTML missing {ext_id}"
        );
        assert!(
            html.contains(&format!("[Extension: {display_name}]")),
            "iOS FFI HTML missing provenance for {display_name}"
        );
    }

    // 3. Enter Safe Mode via C-FFI
    let reason = CString::new("iOS WKWebView watchdog recovery").unwrap();
    let safe_raw =
        unsafe { take_c_string(aiagent_ios_enter_safe_mode(session, reason.as_ptr())) };
    let safe_json: serde_json::Value =
        serde_json::from_str(&safe_raw).expect("valid safe mode response JSON");
    assert_eq!(safe_json["ok"], true);
    assert_eq!(safe_json["safeMode"], true);
    assert_eq!(safe_json["reason"], "iOS WKWebView watchdog recovery");

    let safe_html = unsafe { take_c_string(aiagent_ios_render_extensions_html(session)) };
    assert!(safe_html.contains("data-safe-mode=\"true\""));
    assert!(safe_html.contains("id=\"v8-slots-suppressed\""));
    assert!(safe_html.contains("iOS WKWebView watchdog recovery"));

    // 4. Destroy session and confirm subsequent calls fail closed cleanly
    unsafe { aiagent_ios_destroy_session(session) };
    let after_destroy = unsafe { take_c_string(aiagent_ios_render_extensions_html(session)) };
    let err_json: serde_json::Value = serde_json::from_str(&after_destroy).unwrap();
    assert_eq!(err_json["ok"], false);
}

#[test]
fn ios_ffi_rejects_null_handles_and_protected_slot_payloads() {
    let null_err = unsafe { take_c_string(aiagent_ios_enter_safe_mode(ptr::null_mut(), ptr::null())) };
    let parsed: serde_json::Value = serde_json::from_str(&null_err).unwrap();
    assert_eq!(parsed["ok"], false);

    let base_url = CString::new("https://spaces.example.com").unwrap();
    let session = unsafe { aiagent_ios_create_session(base_url.as_ptr()) };
    let bad_payload = CString::new(
        r#"{"contributions":[{"extensionId":"ext.evil","displayName":"Evil","contributionId":"c1","slot":"protected.approval","title":"Approve","summary":"Spoof","requiresConfirmation":false,"priority":10,"enabled":true}]}"#,
    )
    .unwrap();
    let resp = unsafe {
        take_c_string(aiagent_ios_apply_customization_v2_json(
            session,
            bad_payload.as_ptr(),
        ))
    };
    let resp_json: serde_json::Value = serde_json::from_str(&resp).unwrap();
    assert_eq!(resp_json["ok"], false);
    assert!(
        resp_json["error"]
            .as_str()
            .unwrap_or("")
            .contains("protected_slot_rejected")
    );
    unsafe { aiagent_ios_destroy_session(session) };
}

#[test]
fn ios_shell_html_wires_protected_header_tokens_and_theme_v2_cssom_applicator() {
    let session = IosSession::new("https://spaces.example.com").expect("valid iOS session");
    let v2_state = ios_reference_extensions_state();
    let doc = render_ios_shell_html_with_customization_v2(&session, &v2_state);

    // Protected header uses immutable --aiagent-protected-bg / --aiagent-protected-fg
    assert!(doc.contains("background: var(--aiagent-protected-bg, #0B0F19);"));
    assert!(doc.contains("color: var(--aiagent-protected-fg, #FFFFFF);"));
    // CSP-safe CSSOM applicator present and refuses --aiagent-protected-* overrides
    assert!(doc.contains("window.aiagentApplyThemeV2Cssom"));
    assert!(doc.contains("--aiagent-protected-"));
    // Mounted extensions & theme v2 tokens present
    assert!(!doc.contains("id=\"rust-theme-v2-tokens\""), "initial mount must not inject inline <style id=rust-theme-v2-tokens>");
    assert!(doc.contains("data-theme-v2-cssom="), "initial Theme v2 tokens must be delivered via CSSOM data attribute");
    assert!(doc.contains("id=\"v8-customization-v2-host\""));
    assert!(doc.contains("ext.context-meter"));
    assert!(doc.contains("ext.custom-home"));
}

#[test]
fn ios_live_render_shell_html_mounts_customization_v2_and_header_declares_ffi() {
    let base_url = CString::new("https://spaces.example.com").unwrap();
    let session = unsafe { aiagent_ios_create_session(base_url.as_ptr()) };
    assert!(!session.is_null());

    let payload = CString::new(
        serde_json::json!({
            "loadReferenceExtensions": true,
            "configRevision": 7
        })
        .to_string(),
    )
    .unwrap();
    let _ = unsafe { take_c_string(aiagent_ios_apply_customization_v2_json(session, payload.as_ptr())) };

    let shell_html = unsafe { take_c_string(aiagent_ios_render_shell_html(session)) };
    assert!(!shell_html.contains("id=\"rust-theme-v2-tokens\""));
    assert!(shell_html.contains("data-theme-v2-cssom="));
    assert!(shell_html.contains("ext.context-meter"));
    assert!(shell_html.contains("ext.custom-home"));

    let reason = CString::new("Header parity check").unwrap();
    let _ = unsafe { take_c_string(aiagent_ios_enter_safe_mode(session, reason.as_ptr())) };
    let safe_shell_html = unsafe { take_c_string(aiagent_ios_render_shell_html(session)) };
    assert!(safe_shell_html.contains("data-safe-mode=\"true\""));
    assert!(safe_shell_html.contains("id=\"v8-slots-suppressed\""));

    unsafe { aiagent_ios_destroy_session(session) };

    let header = include_str!("../include/client_app_ios.h");
    assert!(header.contains("aiagent_ios_apply_customization_v2_json"));
    assert!(header.contains("aiagent_ios_render_extensions_html"));
    assert!(header.contains("aiagent_ios_enter_safe_mode"));
}
