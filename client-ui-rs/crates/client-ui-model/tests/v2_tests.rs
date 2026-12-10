use client_ui_model::{
    CATALOG_ID_V1, CATALOG_ID_V2, ComponentKind, ComponentKindV2, EvalBudget, ExprAst, ExprError,
    MAX_COLLECTION_ITEMS, MAX_EXPR_DEPTH, MAX_EXPR_NODES, MAX_EXPR_OPS_PER_RENDER,
    MAX_EXPRS_PER_SURFACE, MAX_NODES_V2, MAX_STRING_BYTES_UTF8, RESERVED_PREFIXES, RejectCode,
    SCHEMA_VERSION_V2, SlotId, SlotKind, classify_slot_id, eval_expr, has_reserved_prefix,
    is_legacy_v1_version, is_safe_expr_ref_path, is_valid_capability_id_v2, matches_req,
    matches_req_str, parse_expr_value, parse_semver, parse_version_req, upgrade_v1_to_v2,
    validate_expr, validate_manifest_v2, validate_surface_v2, validate_surface_value,
};
use serde_json::{Value, json};
use std::cmp::Ordering;

// =========================================================================
// 1. SemVer 2.0.0 & Legacy v1 Detection Tests
// =========================================================================

#[test]
fn semver_parsing_precedence_and_build_metadata() {
    let v = parse_semver("1.2.3-alpha.1+build.001").expect("valid semver");
    assert_eq!(v.major, 1);
    assert_eq!(v.minor, 2);
    assert_eq!(v.patch, 3);
    assert_eq!(v.pre, vec!["alpha", "1"]);
    assert_eq!(v.build, vec!["build", "001"]);
    assert_eq!(v.to_string(), "1.2.3-alpha.1+build.001");

    // SemVer 2.0.0 §11 precedence chain
    let chain = [
        "1.0.0-alpha",
        "1.0.0-alpha.1",
        "1.0.0-alpha.beta",
        "1.0.0-beta",
        "1.0.0-beta.2",
        "1.0.0-beta.11",
        "1.0.0-rc.1",
        "1.0.0",
    ];
    for pair in chain.windows(2) {
        let a = parse_semver(pair[0]).unwrap();
        let b = parse_semver(pair[1]).unwrap();
        assert_eq!(
            a.cmp_precedence(&b),
            Ordering::Less,
            "{} must be < {}",
            pair[0],
            pair[1]
        );
    }

    // Build metadata MUST be ignored for precedence
    let b1 = parse_semver("1.0.0+20130313144700").unwrap();
    let b2 = parse_semver("1.0.0+exp.sha.5114f85").unwrap();
    assert_eq!(b1.cmp_precedence(&b2), Ordering::Equal);

    // Invalid strict SemVer strings
    for bad in [
        "",
        "1",
        "1.2",
        "1.2.3.4",
        "01.2.3",
        "1.02.3",
        "1.2.03",
        "1.2.3-01",
        "1.2.3-",
        "1.2.3+",
        "1.2.3-alpha..1",
        "v1.2.3",
        "1.2.3 ",
    ] {
        assert!(
            parse_semver(bad).is_err(),
            "expected '{bad}' to fail strict SemVer 2.0.0 parsing"
        );
    }
}

#[test]
fn semver_requirements_and_legacy_v1_detection() {
    assert!(matches_req_str("1.5.0", "^1.2.3").unwrap());
    assert!(!matches_req_str("2.0.0", "^1.2.3").unwrap());
    assert!(!matches_req_str("1.2.2", "^1.2.3").unwrap());

    assert!(matches_req_str("0.2.9", "^0.2.3").unwrap());
    assert!(!matches_req_str("0.3.0", "^0.2.3").unwrap());

    assert!(matches_req_str("0.0.3", "^0.0.3").unwrap());
    assert!(!matches_req_str("0.0.4", "^0.0.3").unwrap());

    assert!(matches_req_str("1.2.9", "~1.2.3").unwrap());
    assert!(!matches_req_str("1.3.0", "~1.2.3").unwrap());

    assert!(matches_req_str("1.5.0", ">=1.2.0, <2.0.0").unwrap());
    assert!(!matches_req_str("2.0.0", ">=1.2.0, <2.0.0").unwrap());
    assert!(matches_req_str("1.2.0", "<=1.2.0, >1.1.9").unwrap());
    assert!(matches_req_str("1.2.3+meta", "=1.2.3").unwrap());

    // Prerelease range rule
    let req_stable = parse_version_req(">=1.2.0, <2.0.0").unwrap();
    let pre = parse_semver("1.2.3-alpha.1").unwrap();
    assert!(!matches_req(&pre, &req_stable));

    let req_pre = parse_version_req(">=1.2.3-alpha.0, <2.0.0").unwrap();
    assert!(matches_req(&pre, &req_pre));

    // Legacy v1 version detection
    assert!(is_legacy_v1_version("v1"));
    assert!(is_legacy_v1_version("1.0"));
    assert!(is_legacy_v1_version("2026.01.01"));
    assert!(is_legacy_v1_version("r42"));
    assert!(!is_legacy_v1_version("1.2.3"));
    assert!(!is_legacy_v1_version(""));
    assert!(!is_legacy_v1_version("bad version"));
}

