from __future__ import annotations

import time
from contextlib import asynccontextmanager

import pytest
from aiagent_gateways.executors import Destination, ExecutorFailed, ExecutorUnknown
from aiagent_gateways.mcp_executor import McpCallContext, McpToolExecutor
from aiagent_mcp_adapter.canonical import digest
from aiagent_mcp_adapter.errors import ErrorCode, McpError
from aiagent_mcp_adapter.registry_snapshot import SnapshotKey, SnapshotStore
from aiagent_mcp_adapter.telemetry import InMemoryTelemetry

from .helpers import entry, limits, provider, snapshot


class FakeSession:
    protocol_revision = "2025-11-25"
    server_name = "fake"
    server_version = "1.0"

    def __init__(self, *, result=None, error=None) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name: str, arguments: dict, *, timeout_s: float):
        self.calls.append((name, arguments))
        if self.error is not None:
            raise self.error
        return self.result


class FakeManager:
    def __init__(self, session: FakeSession) -> None:
        self.session_obj = session
        self.opens = 0
        self.permits: list[str | None] = []
        self.revoked = False

    def is_revoked(self, provider_id: str) -> bool:
        return self.revoked

    @asynccontextmanager
    async def call_slot(self, provider_id, *, deadline_epoch_s=None):
        del provider_id, deadline_epoch_s
        yield

    @asynccontextmanager
    async def session(
        self,
        provider,
        *,
        on_list_changed,
        run_id=None,
        permit=None,
        effect_tool=None,
        effect_arguments_digest=None,
        before_effect_send=None,
        before_open=None,
        expected_credential_version=None,
        deadline_epoch_s=None,
    ):
        if before_open is not None:
            await before_open()
        self.opens += 1
        self.permits.append(permit)
        self.effect_tool = effect_tool
        self.effect_arguments_digest = effect_arguments_digest
        self.before_effect_send = before_effect_send
        self.expected_credential_version = expected_credential_version
        self.deadline_epoch_s = deadline_epoch_s
        self.on_list_changed = on_list_changed
        yield self.session_obj


def build(*, risk_class: str = "read", result=None, error=None):
    store = SnapshotStore(limits())
    snap = snapshot(entry(risk_class=risk_class, approval_required=risk_class != "read"))
    fake = FakeSession(result=result, error=error)
    manager = FakeManager(fake)
    executor = McpToolExecutor(
        store=store,
        sessions=manager,  # type: ignore[arg-type]
        providers={"demo": provider()},
        limits=limits(),
        telemetry=InMemoryTelemetry(),
    )
    return store, snap, executor, manager, fake


async def prepare(executor: McpToolExecutor, snap, args: dict, *, effect: str = "eff-1") -> McpCallContext:
    await executor.store.publish(snap, expected_generation=0)
    return await executor.prepare(
        effect_key=effect,
        snapshot=snap,
        entry=snap.entries[0],
        run_id="run-1",
        intent_id="intent-1",
        arguments_digest=digest(args),
    )


async def test_read_call_returns_normalized_payload_and_receipt() -> None:
    result = {"content": [{"type": "text", "text": "ok"}], "structuredContent": {"receipt": "rcpt-1"}}
    store, snap, executor, manager, fake = build(result=result)
    args = {"text": "hello"}
    await prepare(executor, snap, args)
    payload = await executor.execute("eff-1", args, "permit-1")
    assert manager.opens == 1
    assert manager.permits == ["permit-1"]
    assert fake.calls == [("echo", args)]
    assert payload["mcp"]["status"] == "OK"
    assert payload["mcp"]["text"] == "ok"
    assert "receipt" not in payload
    assert payload["result_digest"]


async def test_argument_digest_mismatch_fails_before_any_session() -> None:
    store, snap, executor, manager, _ = build(result={"content": []})
    await prepare(executor, snap, {"text": "hello"})
    with pytest.raises(ExecutorFailed, match="arguments_digest"):
        await executor.execute("eff-1", {"text": "tampered"}, "permit-1")
    assert manager.opens == 0


async def test_missing_permit_fails_before_any_session() -> None:
    store, snap, executor, manager, _ = build(result={"content": []})
    await prepare(executor, snap, {"text": "hello"})
    with pytest.raises(ExecutorFailed, match="permit"):
        await executor.execute("eff-1", {"text": "hello"}, None)
    assert manager.opens == 0


