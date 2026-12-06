"""R5-0 Test-First Acceptance Suite (written BEFORE production fixes on HEAD 9a04a883).

Tests real security & execution invariants:
- R5-1: Production Activation rejects empty/invalid/forged-minimal/expired attestations, weak keys, invalid budgets, bad URLs, telemetry=true, missing opt-in.
- R5-3: Managed memory extract rejects unverified/unowned source_ref (no hardcoded trusted_source=True).
- R5-4: Goal reconciliation detects terminal runs after SIGKILL (without relying on exception-only pending_settlements),
        never finalizes UNKNOWN usage as 0, and never counts FAILED runs as completed_cycles.
"""

from __future__ import annotations

import base64
import json
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from aiagent_api.app import create_app
from aiagent_core import admin, config, control
from aiagent_core.db import Database
from aiagent_core.scheduler import Scheduler
from aiagent_domain import uuid7
from aiagent_runtime.adapter import SegmentOutcome
from aiagent_runtime.worker import RuntimeWorker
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


def _valid_prod_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    att = tmp_path / "isolation.json"
    expires = (datetime.now(UTC) + timedelta(hours=12)).isoformat()
    att.write_text(
        json.dumps(
            {
                "trusted_control_vm": True,
                "untrusted_execution_vm_separate_kernel": True,
                "egress_only_via_sentinel": True,
                "no_docker_socket": True,
                "expiresAt": expires,
            }
        )
    )
    good_key = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_MEMORY_SEMANTIC_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MEMORY_PRODUCTION_OPT_IN", "1")
    monkeypatch.setenv("AIAGENT_ISOLATION_ATTESTATION_FILE", str(att))
    monkeypatch.setenv("MEM0_TELEMETRY", "false")
    monkeypatch.setenv("AIAGENT_CONTEXT_ARTIFACT_KEY", good_key)
    monkeypatch.setenv("AIAGENT_SENTINEL_ENDPOINT", "http://127.0.0.1:8081")
    monkeypatch.setenv("AIAGENT_MODEL_GATEWAY_ENDPOINT", "http://127.0.0.1:8082")
    monkeypatch.setenv("AIAGENT_RUN_MAX_MICRO_USD", "1000000")
    return att


