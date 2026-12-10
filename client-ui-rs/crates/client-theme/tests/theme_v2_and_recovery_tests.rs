use client_theme::{
    AssetTargetProfile, BisectOutcome, BootSource, ColorSchemeV2, ConfigElement, ConfigSnapshotLkg,
    DdminOutcome, DeltaDebugger, DensityV2, EffectiveColorScheme, ExtensionBisect,
    ExtensionCandidate, ExtensionQuota, ExtensionUsageSample, ExtensionWatchdog,
    GlobalWatchdogBudget, IconStyleV2, MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE, MotionV2,
    ProbeResult, ProtectedShellTokens, RecoveryBlockReason, RevocationTombstoneStore,
    SemanticTokensV2, ThemeAssetError, ThemeAssetRef, ThemeLayer, ThemeLayerPatchV2,
    WCAG_AA_TEXT_CONTRAST_MIN, WCAG_AA_UI_CONTRAST_MIN, WatchdogState, WholeConfigSafeStart,
    is_valid_font_family, relative_luminance, resolve_theme_v2, to_cssom_properties,
    validate_theme_assets, wcag_contrast_ratio,
};
use std::collections::BTreeMap;

// =========================================================================
// 1. Theme Engine v2: 4-Layer Resolution, WCAG AA Floor & Protected Shell
// =========================================================================

#[test]
fn theme_v2_four_layer_resolution_and_auto_color_scheme() {
    let defaults = SemanticTokensV2::builtin_dark();

    let active_theme = ThemeLayerPatchV2 {
        accent: Some("#7C3AED".to_string()),
        accent_foreground: Some("#FFFFFF".to_string()),
        radius_md_px: Some(10.0),
        color_scheme: Some(ColorSchemeV2::Auto),
        ..Default::default()
    };

    let device_overrides = ThemeLayerPatchV2 {
        density: Some(DensityV2::Compact),
        motion: Some(MotionV2::Reduced),
        motion_duration_ms: Some(100),
        ..Default::default()
    };

    let mut local_comp = BTreeMap::new();
    let mut card_props = BTreeMap::new();
    card_props.insert("border".to_string(), "#94A3B8".to_string());
    local_comp.insert("card".to_string(), card_props);

    let local_styles = ThemeLayerPatchV2 {
        icon_style: Some(IconStyleV2::Rounded),
        component_overrides: local_comp,
        ..Default::default()
    };

    let (resolved_dark, diags_dark) = resolve_theme_v2(
        &defaults,
        Some(&active_theme),
        Some(&device_overrides),
        Some(&local_styles),
        true,
    );
    assert!(
        diags_dark.is_empty(),
        "unexpected diagnostics: {diags_dark:?}"
    );
    assert_eq!(
        resolved_dark.effective_color_scheme,
        EffectiveColorScheme::Dark
    );
    assert_eq!(resolved_dark.tokens.accent, "#7C3AED");
    assert_eq!(resolved_dark.tokens.density, DensityV2::Compact);
    assert_eq!(resolved_dark.tokens.icon_style, IconStyleV2::Rounded);
    assert_eq!(resolved_dark.tokens.motion_duration_ms, 100);
    assert_eq!(
        resolved_dark.protected_shell,
        ProtectedShellTokens::immutable_default()
    );

    // Same patches with system_prefers_dark = false resolves Auto -> Light
    let (resolved_light, _) = resolve_theme_v2(
        &SemanticTokensV2::builtin_light(),
        Some(&active_theme),
        Some(&device_overrides),
        Some(&local_styles),
        false,
    );
    assert_eq!(
        resolved_light.effective_color_scheme,
        EffectiveColorScheme::Light
    );
}

#[test]
fn theme_v2_enforces_wcag_contrast_protected_shell_font_allowlist_and_diagnostics() {
    // WCAG 2.1 luminance & contrast checks
    assert!((relative_luminance("#FFFFFF").unwrap() - 1.0).abs() < 1e-6);
    assert!((relative_luminance("#000000").unwrap() - 0.0).abs() < 1e-6);
    assert!((wcag_contrast_ratio("#FFFFFF", "#000000").unwrap() - 21.0).abs() < 1e-4);
    assert!((wcag_contrast_ratio("#111111", "#111111").unwrap() - 1.0).abs() < 1e-4);

    // Positive font allowlist
    assert!(is_valid_font_family("Inter, 'Noto Sans JP', sans-serif"));
    assert!(!is_valid_font_family(
        "Inter; background: url(https://evil.test/x)"
    ));
    assert!(!is_valid_font_family("<script>alert(1)</script>"));
    assert!(!is_valid_font_family(""));

    // Hostile active theme attempting low contrast, bad font, >300ms motion, protected override, unsupported token
    let mut bad_comp = BTreeMap::new();
    let mut prot = BTreeMap::new();
    prot.insert("background".to_string(), "#000000".to_string());
    bad_comp.insert("protected.approval".to_string(), prot.clone());
    bad_comp.insert("trusted_shell.bar".to_string(), prot);

    let mut unsupported = BTreeMap::new();
    unsupported.insert(
        "customCss".to_string(),
        "body { display: none; }".to_string(),
    );

    let hostile = ThemeLayerPatchV2 {
        background: Some("#111111".to_string()),
        foreground: Some("#1A1A1A".to_string()), // ~1.07:1 fails 4.5:1!
        border: Some("#191C24".to_string()),     // fails 3.0:1 on surface!
        font_family: Some("BadFont; url(https://evil.test)".to_string()),
        motion_duration_ms: Some(900),
        component_overrides: bad_comp,
        unsupported_tokens: unsupported,
        ..Default::default()
    };

    let (resolved, diags) = resolve_theme_v2(
        &SemanticTokensV2::builtin_dark(),
        Some(&hostile),
        None,
        None,
        true,
    );

    // Every rejected style MUST produce a fallback diagnostic (never silently dropped)
    assert!(
        diags
            .iter()
            .any(|d| d.token == "foreground/background" && d.layer == ThemeLayer::WcagFloor)
    );
    assert!(
        diags
            .iter()
            .any(|d| d.token == "border" && d.layer == ThemeLayer::WcagFloor)
    );
    assert!(diags.iter().any(|d| d.token == "fontFamily"));
    assert!(diags.iter().any(|d| d.token == "motionDurationMs"));
    assert!(
        diags
            .iter()
            .any(|d| d.token == "componentOverrides.protected.approval")
    );
    assert!(
        diags
            .iter()
            .any(|d| d.token == "componentOverrides.trusted_shell.bar")
    );
    assert!(diags.iter().any(|d| d.token == "customCss"));

    // Resolved tokens satisfy WCAG AA floors and bounded motion
    assert!(
        wcag_contrast_ratio(&resolved.tokens.foreground, &resolved.tokens.background).unwrap()
            >= WCAG_AA_TEXT_CONTRAST_MIN
    );
    assert!(
        wcag_contrast_ratio(&resolved.tokens.border, &resolved.tokens.surface).unwrap()
            >= WCAG_AA_UI_CONTRAST_MIN
    );
    assert!(resolved.tokens.motion_duration_ms <= 300);
    assert_eq!(
        resolved.protected_shell,
        ProtectedShellTokens::immutable_default()
    );

    // CSP-safe CSSOM properties emit only validated `--aiagent-*` vars
    let cssom = to_cssom_properties(&resolved);
    assert!(cssom.contains_key("--aiagent-background"));
    assert!(cssom.contains_key("--aiagent-protected-stop-bg"));
    for (k, v) in &cssom {
        assert!(k.starts_with("--aiagent-"), "unexpected CSSOM key: {k}");
        assert!(!v.contains('<') && !v.contains(';') && !v.to_ascii_lowercase().contains("url("));
    }
}

