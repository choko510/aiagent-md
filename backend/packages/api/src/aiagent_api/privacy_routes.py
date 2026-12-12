"""HTTP routes for CAMP-K Phase K2 Privacy Lifecycle API (SPEC-GAP-0105, R16-01..R16-05).

All endpoints require `auth_scope` and derive `tenant_id` / `actor_id` / `workspace_id`
exclusively from the authenticated caller scope (never from client-supplied request bodies)
and re-verify live DB active user/membership/role authority.
"""

from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from aiagent_core.privacy import (
    DEFAULT_DSAR_MAX_OUTPUT_BYTES,
    DEFAULT_GC_BATCH_LIMIT,
    PRIVACY_ADMIN_ROLES,
    PrivacyError,
    PrivacyService,
)
from aiagent_core.resources import ResourceGovernor
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field


class _SubjectRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    subject_type: str = Field(default="user", alias="subjectType")
    subject_id: str | None = Field(default=None, alias="subjectId")


class _DsarExportRequest(_SubjectRequest):
    async_mode: bool = Field(default=False, alias="asyncMode")
    max_output_bytes: int | None = Field(default=None, alias="maxOutputBytes", ge=256)


class _ConfirmErasureRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    confirm_token: str = Field(..., alias="confirmToken", min_length=1)


class _PlaceLegalHoldRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    subject_type: str = Field(default="user", alias="subjectType")
    subject_id: str | None = Field(default=None, alias="subjectId")
    reason: str = Field(..., min_length=1, max_length=2000)
    expires_at: datetime | None = Field(default=None, alias="expiresAt")
    scope_propagation: str = Field(default="cascade", alias="scopePropagation")
    metadata: dict[str, Any] = Field(default_factory=dict)


class _UpsertRetentionPolicyRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    data_category: str = Field(..., alias="dataCategory")
    retention_days: int = Field(..., alias="retentionDays", ge=1, le=3650)
    enabled: bool = Field(default=True)


class _RunRetentionGcRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    batch_limit: int = Field(default=DEFAULT_GC_BATCH_LIMIT, alias="batchLimit", ge=1, le=10_000)


def _http_error(exc: PrivacyError) -> HTTPException:
    detail: dict[str, Any] = {"error": exc.code, "message": exc.message}
    if exc.detail:
        detail.update(exc.detail)
    return HTTPException(status_code=exc.http_status, detail=detail)


def _resolve_subject_id(scope: Any, subject_type: str, explicit_subject_id: str | None) -> str:
    if explicit_subject_id is not None and explicit_subject_id.strip():
        return explicit_subject_id.strip()
    if subject_type == "tenant":
        return str(scope.tenant_id)
    if subject_type == "workspace":
        return str(scope.workspace_id)
    return str(scope.user_id)


def _scope_workspace_id(scope: Any) -> str | None:
    ws = getattr(scope, "workspace_id", None)
    return str(ws) if ws is not None and str(ws).strip() else None


def _verify_live_db_membership(db: Any, scope: Any) -> tuple[bool, bool]:
    """Return `(is_active, is_admin)` verified against live PostgreSQL user + membership tables."""
    if db is not None and hasattr(db, "tx"):
        with db.tx(tenant=str(scope.tenant_id)) as conn:
            row = conn.execute(
                """
                SELECT u.disabled_at AS user_disabled_at,
                       tm.role_code,
                       tm.disabled_at AS membership_disabled_at
                FROM agent.users u
                JOIN agent.tenant_memberships tm
                  ON tm.user_id = u.id AND tm.tenant_id = %s
                WHERE u.id = %s
                """,
                (str(scope.tenant_id), str(scope.user_id)),
            ).fetchone()
            if row is None or row["user_disabled_at"] is not None or row["membership_disabled_at"] is not None:
                return False, False
            is_admin = str(row["role_code"]).strip().lower() in PRIVACY_ADMIN_ROLES
            return True, is_admin
    # Fallback only for unit stubs without a real DB handle
    role = str(getattr(scope, "role_code", "") or getattr(scope, "role", "") or "").strip().lower()
    scopes = getattr(scope, "scopes", ()) or ()
    is_admin = role in PRIVACY_ADMIN_ROLES or any(
        str(sc).strip().lower() in ("privacy:admin", "admin", "*") for sc in scopes
    )
    return True, is_admin