async def test_uncertain_write_is_unknown_but_uncertain_read_is_failed() -> None:
    error = McpError(ErrorCode.TRANSPORT_TIMEOUT, "timeout", effect_uncertain=True)
    store, snap, executor, _, _ = build(risk_class="write_reversible", error=error)
    await prepare(executor, snap, {"text": "hello"})
    with pytest.raises(ExecutorUnknown):
        await executor.execute("eff-1", {"text": "hello"}, "permit-1")

    store, snap, executor, _, _ = build(risk_class="read", error=error)
    await prepare(executor, snap, {"text": "hello"})
    with pytest.raises(ExecutorFailed):
        await executor.execute("eff-1", {"text": "hello"}, "permit-1")


async def test_remote_tool_error_on_write_is_unknown_not_confirmed() -> None:
    store, snap, executor, _, _ = build(
        risk_class="write_reversible",
        result={"content": [{"type": "text", "text": "boom"}], "isError": True},
    )
    await prepare(executor, snap, {"text": "hello"})
    with pytest.raises(ExecutorUnknown):
        await executor.execute("eff-1", {"text": "hello"}, "permit-1")


async def test_revoked_run_never_reaches_the_session() -> None:
    store, snap, executor, manager, _ = build(result={"content": []})
    await prepare(executor, snap, {"text": "hello"})
    await store.revoke_run("run-1")
    with pytest.raises(ExecutorFailed, match="POLICY_DENIED"):
        await executor.execute("eff-1", {"text": "hello"}, "permit-1")
    assert manager.opens == 0


async def test_binding_is_single_use() -> None:
    store, snap, executor, manager, _ = build(result={"content": [{"type": "text", "text": "ok"}]})
    await prepare(executor, snap, {"text": "hello"})
    await executor.execute("eff-1", {"text": "hello"}, "permit-1")
    with pytest.raises(ExecutorFailed, match="binding_missing"):
        await executor.execute("eff-1", {"text": "hello"}, "permit-1")


async def test_destination_cannot_be_resolved_without_admitted_identity() -> None:
    store, snap, executor, _, _ = build(result={"content": []})
    with pytest.raises(ExecutorFailed, match="admitted_identity"):
        executor.destination_for_tool("echo", {"text": "x"})
    assert executor.destination() is None
    dest = executor.destination_for_entry(snap.entries[0])
    assert dest == Destination("https", "mcp.example.com", 443, "POST")


async def test_pinned_input_schema_rejects_wrong_arguments_before_session() -> None:
    store, snap, executor, manager, _ = build(result={"content": [{"type": "text", "text": "ok"}]})
    await prepare(executor, snap, {"text": 5})
    with pytest.raises(ExecutorFailed, match="ARGUMENTS_INVALID"):
        await executor.execute("eff-1", {"text": 5}, "permit-1")
    assert manager.opens == 0


async def test_arguments_mutated_after_prepare_are_rejected_before_session() -> None:
    store, snap, executor, manager, _ = build(result={"content": [{"type": "text", "text": "ok"}]})
    args = {"text": "hello"}
    await prepare(executor, snap, args)
    args["text"] = "tampered-after-prepare"
    with pytest.raises(ExecutorFailed, match="arguments_digest"):
        await executor.execute("eff-1", args, "permit-1")
    assert manager.opens == 0


async def test_nonempty_text_write_result_is_unknown_without_structured_receipt() -> None:
    store, snap, executor, _, _ = build(
        risk_class="write_reversible",
        result={"content": [{"type": "text", "text": "done"}]},
    )
    await prepare(executor, snap, {"text": "hello"})
    with pytest.raises(ExecutorUnknown, match="EFFECT_UNCERTAIN"):
        await executor.execute("eff-1", {"text": "hello"}, "permit-1")


async def test_empty_write_result_is_unknown_not_confirmed() -> None:
    store, snap, executor, _, _ = build(risk_class="write_reversible", result={"content": []})
    await prepare(executor, snap, {"text": "hello"})
    with pytest.raises(ExecutorUnknown, match="EFFECT_UNCERTAIN"):
        await executor.execute("eff-1", {"text": "hello"}, "permit-1")