#[test]
fn theme_v2_asset_validator_enforces_adr044_budgets_and_security() {
    let valid_sha = "a".repeat(64);
    let make_png = |key: &str, bytes: usize, w: u32, h: u32| ThemeAssetRef {
        key: key.to_string(),
        asset_ref: format!("artifact:theme_{key}.png"),
        mime_type: "image/png".to_string(),
        byte_size: bytes,
        width_px: Some(w),
        height_px: Some(h),
        sha256: valid_sha.clone(),
        license: "MIT".to_string(),
        provenance: "builtin-studio".to_string(),
    };

    // Valid PNG + WOFF2 passes desktop & mobile
    let ok_assets = vec![
        make_png("bg", 64 * 1024, 1024, 1024), // 4 MiB decoded RGBA
        ThemeAssetRef {
            key: "font".to_string(),
            asset_ref: "builtin:inter-regular.woff2".to_string(),
            mime_type: "font/woff2".to_string(),
            byte_size: 48 * 1024,
            width_px: None,
            height_px: None,
            sha256: valid_sha.clone(),
            license: "OFL-1.1".to_string(),
            provenance: "google-fonts".to_string(),
        },
    ];
    assert!(validate_theme_assets(&ok_assets, AssetTargetProfile::Desktop).is_ok());
    assert!(validate_theme_assets(&ok_assets, AssetTargetProfile::Mobile).is_ok());

    // Mobile 8 MiB decoded RGBA cap vs Desktop 16 MiB cap (2048x1536x4 = 12 MiB)
    let large_rgba = vec![make_png("hero", 128 * 1024, 2048, 1536)];
    assert!(validate_theme_assets(&large_rgba, AssetTargetProfile::Desktop).is_ok());
    assert!(matches!(
        validate_theme_assets(&large_rgba, AssetTargetProfile::Mobile),
        Err(ThemeAssetError::DecodedRgbaBudgetExceeded { .. })
    ));

    // > 16 assets rejected
    let too_many: Vec<_> = (0..17)
        .map(|i| make_png(&format!("a{i}"), 1024, 64, 64))
        .collect();
    assert!(matches!(
        validate_theme_assets(&too_many, AssetTargetProfile::Desktop),
        Err(ThemeAssetError::TooManyAssets { count: 17, max: 16 })
    ));

    // > 256 KiB single asset rejected
    assert!(matches!(
        validate_theme_assets(
            &[make_png("big", 256 * 1024 + 1, 64, 64)],
            AssetTargetProfile::Desktop
        ),
        Err(ThemeAssetError::AssetTooLarge { .. })
    ));

    // > 1 MiB total rejected (5 * 220 KiB = 1100 KiB)
    let over_total: Vec<_> = (0..5)
        .map(|i| make_png(&format!("t{i}"), 220 * 1024, 64, 64))
        .collect();
    assert!(matches!(
        validate_theme_assets(&over_total, AssetTargetProfile::Desktop),
        Err(ThemeAssetError::TotalSizeExceeded { .. })
    ));

    // > 2048 dimension rejected
    assert!(matches!(
        validate_theme_assets(
            &[make_png("huge", 4096, 2049, 64)],
            AssetTargetProfile::Desktop
        ),
        Err(ThemeAssetError::InvalidImageDimensions { .. })
    ));

    // External URL & SVG rejected
    let mut ext_url = make_png("ext", 1024, 64, 64);
    ext_url.asset_ref = "https://evil.test/bg.png".to_string();
    assert!(matches!(
        validate_theme_assets(&[ext_url], AssetTargetProfile::Desktop),
        Err(ThemeAssetError::InvalidAssetRef { .. })
    ));

    let mut svg = make_png("svg", 1024, 64, 64);
    svg.mime_type = "image/svg+xml".to_string();
    assert!(matches!(
        validate_theme_assets(&[svg], AssetTargetProfile::Desktop),
        Err(ThemeAssetError::DisallowedMime { .. })
    ));
}

// =========================================================================
// 2. Whole-Config LKG, Revocation Tombstones & 3-Failure Safe Mode Ladder
// =========================================================================

fn make_snapshot(rev: u64, epoch: u64, ext_id: &str, ext_sha: &str) -> ConfigSnapshotLkg {
    let mut exts = BTreeMap::new();
    exts.insert(ext_id.to_string(), ext_sha.to_string());
    ConfigSnapshotLkg::new(
        rev,
        epoch,
        format!("theme_r{rev}"),
        format!("{:064x}", rev),
        exts,
        format!("{{\"rev\":{rev}}}"),
    )
}

