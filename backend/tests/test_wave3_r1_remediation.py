"""Wave 3 R1 remediation regression tests (T01..T13 + BLO-01) runnable without PostgreSQL."""

from __future__ import annotations

import asyncio
import json
import secrets
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiagent_api.change_routes import build_change_router
from aiagent_api.marketplace_routes import InMemoryMarketplaceJobStore
from aiagent_api.mcp_registry import InMemoryMcpRegistryStore
from aiagent_automation.change_adapters import DefaultObservationProjectionAdapter
from aiagent_automation.change_store import InMemoryChangeStore, WatchRegistration
from aiagent_core import config
from aiagent_core.commands import Scope
from aiagent_core.control import Claim
from aiagent_domain import uuid7
from aiagent_domain.rpcwire import RpcError
from aiagent_domain.tools import TOOLS
from aiagent_gateways.device_dispatch import (
    DEVICE_RECEIPT_DOMAIN,
    ActiveDeviceRegistry,
    RpcDeviceDispatcher,
)
from aiagent_gateways.device_executor import DeviceExecutor, device_tool_surface_allowed
from aiagent_gateways.executors import ExecutorFailed, ExecutorUnknown
from aiagent_gateways.mcp_executor import mcp_from_env, mcp_vault_availability_decision
from aiagent_gateways.memory_indexer import MemoryIndexWorker, run_postgres_index_batch
from aiagent_gateways.model_gateway import ModelGateway, Route, SealedModelRequest
from aiagent_gateways.providers import FakeModelProvider, ProviderError
from aiagent_gateways.tool_gateway import ToolGateway
from aiagent_intelligence import (
    CanonicalEvidenceResolver,
    InMemoryIntelligenceStore,
    IntelligenceService,
    Principal,
)
from aiagent_mcp_adapter.config import ProviderConfig
from aiagent_mcp_adapter.credentials import RefusingCredentialBroker
from aiagent_multimodal.contracts import MmiCandidate, MmiSourceLocator
from aiagent_multimodal.parsers.base import Document, Section, TextBlock
from aiagent_multimodal.verification import verify_candidates
from aiagent_runtime import adapter as runtime_adapter
from aiagent_web_extraction import (
    resolve_locator_against_bytes,
    to_canonical_observation_snapshot,
    verify_locator_against_bytes,
)
from aiagent_web_extraction.contracts import ExtractRequest, ResponseArtifact
from aiagent_web_extraction.service import InMemoryWebArtifactStore, OwnerPrincipal
from aiagent_web_extraction.worker import SubprocessWebExtractionWorker
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import FastAPI
from fastapi.testclient import TestClient
from multimodal_fixtures import pdf_bytes

TENANT_A = uuid7()
USER_A = uuid7()
WS_A = uuid7()


# ------------------------------------------------------------------ T01: INT-01 / DEV-01 ModelGateway & Runtime & ToolGateway Device alignment
def test_t01_device_tool_surface_alignment_across_runtime_model_and_tool_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_id = uuid7()
    run_id = uuid7()
    claim = Claim(
        tenant_id=TENANT_A,
        owner_user_id=USER_A,
        task_id=task_id,
        run_id=run_id,
        lease_epoch=1,
        goal_revision=1,
        worker_ref="w-t01",
        restore_incarnation=1,
    )

    class _MinResult:
        def __init__(self, row: dict[str, Any] | None = None) -> None:
            self._row = row

        def fetchone(self) -> dict[str, Any] | None:
            return self._row

    class _MinConn:
        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _MinResult:
            del params
            if "SELECT profile_code, workspace_id" in sql and "FROM agent.tasks" in sql:
                return _MinResult({"profile_code": "development", "workspace_id": WS_A, "expired": False})
            if "SELECT workspace_id FROM agent.tasks" in sql:
                return _MinResult({"workspace_id": WS_A})
            return _MinResult(None)

    class _MinDb:
        def one(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"status_code": "RUNNING"}

        @contextmanager
        def tx(self, *_a: Any, **_kw: Any) -> Any:
            yield _MinConn()

        @contextmanager
        def conn(self) -> Any:
            yield _MinConn()

    monkeypatch.setattr(
        "aiagent_gateways.model_gateway.control.check_current",
        lambda *_a, **_kw: {
            "allowed_models": ["fake-gateway"],
            "model_calls": 0,
            "max_model_calls": 10,
            "tokens_used": 0,
            "tokens_reserved": 0,
            "token_budget": 50_000,
        },
    )
    monkeypatch.setattr("aiagent_gateways.model_gateway.control.scope_active", lambda *_a: True)

    db = _MinDb()
    wired_exec = DeviceExecutor(db, dispatcher=ActiveDeviceRegistry())  # type: ignore[arg-type]
    tool_gw = ToolGateway(db, {"device": wired_exec})  # type: ignore[arg-type]

    # 1) Wired + dev + flag=1: main stream allowed; subagent rejected; approval flags preserved
    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_DEVICE_GATEWAY_ENDPOINT", "tcp:127.0.0.1:4567")
    monkeypatch.setenv("AIAGENT_DEVICE_GATEWAY_RPC_KEY", "11" * 32)
    caps = tool_gw.list_run_capabilities(claim)
    assert sorted(caps) == ["device_action", "device_inspect_readonly"]
    assert TOOLS["device_inspect_readonly"].approval_required is False
    assert TOOLS["device_action"].approval_required is True

    # Runtime builds graph with matching tools when ToolGateway exposes them
    captured: dict[str, Any] = {}

    def _fake_build(
        profile: str,
        saver: Any,
        *,
        max_input_tokens: int = 0,
        extra_tools: list[Any] | None = None,
        extra_system_prompt: str = "",
    ) -> str:
        del profile, saver, max_input_tokens, extra_system_prompt
        captured["rt_tools"] = sorted(t.name for t in (extra_tools or []))
        return "g"

    monkeypatch.setattr(runtime_adapter, "build_graph", _fake_build)
    monkeypatch.setattr(runtime_adapter.control, "framework_ref", lambda *_a: None)
    monkeypatch.setattr(runtime_adapter, "context_eligible", lambda _rc: asyncio.sleep(0, result=None))
    monkeypatch.setattr(runtime_adapter, "maybe_compact_context", lambda _rc, **_kw: asyncio.sleep(0, result=None))
    monkeypatch.setattr(runtime_adapter, "list_run_skills", lambda _rc: asyncio.sleep(0, result=[]))
    monkeypatch.setattr(runtime_adapter, "list_run_multimodal_artifacts", lambda _rc: asyncio.sleep(0, result=[]))
    monkeypatch.setattr(
        runtime_adapter.DeepAgentsRuntime, "_head", lambda _self, _cl: [{"kind": "user", "content": "hi"}]
    )
    monkeypatch.setattr(runtime_adapter.DeepAgentsRuntime, "_settle_pending", lambda _self, _rc: asyncio.sleep(0))
    monkeypatch.setattr(runtime_adapter, "final_in_head", lambda _h: True)

    class _FakeRpc:
        async def call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
            del payload
            if method == "tool.list_mcp_tools":
                return {"tools": []}
            if method == "tool.list_run_capabilities":
                return {"tools": list(caps)}
            raise AssertionError(method)

    rt = runtime_adapter.DeepAgentsRuntime(db, "postgresql://unused", SimpleNamespace(tool=_FakeRpc()))  # type: ignore[arg-type]
    assert asyncio.run(rt.run_segment(claim, "development")).status == "FINAL"
    assert captured["rt_tools"] == ["device_action", "device_inspect_readonly"]

    mgw = ModelGateway(
        db,  # type: ignore[arg-type]
        {"fake": FakeModelProvider()},
        {"fake-gateway": [Route("fake", "f")]},
        device_wired_check=lambda: True,
    )

    def _req(stream: str, tools: list[str]) -> SealedModelRequest:
        return SealedModelRequest.from_wire(
            {
                "claim": claim.to_wire(),
                "stream": stream,
                "system": "sys",
                "model": "fake-gateway",
                "messages": [{"kind": "user", "content": "check device"}],
                "tools": tools,
            }
        )

    mgw._admit(_req("main", ["device_inspect_readonly", "device_action"]), cached=False, est_tokens=10)

    # Subagent NEVER gets device tools
    with pytest.raises(RpcError, match="TOOL_SURFACE"):
        mgw._admit(_req("subagent:child", ["device_inspect_readonly"]), cached=False, est_tokens=10)

    # Unwired -> ModelGateway rejects even if Runtime asks
    mgw_unwired = ModelGateway(
        db,  # type: ignore[arg-type]
        {"fake": FakeModelProvider()},
        {"fake-gateway": [Route("fake", "f")]},
        device_wired_check=lambda: False,
    )
    with pytest.raises(RpcError, match="TOOL_SURFACE"):
        mgw_unwired._admit(_req("main", ["device_inspect_readonly"]), cached=False, est_tokens=10)

    # Flag off -> both ToolGateway & ModelGateway deny
    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "0")
    assert tool_gw.list_run_capabilities(claim) == []
    with pytest.raises(RpcError, match="TOOL_SURFACE"):
        mgw._admit(_req("main", ["device_inspect_readonly"]), cached=False, est_tokens=10)

    # Production -> denied regardless of flags or wired check
    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    assert device_tool_surface_allowed(profile="production", wired=True)[0] is False
    assert tool_gw.list_run_capabilities(claim) == []
    with pytest.raises(RpcError, match="TOOL_SURFACE"):
        mgw._admit(_req("main", ["device_inspect_readonly"]), cached=False, est_tokens=10)