def test_r5_1_production_activation_rejects_forged_expired_and_weak_configs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-1 Negative Tests: forged {'verified': true}, empty, invalid JSON, expired attestation, weak key, zero budget, bad URL, telemetry=true."""
    att = _valid_prod_env(tmp_path, monkeypatch)
    assert config.semantic_memory_availability_decision() == (True, "OK_CONDITIONAL_PRODUCTION")

    # 1. Forged minimal {"verified": true} MUST be rejected (missing REQUIRED_ATTESTATION fields!)
    att.write_text('{"verified": true}')
    ok, _ = config.semantic_memory_availability_decision()
    assert ok is False, "forged minimal {'verified': true} attestation must be rejected"

    # 2. Empty file & invalid JSON rejected
    att.write_text("")
    assert config.semantic_memory_availability_decision()[0] is False
    att.write_text("{not-json")
    assert config.semantic_memory_availability_decision()[0] is False

    # 3. Expired attestation rejected
    expired = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    att.write_text(
        json.dumps(
            {
                "trusted_control_vm": True,
                "untrusted_execution_vm_separate_kernel": True,
                "egress_only_via_sentinel": True,
                "no_docker_socket": True,
                "expiresAt": expired,
            }
        )
    )
    assert config.semantic_memory_availability_decision()[0] is False, "expired attestation must be rejected"

    # Restore valid attestation; test weak key, zero/non-numeric budget, invalid URL, telemetry=true
    _valid_prod_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AIAGENT_CONTEXT_ARTIFACT_KEY", "short-weak-key")
    assert config.semantic_memory_availability_decision()[0] is False, "weak encryption key must be rejected"

    _valid_prod_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AIAGENT_RUN_MAX_MICRO_USD", "0")
    assert config.semantic_memory_availability_decision()[0] is False, "zero budget must be rejected"
    monkeypatch.setenv("AIAGENT_RUN_MAX_MICRO_USD", "not-a-number")
    assert config.semantic_memory_availability_decision()[0] is False, "non-numeric budget must be rejected"

    _valid_prod_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AIAGENT_SENTINEL_ENDPOINT", "not-a-url")
    assert config.semantic_memory_availability_decision()[0] is False, "invalid sentinel endpoint must be rejected"

    _valid_prod_env(tmp_path, monkeypatch)
    monkeypatch.setenv("MEM0_TELEMETRY", "true")
    assert config.semantic_memory_availability_decision()[0] is False, "telemetry=true must be rejected"


def test_r5_3_memory_extract_rejects_unverified_source_ref(memory_pg: PgEnv) -> None:
    """R5-3 Negative Test: POST /v1/memory/managed/extract must NOT blindly set trusted_source=True for non-owned source_ref."""
    t_a = admin.provision_tenant(memory_pg.owner)
    client, api_db = _client(memory_pg)
    try:
        rc = client.post(
            "/v1/memory/consents/managed_mem0",
            headers=auth(t_a),
            json={"schemaVersion": "1.0", "basis": "user_explicit"},
        )
        assert rc.status_code in (200, 201), rc.text

        # Unowned / arbitrary source_ref (not a real owned Task in agent.tasks) MUST be treated as untrusted -> 0 saved!
        r = client.post(
            "/v1/memory/managed/extract",
            headers=auth(t_a),
            json={
                "source_ref": "unverified-external-webpage-999",
                "mode": "CONSENTED_AUTOSAVE",
                "facts": [{"key": "pref", "kind": "preference", "value": "spoofed"}],
            },
        )
        assert r.status_code == 200
        assert r.json()["savedCount"] == 0, "unverified source_ref must not be saved as trusted memory"
        assert r.json()["candidates"][0]["rejectedReason"] == "untrusted_source_blocked_from_memory"
    finally:
        client.__exit__(None, None, None)
        api_db.close()


def test_r5_4_goal_crash_reconciliation_unknown_usage_and_failed_run_not_counted(memory_pg: PgEnv) -> None:
    """R5-4: Reconciles terminal runs after SIGKILL (no pending_settlements row), refuses finalizing UNKNOWN usage as 0, and never counts FAILED runs as completed_cycles."""
    t_a = admin.provision_tenant(memory_pg.owner)
    client, api_db = _client(memory_pg)
    relay_db = Database(memory_pg.dsn["relay"])
    rt_db = Database(memory_pg.dsn["runtime"])
    owner_db = Database(memory_pg.owner)
    try:
        # 1. Crash after Run commit (SIGKILL before _settle_bound_persistent_goal -> NO row in pending_settlements!)
        g1 = client.post(
            "/v1/goals",
            headers=auth(t_a),
            json={"objective": "Crash recovery goal", "budget_micro_usd": 2000, "goal_kind": "until_stopped"},
        ).json()
        g1_id = g1["id"]
        fired = [f for f in Scheduler(relay_db).tick() if f.schedule_id == g1_id]
        assert len(fired) == 1
        task1_id = fired[0].task_id
        with rt_db.conn() as c:
            run1_id = str(
                c.execute(
                    "SELECT id::text FROM agent.runs WHERE tenant_id=%s::uuid AND task_id=%s::uuid LIMIT 1",
                    (t_a["tenantId"], task1_id),
                ).fetchone()["id"]
            )
        with owner_db.tx() as c:
            c.execute(
                """
                INSERT INTO agent.cost_usage_records (
                  tenant_id, id, task_id, run_id, usage_key, metering_kind_code, usage_kind, estimated_cost_micro_usd
                ) VALUES (%s::uuid, %s::uuid, %s::uuid, %s::uuid, %s, 'model', 'MEASURED', 420)
                """,
                (t_a["tenantId"], uuid7(), task1_id, run1_id, f"usage:{run1_id}"),
            )
        # Commit terminal SUCCEEDED directly via control.finish_segment, simulating SIGKILL before Goal settlement!
        claim1 = control.claim_run(rt_db, t_a["tenantId"], run1_id, "w-crash", lease_s=60.0)
        assert control.finish_segment(rt_db, claim1, "SUCCEEDED", result_text="done") == "SUCCEEDED"

        # New worker boots and runs reconcile_pending_goal_settlements() -> MUST discover & settle the orphaned terminal run!
        restarted_worker = RuntimeWorker(rt_db, None, worker_id="w-restarted")  # type: ignore[arg-type]
        restarted_worker.reconcile_pending_goal_settlements()

        g1_after = client.get(f"/v1/goals/{g1_id}", headers=auth(t_a)).json()
        assert g1_after["active_task_id"] is None, "reconciliation must clear active_task_id after SIGKILL"
        assert g1_after["spent_micro_usd"] == 420, "reconciliation must settle verified Cost Ledger spend"
        assert g1_after["completed_cycles"] == 1

        # 2. UNKNOWN usage_kind must NOT be finalized as 0 spend!
        with rt_db.tx() as c:
            c.execute(
                "UPDATE agent.persistent_goals SET next_eval_at = now() - interval '1 second' WHERE tenant_id=%s::uuid AND id=%s::uuid",
                (t_a["tenantId"], g1_id),
            )
        f2 = [f for f in Scheduler(relay_db).tick() if f.schedule_id == g1_id]
        assert len(f2) == 1
        with rt_db.conn() as c:
            run2_id = str(
                c.execute(
                    "SELECT id::text FROM agent.runs WHERE tenant_id=%s::uuid AND task_id=%s::uuid LIMIT 1",
                    (t_a["tenantId"], f2[0].task_id),
                ).fetchone()["id"]
            )
        with owner_db.tx() as c:
            c.execute(
                """
                INSERT INTO agent.cost_usage_records (
                  tenant_id, id, task_id, run_id, usage_key, metering_kind_code, usage_kind, estimated_cost_micro_usd
                ) VALUES (%s::uuid, %s::uuid, %s::uuid, %s::uuid, %s, 'model', 'UNKNOWN', NULL)
                """,
                (t_a["tenantId"], uuid7(), f2[0].task_id, run2_id, f"usage:{run2_id}"),
            )
        claim2 = control.claim_run(rt_db, t_a["tenantId"], run2_id, "w-unk", lease_s=60.0)
        assert restarted_worker._finish(claim2, SegmentOutcome("FINAL", text="done")) == "SUCCEEDED"
        g1_unk = client.get(f"/v1/goals/{g1_id}", headers=auth(t_a)).json()
        assert g1_unk["active_task_id"] == f2[0].task_id, "UNKNOWN usage must remain unsettled pending reconciliation"
        assert g1_unk["completed_cycles"] == 1

        # 3. FAILED / CANCELLED run must NOT increment completed_cycles as a successful cycle!
        g3 = client.post(
            "/v1/goals",
            headers=auth(t_a),
            json={"objective": "Failed run test", "budget_micro_usd": 1000, "goal_kind": "until_stopped"},
        ).json()
        g3_id = g3["id"]
        f3 = [f for f in Scheduler(relay_db).tick() if f.schedule_id == g3_id]
        assert len(f3) == 1
        with rt_db.conn() as c:
            run3_id = str(
                c.execute(
                    "SELECT id::text FROM agent.runs WHERE tenant_id=%s::uuid AND task_id=%s::uuid LIMIT 1",
                    (t_a["tenantId"], f3[0].task_id),
                ).fetchone()["id"]
            )
        claim3 = control.claim_run(rt_db, t_a["tenantId"], run3_id, "w-cancel", lease_s=60.0)
        assert restarted_worker._finish(claim3, SegmentOutcome("CANCELLED")) == "CANCELLED"
        g3_after = client.get(f"/v1/goals/{g3_id}", headers=auth(t_a)).json()
        assert g3_after["completed_cycles"] == 0, "cancelled/failed run must not increment completed_cycles"
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        relay_db.close()
        rt_db.close()
        owner_db.close()


@pytest.mark.asyncio
async def test_r5_2_runtime_worker_autonomous_post_task_memory_extraction_via_model_gateway(
    memory_pg: PgEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-2 Test-First: RuntimeWorker.handle() automatically invokes ModelGateway -> ManagedMem0Extractor -> PG on SUCCEEDED task completion without calling helper API."""
    from collections.abc import AsyncIterator
    from types import SimpleNamespace

    from aiagent_core.queue import QueuePort
    from aiagent_core.relay import OutboxRelay

    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_MEMORY_SEMANTIC_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MEMORY_EXTRACTION_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MEMORY_AUTOSAVE_ENABLED", "1")

    t_a = admin.provision_tenant(memory_pg.owner)
    client, api_db = _client(memory_pg)
    rt_db = Database(memory_pg.dsn["runtime"])
    try:
        # Grant canonical consent in agent.memory_consents
        rc = client.post(
            "/v1/memory/consents/managed_mem0",
            headers=auth(t_a),
            json={"schemaVersion": "1.0", "basis": "user_explicit"},
        )
        assert rc.status_code in (200, 201), rc.text

        # Submit a real task via POST /v1/tasks -> enqueues real job in QueuePort
        tr = client.post(
            "/v1/tasks",
            headers=auth(t_a),
            json={"schemaVersion": "1.0", "goal": "普段は大阪の豊中でランチを探しています。"},
        )
        assert tr.status_code in (200, 201, 202), tr.text

        seen_calls: list[dict[str, object]] = []

        class _FakeModelRpc:
            async def stream(
                self, method: str, body: dict[str, object]
            ) -> AsyncIterator[tuple[str, dict[str, object]]]:
                seen_calls.append({"method": method, "body": body})
                payload = json.dumps(
                    {
                        "facts": [
                            {
                                "key": "lunch_area",
                                "kind": "preference",
                                "value": "豊中・大阪",
                                "confidence": 0.95,
                            }
                        ]
                    }
                )
                yield ("result", {"message": {"role": "assistant", "content": payload}})

        class _StubRuntime:
            model = "fake-gateway"
            gw = SimpleNamespace(model=_FakeModelRpc())

            async def run_segment(self, claim: control.Claim, profile: str) -> SegmentOutcome:
                del claim, profile
                return SegmentOutcome("FINAL", text="大阪・豊中エリアのランチを承知しました。")

        relay_db = Database(memory_pg.dsn["relay"])
        try:
            OutboxRelay(relay_db, owner="r5-relay").run_once()
        finally:
            relay_db.close()
        target_task_id = tr.json()["taskId"]
        q = QueuePort(rt_db)
        worker = RuntimeWorker(rt_db, _StubRuntime(), worker_id="w-r5-2")  # type: ignore[arg-type]
        result = ""
        for _ in range(20):
            job = q.dequeue("run", "w-r5-2")
            assert job is not None, "expected real queued run job from POST /v1/tasks"
            res = await worker.handle(job)
            if job.pointer().task_id == target_task_id:
                result = res
                break
        assert result == "SUCCEEDED"

        # ModelGateway MUST have been called automatically on stream='subagent:memory_extract'
        assert len(seen_calls) == 1, "RuntimeWorker must automatically invoke ModelGateway for post-task extraction"
        assert seen_calls[0]["method"] == "model.complete"
        call_body = seen_calls[0]["body"]
        assert isinstance(call_body, dict) and call_body["stream"] == "subagent:memory_extract"

        # Extracted memory MUST be persisted in PG & retrievable via /v1/memory/managed/retrieve (zero helper extract API calls!)
        ret = client.post(
            "/v1/memory/managed/retrieve",
            headers=auth(t_a),
            json={"query": "大阪 豊中 ランチ", "top_k": 5},
        )
        assert ret.status_code == 200
        keys = [item["key"] for item in ret.json()["items"]]
        assert "lunch_area" in keys, f"expected automatically extracted 'lunch_area' in {keys}"

        # Negative test: user WITHOUT canonical consent -> 0 additional ModelGateway extraction calls & 0 saved
        t_b = admin.provision_tenant(memory_pg.owner)
        tr_b = client.post(
            "/v1/tasks",
            headers=auth(t_b),
            json={"schemaVersion": "1.0", "goal": "京都に住んでいます。"},
        )
        assert tr_b.status_code in (200, 201, 202), tr_b.text
        relay_db2 = Database(memory_pg.dsn["relay"])
        try:
            OutboxRelay(relay_db2, owner="r5-relay-b").run_once()
        finally:
            relay_db2.close()
        target_b = tr_b.json()["taskId"]
        res_b = ""
        for _ in range(20):
            job_b = q.dequeue("run", "w-r5-2-b")
            assert job_b is not None
            r_cur = await worker.handle(job_b)
            if job_b.pointer().task_id == target_b:
                res_b = r_cur
                break
        assert res_b == "SUCCEEDED"
        assert len(seen_calls) == 1, "without canonical consent, ModelGateway extraction must NOT be called"
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        rt_db.close()
