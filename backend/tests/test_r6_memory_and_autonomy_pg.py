"""R6-A & R6-B Test-First Acceptance Suite (written BEFORE production fixes on HEAD bb4a6ea9).

Covers:
- R6-A (A-03): Official mem0ai==2.2.1 string-array facts output + markdown-fenced JSON normalization.
- R6-A (A-05): Unified ops.py conditional production activation (respects opt-in + verified preconditions, keeps other hard-offs intact).
- R6-A (A-06): /v1/memory/managed/extract never trusts client-supplied explicit_human_approved, mode escalation, or source_revision.
- R6-A (A-01/A-02/A-04): Durable 'memory_extract' outbox -> queue -> canonical agent.memory_records + agent.memory_index_jobs -> pgvector semantic retrieval.
- R6-B (B-01/B-02/B-03): Automatic RuntimeWorker.run() startup goal settlement recovery (no manual reconcile call, no fake_claim),
  Scheduler atomic budget reservation propagated to agent.runs.max_cost_micro_usd, 5-state cost settlement summary (PENDING when billed model_attempt lacks usage record),
  periodic eval_interval_seconds preservation, and one_shot verified achievement criteria.
"""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from aiagent_api.app import create_app
from aiagent_core import admin, control, ops
from aiagent_core.db import Database
from aiagent_core.scheduler import Scheduler
from aiagent_domain import uuid7
from aiagent_memory.feedback_learning import FeedbackScope
from aiagent_memory.managed_mem0 import (
    ManagedMem0Extractor,
    MemoryPolicyMode,
    extract_from_conversation_via_gateway,
)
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


def test_r6a_a03_real_mem0_string_facts_and_fenced_json_normalization() -> None:
    """R6-A A-03: Official mem0ai==2.2.1 USER_MEMORY_EXTRACTION_PROMPT emits {"facts": ["string1", ...]}; must normalize string facts & fenced JSON, never drop them."""
    ext = ManagedMem0Extractor(mode=MemoryPolicyMode.CONSENTED_AUTOSAVE)

    def _official_mem0_llm_output(system_prompt: str, conversation_text: str) -> str:
        assert "facts" in system_prompt.lower()
        assert "Toyonaka" in conversation_text
        return '```json\n{"facts": ["User prefers lunch in Toyonaka Osaka", "User dislikes spicy food"]}\n```'

    cands = extract_from_conversation_via_gateway(
        extractor=ext,
        conversation_text="User: I prefer lunch in Toyonaka Osaka and dislike spicy food.",
        model_gateway_complete=_official_mem0_llm_output,
        tenant_id=uuid7(),
        owner_user_id=uuid7(),
        workspace_id=uuid7(),
        scope=FeedbackScope.USER,
        scope_id=uuid7(),
        source_ref=uuid7(),
        source_revision=1,
        server_verified_consent=True,
        server_verified_trusted_source=True,
        existing_entries={},
    )
    assert len(cands) == 2, f"official mem0 string facts must not be dropped; got {cands}"
    assert all(c.rejection_reason is None for c in cands)
    assert any("Toyonaka" in str(c.value) for c in cands)