# ------------------------------------------------------------------ T02: DEV-02 Mandatory pubkey, signed receipt & Lost ACK query
def test_t02_device_rpc_requires_pubkey_pre_send_and_signed_receipt_on_reconcile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from pathlib import Path

    repo_root = str(Path(__file__).resolve().parents[2])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from backend.device_gateway.relay_rpc import build_device_relay_server
    from test_device_executor_and_routes import OWNER_A, _FakeDeviceDb
    from test_device_executor_and_routes import TENANT_A as DT_A
    from test_device_executor_and_routes import WORKSPACE_A as DW_A

    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    monkeypatch.setattr("aiagent_gateways.device_executor.control.check_current", lambda _c, _cl: None)
    monkeypatch.setattr("aiagent_gateways.device_executor.control.scope_active", lambda *_a: True)

    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    other_priv = Ed25519PrivateKey.generate()
    db = _FakeDeviceDb()
    dev_id = uuid7()
    task_id = uuid7()
    run_id = uuid7()
    now = datetime.now(tz=UTC)
    db.tasks[task_id] = {"tenant_id": DT_A, "owner_user_id": OWNER_A, "workspace_id": DW_A}
    db.consents[(DT_A, OWNER_A, dev_id, "desktop_enumerate")] = {
        "tenant_id": DT_A,
        "owner_user_id": OWNER_A,
        "workspace_id": DW_A,
        "device_id": dev_id,
        "capability_kind": "desktop_enumerate",
        "target_scope_json": {},
        "granted": True,
        "consent_version": 1,
        "expires_at": now + timedelta(minutes=10),
        "revoked_at": None,
        "updated_at": now,
    }

    rpc_key = secrets.token_bytes(32)
    registry = ActiveDeviceRegistry()
    dispatches_seen: list[dict[str, Any]] = []

    class _Chan:
        def __init__(self, mode: str = "ok") -> None:
            self.mode = mode
            self.last_env: dict[str, Any] | None = None

        async def send_dispatch(self, payload: dict[str, Any]) -> dict[str, Any]:
            self.last_env = dict(payload)
            dispatches_seen.append(dict(payload))
            if self.mode == "drop_ack_after_exec":
                # Device executed and cached a genuine signed receipt, then ACK timed out
                d_id = str(payload["dispatchId"])
                i_id = str(payload["toolIntentId"])
                rec_id = f"rc-{d_id[:12]}"
                rec_payload = json.dumps(
                    {
                        "version": "1.0",
                        "dispatchId": d_id,
                        "toolIntentId": i_id,
                        "attemptId": str(payload["attemptId"]),
                        "deviceId": dev_id,
                        "tenantId": DT_A,
                        "ownerUserId": OWNER_A,
                        "operation": "desktop_enumerate_windows",
                        "argsSha256": str(payload["argsSha256"]),
                        "status": "COMPLETED",
                        "receipt": rec_id,
                    },
                    separators=(",", ":"),
                )
                sig = priv.sign(DEVICE_RECEIPT_DOMAIN + rec_payload.encode("utf-8")).hex()
                await registry.record_receipt(
                    DT_A,
                    i_id,
                    {
                        "sent": True,
                        "status": "COMPLETED",
                        "receipt": rec_id,
                        "ownerUserId": OWNER_A,
                        "deviceId": dev_id,
                        "toolIntentId": i_id,
                        "dispatchId": d_id,
                        "receiptPayload": rec_payload,
                        "receiptSignatureHex": sig,
                    },
                    owner_user_id=OWNER_A,
                    device_id=dev_id,
                )
                raise TimeoutError("lost ack")
            if self.mode == "unsigned_receipt":
                return {
                    "status": "COMPLETED",
                    "dispatchId": str(payload["dispatchId"]),
                    "toolIntentId": str(payload["toolIntentId"]),
                    "receipt": f"rc-{str(payload['dispatchId'])[:8]}",
                }
            raise TimeoutError("lost")

        async def query_receipt(self, tool_intent_id: str) -> dict[str, Any] | None:
            del tool_intent_id
            return None

    async def _run() -> None:
        srv = build_device_relay_server({"tool_gateway": rpc_key}, "tcp:127.0.0.1:0", registry)
        await srv.start()
        try:
            dispatcher = RpcDeviceDispatcher(f"tcp:127.0.0.1:{srv.port}", rpc_key)
            ex = DeviceExecutor(db, dispatcher=dispatcher)  # type: ignore[arg-type]

            # 1) Missing public_key rejected PRE-SEND without calling device!
            db.devices[f"{DT_A}:{OWNER_A}:{dev_id}"] = {
                "tenant_id": DT_A,
                "id": uuid7(),
                "owner_user_id": OWNER_A,
                "workspace_id": DW_A,
                "device_id": dev_id,
                "display_name": "NoKey",
                "origin": "https://localhost",
                "public_key": None,
                "binding_digest": b"\x04" * 32,
                "device_claim_epoch": 1,
                "connection_generation": 1,
                "revocation_generation": 0,
                "online": True,
                "paused": False,
                "emergency_stopped": False,
                "revoked": False,
                "last_seen_at": now,
                "updated_at": now,
                "created_at": now,
            }
            await registry.register(DT_A, OWNER_A, dev_id, _Chan("ok"))
            i_nokey = uuid7()
            ex.context[f"{DT_A}:{i_nokey}"] = {
                "tenant_id": DT_A,
                "owner_user_id": OWNER_A,
                "task_id": task_id,
                "run_id": run_id,
                "intent_id": i_nokey,
                "attempt_id": uuid7(),
                "goal_revision": 1,
                "lease_epoch": 1,
                "worker_ref": "w1",
                "restore_incarnation": 0,
            }
            with pytest.raises(ExecutorFailed, match="DEVICE_RECEIPT_KEY_MISSING"):
                await ex.execute(
                    f"{DT_A}:{i_nokey}", {"deviceId": dev_id, "operation": "desktop_enumerate_windows"}, None
                )
            assert len(dispatches_seen) == 0

            # 2) Valid key + unsigned receipt -> UNKNOWN; query() MUST stay None!
            db.devices[f"{DT_A}:{OWNER_A}:{dev_id}"]["public_key"] = pub
            await registry.register(DT_A, OWNER_A, dev_id, _Chan("unsigned_receipt"))
            i_unsig = uuid7()
            ex.context[f"{DT_A}:{i_unsig}"] = {
                **ex.context[f"{DT_A}:{i_nokey}"],
                "intent_id": i_unsig,
                "attempt_id": uuid7(),
            }
            with pytest.raises(ExecutorUnknown):
                await ex.execute(
                    f"{DT_A}:{i_unsig}", {"deviceId": dev_id, "operation": "desktop_enumerate_windows"}, None
                )
            assert await ex.query(f"{DT_A}:{i_unsig}") is None

            # 3) Forged receipt signed by other_priv in cache -> query() rejects & stays None!
            i_badrec = uuid7()
            ex.context[f"{DT_A}:{i_badrec}"] = {
                **ex.context[f"{DT_A}:{i_nokey}"],
                "intent_id": i_badrec,
                "attempt_id": uuid7(),
            }
            bad_d = uuid7()
            await registry.register(DT_A, OWNER_A, dev_id, _Chan("lost"))
            with pytest.raises(ExecutorUnknown):
                await ex.execute(
                    f"{DT_A}:{i_badrec}", {"deviceId": dev_id, "operation": "desktop_enumerate_windows"}, None
                )
            actual_d = db.dispatches[-1]["id"]
            forged_payload = json.dumps(
                {
                    "version": "1.0",
                    "dispatchId": actual_d,
                    "toolIntentId": i_badrec,
                    "deviceId": dev_id,
                    "tenantId": DT_A,
                    "ownerUserId": OWNER_A,
                    "operation": "desktop_enumerate_windows",
                    "argsSha256": "b" * 64,
                    "status": "COMPLETED",
                    "receipt": f"rc-{bad_d[:8]}",
                },
                separators=(",", ":"),
            )
            await registry.record_receipt(
                DT_A,
                i_badrec,
                {
                    "sent": True,
                    "receipt": f"rc-{bad_d[:8]}",
                    "ownerUserId": OWNER_A,
                    "deviceId": dev_id,
                    "receiptPayload": forged_payload,
                    "receiptSignatureHex": other_priv.sign(DEVICE_RECEIPT_DOMAIN + forged_payload.encode()).hex(),
                },
                owner_user_id=OWNER_A,
                device_id=dev_id,
            )
            assert await ex.query(f"{DT_A}:{i_badrec}") is None

            # 4) Genuine Lost ACK with valid Ed25519 signature -> query() reconciles & confirms ONCE!
            await registry.register(DT_A, OWNER_A, dev_id, _Chan("drop_ack_after_exec"))
            i_lostack = uuid7()
            ex.context[f"{DT_A}:{i_lostack}"] = {
                **ex.context[f"{DT_A}:{i_nokey}"],
                "intent_id": i_lostack,
                "attempt_id": uuid7(),
            }
            with pytest.raises(ExecutorUnknown):
                await ex.execute(
                    f"{DT_A}:{i_lostack}", {"deviceId": dev_id, "operation": "desktop_enumerate_windows"}, None
                )
            q_ok = await ex.query(f"{DT_A}:{i_lostack}")
            assert q_ok is not None and q_ok["sent"] is True and q_ok["receipt"].startswith("rc-")
        finally:
            await srv.close()

    asyncio.run(_run())