// =========================================================================
// 2. Bounded Iterative ExprAst Tests
// =========================================================================

#[test]
fn expr_all_ops_and_finite_ieee754_arithmetic() {
    let ctx = json!({
        "context": { "usage": { "used": 80, "limit": 100, "tags": ["fast", "pro"] } },
        "user": { "name": "Ada", "nickname": null },
        "flags": { "compact": true, "debug": false }
    });
    let mut budget = EvalBudget::default();

    // Comparisons & Logic
    let cmp_expr = parse_expr_value(&json!({
        "op": "and",
        "args": [
            { "op": "gt", "left": { "op": "ref", "path": "context.usage.used" }, "right": { "op": "lit", "value": 50 } },
            { "op": "lte", "left": { "op": "ref", "path": "context.usage.used" }, "right": { "op": "ref", "path": "context.usage.limit" } },
            { "op": "eq", "left": { "op": "ref", "path": "flags.compact" }, "right": { "op": "lit", "value": true } },
            { "op": "ne", "left": { "op": "ref", "path": "user.name" }, "right": { "op": "lit", "value": "Bob" } },
            { "op": "not", "arg": { "op": "ref", "path": "flags.debug" } }
        ]
    }))
    .unwrap();
    assert_eq!(
        eval_expr(&cmp_expr, &ctx, &mut budget).unwrap(),
        json!(true)
    );

    // Or & Lt & Gte
    let or_expr = parse_expr_value(&json!({
        "op": "or",
        "args": [
            { "op": "lt", "left": { "op": "lit", "value": 10 }, "right": { "op": "lit", "value": 5 } },
            { "op": "gte", "left": { "op": "lit", "value": 5 }, "right": { "op": "lit", "value": 5 } }
        ]
    }))
    .unwrap();
    assert_eq!(eval_expr(&or_expr, &ctx, &mut budget).unwrap(), json!(true));

    // If & Coalesce & Len & In
    let if_expr = parse_expr_value(&json!({
        "op": "if",
        "cond": { "op": "in", "item": { "op": "lit", "value": "pro" }, "collection": { "op": "ref", "path": "context.usage.tags" } },
        "then": { "op": "coalesce", "args": [ { "op": "ref", "path": "user.nickname" }, { "op": "ref", "path": "user.name" } ] },
        "else": { "op": "lit", "value": "Guest" }
    }))
    .unwrap();
    assert_eq!(
        eval_expr(&if_expr, &ctx, &mut budget).unwrap(),
        json!("Ada")
    );

    let len_expr = parse_expr_value(&json!({
        "op": "len",
        "arg": { "op": "ref", "path": "context.usage.tags" }
    }))
    .unwrap();
    assert_eq!(eval_expr(&len_expr, &ctx, &mut budget).unwrap(), json!(2));

    // Arithmetic: Add, Sub, Mul, Div
    let math_expr = parse_expr_value(&json!({
        "op": "div",
        "left": {
            "op": "mul",
            "left": { "op": "sub", "left": { "op": "ref", "path": "context.usage.limit" }, "right": { "op": "lit", "value": 20 } },
            "right": { "op": "add", "left": { "op": "lit", "value": 1 }, "right": { "op": "lit", "value": 1 } }
        },
        "right": { "op": "lit", "value": 4 }
    }))
    .unwrap();
    assert_eq!(eval_expr(&math_expr, &ctx, &mut budget).unwrap(), json!(40));

    // Div by zero -> Null (finite-only IEEE-754)
    let div0 = parse_expr_value(&json!({
        "op": "div",
        "left": { "op": "lit", "value": 10 },
        "right": { "op": "lit", "value": 0 }
    }))
    .unwrap();
    assert_eq!(eval_expr(&div0, &ctx, &mut budget).unwrap(), Value::Null);

    // Overflow -> Null (non-finite)
    let overflow = parse_expr_value(&json!({
        "op": "mul",
        "left": { "op": "lit", "value": 1e308 },
        "right": { "op": "lit", "value": 10.0 }
    }))
    .unwrap();
    assert_eq!(
        eval_expr(&overflow, &ctx, &mut budget).unwrap(),
        Value::Null
    );

    // Concat & Format
    let concat_expr = parse_expr_value(&json!({
        "op": "concat",
        "args": [
            { "op": "ref", "path": "user.name" },
            { "op": "lit", "value": ": " },
            { "op": "ref", "path": "context.usage.used" },
            { "op": "lit", "value": "%" }
        ]
    }))
    .unwrap();
    assert_eq!(
        eval_expr(&concat_expr, &ctx, &mut budget).unwrap(),
        json!("Ada: 80%")
    );

    let fmt_expr = parse_expr_value(&json!({
        "op": "format",
        "template": "{0} used {1}/{2}",
        "args": [
            { "op": "ref", "path": "user.name" },
            { "op": "ref", "path": "context.usage.used" },
            { "op": "ref", "path": "context.usage.limit" }
        ]
    }))
    .unwrap();
    assert_eq!(
        eval_expr(&fmt_expr, &ctx, &mut budget).unwrap(),
        json!("Ada used 80/100")
    );
}