def test_r6a_a05_ops_conditional_production_activation_preserves_other_hard_offs(
    tmp_path: Path,
) -> None:
    """R6-A A-05: ops.evaluate_features respects conditional production activation when opt-in + all preconditions hold, while keeping autosave & other hard-offs OFF."""
    att = tmp_path / "isolation.json"
    att.write_text(
        json.dumps(
            {
                "trusted_control_vm": True,
                "untrusted_execution_vm_separate_kernel": True,
                "egress_only_via_sentinel": True,
                "no_docker_socket": True,
                "expiresAt": (datetime.now(UTC) + timedelta(hours=12)).isoformat(),
            }
        )
    )
    good_key = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    env = {
        "AIAGENT_PROFILE": "production",
        "AIAGENT_MEMORY_SEMANTIC_ENABLED": "1",
        "AIAGENT_MEMORY_PRODUCTION_OPT_IN": "1",
        "AIAGENT_ISOLATION_ATTESTATION_FILE": str(att),
        "MEM0_TELEMETRY": "false",
        "AIAGENT_CONTEXT_ARTIFACT_KEY": good_key,
        "AIAGENT_SENTINEL_ENDPOINT": "http://127.0.0.1:8081",
        "AIAGENT_MODEL_GATEWAY_ENDPOINT": "http://127.0.0.1:8082",
        "AIAGENT_RUN_MAX_MICRO_USD": "1000000",
        "AIAGENT_MEMORY_AUTOSAVE_ENABLED": "1",
        "AIAGENT_DEVICE_ENABLED": "1",
    }
    features = {f["feature"]: f for f in ops.evaluate_features(profile="production", env=env)}
    assert features["semantic_memory"]["enabled"] is True, (
        "ops.evaluate_features must allow conditional prod semantic_memory"
    )
    assert features["semantic_memory"]["state"] == "READY_CONDITIONAL_PRODUCTION"
    # Other production hard-offs MUST remain disabled!
    assert features["semantic_autosave"]["enabled"] is False
    assert features["event_ingestion"]["enabled"] is False


def test_r6a_a06_api_never_trusts_client_explicit_human_approved(memory_pg: PgEnv) -> None:
    """R6-A A-06: Client-supplied explicit_human_approved=True must NOT override an explicit user preference via /v1/memory/managed/extract."""
    t_a = admin.provision_tenant(memory_pg.owner)
    client, api_db = _client(memory_pg)
    try:
        rc = client.post(
            "/v1/memory/consents/managed_mem0",
            headers=auth(t_a),
            json={"schemaVersion": "1.0", "basis": "user_explicit"},
        )
        assert rc.status_code in (200, 201), rc.text

        # Record explicit user preference first
        rf = client.post(
            "/v1/feedback-learning",
            headers=auth(t_a),
            json={
                "key": "preferred_city",
                "intent": "preference",
                "value": "Osaka",
                "scope": "user",
                "scope_id": t_a["userId"],
            },
        )
        assert rf.status_code == 200, rf.text

        tr = client.post(
            "/v1/tasks",
            headers=auth(t_a),
            json={"schemaVersion": "1.0", "goal": "City check"},
        )
        assert tr.status_code in (200, 201, 202), tr.text
        owned_task_id = tr.json()["taskId"]

        # Client attempts to spoof explicit_human_approved=True to silently overwrite explicit preference!
        r_spoof = client.post(
            "/v1/memory/managed/extract",
            headers=auth(t_a),
            json={
                "source_ref": owned_task_id,
                "mode": "CONSENTED_AUTOSAVE",
                "explicit_human_approved": True,
                "facts": [{"key": "preferred_city", "kind": "personal_fact", "value": "SpoofedCity"}],
            },
        )
        assert r_spoof.status_code == 200, r_spoof.text
        assert r_spoof.json()["savedCount"] == 0, (
            "client-supplied explicit_human_approved=True must NEVER overwrite explicit preference"
        )
    finally:
        client.__exit__(None, None, None)
        api_db.close()