# ------------------------------------------------------------------ T03: CON-01 MCP production boundary
def test_t03_mcp_vault_and_writes_blocked_in_production_while_legacy_none_auth_stays_refusing_creds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_file = tmp_path / "mcp.keys"
    key_file.write_text("55" * 32, encoding="utf-8")
    att_file = tmp_path / "att.json"
    att_file.write_text(json.dumps({k: True for k in config.REQUIRED_ATTESTATION}), encoding="utf-8")

    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_ISOLATION_ATTESTATION_FILE", str(att_file))
    monkeypatch.setenv("AIAGENT_MCP_KEY_FILE", str(key_file))
    monkeypatch.setenv("AIAGENT_MCP_ENABLED", "1")
    monkeypatch.setenv("MCP_ADAPTER_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_EGRESS_PROXY", "http://127.0.0.1:3128")

    assert mcp_vault_availability_decision(profile="production") == (False, "MCP_VAULT_PRODUCTION_DISABLED")

    class _DummyCur:
        def fetchone(self) -> dict[str, Any]:
            return {"t1": 1, "t2": 1, "t3": 1, "t4": 1, "t5": 1}

    class _DummyTx:
        def __enter__(self) -> _DummyTx:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def execute(self, *_a: Any, **_kw: Any) -> _DummyCur:
            return _DummyCur()

    dummy_db = SimpleNamespace(conn=lambda: _DummyTx(), tx=lambda *_a, **_kw: _DummyTx())

    # Write tools rejected in production even with a WriteEffectVerifier
    prov_none = ProviderConfig(
        provider_id="ro_prov",
        tenant_id=TENANT_A,
        owner_user_id=USER_A,
        display_name="ReadOnly",
        endpoint="https://mcp.example.com/v1",
        auth_mode="none",
        enabled=True,
    )
    monkeypatch.setenv("AIAGENT_MCP_PROVIDERS_JSON", json.dumps([prov_none.model_dump(mode="json")]))
    with pytest.raises(config.ConfigError, match="mcp_write_tools_forbidden_in_production"):
        mcp_from_env(dummy_db, sentinel=object(), allow_write_tools=True, write_effect_verifier=lambda _e, _r: True)

    # Wave 3 Vault credential providers (bearer/api_key_header) forbidden in production even with key file!
    prov_bearer = ProviderConfig(
        provider_id="vault_prov",
        tenant_id=TENANT_A,
        owner_user_id=USER_A,
        display_name="Vault",
        endpoint="https://mcp.example.com/v1",
        auth_mode="bearer",
        credential_binding_ref="cred-1",
        enabled=True,
    )
    monkeypatch.setenv("AIAGENT_MCP_PROVIDERS_JSON", json.dumps([prov_bearer.model_dump(mode="json")]))
    with pytest.raises(config.ConfigError, match="mcp_vault_credentials_forbidden_in_production"):
        mcp_from_env(dummy_db, sentinel=object())

    # Legacy static read-only auth_mode='none' succeeds ONLY with RefusingCredentialBroker (no Vault!)
    monkeypatch.setenv("AIAGENT_MCP_PROVIDERS_JSON", json.dumps([prov_none.model_dump(mode="json")]))
    legacy_exec = mcp_from_env(dummy_db, sentinel=object())
    assert legacy_exec is not None
    assert legacy_exec.allow_write_tools is False
    assert isinstance(legacy_exec.sessions.credentials, RefusingCredentialBroker)


