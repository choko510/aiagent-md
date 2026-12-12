"""R13 (X-P07): PostgreSQL-backed durable state store for X Connector 2.0 autonomous monitoring.

Implements `XMonitorStateStore` backed by existing PostgreSQL tables:
- `agent.event_subscriptions` (`provider='x'`, `transport='connector_poll'`): persists
  `XMonitorSubscription` inside `filter_rules_json` and `XMonitorCursor` + distributed
  poll lease (`poll_lease_owner`, `poll_lease_expires_at`, `poll_lease_epoch`, `lease_token`)
  + topic-spike window history inside `cursor_json`, using `SELECT ... FOR UPDATE` for
  atomic distributed lease acquisition/renewal/expiry and monotonic `generation` enforcement.
- `agent.event_ingress_receipts`: durable 6-tuple event deduplication via
  `UNIQUE (tenant_id, subscription_id, provider, delivery_id)`.
- `agent.event_dispatch_receipts` + `agent.tasks` + `agent.outbox_messages` (`topic='run'`):
  single-transaction `dispatch_event_to_task_tx(...)` re-checking `event_subscriptions.generation`
  `FOR UPDATE` so stopped/paused subscriptions dispatch zero tasks and crashes cannot lose
  or duplicate events.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from aiagent_connectors.x_v2.contracts import parse_utc_iso
from aiagent_core import commands, control
from aiagent_core.db import Database
from aiagent_domain import sha256_hex, uuid7
from psycopg.types.json import Jsonb

from .contracts import EventValidationError
from .x_v2_monitor import (
    XMonitorCursor,
    XMonitorEvent,
    XMonitorPollLease,
    XMonitorSubscription,
    XMonitorSubscriptionStatus,
)

_X_MONITOR_META_KEY = "x_monitor_v2"
_CURSOR_KEY = "cursor"
_LEASE_KEY = "poll_lease"
_SPIKE_KEY = "spike_history"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _db_status_for_monitor(status: XMonitorSubscriptionStatus) -> str:
    if status == "active":
        return "enabled"
    if status == "paused":
        return "paused"
    return "revoked"


def _subscription_ref_for(sub_id: str) -> str:
    ref = f"xmon:{sub_id}"
    if len(ref) < 16:
        ref = f"xmon_subscription:{sub_id}"
    return ref[:128]


def _stable_identity_for(sub: XMonitorSubscription) -> str:
    if sub.target_user_id:
        return sub.target_user_id
    if sub.target_post_id:
        return sub.target_post_id
    raw = f"{sub.monitor_kind}:{sub.query or sub.subscription_id}"
    return raw[:256]


def _extract_cursor_envelope(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


class PostgresXMonitorStore:
    """PostgreSQL implementation of `XMonitorStateStore` with atomic task+outbox dispatch."""

    def __init__(
        self,
        db: Database,
        *,
        tenant_id: str,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._db = db
        self._tenant_id = tenant_id
        self._clock = clock
        self._local = threading.local()

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def _set_context_subscription(self, subscription_id: str) -> None:
        self._local.subscription_id = subscription_id

    def _get_context_subscription(self) -> str | None:
        val = getattr(self._local, "subscription_id", None)
        return str(val) if val is not None else None

    # ------------------------------------------------------------------
    # Subscription Persistence (`agent.event_subscriptions`)
    # ------------------------------------------------------------------

    def save_subscription(self, sub: XMonitorSubscription) -> None:
        if sub.tenant_id != self._tenant_id:
            raise EventValidationError(
                "TENANT_MISMATCH",
                detail=f"Subscription tenant {sub.tenant_id!r} != store tenant {self._tenant_id!r}",
            )
        self._set_context_subscription(sub.subscription_id)
        db_status = _db_status_for_monitor(sub.status)
        revoked_at = (sub.stopped_at or self._clock().astimezone(UTC)) if db_status == "revoked" else None
        filter_payload = {_X_MONITOR_META_KEY: sub.model_dump(mode="json")}
        event_types = [sub.monitor_kind]

        with self._db.tx(tenant=self._tenant_id) as c:
            existing = c.execute(
                "SELECT id, generation, revision, cursor_json FROM agent.event_subscriptions"
                " WHERE tenant_id=%s AND id=%s FOR UPDATE",
                (self._tenant_id, sub.subscription_id),
            ).fetchone()
            if existing is None:
                init_cursor = {_CURSOR_KEY: XMonitorCursor().model_dump(mode="json")}
                c.execute(
                    "INSERT INTO agent.event_subscriptions("
                    " tenant_id, id, owner_user_id, workspace_id, subscription_ref,"
                    " provider, transport, provider_stable_identity, display_hint,"
                    " event_types_json, filter_rules_json, goal_template, profile_code,"
                    " budget_cap_json, purpose, status, eligibility_state,"
                    " revision, generation, cursor_json, created_at, updated_at, revoked_at"
                    ") VALUES ("
                    " %s, %s, %s, %s, %s,"
                    " 'x', 'connector_poll', %s, %s,"
                    " %s, %s, %s, 'default',"
                    " %s, %s, %s, 'ok',"
                    " %s, %s, %s, %s, %s, %s"
                    ")",
                    (
                        self._tenant_id,
                        sub.subscription_id,
                        sub.owner_id,
                        sub.workspace_id,
                        _subscription_ref_for(sub.subscription_id),
                        _stable_identity_for(sub),
                        sub.display_hint,
                        Jsonb(event_types),
                        Jsonb(filter_payload),
                        sub.goal_template,
                        Jsonb({}),
                        sub.purpose,
                        db_status,
                        sub.generation,
                        sub.generation,
                        Jsonb(init_cursor),
                        sub.created_at,
                        sub.updated_at,
                        revoked_at,
                    ),
                )
            else:
                # Enforce monotonic generation on update.
                next_gen = max(int(existing["generation"]), sub.generation)
                next_rev = max(int(existing["revision"]) + 1, next_gen)
                if next_gen != sub.generation:
                    sub = sub.model_copy(update={"generation": next_gen})
                    filter_payload = {_X_MONITOR_META_KEY: sub.model_dump(mode="json")}
                c.execute(
                    "UPDATE agent.event_subscriptions"
                    " SET provider_stable_identity=%s, display_hint=%s, event_types_json=%s,"
                    "     filter_rules_json=%s, goal_template=%s, purpose=%s,"
                    "     status=%s, revision=%s, generation=%s, updated_at=%s, revoked_at=%s"
                    " WHERE tenant_id=%s AND id=%s",
                    (
                        _stable_identity_for(sub),
                        sub.display_hint,
                        Jsonb(event_types),
                        Jsonb(filter_payload),
                        sub.goal_template,
                        sub.purpose,
                        db_status,
                        next_rev,
                        next_gen,
                        sub.updated_at,
                        revoked_at,
                        self._tenant_id,
                        sub.subscription_id,
                    ),
                )

    def _row_to_monitor_sub(self, row: dict[str, Any]) -> XMonitorSubscription | None:
        rules = row.get("filter_rules_json")
        if isinstance(rules, str):
            rules = json.loads(rules)
        if not isinstance(rules, dict) or _X_MONITOR_META_KEY not in rules:
            return None
        sub = XMonitorSubscription.model_validate(rules[_X_MONITOR_META_KEY])
        # Always trust authoritative DB generation.
        db_gen = int(row["generation"])
        if sub.generation != db_gen:
            sub = sub.model_copy(update={"generation": db_gen})
        return sub

    def get_subscription(self, subscription_id: str) -> XMonitorSubscription | None:
        self._set_context_subscription(subscription_id)
        with self._db.tx(tenant=self._tenant_id) as c:
            row = c.execute(
                "SELECT id, generation, filter_rules_json FROM agent.event_subscriptions"
                " WHERE tenant_id=%s AND id=%s AND provider='x' AND transport='connector_poll'",
                (self._tenant_id, subscription_id),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_monitor_sub(dict(row))

    def list_subscriptions(self, *, tenant_id: str | None = None) -> list[XMonitorSubscription]:
        if self._tenant_id == "__global__":
            if tenant_id is None or tenant_id == "__global__":
                return []
            eff_tenant = tenant_id
        else:
            if tenant_id is not None and tenant_id != self._tenant_id:
                return []
            eff_tenant = self._tenant_id
        with self._db.tx(tenant=eff_tenant) as c:
            rows = c.execute(
                "SELECT id, generation, filter_rules_json FROM agent.event_subscriptions"
                " WHERE tenant_id=%s AND provider='x' AND transport='connector_poll'"
                " ORDER BY created_at ASC",
                (eff_tenant,),
            ).fetchall()
        out: list[XMonitorSubscription] = []
        for row in rows:
            parsed = self._row_to_monitor_sub(dict(row))
            if parsed is not None:
                out.append(parsed)
        return out

    # ------------------------------------------------------------------
    # Cursor & Topic-Spike Window Persistence (`cursor_json`)
    # ------------------------------------------------------------------

    def get_cursor(self, subscription_id: str) -> XMonitorCursor:
        self._set_context_subscription(subscription_id)
        with self._db.tx(tenant=self._tenant_id) as c:
            row = c.execute(
                "SELECT cursor_json FROM agent.event_subscriptions WHERE tenant_id=%s AND id=%s",
                (self._tenant_id, subscription_id),
            ).fetchone()
        if row is None:
            return XMonitorCursor()
        env = _extract_cursor_envelope(row.get("cursor_json"))
        raw_cursor = env.get(_CURSOR_KEY)
        if isinstance(raw_cursor, dict):
            return XMonitorCursor.model_validate(raw_cursor)
        return XMonitorCursor()

    def save_cursor(self, subscription_id: str, cursor: XMonitorCursor) -> None:
        self._set_context_subscription(subscription_id)
        with self._db.tx(tenant=self._tenant_id) as c:
            row = c.execute(
                "SELECT cursor_json FROM agent.event_subscriptions WHERE tenant_id=%s AND id=%s FOR UPDATE",
                (self._tenant_id, subscription_id),
            ).fetchone()
            if row is None:
                return
            env = _extract_cursor_envelope(row.get("cursor_json"))
            env[_CURSOR_KEY] = cursor.model_dump(mode="json")
            c.execute(
                "UPDATE agent.event_subscriptions SET cursor_json=%s, updated_at=now() WHERE tenant_id=%s AND id=%s",
                (Jsonb(env), self._tenant_id, subscription_id),
            )

    def record_spike_observations(
        self,
        subscription_id: str,
        observations: list[tuple[str, str, datetime]],
        *,
        window_start: datetime,
    ) -> list[tuple[str, str, datetime]]:
        self._set_context_subscription(subscription_id)
        with self._db.tx(tenant=self._tenant_id) as c:
            row = c.execute(
                "SELECT cursor_json FROM agent.event_subscriptions WHERE tenant_id=%s AND id=%s FOR UPDATE",
                (self._tenant_id, subscription_id),
            ).fetchone()
            if row is None:
                return []
            env = _extract_cursor_envelope(row.get("cursor_json"))
            existing_raw = env.get(_SPIKE_KEY) or []
            by_post: dict[str, tuple[str, str, datetime]] = {}
            for item in existing_raw:
                if isinstance(item, (list, tuple)) and len(item) == 3:
                    ts_dt = parse_utc_iso(str(item[2]))
                    if ts_dt is not None and ts_dt >= window_start:
                        by_post[str(item[0])] = (str(item[0]), str(item[1]), ts_dt)
            for post_id, author_id, ts_dt in observations:
                norm_dt = ts_dt.astimezone(UTC)
                if norm_dt >= window_start:
                    by_post[post_id] = (post_id, author_id, norm_dt)
            active = sorted(by_post.values(), key=lambda entry: (entry[2], int(entry[0])))
            env[_SPIKE_KEY] = [[pid, aid, _iso_utc(dt)] for pid, aid, dt in active]
            c.execute(
                "UPDATE agent.event_subscriptions SET cursor_json=%s, updated_at=now() WHERE tenant_id=%s AND id=%s",
                (Jsonb(env), self._tenant_id, subscription_id),
            )
            return active

    # ------------------------------------------------------------------
    # Distributed Poll Lease (`SELECT ... FOR UPDATE` on `cursor_json`)
    # ------------------------------------------------------------------

    def try_acquire_poll_lease(
        self,
        subscription_id: str,
        worker_id: str,
        ttl_s: float,
        *,
        now: datetime | None = None,
    ) -> XMonitorPollLease | None:
        if ttl_s <= 0.0:
            raise EventValidationError("INVALID_LEASE_TTL", detail="ttl_s must be > 0")
        self._set_context_subscription(subscription_id)
        eval_now = (now or self._clock()).astimezone(UTC)
        with self._db.tx(tenant=self._tenant_id) as c:
            row = c.execute(
                "SELECT cursor_json FROM agent.event_subscriptions WHERE tenant_id=%s AND id=%s FOR UPDATE",
                (self._tenant_id, subscription_id),
            ).fetchone()
            if row is None:
                return None
            env = _extract_cursor_envelope(row.get("cursor_json"))
            lease_data = env.get(_LEASE_KEY)
            prev_epoch = 0
            if isinstance(lease_data, dict):
                prev_epoch = int(lease_data.get("poll_lease_epoch") or 0)
                exp_raw = lease_data.get("poll_lease_expires_at")
                exp_dt = parse_utc_iso(str(exp_raw)) if exp_raw else None
                owner = lease_data.get("poll_lease_owner")
                # Allow same worker to renew; reject any other worker while lease is active.
                if owner and exp_dt is not None and eval_now < exp_dt and str(owner) != worker_id:
                    return None
            next_epoch = prev_epoch + 1
            expires_at = eval_now + timedelta(seconds=ttl_s)
            lease_token = f"xlease_{next_epoch}_{uuid7()}"
            env[_LEASE_KEY] = {
                "poll_lease_owner": worker_id,
                "poll_lease_expires_at": _iso_utc(expires_at),
                "poll_lease_epoch": next_epoch,
                "lease_token": lease_token,
                "acquired_at": _iso_utc(eval_now),
            }
            c.execute(
                "UPDATE agent.event_subscriptions SET cursor_json=%s, updated_at=now() WHERE tenant_id=%s AND id=%s",
                (Jsonb(env), self._tenant_id, subscription_id),
            )
            return XMonitorPollLease(
                subscription_id=subscription_id,
                worker_id=worker_id,
                lease_token=lease_token,
                acquired_at=eval_now,
                expires_at=expires_at,
            )

    def release_poll_lease(
        self,
        subscription_id: str,
        worker_id: str,
        lease_token: str | None = None,
    ) -> bool:
        with self._db.tx(tenant=self._tenant_id) as c:
            row = c.execute(
                "SELECT cursor_json FROM agent.event_subscriptions WHERE tenant_id=%s AND id=%s FOR UPDATE",
                (self._tenant_id, subscription_id),
            ).fetchone()
            if row is None:
                return False
            env = _extract_cursor_envelope(row.get("cursor_json"))
            lease_data = env.get(_LEASE_KEY)
            if not isinstance(lease_data, dict):
                return False
            if str(lease_data.get("poll_lease_owner") or "") != worker_id:
                return False
            if lease_token is not None and str(lease_data.get("lease_token") or "") != lease_token:
                return False
            # Preserve monotonic poll_lease_epoch while clearing active owner/expiry.
            env[_LEASE_KEY] = {
                "poll_lease_owner": None,
                "poll_lease_expires_at": None,
                "poll_lease_epoch": int(lease_data.get("poll_lease_epoch") or 0),
                "lease_token": None,
            }
            c.execute(
                "UPDATE agent.event_subscriptions SET cursor_json=%s, updated_at=now() WHERE tenant_id=%s AND id=%s",
                (Jsonb(env), self._tenant_id, subscription_id),
            )
            return True

    # ------------------------------------------------------------------
    # Durable 6-Tuple Deduplication (`agent.event_ingress_receipts`)
    # ------------------------------------------------------------------

    def has_dedup_key(self, dedup_key: str) -> bool:
        with self._db.tx(tenant=self._tenant_id) as c:
            row = c.execute(
                "SELECT 1 FROM agent.event_ingress_receipts"
                " WHERE tenant_id=%s AND provider='x' AND delivery_id=%s LIMIT 1",
                (self._tenant_id, dedup_key),
            ).fetchone()
        return row is not None

    def record_dedup_key(self, dedup_key: str, *, subscription_id: str | None = None) -> bool:
        """Atomically record a 6-tuple dedup key in `agent.event_ingress_receipts`."""
        sub_id = subscription_id or self._get_context_subscription()
        if not sub_id:
            raise EventValidationError(
                "MISSING_SUBSCRIPTION_CONTEXT",
                detail="subscription_id context is required to persist dedup key in PostgreSQL",
            )
        with self._db.tx(tenant=self._tenant_id) as c:
            sub_row = c.execute(
                "SELECT generation, revision FROM agent.event_subscriptions WHERE tenant_id=%s AND id=%s",
                (self._tenant_id, sub_id),
            ).fetchone()
            if sub_row is None:
                return False
            inc_row = c.execute("SELECT restore_incarnation FROM agent.schema_control").fetchone()
            incarnation = int(inc_row["restore_incarnation"]) if inc_row is not None else 1
            body_hash = sha256_hex({"dedup_key": dedup_key, "subscription_id": sub_id})
            inserted = c.execute(
                "INSERT INTO agent.event_ingress_receipts("
                " tenant_id, id, subscription_id, subscription_generation, subscription_revision,"
                " restore_incarnation, provider, transport, delivery_id, body_sha256,"
                " content_type, payload_bytes, minimized_payload_json, state"
                ") VALUES ("
                " %s, %s, %s, %s, %s,"
                " %s, 'x', 'connector_poll', %s, %s,"
                " 'application/json', 2, %s, 'pending'"
                ") ON CONFLICT (tenant_id, subscription_id, provider, delivery_id) DO NOTHING"
                " RETURNING id",
                (
                    self._tenant_id,
                    uuid7(),
                    sub_id,
                    int(sub_row["generation"]),
                    int(sub_row["revision"]),
                    incarnation,
                    dedup_key,
                    body_hash,
                    Jsonb({"dedupKey": dedup_key}),
                ),
            ).fetchone()
            return inserted is not None

    # ------------------------------------------------------------------
    # Single-Transaction Atomic Dispatch: Task + Outbox + Dispatch Receipt
    # ------------------------------------------------------------------

    def dispatch_event_to_task_tx(
        self,
        *,
        subscription_id: str,
        expected_generation: int,
        event: XMonitorEvent,
        goal: str,
        profile: str = "default",
        token_budget: int | None = None,
        max_tool_calls: int | None = None,
    ) -> dict[str, Any] | None:
        """Atomically verify live subscription generation `FOR UPDATE`, insert ingress receipt,
        create Task + Outbox (`topic='run'`) via `commands.create_task_tx`, and commit
        `agent.event_dispatch_receipts` in ONE PostgreSQL transaction.

        Returns None if the subscription is no longer active or its generation has changed
        (guaranteeing zero tasks dispatched after stop/pause/auth-expiry).
        """
        with self._db.tx(tenant=self._tenant_id) as c:
            sub_row = c.execute(
                "SELECT id, owner_user_id, workspace_id, status, generation, revision"
                " FROM agent.event_subscriptions"
                " WHERE tenant_id=%s AND id=%s FOR UPDATE",
                (self._tenant_id, subscription_id),
            ).fetchone()
            if sub_row is None:
                return None
            if str(sub_row["status"]) != "enabled":
                return None
            if int(sub_row["generation"]) != expected_generation:
                return None

            owner_user_id = str(sub_row["owner_user_id"])
            workspace_id = str(sub_row["workspace_id"])
            revision = int(sub_row["revision"])
            if not control.scope_active(c, self._tenant_id, owner_user_id, workspace_id):
                return None

            inc_row = c.execute("SELECT restore_incarnation FROM agent.schema_control").fetchone()
            current_inc = int(inc_row["restore_incarnation"]) if inc_row is not None else 1

            # Ensure durable ingress receipt exists (idempotent on 6-tuple delivery_id).
            minimized = {
                "postId": event.post_id,
                "authorUserId": event.author_user_id,
                "monitorKind": event.monitor_kind,
                "transport": event.transport,
                "deliveryMode": event.delivery_mode,
                "isRealtimeStream": event.is_realtime_stream,
            }
            min_bytes = json.dumps(minimized, sort_keys=True).encode("utf-8")
            body_hash = sha256_hex(minimized)
            c.execute(
                "INSERT INTO agent.event_ingress_receipts("
                " tenant_id, id, subscription_id, subscription_generation, subscription_revision,"
                " restore_incarnation, provider, transport, delivery_id, body_sha256,"
                " content_type, payload_bytes, minimized_payload_json, state"
                ") VALUES ("
                " %s, %s, %s, %s, %s,"
                " %s, 'x', 'connector_poll', %s, %s,"
                " 'application/json', %s, %s, 'pending'"
                ") ON CONFLICT (tenant_id, subscription_id, provider, delivery_id) DO NOTHING",
                (
                    self._tenant_id,
                    uuid7(),
                    subscription_id,
                    expected_generation,
                    revision,
                    current_inc,
                    event.dedup_key,
                    body_hash,
                    len(min_bytes),
                    Jsonb(minimized),
                ),
            )
            ingress_row = c.execute(
                "SELECT id FROM agent.event_ingress_receipts"
                " WHERE tenant_id=%s AND subscription_id=%s AND provider='x' AND delivery_id=%s"
                " FOR UPDATE",
                (self._tenant_id, subscription_id, event.dedup_key),
            ).fetchone()
            assert ingress_row is not None
            receipt_id = str(ingress_row["id"])

            # Check for existing dispatch receipt (idempotent replay).
            existing_disp = c.execute(
                "SELECT id, task_id, run_id FROM agent.event_dispatch_receipts"
                " WHERE tenant_id=%s AND (idempotency_key=%s OR receipt_id=%s)",
                (self._tenant_id, event.dedup_key, receipt_id),
            ).fetchone()
            if existing_disp is not None:
                return {
                    "dispatch_id": str(existing_disp["id"]),
                    "receipt_id": receipt_id,
                    "task_id": str(existing_disp["task_id"]),
                    "run_id": str(existing_disp["run_id"]),
                    "idempotent_replay": True,
                }

            # Atomically create Task + Run + DomainEvent + Outbox (`topic='run'`) in the same TX.
            trigger_key = f"xmon:{subscription_id}:g{expected_generation}:{event.monitor_kind}:{event.post_id}"
            task_out = commands.create_task_tx(
                c,
                tenant_id=self._tenant_id,
                owner_user_id=owner_user_id,
                workspace_id=workspace_id,
                goal=goal,
                profile=profile,
                actor={"type": "service", "id": "x_v2_monitor"},
                trigger_key=trigger_key,
                token_budget=token_budget,
                max_tool_calls=max_tool_calls,
            )
            dispatch_id = uuid7()
            c.execute(
                "INSERT INTO agent.event_dispatch_receipts("
                " tenant_id, id, subscription_id, subscription_generation, subscription_revision,"
                " receipt_id, provider, delivery_id, idempotency_key, decision, reason_code,"
                " task_id, run_id, restore_incarnation"
                ") VALUES ("
                " %s, %s, %s, %s, %s,"
                " %s, 'x', %s, %s, 'dispatch', %s,"
                " %s, %s, %s"
                ")",
                (
                    self._tenant_id,
                    dispatch_id,
                    subscription_id,
                    expected_generation,
                    revision,
                    receipt_id,
                    event.dedup_key,
                    sha256_hex(event.dedup_key),
                    f"X_MONITOR_{event.monitor_kind.upper()}",
                    task_out["taskId"],
                    task_out["runId"],
                    current_inc,
                ),
            )
            c.execute(
                "UPDATE agent.event_ingress_receipts"
                " SET state='dispatched', claim_owner=NULL, lease_expires_at=NULL, updated_at=now()"
                " WHERE tenant_id=%s AND id=%s",
                (self._tenant_id, receipt_id),
            )
            c.execute(
                "UPDATE agent.event_subscriptions"
                " SET last_dispatch_at=now(), last_error_code=NULL, updated_at=now()"
                " WHERE tenant_id=%s AND id=%s",
                (self._tenant_id, subscription_id),
            )
            return {
                "dispatch_id": dispatch_id,
                "receipt_id": receipt_id,
                "task_id": str(task_out["taskId"]),
                "run_id": str(task_out["runId"]),
                "idempotent_replay": False,
            }

    # ------------------------------------------------------------------
    # JSON Snapshot / Restore (Protocol Compatibility)
    # ------------------------------------------------------------------

    def snapshot_json(self) -> str:
        subs = self.list_subscriptions()
        cursors = {sub.subscription_id: self.get_cursor(sub.subscription_id).model_dump(mode="json") for sub in subs}
        with self._db.tx(tenant=self._tenant_id) as c:
            dedup_rows = c.execute(
                "SELECT delivery_id FROM agent.event_ingress_receipts"
                " WHERE tenant_id=%s AND provider='x' ORDER BY committed_at ASC",
                (self._tenant_id,),
            ).fetchall()
        payload = {
            "schema_version": "1.0",
            "subscriptions": {sub.subscription_id: sub.model_dump(mode="json") for sub in subs},
            "cursors": cursors,
            "dedup_keys": [str(r["delivery_id"]) for r in dedup_rows],
        }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    def restore_json(self, payload: str) -> None:
        raw = json.loads(payload)
        if not isinstance(raw, dict):
            raise EventValidationError("INVALID_MONITOR_SNAPSHOT", detail="snapshot must be a JSON object")
        for sub_data in (raw.get("subscriptions") or {}).values():
            self.save_subscription(XMonitorSubscription.model_validate(sub_data))
        for sid, cur_data in (raw.get("cursors") or {}).items():
            self.save_cursor(str(sid), XMonitorCursor.model_validate(cur_data))
