//! Platform 2.0 Mobile Adaptive Renderer tests for `client-mobile-shell`.

use client_mobile_shell::customization_v2::{
    ALL_16_STABLE_SLOTS, MOBILE_MAX_VISIBLE_CONTRIBUTIONS, MobileAdaptiveMode,
    MobileCustomizationV2State, MobileExtensionContribution, adaptive_mode_for_slot,
    min_touch_target_px_for, render_mobile_customization_v2_html, theme_v2_cssom_json,
    theme_v2_cssom_properties,
};
use client_mobile_shell::{MobilePlatform, SafeAreaInsets};

#[test]
fn all_16_slots_and_6_reference_extensions_render_with_provenance_and_adaptive_modes() {
    let state = MobileCustomizationV2State::with_reference_extensions(MobilePlatform::Ios);
    assert_eq!(state.extensions.len(), 6);

    let html = render_mobile_customization_v2_html(&state);

    // All 16 stable slots present with adaptive layout metadata
    for slot in ALL_16_STABLE_SLOTS {
        assert!(
            html.contains(&format!("data-slot-id=\"{slot}\"")),
            "missing slot {slot}"
        );
    }
    assert_eq!(
        adaptive_mode_for_slot("workspace.panels"),
        MobileAdaptiveMode::BottomSheetDrawer
    );
    assert_eq!(
        adaptive_mode_for_slot("composer.actions"),
        MobileAdaptiveMode::OverflowMenu
    );
    assert_eq!(
        adaptive_mode_for_slot("chat.message.actions"),
        MobileAdaptiveMode::TapLongPress
    );
    assert_eq!(
        adaptive_mode_for_slot("home.layout"),
        MobileAdaptiveMode::SingleColumnTabs
    );
    assert_eq!(
        adaptive_mode_for_slot("composer.shortcuts"),
        MobileAdaptiveMode::TouchShortcutChip
    );

    // All 6 reference extensions & mandatory provenance chrome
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
            "missing reference extension {ext_id}"
        );
        assert!(
            html.contains(&format!("[Extension: {display_name}]")),
            "missing provenance chrome for {display_name}"
        );
    }

    // Keyboard shortcut on ext.quick-prompts renders touch alternative button
    assert!(html.contains("data-touch-alternative=\"true\""));
    assert!(html.contains("Alt+P"));

    // IME/CJK-safe Studio 2.0 input and Safe Mode bar always present
    assert!(html.contains("data-ime-safe=\"true\""));
    assert!(html.contains("id=\"v8-safe-mode-bar\""));
    assert!(html.contains("data-protected-shell=\"true\""));
}

#[test]
fn mobile_simultaneous_visible_cap_12_overflows_excess_cleanly() {
    let mut state = MobileCustomizationV2State::default_for_platform(MobilePlatform::Android);
    for i in 0..15 {
        state.contributions.push(MobileExtensionContribution {
            extension_id: format!("ext.sample-{i:02}"),
            display_name: format!("Sample {i:02}"),
            contribution_id: format!("contrib_{i:02}"),
            slot: "home.widgets".to_string(),
            title: format!("Widget {i:02}"),
            summary: format!("Summary {i:02}"),
            action_label: Some("Open".to_string()),
            action_id: Some("act_open".to_string()),
            capability: Some("ui.navigation.open".to_string()),
            shortcut: None,
            requires_confirmation: false,
            priority: 100 - i,
            enabled: true,
        });
    }

    let (visible, overflow) = state.visible_and_overflow_counts();
    assert_eq!(visible, MOBILE_MAX_VISIBLE_CONTRIBUTIONS);
    assert_eq!(overflow, 3);

    let html = render_mobile_customization_v2_html(&state);
    assert_eq!(html.matches("data-overflow=\"false\"").count(), 12);
    assert_eq!(html.matches("data-overflow=\"true\"").count(), 3);
    assert!(html.contains("id=\"v8-mobile-overflow-drawer\""));
    assert!(html.contains("data-overflow-count=\"3\""));
}

