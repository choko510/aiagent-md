import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from aiagent_api.intelligence_routes import build_intelligence_router
from aiagent_domain import tools as domain_tools
from aiagent_gateways.executors import from_env as executors_from_env
from aiagent_gateways.intelligence_executor import IntelligenceToolExecutor
from aiagent_intelligence import (
    InMemoryIntelligenceStore,
    IntelligenceService,
    intelligence_availability_decision,
)
from fastapi import FastAPI, Header
from fastapi.testclient import TestClient


def _sample_records(now_iso: str) -> list[dict]:
    return [
        {
            "source_id": "site_alpha",
            "listing_id": "a1",
            "entity_kind": "product",
            "title": "Acme Camera Z1 256GB",
            "extractor_revision": "v1",
            "fetched_at": now_iso,
            "observed_at": now_iso,
            "evidence_ref": {"evidence_id": "ev-a1", "source_id": "site_alpha", "fetched_at": now_iso},
            "currency": "JPY",
            "price_minor": 40000,
            "price_exponent": 0,
            "condition": "NEW",
            "attributes": {"brand": "Acme", "mpn": "Z1-256", "capacity": "256GB", "gtin": "4901234567894"},
        },
        {
            "source_id": "buyback_beta",
            "listing_id": "b1",
            "entity_kind": "product",
            "title": "Acme Z1-256 256GB",
            "extractor_revision": "v1",
            "fetched_at": now_iso,
            "observed_at": now_iso,
            "evidence_ref": {"evidence_id": "ev-b1", "source_id": "buyback_beta", "fetched_at": now_iso},
            "currency": "JPY",
            "price_minor": 45000,
            "price_exponent": 0,
            "condition": "NEW",
            "attributes": {"brand": "Acme", "mpn": "Z1-256", "capacity": "256GB", "gtin": "4901234567894"},
        },
    ]


def test_default_off_production_fail_closed_and_profile_tools_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AIAGENT_INTELLIGENCE_ENABLED", raising=False)
    monkeypatch.delenv("AIAGENT_INTELLIGENCE_ALLOW_PRODUCTION", raising=False)
    assert intelligence_availability_decision(profile="development") == (False, "INTELLIGENCE_DISABLED")
    assert intelligence_availability_decision(profile="production", enabled=True) == (
        False,
        "INTELLIGENCE_PRODUCTION_DISABLED",
    )
    assert intelligence_availability_decision(profile="production", enabled=True, allow_production=True) == (True, "OK")

    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    execs = executors_from_env(db=None, sentinel=None)
    assert "intelligence" not in execs

    # Default and development profiles must NOT be altered.
    assert "intelligence_analyze" not in domain_tools.PROFILE_TOOLS["default"]
    assert "intelligence_analyze" not in domain_tools.PROFILE_TOOLS["development"]
    assert domain_tools.TOOLS["intelligence_analyze"].risk_class == "read"
    assert domain_tools.TOOLS["intelligence_analyze"].approval_required is False


