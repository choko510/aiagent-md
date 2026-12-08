use client_ui_model::{
    ActionIntentV1, ActionKind, ComponentKind, MAX_ACTIVE_SURFACES, MAX_CHART_POINTS,
    MAX_CHILDREN_PER_NODE, MAX_DATA_MODEL_BYTES_UTF8, MAX_DEPTH, MAX_GLOBAL_QUEUED_UPDATES,
    MAX_NODES, MAX_SNAPSHOT_BYTES_UTF8, MAX_STRING_BYTES_UTF8, MAX_TABLE_ROWS, RejectCode,
    SurfaceUpdateQueue, contrast_ratio, validate_action_intent, validate_action_intent_value,
    validate_surface_raw, validate_surface_str, validate_surface_value, validate_theme_value,
};
use serde_json::{Map, Value, json};
use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};

fn repo_root() -> PathBuf {
    let manifest = Path::new(env!("CARGO_MANIFEST_DIR"));
    let root = manifest
        .parent()
        .and_then(Path::parent)
        .and_then(Path::parent)
        .expect("workspace repo root");
    root.to_path_buf()
}

fn fixtures_dir() -> PathBuf {
    let from_ws = Path::new("../../ui-shared/fixtures/ir-v1");
    if from_ws.exists() {
        return from_ws.to_path_buf();
    }
    repo_root().join("ui-shared").join("fixtures").join("ir-v1")
}

fn contracts_dir() -> PathBuf {
    repo_root().join("contracts").join("ui").join("v1")
}

fn read_json_file(path: &Path) -> (String, Value) {
    let raw = fs::read_to_string(path).unwrap_or_else(|e| panic!("read {:?}: {e}", path));
    let val: Value = serde_json::from_str(&raw).unwrap_or_else(|e| panic!("parse {:?}: {e}", path));
    (raw, val)
}

enum GeneratedCase {
    Raw(String),
    Object(Value),
}