# ------------------------------------------------------------------ T04: EVD-01 / EVD-02 locator & value binding
def test_t04_locator_selector_specificity_and_independent_value_binding() -> None:
    html_buy = (
        b"<!doctype html><html><head><title>Acme Widget Shop</title></head><body>"
        b'<div class="other-item">40,000\xe5\x86\x86</div>'
        b'<div class="model">MPN: W-1</div>'
        b'<div class="item-price">10,000\xe5\x86\x86</div>'
        b'<div class="shipping-fee">\xe9\x80\x81\xe6\x96\x99 500\xe5\x86\x86</div>'
        b'<div class="stock">\xe5\x9c\xa8\xe5\xba\xab\xe3\x81\x82\xe3\x82\x8a</div>'
        b'<div class="condition">\xe6\x96\xb0\xe5\x93\x81\xe6\x9c\xaa\xe9\x96\x8b\xe5\xb0\x81</div>'
        b"</body></html>"
    )
    art_buy = ResponseArtifact.from_bytes(
        content_bytes=html_buy,
        base_url="https://shop-a.example.test/item/1",
        provenance_kind="SERVER_FETCH",
    )

    # Empty excerpt in byteSpan/charSpan MUST fail
    assert verify_locator_against_bytes(art_buy, {"byteSpan": [10, 40], "excerpt": ""}) is False
    assert verify_locator_against_bytes(art_buy, {"charSpan": [10, 40], "excerpt": "   "}) is False

    # Wrong selector (shipping-fee vs item-price) MUST NOT succeed via whole-page match!
    assert (
        verify_locator_against_bytes(
            art_buy,
            {
                "kind": "css",
                "selector": "div.shipping-fee",
                "excerpt": "10,000\u5186",
                "sourceDigest": art_buy.source_digest,
            },
        )
        is False
    )
    ok_sel, loc_txt = resolve_locator_against_bytes(
        art_buy,
        {"kind": "css", "selector": "div.item-price", "excerpt": "10,000\u5186", "sourceDigest": art_buy.source_digest},
    )
    assert ok_sel is True and "10,000" in loc_txt

    # Store WEX artifacts & resolve through CanonicalEvidenceResolver
    store = InMemoryWebArtifactStore()
    owner = OwnerPrincipal(TENANT_A, USER_A, WS_A)
    stored_buy = store.put(owner, art_buy)
    html_sell = (
        b"<!doctype html><html><head><title>Acme Widget Buyback Quote</title></head><body>"
        b'<div class="model">MPN: W-1</div>'
        b'<div class="item-price">15,000\xe5\x86\x86</div>'
        b'<div class="condition">\xe6\x96\xb0\xe5\x93\x81\xe6\x9c\xaa\xe9\x96\x8b\xe5\xb0\x81 \xe8\xb2\xb7\xe5\x8f\x96\xe6\x9f\xbb\xe5\xae\x9a\xe7\xa2\xba\xe5\xae\x9a</div>'
        b"</body></html>"
    )
    art_sell = ResponseArtifact.from_bytes(
        content_bytes=html_sell,
        base_url="https://buyback-b.example.test/quote/1",
        provenance_kind="SERVER_FETCH",
    )
    stored_sell = store.put(owner, art_sell)

    p = Principal(tenant_id=TENANT_A, owner_user_id=USER_A, workspace_id=WS_A)
    resolver = CanonicalEvidenceResolver(wex_store=store)
    base_buy = {
        "source_id": "shop_a",
        "listing_id": "l1",
        "entity_kind": "product",
        "title": "Acme Widget",
        "extractor_revision": "v1",
        "evidence_ref": {
            "evidence_id": "ev-1",
            "source_id": "shop_a",
            "fetched_at": art_buy.fetched_at,
            "artifact_id": stored_buy.artifact_id,
            "content_sha256": art_buy.source_digest,
            "locator": {
                "kind": "css",
                "selector": "div.item-price",
                "excerpt": "10,000\u5186",
                "sourceDigest": art_buy.source_digest,
            },
        },
        "currency": "JPY",
        "price_minor": 10000,
        "price_exponent": 0,
        "price_role": "purchase_offer",
        "stock_available": True,
        "condition": "NEW",
        "attributes": {"brand": "Acme", "mpn": "W-1"},
    }
    base_sell = {
        "source_id": "buyback_b",
        "listing_id": "s1",
        "entity_kind": "product",
        "title": "Acme Widget",
        "extractor_revision": "v1",
        "evidence_ref": {
            "evidence_id": "ev-2",
            "source_id": "buyback_b",
            "fetched_at": art_sell.fetched_at,
            "artifact_id": stored_sell.artifact_id,
            "content_sha256": art_sell.source_digest,
            "locator": {
                "kind": "css",
                "selector": "div.item-price",
                "excerpt": "15,000\u5186",
                "sourceDigest": art_sell.source_digest,
            },
        },
        "currency": "JPY",
        "price_minor": 15000,
        "price_exponent": 0,
        "price_role": "buyback_quote",
        "condition_verified": True,
        "condition": "NEW",
        "attributes": {"brand": "Acme", "mpn": "W-1"},
    }

    sr_buy = resolver.resolve_record(p, base_buy)
    sr_sell = resolver.resolve_record(p, base_sell)
    assert sr_buy.provenance == "VERIFIED_ACQUISITION"
    assert sr_sell.provenance == "VERIFIED_ACQUISITION"

    # Tamper price_minor, currency, price_role (retail -> buyback_quote on non-buyback page), stock_available, condition, source_id:
    tampered_price = {**base_buy, "price_minor": 1000}
    assert resolver.resolve_record(p, tampered_price).provenance == "USER_PROVIDED"

    tampered_curr = {**base_buy, "currency": "USD", "price_exponent": 2}
    assert resolver.resolve_record(p, tampered_curr).provenance == "USER_PROVIDED"

    tampered_role_on_retail = {**base_buy, "price_role": "buyback_quote"}
    assert resolver.resolve_record(p, tampered_role_on_retail).provenance == "USER_PROVIDED"

    tampered_source_id = {
        **base_buy,
        "source_id": "forged_vendor",
        "evidence_ref": {**base_buy["evidence_ref"], "source_id": "forged_vendor"},
    }
    assert resolver.resolve_record(p, tampered_source_id).provenance == "USER_PROVIDED"

    # Out-of-stock / missing condition page cannot become VERIFIED_ACQUISITION when stock_available=True / condition_verified=True
    html_oos = b'<!doctype html><html><head><title>Used Shop</title></head><body><div class="item-price">10,000\xe5\x86\x86</div><div class="stock">\xe5\x9c\xa8\xe5\xba\xab\xe5\x88\x87\xe3\x82\x8c</div><div>\xe4\xb8\xad\xe5\x8f\xa4</div></body></html>'
    art_oos = ResponseArtifact.from_bytes(
        content_bytes=html_oos, base_url="https://shop-a.example.test/oos", provenance_kind="SERVER_FETCH"
    )
    st_oos = store.put(owner, art_oos)
    oos_rec = {
        **base_buy,
        "condition_verified": True,
        "evidence_ref": {
            "evidence_id": "ev-oos",
            "source_id": "shop_a",
            "fetched_at": art_oos.fetched_at,
            "artifact_id": st_oos.artifact_id,
            "content_sha256": art_oos.source_digest,
            "locator": {
                "kind": "css",
                "selector": "div.item-price",
                "excerpt": "10,000\u5186",
                "sourceDigest": art_oos.source_digest,
            },
        },
    }
    sr_oos = resolver.resolve_record(p, oos_rec)
    assert sr_oos.provenance == "USER_PROVIDED"
    svc = IntelligenceService(store=InMemoryIntelligenceStore())
    analyzed = svc.analyze_records(p, [sr_oos, sr_sell], target_currency="JPY", min_profit_minor=100)
    assert analyzed["payload"]["verifiedAcquisition"] is False
    assert analyzed["payload"]["decisionRisks"][0]["meetsMinProfitConfirmed"] is False


