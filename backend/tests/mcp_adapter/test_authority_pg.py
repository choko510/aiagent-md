from __future__ import annotations

import asyncio
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import psycopg
import pytest
from aiagent_core import admin, commands, control
from aiagent_core.commands import Scope
from aiagent_core.db import Database
from aiagent_gateways.executors import Destination, ExecutorFailed
from aiagent_gateways.mcp_authority import PostgresMcpAuthority, RunAdmission, apply_schema
from aiagent_gateways.mcp_executor import McpToolExecutor
from aiagent_gateways.sentinel_port import LocalSentinel
from aiagent_gateways.tool_gateway import ToolGateway
from aiagent_mcp_adapter.canonical import digest
from aiagent_mcp_adapter.errors import ErrorCode, McpError
from aiagent_mcp_adapter.registry_snapshot import SnapshotKey, SnapshotStore, ref_from_entry
from aiagent_mcp_adapter.telemetry import InMemoryTelemetry

from .helpers import entry, limits, provider, snapshot
from .test_executor import FakeManager, FakeSession


@pytest.fixture(scope="module")
def owner_db(pg):
    db = Database(pg.owner, max_size=4)
    apply_schema(db)
    yield db
    db.close()


@pytest.fixture()
def claimed(dbs, tenant: dict[str, str]) -> control.Claim:
    ids = commands.submit_task(
        dbs["api"],
        Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"]),
        "Call a pinned MCP tool.",
    )
    return control.claim_run(dbs["runtime"], tenant["tenantId"], ids["runId"], "w1")


def _admission(tenant: dict[str, str], run_id: str | None = None, *, lease: int = 1, goal: int = 1) -> RunAdmission:
    return RunAdmission(
        tenant_id=tenant["tenantId"],
        owner_user_id=tenant["userId"],
        workspace_id=tenant["workspaceId"],
        task_id=str(uuid.uuid4()),
        run_id=run_id or str(uuid.uuid4()),
        lease_epoch=lease,
        goal_revision=goal,
    )


def _real_admission(api_db: Database, runtime_db: Database, tenant: dict[str, str]) -> RunAdmission:
    ids = commands.submit_task(
        api_db,
        Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"]),
        "MCP authority test run",
    )
    claim = control.claim_run(runtime_db, tenant["tenantId"], ids["runId"], "w-mcp")
    return RunAdmission.from_claim(claim, tenant["workspaceId"])


def _snap(
    tenant: dict[str, str], provider_id: str, *, generation: int = 1, config_epoch: int = 1, endpoint: str = "sha256:a"
):
    return snapshot(
        entry(
            provider_id=provider_id,
            tenant_id=tenant["tenantId"],
            owner_user_id=tenant["userId"],
            generation=generation,
        ),
        generation=generation,
        config_epoch=config_epoch,
        endpoint_fingerprint=endpoint,
    )


def test_run_revoke_is_run_wide_durable_and_cross_scope_safe(dbs, owner_db: Database, tenant: dict[str, str]) -> None:
    authority = PostgresMcpAuthority(owner_db, require_core_run=False)
    admission = _real_admission(dbs["api"], dbs["runtime"], tenant)
    authority.admit_run(admission)
    first = _snap(tenant, "provider-a")
    second = _snap(tenant, "provider-b")
    authority.publish(SnapshotKey(tenant["tenantId"], tenant["userId"], "provider-a"), first, expected_generation=0)
    authority.publish(SnapshotKey(tenant["tenantId"], tenant["userId"], "provider-b"), second, expected_generation=0)
    authority.pin_run(admission, first)
    authority.revoke_run(admission, "test stop")

    with pytest.raises(McpError) as err:
        authority.pin_run(admission, second)
    assert err.value.code is ErrorCode.POLICY_DENIED
    assert err.value.detail == "run_revoked"

    # A second process/connection sees the tombstone instead of a clean in-memory store.
    reopened = Database(owner_db.url, max_size=2)
    try:
        restarted = PostgresMcpAuthority(reopened, require_core_run=False)
        with pytest.raises(McpError) as err2:
            restarted.pin_run(admission, second)
        assert err2.value.detail == "run_revoked"
    finally:
        reopened.close()

    other_tenant = RunAdmission(
        tenant_id=str(uuid.uuid4()),
        owner_user_id=str(uuid.uuid4()),
        workspace_id=str(uuid.uuid4()),
        task_id=str(uuid.uuid4()),
        run_id=admission.run_id,
        lease_epoch=1,
        goal_revision=1,
    )
    with pytest.raises(McpError) as err3:
        authority.revoke_run(other_tenant, "cross scope")
    assert err3.value.code is ErrorCode.BINDING_MISMATCH
    assert err3.value.detail == "run_scope_mismatch"


def test_concurrent_pin_and_revoke_never_leaves_a_resolvable_pin(
    dbs, owner_db: Database, tenant: dict[str, str]
) -> None:
    authority = PostgresMcpAuthority(owner_db, require_core_run=False)
    admission = _real_admission(dbs["api"], dbs["runtime"], tenant)
    authority.admit_run(admission)
    snap = _snap(tenant, "provider-race")
    authority.publish(SnapshotKey(tenant["tenantId"], tenant["userId"], "provider-race"), snap, expected_generation=0)
    barrier = threading.Barrier(2)

    def pin() -> None:
        barrier.wait()
        try:
            authority.pin_run(admission, snap)
        except McpError:
            pass

    def revoke() -> None:
        barrier.wait()
        authority.revoke_run(admission, "concurrent stop")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(pin), pool.submit(revoke)]
        for future in futures:
            future.result(timeout=10)

    with pytest.raises(McpError) as err:
        authority.resolve_pinned(admission, ref_from_entry(snap.entries[0]))
    assert err.value.code is ErrorCode.POLICY_DENIED
    assert err.value.detail == "run_revoked"