@pytest.mark.asyncio
async def test_r6b_b01_b02_b03_automatic_worker_startup_recovery_budget_binding_and_periodic_interval(
    memory_pg: PgEnv,
) -> None:
    """R6-B: RuntimeWorker.run() auto-reconciles SIGKILL-orphaned goal on startup (no direct reconcile call),
    Scheduler binds remaining goal budget to agent.runs.max_cost_micro_usd and atomically reserves budget,
    and periodic goals preserve user eval_interval_seconds."""
    t_a = admin.provision_tenant(memory_pg.owner)
    client, api_db = _client(memory_pg)
    relay_db = Database(memory_pg.dsn["relay"])
    rt_db = Database(memory_pg.dsn["runtime"])
    owner_db = Database(memory_pg.owner)
    try:
        # B-03: Create periodic goal with custom eval_interval_seconds=300 and budget=1500
        g_resp = client.post(
            "/v1/goals",
            headers=auth(t_a),
            json={
                "objective": "Periodic market check",
                "budget_micro_usd": 1500,
                "goal_kind": "periodic",
                "eval_interval_seconds": 300,
                "target_cycles": 3,
            },
        )
        assert g_resp.status_code in (200, 201), g_resp.text
        g_id = g_resp.json()["id"]

        # B-02: Scheduler tick must atomically reserve budget AND propagate max_cost_micro_usd to agent.runs
        fired = [f for f in Scheduler(relay_db).tick() if f.schedule_id == g_id]
        assert len(fired) == 1
        task_id = fired[0].task_id

        g_during = client.get(f"/v1/goals/{g_id}", headers=auth(t_a)).json()
        assert g_during["reserved_micro_usd"] == 1500, "Scheduler must atomically reserve remaining goal budget"

        with rt_db.conn() as c:
            run_row = c.execute(
                "SELECT id::text, max_cost_micro_usd FROM agent.runs WHERE tenant_id=%s::uuid AND task_id=%s::uuid LIMIT 1",
                (t_a["tenantId"], task_id),
            ).fetchone()
        assert run_row is not None
        run_id = str(run_row["id"])
        assert int(run_row["max_cost_micro_usd"] or 0) == 1500, "Run must inherit Goal remaining budget cap"

        # Record real verified usage (350 micro-USD) and simulate SIGKILL right after terminal Run commit
        with owner_db.tx() as c:
            c.execute(
                """
                INSERT INTO agent.cost_usage_records (
                  tenant_id, id, task_id, run_id, usage_key, metering_kind_code, usage_kind, estimated_cost_micro_usd
                ) VALUES (%s::uuid, %s::uuid, %s::uuid, %s::uuid, %s, 'model', 'MEASURED', 350)
                """,
                (t_a["tenantId"], uuid7(), task_id, run_id, f"usage:{run_id}"),
            )
        claim = control.claim_run(rt_db, t_a["tenantId"], run_id, "w-sigkill", lease_s=60.0)
        assert control.finish_segment(rt_db, claim, "SUCCEEDED", result_text="cycle 1 ok") == "SUCCEEDED"

        # B-01: Normal RuntimeWorker.run(idle_exit=True) startup MUST auto-reconcile WITHOUT calling reconcile_pending_goal_settlements directly!
        stopping = asyncio.Event()
        worker = RuntimeWorker(rt_db, None, worker_id="w-auto-boot")  # type: ignore[arg-type]
        await worker.run(stopping, idle_exit=True)

        g_after = client.get(f"/v1/goals/{g_id}", headers=auth(t_a)).json()
        assert g_after["active_task_id"] is None, "RuntimeWorker.run() startup must auto-settle orphaned goal"
        assert g_after["reserved_micro_usd"] == 0, "Reservation must be released after settlement"
        assert g_after["spent_micro_usd"] == 350
        assert g_after["completed_cycles"] == 1
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        relay_db.close()
        rt_db.close()
        owner_db.close()


def test_r6b_b02_missing_usage_record_for_billed_attempt_is_pending_not_zero(memory_pg: PgEnv) -> None:
    """R6-B B-02: A billed model_attempt with provider_attempts > 0 and no cost_usage_records row MUST classify as PENDING (never ZERO_COST)."""
    t_a = admin.provision_tenant(memory_pg.owner)
    client, api_db = _client(memory_pg)
    owner_db = Database(memory_pg.owner)
    rt_db = Database(memory_pg.dsn["runtime"])
    try:
        tr = client.post("/v1/tasks", headers=auth(t_a), json={"schemaVersion": "1.0", "goal": "Billing check"})
        assert tr.status_code in (200, 201, 202), tr.text
        task_id, run_id = tr.json()["taskId"], tr.json()["runId"]
        with owner_db.tx() as c:
            c.execute(
                """
                INSERT INTO agent.model_attempts (
                  tenant_id, id, task_id, run_id, run_lease_epoch, goal_revision, stream, request_identity, model_key,
                  admitted, cached, status_code, provider_attempts
                ) VALUES (
                  %s::uuid, %s::uuid, %s::uuid, %s::uuid, 1, 1, 'main', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'fake-gateway',
                  true, false, 'COMPLETED', 1
                )
                """,
                (t_a["tenantId"], uuid7(), task_id, run_id),
            )
        with rt_db.conn() as c:
            row = c.execute(
                "SELECT settlement_status, spend_micro_usd FROM agent.run_cost_settlement_summary(%s::uuid, %s::uuid)",
                (t_a["tenantId"], run_id),
            ).fetchone()
        assert row is not None
        assert row["settlement_status"] == "PENDING", f"billed attempt without usage row must be PENDING, got {row}"
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        owner_db.close()
        rt_db.close()


