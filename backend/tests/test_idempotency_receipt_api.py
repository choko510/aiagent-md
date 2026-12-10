"""Comprehensive PostgreSQL 15 tests for the read-only Backend Receipt API
(`GET /v1/idempotency/receipts/{operation_key}`) and Approval DTO `decidedBy` field (R11-Final).
"""

from __future__ import annotations

import json
import secrets
import uuid

import pytest
from aiagent_core import admin, commands
from aiagent_core.commands import Scope
from aiagent_core.db import Database
from conftest import PgEnv
from fastapi.testclient import TestClient

pytestmark = pytest.mark.pg

SAMPLE_SHA = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_receipt_requires_authentication(api: TestClient) -> None:
    resp = api.get("/v1/idempotency/receipts/idem-unauth-12345?operationName=task.submit")
    assert resp.status_code == 401


def test_receipt_rejects_unsupported_operation_and_invalid_key(
    tenant: dict[str, str],
    api: TestClient,
) -> None:
    headers = _auth(tenant["token"])

    bad_op = api.get("/v1/idempotency/receipts/idem-valid-12345?operationName=unknown.op", headers=headers)
    assert bad_op.status_code == 400
    assert bad_op.json()["detail"]["error"] == "UNSUPPORTED_OPERATION_NAME"

    too_long_key = "k" * 201
    bad_key = api.get(f"/v1/idempotency/receipts/{too_long_key}?operationName=task.submit", headers=headers)
    assert bad_key.status_code == 400
    assert bad_key.json()["detail"]["error"] == "INVALID_OPERATION_KEY"

    blank_key = api.get("/v1/idempotency/receipts/%20%20%20?operationName=task.submit", headers=headers)
    assert blank_key.status_code == 400
    assert blank_key.json()["detail"]["error"] == "INVALID_OPERATION_KEY"


def test_task_submit_receipt_committed_secret_free_and_isolated(
    pg: PgEnv,
    tenant: dict[str, str],
    api: TestClient,
) -> None:
    headers = _auth(tenant["token"])
    idem_key = f"task-submit-{secrets.token_hex(8)}"
    secret_sentinel = "SUPER_SECRET_GOAL_PAYLOAD_DO_NOT_LEAK_98765"

    created = api.post(
        "/v1/tasks",
        headers={**headers, "Idempotency-Key": idem_key},
        json={"schemaVersion": "1.0", "goal": f"Process invoice {secret_sentinel}"},
    )
    assert created.status_code == 201, created.text
    task_id = created.json()["taskId"]

    receipt = api.get(f"/v1/idempotency/receipts/{idem_key}?operationName=task.submit", headers=headers)
    assert receipt.status_code == 200, receipt.text
    body = receipt.json()
    assert body["status"] == "COMMITTED"
    assert body["operationName"] == "task.submit"
    assert body["operationKey"] == idem_key
    assert body["httpStatus"] == 201
    assert body["resourceId"] == task_id
    assert body["completedAt"] is not None
    assert body["expiresAt"] is not None
    assert body["authoritativeProof"] is True
    assert body["absenceProvesNotExecuted"] is False
    assert body["approval"] is None

    # Verify zero secrets or raw response_json fields leaked
    serialized = json.dumps(body)
    assert secret_sentinel not in serialized
    assert "runId" not in body
    assert "response_json" not in body
    assert "request_sha256" not in body

    # Same-tenant different-user isolation MUST return NOT_FOUND
    same_tenant_other = admin.add_user(pg.owner, tenant["tenantId"])
    same_tenant_resp = api.get(
        f"/v1/idempotency/receipts/{idem_key}?operationName=task.submit",
        headers=_auth(same_tenant_other["token"]),
    )
    assert same_tenant_resp.status_code == 200
    same_tenant_body = same_tenant_resp.json()
    assert same_tenant_body["status"] == "NOT_FOUND"
    assert same_tenant_body["resourceId"] is None
    assert same_tenant_body["authoritativeProof"] is False
    assert same_tenant_body["absenceProvesNotExecuted"] is False

    # Cross-tenant isolation MUST return NOT_FOUND
    other_tenant = admin.provision_tenant(pg.owner)
    cross_tenant_resp = api.get(
        f"/v1/idempotency/receipts/{idem_key}?operationName=task.submit",
        headers=_auth(other_tenant["token"]),
    )
    assert cross_tenant_resp.status_code == 200
    cross_tenant_body = cross_tenant_resp.json()
    assert cross_tenant_body["status"] == "NOT_FOUND"
    assert cross_tenant_body["resourceId"] is None
    assert cross_tenant_body["authoritativeProof"] is False
    assert cross_tenant_body["absenceProvesNotExecuted"] is False