# ------------------------------------------------------------------ T05 & T06: EVD-03 Snapshot verification & MMI-01 PDF bbox
def test_t05_t06_canonical_snapshot_rechecks_values_and_mmi_pdf_bbox_unverified() -> None:
    from dataclasses import replace

    # T05a: Tampered price in ExtractResult rejected to ambiguous/unknown despite valid SERVER_FETCH digest
    html = b'<html><body><div class="price">5,000\xe5\x86\x86</div></body></html>'
    art = ResponseArtifact.from_bytes(
        content_bytes=html, base_url="https://shop.example.test/p", provenance_kind="SERVER_FETCH"
    )
    store = InMemoryWebArtifactStore()
    owner = OwnerPrincipal(TENANT_A, USER_A, WS_A)
    stored = store.put(owner, art)
    res = SubprocessWebExtractionWorker().execute(ExtractRequest(artifact=stored.artifact))
    tampered_fields = tuple(
        replace(f, normalized_value="100") if f.role in ("item_price", "total_price", "unit_price") else f
        for f in res.fields
    )
    tampered_res = replace(res, fields=tampered_fields)
    from aiagent_automation.change_intelligence import ChangeSeriesKey

    snap = to_canonical_observation_snapshot(
        extract_result=tampered_res,
        owner=owner,
        watch_id="w-t05",
        watch_definition_revision=1,
        series_key=ChangeSeriesKey(
            tenant_id=TENANT_A,
            owner_user_id=USER_A,
            target_id="p1",
            entity_mapping_ref="ent:p1:1",
            locale="ja-JP",
            region="JP",
            session_profile="default",
            condition="NEW",
            currency="JPY",
            extractor_revision="v1",
        ),
        store=store,
        artifact_id=stored.artifact_id,
        require_verified_server_artifact=True,
    )
    price_obs = next(f for f in snap.fields if f.kind == "price")
    assert price_obs.status == "ambiguous"
    assert price_obs.confidence == "unknown"

    # T05b: change_adapters defaults verifiedLocator/verifiedAcquisition to False when omitted
    adapter = DefaultObservationProjectionAdapter()
    proj_snap, _ = adapter.project_observation(
        watch_id="w-t05b",
        watch_definition_revision=1,
        tenant_id=TENANT_A,
        owner_user_id=USER_A,
        payload={
            "observationRecords": [
                {
                    "acquisition": "ok",
                    "role": "price",
                    "fieldKey": "price",
                    "valueState": "ok",
                    "value": "5000",
                    "currency": "JPY",
                }
            ],
            "wexExtractResult": res,
            "wexStoredArtifact": stored,
        },
        default_now=datetime.now(UTC),
        provenance="USER_PROVIDED",
    )
    assert proj_snap.provenance == "USER_PROVIDED"
    assert proj_snap.fields[0].confidence == "estimated"

    # T06 (MMI-01): PDF candidate with normalized_bbox NEVER anchors from whole-page text extraction!
    pdf_raw = pdf_bytes("Item A $1980 Item B $500")
    import hashlib

    pdf_sha = hashlib.sha256(pdf_raw).hexdigest()
    loc_bbox = MmiSourceLocator(
        kind="pdf",
        artifact_id="art-pdf-1",
        source_sha256=pdf_sha,
        page1=1,
        layer="native",
        rotation_deg=0,
        normalized_bbox=(0.1, 0.1, 0.4, 0.2),
    )
    page_loc = MmiSourceLocator(
        kind="pdf", artifact_id="art-pdf-1", source_sha256=pdf_sha, page1=1, layer="native", rotation_deg=0
    )
    doc = Document(
        source_artifact_id="art-pdf-1",
        source_sha256=pdf_sha,
        format="pdf",
        sections=[
            Section(
                section_id="page:1",
                kind="page",
                ordinal1=1,
                label="Page 1",
                locator=page_loc,
                blocks=[TextBlock(block_id="b1", kind="paragraph", text="Item A $1980", locator=loc_bbox)],
            )
        ],
        parser_revision="1.0.0",
        build_digest="b",
    )
    # Bbox points to Item A ($1980), candidate claims $500 (also present on page) -> MUST NOT anchor!
    cand_cross_bbox = MmiCandidate(
        field_key="amount",
        raw_text="$500",
        value_state="observed",
        normalized={"schema": "mmi.money/1", "amount": "500", "currency": "USD"},
        locator=loc_bbox,
        extraction_method="native",
        provenance={"sourceSha256": pdf_sha, "parserBuildDigest": "b", "normalizerVersion": "1.0.0", "blockId": "b1"},
    )
    ver = verify_candidates(doc, [cand_cross_bbox], pdf_raw, locale="en-US")
    assert ver.anchored == 0
    assert ver.candidates[0].verification == "unverified"
    assert "bounding-box" in str(ver.candidates[0].provenance.get("verificationReason", ""))