#[test]
fn whole_config_safe_start_ladder_integrity_revocation_and_anti_unquarantine() {
    assert_eq!(MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE, 3);
    let mut tombstones = RevocationTombstoneStore::new("https://app.example", "sha256:user_hash");
    let mut safe_start = WholeConfigSafeStart::new();

    let snap1 = make_snapshot(1, 1, "ext.a", &"1".repeat(64));
    let snap2 = make_snapshot(2, 1, "ext.a", &"2".repeat(64));
    let bad_snap3 = make_snapshot(3, 1, "ext.crash", &"3".repeat(64));
    assert!(snap1.verify_integrity());

    // Tampered snapshot fails integrity check
    let mut tampered = snap1.clone();
    tampered.payload_json = "{\"rev\":999}".to_string();
    assert!(!tampered.verify_integrity());

    // Promote snap1 -> LKG[0], then snap2 -> LKG[0] (snap1 shifts to LKG[1])
    let d1 = safe_start.begin_boot(Some(&snap1), &tombstones);
    assert_eq!(d1.source, BootSource::Desired);
    assert!(safe_start.mark_healthy());

    let d2 = safe_start.begin_boot(Some(&snap2), &tombstones);
    assert_eq!(d2.source, BootSource::Desired);
    assert!(safe_start.mark_healthy());
    assert_eq!(safe_start.lkg_ring[0].config_revision, 2);
    assert_eq!(safe_start.lkg_ring[1].config_revision, 1);

    // Boot bad_snap3 and simulate crash (no mark_healthy)
    let d3 = safe_start.begin_boot(Some(&bad_snap3), &tombstones);
    assert_eq!(d3.source, BootSource::Desired);

    // Failure 1 -> LKG[0] (snap2) & bad_snap3 is quarantined
    let f1 = safe_start.begin_boot(Some(&bad_snap3), &tombstones);
    assert_eq!(f1.source, BootSource::LkgPrimary);
    assert_eq!(f1.snapshot.as_ref().unwrap().config_revision, 2);
    assert_eq!(f1.consecutive_failures, 1);
    assert!(safe_start.is_quarantined(&bad_snap3.snapshot_sha256));

    // Sync MUST NOT be able to un-quarantine bad_snap3
    assert_eq!(
        safe_start.validate_sync_desired(&bad_snap3, &tombstones),
        Err(RecoveryBlockReason::QuarantinedCannotAutoRestore)
    );

    // Failure 2 -> LKG[1] (snap1)
    let f2 = safe_start.begin_boot(Some(&bad_snap3), &tombstones);
    assert_eq!(f2.source, BootSource::LkgSecondary);
    assert_eq!(f2.snapshot.as_ref().unwrap().config_revision, 1);
    assert_eq!(f2.consecutive_failures, 2);

    // Failure 3 -> SafeMode
    let f3 = safe_start.begin_boot(Some(&bad_snap3), &tombstones);
    assert_eq!(f3.source, BootSource::SafeMode);
    assert!(f3.snapshot.is_none());
    assert!(safe_start.in_safe_mode);
    assert_eq!(f3.consecutive_failures, 3);

    // Revocation tombstone blocks revoked LKG & survives logout/serialization
    tombstones.advance_min_epoch(5);
    tombstones.revoke_extension_id("ext.a");
    let raw_tomb = tombstones.to_json();
    let restored_tomb = RevocationTombstoneStore::from_json(&raw_tomb).unwrap();
    safe_start.purge_ephemeral_on_logout();
    assert_eq!(
        safe_start.validate_sync_desired(&snap2, &restored_tomb),
        Err(RecoveryBlockReason::RevokedByTombstone)
    );
    // Booting with all LKGs revoked falls back straight to SafeMode
    let after_revoke = safe_start.begin_boot(Some(&snap2), &restored_tomb);
    assert_eq!(after_revoke.source, BootSource::SafeMode);
}

// =========================================================================
// 3. Extension Watchdog, Bisect & Zeller's ddmin Delta Debugging
// =========================================================================

#[test]
fn watchdog_escalation_ladder_and_global_fairness() {
    let mut wd = ExtensionWatchdog::new(ExtensionQuota::default(), GlobalWatchdogBudget::default());

    let bad = ExtensionUsageSample {
        nodes: 600, // > 512 quota
        expr_ops: 500,
        render_ms: 8.0,
        events_per_sec: 2,
        crashed: false,
        is_foreground: true,
    };

    assert_eq!(wd.record_sample("ext.heavy", bad), WatchdogState::Throttled);
    assert_eq!(
        wd.record_sample("ext.heavy", bad),
        WatchdogState::Quarantined
    );
    // Single-extension isolation (P1-3): remains capped at Quarantined, never forces SafeMode
    assert_eq!(
        wd.record_sample("ext.heavy", bad),
        WatchdogState::Quarantined
    );
    assert_eq!(wd.global_state, WatchdogState::Quarantined);

    // Global fairness throttles highest-cost extensions when global nodes > 2048
    let mut fair_wd = ExtensionWatchdog::new(
        ExtensionQuota {
            max_nodes: 1500,
            ..Default::default()
        },
        GlobalWatchdogBudget::default(),
    );
    for (id, nodes) in [("ext.a", 1200), ("ext.b", 900), ("ext.c", 300)] {
        fair_wd.record_sample(
            id,
            ExtensionUsageSample {
                nodes,
                expr_ops: 100,
                render_ms: 4.0,
                events_per_sec: 1,
                crashed: false,
                is_foreground: true,
            },
        );
    }
    let throttled = fair_wd.enforce_global_fairness();
    assert_eq!(throttled, vec!["ext.a".to_string()]);

    // Visibility suspension suspends background extensions
    fair_wd.set_app_visibility(false);
    assert!(fair_wd.records.values().all(|r| r.background_suspended));
}