fn build_generated_case(spec: &Value) -> GeneratedCase {
    let kind = spec["kind"].as_str().expect("generator kind");
    match kind {
        "flat_children" => {
            let root_id = spec["rootId"].as_str().unwrap();
            let prefix = spec["childIdPrefix"].as_str().unwrap();
            let child_count = spec["childCount"].as_u64().unwrap() as usize;
            let root_kind = spec["rootKind"].as_str().unwrap();
            let child_kind = spec["childKind"].as_str().unwrap();
            let children: Vec<String> = (0..child_count).map(|i| format!("{prefix}{i}")).collect();
            let mut nodes = vec![json!({
                "id": root_id,
                "kind": root_kind,
                "children": children,
            })];
            for cid in &children {
                nodes.push(json!({
                    "id": cid,
                    "kind": child_kind,
                    "props": { "text": "x" },
                }));
            }
            GeneratedCase::Object(json!({
                "schemaVersion": 1,
                "catalog": "aiagent.basic.v1",
                "surfaceId": "gen-flat-children",
                "revision": 1,
                "root": root_id,
                "fallbackText": "fallback",
                "actions": [],
                "nodes": nodes,
            }))
        }
        "oversized_raw_json" => {
            let target = spec["targetUtf8Bytes"].as_u64().unwrap() as usize;
            let fill = spec["fillChar"].as_str().unwrap();
            let base = r#"{"schemaVersion":1,"catalog":"aiagent.basic.v1","surfaceId":"gen-big","revision":1,"root":"r","fallbackText":"fb","actions":[],"nodes":[{"id":"r","kind":"Text","props":{"text":""#;
            let tail = r#""}}]}"#;
            let unit_bytes = fill.len();
            let base_bytes = base.len() + tail.len();
            let repeat = (target - base_bytes) / unit_bytes + 1;
            let mut raw = String::with_capacity(base_bytes + repeat * unit_bytes);
            raw.push_str(base);
            for _ in 0..repeat {
                raw.push_str(fill);
            }
            raw.push_str(tail);
            assert!(raw.len() >= target);
            GeneratedCase::Raw(raw)
        }
        "oversized_single_string" => {
            let target = spec["targetUtf8Bytes"].as_u64().unwrap() as usize;
            let fill = spec["fillChar"].as_str().unwrap();
            let repeat = target / fill.len() + 1;
            let s = fill.repeat(repeat);
            assert!(s.len() >= target);
            GeneratedCase::Object(json!({
                "schemaVersion": 1,
                "catalog": "aiagent.basic.v1",
                "surfaceId": "gen-big-str",
                "revision": 1,
                "root": "r",
                "fallbackText": "fallback",
                "actions": [],
                "nodes": [{ "id": "r", "kind": "Text", "props": { "text": s } }],
            }))
        }
        "oversized_data_model" => {
            let target = spec["targetUtf8Bytes"].as_u64().unwrap() as usize;
            let chunk_count = target / 8000 + 2;
            let mut dm = Map::new();
            let chunk = "a".repeat(7900);
            for i in 0..chunk_count {
                dm.insert(format!("k{i}"), Value::String(chunk.clone()));
            }
            GeneratedCase::Object(json!({
                "schemaVersion": 1,
                "catalog": "aiagent.basic.v1",
                "surfaceId": "gen-big-dm",
                "revision": 1,
                "root": "r",
                "fallbackText": "fallback",
                "dataModel": Value::Object(dm),
                "actions": [],
                "nodes": [{ "id": "r", "kind": "Text", "props": { "text": "ok" } }],
            }))
        }
        "oversized_table_rows" => {
            let row_count = spec["rowCount"].as_u64().unwrap() as usize;
            let rows: Vec<Value> = (0..row_count)
                .map(|i| json!({ "c1": format!("r{i}") }))
                .collect();
            GeneratedCase::Object(json!({
                "schemaVersion": 1,
                "catalog": "aiagent.basic.v1",
                "surfaceId": "gen-big-table",
                "revision": 1,
                "root": "r",
                "fallbackText": "fallback",
                "actions": [],
                "nodes": [{
                    "id": "r",
                    "kind": "Table",
                    "props": {
                        "columns": [{ "key": "c1", "label": "Col" }],
                        "rows": rows,
                    }
                }],
            }))
        }
        "oversized_chart_points" => {
            let pt_count = spec["pointCount"].as_u64().unwrap() as usize;
            let points: Vec<Value> = (0..pt_count)
                .map(|i| json!({ "x": i.to_string(), "y": i }))
                .collect();
            GeneratedCase::Object(json!({
                "schemaVersion": 1,
                "catalog": "aiagent.basic.v1",
                "surfaceId": "gen-big-chart",
                "revision": 1,
                "root": "r",
                "fallbackText": "fallback",
                "actions": [],
                "nodes": [{
                    "id": "r",
                    "kind": "Chart",
                    "props": {
                        "chartType": "line",
                        "series": [{ "name": "s1", "points": points }],
                    }
                }],
            }))
        }
        other => panic!("unknown generator kind: {other}"),
    }
}

#[test]
fn parity_catalog_matches_19_components_and_5_actions() {
    let (_, catalog) = read_json_file(&contracts_dir().join("catalog.v1.json"));
    assert_eq!(catalog["schemaVersion"].as_i64(), Some(1));
    assert_eq!(catalog["catalog"].as_str(), Some("aiagent.basic.v1"));

    let comp_keys: HashSet<&str> = catalog["components"]
        .as_object()
        .unwrap()
        .keys()
        .map(String::as_str)
        .collect();
    let expected_comp: HashSet<&str> = ComponentKind::ALL.iter().map(|k| k.as_str()).collect();
    assert_eq!(comp_keys, expected_comp);

    let act_keys: HashSet<&str> = catalog["allowedActionKinds"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_str().unwrap())
        .collect();
    let expected_act: HashSet<&str> = ActionKind::ALL.iter().map(|k| k.as_str()).collect();
    assert_eq!(act_keys, expected_act);
}

#[test]
fn parity_valid_surfaces_cover_all_19_components_and_5_actions() {
    let dir = fixtures_dir();
    let mut seen_kinds = HashSet::new();
    let mut seen_actions = HashSet::new();
    let mut has_binding = false;

    for fname in [
        "valid_usage_dashboard.json",
        "valid_travel_itinerary_widget.json",
    ] {
        let (raw, obj) = read_json_file(&dir.join(fname));
        let res_raw = validate_surface_str(&raw);
        assert!(
            res_raw.valid,
            "{fname} raw failed: {:?} {:?}",
            res_raw.reject_code, res_raw.message
        );

        let res_obj = validate_surface_value(&obj);
        assert!(
            res_obj.valid,
            "{fname} obj failed: {:?} {:?}",
            res_obj.reject_code, res_obj.message
        );

        let surf = res_raw.value.unwrap();
        for n in &surf.nodes {
            seen_kinds.insert(n.kind);
            if n.props.as_ref().is_some_and(|p| p.contains_key("binding")) {
                has_binding = true;
            }
        }
        for a in &surf.actions {
            seen_actions.insert(a.kind);
        }
    }

    let all_kinds: HashSet<ComponentKind> = ComponentKind::ALL.into_iter().collect();
    let all_actions: HashSet<ActionKind> = ActionKind::ALL.into_iter().collect();
    assert_eq!(seen_kinds, all_kinds);
    assert_eq!(seen_actions, all_actions);
    assert!(has_binding);
}