#[test]
fn expr_enforces_adr044_limits_and_ref_denylist() {
    assert_eq!(MAX_EXPR_DEPTH, 4);
    assert_eq!(MAX_EXPR_NODES, 16);
    assert_eq!(MAX_EXPR_OPS_PER_RENDER, 2048);
    assert_eq!(MAX_STRING_BYTES_UTF8, 8192);
    assert_eq!(MAX_COLLECTION_ITEMS, 256);

    // Depth 4 passes: Not(Not(Not(Lit)))
    let depth4 = ExprAst::Not {
        arg: Box::new(ExprAst::Not {
            arg: Box::new(ExprAst::Not {
                arg: Box::new(ExprAst::Lit { value: json!(true) }),
            }),
        }),
    };
    assert_eq!(validate_expr(&depth4).unwrap().depth, 4);

    // Depth 5 fails
    let depth5 = ExprAst::Not {
        arg: Box::new(depth4),
    };
    assert!(matches!(
        validate_expr(&depth5),
        Err(ExprError::MaxDepthExceeded { depth: 5, max: 4 })
    ));

    // 16 nodes passes (1 And + 15 Lit), 17 nodes fails (1 And + 16 Lit)
    let ok16 = ExprAst::And {
        args: (0..15)
            .map(|_| ExprAst::Lit { value: json!(true) })
            .collect(),
    };
    assert_eq!(validate_expr(&ok16).unwrap().node_count, 16);

    let bad17 = ExprAst::And {
        args: (0..16)
            .map(|_| ExprAst::Lit { value: json!(true) })
            .collect(),
    };
    assert!(matches!(
        validate_expr(&bad17),
        Err(ExprError::MaxNodesExceeded { nodes: 17, max: 16 })
    ));

    // Render budget exhaustion
    let mut tiny_budget = EvalBudget::new(2);
    let expr = parse_expr_value(&json!({
        "op": "add",
        "left": { "op": "lit", "value": 1 },
        "right": { "op": "lit", "value": 2 }
    }))
    .unwrap();
    assert!(matches!(
        eval_expr(&expr, &json!({}), &mut tiny_budget),
        Err(ExprError::BudgetExceeded { .. })
    ));

    // Concat string output > 8192 bytes fails closed
    let big_piece = "a".repeat(5000);
    let big_concat = ExprAst::Concat {
        args: vec![
            ExprAst::Lit {
                value: Value::String(big_piece.clone()),
            },
            ExprAst::Lit {
                value: Value::String(big_piece),
            },
        ],
    };
    let mut budget = EvalBudget::default();
    assert!(matches!(
        eval_expr(&big_concat, &json!({}), &mut budget),
        Err(ExprError::StringTooLarge { .. })
    ));

    // Collection > 256 items fails closed
    let big_ctx = json!({ "items": (0..257).collect::<Vec<i32>>() });
    let in_expr = parse_expr_value(&json!({
        "op": "in",
        "item": { "op": "lit", "value": 1 },
        "collection": { "op": "ref", "path": "items" }
    }))
    .unwrap();
    assert!(matches!(
        eval_expr(&in_expr, &big_ctx, &mut budget),
        Err(ExprError::CollectionLimitExceeded {
            items: 257,
            max: 256
        })
    ));

    // Strict Ref path allowlist & denylist
    assert!(is_safe_expr_ref_path("context.usage.percent"));
    assert!(is_safe_expr_ref_path("message.author.display_name"));
    for bad_path in [
        "__proto__.polluted",
        "user.constructor.name",
        "obj.prototype",
        "secret.api",
        "auth.session",
        "credential.id",
        "token.refresh",
        "a..b",
        "eval(1)",
        "${user.name}",
        "123.abc",
        "",
    ] {
        assert!(
            !is_safe_expr_ref_path(bad_path),
            "expected ref path '{bad_path}' to be rejected"
        );
    }
}

// =========================================================================
// 3. UI IR v2: 29 Components, v1->v2 Lossless Upgrade & Strict SchemaVersion
// =========================================================================

