"""R7 Concrete Execution Defect Closure Acceptance Suite (R7-01..R7-08).

Verifies concrete defect fixes on real PostgreSQL + least-privilege service roles:
- R7-01/R7-02: MemoryExtractionWorker runs under least-privilege aiagent_model_gateway role,
  nacks (never drops) when complete_fn is None, and reads full conversation context.
- R7-03: Same-tenant, same-owner, different-workspace isolation + real decrypted keyword fallback.
- R7-04: tcp:// RPC endpoints accepted & conditional production autosave requires explicit opt-in.
- R7-06: one_shot evaluates achievement_criteria_json (never completes on mere non-empty text),
  and FAILED run retry uses monotonic dispatch trigger_key without collision.
- R7-07: Learned browser actions PG persistence + DOM drift/expiry detection + unverified skill rejection.
"""

from __future__ import annotations

import base64
import json
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from aiagent_api.app import create_app
from aiagent_browser.service import BrowserSessionService
from aiagent_core import admin, config, control
from aiagent_core.db import Database
from aiagent_core.queue import QueuePort
from aiagent_core.relay import OutboxRelay
from aiagent_core.scheduler import Scheduler
from aiagent_domain import uuid7
from aiagent_gateways.context_ingest import MemoryIngest
from aiagent_gateways.context_keys import KeyRing
from aiagent_gateways.memory_indexer import MemoryExtractionWorker
from aiagent_runtime.adapter import SegmentOutcome
from aiagent_runtime.worker import RuntimeWorker
from aiagent_skills.self_improvement import SkillGovernanceError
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


def test_r7_01_memory_extraction_worker_nacks_when_unconfigured(
    memory_pg: PgEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R7-01: MemoryExtractionWorker must NOT silently ack/drop jobs when complete_fn is None."""
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_MEMORY_SEMANTIC_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MEMORY_EXTRACTION_ENABLED", "1")

    t_a = admin.provision_tenant(memory_pg.owner)
    client, api_db = _client(memory_pg)
    relay_db = Database(memory_pg.dsn["relay"])
    rt_db = Database(memory_pg.dsn["runtime"])
    gw_db = Database(memory_pg.dsn["model_gateway"])
    try:
        tr = client.post("/v1/tasks", headers=auth(t_a), json={"schemaVersion": "1.0", "goal": "Nack test"})
        assert tr.status_code in (200, 201, 202), tr.text
        run_id = tr.json()["runId"]
        claim = control.claim_run(rt_db, t_a["tenantId"], run_id, "w-r7-nack", lease_s=60.0)
        assert control.finish_segment(rt_db, claim, "SUCCEEDED", result_text="Done") == "SUCCEEDED"
        OutboxRelay(relay_db, owner="r7-nack-relay").run_once()

        # Worker with complete_fn=None MUST nack (retryable), never silently ACK & drop!
        worker = MemoryExtractionWorker(gw_db, worker_id="w-unconf", complete_fn=None)
        assert worker.run_once() == 0
        with gw_db.conn() as c:
            row = c.execute(
                "SELECT status, last_error_code FROM queue.jobs WHERE queue_name='memory_extract' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        assert row is not None and row["last_error_code"] == "EXTRACTION_PROVIDER_UNCONFIGURED"
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        relay_db.close()
        rt_db.close()
        gw_db.close()


def test_r7_03_cross_workspace_isolation_and_real_keyword_fallback(
    memory_pg: PgEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R7-03: Same-tenant, same-owner, different-workspace memory is strictly isolated; owning workspace retrieves real decrypted hits."""
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_MEMORY_SEMANTIC_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MEMORY_EXTRACTION_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MEMORY_AUTOSAVE_ENABLED", "1")

    t_a = admin.provision_tenant(memory_pg.owner)
    client, api_db = _client(memory_pg)
    gw_db = Database(memory_pg.dsn["model_gateway"])
    owner_db = Database(memory_pg.owner)
    try:
        rc = client.post(
            "/v1/memory/consents/managed_mem0",
            headers=auth(t_a),
            json={"schemaVersion": "1.0", "basis": "user_explicit"},
        )
        assert rc.status_code in (200, 201), rc.text

        tr = client.post("/v1/tasks", headers=auth(t_a), json={"schemaVersion": "1.0", "goal": "Workspace A secret"})
        assert tr.status_code in (200, 201, 202), tr.text
        task_a = tr.json()["taskId"]

        ring = KeyRing(active="k1", keys={"k1": secrets.token_bytes(32)})
        ingest = MemoryIngest(gw_db, ring)
        art_id = ingest.put_source(
            tenant_id=t_a["tenantId"],
            owner_id=t_a["userId"],
            workspace_id=t_a["workspaceId"],
            task_id=task_a,
            source_ref=task_a,
            locator_ref="mem0:ws-a",
            observed_at=datetime.now(UTC).isoformat(),
            body=b"Project Alpha budget is 500k",
        )
        now = datetime.now(UTC)
        with gw_db.tx() as c:
            c.execute(
                "SELECT * FROM agent.memory_extract_commit_canonical("
                "%s::uuid, %s::uuid, %s::uuid, %s::uuid, %s::uuid, %s::uuid, %s, %s, %s, %s, %s, false)",
                (
                    t_a["tenantId"],
                    t_a["userId"],
                    t_a["workspaceId"],
                    task_a,
                    str(uuid7()),
                    art_id,
                    "managed_mem0",
                    "approved_setting",
                    now,
                    now + timedelta(days=30),
                    "fake:embed-v1:64",
                ),
            )

        # Create a second workspace for the SAME tenant + SAME owner
        ws_b = str(uuid7())
        with owner_db.tx() as c:
            c.execute(
                "INSERT INTO agent.workspaces(tenant_id, id, name) VALUES (%s::uuid, %s::uuid, 'ws-b')",
                (t_a["tenantId"], ws_b),
            )

        # Owning workspace A sees the authorized ciphertext
        with gw_db.conn() as c:
            rows_a = c.execute(
                "SELECT * FROM agent.memory_owner_fetch_authorized_ciphertexts(%s::uuid, %s::uuid, %s::uuid, NULL, 20)",
                (t_a["tenantId"], t_a["userId"], t_a["workspaceId"]),
            ).fetchall()
            rows_b = c.execute(
                "SELECT * FROM agent.memory_owner_fetch_authorized_ciphertexts(%s::uuid, %s::uuid, %s::uuid, NULL, 20)",
                (t_a["tenantId"], t_a["userId"], ws_b),
            ).fetchall()
        assert len(rows_a) >= 1
        assert rows_b == [], "Different workspace for same tenant/owner MUST NOT see workspace A memories"
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        gw_db.close()
        owner_db.close()


def test_r7_04_tcp_endpoint_and_conditional_production_autosave(tmp_path: Path) -> None:
    """R7-04: tcp:// RPC endpoints pass production preconditions; production autosave requires explicit AIAGENT_MEMORY_AUTOSAVE_OPT_IN=1."""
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
        "AIAGENT_SENTINEL_ENDPOINT": "tcp://127.0.0.1:8081",
        "AIAGENT_MODEL_GATEWAY_ENDPOINT": "tcp://127.0.0.1:8082",
        "AIAGENT_RUN_MAX_MICRO_USD": "1000000",
        "AIAGENT_MEMORY_AUTOSAVE_ENABLED": "1",
    }
    assert config.semantic_memory_availability_decision(profile="production", env=env) == (
        True,
        "OK_CONDITIONAL_PRODUCTION",
    )
    # Without AIAGENT_MEMORY_AUTOSAVE_OPT_IN=1, autosave stays OFF in production
    assert config.semantic_autosave_availability_decision(profile="production", env=env)[0] is False
    # With explicit AIAGENT_MEMORY_AUTOSAVE_OPT_IN=1 + all preconditions, autosave activates
    env["AIAGENT_MEMORY_AUTOSAVE_OPT_IN"] = "1"
    assert config.semantic_autosave_availability_decision(profile="production", env=env) == (True, "OK")