#[test]
fn parity_valid_themes_fixture_passes() {
    let (_, themes_doc) = read_json_file(&fixtures_dir().join("valid_themes.json"));
    let themes = themes_doc["themes"].as_array().unwrap();
    assert_eq!(themes.len(), 4);
    for theme in themes {
        let res = validate_theme_value(theme);
        assert!(
            res.valid,
            "theme {} failed: {:?} {:?}",
            theme["id"], res.reject_code, res.message
        );
        let text_hex = theme["colors"]["text"].as_str().unwrap();
        let bg_hex = theme["colors"]["background"].as_str().unwrap();
        assert!(contrast_ratio(text_hex, bg_hex) >= 4.5);
    }
}

#[test]
fn parity_adversarial_corpus_matches_every_reject_code() {
    let (_, corpus) = read_json_file(&fixtures_dir().join("adversarial_cases.json"));
    let cases = corpus["cases"].as_array().unwrap();
    assert!(cases.len() >= 37, "expected >= 37 adversarial cases");

    let mut total_assertions = 0usize;
    for case in cases {
        let case_id = case["caseId"].as_str().unwrap();
        let target = case["target"].as_str().unwrap();
        let input_mode = case["inputMode"].as_str().unwrap();
        let expected_str = case["expectedRejectCode"].as_str().unwrap();
        let expected_code = RejectCode::from_code_str(expected_str)
            .unwrap_or_else(|| panic!("unknown RejectCode in fixture: {expected_str}"));

        match input_mode {
            "raw_json_list" => {
                let payloads = case["rawJsonPayloads"].as_array().unwrap();
                for (i, payload) in payloads.iter().enumerate() {
                    let raw = payload.as_str().unwrap();
                    let res = validate_surface_str(raw);
                    assert!(!res.valid, "{case_id}[{i}] unexpectedly passed");
                    assert_eq!(
                        res.reject_code,
                        Some(expected_code),
                        "{case_id}[{i}] got {:?} ({:?}), expected {:?}",
                        res.reject_code,
                        res.message,
                        expected_code
                    );
                    total_assertions += 1;
                }
            }
            "generator" => {
                match build_generated_case(&case["generatorSpec"]) {
                    GeneratedCase::Raw(raw) => {
                        assert!(raw.len() > MAX_SNAPSHOT_BYTES_UTF8);
                        let res = validate_surface_raw(raw.as_bytes());
                        assert!(!res.valid, "{case_id} unexpectedly passed");
                        assert_eq!(
                            res.reject_code,
                            Some(expected_code),
                            "{case_id} got {:?}, expected {:?}",
                            res.reject_code,
                            expected_code
                        );
                    }
                    GeneratedCase::Object(obj) => {
                        let res = validate_surface_value(&obj);
                        assert!(!res.valid, "{case_id} unexpectedly passed");
                        assert_eq!(
                            res.reject_code,
                            Some(expected_code),
                            "{case_id} got {:?}, expected {:?}",
                            res.reject_code,
                            expected_code
                        );
                    }
                }
                total_assertions += 1;
            }
            "object" => {
                let input = &case["input"];
                let (valid, reject_code, message) = match target {
                    "surface" => {
                        let r = validate_surface_value(input);
                        (r.valid, r.reject_code, r.message)
                    }
                    "theme" => {
                        let r = validate_theme_value(input);
                        (r.valid, r.reject_code, r.message)
                    }
                    "action_intent" => {
                        let r = validate_action_intent_value(input);
                        (r.valid, r.reject_code, r.message)
                    }
                    other => panic!("unknown target {other}"),
                };
                assert!(!valid, "{case_id} unexpectedly passed");
                assert_eq!(
                    reject_code,
                    Some(expected_code),
                    "{case_id} got {:?} ({:?}), expected {:?}",
                    reject_code,
                    message,
                    expected_code
                );
                total_assertions += 1;
            }
            other => panic!("unknown inputMode: {other}"),
        }
    }

    assert!(total_assertions >= 41);

    // Also verify raw JSON string with oversized dataModel hits PAYLOAD_TOO_LARGE pre-parse
    let big_dm = match build_generated_case(&json!({
        "kind": "oversized_data_model",
        "targetUtf8Bytes": MAX_DATA_MODEL_BYTES_UTF8 + 1
    })) {
        GeneratedCase::Object(obj) => serde_json::to_string(&obj).unwrap(),
        GeneratedCase::Raw(_) => unreachable!(),
    };
    let res = validate_surface_str(&big_dm);
    assert_eq!(res.reject_code, Some(RejectCode::PAYLOAD_TOO_LARGE));
}