#[test]
fn v2_catalog_covers_all_29_components_and_schema_version_policy() {
    assert_eq!(ComponentKind::ALL.len(), 19);
    assert_eq!(ComponentKindV2::ALL.len(), 29);

    // Build a valid v2 surface containing all 10 new v2 components + core v1 components
    let surface = json!({
        "schemaVersion": 2,
        "catalog": CATALOG_ID_V2,
        "surfaceId": "ext_demo_all_v2",
        "revision": 1,
        "root": "root_col",
        "title": "All 10 V2 Components",
        "fallbackText": "Fallback plain text",
        "actions": [
            { "id": "act_cap", "kind": "InvokeCapability", "capability": "context.usage.read", "label": "Refresh" },
            { "id": "act_sel", "kind": "LocalSelect", "label": "Select" }
        ],
        "nodes": [
            {
                "id": "root_col",
                "kind": "Column",
                "children": [
                    "n_metric", "n_callout", "n_kv", "n_acc", "n_list",
                    "n_slider", "n_num", "n_dt", "n_choice", "n_code", "n_btn"
                ]
            },
            { "id": "n_metric", "kind": "Metric", "props": { "label": "Context", "value": "82%", "delta": "+4%", "deltaTone": "warning" } },
            { "id": "n_callout", "kind": "Callout", "props": { "title": "Heads up", "message": "Near context cap", "tone": "info", "dismissible": true } },
            { "id": "n_kv", "kind": "KeyValue", "props": { "items": [{"key": "Model", "value": "gemini"}], "layout": "inline" } },
            { "id": "n_acc", "kind": "Accordion", "props": { "sections": [{"id": "s1", "title": "Details"}], "allowMultiple": false } },
            { "id": "n_list", "kind": "List", "props": { "items": ["Alpha", "Beta"], "dense": true, "maxItems": 20 } },
            { "id": "n_slider", "kind": "Slider", "props": { "label": "Threshold", "min": 0, "max": 100, "step": 5, "value": 80, "actionId": "act_sel" } },
            { "id": "n_num", "kind": "NumberInput", "props": { "label": "Budget", "min": 1, "max": 500, "value": 100 } },
            { "id": "n_dt", "kind": "DateTimeInput", "props": { "label": "Schedule", "mode": "datetime", "value": "2026-12-10T09:00:00Z" } },
            { "id": "n_choice", "kind": "ChoiceGroup", "props": { "label": "Mode", "options": [{"value": "a", "label": "A"}], "multiple": false, "actionId": "act_sel" } },
            { "id": "n_code", "kind": "CodeBlock", "props": { "code": "fn main() { println!(\"ok\"); }", "language": "rust", "copyable": true, "maxLines": 50 } },
            {
                "id": "n_btn",
                "kind": "Button",
                "props": { "label": "Refresh", "actionId": "act_cap", "variant": "primary" },
                "when": { "op": "eq", "left": { "op": "lit", "value": 1 }, "right": { "op": "lit", "value": 1 } }
            }
        ]
    });
    let res = validate_surface_v2(&surface);
    assert!(res.valid, "expected valid v2 surface, got: {:?}", res);
    assert_eq!(res.value.unwrap().schema_version, SCHEMA_VERSION_V2);

    // String schemaVersion and unknown integers fail closed with INVALID_SCHEMA_VERSION
    for bad_sv in [json!("1.0"), json!("2.0"), json!(0), json!(3), json!(-1)] {
        let mut s = surface.clone();
        s["schemaVersion"] = bad_sv;
        let r = validate_surface_v2(&s);
        assert!(!r.valid);
        assert_eq!(r.reject_code, Some(RejectCode::INVALID_SCHEMA_VERSION));
    }

    // V2 component rejected under v1 catalog
    let mut bad_cat = surface.clone();
    bad_cat["catalog"] = json!(CATALOG_ID_V1);
    let r = validate_surface_v2(&bad_cat);
    assert!(!r.valid);
    assert_eq!(r.reject_code, Some(RejectCode::UNKNOWN_NODE_KIND));
}

