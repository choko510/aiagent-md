use client_core::{AppState, Effect, ObserveFrameMeta};
use client_mobile_shell::{
    ChannelDrawerPresentation, KeyboardInset, LayoutInvariantViolation, LifecycleCommand,
    MOBILE_SHELL_CSP, MobileLifecycleController, MobileLifecycleEvent, MobileLifecycleState,
    MobileNavConfig, MobileNavigationState, MobilePlatform, MobileShellRenderInput,
    MobileThemePreset, MobileTimelineMessage, ProtectedOperation, ProtectedOperationDenied,
    SafeAreaInsets, SpaceRailPlacement, TapTargetSpec, compute_composer_geometry,
    render_mobile_shell_asset, render_mobile_shell_html, validate_space_rail, validate_tap_target,
};
use client_view_model::{
    ChannelDrawerEdge, ChannelItemViewModel, SpaceRailItemViewModel, SpaceRailOrientation,
    TrustedApprovalBanner, TrustedAuthStatus,
};

#[test]
fn discord_left_vertical_space_rail_and_channel_drawer_contract() {
    let mut config = MobileNavConfig::discord_default(MobilePlatform::Ios);
    config.space_rail_width_px = 64.0; // exact minimum boundary
    let mut nav = MobileNavigationState::new_validated(config).expect("64px left rail must pass");

    assert_eq!(
        nav.space_rail_orientation,
        SpaceRailOrientation::LeftVertical
    );
    assert!(nav.space_rail_width_px >= 64.0);
    assert!(nav.space_rail_visible);
    assert_eq!(nav.channel_drawer_edge, ChannelDrawerEdge::Left);
    assert_eq!(
        nav.channel_drawer_presentation,
        ChannelDrawerPresentation::SlideInOverlay
    );
    assert!(!nav.channel_drawer_open);

    // Selecting a Space opens the slide-in channel drawer on mobile.
    nav.select_space("space-eng");
    assert_eq!(nav.active_space_id.as_deref(), Some("space-eng"));
    assert!(nav.channel_drawer_open);

    let vm = nav.to_view_model();
    assert_eq!(
        vm.space_rail_orientation,
        SpaceRailOrientation::LeftVertical
    );
    assert_eq!(vm.channel_drawer_edge, ChannelDrawerEdge::Left);
    assert!(vm.channel_drawer_open);

    // Selecting a Channel closes the drawer to keep the timeline unobstructed.
    nav.select_channel("space-eng", "chan-general");
    assert_eq!(nav.active_channel_id.as_deref(), Some("chan-general"));
    assert!(!nav.channel_drawer_open);
}

#[test]
fn top_horizontal_server_rail_is_explicitly_forbidden() {
    let err = validate_space_rail(SpaceRailPlacement::TopHorizontal, 72.0)
        .expect_err("top-horizontal server rail must be rejected");
    assert_eq!(
        err,
        LayoutInvariantViolation::TopHorizontalServerRailForbidden
    );

    let mut config = MobileNavConfig::discord_default(MobilePlatform::Android);
    config.space_rail_placement = SpaceRailPlacement::TopHorizontal;
    let nav_err = MobileNavigationState::new_validated(config)
        .expect_err("config with top-horizontal rail must fail closed");
    assert_eq!(
        nav_err,
        LayoutInvariantViolation::TopHorizontalServerRailForbidden
    );

    // Narrow left vertical rail (< 64px) is also rejected fail-closed.
    let narrow_err = validate_space_rail(SpaceRailPlacement::LeftVertical, 63.99)
        .expect_err("rail narrower than 64px must be rejected");
    assert!(matches!(
        narrow_err,
        LayoutInvariantViolation::SpaceRailTooNarrow { .. }
    ));

    // Other non-Discord placements are also rejected.
    assert!(matches!(
        validate_space_rail(SpaceRailPlacement::BottomHorizontal, 68.0),
        Err(LayoutInvariantViolation::UnsupportedSpaceRailPlacement {
            placement: SpaceRailPlacement::BottomHorizontal
        })
    ));
}

