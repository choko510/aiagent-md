"""CAMP-K R2 tests: Unified Production Capability Gate, Fail-Closed Profile & /capabilities Auth.

Covers SPEC-GAP-0108, SPEC-GAP-0109, SPEC-GAP-0115.
"""

from __future__ import annotations

import pytest
from aiagent_core.capability_gate import (
    CAPABILITY_CONTRACTS,
    capability_matrix,
    evaluate_capability,
    resolve_effective_profile,
)
from aiagent_core.config import ConfigError
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient


def test_resolve_effective_profile_defaults_to_production_fail_closed() -> None:
    assert resolve_effective_profile(env={}) == "production"
    assert resolve_effective_profile(env={"AIAGENT_PROFILE": "production"}) == "production"
    assert resolve_effective_profile(env={"AIAGENT_PROFILE": "development"}) == "development"
    assert resolve_effective_profile(env={"AIAGENT_PROFILE": "test"}) == "test"
    with pytest.raises(ConfigError):
        resolve_effective_profile(env={"AIAGENT_PROFILE": "staging"})


def test_production_capability_gate_never_blanket_unlocks_disabled_features() -> None:
    pending_or_safety = [
        fid
        for fid, c in CAPABILITY_CONTRACTS.items()
        if c.category in ("intentional_safety_gate", "unimplemented_or_pending_campaign")
    ]
    assert len(pending_or_safety) >= 13
    for fid in pending_or_safety:
        d = evaluate_capability(fid, profile="production")
        assert d.allowed is False, f"{fid} must remain fail-closed in production"
        assert d.reason == CAPABILITY_CONTRACTS[fid].disabled_reason


def test_production_ready_upstream_prs_remain_enabled() -> None:
    for fid in ("x_connector_v2", "kanaria_asr_worker", "universal_connectivity"):
        d = evaluate_capability(fid, profile="production")
        assert d.allowed is True
        assert d.reason == "ok"


def test_gated_by_contract_requires_explicit_gates_in_production() -> None:
    d_closed = evaluate_capability("memory_semantic", profile="production")
    assert d_closed.allowed is False
    assert d_closed.reason == "MEMORY_SEMANTIC_PRODUCTION_DISABLED"
    assert "production_mem0_activation_context" in d_closed.unmet_gates

    d_open = evaluate_capability(
        "memory_semantic",
        profile="production",
        gates_satisfied={"production_mem0_activation_context": True},
    )
    assert d_open.allowed is True
    assert d_open.reason == "ok"


def test_unknown_capability_fails_closed() -> None:
    d = evaluate_capability("nonexistent_feature", profile="production")
    assert d.allowed is False
    assert d.reason == "UNKNOWN_CAPABILITY_FAIL_CLOSED"


def test_capability_matrix_returns_all_contracts() -> None:
    mat = capability_matrix(profile="production")
    assert len(mat) == len(CAPABILITY_CONTRACTS)
    assert all("featureId" in row and "allowed" in row and "reason" in row for row in mat)


def test_fail_closed_profile_defaults_when_env_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AIAGENT_PROFILE", raising=False)
    for flag in (
        "AIAGENT_CHANGE_INTELLIGENCE_ENABLED",
        "AIAGENT_ARTGEN_ENABLED",
        "AIAGENT_BROWSER_LIVE_OBSERVE_ENABLED",
        "AIAGENT_INTELLIGENCE_ENABLED",
        "AIAGENT_WEB_EXTRACTION_ENABLED",
    ):
        monkeypatch.setenv(flag, "1")

    from aiagent_api.change_routes import change_intelligence_availability_decision
    from aiagent_artifact_generation.contracts import artgen_availability_decision
    from aiagent_browser.live_observe import browser_live_observe_availability_decision
    from aiagent_core.ops import resolve_profile
    from aiagent_gateways.device_gates import evaluate_device_production_gates
    from aiagent_intelligence.contracts import intelligence_availability_decision
    from aiagent_multimodal.limits import mmi_availability_decision
    from aiagent_web_extraction.service import web_extraction_availability_decision

    assert resolve_profile() == "production"
    assert change_intelligence_availability_decision() == (False, "CHANGE_INTELLIGENCE_PRODUCTION_DISABLED")
    assert artgen_availability_decision()[0] is False
    assert browser_live_observe_availability_decision()[0] is False
    assert intelligence_availability_decision()[0] is False
    assert web_extraction_availability_decision()[0] is False
    allowed_mmi, reason_mmi = mmi_availability_decision()
    assert allowed_mmi is False or reason_mmi == "OK_ASR_WORKER_ONLY"
    dev_gates = evaluate_device_production_gates()
    assert dev_gates.profile == "production"


def test_capabilities_endpoints_require_auth() -> None:
    from aiagent_api.artifact_gen_routes import build_artifact_gen_router
    from aiagent_api.extraction_routes import build_extraction_router
    from aiagent_api.multimodal_api import build_router as build_mmi_router

    def _reject_auth() -> None:
        raise HTTPException(status_code=401, detail={"error": "UNAUTHORIZED"})

    app = FastAPI()
    app.include_router(build_artifact_gen_router(lambda: None, _reject_auth, profile="production"))
    app.include_router(build_extraction_router(_reject_auth, profile="production"))
    app.include_router(build_mmi_router(lambda: None, _reject_auth, profile="production"))

    client = TestClient(app)
    for path in (
        "/v1/artifacts/generated/capabilities",
        "/v1/web-extraction/capabilities",
        "/v1/multimodal/capabilities",
    ):
        resp = client.get(path)
        assert resp.status_code == 401, f"{path} must require authentication, got {resp.status_code}"
