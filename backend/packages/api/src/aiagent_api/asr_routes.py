"""FastAPI routes for native Kanaria ASR (Waves 5, 6 & 9).

All HTTP routes require the authenticated ``scope`` dependency and enforce strict
tenant/user isolation. Privileged operational routes require explicit operator
authorization (fail-closed 403). Realtime WebSocket connections require a
single-use, short-lived ticket minted via ``POST /v1/asr/realtime/ticket`` and
same-origin verification before ``accept()``. Audio bytes and transcript text
are never logged.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import inspect
import json
import os
import secrets
import tempfile
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

from aiagent_multimodal.asr.agent_bridge import format_transcript_for_agent
from aiagent_multimodal.asr.config import AsrConfig, AsrResourcePreset
from aiagent_multimodal.asr.contracts import (
    AsrCapabilityDescriptor,
    AsrDecodingMode,
    AsrError,
    AsrErrorCode,
    AsrJobPriority,
    AsrProviderRegistry,
    TranscriptionRequest,
    TranscriptionResult,
)
from aiagent_multimodal.asr.kanaria import KanariaAsrProvider
from aiagent_multimodal.asr.model_manager import AsrModelManager
from aiagent_multimodal.asr.observability import AsrMetrics
from aiagent_multimodal.asr.preprocessor import SUPPORTED_MEDIA_EXTENSIONS
from aiagent_multimodal.asr.realtime import RealtimeAsrEvent, RealtimeAsrSessionManager
from aiagent_multimodal.asr.scheduler import AsrInferenceScheduler
from aiagent_multimodal.asr.service import AsrJobRecord, TranscriptionService, VideoTranscriptionService
from aiagent_multimodal.asr.vad import SileroVadOnnx, VadBackend
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect

_UPLOAD_CHUNK_BYTES: int = 64 * 1024
_MAX_WS_FRAME_BYTES: int = 262_144
_WS_TICKET_TTL_SECONDS: float = 60.0
_WS_TICKET_PROTOCOL_PREFIX: str = "asr-ticket."
_FORBIDDEN_WS_QUERY_PARAMS: frozenset[str] = frozenset({"tenant_id", "user_id", "ticket"})

_ERROR_HTTP_STATUS: dict[AsrErrorCode, int] = {
    AsrErrorCode.MODEL_NOT_FOUND: 404,
    AsrErrorCode.OFFLINE_MODEL_MISSING: 503,
    AsrErrorCode.MODEL_CORRUPT: 500,
    AsrErrorCode.DISK_FULL: 507,
    AsrErrorCode.INVALID_AUDIO: 400,
    AsrErrorCode.AUDIO_TOO_SHORT: 400,
    AsrErrorCode.AUDIO_TOO_LONG: 413,
    AsrErrorCode.UNSUPPORTED_FORMAT: 415,
    AsrErrorCode.UNSUPPORTED_LANGUAGE: 400,
    AsrErrorCode.QUEUE_FULL: 429,
    AsrErrorCode.TIMEOUT: 504,
    AsrErrorCode.CANCELLED: 409,
    AsrErrorCode.OUT_OF_MEMORY: 503,
    AsrErrorCode.INFERENCE_FAILED: 500,
    AsrErrorCode.EXTERNAL_FALLBACK_FORBIDDEN: 403,
    AsrErrorCode.DEPENDENCY_MISSING: 503,
    AsrErrorCode.PERMISSION_DENIED: 403,
    AsrErrorCode.PROVIDER_UNAVAILABLE: 503,
    AsrErrorCode.SSRF_BLOCKED: 403,
    AsrErrorCode.PATH_TRAVERSAL: 400,
}


def _env_asr_enabled() -> bool:
    raw = os.environ.get("AIAGENT_ASR_ENABLED")
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _asr_error_to_http(exc: AsrError) -> HTTPException:
    status = _ERROR_HTTP_STATUS.get(exc.code, 500)
    return HTTPException(status_code=status, detail=exc.to_dict())


def _capability_to_dict(cap: AsrCapabilityDescriptor) -> dict[str, Any]:
    return {
        "providerId": cap.provider_id,
        "displayName": cap.display_name,
        "kind": cap.kind.value,
        "supportedLanguages": list(cap.supported_languages),
        "supportedDecodingModes": [m.value for m in cap.supported_decoding_modes],
        "supportedPrecisions": [p.value for p in cap.supported_precisions],
        "supportsStreaming": cap.supports_streaming,
        "supportsTimestamps": cap.supports_timestamps,
        "maxAudioDurationSeconds": cap.max_audio_duration_seconds,
        "requiresNetwork": cap.requires_network,
        "modelVersion": cap.model_version,
    }


def _result_to_dict(result: TranscriptionResult, *, job_id: str) -> dict[str, Any]:
    return {
        "jobId": job_id,
        "untrustedData": True,
        "providerId": result.provider_id,
        "providerKind": result.provider_kind.value,
        "modelId": result.model_id,
        "language": result.language,
        "decodingMode": result.decoding_mode.value,
        "durationSeconds": result.duration_seconds,
        "processingSeconds": result.processing_seconds,
        "rtf": round(result.rtf, 6),
        "text": result.text,
        "segments": [
            {
                "segmentIndex": idx,
                "startSeconds": seg.start_seconds,
                "endSeconds": seg.end_seconds,
                "text": seg.text,
            }
            for idx, seg in enumerate(result.segments)
        ],
        "agentPayload": format_transcript_for_agent(result),
    }


def _job_record_to_dict(record: AsrJobRecord) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "jobId": record.job_id,
        "state": record.state.value,
        "createdAtMs": record.created_at_ms,
        "updatedAtMs": record.updated_at_ms,
        "untrustedData": True,
    }
    if record.progress is not None:
        payload["progress"] = {
            "state": record.progress.state.value,
            "completedChunks": record.progress.completed_chunks,
            "totalChunks": record.progress.total_chunks,
            "processedSeconds": record.progress.processed_seconds,
            "totalSeconds": record.progress.total_seconds,
        }
    if record.result is not None:
        payload["result"] = _result_to_dict(record.result, job_id=record.job_id)
    if record.error is not None:
        payload["error"] = record.error.to_dict()
    return payload


def _realtime_event_to_dict(event: RealtimeAsrEvent) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "eventKind": event.event_kind.value,
        "sessionId": event.session_id,
        "epoch": event.epoch,
        "mode": event.mode,
        "timestampMs": event.timestamp_ms,
        "untrustedData": True,
    }
    if event.message:
        payload["message"] = event.message
    if event.segment is not None:
        payload["segment"] = {
            "text": event.segment.text,
            "startSeconds": event.segment.start_seconds,
            "endSeconds": event.segment.end_seconds,
        }
    return payload


def _safe_upload_extension(filename: str | None, *, is_video: bool) -> str:
    if filename:
        ext = Path(filename).suffix.lower()
        if ext in SUPPORTED_MEDIA_EXTENSIONS:
            return ext
    return ".mp4" if is_video else ".wav"


def _is_same_origin_ws(origin_header: str, host_header: str) -> bool:
    """Verify WebSocket ``Origin`` header matches the request ``Host`` header."""
    if not host_header.strip():
        return False
    parsed = urllib.parse.urlsplit(origin_header.strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return False
    return parsed.netloc.lower() == host_header.strip().lower()


def _extract_ws_ticket(websocket: WebSocket) -> tuple[str | None, str | None]:
    """Extract ticket from ``x-asr-ticket`` or ``Sec-WebSocket-Protocol`` (``asr-ticket.<token>``)."""
    header_ticket = (websocket.headers.get("x-asr-ticket") or "").strip()
    if header_ticket:
        return header_ticket, None

    raw_proto = websocket.headers.get("sec-websocket-protocol") or ""
    for item in raw_proto.split(","):
        proto = item.strip()
        if proto.startswith(_WS_TICKET_PROTOCOL_PREFIX):
            token = proto[len(_WS_TICKET_PROTOCOL_PREFIX) :].strip()
            if token:
                return token, proto
    return None, None


class _RealtimeTicketStore:
    """Thread-safe, short-lived, single-use SHA-256 ticket store for realtime WebSocket auth."""

    def __init__(self, *, ttl_seconds: float = _WS_TICKET_TTL_SECONDS) -> None:
        self._ttl_seconds = float(ttl_seconds)
        self._lock = threading.Lock()
        self._tickets: dict[str, tuple[str, str, float]] = {}

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, (_, _, exp) in self._tickets.items() if exp <= now]
        for k in expired:
            self._tickets.pop(k, None)

    def mint(self, tenant_id: str, user_id: str) -> str:
        raw_token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            self._tickets[digest] = (tenant_id, user_id, now + self._ttl_seconds)
        return raw_token

    def consume(self, raw_token: str) -> tuple[str, str] | None:
        if not raw_token:
            return None
        digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            entry = self._tickets.pop(digest, None)
        if entry is None:
            return None
        tenant_id, user_id, expires_at = entry
        if expires_at <= now:
            return None
        return tenant_id, user_id


class AsrRuntimeContainer:
    """Lazy ASR runtime container: zero model load on startup, zero crash if model missing."""

    def __init__(
        self,
        config: AsrConfig | None = None,
        *,
        enabled: bool | None = None,
        model_manager: AsrModelManager | None = None,
        registry: AsrProviderRegistry | None = None,
        scheduler: AsrInferenceScheduler | None = None,
        metrics: AsrMetrics | None = None,
        vad_backend: VadBackend | None = None,
        vad_backend_factory: Callable[[], VadBackend] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._config = config if config is not None else AsrConfig.from_env()
        self._enabled = (
            bool(enabled)
            if enabled is not None
            else (bool(getattr(self._config, "enabled", True)) and _env_asr_enabled())
        )
        self._metrics = metrics
        self._model_manager = model_manager
        self._registry = registry
        self._kanaria: KanariaAsrProvider | None = None
        self._scheduler = scheduler
        self._transcription_service: TranscriptionService | None = None
        self._video_service: VideoTranscriptionService | None = None
        self._realtime_manager: RealtimeAsrSessionManager | None = None
        self._vad_backend = vad_backend
        self._vad_backend_factory = vad_backend_factory
        self._ticket_store = _RealtimeTicketStore()

    @property
    def config(self) -> AsrConfig:
        with self._lock:
            return self._config

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def metrics(self) -> AsrMetrics:
        with self._lock:
            if self._metrics is None:
                self._metrics = AsrMetrics()
            return self._metrics

    @property
    def model_manager(self) -> AsrModelManager:
        with self._lock:
            if self._model_manager is None:
                self._model_manager = AsrModelManager(
                    self._config.model_cache_dir,
                    offline_mode=self._config.offline_mode,
                )
            return self._model_manager

    @property
    def kanaria(self) -> KanariaAsrProvider:
        with self._lock:
            if self._kanaria is None:
                self._kanaria = KanariaAsrProvider(self._config, self.model_manager)
            return self._kanaria

    @property
    def registry(self) -> AsrProviderRegistry:
        with self._lock:
            if self._registry is None:
                reg = AsrProviderRegistry()
                reg.register(self.kanaria)
                self._registry = reg
            return self._registry

    @property
    def scheduler(self) -> AsrInferenceScheduler:
        with self._lock:
            if self._scheduler is None:
                default_provider = self.registry.get(AsrProviderRegistry.DEFAULT_JAPANESE_PROVIDER_ID)
                provider = default_provider if default_provider is not None else self.kanaria
                self._scheduler = AsrInferenceScheduler(provider, self._config, self.metrics)
            return self._scheduler

    @property
    def transcription_service(self) -> TranscriptionService:
        with self._lock:
            if self._transcription_service is None:
                self._transcription_service = TranscriptionService(
                    self._config,
                    registry=self.registry,
                    scheduler=self.scheduler,
                    model_manager=self.model_manager,
                    metrics=self.metrics,
                    vad_backend=(
                        self._vad_backend
                        if self._vad_backend is not None
                        else (self._vad_backend_factory() if self._vad_backend_factory is not None else None)
                    ),
                    enabled=self._enabled,
                )
            return self._transcription_service

    @property
    def video_service(self) -> VideoTranscriptionService:
        with self._lock:
            if self._video_service is None:
                self._video_service = VideoTranscriptionService(self.transcription_service)
            return self._video_service

    @property
    def realtime_manager(self) -> RealtimeAsrSessionManager:
        with self._lock:
            if self._realtime_manager is None:
                self._realtime_manager = RealtimeAsrSessionManager(
                    self.scheduler,
                    config=self._config,
                    enabled=self._enabled,
                )
            return self._realtime_manager

    @property
    def ticket_store(self) -> _RealtimeTicketStore:
        return self._ticket_store

    def create_vad_backend(self) -> VadBackend:
        """Create a fresh per-session VAD backend so concurrent sessions never share mutable state."""
        with self._lock:
            if self._vad_backend_factory is not None:
                return self._vad_backend_factory()
            if self._vad_backend is not None:
                return self._vad_backend
            return SileroVadOnnx(self.model_manager, config=self._config)

    def public_config(self) -> dict[str, Any]:
        with self._lock:
            data = self._config.to_public_dict()
            data["enabled"] = self._enabled
            return data

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Atomically validate and apply mutable runtime ASR configuration updates."""
        with self._lock:
            candidate = copy.deepcopy(self._config)
            new_enabled = self._enabled

            if "preset" in patch and patch["preset"] is not None:
                preset = AsrResourcePreset(str(patch["preset"]).strip().lower())
                candidate.apply_preset(preset)
            if "decoding_mode" in patch and patch["decoding_mode"] is not None:
                candidate.decoding_mode = AsrDecodingMode(str(patch["decoding_mode"]).strip().lower())
            if "beam_width" in patch and patch["beam_width"] is not None:
                candidate.beam_width = int(patch["beam_width"])
            if "idle_unload_seconds" in patch and patch["idle_unload_seconds"] is not None:
                candidate.idle_unload_seconds = float(patch["idle_unload_seconds"])
            if "offline_mode" in patch and patch["offline_mode"] is not None:
                candidate.offline_mode = bool(patch["offline_mode"])
            if "allow_external_fallback" in patch and patch["allow_external_fallback"] is not None:
                candidate.allow_external_fallback = bool(patch["allow_external_fallback"])
            if "vad_threshold" in patch and patch["vad_threshold"] is not None:
                candidate.vad_threshold = float(patch["vad_threshold"])
            if "vad_min_speech_ms" in patch and patch["vad_min_speech_ms"] is not None:
                candidate.vad_min_speech_ms = int(patch["vad_min_speech_ms"])
            if "vad_min_silence_ms" in patch and patch["vad_min_silence_ms"] is not None:
                candidate.vad_min_silence_ms = int(patch["vad_min_silence_ms"])
            if "vad_speech_pad_ms" in patch and patch["vad_speech_pad_ms"] is not None:
                candidate.vad_speech_pad_ms = int(patch["vad_speech_pad_ms"])
            if "vad_max_utterance_ms" in patch and patch["vad_max_utterance_ms"] is not None:
                candidate.vad_max_utterance_ms = int(patch["vad_max_utterance_ms"])
            if "enabled" in patch and patch["enabled"] is not None:
                new_enabled = bool(patch["enabled"])

            # Validate candidate BEFORE mutating live state (atomic rollback on error).
            candidate.validate()

            self._config = candidate
            self._enabled = new_enabled
            if self._transcription_service is not None:
                self._transcription_service._config = candidate
                self._transcription_service.enabled = new_enabled
            if self._realtime_manager is not None:
                self._realtime_manager._config = candidate
                self._realtime_manager._enabled = new_enabled

            return self.public_config()

    def health_payload(self) -> dict[str, Any]:
        """Return safe operational health status without loading or downloading models."""
        with self._lock:
            enabled = self._enabled
            model_id = self._config.model_id
            model_loaded = self._kanaria.is_loaded() if self._kanaria is not None else False
            if not enabled:
                return {
                    "status": "disabled",
                    "asrEnabled": False,
                    "modelId": model_id,
                    "modelLoaded": False,
                    "modelInstalled": False,
                }
            try:
                verification = self.model_manager.verify_model(model_id, check_hashes=False)
                installed = verification.is_valid
            except AsrError:
                installed = False
            return {
                "status": "ready" if installed else "model_not_downloaded",
                "asrEnabled": True,
                "modelId": model_id,
                "modelLoaded": model_loaded,
                "modelInstalled": installed,
            }