#[test]
fn tap_target_boundary_enforcement_ios_44pt_and_android_48dp() {
    // iOS: 44.0pt PASS, < 44.0pt FAIL
    assert!(
        validate_tap_target(MobilePlatform::Ios, &TapTargetSpec::new("send", 44.0, 44.0)).is_ok()
    );
    let ios_small_w = validate_tap_target(
        MobilePlatform::Ios,
        &TapTargetSpec::new("send", 43.99, 44.0),
    )
    .expect_err("43.99pt width must fail on iOS");
    assert!(matches!(
        ios_small_w,
        LayoutInvariantViolation::TapTargetTooSmall {
            platform: MobilePlatform::Ios,
            min_required,
            ..
        } if (min_required - 44.0).abs() < f32::EPSILON
    ));
    assert!(
        validate_tap_target(
            MobilePlatform::Ios,
            &TapTargetSpec::new("send", 44.0, 43.99)
        )
        .is_err()
    );

    // Android: 48.0dp PASS, < 48.0dp FAIL (including 44.0dp which passes iOS but fails Android!)
    assert!(
        validate_tap_target(
            MobilePlatform::Android,
            &TapTargetSpec::new("approve", 48.0, 48.0)
        )
        .is_ok()
    );
    let android_44 = validate_tap_target(
        MobilePlatform::Android,
        &TapTargetSpec::new("approve", 44.0, 44.0),
    )
    .expect_err("44dp must fail on Android");
    assert!(matches!(
        android_44,
        LayoutInvariantViolation::TapTargetTooSmall {
            platform: MobilePlatform::Android,
            min_required,
            ..
        } if (min_required - 48.0).abs() < f32::EPSILON
    ));
    assert!(
        validate_tap_target(
            MobilePlatform::Android,
            &TapTargetSpec::new("approve", 47.99, 48.0)
        )
        .is_err()
    );

    // NaN / Infinity fail closed.
    assert!(
        validate_tap_target(
            MobilePlatform::Ios,
            &TapTargetSpec::new("bad", f32::NAN, 44.0)
        )
        .is_err()
    );
    assert!(
        validate_tap_target(
            MobilePlatform::Android,
            &TapTargetSpec::new("bad", 48.0, f32::INFINITY)
        )
        .is_err()
    );
}

#[test]
fn safe_area_and_keyboard_inset_composer_positioning() {
    let safe = SafeAreaInsets::new(47.0, 0.0, 34.0, 0.0);

    // Keyboard hidden: composer sits directly above bottom safe area (home indicator).
    let hidden = compute_composer_geometry(390.0, 844.0, safe, KeyboardInset::hidden(), 52.0, 64.0)
        .expect("valid geometry");
    assert!(!hidden.keyboard_active);
    assert!((hidden.bottom_offset - 34.0).abs() < f32::EPSILON);
    assert!((hidden.available_timeline_height - (844.0 - 47.0 - 52.0 - 34.0 - 64.0)).abs() < 1e-3);

    // Keyboard visible (312px): keyboard overlaps bottom safe area rather than double-stacking.
    let shown = compute_composer_geometry(
        390.0,
        844.0,
        safe,
        KeyboardInset::visible(312.0),
        52.0,
        64.0,
    )
    .expect("valid keyboard geometry");
    assert!(shown.keyboard_active);
    assert!((shown.bottom_offset - 312.0).abs() < f32::EPSILON);
    assert!((shown.available_timeline_height - (844.0 - 47.0 - 52.0 - 312.0 - 64.0)).abs() < 1e-3);

    // Negative inset rejected fail-closed.
    assert!(matches!(
        compute_composer_geometry(
            390.0,
            844.0,
            SafeAreaInsets::new(-1.0, 0.0, 0.0, 0.0),
            KeyboardInset::hidden(),
            52.0,
            64.0
        ),
        Err(LayoutInvariantViolation::NegativeInset { .. })
    ));
}

