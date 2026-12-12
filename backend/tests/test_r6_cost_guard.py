"""R6 Cost Guard tests (SPEC-GAP-0103): PricingSource classification and fail-closed unknown model pricing."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from typing import Any

import pytest
from aiagent_core import commands, control
from aiagent_core.commands import Scope
from aiagent_core.db import Database
from aiagent_domain.rpcwire import RpcError
from aiagent_gateways.model_gateway import (
    COST_UNKNOWN_MODEL_BLOCKED,
    PRICING_SOURCE_ESTIMATED,
    PRICING_SOURCE_OBSERVED,
    PRICING_SOURCE_UNKNOWN,
    PRICING_SOURCE_VERIFIED_FREE,
    ModelGateway,
    Route,
    RouteRates,
    SealedModelRequest,
)
from aiagent_gateways.providers import (
    Capability,
    EmbeddingCapability,
    FakeModelProvider,
    ProviderEvent,
)
from conftest import PgEnv

pytestmark = pytest.mark.pg


def _run(coro: Any) -> Any:
    if sys.platform == "win32":
        return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)
    return asyncio.run(coro)


def _claim_new(
    dbs: dict[str, Database],
    scope: Scope,
    goal: str,
    *,
    allowed_models: list[str] | None = None,
    max_cost_micro_usd: int | None = None,
) -> tuple[str, str, control.Claim]:
    ids = commands.submit_task(dbs["api"], scope, goal)
    if allowed_models is not None or max_cost_micro_usd is not None:
        with dbs["owner"].tx() as c:
            if allowed_models is not None:
                c.execute("UPDATE agent.runs SET allowed_models=%s WHERE id=%s", (allowed_models, ids["runId"]))
            if max_cost_micro_usd is not None:
                c.execute(
                    "UPDATE agent.runs SET max_cost_micro_usd=%s WHERE id=%s",
                    (max_cost_micro_usd, ids["runId"]),
                )
    claim = control.claim_run(dbs["runtime"], scope.tenant_id, ids["runId"], f"r6-cg-{ids['runId'][:8]}")
    return ids["taskId"], ids["runId"], claim


class _StubModelProvider:
    """In-process stub provider with configurable external_recipient and measured usage reporting."""

    def __init__(
        self,
        provider_name: str,
        *,
        external_recipient: bool,
        report_usage: bool = True,
        input_tokens: int = 1000,
        output_tokens: int = 500,
    ) -> None:
        self.provider_name = provider_name
        self.external_recipient = external_recipient
        self.report_usage = report_usage
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.calls = 0

    def capability(self, model: str) -> Capability:
        del model
        return Capability(
            tools=True,
            streaming=True,
            max_context_chars=128_000,
            provider=self.provider_name,
            external_recipient=self.external_recipient,
            max_output_tokens=4096,
        )

    async def stream(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        **kwargs: Any,
    ) -> AsyncIterator[ProviderEvent]:
        del model, system, messages, tools, kwargs
        self.calls += 1
        yield ProviderEvent("text", text="stub response ok")
        if self.report_usage:
            yield ProviderEvent("usage", usage={"input_tokens": self.input_tokens, "output_tokens": self.output_tokens})
        yield ProviderEvent("stop")


class _StubEmbeddingProvider:
    """In-process stub embedding provider with configurable external_recipient."""

    def __init__(self, provider_name: str, *, external_recipient: bool, dims: int = 8) -> None:
        self.provider_name = provider_name
        self.external_recipient = external_recipient
        self.dims = dims
        self.calls = 0

    def capability(self, model: str) -> EmbeddingCapability:
        del model
        return EmbeddingCapability(self.provider_name, self.external_recipient, self.dims, 8000)

    async def embed(
        self, model: str, text: str, *, purpose: str = "memory_search"
    ) -> tuple[list[float], dict[str, int]]:
        del model, text, purpose
        self.calls += 1
        return [0.1] * self.dims, {"input_tokens": 25}


def _make_req(claim: control.Claim, model: str, *, max_output_tokens: int | None = 128) -> SealedModelRequest:
    payload: dict[str, Any] = {
        "claim": claim.to_wire(),
        "stream": "main",
        "system": "sys",
        "model": model,
        "messages": [{"kind": "user", "content": "hello world"}],
        "tools": [],
    }
    if max_output_tokens is not None:
        payload["maxOutputTokens"] = max_output_tokens
    return SealedModelRequest.from_wire(payload)


def test_known_priced_model_observed_and_estimated_budget_enforcement(
    pg: PgEnv, dbs: dict[str, Database], tenant: dict[str, str]
) -> None:
    """Known priced model classifies as OBSERVED (measured) / ESTIMATED (unmeasured) with normal budget enforcement."""
    del pg
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    oa_measured = _StubModelProvider(
        "openai", external_recipient=True, report_usage=True, input_tokens=1000, output_tokens=500
    )
    rates = {"gpt-4o": RouteRates(1_000_000, 2_000_000, observed_at="2026-12-01T00:00:00Z", source="catalog")}

    gw = ModelGateway(
        dbs["model_gateway"],
        {"openai": oa_measured},
        {"gpt-4o": [Route("openai", "gpt-4o")]},
        consent={(scope.tenant_id, "openai")},
        route_rates=rates,
        run_micro_usd_limit=500_000,
    )
    _, run_id, claim = _claim_new(dbs, scope, "known priced measured", allowed_models=["gpt-4o"])
    res = _run(gw.complete(_make_req(claim, "gpt-4o")))
    assert res["pricingSource"] == PRICING_SOURCE_OBSERVED
    # 1000 * 1_000_000 / 1M + 500 * 2_000_000 / 1M = 1000 + 1000 = 2000 micro-USD
    assert res["estimatedCostMicroUsd"] == 2000
    assert oa_measured.calls == 1

    with dbs["owner"].conn() as c:
        row = c.execute(
            "SELECT usage_key, estimated_cost_micro_usd FROM agent.cost_usage_records WHERE run_id=%s",
            (run_id,),
        ).fetchone()
    assert row is not None
    assert int(row["estimated_cost_micro_usd"]) == 2000
    meta = gw.cost_ledger_metadata(str(row["usage_key"]))
    assert meta is not None
    assert meta["pricingSource"] == PRICING_SOURCE_OBSERVED
    assert meta["estimatedCostMicroUsd"] == 2000

    # Unmeasured token usage -> ESTIMATED
    oa_est = _StubModelProvider("openai", external_recipient=True, report_usage=False)
    gw_est = ModelGateway(
        dbs["model_gateway"],
        {"openai": oa_est},
        {"gpt-4o": [Route("openai", "gpt-4o")]},
        consent={(scope.tenant_id, "openai")},
        route_rates=rates,
        run_micro_usd_limit=500_000,
    )
    _, _, claim_est = _claim_new(dbs, scope, "known priced estimated", allowed_models=["gpt-4o"])
    res_est = _run(gw_est.complete(_make_req(claim_est, "gpt-4o")))
    assert res_est["pricingSource"] == PRICING_SOURCE_ESTIMATED
    assert res_est["estimatedCostMicroUsd"] is not None
    assert res_est["estimatedCostMicroUsd"] > 0

    # Tight budget cap exceeded -> BUDGET_EXHAUSTED, 0 provider calls
    oa_tight = _StubModelProvider("openai", external_recipient=True)
    gw_tight = ModelGateway(
        dbs["model_gateway"],
        {"openai": oa_tight},
        {"gpt-4o": [Route("openai", "gpt-4o")]},
        consent={(scope.tenant_id, "openai")},
        route_rates=rates,
        run_micro_usd_limit=10,
    )
    _, _, claim_tight = _claim_new(dbs, scope, "known priced over cap", allowed_models=["gpt-4o"])
    with pytest.raises(RpcError, match="BUDGET_EXHAUSTED"):
        _run(gw_tight.complete(_make_req(claim_tight, "gpt-4o")))
    assert oa_tight.calls == 0


def test_verified_free_local_and_fake_models_allowed_under_budget_cap(
    pg: PgEnv, dbs: dict[str, Database], tenant: dict[str, str]
) -> None:
    """Fake, local/ollama, mock, and explicitly verified-free models are VERIFIED_FREE and allowed under budget caps."""
    del pg
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    ollama = _StubModelProvider("ollama", external_recipient=False)
    mock_prov = _StubModelProvider("mock", external_recipient=False)
    free_tier = _StubModelProvider("openrouter", external_recipient=True)

    gw = ModelGateway(
        dbs["model_gateway"],
        {
            "fake": FakeModelProvider(),
            "ollama": ollama,
            "mock": mock_prov,
            "openrouter": free_tier,
        },
        {
            "fake-gateway": [Route("fake", "fake-1")],
            "llama3-local": [Route("ollama", "llama3.2")],
            "mock-model": [Route("mock", "mock-1")],
            "free-cloud": [Route("openrouter", "model:free")],
        },
        consent={(scope.tenant_id, "openrouter")},
        route_rates={"free-cloud": RouteRates(0, 0, source="verified_free")},
        run_micro_usd_limit=1,
        daily_micro_usd_limit=1,
    )

    for model_key in ("fake-gateway", "llama3-local", "mock-model", "free-cloud"):
        _, run_id, claim = _claim_new(dbs, scope, f"verified free {model_key}", allowed_models=[model_key])
        res = _run(gw.complete(_make_req(claim, model_key)))
        assert res["pricingSource"] == PRICING_SOURCE_VERIFIED_FREE
        assert res["estimatedCostMicroUsd"] == 0
        with dbs["owner"].conn() as c:
            row = c.execute(
                "SELECT usage_key, estimated_cost_micro_usd FROM agent.cost_usage_records WHERE run_id=%s",
                (run_id,),
            ).fetchone()
        assert row is not None
        assert int(row["estimated_cost_micro_usd"]) == 0
        meta = gw.cost_ledger_metadata(str(row["usage_key"]))
        assert meta is not None
        assert meta["pricingSource"] == PRICING_SOURCE_VERIFIED_FREE
        assert meta["estimatedCostMicroUsd"] == 0

    assert ollama.calls == 1
    assert mock_prov.calls == 1
    assert free_tier.calls == 1


def test_unknown_paid_model_blocked_fail_closed_under_budget_caps(
    pg: PgEnv, dbs: dict[str, Database], tenant: dict[str, str]
) -> None:
    """Unknown paid model under any active budget cap (run, daily, or DB run max_cost) fails closed with 0 calls."""
    del pg
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])

    # 1. Gateway run_micro_usd_limit active
    oa_run = _StubModelProvider("openai", external_recipient=True)
    gw_run = ModelGateway(
        dbs["model_gateway"],
        {"openai": oa_run},
        {"unknown-paid-v9": [Route("openai", "unknown-paid-v9")]},
        consent={(scope.tenant_id, "openai")},
        route_rates={},
        require_known_rates=False,
        run_micro_usd_limit=100_000,
    )
    _, run_id, claim = _claim_new(dbs, scope, "unknown under run cap", allowed_models=["unknown-paid-v9"])
    with pytest.raises(RpcError, match=COST_UNKNOWN_MODEL_BLOCKED):
        _run(gw_run.complete(_make_req(claim, "unknown-paid-v9")))
    assert oa_run.calls == 0

    with dbs["owner"].conn() as c:
        att = c.execute(
            "SELECT admitted, status_code, reason_code FROM agent.model_attempts WHERE run_id=%s",
            (run_id,),
        ).fetchone()
    assert att is not None
    assert att["admitted"] is False
    assert att["status_code"] == "DENIED"
    assert att["reason_code"] == COST_UNKNOWN_MODEL_BLOCKED

    # 2. Gateway daily_micro_usd_limit active
    oa_daily = _StubModelProvider("openai", external_recipient=True)
    gw_daily = ModelGateway(
        dbs["model_gateway"],
        {"openai": oa_daily},
        {"unknown-paid-v9": [Route("openai", "unknown-paid-v9")]},
        consent={(scope.tenant_id, "openai")},
        route_rates={},
        require_known_rates=False,
        daily_micro_usd_limit=100_000,
    )
    _, _, claim_d = _claim_new(dbs, scope, "unknown under daily cap", allowed_models=["unknown-paid-v9"])
    with pytest.raises(RpcError, match=COST_UNKNOWN_MODEL_BLOCKED):
        _run(gw_daily.complete(_make_req(claim_d, "unknown-paid-v9")))
    assert oa_daily.calls == 0

    # 3. DB agent.runs.max_cost_micro_usd active (no gateway-level limit)
    oa_db = _StubModelProvider("openai", external_recipient=True)
    gw_db = ModelGateway(
        dbs["model_gateway"],
        {"openai": oa_db},
        {"unknown-paid-v9": [Route("openai", "unknown-paid-v9")]},
        consent={(scope.tenant_id, "openai")},
        route_rates={},
        require_known_rates=False,
    )
    _, _, claim_db = _claim_new(
        dbs,
        scope,
        "unknown under db run cap",
        allowed_models=["unknown-paid-v9"],
        max_cost_micro_usd=50_000,
    )
    with pytest.raises(RpcError, match=COST_UNKNOWN_MODEL_BLOCKED):
        _run(gw_db.complete(_make_req(claim_db, "unknown-paid-v9")))
    assert oa_db.calls == 0


def test_unknown_paid_model_with_explicit_fallback_rate_uses_estimated(
    pg: PgEnv, dbs: dict[str, Database], tenant: dict[str, str]
) -> None:
    """When an explicit fallback_route_rate is configured, unpriced paid models are ESTIMATED and budget-enforced."""
    del pg
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    oa = _StubModelProvider("openai", external_recipient=True, input_tokens=1000, output_tokens=500)
    gw = ModelGateway(
        dbs["model_gateway"],
        {"openai": oa},
        {"unknown-paid-v9": [Route("openai", "unknown-paid-v9")]},
        consent={(scope.tenant_id, "openai")},
        route_rates={},
        require_known_rates=False,
        run_micro_usd_limit=500_000,
        fallback_route_rate=RouteRates(2_000_000, 4_000_000, source="fallback"),
    )
    _, _, claim = _claim_new(dbs, scope, "fallback rate", allowed_models=["unknown-paid-v9"])
    res = _run(gw.complete(_make_req(claim, "unknown-paid-v9")))
    assert res["pricingSource"] == PRICING_SOURCE_ESTIMATED
    # 1000 * 2M / 1M + 500 * 4M / 1M = 2000 + 2000 = 4000
    assert res["estimatedCostMicroUsd"] == 4000
    assert oa.calls == 1


def test_unknown_paid_model_without_budget_cap_tagged_unknown_never_zero(
    pg: PgEnv, dbs: dict[str, Database], tenant: dict[str, str]
) -> None:
    """Without any budget cap, unknown paid model still records UNKNOWN pricing and NULL cost (never $0)."""
    del pg
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    oa = _StubModelProvider("openai", external_recipient=True, report_usage=True)
    gw = ModelGateway(
        dbs["model_gateway"],
        {"openai": oa},
        {"unknown-paid-v9": [Route("openai", "unknown-paid-v9")]},
        consent={(scope.tenant_id, "openai")},
        route_rates={},
        require_known_rates=False,
        run_micro_usd_limit=None,
        daily_micro_usd_limit=None,
    )
    _, run_id, claim = _claim_new(dbs, scope, "unknown no cap", allowed_models=["unknown-paid-v9"])
    res = _run(gw.complete(_make_req(claim, "unknown-paid-v9")))
    assert res["pricingSource"] == PRICING_SOURCE_UNKNOWN
    assert res["estimatedCostMicroUsd"] is None
    assert oa.calls == 1

    with dbs["owner"].conn() as c:
        row = c.execute(
            "SELECT usage_key, estimated_cost_micro_usd FROM agent.cost_usage_records WHERE run_id=%s",
            (run_id,),
        ).fetchone()
    assert row is not None
    assert row["estimated_cost_micro_usd"] is None
    meta = gw.cost_ledger_metadata(str(row["usage_key"]))
    assert meta is not None
    assert meta["pricingSource"] == PRICING_SOURCE_UNKNOWN
    assert meta["estimatedCostMicroUsd"] is None


def test_studio_complete_fail_closed_for_unknown_and_allows_verified_free(
    pg: PgEnv, dbs: dict[str, Database], tenant: dict[str, str]
) -> None:
    """studio_complete enforces cost caps fail-closed for unknown paid models while allowing verified-free and priced models."""
    del pg
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    oa_unknown = _StubModelProvider("openai", external_recipient=True)
    oa_priced = _StubModelProvider("anthropic", external_recipient=True, input_tokens=100, output_tokens=50)

    gw = ModelGateway(
        dbs["model_gateway"],
        {
            "fake": FakeModelProvider(),
            "openai": oa_unknown,
            "anthropic": oa_priced,
        },
        {
            "fake-gateway": [Route("fake", "fake-1")],
            "unknown-studio-paid": [Route("openai", "unknown-studio-paid")],
            "claude-priced": [Route("anthropic", "claude-priced")],
        },
        consent={(scope.tenant_id, "openai"), (scope.tenant_id, "anthropic")},
        route_rates={"claude-priced": RouteRates(1_000_000, 2_000_000)},
        require_known_rates=False,
    )

    # Unknown paid model in studio_complete -> blocked fail-closed (never coerced to 0)
    with pytest.raises(RpcError, match=COST_UNKNOWN_MODEL_BLOCKED):
        _run(
            gw.studio_complete(
                tenant_id=scope.tenant_id,
                owner_user_id=scope.user_id,
                workspace_id=scope.workspace_id,
                system="studio",
                messages=[{"kind": "user", "content": "hi"}],
                model="unknown-studio-paid",
                max_output_tokens=128,
                max_cost_micro_usd=10_000,
            )
        )
    assert oa_unknown.calls == 0

    # Verified-free fake model in studio_complete -> allowed with VERIFIED_FREE and 0 cost
    free_res = _run(
        gw.studio_complete(
            tenant_id=scope.tenant_id,
            owner_user_id=scope.user_id,
            workspace_id=scope.workspace_id,
            system="studio",
            messages=[{"kind": "user", "content": "hi"}],
            model="fake-gateway",
            max_output_tokens=128,
            max_cost_micro_usd=10_000,
        )
    )
    assert free_res["usage"]["pricingSource"] == PRICING_SOURCE_VERIFIED_FREE
    assert free_res["usage"]["estimatedCostMicroUsd"] == 0

    # Known priced model in studio_complete -> allowed with OBSERVED and non-zero cost
    paid_res = _run(
        gw.studio_complete(
            tenant_id=scope.tenant_id,
            owner_user_id=scope.user_id,
            workspace_id=scope.workspace_id,
            system="studio",
            messages=[{"kind": "user", "content": "hi"}],
            model="claude-priced",
            max_output_tokens=128,
            max_cost_micro_usd=50_000,
        )
    )
    assert paid_res["usage"]["pricingSource"] == PRICING_SOURCE_OBSERVED
    assert paid_res["usage"]["estimatedCostMicroUsd"] == 200
    assert oa_priced.calls == 1


def test_background_extraction_and_retrieve_memories_cost_guard(
    pg: PgEnv, dbs: dict[str, Database], tenant: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Background extraction and semantic retrieval enforce fail-closed unknown pricing under budget caps."""
    del pg
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    monkeypatch.setenv("AIAGENT_MODEL", "unknown-bg-paid")

    # 1. Background extraction blocked fail-closed under daily_micro_usd_limit
    oa_bg_blocked = _StubModelProvider("openai", external_recipient=True)
    gw_bg_blocked = ModelGateway(
        dbs["model_gateway"],
        {"openai": oa_bg_blocked},
        {"unknown-bg-paid": [Route("openai", "unknown-bg-paid")]},
        consent={(scope.tenant_id, "openai")},
        route_rates={},
        require_known_rates=False,
        daily_micro_usd_limit=50_000,
    )
    with pytest.raises(RuntimeError, match=COST_UNKNOWN_MODEL_BLOCKED):
        gw_bg_blocked.complete_background_extraction_sync("sys", "conversation text")
    assert oa_bg_blocked.calls == 0

    # 2. Background extraction without budget cap tags UNKNOWN and cost_micro_usd=None (never 0)
    oa_bg_nocap = _StubModelProvider("openai", external_recipient=True)
    gw_bg_nocap = ModelGateway(
        dbs["model_gateway"],
        {"openai": oa_bg_nocap},
        {"unknown-bg-paid": [Route("openai", "unknown-bg-paid")]},
        consent={(scope.tenant_id, "openai")},
        route_rates={},
        require_known_rates=False,
    )
    text_out = gw_bg_nocap.complete_background_extraction_sync("sys", "conversation text")
    assert "stub response ok" in text_out
    assert gw_bg_nocap._last_background_extraction_meta["pricing_source"] == PRICING_SOURCE_UNKNOWN
    assert gw_bg_nocap._last_background_extraction_meta["cost_micro_usd"] is None

    # 3. Background extraction with VERIFIED_FREE model allowed under daily_micro_usd_limit
    monkeypatch.setenv("AIAGENT_MODEL", "ollama-local")
    ollama_bg = _StubModelProvider("ollama", external_recipient=False)
    gw_bg_free = ModelGateway(
        dbs["model_gateway"],
        {"ollama": ollama_bg},
        {"ollama-local": [Route("ollama", "llama3.2")]},
        route_rates={},
        require_known_rates=False,
        daily_micro_usd_limit=1,
    )
    free_out = gw_bg_free.complete_background_extraction_sync("sys", "conversation text")
    assert "stub response ok" in free_out
    assert gw_bg_free._last_background_extraction_meta["pricing_source"] == PRICING_SOURCE_VERIFIED_FREE
    assert gw_bg_free._last_background_extraction_meta["cost_micro_usd"] == 0

    # 4. retrieve_memories with unknown external embedding model under daily budget cap -> fail-closed keyword fallback
    monkeypatch.setenv("AIAGENT_MEMORY_SEMANTIC_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MEMORY_EMBEDDING_PROVIDER", "openai")
    monkeypatch.setenv("AIAGENT_MEMORY_EMBEDDING_MODEL", "unknown-embed-v9")
    monkeypatch.setenv("AIAGENT_MEMORY_EMBEDDING_DIMS", "8")
    emb_prov = _StubEmbeddingProvider("openai", external_recipient=True, dims=8)
    gw_emb = ModelGateway(
        dbs["model_gateway"],
        {"fake": FakeModelProvider()},
        {"fake-gateway": [Route("fake", "fake-1")]},
        embedding_providers={"openai": emb_prov},
        consent={(scope.tenant_id, "openai")},
        route_rates={},
        require_known_rates=False,
        daily_micro_usd_limit=50_000,
    )
    ret = _run(
        gw_emb.retrieve_owner_memory(
            tenant_id=scope.tenant_id,
            owner_user_id=scope.user_id,
            workspace_id=scope.workspace_id,
            query="budget test query",
            top_k=5,
        )
    )
    assert ret["retrievalMode"] == "keyword_fallback"
    assert ret["usedKeywordFallback"] is True
    assert ret["reason"] == COST_UNKNOWN_MODEL_BLOCKED
    assert ret["pricingSource"] == PRICING_SOURCE_UNKNOWN
    assert emb_prov.calls == 0