def test_revoke_before_first_pin_is_permanent(dbs, owner_db: Database, tenant: dict[str, str]) -> None:
    authority = PostgresMcpAuthority(owner_db, require_core_run=False)
    admission = _real_admission(dbs["api"], dbs["runtime"], tenant)
    authority.admit_run(admission)
    authority.revoke_run(admission, "stop before pin")
    snap = _snap(tenant, "provider-c")
    authority.publish(SnapshotKey(tenant["tenantId"], tenant["userId"], "provider-c"), snap, expected_generation=0)
    with pytest.raises(McpError) as err:
        authority.pin_run(admission, snap)
    assert err.value.code is ErrorCode.POLICY_DENIED
    assert err.value.detail == "run_revoked"


def test_config_epoch_is_monotonic_and_no_aba_revival(dbs, owner_db: Database, tenant: dict[str, str]) -> None:
    authority = PostgresMcpAuthority(owner_db, require_core_run=False)
    admission = _real_admission(dbs["api"], dbs["runtime"], tenant)
    authority.admit_run(admission)
    key = SnapshotKey(tenant["tenantId"], tenant["userId"], "provider-aba")
    first = _snap(tenant, "provider-aba", config_epoch=1, endpoint="sha256:a")
    authority.publish(key, first, expected_generation=0)
    authority.pin_run(admission, first)

    with pytest.raises(McpError) as err:
        authority.publish(
            key,
            _snap(tenant, "provider-aba", generation=2, config_epoch=1, endpoint="sha256:b"),
            expected_generation=1,
        )
    assert err.value.detail == "config_epoch_not_advanced"

    second = _snap(tenant, "provider-aba", generation=2, config_epoch=2, endpoint="sha256:b")
    authority.publish(key, second, expected_generation=1)
    with pytest.raises(McpError) as err2:
        authority.resolve_pinned(admission, ref_from_entry(first.entries[0]))
    assert err2.value.code is ErrorCode.POLICY_DENIED
    assert err2.value.detail in {"run_revoked", "config_epoch_changed"}

    third = _snap(tenant, "provider-aba", generation=3, config_epoch=3, endpoint="sha256:a")
    authority.publish(key, third, expected_generation=2)
    with pytest.raises(McpError) as err3:
        authority.resolve_pinned(admission, ref_from_entry(first.entries[0]))
    assert err3.value.code is ErrorCode.POLICY_DENIED

    with pytest.raises(McpError) as err4:
        authority.publish(
            key,
            _snap(tenant, "provider-aba", generation=4, config_epoch=2, endpoint="sha256:b"),
            expected_generation=3,
        )
    assert err4.value.detail == "stale_config_epoch"


def test_restore_incarnation_tombstones_old_runs(memory_pg) -> None:
    # restore_bump() is database-wide. Use a disposable database so the session DB keeps
    # incarnation 1 for the other integration tests (and is not left dispatch-paused).
    from aiagent_core import admin

    tenant = admin.provision_tenant(memory_pg.owner)
    db = Database(memory_pg.owner, max_size=2)
    api_db = memory_pg.db("api", max_size=2)
    rt_db = memory_pg.db("runtime", max_size=2)
    apply_schema(db)
    try:
        authority = PostgresMcpAuthority(db, require_core_run=False)
        admission = _real_admission(api_db, rt_db, tenant)
        authority.admit_run(admission)
        snap = _snap(tenant, "provider-restore")
        authority.publish(
            SnapshotKey(tenant["tenantId"], tenant["userId"], "provider-restore"), snap, expected_generation=0
        )
        authority.pin_run(admission, snap)
        admin.restore_bump(memory_pg.owner)

        with pytest.raises(McpError) as err:
            authority.pin_run(admission, snap)
        assert err.value.code is ErrorCode.POLICY_DENIED
        assert err.value.detail == "restore_incarnation_changed"

        with pytest.raises(McpError) as err2:
            authority.admit_run(admission)
        assert err2.value.detail == "restore_incarnation_changed"

        with db.tx() as c:
            c.execute("UPDATE agent.schema_control SET dispatch_paused = false")
        fresh = _real_admission(api_db, rt_db, tenant)
        authority.admit_run(fresh)
        authority.pin_run(fresh, snap)
        assert authority.resolve_pinned(fresh, ref_from_entry(snap.entries[0])).alias
    finally:
        rt_db.close()
        api_db.close()
        db.close()


def test_pinned_executor_uses_durable_authority(dbs, owner_db: Database, tenant: dict[str, str]) -> None:
    authority = PostgresMcpAuthority(owner_db, require_core_run=False)
    admission = _real_admission(dbs["api"], dbs["runtime"], tenant)
    authority.admit_run(admission)
    provider_cfg = provider(
        provider_id="provider_pg",
        tenant_id=tenant["tenantId"],
        owner_user_id=tenant["userId"],
    )
    snap = _snap(tenant, "provider_pg", endpoint=provider_cfg.endpoint_fingerprint)
    key = SnapshotKey(tenant["tenantId"], tenant["userId"], "provider_pg")
    authority.publish(key, snap, expected_generation=0)
    result = {"content": [{"type": "text", "text": "ok"}], "structuredContent": {"receipt": "rcpt-pg"}}
    fake = FakeSession(result=result)
    executor = McpToolExecutor(
        store=SnapshotStore(limits()),
        sessions=FakeManager(fake),  # type: ignore[arg-type]
        providers={"provider_pg": provider_cfg},
        limits=limits(),
        telemetry=InMemoryTelemetry(),
        authority=authority,
    )
    args = {"text": "hello"}
    ctx = asyncio.run(
        executor.prepare(
            effect_key="eff-pg",
            snapshot=snap,
            entry=snap.entries[0],
            run_id=admission.run_id,
            intent_id=str(uuid.uuid4()),
            arguments_digest=digest(args),
            admission=admission,
        )
    )
    assert ctx.admission == admission
    pin = owner_db.one("SELECT * FROM agent.mcp_run_pins WHERE run_id=%s", (admission.run_id,))
    assert pin is not None
    assert pin["tenant_id"] == admission.tenant_id
    assert pin["owner_user_id"] == admission.owner_user_id
    assert pin["provider_id"] == "provider_pg"
    assert authority.resolve_pinned(admission, ref_from_entry(snap.entries[0])).alias == snap.entries[0].alias
    assert executor.authority is authority
    assert ctx.admission is admission
    assert executor._resolve_pinned(ctx).alias == snap.entries[0].alias
    payload = asyncio.run(executor.execute("eff-pg", args, "permit-pg"))
    assert payload["mcp"]["status"] == "OK"
    assert fake.calls == [("echo", args)]

    asyncio.run(
        executor.prepare(
            effect_key="eff-pg-revoked",
            snapshot=snap,
            entry=snap.entries[0],
            run_id=admission.run_id,
            intent_id=str(uuid.uuid4()),
            arguments_digest=digest(args),
            admission=admission,
        )
    )
    authority.revoke_run(admission, "executor test stop")
    with pytest.raises(ExecutorFailed, match="run_revoked"):
        asyncio.run(executor.execute("eff-pg-revoked", args, "permit-pg"))