#[test]
fn upgrade_v1_to_v2_is_lossless_and_validates() {
    let v1_json = json!({
        "schemaVersion": 1,
        "catalog": CATALOG_ID_V1,
        "surfaceId": "legacy_summary",
        "revision": 4,
        "root": "col",
        "title": "Legacy Panel",
        "fallbackText": "Legacy summary",
        "actions": [
            { "id": "toggle_1", "kind": "LocalToggle", "label": "Toggle" }
        ],
        "nodes": [
            { "id": "col", "kind": "Column", "children": ["txt", "tog"] },
            { "id": "txt", "kind": "Text", "props": { "text": "Hello v1" } },
            { "id": "tog", "kind": "Toggle", "props": { "label": "Enable", "checked": true, "actionId": "toggle_1" } }
        ],
        "dataModel": { "count": 42 }
    });

    let v1 = validate_surface_value(&v1_json).value.expect("valid v1");
    let v2 = upgrade_v1_to_v2(&v1);
    assert_eq!(v2.schema_version, 2);
    assert_eq!(v2.catalog, CATALOG_ID_V2);
    assert_eq!(v2.surface_id, v1.surface_id);
    assert_eq!(v2.revision, v1.revision);
    assert_eq!(v2.nodes.len(), v1.nodes.len());
    assert_eq!(v2.actions.len(), v1.actions.len());
    assert_eq!(v2.data_model, v1.data_model);

    // Upgraded v2 serializes and passes validate_surface_v2
    let v2_val = serde_json::to_value(&v2).unwrap();
    assert!(validate_surface_v2(&v2_val).valid);

    // Direct v1 input to validate_surface_v2 also seamlessly upgrades
    let direct = validate_surface_v2(&v1_json);
    assert!(direct.valid);
    assert_eq!(direct.value.unwrap().schema_version, 2);
}

#[test]
fn surface_v2_enforces_max_nodes_and_max_exprs_limits() {
    // 257 nodes exceeds MAX_NODES = 256
    let mut nodes = vec![json!({
        "id": "root",
        "kind": "Column",
        "children": (0..256).map(|i| format!("c_{i}")).collect::<Vec<_>>()
    })];
    for i in 0..256 {
        nodes.push(json!({
            "id": format!("c_{i}"),
            "kind": "Text",
            "props": { "text": "x" }
        }));
    }
    let too_many_nodes = json!({
        "schemaVersion": 2,
        "catalog": CATALOG_ID_V2,
        "surfaceId": "big_surface",
        "revision": 1,
        "root": "root",
        "fallbackText": "big",
        "actions": [],
        "nodes": nodes
    });
    let r = validate_surface_v2(&too_many_nodes);
    assert!(!r.valid);
    assert_eq!(r.reject_code, Some(RejectCode::MAX_NODES_EXCEEDED));
    assert_eq!(MAX_NODES_V2, 256);

    // 129 exprs exceeds MAX_EXPRS_PER_SURFACE = 128
    // Build 3 container groups (<= 64 children each) with 129 leaf Text nodes each having `when`
    let mut expr_nodes = vec![json!({
        "id": "root",
        "kind": "Column",
        "children": ["g0", "g1", "g2"]
    })];
    let mut idx = 0usize;
    for g in 0..3 {
        let mut kids = Vec::new();
        for _ in 0..43 {
            let id = format!("t_{idx}");
            kids.push(id.clone());
            expr_nodes.push(json!({
                "id": id,
                "kind": "Text",
                "props": { "text": "ok" },
                "when": { "op": "lit", "value": true }
            }));
            idx += 1;
        }
        expr_nodes.push(json!({
            "id": format!("g{g}"),
            "kind": "Column",
            "children": kids
        }));
    }
    assert_eq!(idx, MAX_EXPRS_PER_SURFACE + 1);
    let too_many_exprs = json!({
        "schemaVersion": 2,
        "catalog": CATALOG_ID_V2,
        "surfaceId": "expr_heavy",
        "revision": 1,
        "root": "root",
        "fallbackText": "exprs",
        "actions": [],
        "nodes": expr_nodes
    });
    let r2 = validate_surface_v2(&too_many_exprs);
    assert!(!r2.valid);
    assert_eq!(r2.reject_code, Some(RejectCode::INVALID_PROPS));
}

// =========================================================================
// 4. 16 Stable Slots, Reserved Prefixes, Capabilities & ManifestV2
// =========================================================================

#[test]
fn all_16_slots_and_reserved_prefixes_classified_correctly() {
    assert_eq!(SlotId::ALL.len(), 16);
    for slot in SlotId::ALL {
        let s = slot.as_str();
        let (parsed, kind) = classify_slot_id(s).expect("stable slot must classify");
        assert_eq!(parsed, slot);
        if matches!(slot, SlotId::HomeLayout | SlotId::WorkspaceDashboard) {
            assert_eq!(kind, SlotKind::Exclusive);
        } else {
            assert_eq!(kind, SlotKind::Shared);
        }
    }

    assert_eq!(RESERVED_PREFIXES.len(), 7);
    for prefix in RESERVED_PREFIXES {
        let candidate = format!("{prefix}header");
        assert!(has_reserved_prefix(&candidate));
        assert_eq!(
            classify_slot_id(&candidate),
            Err(RejectCode::SPOOFED_PROTECTED_CONTROL)
        );
    }

    // Capabilities
    assert!(is_valid_capability_id_v2("context.usage.read"));
    assert!(is_valid_capability_id_v2("ui.slot.chat_header_widgets"));
    assert!(!is_valid_capability_id_v2("invoke_tool"));
    assert!(!is_valid_capability_id_v2("tool.invoke_tool.run"));
    assert!(!is_valid_capability_id_v2("ui.slot.protected_approval"));
    assert!(!is_valid_capability_id_v2("two.segments"));
}

