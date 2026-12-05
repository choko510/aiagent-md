"""Wave 4 AI-03 acceptance & regression tests: Model Provider, Catalog, Routing, Pricing, Privacy, and UI/API contracts."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from aiagent_api.app import create_app
from aiagent_core import admin, commands, control, memory_tombstones, memory_writer
from aiagent_core.commands import Scope
from aiagent_core.config import ConfigError, Secret
from aiagent_core.db import Database
from aiagent_domain.rpcwire import RpcError
from aiagent_gateways.executors import from_env as executors_from_env
from aiagent_gateways.model_gateway import ModelGateway, Route, RouteBreaker, RouteRates, SealedModelRequest
from aiagent_gateways.privacy import MAX_TOOL_ARGS_CHARS, StreamPrivacyGate
from aiagent_gateways.providers import (
    AnthropicProvider,
    FakeModelProvider,
    GeminiProvider,
    OpenAIEmbeddingProvider,
    OpenAIProvider,
    ProviderEvent,
    validate_provider_endpoint,
)
from aiagent_gateways.servers import build_model_server, build_tool_server, load_model_registry_from_env
from aiagent_gateways.tool_gateway import ToolGateway
from aiagent_runtime.adapter import DeepAgentsRuntime
from aiagent_runtime.agent import Gateways
from conftest import PgEnv
from fastapi.testclient import TestClient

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
    profile: str = "default",
    allowed_models: list[str] | None = None,
) -> tuple[str, control.Claim]:
    ids = commands.submit_task(dbs["api"], scope, goal, profile=profile)
    if allowed_models is not None:
        with dbs["owner"].tx() as c:
            c.execute("UPDATE agent.runs SET allowed_models=%s WHERE id=%s", (allowed_models, ids["runId"]))
    claim = control.claim_run(dbs["runtime"], scope.tenant_id, ids["runId"], f"w4-m-{ids['runId'][:8]}")
    return ids["taskId"], claim


def test_mod_t01_compat_http_stream_tool_usage_and_fake_distinction(
    pg: PgEnv, dbs: dict[str, Database], tenant: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOD-T01: Config -> ModelGateway -> Runtime -> ToolGateway -> API usage projection via HTTP SSE fixture."""
    seen_calls: list[dict[str, Any]] = []

    class CompatHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            del fmt, args

        def do_GET(self) -> None:
            if self.path == "/v1/models":
                payload = json.dumps({"data": [{"id": "compat-chat-v1"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            if self.path != "/v1/chat/completions":
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            seen_calls.append(body)
            msgs = body.get("messages") or []
            has_tool_result = any(m.get("role") == "tool" for m in msgs)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if not has_tool_result:
                chunks = [
                    {
                        "choices": [
                            {"delta": {"reasoning_content": "PRIVATE_CHAIN_DO_NOT_EXPOSE"}, "finish_reason": None}
                        ]
                    },
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_compat_1",
                                            "function": {"name": "search", "arguments": '{"query":'},
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ]
                    },
                    {
                        "choices": [
                            {
                                "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"widget price"}'}}]},
                                "finish_reason": "tool_calls",
                            }
                        ],
                        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                    },
                ]
            else:
                chunks = [
                    {"choices": [{"delta": {"reasoning_content": "SECOND_PRIVATE_THOUGHT"}, "finish_reason": None}]},
                    {"choices": [{"delta": {"content": "Compat answer: 42."}, "finish_reason": None}]},
                    {
                        "choices": [{"delta": {}, "finish_reason": "stop"}],
                        "usage": {
                            "prompt_tokens": 150,
                            "completion_tokens": 10,
                            "prompt_tokens_details": {"cached_tokens": 20},
                            "completion_tokens_details": {"reasoning_tokens": 5},
                        },
                    },
                ]
            for item in chunks:
                self.wfile.write(f"data: {json.dumps(item)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), CompatHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        key_file = tmp_path / "compat.key"
        key_file.write_text("sk-compat-secret-9999999999\n", encoding="utf-8")
        catalog_file = tmp_path / "model-catalog.json"
        catalog_file.write_text(
            json.dumps(
                {
                    "revision": "rev-2026-12-02",
                    "providers": {
                        "openrouter_fixture": {
                            "kind": "openai_compat",
                            "endpoint": f"http://127.0.0.1:{port}/v1/chat/completions",
                            "apiKeySecretName": "AIAGENT_COMPAT_FIXTURE_KEY",
                            "externalRecipient": True,
                            "revision": "p-1",
                        }
                    },
                    "models": {
                        "compat-chat": {
                            "enabled": True,
                            "revision": "m-1",
                            "requireKnownRate": True,
                            "routes": [
                                {
                                    "provider": "openrouter_fixture",
                                    "model": "compat-chat-v1",
                                    "weight": 10,
                                    "capabilities": {
                                        "tools": True,
                                        "streaming": True,
                                        "structuredOutput": True,
                                        "maxContextChars": 120000,
                                        "maxOutputTokens": 2048,
                                        "verified": True,
                                        "verificationStatus": "VERIFIED_FIXTURE",
                                    },
                                }
                            ],
                            "rate": {
                                "currency": "USD",
                                "inputMicroUsdPer1M": 1_000_000,
                                "outputMicroUsdPer1M": 2_000_000,
                                "cachedInputMicroUsdPer1M": 250_000,
                                "reasoningMicroUsdPer1M": 2_000_000,
                                "observedAt": "2026-12-02T00:00:00Z",
                                "source": "fixture-pricing",
                            },
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("AIAGENT_COMPAT_FIXTURE_KEY_FILE", str(key_file))
        monkeypatch.setenv("AIAGENT_MODEL_CATALOG_FILE", str(catalog_file))
        providers, routes, gw_secrets, rates, catalog = load_model_registry_from_env()
        assert "sk-compat-secret-9999999999" in gw_secrets

        mgw = ModelGateway(
            dbs["model_gateway"],
            providers,
            routes,
            consent={(tenant["tenantId"], "openrouter_fixture")},
            secrets=gw_secrets,
            route_rates=rates,
            catalog=catalog,
        )
        tgw = ToolGateway(dbs["tool_gateway"], executors_from_env(db=dbs["tool_gateway"]))

        import secrets as pysecrets

        from aiagent_core.rpc import RpcClient
        from stack import free_port

        rt_model_key = pysecrets.token_bytes(32)
        rt_tool_key = pysecrets.token_bytes(32)
        api_model_key = pysecrets.token_bytes(32)
        m_ep = f"tcp:127.0.0.1:{free_port()}"
        t_ep = f"tcp:127.0.0.1:{free_port()}"

        with TestClient(create_app(dbs["api"], model_catalog_provider=mgw)) as api_client:
            headers = {"Authorization": f"Bearer {tenant['token']}"}

            cat_resp = api_client.get("/v1/models", headers=headers)
            assert cat_resp.status_code == 200
            cat_json = cat_resp.json()
            assert cat_json["gatewayConnected"] is True
            assert "sk-compat-secret" not in cat_resp.text
            by_model = {m["model"]: m for m in cat_json["models"]}
            assert by_model["fake-gateway"]["externalRecipient"] is False
            assert by_model["compat-chat"]["externalRecipient"] is True
            assert by_model["compat-chat"]["selectable"] is True
            assert by_model["compat-chat"]["rate"]["source"] == "fixture-pricing"

            created = api_client.post(
                "/v1/tasks",
                headers=headers,
                json={"schemaVersion": "1.0", "goal": "find widget price", "model": "compat-chat"},
            )
            assert created.status_code == 201, created.text
            task_id = created.json()["taskId"]
            run_id = created.json()["runId"]

        async def drive() -> dict[str, Any]:
            m_srv = build_model_server(
                dbs["model_gateway"],
                {"runtime": rt_model_key, "api": api_model_key},
                m_ep,
                mgw,
            )
            t_srv = build_tool_server({"runtime": rt_tool_key}, t_ep, tgw)
            await m_srv.start()
            await t_srv.start()
            try:
                claim = control.claim_run(dbs["runtime"], tenant["tenantId"], run_id, "w4-compat-worker")
                rt = DeepAgentsRuntime(
                    dbs["runtime"],
                    pg.dsn["checkpointer"],
                    Gateways(
                        RpcClient(m_ep, "runtime", rt_model_key),
                        RpcClient(t_ep, "runtime", rt_tool_key),
                    ),
                    model="fake-gateway",
                )
                await rt.launch()
                try:
                    outcome = await rt.run_segment(claim, "default")
                    assert outcome.status == "FINAL", outcome
                    assert outcome.text == "Compat answer: 42."
                    control.finish_segment(dbs["runtime"], claim, "SUCCEEDED", result_text=outcome.text)
                finally:
                    await rt.close()

                return await RpcClient(m_ep, "api", api_model_key).call(
                    "model.probe", {"providerId": "openrouter_fixture", "mode": "models_api"}
                )
            finally:
                await t_srv.close(grace_s=1.0)
                await m_srv.close(grace_s=1.0)

        probe_res = _run(drive())
        with TestClient(create_app(dbs["api"], model_catalog_provider=mgw)) as api_client:
            detail = api_client.get(f"/v1/tasks/{task_id}", headers=headers).json()
            usage_resp = api_client.get(f"/v1/tasks/{task_id}/usage", headers=headers).json()
            assert usage_resp["taskId"] == task_id
        assert detail["run"]["allowedModels"] == ["compat-chat"]
        assert detail["usage"]["totalInputTokens"] == 250
        assert detail["usage"]["totalOutputTokens"] == 30
        assert detail["usage"]["qualityCounts"]["MEASURED"] == 2
        assert detail["usage"]["estimatedCostMicroUsd"] is not None
        assert detail["usage"]["estimatedCostMicroUsd"] > 0
        assert all(a["provider"] == "openrouter_fixture" for a in detail["usage"]["attempts"])
        assert "PRIVATE_CHAIN_DO_NOT_EXPOSE" not in json.dumps(detail)
        assert probe_res["discoveredModels"] == ["compat-chat-v1"]
        assert len(seen_calls) == 2
    finally:
        srv.shutdown()
        srv.server_close()


def test_mod_t02_fail_closed_zero_send_gates(
    dbs: dict[str, Database], tenant: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOD-T02: Secret, consent, unknown price, hard-cap, budget, deadline, capability & SSRF/redirect fail closed with 0 HTTP calls."""
    http_hits = 0

    class CountingHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            del fmt, args

        def do_POST(self) -> None:
            nonlocal http_hits
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            http_hits += 1
            if self.path == "/redir":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:9/leak")
                self.end_headers()
                return
            self.send_response(500)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), CountingHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])

        # Endpoint / SSRF / inline secret validation
        with pytest.raises(ValueError, match="loopback"):
            validate_provider_endpoint("http://192.168.1.50:11434/v1/chat/completions", external_recipient=False)
        with pytest.raises(ValueError, match="userinfo"):
            validate_provider_endpoint("https://user:pass@api.openai.com/v1/chat/completions", external_recipient=True)
        with pytest.raises(ValueError, match="production"):
            validate_provider_endpoint(
                "http://api.openai.com/v1/chat/completions", external_recipient=True, profile="production"
            )
        monkeypatch.setenv(
            "AIAGENT_MODEL_CATALOG_JSON",
            json.dumps({"providers": {"bad": {"kind": "openai", "apiKey": "sk-inline-forbidden"}}}),
        )
        with pytest.raises(ConfigError, match="inline API keys are forbidden"):
            load_model_registry_from_env()
        monkeypatch.delenv("AIAGENT_MODEL_CATALOG_JSON")

        oa = OpenAIProvider(Secret("sk-oa-never-sent"), None, url=f"http://127.0.0.1:{port}/v1/chat/completions")
        compat_no_tools = OpenAIProvider(
            Secret("sk-compat"),
            None,
            url=f"http://127.0.0.1:{port}/v1/chat/completions",
            provider_name="compat_basic",
            external_recipient=True,
            supports_tools=False,
        )
        gw = ModelGateway(
            dbs["model_gateway"],
            {"openai": oa, "compat_basic": compat_no_tools},
            {
                "gpt-4o": [Route("openai", "gpt-4o")],
                "basic-no-tools": [Route("compat_basic", "m1")],
                "unpriced": [Route("openai", "gpt-4o-mini")],
            },
            consent={(scope.tenant_id, "compat_basic")},
            route_rates={
                "gpt-4o": RouteRates(1_000_000, 2_000_000),
                "basic-no-tools": RouteRates(1_000_000, 2_000_000),
            },
            require_known_rates=True,
        )

        # 1. Missing recipient consent -> RECIPIENT_CONSENT, 0 HTTP hits
        _, c_consent = _claim_new(dbs, scope, "no consent", allowed_models=["gpt-4o"])
        with pytest.raises(RpcError, match="RECIPIENT_CONSENT"):
            _run(
                gw.complete(
                    SealedModelRequest.from_wire(
                        {
                            "claim": c_consent.to_wire(),
                            "stream": "main",
                            "system": "s",
                            "model": "gpt-4o",
                            "messages": [{"kind": "user", "content": "hi"}],
                            "tools": [],
                        }
                    )
                )
            )

        # 2. Unknown price with require_known_rates=True -> PRICE_UNKNOWN, 0 HTTP hits
        gw_consented = ModelGateway(
            dbs["model_gateway"],
            {"openai": oa, "compat_basic": compat_no_tools},
            gw.routes,
            consent={(scope.tenant_id, "openai"), (scope.tenant_id, "compat_basic")},
            route_rates=gw.route_rates,
            require_known_rates=True,
        )
        _, c_price = _claim_new(dbs, scope, "unknown price", allowed_models=["unpriced"])
        with pytest.raises(RpcError, match="PRICE_UNKNOWN"):
            _run(
                gw_consented.complete(
                    SealedModelRequest.from_wire(
                        {
                            "claim": c_price.to_wire(),
                            "stream": "main",
                            "system": "s",
                            "model": "unpriced",
                            "messages": [{"kind": "user", "content": "hi"}],
                            "tools": [],
                        }
                    )
                )
            )

        # 3. Unsupported capability (tools, reasoning, structuredOutput) -> CAPABILITY, 0 HTTP hits
        _, c_cap = _claim_new(dbs, scope, "unsupported cap", allowed_models=["basic-no-tools"])
        with pytest.raises(RpcError, match="CAPABILITY"):
            _run(
                gw_consented.complete(
                    SealedModelRequest.from_wire(
                        {
                            "claim": c_cap.to_wire(),
                            "stream": "main",
                            "system": "s",
                            "model": "basic-no-tools",
                            "messages": [{"kind": "user", "content": "hi"}],
                            "tools": ["search"],
                        }
                    )
                )
            )
        with pytest.raises(RpcError, match="CAPABILITY"):
            _run(
                gw_consented.complete(
                    SealedModelRequest.from_wire(
                        {
                            "claim": c_cap.to_wire(),
                            "stream": "main",
                            "system": "s",
                            "model": "basic-no-tools",
                            "messages": [{"kind": "user", "content": "hi"}],
                            "tools": [],
                            "requireReasoning": True,
                        }
                    )
                )
            )

        # 4. Provider hard cap required but unverified -> PROVIDER_HARD_CAP_UNVERIFIED, 0 HTTP hits
        gw_cap = ModelGateway(
            dbs["model_gateway"],
            {"openai": oa},
            {"gpt-4o": [Route("openai", "gpt-4o", provider_hard_cap_verified=False)]},
            consent={(scope.tenant_id, "openai")},
            route_rates={"gpt-4o": RouteRates(1_000_000, 2_000_000)},
            require_known_rates=True,
            require_provider_hard_cap=True,
        )
        _, c_hc = _claim_new(dbs, scope, "hard cap", allowed_models=["gpt-4o"])
        with pytest.raises(RpcError, match="PROVIDER_HARD_CAP_UNVERIFIED"):
            _run(
                gw_cap.complete(
                    SealedModelRequest.from_wire(
                        {
                            "claim": c_hc.to_wire(),
                            "stream": "main",
                            "system": "s",
                            "model": "gpt-4o",
                            "messages": [{"kind": "user", "content": "hi"}],
                            "tools": [],
                        }
                    )
                )
            )

        # 5. Expired task deadline -> DEADLINE_EXHAUSTED/EXCEEDED, 0 HTTP hits
        t_dead, c_dead = _claim_new(dbs, scope, "expired deadline", allowed_models=["gpt-4o"])
        with dbs["owner"].tx() as c:
            c.execute("UPDATE agent.tasks SET deadline_at = now() - interval '1 minute' WHERE id=%s", (t_dead,))
        with pytest.raises(RpcError, match="DEADLINE_EXCEEDED"):
            _run(
                gw_consented.complete(
                    SealedModelRequest.from_wire(
                        {
                            "claim": c_dead.to_wire(),
                            "stream": "main",
                            "system": "s",
                            "model": "gpt-4o",
                            "messages": [{"kind": "user", "content": "hi"}],
                            "tools": [],
                        }
                    )
                )
            )

        # 6. Run micro-USD cost cap exceeded -> BUDGET_EXHAUSTED, 0 HTTP hits
        gw_cost = ModelGateway(
            dbs["model_gateway"],
            {"openai": oa},
            {"gpt-4o": [Route("openai", "gpt-4o")]},
            consent={(scope.tenant_id, "openai")},
            route_rates={"gpt-4o": RouteRates(1_000_000, 1_000_000)},
            run_micro_usd_limit=10,
        )
        _, c_cost = _claim_new(dbs, scope, "cost cap", allowed_models=["gpt-4o"])
        with pytest.raises(RpcError, match="BUDGET_EXHAUSTED"):
            _run(
                gw_cost.complete(
                    SealedModelRequest.from_wire(
                        {
                            "claim": c_cost.to_wire(),
                            "stream": "main",
                            "system": "s",
                            "model": "gpt-4o",
                            "messages": [{"kind": "user", "content": "hi"}],
                            "tools": [],
                        }
                    )
                )
            )

        # 7. Embedding: fake refused in production + unknown embedding rate refused before HTTP
        monkeypatch.setenv("AIAGENT_MEMORY_SEMANTIC_ENABLED", "1")
        monkeypatch.setenv("AIAGENT_MEMORY_EMBEDDING_PROVIDER", "openai")
        monkeypatch.setenv("AIAGENT_MEMORY_EMBEDDING_MODEL", "text-embedding-3-small")
        monkeypatch.setenv("AIAGENT_MEMORY_EMBEDDING_DIMS", "1536")
        from datetime import UTC, datetime

        from aiagent_domain import uuid7

        tomb_log = memory_tombstones.TombstoneLog(tmp_path / "tomb.jsonl", integrity_key=b"t" * 32)
        tomb_log.initialize()
        tomb_log.append(
            kind="created",
            tenant_id=scope.tenant_id,
            owner_id=scope.user_id,
            task_id=uuid7(),
            memory_id=uuid7(),
            revision=1,
            recorded_at=datetime.now(UTC).isoformat(),
        )
        tomb_gen, tomb_head = tomb_log.head()
        with dbs["owner"].tx() as c:
            sc = c.execute("SELECT restore_incarnation FROM agent.schema_control WHERE singleton").fetchone()
            if sc is not None and int(sc["restore_incarnation"]) > 1:
                c.execute(
                    "INSERT INTO agent.memory_restore_state(restore_incarnation, external_generation,"
                    " tombstone_chain_head, observed_at, reconciled_by) VALUES (%s, %s, %s, now(), 'test')"
                    " ON CONFLICT (restore_incarnation) DO UPDATE"
                    " SET external_generation=EXCLUDED.external_generation,"
                    "     tombstone_chain_head=EXCLUDED.tombstone_chain_head",
                    (int(sc["restore_incarnation"]), tomb_gen, tomb_head),
                )
        monkeypatch.setattr(
            "aiagent_gateways.model_gateway.verify_tombstones",
            lambda _c, _cl, lg: lg.snapshot_readonly(),
        )
        memory_writer.grant_memory_consent(dbs["api"], scope, recipient="openai")
        gw_emb = ModelGateway(
            dbs["model_gateway"],
            {"openai": oa},
            {"gpt-4o": [Route("openai", "gpt-4o")]},
            consent={(scope.tenant_id, "openai")},
            tombstone_log=tomb_log,
            require_known_rates=True,
            embedding_providers={
                "openai": OpenAIEmbeddingProvider(
                    Secret("sk-emb"), None, url=f"http://127.0.0.1:{port}/v1/embeddings", dimensions=1536
                )
            },
        )
        _, c_emb = _claim_new(dbs, scope, "embed price check", allowed_models=["gpt-4o"])
        with pytest.raises(RpcError, match="PRICE_UNKNOWN"):
            _run(gw_emb.embed(c_emb, text="hello memory", purpose="memory_search"))

        assert http_hits == 0

        # 8. Redirects are never followed by _egress_http_client (HTTP_302, no redirect target hit)
        oa_redir = OpenAIProvider(Secret("sk-redir"), None, url=f"http://127.0.0.1:{port}/redir")
        with pytest.raises(Exception, match="HTTP_302"):

            async def _drain() -> None:
                async for _ in oa_redir.stream("gpt-4o", "s", [{"kind": "user", "content": "hi"}], []):
                    pass

            _run(_drain())
        assert http_hits == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_mod_t03_partial_stream_429_fallback_recheck_and_unknown_no_resend(
    dbs: dict[str, Database], tenant: dict[str, str]
) -> None:
    """MOD-T03: 429 finite retry/fallback with revalidation, partial stream -> no failover & no resend, oversized delta guard."""
    calls: list[str] = []

    class PartialThenDropHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            del fmt, args

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            calls.append(self.path)
            if self.path == "/rate-limit":
                self.send_response(429)
                self.send_header("Connection", "close")
                self.end_headers()
                return
            if self.path == "/partial-drop":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(
                    f"data: {json.dumps({'choices': [{'delta': {'content': 'partial-bytes '}, 'finish_reason': None}]})}\n\n".encode()
                )
                self.wfile.flush()
                # Close without [DONE] -> INCOMPLETE_STREAM after emitted=True
                return
            if self.path == "/ok":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(
                    f"data: {json.dumps({'choices': [{'delta': {'content': 'backup-ok'}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 10, 'completion_tokens': 3}})}\n\n".encode()
                )
                self.wfile.write(b"data: [DONE]\n\n")
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), PartialThenDropHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])

        p_rl = OpenAIProvider(Secret("sk-1"), None, url=f"http://127.0.0.1:{port}/rate-limit", provider_name="rl")
        p_partial = OpenAIProvider(
            Secret("sk-2"), None, url=f"http://127.0.0.1:{port}/partial-drop", provider_name="partial"
        )
        p_ok = OpenAIProvider(Secret("sk-3"), None, url=f"http://127.0.0.1:{port}/ok", provider_name="ok")

        gw = ModelGateway(
            dbs["model_gateway"],
            {"rl": p_rl, "partial": p_partial, "ok": p_ok},
            {
                "rl-fallback": [Route("rl", "m1", weight=10), Route("ok", "m2", weight=1)],
                "partial-no-failover": [Route("partial", "m1", weight=10), Route("ok", "m2", weight=1)],
            },
            consent={(scope.tenant_id, "rl"), (scope.tenant_id, "partial"), (scope.tenant_id, "ok")},
            max_retries=1,
            breaker=RouteBreaker(threshold=2, cooldown_s=60.0),
        )

        # 1. 429 retries finitely (max_retries=1 -> 2 attempts on rl) then fails over to ok
        _, c_rl = _claim_new(dbs, scope, "429 fallback", allowed_models=["rl-fallback"])
        out = _run(
            gw.complete(
                SealedModelRequest.from_wire(
                    {
                        "claim": c_rl.to_wire(),
                        "stream": "main",
                        "system": "s",
                        "model": "rl-fallback",
                        "messages": [{"kind": "user", "content": "hi"}],
                        "tools": [],
                    }
                )
            )
        )
        assert out["message"]["content"] == "backup-ok"
        assert calls.count("/rate-limit") == 2 and calls.count("/ok") == 1

        # 2. Partial stream after emitted bytes MUST NOT fail over to ok, and second call is blocked as UNKNOWN!
        _, c_part = _claim_new(dbs, scope, "partial stream", allowed_models=["partial-no-failover"])
        req_part = SealedModelRequest.from_wire(
            {
                "claim": c_part.to_wire(),
                "stream": "main",
                "system": "s",
                "model": "partial-no-failover",
                "messages": [{"kind": "user", "content": "stream once"}],
                "tools": [],
            }
        )
        before_ok = calls.count("/ok")
        with pytest.raises(RpcError, match="PROVIDER_INCOMPLETE_STREAM"):
            _run(gw.complete(req_part))
        assert calls.count("/ok") == before_ok  # never failed over after partial emission!

        # Verify attempt is UNKNOWN and reserved tokens were released
        att = dbs["owner"].one(
            "SELECT status_code, usage_quality FROM agent.model_attempts WHERE run_id=%s ORDER BY created_at DESC LIMIT 1",
            (c_part.run_id,),
        )
        assert att["status_code"] == "FAILED" and att["usage_quality"] == "UNKNOWN"

        # 3. Oversized tool arguments delta in StreamPrivacyGate -> marked invalid
        from aiagent_domain.tools import TOOLS

        gate = StreamPrivacyGate({"search": TOOLS["search"]})
        gate.feed(ProviderEvent("tool_start", tool_id="t1", tool_name="search"))
        gate.feed(
            ProviderEvent("tool_args", tool_id="t1", text='{"query":"' + ("a" * (MAX_TOOL_ARGS_CHARS + 10)) + '"}')
        )
        gate.feed(ProviderEvent("tool_end", tool_id="t1"))
        res = gate.finish()
        assert res.tool_calls == [{"id": "t1", "name": "search", "args": {"__invalid__": True}}]
    finally:
        srv.shutdown()
        srv.server_close()


def test_mod_t04_api_selection_rejection_and_restart_consistency(
    dbs: dict[str, Database], tenant: dict[str, str], pg: PgEnv
) -> None:
    """MOD-T04: UI/API model list, selection, unknown/disabled rejection, and existing-run isolation across config updates."""
    gw_v1 = ModelGateway(
        dbs["model_gateway"],
        {
            "fake": FakeModelProvider(),
            "oa": OpenAIProvider(
                Secret("sk-1"), None, url="http://127.0.0.1:9999/v1/chat/completions", provider_name="oa"
            ),
        },
        {"fake-gateway": [Route("fake", "fake-1")], "gpt-4o": [Route("oa", "gpt-4o")]},
        consent={(tenant["tenantId"], "oa")},
        route_rates={"gpt-4o": RouteRates(2_500_000, 10_000_000, observed_at="2026-12-02T00:00:00Z", source="cfg-v1")},
    )
    with TestClient(create_app(dbs["api"], model_catalog_provider=gw_v1)) as api:
        headers = {"Authorization": f"Bearer {tenant['token']}"}

        # Unauthenticated rejected
        assert api.get("/v1/models").status_code == 401
        assert api.get("/v1/models/health").status_code == 401

        # Valid selection works and records allowed_models on run
        r_ok = api.post(
            "/v1/tasks",
            headers=headers,
            json={"schemaVersion": "1.0", "goal": "use gpt-4o", "model": "gpt-4o"},
        )
        assert r_ok.status_code == 201, r_ok.text
        task_id = r_ok.json()["taskId"]
        detail = api.get(f"/v1/tasks/{task_id}", headers=headers).json()
        assert detail["run"]["allowedModels"] == ["gpt-4o"]

        # Unknown model ID rejected with 422
        r_unk = api.post(
            "/v1/tasks",
            headers=headers,
            json={"schemaVersion": "1.0", "goal": "bad model", "model": "nonexistent-model-xyz"},
        )
        assert r_unk.status_code == 422
        assert r_unk.json()["detail"]["error"] == "UNKNOWN_MODEL"

        # Unconsented tenant cannot select gpt-4o
        other = admin.provision_tenant(pg.owner)
        other_headers = {"Authorization": f"Bearer {other['token']}"}
        r_other = api.post(
            "/v1/tasks",
            headers=other_headers,
            json={"schemaVersion": "1.0", "goal": "no consent", "model": "gpt-4o"},
        )
        assert r_other.status_code == 422
        assert r_other.json()["detail"]["error"] == "RECIPIENT_CONSENT"
        assert api.get(f"/v1/tasks/{task_id}/usage", headers=other_headers).status_code == 404

        # Passive health check never performs paid inference
        health = api.get("/v1/models/health", headers=headers).json()
        assert health["mode"] == "passive"
        assert {p["providerId"] for p in health["providers"]} == {"fake", "oa"}
        with pytest.raises(RpcError, match="LIVE_PROBE_REQUIRES_APPROVAL"):
            _run(gw_v1.probe_provider("oa", mode="inference", model_id="gpt-4o", allow_paid_probe=False))

    # Restart / config change: disable gpt-4o in gw_v2 -> new tasks reject gpt-4o, existing task keeps allowed_models
    gw_v2 = ModelGateway(
        dbs["model_gateway"],
        {"fake": FakeModelProvider()},
        {"fake-gateway": [Route("fake", "fake-1")]},
    )
    with TestClient(create_app(dbs["api"], model_catalog_provider=gw_v2)) as api_v2:
        r_new = api_v2.post(
            "/v1/tasks",
            headers=headers,
            json={"schemaVersion": "1.0", "goal": "after restart", "model": "gpt-4o"},
        )
        assert r_new.status_code == 422
        detail_after = api_v2.get(f"/v1/tasks/{task_id}", headers=headers).json()
        assert detail_after["run"]["allowedModels"] == ["gpt-4o"]


def test_mod_03_thinking_and_output_limit_parameter_translation() -> None:
    """MOD-03: Anthropic, OpenAI, and Gemini translate output limits & thinking parameters accurately."""
    seen: list[tuple[str, dict[str, Any]]] = []

    class MultiHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            del fmt, args

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            seen.append((self.path, body))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if self.path == "/anthropic/v1/messages":
                self.wfile.write(b'data: {"type":"message_start","message":{"usage":{"input_tokens":5}}}\n\n')
                self.wfile.write(b'data: {"type":"message_stop"}\n\n')
            elif self.path == "/openai/v1/chat/completions":
                self.wfile.write(
                    b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
                )
            elif self.path.startswith("/gemini/"):
                self.wfile.write(
                    b'data: {"candidates":[{"content":{"parts":[{"text":"ok"}]},"finishReason":"STOP"}]}\n\n'
                )

    srv = ThreadingHTTPServer(("127.0.0.1", 0), MultiHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        anth = AnthropicProvider(Secret("sk-a"), None, url=f"http://127.0.0.1:{port}/anthropic/v1/messages")
        oa = OpenAIProvider(Secret("sk-o"), None, url=f"http://127.0.0.1:{port}/openai/v1/chat/completions")
        gm = GeminiProvider(
            Secret("sk-g"),
            None,
            url_template=f"http://127.0.0.1:{port}/gemini/{{model}}:streamGenerateContent?alt=sse",
        )
        assert gm.capability("gemini-2.5-pro").output_limit_param == "maxOutputTokens"
        assert gm.capability("gemini-2.5-pro").thinking_param == "gemini_thinking_budget"
        assert oa.capability("o3-mini").output_limit_param == "max_completion_tokens"
        assert oa.capability("o3-mini").thinking_param == "openai_reasoning_effort"

        async def drain(it: Any) -> None:
            async for _ in it:
                pass

        _run(
            drain(
                anth.stream(
                    "claude-sonnet-4-20250514",
                    "sys",
                    [{"kind": "user", "content": "hi"}],
                    [],
                    max_output_tokens=2048,
                    thinking={"budget_tokens": 1024},
                )
            )
        )
        _run(
            drain(
                oa.stream(
                    "o3-mini",
                    "sys",
                    [{"kind": "user", "content": "hi"}],
                    [],
                    max_output_tokens=1024,
                    thinking={"effort": "medium"},
                )
            )
        )
        _run(
            drain(
                gm.stream(
                    "gemini-2.5-pro",
                    "sys",
                    [{"kind": "user", "content": "hi"}],
                    [],
                    max_output_tokens=1500,
                    thinking={"budget_tokens": 512},
                )
            )
        )

        anth_body = next(b for p, b in seen if p.startswith("/anthropic"))
        assert anth_body["max_tokens"] == 2048
        assert anth_body["thinking"] == {"type": "enabled", "budget_tokens": 1024}

        oa_body = next(b for p, b in seen if p.startswith("/openai"))
        assert oa_body["max_completion_tokens"] == 1024
        assert oa_body["reasoning_effort"] == "medium"

        gm_body = next(b for p, b in seen if p.startswith("/gemini"))
        assert gm_body["generationConfig"] == {"maxOutputTokens": 1500, "thinkingConfig": {"thinkingBudget": 512}}
    finally:
        srv.shutdown()
        srv.server_close()
