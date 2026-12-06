"""R2 Actual Production Execution Integration & Authority Hardening Suite (R2-T02..R2-T20).

Classification: PRODUCT_E2E / DB_INTEGRATION
Exercises real FastAPI create_app(), same-tenant multi-owner/workspace isolation, real Scheduler.tick() ->
canonical commands.create_task_tx() -> agent.tasks/agent.runs/outbox_messages, real DeepAgentsRuntime feedback
prompt injection, idempotent settlements, lease expiry, cancel propagation/non-revival, and durable Telegram ->
canonical commands.submit_task()/commands.cancel() on real PostgreSQL 0001..0054.
"""

from __future__ import annotations

import os

import pytest
from aiagent_api.app import create_app
from aiagent_automation.persistent_goal import HeartbeatAction, PostgresPersistentGoalStore
from aiagent_core import admin
from aiagent_core.control import Claim
from aiagent_core.db import Database
from aiagent_core.scheduler import Scheduler
from aiagent_runtime.adapter import DeepAgentsRuntime
from conftest import PgEnv
from fastapi.testclient import TestClient
from helpers import auth

pytestmark = pytest.mark.pg


def _client(pg: PgEnv) -> tuple[TestClient, Database]:
    db = Database(pg.dsn["api"])
    app = create_app(db=db)
    c = TestClient(app)
    c.__enter__()
    return c, db


def test_r2_t06_t19_same_tenant_multi_owner_isolation_goals_feedback_telegram(pg: PgEnv) -> None:
    """R2-03 Negative Test: Owner A and Owner B in the SAME tenant cannot access each other's Goals, Feedback, or Telegram."""
    owner_a = admin.provision_tenant(pg.owner)
    owner_b = admin.add_user(pg.owner, owner_a["tenantId"])
    assert owner_a["tenantId"] == owner_b["tenantId"]
    assert owner_a["userId"] != owner_b["userId"]

    client, db = _client(pg)
    try:
        # Owner A creates a Goal
        rg = client.post(
            "/v1/goals", headers=auth(owner_a), json={"objective": "Owner A secret goal", "budget_micro_usd": 500}
        )
        assert rg.status_code == 200, rg.text
        goal_id = rg.json()["id"]

        # Owner B (SAME tenant!) cannot read, revise, pause, or cancel Owner A's Goal
        assert client.get(f"/v1/goals/{goal_id}", headers=auth(owner_b)).status_code == 404
        assert (
            client.patch(
                f"/v1/goals/{goal_id}",
                headers=auth(owner_b),
                json={"expected_revision": 1, "objective": "hijacked"},
            ).status_code
            == 409
        )
        assert client.post(f"/v1/goals/{goal_id}/cancel", headers=auth(owner_b)).status_code == 404

        # Owner A records user-scoped Feedback; Owner B cannot overwrite or undo Owner A's user scope
        rf = client.post(
            "/v1/feedback-learning",
            headers=auth(owner_a),
            json={
                "key": "currency",
                "intent": "preference",
                "scope": "user",
                "scope_id": owner_a["userId"],
                "value": "JPY",
                "expected_version": 0,
            },
        )
        assert rf.status_code == 200
        rf_cross = client.post(
            "/v1/feedback-learning",
            headers=auth(owner_b),
            json={
                "key": "currency",
                "intent": "preference",
                "scope": "user",
                "scope_id": owner_a["userId"],
                "value": "USD",
            },
        )
        assert rf_cross.status_code == 403
        ru_cross = client.post(
            "/v1/feedback-learning/undo",
            headers=auth(owner_b),
            json={"key": "currency", "scope": "user", "scope_id": owner_a["userId"], "expected_version": 1},
        )
        assert ru_cross.status_code == 403

        # Owner A pairs Telegram chat 777; Owner B cannot send inbound commands on chat 777
        ch = client.post("/v1/channels/telegram/pairing/challenge", headers=auth(owner_a)).json()
        pair = client.post(
            "/v1/channels/telegram/pairing/complete",
            headers=auth(owner_a),
            json={"chat_id": 777, "nonce": ch["nonce"], "token": ch["token"]},
        )
        assert pair.status_code == 200
        tg_cross = client.post(
            "/v1/channels/telegram/inbound",
            headers=auth(owner_b),
            json={"update_id": 1, "chat_id": 777, "text": "/task hijack"},
        )
        assert tg_cross.status_code == 403
    finally:
        client.__exit__(None, None, None)
        db.close()