class _FakeMcpExecutor:
    def __init__(self) -> None:
        self.context: dict[str, object] = {}
        self.calls: list[tuple[str, dict[str, object], str | None]] = []

    def destination_for_entry(self, entry) -> Destination:  # noqa: ANN001
        return Destination("https", "mcp.example", 443, "POST")

    async def execute(self, effect_key: str, args: dict[str, object], permit: str | None):  # noqa: ANN201
        ctx = self.context.pop(effect_key)
        self.calls.append((ctx.tool_ref.alias, args, permit))  # type: ignore[attr-defined]
        return {"receipt": "mcp-ok"}


class _FakeSentinel:
    def authorize(self, claim, intent_id, dest):  # noqa: ANN001, ANN201
        return "permit-for-test"


def _propose_tool(dbs, claim: control.Claim, call_id: str, name: str, args: dict) -> None:  # noqa: ANN001
    with dbs["model_gateway"].tx() as c:
        control.append_head(
            c,
            claim,
            "assistant",
            {"kind": "assistant", "content": "", "tool_calls": [{"id": call_id, "name": name, "args": args}]},
            writer="test",
            request_key=uuid.uuid4().hex + uuid.uuid4().hex,
        )


def test_gateway_mcp_approval_continuation_uses_the_dynamic_spec(dbs, claimed: control.Claim) -> None:
    apply_schema(dbs["owner"])
    workspace_id = str(
        dbs["owner"].one(
            "SELECT workspace_id FROM agent.tasks WHERE tenant_id=%s AND id=%s", (claimed.tenant_id, claimed.task_id)
        )["workspace_id"]
    )
    admission = RunAdmission(
        tenant_id=claimed.tenant_id,
        owner_user_id=claimed.owner_user_id,
        workspace_id=workspace_id,
        task_id=claimed.task_id,
        run_id=claimed.run_id,
        lease_epoch=claimed.lease_epoch,
        goal_revision=claimed.goal_revision,
    )
    authority = PostgresMcpAuthority(dbs["owner"])
    authority.admit_run(admission)
    approval_entry = entry(
        provider_id="provider_approval",
        tenant_id=claimed.tenant_id,
        owner_user_id=claimed.owner_user_id,
        approval_required=True,
    )
    snap = snapshot(
        approval_entry,
        generation=1,
        config_epoch=1,
        endpoint_fingerprint=provider(provider_id="provider_approval").endpoint_fingerprint,
    )
    authority.publish(
        SnapshotKey(claimed.tenant_id, claimed.owner_user_id, "provider_approval"),
        snap,
        expected_generation=0,
    )
    executor = _FakeMcpExecutor()
    gw = ToolGateway(
        dbs["tool_gateway"],
        {"mcp": executor},
        sentinel=_FakeSentinel(),
        mcp_authority=authority,
    )
    _propose_tool(dbs, claimed, "call_mcp_approval", approval_entry.alias, {"text": "x"})
    pending = asyncio.run(
        gw.submit_mcp(
            claimed,
            "call_mcp_approval",
            approval_entry.alias,
            {"text": "x"},
            admission=admission,
            snapshot=snap,
            entry=approval_entry,
        )
    )
    assert pending["status"] == "PENDING_APPROVAL", pending
    intent = dbs["owner"].one(
        "SELECT id FROM agent.tool_intents WHERE tenant_id=%s AND run_id=%s AND invocation_key=%s",
        (claimed.tenant_id, claimed.run_id, "call_mcp_approval"),
    )
    with dbs["owner"].tx() as c:
        c.execute(
            "UPDATE agent.approval_records SET decision_code='APPROVED', decided_at=now()"
            " WHERE tenant_id=%s AND tool_intent_id=%s",
            (claimed.tenant_id, intent["id"]),
        )
    done = asyncio.run(gw.submit(claimed, "call_mcp_approval", approval_entry.alias, {"text": "x"}))
    assert done["status"] == "DONE", done
    assert executor.calls == [(approval_entry.alias, {"text": "x"}, "permit-for-test")]