def test_api_idempotency_in_progress_expired_and_deleted_distinction(
    dbs: dict[str, Database],
    tenant: dict[str, str],
    api: TestClient,
) -> None:
    headers = _auth(tenant["token"])
    in_progress_key = f"inprog-{secrets.token_hex(8)}"
    expired_key = f"expired-{secrets.token_hex(8)}"

    with dbs["owner"].tx() as c:
        # Insert IN_PROGRESS row (completed_at IS NULL, expires_at in future)
        c.execute(
            "INSERT INTO agent.api_idempotency"
            " (tenant_id, actor_user_id, operation_name, operation_key, request_sha256, expires_at)"
            " VALUES (%s, %s, 'task.submit', %s, %s, now() + interval '1 hour')",
            (tenant["tenantId"], tenant["userId"], in_progress_key, SAMPLE_SHA),
        )
        # Insert EXPIRED row (expires_at in past)
        c.execute(
            "INSERT INTO agent.api_idempotency"
            " (tenant_id, actor_user_id, operation_name, operation_key, request_sha256, expires_at)"
            " VALUES (%s, %s, 'task.submit', %s, %s, now() - interval '10 minutes')",
            (tenant["tenantId"], tenant["userId"], expired_key, SAMPLE_SHA),
        )

    # IN_PROGRESS check
    r_inprog = api.get(f"/v1/idempotency/receipts/{in_progress_key}?operationName=task.submit", headers=headers)
    assert r_inprog.status_code == 200
    b_inprog = r_inprog.json()
    assert b_inprog["status"] == "IN_PROGRESS"
    assert b_inprog["httpStatus"] is None
    assert b_inprog["resourceId"] is None
    assert b_inprog["completedAt"] is None
    assert b_inprog["expiresAt"] is not None
    assert b_inprog["authoritativeProof"] is True
    assert b_inprog["absenceProvesNotExecuted"] is False

    # Generic api.idempotency lookup also resolves the row
    r_generic = api.get(f"/v1/idempotency/receipts/{in_progress_key}?operationName=api.idempotency", headers=headers)
    assert r_generic.status_code == 200
    assert r_generic.json()["status"] == "IN_PROGRESS"

    # EXPIRED row still in DB -> EXPIRED with authoritativeProof=True
    r_exp = api.get(f"/v1/idempotency/receipts/{expired_key}?operationName=task.submit", headers=headers)
    assert r_exp.status_code == 200
    b_exp = r_exp.json()
    assert b_exp["status"] == "EXPIRED"
    assert b_exp["expiresAt"] is not None
    assert b_exp["authoritativeProof"] is True
    assert b_exp["absenceProvesNotExecuted"] is False

    # After DB row is purged/deleted -> MUST return NOT_FOUND (never guess EXPIRED)
    with dbs["owner"].tx() as c:
        c.execute(
            "DELETE FROM agent.api_idempotency WHERE tenant_id = %s AND actor_user_id = %s AND operation_key = %s",
            (tenant["tenantId"], tenant["userId"], expired_key),
        )

    r_deleted = api.get(f"/v1/idempotency/receipts/{expired_key}?operationName=task.submit", headers=headers)
    assert r_deleted.status_code == 200
    b_deleted = r_deleted.json()
    assert b_deleted["status"] == "NOT_FOUND"
    assert b_deleted["expiresAt"] is None
    assert b_deleted["authoritativeProof"] is False
    assert b_deleted["absenceProvesNotExecuted"] is False


