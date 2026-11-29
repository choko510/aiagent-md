"""Skill lifecycle HTTP routes.

The router is intentionally constructed with an injected registry factory and scope dependency so it can be tested
without the main application or a database. Mutations require Idempotency-Key and an explicit expected revision;
installation and enablement are always separate operations.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal
from uuid import UUID

from aiagent_domain.canonical import canonical_json, sha256_hex
from aiagent_skills.contracts import ReleaseState, SkillApproval, SkillRelease
from aiagent_skills.digest import capability_digest
from aiagent_skills.errors import SkillError
from aiagent_skills.policy import validate_requested
from aiagent_skills.registry import SkillRegistry, make_approval
from aiagent_skills.sources import upload_source
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

MAX_UPLOAD_BYTES = 2 * 1024 * 1024
MAX_PREVIEW_BYTES = 64 * 1024
ZIP_TYPES = frozenset({"application/zip", "application/x-zip-compressed", "application/octet-stream"})


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InstallRequest(_Strict):
    expected_content_digest: str = Field(alias="expectedContentDigest", min_length=64, max_length=64)
    policy_revision: str | None = Field(default=None, alias="policyRevision", max_length=128)
    ttl_seconds: int = Field(default=3600, alias="ttlSeconds", ge=1, le=86400)
    approval_id: str | None = Field(default=None, alias="approvalId", max_length=64)


class EnableRequest(_Strict):
    expected_revision: int = Field(alias="expectedRevision", ge=1)
    expected_content_digest: str = Field(alias="expectedContentDigest", min_length=64, max_length=64)
    policy_revision: str | None = Field(default=None, alias="policyRevision", max_length=128)
    ttl_seconds: int = Field(default=3600, alias="ttlSeconds", ge=1, le=86400)
    approval_id: str | None = Field(default=None, alias="approvalId", max_length=64)


class RevisionRequest(_Strict):
    expected_revision: int = Field(alias="expectedRevision", ge=1)


class UpdateRequest(_Strict):
    target_release_id: str = Field(alias="targetReleaseId", min_length=1, max_length=64)
    expected_revision: int = Field(alias="expectedRevision", ge=1)
    expected_content_digest: str = Field(alias="expectedContentDigest", min_length=64, max_length=64)
    enable_after: bool = Field(default=False, alias="enableAfter")
    policy_revision: str | None = Field(default=None, alias="policyRevision", max_length=128)
    ttl_seconds: int = Field(default=3600, alias="ttlSeconds", ge=1, le=86400)
    approval_id: str | None = Field(default=None, alias="approvalId", max_length=64)


class RollbackRequest(_Strict):
    target_release_id: str = Field(alias="targetReleaseId", min_length=1, max_length=64)
    expected_revision: int = Field(alias="expectedRevision", ge=1)
    expected_content_digest: str = Field(alias="expectedContentDigest", min_length=64, max_length=64)
    reenable: bool = Field(default=False)
    policy_revision: str | None = Field(default=None, alias="policyRevision", max_length=128)
    ttl_seconds: int = Field(default=3600, alias="ttlSeconds", ge=1, le=86400)
    approval_id: str | None = Field(default=None, alias="approvalId", max_length=64)


class CreateApprovalRequest(_Strict):
    action: Literal["install", "enable", "update", "rollback"]
    release_id: str = Field(alias="releaseId", min_length=1, max_length=64)
    expected_content_digest: str = Field(alias="expectedContentDigest", min_length=64, max_length=64)
    expected_revision: int = Field(default=0, alias="expectedRevision", ge=0)
    installation_id: str | None = Field(default=None, alias="installationId", max_length=64)
    target_release_id: str | None = Field(default=None, alias="targetReleaseId", max_length=64)
    enable_after: bool = Field(default=False, alias="enableAfter")
    reenable: bool = Field(default=False)
    policy_revision: str | None = Field(default=None, alias="policyRevision", max_length=128)
    ttl_seconds: int = Field(default=3600, alias="ttlSeconds", ge=1, le=86400)
    operation_request_id: str | None = Field(default=None, alias="operationRequestId", min_length=1, max_length=128)


class PinRequest(_Strict):
    run_id: UUID = Field(alias="runId")


def _ids(scope: Any) -> tuple[str, str]:
    tenant_id = getattr(scope, "tenant_id", None)
    user_id = getattr(scope, "user_id", None)
    if not tenant_id or not user_id:
        raise HTTPException(401, detail={"error": "UNAUTHENTICATED"})
    return str(tenant_id), str(user_id)


def _raise(exc: SkillError) -> None:
    raise HTTPException(exc.http_status, detail={"error": exc.code, "message": exc.detail, **exc.context}) from None


def _uuid_or_404(value: str) -> str:
    try:
        return str(UUID(value))
    except (TypeError, ValueError):
        raise HTTPException(404, detail={"error": "SKILL_NOT_FOUND"}) from None


def _replay(
    registry: SkillRegistry,
    *,
    tenant_id: str,
    actor_user_id: str,
    request_id: str,
    action: str,
    payload: dict[str, Any],
) -> Any | None:
    existing = registry.store.get_receipt(tenant_id, actor_user_id, request_id)
    if existing is None:
        return None
    if existing.action != action or existing.payload_sha256 != sha256_hex(canonical_json(payload)):
        raise HTTPException(409, detail={"error": "IDEMPOTENCY_KEY_REUSED"})
    return existing


def _recover(
    registry: SkillRegistry,
    *,
    tenant_id: str,
    actor_user_id: str,
    request_id: str,
    action: str,
    payload: dict[str, Any],
    error: Exception,
) -> dict[str, Any]:
    """A concurrent same-key commit may make a precheck fail after the first replay miss."""
    recovered = _replay(
        registry,
        tenant_id=tenant_id,
        actor_user_id=actor_user_id,
        request_id=request_id,
        action=action,
        payload=payload,
    )
    if recovered is not None:
        return {"receipt": recovered.to_wire()}
    if isinstance(error, SkillError):
        _raise(error)
    raise error


def _requested_digest(release: SkillRelease) -> str:
    return capability_digest(validate_requested(release.manifest.requested_capabilities))


def _approval(
    *,
    scope: Any,
    action: str,
    release: SkillRelease,
    request_id: str,
    expected_revision: int,
    policy_revision: str,
    ttl_seconds: int,
    installation_id: str | None = None,
    target_release_id: str | None = None,
    enable_after: bool = False,
    reenable: bool = False,
) -> SkillApproval:
    tenant_id, user_id = _ids(scope)
    return make_approval(
        tenant_id=tenant_id,
        owner_user_id=user_id,
        actor_user_id=user_id,
        action=action,
        release=release,
        capability_digest_value=_requested_digest(release),
        policy_revision=policy_revision,
        request_id=request_id,
        expected_installation_revision=expected_revision,
        ttl_seconds=ttl_seconds,
        installation_id=installation_id,
        target_release_id=target_release_id,
        enable_after=enable_after,
        reenable=reenable,
    )


def _load_persisted_approval(registry: SkillRegistry, tenant_id: str, approval_id: str) -> SkillApproval:
    try:
        normalized = str(UUID(approval_id))
    except (TypeError, ValueError):
        raise HTTPException(403, detail={"error": "APPROVAL_INVALID"}) from None
    stored = registry.store.get_approval(tenant_id, normalized)
    if stored is None or stored[2] != "APPROVED":
        raise HTTPException(403, detail={"error": "APPROVAL_INVALID"})
    return stored[0]


def build_skills_router(
    *,
    registry_factory: Callable[[], SkillRegistry],
    scope_dep: Callable[..., Any],
    policy_revision: str,
    max_upload_bytes: int = MAX_UPLOAD_BYTES,
    enabled: Callable[[], bool] | None = None,
) -> APIRouter:
    router = APIRouter(tags=["skills"])

    def require_enabled() -> None:
        if enabled is not None and not enabled():
            raise HTTPException(404, detail={"error": "SKILLS_DISABLED"})

    def key_or_400(key: str | None) -> str:
        if not key or len(key) > 128:
            raise HTTPException(400, detail={"error": "IDEMPOTENCY_KEY_REQUIRED"})
        return key

    def policy_or_400(value: str | None) -> str:
        if value is not None and value != policy_revision:
            raise HTTPException(409, detail={"error": "STALE_POLICY_REVISION"})
        return policy_revision

    def get_release(scope: Any, release_id: str) -> SkillRelease:
        tenant_id, user_id = _ids(scope)
        release_id = _uuid_or_404(release_id)
        registry = registry_factory()
        try:
            release = registry.store.get_release(tenant_id, release_id)
        except SkillError:
            raise HTTPException(404, detail={"error": "SKILL_NOT_FOUND"}) from None
        if release.owner_user_id not in (None, user_id):
            raise HTTPException(404, detail={"error": "SKILL_NOT_FOUND"})
        return release

    @router.get("/v1/skills")
    def list_skills(scope: object = Depends(scope_dep)) -> dict[str, Any]:
        require_enabled()
        tenant_id, user_id = _ids(scope)
        entries = registry_factory().catalog(tenant_id, user_id).all_entries()
        return {"skills": [entry.to_wire() for entry in entries]}

    @router.get("/v1/skills/search")
    def search_skills(
        scope: object = Depends(scope_dep),
        q: Annotated[str, Query(min_length=0, max_length=128)] = "",
    ) -> dict[str, Any]:
        require_enabled()
        tenant_id, user_id = _ids(scope)
        try:
            entries = registry_factory().search(tenant_id, user_id, q)
        except SkillError as exc:
            _raise(exc)
        return {"skills": [entry.to_wire() for entry in entries], "query": q}

    @router.get("/v1/extensions/skills/installations")
    def list_installations(scope: object = Depends(scope_dep)) -> dict[str, Any]:
        require_enabled()
        tenant_id, user_id = _ids(scope)
        rows = registry_factory().store.list_installations(tenant_id, user_id)
        return {"installations": [row.to_wire() for row in rows]}

    @router.get("/v1/extensions/skills/installations/{installation_id}")
    def get_installation(installation_id: str, scope: object = Depends(scope_dep)) -> dict[str, Any]:
        require_enabled()
        installation_id = _uuid_or_404(installation_id)
        tenant_id, user_id = _ids(scope)
        try:
            row = registry_factory().store.get_installation(tenant_id, installation_id)
        except SkillError as exc:
            _raise(exc)
        if row.owner_user_id != user_id:
            raise HTTPException(404, detail={"error": "SKILL_NOT_FOUND"})
        return {"installation": row.to_wire()}

    @router.get("/v1/extensions/skills/releases/{release_id}")
    def get_release_route(release_id: str, scope: object = Depends(scope_dep)) -> dict[str, Any]:
        require_enabled()
        release = get_release(scope, release_id)
        return {"release": release.to_wire()}

    @router.get("/v1/extensions/skills/releases/{release_id}/files")
    def list_release_files(release_id: str, scope: object = Depends(scope_dep)) -> dict[str, Any]:
        require_enabled()
        release = get_release(scope, release_id)
        return {"files": [entry.to_wire() for entry in release.manifest.files]}

    @router.get("/v1/extensions/skills/releases/{release_id}/files/{file_path:path}")
    def preview_release_file(release_id: str, file_path: str, scope: object = Depends(scope_dep)) -> Response:
        require_enabled()
        release = get_release(scope, release_id)
        if release.state is ReleaseState.REVOKED or release.manifest.source.kind.value == "builtin":
            raise HTTPException(404, detail={"error": "SKILL_NOT_FOUND"})
        entry = next((f for f in release.manifest.files if f.relative_path == file_path), None)
        if entry is None:
            raise HTTPException(404, detail={"error": "SKILL_FILE_NOT_FOUND"})
        registry = registry_factory()
        if registry.quarantine is None:
            raise HTTPException(503, detail={"error": "QUARANTINE_UNAVAILABLE"})
        bundle_digest = str(release.manifest.provenance.get("bundleDigest", ""))
        try:
            files = registry.quarantine.read(bundle_digest)
        except SkillError as exc:
            _raise(exc)
        payload = files.get(file_path)
        if payload is None:
            raise HTTPException(404, detail={"error": "SKILL_FILE_NOT_FOUND"})
        if len(payload) > MAX_PREVIEW_BYTES:
            raise HTTPException(413, detail={"error": "SKILL_FILE_TOO_LARGE"})
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(415, detail={"error": "SKILL_FILE_NOT_TEXT"}) from None
        return PlainTextResponse(
            text,
            media_type="text/plain; charset=utf-8",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox",
                "Cache-Control": "no-store",
            },
        )

    @router.post("/v1/extensions/skills/ingest", status_code=201)
    async def ingest_skill(
        request: Request,
        scope: object = Depends(scope_dep),
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        require_enabled()
        key = key_or_400(idempotency_key)
        content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        if content_type not in ZIP_TYPES:
            raise HTTPException(415, detail={"error": "UNSUPPORTED_MEDIA_TYPE"})
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > max_upload_bytes:
                raise HTTPException(413, detail={"error": "UPLOAD_TOO_LARGE"})
            chunks.append(chunk)
        archive = b"".join(chunks)
        tenant_id, user_id = _ids(scope)
        try:
            receipt = await run_in_threadpool(
                registry_factory().ingest,
                tenant_id=tenant_id,
                owner_user_id=user_id,
                actor_user_id=user_id,
                source=upload_source(archive).source,
                archive=archive,
                request_id=key,
            )
        except SkillError as exc:
            _raise(exc)
        return {"receipt": receipt.to_wire()}

    @router.post("/v1/extensions/skills/approvals", status_code=201)
    def create_review_approval(
        body: CreateApprovalRequest,
        scope: object = Depends(scope_dep),
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        require_enabled()
        key = key_or_400(idempotency_key)
        tenant_id, user_id = _ids(scope)
        registry = registry_factory()
        payload = {
            "action": body.action,
            "releaseId": body.release_id,
            "expectedContentDigest": body.expected_content_digest,
            "expectedRevision": body.expected_revision,
            "installationId": body.installation_id,
            "targetReleaseId": body.target_release_id,
            "enableAfter": body.enable_after,
            "reenable": body.reenable,
            "policyRevision": body.policy_revision,
            "ttlSeconds": body.ttl_seconds,
            "operationRequestId": body.operation_request_id,
        }
        replayed = _replay(
            registry,
            tenant_id=tenant_id,
            actor_user_id=user_id,
            request_id=key,
            action="approve",
            payload=payload,
        )
        if replayed is not None:
            return {"receipt": replayed.to_wire()}
        policy = policy_or_400(body.policy_revision)
        release = get_release(scope, body.release_id)
        if release.content_digest != body.expected_content_digest:
            return _recover(
                registry,
                tenant_id=tenant_id,
                actor_user_id=user_id,
                request_id=key,
                action="approve",
                payload=payload,
                error=HTTPException(409, detail={"error": "STALE_CONTENT_DIGEST"}),
            )
        inst_id = _uuid_or_404(body.installation_id) if body.installation_id is not None else None
        target_id = _uuid_or_404(body.target_release_id) if body.target_release_id is not None else None
        try:
            receipt = registry.record_approval(
                tenant_id=tenant_id,
                owner_user_id=user_id,
                actor_user_id=user_id,
                action=body.action,
                release_id=release.id,
                expected_content_digest=body.expected_content_digest,
                policy_revision=policy,
                request_id=key,
                expected_installation_revision=body.expected_revision,
                ttl_seconds=body.ttl_seconds,
                installation_id=inst_id,
                target_release_id=target_id,
                enable_after=body.enable_after,
                reenable=body.reenable,
                operation_request_id=body.operation_request_id,
                request_policy_revision=body.policy_revision,
            )
        except SkillError as exc:
            return _recover(
                registry,
                tenant_id=tenant_id,
                actor_user_id=user_id,
                request_id=key,
                action="approve",
                payload=payload,
                error=exc,
            )
        return {"receipt": receipt.to_wire()}

    @router.post("/v1/extensions/skills/releases/{release_id}/install", status_code=201)
    def install_skill(
        release_id: str,
        body: InstallRequest,
        scope: object = Depends(scope_dep),
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        require_enabled()
        key = key_or_400(idempotency_key)
        tenant_id, user_id = _ids(scope)
        registry = registry_factory()
        payload: dict[str, Any] = {
            "releaseId": release_id,
            "expectedContentDigest": body.expected_content_digest,
            "policyRevision": body.policy_revision,
            "ttlSeconds": body.ttl_seconds,
        }
        if body.approval_id is not None:
            payload["approvalId"] = body.approval_id
        replayed = _replay(
            registry,
            tenant_id=tenant_id,
            actor_user_id=user_id,
            request_id=key,
            action="install",
            payload=payload,
        )
        if replayed is not None:
            return {"receipt": replayed.to_wire()}
        policy = policy_or_400(body.policy_revision)
        release = get_release(scope, release_id)
        if release.content_digest != body.expected_content_digest:
            return _recover(
                registry,
                tenant_id=tenant_id,
                actor_user_id=user_id,
                request_id=key,
                action="install",
                payload=payload,
                error=HTTPException(409, detail={"error": "STALE_CONTENT_DIGEST"}),
            )
        if body.approval_id is not None:
            approval = _load_persisted_approval(registry, tenant_id, body.approval_id)
        else:
            approval = _approval(
                scope=scope,
                action="install",
                release=release,
                request_id=key,
                expected_revision=0,
                policy_revision=policy,
                ttl_seconds=body.ttl_seconds,
            )
        try:
            receipt = registry.install(
                tenant_id=tenant_id,
                owner_user_id=user_id,
                actor_user_id=user_id,
                release_id=release.id,
                approval=approval,
                capability_digest_value=_requested_digest(release),
                policy_revision=policy,
                request_id=key,
                request_policy_revision=body.policy_revision,
                request_ttl_seconds=body.ttl_seconds,
                request_approval_id=body.approval_id,
            )
        except SkillError as exc:
            return _recover(
                registry,
                tenant_id=tenant_id,
                actor_user_id=user_id,
                request_id=key,
                action="install",
                payload=payload,
                error=exc,
            )
        return {"receipt": receipt.to_wire()}

    @router.post("/v1/extensions/skills/installations/{installation_id}/enable")
    def enable_skill(
        installation_id: str,
        body: EnableRequest,
        scope: object = Depends(scope_dep),
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        require_enabled()
        installation_id = _uuid_or_404(installation_id)
        key = key_or_400(idempotency_key)
        tenant_id, user_id = _ids(scope)
        registry = registry_factory()
        payload: dict[str, Any] = {
            "installationId": installation_id,
            "expectedRevision": body.expected_revision,
            "expectedContentDigest": body.expected_content_digest,
            "policyRevision": body.policy_revision,
            "ttlSeconds": body.ttl_seconds,
        }
        if body.approval_id is not None:
            payload["approvalId"] = body.approval_id
        replayed = _replay(
            registry,
            tenant_id=tenant_id,
            actor_user_id=user_id,
            request_id=key,
            action="enable",
            payload=payload,
        )
        if replayed is not None:
            return {"receipt": replayed.to_wire()}
        policy = policy_or_400(body.policy_revision)
        try:
            installation = registry.store.get_installation(tenant_id, installation_id)
        except SkillError as exc:
            return _recover(
                registry,
                tenant_id=tenant_id,
                actor_user_id=user_id,
                request_id=key,
                action="enable",
                payload=payload,
                error=exc,
            )
        if installation.owner_user_id != user_id:
            return _recover(
                registry,
                tenant_id=tenant_id,
                actor_user_id=user_id,
                request_id=key,
                action="enable",
                payload=payload,
                error=HTTPException(404, detail={"error": "SKILL_NOT_FOUND"}),
            )
        release = get_release(scope, installation.release_id)
        if release.content_digest != body.expected_content_digest:
            return _recover(
                registry,
                tenant_id=tenant_id,
                actor_user_id=user_id,
                request_id=key,
                action="enable",
                payload=payload,
                error=HTTPException(409, detail={"error": "STALE_CONTENT_DIGEST"}),
            )
        if body.approval_id is not None:
            approval = _load_persisted_approval(registry, tenant_id, body.approval_id)
        else:
            approval = _approval(
                scope=scope,
                action="enable",
                release=release,
                request_id=key,
                expected_revision=body.expected_revision,
                policy_revision=policy,
                ttl_seconds=body.ttl_seconds,
                installation_id=installation_id,
            )
        try:
            receipt = registry.enable(
                tenant_id=tenant_id,
                owner_user_id=user_id,
                actor_user_id=user_id,
                installation_id=installation_id,
                approval=approval,
                capability_digest_value=_requested_digest(release),
                policy_revision=policy,
                expected_revision=body.expected_revision,
                request_id=key,
                request_policy_revision=body.policy_revision,
                request_ttl_seconds=body.ttl_seconds,
                request_approval_id=body.approval_id,
            )
        except SkillError as exc:
            return _recover(
                registry,
                tenant_id=tenant_id,
                actor_user_id=user_id,
                request_id=key,
                action="enable",
                payload=payload,
                error=exc,
            )
        return {"receipt": receipt.to_wire()}

    @router.post("/v1/extensions/skills/installations/{installation_id}/disable")
    def disable_skill(
        installation_id: str,
        body: RevisionRequest,
        scope: object = Depends(scope_dep),
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        require_enabled()
        installation_id = _uuid_or_404(installation_id)
        key = key_or_400(idempotency_key)
        tenant_id, user_id = _ids(scope)
        registry = registry_factory()
        replayed = _replay(
            registry,
            tenant_id=tenant_id,
            actor_user_id=user_id,
            request_id=key,
            action="disable",
            payload={"installationId": installation_id, "expectedRevision": body.expected_revision},
        )
        if replayed is not None:
            return {"receipt": replayed.to_wire()}
        try:
            receipt = registry.disable(
                tenant_id=tenant_id,
                owner_user_id=user_id,
                actor_user_id=user_id,
                installation_id=installation_id,
                expected_revision=body.expected_revision,
                request_id=key,
            )
        except SkillError as exc:
            _raise(exc)
        return {"receipt": receipt.to_wire()}

    @router.post("/v1/extensions/skills/installations/{installation_id}/update")
    def update_skill(
        installation_id: str,
        body: UpdateRequest,
        scope: object = Depends(scope_dep),
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        require_enabled()
        installation_id = _uuid_or_404(installation_id)
        key = key_or_400(idempotency_key)
        tenant_id, user_id = _ids(scope)
        registry = registry_factory()
        payload: dict[str, Any] = {
            "installationId": installation_id,
            "targetReleaseId": body.target_release_id,
            "expectedRevision": body.expected_revision,
            "expectedContentDigest": body.expected_content_digest,
            "enableAfter": body.enable_after,
            "policyRevision": body.policy_revision,
            "ttlSeconds": body.ttl_seconds,
        }
        if body.approval_id is not None:
            payload["approvalId"] = body.approval_id
        replayed = _replay(
            registry,
            tenant_id=tenant_id,
            actor_user_id=user_id,
            request_id=key,
            action="update",
            payload=payload,
        )
        if replayed is not None:
            return {"receipt": replayed.to_wire()}
        policy = policy_or_400(body.policy_revision)
        target = get_release(scope, body.target_release_id)
        if target.content_digest != body.expected_content_digest:
            return _recover(
                registry,
                tenant_id=tenant_id,
                actor_user_id=user_id,
                request_id=key,
                action="update",
                payload=payload,
                error=HTTPException(409, detail={"error": "STALE_CONTENT_DIGEST"}),
            )
        if body.approval_id is not None:
            approval = _load_persisted_approval(registry, tenant_id, body.approval_id)
        else:
            approval = _approval(
                scope=scope,
                action="update",
                release=target,
                request_id=key,
                expected_revision=body.expected_revision,
                policy_revision=policy,
                ttl_seconds=body.ttl_seconds,
                installation_id=installation_id,
                target_release_id=target.id,
                enable_after=body.enable_after,
            )
        try:
            receipt = registry.update(
                tenant_id=tenant_id,
                owner_user_id=user_id,
                actor_user_id=user_id,
                installation_id=installation_id,
                target_release_id=target.id,
                approval=approval,
                capability_digest_value=_requested_digest(target),
                policy_revision=policy,
                expected_revision=body.expected_revision,
                enable_after=body.enable_after,
                request_id=key,
                request_policy_revision=body.policy_revision,
                request_ttl_seconds=body.ttl_seconds,
                request_approval_id=body.approval_id,
            )
        except SkillError as exc:
            return _recover(
                registry,
                tenant_id=tenant_id,
                actor_user_id=user_id,
                request_id=key,
                action="update",
                payload=payload,
                error=exc,
            )
        return {"receipt": receipt.to_wire()}

    @router.post("/v1/extensions/skills/installations/{installation_id}/rollback")
    def rollback_skill(
        installation_id: str,
        body: RollbackRequest,
        scope: object = Depends(scope_dep),
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        require_enabled()
        installation_id = _uuid_or_404(installation_id)
        key = key_or_400(idempotency_key)
        tenant_id, user_id = _ids(scope)
        registry = registry_factory()
        payload: dict[str, Any] = {
            "installationId": installation_id,
            "targetReleaseId": body.target_release_id,
            "expectedRevision": body.expected_revision,
            "expectedContentDigest": body.expected_content_digest,
            "reenable": body.reenable,
            "policyRevision": body.policy_revision,
            "ttlSeconds": body.ttl_seconds,
        }
        if body.approval_id is not None:
            payload["approvalId"] = body.approval_id
        replayed = _replay(
            registry,
            tenant_id=tenant_id,
            actor_user_id=user_id,
            request_id=key,
            action="rollback",
            payload=payload,
        )
        if replayed is not None:
            return {"receipt": replayed.to_wire()}
        policy = policy_or_400(body.policy_revision)
        target = get_release(scope, body.target_release_id)
        if target.content_digest != body.expected_content_digest:
            return _recover(
                registry,
                tenant_id=tenant_id,
                actor_user_id=user_id,
                request_id=key,
                action="rollback",
                payload=payload,
                error=HTTPException(409, detail={"error": "STALE_CONTENT_DIGEST"}),
            )
        if body.approval_id is not None:
            approval = _load_persisted_approval(registry, tenant_id, body.approval_id)
        else:
            approval = _approval(
                scope=scope,
                action="rollback",
                release=target,
                request_id=key,
                expected_revision=body.expected_revision,
                policy_revision=policy,
                ttl_seconds=body.ttl_seconds,
                installation_id=installation_id,
                target_release_id=target.id,
                reenable=body.reenable,
            )
        try:
            receipt = registry.rollback(
                tenant_id=tenant_id,
                owner_user_id=user_id,
                actor_user_id=user_id,
                installation_id=installation_id,
                target_release_id=target.id,
                approval=approval,
                capability_digest_value=_requested_digest(target),
                policy_revision=policy,
                expected_revision=body.expected_revision,
                reenable=body.reenable,
                request_id=key,
                request_policy_revision=body.policy_revision,
                request_ttl_seconds=body.ttl_seconds,
                request_approval_id=body.approval_id,
            )
        except SkillError as exc:
            return _recover(
                registry,
                tenant_id=tenant_id,
                actor_user_id=user_id,
                request_id=key,
                action="rollback",
                payload=payload,
                error=exc,
            )
        return {"receipt": receipt.to_wire()}

    @router.post("/v1/extensions/skills/installations/{installation_id}/remove")
    def remove_skill(
        installation_id: str,
        body: RevisionRequest,
        scope: object = Depends(scope_dep),
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        require_enabled()
        installation_id = _uuid_or_404(installation_id)
        key = key_or_400(idempotency_key)
        tenant_id, user_id = _ids(scope)
        registry = registry_factory()
        replayed = _replay(
            registry,
            tenant_id=tenant_id,
            actor_user_id=user_id,
            request_id=key,
            action="remove",
            payload={"installationId": installation_id, "expectedRevision": body.expected_revision},
        )
        if replayed is not None:
            return {"receipt": replayed.to_wire()}
        try:
            receipt = registry.remove(
                tenant_id=tenant_id,
                owner_user_id=user_id,
                actor_user_id=user_id,
                installation_id=installation_id,
                expected_revision=body.expected_revision,
                request_id=key,
            )
        except SkillError as exc:
            _raise(exc)
        return {"receipt": receipt.to_wire()}

    @router.post("/v1/extensions/skills/installations/{installation_id}/revoke")
    def revoke_skill(
        installation_id: str,
        scope: object = Depends(scope_dep),
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        require_enabled()
        installation_id = _uuid_or_404(installation_id)
        key = key_or_400(idempotency_key)
        tenant_id, user_id = _ids(scope)
        registry = registry_factory()
        replayed = _replay(
            registry,
            tenant_id=tenant_id,
            actor_user_id=user_id,
            request_id=key,
            action="revoke",
            payload={"installationId": installation_id},
        )
        if replayed is not None:
            return {"receipt": replayed.to_wire()}
        try:
            receipt = registry.revoke(
                tenant_id=tenant_id,
                owner_user_id=user_id,
                actor_user_id=user_id,
                installation_id=installation_id,
                request_id=key,
            )
        except SkillError as exc:
            _raise(exc)
        return {"receipt": receipt.to_wire()}

    @router.post("/v1/extensions/skills/installations/{installation_id}/pin", status_code=201)
    def pin_skill(
        installation_id: str,
        body: PinRequest,
        scope: object = Depends(scope_dep),
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        require_enabled()
        installation_id = _uuid_or_404(installation_id)
        key = key_or_400(idempotency_key)
        tenant_id, user_id = _ids(scope)
        registry = registry_factory()
        payload = {"installationId": installation_id, "runId": str(body.run_id)}
        replayed = _replay(
            registry,
            tenant_id=tenant_id,
            actor_user_id=user_id,
            request_id=key,
            action="pin",
            payload=payload,
        )
        if replayed is not None:
            return {"pin": replayed.result["pin"], "receipt": replayed.to_wire()}
        try:
            installation = registry.store.get_installation(tenant_id, installation_id)
        except SkillError as exc:
            _raise(exc)
        if installation.owner_user_id != user_id:
            raise HTTPException(404, detail={"error": "SKILL_NOT_FOUND"})
        release = get_release(scope, installation.release_id)
        try:
            resolution = registry.resolve_dependencies(tenant_id, user_id, release)
            pin, receipt = registry.pin_with_receipt(
                tenant_id=tenant_id,
                actor_user_id=user_id,
                run_id=str(body.run_id),
                installation_id=installation_id,
                capability_digest_value=_requested_digest(release),
                dependency_digest_value=resolution.digest,
                request_id=key,
            )
        except SkillError as exc:
            _raise(exc)
        return {"pin": pin.to_wire(), "receipt": receipt.to_wire()}

    return router


def skill_lifecycle_enabled() -> bool:
    import os

    return os.environ.get("AIAGENT_SKILLS_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


__all__ = ["build_skills_router", "skill_lifecycle_enabled"]
