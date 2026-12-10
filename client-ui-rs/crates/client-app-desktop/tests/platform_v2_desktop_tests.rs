use client_app_desktop::shell::{
    DesktopPlatformV2ShellState, DesktopPlatformV2ShellTelemetry, render_desktop_platform_v2_shell,
};
use client_app_desktop::studio_panel::{
    DesktopStudioV2Controller, StudioPackageKind, StudioV2Phase,
};
use client_theme::{BisectOutcome, EffectiveColorScheme, ProbeResult, ThemeLayerPatchV2};

const SAMPLE_CUSTOM_EXT_JSON: &str = r#"{
  "schemaVersion": 2,
  "extensionId": "ext.focus-timer",
  "publisher": "desktop-test",
  "version": "1.0.0",
  "tier": 1,
  "catalogId": "aiagent.rich.v2",
  "platforms": ["desktop", "web", "android", "ios"],
  "contributions": [
    {
      "id": "timer_widget",
      "slot": "chat.header.widgets",
      "surfaceId": "surf_timer",
      "priority": 50
    }
  ],
  "surfaces": [
    {
      "schemaVersion": 2,
      "catalog": "aiagent.rich.v2",
      "surfaceId": "surf_timer",
      "revision": 1,
      "root": "root_metric",
      "title": "Focus Timer",
      "fallbackText": "Focus timer widget",
      "nodes": [
        {
          "id": "root_metric",
          "kind": "Metric",
          "props": { "label": "Focus", "value": "25:00" }
        }
      ],
      "actions": []
    }
  ],
  "capabilities": ["storage.kv.get"],
  "fallback": { "mode": "hide" },
  "license": "Apache-2.0",
  "provenance": { "source": "builtin", "displayName": "Focus Timer" }
}"#;

#[test]
fn studio_package_kind_client_theme_uses_hyphenated_contract_r09_p1_10() {
    assert_eq!(StudioPackageKind::ClientTheme.as_str(), "client-theme");
}

#[test]
fn desktop_shell_renders_all_6_reference_extensions_simultaneously_with_theme_v2() {
    let mut shell_state =
        DesktopPlatformV2ShellState::with_reference_extensions(EffectiveColorScheme::Dark);

    assert!(
        !shell_state.composition_plan.has_blocked,
        "all 6 reference extensions must compose with 0 BLOCKED diagnostics"
    );
    assert_eq!(shell_state.composition_plan.active_extension_ids.len(), 6);

    let ctx = egui::Context::default();
    let mut telemetry = DesktopPlatformV2ShellTelemetry::default();
    let mut full = ctx.run_ui(egui::RawInput::default(), |ui| {
            telemetry = { let egui_ctx = ui.ctx().clone(); render_desktop_platform_v2_shell(&egui_ctx, ui, &mut shell_state) };
    });
    full.textures_delta.clear();

    assert!(!telemetry.safe_mode_active);
    assert_eq!(
        telemetry.rendered_extension_ids.len(),
        6,
        "all 6 reference extensions must render simultaneously on Desktop, got {:?}",
        telemetry.rendered_extension_ids
    );
    assert!(telemetry.total_rendered_nodes >= 12);

    // Entering Safe Mode suspends all extensions while keeping Protected Shell active
    shell_state.enter_safe_mode("watchdog threshold");
    let mut safe_tel = DesktopPlatformV2ShellTelemetry::default();
    let mut full = ctx.run_ui(egui::RawInput::default(), |ui| {
            safe_tel = { let egui_ctx = ui.ctx().clone(); render_desktop_platform_v2_shell(&egui_ctx, ui, &mut shell_state) };
    });
    full.textures_delta.clear();
    assert!(safe_tel.safe_mode_active);
    assert!(safe_tel.rendered_extension_ids.is_empty());
}