@pytest.mark.parametrize(
    "raw",
    [
        {"content": [{"type": "text", "text": "   "}]},
        {"content": [{"type": "resource_link", "uri": "https://example.invalid/x"}]},
        {"content": [], "structuredContent": {}},
    ],
)
async def test_write_without_nonempty_proof_is_unknown(raw: dict) -> None:
    store, snap, executor, _, _ = build(risk_class="write_reversible", result=raw)
    await prepare(executor, snap, {"text": "hello"})
    with pytest.raises(ExecutorUnknown, match="EFFECT_UNCERTAIN"):
        await executor.execute("eff-1", {"text": "hello"}, "permit-1")


async def test_truncated_read_result_is_failed_not_confirmed() -> None:
    store, snap, executor, _, _ = build(result={"content": [{"type": "text", "text": "x" * 200_000}]})
    await prepare(executor, snap, {"text": "hello"})
    with pytest.raises(ExecutorFailed, match="RESULT_UNSUPPORTED"):
        await executor.execute("eff-1", {"text": "hello"}, "permit-1")


async def test_list_changed_invalidates_the_run_pin() -> None:
    store, snap, executor, manager, _ = build(result={"content": [{"type": "text", "text": "ok"}]})
    await prepare(executor, snap, {"text": "hello"})
    await store.invalidate_pins(SnapshotKey("tenant-a", "owner-a", "demo"))
    with pytest.raises(ExecutorFailed, match="POLICY_DENIED"):
        await executor.execute("eff-1", {"text": "hello"}, "permit-1")
    assert manager.opens == 0


async def test_actual_send_fence_refuses_a_revoked_run() -> None:
    store, snap, executor, manager, _ = build(result={"content": [{"type": "text", "text": "ok"}]})
    ctx = await prepare(executor, snap, {"text": "hello"})
    await store.revoke_run("run-1")
    with pytest.raises(McpError) as err:
        await executor._before_effect_send(ctx, time.time() + 30)
    assert err.value.code is ErrorCode.POLICY_DENIED


@pytest.mark.parametrize(
    "overrides",
    [
        {"endpoint": "https://other.example/mcp"},
        {"policy_revision": 3},
        {"credential_version": 2},
        {"enabled": False},
    ],
)
async def test_current_provider_revision_change_fails_closed(overrides: dict) -> None:
    store, snap, executor, manager, _ = build(result={"content": [{"type": "text", "text": "ok"}]})
    await prepare(executor, snap, {"text": "hello"})
    executor.providers["demo"] = provider(**overrides)
    with pytest.raises(ExecutorFailed):
        await executor.execute("eff-1", {"text": "hello"}, "permit-1")
    assert manager.opens == 0


async def test_expired_handoff_deadline_fails_closed_before_session_open() -> None:
    store, snap, executor, manager, _ = build(result={"content": [{"type": "text", "text": "ok"}]})
    e = snap.entry_by_tool_id(snap.entries[0].tool_id)
    args = {"text": "hello"}
    await store.publish(snap, expected_generation=0)
    await executor.prepare(
        effect_key="eff-deadline",
        snapshot=snap,
        entry=e,
        run_id="run-1",
        intent_id="intent-1",
        arguments_digest=digest(args),
        deadline_epoch_s=time.time() - 1.0,
    )
    with pytest.raises(ExecutorFailed, match="call_deadline_exceeded"):
        await executor.execute("eff-deadline", args, "permit-1")
    assert manager.opens == 0


def test_runtime_make_mcp_tools_builds_schema_bound_stubs() -> None:
    from aiagent_runtime.agent import make_mcp_tools
    from langchain_core.utils.function_calling import convert_to_openai_tool

    specs = [
        {
            "name": "mcp_demo_echo",
            "description": "Echo text",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            },
        },
        {"name": "send_message", "description": "non-mcp ignored", "parameters": {"type": "object"}},
        {"name": "mcp_demo_bad", "description": "bad params", "parameters": "not-a-dict"},
    ]
    tools = make_mcp_tools(specs)
    assert [t.name for t in tools] == ["mcp_demo_echo"]
    wire = convert_to_openai_tool(tools[0])
    assert wire["function"]["name"] == "mcp_demo_echo"
    assert wire["function"]["parameters"]["required"] == ["text"]