def test_chat_send_message_and_space_proposal_receipts(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
    api: TestClient,
) -> None:
    headers = _auth(tenant["token"])
    space_id = str(uuid.uuid4())
    channel_id = str(uuid.uuid4())
    msg_id = str(uuid.uuid4())
    proposal_id = str(uuid.uuid4())
    msg_key = f"chat-msg-{secrets.token_hex(8)}"
    prop_key = f"space-prop-{secrets.token_hex(8)}"

    with dbs["owner"].tx() as c:
        c.execute(
            "INSERT INTO agent.ui_spaces (id, tenant_id, owner_user_id, workspace_id, kind, name)"
            " VALUES (%s, %s, %s, %s, 'personal', 'Personal')",
            (space_id, tenant["tenantId"], tenant["userId"], tenant["workspaceId"]),
        )
        c.execute(
            "INSERT INTO agent.ui_channels"
            " (id, space_id, tenant_id, owner_user_id, workspace_id, kind, name, is_default)"
            " VALUES (%s, %s, %s, %s, %s, 'main', 'General', true)",
            (channel_id, space_id, tenant["tenantId"], tenant["userId"], tenant["workspaceId"]),
        )
        c.execute(
            "INSERT INTO agent.ui_messages"
            " (id, space_id, channel_id, tenant_id, owner_user_id, workspace_id, role, content, idempotency_key)"
            " VALUES (%s, %s, %s, %s, %s, %s, 'user', 'SECRET_CHAT_TEXT_123', %s)",
            (msg_id, space_id, channel_id, tenant["tenantId"], tenant["userId"], tenant["workspaceId"], msg_key),
        )
        c.execute(
            "INSERT INTO agent.ui_space_proposals"
            " (id, tenant_id, owner_user_id, workspace_id, source_channel_id, idempotency_key, title)"
            " VALUES (%s, %s, %s, %s, %s, %s, 'Promote to Space')",
            (proposal_id, tenant["tenantId"], tenant["userId"], tenant["workspaceId"], channel_id, prop_key),
        )

    r_msg = api.get(f"/v1/idempotency/receipts/{msg_key}?operationName=chat.send_message", headers=headers)
    assert r_msg.status_code == 200
    b_msg = r_msg.json()
    assert b_msg["status"] == "COMMITTED"
    assert b_msg["httpStatus"] == 201
    assert b_msg["resourceId"] == msg_id
    assert b_msg["completedAt"] is not None
    assert b_msg["authoritativeProof"] is True
    assert b_msg["absenceProvesNotExecuted"] is False
    assert "SECRET_CHAT_TEXT_123" not in json.dumps(b_msg)

    r_prop = api.get(f"/v1/idempotency/receipts/{prop_key}?operationName=space.proposal", headers=headers)
    assert r_prop.status_code == 200
    b_prop = r_prop.json()
    assert b_prop["status"] == "COMMITTED"
    assert b_prop["httpStatus"] == 201
    assert b_prop["resourceId"] == proposal_id
    assert b_prop["completedAt"] is not None
    assert b_prop["authoritativeProof"] is True

    # Same-tenant other user cannot see ui_messages or ui_space_proposals receipts
    other_user = admin.add_user(pg.owner, tenant["tenantId"])
    r_other = api.get(
        f"/v1/idempotency/receipts/{msg_key}?operationName=chat.send_message",
        headers=_auth(other_user["token"]),
    )
    assert r_other.status_code == 200
    assert r_other.json()["status"] == "NOT_FOUND"


