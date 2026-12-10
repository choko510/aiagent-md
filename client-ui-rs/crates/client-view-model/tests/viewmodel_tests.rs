use client_theme::{
    BUILTIN_DARK_JSON, BUILTIN_LIGHT_JSON, ProtectedPalette, ProtectedShellInvariants,
    SafeStartController, SafeStartSource, builtin_dark, builtin_high_contrast, builtin_light,
    builtin_oled,
};
use client_ui_model::{ActionKind, ComponentKind, validate_surface_str};
use client_view_model::{
    ActiveRunIndicator, BrowserObservationState, BrowserObservationViewModel,
    BrowserTakeoverBanner, BrowserTakeoverState, ColorScheme, ComposerPlacement,
    DesignTokensProjection, GENERATED_SURFACE_MAX_Z_INDEX, HISTORY_HOVER_DELAY_MS,
    HistoryActionIntent, HistoryChatItemViewModel, HistoryOverlayViewModel, IME_PROCESS_KEY_CODE,
    ImeCompositionGuard, LayoutFormFactor, MarkdownBlock, MarkdownInline, NavDestination,
    OverlayTriggerMode, ProjectedNode, ProjectedProps, RightPanelTab, SafeStartBannerViewModel,
    SemanticRole, ShellActionIntent, SpaceRailOrientation, TRUSTED_SHELL_Z_INDEX, TableAlignment,
    TimelineLoadState, TrustedAuthStatus, TrustedShellViewModel, TrustedShellViolation,
    V8ShellViewModel, compute_virtual_window, escape_html, parse_markdown, project_surface,
    sanitize_markdown_url,
};
use serde_json::{Map, Value};
use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};

fn fixture_path(rel: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../ui-shared/fixtures")
        .join(rel)
}

fn collect_component_kinds(node: &ProjectedNode, acc: &mut HashSet<ComponentKind>) {
    acc.insert(node.component_type);
    for child in &node.children {
        collect_component_kinds(child, acc);
    }
}

fn find_node<'a>(node: &'a ProjectedNode, id: &str) -> Option<&'a ProjectedNode> {
    if node.id == id {
        return Some(node);
    }
    for child in &node.children {
        if let Some(found) = find_node(child, id) {
            return Some(found);
        }
    }
    None
}