def build_asr_router(
    scope: Callable[..., Any],
    container: AsrRuntimeContainer | None = None,
    *,
    operator_auth: Callable[..., Any] | None = None,
) -> APIRouter:
    """Build the FastAPI APIRouter for native ASR endpoints."""
    router = APIRouter(prefix="/v1/asr", tags=["asr"])
    rt = container if container is not None else AsrRuntimeContainer()
    scope_dep: Any = Depends(scope)

    async def _operator_scope(
        request: Request,
        s: Any = scope_dep,
    ) -> Any:
        if operator_auth is not None:
            decision = operator_auth(s)
            if inspect.isawaitable(decision):
                decision = await decision
            if decision is False:
                raise HTTPException(status_code=403, detail={"error": "OPERATOR_REQUIRED"})
            return s

        if bool(getattr(s, "is_operator", False)):
            return s

        role = getattr(s, "role", None)
        if isinstance(role, str) and role.strip().lower() in {"admin", "operator"}:
            return s

        expected_token = os.environ.get("AIAGENT_ASR_OPERATOR_TOKEN", "").strip()
        provided_token = (request.headers.get("x-asr-operator-token") or "").strip()
        if expected_token and provided_token and hmac.compare_digest(provided_token, expected_token):
            return s

        raise HTTPException(status_code=403, detail={"error": "OPERATOR_REQUIRED"})

    operator_dep: Any = Depends(_operator_scope)

    @router.get("/capabilities")
    async def get_capabilities(
        _s: Any = scope_dep,
    ) -> dict[str, Any]:
        providers = [_capability_to_dict(cap) for cap in rt.registry.list_providers()]
        return {
            "enabled": rt.enabled,
            "defaultProvider": AsrProviderRegistry.DEFAULT_JAPANESE_PROVIDER_ID,
            "providers": providers,
        }

    @router.get("/health")
    async def get_health(
        _s: Any = scope_dep,
    ) -> dict[str, Any]:
        return rt.health_payload()

    @router.get("/metrics")
    async def get_metrics(
        _s: Any = operator_dep,
    ) -> dict[str, Any]:
        return rt.metrics.snapshot()

    @router.get("/config")
    async def get_config(
        _s: Any = scope_dep,
    ) -> dict[str, Any]:
        return rt.public_config()

    @router.patch("/config")
    async def patch_config(
        request: Request,
        _s: Any = operator_dep,
    ) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail={"error": "INVALID_JSON"}) from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail={"error": "INVALID_PAYLOAD"})
        try:
            return rt.update_config(body)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail={"error": "INVALID_CONFIG", "message": str(exc)}) from exc

    @router.get("/models")
    async def list_models(
        _s: Any = scope_dep,
    ) -> dict[str, Any]:
        return rt.model_manager.get_status(check_hashes=False)

    @router.post("/models/{model_id}/download")
    async def download_model(
        model_id: str,
        _s: Any = operator_dep,
    ) -> dict[str, Any]:
        try:
            await asyncio.to_thread(rt.model_manager.ensure_model, model_id)
            return rt.model_manager.get_status(model_id, check_hashes=False)
        except AsrError as exc:
            raise _asr_error_to_http(exc) from None

    @router.delete("/models/{model_id}")
    async def delete_model(
        model_id: str,
        _s: Any = operator_dep,
    ) -> dict[str, Any]:
        try:
            deleted = await asyncio.to_thread(rt.model_manager.delete_model, model_id)
            return {"modelId": model_id, "deleted": deleted}
        except AsrError as exc:
            raise _asr_error_to_http(exc) from None

    @router.post("/transcriptions")
    async def create_transcription(
        file: Annotated[UploadFile, File(...)],
        s: Any = scope_dep,
        language: Annotated[str, Form()] = "ja",
        provider_id: Annotated[str | None, Form()] = None,
        decoding_mode: Annotated[str | None, Form()] = None,
        is_video: Annotated[bool, Form()] = False,
        audio_track_index: Annotated[int | None, Form()] = None,
    ) -> dict[str, Any]:
        if not rt.enabled:
            raise HTTPException(
                status_code=503,
                detail={"code": AsrErrorCode.PROVIDER_UNAVAILABLE.value, "message": "Native ASR is disabled."},
            )

        parsed_decoding: AsrDecodingMode | None = None
        if decoding_mode is not None and decoding_mode.strip():
            try:
                parsed_decoding = AsrDecodingMode(decoding_mode.strip().lower())
            except ValueError as exc:
                raise HTTPException(
                    status_code=400,
                    detail={"error": "INVALID_DECODING_MODE", "message": str(exc)},
                ) from exc

        suffix = _safe_upload_extension(file.filename, is_video=is_video)
        max_bytes = rt.config.max_input_bytes
        tmp_path: Path | None = None
        job_id = f"tx-{uuid.uuid4().hex[:12]}"
        tenant_id = str(s.tenant_id)
        user_id = str(s.user_id)

        try:
            written = 0
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tf:
                tmp_path = Path(tf.name)
                while True:
                    chunk = await file.read(_UPLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > max_bytes:
                        raise HTTPException(
                            status_code=413,
                            detail={
                                "code": AsrErrorCode.AUDIO_TOO_LONG.value,
                                "message": f"Uploaded file exceeds max_input_bytes ({max_bytes}).",
                            },
                        )
                    tf.write(chunk)

            if written == 0:
                raise HTTPException(
                    status_code=400,
                    detail={"code": AsrErrorCode.INVALID_AUDIO.value, "message": "Uploaded media file is empty."},
                )

            if is_video:
                video_res = await rt.video_service.transcribe_video(
                    tmp_path,
                    language=language,
                    audio_track_index=audio_track_index,
                    provider_id=provider_id,
                    decoding_mode=parsed_decoding,
                    priority=AsrJobPriority.BATCH,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    vad_backend=rt.create_vad_backend(),
                    job_id=job_id,
                )
                if not video_res.has_audio_track or video_res.transcription is None:
                    return {
                        "jobId": job_id,
                        "untrustedData": True,
                        "hasAudioTrack": False,
                        "audioTrackIndex": None,
                        "text": "",
                        "segments": [],
                        "agentPayload": None,
                    }
                payload = _result_to_dict(video_res.transcription, job_id=job_id)
                payload["hasAudioTrack"] = True
                payload["audioTrackIndex"] = video_res.audio_track_index
                return payload

            req = TranscriptionRequest(
                audio_path=tmp_path,
                language=language,
                provider_id=provider_id,
                decoding_mode=parsed_decoding,
                priority=AsrJobPriority.INTERACTIVE,
            )
            result = await rt.transcription_service.transcribe(
                req,
                tenant_id=tenant_id,
                user_id=user_id,
                audio_track_index=audio_track_index,
                vad_backend=rt.create_vad_backend(),
                job_id=job_id,
            )
            return _result_to_dict(result, job_id=job_id)
        except AsrError as exc:
            raise _asr_error_to_http(exc) from None
        finally:
            await file.close()
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    @router.get("/transcriptions/{job_id}")
    async def get_transcription_job(
        job_id: str,
        s: Any = scope_dep,
    ) -> dict[str, Any]:
        record = rt.transcription_service.get_job(job_id, str(s.tenant_id), str(s.user_id))
        if record is None:
            raise HTTPException(status_code=404, detail={"error": "NOT_FOUND"})
        return _job_record_to_dict(record)

    @router.post("/transcriptions/{job_id}/cancel")
    async def cancel_transcription_job(
        job_id: str,
        s: Any = scope_dep,
    ) -> dict[str, Any]:
        cancelled = rt.transcription_service.cancel_job(job_id, str(s.tenant_id), str(s.user_id))
        if not cancelled:
            raise HTTPException(status_code=404, detail={"error": "NOT_FOUND"})
        return {"jobId": job_id, "cancelled": True}

    @router.post("/realtime/ticket")
    async def create_realtime_ticket(
        s: Any = scope_dep,
    ) -> dict[str, Any]:
        if not rt.enabled:
            raise HTTPException(
                status_code=503,
                detail={"code": AsrErrorCode.PROVIDER_UNAVAILABLE.value, "message": "Native ASR is disabled."},
            )
        ticket = rt.ticket_store.mint(str(s.tenant_id), str(s.user_id))
        return {"ticket": ticket, "expiresInSeconds": int(_WS_TICKET_TTL_SECONDS)}

    @router.websocket("/realtime")
    async def realtime_asr_ws(websocket: WebSocket) -> None:
        # Reject forbidden identity/secret query parameters BEFORE accept().
        if any(param in websocket.query_params for param in _FORBIDDEN_WS_QUERY_PARAMS):
            await websocket.close(code=1008)
            return

        # Enforce same-origin check when Origin header is present BEFORE accept().
        origin_header = websocket.headers.get("origin")
        if origin_header is not None:
            host_header = websocket.headers.get("host") or ""
            if not _is_same_origin_ws(origin_header, host_header):
                await websocket.close(code=1008)
                return

        raw_ticket, selected_subprotocol = _extract_ws_ticket(websocket)
        if raw_ticket is None:
            await websocket.close(code=1008)
            return

        verified_owner = rt.ticket_store.consume(raw_ticket)
        if verified_owner is None:
            await websocket.close(code=1008)
            return

        tenant_id, user_id = verified_owner
        language = websocket.query_params.get("language", "ja")

        if selected_subprotocol is not None:
            await websocket.accept(subprotocol=selected_subprotocol)
        else:
            await websocket.accept()

        session_id: str | None = None

        try:
            session, started_evt = rt.realtime_manager.create_session(
                tenant_id=tenant_id,
                user_id=user_id,
                vad_backend=rt.create_vad_backend(),
                language=language,
            )
            session_id = session.session_id
            await websocket.send_json(_realtime_event_to_dict(started_evt))

            while True:
                msg = await websocket.receive()
                msg_type = msg.get("type")
                if msg_type == "websocket.disconnect":
                    break

                raw_bytes = msg.get("bytes")
                if raw_bytes is not None:
                    if len(raw_bytes) > _MAX_WS_FRAME_BYTES:
                        await websocket.close(code=1009)
                        break
                    events = await session.push_audio(raw_bytes)
                    for evt in events:
                        await websocket.send_json(_realtime_event_to_dict(evt))
                    continue

                raw_text = msg.get("text")
                if raw_text is not None:
                    if len(raw_text.encode("utf-8")) > _MAX_WS_FRAME_BYTES:
                        await websocket.close(code=1009)
                        break
                    try:
                        control = json.loads(raw_text)
                    except json.JSONDecodeError:
                        await websocket.send_json({"eventKind": "error", "message": "Invalid JSON control frame."})
                        continue
                    action = str(control.get("type", "")).lower() if isinstance(control, dict) else ""
                    if action == "finish":
                        for evt in await session.finish():
                            await websocket.send_json(_realtime_event_to_dict(evt))
                    elif action == "reset":
                        new_epoch = session.reset_epoch()
                        await websocket.send_json(
                            {"eventKind": "epoch_reset", "sessionId": session.session_id, "epoch": new_epoch}
                        )
                    elif action == "close":
                        break
        except WebSocketDisconnect:
            pass
        except AsrError as exc:
            try:
                await websocket.send_json({"eventKind": "error", "error": exc.to_dict()})
            except Exception:
                pass
        finally:
            if session_id is not None:
                rt.realtime_manager.close_session(tenant_id, user_id, session_id)

    return router


__all__ = [
    "AsrRuntimeContainer",
    "build_asr_router",
]
