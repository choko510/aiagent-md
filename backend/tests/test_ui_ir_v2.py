"""UI IR v2, SemVer 2.0.0, iterative ExprAst, Manifest v2, and golden fixture parity tests."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from aiagent_domain.semver import (
    SemVerError,
    compare_semver,
    is_legacy_v1_version,
    matches_req,
    parse_semver,
)
from aiagent_domain.ui_ir_v2 import (
    ALLOWED_COMPONENT_KINDS_V2,
    CANONICAL_CAPABILITY_IDS,
    EXCLUSIVE_SLOT_IDS,
    MAX_EXPR_OPS_PER_RENDER,
    MAX_EXPRS_PER_SURFACE,
    MAX_STRING_BYTES_UTF8,
    RESERVED_NAMESPACE_PREFIXES,
    SHARED_SLOT_IDS,
    STABLE_SLOT_IDS,
    ExprEvalBudget,
    RejectCodeV2,
    eval_expr_ast,
    upgrade_v1_to_v2,
    validate_expr_ast,
    validate_manifest_v2,
    validate_surface_v2,
)

ROOT = Path(__file__).resolve().parents[2]
GOLDEN_PATH = ROOT / "contracts" / "ui_ir_v2_golden_fixtures.json"
IR_V1_FIXTURES = ROOT / "ui-shared" / "fixtures" / "ir-v1"


def _load_golden() -> dict[str, Any]:
    return json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. Catalog & Slot Contract Invariants
# ---------------------------------------------------------------------------


def test_catalog_has_29_components_and_16_stable_slots() -> None:
    assert len(ALLOWED_COMPONENT_KINDS_V2) == 29
    assert len(STABLE_SLOT_IDS) == 16
    assert len(SHARED_SLOT_IDS) == 14
    assert len(EXCLUSIVE_SLOT_IDS) == 2
    assert SHARED_SLOT_IDS.isdisjoint(EXCLUSIVE_SLOT_IDS)
    assert len(CANONICAL_CAPABILITY_IDS) >= 25


# ---------------------------------------------------------------------------
# 2. SemVer 2.0.0 Golden Vectors & Edge Cases
# ---------------------------------------------------------------------------


def test_semver_golden_vectors() -> None:
    sv_doc = _load_golden()["semver_vectors"]

    for item in sv_doc["valid_parse"]:
        parsed = parse_semver(item["input"])
        assert parsed.major == item["major"]
        assert parsed.minor == item["minor"]
        assert parsed.patch == item["patch"]
        assert list(parsed.prerelease) == item["prerelease"]
        assert list(parsed.build) == item["build"]
        assert str(parsed) == item["input"]

    for bad in sv_doc["invalid_parse"]:
        with pytest.raises(SemVerError):
            parse_semver(bad)

    for pair in sv_doc["compare"]:
        assert compare_semver(pair["a"], pair["b"]) == pair["expected"], f"compare failed: {pair}"

    for m in sv_doc["matches"]:
        assert matches_req(m["version"], m["req"]) is m["expected"], f"match failed: {m}"

    for leg in sv_doc["legacy_v1"]:
        assert is_legacy_v1_version(leg["version"]) is leg["expected"], f"legacy check failed: {leg}"


def test_semver_ordering_and_range_edge_cases() -> None:
    v1 = parse_semver("1.0.0-alpha.1")
    v2 = parse_semver("1.0.0-alpha.beta")
    v3 = parse_semver("1.0.0+build.1")
    v4 = parse_semver("1.0.0+build.2")
    assert v1 < v2 < v3
    assert v3.precedence_eq(v4)
    assert not (v3 < v4) and not (v4 < v3)

    assert matches_req("1.2.3", ">=1.0.0, <=1.2.3")
    assert not matches_req("1.2.4", ">=1.0.0, <=1.2.3")
    assert matches_req("1.2.3", ">1.2.2, <1.2.4")
    assert matches_req("2.0.0", "*")
    assert not matches_req("2.0.0-rc.1", "*")

    with pytest.raises(SemVerError):
        matches_req("1.0.0", "")
    with pytest.raises(SemVerError):
        matches_req("1.0.0", ">=1.0.0, ")


# ---------------------------------------------------------------------------
# 3. Golden Valid Surfaces (v1-compat + All 29 Components) & v1->v2 Upgrade
# ---------------------------------------------------------------------------


def test_golden_valid_surfaces_and_all_29_components() -> None:
    surfaces = _load_golden()["valid_surfaces_v2"]
    assert len(surfaces) >= 2

    seen_kinds: set[str] = set()
    for surf in surfaces:
        res_obj = validate_surface_v2(surf)
        assert res_obj.valid, f"{surf['surfaceId']} failed: {res_obj.reject_code} {res_obj.message}"

        res_raw = validate_surface_v2(json.dumps(surf))
        assert res_raw.valid, f"{surf['surfaceId']} raw failed: {res_raw.reject_code} {res_raw.message}"

        if surf["schemaVersion"] == 2:
            for node in surf["nodes"]:
                seen_kinds.add(node["kind"])
        else:
            upgraded = upgrade_v1_to_v2(surf)
            assert upgraded["schemaVersion"] == 2
            assert upgraded["catalog"] == "aiagent.rich.v2"
            assert validate_surface_v2(upgraded).valid
            # Verify dot-path binding was upgraded to RFC 6901 /data/...
            t1 = next(n for n in upgraded["nodes"] if n["id"] == "t1")
            assert t1["props"]["binding"] == "/data/usage/promptCount"

    assert seen_kinds == ALLOWED_COMPONENT_KINDS_V2


def test_v1_fixtures_parity_and_upgrade() -> None:
    for fname in ("valid_usage_dashboard.json", "valid_travel_itinerary_widget.json"):
        raw = (IR_V1_FIXTURES / fname).read_text(encoding="utf-8")
        res = validate_surface_v2(raw)
        assert res.valid, f"v1 fixture {fname} failed v2 validator: {res.reject_code} {res.message}"

        upgraded = upgrade_v1_to_v2(raw)
        assert upgraded["schemaVersion"] == 2
        assert upgraded["catalog"] == "aiagent.rich.v2"
        assert validate_surface_v2(upgraded).valid


def test_strict_integer_schema_version_rejects_bool_float_string_and_unknown_int() -> None:
    base = {
        "schemaVersion": 2,
        "catalog": "aiagent.rich.v2",
        "surfaceId": "sv-check",
        "revision": 1,
        "root": "r",
        "fallbackText": "ok",
        "actions": [],
        "nodes": [{"id": "r", "kind": "Text", "props": {"text": "ok"}}],
    }
    for bad_sv in (True, False, "1", "1.0", "2", "2.0", 1.0, 2.0, 0, 3, -1, None):
        cand = {**base, "schemaVersion": bad_sv}
        res = validate_surface_v2(cand)
        assert not res.valid, f"schemaVersion={bad_sv!r} unexpectedly accepted"
        assert res.reject_code == RejectCodeV2.INVALID_SCHEMA_VERSION


# ---------------------------------------------------------------------------
# 4. Golden Valid Manifests (All 6 Reference Extensions)
# ---------------------------------------------------------------------------


def test_golden_valid_manifests_cover_all_6_reference_extensions() -> None:
    manifests = _load_golden()["valid_manifests_v2"]
    ext_ids = {m["extensionId"] for m in manifests}
    expected_refs = {
        "ext.context-meter",
        "ext.cost-tracker",
        "ext.message-translator",
        "ext.quick-prompts",
        "ext.agent-progress",
        "ext.custom-home",
    }
    assert expected_refs.issubset(ext_ids)

    for m in manifests:
        res = validate_manifest_v2(m)
        assert res.valid, f"manifest {m['extensionId']} failed: {res.reject_code} {res.message}"
        res_raw = validate_manifest_v2(json.dumps(m))
        assert res_raw.valid


def test_manifest_reserved_prefixes_all_blocked() -> None:
    base = _load_golden()["valid_manifests_v2"][0]
    for prefix in RESERVED_NAMESPACE_PREFIXES:
        bad = {**base, "extensionId": f"{prefix}spoof"}
        res = validate_manifest_v2(bad)
        assert not res.valid
        assert res.reject_code == RejectCodeV2.NAMESPACE_VIOLATION


# ---------------------------------------------------------------------------
# 5. Iterative Bounded ExprAst Golden Vectors & Runtime Budgets
# ---------------------------------------------------------------------------


def test_expr_ast_golden_vectors() -> None:
    vectors = _load_golden()["expr_vectors"]

    for vec in vectors["valid"]:
        v_res = validate_expr_ast(vec["expr"])
        assert v_res.valid, f"expr {vec['id']} failed validation: {v_res.reject_code} {v_res.message}"
        out = eval_expr_ast(vec["expr"], vec["context"])
        assert out == vec["expected"], f"expr {vec['id']} got {out!r}, expected {vec['expected']!r}"

    for vec in vectors["invalid"]:
        v_res = validate_expr_ast(vec["expr"])
        assert not v_res.valid, f"invalid expr {vec['id']} unexpectedly passed"
        assert v_res.reject_code == RejectCodeV2(vec["expectedRejectCode"])


def test_expr_ast_runtime_fuel_overflow_and_string_cap() -> None:
    # 1. Finite-only IEEE-754 overflow -> None
    assert eval_expr_ast({"op": "mul", "args": [1e308, 1e308]}) is None

    # 2. Concat UTF-8 cap at MAX_STRING_BYTES_UTF8
    big = "a" * 5000
    res = eval_expr_ast({"op": "concat", "args": [big, big]})
    assert isinstance(res, str)
    assert len(res.encode("utf-8")) == MAX_STRING_BYTES_UTF8

    # 3. Runtime render fuel cap (2048 ops)
    budget = ExprEvalBudget(remaining=3)
    with pytest.raises(ValueError, match="EXPR_RUNTIME_BUDGET_EXCEEDED"):
        eval_expr_ast({"op": "add", "args": [1, 2, 3, 4]}, budget=budget)

    # Confirm default budget equals ADR-044 constant
    assert ExprEvalBudget().remaining == MAX_EXPR_OPS_PER_RENDER

    # 4. $item and $index allowed only inside repeat scope
    assert not validate_expr_ast({"$item": "title"}, allow_item=False).valid
    assert validate_expr_ast({"$item": "title"}, allow_item=True).valid
    assert eval_expr_ast({"$item": "title"}, item={"title": "Task A"}, allow_item=True) == "Task A"
    assert eval_expr_ast({"$index": True}, index=3, allow_item=True) == 3


def test_max_exprs_per_surface_budget() -> None:
    # 129 nodes with $expr exceeds MAX_EXPRS_PER_SURFACE (128)
    g1 = [f"t{i}" for i in range(64)]
    g2 = [f"t{i}" for i in range(64, 128)]
    g3 = ["t128"]
    nodes: list[dict[str, Any]] = [
        {"id": "root", "kind": "Column", "children": ["g1", "g2", "g3"]},
        {"id": "g1", "kind": "Column", "children": g1},
        {"id": "g2", "kind": "Column", "children": g2},
        {"id": "g3", "kind": "Column", "children": g3},
    ]
    for i in range(MAX_EXPRS_PER_SURFACE + 1):
        nodes.append({"id": f"t{i}", "kind": "Text", "props": {"text": {"$expr": {"op": "concat", "args": ["n", i]}}}})
    surf = {
        "schemaVersion": 2,
        "catalog": "aiagent.rich.v2",
        "surfaceId": "too-many-exprs",
        "revision": 1,
        "root": "root",
        "fallbackText": "ok",
        "actions": [],
        "nodes": nodes,
    }
    res = validate_surface_v2(surf)
    assert not res.valid
    assert res.reject_code == RejectCodeV2.EXPR_BUDGET_EXCEEDED


# ---------------------------------------------------------------------------
# 6. Negative Threat Cases (>= 18 Distinct Cases)
# ---------------------------------------------------------------------------


def test_negative_threat_cases_golden_corpus() -> None:
    cases = _load_golden()["negative_threat_cases"]
    assert len(cases) >= 18

    for case in cases:
        cid = case["caseId"]
        target = case["target"]
        expected = RejectCodeV2(case["expectedRejectCode"])
        if target == "surface":
            res = validate_surface_v2(case["input"])
        elif target == "manifest":
            res = validate_manifest_v2(case["input"])
        else:
            raise AssertionError(f"unknown target {target}")

        assert not res.valid, f"threat case {cid} unexpectedly passed"
        assert res.reject_code == expected, f"threat case {cid}: got {res.reject_code}, expected {expected}"


# ---------------------------------------------------------------------------
# 7. P1-2 Nested CUI-T18 & Prototype Pollution + P1-5 Object Optional Deps
# ---------------------------------------------------------------------------


def test_p1_2_nested_cui_t18_and_prototype_pollution_rejected() -> None:
    # Nested XSS in Select options
    surf_select = {
        "schemaVersion": 2,
        "catalog": "aiagent.rich.v2",
        "surfaceId": "surf-nested-xss-select",
        "revision": 1,
        "root": "root",
        "fallbackText": "ok",
        "actions": [],
        "nodes": [
            {
                "id": "root",
                "kind": "Select",
                "props": {
                    "label": "Choose",
                    "options": [{"value": "a", "label": "<script>alert(1)</script>"}],
                },
            }
        ],
    }
    res_sel = validate_surface_v2(surf_select)
    assert not res_sel.valid
    assert res_sel.reject_code == RejectCodeV2.HTML_INJECTION_FORBIDDEN

    # Nested XSS in Table rows
    surf_table = {
        "schemaVersion": 2,
        "catalog": "aiagent.rich.v2",
        "surfaceId": "surf-nested-xss-table",
        "revision": 1,
        "root": "root",
        "fallbackText": "ok",
        "actions": [],
        "nodes": [
            {
                "id": "root",
                "kind": "Table",
                "props": {
                    "columns": [{"key": "name", "label": "Name"}],
                    "rows": [{"name": "javascript:alert(1)"}],
                },
            }
        ],
    }
    res_tbl = validate_surface_v2(surf_table)
    assert not res_tbl.valid
    assert res_tbl.reject_code == RejectCodeV2.HTML_INJECTION_FORBIDDEN

    # Nested XSS in dataModel & localState
    surf_dm = {
        "schemaVersion": 2,
        "catalog": "aiagent.rich.v2",
        "surfaceId": "surf-nested-xss-dm",
        "revision": 1,
        "root": "root",
        "fallbackText": "ok",
        "dataModel": {"nested": {"payload": '<img src=x onerror="alert(1)">'}},
        "actions": [],
        "nodes": [{"id": "root", "kind": "Text", "props": {"text": "Safe"}}],
    }
    res_dm = validate_surface_v2(surf_dm)
    assert not res_dm.valid
    assert res_dm.reject_code == RejectCodeV2.HTML_INJECTION_FORBIDDEN

    # Prototype pollution key in localState
    surf_proto = {
        "schemaVersion": 2,
        "catalog": "aiagent.rich.v2",
        "surfaceId": "surf-proto-ls",
        "revision": 1,
        "root": "root",
        "fallbackText": "ok",
        "localState": {"nested": {"__proto__": {"isAdmin": True}}},
        "actions": [],
        "nodes": [{"id": "root", "kind": "Text", "props": {"text": "Safe"}}],
    }
    res_proto = validate_surface_v2(surf_proto)
    assert not res_proto.valid
    assert res_proto.reject_code == RejectCodeV2.UNSAFE_BINDING_PATH


def test_p1_5_manifest_object_form_optional_dependencies() -> None:
    manifest = {
        "schemaVersion": 2,
        "tier": 1,
        "extensionId": "acme.opt-dep",
        "publisher": "acme",
        "name": "opt-dep",
        "displayName": "Optional Dep",
        "version": "1.0.0",
        "minHostVersion": "2.0.0",
        "kind": "ui-extension",
        "platforms": ["desktop_egui"],
        "permissions": ["ui.slot.workspace_panels"],
        "dependencies": {
            "acme.base-kit": {"range": "^1.0.0", "optional": True},
            "acme.core-kit": ">=1.0.0",
        },
        "contributes": {
            "slots": [
                {
                    "contributionId": "panel-1",
                    "slotId": "workspace.panels",
                    "mutation": "append",
                    "title": "Panel",
                }
            ]
        },
        "integrity": {"catalogId": "aiagent.rich.v2", "wasmAllowed": False, "scriptAllowed": False},
    }
    ok = validate_manifest_v2(manifest)
    assert ok.valid, ok.message

    # Non-boolean optional must be rejected
    bad_opt = copy.deepcopy(manifest)
    bad_opt["dependencies"]["acme.base-kit"]["optional"] = "yes"
    res_bad = validate_manifest_v2(bad_opt)
    assert not res_bad.valid
    assert res_bad.reject_code == RejectCodeV2.INVALID_MANIFEST

    # Unknown dependency key must be rejected
    bad_key = copy.deepcopy(manifest)
    bad_key["dependencies"]["acme.base-kit"]["extra"] = 1
    res_key = validate_manifest_v2(bad_key)
    assert not res_key.valid
    assert res_key.reject_code == RejectCodeV2.UNKNOWN_FIELD