#[test]
fn parity_projects_all_19_ir_v1_components_and_5_actions_from_valid_fixtures() {
    let usage_raw = fs::read_to_string(fixture_path("ir-v1/valid_usage_dashboard.json")).unwrap();
    let travel_raw =
        fs::read_to_string(fixture_path("ir-v1/valid_travel_itinerary_widget.json")).unwrap();

    let usage_res = validate_surface_str(&usage_raw);
    assert!(usage_res.valid, "usage fixture must be valid");
    let usage_surface = usage_res.value.unwrap();

    let travel_res = validate_surface_str(&travel_raw);
    assert!(travel_res.valid, "travel fixture must be valid");
    let travel_surface = travel_res.value.unwrap();

    let usage_proj = project_surface(&usage_surface).expect("usage projection");
    let travel_proj = project_surface(&travel_surface).expect("travel projection");

    // 1. All 19 ComponentKind variants covered across the valid fixtures
    let mut seen_components = HashSet::new();
    collect_component_kinds(&usage_proj.root, &mut seen_components);
    collect_component_kinds(&travel_proj.root, &mut seen_components);
    for kind in ComponentKind::ALL {
        assert!(
            seen_components.contains(&kind),
            "missing projected component kind: {kind:?}"
        );
    }
    assert_eq!(seen_components.len(), 19);

    // 2. All 5 ActionKind variants covered and validated via build_intent
    let mut seen_actions = HashSet::new();
    for act in &usage_proj.actions {
        seen_actions.insert(act.kind);
        let intent = act
            .build_intent("idem-usage-001", Map::new())
            .expect("valid usage action intent");
        assert_eq!(intent.action_id, act.action_id);
        assert_eq!(intent.kind, act.kind);
    }
    for act in &travel_proj.actions {
        seen_actions.insert(act.kind);
        let intent = act
            .build_intent("idem-travel-001", Map::new())
            .expect("valid travel action intent");
        assert_eq!(intent.action_id, act.action_id);
        assert_eq!(intent.kind, act.kind);
    }
    for kind in ActionKind::ALL {
        assert!(
            seen_actions.contains(&kind),
            "missing projected action kind: {kind:?}"
        );
    }
    assert_eq!(seen_actions.len(), 5);

    // 3. Data-model bindings resolved accurately
    let badge = find_node(&usage_proj.root, "status-badge").unwrap();
    assert_eq!(badge.semantic_role, SemanticRole::Status);
    assert!(matches!(
        &badge.props,
        ProjectedProps::Badge { label, tone } if label == "Nominal" && tone == "success"
    ));

    let progress = find_node(&usage_proj.root, "budget-progress").unwrap();
    assert_eq!(progress.semantic_role, SemanticRole::Progressbar);
    assert!(matches!(
        &progress.props,
        ProjectedProps::Progress {
            value: Some(v),
            max,
            ratio: Some(r),
            indeterminate: false,
            ..
        } if (*v - 68.0).abs() < 1e-6 && (*max - 100.0).abs() < 1e-6 && (*r - 0.68).abs() < 1e-4
    ));

    let toggle = find_node(&travel_proj.root, "tires-toggle").unwrap();
    assert_eq!(toggle.semantic_role, SemanticRole::Switch);
    assert!(matches!(
        &toggle.props,
        ProjectedProps::Toggle { checked: true, .. }
    ));

    let memo = find_node(&travel_proj.root, "memo-input").unwrap();
    assert_eq!(memo.semantic_role, SemanticRole::Textbox);
    assert!(matches!(
        &memo.props,
        ProjectedProps::TextInput { value, .. } if value == "金沢駅西側の立体駐車場を優先"
    ));

    // 4. RichText markdown parsed safely into data-only blocks
    let rich = find_node(&travel_proj.root, "route-summary-md").unwrap();
    assert_eq!(rich.semantic_role, SemanticRole::Article);
    if let ProjectedProps::RichText {
        markdown_blocks, ..
    } = &rich.props
    {
        assert!(!markdown_blocks.is_empty());
        let has_https_link = markdown_blocks.iter().any(|b| match b {
            MarkdownBlock::Paragraph { inlines } => inlines.iter().any(|i| {
                matches!(
                    i,
                    MarkdownInline::Link { url, .. } if url == "https://example.invalid/road-guide"
                )
            }),
            _ => false,
        });
        assert!(has_https_link);
    } else {
        panic!("expected RichText props");
    }

    // 5. Generated surface Z-index is strictly below Trusted Shell
    assert!(usage_proj.z_index <= GENERATED_SURFACE_MAX_Z_INDEX);
    assert!(travel_proj.z_index <= GENERATED_SURFACE_MAX_Z_INDEX);
}

