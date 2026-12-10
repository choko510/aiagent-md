"""Read-only Backend Idempotency & Receipt Verification API (R11-Final).

Exposes `GET /v1/idempotency/receipts/{operation_key}?operationName=<name>` over
existing authoritative PostgreSQL tables with strict tenant + actor/owner isolation,
zero mutations, and zero raw payload / secret leakage.
"""

import asyncio
import re
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from aiagent_core.commands import Scope
from aiagent_core.ui_customization_v2 import _build_v2_guard_key, _sanitize_side_effects
from fastapi import APIRouter, Depends, HTTPException, Query

SUPPORTED_OPERATION_NAMES: frozenset[str] = frozenset(
    {
        "task.submit",
        "api.idempotency",
        "chat.send_message",
        "space.proposal",
        "skill.lifecycle",
        "marketplace.job",
        "multimodal.upload",
        "multimodal.job",
        "artifact.job",
        "approval.decision",
        "ui.v2.capability",
    }
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_RESOURCE_ID_MAX_LEN = 128


def _iso(ts: datetime | None) -> str | None:
    return ts.isoformat() if ts is not None else None


def _is_valid_uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True


def _safe_resource_id(response_json: Any) -> str | None:
    """Extract only safe scalar `taskId` or `id` from a stored response envelope."""
    if not isinstance(response_json, dict):
        return None
    for key in ("taskId", "id"):
        raw = response_json.get(key)
        if isinstance(raw, str):
            trimmed = raw.strip()
            if 1 <= len(trimmed) <= _SAFE_RESOURCE_ID_MAX_LEN:
                return trimmed
    return None


def _receipt_payload(
    *,
    status: str,
    operation_name: str,
    operation_key: str,
    http_status: int | None = None,
    resource_id: str | None = None,
    completed_at: datetime | None = None,
    expires_at: datetime | None = None,
    approval: dict[str, Any] | None = None,
    job_status: str | None = None,
    reconciliation_status: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": status,
        "operationName": operation_name,
        "operationKey": operation_key,
        "httpStatus": http_status,
        "resourceId": resource_id,
        "completedAt": _iso(completed_at),
        "expiresAt": _iso(expires_at),
        "authoritativeProof": status
        in ("COMMITTED", "IN_PROGRESS", "OUTCOME_UNKNOWN", "EXPIRED", "RECONCILED_NOT_EXECUTED"),
        "absenceProvesNotExecuted": False,
        "approval": approval,
    }
    if job_status is not None:
        payload["jobStatus"] = job_status
    if reconciliation_status is not None:
        payload["reconciliationStatus"] = reconciliation_status
    return payload


def _not_found(operation_name: str, operation_key: str) -> dict[str, Any]:
    return _receipt_payload(
        status="NOT_FOUND",
        operation_name=operation_name,
        operation_key=operation_key,
    )


def _lookup_api_idempotency(
    c: Any,
    s: Scope,
    operation_name: str,
    operation_key: str,
) -> dict[str, Any]:
    if operation_name == "api.idempotency":
        row = c.execute(
            "SELECT response_http_status, response_json, completed_at, expires_at,"
            " (expires_at <= now()) AS is_expired"
            " FROM agent.api_idempotency"
            " WHERE tenant_id = %s AND actor_user_id = %s AND operation_key = %s"
            " ORDER BY (operation_name = %s) DESC, created_at DESC"
            " LIMIT 1",
            (s.tenant_id, s.user_id, operation_key, operation_name),
        ).fetchone()
    else:
        row = c.execute(
            "SELECT response_http_status, response_json, completed_at, expires_at,"
            " (expires_at <= now()) AS is_expired"
            " FROM agent.api_idempotency"
            " WHERE tenant_id = %s AND actor_user_id = %s AND operation_name = %s AND operation_key = %s"
            " LIMIT 1",
            (s.tenant_id, s.user_id, operation_name, operation_key),
        ).fetchone()

    if row is None:
        return _not_found(operation_name, operation_key)
    if bool(row["is_expired"]):
        return _receipt_payload(
            status="EXPIRED",
            operation_name=operation_name,
            operation_key=operation_key,
            completed_at=row["completed_at"],
            expires_at=row["expires_at"],
        )
    if row["completed_at"] is not None:
        http_status = int(row["response_http_status"]) if row["response_http_status"] is not None else 200
        return _receipt_payload(
            status="COMMITTED",
            operation_name=operation_name,
            operation_key=operation_key,
            http_status=http_status,
            resource_id=_safe_resource_id(row["response_json"]),
            completed_at=row["completed_at"],
            expires_at=row["expires_at"],
        )
    return _receipt_payload(
        status="IN_PROGRESS",
        operation_name=operation_name,
        operation_key=operation_key,
        expires_at=row["expires_at"],
    )


def _lookup_chat_send_message(
    c: Any,
    s: Scope,
    operation_name: str,
    operation_key: str,
) -> dict[str, Any]:
    row = c.execute(
        "SELECT id, created_at"
        " FROM agent.ui_messages"
        " WHERE tenant_id = %s AND owner_user_id = %s AND idempotency_key = %s"
        " ORDER BY created_at DESC"
        " LIMIT 1",
        (s.tenant_id, s.user_id, operation_key),
    ).fetchone()
    if row is None:
        return _not_found(operation_name, operation_key)
    return _receipt_payload(
        status="COMMITTED",
        operation_name=operation_name,
        operation_key=operation_key,
        http_status=201,
        resource_id=str(row["id"]),
        completed_at=row["created_at"],
    )


def _lookup_space_proposal(
    c: Any,
    s: Scope,
    operation_name: str,
    operation_key: str,
) -> dict[str, Any]:
    row = c.execute(
        "SELECT id, created_at"
        " FROM agent.ui_space_proposals"
        " WHERE tenant_id = %s AND owner_user_id = %s AND idempotency_key = %s"
        " LIMIT 1",
        (s.tenant_id, s.user_id, operation_key),
    ).fetchone()
    if row is None:
        return _not_found(operation_name, operation_key)
    return _receipt_payload(
        status="COMMITTED",
        operation_name=operation_name,
        operation_key=operation_key,
        http_status=201,
        resource_id=str(row["id"]),
        completed_at=row["created_at"],
    )


def _lookup_skill_lifecycle(
    c: Any,
    s: Scope,
    operation_name: str,
    operation_key: str,
) -> dict[str, Any]:
    row = c.execute(
        "SELECT id, installation_id, created_at"
        " FROM agent.skill_receipts"
        " WHERE tenant_id = %s AND actor_user_id = %s AND request_id = %s"
        " LIMIT 1",
        (s.tenant_id, s.user_id, operation_key),
    ).fetchone()
    if row is None:
        return _not_found(operation_name, operation_key)
    return _receipt_payload(
        status="COMMITTED",
        operation_name=operation_name,
        operation_key=operation_key,
        http_status=200,
        resource_id=str(row["installation_id"] or row["id"]),
        completed_at=row["created_at"],
    )


def _lookup_marketplace_job(
    c: Any,
    s: Scope,
    operation_name: str,
    operation_key: str,
) -> dict[str, Any]:
    row = c.execute(
        "SELECT id, status, updated_at"
        " FROM agent.marketplace_jobs"
        " WHERE tenant_id = %s AND owner_user_id = %s AND idempotency_key = %s"
        " LIMIT 1",
        (s.tenant_id, s.user_id, operation_key),
    ).fetchone()
    if row is None:
        return _not_found(operation_name, operation_key)
    job_status = str(row["status"])
    if job_status in ("queued", "running"):
        return _receipt_payload(
            status="IN_PROGRESS",
            operation_name=operation_name,
            operation_key=operation_key,
            resource_id=str(row["id"]),
            job_status=job_status,
        )
    return _receipt_payload(
        status="COMMITTED",
        operation_name=operation_name,
        operation_key=operation_key,
        http_status=200 if job_status == "succeeded" else 409,
        resource_id=str(row["id"]),
        completed_at=row["updated_at"],
        job_status=job_status,
    )


def _lookup_multimodal_upload(
    c: Any,
    s: Scope,
    operation_name: str,
    operation_key: str,
) -> dict[str, Any]:
    row = c.execute(
        "SELECT id, state, artifact_id, created_at, expires_at,"
        " (expires_at <= now()) AS is_expired"
        " FROM agent.mmi_upload_sessions"
        " WHERE tenant_id = %s AND owner_user_id = %s AND idempotency_key = %s"
        " LIMIT 1",
        (s.tenant_id, s.user_id, operation_key),
    ).fetchone()
    if row is None:
        return _not_found(operation_name, operation_key)
    state = str(row["state"])
    if state == "completed":
        return _receipt_payload(
            status="COMMITTED",
            operation_name=operation_name,
            operation_key=operation_key,
            http_status=200,
            resource_id=str(row["artifact_id"] or row["id"]),
            completed_at=row["created_at"],
            expires_at=row["expires_at"],
        )
    if bool(row["is_expired"]):
        return _receipt_payload(
            status="EXPIRED",
            operation_name=operation_name,
            operation_key=operation_key,
            resource_id=str(row["id"]),
            expires_at=row["expires_at"],
        )
    if state == "open":
        return _receipt_payload(
            status="IN_PROGRESS",
            operation_name=operation_name,
            operation_key=operation_key,
            resource_id=str(row["id"]),
            expires_at=row["expires_at"],
        )
    return _receipt_payload(
        status="COMMITTED",
        operation_name=operation_name,
        operation_key=operation_key,
        http_status=409,
        resource_id=str(row["id"]),
        completed_at=row["created_at"],
        expires_at=row["expires_at"],
        job_status=state,
    )


def _lookup_multimodal_job(
    c: Any,
    s: Scope,
    operation_name: str,
    operation_key: str,
) -> dict[str, Any]:
    if _SHA256_HEX_RE.fullmatch(operation_key):
        row = c.execute(
            "SELECT id, status, updated_at, expires_at, (expires_at <= now()) AS is_expired"
            " FROM agent.mmi_parse_jobs"
            " WHERE tenant_id = %s AND owner_user_id = %s AND parse_key = %s"
            " LIMIT 1",
            (s.tenant_id, s.user_id, operation_key),
        ).fetchone()
    elif _is_valid_uuid(operation_key):
        row = c.execute(
            "SELECT id, status, updated_at, expires_at, (expires_at <= now()) AS is_expired"
            " FROM agent.mmi_parse_jobs"
            " WHERE tenant_id = %s AND owner_user_id = %s AND id = %s"
            " LIMIT 1",
            (s.tenant_id, s.user_id, operation_key),
        ).fetchone()
    else:
        return _not_found(operation_name, operation_key)

    if row is None:
        return _not_found(operation_name, operation_key)
    job_status = str(row["status"])
    if job_status in ("queued", "leased"):
        if bool(row["is_expired"]):
            return _receipt_payload(
                status="EXPIRED",
                operation_name=operation_name,
                operation_key=operation_key,
                resource_id=str(row["id"]),
                expires_at=row["expires_at"],
                job_status=job_status,
            )
        return _receipt_payload(
            status="IN_PROGRESS",
            operation_name=operation_name,
            operation_key=operation_key,
            resource_id=str(row["id"]),
            expires_at=row["expires_at"],
            job_status=job_status,
        )
    return _receipt_payload(
        status="COMMITTED",
        operation_name=operation_name,
        operation_key=operation_key,
        http_status=200 if job_status == "succeeded" else 409,
        resource_id=str(row["id"]),
        completed_at=row["updated_at"],
        expires_at=row["expires_at"],
        job_status=job_status,
    )


def _lookup_artifact_job(
    c: Any,
    s: Scope,
    operation_name: str,
    operation_key: str,
) -> dict[str, Any]:
    row = c.execute(
        "SELECT id, status, artifact_id, updated_at"
        " FROM agent.generated_artifact_jobs"
        " WHERE tenant_id = %s AND owner_user_id = %s AND idempotency_key = %s"
        " LIMIT 1",
        (s.tenant_id, s.user_id, operation_key),
    ).fetchone()
    if row is None:
        return _not_found(operation_name, operation_key)
    job_status = str(row["status"])
    if job_status == "running":
        return _receipt_payload(
            status="IN_PROGRESS",
            operation_name=operation_name,
            operation_key=operation_key,
            resource_id=str(row["id"]),
            job_status=job_status,
        )
    if job_status == "done":
        return _receipt_payload(
            status="COMMITTED",
            operation_name=operation_name,
            operation_key=operation_key,
            http_status=200,
            resource_id=str(row["artifact_id"] or row["id"]),
            completed_at=row["updated_at"],
            job_status=job_status,
        )
    return _receipt_payload(
        status="COMMITTED",
        operation_name=operation_name,
        operation_key=operation_key,
        http_status=409,
        resource_id=str(row["id"]),
        completed_at=row["updated_at"],
        job_status=job_status,
    )


def _lookup_approval_decision(
    c: Any,
    s: Scope,
    operation_name: str,
    operation_key: str,
) -> dict[str, Any]:
    if not _is_valid_uuid(operation_key):
        return _not_found(operation_name, operation_key)
    row = c.execute(
        "SELECT id, decision_code, decided_by_json, record_version, request_sha256,"
        " goal_revision, expires_at, decided_at, (expires_at <= now()) AS is_expired"
        " FROM agent.approval_records"
        " WHERE tenant_id = %s AND owner_user_id = %s AND id = %s"
        " LIMIT 1",
        (s.tenant_id, s.user_id, operation_key),
    ).fetchone()
    if row is None:
        return _not_found(operation_name, operation_key)

    decision_code = str(row["decision_code"])
    decided_by_raw = row.get("decided_by_json")
    decided_by = (
        str(decided_by_raw["id"]) if isinstance(decided_by_raw, dict) and decided_by_raw.get("id") is not None else None
    )
    is_expired = decision_code == "EXPIRED" or (decision_code == "PENDING" and bool(row["is_expired"]))
    approval_dto: dict[str, Any] = {
        "id": str(row["id"]),
        "decision": decision_code,
        "decidedBy": decided_by,
        "recordVersion": int(row["record_version"]),
        "requestSha256": str(row["request_sha256"]),
        "goalRevision": int(row["goal_revision"]),
        "expired": is_expired,
    }
    if is_expired:
        return _receipt_payload(
            status="EXPIRED",
            operation_name=operation_name,
            operation_key=operation_key,
            resource_id=str(row["id"]),
            completed_at=row["decided_at"],
            expires_at=row["expires_at"],
            approval=approval_dto,
        )
    if decision_code == "PENDING":
        return _receipt_payload(
            status="IN_PROGRESS",
            operation_name=operation_name,
            operation_key=operation_key,
            resource_id=str(row["id"]),
            expires_at=row["expires_at"],
            approval=approval_dto,
        )
    return _receipt_payload(
        status="COMMITTED",
        operation_name=operation_name,
        operation_key=operation_key,
        http_status=200,
        resource_id=str(row["id"]),
        completed_at=row["decided_at"],
        expires_at=row["expires_at"],
        approval=approval_dto,
    )


def _safe_ui_v2_resource_id(rec: dict[str, Any]) -> str | None:
    """Extract only a safe scalar resource ID from a ui_capability_runtime_guard payload."""
    ref = rec.get("downstreamRef")
    if isinstance(ref, str):
        trimmed = ref.strip()
        if 1 <= len(trimmed) <= _SAFE_RESOURCE_ID_MAX_LEN:
            return trimmed
    env = rec.get("envelope")
    result = env.get("result") if isinstance(env, dict) else None
    if isinstance(result, dict):
        for key in ("messageId", "summaryMessageId", "taskId", "id", "channelId"):
            raw = result.get(key)
            if isinstance(raw, str):
                trimmed = raw.strip()
                if 1 <= len(trimmed) <= _SAFE_RESOURCE_ID_MAX_LEN:
                    return trimmed
    return None


def _lookup_ui_v2_capability(
    c: Any,
    s: Scope,
    operation_name: str,
    operation_key: str,
    *,
    extension_id: str | None = None,
) -> dict[str, Any]:
    ext = extension_id.strip() if isinstance(extension_id, str) and extension_id.strip() else None
    if ext is None:
        raise HTTPException(400, detail={"error": "EXTENSION_ID_REQUIRED"})

    scope_obj = {
        "tenantId": str(s.tenant_id),
        "userId": str(s.user_id),
        "workspaceId": str(s.workspace_id),
    }
    guard_key = _build_v2_guard_key(ext, operation_key)
    row = c.execute(
        "SELECT guard_key, payload_json, updated_at, expires_at, (expires_at <= now()) AS is_expired"
        " FROM agent.ui_capability_runtime_guard"
        " WHERE tenant_id = %s AND owner_user_id = %s AND workspace_id = %s"
        "   AND guard_kind = 'idempotency' AND guard_key = %s"
        "   AND NOT starts_with(guard_key, '__confirm_')"
        " LIMIT 1",
        (s.tenant_id, s.user_id, s.workspace_id, guard_key),
    ).fetchone()

    if row is None or not isinstance(row.get("payload_json"), dict):
        nf = _not_found(operation_name, operation_key)
        nf.update(
            {
                "extensionId": ext,
                "capabilityId": None,
                "operationId": operation_key,
                "payloadSha256": None,
                "artifactSha256": None,
                "scope": scope_obj,
                "outcomeClassification": "OUTCOME_UNKNOWN",
            }
        )
        return nf

    rec = dict(row["payload_json"])
    state = str(rec.get("state") or "COMPLETED")
    recon_status = str(rec.get("reconciliationStatus")) if rec.get("reconciliationStatus") is not None else None
    res_id = _safe_ui_v2_resource_id(rec)
    sanitized_se = _sanitize_side_effects(rec.get("sideEffects"))

    identity_fields: dict[str, Any] = {
        "extensionId": str(rec["extensionId"]) if rec.get("extensionId") is not None else ext,
        "capabilityId": str(rec["capabilityId"]) if rec.get("capabilityId") is not None else None,
        "operationId": str(rec.get("operationId") or operation_key),
        "payloadSha256": str(rec["payloadSha256"]) if rec.get("payloadSha256") is not None else None,
        "artifactSha256": str(rec["artifactSha256"]) if rec.get("artifactSha256") is not None else None,
        "scope": scope_obj,
    }
    if sanitized_se is not None:
        identity_fields["sideEffects"] = sanitized_se

    if state == "IN_PROGRESS":
        payload = _receipt_payload(
            status="IN_PROGRESS",
            operation_name=operation_name,
            operation_key=operation_key,
            resource_id=res_id,
            reconciliation_status=recon_status or "PENDING",
        )
        payload.update(identity_fields)
        payload["outcomeClassification"] = "IN_PROGRESS"
        return payload
    if state == "OUTCOME_UNKNOWN":
        payload = _receipt_payload(
            status="OUTCOME_UNKNOWN",
            operation_name=operation_name,
            operation_key=operation_key,
            resource_id=res_id,
            reconciliation_status=recon_status or "PENDING",
        )
        payload.update(identity_fields)
        payload["outcomeClassification"] = "OUTCOME_UNKNOWN"
        return payload
    if state == "RECONCILED_NOT_EXECUTED":
        payload = _receipt_payload(
            status="RECONCILED_NOT_EXECUTED",
            operation_name=operation_name,
            operation_key=operation_key,
            http_status=409,
            resource_id=res_id,
            completed_at=row["updated_at"],
            expires_at=row["expires_at"],
            reconciliation_status=recon_status or "RECONCILED_NOT_EXECUTED",
        )
        payload.update(identity_fields)
        payload["outcomeClassification"] = "COMMITTED_FAILURE"
        return payload
    if bool(row["is_expired"]):
        payload = _receipt_payload(
            status="EXPIRED",
            operation_name=operation_name,
            operation_key=operation_key,
            resource_id=res_id,
            completed_at=row["updated_at"],
            expires_at=row["expires_at"],
            reconciliation_status=recon_status or "NONE",
        )
        payload.update(identity_fields)
        payload["outcomeClassification"] = "OUTCOME_UNKNOWN"
        return payload
    if state == "FAILED" or str(rec.get("outcomeClassification") or "") == "COMMITTED_FAILURE":
        raw_http = rec.get("httpStatus")
        fail_http = (
            int(raw_http) if isinstance(raw_http, int) and not isinstance(raw_http, bool) and raw_http >= 400 else 502
        )
        payload = _receipt_payload(
            status="COMMITTED",
            operation_name=operation_name,
            operation_key=operation_key,
            http_status=fail_http,
            resource_id=res_id,
            completed_at=row["updated_at"],
            expires_at=row["expires_at"],
            reconciliation_status=recon_status or "RECONCILED_FAILED",
        )
        payload.update(identity_fields)
        payload["outcomeClassification"] = "COMMITTED_FAILURE"
        return payload
    payload = _receipt_payload(
        status="COMMITTED",
        operation_name=operation_name,
        operation_key=operation_key,
        http_status=200,
        resource_id=res_id,
        completed_at=row["updated_at"],
        expires_at=row["expires_at"],
        reconciliation_status=recon_status or "NONE",
    )
    payload.update(identity_fields)
    payload["outcomeClassification"] = "COMMITTED_SUCCESS"
    return payload


def build_idempotency_receipt_router(
    get_db: Callable[[], Any],
    scope_dep: Callable[..., Any],
) -> APIRouter:
    router = APIRouter(tags=["idempotency"])
    S = Annotated[Scope, Depends(scope_dep)]

    @router.get("/v1/idempotency/receipts/{operation_key}")
    async def get_idempotency_receipt(
        operation_key: str,
        s: S,
        operationName: str = Query(..., min_length=1, max_length=128),
        extensionId: str | None = Query(default=None, max_length=128),
    ) -> dict[str, Any]:
        op_name = operationName.strip()
        if op_name not in SUPPORTED_OPERATION_NAMES:
            raise HTTPException(400, detail={"error": "UNSUPPORTED_OPERATION_NAME"})

        key = operation_key.strip()
        if not key or len(key) > 200:
            raise HTTPException(400, detail={"error": "INVALID_OPERATION_KEY"})

        if op_name == "ui.v2.capability" and (extensionId is None or not extensionId.strip()):
            raise HTTPException(400, detail={"error": "EXTENSION_ID_REQUIRED"})

        def _query() -> dict[str, Any]:
            with get_db().tx(tenant=s.tenant_id) as c:
                c.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", (str(s.user_id),))
                if op_name in ("task.submit", "api.idempotency"):
                    return _lookup_api_idempotency(c, s, op_name, key)
                if op_name == "chat.send_message":
                    return _lookup_chat_send_message(c, s, op_name, key)
                if op_name == "space.proposal":
                    return _lookup_space_proposal(c, s, op_name, key)
                if op_name == "skill.lifecycle":
                    return _lookup_skill_lifecycle(c, s, op_name, key)
                if op_name == "marketplace.job":
                    return _lookup_marketplace_job(c, s, op_name, key)
                if op_name == "multimodal.upload":
                    return _lookup_multimodal_upload(c, s, op_name, key)
                if op_name == "multimodal.job":
                    return _lookup_multimodal_job(c, s, op_name, key)
                if op_name == "artifact.job":
                    return _lookup_artifact_job(c, s, op_name, key)
                if op_name == "approval.decision":
                    return _lookup_approval_decision(c, s, op_name, key)
                if op_name == "ui.v2.capability":
                    return _lookup_ui_v2_capability(c, s, op_name, key, extension_id=extensionId)
                return _not_found(op_name, key)

        return await asyncio.to_thread(_query)

    return router
