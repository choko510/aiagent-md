"""Canonical IR v1, theme manifest, action intent, and coalescing queue tests (CUI-T01, CUI-T02, CUI-T03, CUI-T05)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import jsonschema
from aiagent_domain.ui_ir import (
    ALLOWED_ACTION_KINDS,
    ALLOWED_COMPONENT_KINDS,
    MAX_ACTIVE_SURFACES,
    MAX_CHART_POINTS,
    MAX_CHILDREN_PER_NODE,
    MAX_DATA_MODEL_BYTES_UTF8,
    MAX_DEPTH,
    MAX_GLOBAL_QUEUED_UPDATES,
    MAX_NODES,
    MAX_SNAPSHOT_BYTES_UTF8,
    MAX_STRING_BYTES_UTF8,
    MAX_TABLE_ROWS,
    RejectCode,
    SurfaceUpdateQueue,
    contrast_ratio,
    validate_action_intent,
    validate_surface,
    validate_theme,
)

ROOT = Path(__file__).resolve().parents[2]
UI_CONTRACTS = ROOT / "contracts" / "ui" / "v1"
IR_FIXTURES = ROOT / "ui-shared" / "fixtures" / "ir-v1"


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _build_generated_case(spec: dict[str, Any]) -> tuple[str | dict[str, Any], str]:
    kind = spec["kind"]
    if kind == "flat_children":
        root_id = spec["rootId"]
        prefix = spec["childIdPrefix"]
        child_count = int(spec["childCount"])
        children = [f"{prefix}{i}" for i in range(child_count)]
        nodes: list[dict[str, Any]] = [{"id": root_id, "kind": spec["rootKind"], "children": children}]
        for cid in children:
            nodes.append({"id": cid, "kind": spec["childKind"], "props": {"text": "x"}})
        return {
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "gen-flat-children",
            "revision": 1,
            "root": root_id,
            "fallbackText": "fallback",
            "actions": [],
            "nodes": nodes,
        }, "object"

    if kind == "oversized_raw_json":
        target = int(spec["targetUtf8Bytes"])
        fill = str(spec["fillChar"])
        # Build valid-looking JSON whose UTF-8 byte size exceeds MAX_SNAPSHOT_BYTES_UTF8
        base = (
            '{"schemaVersion":1,"catalog":"aiagent.basic.v1","surfaceId":"gen-big",'
            '"revision":1,"root":"r","fallbackText":"fb","actions":[],'
            '"nodes":[{"id":"r","kind":"Text","props":{"text":"'
        )
        tail = '"}}]}'
        unit_bytes = len(fill.encode("utf-8"))
        base_bytes = len(base.encode("utf-8")) + len(tail.encode("utf-8"))
        repeat = ((target - base_bytes) // unit_bytes) + 1
        raw = base + (fill * repeat) + tail
        assert len(raw.encode("utf-8")) >= target
        return raw, "raw"

    if kind == "oversized_single_string":
        target = int(spec["targetUtf8Bytes"])
        fill = str(spec["fillChar"])
        unit_bytes = len(fill.encode("utf-8"))
        repeat = (target // unit_bytes) + 1
        s = fill * repeat
        assert len(s.encode("utf-8")) >= target
        return {
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "gen-big-str",
            "revision": 1,
            "root": "r",
            "fallbackText": "fallback",
            "actions": [],
            "nodes": [{"id": "r", "kind": "Text", "props": {"text": s}}],
        }, "object"

    if kind == "oversized_data_model":
        target = int(spec["targetUtf8Bytes"])
        chunk_count = (target // 8000) + 2
        dm = {f"k{i}": "a" * 7900 for i in range(chunk_count)}
        return {
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "gen-big-dm",
            "revision": 1,
            "root": "r",
            "fallbackText": "fallback",
            "dataModel": dm,
            "actions": [],
            "nodes": [{"id": "r", "kind": "Text", "props": {"text": "ok"}}],
        }, "object"

    if kind == "oversized_table_rows":
        row_count = int(spec["rowCount"])
        rows = [{"c1": f"r{i}"} for i in range(row_count)]
        return {
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "gen-big-table",
            "revision": 1,
            "root": "r",
            "fallbackText": "fallback",
            "actions": [],
            "nodes": [
                {
                    "id": "r",
                    "kind": "Table",
                    "props": {
                        "columns": [{"key": "c1", "label": "Col"}],
                        "rows": rows,
                    },
                }
            ],
        }, "object"

    if kind == "oversized_chart_points":
        pt_count = int(spec["pointCount"])
        points = [{"x": str(i), "y": i} for i in range(pt_count)]
        return {
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "gen-big-chart",
            "revision": 1,
            "root": "r",
            "fallbackText": "fallback",
            "actions": [],
            "nodes": [
                {
                    "id": "r",
                    "kind": "Chart",
                    "props": {
                        "chartType": "line",
                        "series": [{"name": "s1", "points": points}],
                    },
                }
            ],
        }, "object"

    raise AssertionError(f"unknown generator kind: {kind}")


def test_catalog_contract_has_all_19_components() -> None:
    catalog = _load_json(UI_CONTRACTS / "catalog.v1.json")
    assert catalog["schemaVersion"] == 1
    assert catalog["catalog"] == "aiagent.basic.v1"
    assert set(catalog["components"].keys()) == ALLOWED_COMPONENT_KINDS
    assert len(catalog["components"]) == 19
    assert set(catalog["allowedActionKinds"]) == ALLOWED_ACTION_KINDS


def test_valid_surfaces_pass_json_schema_and_semantic_validator() -> None:
    surface_schema = _load_json(UI_CONTRACTS / "surface.schema.json")
    schema_validator = jsonschema.Draft202012Validator(surface_schema)

    seen_kinds: set[str] = set()
    seen_action_kinds: set[str] = set()
    has_binding = False

    for fname in ("valid_usage_dashboard.json", "valid_travel_itinerary_widget.json"):
        raw = (IR_FIXTURES / fname).read_text(encoding="utf-8")
        obj = json.loads(raw)
        schema_validator.validate(obj)

        res_raw = validate_surface(raw)
        assert res_raw.valid, f"{fname} raw failed: {res_raw.reject_code} {res_raw.message}"

        res_obj = validate_surface(obj)
        assert res_obj.valid, f"{fname} obj failed: {res_obj.reject_code} {res_obj.message}"

        for node in obj["nodes"]:
            seen_kinds.add(node["kind"])
            if isinstance(node.get("props"), dict) and "binding" in node["props"]:
                has_binding = True
        for act in obj["actions"]:
            seen_action_kinds.add(act["kind"])

    assert seen_kinds == ALLOWED_COMPONENT_KINDS
    assert seen_action_kinds == ALLOWED_ACTION_KINDS
    assert has_binding


def test_valid_surface_allows_japanese_and_normal_rtl_text() -> None:
    surface = {
        "schemaVersion": 1,
        "catalog": "aiagent.basic.v1",
        "surfaceId": "surf-i18n-ok",
        "revision": 1,
        "root": "root",
        "fallbackText": "日本語とRTLテキストの正常表示テスト",
        "actions": [],
        "nodes": [
            {"id": "root", "kind": "Column", "children": ["jp", "ar", "he"]},
            {
                "id": "jp",
                "kind": "Text",
                "props": {"text": "北陸・雪道ドライブ計画（金沢〜白川郷〜富山）\n改行\tタブあり"},
            },
            {"id": "ar", "kind": "Text", "props": {"text": "مرحبا بكم في لوحة التحكم"}},
            {"id": "he", "kind": "Text", "props": {"text": "שלום עולם"}},
        ],
    }
    res = validate_surface(json.dumps(surface, ensure_ascii=False))
    assert res.valid, f"unexpected rejection: {res.reject_code} {res.message}"


def test_exact_boundary_limits_succeed() -> None:
    # 1. Exact depth = 16 (root at 1 .. leaf at 16)
    nodes_d16 = [{"id": f"d{i}", "kind": "Column", "children": [f"d{i + 1}"]} for i in range(MAX_DEPTH - 1)]
    nodes_d16.append({"id": f"d{MAX_DEPTH - 1}", "kind": "Text", "props": {"text": "leaf16"}})
    assert validate_surface(
        {
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "bound-d16",
            "revision": 1,
            "root": "d0",
            "fallbackText": "ok",
            "actions": [],
            "nodes": nodes_d16,
        }
    ).valid

    # 2. Exact nodes = 256 (distributed across groups of <= 64 children)
    groups = ["g0", "g1", "g2", "g3"]
    nodes_256: list[dict[str, Any]] = [{"id": "root", "kind": "Column", "children": groups}]
    # 1 root + 4 groups + 251 leaves = 256 nodes
    leaf_idx = 0
    for gi, gid in enumerate(groups):
        count = 63 if gi < 3 else 62
        cids = [f"l{leaf_idx + j}" for j in range(count)]
        leaf_idx += count
        nodes_256.append({"id": gid, "kind": "Column", "children": cids})
        for cid in cids:
            nodes_256.append({"id": cid, "kind": "Text", "props": {"text": "x"}})
    assert len(nodes_256) == MAX_NODES
    assert validate_surface(
        {
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "bound-256",
            "revision": 1,
            "root": "root",
            "fallbackText": "ok",
            "actions": [],
            "nodes": nodes_256,
        }
    ).valid

    # 3. Exact children = 64, exact string = 8192 bytes, exact rows = 500, exact chart points = 1000
    c64 = [f"c{i}" for i in range(MAX_CHILDREN_PER_NODE)]
    nodes_64 = [{"id": "root", "kind": "Column", "children": c64}] + [
        {"id": cid, "kind": "Text", "props": {"text": "x"}} for cid in c64
    ]
    assert validate_surface(
        {
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "bound-c64",
            "revision": 1,
            "root": "root",
            "fallbackText": "ok",
            "actions": [],
            "nodes": nodes_64,
        }
    ).valid

    assert validate_surface(
        {
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "bound-str8k",
            "revision": 1,
            "root": "r",
            "fallbackText": "ok",
            "actions": [],
            "nodes": [{"id": "r", "kind": "Text", "props": {"text": "a" * MAX_STRING_BYTES_UTF8}}],
        }
    ).valid

    assert validate_surface(
        {
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "bound-rows500",
            "revision": 1,
            "root": "r",
            "fallbackText": "ok",
            "actions": [],
            "nodes": [
                {
                    "id": "r",
                    "kind": "Table",
                    "props": {
                        "columns": [{"key": "c", "label": "C"}],
                        "rows": [{"c": i} for i in range(MAX_TABLE_ROWS)],
                    },
                }
            ],
        }
    ).valid

    assert validate_surface(
        {
            "schemaVersion": 1,
            "catalog": "aiagent.basic.v1",
            "surfaceId": "bound-pts1000",
            "revision": 1,
            "root": "r",
            "fallbackText": "ok",
            "actions": [],
            "nodes": [
                {
                    "id": "r",
                    "kind": "Chart",
                    "props": {
                        "chartType": "line",
                        "series": [{"name": "s", "points": [{"x": i, "y": i} for i in range(MAX_CHART_POINTS)]}],
                    },
                }
            ],
        }
    ).valid


def test_valid_themes_pass_schema_and_contrast() -> None:
    theme_schema = _load_json(UI_CONTRACTS / "theme.schema.json")
    schema_validator = jsonschema.Draft202012Validator(theme_schema)
    themes_doc = _load_json(IR_FIXTURES / "valid_themes.json")
    assert len(themes_doc["themes"]) == 4

    for theme in themes_doc["themes"]:
        schema_validator.validate(theme)
        res = validate_theme(theme)
        assert res.valid, f"theme {theme['id']} failed: {res.reject_code} {res.message}"
        assert contrast_ratio(theme["colors"]["text"], theme["colors"]["background"]) >= 4.5


def test_action_intent_schema_and_validator() -> None:
    schema = _load_json(UI_CONTRACTS / "action-intent.schema.json")
    schema_validator = jsonschema.Draft202012Validator(schema)

    for kind in ALLOWED_ACTION_KINDS:
        intent = {
            "surfaceId": "surface-usage-dashboard-v1",
            "revision": 1,
            "actionId": "act-1",
            "kind": kind,
            "idempotencyKey": "idem-01940000-0001",
            "payload": {"selected": "7d"},
        }
        schema_validator.validate(intent)
        res = validate_action_intent(intent)
        assert res.valid, f"action intent {kind} failed: {res.reject_code} {res.message}"


def test_adversarial_corpus_parity() -> None:
    corpus = _load_json(IR_FIXTURES / "adversarial_cases.json")
    cases = corpus["cases"]
    assert len(cases) >= 35

    for case in cases:
        cid = case["caseId"]
        target = case["target"]
        mode = case["inputMode"]
        expected_code = RejectCode(case["expectedRejectCode"])

        if mode == "raw_json_list":
            for idx, raw_payload in enumerate(case["rawJsonPayloads"]):
                res = validate_surface(raw_payload)
                assert not res.valid, f"{cid}[{idx}] unexpectedly passed"
                assert res.reject_code == expected_code, f"{cid}[{idx}] got {res.reject_code}, expected {expected_code}"
        elif mode == "generator":
            generated, gen_mode = _build_generated_case(case["generatorSpec"])
            if gen_mode == "raw":
                assert isinstance(generated, str)
                assert len(generated.encode("utf-8")) > MAX_SNAPSHOT_BYTES_UTF8
            res = validate_surface(generated)
            assert not res.valid, f"{cid} unexpectedly passed"
            assert res.reject_code == expected_code, f"{cid} got {res.reject_code}, expected {expected_code}"
        elif mode == "object":
            payload = case["input"]
            if target == "surface":
                res = validate_surface(payload)
            elif target == "theme":
                res = validate_theme(payload)
            elif target == "action_intent":
                res = validate_action_intent(payload)
            else:
                raise AssertionError(f"unknown target {target}")
            assert not res.valid, f"{cid} unexpectedly passed"
            assert res.reject_code == expected_code, f"{cid} got {res.reject_code}, expected {expected_code}"
        else:
            raise AssertionError(f"unknown mode {mode}")

    # Also verify raw JSON pre-parse cap rejects payload > 256 KiB containing dataModel
    big_dm_raw = json.dumps(
        _build_generated_case({"kind": "oversized_data_model", "targetUtf8Bytes": MAX_DATA_MODEL_BYTES_UTF8 + 1})[0]
    )
    assert validate_surface(big_dm_raw).reject_code == RejectCode.PAYLOAD_TOO_LARGE


def test_stream_patch_cases_and_rollback() -> None:
    doc = _load_json(IR_FIXTURES / "stream_patch_cases.json")
    for scenario in doc["scenarios"]:
        q = SurfaceUpdateQueue()
        sid = scenario["scenarioId"]
        for idx, step in enumerate(scenario["steps"]):
            res = q.apply_frame(step["frame"])
            expected_accept = step["expectedDecision"] == "ACCEPT"
            assert res.accepted is expected_accept, f"{sid} step {idx}: {res}"
            assert res.revision == step["expectedRevision"], f"{sid} step {idx} rev mismatch"
            assert res.last_seq == step["expectedLastSeq"], f"{sid} step {idx} seq mismatch"
            if not expected_accept:
                assert res.reject_code == RejectCode(step["expectedRejectCode"]), f"{sid} step {idx} code mismatch"
            if "expectedNeedsResync" in step:
                assert res.needs_resync is step["expectedNeedsResync"]


def test_surface_update_queue_bounds_and_coalescing() -> None:
    def make_snap(surface_id: str, seq: int, rev: int) -> dict[str, Any]:
        return {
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
                "fallbackText": f"rev {rev}",
                "actions": [],
                "nodes": [{"id": "r", "kind": "Text", "props": {"text": f"v{rev}"}}],
            },
        }

    # 1. Max 16 active surfaces
    q = SurfaceUpdateQueue()
    for i in range(MAX_ACTIVE_SURFACES):
        ok, err = q.enqueue(make_snap(f"surf-{i}", 1, 1))
        assert ok and err is None
    ok17, err17 = q.enqueue(make_snap("surf-16", 1, 1))
    assert not ok17 and err17 == RejectCode.MAX_ACTIVE_SURFACES_EXCEEDED

    # 2. Coalescing: repeated snapshots for same surface collapse to latest snapshot
    q_coal = SurfaceUpdateQueue()
    for s in range(1, 50):
        ok, err = q_coal.enqueue(make_snap("surf-hot", s, s))
        assert ok and err is None
    assert q_coal.queued_count() == 1
    assert q_coal.coalesced_count == 48
    drained = q_coal.drain(1000)
    assert len(drained) == 1 and drained[0].accepted and drained[0].revision == 49

    # 3. Global queued updates cap = 32 (patches do not coalesce)
    q_cap = SurfaceUpdateQueue()
    q_cap.apply_frame(make_snap("surf-0", 1, 1))
    for i in range(MAX_GLOBAL_QUEUED_UPDATES):
        ok, err = q_cap.enqueue(
            {
                "kind": "patch",
                "surfaceId": "surf-0",
                "seq": i + 2,
                "baseRevision": i + 1,
                "revision": i + 2,
                "ops": [{"op": "set_fallback_text", "fallbackText": f"r{i + 2}"}],
            }
        )
        assert ok and err is None
    ok33, err33 = q_cap.enqueue(
        {
            "kind": "patch",
            "surfaceId": "surf-0",
            "seq": 34,
            "baseRevision": 33,
            "revision": 34,
            "ops": [{"op": "set_fallback_text", "fallbackText": "overflow"}],
        }
    )
    assert not ok33 and err33 == RejectCode.QUEUE_OVERFLOW

    # 4. Pacing: 10 Hz per surface (100ms min interval) & 30/s aggregate
    q_pace = SurfaceUpdateQueue()
    q_pace.apply_frame(make_snap("s1", 1, 1))
    for seq in (2, 3):
        q_pace.enqueue(
            {
                "kind": "patch",
                "surfaceId": "s1",
                "seq": seq,
                "baseRevision": seq - 1,
                "revision": seq,
                "ops": [{"op": "set_fallback_text", "fallbackText": f"r{seq}"}],
            }
        )
    r1 = q_pace.drain(1000)
    assert len(r1) == 1 and r1[0].revision == 2
    # 50ms later -> blocked by 10 Hz per-surface cap
    r2 = q_pace.drain(1050)
    assert len(r2) == 0
    # 100ms later -> allowed
    r3 = q_pace.drain(1100)
    assert len(r3) == 1 and r3[0].revision == 3

    # 5. Aggregate 30/s cap across 16 surfaces
    q_agg = SurfaceUpdateQueue()
    for i in range(16):
        q_agg.enqueue(make_snap(f"a-{i}", 1, 1))
    res_a = q_agg.drain(1000)
    assert len(res_a) == 16
    for i in range(16):
        q_agg.enqueue(make_snap(f"a-{i}", 2, 2))
    res_b = q_agg.drain(1100)
    # Only 14 more fit in the 1-second window (16 + 14 = 30)
    assert len(res_b) == 14
    assert q_agg.queued_count() == 2
    res_c = q_agg.drain(2000)
    assert len(res_c) == 2

    # 6. Preserved last valid surface copy cannot mutate internal state
    snap = copy.deepcopy(q_agg.get_last_valid_surface("a-0"))
    assert snap is not None and snap["revision"] == 2