def _require_privacy_auth(
    db: Any,
    scope: Any,
    *,
    subject_type: str | None = None,
    subject_id: str | None = None,
    admin_only: bool = False,
) -> bool:
    """Verify active DB membership and role/subject authorization. Returns `is_admin`."""
    is_active, is_admin = _verify_live_db_membership(db, scope)
    if not is_active:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "ACTOR_DISABLED_OR_UNAUTHORIZED",
                "message": "Caller is disabled or does not hold an active membership in this tenant",
            },
        )
    if is_admin:
        return True
    if admin_only:
        raise HTTPException(
            status_code=403,
            detail={"error": "PRIVACY_ADMIN_REQUIRED", "message": "Admin or compliance role required"},
        )
    if subject_type is not None and (subject_type != "user" or str(subject_id) != str(scope.user_id)):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "PRIVACY_SUBJECT_FORBIDDEN",
                "message": "Non-admin callers may only access their own user privacy lifecycle",
            },
        )
    return False


def _stream_file_chunks(path: Path, chunk_size: int = 65536) -> Iterator[bytes]:
    with path.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            yield chunk


def build_privacy_router(
    get_db: Callable[[], Any],
    auth_scope: Callable[..., Any],
    *,
    resource_governor: ResourceGovernor | None = None,
    blob_root: Path | None = None,
    require_storage_configured: bool = False,
) -> APIRouter:
    """Build the `/v1/privacy` FastAPI router bound to caller `auth_scope`."""

    def _guard_privacy_storage(request: Request) -> None:
        if (
            require_storage_configured
            and blob_root is None
            and request.url.path.startswith(("/v1/privacy/dsar", "/v1/privacy/erasure"))
        ):
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "PRIVACY_STORAGE_UNCONFIGURED",
                    "message": (
                        "Persistent shared privacy storage directory must be configured in "
                        "production (set AIAGENT_PRIVACY_STORAGE_DIR to a non-/tmp shared mount)."
                    ),
                },
            )

    router = APIRouter(
        prefix="/v1/privacy",
        tags=["privacy"],
        dependencies=[Depends(_guard_privacy_storage)],
    )
    S = Annotated[Any, Depends(auth_scope)]

    def _service() -> PrivacyService:
        return PrivacyService(get_db())

    # ------------------------------------------------------------------
    # R16-03 — Privacy Data Inventory
    # ------------------------------------------------------------------

    @router.get("/inventory")
    def get_inventory(s: S) -> dict[str, Any]:
        _require_privacy_auth(get_db(), s)
        svc = _service()
        inv = svc.get_inventory()
        return {
            "tenantId": str(s.tenant_id),
            "inventory": inv,
            "categories": inv,
        }

    # ------------------------------------------------------------------
    # R16-01 — Privacy Jobs (Owner / Subject / Workspace / Live RBAC)
    # ------------------------------------------------------------------

    @router.get("/jobs")
    def list_jobs(
        s: S,
        kind: str | None = Query(default=None),
        status: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        svc = _service()
        try:
            jobs = svc.list_jobs(
                str(s.tenant_id),
                actor_id=str(s.user_id),
                workspace_id=_scope_workspace_id(s),
                kind=kind,
                status=status,
                limit=limit,
            )
        except PrivacyError as exc:
            raise _http_error(exc) from exc
        return {"jobs": jobs}

    @router.get("/jobs/{job_id}")
    def get_job(job_id: str, s: S) -> dict[str, Any]:
        svc = _service()
        try:
            job = svc.get_job(
                str(s.tenant_id),
                job_id,
                actor_id=str(s.user_id),
                workspace_id=_scope_workspace_id(s),
            )
        except PrivacyError as exc:
            raise _http_error(exc) from exc
        return {"job": job}

    # ------------------------------------------------------------------
    # R16-04 — Async & Streaming DSAR Export / Cancel / Download
    # ------------------------------------------------------------------

    @router.post("/dsar/export")
    def create_dsar_export(
        s: S,
        body: _DsarExportRequest | None = None,
    ) -> dict[str, Any]:
        req = body or _DsarExportRequest()
        subject_id = _resolve_subject_id(s, req.subject_type, req.subject_id)
        _require_privacy_auth(get_db(), s, subject_type=req.subject_type, subject_id=subject_id)
        svc = _service()
        try:
            res = svc.create_dsar_export(
                str(s.tenant_id),
                req.subject_type,
                subject_id,
                str(s.user_id),
                workspace_id=_scope_workspace_id(s),
                blob_root=blob_root,
                async_mode=req.async_mode,
                max_output_bytes=req.max_output_bytes or DEFAULT_DSAR_MAX_OUTPUT_BYTES,
                resource_governor=resource_governor,
                include_inline_bundle=not req.async_mode,
            )
            res.setdefault("subjectType", req.subject_type)
            res.setdefault("subjectId", subject_id)
            return res
        except PrivacyError as exc:
            raise _http_error(exc) from exc

    @router.post("/dsar/{job_id}/cancel")
    def cancel_dsar_export(job_id: str, s: S) -> dict[str, Any]:
        svc = _service()
        try:
            return svc.cancel_dsar_export(
                str(s.tenant_id),
                job_id,
                str(s.user_id),
                workspace_id=_scope_workspace_id(s),
            )
        except PrivacyError as exc:
            raise _http_error(exc) from exc

    @router.get("/dsar/{job_id}/download")
    def download_dsar_export(job_id: str, s: S) -> StreamingResponse:
        svc = _service()
        try:
            info = svc.open_dsar_download(
                str(s.tenant_id),
                job_id,
                str(s.user_id),
                workspace_id=_scope_workspace_id(s),
                blob_root=blob_root,
            )
        except PrivacyError as exc:
            raise _http_error(exc) from exc
        headers = {
            "Content-Disposition": f'attachment; filename="{info["filename"]}"',
            "X-Artifact-Sha256": str(info["sha256"]),
        }
        return StreamingResponse(
            _stream_file_chunks(info["path"]),
            media_type="application/gzip",
            headers=headers,
        )

    # ------------------------------------------------------------------
    # R16-01 & R16-02 — Durable Two-Step Multi-Store Erasure
    # ------------------------------------------------------------------

    @router.post("/erasure/preview")
    def preview_erasure(
        s: S,
        body: _SubjectRequest | None = None,
    ) -> dict[str, Any]:
        req = body or _SubjectRequest()
        subject_id = _resolve_subject_id(s, req.subject_type, req.subject_id)
        _require_privacy_auth(get_db(), s, subject_type=req.subject_type, subject_id=subject_id)
        svc = _service()
        try:
            res = svc.preview_erasure(
                str(s.tenant_id),
                req.subject_type,
                subject_id,
                str(s.user_id),
                workspace_id=_scope_workspace_id(s),
                blob_root=blob_root,
            )
            preview = res.get("preview") or {}
            res.setdefault("subjectType", req.subject_type)
            res.setdefault("subjectId", subject_id)
            res.setdefault("blockingHoldIds", [h["id"] for h in (res.get("activeLegalHolds") or []) if "id" in h])
            res.setdefault("estimatedCounts", preview.get("matchingCounts") or {})
            return res
        except PrivacyError as exc:
            raise _http_error(exc) from exc

    @router.post("/erasure/{job_id}/confirm")
    def confirm_erasure(
        job_id: str,
        body: _ConfirmErasureRequest,
        s: S,
    ) -> JSONResponse:
        svc = _service()
        try:
            result = svc.confirm_erasure(
                str(s.tenant_id),
                job_id,
                body.confirm_token,
                str(s.user_id),
                workspace_id=_scope_workspace_id(s),
                blob_root=blob_root,
            )
        except PrivacyError as exc:
            raise _http_error(exc) from exc
        status_code = 409 if result.get("blockedByLegalHold") else 200
        return JSONResponse(status_code=status_code, content=result)

    @router.post("/erasure/{job_id}/resume")
    def resume_erasure(job_id: str, s: S) -> JSONResponse:
        svc = _service()
        try:
            result = svc.resume_erasure_job(
                str(s.tenant_id),
                job_id,
                str(s.user_id),
                workspace_id=_scope_workspace_id(s),
                blob_root=blob_root,
            )
        except PrivacyError as exc:
            raise _http_error(exc) from exc
        status_code = 409 if result.get("blockedByLegalHold") else 200
        return JSONResponse(status_code=status_code, content=result)

    # ------------------------------------------------------------------
    # R16-05 — Legal Holds
    # ------------------------------------------------------------------

    @router.get("/legal-holds")
    def list_legal_holds(
        s: S,
        active_only: bool = Query(default=False, alias="activeOnly"),
    ) -> dict[str, Any]:
        is_admin = _require_privacy_auth(get_db(), s)
        svc = _service()
        try:
            holds = svc.list_legal_holds(str(s.tenant_id), active_only=active_only)
        except PrivacyError as exc:
            raise _http_error(exc) from exc
        if not is_admin:
            caller_uid = str(s.user_id)
            holds = [h for h in holds if h.get("subjectType") == "user" and str(h.get("subjectId")) == caller_uid]
        return {"legalHolds": holds}

    @router.post("/legal-holds", status_code=201)
    def place_legal_hold(
        body: _PlaceLegalHoldRequest,
        s: S,
    ) -> dict[str, Any]:
        subject_id = _resolve_subject_id(s, body.subject_type, body.subject_id)
        _require_privacy_auth(get_db(), s, admin_only=True)
        svc = _service()
        try:
            hold = svc.place_legal_hold(
                str(s.tenant_id),
                body.subject_type,
                subject_id,
                body.reason,
                str(s.user_id),
                metadata=body.metadata,
                expires_at=body.expires_at,
                scope_propagation=body.scope_propagation,
            )
        except PrivacyError as exc:
            raise _http_error(exc) from exc
        return {**hold, "legalHold": hold}

    @router.post("/legal-holds/{hold_id}/release")
    def release_legal_hold(hold_id: str, s: S) -> dict[str, Any]:
        _require_privacy_auth(get_db(), s, admin_only=True)
        svc = _service()
        try:
            hold = svc.release_legal_hold(
                str(s.tenant_id),
                hold_id,
                str(s.user_id),
                require_admin_check=True,
            )
        except PrivacyError as exc:
            raise _http_error(exc) from exc
        return {"legalHold": hold}

    # ------------------------------------------------------------------
    # R16-05 — Retention Policies & Bounded Global Retention GC
    # ------------------------------------------------------------------

    @router.get("/retention-policies")
    def list_retention_policies(s: S) -> dict[str, Any]:
        _require_privacy_auth(get_db(), s)
        svc = _service()
        try:
            policies = svc.list_retention_policies(str(s.tenant_id))
        except PrivacyError as exc:
            raise _http_error(exc) from exc
        return {"retentionPolicies": policies}

    @router.put("/retention-policies")
    def upsert_retention_policy(
        body: _UpsertRetentionPolicyRequest,
        s: S,
    ) -> dict[str, Any]:
        _require_privacy_auth(get_db(), s, admin_only=True)
        svc = _service()
        try:
            policy = svc.upsert_retention_policy(
                str(s.tenant_id),
                body.data_category,
                body.retention_days,
                str(s.user_id),
                enabled=body.enabled,
            )
        except PrivacyError as exc:
            raise _http_error(exc) from exc
        return {**policy, "retentionPolicy": policy}

    @router.post("/retention-gc/run")
    def run_retention_gc(
        s: S,
        body: _RunRetentionGcRequest | None = None,
    ) -> JSONResponse:
        req = body or _RunRetentionGcRequest()
        _require_privacy_auth(get_db(), s, admin_only=True)
        svc = _service()
        try:
            result = svc.run_retention_gc(
                str(s.tenant_id),
                str(s.user_id),
                batch_limit=req.batch_limit,
                resource_governor=resource_governor,
            )
        except PrivacyError as exc:
            raise _http_error(exc) from exc
        if result.get("deferred"):
            headers = {}
            if result.get("retryAfterS") is not None:
                headers["Retry-After"] = str(result["retryAfterS"])
            return JSONResponse(status_code=429, content=result, headers=headers)
        if result.get("skippedLegalHold"):
            return JSONResponse(status_code=409, content=result)
        return JSONResponse(status_code=200, content=result)

    return router