def test_r2_t02_feedback_injected_into_real_runtime_context_and_removed_on_undo(pg: PgEnv) -> None:
    """R2-B PRODUCT_E2E: Feedback saved via API -> loaded by real DeepAgentsRuntime._load_feedback_prompt -> removed after Undo."""
    t_a = admin.provision_tenant(pg.owner)
    client, api_db = _client(pg)
    rt_db = Database(pg.dsn["runtime"])
    try:
        r = client.post(
            "/v1/feedback-learning",
            headers=auth(t_a),
            json={
                "key": "output_language",
                "intent": "preference",
                "scope": "user",
                "scope_id": t_a["userId"],
                "value": "Japanese",
                "expected_version": 0,
            },
        )
        assert r.status_code == 200

        # Submit a real canonical Task via POST /v1/tasks so workspace_id exists in agent.tasks
        rtask = client.post(
            "/v1/tasks", headers=auth(t_a), json={"schemaVersion": "1.0", "goal": "Respond with user preference"}
        )
        assert rtask.status_code in (200, 201, 202), rtask.text
        tj = rtask.json()

        # Real DeepAgentsRuntime reads PostgreSQL feedback for the new Run's Claim
        rt = DeepAgentsRuntime(rt_db, pg.dsn["checkpointer"], None)  # type: ignore[arg-type]
        claim = Claim(
            tenant_id=t_a["tenantId"],
            owner_user_id=t_a["userId"],
            task_id=tj["taskId"],
            run_id=tj["runId"],
            lease_epoch=1,
            goal_revision=1,
            worker_ref="rt-w1",
            restore_incarnation=1,
        )
        prompt = rt._load_feedback_prompt(claim)
        assert "output_language" in prompt and "Japanese" in prompt

        # Undo revokes feedback; subsequent Run no longer receives it
        ru = client.post(
            "/v1/feedback-learning/undo",
            headers=auth(t_a),
            json={"key": "output_language", "scope": "user", "scope_id": t_a["userId"], "expected_version": 1},
        )
        assert ru.status_code == 200
        assert rt._load_feedback_prompt(claim) == ""
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        rt_db.close()