def test_approval_decision_receipt_and_task_dto_decided_by(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
    api: TestClient,
) -> None:
    headers = _auth(tenant["token"])
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    created = commands.submit_task(dbs["api"], scope, "approval receipt test")
    task_id = created["taskId"]
    run_id = created["runId"]

    # Non-UUID operation_key for approval.decision MUST return NOT_FOUND (not 500)
    r_non_uuid = api.get("/v1/idempotency/receipts/not-a-uuid?operationName=approval.decision", headers=headers)
    assert r_non_uuid.status_code == 200
    assert r_non_uuid.json()["status"] == "NOT_FOUND"
    assert r_non_uuid.json()["authoritativeProof"] is False

    # Seed a PENDING tool_intent + approval_record
    intent_id = str(uuid.uuid4())
    approval_id = str(uuid.uuid4())
    with dbs["owner"].tx() as c:
        c.execute(
            "INSERT INTO agent.tool_intents"
            " (tenant_id, id, task_id, run_id, tool_key, invocation_key, request_sha256,"
            "  safe_arguments_json, risk_class, goal_revision, status_code)"
            " VALUES (%s, %s, %s, %s, 'email.send', %s, %s, '{}'::jsonb, 'external_irreversible', 1, 'PENDING_APPROVAL')",
            (tenant["tenantId"], intent_id, task_id, run_id, f"inv-{secrets.token_hex(4)}", SAMPLE_SHA),
        )
        c.execute(
            "INSERT INTO agent.approval_records"
            " (tenant_id, id, tool_intent_id, task_id, run_id, owner_user_id, tool_key,"
            "  request_sha256, goal_revision, safe_summary, decision_code, expires_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, 'email.send', %s, 1, 'Send email', 'PENDING',"
            "  now() + interval '1 hour')",
            (tenant["tenantId"], approval_id, intent_id, task_id, run_id, tenant["userId"], SAMPLE_SHA),
        )

    # 1. PENDING -> IN_PROGRESS + task DTO decidedBy is None
    r_pending = api.get(f"/v1/idempotency/receipts/{approval_id}?operationName=approval.decision", headers=headers)
    assert r_pending.status_code == 200
    b_pending = r_pending.json()
    assert b_pending["status"] == "IN_PROGRESS"
    assert b_pending["resourceId"] == approval_id
    assert b_pending["authoritativeProof"] is True
    assert b_pending["absenceProvesNotExecuted"] is False
    assert b_pending["approval"] == {
        "id": approval_id,
        "decision": "PENDING",
        "decidedBy": None,
        "recordVersion": 1,
        "requestSha256": SAMPLE_SHA,
        "goalRevision": 1,
        "expired": False,
    }

    task_before = api.get(f"/v1/tasks/{task_id}", headers=headers)
    assert task_before.status_code == 200
    approvals_before = task_before.json()["approvals"]
    assert len(approvals_before) == 1
    assert approvals_before[0]["id"] == approval_id
    assert approvals_before[0]["decision"] == "PENDING"
    assert approvals_before[0]["decidedBy"] is None

    # 2. Approve via real command -> COMMITTED + decidedBy populated in both receipt & task DTO
    commands.decide_approval(
        dbs["api"],
        scope,
        approval_id,
        "APPROVED",
        SAMPLE_SHA,
        1,
    )

    r_approved = api.get(f"/v1/idempotency/receipts/{approval_id}?operationName=approval.decision", headers=headers)
    assert r_approved.status_code == 200
    b_approved = r_approved.json()
    assert b_approved["status"] == "COMMITTED"
    assert b_approved["httpStatus"] == 200
    assert b_approved["resourceId"] == approval_id
    assert b_approved["completedAt"] is not None
    assert b_approved["authoritativeProof"] is True
    assert b_approved["approval"] == {
        "id": approval_id,
        "decision": "APPROVED",
        "decidedBy": tenant["userId"],
        "recordVersion": 2,
        "requestSha256": SAMPLE_SHA,
        "goalRevision": 1,
        "expired": False,
    }

    task_after = api.get(f"/v1/tasks/{task_id}", headers=headers)
    assert task_after.status_code == 200
    approvals_after = task_after.json()["approvals"]
    assert len(approvals_after) == 1
    assert approvals_after[0]["decision"] == "APPROVED"
    assert approvals_after[0]["decidedBy"] == tenant["userId"]

    # Cross-user isolation on approval receipt
    other_user = admin.add_user(pg.owner, tenant["tenantId"])
    r_other = api.get(
        f"/v1/idempotency/receipts/{approval_id}?operationName=approval.decision",
        headers=_auth(other_user["token"]),
    )
    assert r_other.status_code == 200
    assert r_other.json()["status"] == "NOT_FOUND"

    # 3. EXPIRED approval (PENDING with expires_at <= now()) -> EXPIRED
    exp_intent_id = str(uuid.uuid4())
    exp_approval_id = str(uuid.uuid4())
    with dbs["owner"].tx() as c:
        c.execute(
            "INSERT INTO agent.tool_intents"
            " (tenant_id, id, task_id, run_id, tool_key, invocation_key, request_sha256,"
            "  safe_arguments_json, risk_class, goal_revision, status_code)"
            " VALUES (%s, %s, %s, %s, 'email.send', %s, %s, '{}'::jsonb, 'external_irreversible', 1, 'PENDING_APPROVAL')",
            (tenant["tenantId"], exp_intent_id, task_id, run_id, f"inv-{secrets.token_hex(4)}", SAMPLE_SHA),
        )
        c.execute(
            "INSERT INTO agent.approval_records"
            " (tenant_id, id, tool_intent_id, task_id, run_id, owner_user_id, tool_key,"
            "  request_sha256, goal_revision, safe_summary, decision_code, expires_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, 'email.send', %s, 1, 'Expired email', 'PENDING',"
            "  now() - interval '5 minutes')",
            (tenant["tenantId"], exp_approval_id, exp_intent_id, task_id, run_id, tenant["userId"], SAMPLE_SHA),
        )

    r_exp = api.get(f"/v1/idempotency/receipts/{exp_approval_id}?operationName=approval.decision", headers=headers)
    assert r_exp.status_code == 200
    b_exp = r_exp.json()
    assert b_exp["status"] == "EXPIRED"
    assert b_exp["authoritativeProof"] is True
    assert b_exp["approval"]["expired"] is True
    assert b_exp["approval"]["decision"] == "PENDING"


