use client_app_web::browser_adapter::{
    AttachmentPickPolicy, BrowserAdapterError, BrowserCapabilities, BrowserImeAdapter,
    BrowserObserveAdapter, BrowserSseAction, BrowserSseAdapter, BrowserSupportDecision,
    CLASSIC_REACT_FALLBACK_PATH, DeepLinkTarget, FetchCredentialsMode, HttpMethod,
    ObjectUrlRegistry, PickedFileCandidate, build_same_origin_fetch_plan,
    evaluate_browser_support, parse_deep_link, prepare_clipboard_text, prepare_safe_download,
    validate_picked_files,
};
use client_app_web::cui_t18_guard::{
    CuiT18Policy, CuiT18Violation, MAX_BOOTSTRAP_GLUE_LINES, WasmSourceKind,
};
use client_app_web::{
    ResponsiveViewport, WebAppController, WebThemePreset, classify_responsive_layout,
    render_markdown_to_safe_html,
};
use client_core::{
    Action, Capabilities, ObserveFreshness, PrimarySection, RightPanel,
};
use client_transport::{SseFrame, sha256_hex};
use client_view_model::{
    IME_PROCESS_KEY_CODE, LayoutFormFactor, SpaceRailOrientation, TRUSTED_SHELL_MIN_HEIGHT_PX,
    TRUSTED_SHELL_Z_INDEX,
};

fn build_valid_observe_binary_frame(
    session_id: &str,
    subscription_id: &str,
    frame_seq: u64,
    privacy_blocked: bool,
    payload: &[u8],
) -> Vec<u8> {
    let meta = serde_json::json!({
        "type": "frame",
        "sessionId": session_id,
        "subscriptionId": subscription_id,
        "tabId": "tab-1",
        "frameSeq": frame_seq,
        "capturedAt": "2026-12-08T12:00:00Z",
        "width": 1280,
        "height": 720,
        "mimeType": "image/jpeg",
        "sessionGeneration": 1,
        "pageGeneration": 1,
        "privacyBlocked": privacy_blocked,
        "safeOrigin": "https://example.com"
    });
    let meta_bytes = serde_json::to_vec(&meta).expect("serialize meta");
    let mut frame = Vec::with_capacity(4 + meta_bytes.len() + payload.len());
    frame.extend_from_slice(&(meta_bytes.len() as u32).to_be_bytes());
    frame.extend_from_slice(&meta_bytes);
    frame.extend_from_slice(payload);
    frame
}