#[test]
fn parity_stream_patch_cases_and_rollback() {
    let (_, doc) = read_json_file(&fixtures_dir().join("stream_patch_cases.json"));
    let scenarios = doc["scenarios"].as_array().unwrap();
    assert_eq!(scenarios.len(), 6);

    for scenario in scenarios {
        let scenario_id = scenario["scenarioId"].as_str().unwrap();
        let mut q = SurfaceUpdateQueue::default();
        for (idx, step) in scenario["steps"].as_array().unwrap().iter().enumerate() {
            let res = q.apply_frame(&step["frame"]);
            let expected_accept = step["expectedDecision"].as_str().unwrap() == "ACCEPT";
            assert_eq!(
                res.accepted, expected_accept,
                "{scenario_id} step {idx}: {:?} {:?}",
                res.reject_code, res.message
            );
            assert_eq!(
                res.revision,
                step["expectedRevision"].as_i64(),
                "{scenario_id} step {idx} rev mismatch"
            );
            assert_eq!(
                res.last_seq,
                step["expectedLastSeq"].as_i64(),
                "{scenario_id} step {idx} seq mismatch"
            );
            if !expected_accept {
                let exp_code =
                    RejectCode::from_code_str(step["expectedRejectCode"].as_str().unwrap())
                        .unwrap();
                assert_eq!(
                    res.reject_code,
                    Some(exp_code),
                    "{scenario_id} step {idx} reject_code mismatch"
                );
            }
            if let Some(exp_resync) = step.get("expectedNeedsResync").and_then(Value::as_bool) {
                assert_eq!(res.needs_resync, exp_resync);
            }
        }
    }
}