def test_model_gateway_resolve_mcp_specs_scoped_to_main_stream() -> None:
    from aiagent_core.control import Claim
    from aiagent_gateways.model_gateway import ModelGateway

    snap = snapshot(entry())
    tool_entry = snap.entries[0]

    class _StubAuthority:
        def list_active_tools(self, tenant_id: str, owner_user_id: str, *, run_id: str | None = None):
            assert tenant_id == "t-1" and owner_user_id == "u-1" and run_id == "r-1"
            return [(snap, tool_entry)]

    mg = ModelGateway(db=None, providers={}, routes={}, mcp_authority=_StubAuthority())  # type: ignore[arg-type]
    claim = Claim(
        tenant_id="t-1",
        owner_user_id="u-1",
        task_id="task-1",
        run_id="r-1",
        lease_epoch=1,
        goal_revision=1,
        worker_ref="w-1",
        restore_incarnation=0,
    )
    main_specs = mg._resolve_mcp_specs(claim, "main", [tool_entry.alias])
    assert list(main_specs) == [tool_entry.alias]
    assert main_specs[tool_entry.alias].executor == "mcp"
    assert mg._resolve_mcp_specs(claim, "subagent:researcher", [tool_entry.alias]) == {}
    assert mg._resolve_mcp_specs(claim, "verify", [tool_entry.alias]) == {}


@pytest.mark.parametrize(
    "structured",
    [
        {"success": False},
        {"status": "pending"},
        {"receipt": "arbitrary-unverified-string"},
    ],
)
async def test_unverified_write_structured_content_returns_unknown(structured: dict[str, object]) -> None:
    store, snap, executor, _, _ = build(
        risk_class="write_reversible",
        result={"content": [{"type": "text", "text": "ok"}], "structuredContent": structured},
    )
    args = {"text": "hello"}
    await prepare(executor, snap, args)
    with pytest.raises(ExecutorUnknown, match="EFFECT_UNCERTAIN:unverified_write_effect"):
        await executor.execute("eff-1", args, "permit-1")


async def test_verified_write_effect_verifier_confirms_only_when_accepted() -> None:
    store = SnapshotStore(limits())
    snap = snapshot(entry(risk_class="write_reversible", approval_required=True))
    fake = FakeSession(result={"content": [{"type": "text", "text": "ok"}], "structuredContent": {"committed": True}})
    manager = FakeManager(fake)
    executor = McpToolExecutor(
        store=store,
        sessions=manager,  # type: ignore[arg-type]
        providers={"demo": provider()},
        limits=limits(),
        telemetry=InMemoryTelemetry(),
        write_effect_verifier=lambda _entry, res: bool(res.structured and res.structured.get("committed") is True),
    )
    args = {"text": "hello"}
    await prepare(executor, snap, args)
    payload = await executor.execute("eff-1", args, "permit-1")
    assert payload["mcp"]["structured"] == {"committed": True}


async def test_write_tool_blocked_when_allow_write_tools_disabled() -> None:
    store = SnapshotStore(limits())
    snap = snapshot(entry(risk_class="write_reversible", approval_required=True))
    fake = FakeSession(result={"content": [{"type": "text", "text": "ok"}], "structuredContent": {"committed": True}})
    manager = FakeManager(fake)
    executor = McpToolExecutor(
        store=store,
        sessions=manager,  # type: ignore[arg-type]
        providers={"demo": provider()},
        limits=limits(),
        telemetry=InMemoryTelemetry(),
        allow_write_tools=False,
    )
    args = {"text": "hello"}
    with pytest.raises(ExecutorFailed, match="mcp_write_tools_disabled"):
        await prepare(executor, snap, args)
    assert manager.opens == 0


def test_executors_from_env_mcp_default_off_and_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from aiagent_core.config import ConfigError
    from aiagent_gateways.executors import from_env as executors_from_env

    monkeypatch.delenv("AIAGENT_MCP_ENABLED", raising=False)
    monkeypatch.delenv("MCP_ADAPTER_ENABLED", raising=False)
    assert "mcp" not in executors_from_env()

    monkeypatch.setenv("AIAGENT_MCP_ENABLED", "1")
    with pytest.raises(ConfigError, match="MCP_ADAPTER_ENABLED=1"):
        executors_from_env()

    monkeypatch.setenv("MCP_ADAPTER_ENABLED", "1")
    with pytest.raises(ConfigError, match="Postgres database"):
        executors_from_env(db=None)
