//! Comprehensive Platform 2.0 tests for Extension Host, Compatibility Engine (all 11 conflict
//! categories), Capability/Action/Event Engine, KV Store, Sync v2, 6 Reference Extensions,
//! and 100-installed / 20-enabled / 50-enabled / 51-blocked scale & performance verification.

use client_core::{
    ActionDenyReason, ActionEngine, ActionExecutionContext, ActionOutcome, ActionScope, ActionStep,
    ApprovalIntentBinding, BusEvent, CapabilityRegistryV2, CompatibilityEngine, CompositionContext,
    ConflictCategory, DesiredConfig, DeviceOverrides, DiagnosticSeverity, EventBusError,
    EventBusV2, ExtensionCandidate, ExtensionHost, ExtensionHostError, ExtensionKvStore,
    HostMutationOp, HostMutationRecord, HostSlotPolicy, KvError, MultiStepAction, PublishOutcome,
    RegisteredContribution, StepExecutionResult, SyncEngineV2, SyncReconcileOutcome, SyncV2Error,
    UserSlotPreferences, all_reference_extension_candidates, all_reference_extensions,
    context_meter_manifest, custom_home_manifest,
};
use client_theme::{
    ExtensionQuota, ExtensionUsageSample, ExtensionWatchdog, GlobalWatchdogBudget, WatchdogState,
};
use client_ui_model::{
    CANONICAL_CAPABILITIES_V2, EvalBudget, MAX_CHAIN_EVENTS, MAX_EVENT_HOPS, MAX_KV_KEYS_PER_EXT,
    MAX_KV_VALUE_BYTES, ManifestV2, SlotId, SlotKind, eval_expr, sha256_hex,
    validate_manifest_v2_str, validate_surface_v2_str,
};
use std::collections::{BTreeMap, BTreeSet};
use std::time::Instant;

fn make_simple_manifest(ext_id: &str, version: &str, slot: &str) -> ManifestV2 {
    let raw = format!(
        r#"{{
          "schemaVersion": 2,
          "extensionId": "{ext_id}",
          "publisher": "test-pub",
          "version": "{version}",
          "tier": 1,
          "catalogId": "aiagent.rich.v2",
          "platforms": ["desktop", "web", "android", "ios"],
          "contributions": [
            {{ "id": "main", "slot": "{slot}", "surfaceId": "surf_main", "priority": 10 }}
          ],
          "surfaces": [
            {{
              "schemaVersion": 2,
              "catalog": "aiagent.rich.v2",
              "surfaceId": "surf_main",
              "revision": 1,
              "root": "root_txt",
              "fallbackText": "Fallback",
              "nodes": [
                {{ "id": "root_txt", "kind": "Text", "props": {{ "text": "Hello {ext_id}" }} }}
              ],
              "actions": []
            }}
          ],
          "capabilities": ["context.usage.read"]
        }}"#
    );
    let res = validate_manifest_v2_str(&raw);
    assert!(
        res.valid,
        "helper manifest failed: {:?} {:?}",
        res.reject_code, res.message
    );
    res.value.unwrap()
}

fn make_candidate(ext_id: &str, version: &str, slot: &str, enabled: bool) -> ExtensionCandidate {
    let m = make_simple_manifest(ext_id, version, slot);
    let sha = sha256_hex(format!("{ext_id}@{version}").as_bytes());
    ExtensionCandidate::from_manifest(format!("rel-{ext_id}-{version}"), sha, m, enabled)
}

// =============================================================================
// 1. Extension Host: 16 Slots, Deterministic Ordering, Overflow, Host Mutations
// =============================================================================

#[test]
fn extension_host_validates_all_16_slots_and_blocks_protected_prefixes() {
    assert_eq!(SlotId::ALL.len(), 16);
    for slot in SlotId::ALL {
        let (parsed, kind) = ExtensionHost::validate_slot_target(slot.as_str()).unwrap();
        assert_eq!(parsed, slot);
        if matches!(slot, SlotId::HomeLayout | SlotId::WorkspaceDashboard) {
            assert_eq!(kind, SlotKind::Exclusive);
        } else {
            assert_eq!(kind, SlotKind::Shared);
        }
    }

    for forbidden in [
        "protected.auth",
        "protected.emergency_stop",
        "trusted_shell.approval_bar",
        "builtin.header",
        "system.root",
    ] {
        let err = ExtensionHost::validate_slot_target(forbidden).unwrap_err();
        assert!(matches!(
            err,
            ExtensionHostError::ProtectedSlotRejected { .. }
        ));
    }
}

#[test]
fn extension_host_deterministic_ordering_and_overflow_grouping() {
    let mut host = ExtensionHost::new();
    for (ext, prio) in [
        ("ext.z", 10),
        ("ext.a", 10),
        ("ext.b", 50),
        ("ext.c", 5),
        ("ext.d", 10),
    ] {
        host.register_contribution(RegisteredContribution {
            extension_id: ext.to_string(),
            contribution_id: "w".to_string(),
            slot: SlotId::ChatHeaderWidgets,
            surface_id: Some("s".to_string()),
            priority: prio,
            shortcut: None,
            route: None,
            command: None,
            provenance_display_name: ext.to_string(),
        })
        .unwrap();
    }

    let mut policy = HostSlotPolicy::default();
    policy
        .slot_visible_caps
        .insert(SlotId::ChatHeaderWidgets, 3);
    policy
        .host_priority_overrides
        .insert("ext.d:w".to_string(), 100);

    let mut prefs = UserSlotPreferences::default();
    prefs
        .slot_order
        .insert(SlotId::ChatHeaderWidgets, vec!["ext.c:w".to_string()]);

    let plan = host.resolve_slot(SlotId::ChatHeaderWidgets, &policy, &prefs);
    // Expected order:
    // 1. ext.c (user pref rank 0)
    // 2. ext.d (host policy override 100)
    // 3. ext.b (manifest priority 50)
    // Overflow: ext.a (prio 10, lexical before ext.z), ext.z (prio 10)
    let visible_ids: Vec<&str> = plan
        .visible
        .iter()
        .map(|c| c.extension_id.as_str())
        .collect();
    let overflow_ids: Vec<&str> = plan
        .overflow
        .iter()
        .map(|c| c.extension_id.as_str())
        .collect();
    assert_eq!(visible_ids, vec!["ext.c", "ext.d", "ext.b"]);
    assert_eq!(overflow_ids, vec!["ext.a", "ext.z"]);
}