#[test]
fn background_disconnects_sse_and_observe_ws_and_immediately_wipes_frames() {
    let mut ctrl = MobileLifecycleController::new(1, 0);
    let mut app_state = AppState::default();

    // Populate both local lifecycle frame buffer and client-core BrowserObserveState.
    assert!(ctrl.store_observe_frame_bytes(vec![0xDE, 0xAD, 0xBE, 0xEF]));
    assert_eq!(ctrl.observe_frame_bytes().len(), 4);

    app_state.browser_observe.production_hard_off = false;
    app_state.browser_observe.bind_scope(
        "task-1".to_owned(),
        "sess-1".to_owned(),
        "sub-1".to_owned(),
        0,
    );
    app_state.browser_observe.freshness = client_core::ObserveFreshness::Live;
    let ingested = app_state.browser_observe.ingest_frame(
        "task-1",
        0,
        ObserveFrameMeta {
            session_id: "sess-1".to_owned(),
            subscription_id: "sub-1".to_owned(),
            tab_id: "tab-1".to_owned(),
            frame_seq: 1,
            captured_at: "2026-12-08T13:00:00Z".to_owned(),
            width: 390,
            height: 844,
            mime_type: "image/jpeg".to_owned(),
            session_generation: 1,
            page_generation: 1,
            safe_origin: Some("https://example.com".to_owned()),
        },
        vec![1, 2, 3, 4],
    );
    assert!(ingested.is_ok());
    assert!(app_state.browser_observe.has_frame());

    let (cmds, _core_effects) = ctrl.handle_event_with_app_state(
        MobileLifecycleEvent::EnterBackground {
            reason: Some("os_did_enter_background".to_owned()),
        },
        &mut app_state,
    );

    assert_eq!(ctrl.state(), &MobileLifecycleState::Backgrounded);
    assert!(cmds.contains(&LifecycleCommand::DisconnectSseStream));
    assert!(cmds.contains(&LifecycleCommand::DisconnectObserveWebSocket));
    assert!(cmds.contains(&LifecycleCommand::WipeObserveFrameMemory));
    assert!(
        cmds.iter()
            .any(|c| matches!(c, LifecycleCommand::LockProtectedActions { .. }))
    );

    // Both local raw bytes and client-core observe buffer must be immediately wiped.
    assert!(ctrl.observe_frame_bytes().is_empty());
    assert!(!app_state.browser_observe.has_frame());
    assert!(app_state.browser_observe.frame_bytes().is_empty());

    // New frames arriving while backgrounded are refused.
    assert!(!ctrl.store_observe_frame_bytes(vec![9, 9, 9]));
    assert!(ctrl.observe_frame_bytes().is_empty());

    // Protected operations are denied while backgrounded.
    assert_eq!(
        ctrl.check_protected_operation(ProtectedOperation::SubmitApprovalDecision),
        Err(ProtectedOperationDenied::Backgrounded {
            operation: ProtectedOperation::SubmitApprovalDecision
        })
    );
    assert_eq!(
        ctrl.check_protected_operation(ProtectedOperation::SendMessage),
        Err(ProtectedOperationDenied::Backgrounded {
            operation: ProtectedOperation::SendMessage
        })
    );
}

#[test]
fn resume_requires_reauthorization_and_snapshot_reload_and_locks_protected_ops() {
    let mut ctrl = MobileLifecycleController::new(3, 1);

    let _ = ctrl.handle_event(MobileLifecycleEvent::EnterBackground { reason: None });
    let resume_cmds = ctrl.handle_event(MobileLifecycleEvent::EnterForeground);

    assert_eq!(
        ctrl.state(),
        &MobileLifecycleState::Resuming {
            reauth_required: true,
            snapshot_sync_required: true,
        }
    );
    assert!(
        resume_cmds
            .iter()
            .any(|c| matches!(c, LifecycleCommand::RequireReauthorization { .. }))
    );
    assert!(resume_cmds.iter().any(|c| matches!(
        c,
        LifecycleCommand::ReloadSnapshot {
            session_epoch: 3,
            ..
        }
    )));
    assert!(ctrl.is_protected_actions_locked());

    // Both approval and send are locked until reauthorization completes.
    assert_eq!(
        ctrl.check_protected_operation(ProtectedOperation::SubmitApprovalDecision),
        Err(ProtectedOperationDenied::ReauthorizationPending {
            operation: ProtectedOperation::SubmitApprovalDecision
        })
    );
    assert_eq!(
        ctrl.check_protected_operation(ProtectedOperation::SendMessage),
        Err(ProtectedOperationDenied::ReauthorizationPending {
            operation: ProtectedOperation::SendMessage
        })
    );

    // Stale epoch reauth is ignored fail-closed.
    let stale_cmds = ctrl.handle_event(MobileLifecycleEvent::ReauthorizationCompleted {
        session_epoch: 2,
        revocation_epoch: 1,
    });
    assert!(stale_cmds.is_empty());
    assert!(ctrl.is_protected_actions_locked());

    // Valid reauthorization unlocks protected actions; snapshot sync completes transition to ForegroundActive.
    let reauth_cmds = ctrl.handle_event(MobileLifecycleEvent::ReauthorizationCompleted {
        session_epoch: 4,
        revocation_epoch: 1,
    });
    assert!(reauth_cmds.contains(&LifecycleCommand::UnlockProtectedActions));
    assert!(!ctrl.is_protected_actions_locked());
    assert!(
        ctrl.check_protected_operation(ProtectedOperation::SendMessage)
            .is_ok()
    );
    assert!(
        ctrl.check_protected_operation(ProtectedOperation::SubmitApprovalDecision)
            .is_ok()
    );
    assert!(ctrl.is_snapshot_sync_pending());

    let _ = ctrl.handle_event(MobileLifecycleEvent::SnapshotReloaded { session_epoch: 4 });
    assert_eq!(ctrl.state(), &MobileLifecycleState::ForegroundActive);
    assert!(!ctrl.is_snapshot_sync_pending());
}