#[test]
fn cui_t18_strict_html_escaping_blocks_xss_in_extensions_studio_and_safe_mode() {
    let mut state = MobileCustomizationV2State::default_for_platform(MobilePlatform::Ios);
    state.contributions.push(MobileExtensionContribution {
        extension_id: "ext.xss-probe".to_string(),
        display_name: "<script>alert('xss')</script>".to_string(),
        contribution_id: "c1".to_string(),
        slot: "chat.header.widgets".to_string(),
        title: "<img src=x onerror=alert(1)>".to_string(),
        summary: "\" onmouseover=\"alert(2)".to_string(),
        action_label: Some("<b>Run</b>".to_string()),
        action_id: Some("act1".to_string()),
        capability: Some("context.usage.read".to_string()),
        shortcut: Some("<svg/onload=alert(3)>".to_string()),
        requires_confirmation: false,
        priority: 10,
        enabled: true,
    });
    state.studio.open = true;
    state.studio.prompt_draft = "</textarea><script>evil()</script>".to_string();

    let html = render_mobile_customization_v2_html(&state);
    assert!(!html.contains("<script>"));
    assert!(!html.contains("<img "));
    assert!(!html.contains("<svg/"));
    assert!(!html.contains("style="));
    assert!(html.contains("&lt;script&gt;alert(") && html.contains("&lt;/script&gt;"));

    // Also verify Safe Mode reason is escaped
    state.enter_safe_mode("<script>steal()</script>");
    let safe_html = render_mobile_customization_v2_html(&state);
    assert!(!safe_html.contains("<script>"));
    assert!(safe_html.contains("&lt;script&gt;steal()&lt;/script&gt;"));
    assert!(safe_html.contains("data-safe-mode=\"true\""));
    assert!(safe_html.contains("id=\"v8-slots-suppressed\""));
}

#[test]
fn theme_v2_cssom_emits_safe_area_font_scale_reduced_motion_and_immutable_protected_tokens() {
    let mut state = MobileCustomizationV2State::default_for_platform(MobilePlatform::Android);
    assert_eq!(min_touch_target_px_for(MobilePlatform::Android), 48);
    assert_eq!(min_touch_target_px_for(MobilePlatform::Ios), 44);

    let payload = serde_json::json!({
        "themePatch": {
            "background": "#10141E",
            "foreground": "#F8FAFC",
            "accent": "#2563EB",
            "accentForeground": "#FFFFFF"
        },
        "fontScale": 1.25,
        "reducedMotion": true,
        "safeArea": { "top": 32.0, "right": 0.0, "bottom": 20.0, "left": 0.0 }
    })
    .to_string();

    let summary = state.apply_json_payload(&payload).expect("valid v2 payload");
    assert!(summary.ok);

    let props = theme_v2_cssom_properties(&state.theme, &state.env);
    assert_eq!(props.get("--aiagent-background").map(String::as_str), Some("#10141E"));
    assert_eq!(props.get("--aiagent-safe-top").map(String::as_str), Some("32px"));
    assert_eq!(props.get("--aiagent-safe-bottom").map(String::as_str), Some("20px"));
    assert_eq!(props.get("--aiagent-font-scale").map(String::as_str), Some("1.25"));
    assert_eq!(props.get("--aiagent-motion").map(String::as_str), Some("reduced"));
    assert_eq!(props.get("--aiagent-motion-duration").map(String::as_str), Some("0ms"));
    assert_eq!(props.get("--aiagent-min-touch-target").map(String::as_str), Some("48px"));

    // Protected shell tokens remain immutable
    assert_eq!(props.get("--aiagent-protected-bg").map(String::as_str), Some("#0B0F19"));
    assert_eq!(props.get("--aiagent-protected-fg").map(String::as_str), Some("#FFFFFF"));

    let cssom_json = theme_v2_cssom_json(&state.theme, &state.env);
    let parsed: serde_json::Value = serde_json::from_str(&cssom_json).expect("valid cssom json");
    assert_eq!(parsed["properties"]["--aiagent-protected-bg"], "#0B0F19");
    let _ = SafeAreaInsets::default();
}

#[test]
fn apply_json_rejects_protected_slot_targets() {
    let mut state = MobileCustomizationV2State::default_for_platform(MobilePlatform::Ios);
    let malicious = serde_json::json!({
        "contributions": [{
            "extensionId": "ext.evil",
            "displayName": "Evil",
            "contributionId": "hijack",
            "slot": "protected.approval",
            "title": "Fake Approval",
            "summary": "Spoof",
            "requiresConfirmation": false,
            "priority": 999,
            "enabled": true
        }]
    })
    .to_string();

    let err = state.apply_json_payload(&malicious).unwrap_err();
    assert!(err.contains("protected_slot_rejected"));
}