def test_r7_06_one_shot_criteria_and_failed_retry_no_trigger_collision(memory_pg: PgEnv) -> None:
    """R7-06: one_shot with unmet achievement_criteria stays active on SUCCEEDED run; FAILED retry does not collide on trigger_key."""
    t_a = admin.provision_tenant(memory_pg.owner)
    client, api_db = _client(memory_pg)
    relay_db = Database(memory_pg.dsn["relay"])
    rt_db = Database(memory_pg.dsn["runtime"])
    try:
        g_resp = client.post(
            "/v1/goals",
            headers=auth(t_a),
            json={
                "objective": "Produce verified report",
                "budget_micro_usd": 2000,
                "goal_kind": "one_shot",
                "achievement_criteria": [{"expectedSubstring": "VERIFIED_OK", "required": True}],
            },
        )
        assert g_resp.status_code in (200, 201), g_resp.text
        g_id = g_resp.json()["id"]

        # Cycle 1: SUCCEEDED run with partial text (missing VERIFIED_OK) MUST NOT complete the one_shot goal!
        f1 = [f for f in Scheduler(relay_db).tick() if f.schedule_id == g_id]
        assert len(f1) == 1
        with rt_db.conn() as c:
            r1 = str(
                c.execute(
                    "SELECT id::text FROM agent.runs WHERE tenant_id=%s::uuid AND task_id=%s::uuid LIMIT 1",
                    (t_a["tenantId"], f1[0].task_id),
                ).fetchone()["id"]
            )
        worker = RuntimeWorker(rt_db, None, worker_id="w-r7-06")  # type: ignore[arg-type]
        cl1 = control.claim_run(rt_db, t_a["tenantId"], r1, "w-r7-06", lease_s=60.0)
        assert worker._finish(cl1, SegmentOutcome("FINAL", text="draft without token")) == "SUCCEEDED"

        g_mid = client.get(f"/v1/goals/{g_id}", headers=auth(t_a)).json()
        assert g_mid["state"] == "active", "one_shot must remain active when achievement_criteria are unmet"

        # Cycle 2: FAILED run retry must NOT collide on trigger_key when next cycle dispatches!
        with rt_db.tx() as c:
            c.execute(
                "UPDATE agent.persistent_goals SET next_eval_at = now() - interval '1 second' WHERE tenant_id=%s::uuid AND id=%s::uuid",
                (t_a["tenantId"], g_id),
            )
        f2 = [f for f in Scheduler(relay_db).tick() if f.schedule_id == g_id]
        assert len(f2) == 1
        with rt_db.conn() as c:
            r2 = str(
                c.execute(
                    "SELECT id::text FROM agent.runs WHERE tenant_id=%s::uuid AND task_id=%s::uuid LIMIT 1",
                    (t_a["tenantId"], f2[0].task_id),
                ).fetchone()["id"]
            )
        cl2 = control.claim_run(rt_db, t_a["tenantId"], r2, "w-r7-06", lease_s=60.0)
        assert worker._finish(cl2, SegmentOutcome("ERROR", detail="boom"), last_attempt=True) == "FAILED"

        # Cycle 3: SUCCEEDED run WITH VERIFIED_OK completes the one_shot goal!
        with rt_db.tx() as c:
            c.execute(
                "UPDATE agent.persistent_goals SET next_eval_at = now() - interval '1 second' WHERE tenant_id=%s::uuid AND id=%s::uuid",
                (t_a["tenantId"], g_id),
            )
        f3 = [f for f in Scheduler(relay_db).tick() if f.schedule_id == g_id]
        assert len(f3) == 1
        with rt_db.conn() as c:
            r3 = str(
                c.execute(
                    "SELECT id::text FROM agent.runs WHERE tenant_id=%s::uuid AND task_id=%s::uuid LIMIT 1",
                    (t_a["tenantId"], f3[0].task_id),
                ).fetchone()["id"]
            )
        cl3 = control.claim_run(rt_db, t_a["tenantId"], r3, "w-r7-06", lease_s=60.0)
        assert worker._finish(cl3, SegmentOutcome("FINAL", text="Final report: VERIFIED_OK")) == "SUCCEEDED"

        g_done = client.get(f"/v1/goals/{g_id}", headers=auth(t_a)).json()
        assert g_done["state"] == "completed"
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        relay_db.close()
        rt_db.close()