#[test]
fn revocation_epoch_advanced_immediately_purges_and_requires_reauth() {
    let mut ctrl = MobileLifecycleController::new(2, 5);
    let mut app_state = AppState::default();
    assert!(ctrl.store_observe_frame_bytes(vec![0xAA, 0xBB]));

    let (cmds, core_effects) = ctrl.handle_event_with_app_state(
        MobileLifecycleEvent::RevocationEpochAdvanced {
            new_revocation_epoch: 6,
        },
        &mut app_state,
    );

    assert!(matches!(
        ctrl.state(),
        MobileLifecycleState::ReauthorizationRequired { .. }
    ));
    assert_eq!(ctrl.revocation_epoch(), 6);
    assert_eq!(ctrl.session_epoch(), 3);
    assert!(ctrl.observe_frame_bytes().is_empty());
    assert!(ctrl.is_protected_actions_locked());

    assert!(cmds.contains(&LifecycleCommand::DisconnectSseStream));
    assert!(cmds.contains(&LifecycleCommand::DisconnectObserveWebSocket));
    assert!(cmds.contains(&LifecycleCommand::WipeObserveFrameMemory));
    assert!(
        cmds.iter()
            .any(|c| matches!(c, LifecycleCommand::PurgeSensitiveCaches { .. }))
    );
    assert!(
        cmds.iter()
            .any(|c| matches!(c, LifecycleCommand::RequireReauthorization { .. }))
    );

    // Core reducer logout_and_purge also emits transport & secret-store purges.
    assert!(core_effects.contains(&Effect::CloseSseStream));
    assert!(core_effects.contains(&Effect::CloseBrowserObserveSocket));
    assert!(core_effects.contains(&Effect::PurgeSecretStore));
}

