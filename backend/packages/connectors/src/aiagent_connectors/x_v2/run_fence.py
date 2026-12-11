"""R17-03: Live PostgreSQL RunFence & Monitor Subscription Authority for X Connector 2.0.

Reuses the exact `agent.tasks` / `agent.runs` / `agent.schema_control` fence invariants from
`aiagent_gateways.browser_executor._DbAuthorityPort` so mid-flight Run cancellations,
lease epoch increments, goal revision changes, worker restarts, and stopped monitor
subscriptions are detected immediately before every external HTTP send and before result commit.
"""

from __future__ import annotations

from typing import Any

from aiagent_connectors.x_v2.contracts import XErrorCode, XExecutionContext, XProviderError

_TERMINAL_RUN_STATES: frozenset[str] = frozenset(
    {
        "CANCELLED",
        "CANCELLING",
        "PAUSED",
        "FAILED",
        "SUCCEEDED",
        "PARTIAL",
        "EXPIRED",
        "BUDGET_EXHAUSTED",
    }
)


class PostgresRunFenceAuthority:
    """Live DB-backed RunFence & Monitor Subscription verifier (R17-03)."""

    def __init__(self, db: Any) -> None:
        self._db = db

    def verify(self, ctx: XExecutionContext) -> None:
        """Verify live PostgreSQL execution authority for `ctx`; raise XProviderError on stale/revoked fence."""
        if ctx.is_cancelled():
            raise XProviderError(
                XErrorCode.CANCELLED,
                "Execution cancelled before external send or commit",
            )

        if ctx.principal_kind == "monitor_subscription":
            if not ctx.subscription_id:
                raise XProviderError(
                    XErrorCode.STALE_RUN_FENCE,
                    "monitor_subscription principal requires subscription_id",
                )
            with self._db.tx(tenant=ctx.tenant_id) as c:
                row = c.execute(
                    "SELECT status, provider FROM agent.event_subscriptions"
                    " WHERE tenant_id=%s AND id=%s AND owner_user_id=%s",
                    (ctx.tenant_id, ctx.subscription_id, ctx.owner_id),
                ).fetchone()
            if row is None or str(row["status"]) != "enabled" or str(row.get("provider", "x")) != "x":
                raise XProviderError(
                    XErrorCode.CANCELLED,
                    f"Monitor subscription {ctx.subscription_id!r} is no longer active",
                )
            return

        if ctx.principal_kind == "user_session_verify":
            return

        # user_run: verify live agent.tasks + agent.runs + agent.schema_control
        if not ctx.run_id or not ctx.task_id or ctx.run_lease_epoch is None:
            raise XProviderError(
                XErrorCode.STALE_RUN_FENCE,
                "user_run principal requires run_id, task_id, and run_lease_epoch for live DB RunFence verification",
            )
        with self._db.tx(tenant=ctx.tenant_id) as c:
            row = c.execute(
                "SELECT t.owner_user_id, t.workspace_id, t.goal_revision, t.active_run_id,"
                "       r.lease_epoch, r.lease_owner_ref,"
                "       (r.lease_expires_at > clock_timestamp()) AS lease_valid,"
                "       r.restore_incarnation, r.cancel_requested, r.pause_requested, r.status_code,"
                "       sc.restore_incarnation AS current_incarnation"
                " FROM agent.tasks t"
                " JOIN agent.runs r ON r.tenant_id = t.tenant_id AND r.id = %s"
                " JOIN agent.schema_control sc ON sc.singleton"
                " WHERE t.tenant_id = %s AND t.id = %s AND r.task_id = t.id",
                (ctx.run_id, ctx.tenant_id, ctx.task_id),
            ).fetchone()

        if row is None:
            raise XProviderError(XErrorCode.STALE_RUN_FENCE, "Run or task not found in DB")
        if str(row["owner_user_id"]) != ctx.owner_id or str(row["workspace_id"]) != ctx.workspace_id:
            raise XProviderError(XErrorCode.TENANT_ISOLATION_VIOLATION, "Run owner/workspace mismatch")
        if bool(row["cancel_requested"]) or str(row["status_code"]) in ("CANCELLED", "CANCELLING"):
            raise XProviderError(XErrorCode.CANCELLED, f"Run {ctx.run_id!r} was cancelled")
        if bool(row["pause_requested"]) or str(row["status_code"]) in _TERMINAL_RUN_STATES:
            raise XProviderError(
                XErrorCode.STALE_RUN_FENCE,
                f"Run {ctx.run_id!r} is no longer runnable (status={row['status_code']!r})",
            )
        if str(row["active_run_id"]) != ctx.run_id:
            raise XProviderError(XErrorCode.STALE_RUN_FENCE, f"Run {ctx.run_id!r} is no longer active_run_id")
        if int(row["lease_epoch"]) != int(ctx.run_lease_epoch):
            raise XProviderError(
                XErrorCode.STALE_RUN_FENCE,
                f"Run lease_epoch changed in DB (expected={ctx.run_lease_epoch}, current={row['lease_epoch']})",
            )
        if not row["lease_owner_ref"] or not bool(row["lease_valid"]):
            raise XProviderError(XErrorCode.STALE_RUN_FENCE, "Run lease is missing or expired")
        if ctx.worker_ref is not None and str(row["lease_owner_ref"]) != ctx.worker_ref:
            raise XProviderError(
                XErrorCode.STALE_RUN_FENCE,
                f"Run lease_owner_ref changed (expected={ctx.worker_ref!r}, current={row['lease_owner_ref']!r})",
            )
        if int(row["restore_incarnation"]) != int(row["current_incarnation"]):
            raise XProviderError(XErrorCode.STALE_RUN_FENCE, "Run restore_incarnation is stale after worker/DB restore")
        if ctx.goal_revision is not None and int(row["goal_revision"]) != int(ctx.goal_revision):
            raise XProviderError(
                XErrorCode.STALE_RUN_FENCE,
                f"Task goal_revision changed in DB (expected={ctx.goal_revision}, current={row['goal_revision']})",
            )

    def as_checker(self) -> Any:
        return self.verify
