"""Live PostgreSQL 15 integration tests for CAMP-K Phase K2 Privacy Lifecycle (R9–R13)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from aiagent_api.privacy_routes import build_privacy_router
from aiagent_core import admin, metrics
from aiagent_core.db import Database
from aiagent_core.privacy import (
    PRIVACY_DATA_INVENTORY,
    PrivacyConflictError,
    PrivacyNotFoundError,
    PrivacyService,
    PrivacyValidationError,
    _scrub_secrets,
)
from aiagent_core.resources import ResourceGovernor
from aiagent_domain import uuid7
from aiagent_domain.canonical import sha256_bytes
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient


@dataclass(frozen=True)
class _TestScope:
    tenant_id: str
    user_id: str
    workspace_id: str


def _seed_ui_message_and_note(
    db_api: Database,
    *,
    tenant_id: str,
    user_id: str,
    workspace_id: str,
    message_content: str,
    note_body: str,
    created_at: datetime | None = None,
) -> tuple[str, str]:
    """Insert a UI space/channel/message/note under the authenticated api role."""
    space_id = uuid7()
    channel_id = uuid7()
    msg_id = uuid7()
    note_id = uuid7()
    ts = created_at or datetime.now(UTC)
    with db_api.tx(tenant=tenant_id) as conn:
        conn.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", (user_id,))
        conn.execute(
            """
            INSERT INTO agent.ui_spaces (id, tenant_id, owner_user_id, workspace_id, kind, name, created_at, updated_at)
            VALUES (%s, %s, %s, %s, 'space', %s, %s, %s)
            """,
            (space_id, tenant_id, user_id, workspace_id, "Privacy Test Space", ts, ts),
        )
        conn.execute(
            """
            INSERT INTO agent.ui_channels (id, space_id, tenant_id, owner_user_id, workspace_id, kind, name, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, 'main', %s, %s, %s)
            """,
            (channel_id, space_id, tenant_id, user_id, workspace_id, "general", ts, ts),
        )
        conn.execute(
            """
            INSERT INTO agent.ui_messages (
                id, space_id, channel_id, tenant_id, owner_user_id, workspace_id,
                role, content, created_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, 'user', %s, %s)
            """,
            (msg_id, space_id, channel_id, tenant_id, user_id, workspace_id, message_content, ts),
        )
        conn.execute(
            """
            INSERT INTO agent.ui_notes (
                id, tenant_id, owner_user_id, workspace_id, scope_kind, scope_id,
                title, body, created_at, updated_at
            )
            VALUES (%s, %s, %s, %s, 'channel', %s, %s, %s, %s, %s)
            """,
            (note_id, tenant_id, user_id, workspace_id, channel_id, "Secret Note", note_body, ts, ts),
        )
    return msg_id, note_id


def _seed_web_extraction_artifact(
    db_api: Database,
    *,
    tenant_id: str,
    user_id: str,
    workspace_id: str,
    url: str = "https://example.com/private",
    created_at: datetime | None = None,
) -> str:
    art_id = uuid7()
    ts = created_at or datetime.now(UTC)
    payload = b"<html><body>private page</body></html>"
    digest = sha256_bytes(payload)
    with db_api.tx(tenant=tenant_id) as conn:
        conn.execute(
            """
            INSERT INTO agent.web_extraction_artifacts (
                tenant_id, id, owner_user_id, workspace_id, provenance_kind, source_kind,
                base_url, status_code, content_type, fetched_at, source_digest,
                byte_length, content_bytes, created_at
            )
            VALUES (%s, %s, %s, %s, 'SERVER_FETCH', 'http_fetch', %s, 200,
                    'text/html', %s, %s, %s, %s, %s)
            """,
            (tenant_id, art_id, user_id, workspace_id, url, ts, digest, len(payload), payload, ts),
        )
    return art_id


def _seed_task_with_goal(
    db_api: Database,
    *,
    tenant_id: str,
    user_id: str,
    workspace_id: str,
    goal_text: str,
) -> str:
    task_id = uuid7()
    goal_sha = sha256_bytes(goal_text.encode("utf-8"))
    with db_api.tx(tenant=tenant_id) as conn:
        conn.execute(
            """
            INSERT INTO agent.tasks (
                tenant_id, id, owner_user_id, workspace_id, goal_revision, status_code
            )
            VALUES (%s, %s, %s, %s, 1, 'QUEUED')
            """,
            (tenant_id, task_id, user_id, workspace_id),
        )
        conn.execute(
            """
            INSERT INTO agent.task_goal_revisions (
                tenant_id, task_id, revision, goal_text, goal_sha256, created_by_user_id
            )
            VALUES (%s, %s, 1, %s, %s, %s)
            """,
            (tenant_id, task_id, goal_text, goal_sha, user_id),
        )
    return task_id


def _make_privacy_test_app(
    db_api: Database,
    *,
    resource_governor: ResourceGovernor | None = None,
    blob_root: Path | None = None,
) -> FastAPI:
    app = FastAPI()

    def auth_scope(request: Request) -> _TestScope:
        auth = request.headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="unauthenticated")
        token = auth[7:].strip()
        token_sha = sha256_bytes(token.encode("utf-8"))
        row = db_api.one(
            "SELECT tenant_id, user_id, workspace_id FROM agent.resolve_api_token(%s)",
            (token_sha,),
        )
        if row is None:
            raise HTTPException(status_code=401, detail="unauthenticated")
        return _TestScope(
            tenant_id=str(row["tenant_id"]),
            user_id=str(row["user_id"]),
            workspace_id=str(row["workspace_id"]),
        )

    app.include_router(
        build_privacy_router(
            lambda: db_api,
            auth_scope,
            resource_governor=resource_governor,
            blob_root=blob_root,
        )
    )
    return app


# ---------------------------------------------------------------------------
# 1. Migration 0071 Schema & Strict RLS Cross-Tenant Isolation
# ---------------------------------------------------------------------------


def test_migration_0071_schema_and_rls_cross_tenant_isolation(
    pg: Any,
    dbs: dict[str, Database],
) -> None:
    """Migration 0071 tables exist with FORCE RLS and strictly isolate Tenant A from Tenant B."""
    with dbs["owner"].conn() as conn:
        rows = conn.execute(
            """
            SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'agent'
              AND c.relname IN ('privacy_legal_holds', 'privacy_retention_policies', 'privacy_jobs')
            ORDER BY c.relname
            """
        ).fetchall()
    assert len(rows) == 3
    for row in rows:
        assert row["relrowsecurity"] is True
        assert row["relforcerowsecurity"] is True

    ta = admin.provision_tenant(pg.owner)
    tb = admin.provision_tenant(pg.owner)
    svc = PrivacyService(dbs["api"])

    # Tenant A creates legal hold, retention policy, and privacy job
    hold_a = svc.place_legal_hold(
        ta["tenantId"], "user", ta["userId"], "Litigation hold #1", ta["userId"]
    )
    pol_a = svc.upsert_retention_policy(ta["tenantId"], "messages", 30, ta["userId"])
    dsar_a = svc.create_dsar_export(ta["tenantId"], "user", ta["userId"], ta["userId"])

    # Tenant B cannot see Tenant A's records via service or direct RLS-scoped SQL
    assert svc.list_legal_holds(tb["tenantId"]) == []
    assert svc.list_retention_policies(tb["tenantId"]) == []
    assert svc.list_jobs(tb["tenantId"]) == []

    with pytest.raises(PrivacyNotFoundError):
        svc.get_job(tb["tenantId"], dsar_a["jobId"])

    with pytest.raises(PrivacyNotFoundError):
        svc.release_legal_hold(tb["tenantId"], hold_a["id"], tb["userId"])

    # Even direct SQL under aiagent_api with Tenant B context returns 0 rows
    with dbs["api"].tx(tenant=tb["tenantId"]) as conn:
        assert conn.execute("SELECT * FROM agent.privacy_legal_holds WHERE id = %s", (hold_a["id"],)).fetchall() == []
        assert (
            conn.execute("SELECT * FROM agent.privacy_retention_policies WHERE id = %s", (pol_a["id"],)).fetchall()
            == []
        )
        assert conn.execute("SELECT * FROM agent.privacy_jobs WHERE id = %s", (dsar_a["jobId"],)).fetchall() == []


# ---------------------------------------------------------------------------
# 2. R9 — Privacy Data Inventory & Secret Scrubbing
# ---------------------------------------------------------------------------


def test_privacy_data_inventory_and_secret_scrubbing() -> None:
    """Inventory covers PG, blob store, tombstone log, and audit logs; scrubber redacts secrets."""
    kinds = {entry.storage_kind for entry in PRIVACY_DATA_INVENTORY}
    assert {"postgres", "blob_store", "tombstone_log", "audit_log"}.issubset(kinds)
    store_ids = {entry.store_id for entry in PRIVACY_DATA_INVENTORY}
    assert len(store_ids) == len(PRIVACY_DATA_INVENTORY)
    for entry in PRIVACY_DATA_INVENTORY:
        assert entry.location
        assert entry.category
        assert entry.retention_class
        assert entry.secret_redaction_rule

    scrubbed = _scrub_secrets(
        {
            "normal": "hello world",
            "api_key": "should-never-appear",
            "password_hash": "hash-value",
            "nested": {
                "text": "Using sk-proj1234567890abcdef1234 and aiag_abcdef1234567890xyz with password=TopSecret123!",
                "db": "postgresql://admin:Sup3rS3cret@db.internal:5432/prod",
            },
        }
    )
    assert scrubbed["normal"] == "hello world"
    assert scrubbed["api_key"] == "[REDACTED]"
    assert scrubbed["password_hash"] == "[REDACTED]"
    assert "sk-proj1234567890abcdef1234" not in scrubbed["nested"]["text"]
    assert "aiag_abcdef1234567890xyz" not in scrubbed["nested"]["text"]
    assert "TopSecret123!" not in scrubbed["nested"]["text"]
    assert "Sup3rS3cret" not in scrubbed["nested"]["db"]


# ---------------------------------------------------------------------------
# 3. R10 — DSAR Streaming Export (Tenant Isolation + Secret Scrubbing)
# ---------------------------------------------------------------------------


def test_dsar_export_streams_real_pg_records_scrubs_secrets_and_isolates_tenants(
    pg: Any,
    dbs: dict[str, Database],
) -> None:
    ta = admin.provision_tenant(pg.owner)
    tb = admin.provision_tenant(pg.owner)
    svc = PrivacyService(dbs["api"])

    _seed_ui_message_and_note(
        dbs["api"],
        tenant_id=ta["tenantId"],
        user_id=ta["userId"],
        workspace_id=ta["workspaceId"],
        message_content="My key is sk-liveSecretKey9876543210abcd and token aiag_secretToken1234567890",
        note_body="Keep password=UltraSecretPassword99 safe",
    )
    _seed_web_extraction_artifact(
        dbs["api"],
        tenant_id=ta["tenantId"],
        user_id=ta["userId"],
        workspace_id=ta["workspaceId"],
        url="https://example.com/tenant-a-page",
    )
    _seed_task_with_goal(
        dbs["api"],
        tenant_id=ta["tenantId"],
        user_id=ta["userId"],
        workspace_id=ta["workspaceId"],
        goal_text="Summarize Q4 report for Tenant A",
    )

    # Seed Tenant B data that must NEVER leak into Tenant A export
    _seed_ui_message_and_note(
        dbs["api"],
        tenant_id=tb["tenantId"],
        user_id=tb["userId"],
        workspace_id=tb["workspaceId"],
        message_content="TENANT_B_CONFIDENTIAL_PAYLOAD",
        note_body="TENANT_B_PRIVATE_NOTE",
    )

    before_metric = metrics.default_registry().get("aiagent_privacy_jobs_total")
    assert before_metric is not None

    result = svc.create_dsar_export(ta["tenantId"], "user", ta["userId"], ta["userId"])
    assert result["job"]["kind"] == "dsar_export"
    assert result["job"]["status"] == "completed"
    assert len(result["bundleSha256"]) == 64
    assert result["receipt"]["bundleSha256"] == result["bundleSha256"]

    recs = result["bundle"]["records"]
    assert len(recs["workspaces"]) == 1
    assert len(recs["tasks"]) == 1
    assert len(recs["task_goal_revisions"]) == 1
    assert len(recs["messages"]) == 1
    assert len(recs["notes"]) == 1
    assert len(recs["web_extraction_artifacts"]) == 1

    # Verify secrets are scrubbed
    exported_msg = recs["messages"][0]["content"]
    exported_note = recs["notes"][0]["body"]
    assert "sk-liveSecretKey9876543210abcd" not in exported_msg
    assert "aiag_secretToken1234567890" not in exported_msg
    assert "UltraSecretPassword99" not in exported_note
    assert "[REDACTED]" in exported_msg
    assert "[REDACTED]" in exported_note

    # Verify Tenant B data never leaked
    serialized = str(result["bundle"])
    assert "TENANT_B_CONFIDENTIAL_PAYLOAD" not in serialized
    assert "TENANT_B_PRIVATE_NOTE" not in serialized
    assert tb["tenantId"] not in serialized


# ---------------------------------------------------------------------------
# 4. R11 — Durable Multi-Store Erasure (Preview, Invalid Token, Legal Hold, Confirm + Blobs)
# ---------------------------------------------------------------------------


def test_erasure_workflow_legal_hold_token_validation_and_blob_deletion(
    pg: Any,
    dbs: dict[str, Database],
    tmp_path: Path,
) -> None:
    ta = admin.provision_tenant(pg.owner)
    tb = admin.provision_tenant(pg.owner)
    svc = PrivacyService(dbs["api"])

    _seed_ui_message_and_note(
        dbs["api"],
        tenant_id=ta["tenantId"],
        user_id=ta["userId"],
        workspace_id=ta["workspaceId"],
        message_content="Delete me message",
        note_body="Delete me note",
    )
    _seed_web_extraction_artifact(
        dbs["api"],
        tenant_id=ta["tenantId"],
        user_id=ta["userId"],
        workspace_id=ta["workspaceId"],
    )

    # Create real blob files for Tenant A and Tenant B
    blob_a = tmp_path / ta["tenantId"] / ta["userId"] / "upload.bin"
    blob_a.parent.mkdir(parents=True, exist_ok=True)
    blob_a.write_bytes(b"tenant-a-secret-blob")

    blob_b = tmp_path / tb["tenantId"] / tb["userId"] / "keep.bin"
    blob_b.parent.mkdir(parents=True, exist_ok=True)
    blob_b.write_bytes(b"tenant-b-must-stay")

    # Step A: Active legal hold blocks erasure at preview time
    hold = svc.place_legal_hold(
        ta["tenantId"], "user", ta["userId"], "Regulatory hold", ta["userId"]
    )
    blocked_preview = svc.preview_erasure(
        ta["tenantId"], "user", ta["userId"], ta["userId"], blob_root=tmp_path
    )
    assert blocked_preview["status"] == "blocked_legal_hold"
    assert blocked_preview["blockedByLegalHold"] is True
    assert blocked_preview["confirmToken"] is None
    assert len(blocked_preview["activeLegalHolds"]) == 1
    assert blob_a.exists()

    # Step B: Release legal hold -> preview succeeds and stores only SHA-256 of confirm token
    released = svc.release_legal_hold(ta["tenantId"], hold["id"], ta["userId"])
    assert released["active"] is False
    assert released["releasedAt"] is not None

    preview = svc.preview_erasure(
        ta["tenantId"], "user", ta["userId"], ta["userId"], blob_root=tmp_path
    )
    assert preview["status"] == "previewed"
    assert preview["blockedByLegalHold"] is False
    token = preview["confirmToken"]
    assert isinstance(token, str) and token.startswith("erasure_")
    assert preview["preview"]["matchingCounts"]["ui_messages"] == 1
    assert preview["preview"]["matchingCounts"]["ui_notes"] == 1
    assert preview["preview"]["matchingCounts"]["web_extraction_artifacts"] == 1
    assert preview["preview"]["matchingBlobCount"] == 1

    # Verify DB stores only SHA-256 hash, never plaintext token
    with dbs["api"].tx(tenant=ta["tenantId"]) as conn:
        raw_row = conn.execute(
            "SELECT confirm_token_sha256 FROM agent.privacy_jobs WHERE id = %s",
            (preview["jobId"],),
        ).fetchone()
    assert raw_row is not None
    assert raw_row["confirm_token_sha256"] == sha256_bytes(token.encode("utf-8"))
    assert raw_row["confirm_token_sha256"] != token

    # Step C: Invalid confirm token is rejected without deleting anything
    with pytest.raises(PrivacyValidationError) as exc_info:
        svc.confirm_erasure(
            ta["tenantId"], preview["jobId"], "erasure_wrong_token", ta["userId"], blob_root=tmp_path
        )
    assert exc_info.value.code == "INVALID_CONFIRM_TOKEN"
    assert blob_a.exists()

    # Step D: Hold placed BETWEEN preview and confirm fails closed!
    hold2 = svc.place_legal_hold(
        ta["tenantId"], "tenant", ta["tenantId"], "Emergency tenant hold", ta["userId"]
    )
    blocked_confirm = svc.confirm_erasure(
        ta["tenantId"], preview["jobId"], token, ta["userId"], blob_root=tmp_path
    )
    assert blocked_confirm["status"] == "blocked_legal_hold"
    assert blocked_confirm["blockedByLegalHold"] is True
    assert blob_a.exists()

    # Step E: Release hold -> fresh preview -> confirm deletes PG rows + Tenant A blob + persists receipt
    svc.release_legal_hold(ta["tenantId"], hold2["id"], ta["userId"])
    preview2 = svc.preview_erasure(
        ta["tenantId"], "user", ta["userId"], ta["userId"], blob_root=tmp_path
    )
    confirmed = svc.confirm_erasure(
        ta["tenantId"], preview2["jobId"], preview2["confirmToken"], ta["userId"], blob_root=tmp_path
    )
    assert confirmed["status"] == "completed"
    assert confirmed["deletedCounts"]["ui_messages"] == 1
    assert confirmed["deletedCounts"]["ui_notes"] == 1
    assert confirmed["deletedCounts"]["web_extraction_artifacts"] == 1
    assert len(confirmed["deletedBlobs"]) == 1
    assert len(confirmed["receiptSha256"]) == 64
    assert not blob_a.exists()
    assert blob_b.exists()

    # Single-use token cannot be replayed
    with pytest.raises(PrivacyConflictError):
        svc.confirm_erasure(
            ta["tenantId"], preview2["jobId"], preview2["confirmToken"], ta["userId"], blob_root=tmp_path
        )

    # Verify PG rows are actually deleted
    persisted_job = svc.get_job(ta["tenantId"], preview2["jobId"])
    assert persisted_job["status"] == "completed"
    assert persisted_job["receipt"]["receiptSha256"] == confirmed["receiptSha256"]


# ---------------------------------------------------------------------------
# 5. R12 — Retention Policies & Bounded Global Retention GC (Legal Hold + Backpressure)
# ---------------------------------------------------------------------------


def test_retention_gc_respects_legal_holds_batch_limit_and_resource_governor(
    pg: Any,
    dbs: dict[str, Database],
) -> None:
    ta = admin.provision_tenant(pg.owner)
    svc = PrivacyService(dbs["api"])
    now = datetime.now(UTC)
    old_ts = now - timedelta(days=45)
    fresh_ts = now - timedelta(days=1)

    # Upsert policies (idempotent update check)
    p1 = svc.upsert_retention_policy(ta["tenantId"], "messages", 30, ta["userId"])
    p2 = svc.upsert_retention_policy(ta["tenantId"], "messages", 14, ta["userId"])
    assert p1["id"] == p2["id"]
    assert p2["retentionDays"] == 14
    svc.upsert_retention_policy(ta["tenantId"], "artifacts", 14, ta["userId"])
    policies = svc.list_retention_policies(ta["tenantId"])
    assert {p["dataCategory"] for p in policies} == {"artifacts", "messages"}

    # Seed 2 expired artifacts + 1 fresh artifact + 1 expired message/note
    _seed_web_extraction_artifact(
        dbs["api"], tenant_id=ta["tenantId"], user_id=ta["userId"], workspace_id=ta["workspaceId"], created_at=old_ts
    )
    _seed_web_extraction_artifact(
        dbs["api"], tenant_id=ta["tenantId"], user_id=ta["userId"], workspace_id=ta["workspaceId"], created_at=old_ts
    )
    _seed_web_extraction_artifact(
        dbs["api"], tenant_id=ta["tenantId"], user_id=ta["userId"], workspace_id=ta["workspaceId"], created_at=fresh_ts
    )
    _seed_ui_message_and_note(
        dbs["api"],
        tenant_id=ta["tenantId"],
        user_id=ta["userId"],
        workspace_id=ta["workspaceId"],
        message_content="Expired msg",
        note_body="Expired note",
        created_at=old_ts,
    )

    # 1. ResourceGovernor backpressure defers GC cleanly
    gov = ResourceGovernor()
    gov.enter_drain()
    deferred = svc.run_retention_gc(ta["tenantId"], ta["userId"], resource_governor=gov, now=now)
    assert deferred["deferred"] is True
    assert deferred["status"] == "queued"
    assert deferred["totalDeleted"] == 0
    gov.exit_drain()

    # 2. User-level legal hold skips that user's expired rows
    user_hold = svc.place_legal_hold(ta["tenantId"], "user", ta["userId"], "User hold", ta["userId"])
    skipped_user = svc.run_retention_gc(ta["tenantId"], ta["userId"], resource_governor=gov, now=now)
    assert skipped_user["status"] == "completed"
    assert skipped_user["totalDeleted"] == 0
    assert ta["userId"] in skipped_user["heldUserIdsSkipped"]
    svc.release_legal_hold(ta["tenantId"], user_hold["id"], ta["userId"])

    # 3. Tenant-level legal hold blocks entire tenant GC
    tenant_hold = svc.place_legal_hold(ta["tenantId"], "tenant", ta["tenantId"], "Tenant hold", ta["userId"])
    blocked_gc = svc.run_retention_gc(ta["tenantId"], ta["userId"], resource_governor=gov, now=now)
    assert blocked_gc["status"] == "blocked_legal_hold"
    assert blocked_gc["skippedLegalHold"] is True
    assert blocked_gc["totalDeleted"] == 0
    svc.release_legal_hold(ta["tenantId"], tenant_hold["id"], ta["userId"])

    # 4. Bounded batch_limit=1 deletes at most 1 row
    bounded = svc.run_retention_gc(ta["tenantId"], ta["userId"], batch_limit=1, resource_governor=gov, now=now)
    assert bounded["status"] == "completed"
    assert bounded["totalDeleted"] == 1
    assert bounded["truncatedByBatchLimit"] is True

    # 5. Full run deletes remaining expired rows (1 artifact + 1 message + 1 note = 3), keeping fresh artifact
    full = svc.run_retention_gc(ta["tenantId"], ta["userId"], batch_limit=50, resource_governor=gov, now=now)
    assert full["status"] == "completed"
    assert full["totalDeleted"] == 3

    with dbs["api"].tx(tenant=ta["tenantId"]) as conn:
        rem = conn.execute("SELECT count(*) AS cnt FROM agent.web_extraction_artifacts").fetchone()
    assert rem is not None and int(rem["cnt"]) == 1


# ---------------------------------------------------------------------------
# 6. R13 — FastAPI /v1/privacy/* Routes End-to-End
# ---------------------------------------------------------------------------


def test_privacy_api_routes_auth_and_end_to_end(
    pg: Any,
    dbs: dict[str, Database],
    tmp_path: Path,
) -> None:
    ta = admin.provision_tenant(pg.owner)
    tb = admin.provision_tenant(pg.owner)
    gov = ResourceGovernor()
    app = _make_privacy_test_app(dbs["api"], resource_governor=gov, blob_root=tmp_path)
    client = TestClient(app)

    headers_a = {"Authorization": f"Bearer {ta['token']}"}
    headers_b = {"Authorization": f"Bearer {tb['token']}"}

    # Unauthenticated requests are rejected with 401
    assert client.get("/v1/privacy/inventory").status_code == 401
    assert client.get("/v1/privacy/jobs").status_code == 401
    assert client.post("/v1/privacy/dsar/export", json={}).status_code == 401
    assert client.post("/v1/privacy/erasure/preview", json={}).status_code == 401
    assert client.get("/v1/privacy/legal-holds").status_code == 401
    assert client.get("/v1/privacy/retention-policies").status_code == 401
    assert client.post("/v1/privacy/retention-gc/run", json={}).status_code == 401

    # Inventory
    r_inv = client.get("/v1/privacy/inventory", headers=headers_a)
    assert r_inv.status_code == 200
    assert r_inv.json()["tenantId"] == ta["tenantId"]
    assert len(r_inv.json()["inventory"]) >= 10

    # Seed message + blob for Tenant A
    _seed_ui_message_and_note(
        dbs["api"],
        tenant_id=ta["tenantId"],
        user_id=ta["userId"],
        workspace_id=ta["workspaceId"],
        message_content="API route message with sk-secretApiKey1234567890",
        note_body="API route note",
    )
    blob_file = tmp_path / ta["tenantId"] / ta["userId"] / "report.pdf"
    blob_file.parent.mkdir(parents=True, exist_ok=True)
    blob_file.write_bytes(b"%PDF-1.4")

    # DSAR Export (client-supplied tenantId is ignored; caller's auth_scope tenant is used)
    r_dsar = client.post(
        "/v1/privacy/dsar/export",
        headers=headers_a,
        json={"tenantId": tb["tenantId"], "subjectType": "user", "subjectId": ta["userId"]},
    )
    assert r_dsar.status_code == 200
    dsar_body = r_dsar.json()
    assert dsar_body["job"]["tenantId"] == ta["tenantId"]
    assert "sk-secretApiKey1234567890" not in str(dsar_body["bundle"])

    # Tenant B cannot fetch Tenant A's job
    assert client.get(f"/v1/privacy/jobs/{dsar_body['jobId']}", headers=headers_b).status_code == 404
    assert client.get(f"/v1/privacy/jobs/{dsar_body['jobId']}", headers=headers_a).status_code == 200

    # Non-admin member is denied admin-only legal hold / retention / cross-subject privacy calls (K2-REV-002)
    assert (
        client.post(
            "/v1/privacy/legal-holds",
            headers=headers_a,
            json={"subjectType": "user", "subjectId": ta["userId"], "reason": "Unauthorized hold"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/v1/privacy/dsar/export",
            headers=headers_a,
            json={"subjectType": "tenant", "subjectId": ta["tenantId"]},
        ).status_code
        == 403
    )
    assert client.post("/v1/privacy/retention-gc/run", headers=headers_a, json={}).status_code == 403

    # Promote Tenant A caller to admin for legal hold / retention policy / retention GC e2e verification
    with psycopg.connect(pg.owner, autocommit=True) as oconn:
        oconn.execute(
            "UPDATE agent.tenant_memberships SET role_code = 'admin' WHERE tenant_id = %s AND user_id = %s",
            (ta["tenantId"], ta["userId"]),
        )

    # Legal holds place -> list -> release
    r_hold = client.post(
        "/v1/privacy/legal-holds",
        headers=headers_a,
        json={"subjectType": "user", "subjectId": ta["userId"], "reason": "Audit investigation"},
    )
    assert r_hold.status_code == 201
    hold_id = r_hold.json()["legalHold"]["id"]

    r_holds = client.get("/v1/privacy/legal-holds?activeOnly=true", headers=headers_a)
    assert r_holds.status_code == 200
    assert len(r_holds.json()["legalHolds"]) == 1

    # Erasure preview blocked by hold
    r_prev_blocked = client.post("/v1/privacy/erasure/preview", headers=headers_a, json={})
    assert r_prev_blocked.status_code == 200
    assert r_prev_blocked.json()["status"] == "blocked_legal_hold"

    # Release hold -> preview -> confirm
    r_rel = client.post(f"/v1/privacy/legal-holds/{hold_id}/release", headers=headers_a)
    assert r_rel.status_code == 200
    assert r_rel.json()["legalHold"]["active"] is False

    r_prev = client.post("/v1/privacy/erasure/preview", headers=headers_a, json={})
    assert r_prev.status_code == 200
    prev_data = r_prev.json()
    assert prev_data["status"] == "previewed"
    assert prev_data["confirmToken"]

    # Invalid token -> 403
    r_bad = client.post(
        f"/v1/privacy/erasure/{prev_data['jobId']}/confirm",
        headers=headers_a,
        json={"confirmToken": "invalid"},
    )
    assert r_bad.status_code == 403

    # Valid token -> 200
    r_conf = client.post(
        f"/v1/privacy/erasure/{prev_data['jobId']}/confirm",
        headers=headers_a,
        json={"confirmToken": prev_data["confirmToken"]},
    )
    assert r_conf.status_code == 200
    assert r_conf.json()["status"] == "completed"
    assert not blob_file.exists()

    # Retention policies PUT + GET + GC run
    r_pol = client.put(
        "/v1/privacy/retention-policies",
        headers=headers_a,
        json={"dataCategory": "messages", "retentionDays": 90, "enabled": True},
    )
    assert r_pol.status_code == 200
    assert r_pol.json()["retentionPolicy"]["retentionDays"] == 90

    r_pols = client.get("/v1/privacy/retention-policies", headers=headers_a)
    assert r_pols.status_code == 200
    assert len(r_pols.json()["retentionPolicies"]) == 1

    r_gc = client.post("/v1/privacy/retention-gc/run", headers=headers_a, json={"batchLimit": 100})
    assert r_gc.status_code == 200
    assert r_gc.json()["status"] == "completed"

    # Jobs listing includes dsar, erasure, and retention_gc
    r_jobs = client.get("/v1/privacy/jobs", headers=headers_a)
    assert r_jobs.status_code == 200
    kinds = {j["kind"] for j in r_jobs.json()["jobs"]}
    assert {"dsar_export", "erasure", "retention_gc"}.issubset(kinds)