#[test]
fn extension_host_non_protected_mutations_and_standard_ui_restore() {
    let mut host = ExtensionHost::new();
    assert!(matches!(
        host.define_standard_region("protected.approval_bar", vec!["stop".to_string()]),
        Err(ExtensionHostError::ProtectedRegionRejected { .. })
    ));
    assert!(matches!(
        host.define_standard_region("trusted_shell.nav", vec!["auth".to_string()]),
        Err(ExtensionHostError::ProtectedRegionRejected { .. })
    ));

    let baseline = vec!["search".to_string(), "settings".to_string()];
    host.define_standard_region("chat.toolbar", baseline.clone())
        .unwrap();

    host.apply_host_mutation(HostMutationRecord {
        extension_id: "ext.one".to_string(),
        target_region: "chat.toolbar".to_string(),
        op: HostMutationOp::Append {
            item_id: "meter".to_string(),
        },
    })
    .unwrap();
    host.apply_host_mutation(HostMutationRecord {
        extension_id: "ext.one".to_string(),
        target_region: "chat.toolbar".to_string(),
        op: HostMutationOp::Insert {
            index: 0,
            item_id: "quick".to_string(),
        },
    })
    .unwrap();
    host.apply_host_mutation(HostMutationRecord {
        extension_id: "ext.two".to_string(),
        target_region: "chat.toolbar".to_string(),
        op: HostMutationOp::Move {
            item_id: "settings".to_string(),
            to_index: 0,
        },
    })
    .unwrap();
    host.apply_host_mutation(HostMutationRecord {
        extension_id: "ext.two".to_string(),
        target_region: "chat.toolbar".to_string(),
        op: HostMutationOp::Replace {
            target_item_id: "search".to_string(),
            replacement_id: "ai_search".to_string(),
        },
    })
    .unwrap();
    host.apply_host_mutation(HostMutationRecord {
        extension_id: "ext.two".to_string(),
        target_region: "chat.toolbar".to_string(),
        op: HostMutationOp::Hide {
            item_id: "meter".to_string(),
        },
    })
    .unwrap();

    assert_eq!(
        host.effective_region_items("chat.toolbar"),
        vec!["settings", "quick", "ai_search"]
    );

    // Reverting ext.two replays ext.one cleanly
    host.revert_extension_mutations("ext.two");
    assert_eq!(
        host.effective_region_items("chat.toolbar"),
        vec!["quick", "search", "settings", "meter"]
    );

    // Guaranteed full standard-UI restore
    host.restore_standard_ui();
    assert_eq!(host.effective_region_items("chat.toolbar"), baseline);
}

// =============================================================================
// 2. All 6 Reference Extensions Validate & Compose Simultaneously (0 BLOCKED)
// =============================================================================

#[test]
fn all_six_reference_extensions_validate_and_compose_cleanly() {
    let manifests = all_reference_extensions();
    assert_eq!(manifests.len(), 6);
    let ids: Vec<&str> = manifests.iter().map(|m| m.extension_id.as_str()).collect();
    assert_eq!(
        ids,
        vec![
            "ext.context-meter",
            "ext.cost-tracker",
            "ext.message-translator",
            "ext.quick-prompts",
            "ext.agent-progress",
            "ext.custom-home",
        ]
    );

    let candidates = all_reference_extension_candidates();
    let ctx = CompositionContext::default();
    let plan1 = CompatibilityEngine::compose(&candidates, &ctx);
    let plan2 = CompatibilityEngine::compose(&candidates, &ctx);

    assert!(
        !plan1.has_blocked,
        "unexpected blocked: {:?}",
        plan1.diagnostics
    );
    assert!(!plan1.has_user_decision);
    assert!(plan1.can_auto_activate);
    assert_eq!(plan1.active_extension_ids.len(), 6);
    assert_eq!(plan1.snapshot_sha256.len(), 64);
    assert_eq!(plan1.snapshot_sha256, plan2.snapshot_sha256);

    // Exclusive home.layout owned cleanly by ext.custom-home
    let home = &plan1.slot_plans[&SlotId::HomeLayout];
    assert_eq!(home.exclusive_owner.as_deref(), Some("ext.custom-home"));
    assert!(!home.using_standard_ui);

    // Pairwise risk matrix across all 6 reference extensions (6*5/2 = 15 pairs, 0 blocked)
    let matrix = CompatibilityEngine::generate_pairwise_risk_matrix(&candidates, &ctx);
    assert_eq!(matrix.len(), 15);
    assert!(
        matrix
            .iter()
            .all(|e| e.highest_severity < DiagnosticSeverity::UserDecision)
    );
}

// =============================================================================
// 3. All 11 Conflict Categories Negative Tests
// =============================================================================

#[test]
fn conflict_cat1_id_route_command_collisions() {
    let ctx = CompositionContext::default();
    let mut a = make_candidate("ext.alpha", "1.0.0", "app.routes", true);
    let mut b = make_candidate("ext.beta", "1.0.0", "app.routes", true);
    a.manifest.contributions[0].route = Some("/analytics".to_string());
    b.manifest.contributions[0].route = Some("/analytics".to_string());
    a.manifest.contributions[0].command = Some("analytics.open".to_string());
    b.manifest.contributions[0].command = Some("analytics.open".to_string());

    let mut dup = a.clone();
    dup.release_id = "rel-dup".to_string();

    let plan = CompatibilityEngine::compose(&[a, b, dup], &ctx);
    assert!(plan.has_blocked);
    let codes: BTreeSet<&str> = plan.diagnostics.iter().map(|d| d.code.as_str()).collect();
    assert!(codes.contains("DUPLICATE_EXTENSION_ID"));
    assert!(codes.contains("DUPLICATE_ROUTE_PATH"));
    assert!(codes.contains("DUPLICATE_COMMAND_ID"));
}

#[test]
fn conflict_cat2_shared_overflow_and_exclusive_user_decision() {
    let ctx = CompositionContext::default();
    let c1 = make_candidate("ext.home.one", "1.0.0", "home.layout", true);
    let c2 = make_candidate("ext.home.two", "1.0.0", "home.layout", true);
    let plan = CompatibilityEngine::compose(&[c1.clone(), c2.clone()], &ctx);
    assert!(plan.has_user_decision);
    assert!(!plan.can_auto_activate);
    assert!(plan.diagnostics.iter().any(|d| {
        d.category == ConflictCategory::SlotPlacementExclusive
            && d.severity == DiagnosticSeverity::UserDecision
            && d.code == "EXCLUSIVE_SLOT_CONFLICT"
    }));

    // With explicit user decision, composition auto-activates cleanly
    let mut ctx_resolved = ctx.clone();
    ctx_resolved
        .user_prefs
        .exclusive_owners
        .insert(SlotId::HomeLayout, "ext.home.two".to_string());
    let plan_ok = CompatibilityEngine::compose(&[c1, c2], &ctx_resolved);
    assert!(!plan_ok.has_user_decision);
    assert!(plan_ok.can_auto_activate);
    assert_eq!(
        plan_ok.slot_plans[&SlotId::HomeLayout]
            .exclusive_owner
            .as_deref(),
        Some("ext.home.two")
    );

    // Shared slot overflow -> AUTO_RESOLVED
    let shared: Vec<ExtensionCandidate> = (1..=5)
        .map(|i| {
            make_candidate(
                &format!("ext.hdr.{i}"),
                "1.0.0",
                "chat.header.widgets",
                true,
            )
        })
        .collect();
    let plan_ov = CompatibilityEngine::compose(&shared, &ctx);
    assert!(plan_ov.can_auto_activate);
    assert!(plan_ov.diagnostics.iter().any(|d| {
        d.category == ConflictCategory::SlotPlacementExclusive
            && d.severity == DiagnosticSeverity::AutoResolved
            && d.code == "SHARED_SLOT_OVERFLOW_GROUPED"
    }));
}