#[test]
fn extension_bisect_and_ddmin_isolate_single_and_pairwise_faults() {
    let candidates = vec![
        ExtensionCandidate {
            id: "ext.alpha".into(),
            recently_changed: false,
            changed_at_epoch: 10,
        },
        ExtensionCandidate {
            id: "ext.beta".into(),
            recently_changed: false,
            changed_at_epoch: 20,
        },
        ExtensionCandidate {
            id: "ext.gamma".into(),
            recently_changed: true,
            changed_at_epoch: 99,
        },
        ExtensionCandidate {
            id: "ext.delta".into(),
            recently_changed: false,
            changed_at_epoch: 30,
        },
    ];
    let bisect = ExtensionBisect::new(16);

    // 1. Single faulting extension isolated
    let out = bisect.run(&candidates, |active| {
        if active.iter().any(|id| id == "ext.gamma") {
            ProbeResult::Fail
        } else {
            ProbeResult::Pass
        }
    });
    assert!(matches!(
        out,
        BisectOutcome::Isolated { ref culprit_id, .. } if culprit_id == "ext.gamma"
    ));

    // 2. Non-reproducible fault reported honestly
    let non_repro = bisect.run(&candidates, |_| ProbeResult::Pass);
    assert!(matches!(non_repro, BisectOutcome::NonReproducible { .. }));

    // 3. Pairwise interaction (A + B) detected by Bisect and minimized by ddmin
    let pair_bisect = bisect.run(&candidates, |active| {
        let has_a = active.iter().any(|id| id == "ext.alpha");
        let has_g = active.iter().any(|id| id == "ext.gamma");
        if has_a && has_g {
            ProbeResult::Fail
        } else {
            ProbeResult::Pass
        }
    });
    assert!(matches!(
        pair_bisect,
        BisectOutcome::MultiExtensionInteraction { .. }
    ));

    let ddmin = DeltaDebugger::new(64);
    let elems = vec![
        ConfigElement::Theme("theme.neon".into()),
        ConfigElement::Extension("ext.alpha".into()),
        ConfigElement::Extension("ext.beta".into()),
        ConfigElement::Extension("ext.gamma".into()),
        ConfigElement::Extension("ext.delta".into()),
    ];

    // Minimize A + B fault
    let min_ab = ddmin.minimize(&elems, |subset| {
        let has_a = subset.contains(&ConfigElement::Extension("ext.alpha".into()));
        let has_g = subset.contains(&ConfigElement::Extension("ext.gamma".into()));
        if has_a && has_g {
            ProbeResult::Fail
        } else {
            ProbeResult::Pass
        }
    });
    match min_ab {
        DdminOutcome::MinimalSubset { subset, .. } => {
            assert_eq!(subset.len(), 2);
            assert!(subset.contains(&ConfigElement::Extension("ext.alpha".into())));
            assert!(subset.contains(&ConfigElement::Extension("ext.gamma".into())));
        }
        other => panic!("expected MinimalSubset for A+B, got {other:?}"),
    }

    // Minimize Theme + A fault
    let min_theme_a = ddmin.minimize(&elems, |subset| {
        let has_theme = subset.contains(&ConfigElement::Theme("theme.neon".into()));
        let has_beta = subset.contains(&ConfigElement::Extension("ext.beta".into()));
        if has_theme && has_beta {
            ProbeResult::Fail
        } else {
            ProbeResult::Pass
        }
    });
    match min_theme_a {
        DdminOutcome::MinimalSubset { subset, .. } => {
            assert_eq!(subset.len(), 2);
            assert!(subset.contains(&ConfigElement::Theme("theme.neon".into())));
            assert!(subset.contains(&ConfigElement::Extension("ext.beta".into())));
        }
        other => panic!("expected MinimalSubset for Theme+A, got {other:?}"),
    }

    // Non-reproducible ddmin
    assert!(matches!(
        ddmin.minimize(&elems, |_| ProbeResult::Pass),
        DdminOutcome::NonReproducible { .. }
    ));
}

// =========================================================================
// 4. Remediation Verification Tests (Reviewer B P1-2, Reviewer C P0-6, P1-1..P1-4)
// =========================================================================

#[test]
fn wcag_rechecks_all_3_surface_pairs_and_enforces_component_override_contrast_and_px_caps() {
    // 1. Dark scheme with light foreground & dark surface_elevated mismatch:
    //    Set light color scheme with light bg/surface/elevated + dark fg, then break surface_elevated
    //    and force cohesive fallback if any pair remains < 4.5:1.
    let mut comp_overrides = BTreeMap::new();
    let mut card_props = BTreeMap::new();
    card_props.insert("foreground".to_string(), "#222222".to_string());
    card_props.insert("background".to_string(), "#333333".to_string()); // ~1.26:1 -> rejected
    card_props.insert("radius".to_string(), "999px".to_string()); // > 24px -> rejected
    card_props.insert("padding".to_string(), "12px".to_string()); // <= 32px -> allowed
    comp_overrides.insert("card".to_string(), card_props);

    let mut bad_pad = BTreeMap::new();
    bad_pad.insert("padding".to_string(), "64px".to_string()); // > 32px -> rejected
    comp_overrides.insert("button".to_string(), bad_pad);

    let patch = ThemeLayerPatchV2 {
        color_scheme: Some(ColorSchemeV2::Dark),
        // High-contrast light fg on dark bg, but low-contrast on surface_elevated
        foreground: Some("#111111".to_string()),
        background: Some("#F5F5F5".to_string()),
        surface: Some("#EFEFEF".to_string()),
        surface_elevated: Some("#222222".to_string()), // fails vs #111111 -> resets to dark default -> still fails vs #111111 -> cohesive reset!
        component_overrides: comp_overrides,
        ..Default::default()
    };

    let (resolved, diags) = resolve_theme_v2(
        &SemanticTokensV2::builtin_dark(),
        Some(&patch),
        None,
        None,
        true,
    );

    assert!(
        wcag_contrast_ratio(&resolved.tokens.foreground, &resolved.tokens.background).unwrap()
            >= WCAG_AA_TEXT_CONTRAST_MIN
    );
    assert!(
        wcag_contrast_ratio(&resolved.tokens.foreground, &resolved.tokens.surface).unwrap()
            >= WCAG_AA_TEXT_CONTRAST_MIN
    );
    assert!(
        wcag_contrast_ratio(
            &resolved.tokens.foreground,
            &resolved.tokens.surface_elevated
        )
        .unwrap()
            >= WCAG_AA_TEXT_CONTRAST_MIN
    );

    let card = resolved.tokens.component_overrides.get("card").unwrap();
    assert!(!card.contains_key("foreground"));
    assert!(!card.contains_key("background"));
    assert!(!card.contains_key("radius"));
    assert_eq!(card.get("padding").map(String::as_str), Some("12px"));
    assert!(!resolved.tokens.component_overrides.contains_key("button"));
    assert!(
        diags
            .iter()
            .any(|d| d.token == "componentOverrides.card.contrast")
    );
    assert!(
        diags
            .iter()
            .any(|d| d.token == "componentOverrides.card.radius")
    );
    assert!(
        diags
            .iter()
            .any(|d| d.token == "componentOverrides.button.padding")
    );
}

