"""Utterance-final realtime ASR session and tenant-isolated session manager (Wave 5)."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from enum import StrEnum

import numpy as np
from numpy.typing import NDArray

from aiagent_multimodal.asr.config import AsrConfig
from aiagent_multimodal.asr.contracts import (
    AsrDecodingMode,
    AsrError,
    AsrErrorCode,
    AsrJobPriority,
    CancellationToken,
    TranscriptionRequest,
    TranscriptionSegment,
)
from aiagent_multimodal.asr.scheduler import AsrInferenceScheduler
from aiagent_multimodal.asr.vad import (
    VAD_CHUNK_SAMPLES,
    VAD_SAMPLE_RATE_HZ,
    VadBackend,
    VadSegmenter,
    VadUtterance,
)


class RealtimeEventKind(StrEnum):
    """Lifecycle and speech event kinds emitted by a realtime ASR session."""

    SESSION_STARTED = "session_started"
    SPEECH_STARTED = "speech_started"
    SPEECH_ENDED = "speech_ended"
    UTTERANCE_FINAL = "utterance_final"
    BACKPRESSURE = "backpressure"
    ERROR = "error"
    SESSION_CLOSED = "session_closed"


@dataclass(frozen=True)
class RealtimeAsrEvent:
    """Event emitted by ``RealtimeAsrSession``.

    ``mode="utterance_final"`` explicitly distinguishes utterance-level finality
    (Kanaria + VAD) from native token-level streaming partials.
    """

    event_kind: RealtimeEventKind
    session_id: str
    epoch: int
    mode: str = "utterance_final"
    segment: TranscriptionSegment | None = None
    timestamp_ms: int = 0
    message: str = ""


def _normalize_pcm_frame(frame: bytes | bytearray | memoryview | NDArray[np.float32]) -> NDArray[np.float32]:
    """Convert raw int16 little-endian PCM bytes or float32 array to 1-D contiguous float32."""
    if isinstance(frame, (bytes, bytearray, memoryview)):
        raw_len = len(frame)
        if raw_len == 0:
            return np.empty((0,), dtype=np.float32)
        if raw_len % 2 != 0:
            raise AsrError(
                AsrErrorCode.INVALID_AUDIO,
                f"int16 PCM byte buffer length must be even, got {raw_len} bytes.",
            )
        arr_i16 = np.frombuffer(frame, dtype="<i2")
        return np.ascontiguousarray(arr_i16.astype(np.float32) / 32768.0)

    arr = np.ascontiguousarray(np.asarray(frame, dtype=np.float32))
    if arr.ndim != 1:
        raise AsrError(
            AsrErrorCode.INVALID_AUDIO,
            f"Expected 1-D PCM float32 frame, got shape {arr.shape}.",
        )
    if arr.size > 0 and not bool(np.all(np.isfinite(arr))):
        raise AsrError(
            AsrErrorCode.INVALID_AUDIO,
            "Realtime PCM frame contains non-finite (NaN or Inf) samples.",
        )
    return arr


class RealtimeAsrSession:
    """Tenant-, user-, and session-scoped utterance-final realtime ASR session."""

    def __init__(
        self,
        *,
        tenant_id: str,
        user_id: str,
        session_id: str,
        scheduler: AsrInferenceScheduler,
        vad_backend: VadBackend,
        config: AsrConfig | None = None,
        language: str = "ja",
        provider_id: str | None = None,
        decoding_mode: AsrDecodingMode | None = None,
        max_buffer_seconds: float = 30.0,
    ) -> None:
        if max_buffer_seconds <= 0.0:
            raise ValueError("max_buffer_seconds must be > 0.0")

        self._tenant_id = tenant_id
        self._user_id = user_id
        self._session_id = session_id
        self._scheduler = scheduler
        self._config = config if config is not None else AsrConfig()
        self._language = language
        self._provider_id = provider_id
        self._decoding_mode = decoding_mode or self._config.decoding_mode

        self._max_buffer_samples = max(VAD_CHUNK_SAMPLES, round(max_buffer_seconds * VAD_SAMPLE_RATE_HZ))
        self._lock = threading.RLock()
        self._closed: bool = False
        self._epoch: int = 1
        self._pending_pcm: NDArray[np.float32] = np.empty((0,), dtype=np.float32)
        self._active_cancel_token: CancellationToken | None = None

        vad_backend.reset_state()
        self._segmenter = VadSegmenter(
            vad_backend,
            threshold=self._config.vad_threshold,
            min_speech_ms=self._config.vad_min_speech_ms,
            min_silence_ms=self._config.vad_min_silence_ms,
            speech_pad_ms=self._config.vad_speech_pad_ms,
            max_utterance_ms=self._config.vad_max_utterance_ms,
            sample_rate_hz=VAD_SAMPLE_RATE_HZ,
        )

    @property
    def tenant_id(self) -> str:
        """Owning tenant identifier."""
        return self._tenant_id

    @property
    def user_id(self) -> str:
        """Owning user identifier."""
        return self._user_id

    @property
    def session_id(self) -> str:
        """Session identifier."""
        return self._session_id

    @property
    def epoch(self) -> int:
        """Current monotonic session epoch."""
        with self._lock:
            return self._epoch

    @property
    def closed(self) -> bool:
        """Return True if the session has been closed."""
        with self._lock:
            return self._closed

    def _current_timestamp_ms(self) -> int:
        return round((self._segmenter.sample_offset * 1000.0) / float(VAD_SAMPLE_RATE_HZ))

    def reset_epoch(self) -> int:
        """Advance session epoch, cancel any in-flight utterance, and clear buffered audio."""
        with self._lock:
            self._epoch += 1
            new_epoch = self._epoch
            if self._active_cancel_token is not None:
                self._active_cancel_token.cancel("epoch_changed")
            self._pending_pcm = np.empty((0,), dtype=np.float32)
            self._segmenter.reset()
        return new_epoch

    async def _transcribe_utterance(self, utterance: VadUtterance, capture_epoch: int) -> RealtimeAsrEvent | None:
        token = CancellationToken()
        req = TranscriptionRequest(
            audio_samples=utterance.pcm_f32,
            sample_rate=VAD_SAMPLE_RATE_HZ,
            language=self._language,
            provider_id=self._provider_id,
            decoding_mode=self._decoding_mode,
            priority=AsrJobPriority.INTERACTIVE,
            allow_external_fallback=self._config.allow_external_fallback,
            timeout_seconds=self._config.timeout_seconds,
            cancellation_token=token,
        )

        with self._lock:
            if self._closed or self._epoch != capture_epoch:
                return None
            self._active_cancel_token = token

        try:
            result = await self._scheduler.submit(req)
        except AsrError as exc:
            with self._lock:
                if self._closed or self._epoch != capture_epoch or exc.code is AsrErrorCode.CANCELLED:
                    return None
                return RealtimeAsrEvent(
                    event_kind=RealtimeEventKind.ERROR,
                    session_id=self._session_id,
                    epoch=capture_epoch,
                    timestamp_ms=utterance.end_ms,
                    message=exc.message,
                )
        finally:
            with self._lock:
                if self._active_cancel_token is token:
                    self._active_cancel_token = None

        with self._lock:
            if self._closed or self._epoch != capture_epoch:
                return None
            cleaned = result.text.strip()
            if not cleaned:
                return None
            segment = TranscriptionSegment(
                text=cleaned,
                start_seconds=round(utterance.start_ms / 1000.0, 3),
                end_seconds=round(utterance.end_ms / 1000.0, 3),
                confidence=None,
                tokens=(),
                speaker=None,
            )
            return RealtimeAsrEvent(
                event_kind=RealtimeEventKind.UTTERANCE_FINAL,
                session_id=self._session_id,
                epoch=capture_epoch,
                mode="utterance_final",
                segment=segment,
                timestamp_ms=utterance.end_ms,
            )

    async def push_audio(
        self,
        frame: bytes | bytearray | memoryview | NDArray[np.float32],
    ) -> list[RealtimeAsrEvent]:
        """Push a 16 kHz PCM frame (int16 bytes or float32 array) and return emitted events."""
        with self._lock:
            if self._closed:
                return [
                    RealtimeAsrEvent(
                        event_kind=RealtimeEventKind.ERROR,
                        session_id=self._session_id,
                        epoch=self._epoch,
                        timestamp_ms=self._current_timestamp_ms(),
                        message="Realtime ASR session is already closed.",
                    )
                ]
            capture_epoch = self._epoch

        try:
            samples = _normalize_pcm_frame(frame)
        except AsrError as exc:
            return [
                RealtimeAsrEvent(
                    event_kind=RealtimeEventKind.ERROR,
                    session_id=self._session_id,
                    epoch=capture_epoch,
                    timestamp_ms=self._current_timestamp_ms(),
                    message=exc.message,
                )
            ]

        if samples.size == 0:
            return []

        events: list[RealtimeAsrEvent] = []
        completed_utterances: list[VadUtterance] = []

        with self._lock:
            if self._closed or self._epoch != capture_epoch:
                return []

            if int(self._pending_pcm.shape[0]) + int(samples.shape[0]) > self._max_buffer_samples:
                return [
                    RealtimeAsrEvent(
                        event_kind=RealtimeEventKind.BACKPRESSURE,
                        session_id=self._session_id,
                        epoch=capture_epoch,
                        timestamp_ms=self._current_timestamp_ms(),
                        message=(
                            f"Realtime input buffer exceeded max capacity "
                            f"({self._max_buffer_samples} samples); frame dropped."
                        ),
                    )
                ]

            self._pending_pcm = (
                np.concatenate((self._pending_pcm, samples), axis=0) if self._pending_pcm.size > 0 else samples
            )

            offset = 0
            total = int(self._pending_pcm.shape[0])
            while total - offset >= VAD_CHUNK_SAMPLES:
                chunk = self._pending_pcm[offset : offset + VAD_CHUNK_SAMPLES]
                offset += VAD_CHUNK_SAMPLES

                was_in_speech = self._segmenter.in_speech
                utterances = self._segmenter.process_chunk(chunk)
                now_in_speech = self._segmenter.in_speech

                if not was_in_speech and now_in_speech:
                    events.append(
                        RealtimeAsrEvent(
                            event_kind=RealtimeEventKind.SPEECH_STARTED,
                            session_id=self._session_id,
                            epoch=capture_epoch,
                            timestamp_ms=self._current_timestamp_ms(),
                        )
                    )
                elif was_in_speech and not now_in_speech:
                    events.append(
                        RealtimeAsrEvent(
                            event_kind=RealtimeEventKind.SPEECH_ENDED,
                            session_id=self._session_id,
                            epoch=capture_epoch,
                            timestamp_ms=self._current_timestamp_ms(),
                        )
                    )

                completed_utterances.extend(utterances)

            if offset > 0:
                self._pending_pcm = self._pending_pcm[offset:].copy()

        for utt in completed_utterances:
            evt = await self._transcribe_utterance(utt, capture_epoch)
            if evt is not None:
                events.append(evt)

        return events

    async def finish(self) -> list[RealtimeAsrEvent]:
        """Flush residual buffered PCM and VAD state, returning final speech events."""
        events: list[RealtimeAsrEvent] = []
        completed_utterances: list[VadUtterance] = []

        with self._lock:
            if self._closed:
                return []
            capture_epoch = self._epoch

            if self._pending_pcm.size > 0:
                was_in_speech = self._segmenter.in_speech
                completed_utterances.extend(self._segmenter.process_chunk(self._pending_pcm))
                now_in_speech = self._segmenter.in_speech
                if not was_in_speech and now_in_speech:
                    events.append(
                        RealtimeAsrEvent(
                            event_kind=RealtimeEventKind.SPEECH_STARTED,
                            session_id=self._session_id,
                            epoch=capture_epoch,
                            timestamp_ms=self._current_timestamp_ms(),
                        )
                    )
                self._pending_pcm = np.empty((0,), dtype=np.float32)

            was_in_speech = self._segmenter.in_speech
            flushed = self._segmenter.flush()
            if was_in_speech:
                events.append(
                    RealtimeAsrEvent(
                        event_kind=RealtimeEventKind.SPEECH_ENDED,
                        session_id=self._session_id,
                        epoch=capture_epoch,
                        timestamp_ms=self._current_timestamp_ms(),
                    )
                )
            completed_utterances.extend(flushed)

        for utt in completed_utterances:
            evt = await self._transcribe_utterance(utt, capture_epoch)
            if evt is not None:
                events.append(evt)

        return events

    def close(self) -> RealtimeAsrEvent:
        """Close the session, cancel pending inference, advance epoch, and release buffers."""
        with self._lock:
            ts_ms = self._current_timestamp_ms()
            self._closed = True
            self._epoch += 1
            closed_epoch = self._epoch
            if self._active_cancel_token is not None:
                self._active_cancel_token.cancel("session_closed")
            self._pending_pcm = np.empty((0,), dtype=np.float32)
            self._segmenter.reset()

        return RealtimeAsrEvent(
            event_kind=RealtimeEventKind.SESSION_CLOSED,
            session_id=self._session_id,
            epoch=closed_epoch,
            timestamp_ms=ts_ms,
        )


_SessionKey = tuple[str, str, str]


class RealtimeAsrSessionManager:
    """Manages active realtime ASR sessions with strict ``(tenant_id, user_id, session_id)`` isolation."""

    def __init__(
        self,
        scheduler: AsrInferenceScheduler,
        *,
        config: AsrConfig | None = None,
        max_concurrent_sessions: int = 16,
        enabled: bool = True,
    ) -> None:
        if max_concurrent_sessions < 1:
            raise ValueError("max_concurrent_sessions must be >= 1")
        self._scheduler = scheduler
        self._config = config if config is not None else AsrConfig()
        self._max_concurrent_sessions = int(max_concurrent_sessions)
        self._enabled = bool(enabled)
        self._lock = threading.Lock()
        self._sessions: dict[_SessionKey, RealtimeAsrSession] = {}

    @property
    def active_session_count(self) -> int:
        """Return the number of currently active realtime sessions."""
        with self._lock:
            return len(self._sessions)

    def create_session(
        self,
        *,
        tenant_id: str,
        user_id: str,
        vad_backend: VadBackend,
        session_id: str | None = None,
        language: str = "ja",
        provider_id: str | None = None,
        decoding_mode: AsrDecodingMode | None = None,
        max_buffer_seconds: float = 30.0,
    ) -> tuple[RealtimeAsrSession, RealtimeAsrEvent]:
        """Create and register a new tenant- and user-isolated realtime ASR session."""
        if not (self._enabled and bool(getattr(self._config, "enabled", True))):
            raise AsrError(
                AsrErrorCode.PROVIDER_UNAVAILABLE,
                "Native ASR is disabled by configuration.",
            )

        sid = (session_id or f"rt-{uuid.uuid4().hex[:12]}").strip()
        key: _SessionKey = (tenant_id, user_id, sid)

        with self._lock:
            if key in self._sessions:
                raise AsrError(
                    AsrErrorCode.INVALID_AUDIO,
                    f"Realtime session '{sid}' already exists for this tenant/user.",
                )
            if len(self._sessions) >= self._max_concurrent_sessions:
                raise AsrError(
                    AsrErrorCode.QUEUE_FULL,
                    f"Maximum concurrent realtime ASR sessions reached ({self._max_concurrent_sessions}).",
                    retryable=True,
                )
            session = RealtimeAsrSession(
                tenant_id=tenant_id,
                user_id=user_id,
                session_id=sid,
                scheduler=self._scheduler,
                vad_backend=vad_backend,
                config=self._config,
                language=language,
                provider_id=provider_id,
                decoding_mode=decoding_mode,
                max_buffer_seconds=max_buffer_seconds,
            )
            self._sessions[key] = session

        started = RealtimeAsrEvent(
            event_kind=RealtimeEventKind.SESSION_STARTED,
            session_id=sid,
            epoch=session.epoch,
            mode="utterance_final",
            timestamp_ms=0,
        )
        return session, started

    def get_session(self, tenant_id: str, user_id: str, session_id: str) -> RealtimeAsrSession | None:
        """Retrieve an active session strictly matching ``(tenant_id, user_id, session_id)``."""
        with self._lock:
            return self._sessions.get((tenant_id, user_id, session_id))

    def close_session(self, tenant_id: str, user_id: str, session_id: str) -> RealtimeAsrEvent | None:
        """Close and remove a session strictly matching ``(tenant_id, user_id, session_id)``."""
        with self._lock:
            session = self._sessions.pop((tenant_id, user_id, session_id), None)
        if session is None:
            return None
        return session.close()

    def close_all(self) -> list[RealtimeAsrEvent]:
        """Close and remove all active sessions."""
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        return [s.close() for s in sessions]


__all__ = [
    "RealtimeAsrEvent",
    "RealtimeAsrSession",
    "RealtimeAsrSessionManager",
    "RealtimeEventKind",
]