#[test]
fn conflict_cat3_theme_contrast_and_chrome_obstruction() {
    let ctx = CompositionContext::default();
    let mut bad = make_candidate("ext.lowcontrast", "1.0.0", "chat.header.widgets", true);
    bad.declared_fg_hex = Some("#777777".to_string());
    bad.declared_bg_hex = Some("#888888".to_string());
    bad.obscures_host_chrome = true;

    let plan = CompatibilityEngine::compose(&[bad], &ctx);
    assert!(plan.has_blocked);
    let cat3: Vec<&str> = plan
        .diagnostics
        .iter()
        .filter(|d| d.category == ConflictCategory::ThemeContrastVisibility)
        .map(|d| d.code.as_str())
        .collect();
    assert!(cat3.contains(&"WCAG_CONTRAST_BELOW_FLOOR"));
    assert!(cat3.contains(&"CHROME_OBSTRUCTION_FORBIDDEN"));
}

#[test]
fn conflict_cat4_shortcuts_host_reserved_and_ext_collision() {
    let ctx = CompositionContext::default();
    let mut a = make_candidate("ext.sc.a", "1.0.0", "composer.shortcuts", true);
    let mut b = make_candidate("ext.sc.b", "1.0.0", "composer.shortcuts", true);
    let mut c = make_candidate("ext.sc.c", "1.0.0", "composer.shortcuts", true);
    a.manifest.contributions[0].shortcut = Some("Ctrl+K".to_string());
    b.manifest.contributions[0].shortcut = Some("Alt+Shift+T".to_string());
    c.manifest.contributions[0].shortcut = Some("Shift+Alt+T".to_string());

    let plan = CompatibilityEngine::compose(&[a, b, c], &ctx);
    assert!(plan.has_blocked);
    assert!(plan.has_user_decision);
    assert!(plan.diagnostics.iter().any(|d| {
        d.category == ConflictCategory::ShortcutKeybinding
            && d.severity == DiagnosticSeverity::Blocked
            && d.code == "HOST_RESERVED_SHORTCUT"
    }));
    assert!(plan.diagnostics.iter().any(|d| {
        d.category == ConflictCategory::ShortcutKeybinding
            && d.severity == DiagnosticSeverity::UserDecision
            && d.code == "EXTENSION_SHORTCUT_COLLISION"
    }));
}

#[test]
fn conflict_cat5_cross_namespace_storage_write() {
    let ctx = CompositionContext::default();
    let mut bad = make_candidate("ext.rogue", "1.0.0", "workspace.panels", true);
    bad.storage_write_namespaces
        .push("ext.quick-prompts".to_string());

    let plan = CompatibilityEngine::compose(&[bad], &ctx);
    assert!(plan.has_blocked);
    assert!(plan.diagnostics.iter().any(|d| {
        d.category == ConflictCategory::StateStorageWrite
            && d.code == "CROSS_NAMESPACE_STORAGE_WRITE"
    }));
}

#[test]
fn conflict_cat6_semver_deps_cycle_conflicts_and_cascade_disable() {
    let ctx = CompositionContext::default();
    let mut a = make_candidate("ext.dep.a", "1.0.0", "workspace.panels", true);
    let mut b = make_candidate("ext.dep.b", "2.0.0", "workspace.panels", true);
    let mut c = make_candidate("ext.dep.c", "1.0.0", "workspace.panels", true);

    a.manifest
        .dependencies
        .insert("ext.dep.b".to_string(), "^1.0.0".to_string()); // unsatisfied (2.0.0)
    a.manifest
        .optional_dependencies
        .insert("ext.missing.opt".to_string(), "^1.0.0".to_string());
    b.manifest
        .dependencies
        .insert("ext.dep.a".to_string(), "^1.0.0".to_string()); // cycle A -> B -> A
    c.manifest.conflicts.push("ext.dep.a".to_string());

    let plan = CompatibilityEngine::compose(&[a, b, c], &ctx);
    assert!(plan.has_blocked);
    let codes: BTreeSet<&str> = plan.diagnostics.iter().map(|d| d.code.as_str()).collect();
    assert!(codes.contains("UNSATISFIED_SEMVER_DEPENDENCY"));
    assert!(codes.contains("CIRCULAR_DEPENDENCY_GRAPH"));
    assert!(codes.contains("EXPLICIT_CONFLICT_MATCH"));
    assert!(codes.contains("MISSING_OPTIONAL_DEPENDENCY"));

    // Transitive cascade impact on disable: base <- mid <- leaf, opt_user (optional on base)
    let base = make_candidate("ext.base", "1.0.0", "workspace.panels", true);
    let mut mid = make_candidate("ext.mid", "1.0.0", "workspace.panels", true);
    mid.manifest
        .dependencies
        .insert("ext.base".to_string(), "^1.0.0".to_string());
    let mut leaf = make_candidate("ext.leaf", "1.0.0", "workspace.panels", true);
    leaf.manifest
        .dependencies
        .insert("ext.mid".to_string(), "^1.0.0".to_string());
    let mut opt_user = make_candidate("ext.opt", "1.0.0", "workspace.panels", true);
    opt_user
        .manifest
        .optional_dependencies
        .insert("ext.base".to_string(), "^1.0.0".to_string());

    let impact =
        CompatibilityEngine::cascade_impact_on_disable(&[base, mid, leaf, opt_user], "ext.base");
    assert_eq!(
        impact.mandatory_dependents_to_disable,
        vec!["ext.leaf", "ext.mid"]
    );
    assert_eq!(impact.optional_dependents_to_degrade, vec!["ext.opt"]);
}

#[test]
fn conflict_cat7_static_event_cycle() {
    let ctx = CompositionContext::default();
    let mut a = make_candidate("ext.ev.a", "1.0.0", "workspace.panels", true);
    let mut b = make_candidate("ext.ev.b", "1.0.0", "workspace.panels", true);
    a.manifest.events.publishes.push("topic.x".to_string());
    a.manifest.events.subscribes.push("topic.y".to_string());
    b.manifest.events.publishes.push("topic.y".to_string());
    b.manifest.events.subscribes.push("topic.x".to_string());

    let plan = CompatibilityEngine::compose(&[a, b], &ctx);
    assert!(plan.has_blocked);
    assert!(plan.diagnostics.iter().any(|d| {
        d.category == ConflictCategory::EventCycleAmplification
            && d.code == "STATIC_EVENT_CYCLE_DETECTED"
    }));
}

#[test]
fn conflict_cat8_protected_slot_and_invoke_tool_and_schema_version() {
    let ctx = CompositionContext::default();
    let mut bad = make_candidate("ext.badperm", "1.0.0", "workspace.panels", true);
    bad.raw_slot_targets
        .push("trusted_shell.approval_modal".to_string());
    bad.manifest
        .capabilities
        .push("tool.invoke_tool.exec".to_string());
    bad.manifest.schema_version = 3;

    let plan = CompatibilityEngine::compose(&[bad], &ctx);
    assert!(plan.has_blocked);
    let codes: BTreeSet<&str> = plan.diagnostics.iter().map(|d| d.code.as_str()).collect();
    assert!(codes.contains("PROTECTED_SLOT_TARGET_FORBIDDEN"));
    assert!(codes.contains("FORBIDDEN_CAPABILITY"));
    assert!(codes.contains("INVALID_SCHEMA_VERSION"));
}