#[test]
fn lkg_selection_skips_quarantined_theme_or_extension_and_logout_purges_lkg() {
    let tombstones = RevocationTombstoneStore::new("https://app.example", "sha256:user_hash");
    let mut safe_start = WholeConfigSafeStart::new();

    let ext_sha_1 = "a".repeat(64);
    let ext_sha_2 = "b".repeat(64);
    let snap1 = make_snapshot(1, 1, "ext.good", &ext_sha_1);
    let snap2 = make_snapshot(2, 1, "ext.bad", &ext_sha_2);

    safe_start.begin_boot(Some(&snap1), &tombstones);
    assert!(safe_start.mark_healthy());
    safe_start.begin_boot(Some(&snap2), &tombstones);
    assert!(safe_start.mark_healthy());

    // Quarantine ext_sha_2 (inside snap2.active_extensions) -> LKG selection MUST skip snap2 and pick snap1!
    safe_start.quarantine_release(ext_sha_2);
    safe_start.consecutive_failures = 1;
    let dec = safe_start.begin_boot(None, &tombstones);
    assert_eq!(dec.source, BootSource::LkgSecondary);
    assert_eq!(dec.snapshot.as_ref().unwrap().config_revision, 1);

    // Quarantine snap1.theme_sha256 -> LKG selection MUST skip snap1 and enter SafeMode!
    safe_start.quarantine_release(snap1.theme_sha256.clone());
    safe_start.consecutive_failures = 1;
    let dec2 = safe_start.begin_boot(None, &tombstones);
    assert_eq!(dec2.source, BootSource::SafeMode);

    // P1-1: purge_ephemeral_on_logout clears lkg_ring and quarantined_releases while tombstones stay intact
    safe_start.purge_ephemeral_on_logout();
    assert!(safe_start.lkg_ring.is_empty());
    assert!(safe_start.quarantined_releases.is_empty());
    assert!(!safe_start.in_safe_mode);
}

#[test]
fn watchdog_global_rate_cap_30_per_sec_and_ddmin_safety_guards() {
    // P1-2: Global 30/s update rate cap throttles highest-rate extension first
    let mut wd = ExtensionWatchdog::new(ExtensionQuota::default(), GlobalWatchdogBudget::default());
    for (id, rate) in [
        ("ext.r1", 9),
        ("ext.r2", 8),
        ("ext.r3", 10),
        ("ext.r4", 7), // total = 34 > 30
    ] {
        wd.record_sample(
            id,
            ExtensionUsageSample {
                nodes: 10,
                expr_ops: 10,
                render_ms: 1.0,
                events_per_sec: rate,
                crashed: false,
                is_foreground: true,
            },
        );
    }
    let throttled = wd.enforce_global_fairness();
    assert_eq!(throttled, vec!["ext.r3".to_string()]);

    // P1-4: DeltaDebugger rejects side_effects_disabled = false
    let mut unsafe_ddmin = DeltaDebugger::new(32);
    unsafe_ddmin.side_effects_disabled = false;
    let elems = vec![
        ConfigElement::Extension("ext.a".into()),
        ConfigElement::Extension("ext.b".into()),
    ];
    let out_unsafe = unsafe_ddmin.minimize(&elems, |_| ProbeResult::Fail);
    assert!(matches!(
        out_unsafe,
        DdminOutcome::Inconclusive { probes_used: 0, .. }
    ));

    // P1-4: DeltaDebugger empty-set host-fault probe detects host fault
    let safe_ddmin = DeltaDebugger::new(32);
    let out_host_fault = safe_ddmin.minimize(&elems, |_| ProbeResult::Fail);
    assert!(matches!(
        out_host_fault,
        DdminOutcome::Inconclusive { probes_used: 2, .. }
    ));
}