#[test]
fn v8_dom_projection_covers_all_sections_trusted_shell_and_aria() {
    let mut ctrl = WebAppController::new();
    ctrl.set_authenticated_session(
        "alice",
        "acc-1",
        "ws-prod",
        Capabilities {
            can_send_messages: true,
            can_approve: true,
            can_manage_studio: true,
            can_observe_browser: true,
            can_takeover_browser: true,
            can_manage_devices: true,
            can_use_marketplace: true,
            can_use_ntlint: true,
            wasm_guest_enabled: true, // must be sanitized to false (CUI-T18)
        },
        Some("csrf-token-123"),
    );

    assert!(!ctrl.state.session.capabilities.wasm_guest_enabled);
    assert!(!ctrl.state.studio.wasm_enabled);

    // Home + Trusted Shell + LeftVertical Rail + History overlay
    let home_html = ctrl.render_app_shell_html();
    assert!(home_html.contains("role=\"banner\""));
    assert!(home_html.contains(&format!("data-z-index=\"{TRUSTED_SHELL_Z_INDEX}\"")));
    assert!(home_html.contains(&format!(
        "data-min-height=\"{}\"",
        TRUSTED_SHELL_MIN_HEIGHT_PX as u32
    )));
    assert!(home_html.contains("EMERGENCY STOP"));
    assert!(home_html.contains("data-orientation=\"left-vertical\""));
    assert!(home_html.contains("id=\"v8-history-overlay\""));
    assert!(home_html.contains("role=\"log\" aria-live=\"polite\""));
    ctrl.cui_t18
        .audit_dom_fragment(&home_html)
        .expect("home DOM must pass CUI-T18 injection audit");

    // History flyout toggle
    let _ = ctrl.dispatch(Action::HistoryTapToggle);
    assert!(ctrl.state.navigation.history_overlay.is_open);
    let history_html = ctrl.render_history_overlay_html();
    assert!(history_html.contains("aria-hidden=\"false\""));
    assert!(history_html.contains("Rust/WASM DOM architecture review"));

    // Spaces + Channels + Artifacts right panel
    let _ = ctrl.dispatch(Action::SelectSpace {
        space_id: "dev".to_owned(),
    });
    let _ = ctrl.dispatch(Action::OpenRightPanel {
        panel: RightPanel::Artifacts {
            scope_kind: "channel".to_owned(),
            scope_id: "general".to_owned(),
        },
    });
    let space_html = ctrl.render_app_shell_html();
    assert!(space_html.contains("Space: dev / #general"));
    assert!(space_html.contains("release-report.txt"));
    assert!(space_html.contains("role=\"tablist\""));
    assert!(space_html.contains("role=\"tabpanel\""));
    ctrl.cui_t18
        .audit_dom_fragment(&space_html)
        .expect("space DOM must pass CUI-T18 injection audit");

    // Activity
    let _ = ctrl.dispatch(Action::OpenSection {
        section: PrimarySection::Activity,
    });
    let activity_html = ctrl.render_app_shell_html();
    assert!(activity_html.contains("id=\"v8-activity\""));
    assert!(activity_html.contains("Verify Spaces V8 release bundle"));

    // Studio (Tier 1 only, wasm_enabled = false)
    let _ = ctrl.dispatch(Action::OpenSection {
        section: PrimarySection::Studio,
    });
    let studio_html = ctrl.render_app_shell_html();
    assert!(studio_html.contains("id=\"v8-studio\""));
    assert!(studio_html.contains("data-wasm-enabled=\"false\""));

    // Workspace Console
    let _ = ctrl.dispatch(Action::OpenSection {
        section: PrimarySection::Console,
    });
    let workspace_html = ctrl.render_app_shell_html();
    assert!(workspace_html.contains("id=\"v8-workspace\""));
    assert!(workspace_html.contains("ws-prod"));

    // Observe right panel
    let _ = ctrl.dispatch(Action::OpenRightPanel {
        panel: RightPanel::BrowserObserve {
            session_id: "obs-1".to_owned(),
            task_id: "task-1".to_owned(),
        },
    });
    let obs_html = ctrl.render_right_panel_html();
    assert!(obs_html.contains("id=\"v8-observe-panel\""));
    assert!(obs_html.contains("data-status=\"HARD_OFF\""));
}

#[test]
fn virtualized_10k_messages_renders_bounded_slice_and_updates_on_scroll() {
    let mut ctrl = WebAppController::new();
    let _ = ctrl.dispatch(Action::SelectSpace {
        space_id: "dev".to_owned(),
    });
    ctrl.seed_synthetic_10k_messages("general");
    assert_eq!(ctrl.state.chat.messages.len(), 10_000);

    let top_window = ctrl.compute_feed_window(0.0, 720.0, 760.0, 3);
    assert_eq!(top_window.start_index, 0);
    assert!(top_window.end_index < 60, "visible slice must stay small");
    assert!(top_window.bottom_spacer > 100_000.0);

    let top_html = ctrl.render_feed_slice_html(0.0, 720.0, 760.0, 3);
    let rendered_articles_top = top_html.matches("<article class=\"v8-msg\"").count();
    assert_eq!(rendered_articles_top, top_window.end_index - top_window.start_index);
    assert!(rendered_articles_top < 60);

    let mid_scroll = top_window.total_height * 0.5;
    let mid_window = ctrl.compute_feed_window(mid_scroll, 720.0, 760.0, 3);
    assert!(mid_window.start_index > 4_000);
    assert!(mid_window.end_index < 6_000);
    assert!(mid_window.top_spacer > 100_000.0);
    assert!(mid_window.bottom_spacer > 100_000.0);

    let mid_html = ctrl.render_feed_slice_html(mid_scroll, 720.0, 760.0, 3);
    let rendered_articles_mid = mid_html.matches("<article class=\"v8-msg\"").count();
    assert!(rendered_articles_mid > 0 && rendered_articles_mid < 60);
    ctrl.cui_t18
        .audit_dom_fragment(&mid_html)
        .expect("virtualized feed HTML must be injection-free");
}