fn valid_manifest_json() -> Value {
    json!({
        "schemaVersion": 2,
        "extensionId": "ext.context-meter",
        "publisher": "community.metrics",
        "version": "1.2.0",
        "tier": 1,
        "catalogId": CATALOG_ID_V2,
        "platforms": ["desktop", "web", "android", "ios"],
        "contributions": [
            {
                "id": "meter_widget",
                "slot": "chat.header.widgets",
                "surfaceId": "meter_surface",
                "priority": 10,
                "when": { "op": "gt", "left": { "op": "ref", "path": "context.usage.percent" }, "right": { "op": "lit", "value": 0 } }
            }
        ],
        "surfaces": [
            {
                "schemaVersion": 2,
                "catalog": CATALOG_ID_V2,
                "surfaceId": "meter_surface",
                "revision": 1,
                "root": "root_metric",
                "fallbackText": "Context meter",
                "actions": [
                    { "id": "compact_now", "kind": "InvokeCapability", "capability": "context.compact.run", "requiresConfirmation": true }
                ],
                "nodes": [
                    { "id": "root_metric", "kind": "Metric", "props": { "label": "Context", "binding": "context.usage.percent", "unit": "%" } }
                ]
            }
        ],
        "capabilities": ["context.usage.read", "context.compact.run", "ui.slot.chat_header_widgets"],
        "dependencies": { "ext.shared-icons": "^1.0.0" },
        "optionalDependencies": { "ext.cost-tracker": ">=1.0.0, <2.0.0" },
        "conflicts": ["ext.legacy-meter"],
        "events": { "publishes": ["ext.context.updated"], "subscribes": ["ext.theme.changed"] },
        "settingsSchema": { "warnThreshold": { "type": "number", "default": 80 } },
        "resourceBudget": { "maxNodes": 32, "maxExpandedNodes": 64, "maxExprOps": 256, "maxStorageBytes": 4096 },
        "fallback": { "mode": "message", "message": "Context meter unavailable" },
        "artifactSha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        "license": "Apache-2.0",
        "provenance": {
            "source": "marketplace",
            "displayName": "Context Meter",
            "repository": "https://github.com/example/context-meter"
        }
    })
}