#[test]
fn r10_06_lkg_restore_revalidates_revocation_quarantine_digest_deps_and_caps() {
    use client_theme::recovery::{LkgRestoreRejectReason, LkgRestoreValidationContext};
    use std::collections::{BTreeMap, BTreeSet};

    let mut exts = BTreeMap::new();
    exts.insert("ext.core".to_string(), "1".repeat(64));
    exts.insert("ext.plugin".to_string(), "2".repeat(64));

    let snap = ConfigSnapshotLkg::new(10, 5, "theme.default", "3".repeat(64), exts, "{}");
    let mut safe = WholeConfigSafeStart::new();
    let mut tombstones = RevocationTombstoneStore::new("https://app.example", "principal-hash");
    tombstones.advance_min_epoch(5);

    let mut ctx = LkgRestoreValidationContext::default();
    ctx.expected_artifact_digests
        .insert("theme".to_string(), "3".repeat(64));
    ctx.expected_artifact_digests
        .insert("ext.core".to_string(), "1".repeat(64));
    ctx.expected_artifact_digests
        .insert("ext.plugin".to_string(), "2".repeat(64));
    ctx.extension_versions
        .insert("ext.core".to_string(), "1.4.0".to_string());
    ctx.extension_dependencies.insert(
        "ext.plugin".to_string(),
        BTreeMap::from([("ext.core".to_string(), "^1.0.0".to_string())]),
    );
    ctx.extension_required_capabilities.insert(
        "ext.plugin".to_string(),
        BTreeSet::from(["context.usage.read".to_string()]),
    );
    ctx.approved_capabilities.insert(
        "ext.plugin".to_string(),
        BTreeSet::from(["context.usage.read".to_string()]),
    );

    // 1. Clean candidate passes full restore re-validation
    assert!(
        safe.validate_lkg_candidate_for_restore(&snap, &tombstones, Some(&ctx))
            .is_ok()
    );

    // 2. Artifact digest mismatch rejected
    let mut bad_digest_ctx = ctx.clone();
    bad_digest_ctx
        .expected_artifact_digests
        .insert("ext.plugin".to_string(), "f".repeat(64));
    assert!(matches!(
        safe.validate_lkg_candidate_for_restore(&snap, &tombstones, Some(&bad_digest_ctx)),
        Err(LkgRestoreRejectReason::ArtifactDigestMismatch { ref target, .. }) if target == "ext.plugin"
    ));

    // 3. Broken SemVer dependency rejected
    let mut bad_dep_ctx = ctx.clone();
    bad_dep_ctx
        .extension_versions
        .insert("ext.core".to_string(), "2.0.0".to_string());
    assert!(matches!(
        safe.validate_lkg_candidate_for_restore(&snap, &tombstones, Some(&bad_dep_ctx)),
        Err(LkgRestoreRejectReason::UnsatisfiedDependency { ref extension_id, ref dependency_id, .. })
            if extension_id == "ext.plugin" && dependency_id == "ext.core"
    ));

    // 4. Unapproved capability rejected
    let mut bad_cap_ctx = ctx.clone();
    bad_cap_ctx.approved_capabilities.clear();
    assert!(matches!(
        safe.validate_lkg_candidate_for_restore(&snap, &tombstones, Some(&bad_cap_ctx)),
        Err(LkgRestoreRejectReason::UnapprovedCapability { ref extension_id, ref capability })
            if extension_id == "ext.plugin" && capability == "context.usage.read"
    ));

    // 5. Quarantined release rejected
    safe.quarantine_release("2".repeat(64));
    assert!(matches!(
        safe.validate_lkg_candidate_for_restore(&snap, &tombstones, Some(&ctx)),
        Err(LkgRestoreRejectReason::QuarantinedRelease { .. })
    ));
    safe.explicit_user_unquarantine(&"2".repeat(64));

    // 6. Revoked by tombstones rejected
    tombstones.revoke_extension_id("ext.core");
    assert_eq!(
        safe.validate_lkg_candidate_for_restore(&snap, &tombstones, Some(&ctx)),
        Err(LkgRestoreRejectReason::RevokedByTombstone)
    );
}

#[test]
fn r10_06_interactive_bisect_and_real_diagnostic_probe_enforce_zero_side_effects() {
    use client_theme::recovery::{
        BisectSessionStep, BisectUserVerdict, DiagnosticProbeSignals, InteractiveBisectSession,
        evaluate_diagnostic_probe,
    };

    // Real diagnostic probe evaluation
    assert_eq!(
        evaluate_diagnostic_probe(&DiagnosticProbeSignals::default()),
        ProbeResult::Pass
    );
    assert_eq!(
        evaluate_diagnostic_probe(&DiagnosticProbeSignals {
            wcag_contrast_failed: true,
            ..Default::default()
        }),
        ProbeResult::Fail
    );
    assert_eq!(
        evaluate_diagnostic_probe(&DiagnosticProbeSignals {
            probe_indeterminate: true,
            ..Default::default()
        }),
        ProbeResult::Indeterminate
    );

    let candidates = vec![
        ExtensionCandidate {
            id: "ext.a".to_string(),
            recently_changed: false,
            changed_at_epoch: 1,
        },
        ExtensionCandidate {
            id: "ext.b".to_string(),
            recently_changed: true,
            changed_at_epoch: 10,
        },
        ExtensionCandidate {
            id: "ext.c".to_string(),
            recently_changed: false,
            changed_at_epoch: 2,
        },
        ExtensionCandidate {
            id: "ext.d".to_string(),
            recently_changed: false,
            changed_at_epoch: 3,
        },
    ];

    // Disabling side_effects_disabled MUST fail closed immediately
    let (_, rejected) = InteractiveBisectSession::start(&candidates, 16, false);
    assert!(matches!(
        rejected,
        BisectSessionStep::Finished {
            outcome: BisectOutcome::Inconclusive { .. }
        }
    ));

    // Interactive step-by-step user Good/Bad verdicts isolate ext.c
    let (mut session, mut step) = InteractiveBisectSession::start(&candidates, 16, true);
    loop {
        match step {
            BisectSessionStep::PendingProbe {
                candidate_ids,
                side_effects_disabled,
                ..
            } => {
                assert!(side_effects_disabled);
                let verdict = if candidate_ids.iter().any(|id| id == "ext.c") {
                    BisectUserVerdict::Bad
                } else {
                    BisectUserVerdict::Good
                };
                step = session.submit_verdict(verdict);
            }
            BisectSessionStep::Finished { outcome } => {
                assert!(matches!(
                    outcome,
                    BisectOutcome::Isolated { ref culprit_id, .. } if culprit_id == "ext.c"
                ));
                break;
            }
        }
    }
}