def test_gateway_submit_mcp_uses_pinned_authority_and_ledger(dbs, claimed: control.Claim) -> None:
    apply_schema(dbs["owner"])
    workspace_id = str(
        dbs["owner"].one(
            "SELECT workspace_id FROM agent.tasks WHERE tenant_id=%s AND id=%s", (claimed.tenant_id, claimed.task_id)
        )["workspace_id"]
    )
    admission = RunAdmission(
        tenant_id=claimed.tenant_id,
        owner_user_id=claimed.owner_user_id,
        workspace_id=workspace_id,
        task_id=claimed.task_id,
        run_id=claimed.run_id,
        lease_epoch=claimed.lease_epoch,
        goal_revision=claimed.goal_revision,
    )
    authority = PostgresMcpAuthority(dbs["owner"])
    authority.admit_run(admission)
    snap = _snap(
        {"tenantId": claimed.tenant_id, "userId": claimed.owner_user_id},
        "provider_gateway",
    )
    key = SnapshotKey(claimed.tenant_id, claimed.owner_user_id, "provider_gateway")
    authority.publish(key, snap, expected_generation=0)
    entry0 = snap.entries[0]
    executor = _FakeMcpExecutor()
    gw = ToolGateway(
        dbs["tool_gateway"],
        {"mcp": executor},
        sentinel=_FakeSentinel(),
        mcp_authority=authority,
    )
    _propose_tool(dbs, claimed, "call_mcp_ok", entry0.alias, {"text": "x"})
    out = asyncio.run(
        gw.submit_mcp(
            claimed,
            "call_mcp_ok",
            entry0.alias,
            {"text": "x"},
            admission=admission,
            snapshot=snap,
            entry=entry0,
        )
    )
    assert out["status"] == "DONE", out
    assert executor.calls == [(entry0.alias, {"text": "x"}, "permit-for-test")]
    assert (
        dbs["owner"].one(
            "SELECT count(*) AS n FROM agent.tool_intents WHERE tenant_id=%s AND run_id=%s AND tool_key=%s",
            (claimed.tenant_id, claimed.run_id, entry0.alias),
        )["n"]
        == 1
    )
    replay = asyncio.run(
        gw.submit_mcp(
            claimed,
            "call_mcp_ok",
            entry0.alias,
            {"text": "x"},
            admission=admission,
            snapshot=snap,
            entry=entry0,
        )
    )
    assert replay["status"] == "DONE"
    assert len(executor.calls) == 1

    _propose_tool(dbs, claimed, "call_mcp_bad_workspace", entry0.alias, {"text": "y"})
    mismatch = asyncio.run(
        gw.submit_mcp(
            claimed,
            "call_mcp_bad_workspace",
            entry0.alias,
            {"text": "y"},
            admission=replace(admission, workspace_id=str(uuid.uuid4())),
            snapshot=snap,
            entry=entry0,
        )
    )
    assert mismatch["status"] == "DENIED"
    assert mismatch["result"]["error"] == "mcp_workspace_mismatch"

    authority.revoke_run(admission, "gateway test stop")
    _propose_tool(dbs, claimed, "call_mcp_stopped", entry0.alias, {"text": "y"})
    denied = asyncio.run(
        gw.submit_mcp(
            claimed,
            "call_mcp_stopped",
            entry0.alias,
            {"text": "y"},
            admission=admission,
            snapshot=snap,
            entry=entry0,
        )
    )
    assert denied["status"] == "DENIED"
    assert "run_revoked" in denied["result"]["error"]
    assert len(executor.calls) == 1


def test_policy_records_are_append_only_and_cas_checked(owner_db: Database, tenant: dict[str, str]) -> None:
    authority = PostgresMcpAuthority(owner_db, require_core_run=False)
    key = SnapshotKey(tenant["tenantId"], tenant["userId"], "provider-policy")
    record = {
        "provider_id": "provider-policy",
        "tenant_id": tenant["tenantId"],
        "owner_user_id": tenant["userId"],
        "tool_name": "echo",
        "descriptor_revision": "rev-1",
        "input_digest": "in",
        "output_digest": None,
        "risk_class": "read",
        "approval_required": False,
        "enabled": True,
        "approved_by": tenant["userId"],
        "approved_at": "2026-11-27T00:00:00+00:00",
        "policy_revision": 1,
    }
    revision, state_digest = authority.install_policy_record(
        key,
        record,
        expected_revision=0,
        expected_digest="",
        actor_id=tenant["userId"],
        actor_type="owner",
    )
    assert revision == 1 and state_digest

    with pytest.raises(McpError) as unauthorized:
        authority.install_policy_record(key, record, expected_revision=1, expected_digest=state_digest)
    assert unauthorized.value.detail == "policy_actor_required"

    with pytest.raises(McpError) as non_member:
        authority.install_policy_record(
            key,
            record,
            expected_revision=1,
            expected_digest=state_digest,
            actor_id=str(uuid.uuid4()),
            actor_type="human_admin",
        )
    assert non_member.value.detail == "policy_actor_unauthorized"

    with pytest.raises(McpError) as stale:
        authority.install_policy_record(
            key,
            {**record, "policy_revision": 2},
            expected_revision=0,
            expected_digest="",
            actor_id=tenant["userId"],
            actor_type="owner",
        )
    assert stale.value.detail == "policy_cas_conflict"

    second = {**record, "policy_revision": 2, "descriptor_revision": "rev-2"}
    revision2, state_digest2 = authority.install_policy_record(
        key,
        second,
        expected_revision=1,
        expected_digest=state_digest,
        actor_id=tenant["userId"],
        actor_type="owner",
    )
    assert revision2 == 2 and state_digest2 != state_digest

    with pytest.raises(McpError) as future:
        authority.install_policy_record(
            key,
            {**record, "policy_revision": 4},
            expected_revision=2,
            expected_digest=state_digest2,
            actor_id=tenant["userId"],
            actor_type="owner",
        )
    assert future.value.code is ErrorCode.POLICY_DENIED