#[test]
fn manifest_v2_valid_passes_and_all_negative_threats_fail_closed() {
    let base = valid_manifest_json();
    let ok = validate_manifest_v2(&base);
    assert!(ok.valid, "expected valid manifest, got: {:?}", ok);

    // 1. Tier >= 2 (Guest WASM) rejected
    let mut tier2 = base.clone();
    tier2["tier"] = json!(2);
    assert_eq!(
        validate_manifest_v2(&tier2).reject_code,
        Some(RejectCode::FORBIDDEN_AUTHORITY_CLAIM)
    );

    // 2. String-parsed `when` rejected (must be structured ExprAst)
    let mut string_when = base.clone();
    string_when["contributions"][0]["when"] = json!("context.usage.percent > 80");
    assert_eq!(
        validate_manifest_v2(&string_when).reject_code,
        Some(RejectCode::INVALID_PROPS)
    );

    // 3. Direct invoke_tool in capabilities rejected
    let mut cap_tool = base.clone();
    cap_tool["capabilities"] = json!(["invoke_tool"]);
    assert_eq!(
        validate_manifest_v2(&cap_tool).reject_code,
        Some(RejectCode::FORBIDDEN_AUTHORITY_CLAIM)
    );

    // 4. Direct invoke_tool in actions rejected
    let mut act_tool = base.clone();
    act_tool["surfaces"][0]["actions"] = json!([
        { "id": "bad_act", "kind": "invoke_tool", "toolKey": "shell.exec" }
    ]);
    assert_eq!(
        validate_manifest_v2(&act_tool).reject_code,
        Some(RejectCode::SPOOFED_PROTECTED_CONTROL)
    );

    // 5. Reserved prefix on extensionId, slot, and event topic rejected
    for prefix in RESERVED_PREFIXES {
        let mut bad_ext = base.clone();
        bad_ext["extensionId"] = json!(format!("{prefix}spoof"));
        assert_eq!(
            validate_manifest_v2(&bad_ext).reject_code,
            Some(RejectCode::SPOOFED_PROTECTED_CONTROL)
        );

        let mut bad_slot = base.clone();
        bad_slot["contributions"][0]["slot"] = json!(format!("{prefix}bar"));
        assert_eq!(
            validate_manifest_v2(&bad_slot).reject_code,
            Some(RejectCode::SPOOFED_PROTECTED_CONTROL)
        );
    }

    // 6. Unknown field rejected
    let mut unknown = base.clone();
    unknown["unexpectedField"] = json!(true);
    assert_eq!(
        validate_manifest_v2(&unknown).reject_code,
        Some(RejectCode::UNKNOWN_FIELD)
    );

    // 7. HTML / JS / CSS / WASM / eval / javascript: / data:text/html rejected
    for payload in [
        "<script>alert(1)</script>",
        "javascript:alert(1)",
        "data:text/html,<svg onload=alert(1)>",
        "eval(document.cookie)",
        "https://evil.test/guest.wasm",
    ] {
        let mut xss = base.clone();
        xss["surfaces"][0]["fallbackText"] = json!(payload);
        assert_eq!(
            validate_manifest_v2(&xss).reject_code,
            Some(RejectCode::HTML_INJECTION_FORBIDDEN),
            "expected payload '{payload}' to fail closed"
        );
    }

    // 8. Dynamic $expr / $ref on artifactRef rejected
    let dyn_img = json!({
        "schemaVersion": 2,
        "catalog": CATALOG_ID_V2,
        "surfaceId": "dyn_img",
        "revision": 1,
        "root": "img1",
        "fallbackText": "img",
        "actions": [],
        "nodes": [{
            "id": "img1",
            "kind": "Image",
            "props": {
                "artifactRef": { "$ref": "user.avatar" },
                "alt": "avatar"
            }
        }]
    });
    assert_eq!(
        validate_surface_v2(&dyn_img).reject_code,
        Some(RejectCode::UNSAFE_RESOURCE_REF)
    );

    // 9. Password / secret inputs in extensions rejected
    let pwd_prop = json!({
        "schemaVersion": 2,
        "catalog": CATALOG_ID_V2,
        "surfaceId": "phish_form",
        "revision": 1,
        "root": "inp1",
        "fallbackText": "form",
        "actions": [],
        "nodes": [{
            "id": "inp1",
            "kind": "TextInput",
            "props": {
                "label": "Account",
                "type": "password"
            }
        }]
    });
    assert_eq!(
        validate_surface_v2(&pwd_prop).reject_code,
        Some(RejectCode::SPOOFED_PROTECTED_CONTROL)
    );

    let pwd_label = json!({
        "schemaVersion": 2,
        "catalog": CATALOG_ID_V2,
        "surfaceId": "phish_label",
        "revision": 1,
        "root": "inp1",
        "fallbackText": "form",
        "actions": [],
        "nodes": [{
            "id": "inp1",
            "kind": "TextInput",
            "props": {
                "label": "Enter Password"
            }
        }]
    });
    assert_eq!(
        validate_surface_v2(&pwd_label).reject_code,
        Some(RejectCode::SPOOFED_PROTECTED_CONTROL)
    );

    // 10. Non-SemVer manifest version rejected
    let mut bad_ver = base.clone();
    bad_ver["version"] = json!("v1.0");
    assert_eq!(
        validate_manifest_v2(&bad_ver).reject_code,
        Some(RejectCode::INVALID_SURFACE_META)
    );
}

// =========================================================================
// 5. Cross-Language Rust <-> Python Golden Fixture Parity (Reviewer C P0-2)
// =========================================================================

