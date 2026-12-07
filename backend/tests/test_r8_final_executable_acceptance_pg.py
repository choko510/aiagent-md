"""R8 Final Executable Acceptance Suite (P1-01..P1-05 & E2E-A/B/C).

Uses real composition-root factories (servers.build_memory_extraction_worker, ModelGateway,
MemoryIngest, Scheduler, OutboxRelay, RuntimeWorker) under least-privilege service roles.
Only external LLM/Embedding provider responses are fixture-stubbed.
"""

from __future__ import annotations

import base64
import json
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from aiagent_api.app import create_app
from aiagent_core import admin, config, control
from aiagent_core.db import Database
from aiagent_core.relay import OutboxRelay
from aiagent_core.scheduler import Scheduler
from aiagent_domain import uuid7
from aiagent_gateways.context_ingest import MemoryIngest
from aiagent_gateways.context_keys import KeyRing
from aiagent_gateways.model_gateway import ModelGateway, Route
from aiagent_gateways.servers import build_memory_extraction_worker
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


class _FixtureExtractionProvider:
    """External LLM provider fixture only (no internal Gateway/Runtime replacement)."""

    def __init__(self, response_json: str) -> None:
        self.response_json = response_json
        self.call_count = 0

    async def stream(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[Any],
        *,
        max_output_tokens: int = 512,
    ) -> AsyncIterator[dict[str, Any]]:
        del model, system, messages, tools, max_output_tokens
        self.call_count += 1
        yield {"content": self.response_json}