#[test]
fn theme_switching_supports_dark_light_and_warm_light_with_css_vars() {
    let mut ctrl = WebAppController::new();
    assert_eq!(ctrl.theme_preset, WebThemePreset::Dark);
    let dark_css = ctrl.theme_css_root_block();
    assert!(dark_css.contains("color-scheme: dark;"));
    assert!(dark_css.contains("#25262c"));

    ctrl.set_theme(WebThemePreset::Light);
    let light_css = ctrl.theme_css_root_block();
    assert!(light_css.contains("color-scheme: light;"));
    assert!(light_css.contains("#fafafa"));

    ctrl.set_theme(WebThemePreset::WarmLight);
    let warm_css = ctrl.theme_css_root_block();
    assert!(warm_css.contains("color-scheme: light;"));
    assert!(warm_css.contains("#fbf8f3"));
    assert_eq!(ctrl.state.active_theme.id, "builtin.warm-light");

    assert_eq!(ctrl.cycle_theme(), WebThemePreset::Dark);
    assert_eq!(WebThemePreset::from_id("warm-light"), Some(WebThemePreset::WarmLight));
}

#[test]
fn japanese_ime_composition_and_safari_grace_window_guard_enter_submit() {
    let mut ime = BrowserImeAdapter::default();

    // 1. Active compositionstart / compositionupdate suppresses Enter
    ime.on_composition_start();
    ime.on_composition_update("にほんご");
    assert_eq!(ime.preedit_text, "にほんご");
    assert!(!ime.should_submit_on_enter(false, 13, false, 1_000));
    assert!(!ime.should_submit_on_enter(true, 13, false, 1_000));

    // 2. compositionend at t=1000ms: Safari stray Enter within 50ms grace window is suppressed
    ime.on_composition_end("日本語", 1_000);
    assert!(!ime.should_submit_on_enter(false, 13, false, 1_020));
    assert!(!ime.should_submit_on_enter(false, 13, false, 1_050));

    // 3. VK_PROCESSKEY (keyCode == 229) always suppresses Enter
    assert!(!ime.should_submit_on_enter(false, IME_PROCESS_KEY_CODE, false, 2_000));

    // 4. Shift+Enter inserts newline rather than submitting
    assert!(!ime.should_submit_on_enter(false, 13, true, 2_000));

    // 5. After grace window, plain Enter submits
    assert!(ime.should_submit_on_enter(false, 13, false, 1_051));

    // End-to-end through WebAppController (authenticated with can_send_messages)
    let mut ctrl = WebAppController::new();
    ctrl.set_authenticated_session(
        "alice",
        "acc-1",
        "ws-prod",
        Capabilities {
            can_send_messages: true,
            ..Capabilities::none()
        },
        Some("csrf-1"),
    );
    let _ = ctrl.dispatch(Action::SelectSpace {
        space_id: "dev".to_owned(),
    });
    ctrl.ime.on_composition_start();
    assert!(!ctrl.handle_composer_enter("こんにちは", true, 13, false, 5_000));
    ctrl.ime.on_composition_end("こんにちは", 5_000);
    assert!(!ctrl.handle_composer_enter("こんにちは", false, 13, false, 5_030));
    assert!(ctrl.handle_composer_enter("こんにちは", false, 13, false, 5_100));
    assert_eq!(ctrl.state.chat.messages.len(), 1);
    assert_eq!(ctrl.state.chat.messages[0].content, "こんにちは");
}