#[test]
fn studio_v2_lifecycle_generate_patch_preview_diagnostics_approve_and_rollback() {
    let mut ctrl = DesktopStudioV2Controller::new_with_reference_extensions();
    assert_eq!(ctrl.composition_plan.active_extension_ids.len(), 6);

    // 1. Generate draft
    assert!(ctrl.generate_draft("Create focus timer", SAMPLE_CUSTOM_EXT_JSON), "validation errors: {:?}", ctrl.draft.as_ref().map(|d| &d.validation_errors));
    assert_eq!(ctrl.draft.as_ref().unwrap().phase, StudioV2Phase::DraftGenerated);

    // 2. Patch draft
    let patched = SAMPLE_CUSTOM_EXT_JSON.replace("25:00", "50:00");
    assert!(ctrl.patch_draft(patched));
    assert_eq!(ctrl.draft.as_ref().unwrap().phase, StudioV2Phase::Patched);

    // 3. Preview & diagnostics
    let diags = ctrl.preview_draft_diagnostics();
    assert_eq!(ctrl.draft.as_ref().unwrap().phase, StudioV2Phase::Previewing);
    assert!(
        !diags
            .iter()
            .any(|d| d.severity == client_core::DiagnosticSeverity::Blocked)
    );

    // 4. Digest mismatch fails closed
    assert!(ctrl.approve_draft("0000_wrong_digest").is_err());

    // 5. Approve with matching digest activates 7th extension
    let digest = ctrl.draft.as_ref().unwrap().artifact_sha256.clone();
    let approved_id = ctrl.approve_draft(&digest).expect("approval must succeed");
    assert_eq!(approved_id, "ext.focus-timer");
    assert_eq!(ctrl.composition_plan.active_extension_ids.len(), 7);

    // 6. Disable an extension, then rollback to LKG restores it
    assert!(ctrl.set_extension_enabled("ext.cost-tracker", false));
    assert_eq!(ctrl.composition_plan.active_extension_ids.len(), 6);
    assert!(ctrl.rollback_to_lkg());
    assert_eq!(ctrl.composition_plan.active_extension_ids.len(), 7);

    // 7. Theme v2 override + headless egui render of Studio 2.0 panel
    ctrl.apply_theme_override(
        &ThemeLayerPatchV2 {
            accent: Some("#388BFD".to_string()),
            ..Default::default()
        },
        EffectiveColorScheme::Dark,
    );
    let ctx = egui::Context::default();
    let mut panel_nodes = 0;
    let mut full = ctx.run_ui(egui::RawInput::default(), |ui| {
            let tel = ctrl.render(ui);
            panel_nodes = tel.preview_rendered_nodes;
    });
    full.textures_delta.clear();
    assert!(panel_nodes >= 1);
}

#[test]
fn studio_v2_bisect_isolates_faulty_extension() {
    let mut ctrl = DesktopStudioV2Controller::new_with_reference_extensions();
    let outcome = ctrl.run_bisect(|subset| {
        if subset.iter().any(|id| id == "ext.message-translator") {
            ProbeResult::Fail
        } else {
            ProbeResult::Pass
        }
    });

    match outcome {
        BisectOutcome::Isolated { culprit_id, .. } => {
            assert_eq!(culprit_id, "ext.message-translator");
        }
        other => panic!("expected Isolated culprit, got {other:?}"),
    }
}

#[test]
fn desktop_safe_mode_resets_theme_v2_to_builtin_defaults_and_tier_labels_are_0_and_1() {
    use client_app_desktop::shell::DesktopPlatformV2ShellState;
    use client_app_desktop::studio_panel::StudioPackageKind;
    use client_theme::{EffectiveColorScheme, SemanticTokensV2, ThemeLayerPatchV2};

    assert_eq!(StudioPackageKind::ClientTheme.label(), "Client Theme (Tier 0)");
    assert_eq!(StudioPackageKind::UiWidget.label(), "UI Widget (Tier 1)");

    let mut shell = DesktopPlatformV2ShellState::with_reference_extensions(EffectiveColorScheme::Dark);
    let patch = ThemeLayerPatchV2 {
        accent: Some("#7C3AED".to_string()),
        ..Default::default()
    };
    shell.apply_theme_patch(Some(&patch), None, EffectiveColorScheme::Dark);
    assert_eq!(shell.theme_v2.tokens.accent, "#7C3AED");

    shell.enter_safe_mode("crash watchdog");
    assert!(shell.safe_start.in_safe_mode);
    assert_eq!(
        shell.theme_v2.tokens.accent,
        SemanticTokensV2::builtin_dark().accent
    );
}

#[test]
fn desktop_studio_v2_cas_patch_enforces_base_digest_and_live_app_state_wires_v2() {
    use client_app_desktop::cli::CliConfig;
    use client_app_desktop::fonts::LoadedFontInfo;
    use client_app_desktop::state::{CenterView, DesktopAppState};
    use client_app_desktop::studio_panel::DesktopStudioV2Controller;

    let mut ctrl = DesktopStudioV2Controller::new_with_reference_extensions();
    assert!(ctrl.generate_draft("Create meter", client_core::EXT_CONTEXT_METER_JSON));
    let base_sha = ctrl.draft.as_ref().unwrap().artifact_sha256.clone();

    // Stale CAS digest must fail closed
    assert!(
        ctrl.patch_draft_cas("0".repeat(64).as_str(), client_core::EXT_COST_TRACKER_JSON)
            .is_err()
    );
    // Matching CAS digest succeeds
    assert!(
        ctrl.patch_draft_cas(&base_sha, client_core::EXT_COST_TRACKER_JSON)
            .is_ok()
    );

    // Live DesktopAppState owns and renders platform_v2_shell and studio_v2 in CenterView::Studio
    let ctx = egui::Context::default();
    let cli = CliConfig::default();
    let mut app = DesktopAppState::new(&cli, &ctx, LoadedFontInfo::default());
    app.center_view = CenterView::Studio;
    assert_eq!(app.platform_v2_shell.candidates.len(), 6);
    assert_eq!(app.studio_v2.candidates.len(), 6);
    let mut full_out = ctx.run_ui(egui::RawInput::default(), |ui| {
        app.render_ui(ui);
    });
    full_out.textures_delta.clear();
}