def test_r8_p1_01_p1_04_composition_root_extraction_worker_idempotency_and_autosave_off_zero_llm(
    memory_pg: PgEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-01 & P1-04 (E2E-A): servers.build_memory_extraction_worker wires real ModelGateway + MemoryIngest
    under least-privilege gw_db; crash-before-ACK idempotency prevents duplicate rows; autosave OFF triggers 0 LLM calls."""
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_MEMORY_SEMANTIC_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MEMORY_EXTRACTION_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MEMORY_AUTOSAVE_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MODEL", "fake-gateway")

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

        tr = client.post("/v1/tasks", headers=auth(t_a), json={"schemaVersion": "1.0", "goal": "Remember Osaka ramen"})
        assert tr.status_code in (200, 201, 202), tr.text
        task_id, run_id = tr.json()["taskId"], tr.json()["runId"]
        claim = control.claim_run(rt_db, t_a["tenantId"], run_id, "w-r8-e2ea", lease_s=60.0)
        assert control.finish_segment(rt_db, claim, "SUCCEEDED", result_text="User loves Osaka ramen.") == "SUCCEEDED"
        OutboxRelay(relay_db, owner="r8-e2ea-relay").run_once()

        # Composition root builder (same factory used by servers.py::main_model) — NO test-injected complete_fn!
        provider = _FixtureExtractionProvider('{"facts": ["User loves Osaka ramen"]}')
        ring = KeyRing(active="k1", keys={"k1": secrets.token_bytes(32)})
        gw = ModelGateway(
            gw_db,
            providers={"fake": provider},
            routes={"fake-gateway": [Route(provider="fake", provider_model="fake-gateway")]},
            context_key=ring,
        )
        ingest = MemoryIngest(gw_db, ring)
        worker = build_memory_extraction_worker(gw_db, gw, ingest, worker_id="w-r8-comp-root")

        saved = 0
        for _ in range(10):
            n = worker.run_once()
            saved += n
            if saved > 0:
                break
        assert saved == 1, "Composition-root MemoryExtractionWorker must persist canonical memory via ModelGateway"
        assert provider.call_count == 1

        # P1-04 Crash-after-commit-before-ACK idempotency: second commit with identical (task, run, rev, digest) creates 0 duplicates
        with gw_db.tx() as c:
            existing_row = c.execute(
                "SELECT content_digest, memory_id::text FROM agent.memory_extraction_idempotency"
                " WHERE tenant_id=%s::uuid AND task_id=%s::uuid AND run_id=%s::uuid LIMIT 1",
                (t_a["tenantId"], task_id, run_id),
            ).fetchone()
            assert existing_row is not None
            art2 = ingest.put_source(
                tenant_id=t_a["tenantId"],
                owner_id=t_a["userId"],
                workspace_id=t_a["workspaceId"],
                task_id=task_id,
                source_ref=task_id,
                locator_ref="mem0:dup",
                observed_at=datetime.now(UTC).isoformat(),
                body=b"dup",
            )
            now = datetime.now(UTC)
            dup_res = c.execute(
                "SELECT memory_id::text, created FROM agent.memory_extract_commit_canonical_idempotent("
                "%s::uuid, %s::uuid, %s::uuid, %s::uuid, %s::uuid, 1, %s, %s::uuid, %s::uuid,"
                " 'managed_mem0', 'approved_setting', %s, %s, 'fake:embed-v1:64', true)",
                (
                    t_a["tenantId"],
                    t_a["userId"],
                    t_a["workspaceId"],
                    task_id,
                    run_id,
                    str(existing_row["content_digest"]),
                    str(uuid7()),
                    art2,
                    now,
                    now + timedelta(days=30),
                ),
            ).fetchone()
            assert dup_res is not None
            assert dup_res["created"] is False and dup_res["memory_id"] == existing_row["memory_id"]

        with owner_db.conn() as c:
            cnt = c.execute(
                "SELECT count(*) AS n FROM agent.memory_records WHERE tenant_id=%s::uuid AND task_id=%s::uuid",
                (t_a["tenantId"], task_id),
            ).fetchone()["n"]
        assert int(cnt) == 1, "Idempotent commit must prevent duplicate agent.memory_records rows"

        # P1-04 Autosave OFF -> 0 LLM calls (no wasted billing on discarded candidates!)
        monkeypatch.setenv("AIAGENT_MEMORY_AUTOSAVE_ENABLED", "0")
        tr2 = client.post("/v1/tasks", headers=auth(t_a), json={"schemaVersion": "1.0", "goal": "Autosave off test"})
        assert tr2.status_code in (200, 201, 202), tr2.text
        cl2 = control.claim_run(rt_db, t_a["tenantId"], tr2.json()["runId"], "w-r8-off", lease_s=60.0)
        assert control.finish_segment(rt_db, cl2, "SUCCEEDED", result_text="Some text") == "SUCCEEDED"
        OutboxRelay(relay_db, owner="r8-off-relay").run_once()
        assert worker.run_once() == 0
        assert provider.call_count == 1, "When autosave is disabled, LLM extraction provider must NOT be billed"
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        relay_db.close()
        rt_db.close()
        gw_db.close()
        owner_db.close()


def test_r8_p1_02_compose_tcp_endpoint_format_and_ops_conditional_autosave(tmp_path: Path) -> None:
    """P1-02: Compose tcp:host:port & unix:/path endpoints pass production activation; autosave opt-in consistent."""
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
        "AIAGENT_SENTINEL_ENDPOINT": "unix:/run/aiagent/sentinel.sock",
        "AIAGENT_MODEL_GATEWAY_ENDPOINT": "tcp:model-gateway:7101",
        "AIAGENT_RUN_MAX_MICRO_USD": "1000000",
        "AIAGENT_MEMORY_AUTOSAVE_ENABLED": "1",
        "AIAGENT_MEMORY_AUTOSAVE_OPT_IN": "1",
    }
    assert config.semantic_memory_availability_decision(profile="production", env=env) == (
        True,
        "OK_CONDITIONAL_PRODUCTION",
    )
    assert config.semantic_autosave_availability_decision(profile="production", env=env) == (True, "OK")


@pytest.mark.asyncio
async def test_r8_p1_03_retrieve_owner_memory_real_keyword_fallback_when_embedding_missing(
    memory_pg: PgEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-03: ModelGateway.retrieve_owner_memory performs real decrypted keyword search when embedding provider is unavailable."""
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_MEMORY_SEMANTIC_ENABLED", "1")

    t_a = admin.provision_tenant(memory_pg.owner)
    client, api_db = _client(memory_pg)
    gw_db = Database(memory_pg.dsn["model_gateway"])
    try:
        rc = client.post(
            "/v1/memory/consents/managed_mem0",
            headers=auth(t_a),
            json={"schemaVersion": "1.0", "basis": "user_explicit"},
        )
        assert rc.status_code in (200, 201), rc.text
        tr = client.post("/v1/tasks", headers=auth(t_a), json={"schemaVersion": "1.0", "goal": "Fallback search"})
        assert tr.status_code in (200, 201, 202), tr.text
        task_id = tr.json()["taskId"]

        ring = KeyRing(active="k1", keys={"k1": secrets.token_bytes(32)})
        ingest = MemoryIngest(gw_db, ring)
        art_id = ingest.put_source(
            tenant_id=t_a["tenantId"],
            owner_id=t_a["userId"],
            workspace_id=t_a["workspaceId"],
            task_id=task_id,
            source_ref=task_id,
            locator_ref="mem0:kw-fallback",
            observed_at=datetime.now(UTC).isoformat(),
            body="豊中駅前のラーメンがお気に入り".encode(),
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
                    task_id,
                    str(uuid7()),
                    art_id,
                    "managed_mem0",
                    "approved_setting",
                    now,
                    now + timedelta(days=30),
                    "fake:embed-v1:64",
                ),
            )

        # ModelGateway with NO embedding providers -> MUST fall back to real decrypted CJK keyword search (NOT empty [])!
        gw = ModelGateway(gw_db, providers={}, routes={}, context_key=ring, embedding_providers={})
        res = await gw.retrieve_owner_memory(
            tenant_id=t_a["tenantId"],
            owner_user_id=t_a["userId"],
            workspace_id=t_a["workspaceId"],
            query="豊中 ラーメン",
            top_k=5,
        )
        assert res["retrievalMode"] == "keyword_fallback" and res["usedKeywordFallback"] is True
        assert len(res["items"]) >= 1, "Authorized keyword fallback must return real decrypted matches, never []"
        assert "豊中" in res["items"][0]["text"]
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        gw_db.close()


