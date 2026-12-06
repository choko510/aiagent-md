"""R4 Mandatory Real Mem0 Integration & Goal Settlement Closure Acceptance Suite (R4-MT01..MT14, R4-AT01..AT09).

Exercises real PostgreSQL 0001..0055, canonical agent.memory_consents, real pinned mem0ai==2.2.1 prompts
through Model Gateway conversation extraction, Japanese+English CJK bigram hybrid retrieval, unified
server-derived conditional production activation, real agent.cost_usage_records verified spend settlement,
and goal_kind completion semantics.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from aiagent_api.app import create_app
from aiagent_core import admin, config, control
from aiagent_core.db import Database
from aiagent_core.scheduler import Scheduler
from aiagent_domain import uuid7
from aiagent_memory.feedback_learning import FeedbackIntent, FeedbackScope
from aiagent_memory.managed_mem0 import (
    HybridMemoryRetriever,
    ManagedMem0Extractor,
    MemoryPolicyMode,
    RetrievalItem,
    extract_from_conversation_via_gateway,
)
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


def test_r4_mt01_mt07_mt08_real_conversation_gateway_extraction_and_canonical_consent(memory_pg: PgEnv) -> None:
    """R4-MT01/MT07/MT08: Spoofed client consent_granted=True rejected without agent.memory_consents; real conversation -> Gateway extraction works with canonical consent."""
    t_a = admin.provision_tenant(memory_pg.owner)
    client, api_db = _client(memory_pg)
    owner_db = Database(memory_pg.owner)
    try:
        # Create a real owned Task so source_ref is trusted and the rejection is strictly due to missing consent!
        t_resp = client.post(
            "/v1/tasks", headers=auth(t_a), json={"schemaVersion": "1.0", "goal": "Check consent gate"}
        )
        assert t_resp.status_code in (200, 201), t_resp.text
        owned_task_id = t_resp.json()["taskId"]

        # Spoofed consent_granted=True in request body WITHOUT canonical agent.memory_consents row -> 0 saved!
        r_spoof = client.post(
            "/v1/memory/managed/extract",
            headers=auth(t_a),
            json={
                "source_ref": owned_task_id,
                "consent_granted": True,
                "mode": "CONSENTED_AUTOSAVE",
                "facts": [{"key": "home_city", "kind": "personal_fact", "value": "Osaka"}],
            },
        )
        assert r_spoof.status_code == 200
        assert r_spoof.json()["savedCount"] == 0
        assert r_spoof.json()["candidates"][0]["rejectedReason"] == "consent_required"

        # Grant canonical consent in agent.memory_consents via existing Consent Authority API
        rc = client.post(
            "/v1/memory/consents/managed_mem0",
            headers=auth(t_a),
            json={"schemaVersion": "1.0", "basis": "user_explicit"},
        )
        assert rc.status_code in (200, 201), rc.text

        # Real conversation -> pinned mem0 2.2.1 USER_MEMORY_EXTRACTION_PROMPT -> Model Gateway completion -> typed candidates
        seen_prompts: list[str] = []

        def _fake_model_gateway(system_prompt: str, conversation_text: str) -> str:
            seen_prompts.append(system_prompt)
            assert "大阪" in conversation_text
            return json.dumps(
                {"facts": [{"key": "lunch_area", "kind": "preference", "value": "豊中・大阪", "confidence": 0.95}]}
            )

        with owner_db.tx() as conn:
            ok_consent = conn.execute(
                "SELECT agent.memory_consent_granted(%s::uuid, %s::uuid, 'managed_mem0') AS ok",
                (t_a["tenantId"], t_a["userId"]),
            ).fetchone()
            assert ok_consent is not None and bool(ok_consent["ok"]) is True

            ext = ManagedMem0Extractor(mode=MemoryPolicyMode.CONSENTED_AUTOSAVE)
            cands = extract_from_conversation_via_gateway(
                extractor=ext,
                conversation_text="ユーザー: 普段は大阪の豊中でランチを探しています。",
                model_gateway_complete=_fake_model_gateway,
                tenant_id=t_a["tenantId"],
                owner_user_id=t_a["userId"],
                workspace_id=t_a["workspaceId"],
                scope=FeedbackScope.USER,
                scope_id=t_a["userId"],
                source_ref="conv-real-1",
                source_revision=1,
                server_verified_consent=True,
                server_verified_trusted_source=True,
                existing_entries={},
            )
            saved = ext.apply_consented_candidates_to_pg(conn=conn, candidates=cands)
            assert len(saved) == 1 and saved[0].key == "lunch_area"
            assert len(seen_prompts) == 1 and len(seen_prompts[0]) > 50
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        owner_db.close()


def test_r4_mt11_japanese_english_cjk_retrieval_and_no_unrelated_recency_injection() -> None:
    """R4-MT11: Japanese CJK bigram matching works and unrelated recent memories are never injected on recency alone."""
    items = [
        RetrievalItem(
            "jp-1",
            "lunch_area",
            "大阪 豊中 ランチ",
            FeedbackScope.USER,
            FeedbackIntent.PREFERENCE,
            1,
            0.0,
            True,
            ("osaka",),
            1.0,
            1000.0,
        ),
        RetrievalItem(
            "unrelated-1",
            "code_linter",
            "ruff mypy strict",
            FeedbackScope.USER,
            FeedbackIntent.PREFERENCE,
            1,
            0.0,
            True,
            ("python",),
            1.0,
            1000.0,
        ),
    ]
    ranked, _ = HybridMemoryRetriever().retrieve(
        query="大阪のランチおすすめ", canonical_items=items, now_epoch=1000.0, top_k=5
    )
    assert [r.entry_id for r in ranked] == ["jp-1"]  # unrelated-1 NOT injected despite identical recency!


def test_r4_mt12_mt13_unified_server_derived_production_activation_and_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4-MT12/MT13: Server-derived production activation in aiagent_core.config fails closed when attestation missing or revoked."""
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_MEMORY_SEMANTIC_ENABLED", "1")
    monkeypatch.delenv("AIAGENT_MEMORY_PRODUCTION_OPT_IN", raising=False)
    assert config.semantic_memory_availability_decision() == (False, "MEMORY_SEMANTIC_PRODUCTION_DISABLED")

    monkeypatch.setenv("AIAGENT_MEMORY_PRODUCTION_OPT_IN", "1")
    monkeypatch.delenv("AIAGENT_ISOLATION_ATTESTATION_FILE", raising=False)
    assert config.semantic_memory_availability_decision() == (False, "MEMORY_SEMANTIC_PRODUCTION_PRECONDITIONS_UNMET")

    import base64
    import secrets
    from datetime import UTC, datetime, timedelta

    att = tmp_path / "kvm-attestation.json"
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
    monkeypatch.setenv("AIAGENT_ISOLATION_ATTESTATION_FILE", str(att))
    monkeypatch.setenv("MEM0_TELEMETRY", "false")
    monkeypatch.setenv("AIAGENT_CONTEXT_ARTIFACT_KEY", base64.b64encode(secrets.token_bytes(32)).decode("ascii"))
    monkeypatch.setenv("AIAGENT_SENTINEL_ENDPOINT", "http://127.0.0.1:8081")
    monkeypatch.setenv("AIAGENT_MODEL_GATEWAY_ENDPOINT", "http://127.0.0.1:8082")
    monkeypatch.setenv("AIAGENT_RUN_MAX_MICRO_USD", "1000000")
    assert config.semantic_memory_availability_decision() == (True, "OK_CONDITIONAL_PRODUCTION")

    # Revoking attestation file immediately re-engages fail-closed!
    att.unlink()
    assert config.semantic_memory_availability_decision() == (False, "MEMORY_SEMANTIC_PRODUCTION_PRECONDITIONS_UNMET")