def test_skill_marketplace_multimodal_and_artifact_receipts(
    dbs: dict[str, Database],
    tenant: dict[str, str],
    api: TestClient,
) -> None:
    headers = _auth(tenant["token"])
    tid = tenant["tenantId"]
    uid = tenant["userId"]
    wid = tenant["workspaceId"]

    skill_req_id = f"skill-req-{secrets.token_hex(6)}"
    skill_receipt_id = str(uuid.uuid4())
    skill_install_id = str(uuid.uuid4())

    mkt_running_key = f"mkt-run-{secrets.token_hex(6)}"
    mkt_failed_key = f"mkt-fail-{secrets.token_hex(6)}"
    mkt_running_id = str(uuid.uuid4())
    mkt_failed_id = str(uuid.uuid4())

    mmi_open_key = f"mmi-open-{secrets.token_hex(6)}"
    mmi_exp_key = f"mmi-exp-{secrets.token_hex(6)}"
    mmi_open_id = str(uuid.uuid4())
    mmi_exp_id = str(uuid.uuid4())

    art_job_key = f"art-job-{secrets.token_hex(6)}"
    art_job_id = str(uuid.uuid4())

    with dbs["owner"].tx() as c:
        c.execute(
            "INSERT INTO agent.skill_receipts"
            " (id, tenant_id, actor_user_id, request_id, payload_sha256, action, installation_id, result, created_at)"
            " VALUES (%s, %s, %s, %s, %s, 'install', %s, '{\"secret\":\"nope\"}'::jsonb, now())",
            (skill_receipt_id, tid, uid, skill_req_id, SAMPLE_SHA, skill_install_id),
        )
        c.execute(
            "INSERT INTO agent.marketplace_jobs"
            " (id, tenant_id, owner_user_id, workspace_id, kind, status, idempotency_key, request_sha256, target_ref)"
            " VALUES (%s, %s, %s, %s, 'mcp_register', 'running', %s, %s, 'demo-mcp')",
            (mkt_running_id, tid, uid, wid, mkt_running_key, SAMPLE_SHA),
        )
        c.execute(
            "INSERT INTO agent.marketplace_jobs"
            " (id, tenant_id, owner_user_id, workspace_id, kind, status, idempotency_key, request_sha256, target_ref)"
            " VALUES (%s, %s, %s, %s, 'mcp_register', 'failed', %s, %s, 'demo-mcp-fail')",
            (mkt_failed_id, tid, uid, wid, mkt_failed_key, SAMPLE_SHA),
        )
        c.execute(
            "INSERT INTO agent.mmi_upload_sessions"
            " (tenant_id, id, owner_user_id, workspace_id, original_filename, declared_media_type,"
            "  expected_bytes, content_sha256, idempotency_key, state, created_at, expires_at)"
            " VALUES (%s, %s, %s, %s, 'doc.pdf', 'application/pdf', 1024, %s, %s, 'open',"
            "  now(), now() + interval '1 hour')",
            (tid, mmi_open_id, uid, wid, SAMPLE_SHA, mmi_open_key),
        )
        c.execute(
            "INSERT INTO agent.mmi_upload_sessions"
            " (tenant_id, id, owner_user_id, workspace_id, original_filename, declared_media_type,"
            "  expected_bytes, content_sha256, idempotency_key, state, created_at, expires_at)"
            " VALUES (%s, %s, %s, %s, 'old.pdf', 'application/pdf', 1024, %s, %s, 'open',"
            "  now() - interval '2 hours', now() - interval '1 hour')",
            (tid, mmi_exp_id, uid, wid, SAMPLE_SHA, mmi_exp_key),
        )
        c.execute(
            "INSERT INTO agent.generated_artifact_jobs"
            " (tenant_id, id, owner_user_id, workspace_id, idempotency_key, request_digest, format, status)"
            " VALUES (%s, %s, %s, %s, %s, %s, 'html', 'failed')",
            (tid, art_job_id, uid, wid, art_job_key, SAMPLE_SHA),
        )

    # skill.lifecycle
    r_skill = api.get(f"/v1/idempotency/receipts/{skill_req_id}?operationName=skill.lifecycle", headers=headers)
    assert r_skill.status_code == 200
    assert r_skill.json()["status"] == "COMMITTED"
    assert r_skill.json()["resourceId"] == skill_install_id
    assert "nope" not in r_skill.text

    # marketplace.job running & failed
    r_mkt_run = api.get(f"/v1/idempotency/receipts/{mkt_running_key}?operationName=marketplace.job", headers=headers)
    assert r_mkt_run.status_code == 200
    assert r_mkt_run.json()["status"] == "IN_PROGRESS"
    assert r_mkt_run.json()["jobStatus"] == "running"

    r_mkt_fail = api.get(f"/v1/idempotency/receipts/{mkt_failed_key}?operationName=marketplace.job", headers=headers)
    assert r_mkt_fail.status_code == 200
    assert r_mkt_fail.json()["status"] == "COMMITTED"
    assert r_mkt_fail.json()["httpStatus"] == 409
    assert r_mkt_fail.json()["jobStatus"] == "failed"

    # multimodal.upload open & expired
    r_mmi_open = api.get(f"/v1/idempotency/receipts/{mmi_open_key}?operationName=multimodal.upload", headers=headers)
    assert r_mmi_open.status_code == 200
    assert r_mmi_open.json()["status"] == "IN_PROGRESS"

    r_mmi_exp = api.get(f"/v1/idempotency/receipts/{mmi_exp_key}?operationName=multimodal.upload", headers=headers)
    assert r_mmi_exp.status_code == 200
    assert r_mmi_exp.json()["status"] == "EXPIRED"

    # multimodal.job missing non-hex non-uuid -> NOT_FOUND
    r_mmi_job = api.get("/v1/idempotency/receipts/nonexistent-key?operationName=multimodal.job", headers=headers)
    assert r_mmi_job.status_code == 200
    assert r_mmi_job.json()["status"] == "NOT_FOUND"

    # artifact.job failed
    r_art = api.get(f"/v1/idempotency/receipts/{art_job_key}?operationName=artifact.job", headers=headers)
    assert r_art.status_code == 200
    assert r_art.json()["status"] == "COMMITTED"
    assert r_art.json()["httpStatus"] == 409
    assert r_art.json()["jobStatus"] == "failed"
    assert r_art.json()["resourceId"] == art_job_id