# ------------------------------------------------------------------ T07 / T08: MEM-01 / MEM-02 worker & external embedding refusal
def test_t07_t08_memory_index_worker_lifecycle_and_external_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.setenv("AIAGENT_MEMORY_SEMANTIC_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MEMORY_EMBEDDING_PROVIDER", "openai")
    monkeypatch.setenv("AIAGENT_MEMORY_EMBEDDING_MODEL", "text-embedding-3-small")

    class _CountingExternalProvider:
        external_recipient = True

        def __init__(self) -> None:
            self.calls = 0

        def capability(self, _model: str) -> Any:
            return SimpleNamespace(provider="openai", dimensions=1536, external_recipient=True)

        async def embed(self, *_a: Any, **_kw: Any) -> Any:
            self.calls += 1
            raise ProviderError("SHOULD_NOT_CALL", False)

    ext_prov = _CountingExternalProvider()
    recorded_errors: list[str] = []

    class _FakeCur:
        def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
            self._rows = rows or []

        def fetchall(self) -> list[dict[str, Any]]:
            return list(self._rows)

        def fetchone(self) -> dict[str, Any] | None:
            return self._rows[0] if self._rows else None

    job_id = uuid7()
    mem_id = uuid7()
    task_id = uuid7()
    proj_id = uuid7()
    run_id = uuid7()
    import base64
    from hashlib import sha256

    from aiagent_gateways.context_artifacts import artifact_aad
    from aiagent_gateways.context_keys import KeyRing

    ring = KeyRing.single(secrets.token_bytes(32))
    text_bytes = b"remember user project preference"
    aad = artifact_aad(TENANT_A, USER_A, task_id, run_id, proj_id, ring.active)
    nonce = secrets.token_bytes(12)
    ct = ring.cipher(ring.active).encrypt(
        nonce, json.dumps({"body": base64.b64encode(text_bytes).decode()}).encode(), aad
    )

    class _Tx:
        def __enter__(self) -> _Tx:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _FakeCur:
            if "memory_index_claim_jobs" in sql:
                return _FakeCur(
                    [
                        {
                            "tenant_id": TENANT_A,
                            "job_id": job_id,
                            "owner_user_id": USER_A,
                            "task_id": task_id,
                            "memory_id": mem_id,
                            "job_kind": "index",
                            "target_revision": 1,
                            "target_source_epoch": 1,
                            "restore_incarnation": 0,
                            "embedding_model_version": "openai:text-embedding-3-small:1536",
                            "attempts": 1,
                            "max_attempts": 3,
                        }
                    ]
                )
            if "memory_index_fetch_ciphertext" in sql:
                return _FakeCur(
                    [
                        {
                            "run_id": run_id,
                            "projection_artifact_id": proj_id,
                            "source_artifact_id": None,
                            "observed_at": datetime.now(UTC),
                            "expires_at": datetime.now(UTC) + timedelta(days=1),
                            "consent_basis": "user_explicit",
                            "consent_ok": True,
                            "content_sha256": sha256(text_bytes).hexdigest(),
                            "byte_length": len(text_bytes),
                            "nonce": nonce,
                            "ciphertext": ct,
                            "key_id": ring.active,
                            "recipient": "openai",
                            "current_revision": 1,
                            "current_source_epoch": 1,
                            "current_restore_incarnation": 0,
                        }
                    ]
                )
            if "memory_index_fail_job" in sql:
                recorded_errors.append(str(params[3]))
                return _FakeCur()
            if "pgvector_available" in sql:
                return _FakeCur([{"ok": False}])
            return _FakeCur()

    fake_db = SimpleNamespace(tx=lambda *_a, **_kw: _Tx(), conn=lambda: _Tx())
    rep = run_postgres_index_batch(fake_db, ring, embedding_providers={"openai": ext_prov})  # type: ignore[arg-type]
    assert rep.claimed == 1
    assert rep.failed == 1
    assert ext_prov.calls == 0  # External provider MUST NEVER be called without background authorizer!
    assert recorded_errors == ["EXTERNAL_BACKGROUND_EMBEDDING_DISABLED"]

    # Worker loop runs cleanly and drains when stop_event is set
    worker = MemoryIndexWorker(fake_db, ring, embedding_providers={"openai": ext_prov}, poll_interval_s=0.05)  # type: ignore[arg-type]

    async def _run_worker() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run_loop(stop))
        await asyncio.sleep(0.12)
        assert worker.running is True
        stop.set()
        await asyncio.wait_for(task, timeout=2.0)
        assert worker.running is False

    asyncio.run(_run_worker())
    snap = worker.status_snapshot()
    assert snap["externalBackgroundEmbeddingEnabled"] is False
    assert snap["retrievalMode"] == "keyword_fallback"