#[test]
fn begin_boot_with_context_revalidates_digest_semver_and_capabilities_on_boot() {
    use client_theme::recovery::LkgRestoreValidationContext;

    let mut ss = WholeConfigSafeStart::new();
    let tombstones = RevocationTombstoneStore::new("https://spaces.example.com", "user-hash-1");

    // Promote LKG[1] (older, fully valid)
    let lkg_good = make_snapshot(1, 1, "ext.good", "sha256:good-ext");
    let _ = ss.begin_boot(Some(&lkg_good), &tombstones);
    assert!(ss.mark_healthy());

    // Promote LKG[0] (newer, will fail digest check under ctx)
    let lkg_bad_digest = make_snapshot(2, 1, "ext.good", "sha256:TAMPERED");
    let _ = ss.begin_boot(Some(&lkg_bad_digest), &tombstones);
    assert!(ss.mark_healthy());

    // Desired snapshot with unapproved capability
    let desired = make_snapshot(3, 1, "ext.unapproved", "sha256:unapproved-ext");

    let mut ctx = LkgRestoreValidationContext::default();
    ctx.expected_artifact_digests
        .insert("ext.good".to_string(), "sha256:good-ext".to_string());
    ctx.expected_artifact_digests.insert(
        "ext.unapproved".to_string(),
        "sha256:unapproved-ext".to_string(),
    );
    ctx.extension_required_capabilities.insert(
        "ext.unapproved".to_string(),
        ["chat.send".to_string()].into_iter().collect(),
    );
    ctx.extension_required_capabilities.insert(
        "ext.good".to_string(),
        ["ui.read".to_string()].into_iter().collect(),
    );
    ctx.approved_capabilities.insert(
        "ext.good".to_string(),
        ["ui.read".to_string()].into_iter().collect(),
    );

    // Boot with context: desired rejected (UnapprovedCapability), LKG[0] rejected (ArtifactDigestMismatch),
    // falls through cleanly to LKG[1] (lkg_good).
    let decision = ss.begin_boot_with_context(Some(&desired), &tombstones, Some(&ctx));
    assert_eq!(decision.source, BootSource::LkgSecondary);
    assert_eq!(
        decision
            .snapshot
            .as_ref()
            .map(|s| s.snapshot_sha256.as_str()),
        Some(lkg_good.snapshot_sha256.as_str())
    );
    assert!(
        decision
            .warnings
            .iter()
            .any(|w| w.contains("UnapprovedCapability")),
        "expected UnapprovedCapability warning: {:?}",
        decision.warnings
    );
    assert!(
        decision
            .warnings
            .iter()
            .any(|w| w.contains("ArtifactDigestMismatch")),
        "expected ArtifactDigestMismatch warning: {:?}",
        decision.warnings
    );
}

// =========================================================================
// R11-04: Live Watchdog Telemetry (Throttling, Env Exclusions, Isolation)
// =========================================================================

#[test]
fn r11_04_watchdog_telemetry_throttling_and_stride() {
    use client_theme::{
        FrameTelemetryGuard, TelemetryContextFlags, TelemetrySampleOutcome,
        WatchdogTelemetrySampler,
    };

    let mut wd = ExtensionWatchdog::new(ExtensionQuota::default(), GlobalWatchdogBudget::default());
    let mut sampler = WatchdogTelemetrySampler::new(100, 1);

    let healthy = ExtensionUsageSample {
        nodes: 12,
        expr_ops: 20,
        render_ms: 2.0,
        events_per_sec: 1,
        crashed: false,
        is_foreground: true,
    };

    assert_eq!(
        sampler.record_if_due(
            &mut wd,
            "ext.meter",
            1_000,
            healthy,
            TelemetryContextFlags::foreground()
        ),
        TelemetrySampleOutcome::Recorded(WatchdogState::Healthy)
    );
    // Within 100ms window -> throttled/skipped
    assert_eq!(
        sampler.record_if_due(
            &mut wd,
            "ext.meter",
            1_050,
            healthy,
            TelemetryContextFlags::foreground()
        ),
        TelemetrySampleOutcome::ThrottledSkipped
    );
    assert_eq!(
        sampler.record_if_due(
            &mut wd,
            "ext.meter",
            1_099,
            healthy,
            TelemetryContextFlags::foreground()
        ),
        TelemetrySampleOutcome::ThrottledSkipped
    );
    // At >= 100ms -> recorded
    assert_eq!(
        sampler.record_if_due(
            &mut wd,
            "ext.meter",
            1_100,
            healthy,
            TelemetryContextFlags::foreground()
        ),
        TelemetrySampleOutcome::Recorded(WatchdogState::Healthy)
    );
    assert_eq!(sampler.total_recorded, 2);
    assert_eq!(sampler.total_throttled_skipped, 2);

    // Frame stride = 3 skips intermediate frames even when time elapsed >= 100ms
    let mut stride_sampler = WatchdogTelemetrySampler::new(100, 3);
    let g0 =
        FrameTelemetryGuard::start_at_ms("ext.stride", 2_000, TelemetryContextFlags::foreground());
    assert_eq!(
        g0.finish(&mut stride_sampler, &mut wd, 2_002, 10, 10, 1, false),
        TelemetrySampleOutcome::Recorded(WatchdogState::Healthy)
    );
    let g1 =
        FrameTelemetryGuard::start_at_ms("ext.stride", 2_200, TelemetryContextFlags::foreground());
    assert_eq!(
        g1.finish(&mut stride_sampler, &mut wd, 2_202, 10, 10, 1, false),
        TelemetrySampleOutcome::ThrottledSkipped
    );
    let g2 =
        FrameTelemetryGuard::start_at_ms("ext.stride", 2_400, TelemetryContextFlags::foreground());
    assert_eq!(
        g2.finish(&mut stride_sampler, &mut wd, 2_402, 10, 10, 1, false),
        TelemetrySampleOutcome::ThrottledSkipped
    );
    let g3 =
        FrameTelemetryGuard::start_at_ms("ext.stride", 2_600, TelemetryContextFlags::foreground());
    assert_eq!(
        g3.finish(&mut stride_sampler, &mut wd, 2_602, 10, 10, 1, false),
        TelemetrySampleOutcome::Recorded(WatchdogState::Healthy)
    );
}

#[test]
fn r11_04_background_low_power_and_os_stall_never_trigger_false_quarantine() {
    use client_theme::{TelemetryContextFlags, TelemetrySampleOutcome, WatchdogTelemetrySampler};

    let mut wd = ExtensionWatchdog::new(ExtensionQuota::default(), GlobalWatchdogBudget::default());
    let mut sampler = WatchdogTelemetrySampler::new(100, 1);

    let slow_sample = ExtensionUsageSample {
        nodes: 20,
        expr_ops: 30,
        render_ms: 95.0, // Far above 16ms quota
        events_per_sec: 1,
        crashed: false,
        is_foreground: true,
    };

    let bg = TelemetryContextFlags {
        is_background: true,
        is_low_power: false,
        is_os_stall: false,
    };
    let low_power = TelemetryContextFlags {
        is_background: false,
        is_low_power: true,
        is_os_stall: false,
    };
    let os_stall = TelemetryContextFlags {
        is_background: false,
        is_low_power: false,
        is_os_stall: true,
    };

    for (idx, flags) in [bg, low_power, os_stall, bg, low_power, os_stall]
        .into_iter()
        .enumerate()
    {
        let now_ms = 5_000 + (idx as u64) * 200;
        assert_eq!(
            sampler.record_if_due(&mut wd, "ext.innocent", now_ms, slow_sample, flags),
            TelemetrySampleOutcome::SkippedNonForegroundOrStall
        );
    }

    assert!(!wd.is_extension_quarantined("ext.innocent"));
    assert!(!wd.is_global_safe_mode());
    assert_eq!(sampler.total_env_skipped, 6);
    assert_eq!(sampler.total_recorded, 0);
}