#[test]
fn html_shell_escapes_xss_and_has_zero_inline_scripts_and_zero_react() {
    let mut nav = MobileNavigationState::new_validated(MobileNavConfig::discord_default(
        MobilePlatform::Android,
    ))
    .expect("valid android nav");
    nav.select_space("space-1");

    let ctrl = MobileLifecycleController::new(1, 0);
    let mut input = MobileShellRenderInput::new(MobileThemePreset::Dark, nav, &ctrl);
    input.app_title = "Spaces <script>alert('title')</script>".to_owned();
    input.trusted_shell.auth_status = TrustedAuthStatus::Authenticated {
        principal_label: "alice\" onmouseover=\"alert(1)".to_owned(),
        tenant_id: "tenant-1".to_owned(),
        workspace_id: "ws-1".to_owned(),
    };
    input
        .trusted_shell
        .pending_approvals
        .push(TrustedApprovalBanner {
            approval_id: "apr-<1>".to_owned(),
            tool_key: "shell.exec".to_owned(),
            summary: "Run <img src=x onerror=alert(2)>".to_owned(),
            request_sha256: "abc123".to_owned(),
            requires_explicit_confirm: true,
        });
    input.spaces.push(SpaceRailItemViewModel {
        space_id: "sp\"1".to_owned(),
        name: "<script>evil()</script>".to_owned(),
        monogram: "<S>".to_owned(),
        selected: true,
        unread_count: 2,
        archived: false,
    });
    input.channels.push(ChannelItemViewModel {
        channel_id: "ch-1".to_owned(),
        space_id: "sp\"1".to_owned(),
        name: "ops&<b>deploy</b>".to_owned(),
        selected: true,
        unread_count: 0,
        archived: false,
    });
    input.active_channel_title = "ops&<b>deploy</b>".to_owned();
    input.messages.push(MobileTimelineMessage {
        message_id: "m-1".to_owned(),
        author_name: "Bob <script>x</script>".to_owned(),
        role: "user".to_owned(),
        content: "Hello <script>alert('xss')</script> & \"friends\"".to_owned(),
        created_at: "2026-12-08T13:00:00Z".to_owned(),
    });
    input.composer_draft = "</textarea><script>pwn()</script>".to_owned();

    let asset = render_mobile_shell_asset(&input).expect("html asset must render");
    assert_eq!(asset.mime_type, "text/html");
    assert_eq!(asset.csp_header, MOBILE_SHELL_CSP);

    let html = String::from_utf8(asset.body).expect("valid utf8 html");
    let lower = html.to_ascii_lowercase();

    // Zero inline <script> tags and zero React runtime references.
    assert!(
        !lower.contains("<script"),
        "HTML must not contain raw <script> tags"
    );
    assert!(!lower.contains("react-dom"));
    assert!(!lower.contains("__react"));
    assert!(html.contains(MOBILE_SHELL_CSP));

    // Escaped user strings must appear safely encoded.
    assert!(html.contains("&lt;script&gt;alert(&#39;xss&#39;)&lt;/script&gt;"));
    assert!(html.contains("&lt;/textarea&gt;&lt;script&gt;pwn()&lt;/script&gt;"));
    assert!(html.contains("alice&quot; onmouseover=&quot;alert(1)"));
    assert!(html.contains("&lt;img src=x onerror=alert(2)&gt;"));
    assert!(html.contains("data-orientation=\"left_vertical\""));
    assert!(html.contains("data-edge=\"left\""));
}

#[test]
fn html_shell_projects_dark_light_and_warm_light_themes() {
    let nav =
        MobileNavigationState::new_validated(MobileNavConfig::discord_default(MobilePlatform::Ios))
            .expect("valid ios nav");
    let ctrl = MobileLifecycleController::new(1, 0);

    // Dark theme
    let dark_html = render_mobile_shell_html(&MobileShellRenderInput::new(
        MobileThemePreset::Dark,
        nav.clone(),
        &ctrl,
    ))
    .expect("dark renders");
    assert!(dark_html.contains("data-theme=\"builtin.dark\""));
    assert!(dark_html.contains("data-color-scheme=\"dark\""));
    assert!(dark_html.contains("color-scheme: dark;"));
    assert!(dark_html.contains("--bg: #25262c;"));

    // Light theme
    let light_html = render_mobile_shell_html(&MobileShellRenderInput::new(
        MobileThemePreset::Light,
        nav.clone(),
        &ctrl,
    ))
    .expect("light renders");
    assert!(light_html.contains("data-theme=\"builtin.light\""));
    assert!(light_html.contains("data-color-scheme=\"light\""));
    assert!(light_html.contains("color-scheme: light;"));
    assert!(light_html.contains("--bg: #fafafa;"));

    // Warm Light theme
    let warm_html = render_mobile_shell_html(&MobileShellRenderInput::new(
        MobileThemePreset::WarmLight,
        nav,
        &ctrl,
    ))
    .expect("warm-light renders");
    assert!(warm_html.contains("data-theme=\"builtin.warm-light\""));
    assert!(warm_html.contains("data-color-scheme=\"light\""));
    assert!(warm_html.contains("color-scheme: light;"));
    assert!(warm_html.contains("--bg: #fbf8f3;"));
    assert_eq!(
        MobileThemePreset::from_id("warm-light"),
        Some(MobileThemePreset::WarmLight)
    );
}

#[test]
fn mobile_shell_csp_disallows_unsafe_inline_styles() {
    assert!(
        client_mobile_shell::MOBILE_SHELL_CSP.contains("style-src 'self'"),
        "MOBILE_SHELL_CSP must use style-src 'self': {}",
        client_mobile_shell::MOBILE_SHELL_CSP
    );
    assert!(
        !client_mobile_shell::MOBILE_SHELL_CSP.contains("'unsafe-inline'"),
        "MOBILE_SHELL_CSP must never contain 'unsafe-inline': {}",
        client_mobile_shell::MOBILE_SHELL_CSP
    );
}