#[test]
fn conflict_cat9_narrow_mobile_touch_target_and_wrap() {
    let ctx = CompositionContext {
        viewport_width_px: 360,
        ..Default::default()
    };
    let mut m = make_candidate("ext.mobile.check", "1.0.0", "workspace.panels", true);
    m.fixed_width_px = Some(480);
    m.min_touch_target_px = Some(32);
    m.hover_only_without_touch = true;

    let plan = CompatibilityEngine::compose(&[m], &ctx);
    assert!(plan.has_blocked);
    let codes: BTreeSet<&str> = plan.diagnostics.iter().map(|d| d.code.as_str()).collect();
    assert!(codes.contains("TOUCH_TARGET_TOO_SMALL"));
    assert!(codes.contains("NARROW_VIEWPORT_ADAPTIVE_WRAP"));
    assert!(codes.contains("MISSING_TOUCH_ALTERNATIVE"));
}

#[test]
fn conflict_cat11_platform_incompatibility() {
    let ctx = CompositionContext {
        platform: "ios".to_string(),
        ..Default::default()
    };
    let mut win_only = make_candidate("ext.win", "1.0.0", "workspace.panels", true);
    win_only.manifest.platforms = vec!["windows".to_string()];

    let plan = CompatibilityEngine::compose(&[win_only], &ctx);
    assert!(!plan.has_blocked);
    assert_eq!(plan.skipped_extension_ids, vec!["ext.win"]);
    assert!(plan.diagnostics.iter().any(|d| {
        d.category == ConflictCategory::PlatformApiIncompatibility
            && d.severity == DiagnosticSeverity::Warning
    }));
}

// =============================================================================
// 4. Capability Registry, Multi-Step Action Engine, Event Bus V2 & KV Store
// =============================================================================

#[test]
fn capability_registry_covers_all_10_canonical_and_blocks_invoke_tool() {
    let reg = CapabilityRegistryV2::new();
    for cap in CANONICAL_CAPABILITIES_V2 {
        assert!(reg.get(cap).is_some(), "missing canonical capability {cap}");
    }
    assert!(reg.get("invoke_tool").is_none());
    assert!(reg.get("tools.invoke_tool.run").is_none());
    assert!(reg.get("unknown.cap.id").is_none());
}

#[test]
fn action_engine_per_step_reverification_and_outcome_unknown_no_retry() {
    let mut engine = ActionEngine::new();
    let scope = ActionScope {
        tenant_id: "t-1".to_string(),
        owner_user_id: "u-1".to_string(),
        workspace_id: "w-1".to_string(),
    };
    let rel_sha = sha256_hex(b"ext.context-meter@1.0.0");

    let base_ctx = || {
        let mut enabled = BTreeSet::new();
        enabled.insert("ext.context-meter".to_string());
        let mut hashes = BTreeMap::new();
        hashes.insert("ext.context-meter".to_string(), rel_sha.clone());
        let mut grants = BTreeMap::new();
        grants.insert(
            "ext.context-meter".to_string(),
            ["context.usage.read", "context.compact.run"]
                .into_iter()
                .map(ToString::to_string)
                .collect(),
        );
        ActionExecutionContext {
            scope: scope.clone(),
            session_epoch: 10,
            revocation_epoch: 2,
            logged_out: false,
            enabled_extensions: enabled,
            active_release_hashes: hashes,
            granted_capabilities: grants,
        }
    };

    let binding = ApprovalIntentBinding::create(
        "ext.context-meter",
        &rel_sha,
        "context.compact.run",
        &scope,
        r#"{"taskId":"task-1"}"#,
        2,
        10,
    );

    let action = MultiStepAction {
        action_id: "act-1".to_string(),
        extension_id: "ext.context-meter".to_string(),
        expected_release_sha256: rel_sha.clone(),
        expected_scope: scope.clone(),
        expected_revocation_epoch: 2,
        expected_session_epoch: 10,
        steps: vec![
            ActionStep {
                step_id: "s1".to_string(),
                capability_id: "context.usage.read".to_string(),
                payload_canonical: "{}".to_string(),
                idempotency_key: None,
                approval_binding: None,
            },
            ActionStep {
                step_id: "s2".to_string(),
                capability_id: "context.compact.run".to_string(),
                payload_canonical: r#"{"taskId":"task-1"}"#.to_string(),
                idempotency_key: Some("idem-compact-1".to_string()),
                approval_binding: Some(binding),
            },
        ],
    };

    // Revocation epoch bumps between step 0 and step 1 -> step 1 DENIED!
    let outcome_revoked = engine.execute(
        &action,
        |step_idx| {
            let mut c = base_ctx();
            if step_idx == 1 {
                c.revocation_epoch = 3;
            }
            c
        },
        |_idx, _step| StepExecutionResult::Ok("ok".to_string()),
    );
    assert_eq!(
        outcome_revoked,
        ActionOutcome::Denied {
            step_index: 1,
            reason: ActionDenyReason::RevocationEpochChanged,
        }
    );

    // Step 1 returns Unknown -> OutcomeUnknown (retry_allowed: false) and auto-retry is blocked!
    let outcome_unknown = engine.execute(
        &action,
        |_| base_ctx(),
        |idx, _| {
            if idx == 0 {
                StepExecutionResult::Ok("read-ok".to_string())
            } else {
                StepExecutionResult::Unknown
            }
        },
    );
    assert_eq!(
        outcome_unknown,
        ActionOutcome::OutcomeUnknown {
            step_index: 1,
            idempotency_key: Some("idem-compact-1".to_string()),
            retry_allowed: false,
        }
    );

    // Retrying the same idempotency key is strictly denied
    let retry_outcome = engine.execute(
        &action,
        |_| base_ctx(),
        |_, _| StepExecutionResult::Ok("should-not-run".to_string()),
    );
    assert_eq!(
        retry_outcome,
        ActionOutcome::Denied {
            step_index: 1,
            reason: ActionDenyReason::AutoRetryForbiddenAfterOutcomeUnknown,
        }
    );
}