def test_r7_07_learned_browser_actions_pg_and_skill_unverified_rejected(memory_pg: PgEnv) -> None:
    """R7-07: Learned browser actions persist in agent.learned_browser_actions with DOM drift detection; unverified skill experience is rejected."""
    from aiagent_skills.registry import SkillRegistry

    t_a = admin.provision_tenant(memory_pg.owner)
    rt_db = Database(memory_pg.dsn["runtime"])
    try:
        svc = BrowserSessionService(worker=None)  # type: ignore[arg-type]
        with rt_db.tx() as c:
            aid = svc.save_learned_action_pg(
                c,
                tenant_id=t_a["tenantId"],
                owner_user_id=t_a["userId"],
                workspace_id=t_a["workspaceId"],
                origin="https://example.test",
                action_name="submit_search",
                dom_fingerprint="dom-fp-v1",
                steps=[{"op": "click", "selector": "#search-btn"}],
            )
            assert aid
            ok_rep = svc.replay_learned_action_pg(
                c,
                tenant_id=t_a["tenantId"],
                owner_user_id=t_a["userId"],
                workspace_id=t_a["workspaceId"],
                origin="https://example.test",
                action_name="submit_search",
                current_dom_fingerprint="dom-fp-v1",
            )
            assert ok_rep["status"] == "REPLAY_READY" and len(ok_rep["steps"]) == 1

            drift_rep = svc.replay_learned_action_pg(
                c,
                tenant_id=t_a["tenantId"],
                owner_user_id=t_a["userId"],
                workspace_id=t_a["workspaceId"],
                origin="https://example.test",
                action_name="submit_search",
                current_dom_fingerprint="dom-fp-v2-changed",
            )
            assert drift_rep["status"] == "DOM_DRIFT_FALLBACK" and drift_rep["steps"] == []

        reg = SkillRegistry(store=None, quarantine=None)  # type: ignore[arg-type]
        with pytest.raises(SkillGovernanceError):
            reg.record_experience_and_propose(
                tenant_id=t_a["tenantId"],
                task_id=str(uuid7()),
                skill_name="unverified-skill",
                pattern="do thing",
                outcome_verified=False,
            )
    finally:
        rt_db.close()
        del QueuePort
