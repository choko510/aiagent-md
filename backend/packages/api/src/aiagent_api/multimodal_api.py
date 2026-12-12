"""HTTP routes for multimodal ingestion.

The router is built with the API's existing auth dependency so it inherits the
same bearer/session + CSRF rules. Every store call receives the authenticated
principal and applies owner predicates; no tenant or owner id is read from a
request body.
"""

import asyncio
import shutil
import tempfile
import threading
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

from aiagent_core.capability_gate import (
    CapabilityDeniedError,
    evaluate_capability,
    require_capability,
)
from aiagent_core.evidence import CanonicalEvidenceStore
from aiagent_core.resources import ResourceExhaustedError, ResourceGovernor
from aiagent_multimodal.blobstore import QuarantineBlobStore, load_key_ring_from_env
from aiagent_multimodal.contracts import MmiRequestV1, MmiSource
from aiagent_multimodal.errors import MmiError
from aiagent_multimodal.jail_executor import SubprocessJailParserExecutor
from aiagent_multimodal.limits import MmiLimits, mmi_availability_decision
from aiagent_multimodal.parser_registry import supported_formats
from aiagent_multimodal.parsers.audio_video import AUDIO_VIDEO_FORMATS
from aiagent_multimodal.pipeline import AsrWorkerOnlyParserExecutor, InProcessParserExecutor, ParserExecutor
from aiagent_multimodal.service import MultimodalService, ServiceConfig
from aiagent_multimodal.store import PostgresStore, Principal
from aiagent_multimodal.vision_fallback import (
    DECISION_PROVIDER_UNAVAILABLE,
    ModelGatewayVisionAdapter,
    VisionFallbackPolicy,
)
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse

_MAX_JSON = 16 * 1024


def _mmi_runtime_probe(eff_profile: str, _env: Mapping[str, str]) -> tuple[bool, str, tuple[str, ...]]:
    allowed, reason = mmi_availability_decision(profile=eff_profile)
    return allowed, reason, () if allowed else (reason.lower(),)


