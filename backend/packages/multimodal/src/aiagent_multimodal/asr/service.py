"""Long-form audio & video transcription services with VAD, deduplication, and job tracking (Waves 4 & 5)."""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from aiagent_multimodal.asr.config import AsrConfig
from aiagent_multimodal.asr.contracts import (
    AsrDecodingMode,
    AsrError,
    AsrErrorCode,
    AsrJobPriority,
    AsrJobState,
    AsrProvider,
    AsrProviderRegistry,
    CancellationToken,
    TranscriptionProgress,
    TranscriptionRequest,
    TranscriptionResult,
    TranscriptionSegment,
)
from aiagent_multimodal.asr.kanaria import KanariaAsrProvider
from aiagent_multimodal.asr.model_manager import AsrModelManager
from aiagent_multimodal.asr.observability import AsrMetrics
from aiagent_multimodal.asr.preprocessor import (
    SUPPORTED_MEDIA_EXTENSIONS,
    TARGET_SAMPLE_RATE_HZ,
    MediaProbeInfo,
    probe_media,
    resample_linear_f32,
    stream_pcm_16k_mono,
    validate_media_path,
)
from aiagent_multimodal.asr.scheduler import AsrInferenceScheduler
from aiagent_multimodal.asr.vad import VAD_CHUNK_SAMPLES, SileroVadOnnx, VadBackend, VadSegmenter

_HASH_CHUNK_BYTES: int = 1024 * 1024


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            block = fh.read(_HASH_CHUNK_BYTES)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _sha256_pcm(pcm_f32: NDArray[np.float32], sample_rate_hz: int) -> str:
    digest = hashlib.sha256()
    digest.update(str(sample_rate_hz).encode("ascii"))
    digest.update(pcm_f32.tobytes())
    return digest.hexdigest()


def _iter_pcm_chunks(
    pcm_f32: NDArray[np.float32],
    *,
    sample_rate_hz: int,
    chunk_samples: int = VAD_CHUNK_SAMPLES,
) -> Iterator[NDArray[np.float32]]:
    arr = np.ascontiguousarray(pcm_f32, dtype=np.float32)
    if sample_rate_hz != TARGET_SAMPLE_RATE_HZ:
        arr = resample_linear_f32(arr, sample_rate_hz, TARGET_SAMPLE_RATE_HZ)
    total = int(arr.shape[0])
    for offset in range(0, total, chunk_samples):
        yield arr[offset : offset + chunk_samples]


@dataclass(frozen=True)
class AsrJobRecord:
    """Tenant-scoped snapshot of a tracked transcription job."""

    job_id: str
    tenant_id: str
    user_id: str
    state: AsrJobState
    created_at_ms: int
    updated_at_ms: int
    progress: TranscriptionProgress | None = None
    result: TranscriptionResult | None = None
    error: AsrError | None = None


@dataclass
class _MutableJobEntry:
    job_id: str
    tenant_id: str
    user_id: str
    state: AsrJobState
    cancel_token: CancellationToken
    created_at_ms: int
    updated_at_ms: int
    progress: TranscriptionProgress | None = None
    result: TranscriptionResult | None = None
    error: AsrError | None = None

    def snapshot(self) -> AsrJobRecord:
        return AsrJobRecord(
            job_id=self.job_id,
            tenant_id=self.tenant_id,
            user_id=self.user_id,
            state=self.state,
            created_at_ms=self.created_at_ms,
            updated_at_ms=self.updated_at_ms,
            progress=self.progress,
            result=self.result,
            error=self.error,
        )


_ITER_SENTINEL: object = object()
_DedupKey = tuple[str, str, str, str, str, str, str, str, int | None]