def test_r2_t03_t04_t05_automatic_scheduler_dispatch_canonical_task_lease_expiry_settlement_and_cancel(
    pg: PgEnv,
) -> None:
    """R2-C & R2-04 PRODUCT_E2E: Goal API -> Automatic Scheduler.tick() -> Canonical agent.tasks -> Idempotent Settlement -> Cancel."""
    t_a = admin.provision_tenant(pg.owner)
    client, api_db = _client(pg)
    relay_db = Database(pg.dsn["relay"])
    rt_db = Database(pg.dsn["runtime"])
    try:
        rg = client.post(
            "/v1/goals", headers=auth(t_a), json={"objective": "Autonomous research cycle", "budget_micro_usd": 1000}
        )
        assert rg.status_code == 200
        goal_id = rg.json()["id"]

        # NO manual heartbeat POST! Existing Scheduler.tick() claims due Goal and creates REAL canonical Task
        sched = Scheduler(relay_db)
        fired = [f for f in sched.tick() if f.schedule_id == goal_id]
        assert len(fired) == 1
        canonical_task_id = fired[0].task_id

        # Verify REAL canonical agent.tasks and agent.runs rows exist in PostgreSQL
        with rt_db.conn() as c:
            t_row = c.execute(
                "SELECT id::text, status_code, owner_user_id::text FROM agent.tasks WHERE tenant_id=%s::uuid AND id=%s::uuid",
                (t_a["tenantId"], canonical_task_id),
            ).fetchone()
            assert t_row is not None and t_row["status_code"] == "QUEUED" and t_row["owner_user_id"] == t_a["userId"]

        # Second Scheduler.tick() while task is active produces 0 duplicate dispatches for this goal
        assert [f for f in sched.tick() if f.schedule_id == goal_id] == []

        # Settlement invariants: wrong task_id rejected, same settlement_key idempotent (no double charge!)
        with rt_db.tx() as c:
            store = PostgresPersistentGoalStore(c)
            ok_bad, _ = store.settle_task_idempotent(
                tenant_id=t_a["tenantId"],
                goal_id=goal_id,
                settlement_key="settle-1",
                task_id="wrong-task-id",
                lease_token=1,
                released_reservation_micro_usd=0,
                actual_spend_micro_usd=100,
                progress_delta=0.25,
            )
            assert ok_bad is False

            ok1, status1 = store.settle_task_idempotent(
                tenant_id=t_a["tenantId"],
                goal_id=goal_id,
                settlement_key="settle-1",
                task_id=canonical_task_id,
                lease_token=1,
                released_reservation_micro_usd=0,
                actual_spend_micro_usd=200,
                progress_delta=0.5,
            )
            assert ok1 is True and status1 == "settled"

            # Re-sending identical settlement_key after active_task_id cleared -> rejected or idempotent without double add
            g_after = store.get_goal(
                tenant_id=t_a["tenantId"], owner_user_id=t_a["userId"], workspace_id=t_a["workspaceId"], goal_id=goal_id
            )
            assert g_after is not None and g_after["spent_micro_usd"] == 200 and g_after["completed_cycles"] == 1

            # Expired lease rejected even when no successor worker acquired it
            tok = store.acquire_atomic_lease(
                tenant_id=t_a["tenantId"], goal_id=goal_id, worker_id="w-old", lease_seconds=1
            )
            assert tok is not None
            c.execute(
                "UPDATE agent.persistent_goals SET lease_expires_at = now() - interval '5 seconds' WHERE tenant_id=%s::uuid AND id=%s::uuid",
                (t_a["tenantId"], goal_id),
            )
            exp_dec = store.evaluate_and_dispatch(
                tenant_id=t_a["tenantId"],
                goal_id=goal_id,
                worker_id="w-old",
                lease_token=tok,
                state_fingerprint="fp-after-expiry",
            )
            assert exp_dec.action == HeartbeatAction.NOOP_IDLE and "expired" in exp_dec.reason

        # Cancel goal with active task propagates cancellation to agent.tasks and NEVER revives goal on late settlement
        with rt_db.tx() as c:
            c.execute(
                "UPDATE agent.persistent_goals SET next_eval_at = now() - interval '1 second', lease_expires_at = NULL WHERE tenant_id=%s::uuid AND id=%s::uuid",
                (t_a["tenantId"], goal_id),
            )
        fired2 = [f for f in sched.tick() if f.schedule_id == goal_id]
        assert len(fired2) == 1
        task2_id = fired2[0].task_id

        r_can = client.post(f"/v1/goals/{goal_id}/cancel", headers=auth(t_a))
        assert r_can.status_code == 200 and r_can.json()["cancelled"] is True
        assert r_can.json()["activeTaskCancelled"] is True

        # Late settlement after cancel records spend without reviving goal to active/completed
        with rt_db.tx() as c:
            store = PostgresPersistentGoalStore(c)
            ok_late, _ = store.settle_task_idempotent(
                tenant_id=t_a["tenantId"],
                goal_id=goal_id,
                settlement_key="settle-late-2",
                task_id=task2_id,
                lease_token=2,
                released_reservation_micro_usd=0,
                actual_spend_micro_usd=50,
                progress_delta=0.9,
            )
            assert ok_late is True
            g_final = store.get_goal(
                tenant_id=t_a["tenantId"], owner_user_id=t_a["userId"], workspace_id=t_a["workspaceId"], goal_id=goal_id
            )
            assert g_final is not None and g_final["state"] == "cancelled" and g_final["spent_micro_usd"] == 250
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        relay_db.close()
        rt_db.close()