#[test]
fn cui_t18_negative_tests_reject_dynamic_wasm_eval_and_script_injection() {
    let trusted_bytes = b"\0asm\x01\x00\x00\x00";
    let expected_hash = sha256_hex(trusted_bytes);
    let policy = CuiT18Policy::default().with_expected_sha256(&expected_hash);

    // Positive: pre-built static trusted app WASM with matching digest
    policy
        .verify_wasm_load(
            &WasmSourceKind::StaticTrustedUrl {
                path: "/app/pkg/client_app_web_bg.wasm".to_owned(),
            },
            Some(&expected_hash),
        )
        .expect("static trusted app WASM must be allowed");

    // Negative 1: Runtime-generated guest WASM bytes
    let err = policy
        .reject_runtime_guest_wasm_bytes(trusted_bytes)
        .expect_err("dynamic guest WASM bytes must be rejected");
    assert!(matches!(err, CuiT18Violation::DynamicGuestWasmForbidden { .. }));

    let err = policy
        .verify_wasm_load(
            &WasmSourceKind::RuntimeGeneratedBytes { byte_len: 1024 },
            None,
        )
        .expect_err("runtime WASM source must be rejected");
    assert!(matches!(err, CuiT18Violation::DynamicGuestWasmForbidden { .. }));

    // Negative 2: blob:/data: WASM URLs
    let err = policy
        .verify_wasm_load(
            &WasmSourceKind::DynamicObjectUrl {
                url: "blob:https://app.example.com/1234".to_owned(),
            },
            None,
        )
        .expect_err("blob WASM URL must be rejected");
    assert!(matches!(err, CuiT18Violation::DynamicGuestWasmForbidden { .. }));

    // Negative 3: Cross-origin or path-traversal WASM URL
    let err = policy
        .verify_wasm_load(
            &WasmSourceKind::StaticTrustedUrl {
                path: "https://evil.example.com/guest.wasm".to_owned(),
            },
            Some(&expected_hash),
        )
        .expect_err("remote WASM URL must be rejected");
    assert!(matches!(err, CuiT18Violation::UntrustedWasmSource { .. }));

    // Negative 4: SHA-256 digest mismatch
    let err = policy
        .verify_wasm_load(
            &WasmSourceKind::StaticTrustedUrl {
                path: "/app/pkg/client_app_web_bg.wasm".to_owned(),
            },
            Some("deadbeef"),
        )
        .expect_err("digest mismatch must be rejected");
    assert!(matches!(err, CuiT18Violation::WasmDigestMismatch { .. }));

    // Negative 5: eval / new Function / WebAssembly.compile in JS
    for bad_js in [
        "const x = eval('1+1');",
        "const f = new Function('return 1');",
        "WebAssembly.compile(bytes);",
        "WebAssembly.instantiate(bytes);",
        "setTimeout('alert(1)', 10);",
        "import('data:text/javascript,alert(1)');",
    ] {
        let err = policy
            .audit_js_glue_source(bad_js, Some(MAX_BOOTSTRAP_GLUE_LINES))
            .expect_err("forbidden JS dynamic evaluation must be rejected");
        assert!(matches!(
            err,
            CuiT18Violation::DynamicCodeEvaluationForbidden { .. }
        ));
    }

    // Negative 6: Script injection & inline event handlers in DOM
    assert!(matches!(
        policy.audit_dom_fragment("<div><script>alert(1)</script></div>"),
        Err(CuiT18Violation::ScriptInjectionDetected { .. })
    ));
    assert!(matches!(
        policy.audit_dom_fragment("<a href=\"javascript:alert(1)\">click</a>"),
        Err(CuiT18Violation::ScriptInjectionDetected { .. })
    ));
    assert!(matches!(
        policy.audit_dom_fragment("<img src=\"x\" onerror=\"alert(1)\" />"),
        Err(CuiT18Violation::InlineEventHandlerDetected { .. })
    ));

    // Negative 7: Markdown XSS payload is escaped safely
    let safe_md = render_markdown_to_safe_html(
        "[click](javascript:alert(1)) <script>alert(2)</script> **bold**",
    );
    policy
        .audit_dom_fragment(&safe_md)
        .expect("rendered markdown must not contain script or javascript: links");
    assert!(safe_md.contains("<strong>bold</strong>"));

    // Negative 8: Capability & Studio package kind enforcement
    let bad_caps = Capabilities {
        wasm_guest_enabled: true,
        ..Capabilities::none()
    };
    assert!(matches!(
        policy.verify_capabilities(&bad_caps),
        Err(CuiT18Violation::CapabilityEscalationAttempt { .. })
    ));
    assert!(matches!(
        policy.verify_studio_package_kind("mcp-html"),
        Err(CuiT18Violation::UntrustedPackageKind { .. })
    ));
    assert!(matches!(
        policy.verify_studio_package_kind("wasm"),
        Err(CuiT18Violation::UntrustedPackageKind { .. })
    ));
    policy
        .verify_studio_package_kind("client-theme")
        .expect("Tier 1 client-theme must be allowed");

    // Self-audit actual web-shell/bootstrap.mjs
    let bootstrap_src = include_str!("../web-shell/bootstrap.mjs");
    assert!(
        bootstrap_src.lines().count() <= MAX_BOOTSTRAP_GLUE_LINES,
        "bootstrap.mjs must be <= 120 lines"
    );
    policy
        .audit_js_glue_source(bootstrap_src, Some(MAX_BOOTSTRAP_GLUE_LINES))
        .expect("web-shell/bootstrap.mjs must pass CUI-T18 audit");
}