def test_r8_p1_05_cron_next_eval_preserved_and_empty_criteria_rejected(memory_pg: PgEnv) -> None:
    """P1-05 (E2E-B): Cron goal settlement preserves cron next_eval_at (never overwrites with 60s/300s); empty criteria cannot auto-complete one_shot."""
    t_a = admin.provision_tenant(memory_pg.owner)
    client, api_db = _client(memory_pg)
    relay_db = Database(memory_pg.dsn["relay"])
    rt_db = Database(memory_pg.dsn["runtime"])
    try:
        # 1. Cron goal (daily 09:00 UTC) preserves 09:00 UTC after RuntimeWorker settlement
        g_cron = client.post(
            "/v1/goals",
            headers=auth(t_a),
            json={
                "objective": "Daily 9am UTC briefing",
                "budget_micro_usd": 2000,
                "goal_kind": "periodic",
                "cron_expr": "0 9 * * *",
            },
        )
        assert g_cron.status_code in (200, 201), g_cron.text
        gc_id = g_cron.json()["id"]
        f1 = [f for f in Scheduler(relay_db).tick() if f.schedule_id == gc_id]
        assert len(f1) == 1
        with rt_db.conn() as c:
            r1 = str(
                c.execute(
                    "SELECT id::text FROM agent.runs WHERE tenant_id=%s::uuid AND task_id=%s::uuid LIMIT 1",
                    (t_a["tenantId"], f1[0].task_id),
                ).fetchone()["id"]
            )
        worker = RuntimeWorker(rt_db, None, worker_id="w-r8-cron")  # type: ignore[arg-type]
        cl1 = control.claim_run(rt_db, t_a["tenantId"], r1, "w-r8-cron", lease_s=60.0)
        assert worker._finish(cl1, SegmentOutcome("FINAL", text="Morning briefing done")) == "SUCCEEDED"

        gc_after = client.get(f"/v1/goals/{gc_id}", headers=auth(t_a)).json()
        next_dt = datetime.fromisoformat(str(gc_after["next_eval_at"]).replace("Z", "+00:00"))
        assert next_dt.hour == 9 and next_dt.minute == 0, f"Cron 0 9 * * * must be preserved, got {next_dt}"

        # 2. Empty/malformed achievement_criteria MUST NOT auto-complete a one_shot goal
        g_bad = client.post(
            "/v1/goals",
            headers=auth(t_a),
            json={
                "objective": "Malformed criteria test",
                "budget_micro_usd": 1000,
                "goal_kind": "one_shot",
                "achievement_criteria": [{"expectedSubstring": "", "required": True}],
            },
        )
        assert g_bad.status_code in (200, 201), g_bad.text
        gb_id = g_bad.json()["id"]
        fb = [f for f in Scheduler(relay_db).tick() if f.schedule_id == gb_id]
        assert len(fb) == 1
        with rt_db.conn() as c:
            rb = str(
                c.execute(
                    "SELECT id::text FROM agent.runs WHERE tenant_id=%s::uuid AND task_id=%s::uuid LIMIT 1",
                    (t_a["tenantId"], fb[0].task_id),
                ).fetchone()["id"]
            )
        clb = control.claim_run(rt_db, t_a["tenantId"], rb, "w-r8-bad", lease_s=60.0)
        assert worker._finish(clb, SegmentOutcome("FINAL", text="Any non-empty output")) == "SUCCEEDED"
        gb_after = client.get(f"/v1/goals/{gb_id}", headers=auth(t_a)).json()
        assert gb_after["state"] == "active", "Malformed/empty achievement_criteria must NEVER auto-complete one_shot"
    finally:
        client.__exit__(None, None, None)
        api_db.close()
        relay_db.close()
        rt_db.close()