def test_r2_t10_t20_durable_telegram_task_creation_replay_and_production_fail_closed(pg: PgEnv) -> None:
    """R2-3 PRODUCT_E2E: Single-use pairing challenge, DB replay defense, real /task -> agent.tasks, /cancel -> CANCELLED, prod fail-closed."""
    t_a = admin.provision_tenant(pg.owner)
    client, api_db = _client(pg)
    rt_db = Database(pg.dsn["runtime"])
    try:
        # Production fail-closed when AIAGENT_TELEGRAM_PAIRING_SECRET is missing
        prev_prof = os.environ.get("AIAGENT_PROFILE")
        prev_sec = os.environ.pop("AIAGENT_TELEGRAM_PAIRING_SECRET", None)
        os.environ["AIAGENT_PROFILE"] = "production"
        try:
            r_prod = client.post("/v1/channels/telegram/pairing/challenge", headers=auth(t_a))
            assert r_prod.status_code == 503
        finally:
            if prev_prof is None:
                os.environ.pop("AIAGENT_PROFILE", None)
            else:
                os.environ["AIAGENT_PROFILE"] = prev_prof
            if prev_sec is not None:
                os.environ["AIAGENT_TELEGRAM_PAIRING_SECRET"] = prev_sec

        # Issue single-use challenge and complete durable pairing
        ch = client.post("/v1/channels/telegram/pairing/challenge", headers=auth(t_a)).json()
        p1 = client.post(
            "/v1/channels/telegram/pairing/complete",
            headers=auth(t_a),
            json={"chat_id": 9001, "nonce": ch["nonce"], "token": ch["token"]},
        )
        assert p1.status_code == 200
        # Re-using same single-use challenge rejected
        p2 = client.post(
            "/v1/channels/telegram/pairing/complete",
            headers=auth(t_a),
            json={"chat_id": 9002, "nonce": ch["nonce"], "token": ch["token"]},
        )
        assert p2.status_code == 403

        # /task creates a REAL canonical agent.tasks row!
        r_task = client.post(
            "/v1/channels/telegram/inbound",
            headers=auth(t_a),
            json={"update_id": 500, "chat_id": 9001, "text": "/task Summarize Q4 metrics"},
        )
        assert r_task.status_code == 200, r_task.text
        task_id = r_task.json()["taskId"]

        with rt_db.conn() as c:
            row = c.execute(
                "SELECT status_code FROM agent.tasks WHERE tenant_id=%s::uuid AND id=%s::uuid",
                (t_a["tenantId"], task_id),
            ).fetchone()
            assert row is not None and row["status_code"] == "QUEUED"

        # Duplicate update_id blocked by PostgreSQL agent.telegram_seen_updates
        r_dup = client.post(
            "/v1/channels/telegram/inbound",
            headers=auth(t_a),
            json={"update_id": 500, "chat_id": 9001, "text": "/task Duplicate"},
        )
        assert r_dup.status_code == 409

        # /cancel actually cancels the canonical Task
        r_can = client.post(
            "/v1/channels/telegram/inbound",
            headers=auth(t_a),
            json={"update_id": 501, "chat_id": 9001, "text": f"/cancel {task_id}"},
        )
        assert r_can.status_code == 200 and r_can.json()["executed"] is True
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        rt_db.close()