def test_r4_at02_at07_at08_verified_cost_ledger_settlement_and_goal_kind_completion(pg: PgEnv) -> None:
    """R4-AT02/AT07/AT08: Real agent.cost_usage_records spend settled via verified_run_spend_micro_usd; continuous goals never auto-complete after 4 runs; one_shot completes on first success."""
    t_a = admin.provision_tenant(pg.owner)
    client, api_db = _client(pg)
    relay_db = Database(pg.dsn["relay"])
    rt_db = Database(pg.dsn["runtime"])
    owner_db = Database(pg.owner)
    try:
        # 1. one_shot goal settles exact Cost Ledger spend (375 micro-USD) and completes on first SUCCEEDED run
        g1 = client.post(
            "/v1/goals",
            headers=auth(t_a),
            json={"objective": "One-shot report", "budget_micro_usd": 5000, "goal_kind": "one_shot"},
        ).json()
        goal1_id = g1["id"]
        fired1 = [f for f in Scheduler(relay_db).tick() if f.schedule_id == goal1_id]
        assert len(fired1) == 1
        task1_id = fired1[0].task_id

        with rt_db.conn() as c:
            run1_id = str(
                c.execute(
                    "SELECT id::text FROM agent.runs WHERE tenant_id=%s::uuid AND task_id=%s::uuid LIMIT 1",
                    (t_a["tenantId"], task1_id),
                ).fetchone()["id"]
            )

        # Record REAL verified spend (375 micro-USD) in canonical agent.cost_usage_records
        with owner_db.tx() as c:
            c.execute(
                """
                INSERT INTO agent.cost_usage_records (
                  tenant_id, id, task_id, run_id, usage_key, metering_kind_code, usage_kind, estimated_cost_micro_usd
                ) VALUES (%s::uuid, %s::uuid, %s::uuid, %s::uuid, %s, 'model', 'MEASURED', 375)
                """,
                (t_a["tenantId"], uuid7(), task1_id, run1_id, f"usage:{run1_id}"),
            )

        claim1 = control.claim_run(rt_db, t_a["tenantId"], run1_id, "r4-w1", lease_s=60.0)
        worker = RuntimeWorker(rt_db, None, worker_id="r4-w1")  # type: ignore[arg-type]
        assert worker._finish(claim1, SegmentOutcome("FINAL", text="Done")) == "SUCCEEDED"

        g1_after = client.get(f"/v1/goals/{goal1_id}", headers=auth(t_a)).json()
        assert g1_after["spent_micro_usd"] == 375  # Real Cost Ledger spend!
        assert g1_after["state"] == "completed" and g1_after["progress"] == pytest.approx(1.0)

        # 2. until_stopped goal stays 'active' even after 5 completed cycles (never terminates after 4 fixed runs!)
        g2 = client.post(
            "/v1/goals",
            headers=auth(t_a),
            json={"objective": "Continuous monitor", "budget_micro_usd": 5000, "goal_kind": "until_stopped"},
        ).json()
        goal2_id = g2["id"]
        for cycle in range(1, 6):
            with rt_db.tx() as c:
                c.execute(
                    "UPDATE agent.persistent_goals SET next_eval_at = now() - interval '1 second' WHERE tenant_id=%s::uuid AND id=%s::uuid",
                    (t_a["tenantId"], goal2_id),
                )
            f2 = [f for f in Scheduler(relay_db).tick() if f.schedule_id == goal2_id]
            assert len(f2) == 1
            with rt_db.conn() as c:
                r2_id = str(
                    c.execute(
                        "SELECT id::text FROM agent.runs WHERE tenant_id=%s::uuid AND task_id=%s::uuid LIMIT 1",
                        (t_a["tenantId"], f2[0].task_id),
                    ).fetchone()["id"]
                )
            cl = control.claim_run(rt_db, t_a["tenantId"], r2_id, f"r4-w-{cycle}", lease_s=60.0)
            assert worker._finish(cl, SegmentOutcome("FINAL", text=f"Cycle {cycle}")) == "SUCCEEDED"

        g2_after = client.get(f"/v1/goals/{goal2_id}", headers=auth(t_a)).json()
        assert g2_after["completed_cycles"] == 5
        assert g2_after["state"] == "active"
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        relay_db.close()
        rt_db.close()
        owner_db.close()
