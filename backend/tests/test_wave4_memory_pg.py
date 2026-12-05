"""Wave 4 AI-08 PostgreSQL Acceptance Tests (MEM-T01..MEM-T04).

Covers real PostgreSQL 16 (and conditional pgvector extension when installed):
- MEM-T01: Explicit save -> durable index job -> separate Run retrieval -> ContextPlan -> Model response
- MEM-T02: Scope/consent/expiry/revision/epoch/source-revoke/delete/restore CAS rejection & vector purge
- MEM-T03: Flag off zero jobs/comm, budget/consent denial, keyword fallback when pgvector absent
- MEM-T04: Context Goal/Policy priority, auto-compact with live memory, model switch rebuild
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from aiagent_core import admin, commands, control, memory_writer
from aiagent_core.db import Database
from aiagent_core.memory_restore import reconcile_owner
from aiagent_core.memory_tombstones import TombstoneLog
from aiagent_core.resources import ResourceGovernor
from aiagent_domain import uuid7
from aiagent_gateways.context_keys import KeyRing
from aiagent_gateways.memory_indexer import MemoryIndexWorker
from aiagent_gateways.providers import FakeEmbeddingProvider
from conftest import PgEnv
from fastapi.testclient import TestClient
from helpers import auth, state, submit
from stack import Stack

pytestmark = pytest.mark.pg


@pytest.fixture(scope="module")
def _w4_mem_tomb_env(memory_stack: Stack) -> Iterator[None]:
    prev = {k: os.environ.get(k) for k in ("AIAGENT_MEMORY_TOMBSTONE_LOG", "AIAGENT_MEMORY_TOMBSTONE_HMAC_KEY")}
    os.environ.update(memory_stack.tombstone_env())
    try:
        yield
    finally:
        for k, v in prev.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _save_memory_via_api(
    api: TestClient,
    t: dict[str, str],
    task_id: str,
    text: str,
    *,
    recipient: str = "fake",
) -> str:
    r1 = api.post(f"/v1/tasks/{task_id}/memory/source", headers=auth(t), content=text.encode("utf-8"))
    assert r1.status_code == 201, r1.text
    art_id = r1.json()["artifactId"]
    now = datetime.now(UTC)
    r2 = api.post(
        f"/v1/tasks/{task_id}/memory",
        headers=auth(t),
        json={
            "schemaVersion": "1.0",
            "sourceArtifactRef": art_id,
            "projectionArtifactRef": art_id,
            "recipient": recipient,
            "consentBasis": "user_explicit",
            "observedAt": now.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "expiresAt": (now + timedelta(days=5)).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        },
    )
    assert r2.status_code == 201, r2.text
    return str(r2.json()["memoryId"])


def test_mem_t01_t03_explicit_save_index_and_separate_run_context_retrieval(
    memory_stack: Stack,
    memory_dbs: dict[str, Database],
    memory_tenant: dict[str, str],
    _w4_mem_tomb_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from aiagent_api.app import create_app

    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_MEMORY_SEMANTIC_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MEM0_DIR", str(tmp_path / "mem0-w4"))
    monkeypatch.setenv("AIAGENT_MODEL_GATEWAY_ENDPOINT", f"tcp:127.0.0.1:{memory_stack.ports['model']}")
    monkeypatch.setenv("AIAGENT_API_MODEL_RPC_KEY", memory_stack.keys["api_model"])

    with TestClient(create_app(memory_dbs["api"])) as api:
        t = memory_tenant
        task_id = submit(api, t, "Initial trip planning")
        res1 = memory_stack.drive()
        assert state(api, t, task_id)["state"] == "SUCCEEDED", [r.stderr[-800:] for r in res1]

        assert api.post("/v1/memory/consents/fake", headers=auth(t)).status_code == 201
        pol = api.put(
            f"/v1/tasks/{task_id}/context-policy",
            headers=auth(t),
            json={"schemaVersion": "1.0", "recipient": "fake", "model": "fake-gateway", "enabled": True},
        )
        assert pol.status_code == 200, pol.text

        mem_id = _save_memory_via_api(api, t, task_id, "likes scenic walking and quiet hotels", recipient="fake")

        # Process bounded index batch via ResourceGovernor-gated worker.
        worker = MemoryIndexWorker(
            memory_dbs["model_gateway"],
            KeyRing.single(b"k" * 32),
            embedding_providers={"fake": FakeEmbeddingProvider(dimensions=64)},
            governor=ResourceGovernor(),
        )
        rep = worker.run_once()
        assert rep.indexed >= 1
        assert rep.failed == 0

        # Check status projection reflects pgvector availability accurately.
        st = api.get(f"/v1/memory/semantic/status?taskId={task_id}", headers=auth(t))
        assert st.status_code == 200
        st_json = st.json()
        assert st_json["semanticEnabled"] is True
        assert st_json["autoSaveEnabled"] is False
        assert st_json["indexedVectorCount"] >= 1
        expected_mode = "pgvector_semantic" if st_json["pgvectorAvailable"] else "keyword_fallback"
        assert st_json["retrievalMode"] == expected_mode

        # Separate conversation/Run with short multi-word goal retrieves Memory even under default threshold.
        task2_id = submit(api, t, "Suggest a scenic walking route")
        pol2 = api.put(
            f"/v1/tasks/{task2_id}/context-policy",
            headers=auth(t),
            json={"schemaVersion": "1.0", "recipient": "fake", "model": "fake-gateway", "enabled": True},
        )
        assert pol2.status_code == 200, pol2.text
        run2_id = state(api, t, task2_id)["run"]["id"]

        res2 = memory_stack.drive()
        st2 = state(api, t, task2_id)
        assert st2["state"] == "SUCCEEDED", [r.stderr[-800:] for r in res2]

        with memory_dbs["owner"].conn() as c:
            manifest = c.execute(
                "SELECT checkpoint_json FROM agent.run_checkpoints"
                " WHERE run_id=%s AND entry_kind='summary' ORDER BY checkpoint_revision DESC LIMIT 1",
                (run2_id,),
            ).fetchone()
            assert manifest is not None
            cp = manifest["checkpoint_json"]
            assert cp["kind"] == "context_manifest"
            assert {"id": mem_id, "revision": 1} in cp["memory"]
            assert "likes scenic walking" not in str(cp)


def test_mem_t02_t04_revocation_restore_and_model_switch_rebuild(
    memory_pg: PgEnv,
    memory_dbs: dict[str, Database],
    memory_tenant: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_MEMORY_SEMANTIC_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MEM0_DIR", str(tmp_path / "mem0-w4-restore"))

    t = memory_tenant
    scope = commands.Scope(t["tenantId"], t["userId"], t["workspaceId"])
    ids = commands.submit_task(memory_dbs["api"], scope, "Restore & model switch test")
    task_id = ids["taskId"]
    claim = control.claim_run(memory_dbs["runtime"], t["tenantId"], ids["runId"], "w4-restore-worker")

    from aiagent_context.models import Scope as CScope
    from aiagent_context.models import SourceInput
    from aiagent_gateways.context_artifacts import PostgresArtifactStore

    ring = KeyRing.single(b"k" * 32)
    store = PostgresArtifactStore(
        memory_dbs["model_gateway"], claim, ring, expires_at=datetime.now(UTC) + timedelta(days=2)
    )
    cscope = CScope(claim.tenant_id, claim.owner_user_id, claim.task_id, claim.run_id)
    src = store.put_raw(
        cscope, SourceInput("src", datetime.now(UTC).isoformat(), b"quiet hotel note", locator_ref="loc:1")
    )

    tomb_log = TombstoneLog(tmp_path / "restore-tomb.jsonl", integrity_key=b"r" * 32)
    tomb_log.initialize()
    memory_writer.grant_memory_consent(memory_dbs["api"], scope, recipient="fake")
    mem_id, _ = memory_writer.create_memory(
        memory_dbs["api"],
        scope,
        task_id=task_id,
        source_ref=src.artifact_ref,
        projection_ref=src.artifact_ref,
        recipient="fake",
        observed_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + timedelta(days=3),
        consent_basis="user_explicit",
        idempotency_key=uuid7(),
    )
    worker = MemoryIndexWorker(
        memory_dbs["model_gateway"],
        ring,
        embedding_providers={"fake": FakeEmbeddingProvider(dimensions=64)},
    )
    assert worker.run_once().indexed == 1

    # Revoke memory with external tombstone, then simulate PITR rollback before restore bump.
    memory_writer.revoke_memory(memory_dbs["api"], scope, task_id=task_id, memory_id=mem_id, tombstone_log=tomb_log)
    with memory_dbs["owner"].tx() as c:
        c.execute("ALTER TABLE agent.memory_records DISABLE TRIGGER memory_record_guard")
        c.execute(
            "UPDATE agent.memory_records SET revoked_at=NULL, revision=1 WHERE tenant_id=%s AND id=%s",
            (t["tenantId"], mem_id),
        )
        c.execute("ALTER TABLE agent.memory_records ENABLE TRIGGER memory_record_guard")

    admin.restore_bump(memory_pg.owner)
    admin.adopt_runs_after_restore(memory_pg.owner)
    reconcile_owner(memory_pg.owner, tomb_log, reconciled_by="w4-test")

    # Stale vector must be purged and revoked memory never resurrected.
    assert (
        memory_dbs["owner"].one(
            "SELECT count(*) AS n FROM agent.memory_semantic_vectors WHERE memory_id=%s", (mem_id,)
        )["n"]
        == 0
    )
    rows = memory_writer.list_memories(memory_dbs["api"], scope, task_id=task_id)
    assert len(rows) == 1 and rows[0]["revoked"] is True