class TranscriptionService:
    """End-to-end streaming audio transcription service with VAD, dedup cache, and job tracking."""

    def __init__(
        self,
        config: AsrConfig | None = None,
        *,
        registry: AsrProviderRegistry | None = None,
        scheduler: AsrInferenceScheduler | None = None,
        model_manager: AsrModelManager | None = None,
        metrics: AsrMetrics | None = None,
        vad_backend: VadBackend | None = None,
        allowed_media_root: Path | None = None,
        cache_max_entries: int = 128,
        max_tracked_jobs: int = 1024,
        enabled: bool = True,
    ) -> None:
        self._config = config if config is not None else AsrConfig()
        self._config.validate()
        self._enabled = bool(enabled)
        self._model_manager = (
            model_manager
            if model_manager is not None
            else AsrModelManager(
                self._config.model_cache_dir,
                offline_mode=self._config.offline_mode,
            )
        )
        self._metrics = metrics if metrics is not None else AsrMetrics()

        if registry is not None:
            self._registry = registry
        else:
            self._registry = AsrProviderRegistry()
            self._registry.register(KanariaAsrProvider(self._config, self._model_manager))

        self._schedulers_lock = threading.Lock()
        self._schedulers: dict[str, AsrInferenceScheduler] = {}
        self._owned_schedulers: list[AsrInferenceScheduler] = []
        if scheduler is not None:
            default_provider = self._registry.get(AsrProviderRegistry.DEFAULT_JAPANESE_PROVIDER_ID)
            if default_provider is not None:
                self._schedulers[default_provider.provider_id] = scheduler
            else:
                self._schedulers["__default__"] = scheduler
        self._injected_scheduler = scheduler

        self._default_vad_backend = vad_backend
        self._allowed_media_root = allowed_media_root

        self._cache_lock = threading.Lock()
        self._cache_max_entries = max(1, int(cache_max_entries))
        self._dedup_cache: OrderedDict[_DedupKey, TranscriptionResult] = OrderedDict()

        self._jobs_lock = threading.Lock()
        self._max_tracked_jobs = max(1, int(max_tracked_jobs))
        self._jobs: OrderedDict[str, _MutableJobEntry] = OrderedDict()

    @property
    def config(self) -> AsrConfig:
        """Return the service configuration."""
        return self._config

    @property
    def enabled(self) -> bool:
        """Return True if native ASR is enabled."""
        return self._enabled and bool(getattr(self._config, "enabled", True))

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._enabled = bool(value)

    @property
    def registry(self) -> AsrProviderRegistry:
        """Return the ASR provider registry."""
        return self._registry

    @property
    def metrics(self) -> AsrMetrics:
        """Return the operational metrics tracker."""
        return self._metrics

    def _scheduler_for(self, provider: AsrProvider) -> AsrInferenceScheduler:
        with self._schedulers_lock:
            existing = self._schedulers.get(provider.provider_id)
            if existing is not None:
                return existing
            if self._injected_scheduler is not None and "__default__" in self._schedulers:
                return self._injected_scheduler
            created = AsrInferenceScheduler(provider, self._config, self._metrics)
            self._schedulers[provider.provider_id] = created
            self._owned_schedulers.append(created)
            return created

    def _register_job(
        self,
        job_id: str,
        tenant_id: str,
        user_id: str,
        cancel_token: CancellationToken,
    ) -> _MutableJobEntry:
        now_ms = int(time.time() * 1000)
        entry = _MutableJobEntry(
            job_id=job_id,
            tenant_id=tenant_id,
            user_id=user_id,
            state=AsrJobState.QUEUED,
            cancel_token=cancel_token,
            created_at_ms=now_ms,
            updated_at_ms=now_ms,
        )
        with self._jobs_lock:
            self._jobs[job_id] = entry
            self._jobs.move_to_end(job_id)
            while len(self._jobs) > self._max_tracked_jobs:
                oldest_id, oldest_entry = next(iter(self._jobs.items()))
                if oldest_entry.state in {AsrJobState.QUEUED, AsrJobState.RUNNING}:
                    break
                self._jobs.pop(oldest_id, None)
        return entry

    def get_job(self, job_id: str, tenant_id: str, user_id: str) -> AsrJobRecord | None:
        """Return a tenant- and user-isolated job snapshot, or None if not found/unauthorized."""
        with self._jobs_lock:
            entry = self._jobs.get(job_id)
            if entry is None:
                return None
            if entry.tenant_id != tenant_id or entry.user_id != user_id:
                return None
            return entry.snapshot()

    def cancel_job(
        self,
        job_id: str,
        tenant_id: str,
        user_id: str,
        *,
        reason: str = "cancelled",
    ) -> bool:
        """Cancel a job strictly owned by ``(tenant_id, user_id)``."""
        with self._jobs_lock:
            entry = self._jobs.get(job_id)
            if entry is None or entry.tenant_id != tenant_id or entry.user_id != user_id:
                return False
            if entry.state in {AsrJobState.COMPLETED, AsrJobState.CANCELLED, AsrJobState.FAILED}:
                return False
            entry.cancel_token.cancel(reason)
            entry.updated_at_ms = int(time.time() * 1000)
        return True

    def _cache_get(self, key: _DedupKey) -> TranscriptionResult | None:
        with self._cache_lock:
            hit = self._dedup_cache.get(key)
            if hit is not None:
                self._dedup_cache.move_to_end(key)
            return hit

    def _cache_put(self, key: _DedupKey, value: TranscriptionResult) -> None:
        with self._cache_lock:
            self._dedup_cache[key] = value
            self._dedup_cache.move_to_end(key)
            while len(self._dedup_cache) > self._cache_max_entries:
                self._dedup_cache.popitem(last=False)

    def _emit_progress(
        self,
        entry: _MutableJobEntry,
        callback: Callable[[TranscriptionProgress], None] | None,
        *,
        state: AsrJobState,
        completed_chunks: int,
        processed_seconds: float,
        total_seconds: float,
    ) -> None:
        progress = TranscriptionProgress(
            state=state,
            completed_chunks=completed_chunks,
            total_chunks=completed_chunks,
            processed_seconds=round(processed_seconds, 3),
            total_seconds=round(total_seconds, 3),
        )
        with self._jobs_lock:
            entry.state = state
            entry.progress = progress
            entry.updated_at_ms = int(time.time() * 1000)
        if callback is not None:
            callback(progress)

    async def transcribe(
        self,
        request: TranscriptionRequest,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        audio_track_index: int | None = None,
        cancel_token: CancellationToken | None = None,
        progress_callback: Callable[[TranscriptionProgress], None] | None = None,
        vad_backend: VadBackend | None = None,
        job_id: str | None = None,
    ) -> TranscriptionResult:
        """Transcribe in-memory PCM samples, raw audio bytes, or a streaming audio/video file."""
        if not self.enabled:
            raise AsrError(
                AsrErrorCode.PROVIDER_UNAVAILABLE,
                "Native ASR is disabled by configuration.",
            )

        provider = self._registry.resolve(
            request.language,
            requested_provider_id=request.provider_id,
            allow_external_fallback=request.allow_external_fallback or self._config.allow_external_fallback,
        )
        scheduler = self._scheduler_for(provider)

        eff_tenant = tenant_id if tenant_id is not None else str(request.metadata.get("tenant_id", ""))
        eff_user = user_id if user_id is not None else str(request.metadata.get("user_id", ""))
        decoding_mode = request.decoding_mode or self._config.decoding_mode
        timeout_seconds = (
            request.timeout_seconds if request.timeout_seconds is not None else self._config.timeout_seconds
        )
        if timeout_seconds <= 0.0:
            raise AsrError(AsrErrorCode.TIMEOUT, "timeout_seconds must be > 0.")

        token = (
            cancel_token
            if cancel_token is not None
            else (request.cancellation_token if request.cancellation_token is not None else CancellationToken())
        )
        cb = progress_callback if progress_callback is not None else request.progress_callback
        jid = job_id or f"tx-{uuid.uuid4().hex[:12]}"
        job_entry = self._register_job(jid, eff_tenant, eff_user, token)

        t_wall_start = time.monotonic()
        deadline = t_wall_start + timeout_seconds
        temp_path: Path | None = None

        try:
            token.raise_if_cancelled()

            resolved_path: Path | None = None
            pcm_arr: NDArray[np.float32] | None = None
            total_seconds: float = 0.0

            if request.audio_samples is not None:
                pcm_arr = np.ascontiguousarray(np.asarray(request.audio_samples, dtype=np.float32))
                if pcm_arr.ndim != 1:
                    raise AsrError(
                        AsrErrorCode.INVALID_AUDIO,
                        f"Expected 1-D PCM samples, got shape {pcm_arr.shape}.",
                    )
                if not bool(np.all(np.isfinite(pcm_arr))):
                    raise AsrError(
                        AsrErrorCode.INVALID_AUDIO,
                        "PCM samples contain non-finite (NaN or Inf) values.",
                    )
                if request.sample_rate <= 0:
                    raise AsrError(
                        AsrErrorCode.INVALID_AUDIO,
                        f"sample_rate must be > 0, got {request.sample_rate}.",
                    )
                total_seconds = float(pcm_arr.shape[0]) / float(request.sample_rate)
                if total_seconds > self._config.max_audio_duration_seconds:
                    raise AsrError(
                        AsrErrorCode.AUDIO_TOO_LONG,
                        (
                            f"Audio duration ({total_seconds:.1f}s) exceeds maximum "
                            f"({self._config.max_audio_duration_seconds:.1f}s)."
                        ),
                    )
                content_sha256 = _sha256_pcm(pcm_arr, request.sample_rate)
            elif request.audio_path is not None:
                resolved_path = validate_media_path(
                    request.audio_path,
                    allowed_root=self._allowed_media_root,
                    max_bytes=self._config.max_input_bytes,
                )
                probe = await asyncio.to_thread(probe_media, resolved_path, timeout_seconds=min(15.0, timeout_seconds))
                if not probe.audio_streams:
                    raise AsrError(AsrErrorCode.INVALID_AUDIO, "Media file contains no audio streams.")
                if probe.duration_ms is not None:
                    total_seconds = probe.duration_ms / 1000.0
                    if total_seconds > self._config.max_audio_duration_seconds:
                        raise AsrError(
                            AsrErrorCode.AUDIO_TOO_LONG,
                            (
                                f"Audio duration ({total_seconds:.1f}s) exceeds maximum "
                                f"({self._config.max_audio_duration_seconds:.1f}s)."
                            ),
                        )
                content_sha256 = await asyncio.to_thread(_sha256_file, resolved_path)
            elif request.audio_bytes is not None:
                if len(request.audio_bytes) > self._config.max_input_bytes:
                    raise AsrError(
                        AsrErrorCode.AUDIO_TOO_LONG,
                        f"Audio payload ({len(request.audio_bytes)} bytes) exceeds max_input_bytes.",
                    )
                raw_ext = str(request.metadata.get("extension", ".wav")).strip().lower()
                if not raw_ext or "/" in raw_ext or "\\" in raw_ext or "\x00" in raw_ext or ".." in raw_ext:
                    raise AsrError(
                        AsrErrorCode.UNSUPPORTED_FORMAT,
                        f"Unsupported or unsafe audio extension {raw_ext!r}.",
                        details={"extension": raw_ext},
                    )
                ext = raw_ext if raw_ext.startswith(".") else f".{raw_ext}"
                if ext not in SUPPORTED_MEDIA_EXTENSIONS:
                    raise AsrError(
                        AsrErrorCode.UNSUPPORTED_FORMAT,
                        f"Unsupported audio extension {ext!r}.",
                        details={"extension": ext},
                    )
                with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tf:
                    tf.write(request.audio_bytes)
                    temp_path = Path(tf.name)
                resolved_path = temp_path
                probe = await asyncio.to_thread(probe_media, resolved_path, timeout_seconds=min(15.0, timeout_seconds))
                if not probe.audio_streams:
                    raise AsrError(AsrErrorCode.INVALID_AUDIO, "Audio payload contains no audio streams.")
                if probe.duration_ms is not None:
                    total_seconds = probe.duration_ms / 1000.0
                    if total_seconds > self._config.max_audio_duration_seconds:
                        raise AsrError(
                            AsrErrorCode.AUDIO_TOO_LONG,
                            (
                                f"Audio duration ({total_seconds:.1f}s) exceeds maximum "
                                f"({self._config.max_audio_duration_seconds:.1f}s)."
                            ),
                        )
                content_sha256 = hashlib.sha256(request.audio_bytes).hexdigest()
            else:
                raise AsrError(
                    AsrErrorCode.INVALID_AUDIO,
                    "One of audio_samples, audio_path, or audio_bytes must be provided.",
                )

            dedup_key: _DedupKey = (
                eff_tenant,
                eff_user,
                content_sha256,
                provider.provider_id,
                self._config.model_id,
                provider.capabilities.model_version,
                request.language,
                decoding_mode.value,
                audio_track_index,
            )

            cached = self._cache_get(dedup_key)
            if cached is not None:
                with self._jobs_lock:
                    job_entry.result = cached
                self._emit_progress(
                    job_entry,
                    cb,
                    state=AsrJobState.COMPLETED,
                    completed_chunks=len(cached.segments),
                    processed_seconds=cached.duration_seconds,
                    total_seconds=cached.duration_seconds,
                )
                return cached

            self._emit_progress(
                job_entry,
                cb,
                state=AsrJobState.RUNNING,
                completed_chunks=0,
                processed_seconds=0.0,
                total_seconds=total_seconds,
            )

            active_vad = (
                vad_backend
                if vad_backend is not None
                else (
                    self._default_vad_backend
                    if self._default_vad_backend is not None
                    else SileroVadOnnx(self._model_manager, config=self._config)
                )
            )
            active_vad.reset_state()

            segmenter = VadSegmenter(
                active_vad,
                threshold=self._config.vad_threshold,
                min_speech_ms=self._config.vad_min_speech_ms,
                min_silence_ms=self._config.vad_min_silence_ms,
                speech_pad_ms=self._config.vad_speech_pad_ms,
                max_utterance_ms=self._config.vad_max_utterance_ms,
                sample_rate_hz=TARGET_SAMPLE_RATE_HZ,
            )

            segments: list[TranscriptionSegment] = []

            async def _transcribe_utterance(utt_pcm: NDArray[np.float32], start_ms: int, end_ms: int) -> None:
                token.raise_if_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise AsrError(
                        AsrErrorCode.TIMEOUT,
                        f"Transcription job '{jid}' timed out after {timeout_seconds}s.",
                        retryable=True,
                    )

                utt_req = TranscriptionRequest(
                    audio_samples=utt_pcm,
                    sample_rate=TARGET_SAMPLE_RATE_HZ,
                    language=request.language,
                    provider_id=provider.provider_id,
                    decoding_mode=decoding_mode,
                    priority=request.priority,
                    allow_external_fallback=request.allow_external_fallback,
                    timeout_seconds=remaining,
                    cancellation_token=token,
                )
                utt_result = await scheduler.submit(utt_req)
                cleaned = utt_result.text.strip()
                if cleaned:
                    segments.append(
                        TranscriptionSegment(
                            text=cleaned,
                            start_seconds=round(start_ms / 1000.0, 3),
                            end_seconds=round(end_ms / 1000.0, 3),
                            confidence=None,
                            tokens=(),
                            speaker=None,
                        )
                    )

                self._emit_progress(
                    job_entry,
                    cb,
                    state=AsrJobState.RUNNING,
                    completed_chunks=len(segments),
                    processed_seconds=end_ms / 1000.0,
                    total_seconds=total_seconds,
                )

            if pcm_arr is not None:
                for chunk in _iter_pcm_chunks(
                    pcm_arr,
                    sample_rate_hz=request.sample_rate,
                    chunk_samples=VAD_CHUNK_SAMPLES,
                ):
                    token.raise_if_cancelled()
                    if time.monotonic() > deadline:
                        raise AsrError(
                            AsrErrorCode.TIMEOUT,
                            f"Transcription job '{jid}' timed out after {timeout_seconds}s.",
                            retryable=True,
                        )
                    for utt in segmenter.process_chunk(chunk):
                        await _transcribe_utterance(utt.pcm_f32, utt.start_ms, utt.end_ms)
                    if (
                        segmenter.sample_offset / float(TARGET_SAMPLE_RATE_HZ)
                    ) > self._config.max_audio_duration_seconds:
                        raise AsrError(
                            AsrErrorCode.AUDIO_TOO_LONG,
                            (
                                f"Streamed audio duration exceeds maximum "
                                f"({self._config.max_audio_duration_seconds:.1f}s)."
                            ),
                        )
            else:
                assert resolved_path is not None
                chunk_iter = stream_pcm_16k_mono(
                    resolved_path,
                    chunk_samples=VAD_CHUNK_SAMPLES,
                    audio_track_index=audio_track_index,
                    cancel_token=token,
                    timeout_seconds=max(1.0, deadline - time.monotonic()),
                )
                try:
                    while True:
                        token.raise_if_cancelled()
                        if time.monotonic() > deadline:
                            raise AsrError(
                                AsrErrorCode.TIMEOUT,
                                f"Transcription job '{jid}' timed out after {timeout_seconds}s.",
                                retryable=True,
                            )
                        nxt = await asyncio.to_thread(next, chunk_iter, _ITER_SENTINEL)
                        if nxt is _ITER_SENTINEL:
                            break
                        assert isinstance(nxt, np.ndarray)
                        for utt in segmenter.process_chunk(nxt):
                            await _transcribe_utterance(utt.pcm_f32, utt.start_ms, utt.end_ms)
                        if (
                            segmenter.sample_offset / float(TARGET_SAMPLE_RATE_HZ)
                        ) > self._config.max_audio_duration_seconds:
                            raise AsrError(
                                AsrErrorCode.AUDIO_TOO_LONG,
                                (
                                    f"Streamed audio duration exceeds maximum "
                                    f"({self._config.max_audio_duration_seconds:.1f}s)."
                                ),
                            )
                finally:
                    close_fn = getattr(chunk_iter, "close", None)
                    if callable(close_fn):
                        close_fn()

            for utt in segmenter.flush():
                await _transcribe_utterance(utt.pcm_f32, utt.start_ms, utt.end_ms)

            streamed_seconds = segmenter.sample_offset / float(TARGET_SAMPLE_RATE_HZ)
            final_duration_seconds = total_seconds if total_seconds > 0.0 else streamed_seconds
            processing_seconds = time.monotonic() - t_wall_start
            joined_text = (
                "\n".join(seg.text for seg in segments) if len(segments) > 1 else (segments[0].text if segments else "")
            )

            result = TranscriptionResult(
                text=joined_text,
                language=request.language,
                provider_id=provider.provider_id,
                provider_kind=provider.capabilities.kind,
                model_id=self._config.model_id,
                duration_seconds=round(final_duration_seconds, 4),
                processing_seconds=round(processing_seconds, 4),
                decoding_mode=decoding_mode,
                segments=tuple(segments),
                untrusted_data=True,
            )

            self._cache_put(dedup_key, result)
            with self._jobs_lock:
                job_entry.result = result
            self._emit_progress(
                job_entry,
                cb,
                state=AsrJobState.COMPLETED,
                completed_chunks=len(segments),
                processed_seconds=final_duration_seconds,
                total_seconds=final_duration_seconds,
            )
            return result

        except AsrError as exc:
            terminal = AsrJobState.CANCELLED if exc.code is AsrErrorCode.CANCELLED else AsrJobState.FAILED
            with self._jobs_lock:
                job_entry.state = terminal
                job_entry.error = exc
                job_entry.updated_at_ms = int(time.time() * 1000)
            raise
        except Exception as exc:
            wrapped = AsrError(AsrErrorCode.INFERENCE_FAILED, f"Unexpected transcription error: {exc}")
            with self._jobs_lock:
                job_entry.state = AsrJobState.FAILED
                job_entry.error = wrapped
                job_entry.updated_at_ms = int(time.time() * 1000)
            raise wrapped from exc
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    async def shutdown(self, *, wait: bool = True) -> None:
        """Shut down all schedulers owned by this service."""
        with self._schedulers_lock:
            owned = list(self._owned_schedulers)
            self._owned_schedulers.clear()
        for sched in owned:
            await sched.shutdown(wait=wait)