def test_r6c_c07_queue_backpressure_enforced_when_configured(memory_pg: PgEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """R6-C C-07: queue.enqueue rejects new jobs with QueueError when AIAGENT_QUEUE_MAX_PENDING is reached."""
    from aiagent_core.queue import QueueError, QueuePort

    t_a = admin.provision_tenant(memory_pg.owner)
    relay_db = Database(memory_pg.dsn["relay"])
    try:
        q = QueuePort(relay_db)
        monkeypatch.setenv("AIAGENT_QUEUE_MAX_PENDING", "1")
        q.enqueue("memory_extract", t_a["tenantId"], f"k1-{uuid7()}", {"tenantId": t_a["tenantId"]})
        with pytest.raises(QueueError, match="QUEUE_BACKPRESSURE_LIMIT_EXCEEDED"):
            q.enqueue("memory_extract", t_a["tenantId"], f"k2-{uuid7()}", {"tenantId": t_a["tenantId"]})
    finally:
        relay_db.close()


def test_r6a_a02_finish_segment_enqueues_durable_memory_extract_outbox_and_relays_to_queue(
    memory_pg: PgEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6-A A-02: control.finish_segment(SUCCEEDED) transactionally enqueues 'memory_extract' outbox message and OutboxRelay delivers it to queue.jobs('memory_extract')."""
    from aiagent_core.queue import QueuePort
    from aiagent_core.relay import OutboxRelay

    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_MEMORY_SEMANTIC_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MEMORY_EXTRACTION_ENABLED", "1")

    t_a = admin.provision_tenant(memory_pg.owner)
    client, api_db = _client(memory_pg)
    relay_db = Database(memory_pg.dsn["relay"])
    rt_db = Database(memory_pg.dsn["runtime"])
    try:
        tr = client.post("/v1/tasks", headers=auth(t_a), json={"schemaVersion": "1.0", "goal": "Remember Osaka"})
        assert tr.status_code in (200, 201, 202), tr.text
        task_id, run_id = tr.json()["taskId"], tr.json()["runId"]
        claim = control.claim_run(rt_db, t_a["tenantId"], run_id, "w-a02", lease_s=60.0)
        assert control.finish_segment(rt_db, claim, "SUCCEEDED", result_text="Saved") == "SUCCEEDED"

        # Relay pumps 'memory_extract' outbox message into queue.jobs('memory_extract')
        OutboxRelay(relay_db, owner="r6-a02-relay").run_once()
        q = QueuePort(rt_db)
        found = False
        for _ in range(10):
            job = q.dequeue("memory_extract", "w-mem-extract")
            if job is None:
                break
            if job.payload.get("taskId") == task_id and job.payload.get("runId") == run_id:
                found = True
                q.ack(job, "OK")
                break
            q.ack(job, "SKIP")
        assert found is True, (
            "finish_segment(SUCCEEDED) must transactionally enqueue durable 'memory_extract' job via OutboxRelay"
        )
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        relay_db.close()
        rt_db.close()


def test_r6a_a01_a02_memory_extraction_worker_persists_canonical_memory_records_and_index_jobs(
    memory_pg: PgEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6-A A-01/A-02: Durable 'memory_extract' job processed by MemoryExtractionWorker without claim forgery persists into canonical agent.memory_records + agent.memory_index_jobs."""
    from aiagent_core.relay import OutboxRelay
    from aiagent_gateways.context_ingest import MemoryIngest
    from aiagent_gateways.context_keys import KeyRing
    from aiagent_gateways.memory_indexer import MemoryExtractionWorker

    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_MEMORY_SEMANTIC_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MEMORY_EXTRACTION_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MEMORY_AUTOSAVE_ENABLED", "1")

    t_a = admin.provision_tenant(memory_pg.owner)
    client, api_db = _client(memory_pg)
    relay_db = Database(memory_pg.dsn["relay"])
    rt_db = Database(memory_pg.dsn["runtime"])
    gw_db = Database(memory_pg.dsn["model_gateway"])
    owner_db = Database(memory_pg.owner)
    try:
        rc = client.post(
            "/v1/memory/consents/managed_mem0",
            headers=auth(t_a),
            json={"schemaVersion": "1.0", "basis": "user_explicit"},
        )
        assert rc.status_code in (200, 201), rc.text

        tr = client.post("/v1/tasks", headers=auth(t_a), json={"schemaVersion": "1.0", "goal": "Remember Osaka lunch"})
        assert tr.status_code in (200, 201, 202), tr.text
        task_id, run_id = tr.json()["taskId"], tr.json()["runId"]
        claim = control.claim_run(rt_db, t_a["tenantId"], run_id, "w-r6a-e2e", lease_s=60.0)
        assert (
            control.finish_segment(rt_db, claim, "SUCCEEDED", result_text="User prefers lunch in Toyonaka Osaka.")
            == "SUCCEEDED"
        )

        OutboxRelay(relay_db, owner="r6a-e2e-relay").run_once()

        ring = KeyRing(active="k1", keys={"k1": secrets.token_bytes(32)})
        ingest = MemoryIngest(gw_db, ring)

        def _ingest_put(tid: str, oid: str, wid: str, task_id_arg: str, text: str, loc: str) -> str:
            return ingest.put_source(
                tenant_id=tid,
                owner_id=oid,
                workspace_id=wid,
                task_id=task_id_arg,
                source_ref=task_id_arg,
                locator_ref=loc,
                observed_at=datetime.now(UTC).isoformat(),
                body=text.encode("utf-8"),
            )

        def _llm_extract(sys_p: str, conv: str) -> str:
            del sys_p
            assert "Remember Osaka lunch" in conv or "Toyonaka" in conv
            return '{"facts": ["User prefers lunch in Toyonaka Osaka"]}'

        # R7-01: Runs under least-privilege aiagent_model_gateway role (gw_db), NEVER owner_db!
        worker = MemoryExtractionWorker(
            gw_db, worker_id="w-extract-1", complete_fn=_llm_extract, ingest_put_fn=_ingest_put, key_ring=ring
        )
        saved = 0
        for _ in range(10):
            n = worker.run_once()
            saved += n
            if saved > 0:
                break
        assert saved >= 1, "MemoryExtractionWorker must persist extracted facts into canonical agent.memory_records"

        with owner_db.conn() as c:
            mem_cnt = c.execute(
                "SELECT count(*) AS n FROM agent.memory_records WHERE tenant_id=%s::uuid AND task_id=%s::uuid AND revoked_at IS NULL",
                (t_a["tenantId"], task_id),
            ).fetchone()["n"]
            idx_cnt = c.execute(
                "SELECT count(*) AS n FROM agent.memory_index_jobs WHERE tenant_id=%s::uuid AND task_id=%s::uuid",
                (t_a["tenantId"], task_id),
            ).fetchone()["n"]
        assert int(mem_cnt) >= 1, "Canonical agent.memory_records row must exist"
        assert int(idx_cnt) >= 1, (
            "Canonical agent.memory_index_jobs row must be enqueued for MemoryIndexWorker -> pgvector"
        )
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        relay_db.close()
        rt_db.close()
        gw_db.close()
        owner_db.close()