def test_ui_v2_capability_receipt_requires_extension_id_and_returns_rich_identity_pg15(
    dbs: dict[str, Database],
    tenant: dict[str, str],
    api: TestClient,
) -> None:
    from aiagent_core.ui_customization_v2 import PostgresUiCustomizationV2Store

    headers = _auth(tenant["token"])
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    store = PostgresUiCustomizationV2Store(dbs["api"])
    op_key = f"op-rich-{secrets.token_hex(6)}"

    # Missing or blank extensionId MUST fail closed with 400 EXTENSION_ID_REQUIRED
    r_missing = api.get(f"/v1/idempotency/receipts/{op_key}?operationName=ui.v2.capability", headers=headers)
    assert r_missing.status_code == 400
    assert r_missing.json()["detail"]["error"] == "EXTENSION_ID_REQUIRED"

    r_blank = api.get(
        f"/v1/idempotency/receipts/{op_key}?operationName=ui.v2.capability&extensionId=%20%20",
        headers=headers,
    )
    assert r_blank.status_code == 400
    assert r_blank.json()["detail"]["error"] == "EXTENSION_ID_REQUIRED"

    # Seed two extensions with the SAME operationKey
    sha_a = "a" * 64
    sha_b = "b" * 64
    art_a = "1" * 64
    art_b = "2" * 64
    store.acquire_idempotency(
        scope,
        extension_id="ext.alpha",
        idempotency_key=op_key,
        capability_id="chat.messages.send",
        payload_sha256=sha_a,
        artifact_sha256=art_a,
    )
    assert store.complete_idempotency(
        scope,
        extension_id="ext.alpha",
        idempotency_key=op_key,
        capability_id="chat.messages.send",
        payload_sha256=sha_a,
        artifact_sha256=art_a,
        envelope={"result": {"messageId": "msg-alpha"}},
    )
    store.acquire_idempotency(
        scope,
        extension_id="ext.beta",
        idempotency_key=op_key,
        capability_id="chat.messages.send",
        payload_sha256=sha_b,
        artifact_sha256=art_b,
    )
    assert store.complete_idempotency(
        scope,
        extension_id="ext.beta",
        idempotency_key=op_key,
        capability_id="chat.messages.send",
        payload_sha256=sha_b,
        artifact_sha256=art_b,
        envelope={"result": {"messageId": "msg-beta"}},
    )

    r_alpha = api.get(
        f"/v1/idempotency/receipts/{op_key}?operationName=ui.v2.capability&extensionId=ext.alpha",
        headers=headers,
    )
    assert r_alpha.status_code == 200, r_alpha.text
    b_alpha = r_alpha.json()
    assert b_alpha["status"] == "COMMITTED"
    assert b_alpha["operationName"] == "ui.v2.capability"
    assert b_alpha["operationKey"] == op_key
    assert b_alpha["extensionId"] == "ext.alpha"
    assert b_alpha["capabilityId"] == "chat.messages.send"
    assert b_alpha["operationId"] == op_key
    assert b_alpha["payloadSha256"] == sha_a
    assert b_alpha["artifactSha256"] == art_a
    assert b_alpha["scope"] == {
        "tenantId": tenant["tenantId"],
        "userId": tenant["userId"],
        "workspaceId": tenant["workspaceId"],
    }
    assert b_alpha["resourceId"] == "msg-alpha"
    assert b_alpha["authoritativeProof"] is True
    assert b_alpha["absenceProvesNotExecuted"] is False
    assert b_alpha["outcomeClassification"] == "COMMITTED_SUCCESS"

    r_beta = api.get(
        f"/v1/idempotency/receipts/{op_key}?operationName=ui.v2.capability&extensionId=ext.beta",
        headers=headers,
    )
    assert r_beta.status_code == 200, r_beta.text
    b_beta = r_beta.json()
    assert b_beta["extensionId"] == "ext.beta"
    assert b_beta["resourceId"] == "msg-beta"
    assert b_beta["payloadSha256"] == sha_b
    assert b_beta["artifactSha256"] == art_b

    # Non-existent extension returns NOT_FOUND with authoritativeProof=False and never COMMITTED_SUCCESS
    r_none = api.get(
        f"/v1/idempotency/receipts/{op_key}?operationName=ui.v2.capability&extensionId=ext.unknown",
        headers=headers,
    )
    assert r_none.status_code == 200
    b_none = r_none.json()
    assert b_none["status"] == "NOT_FOUND"
    assert b_none["authoritativeProof"] is False
    assert b_none["absenceProvesNotExecuted"] is False
    assert b_none["outcomeClassification"] != "COMMITTED_SUCCESS"
