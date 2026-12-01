"""Fail-closed Run Authority polling for an internal execution bridge.

The event is local process state, not an authorization grant. Deployment must
connect it to a separately authenticated Cell cancellation channel; this module
alone does not revoke a remote Supervisor or publish Artifacts.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from aiagent_core import control
from aiagent_core.db import Database

if TYPE_CHECKING:
    from .execution_lifecycle import ExecutionLifecycle


def _check(db: Database, claim: control.Claim) -> None:
    with db.tx(tenant=claim.tenant_id) as c:
        c.execute("SELECT set_config('statement_timeout', '1000ms', true)")
        c.execute("SELECT set_config('lock_timeout', '1000ms', true)")
        control.check_current(c, claim)


async def watch_run_authority(
    db: Database,
    claim: control.Claim,
    revoked: asyncio.Event,
    stop: asyncio.Event,
    ready: asyncio.Event,
    *,
    interval: float = 0.25,
) -> None:
    """Set revoked on stale authority, database failure or a stalled check.

    Callers must authenticate and bind the remote cancellation to the same
    Execution. No assertion about that transport is made here.
    """
    if not 0.05 <= interval <= 1.0:
        raise ValueError("invalid authority polling interval")
    while not stop.is_set() and not revoked.is_set():
        try:
            await asyncio.wait_for(asyncio.to_thread(_check, db, claim), timeout=1.5)
        except asyncio.CancelledError:
            revoked.set()
            raise
        except Exception:
            revoked.set()
            return
        if not stop.is_set() and not revoked.is_set():
            ready.set()
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


async def relay_revocation(
    endpoint: str,
    rpc_key: bytes,
    revoked: asyncio.Event,
    stop: asyncio.Event,
    *,
    tenant_id: str,
    execution_id: str,
    attempt_id: str,
    binding_sha256: str,
) -> bool:
    """Send a scoped cancellation over authenticated RPC; False means no confirmed stop.

    This does not poll authority itself or handle disconnected Cell fail-closed
    watchdogs. The caller must couple it to a verified Execution and track UNKNOWN.
    """
    from aiagent_core.rpc import RpcClient

    revoked_wait = asyncio.create_task(revoked.wait())
    stop_wait = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({revoked_wait, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
        if not revoked.is_set():
            return False
        try:
            result = await asyncio.wait_for(
                RpcClient(endpoint, "tool_gateway", rpc_key, timeout_s=2).call(
                    "exec.cancel",
                    {
                        "tenantId": tenant_id,
                        "executionId": execution_id,
                        "attemptId": attempt_id,
                        "bindingSha256": binding_sha256,
                    },
                ),
                timeout=3,
            )
            return result.get("cancelled") is True
        except Exception:
            return False
    finally:
        revoked_wait.cancel()
        stop_wait.cancel()
        await asyncio.gather(revoked_wait, stop_wait, return_exceptions=True)


async def pulse_supervisor_authority(
    db: Database,
    claim: control.Claim,
    endpoint: str,
    rpc_key: bytes,
    revoked: asyncio.Event,
    stop: asyncio.Event,
    ready: asyncio.Event,
    *,
    tenant_id: str,
    execution_id: str,
    attempt_id: str,
    binding_sha256: str,
    interval: float = 0.25,
) -> None:
    """Renew a Cell watchdog only after a fresh canonical Run authority check.

    This bridge is internal and not wired to production dispatch. The caller
    must establish the Execution binding and choose a Cell watchdog period
    longer than the bounded poll/RPC time. Any failure sets revoked.
    """
    from aiagent_core.rpc import RpcClient

    if tenant_id != claim.tenant_id or not 0.05 <= interval <= 1.0:
        raise ValueError("invalid execution authority bridge")
    while not stop.is_set() and not revoked.is_set():
        try:
            await asyncio.wait_for(asyncio.to_thread(_check, db, claim), timeout=1.5)
            response = await asyncio.wait_for(
                RpcClient(endpoint, "tool_gateway", rpc_key, timeout_s=1).call(
                    "exec.heartbeat",
                    {
                        "tenantId": tenant_id,
                        "executionId": execution_id,
                        "attemptId": attempt_id,
                        "bindingSha256": binding_sha256,
                    },
                ),
                timeout=1.5,
            )
            if response.get("renewed") is not True:
                raise RuntimeError("Cell heartbeat not accepted")
            ready.set()
        except asyncio.CancelledError:
            revoked.set()
            raise
        except Exception:
            revoked.set()
            return
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


async def pulse_source_authority(
    lifecycle: ExecutionLifecycle,
    endpoint: str,
    rpc_key: bytes,
    revoked: asyncio.Event,
    stop: asyncio.Event,
    ready: asyncio.Event,
    *,
    tenant_id: str,
    session_id: str,
    execution_id: str,
    attempt_id: str,
    binding_sha256: str,
    interval: float = 0.25,
) -> None:
    """Renew only after a fresh canonical execution check; fail closed on error."""
    from aiagent_core.rpc import RpcClient

    if not 0.05 <= interval <= 1.0:
        raise ValueError("invalid source heartbeat interval")
    scope = {
        "tenantId": tenant_id,
        "sessionId": session_id,
        "executionId": execution_id,
        "attemptId": attempt_id,
        "bindingSha256": binding_sha256,
    }
    try:
        while not stop.is_set() and not revoked.is_set():
            try:
                await asyncio.wait_for(
                    asyncio.to_thread(
                        lifecycle.check_running, execution_id, binding_sha256, deadline=time.monotonic() + 1.5
                    ),
                    timeout=1.5,
                )
                result = await asyncio.wait_for(
                    RpcClient(endpoint, "tool_gateway", rpc_key, timeout_s=1).call("source.heartbeat", scope),
                    timeout=1.5,
                )
                if result.get("renewed") is not True:
                    raise RuntimeError("source heartbeat not accepted")
                ready.set()
            except asyncio.CancelledError:
                revoked.set()
                raise
            except Exception:
                revoked.set()
                break
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except TimeoutError:
                pass
    finally:
        if revoked.is_set():
            try:
                await asyncio.wait_for(
                    RpcClient(endpoint, "tool_gateway", rpc_key, timeout_s=1).call("source.cancel", scope), timeout=1.5
                )
            except Exception:
                pass


def check_watch_observation_authority_tx(
    c: object,
    *,
    tenant_id: str,
    watch_id: str,
    owner_user_id: str,
    workspace_id: str,
    expected_revision: int,
    claim: control.Claim | None = None,
    revoked: asyncio.Event | None = None,
) -> None:
    """Fail-closed gate verifying Run authority, active owner/workspace scope, and active Watch revision."""
    if revoked is not None and revoked.is_set():
        raise control.Cancelled("WATCH_AUTHORITY_REVOKED")
    if claim is not None:
        if claim.tenant_id != tenant_id or claim.owner_user_id != owner_user_id:
            raise control.TenantMismatch("CLAIM_SCOPE_MISMATCH")
        control.check_current(c, claim)  # type: ignore[arg-type]
    if not control.scope_active(c, tenant_id, owner_user_id, workspace_id):  # type: ignore[arg-type]
        raise control.ScopeRevoked("OWNER_SCOPE_REVOKED")
    row = c.execute(  # type: ignore[attr-defined]
        "SELECT active, revision, owner_user_id FROM agent.automation_watches"
        " WHERE tenant_id=%s AND watch_id=%s AND owner_user_id=%s FOR SHARE",
        (tenant_id, watch_id, owner_user_id),
    ).fetchone()
    if row is None:
        raise control.ScopeRevoked("WATCH_NOT_FOUND")
    if not bool(row["active"]):
        raise control.Paused("WATCH_INACTIVE")
    if int(row["revision"]) != expected_revision:
        raise control.StaleGoal("WATCH_REVISION_CHANGED")


def evaluate_watch_observation_tx(
    db: Database,
    *,
    tenant_id: str,
    owner_user_id: str,
    workspace_id: str,
    watch_id: str,
    expected_revision: int,
    snapshot: object,
    policy: object,
    now: object,
    binding_ids: tuple[str, ...] = (),
    all_consented_bindings: bool = False,
    expected_version: int | None = None,
    claim: control.Claim | None = None,
    revoked: asyncio.Event | None = None,
) -> dict[str, object]:
    """Verify Run/Watch authority and evaluate Change Intelligence + Outbox inside a single DB TX."""
    from aiagent_automation.change_intelligence import ChangePolicy, ChangeSnapshot
    from aiagent_automation.change_store import PostgresChangeStore

    assert isinstance(snapshot, ChangeSnapshot)
    assert isinstance(policy, ChangePolicy)
    store = PostgresChangeStore(db)
    with db.tx(tenant=tenant_id) as c:
        check_watch_observation_authority_tx(
            c,
            tenant_id=tenant_id,
            watch_id=watch_id,
            owner_user_id=owner_user_id,
            workspace_id=workspace_id,
            expected_revision=expected_revision,
            claim=claim,
            revoked=revoked,
        )
        return store.evaluate_and_record_tx(
            c,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            workspace_id=workspace_id,
            watch_id=watch_id,
            snapshot=snapshot,
            policy=policy,
            now=now,  # type: ignore[arg-type]
            expected_version=expected_version,
            binding_ids=binding_ids,
            all_consented_bindings=all_consented_bindings,
        )