async def production_gate(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """Reject the production MMI surface before any request body is read unless ASR worker RPC is ready.

    The router's own get_service() gate runs inside the handler, after FastAPI has
    already consumed a JSON body. When production admission is unavailable,
    returning here keeps untrusted bytes out of the trusted API process.
    Capabilities stays reachable to report admission status.
    """
    path = request.url.path
    if (path == "/v1/multimodal" or path.startswith("/v1/multimodal/")) and path != "/v1/multimodal/capabilities":
        decision = evaluate_capability(
            "multimodal_general",
            profile="production",
            runtime_probe=_mmi_runtime_probe,
        )
        if not decision.allowed:
            return JSONResponse({"detail": {"error": decision.reason}}, status_code=503)
    return await call_next(request)


def build_router(
    get_db: Callable[[], Any],
    auth_scope: Callable[..., Any],
    *,
    blob_root: Path | None = None,
    executor: ParserExecutor | None = None,
    allow_inprocess: bool | None = None,
    profile: str = "test",
    resource_governor: ResourceGovernor | None = None,
    vision_gateway: ModelGatewayVisionAdapter | None = None,
    vision_policy: VisionFallbackPolicy | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/v1/multimodal", tags=["multimodal"])
    lock = threading.Lock()
    holder: dict[str, MultimodalService] = {}

    def _external_vision_capability(*, allow_ready: bool) -> tuple[bool, dict[str, Any]]:
        eff_policy = vision_policy or (vision_gateway.policy if vision_gateway is not None else VisionFallbackPolicy())
        if not allow_ready or vision_gateway is None:
            return False, eff_policy.to_capability_dict(enabled=False, reason=DECISION_PROVIDER_UNAVAILABLE)
        return vision_gateway.capability_metadata()

    def _root() -> Path:
        if blob_root is not None:
            return blob_root
        import os

        configured = os.environ.get("AIAGENT_MMI_BLOB_ROOT")
        if configured:
            return Path(configured)
        if profile == "production":
            raise HTTPException(503, detail={"error": "MMI_STORAGE_UNAVAILABLE"})
        return Path(tempfile.gettempdir()) / "aiagent-mmi-quarantine"

    def get_service() -> MultimodalService:
        try:
            decision = require_capability(
                "multimodal_general",
                profile=profile,
                runtime_probe=_mmi_runtime_probe,
            )
        except CapabilityDeniedError as exc:
            # Production stays closed unless isolated ASR worker RPC is configured.
            raise HTTPException(exc.http_status, detail={"error": exc.reason}) from None
        reason = decision.reason
        with lock:
            if "service" not in holder:
                import os

                chosen = executor
                if chosen is None:
                    if profile == "production" and reason == "OK_ASR_WORKER_ONLY":
                        chosen = AsrWorkerOnlyParserExecutor()
                    elif profile == "production" and reason == "OK_ISOLATED_PARSER":
                        # Refuse InProcessParserExecutor unconditionally in production (R15-SEC-002).
                        strict_linux = os.environ.get("AIAGENT_MMI_STRICT_LINUX_JAIL", "0") == "1"
                        chosen = SubprocessJailParserExecutor(strict_linux=strict_linux)
                    elif profile == "production":
                        chosen = None
                    else:
                        enabled = allow_inprocess
                        if enabled is None:
                            enabled = os.environ.get("AIAGENT_MMI_ALLOW_INPROCESS") == "1"
                        if enabled:
                            chosen = InProcessParserExecutor()
                        elif os.environ.get("AIAGENT_MMI_ALLOW_SUBPROCESS_JAIL", "1") == "1":
                            strict_linux = os.environ.get("AIAGENT_MMI_STRICT_LINUX_JAIL", "0") == "1"
                            chosen = SubprocessJailParserExecutor(strict_linux=strict_linux)
                limits = MmiLimits()
                keyring = load_key_ring_from_env(profile=profile)
                blobs = QuarantineBlobStore(
                    _root(),
                    max_file_bytes=limits.max_file_bytes,
                    encryption_keys=keyring[0] if keyring is not None else None,
                    active_key_id=keyring[1] if keyring is not None else None,
                )
                note = ""
                if isinstance(chosen, AsrWorkerOnlyParserExecutor):
                    note = "isolated ASR worker RPC (audio/video only)"
                elif isinstance(chosen, InProcessParserExecutor):
                    note = "in-process executor is development-only; production requires an isolated worker"
                elif isinstance(chosen, SubprocessJailParserExecutor):
                    note = f"isolated child worker ({chosen.isolation_label})"
                db = get_db()
                holder["service"] = MultimodalService(
                    store=PostgresStore(db),
                    blobs=blobs,
                    executor=chosen,
                    limits=limits,
                    config=ServiceConfig(),
                    isolation_note=note,
                    evidence_store=CanonicalEvidenceStore(db=db),
                )
            return holder["service"]

    async def principal(s: Annotated[Any, Depends(auth_scope)]) -> Principal:
        return Principal(str(s.tenant_id), str(s.user_id), str(s.workspace_id))

    P = Annotated[Principal, Depends(principal)]

    def _http(exc: MmiError) -> HTTPException:
        detail: dict[str, Any] = {"error": exc.code}
        if exc.retryable:
            detail["retryable"] = True
        return HTTPException(exc.http_status, detail=detail)

    async def _json(request: Request) -> dict[str, Any]:
        raw = await request.body()
        if len(raw) > _MAX_JSON:
            raise HTTPException(413, detail={"error": "MAX_INPUT"})
        import json

        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            raise HTTPException(422, detail={"error": "INVALID_JSON"}) from None
        if not isinstance(body, dict):
            raise HTTPException(422, detail={"error": "INVALID_REQUEST"})
        return body

    def _string(body: dict[str, Any], key: str, *, max_len: int = 512, required: bool = True) -> str:
        value = body.get(key)
        if value is None and not required:
            return ""
        if not isinstance(value, str) or not value or len(value) > max_len:
            raise HTTPException(422, detail={"error": f"INVALID_{key.upper()}"})
        return value

    def _flag(body: dict[str, Any], key: str) -> bool:
        value = body.get(key, False)
        if type(value) is not bool:
            raise HTTPException(422, detail={"error": f"INVALID_{key.upper()}"})
        return value

    _unsupported_formats = ["html", "doc", "xls", "ppt", "docm", "xlsm", "pptm", "svg", "zip", "rtf"]

    @router.get("/capabilities")
    async def capabilities(_p: P) -> JSONResponse:
        decision = evaluate_capability(
            "multimodal_general",
            profile=profile,
            runtime_probe=_mmi_runtime_probe,
        )
        if profile == "production":
            ext_vision_ready, ext_vision_policy = _external_vision_capability(allow_ready=False)
            if decision.allowed and decision.reason == "OK_ASR_WORKER_ONLY":
                keyring = load_key_ring_from_env(profile=profile)
                return JSONResponse(
                    {
                        "parserIsolation": "asr_worker_rpc",
                        "externalVision": ext_vision_ready,
                        "externalVisionPolicy": ext_vision_policy,
                        "localOcr": "unavailable",
                        "encryptedAtRest": keyring is not None,
                        "supportedFormats": sorted(AUDIO_VIDEO_FORMATS),
                        "unsupportedFormats": _unsupported_formats,
                        "ocrVerificationPolicy": "unverified_without_independent_verification",
                        "formulaEvaluationPolicy": "unknown_unless_independently_evaluated",
                        "resourceGoverned": resource_governor is not None,
                        "capabilityGate": decision.to_dict(),
                        "note": "isolated ASR worker RPC (audio/video only)",
                    }
                )
            if decision.allowed and decision.reason == "OK_ISOLATED_PARSER":
                keyring = load_key_ring_from_env(profile=profile)
                return JSONResponse(
                    {
                        "parserIsolation": "subprocess_jail",
                        "externalVision": ext_vision_ready,
                        "externalVisionPolicy": ext_vision_policy,
                        "localOcr": "tesseract" if shutil.which("tesseract") else "unavailable",
                        "encryptedAtRest": keyring is not None,
                        "supportedFormats": sorted(
                            {"pdf", "png", "jpeg", "webp", "docx", "xlsx", "pptx", "csv", "txt", "md", *AUDIO_VIDEO_FORMATS}
                        ),
                        "unsupportedFormats": _unsupported_formats,
                        "ocrVerificationPolicy": "unverified_without_independent_verification",
                        "formulaEvaluationPolicy": "unknown_unless_independently_evaluated",
                        "resourceGoverned": resource_governor is not None,
                        "capabilityGate": decision.to_dict(),
                        "note": "attested isolated parser sandbox active in production",
                    }
                )
            return JSONResponse(
                {
                    "parserIsolation": "unavailable",
                    "externalVision": ext_vision_ready,
                    "externalVisionPolicy": ext_vision_policy,
                    "localOcr": "unavailable",
                    "encryptedAtRest": False,
                    "supportedFormats": [],
                    "unsupportedFormats": _unsupported_formats,
                    "ocrVerificationPolicy": "unverified_without_independent_verification",
                    "formulaEvaluationPolicy": "unknown_unless_independently_evaluated",
                    "resourceGoverned": resource_governor is not None,
                    "capabilityGate": decision.to_dict(),
                    "note": "production multimodal admission is disabled until an attested isolated worker exists",
                }
            )
        service = get_service()
        if service.pipeline is None:
            isolation = "unavailable"
        elif isinstance(service.executor, AsrWorkerOnlyParserExecutor):
            isolation = "asr_worker_rpc"
        elif isinstance(service.executor, InProcessParserExecutor):
            isolation = "in_process_dev"
        elif isinstance(service.executor, SubprocessJailParserExecutor):
            isolation = service.executor.isolation_label
        else:
            # A custom executor's OS-level confinement is not attested here.
            isolation = "unverified"
        ext_vision_ready, ext_vision_policy = _external_vision_capability(allow_ready=service.pipeline is not None)
        return JSONResponse(
            {
                "parserIsolation": isolation,
                "externalVision": ext_vision_ready,
                "externalVisionPolicy": ext_vision_policy,
                "localOcr": "optional",
                "encryptedAtRest": service.blobs.encrypted_at_rest,
                "supportedFormats": sorted(supported_formats()),
                "unsupportedFormats": _unsupported_formats,
                "ocrVerificationPolicy": "unverified_without_independent_verification",
                "formulaEvaluationPolicy": "unknown_unless_independently_evaluated",
                "resourceGoverned": resource_governor is not None,
                "capabilityGate": decision.to_dict(),
                "note": service.isolation_note,
            }
        )

    @router.post("/uploads", status_code=201)
    async def begin_upload(request: Request, p: P) -> JSONResponse:
        body = await _json(request)
        expected_bytes = body.get("byteLength")
        if type(expected_bytes) is not int or expected_bytes < 0:
            raise HTTPException(422, detail={"error": "INVALID_BYTELENGTH"})
        service = get_service()
        try:
            result = await asyncio.to_thread(
                service.begin_upload,
                p,
                original_filename=_string(body, "fileName", max_len=255),
                declared_media_type=_string(body, "declaredMediaType", max_len=128, required=False)
                or "application/octet-stream",
                expected_bytes=expected_bytes,
                content_sha256=_string(body, "sha256", max_len=64),
                idempotency_key=_string(body, "idempotencyKey", max_len=256),
            )
        except MmiError as exc:
            raise _http(exc) from None
        except (TypeError, ValueError):
            raise HTTPException(422, detail={"error": "INVALID_REQUEST"}) from None
        return JSONResponse(result, status_code=201)

    @router.put("/uploads/{upload_id}/chunks/{index}")
    async def put_chunk(
        upload_id: str,
        index: int,
        request: Request,
        p: P,
        x_chunk_sha256: Annotated[str | None, Header()] = None,
    ) -> JSONResponse:
        if index < 0 or index > 65535:
            raise HTTPException(422, detail={"error": "INVALID_CHUNK_INDEX"})
        total = 0
        parts: list[bytes] = []
        async for part in request.stream():
            total += len(part)
            if total > (1 << 20):
                raise HTTPException(413, detail={"error": "MAX_INPUT"})
            parts.append(part)
        if not parts:
            raise HTTPException(422, detail={"error": "EMPTY_CHUNK"})
        service = get_service()
        try:
            result = await asyncio.to_thread(service.put_chunk, p, upload_id, index, b"".join(parts), x_chunk_sha256)
        except MmiError as exc:
            raise _http(exc) from None
        return JSONResponse(result)

    @router.post("/uploads/{upload_id}/complete")
    async def complete_upload(upload_id: str, p: P) -> JSONResponse:
        try:
            result = await asyncio.to_thread(get_service().complete_upload, p, upload_id)
        except MmiError as exc:
            raise _http(exc) from None
        return JSONResponse(result)

    @router.get("/artifacts/{artifact_id}")
    async def get_artifact(artifact_id: str, p: P) -> JSONResponse:
        try:
            return JSONResponse(await asyncio.to_thread(get_service().get_artifact, p, artifact_id))
        except MmiError as exc:
            raise _http(exc) from None

    @router.delete("/artifacts/{artifact_id}")
    async def revoke_artifact(artifact_id: str, p: P) -> JSONResponse:
        try:
            return JSONResponse(await asyncio.to_thread(get_service().revoke_artifact, p, artifact_id))
        except MmiError as exc:
            raise _http(exc) from None

    @router.post("/artifacts/{artifact_id}/jobs", status_code=202)
    async def create_job(artifact_id: str, request: Request, p: P) -> JSONResponse:
        body = await _json(request)
        service = get_service()
        if service.pipeline is None:
            raise HTTPException(503, detail={"error": "PARSER_ISOLATION_UNAVAILABLE"})
        fields = body.get("requestedFields", ["amount"])
        if (
            not isinstance(fields, list)
            or not fields
            or len(fields) > 16
            or any(not isinstance(f, str) or not f or len(f) > 128 for f in fields)
        ):
            raise HTTPException(422, detail={"error": "INVALID_REQUESTED_FIELDS"})
        locale = body.get("preferredLocale")
        if locale is not None and (not isinstance(locale, str) or len(locale) > 35):
            raise HTTPException(422, detail={"error": "INVALID_PREFERRED_LOCALE"})
        try:
            artifact = service.get_artifact(p, artifact_id)
            request_v1 = MmiRequestV1(
                source_artifact_id=artifact_id,
                source=MmiSource(kind="user_upload", acquired_at=artifact["createdAt"]),
                requested_fields=tuple(fields),
                preferred_locale=locale,
                allow_local_ocr=_flag(body, "allowLocalOcr"),
                allow_external_vision=False,
                idempotency_key=_string(body, "idempotencyKey", max_len=256),
                deadline_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
            )
            job = await asyncio.to_thread(
                service.start_parse,
                p,
                artifact_id,
                request=request_v1,
                idempotency_key=request_v1.idempotency_key,
            )
        except MmiError as exc:
            raise _http(exc) from None
        except ValueError:
            raise HTTPException(422, detail={"error": "INVALID_REQUEST"}) from None
        return JSONResponse(await asyncio.to_thread(service.get_job, p, job.id), status_code=202)

    @router.post("/jobs/{job_id}/run")
    async def run_job(job_id: str, p: P) -> JSONResponse:
        service = get_service()
        if service.pipeline is None:
            raise HTTPException(503, detail={"error": "PARSER_ISOLATION_UNAVAILABLE"})
        lease = None
        if resource_governor is not None:
            try:
                lease = resource_governor.admit(
                    "parser",
                    owner_key=f"{p.tenant_id}:{p.owner_user_id}",
                    task_id=job_id,
                    run_id=job_id,
                    lease_epoch=0,
                )
            except ResourceExhaustedError as exc:
                raise HTTPException(
                    exc.http_status,
                    detail={
                        "error": exc.code,
                        "reason": exc.reason,
                        "pressureLevel": exc.pressure_level,
                        "retryAfterSeconds": exc.retry_after_s,
                    },
                    headers={"Retry-After": str(exc.retry_after_s)},
                ) from None
        try:
            # Parsing and verification are CPU/IO-bound synchronous code. Running them
            # directly in the event loop would stall every other request in this worker.
            await asyncio.to_thread(service.run_job, p, job_id)
            return JSONResponse(await asyncio.to_thread(service.get_job, p, job_id))
        except MmiError as exc:
            raise _http(exc) from None
        finally:
            if resource_governor is not None and lease is not None:
                resource_governor.release(lease, run_id=job_id, lease_epoch=0)

    @router.get("/jobs/{job_id}")
    async def get_job(job_id: str, p: P) -> JSONResponse:
        try:
            return JSONResponse(await asyncio.to_thread(get_service().get_job, p, job_id))
        except MmiError as exc:
            raise _http(exc) from None

    @router.post("/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str, p: P) -> JSONResponse:
        try:
            return JSONResponse(await asyncio.to_thread(get_service().cancel_job, p, job_id))
        except MmiError as exc:
            raise _http(exc) from None

    @router.get("/artifacts/{artifact_id}/context")
    async def context(artifact_id: str, p: P, q: str = "", limit: int = 8) -> JSONResponse:
        if len(q) > 2_000 or limit < 1 or limit > 50:
            raise HTTPException(422, detail={"error": "INVALID_QUERY"})
        try:
            return JSONResponse(await asyncio.to_thread(get_service().retrieve, p, artifact_id, q, limit=limit))
        except MmiError as exc:
            raise _http(exc) from None

    @router.post("/artifacts/{artifact_id}/answer")
    async def answer(artifact_id: str, request: Request, p: P) -> JSONResponse:
        body = await _json(request)
        question = _string(body, "question", max_len=2_000)
        try:
            return JSONResponse(await asyncio.to_thread(get_service().ask, p, artifact_id, question))
        except MmiError as exc:
            raise _http(exc) from None

    @router.get("/jobs/{job_id}/citations")
    async def citations(job_id: str, p: P) -> JSONResponse:
        try:
            citations = await asyncio.to_thread(get_service().citations, p, job_id)
            return JSONResponse({"jobId": job_id, "citations": citations})
        except MmiError as exc:
            raise _http(exc) from None

    @router.post("/maintenance/purge")
    async def purge_expired(p: P) -> JSONResponse:
        try:
            purged = await asyncio.to_thread(get_service().purge_expired, p)
            return JSONResponse({"purged": purged})
        except MmiError as exc:
            raise _http(exc) from None

    return router