#[test]
fn event_bus_v2_cycle_hops_chain_rate_dedup_visibility_and_logout_purge() {
    let mut bus = EventBusV2::new();
    bus.register_extension_topics(
        "ext.a",
        &["topic.alpha".to_string()],
        &["topic.beta".to_string()],
    )
    .unwrap();
    // Registering ext.b with beta -> alpha forms cycle A -> B -> A and must fail closed
    let cycle_err = bus
        .register_extension_topics(
            "ext.b",
            &["topic.beta".to_string()],
            &["topic.alpha".to_string()],
        )
        .unwrap_err();
    assert!(matches!(cycle_err, EventBusError::StaticCycleDetected(_)));

    // Acyclic registration succeeds
    bus.register_extension_topics("ext.b", &[], &["topic.alpha".to_string()])
        .unwrap();

    // MAX_EVENT_HOPS = 3 -> hop 4 rejected
    let hop_err = bus
        .publish(BusEvent {
            topic: "topic.alpha".to_string(),
            source_extension_id: "ext.a".to_string(),
            dedup_key: "hop-bad".to_string(),
            payload: "{}".to_string(),
            chain_id: "chain-hop".to_string(),
            hop_count: MAX_EVENT_HOPS + 1,
            timestamp_ms: 1000,
        })
        .unwrap_err();
    assert!(matches!(hop_err, EventBusError::MaxHopsExceeded { .. }));

    // 10/sec rate limit (events 1..=10 succeed, 11th in same second rejected)
    for i in 0..10 {
        let res = bus
            .publish(BusEvent {
                topic: "topic.alpha".to_string(),
                source_extension_id: "ext.a".to_string(),
                dedup_key: format!("rate-{i}"),
                payload: "{}".to_string(),
                chain_id: "chain-rate".to_string(),
                hop_count: 1,
                timestamp_ms: 2000 + i as u64,
            })
            .unwrap();
        assert!(matches!(res, PublishOutcome::Delivered { .. }));
    }
    let rate_err = bus
        .publish(BusEvent {
            topic: "topic.alpha".to_string(),
            source_extension_id: "ext.a".to_string(),
            dedup_key: "rate-11".to_string(),
            payload: "{}".to_string(),
            chain_id: "chain-rate".to_string(),
            hop_count: 1,
            timestamp_ms: 2500,
        })
        .unwrap_err();
    assert!(matches!(rate_err, EventBusError::RateLimitExceeded { .. }));

    // MAX_CHAIN_EVENTS = 16 -> advance clock by 1500ms so rate window resets, emit 6 more (total 16), 17th fails
    for i in 10..MAX_CHAIN_EVENTS {
        bus.publish(BusEvent {
            topic: "topic.alpha".to_string(),
            source_extension_id: "ext.a".to_string(),
            dedup_key: format!("chain-{i}"),
            payload: "{}".to_string(),
            chain_id: "chain-rate".to_string(),
            hop_count: 1,
            timestamp_ms: 4000 + i as u64,
        })
        .unwrap();
    }
    let chain_err = bus
        .publish(BusEvent {
            topic: "topic.alpha".to_string(),
            source_extension_id: "ext.a".to_string(),
            dedup_key: "chain-17".to_string(),
            payload: "{}".to_string(),
            chain_id: "chain-rate".to_string(),
            hop_count: 1,
            timestamp_ms: 6000,
        })
        .unwrap_err();
    assert!(matches!(
        chain_err,
        EventBusError::MaxChainEventsExceeded { .. }
    ));

    // Visibility suspension coalesces and flushes on resume
    assert!(bus.set_visible(false).is_empty());
    let susp = bus
        .publish(BusEvent {
            topic: "topic.alpha".to_string(),
            source_extension_id: "ext.a".to_string(),
            dedup_key: "vis-1".to_string(),
            payload: "{}".to_string(),
            chain_id: "chain-vis".to_string(),
            hop_count: 0,
            timestamp_ms: 8000,
        })
        .unwrap();
    assert_eq!(susp, PublishOutcome::SuspendedCoalesced);
    let flushed = bus.set_visible(true);
    assert_eq!(flushed.len(), 1);
    assert_eq!(flushed[0].0, "ext.b");

    // Purge on logout clears queues & subscriptions
    assert!(bus.purge_on_logout() > 0);
    assert_eq!(bus.total_subscriptions(), 0);
}