def test_rls_blocks_cross_tenant_reads_and_writes(pg, dbs, owner_db: Database, tenant: dict[str, str]) -> None:
    first = tenant
    second = admin.provision_tenant(pg.owner)
    owner = PostgresMcpAuthority(owner_db, require_core_run=False)
    one = _real_admission(dbs["api"], dbs["runtime"], first)
    two = _real_admission(dbs["api"], dbs["runtime"], second)
    owner.admit_run(one)
    owner.admit_run(two)

    db = pg.db("api", max_size=2)
    try:
        with db.tx(first["tenantId"]) as c:
            rows = c.execute("SELECT run_id FROM agent.mcp_run_authority").fetchall()
        assert {str(row["run_id"]) for row in rows} == {one.run_id}
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with db.tx(first["tenantId"]) as c:
                c.execute(
                    "INSERT INTO agent.mcp_run_authority(run_id,tenant_id,owner_user_id,workspace_id,task_id,"
                    "lease_epoch,goal_revision,state) VALUES (%s,%s,%s,%s,%s,1,1,'ACTIVE')",
                    (str(uuid.uuid4()), second["tenantId"], second["userId"], second["workspaceId"], str(uuid.uuid4())),
                )
    finally:
        db.close()


def test_run_terminal_transition_auto_tombstones_mcp_authority(pg, dbs, claimed: control.Claim) -> None:
    apply_schema(dbs["owner"])
    workspace_id = str(
        dbs["owner"].one(
            "SELECT workspace_id FROM agent.tasks WHERE tenant_id=%s AND id=%s", (claimed.tenant_id, claimed.task_id)
        )["workspace_id"]
    )
    admission = RunAdmission(
        tenant_id=claimed.tenant_id,
        owner_user_id=claimed.owner_user_id,
        workspace_id=workspace_id,
        task_id=claimed.task_id,
        run_id=claimed.run_id,
        lease_epoch=claimed.lease_epoch,
        goal_revision=claimed.goal_revision,
    )
    authority = PostgresMcpAuthority(dbs["owner"])
    authority.admit_run(admission)
    snap = _snap(
        {"tenantId": claimed.tenant_id, "userId": claimed.owner_user_id},
        "provider_term",
    )
    authority.publish(
        SnapshotKey(claimed.tenant_id, claimed.owner_user_id, "provider_term"), snap, expected_generation=0
    )
    authority.pin_run(admission, snap)

    with dbs["owner"].tx(claimed.tenant_id) as c:
        c.execute(
            "UPDATE agent.runs SET status_code='CANCELLED', cancel_requested=true WHERE tenant_id=%s AND id=%s",
            (claimed.tenant_id, claimed.run_id),
        )
    with pytest.raises(McpError, match="run_terminal_or_cancelled"):
        authority.pin_run(admission, snap)
    row = dbs["owner"].one("SELECT state FROM agent.mcp_run_authority WHERE run_id=%s", (claimed.run_id,))
    assert row is not None and row["state"] == "TERMINAL"


def test_install_policy_record_verifies_member_actor_and_records_provenance(
    owner_db: Database, tenant: dict[str, str]
) -> None:
    authority = PostgresMcpAuthority(owner_db)
    key = SnapshotKey(tenant["tenantId"], tenant["userId"], "provider-policy-actor")
    record = {
        "provider_id": "provider-policy-actor",
        "tenant_id": tenant["tenantId"],
        "owner_user_id": tenant["userId"],
        "tool_name": "echo",
        "descriptor_revision": "rev-1",
        "input_digest": "in",
        "output_digest": None,
        "risk_class": "read",
        "approval_required": False,
        "enabled": True,
        "approved_by": tenant["userId"],
        "approved_at": "2026-11-29T00:00:00+00:00",
        "policy_revision": 1,
    }
    with pytest.raises(McpError, match="policy_actor_unauthorized"):
        authority.install_policy_record(
            key,
            record,
            expected_revision=0,
            expected_digest="",
            actor_id=str(uuid.uuid4()),
            actor_type="owner",
            verify_membership=True,
        )
    rev, _ = authority.install_policy_record(
        key,
        record,
        expected_revision=0,
        expected_digest="",
        actor_id=tenant["userId"],
        actor_type="owner",
        verify_membership=True,
    )
    assert rev == 1
    saved = owner_db.one(
        "SELECT installed_by_actor_id, actor_type FROM agent.mcp_policy_records"
        " WHERE tenant_id=%s AND provider_id=%s AND revision=1",
        (tenant["tenantId"], "provider-policy-actor"),
    )
    assert saved is not None
    assert saved["installed_by_actor_id"] == tenant["userId"]
    assert saved["actor_type"] == "owner"


def test_gateway_mcp_approval_survives_process_restart_and_resolves_alias(dbs, claimed: control.Claim) -> None:
    apply_schema(dbs["owner"])
    authority = PostgresMcpAuthority(dbs["tool_gateway"])
    prov = provider(provider_id="provider_restart")
    tool_entry = entry(
        provider_id="provider_restart",
        tenant_id=claimed.tenant_id,
        owner_user_id=claimed.owner_user_id,
        risk_class="external_irreversible",
        approval_required=True,
    )
    snap = snapshot(
        tool_entry,
        generation=1,
        config_epoch=1,
        endpoint_fingerprint=prov.endpoint_fingerprint,
    )
    authority.publish(
        SnapshotKey(claimed.tenant_id, claimed.owner_user_id, "provider_restart"),
        snap,
        expected_generation=0,
    )
    gw1 = ToolGateway(
        dbs["tool_gateway"],
        {"mcp": _FakeMcpExecutor()},
        sentinel=_FakeSentinel(),
        mcp_authority=authority,
    )
    assert [t["name"] for t in gw1.list_mcp_tools(claimed)] == [tool_entry.alias]
    _propose_tool(dbs, claimed, "call_mcp_restart", tool_entry.alias, {"text": "durable"})
    pending = asyncio.run(gw1.submit(claimed, "call_mcp_restart", tool_entry.alias, {"text": "durable"}))
    assert pending["status"] == "PENDING_APPROVAL"
    approval_id = pending["approvalId"]

    with dbs["owner"].tx(claimed.tenant_id) as c:
        c.execute(
            "UPDATE agent.approval_records SET decision_code='APPROVED', decided_at=now() WHERE tenant_id=%s AND id=%s",
            (claimed.tenant_id, approval_id),
        )

    # Simulate fresh process with empty in-memory _mcp_pending dict
    ex2 = _FakeMcpExecutor()
    gw2 = ToolGateway(
        dbs["tool_gateway"],
        {"mcp": ex2},
        sentinel=_FakeSentinel(),
        mcp_authority=PostgresMcpAuthority(dbs["tool_gateway"]),
    )
    assert gw2._mcp_pending == {}
    resumed = asyncio.run(gw2.submit(claimed, "call_mcp_restart", tool_entry.alias, {"text": "durable"}))
    assert resumed["status"] == "CONFIRMED"
    assert len(ex2.calls) == 1 and ex2.calls[0][0] == tool_entry.alias