#[test]
fn browser_capability_fallback_routes_unsupported_browsers_to_classic_react() {
    let full = BrowserCapabilities::modern_supported();
    assert_eq!(evaluate_browser_support(&full), BrowserSupportDecision::Supported);

    let no_wasm = BrowserCapabilities {
        web_assembly: false,
        ..full
    };
    assert_eq!(
        evaluate_browser_support(&no_wasm),
        BrowserSupportDecision::FallbackToClassicReact {
            missing_features: vec!["WebAssembly".to_owned()],
            fallback_path: CLASSIC_REACT_FALLBACK_PATH.to_owned(),
        }
    );

    let legacy = BrowserCapabilities {
        web_assembly: false,
        es_modules: false,
        readable_stream: false,
        fetch_api: false,
        web_socket: false,
    };
    match evaluate_browser_support(&legacy) {
        BrowserSupportDecision::FallbackToClassicReact {
            missing_features,
            fallback_path,
        } => {
            assert_eq!(fallback_path, "/");
            assert_eq!(missing_features.len(), 4);
        }
        BrowserSupportDecision::Supported => panic!("legacy browser must fall back to /"),
    }
}

#[test]
fn responsive_breakpoints_360_390_768_844_1440_enforce_left_vertical_rail() {
    // 360px Mobile
    let l360 = classify_responsive_layout(
        ResponsiveViewport {
            width_px: 360,
            height_px: 800,
        },
        true,
        true,
    );
    assert_eq!(l360.form_factor, LayoutFormFactor::Mobile);
    assert_eq!(l360.space_rail_orientation, SpaceRailOrientation::LeftVertical);
    assert!(l360.channel_drawer_mode);
    assert!(!l360.show_inline_channel_sidebar);
    assert!(l360.mobile_nav.channel_drawer_open);
    assert!(l360.right_panel_sheet_mode);

    // 390px Mobile (iPhone portrait)
    let l390 = classify_responsive_layout(
        ResponsiveViewport {
            width_px: 390,
            height_px: 844,
        },
        false,
        false,
    );
    assert_eq!(l390.form_factor, LayoutFormFactor::Mobile);
    assert_eq!(l390.space_rail_orientation, SpaceRailOrientation::LeftVertical);
    assert!(l390.channel_drawer_mode);
    assert!(!l390.mobile_nav.channel_drawer_open);

    // 768px Tablet
    let l768 = classify_responsive_layout(
        ResponsiveViewport {
            width_px: 768,
            height_px: 1024,
        },
        true,
        false,
    );
    assert_eq!(l768.form_factor, LayoutFormFactor::Tablet);
    assert_eq!(l768.space_rail_orientation, SpaceRailOrientation::LeftVertical);
    assert!(l768.channel_drawer_mode);
    assert!(!l768.show_inline_channel_sidebar);

    // 844px Landscape Mobile / Tablet
    let l844 = classify_responsive_layout(
        ResponsiveViewport {
            width_px: 844,
            height_px: 390,
        },
        false,
        true,
    );
    assert_eq!(l844.form_factor, LayoutFormFactor::Tablet);
    assert_eq!(l844.space_rail_orientation, SpaceRailOrientation::LeftVertical);
    assert!(l844.right_panel_sheet_mode);

    // 1440px Desktop
    let l1440 = classify_responsive_layout(
        ResponsiveViewport {
            width_px: 1440,
            height_px: 900,
        },
        false,
        true,
    );
    assert_eq!(l1440.form_factor, LayoutFormFactor::Desktop);
    assert_eq!(l1440.space_rail_orientation, SpaceRailOrientation::LeftVertical);
    assert!(l1440.show_inline_channel_sidebar);
    assert!(!l1440.channel_drawer_mode);
    assert!(!l1440.right_panel_sheet_mode);
}