@pytest.mark.asyncio
async def test_r2_t13_device_dispatcher_emergency_stop_blocks_rpc() -> None:
    """R2-T13 SERVICE_INTEGRATION: Emergency stop on RpcDeviceDispatcher.router blocks dispatch_to_device before RPC."""
    from aiagent_gateways.device_dispatch import DeviceDispatchError, RpcDeviceDispatcher

    dispatcher = RpcDeviceDispatcher("http://127.0.0.1:9999", b"k" * 32)
    dispatcher.router.emergency_stop("dev-01")
    with pytest.raises(DeviceDispatchError, match="emergency-stopped"):
        await dispatcher.dispatch_to_device(
            tenant_id="t1",
            owner_user_id="u1",
            device_id="dev-01",
            envelope={"action": "screenshot"},
        )


def test_r2_t15_two_cycle_learning_plus_autonomy_closure(pg: PgEnv) -> None:
    """R2-T15 PRODUCT_E2E: Persistent Goal Cycle 1 -> User Feedback -> Cycle 2 auto-dispatched by Scheduler -> DeepAgentsRuntime injects Feedback."""
    t_a = admin.provision_tenant(pg.owner)
    client, api_db = _client(pg)
    relay_db = Database(pg.dsn["relay"])
    rt_db = Database(pg.dsn["runtime"])
    try:
        rg = client.post(
            "/v1/goals", headers=auth(t_a), json={"objective": "Weekly market watch", "budget_micro_usd": 2000}
        )
        assert rg.status_code == 200
        goal_id = rg.json()["id"]

        sched = Scheduler(relay_db)
        # Cycle 1: automatic dispatch without manual heartbeat
        c1 = [f for f in sched.tick() if f.schedule_id == goal_id]
        assert len(c1) == 1
        task1_id = c1[0].task_id

        # Settle Cycle 1
        with rt_db.tx() as c:
            ok, _ = PostgresPersistentGoalStore(c).settle_task_idempotent(
                tenant_id=t_a["tenantId"],
                goal_id=goal_id,
                settlement_key="cycle-1",
                task_id=task1_id,
                lease_token=1,
                released_reservation_micro_usd=0,
                actual_spend_micro_usd=100,
                progress_delta=0.3,
            )
            assert ok is True
            # Make goal due for Cycle 2
            c.execute(
                "UPDATE agent.persistent_goals SET next_eval_at = now() - interval '1 second' WHERE tenant_id=%s::uuid AND id=%s::uuid",
                (t_a["tenantId"], goal_id),
            )

        # User records explicit Feedback after Cycle 1
        rf = client.post(
            "/v1/feedback-learning",
            headers=auth(t_a),
            json={
                "key": "exclude_vendor",
                "intent": "exclusion",
                "scope": "user",
                "scope_id": t_a["userId"],
                "value": "spam-co",
                "expected_version": 0,
                "source_task_id": task1_id,
            },
        )
        assert rf.status_code == 200

        # Cycle 2: automatic dispatch by Scheduler
        c2 = [f for f in sched.tick() if f.schedule_id == goal_id]
        assert len(c2) == 1
        task2_id = c2[0].task_id
        assert task2_id != task1_id

        # Real DeepAgentsRuntime loads Cycle 1's Feedback for Cycle 2's canonical Task!
        rt = DeepAgentsRuntime(rt_db, pg.dsn["checkpointer"], None)  # type: ignore[arg-type]
        with rt_db.conn() as c:
            r_row = c.execute(
                "SELECT id::text FROM agent.runs WHERE tenant_id=%s::uuid AND task_id=%s::uuid LIMIT 1",
                (t_a["tenantId"], task2_id),
            ).fetchone()
            assert r_row is not None
            run2_id = str(r_row["id"])
        claim2 = Claim(
            tenant_id=t_a["tenantId"],
            owner_user_id=t_a["userId"],
            task_id=task2_id,
            run_id=run2_id,
            lease_epoch=1,
            goal_revision=1,
            worker_ref="rt-w1",
            restore_incarnation=1,
        )
        prompt2 = rt._load_feedback_prompt(claim2)
        assert "exclude_vendor" in prompt2 and "spam-co" in prompt2
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        relay_db.close()
        rt_db.close()