#[test]
fn r11_04_foreground_overload_quarantines_single_extension_and_recovers_without_safe_mode() {
    use client_theme::{TelemetryContextFlags, TelemetrySampleOutcome, WatchdogTelemetrySampler};

    let mut wd = ExtensionWatchdog::new(ExtensionQuota::default(), GlobalWatchdogBudget::default());
    let mut sampler = WatchdogTelemetrySampler::new(100, 1);

    let overload = ExtensionUsageSample {
        nodes: 40,
        expr_ops: 100,
        render_ms: 48.0, // > 16ms
        events_per_sec: 2,
        crashed: false,
        is_foreground: true,
    };
    let healthy = ExtensionUsageSample {
        nodes: 20,
        expr_ops: 20,
        render_ms: 2.0,
        events_per_sec: 1,
        crashed: false,
        is_foreground: true,
    };

    // Healthy peer stays unaffected
    assert_eq!(
        sampler.record_if_due(
            &mut wd,
            "ext.peer",
            10_000,
            healthy,
            TelemetryContextFlags::foreground()
        ),
        TelemetrySampleOutcome::Recorded(WatchdogState::Healthy)
    );

    // 1st overload sample -> Throttled
    assert_eq!(
        sampler.record_if_due(
            &mut wd,
            "ext.slow",
            10_000,
            overload,
            TelemetryContextFlags::foreground()
        ),
        TelemetrySampleOutcome::Recorded(WatchdogState::Throttled)
    );
    // 2nd overload sample (>= 100ms later) -> Quarantined
    assert_eq!(
        sampler.record_if_due(
            &mut wd,
            "ext.slow",
            10_150,
            overload,
            TelemetryContextFlags::foreground()
        ),
        TelemetrySampleOutcome::Recorded(WatchdogState::Quarantined)
    );
    assert!(wd.is_extension_quarantined("ext.slow"));
    assert!(!wd.is_extension_quarantined("ext.peer"));
    assert_eq!(wd.quarantined_extension_ids(), vec!["ext.slow".to_string()]);
    // Single-extension quarantine NEVER triggers global Safe Mode
    assert!(!wd.is_global_safe_mode());
    assert_ne!(wd.evaluate_global_cascade(3, 0), WatchdogState::SafeMode);

    // Recovery / re-enable clears quarantine cleanly
    assert!(wd.recover_extension("ext.slow"));
    assert!(!wd.is_extension_quarantined("ext.slow"));
    assert!(wd.quarantined_extension_ids().is_empty());
    assert_eq!(wd.global_state, WatchdogState::Healthy);

    // Multi-extension cascade (3 simultaneously quarantined) escalates to global Safe Mode
    for ext in ["ext.bad1", "ext.bad2", "ext.bad3"] {
        assert_eq!(
            sampler.record_if_due(
                &mut wd,
                ext,
                20_000,
                overload,
                TelemetryContextFlags::foreground()
            ),
            TelemetrySampleOutcome::Recorded(WatchdogState::Throttled)
        );
        assert_eq!(
            sampler.record_if_due(
                &mut wd,
                ext,
                20_200,
                overload,
                TelemetryContextFlags::foreground()
            ),
            TelemetrySampleOutcome::Recorded(WatchdogState::Quarantined)
        );
    }
    assert_eq!(wd.evaluate_global_cascade(3, 0), WatchdogState::SafeMode);
    assert!(wd.is_global_safe_mode());
}

#[test]
fn r12_05_multi_extension_phase_timing_quarantines_only_heavy_extension_and_excludes_os_stalls() {
    use client_theme::{
        ExtensionQuota, ExtensionRenderPhaseTiming, ExtensionWatchdog, GlobalWatchdogBudget,
        TelemetryContextFlags, TelemetrySampleOutcome, WatchdogState, WatchdogTelemetrySampler,
    };

    let mut wd = ExtensionWatchdog::new(ExtensionQuota::default(), GlobalWatchdogBudget::default());
    let mut sampler = WatchdogTelemetrySampler::default();
    let fg = TelemetryContextFlags::default();

    for step in 0..8u64 {
        let now_ms = 1000 + step * 250;
        let _ = sampler.record_extension_phase_sample(
            &mut wd,
            "ext.heavy",
            now_ms,
            ExtensionRenderPhaseTiming::new(92.0, 4.0, 110.0),
            fg,
        );
        let _ = sampler.record_extension_phase_sample(
            &mut wd,
            "ext.healthy",
            now_ms,
            ExtensionRenderPhaseTiming::new(1.0, 0.5, 110.0),
            fg,
        );
    }

    assert!(
        wd.is_extension_quarantined("ext.heavy"),
        "slow extension must be quarantined"
    );
    assert!(
        !wd.is_extension_quarantined("ext.healthy"),
        "healthy sibling extension sharing the same frame must NEVER be quarantined"
    );
    assert!(!wd.is_global_safe_mode());

    let mut wd_os =
        ExtensionWatchdog::new(ExtensionQuota::default(), GlobalWatchdogBudget::default());
    let mut sampler_os = WatchdogTelemetrySampler::default();
    let os_stall = TelemetryContextFlags {
        is_background: false,
        is_low_power: false,
        is_os_stall: true,
    };
    for step in 0..8u64 {
        let out = sampler_os.record_extension_phase_sample(
            &mut wd_os,
            "ext.victim",
            5000 + step * 250,
            ExtensionRenderPhaseTiming::new(220.0, 30.0, 250.0),
            os_stall,
        );
        assert_eq!(out, TelemetrySampleOutcome::SkippedNonForegroundOrStall);
    }
    assert!(!wd_os.is_extension_quarantined("ext.victim"));
    assert!(!wd_os.is_global_safe_mode());
    let _ = WatchdogState::Healthy;
}