#[test]
fn observe_fail_closed_hard_off_wss_policy_and_immediate_wipe() {
    let mut ctrl = WebAppController::new();
    let caps = Capabilities {
        can_observe_browser: true,
        ..Capabilities::none()
    };

    // 1. Fail-closed hard-off by default
    assert!(ctrl.state.browser_observe.production_hard_off);
    assert_eq!(
        BrowserObserveAdapter::build_connect_plan(
            "wss://app.example.com/v1/observe/ws",
            "ticket-abc123",
            &ctrl.state.browser_observe,
            &caps,
        )
        .unwrap_err(),
        BrowserAdapterError::ObserveHardOff
    );

    // 2. Enable observation & verify wss:// + no query token
    ctrl.state.browser_observe.production_hard_off = false;
    ctrl.state.browser_observe.bind_scope(
        "task-1".to_owned(),
        "sess-1".to_owned(),
        "sub-1".to_owned(),
        1,
    );

    assert!(matches!(
        BrowserObserveAdapter::build_connect_plan(
            "ws://app.example.com/v1/observe/ws",
            "ticket-abc123",
            &ctrl.state.browser_observe,
            &caps,
        ),
        Err(BrowserAdapterError::ObserveProtocol(_))
    ));
    assert!(matches!(
        BrowserObserveAdapter::build_connect_plan(
            "wss://app.example.com/v1/observe/ws?ticket=secret",
            "ticket-abc123",
            &ctrl.state.browser_observe,
            &caps,
        ),
        Err(BrowserAdapterError::ObserveProtocol(_))
    ));

    let plan = BrowserObserveAdapter::build_connect_plan(
        "wss://app.example.com/v1/observe/ws",
        "ticket-abc123",
        &ctrl.state.browser_observe,
        &caps,
    )
    .expect("valid wss observe plan");
    assert!(plan.subprotocol.header_value().contains("aiagent-observe-v1"));
    assert!(format!("{plan:?}").contains("<REDACTED>"));

    // 3. Ingest binary frame, then verify immediate wipe on visibilitychange(hidden)
    let raw = build_valid_observe_binary_frame("sess-1", "sub-1", 1, false, &[0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10, 0xff, 0xd9]);
    BrowserObserveAdapter::decode_and_ingest_binary_frame(
        &mut ctrl.state.browser_observe,
        "task-1",
        1,
        &raw,
    )
    .expect("ingest valid frame");
    assert!(ctrl.state.browser_observe.has_frame());

    ctrl.handle_visibility_change(false);
    assert!(!ctrl.state.browser_observe.has_frame());
    assert!(ctrl.state.browser_observe.frame_bytes().is_empty());

    // 4. Restore visibility, ingest frame, verify immediate wipe on STALE / PRIVACY_BLOCKED / REVOKED
    ctrl.handle_visibility_change(true);
    for status in ["STALE", "PRIVACY_BLOCKED", "REVOKED"] {
        let raw_next = build_valid_observe_binary_frame("sess-1", "sub-1", 2, false, &[0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10, 0xff, 0xd9]);
        ctrl.state.browser_observe.set_freshness(ObserveFreshness::Live);
        BrowserObserveAdapter::decode_and_ingest_binary_frame(
            &mut ctrl.state.browser_observe,
            "task-1",
            1,
            &raw_next,
        )
        .expect("re-ingest frame");
        assert!(ctrl.state.browser_observe.has_frame());

        let freshness = ctrl.handle_observe_status(status);
        assert!(freshness.requires_immediate_wipe());
        assert!(!ctrl.state.browser_observe.has_frame());
        assert!(ctrl.state.browser_observe.frame_bytes().is_empty());
    }
}