#[test]
fn kv_store_enforces_namespace_isolation_quotas_and_cas() {
    let mut kv = ExtensionKvStore::new();
    let rev1 = kv
        .set("ext.a", "ext.a", "k1", r#"{"v":1}"#.to_string(), Some(0))
        .unwrap();
    assert_eq!(rev1, 1);

    // Cross-namespace read/write/delete blocked
    assert!(matches!(
        kv.get("ext.b", "ext.a", "k1"),
        Err(KvError::CrossNamespaceDenied { .. })
    ));
    assert!(matches!(
        kv.set("ext.b", "ext.a", "k1", "{}".to_string(), None),
        Err(KvError::CrossNamespaceDenied { .. })
    ));
    assert!(matches!(
        kv.delete("ext.b", "ext.a", "k1"),
        Err(KvError::CrossNamespaceDenied { .. })
    ));

    // CAS mismatch rejected
    assert!(matches!(
        kv.set("ext.a", "ext.a", "k1", r#"{"v":2}"#.to_string(), Some(0)),
        Err(KvError::CasRevisionConflict {
            expected: 0,
            actual: 1
        })
    ));

    // Per-key 16 KiB cap
    let too_big = "a".repeat(MAX_KV_VALUE_BYTES + 1);
    assert!(matches!(
        kv.set("ext.a", "ext.a", "big", too_big, None),
        Err(KvError::ValueTooLarge { .. })
    ));

    // 32-key cap
    for i in 2..=MAX_KV_KEYS_PER_EXT {
        kv.set("ext.a", "ext.a", &format!("k{i}"), "{}".to_string(), None)
            .unwrap();
    }
    assert!(matches!(
        kv.set("ext.a", "ext.a", "k33", "{}".to_string(), None),
        Err(KvError::KeyLimitExceeded { .. })
    ));
}

// =============================================================================
// 5. Sync v2: DeviceOverrides, Revocation Fence & Logout Purge Retention
// =============================================================================

#[test]
fn sync_v2_device_overrides_revocation_fence_and_logout_purge() {
    let mut sync = SyncEngineV2::new("https://app.example.com", "principal-hash-1");

    // Visual/layout overrides accepted
    let ok_ov = DeviceOverrides {
        density_scale: Some(1.1),
        font_scale: Some(1.25),
        reduced_motion: Some(true),
        high_contrast: Some(false),
        compact_toolbar: Some(true),
        layout_hints: BTreeMap::from([("sidebarPosition".to_string(), "left".to_string())]),
    };
    sync.set_device_overrides(ok_ov).unwrap();

    // Permission/policy overrides rejected
    let bad_ov = DeviceOverrides {
        layout_hints: BTreeMap::from([("bypassApprovalPolicy".to_string(), "true".to_string())]),
        ..Default::default()
    };
    assert!(matches!(
        sync.set_device_overrides(bad_ov),
        Err(SyncV2Error::ForbiddenDeviceOverride { .. })
    ));

    let good_sha = sha256_hex(b"snap-1");
    let rel_sha = sha256_hex(b"rel-good");
    let rev_sha = sha256_hex(b"rel-revoked");

    let d1 = DesiredConfig {
        config_revision: 1,
        revocation_epoch: 5,
        snapshot_id: "snap-1".to_string(),
        snapshot_sha256: good_sha,
        active_release_ids: vec!["rel-good".to_string()],
        active_release_hashes: vec![rel_sha],
        newly_revoked_release_ids: vec!["rel-revoked".to_string()],
        newly_revoked_hashes: vec![rev_sha.clone()],
    };
    assert_eq!(
        sync.reconcile(&d1).unwrap(),
        SyncReconcileOutcome::Applied {
            config_revision: 1,
            revocation_epoch: 5
        }
    );

    // Populate runtime stores then execute logout_and_purge
    let mut host = ExtensionHost::new();
    host.register_manifest(&context_meter_manifest()).unwrap();
    host.register_manifest(&custom_home_manifest()).unwrap();
    let mut actions = ActionEngine::new();
    let mut bus = EventBusV2::new();
    bus.register_extension_topics("ext.a", &["t1".to_string()], &[])
        .unwrap();
    let mut kv = ExtensionKvStore::new();
    kv.set("ext.a", "ext.a", "k", "{}".to_string(), None)
        .unwrap();

    let report = sync.logout_and_purge(&mut host, &mut actions, &mut bus, &mut kv);
    assert!(report.purged_host_items >= 3);
    assert_eq!(report.purged_kv_entries, 1);
    assert!(report.applied_config_reset);
    assert_eq!(report.min_revocation_epoch_retained, 5);
    assert!(report.tombstones_retained >= 2);
    assert_eq!(host.total_contributions(), 0);
    assert_eq!(kv.total_entries(), 0);

    // Post-logout offline re-login MUST NOT resurrect a revoked release or stale epoch
    let stale_desired = DesiredConfig {
        config_revision: 2,
        revocation_epoch: 4, // older than retained tombstone epoch 5!
        snapshot_id: "snap-stale".to_string(),
        snapshot_sha256: sha256_hex(b"snap-stale"),
        active_release_ids: vec!["rel-clean".to_string()],
        active_release_hashes: vec![sha256_hex(b"rel-clean")],
        newly_revoked_release_ids: vec![],
        newly_revoked_hashes: vec![],
    };
    assert!(matches!(
        sync.reconcile(&stale_desired),
        Err(SyncV2Error::StaleRevocationEpoch { .. })
    ));

    let resurrected = DesiredConfig {
        config_revision: 3,
        revocation_epoch: 6,
        snapshot_id: "snap-resurrect".to_string(),
        snapshot_sha256: sha256_hex(b"snap-resurrect"),
        active_release_ids: vec!["rel-revoked".to_string()],
        active_release_hashes: vec![rev_sha],
        newly_revoked_release_ids: vec![],
        newly_revoked_hashes: vec![],
    };
    assert!(matches!(
        sync.reconcile(&resurrected),
        Err(SyncV2Error::RevokedReleaseBlocked { .. })
    ));
}

// =============================================================================
// 6. Scale & Performance: 100 Installed / 20 Enabled / 50 Enabled / 51 Blocked
// =============================================================================

#[test]
fn composition_scale_100_installed_20_enabled_50_enabled_51_blocked() {
    let ctx = CompositionContext::default();

    // 100 installed, 20 enabled -> fast, 0 blocked, can_auto_activate == true
    let candidates_100_20: Vec<ExtensionCandidate> = (1..=100)
        .map(|i| {
            make_candidate(
                &format!("ext.scale.{i:03}"),
                "1.0.0",
                "home.widgets",
                i <= 20,
            )
        })
        .collect();
    let t0 = Instant::now();
    let plan_20 = CompatibilityEngine::compose(&candidates_100_20, &ctx);
    let elapsed_20 = t0.elapsed();
    assert!(!plan_20.has_blocked);
    assert!(plan_20.can_auto_activate);
    assert_eq!(plan_20.active_extension_ids.len(), 20);
    assert!(
        elapsed_20.as_millis() < 250,
        "100-installed/20-enabled composition took {:?}",
        elapsed_20
    );

    // 50 enabled -> Warning (soft cap 24 exceeded), 0 Blocked, still auto-activatable
    let candidates_50: Vec<ExtensionCandidate> = (1..=50)
        .map(|i| make_candidate(&format!("ext.cap.{i:03}"), "1.0.0", "home.widgets", true))
        .collect();
    let t1 = Instant::now();
    let plan_50 = CompatibilityEngine::compose(&candidates_50, &ctx);
    let elapsed_50 = t1.elapsed();
    assert!(!plan_50.has_blocked);
    assert!(plan_50.can_auto_activate);
    assert!(plan_50.diagnostics.iter().any(|d| {
        d.category == ConflictCategory::CpuRamRenderNetBudget
            && d.severity == DiagnosticSeverity::Warning
            && d.code == "ACTIVE_EXTENSIONS_SOFT_CAP_EXCEEDED"
    }));
    assert!(
        elapsed_50.as_millis() < 500,
        "50-enabled composition took {:?}",
        elapsed_50
    );

    // Reviewer C P1-6: Exercise ExtensionHost overflow grouping, ExprAst evaluation,
    // EventBusV2 dispatch, and ExtensionWatchdog global fairness at 20-enabled and 50-enabled scale.
    let expr_surface_raw = r#"{
        "schemaVersion": 2,
        "catalog": "aiagent.rich.v2",
        "surfaceId": "scale_expr_probe",
        "revision": 1,
        "root": "root_txt",
        "fallbackText": "scale",
        "dataModel": {
            "ctx": { "usage": { "used": 85, "limit": 100 } }
        },
        "actions": [],
        "nodes": [
            {
                "id": "root_txt",
                "kind": "Text",
                "props": { "text": "ok" },
                "when": {
                    "op": "gte",
                    "left": { "op": "ref", "path": "usage.used" },
                    "right": { "op": "lit", "value": 50 }
                }
            }
        ]
    }"#;
    let expr_surface = validate_surface_v2_str(expr_surface_raw)
        .value
        .expect("valid scale expr probe surface");
    let probe_expr = expr_surface.nodes[0]
        .when
        .as_ref()
        .expect("probe node has when ExprAst");
    let probe_ctx = expr_surface
        .data_model
        .as_ref()
        .and_then(|m| m.get("ctx"))
        .expect("probe surface has dataModel.ctx");

    for (label, enabled_slice, compose_elapsed) in [
        (
            "20-enabled (100 installed)",
            &candidates_100_20[..20],
            elapsed_20,
        ),
        ("50-enabled", &candidates_50[..50], elapsed_50),
    ] {
        let count = enabled_slice.len();

        // 1. ExtensionHost registration + overflow grouping
        let th = Instant::now();
        let mut host = ExtensionHost::new();
        for c in enabled_slice {
            host.register_manifest(&c.manifest).unwrap();
        }
        let mut policy = HostSlotPolicy::default();
        policy.slot_visible_caps.insert(SlotId::HomeWidgets, 6);
        let prefs = UserSlotPreferences::default();
        let slot_plan = host.resolve_slot(SlotId::HomeWidgets, &policy, &prefs);
        let host_elapsed = th.elapsed();
        assert_eq!(slot_plan.visible.len(), 6);
        assert_eq!(slot_plan.overflow.len(), count - 6);

        // 2. ExprAst evaluation across all enabled extensions
        let te = Instant::now();
        let mut budget = EvalBudget::default();
        for _ in 0..count {
            let val = eval_expr(probe_expr, probe_ctx, &mut budget).unwrap();
            assert_eq!(val.as_bool(), Some(true));
        }
        let expr_elapsed = te.elapsed();

        // 3. EventBusV2 topic registration + publish/dispatch across all enabled extensions
        let tb = Instant::now();
        let mut bus = EventBusV2::new();
        bus.register_extension_topics("ext.scale.sink", &[], &["scale.tick".to_string()])
            .unwrap();
        for (idx, c) in enabled_slice.iter().enumerate() {
            bus.register_extension_topics(
                &c.manifest.extension_id,
                &["scale.tick".to_string()],
                &[],
            )
            .unwrap();
            let outcome = bus
                .publish(BusEvent {
                    topic: "scale.tick".to_string(),
                    source_extension_id: c.manifest.extension_id.clone(),
                    dedup_key: format!("scale-{count}-{idx}"),
                    payload: "{}".to_string(),
                    chain_id: format!("chain-{count}-{idx}"),
                    hop_count: 1,
                    timestamp_ms: 10_000 + (idx as u64) * 40,
                })
                .unwrap();
            assert!(matches!(outcome, PublishOutcome::Delivered { .. }));
        }
        let bus_elapsed = tb.elapsed();

        // 4. ExtensionWatchdog global fairness enforcement (aggregate > 30 events/sec)
        let tw = Instant::now();
        let mut wd =
            ExtensionWatchdog::new(ExtensionQuota::default(), GlobalWatchdogBudget::default());
        for (idx, c) in enabled_slice.iter().enumerate() {
            let rate = if idx < 5 { 8 } else { 1 };
            let st = wd.record_sample(
                &c.manifest.extension_id,
                ExtensionUsageSample {
                    nodes: 12,
                    expr_ops: 24,
                    render_ms: 0.4,
                    events_per_sec: rate,
                    crashed: false,
                    is_foreground: true,
                },
            );
            assert_eq!(st, WatchdogState::Healthy);
        }
        let throttled = wd.enforce_global_fairness();
        let wd_elapsed = tw.elapsed();
        assert!(
            !throttled.is_empty(),
            "watchdog global fairness must throttle offenders at {label} scale"
        );
        assert!(
            host_elapsed.as_millis() < 250
                && expr_elapsed.as_millis() < 250
                && bus_elapsed.as_millis() < 250
                && wd_elapsed.as_millis() < 250,
            "scale runtime budget exceeded for {label}"
        );

        eprintln!(
            "[scale-bench] {label}: compose={:.3}ms, host_overflow={:.3}ms (vis={}, ovf={}), expr_eval={:.3}ms, event_bus={:.3}ms, watchdog_fairness={:.3}ms (throttled={})",
            compose_elapsed.as_secs_f64() * 1000.0,
            host_elapsed.as_secs_f64() * 1000.0,
            slot_plan.visible.len(),
            slot_plan.overflow.len(),
            expr_elapsed.as_secs_f64() * 1000.0,
            bus_elapsed.as_secs_f64() * 1000.0,
            wd_elapsed.as_secs_f64() * 1000.0,
            throttled.len(),
        );
    }

    // 51 enabled -> BLOCKED (hard cap 50 exceeded)
    let mut candidates_51 = candidates_50;
    candidates_51.push(make_candidate("ext.cap.051", "1.0.0", "home.widgets", true));
    let plan_51 = CompatibilityEngine::compose(&candidates_51, &ctx);
    assert!(plan_51.has_blocked);
    assert!(!plan_51.can_auto_activate);
    assert!(plan_51.diagnostics.iter().any(|d| {
        d.category == ConflictCategory::CpuRamRenderNetBudget
            && d.severity == DiagnosticSeverity::Blocked
            && d.code == "ACTIVE_EXTENSIONS_HARD_CAP_EXCEEDED"
    }));
}

// =============================================================================
// 7. R10-06: Live Watchdog in EventBusV2 + Theme/Ext Compat + Real Diagnostic Bisect/ddmin
// =============================================================================

#[test]
fn r10_06_event_bus_live_watchdog_enforces_per_ext_quarantine_and_global_30_per_sec_cap() {
    let mut bus = EventBusV2::new();
    bus.register_extension_topics("ext.sink", &[], &["bus.tick".to_string()])
        .unwrap();

    // 1. Global 30/s cap across 4 extensions (each stays <= 10/s, but aggregate hits 31/s)
    for ext_idx in 0..4 {
        let ext_id = format!("ext.flood.{ext_idx}");
        bus.register_extension_topics(&ext_id, &["bus.tick".to_string()], &[])
            .unwrap();
    }
    let mut delivered_count = 0usize;
    let mut hit_global_cap = false;
    for i in 0..35 {
        let ext_id = format!("ext.flood.{}", i % 4);
        let res = bus.publish(BusEvent {
            topic: "bus.tick".to_string(),
            source_extension_id: ext_id,
            dedup_key: format!("g-{i}"),
            payload: "{}".to_string(),
            chain_id: format!("c-g-{i}"),
            hop_count: 1,
            timestamp_ms: 50_000 + i as u64,
        });
        match res {
            Ok(PublishOutcome::Delivered { .. }) => delivered_count += 1,
            Err(EventBusError::GlobalRateLimitExceeded {
                limit,
                throttled_extensions,
                ..
            }) => {
                assert_eq!(limit, 30);
                assert!(!throttled_extensions.is_empty());
                hit_global_cap = true;
                break;
            }
            other => panic!("unexpected publish result: {other:?}"),
        }
    }
    assert_eq!(delivered_count, 30);
    assert!(hit_global_cap);

    // 2. Repeated per-extension 10/s violations escalate to WatchdogState::Quarantined
    let mut bus2 = EventBusV2::new();
    bus2.register_extension_topics("ext.sink", &[], &["bus.spam".to_string()])
        .unwrap();
    bus2.register_extension_topics("ext.spammer", &["bus.spam".to_string()], &[])
        .unwrap();
    for i in 0..10 {
        bus2.publish(BusEvent {
            topic: "bus.spam".to_string(),
            source_extension_id: "ext.spammer".to_string(),
            dedup_key: format!("ok-{i}"),
            payload: "{}".to_string(),
            chain_id: format!("c-ok-{i}"),
            hop_count: 1,
            timestamp_ms: 60_000 + i as u64,
        })
        .unwrap();
    }
    let mut saw_quarantined = false;
    for i in 0..8 {
        let err = bus2
            .publish(BusEvent {
                topic: "bus.spam".to_string(),
                source_extension_id: "ext.spammer".to_string(),
                dedup_key: format!("over-{i}"),
                payload: "{}".to_string(),
                chain_id: format!("c-over-{i}"),
                hop_count: 1,
                timestamp_ms: 60_100 + i as u64,
            })
            .unwrap_err();
        if matches!(err, EventBusError::ExtensionQuarantined { .. }) {
            saw_quarantined = true;
            break;
        }
    }
    assert!(saw_quarantined);
    assert_eq!(
        bus2.watchdog().records["ext.spammer"].state,
        WatchdogState::Quarantined
    );
}

#[test]
fn r10_06_theme_change_and_extension_update_compat_plus_real_diagnostic_ddmin() {
    use client_theme::recovery::{
        ConfigElement, DdminOutcome, DeltaDebugger, DiagnosticProbeSignals,
        evaluate_diagnostic_probe,
    };

    let ctx = CompositionContext::default();
    let mut a = make_candidate("ext.good.a", "1.0.0", "workspace.panels", true);
    let mut b = make_candidate("ext.good.b", "1.0.0", "workspace.panels", true);
    let c = make_candidate("ext.good.c", "1.0.0", "workspace.panels", true);

    // Pairwise route collision introduced by an extension update (a + b collide on /shared)
    a.manifest.contributions[0].route = Some("/shared".to_string());
    b.manifest.contributions[0].route = Some("/shared".to_string());

    // Theme change + extension update compatibility re-evaluation detects pairwise BLOCKED
    let all = vec![a.clone(), b.clone(), c.clone()];
    let plan = CompatibilityEngine::compose(&all, &ctx);
    assert!(plan.has_blocked);

    // Real diagnostic ddmin (zero side effects, zero fixed ProbeResult::Pass) isolates exact failing pair {a, b}
    let elements = vec![
        ConfigElement::Theme("theme.dark".to_string()),
        ConfigElement::Extension("ext.good.a".to_string()),
        ConfigElement::Extension("ext.good.b".to_string()),
        ConfigElement::Extension("ext.good.c".to_string()),
    ];
    let ddmin = DeltaDebugger::default();
    assert!(ddmin.side_effects_disabled);
    let outcome = ddmin.minimize(&elements, |subset| {
        let active_ids: BTreeSet<&str> = subset
            .iter()
            .filter_map(|el| match el {
                ConfigElement::Extension(id) => Some(id.as_str()),
                ConfigElement::Theme(_) => None,
            })
            .collect();
        let active_candidates: Vec<ExtensionCandidate> = all
            .iter()
            .filter(|cand| active_ids.contains(cand.manifest.extension_id.as_str()))
            .cloned()
            .collect();
        let p = CompatibilityEngine::compose(&active_candidates, &ctx);
        evaluate_diagnostic_probe(&DiagnosticProbeSignals {
            composition_blocked: p.has_blocked,
            ..Default::default()
        })
    });
    match outcome {
        DdminOutcome::MinimalSubset { subset, .. } => {
            assert_eq!(
                subset,
                vec![
                    ConfigElement::Extension("ext.good.a".to_string()),
                    ConfigElement::Extension("ext.good.b".to_string()),
                ]
            );
        }
        other => panic!("expected MinimalSubset([ext.good.a, ext.good.b]), got {other:?}"),
    }
}

// =============================================================================
// R11-02: Typed Action Payloads, Context Binding, Local vs Server & Safe Reflection
// =============================================================================

#[test]
fn r11_02_typed_payload_local_vs_server_separation_and_forbidden_keys() {
    use client_core::{
        CapabilityExecutionTarget, LocalUiActionEffect, all_reference_extensions,
        apply_capability_result_to_bindings, build_typed_capability_payload,
        is_local_ui_capability, resolve_capability_execution_target,
    };
    use client_ui_model::serde_json;
    use client_ui_model::{ActionExecutionContext as UiCtx, MessageExtensionScopeKey};
    use std::collections::BTreeMap;

    // 1. All 6 reference extensions validate and match the typed action contract
    let manifests = all_reference_extensions();
    assert_eq!(manifests.len(), 6);
    let base_ctx = UiCtx {
        chat_id: Some("chat-42".to_string()),
        channel_id: Some("chan-7".to_string()),
        message_id: Some("msg-101".to_string()),
        message_text: Some("Bonjour le monde".to_string()),
        message_role: Some("assistant".to_string()),
        composer_text: Some("Draft message".to_string()),
        form_inputs: BTreeMap::new(),
        extension_local_state: BTreeMap::new(),
    };
    for m in &manifests {
        for s in &m.surfaces {
            for act in &s.actions {
                if let Some(cap) = act.capability.as_deref() {
                    let payload = build_typed_capability_payload(cap, Some(act), &base_ctx)
                        .unwrap_or_else(|e| panic!("{}::{} failed: {e}", m.extension_id, cap));
                    assert!(
                        !payload.as_object().expect("obj").is_empty(),
                        "payload for {}::{} must never be empty {{}}",
                        m.extension_id,
                        cap
                    );
                }
            }
        }
    }

    // 2. Local UI actions are separated from server-side capability calls
    assert!(is_local_ui_capability("chat.composer.insert"));
    assert!(is_local_ui_capability("ui.composer.insert"));
    assert!(is_local_ui_capability("ui.navigation.open"));
    assert!(!is_local_ui_capability("context.usage.read"));
    assert!(!is_local_ui_capability("chat.context.compact"));
    assert!(!is_local_ui_capability("billing.cost.read"));
    assert!(!is_local_ui_capability("chat.message.translate"));
    assert!(!is_local_ui_capability("agent.tasks.read"));
    assert!(!is_local_ui_capability("agent.task.create"));
    assert!(!is_local_ui_capability("chat.composer.send"));

    let mut insert_ctx = base_ctx.clone();
    insert_ctx
        .form_inputs
        .insert("text".to_string(), serde_json::json!("Insert this prompt"));
    let local_target =
        resolve_capability_execution_target("chat.composer.insert", None, &insert_ctx)
            .expect("local insert target");
    assert_eq!(
        local_target,
        CapabilityExecutionTarget::LocalUiAction(LocalUiActionEffect::InsertComposerText {
            text: "Insert this prompt".to_string()
        })
    );

    let server_target =
        resolve_capability_execution_target("chat.context.compact", None, &base_ctx)
            .expect("server compact target");
    match server_target {
        CapabilityExecutionTarget::ServerCapability {
            capability_id,
            payload,
            requires_confirmation,
        } => {
            assert_eq!(capability_id, "chat.context.compact");
            assert!(requires_confirmation);
            assert_eq!(payload["chatId"], "chat-42");
            assert_eq!(payload["strategy"], "auto");
        }
        other => panic!("expected ServerCapability, got {other:?}"),
    }

    // 3. Forbidden keys in form_inputs or extension_local_state are rejected fail-closed
    for bad_key in [
        "userConfirmed",
        "confirmationToken",
        "csrfToken",
        "password",
        "cookie",
        "protected.auth",
    ] {
        let mut bad_ctx = base_ctx.clone();
        bad_ctx
            .form_inputs
            .insert(bad_key.to_string(), serde_json::json!("spoof"));
        let err = build_typed_capability_payload("context.usage.read", None, &bad_ctx)
            .expect_err("forbidden key must be rejected");
        assert!(
            err.contains("forbidden"),
            "unexpected error for {bad_key}: {err}"
        );
    }

    // 4. Safe data-binding reflection updates only invoking extension & scopes translations per message
    let mut ext_model = BTreeMap::new();
    let mut msg_bindings = BTreeMap::new();

    let updated = apply_capability_result_to_bindings(
        "ext.context-meter",
        "context.usage.read",
        &serde_json::json!({
            "contextUsedPct": 78,
            "usedTokens": 62400,
            "maxTokens": 80000,
            "csrfToken": "MUST_NOT_BE_STORED"
        }),
        &mut ext_model,
        &mut msg_bindings,
        None,
    )
    .expect("reflect context usage");
    assert!(updated.contains(&"contextUsedPct".to_string()));
    assert_eq!(ext_model["contextUsedPct"], serde_json::json!(78));
    assert!(!ext_model.contains_key("csrfToken"));

    let mut cost_model = BTreeMap::new();
    apply_capability_result_to_bindings(
        "ext.cost-tracker",
        "billing.cost.read",
        &serde_json::json!({ "sessionCostUsd": 0.42, "budgetStatus": "Within Budget" }),
        &mut cost_model,
        &mut msg_bindings,
        None,
    )
    .expect("reflect cost");
    assert_eq!(cost_model["sessionCostUsd"], serde_json::json!(0.42));

    let scope_a = MessageExtensionScopeKey::new(1, "chat-42", "msg-101");
    let scope_b = MessageExtensionScopeKey::new(1, "chat-42", "msg-102");
    apply_capability_result_to_bindings(
        "ext.message-translator",
        "chat.message.translate",
        &serde_json::json!({ "translatedText": "Hello world", "targetLanguage": "en" }),
        &mut ext_model,
        &mut msg_bindings,
        Some(&scope_a),
    )
    .expect("reflect translation for msg-101");
    assert_eq!(
        msg_bindings
            .get(&scope_a)
            .and_then(|m| m.get("translatedText")),
        Some(&serde_json::json!("Hello world"))
    );
    assert!(
        !msg_bindings.contains_key(&scope_b),
        "msg-102 must not see msg-101 translation"
    );

    // Translate without scope_key fails closed
    assert!(
        apply_capability_result_to_bindings(
            "ext.message-translator",
            "chat.message.translate",
            &serde_json::json!({ "translatedText": "Leak" }),
            &mut ext_model,
            &mut msg_bindings,
            None,
        )
        .is_err()
    );
}