def test_api_routes_end_to_end_and_cross_owner_404(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_INTELLIGENCE_ENABLED", "1")
    store = InMemoryIntelligenceStore()
    svc = IntelligenceService(store=store)

    def _fake_scope(x_user: str = Header(default="u1"), x_tenant: str = Header(default="t1")) -> SimpleNamespace:
        return SimpleNamespace(tenant_id=x_tenant, user_id=x_user, workspace_id="w1")

    app = FastAPI()
    app.include_router(
        build_intelligence_router(
            lambda: None,
            _fake_scope,
            profile="test",
            service_factory=lambda: svc,
        )
    )
    client = TestClient(app)

    st = client.get("/v1/intelligence/status")
    assert st.status_code == 200
    assert st.json()["enabled"] is True
    assert st.json()["productionReady"] is False

    now_iso = datetime(2026, 11, 30, 12, 0, tzinfo=UTC).isoformat()
    analyze_res = client.post(
        "/v1/intelligence/analyze",
        json={"records": _sample_records(now_iso), "targetCurrency": "JPY", "minProfitMinor": 3000},
        headers={"x-user": "u1", "x-tenant": "t1"},
    )
    assert analyze_res.status_code == 200
    body = analyze_res.json()
    analysis_id = body["assessmentId"]
    assert body["payload"]["comparisons"][0]["decision"] == "MATCH"
    assert body["payload"]["decisionRisks"][0]["status"] == "ELIGIBLE"
    assert body["payload"]["decisionRisks"][0]["netPnl"]["worstMinor"] == "5000"
    assert body["payload"]["decisionRisks"][0]["meetsMinProfitConfirmed"] is True

    # Same owner can fetch analysis; cross-owner gets 404.
    assert client.get(f"/v1/intelligence/analyses/{analysis_id}", headers={"x-user": "u1"}).status_code == 200
    assert client.get(f"/v1/intelligence/analyses/{analysis_id}", headers={"x-user": "u2"}).status_code == 404
    assert (
        client.get(f"/v1/intelligence/analyses/{analysis_id}", headers={"x-user": "u1", "x-tenant": "t2"}).status_code
        == 404
    )

    # Mappings & override CAS through API
    maps = client.get("/v1/intelligence/mappings", headers={"x-user": "u1"}).json()["mappings"]
    assert len(maps) == 1
    mid = maps[0]["mapping_id"]
    assert (
        client.post(
            f"/v1/intelligence/mappings/{mid}/override",
            json={"expectedRevision": 1, "action": "SPLIT", "reason": "split test"},
            headers={"x-user": "u2"},
        ).status_code
        == 404
    )
    split_res = client.post(
        f"/v1/intelligence/mappings/{mid}/override",
        json={"expectedRevision": 1, "action": "SPLIT", "reason": "split test"},
        headers={"x-user": "u1"},
    )
    assert split_res.status_code == 200
    assert split_res.json()["mapping"]["revision"] == 2
    assert analysis_id in split_res.json()["invalidatedAssessmentIds"]

    # Radar API route
    radar_res = client.post(
        "/v1/intelligence/radar/plan",
        json={
            "planId": "plan-api-1",
            "slots": [
                {
                    "providerId": "search_router",
                    "strategy": "search_expansion",
                    "query": "camera-deals",
                    "isExploration": True,
                }
            ],
            "searchPayloads": {
                "camera-deals": {
                    "backend": "searxng",
                    "observedAt": now_iso,
                    "results": [{"title": "Camera Deal", "url": "https://example.invalid/cam", "snippet": "deal"}],
                }
            },
        },
        headers={"x-user": "u1"},
    )
    assert radar_res.status_code == 200
    rbody = radar_res.json()
    assert rbody["outcome"]["autoPurchaseExecuted"] is False
    assert rbody["outcome"]["autoWatchRegistered"] is False
    assert rbody["outcome"]["uniqueCandidates"] == 1
    assert client.get("/v1/intelligence/radar/plan-api-1", headers={"x-user": "u2"}).status_code == 404


def test_tool_executor_runs_end_to_end_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_INTELLIGENCE_ENABLED", "1")
    executor = IntelligenceToolExecutor(db=None, store=InMemoryIntelligenceStore())
    executor.context["eff-1"] = {"tenant_id": "t1", "owner_user_id": "u1", "workspace_id": "w1"}
    now_iso = datetime(2026, 11, 30, 12, 0, tzinfo=UTC).isoformat()

    out = asyncio.run(
        executor.execute(
            "eff-1",
            {
                "action": "analyze",
                "records": _sample_records(now_iso),
                "targetCurrency": "JPY",
                "minProfitMinor": "3000",
            },
            None,
        )
    )
    assert out["untrustedData"] is True
    assert out["action"] == "analyze"
    risk = out["result"]["payload"]["decisionRisks"][0]
    assert risk["status"] == "ELIGIBLE"
    assert risk["netPnl"]["worstMinor"] == "5000"

    # Cross-owner record injected inside tool args must fail closed.
    from aiagent_gateways.executors import ExecutorFailed

    executor.context["eff-2"] = {"tenant_id": "t1", "owner_user_id": "u1", "workspace_id": "w1"}
    bad_rec = dict(_sample_records(now_iso)[0])
    bad_rec["owner_user_id"] = "u2"
    with pytest.raises(ExecutorFailed, match="CROSS_OWNER_DENIED"):
        asyncio.run(executor.execute("eff-2", {"action": "analyze", "records": [bad_rec]}, None))