#[test]
fn same_origin_csrf_and_sse_last_event_id_410_full_resync() {
    let origin = "https://spaces.example.com";

    // Same-origin GET does not require CSRF token and uses same-origin cookies
    let get_plan = build_same_origin_fetch_plan(origin, "/v1/ui/spaces", HttpMethod::Get, None)
        .expect("same-origin GET allowed");
    assert_eq!(get_plan.credentials, FetchCredentialsMode::SameOrigin);
    assert_eq!(get_plan.url, "https://spaces.example.com/v1/ui/spaces");
    assert!(!get_plan.headers.contains_key("X-CSRF-Token"));

    // Mutating POST requires X-CSRF-Token (fail-closed)
    assert_eq!(
        build_same_origin_fetch_plan(origin, "/v1/ui/messages", HttpMethod::Post, None)
            .unwrap_err(),
        BrowserAdapterError::MissingCsrfToken
    );
    let post_plan = build_same_origin_fetch_plan(
        origin,
        "/v1/ui/messages",
        HttpMethod::Post,
        Some("csrf-secret-xyz"),
    )
    .expect("same-origin POST with CSRF allowed");
    assert_eq!(
        post_plan.headers.get("X-CSRF-Token").map(String::as_str),
        Some("csrf-secret-xyz")
    );

    // Cross-origin & protocol-relative URLs blocked
    assert!(matches!(
        build_same_origin_fetch_plan(
            origin,
            "https://evil.example.com/v1/ui/messages",
            HttpMethod::Post,
            Some("csrf"),
        ),
        Err(BrowserAdapterError::CrossOriginForbidden { .. })
    ));
    assert!(matches!(
        build_same_origin_fetch_plan(origin, "//evil.example.com/api", HttpMethod::Get, None),
        Err(BrowserAdapterError::CrossOriginForbidden { .. })
    ));

    // SSE Last-Event-ID + 410 Gone full resync
    let mut sse = BrowserSseAdapter::default();
    let frame = SseFrame {
        id: Some("evt-42".to_owned()),
        event: Some("run.state".to_owned()),
        data: r#"{"runId":"run-1","state":"running"}"#.to_owned(),
        retry_ms: None,
    };
    let _ = sse.on_frame(&frame, 10_000).expect("parse SSE frame");
    let stream_plan = sse
        .build_stream_request(origin, "general")
        .expect("build SSE stream request");
    assert_eq!(
        stream_plan.headers.get("Last-Event-ID").map(String::as_str),
        Some("evt-42")
    );

    // 410 Gone clears cursor and triggers full resync
    assert_eq!(
        sse.on_http_status(410, 7),
        BrowserSseAction::FullResyncRequired
    );
    assert!(sse.state.last_event_id().is_none());
}

#[test]
fn file_picker_limits_clipboard_safe_download_and_deep_links() {
    // File picker size limits
    let policy = AttachmentPickPolicy::default();
    let ok_files = validate_picked_files(
        &[PickedFileCandidate {
            file_name: "../../report.pdf".to_owned(),
            mime_type: "application/pdf".to_owned(),
            byte_len: 4096,
        }],
        &policy,
    )
    .expect("valid file");
    assert_eq!(ok_files[0].sanitized_name, "report.pdf");

    assert!(matches!(
        validate_picked_files(
            &[PickedFileCandidate {
                file_name: "huge.bin".to_owned(),
                mime_type: "application/octet-stream".to_owned(),
                byte_len: policy.max_file_bytes + 1,
            }],
            &policy,
        ),
        Err(BrowserAdapterError::FileTooLarge { .. })
    ));

    // Safe Object URL download refuses raw HTML / SVG / JS / WASM and disguised HTML
    for (name, mime, bytes) in [
        ("page.html", "text/html", b"<h1>hi</h1>".as_slice()),
        ("icon.svg", "image/svg+xml", b"<svg onload=alert(1)>".as_slice()),
        ("evil.js", "application/javascript", b"alert(1)".as_slice()),
        ("disguised.txt", "text/plain", b"<!DOCTYPE html><script>x()</script>".as_slice()),
        ("mod.bin", "application/octet-stream", b"\0asm\x01\x00\x00\x00".as_slice()),
    ] {
        assert!(
            matches!(
                prepare_safe_download(name, mime, bytes),
                Err(BrowserAdapterError::UnsafeDownloadBlocked { .. })
            ),
            "expected unsafe download to be blocked for {name}"
        );
    }

    let safe_dl = prepare_safe_download("summary.txt", "text/plain", b"Hello Spaces V8")
        .expect("plain text download allowed");
    assert_eq!(safe_dl.safe_mime_type, "text/plain");
    assert!(safe_dl.content_disposition.starts_with("attachment;"));

    let mut urls = ObjectUrlRegistry::default();
    urls.register("blob:https://spaces.example.com/abc".to_owned());
    assert_eq!(urls.drain_for_revoke().len(), 1);
    assert!(urls.is_empty());

    // Clipboard
    let clip = prepare_clipboard_text("Bearer secret-token-123", true).expect("clipboard ok");
    assert!(!clip.contains("secret-token-123"));

    // Deep link parser
    assert_eq!(
        parse_deep_link("#space/dev/releases").expect("space+channel link"),
        DeepLinkTarget::Space {
            space_id: "dev".to_owned(),
            channel_id: Some("releases".to_owned()),
        }
    );
    assert_eq!(
        parse_deep_link("#chat/chat-rust-wasm").expect("chat link"),
        DeepLinkTarget::Chat {
            chat_id: "chat-rust-wasm".to_owned(),
        }
    );
    assert!(parse_deep_link("#space/../etc/passwd").is_err());
    assert!(parse_deep_link("#space/<script>").is_err());
}