@dataclass(frozen=True)
class FrameAnnotation:
    """Optional visual/frame annotation anchored to a video timestamp."""

    timestamp_ms: int
    description: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AnnotatedTranscriptSegment:
    """A transcript segment paired with overlapping visual frame annotations."""

    segment: TranscriptionSegment
    frame_annotations: tuple[FrameAnnotation, ...] = ()


@dataclass(frozen=True)
class VideoTranscriptionResult:
    """Result of transcribing a video file, gracefully supporting silent/no-audio videos."""

    has_audio_track: bool
    audio_track_index: int | None
    probe_info: MediaProbeInfo
    transcription: TranscriptionResult | None
    annotated_segments: tuple[AnnotatedTranscriptSegment, ...] = ()
    untrusted_data: bool = True


class VideoTranscriptionService:
    """Video transcription wrapper handling stream probing, silent videos, and frame alignment."""

    def __init__(
        self,
        transcription_service: TranscriptionService,
        *,
        allowed_media_root: Path | None = None,
    ) -> None:
        self._transcription_service = transcription_service
        self._allowed_media_root = allowed_media_root

    async def transcribe_video(
        self,
        video_path: str | Path,
        *,
        language: str = "ja",
        audio_track_index: int | None = None,
        provider_id: str | None = None,
        decoding_mode: AsrDecodingMode | None = None,
        timeout_seconds: float | None = None,
        priority: AsrJobPriority = AsrJobPriority.BATCH,
        tenant_id: str = "",
        user_id: str = "",
        allow_external_fallback: bool = False,
        frame_annotations: Sequence[FrameAnnotation] | None = None,
        cancel_token: CancellationToken | None = None,
        progress_callback: Callable[[TranscriptionProgress], None] | None = None,
        vad_backend: VadBackend | None = None,
        job_id: str | None = None,
    ) -> VideoTranscriptionResult:
        """Probe and transcribe a video file's audio track and align optional frame annotations."""
        if not self._transcription_service.enabled:
            raise AsrError(
                AsrErrorCode.PROVIDER_UNAVAILABLE,
                "Native ASR is disabled by configuration.",
            )

        cfg = self._transcription_service.config
        resolved = validate_media_path(
            video_path,
            allowed_root=self._allowed_media_root,
            max_bytes=cfg.max_input_bytes,
        )
        probe = await asyncio.to_thread(probe_media, resolved)

        if probe.duration_ms is not None and (probe.duration_ms / 1000.0) > cfg.max_audio_duration_seconds:
            raise AsrError(
                AsrErrorCode.AUDIO_TOO_LONG,
                (
                    f"Video duration ({probe.duration_ms / 1000.0:.1f}s) exceeds maximum "
                    f"({cfg.max_audio_duration_seconds:.1f}s)."
                ),
            )

        if not probe.audio_streams:
            return VideoTranscriptionResult(
                has_audio_track=False,
                audio_track_index=None,
                probe_info=probe,
                transcription=None,
                annotated_segments=(),
                untrusted_data=True,
            )

        selected_track = 0 if audio_track_index is None else audio_track_index
        if selected_track < 0 or selected_track >= len(probe.audio_streams):
            raise AsrError(
                AsrErrorCode.INVALID_AUDIO,
                (
                    f"Requested audio_track_index={selected_track} out of range "
                    f"(found {len(probe.audio_streams)} audio stream(s))."
                ),
                details={"audio_track_index": selected_track, "available_tracks": len(probe.audio_streams)},
            )

        req = TranscriptionRequest(
            audio_path=resolved,
            language=language,
            provider_id=provider_id,
            decoding_mode=decoding_mode,
            priority=priority,
            allow_external_fallback=allow_external_fallback,
            timeout_seconds=timeout_seconds,
            cancellation_token=cancel_token,
            progress_callback=progress_callback,
        )

        tx_result = await self._transcription_service.transcribe(
            req,
            tenant_id=tenant_id,
            user_id=user_id,
            audio_track_index=selected_track,
            cancel_token=cancel_token,
            progress_callback=progress_callback,
            vad_backend=vad_backend,
            job_id=job_id,
        )

        annotations = tuple(frame_annotations) if frame_annotations else ()
        annotated: list[AnnotatedTranscriptSegment] = []
        for seg in tx_result.segments:
            seg_start_ms = round(seg.start_seconds * 1000.0)
            seg_end_ms = round(seg.end_seconds * 1000.0)
            overlapping = tuple(frame for frame in annotations if seg_start_ms <= frame.timestamp_ms <= seg_end_ms)
            annotated.append(AnnotatedTranscriptSegment(segment=seg, frame_annotations=overlapping))

        return VideoTranscriptionResult(
            has_audio_track=True,
            audio_track_index=selected_track,
            probe_info=probe,
            transcription=tx_result,
            annotated_segments=tuple(annotated),
            untrusted_data=True,
        )


__all__ = [
    "AnnotatedTranscriptSegment",
    "AsrJobRecord",
    "FrameAnnotation",
    "TranscriptionService",
    "VideoTranscriptionResult",
    "VideoTranscriptionService",
]