#[test]
fn parity_exact_boundary_caps_and_i18n_pass() {
    // Japanese & normal RTL text
    let i18n = json!({
        "schemaVersion": 1,
        "catalog": "aiagent.basic.v1",
        "surfaceId": "surf-i18n-ok",
        "revision": 1,
        "root": "root",
        "fallbackText": "日本語とRTLテキストの正常表示テスト",
        "actions": [],
        "nodes": [
            { "id": "root", "kind": "Column", "children": ["jp", "ar", "he"] },
            { "id": "jp", "kind": "Text", "props": { "text": "北陸・雪道ドライブ計画（金沢〜白川郷〜富山）\n改行\tタブあり" } },
            { "id": "ar", "kind": "Text", "props": { "text": "مرحبا بكم في لوحة التحكم" } },
            { "id": "he", "kind": "Text", "props": { "text": "שלום עולם" } }
        ]
    });
    assert!(validate_surface_str(&i18n.to_string()).valid);

    // Depth 16 passes (1-based)
    let mut nodes_d16: Vec<Value> = (0..MAX_DEPTH - 1)
        .map(|i| json!({ "id": format!("d{i}"), "kind": "Column", "children": [format!("d{}", i + 1)] }))
        .collect();
    nodes_d16.push(json!({ "id": format!("d{}", MAX_DEPTH - 1), "kind": "Text", "props": { "text": "leaf16" } }));
    assert!(
        validate_surface_value(&json!({
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "bound-d16",
            "revision": 1,
            "root": "d0",
            "fallbackText": "ok",
            "actions": [],
            "nodes": nodes_d16,
        }))
        .valid
    );

    // 256 nodes pass
    let groups = ["g0", "g1", "g2", "g3"];
    let mut nodes_256 = vec![json!({ "id": "root", "kind": "Column", "children": groups })];
    let mut leaf_idx = 0usize;
    for (gi, gid) in groups.iter().enumerate() {
        let count = if gi < 3 { 63 } else { 62 };
        let cids: Vec<String> = (0..count).map(|j| format!("l{}", leaf_idx + j)).collect();
        leaf_idx += count;
        nodes_256.push(json!({ "id": gid, "kind": "Column", "children": cids }));
        for cid in cids {
            nodes_256.push(json!({ "id": cid, "kind": "Text", "props": { "text": "x" } }));
        }
    }
    assert_eq!(nodes_256.len(), MAX_NODES);
    assert!(
        validate_surface_value(&json!({
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "bound-256",
            "revision": 1,
            "root": "root",
            "fallbackText": "ok",
            "actions": [],
            "nodes": nodes_256,
        }))
        .valid
    );

    // 64 children pass
    let c64: Vec<String> = (0..MAX_CHILDREN_PER_NODE)
        .map(|i| format!("c{i}"))
        .collect();
    let mut nodes_c64 = vec![json!({ "id": "root", "kind": "Column", "children": c64 })];
    for cid in &c64 {
        nodes_c64.push(json!({ "id": cid, "kind": "Text", "props": { "text": "x" } }));
    }
    assert!(
        validate_surface_value(&json!({
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "bound-c64",
            "revision": 1,
            "root": "root",
            "fallbackText": "ok",
            "actions": [],
            "nodes": nodes_c64,
        }))
        .valid
    );

    // 8192-byte string passes
    assert!(
        validate_surface_value(&json!({
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "bound-str8k",
            "revision": 1,
            "root": "r",
            "fallbackText": "ok",
            "actions": [],
            "nodes": [{ "id": "r", "kind": "Text", "props": { "text": "a".repeat(MAX_STRING_BYTES_UTF8) } }],
        }))
        .valid
    );

    // 500 table rows pass
    let rows500: Vec<Value> = (0..MAX_TABLE_ROWS).map(|i| json!({ "c": i })).collect();
    assert!(
        validate_surface_value(&json!({
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "bound-rows500",
            "revision": 1,
            "root": "r",
            "fallbackText": "ok",
            "actions": [],
            "nodes": [{
                "id": "r",
                "kind": "Table",
                "props": { "columns": [{ "key": "c", "label": "C" }], "rows": rows500 }
            }],
        }))
        .valid
    );

    // 1000 chart points pass
    let pts1000: Vec<Value> = (0..MAX_CHART_POINTS)
        .map(|i| json!({ "x": i, "y": i }))
        .collect();
    assert!(
        validate_surface_value(&json!({
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "bound-pts1000",
            "revision": 1,
            "root": "r",
            "fallbackText": "ok",
            "actions": [],
            "nodes": [{
                "id": "r",
                "kind": "Chart",
                "props": { "chartType": "line", "series": [{ "name": "s", "points": pts1000 }] }
            }],
        }))
        .valid
    );
}