# ------------------------------------------------------------------ T09 (unit), T10 (MKT-01), T12 (MKT-03), BLO-01
def test_t09_t10_t12_and_blo01_remediations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.setenv("AIAGENT_CHANGE_INTELLIGENCE_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_WATCH_AUTO_DISPATCH_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MARKETPLACE_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_SKILLS_ENABLED", "1")

    # T09 unit: Watch changes detail distinguishes schedulerRunning vs observationCollectorWired
    cstore = InMemoryChangeStore()
    cstore.register_watch(WatchRegistration(TENANT_A, "w-m4", USER_A, WS_A, 1, True))
    app_chg = FastAPI()
    app_chg.include_router(
        build_change_router(
            store_factory=lambda: cstore,
            scope_dep=lambda: Scope(TENANT_A, USER_A, WS_A),
            auto_dispatch_wired=lambda: {
                "autoWired": False,
                "reason": "WATCH_OBSERVATION_COLLECTOR_UNWIRED",
                "schedulerRunning": True,
                "observationCollectorWired": False,
            },
        )
    )
    chg_res = TestClient(app_chg).get("/v1/watches/w-m4/changes")
    assert chg_res.status_code == 200
    body = chg_res.json()
    assert body["schedulerRunning"] is True
    assert body["observationCollectorWired"] is False
    assert body["autoWatchDispatchWired"] is False
    assert body["mode"] == "preview_and_rebaseline_only"

    # T10: MarketplaceJobStore terminal CAS prevents cancelled -> running/succeeded race!
    jstore = InMemoryMarketplaceJobStore()
    j, _ = jstore.create_or_replay(
        tenant_id=TENANT_A,
        owner_user_id=USER_A,
        workspace_id=WS_A,
        kind="skill_ingest",
        idempotency_key="idem-race-1",
        request_payload={"x": 1},
        target_ref="ref",
    )
    jstore.update(TENANT_A, USER_A, j["id"], status="running", progress_pct=30, expected_statuses=("queued",))
    jstore.update(
        TENANT_A, USER_A, j["id"], status="cancelled", progress_pct=30, expected_statuses=("queued", "running")
    )
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_term:
        jstore.update(TENANT_A, USER_A, j["id"], status="succeeded", progress_pct=100, expected_statuses=("running",))
    assert exc_term.value.status_code == 409
    assert exc_term.value.detail["error"] == "JOB_ALREADY_TERMINAL"
    assert jstore.get(TENANT_A, USER_A, j["id"])["status"] == "cancelled"

    # T12: MCP registry readiness cleanly distinguishes registered_disabled / config_required / ready / revoked
    mcp_store = InMemoryMcpRegistryStore(allow_loopback_for_tests=False)
    monkeypatch.delenv("AIAGENT_MCP_ENABLED", raising=False)
    monkeypatch.delenv("AIAGENT_MCP_PROVIDERS_JSON", raising=False)
    reg, snap = mcp_store.register(
        tenant_id=TENANT_A,
        owner_user_id=USER_A,
        workspace_id=WS_A,
        provider_id="demo_mcp",
        display_name="Demo MCP",
        source_kind="manual",
        endpoint_url="https://mcp.demo.example/v1",
        transport="streamable_http",
        pinned_version="1.0.0",
        manifest={"version": "1.0.0"},
        allowed_tools=["echo"],
        tool_schemas=[
            {
                "name": "echo",
                "description": "Read-only",
                "inputSchema": {"type": "object", "properties": {}},
                "riskClass": "read",
                "approvalRequired": False,
            }
        ],
        auth_mode="none",
        vetting_status="vetted",
        request_id="req-t12-reg",
    )
    assert reg.to_wire(snapshot=snap)["executionReadiness"] == "registered_disabled"
    reg, snap = mcp_store.approve(
        tenant_id=TENANT_A,
        owner_user_id=USER_A,
        workspace_id=WS_A,
        actor_user_id=USER_A,
        actor_role="owner",
        actor_type="human",
        self_approved=False,
        provider_id="demo_mcp",
        expected_record_version=reg.record_version,
        expected_manifest_digest=reg.manifest_digest,
        expected_schema_digest=reg.schema_digest,
        request_id="req-t12-app",
    )
    reg, snap = mcp_store.pin(
        tenant_id=TENANT_A,
        owner_user_id=USER_A,
        workspace_id=WS_A,
        provider_id="demo_mcp",
        expected_record_version=reg.record_version,
        expected_schema_digest=reg.schema_digest,
        tools=[
            {
                "name": "echo",
                "description": "Read-only",
                "inputSchema": {"type": "object", "properties": {}},
                "riskClass": "read",
                "approvalRequired": False,
            }
        ],
        request_id="req-t12-pin",
    )
    reg, snap = mcp_store.enable(
        tenant_id=TENANT_A,
        owner_user_id=USER_A,
        workspace_id=WS_A,
        provider_id="demo_mcp",
        expected_record_version=reg.record_version,
        expected_manifest_digest=reg.manifest_digest,
        expected_schema_digest=reg.schema_digest,
        connector_connected=True,
        request_id="req-t12-en",
    )
    w_no_cfg = reg.to_wire(snapshot=snap)
    assert w_no_cfg["executionReadiness"] == "config_required"
    assert w_no_cfg["runtimeExecutable"] is False
    assert w_no_cfg["enabled"] is False and w_no_cfg["connected"] is False

    # Configured runtime matching endpoint/auth/allowed_tools -> configured_unverified until live verified
    monkeypatch.setenv("AIAGENT_MCP_ENABLED", "1")
    monkeypatch.setenv("MCP_ADAPTER_ENABLED", "1")
    monkeypatch.setenv(
        "AIAGENT_MCP_PROVIDERS_JSON",
        json.dumps(
            [
                {
                    "provider_id": "demo_mcp",
                    "tenant_id": TENANT_A,
                    "owner_user_id": USER_A,
                    "display_name": "Demo",
                    "endpoint": "https://mcp.demo.example/v1",
                    "auth_mode": "none",
                    "allowed_tools": ["echo"],
                    "enabled": True,
                }
            ]
        ),
    )
    w_unverified = reg.to_wire(snapshot=snap)
    assert w_unverified["executionReadiness"] == "configured_unverified"
    assert w_unverified["runtimeConfigured"] is True
    assert w_unverified["runtimeExecutable"] is False
    assert w_unverified["enabled"] is False and w_unverified["connected"] is False

    w_ready = reg.to_wire(snapshot=snap, runtime_verified=True)
    assert w_ready["executionReadiness"] == "ready"
    assert w_ready["runtimeExecutable"] is True
    assert w_ready["enabled"] is True and w_ready["connected"] is True

    w_no_snap = reg.to_wire(snapshot=None, runtime_verified=True)
    assert w_no_snap["executionReadiness"] == "snapshot_required"
    assert w_no_snap["runtimeExecutable"] is False

    reg_rev, snap_rev = mcp_store.revoke(
        tenant_id=TENANT_A, owner_user_id=USER_A, workspace_id=WS_A, provider_id="demo_mcp", request_id="req-t12-rev"
    )
    w_rev = reg_rev.to_wire(snapshot=snap_rev)
    assert w_rev["executionReadiness"] == "revoked"
    assert w_rev["runtimeExecutable"] is False

    # BLO-01: Browser live observe WS aborts immediately without sending binary frame after revocation
    from starlette.websockets import WebSocketDisconnect
    from test_browser_observe_api import _make_harness

    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    h = _make_harness(monkeypatch, enabled=True)
    sid1 = h["sid1"]
    asyncio.run(h["worker"].start(sid1))
    h["worker"].tabs[sid1]["tab-1"]["url"] = "fixture://alpha.test/safe"
    h["worker"].tabs[sid1]["tab-1"]["html"] = "<h1>Safe</h1>"
    h["mgr"].attach_session(sid1)

    orig_pop = h["mgr"].pop_event
    revoked_on_frame = False

    async def _revoke_before_send(sub_id: str, *, wait_seconds: float = 1.0) -> Any:
        nonlocal revoked_on_frame
        evt = await orig_pop(sub_id, wait_seconds=wait_seconds)
        if evt is not None and evt.kind == "frame" and not revoked_on_frame:
            revoked_on_frame = True
            h["mgr"].revoke_session(sid1, reason="SCOPE_REVOKED")
        return evt

    monkeypatch.setattr(h["mgr"], "pop_event", _revoke_before_send)

    with TestClient(h["app"]) as obs_client:
        r_obs = obs_client.post(f"/v1/browser/sessions/{sid1}/observations", headers=h["hdr_a"], json={})
        assert r_obs.status_code == 201
        ws_path = r_obs.json()["wsPath"]
        ticket = r_obs.json()["ticket"]
        with obs_client.websocket_connect(
            ws_path, subprotocols=["aiagent-observe-v1", f"observe-ticket.{ticket}"]
        ) as ws:
            hello = ws.receive_json()
            assert hello["state"] == "CONNECTING"
            saw_binary_after_revoke = False
            saw_ended = False
            for _ in range(25):
                try:
                    msg = ws.receive()
                except WebSocketDisconnect:
                    saw_ended = True
                    break
                if msg.get("bytes"):
                    saw_binary_after_revoke = True
                    break
                if msg.get("type") == "websocket.close":
                    saw_ended = True
                    break
                if msg.get("text") and json.loads(msg["text"]).get("state") == "ENDED":
                    saw_ended = True
                    break
            assert revoked_on_frame is True
            assert saw_ended is True
            assert saw_binary_after_revoke is False