#[test]
fn golden_fixtures_v2_100_percent_parity() {
    use client_ui_model::v2::{eval_expr_json_v2, validate_expr_json_v2};

    let raw = std::fs::read_to_string(concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../../contracts/ui_ir_v2_golden_fixtures.json"
    ))
    .expect("golden fixtures JSON must exist at contracts/ui_ir_v2_golden_fixtures.json");
    let fixtures: Value = serde_json::from_str(&raw).expect("valid golden fixture JSON");

    // 1. valid_surfaces_v2 (2 surfaces)
    let valid_surfaces = fixtures["valid_surfaces_v2"]
        .as_array()
        .expect("valid_surfaces_v2 array");
    assert_eq!(valid_surfaces.len(), 2);
    for surf in valid_surfaces {
        let sid = surf["surfaceId"].as_str().unwrap_or("<unknown>");
        let res = validate_surface_v2(surf);
        assert!(
            res.valid,
            "golden valid surface '{sid}' failed validation: {:?}",
            res
        );
    }

    // 2. valid_manifests_v2 (6 reference manifests)
    let valid_manifests = fixtures["valid_manifests_v2"]
        .as_array()
        .expect("valid_manifests_v2 array");
    assert_eq!(valid_manifests.len(), 6);
    for manifest in valid_manifests {
        let eid = manifest["extensionId"].as_str().unwrap_or("<unknown>");
        let res = validate_manifest_v2(manifest);
        assert!(
            res.valid,
            "golden valid manifest '{eid}' failed validation: {:?}",
            res
        );
    }

    // 3. semver_vectors
    let sv = &fixtures["semver_vectors"];
    let valid_parse = sv["valid_parse"].as_array().expect("valid_parse");
    assert_eq!(valid_parse.len(), 5);
    for item in valid_parse {
        let input = item["input"].as_str().unwrap();
        let parsed = parse_semver(input).unwrap_or_else(|e| panic!("semver '{input}' failed: {e}"));
        assert_eq!(parsed.major, item["major"].as_u64().unwrap());
        assert_eq!(parsed.minor, item["minor"].as_u64().unwrap());
        assert_eq!(parsed.patch, item["patch"].as_u64().unwrap());
        let exp_pre: Vec<String> = item["prerelease"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap().to_string())
            .collect();
        let exp_build: Vec<String> = item["build"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap().to_string())
            .collect();
        assert_eq!(parsed.pre, exp_pre, "prerelease mismatch for {input}");
        assert_eq!(parsed.build, exp_build, "build mismatch for {input}");
    }

    let invalid_parse = sv["invalid_parse"].as_array().expect("invalid_parse");
    assert_eq!(invalid_parse.len(), 10);
    for bad in invalid_parse {
        let s = bad.as_str().unwrap();
        assert!(
            parse_semver(s).is_err(),
            "expected invalid semver '{s}' to fail"
        );
    }

    let compare = sv["compare"].as_array().expect("compare");
    assert_eq!(compare.len(), 9);
    for item in compare {
        let a = parse_semver(item["a"].as_str().unwrap()).unwrap();
        let b = parse_semver(item["b"].as_str().unwrap()).unwrap();
        let expected = match item["expected"].as_i64().unwrap() {
            -1 => Ordering::Less,
            0 => Ordering::Equal,
            1 => Ordering::Greater,
            other => panic!("unexpected compare expected: {other}"),
        };
        assert_eq!(
            a.cmp_precedence(&b),
            expected,
            "semver compare failed for {} vs {}",
            item["a"],
            item["b"]
        );
    }

    let matches = sv["matches"].as_array().expect("matches");
    assert_eq!(matches.len(), 14);
    for item in matches {
        let ver = item["version"].as_str().unwrap();
        let req = item["req"].as_str().unwrap();
        let exp = item["expected"].as_bool().unwrap();
        let actual = matches_req_str(ver, req)
            .unwrap_or_else(|e| panic!("matches_req_str({ver}, {req}) failed: {e}"));
        assert_eq!(actual, exp, "matches_req_str({ver}, {req}) mismatch");
    }

    let legacy_v1 = sv["legacy_v1"].as_array().expect("legacy_v1");
    assert_eq!(legacy_v1.len(), 5);
    for item in legacy_v1 {
        let ver = item["version"].as_str().unwrap();
        let exp = item["expected"].as_bool().unwrap();
        assert_eq!(
            is_legacy_v1_version(ver),
            exp,
            "is_legacy_v1_version({ver}) mismatch"
        );
    }

    // 4. expr_vectors
    let ev = &fixtures["expr_vectors"];
    let valid_exprs = ev["valid"].as_array().expect("expr valid");
    assert_eq!(valid_exprs.len(), 10);
    for item in valid_exprs {
        let id = item["id"].as_str().unwrap();
        let expr = &item["expr"];
        let ctx = &item["context"];
        let expected = &item["expected"];
        validate_expr_json_v2(expr)
            .unwrap_or_else(|e| panic!("valid expr '{id}' failed validate: {e:?}"));
        let mut budget = EvalBudget::default();
        let actual = eval_expr_json_v2(expr, ctx, &mut budget)
            .unwrap_or_else(|e| panic!("valid expr '{id}' failed eval: {e:?}"));
        assert_eq!(
            &actual, expected,
            "expr '{id}' mismatch: actual={actual:?}, expected={expected:?}"
        );
    }

    let invalid_exprs = ev["invalid"].as_array().expect("expr invalid");
    assert_eq!(invalid_exprs.len(), 6);
    for item in invalid_exprs {
        let id = item["id"].as_str().unwrap();
        let expr = &item["expr"];
        assert!(
            validate_expr_json_v2(expr).is_err(),
            "expected invalid expr '{id}' to be rejected"
        );
    }

    // 5. negative_threat_cases (all 22 T01-T22 fail closed)
    let threats = fixtures["negative_threat_cases"]
        .as_array()
        .expect("negative_threat_cases");
    assert_eq!(threats.len(), 22);
    for case in threats {
        let case_id = case["caseId"].as_str().unwrap();
        let target = case["target"].as_str().unwrap();
        let input = &case["input"];
        match target {
            "surface" => {
                let res = validate_surface_v2(input);
                assert!(
                    !res.valid,
                    "negative threat surface case '{case_id}' MUST be rejected"
                );
            }
            "manifest" => {
                let res = validate_manifest_v2(input);
                assert!(
                    !res.valid,
                    "negative threat manifest case '{case_id}' MUST be rejected"
                );
            }
            other => panic!("unexpected negative threat target '{other}' in {case_id}"),
        }
    }
}