#[test]
fn parity_action_intent_and_queue_bounds() {
    for kind in ActionKind::ALL {
        let intent = ActionIntentV1 {
            surface_id: "surface-usage-dashboard-v1".to_string(),
            revision: 1,
            action_id: "act-1".to_string(),
            kind,
            idempotency_key: "idem-01940000-0001".to_string(),
            payload: Map::new(),
        };
        assert!(validate_action_intent(&intent).valid);
    }

    let make_snap = |surface_id: &str, seq: i64, rev: i64| {
        json!({
            "kind": "snapshot",
            "surfaceId": surface_id,
            "seq": seq,
            "revision": rev,
            "surface": {
                "schemaVersion": 1,
                "catalog": "aiagent.basic.v1",
                "surfaceId": surface_id,
                "revision": rev,
                "root": "r",
                "fallbackText": format!("rev {rev}"),
                "actions": [],
                "nodes": [{ "id": "r", "kind": "Text", "props": { "text": format!("v{rev}") } }],
            }
        })
    };

    // 16 active surfaces limit
    let mut q = SurfaceUpdateQueue::default();
    for i in 0..MAX_ACTIVE_SURFACES {
        assert_eq!(q.enqueue(&make_snap(&format!("surf-{i}"), 1, 1)), Ok(()));
    }
    assert_eq!(
        q.enqueue(&make_snap("surf-16", 1, 1)),
        Err(RejectCode::MAX_ACTIVE_SURFACES_EXCEEDED)
    );

    // Coalescing
    let mut q_coal = SurfaceUpdateQueue::default();
    for s in 1..50 {
        assert_eq!(q_coal.enqueue(&make_snap("surf-hot", s, s)), Ok(()));
    }
    assert_eq!(q_coal.queued_count(), 1);
    assert_eq!(q_coal.coalesced_count, 48);
    let drained = q_coal.drain(1000);
    assert_eq!(drained.len(), 1);
    assert!(drained[0].accepted);
    assert_eq!(drained[0].revision, Some(49));

    // Global queue cap 32
    let mut q_cap = SurfaceUpdateQueue::default();
    assert!(q_cap.apply_frame(&make_snap("surf-0", 1, 1)).accepted);
    for i in 0..MAX_GLOBAL_QUEUED_UPDATES {
        let seq = (i + 2) as i64;
        assert_eq!(
            q_cap.enqueue(&json!({
                "kind": "patch",
                "surfaceId": "surf-0",
                "seq": seq,
                "baseRevision": seq - 1,
                "revision": seq,
                "ops": [{ "op": "set_fallback_text", "fallbackText": format!("r{seq}") }]
            })),
            Ok(())
        );
    }
    assert_eq!(
        q_cap.enqueue(&json!({
            "kind": "patch",
            "surfaceId": "surf-0",
            "seq": 34,
            "baseRevision": 33,
            "revision": 34,
            "ops": [{ "op": "set_fallback_text", "fallbackText": "overflow" }]
        })),
        Err(RejectCode::QUEUE_OVERFLOW)
    );

    // Per-surface 10 Hz pacing (100ms)
    let mut q_pace = SurfaceUpdateQueue::default();
    assert!(q_pace.apply_frame(&make_snap("s1", 1, 1)).accepted);
    for seq in [2_i64, 3] {
        assert_eq!(
            q_pace.enqueue(&json!({
                "kind": "patch",
                "surfaceId": "s1",
                "seq": seq,
                "baseRevision": seq - 1,
                "revision": seq,
                "ops": [{ "op": "set_fallback_text", "fallbackText": format!("r{seq}") }]
            })),
            Ok(())
        );
    }
    let p1 = q_pace.drain(1000);
    assert_eq!(p1.len(), 1);
    assert_eq!(p1[0].revision, Some(2));
    assert_eq!(q_pace.drain(1050).len(), 0);
    let p3 = q_pace.drain(1100);
    assert_eq!(p3.len(), 1);
    assert_eq!(p3[0].revision, Some(3));

    // Aggregate 30/sec pacing
    let mut q_agg = SurfaceUpdateQueue::default();
    for i in 0..16 {
        assert_eq!(q_agg.enqueue(&make_snap(&format!("a-{i}"), 1, 1)), Ok(()));
    }
    assert_eq!(q_agg.drain(1000).len(), 16);
    for i in 0..16 {
        assert_eq!(q_agg.enqueue(&make_snap(&format!("a-{i}"), 2, 2)), Ok(()));
    }
    assert_eq!(q_agg.drain(1100).len(), 14);
    assert_eq!(q_agg.queued_count(), 2);
    assert_eq!(q_agg.drain(2000).len(), 2);
    assert_eq!(q_agg.get_last_valid_surface("a-0").unwrap().revision, 2);
}

#[test]
fn strict_json_rejects_surrogate_duplicate_keys_and_overflow_before_deser() {
    // \u0074ext == "text" already tested in IR-ADV-17; also test surrogate pair key dup and negative overflow
    let dup_surrogate = r#"{"schemaVersion":1,"catalog":"aiagent.basic.v1","surfaceId":"s","revision":1,"root":"r","fallbackText":"fb","nodes":[{"id":"r","kind":"Text","props":{"text":"a","\uD83D\uDE00":"1","\uD83D\uDE00":"2"}}],"actions":[]}"#;
    let res_dup = validate_surface_str(dup_surrogate);
    assert_eq!(res_dup.reject_code, Some(RejectCode::DUPLICATE_JSON_KEY));

    let neg_overflow = r#"{"schemaVersion":1,"catalog":"aiagent.basic.v1","surfaceId":"s","revision":1,"root":"r","fallbackText":"fb","nodes":[{"id":"r","kind":"Progress","props":{"value":-1e309}}],"actions":[]}"#;
    let res_num = validate_surface_str(neg_overflow);
    assert_eq!(res_num.reject_code, Some(RejectCode::NON_FINITE_NUMBER));
}