#[test]
fn markdown_safe_parser_blocks_xss_and_unsafe_schemes_while_supporting_rich_syntax() {
    let md = r#"# Title

Paragraph with **bold**, *italic*, `inline_code`, and [Safe](https://example.com/docs).

Bad links: [JS](javascript:alert(1)) [Data](data:text/html,<script>alert(1)</script>) [Smuggled](java	script:alert(1)) [File](file:///etc/passwd)

Raw HTML: <script>alert("xss")</script><img src=x onerror=alert(1)>

```rust
fn main() { println!("<ok>"); }
```

| Model | Latency | Cost |
| :--- | :---: | ---: |
| claude | 120ms | $0.01 |

- first item
- second item

1. step one
2. step two
"#;

    let blocks = parse_markdown(md);

    // Heading
    assert!(matches!(
        &blocks[0],
        MarkdownBlock::Heading { level: 1, .. }
    ));

    // Safe link kept
    assert!(blocks.iter().any(|b| match b {
        MarkdownBlock::Paragraph { inlines } => inlines.iter().any(|i| {
            matches!(i, MarkdownInline::Link { label, url } if label == "Safe" && url == "https://example.com/docs")
        }),
        _ => false,
    }));

    // NO unsafe link schemes anywhere in the AST
    for block in &blocks {
        if let MarkdownBlock::Paragraph { inlines } = block {
            for inline in inlines {
                if let MarkdownInline::Link { url, .. } = inline {
                    assert!(
                        url.starts_with("https://") || url.starts_with("http://"),
                        "unsafe link leaked into AST: {url}"
                    );
                }
            }
        }
    }

    // Direct URL sanitizer checks
    assert_eq!(
        sanitize_markdown_url("https://example.com/a?b=1"),
        Some("https://example.com/a?b=1".to_string())
    );
    assert_eq!(
        sanitize_markdown_url("http://localhost:8080/health"),
        Some("http://localhost:8080/health".to_string())
    );
    assert_eq!(sanitize_markdown_url("javascript:alert(1)"), None);
    assert_eq!(sanitize_markdown_url("JAVASCRIPT:alert(1)"), None);
    assert_eq!(sanitize_markdown_url("data:text/html,hi"), None);
    assert_eq!(sanitize_markdown_url("vbscript:msgbox(1)"), None);
    assert_eq!(sanitize_markdown_url("file:///etc/passwd"), None);
    assert_eq!(sanitize_markdown_url("//evil.example/x"), None);

    // Code block, Table, BulletList, OrderedList all parsed
    assert!(blocks.iter().any(|b| matches!(
        b,
        MarkdownBlock::CodeBlock { language: Some(lang), code }
            if lang == "rust" && code.contains("println!")
    )));
    assert!(blocks.iter().any(|b| matches!(
        b,
        MarkdownBlock::Table { alignments, rows, .. }
            if alignments == &[TableAlignment::Left, TableAlignment::Center, TableAlignment::Right]
                && rows.len() == 1
    )));
    assert!(
        blocks
            .iter()
            .any(|b| matches!(b, MarkdownBlock::BulletList { items } if items.len() == 2))
    );
    assert!(
        blocks.iter().any(
            |b| matches!(b, MarkdownBlock::OrderedList { start: 1, items } if items.len() == 2)
        )
    );

    // HTML escaping helper neutralizes tags
    assert_eq!(
        escape_html(r#"<script>alert("x")</script>"#),
        "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;"
    );
}

#[test]
fn trusted_shell_enforces_immutable_z_order_reserved_region_and_safe_start_banner() {
    let invariants = ProtectedShellInvariants::builtin_default();
    let mut shell = TrustedShellViewModel::new(
        TrustedAuthStatus::Authenticated {
            principal_label: "alice@workspace".to_string(),
            tenant_id: "t-1".to_string(),
            workspace_id: "w-1".to_string(),
        },
        &invariants,
    );

    assert_eq!(shell.boundary.z_index, TRUSTED_SHELL_Z_INDEX);
    assert!(shell.verify_invariants().is_ok());

    // Any generated surface Z-index is strictly below Trusted Shell
    let clamped = TrustedShellViewModel::clamp_generated_surface_z_index(u32::MAX);
    assert_eq!(clamped, GENERATED_SURFACE_MAX_Z_INDEX);
    assert!(!shell.is_obscured_by_surface(clamped));
    assert!(shell.is_obscured_by_surface(TRUSTED_SHELL_Z_INDEX));

    // Tampering with invariants is detected by verify_invariants and repaired by enforce_invariants
    shell.boundary.z_index = 500;
    assert_eq!(
        shell.verify_invariants(),
        Err(TrustedShellViolation::ZOrderBreached)
    );
    shell.enforce_invariants(&invariants);
    assert!(shell.verify_invariants().is_ok());

    shell.emergency_stop.visible = false;
    assert_eq!(
        shell.verify_invariants(),
        Err(TrustedShellViolation::EmergencyStopHidden)
    );
    shell.enforce_invariants(&invariants);
    assert!(shell.emergency_stop.visible);

    shell.boundary.allow_generated_surface_overlap = true;
    assert_eq!(
        shell.verify_invariants(),
        Err(TrustedShellViolation::GeneratedSurfaceOverlapAllowed)
    );
    shell.enforce_invariants(&invariants);
    assert!(shell.verify_invariants().is_ok());

    // Safe-Start recovery banner integration via in-memory SafeStartController (WASM/Mobile safe)
    let ctrl = SafeStartController::in_memory();
    let seed = ctrl.begin_startup(Some(BUILTIN_DARK_JSON));
    ctrl.mark_startup_succeeded(&seed.snapshot).unwrap();
    let _crashed = ctrl.begin_startup(Some(BUILTIN_LIGHT_JSON)); // no mark_startup_succeeded
    let recovered = ctrl.begin_startup(Some(BUILTIN_LIGHT_JSON));
    assert!(recovered.recovered_from_crash);
    assert_eq!(recovered.source, SafeStartSource::LastKnownGood);

    let banner = SafeStartBannerViewModel::from_outcome(&recovered)
        .expect("recovery banner must appear after crash recovery");
    assert!(banner.recovered_from_crash);
    assert_eq!(banner.quarantined_count, 1);
    assert!(banner.can_reset_quarantine);
    shell.safe_start_banner = Some(banner);

    // Independent Browser Takeover UI in Trusted Shell
    shell.browser_takeover = BrowserTakeoverBanner {
        state: BrowserTakeoverState::Active {
            session_id: "sess-42".to_string(),
            safe_origin: "https://portal.example.com".to_string(),
            operator_label: "alice".to_string(),
        },
        can_start: false,
        can_complete: true,
        can_abort: true,
    };
    assert!(shell.verify_invariants().is_ok());
}

#[test]
fn v8_shell_states_snapshots_virtual_scroll_ime_guard_and_fail_closed_observation() {
    let dark = builtin_dark();
    let tokens = DesignTokensProjection::from_theme(&dark);
    let trusted = TrustedShellViewModel::default();
    let mut vm = V8ShellViewModel::new(LayoutFormFactor::Mobile, tokens, trusted);

    // 1. Mobile Discord-style layout: LeftVertical Space rail + channel drawer flag
    assert_eq!(
        vm.mobile_layout.space_rail_orientation,
        SpaceRailOrientation::LeftVertical
    );
    assert_eq!(vm.nav_rail.orientation, SpaceRailOrientation::LeftVertical);
    vm.mobile_layout.channel_drawer_open = true;
    assert!(vm.nav_rail.console_entry_enabled);
    assert!(vm.nav_rail.ntlint_entry_enabled);
    assert!(vm.nav_rail.marketplace_entry_enabled);
    assert!(vm.nav_rail.device_entry_enabled);
    vm.nav_rail.active_destination = NavDestination::Spaces;

    // 2. History overlay (200ms hover / tap + search + pinned-first + intents)
    vm.history_overlay = HistoryOverlayViewModel {
        open: true,
        hover_delay_ms: HISTORY_HOVER_DELAY_MS,
        trigger_mode: Some(OverlayTriggerMode::Hover200ms),
        search_query: "travel".to_string(),
        include_archived: false,
        items: vec![
            HistoryChatItemViewModel {
                chat_id: "c-1".into(),
                title: "Travel draft".into(),
                pinned: false,
                archived: false,
                updated_at: "2026-12-07T01:00:00Z".into(),
                selected: false,
                preview_snippet: None,
            },
            HistoryChatItemViewModel {
                chat_id: "c-2".into(),
                title: "Pinned Travel".into(),
                pinned: true,
                archived: false,
                updated_at: "2026-12-07T02:00:00Z".into(),
                selected: true,
                preview_snippet: Some("Kanazawa".into()),
            },
            HistoryChatItemViewModel {
                chat_id: "c-3".into(),
                title: "Archived Travel".into(),
                pinned: false,
                archived: true,
                updated_at: "2026-12-06T00:00:00Z".into(),
                selected: false,
                preview_snippet: None,
            },
        ],
    };
    let visible = vm.history_overlay.visible_items();
    assert_eq!(visible.len(), 2);
    assert_eq!(visible[0].chat_id, "c-2"); // pinned first
    assert_eq!(visible[1].chat_id, "c-1");

    // 3. Composer placement + IME preedit guard
    assert_eq!(vm.composer.placement, ComposerPlacement::CenteredEmptyChat);
    vm.composer.sync_placement(true);
    assert_eq!(vm.composer.placement, ComposerPlacement::PinnedBottom);

    let mut ime = ImeCompositionGuard::default();
    assert!(ime.should_submit_on_enter(false, None, 1000));
    assert!(!ime.should_submit_on_enter(true, None, 1000)); // Shift+Enter
    assert!(!ime.should_submit_on_enter(false, Some(IME_PROCESS_KEY_CODE), 1000)); // Android 229
    ime.on_composition_start();
    ime.on_composition_update("にほんご");
    assert!(!ime.should_submit_on_enter(false, None, 1010));
    ime.on_composition_end(1020);
    assert!(!ime.should_submit_on_enter(false, None, 1050)); // Safari 50ms guard
    assert!(ime.should_submit_on_enter(false, None, 1100)); // After guard window

    // 4. 10,000-message virtual scroll window
    let heights: Vec<f32> = (0..10_000)
        .map(|i| if i % 5 == 0 { 120.0 } else { 64.0 })
        .collect();
    let window = compute_virtual_window(&heights, 350_000.0, 800.0, 4);
    assert_eq!(window.total_items, 10_000);
    assert!(window.visible_end > window.visible_start);
    assert!(window.visible_end - window.visible_start <= 25);
    assert!(window.top_spacer_px > 0.0);
    assert!(window.bottom_spacer_px > 0.0);
    vm.timeline.virtual_window = window;

    // 5. All timeline states serialize cleanly into deterministic JSON snapshots
    let states = vec![
        TimelineLoadState::Empty,
        TimelineLoadState::Loading,
        TimelineLoadState::Ready,
        TimelineLoadState::Offline { cached_count: 12 },
        TimelineLoadState::Stale {
            reason: "stream disconnected".into(),
        },
        TimelineLoadState::Error {
            code: "HTTP_503".into(),
            message: "Backend unavailable".into(),
            recoverable: true,
        },
    ];
    for st in states {
        vm.timeline.load_state = st.clone();
        let json = serde_json::to_string(&vm).expect("serialize V8ShellViewModel snapshot");
        let parsed: V8ShellViewModel =
            serde_json::from_str(&json).expect("deserialize V8ShellViewModel snapshot");
        assert_eq!(parsed.timeline.load_state, st);
    }

    // 6. Streaming indicator & ShellActionIntent serialization
    vm.timeline.streaming.active_runs.push(ActiveRunIndicator {
        run_id: "run-1".into(),
        task_id: "task-1".into(),
        state: "running".into(),
        reply_to_message_id: Some("msg-1".into()),
        streamed_chars: 128,
        can_stop: true,
    });
    assert!(vm.timeline.streaming.is_streaming());

    let intents = vec![
        ShellActionIntent::SendPrompt {
            channel_id: Some("ch-1".into()),
            text: "Hello".into(),
            model_id: Some("claude-sonnet-4".into()),
            attachment_ids: vec![],
        },
        ShellActionIntent::OpenChannel {
            space_id: "sp-1".into(),
            channel_id: "ch-1".into(),
        },
        ShellActionIntent::OpenArtifact {
            artifact_id: "art-1".into(),
        },
        ShellActionIntent::ApproveRequest {
            approval_id: "appr-1".into(),
            request_sha256: "abc".into(),
            approved: true,
        },
        ShellActionIntent::TriggerWatch {
            watch_id: "watch-1".into(),
        },
        ShellActionIntent::HistoryAction(HistoryActionIntent::Rename {
            chat_id: "c-1".into(),
            new_title: "Renamed".into(),
        }),
    ];
    for intent in intents {
        let ser = serde_json::to_string(&intent).unwrap();
        let de: ShellActionIntent = serde_json::from_str(&ser).unwrap();
        assert_eq!(de, intent);
    }

    // 7. Browser Live Observation fail-closed wipe tests
    vm.right_panel.open = true;
    vm.right_panel.active_tab = RightPanelTab::BrowserObservation;
    vm.right_panel.browser_observation = BrowserObservationViewModel {
        state: BrowserObservationState::Live {
            session_id: "sess-1".into(),
            subscription_id: "sub-1".into(),
            tab_id: "tab-1".into(),
            safe_origin: "https://example.com".into(),
            frame_seq: 7,
            captured_at: "2026-12-07T02:00:00Z".into(),
            width: 1280,
            height: 720,
            mime_type: "image/jpeg".into(),
            frame_bytes: Some(vec![0xff, 0xd8, 0xff, 0xd9]),
            paused: false,
        },
    };
    assert!(vm.right_panel.browser_observation.has_image_data());
    assert!(
        vm.right_panel
            .browser_observation
            .fail_closed_notice()
            .is_none()
    );

    // STALE -> wiped, no image data
    vm.right_panel
        .browser_observation
        .wipe_stale("sess-1", "lease expired");
    assert!(!vm.right_panel.browser_observation.has_image_data());
    assert!(
        vm.right_panel
            .browser_observation
            .fail_closed_notice()
            .unwrap()
            .contains("STALE")
    );
    let stale_json = serde_json::to_string(&vm.right_panel.browser_observation).unwrap();
    assert!(!stale_json.contains("frame_bytes"));

    // PRIVACY_BLOCKED -> wiped, no image data
    vm.right_panel
        .browser_observation
        .wipe_privacy_blocked("sess-1", "password input detected");
    assert!(!vm.right_panel.browser_observation.has_image_data());
    assert!(
        vm.right_panel
            .browser_observation
            .fail_closed_notice()
            .unwrap()
            .contains("PRIVACY_BLOCKED")
    );

    // REVOKED -> wiped, no image data
    vm.right_panel
        .browser_observation
        .wipe_revoked("sess-1", "session revoked");
    assert!(!vm.right_panel.browser_observation.has_image_data());
    assert!(
        vm.right_panel
            .browser_observation
            .fail_closed_notice()
            .unwrap()
            .contains("REVOKED")
    );

    // HUMAN_TAKEOVER_ACTIVE -> wiped, no image data
    vm.right_panel
        .browser_observation
        .wipe_takeover_active("sess-1");
    assert!(!vm.right_panel.browser_observation.has_image_data());
    assert!(
        vm.right_panel
            .browser_observation
            .fail_closed_notice()
            .unwrap()
            .contains("HUMAN_TAKEOVER_ACTIVE")
    );
}

#[test]
fn design_tokens_projection_matches_v8_css_vars_and_numeric_palette() {
    let tokens_fixture_raw = fs::read_to_string(fixture_path("v8/tokens_v8.json")).unwrap();
    let fixture_doc: Value = serde_json::from_str(&tokens_fixture_raw).unwrap();

    let cases = [
        ("dark", builtin_dark(), ColorScheme::Dark),
        ("light", builtin_light(), ColorScheme::Light),
        ("oled", builtin_oled(), ColorScheme::Dark),
        ("high_contrast", builtin_high_contrast(), ColorScheme::Dark),
    ];

    for (key, snap, expected_scheme) in cases {
        let proj = DesignTokensProjection::from_theme(&snap);
        assert_eq!(proj.theme_id, snap.id);
        assert_eq!(proj.color_scheme, expected_scheme);

        // Verify all 12 V8 core CSS custom properties match tokens_v8.json exactly
        let expected_vars = fixture_doc["themes"][key]["cssVars"].as_object().unwrap();
        for (var_name, expected_val) in expected_vars {
            let actual = proj
                .css_custom_properties
                .get(var_name)
                .unwrap_or_else(|| panic!("missing CSS var {var_name} for {key}"));
            assert_eq!(
                actual,
                expected_val.as_str().unwrap(),
                "CSS var mismatch for {key}.{var_name}"
            );
        }

        // Verify numeric tokens match ThemeSnapshot 1-to-1
        assert_eq!(proj.numeric.colors.background, snap.palette.background);
        assert_eq!(proj.numeric.colors.text, snap.palette.text);
        assert_eq!(proj.numeric.spacing.md, snap.spacing.md);
        assert_eq!(proj.numeric.radii.card, snap.radii.card);
        assert_eq!(
            proj.numeric.protected_shell.palette.stop_bg,
            ProtectedPalette::BUILTIN.stop_bg
        );
        assert_eq!(proj.numeric.protected_shell.protected_button_opacity, 1.0);

        // Verify :root CSS block output
        let css_block = proj.to_css_root_block();
        assert!(css_block.starts_with(":root {\n"));
        assert!(css_block.contains("--aiagent-color-background:"));
        assert!(css_block.contains("--aiagent-space-md:"));
        assert!(css_block.contains("--aiagent-protected-stop-bg: #b91c1c;"));
        assert!(css_block.contains("--aiagent-protected-button-opacity: 1;"));
        assert!(css_block.ends_with("}\n"));
    }
}