#[test]
fn desktop_p2_2_rollback_blocks_revoked_tombstone_and_quarantined_lkg() {
    let mut ctrl = DesktopStudioV2Controller::new_with_reference_extensions();
    let lkg = ctrl.safe_start.lkg_ring.first().cloned().expect("lkg");
    // Revoke snapshot via tombstone ledger -> rollback must fail closed
    ctrl.tombstones
        .revoked_release_sha256s
        .insert(lkg.snapshot_sha256.clone());
    assert!(
        !ctrl.rollback_to_lkg(),
        "P2-2: rollback must be blocked when LKG snapshot is revoked by tombstone ledger"
    );

    // Clear tombstone, quarantine an active extension in LKG -> rollback must fail closed
    ctrl.tombstones.revoked_release_sha256s.clear();
    let first_ext = lkg
        .active_extensions
        .keys()
        .next()
        .cloned()
        .expect("active ext");
    ctrl.quarantined_extensions.insert(first_ext);
    assert!(
        !ctrl.rollback_to_lkg(),
        "P2-2: rollback must be blocked when LKG contains a quarantined extension"
    );
}

#[test]
fn desktop_p2_3_run_bisect_uses_filtered_enabled_slice_and_single_source_sync() {
    let mut ctrl = DesktopStudioV2Controller::new_with_reference_extensions();
    // Disable the last candidate so unfiltered len != filtered len
    let last_id = ctrl
        .candidates
        .last()
        .unwrap()
        .manifest
        .extension_id
        .clone();
    assert!(ctrl.set_extension_enabled(&last_id, false));
    let faulty = ctrl
        .candidates
        .iter()
        .rev()
        .find(|c| c.enabled)
        .unwrap()
        .manifest
        .extension_id
        .clone();
    let outcome = ctrl.run_bisect(|subset| {
        if subset.contains(&faulty) {
            ProbeResult::Fail
        } else {
            ProbeResult::Pass
        }
    });
    assert!(matches!(outcome, BisectOutcome::Isolated { culprit_id, .. } if culprit_id == faulty));

    // Single source of truth sync between studio_v2 and platform_v2_shell
    let mut shell = DesktopPlatformV2ShellState::default();
    shell.sync_from_controller(&ctrl);
    assert_eq!(shell.candidates.len(), ctrl.candidates.len());
    assert_eq!(
        shell.candidates.iter().filter(|c| c.enabled).count(),
        ctrl.candidates.iter().filter(|c| c.enabled).count()
    );
    assert_eq!(shell.active_slot_order.len(), 16);
}

#[test]
fn desktop_r10_05_host_mutations_reject_protected_and_support_responsive_narrow_mode() {
    use client_app_desktop::shell::{DesktopHostMutation, DesktopHostMutationOp};

    let mut shell = DesktopPlatformV2ShellState::default();
    assert!(!shell.is_narrow_viewport());
    shell.set_viewport_width_px(640);
    assert!(shell.is_narrow_viewport());

    // Non-protected mutations succeed and restore cleanly
    for op in [
        DesktopHostMutationOp::Append,
        DesktopHostMutationOp::Insert,
        DesktopHostMutationOp::Move,
        DesktopHostMutationOp::Hide,
        DesktopHostMutationOp::Replace,
    ] {
        shell
            .apply_host_mutation(DesktopHostMutation {
                extension_id: "ext.custom-home".to_string(),
                target_anchor: "home.hero".to_string(),
                op,
                label: Some("Custom".to_string()),
            })
            .expect("non-protected mutation allowed");
    }
    assert!(!shell.is_anchor_hidden("home.hero")); // last op was Replace
    shell
        .apply_host_mutation(DesktopHostMutation {
            extension_id: "ext.custom-home".to_string(),
            target_anchor: "home.hero".to_string(),
            op: DesktopHostMutationOp::Hide,
            label: None,
        })
        .unwrap();
    assert!(shell.is_anchor_hidden("home.hero"));
    shell.restore_standard_host_mutations();
    assert!(!shell.is_anchor_hidden("home.hero"));

    // Protected targets are strictly rejected
    for forbidden in ["protected.approval", "trusted_shell.emergency_stop"] {
        let err = shell
            .apply_host_mutation(DesktopHostMutation {
                extension_id: "ext.evil".to_string(),
                target_anchor: forbidden.to_string(),
                op: DesktopHostMutationOp::Hide,
                label: None,
            })
            .unwrap_err();
        assert!(err.contains("protected_host_mutation_rejected"));
    }
}