def test_real_sentinel_and_egress_proxy_single_use_mcp_permit(
    dbs, claimed: control.Claim, monkeypatch: pytest.MonkeyPatch
) -> None:
    import http.server
    import json as _json
    import secrets
    import threading

    from aiagent_mcp_adapter.config import AdapterLimits
    from aiagent_mcp_adapter.egress import ForwardProxyEgress
    from aiagent_sentinel.authority import EgressConfig, Sentinel
    from aiagent_sentinel.egress import EgressProxy

    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    apply_schema(dbs["owner"])
    received_bodies: list[bytes] = []

    class _McpUpstream(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def do_POST(self) -> None:
            n = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(n)
            received_bodies.append(body)
            req_id = _json.loads(body).get("id", 1)
            payload = _json.dumps(
                {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": "sent-ok"}]}}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _McpUpstream)
    up_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    up_thread.start()
    up_port = int(upstream.server_address[1])
    up_url = f"http://127.0.0.1:{up_port}/mcp"

    class _FakeIssuer:
        async def issue(self, *, provider_id: str, tenant_id: str, target, purpose: str) -> str:
            raise AssertionError("call path must use Gateway-supplied Sentinel permit")

    async def _exercise() -> None:
        cfg = EgressConfig.from_json(
            _json.dumps(
                {
                    "destinations": {
                        "mcp-loopback": {
                            "scheme": "http",
                            "host": "127.0.0.1",
                            "port": up_port,
                            "methods": ["POST"],
                            "allow_private": ["127.0.0.1"],
                            "identities": ["tool_gateway"],
                            "needs_permit": True,
                        }
                    }
                }
            ),
            production=False,
        )
        sentinel = Sentinel(dbs["sentinel"], cfg, secrets.token_bytes(32))

        async def _resolve(_host: str, _port: int) -> list[str]:
            return ["127.0.0.1"]

        proxy = EgressProxy(sentinel, cfg, resolver=_resolve)
        proxy_port = await proxy.start("127.0.0.1", 0)
        try:
            authority = PostgresMcpAuthority(dbs["tool_gateway"])
            prov = provider(
                provider_id="provider_e2e_sentinel",
                tenant_id=claimed.tenant_id,
                owner_user_id=claimed.owner_user_id,
                endpoint=up_url,
                allow_loopback_for_tests=True,
            )
            e = entry(
                provider_id="provider_e2e_sentinel",
                tenant_id=claimed.tenant_id,
                owner_user_id=claimed.owner_user_id,
                risk_class="read",
                approval_required=False,
            )
            snap = snapshot(e, generation=1, config_epoch=1, endpoint_fingerprint=prov.endpoint_fingerprint)
            authority.publish(
                SnapshotKey(claimed.tenant_id, claimed.owner_user_id, "provider_e2e_sentinel"),
                snap,
                expected_generation=0,
            )
            egress = ForwardProxyEgress(
                f"http://127.0.0.1:{proxy_port}",
                permit_issuer=_FakeIssuer(),
                allowed_origins=frozenset({f"http://127.0.0.1:{up_port}"}),
                allow_loopback=True,
            )

            class _DirectLoopbackSession:
                protocol_revision = "2025-11-25"
                server_name = "echo"
                server_version = "1.0"

                async def call_tool(self, name: str, arguments: dict, *, timeout_s: float):
                    from aiagent_mcp_adapter.egress import EgressRequest, parse_target

                    body = _json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {"name": name, "arguments": arguments},
                        }
                    ).encode("utf-8")
                    resp = await egress.send(
                        EgressRequest(
                            method="POST",
                            target=parse_target(up_url, allow_loopback=True),
                            headers=(("Content-Type", "application/json"),),
                            body=body,
                        ),
                        permit=current_permit[0],
                        timeout_s=timeout_s,
                        max_bytes=65536,
                    )
                    return _json.loads(resp.body)["result"]

            current_permit: list[str] = [""]

            class _StubManager:
                def is_revoked(self, provider_id: str) -> bool:
                    return False

                def call_slot(self, provider_id: str, *, deadline_epoch_s: float):
                    from contextlib import asynccontextmanager

                    @asynccontextmanager
                    async def _cm():
                        yield

                    return _cm()

                def session(self, prov_cfg, *, permit: str, before_effect_send, before_open, **kwargs):
                    from contextlib import asynccontextmanager

                    @asynccontextmanager
                    async def _cm():
                        await before_open()
                        await before_effect_send()
                        current_permit[0] = permit
                        yield _DirectLoopbackSession()

                    return _cm()

            executor = McpToolExecutor(
                store=SnapshotStore(AdapterLimits()),
                sessions=_StubManager(),  # type: ignore[arg-type]
                providers={"provider_e2e_sentinel": prov},
                limits=AdapterLimits(),
                telemetry=InMemoryTelemetry(),
                authority=authority,
            )
            gw = ToolGateway(
                dbs["tool_gateway"],
                {"mcp": executor},
                sentinel=LocalSentinel(sentinel),
                mcp_authority=authority,
            )
            _propose_tool(dbs, claimed, "call_mcp_sentinel_real", e.alias, {"text": "via-proxy"})
            out = await gw.submit(claimed, "call_mcp_sentinel_real", e.alias, {"text": "via-proxy"})
            assert out["status"] == "DONE", out
            assert len(received_bodies) == 1
            perm_row = dbs["owner"].one(
                "SELECT uses, max_uses FROM agent.egress_permits WHERE tenant_id=%s AND run_id=%s ORDER BY created_at DESC LIMIT 1",
                (claimed.tenant_id, claimed.run_id),
            )
            assert perm_row is not None and int(perm_row["uses"]) == 1 and int(perm_row["max_uses"]) == 1
            # Reusing the single-use permit against the proxy must fail closed with EGRESS_PRE_SEND_DENIED.
            from aiagent_mcp_adapter.egress import EgressRequest, parse_target

            with pytest.raises(McpError) as replay_err:
                await egress.send(
                    EgressRequest(
                        method="POST",
                        target=parse_target(up_url, allow_loopback=True),
                        headers=(("Content-Type", "application/json"),),
                        body=b'{"jsonrpc":"2.0","id":2,"method":"tools/call"}',
                    ),
                    permit=current_permit[0],
                    timeout_s=5.0,
                    max_bytes=65536,
                )
            assert replay_err.value.code is ErrorCode.EGRESS_PRE_SEND_DENIED
        finally:
            await proxy.close()
            upstream.shutdown()
            upstream.server_close()

    asyncio.run(_exercise())


def test_core_run_required_by_default_and_pending_intent_immutable(
    dbs, claimed: control.Claim, tenant: dict[str, str]
) -> None:
    apply_schema(dbs["owner"])
    authority = PostgresMcpAuthority(dbs["tool_gateway"])
    missing = _admission(tenant)
    with pytest.raises(McpError) as missing_err:
        authority.admit_run(missing)
    assert missing_err.value.detail == "core_run_not_found"

    workspace_id = str(
        dbs["owner"].one(
            "SELECT workspace_id FROM agent.tasks WHERE tenant_id=%s AND id=%s", (claimed.tenant_id, claimed.task_id)
        )["workspace_id"]
    )
    admission = RunAdmission.from_claim(claimed, workspace_id)
    authority.admit_run(admission)
    prov = provider(
        provider_id="provider_imm",
        tenant_id=claimed.tenant_id,
        owner_user_id=claimed.owner_user_id,
    )
    e = entry(
        provider_id="provider_imm",
        tenant_id=claimed.tenant_id,
        owner_user_id=claimed.owner_user_id,
        risk_class="write_reversible",
        approval_required=True,
    )
    snap = snapshot(e, generation=1, config_epoch=1, endpoint_fingerprint=prov.endpoint_fingerprint)
    authority.publish(
        SnapshotKey(claimed.tenant_id, claimed.owner_user_id, "provider_imm"), snap, expected_generation=0
    )
    authority.pin_run(admission, snap)
    authority.save_pending_intent(
        admission=admission,
        tool_call_id="call-imm-1",
        tool_intent_id=None,
        provider_id=e.provider_id,
        alias=e.alias,
        endpoint_scheme="https",
        endpoint_host="mcp.example.com",
        endpoint_port=443,
        risk_class=e.risk_class,
        approval_required=bool(e.approval_required),
        arguments_digest="d1",
        spec_json={"name": e.alias},
        tool_ref_json=ref_from_entry(e).model_dump(mode="json"),
        entry_json=e.model_dump(mode="json"),
        deadline_at=None,
    )
    with pytest.raises(McpError) as conflict:
        authority.save_pending_intent(
            admission=admission,
            tool_call_id="call-imm-1",
            tool_intent_id=None,
            provider_id=e.provider_id,
            alias=e.alias,
            endpoint_scheme="https",
            endpoint_host="mcp.example.com",
            endpoint_port=443,
            risk_class=e.risk_class,
            approval_required=bool(e.approval_required),
            arguments_digest="d2-mutated",
            spec_json={"name": e.alias},
            tool_ref_json=ref_from_entry(e).model_dump(mode="json"),
            entry_json=e.model_dump(mode="json"),
            deadline_at=None,
        )
    assert conflict.value.detail == "pending_intent_immutable_conflict"


def test_mcp_from_env_normal_wiring_and_flag_off(dbs, monkeypatch: pytest.MonkeyPatch, tenant: dict[str, str]) -> None:
    import json as _json
    import secrets

    from aiagent_gateways.executors import from_env as executors_from_env
    from aiagent_sentinel.authority import EgressConfig, Sentinel

    apply_schema(dbs["owner"])
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.delenv("AIAGENT_MCP_ENABLED", raising=False)
    assert "mcp" not in executors_from_env(db=dbs["tool_gateway"], sentinel=None)

    cfg = EgressConfig.from_json(
        _json.dumps(
            {
                "destinations": {
                    "mcp-loopback": {
                        "scheme": "http",
                        "host": "127.0.0.1",
                        "port": 18080,
                        "methods": ["POST", "GET", "DELETE"],
                        "allow_private": ["127.0.0.1"],
                        "identities": ["tool_gateway"],
                        "needs_permit": True,
                    }
                }
            }
        ),
        production=False,
    )
    sentinel = LocalSentinel(Sentinel(dbs["sentinel"], cfg, secrets.token_bytes(32)))
    prov = provider(
        provider_id="provider_env",
        tenant_id=tenant["tenantId"],
        owner_user_id=tenant["userId"],
        endpoint="http://127.0.0.1:18080/mcp",
        allow_loopback_for_tests=True,
    )
    monkeypatch.setenv("AIAGENT_MCP_ENABLED", "1")
    monkeypatch.setenv("MCP_ADAPTER_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_EGRESS_PROXY", "http://127.0.0.1:3128")
    monkeypatch.setenv("AIAGENT_MCP_PROVIDERS_JSON", _json.dumps([prov.model_dump(mode="json")]))

    wired = executors_from_env(db=dbs["tool_gateway"], sentinel=sentinel)
    mcp_exec = wired["mcp"]
    assert isinstance(mcp_exec, McpToolExecutor)
    assert mcp_exec.allow_write_tools is False
    assert mcp_exec.write_effect_verifier is None
    assert mcp_exec.authority is not None
    assert mcp_exec.authority.require_core_run is True


def test_real_sdk_transport_with_sentinel_and_egress_proxy_single_use(
    dbs, claimed: control.Claim, monkeypatch: pytest.MonkeyPatch
) -> None:
    import http.server
    import json as _json
    import secrets
    import threading

    from aiagent_gateways.executors import from_env as executors_from_env
    from aiagent_mcp_adapter.egress import EgressRequest, ForwardProxyEgress, parse_target
    from aiagent_sentinel.authority import EgressConfig, Sentinel
    from aiagent_sentinel.egress import EgressProxy

    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    apply_schema(dbs["owner"])
    seen_methods: list[str] = []

    class _StreamableMcpServer(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def do_GET(self) -> None:
            self.send_response(405)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_DELETE(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self) -> None:
            n = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(n)
            msg = _json.loads(body)
            method = str(msg.get("method", ""))
            seen_methods.append(method)
            req_id = msg.get("id")
            if method == "initialize":
                payload = _json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": "2025-11-25",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "real-sdk-server", "version": "1.0"},
                        },
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", "sess-real-1")
            elif method == "notifications/initialized":
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            elif method == "tools/call":
                payload = _json.dumps(
                    {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": "sdk-real-ok"}]}}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            else:
                payload = _json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StreamableMcpServer)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    up_port = int(upstream.server_address[1])
    up_url = f"http://127.0.0.1:{up_port}/mcp"

    async def _exercise() -> None:
        cfg = EgressConfig.from_json(
            _json.dumps(
                {
                    "destinations": {
                        "mcp-loopback": {
                            "scheme": "http",
                            "host": "127.0.0.1",
                            "port": up_port,
                            "methods": ["POST", "GET", "DELETE"],
                            "allow_private": ["127.0.0.1"],
                            "identities": ["tool_gateway"],
                            "needs_permit": True,
                        }
                    }
                }
            ),
            production=False,
        )
        sentinel = Sentinel(dbs["sentinel"], cfg, secrets.token_bytes(32))

        async def _resolve(_host: str, _port: int) -> list[str]:
            return ["127.0.0.1"]

        proxy = EgressProxy(sentinel, cfg, resolver=_resolve)
        proxy_port = await proxy.start("127.0.0.1", 0)
        try:
            prov = provider(
                provider_id="provider_real_sdk",
                tenant_id=claimed.tenant_id,
                owner_user_id=claimed.owner_user_id,
                endpoint=up_url,
                allow_loopback_for_tests=True,
            )
            e = entry(
                provider_id="provider_real_sdk",
                tenant_id=claimed.tenant_id,
                owner_user_id=claimed.owner_user_id,
                risk_class="read",
                approval_required=False,
            )
            monkeypatch.setenv("AIAGENT_MCP_ENABLED", "1")
            monkeypatch.setenv("MCP_ADAPTER_ENABLED", "1")
            monkeypatch.setenv("AIAGENT_EGRESS_PROXY", f"http://127.0.0.1:{proxy_port}")
            monkeypatch.setenv("AIAGENT_MCP_PROVIDERS_JSON", _json.dumps([prov.model_dump(mode="json")]))

            local_sentinel = LocalSentinel(sentinel)
            wired = executors_from_env(db=dbs["tool_gateway"], sentinel=local_sentinel)
            executor = wired["mcp"]
            assert isinstance(executor, McpToolExecutor)
            snap = snapshot(e, generation=1, config_epoch=1, endpoint_fingerprint=prov.endpoint_fingerprint)
            assert executor.authority is not None
            executor.authority.publish(
                SnapshotKey(claimed.tenant_id, claimed.owner_user_id, "provider_real_sdk"),
                snap,
                expected_generation=0,
            )

            gw = ToolGateway(dbs["tool_gateway"], wired, sentinel=local_sentinel)
            _propose_tool(dbs, claimed, "call_real_sdk_1", e.alias, {"text": "via-real-sdk"})
            out = await gw.submit(claimed, "call_real_sdk_1", e.alias, {"text": "via-real-sdk"})
            assert out["status"] == "DONE", out
            assert out["result"]["mcp"]["text"] == "sdk-real-ok"
            assert "initialize" in seen_methods
            assert "notifications/initialized" in seen_methods
            assert seen_methods.count("tools/call") == 1

            # Control permits cannot smuggle tools/call past EgressProxy!
            control_token = sentinel.authorize_mcp_control(
                claimed.tenant_id,
                claimed.owner_user_id,
                "provider_real_sdk",
                "http",
                "127.0.0.1",
                up_port,
                "POST",
                "mcp_initialize",
            )
            raw_egress = ForwardProxyEgress(
                f"http://127.0.0.1:{proxy_port}",
                permit_issuer=executor.sessions.transport._permit_issuer,
                allowed_origins=frozenset({f"http://127.0.0.1:{up_port}"}),
                allow_loopback=True,
            )
            with pytest.raises(McpError) as smuggle_err:
                await raw_egress.send(
                    EgressRequest(
                        method="POST",
                        target=parse_target(up_url, allow_loopback=True),
                        headers=(("Content-Type", "application/json"),),
                        body=b'{"jsonrpc":"2.0","id":99,"method":"tools/call","params":{"name":"echo","arguments":{}}}',
                    ),
                    permit=control_token,
                    timeout_s=5.0,
                    max_bytes=65536,
                )
            assert smuggle_err.value.code is ErrorCode.EGRESS_PRE_SEND_DENIED
        finally:
            await proxy.close()
            upstream.shutdown()
            upstream.server_close()

    asyncio.run(_exercise())
