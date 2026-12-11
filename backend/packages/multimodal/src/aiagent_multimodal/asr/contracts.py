from __future__ import annotations

import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


class AsrProviderKind(StrEnum):
    LOCAL = "local"
    EXTERNAL = "external"


class AsrDecodingMode(StrEnum):
    GREEDY = "greedy"
    BEAM_SEARCH = "beam_search"


class AsrPrecision(StrEnum):
    INT8 = "int8"
    FP32 = "fp32"


class AsrJobPriority(StrEnum):
    INTERACTIVE = "interactive"
    BATCH = "batch"


class AsrJobState(StrEnum):
    ACCEPTED = "accepted"
    PREPROCESSING = "preprocessing"
    QUEUED = "queued"
    RUNNING = "running"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    EXPIRED = "expired"

    @property
    def is_terminal(self) -> bool:
        return self in {
            AsrJobState.COMPLETED,
            AsrJobState.FAILED,
            AsrJobState.CANCELLED,
            AsrJobState.EXPIRED,
        }


class ConfigGenerationState(StrEnum):
    ACTIVE = "active"
    APPLYING = "applying"
    DRAINING = "draining"
    FAILED = "failed"


class AsrErrorCode(StrEnum):
    MODEL_NOT_FOUND = "model_not_found"
    MODEL_CORRUPT = "model_corrupt"
    OFFLINE_MODEL_MISSING = "offline_model_missing"
    DISK_FULL = "disk_full"
    INVALID_AUDIO = "invalid_audio"
    AUDIO_TOO_SHORT = "audio_too_short"
    AUDIO_TOO_LONG = "audio_too_long"
    UNSUPPORTED_FORMAT = "unsupported_format"
    UNSUPPORTED_LANGUAGE = "unsupported_language"
    QUEUE_FULL = "queue_full"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    OUT_OF_MEMORY = "out_of_memory"
    INFERENCE_FAILED = "inference_failed"
    EXTERNAL_FALLBACK_FORBIDDEN = "external_fallback_forbidden"
    DEPENDENCY_MISSING = "dependency_missing"
    PERMISSION_DENIED = "permission_denied"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    SSRF_BLOCKED = "ssrf_blocked"
    PATH_TRAVERSAL = "path_traversal"
    WORKER_UNAVAILABLE = "WORKER_UNAVAILABLE"
    RATE_LIMITED = "RATE_LIMITED"
    CONFIG_RESTART_REQUIRED = "CONFIG_RESTART_REQUIRED"
    CONFIG_GENERATION_CONFLICT = "CONFIG_GENERATION_CONFLICT"


_PATH_LEAK_RE = re.compile(
    r"(?:(?:/(?:tmp|var|etc|home|usr|opt|root|proc|sys|run|app|working_dir)/[^\s'\"`]+)|(?:[A-Za-z]:\\[^\s'\"`]+))"
)
_TRACEBACK_RE = re.compile(r"Traceback\s*\(most recent call last\)|File\s+\"[^\"]+\",\s+line\s+\d+", re.IGNORECASE)

_SAFE_DEFAULT_MESSAGES: dict[AsrErrorCode, str] = {
    AsrErrorCode.MODEL_NOT_FOUND: "Requested ASR model was not found.",
    AsrErrorCode.MODEL_CORRUPT: "ASR model integrity verification failed.",
    AsrErrorCode.OFFLINE_MODEL_MISSING: "Required ASR model is not installed in offline mode.",
    AsrErrorCode.DISK_FULL: "Insufficient storage space for ASR operation.",
    AsrErrorCode.INVALID_AUDIO: "Invalid or corrupted audio input.",
    AsrErrorCode.AUDIO_TOO_SHORT: "Audio input is too short to transcribe.",
    AsrErrorCode.AUDIO_TOO_LONG: "Audio input exceeds the maximum allowed duration.",
    AsrErrorCode.UNSUPPORTED_FORMAT: "Unsupported audio or media format.",
    AsrErrorCode.UNSUPPORTED_LANGUAGE: "Requested language is not supported by the selected ASR provider.",
    AsrErrorCode.QUEUE_FULL: "ASR processing queue is full; please retry later.",
    AsrErrorCode.TIMEOUT: "ASR operation timed out.",
    AsrErrorCode.CANCELLED: "ASR operation was cancelled.",
    AsrErrorCode.OUT_OF_MEMORY: "ASR worker ran out of memory; please retry later.",
    AsrErrorCode.INFERENCE_FAILED: "ASR inference failed.",
    AsrErrorCode.EXTERNAL_FALLBACK_FORBIDDEN: "External ASR fallback is disabled.",
    AsrErrorCode.DEPENDENCY_MISSING: "Required ASR runtime dependency is not available.",
    AsrErrorCode.PERMISSION_DENIED: "Operation is not permitted.",
    AsrErrorCode.PROVIDER_UNAVAILABLE: "ASR provider is currently unavailable.",
    AsrErrorCode.SSRF_BLOCKED: "Blocked disallowed download destination.",
    AsrErrorCode.PATH_TRAVERSAL: "Invalid path rejected.",
    AsrErrorCode.WORKER_UNAVAILABLE: "ASR worker is currently unavailable; please retry later.",
    AsrErrorCode.RATE_LIMITED: "Too many ASR requests; please retry later.",
    AsrErrorCode.CONFIG_RESTART_REQUIRED: "Configuration change requires an ASR worker restart.",
    AsrErrorCode.CONFIG_GENERATION_CONFLICT: "Configuration update conflict; please retry.",
}


def _sanitize_public_message(code: AsrErrorCode, raw_message: str) -> str:
    cleaned = raw_message.strip()
    if not cleaned:
        return _SAFE_DEFAULT_MESSAGES.get(code, "ASR request failed.")
    if "\n" in cleaned or _TRACEBACK_RE.search(cleaned) or _PATH_LEAK_RE.search(cleaned):
        return _SAFE_DEFAULT_MESSAGES.get(code, "ASR request failed.")
    if len(cleaned) > 240:
        return _SAFE_DEFAULT_MESSAGES.get(code, "ASR request failed.")
    return cleaned


class AsrError(Exception):
    """Structured exception raised by all ASR subsystem components."""

    def __init__(
        self,
        code: AsrErrorCode,
        message: str,
        *,
        retryable: bool = False,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(f"[{code.value}] {message}")
        self.code: AsrErrorCode = code
        self.message: str = message
        self.retryable: bool = retryable
        self.details: dict[str, Any] = dict(details) if details is not None else {}

    @property
    def public_message(self) -> str:
        """Return a sanitized client-safe message without raw paths, tracebacks, or stderr."""
        return _sanitize_public_message(self.code, self.message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "retryable": self.retryable,
            "details": dict(self.details),
        }

    def to_public_dict(self) -> dict[str, Any]:
        """Return a sanitized client-safe error payload."""
        payload: dict[str, Any] = {
            "code": self.code.value,
            "message": self.public_message,
            "retryable": self.retryable,
        }
        retry_after = self.details.get("retryAfterSeconds", self.details.get("retry_after_seconds"))
        if isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool) and retry_after > 0:
            payload["retryAfterSeconds"] = float(retry_after)
        return payload


def normalize_language_code(language: str) -> str:
    """Normalize a BCP-47 language tag to its lowercase primary subtag (e.g. 'ja-JP' -> 'ja')."""
    cleaned = language.strip().lower().replace("_", "-")
    if not cleaned:
        return ""
    return cleaned.split("-", maxsplit=1)[0]


@dataclass(frozen=True, slots=True)
class AsrCapabilityDescriptor:
    provider_id: str
    display_name: str
    kind: AsrProviderKind
    supported_languages: tuple[str, ...]
    supported_decoding_modes: tuple[AsrDecodingMode, ...] = (AsrDecodingMode.GREEDY,)
    supported_precisions: tuple[AsrPrecision, ...] = (AsrPrecision.INT8,)
    supports_streaming: bool = False
    supports_timestamps: bool = False
    max_audio_duration_seconds: float | None = None
    requires_network: bool = False
    model_version: str = ""

    def supports_language(self, language: str) -> bool:
        normalized = normalize_language_code(language)
        if not normalized:
            return False
        for supported in self.supported_languages:
            if supported == "*":
                return True
            if normalize_language_code(supported) == normalized:
                return True
        return False


@dataclass(frozen=True, slots=True)
class TranscriptionSegment:
    text: str
    start_seconds: float
    end_seconds: float
    confidence: float | None = None
    tokens: tuple[str, ...] = ()
    speaker: str | None = None


@dataclass(frozen=True, slots=True)
class TranscriptionProgress:
    state: AsrJobState
    completed_chunks: int = 0
    total_chunks: int = 0
    processed_seconds: float = 0.0
    total_seconds: float = 0.0
    message: str = ""


class CancellationToken:
    """Thread-safe cooperative cancellation token."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._reason: str | None = None
        self._callbacks: list[Callable[[], None]] = []

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str | None:
        with self._lock:
            return self._reason

    def cancel(self, reason: str = "Transcription cancelled") -> None:
        callbacks: list[Callable[[], None]] = []
        with self._lock:
            if self._event.is_set():
                return
            self._reason = reason
            self._event.set()
            callbacks = list(self._callbacks)
            self._callbacks.clear()
        for callback in callbacks:
            try:
                callback()
            except Exception:
                pass

    def register_callback(self, callback: Callable[[], None]) -> None:
        should_invoke = False
        with self._lock:
            if self._event.is_set():
                should_invoke = True
            else:
                self._callbacks.append(callback)
        if should_invoke:
            try:
                callback()
            except Exception:
                return

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            reason = self.reason or "Transcription cancelled"
            raise AsrError(AsrErrorCode.CANCELLED, reason, retryable=False)


@dataclass(frozen=True, slots=True)
class TranscriptionRequest:
    audio_samples: Any | None = None
    audio_path: Path | None = None
    audio_bytes: bytes | None = None
    sample_rate: int = 16000
    language: str = "ja"
    provider_id: str | None = None
    decoding_mode: AsrDecodingMode | None = None
    priority: AsrJobPriority = AsrJobPriority.INTERACTIVE
    allow_external_fallback: bool = False
    timeout_seconds: float | None = None
    cancellation_token: CancellationToken | None = None
    progress_callback: Callable[[TranscriptionProgress], None] | None = None
    metadata: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class TranscriptionResult:
    text: str
    language: str
    provider_id: str
    provider_kind: AsrProviderKind
    model_id: str
    duration_seconds: float
    processing_seconds: float
    decoding_mode: AsrDecodingMode
    segments: tuple[TranscriptionSegment, ...] = ()
    untrusted_data: bool = True
    warnings: tuple[str, ...] = ()

    @property
    def rtf(self) -> float:
        if self.duration_seconds <= 0.0:
            return 0.0
        return self.processing_seconds / self.duration_seconds


@runtime_checkable
class AsrProvider(Protocol):
    @property
    def provider_id(self) -> str: ...

    @property
    def capabilities(self) -> AsrCapabilityDescriptor: ...

    def is_loaded(self) -> bool: ...

    def load(self) -> None: ...

    def unload(self) -> None: ...

    def transcribe(self, request: TranscriptionRequest) -> TranscriptionResult: ...


class AsrProviderRegistry:
    """Thread-safe registry and routing policy for local and external ASR providers.

    Routing guarantees:
    - Default Japanese (`ja`) routes to `"kanaria"` when registered.
    - Explicit user-requested `provider_id` is always respected (validated for language support).
    - Never assumes `"kanaria"` is multilingual; language matching uses declared capabilities only.
    - Never silently falls back to an `EXTERNAL` provider when `allow_external_fallback=False`.
    """

    DEFAULT_JAPANESE_PROVIDER_ID = "kanaria"

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._providers: dict[str, AsrProvider] = {}

    def register(self, provider: AsrProvider, *, replace: bool = False) -> None:
        provider_id = provider.provider_id.strip()
        if not provider_id:
            raise ValueError("provider_id must be a non-empty string")
        with self._lock:
            if not replace and provider_id in self._providers:
                raise ValueError(f"ASR provider '{provider_id}' is already registered")
            self._providers[provider_id] = provider

    def unregister(self, provider_id: str) -> AsrProvider | None:
        with self._lock:
            return self._providers.pop(provider_id, None)

    def get(self, provider_id: str) -> AsrProvider | None:
        with self._lock:
            return self._providers.get(provider_id)

    def list_providers(self) -> list[AsrCapabilityDescriptor]:
        with self._lock:
            return [provider.capabilities for provider in self._providers.values()]

    def resolve(
        self,
        language: str = "ja",
        *,
        requested_provider_id: str | None = None,
        allow_external_fallback: bool = False,
    ) -> AsrProvider:
        normalized_lang = normalize_language_code(language)
        if not normalized_lang:
            raise AsrError(
                AsrErrorCode.UNSUPPORTED_LANGUAGE,
                "Language code must be non-empty",
                details={"language": language},
            )

        with self._lock:
            if requested_provider_id is not None:
                explicit = self._providers.get(requested_provider_id)
                if explicit is None:
                    raise AsrError(
                        AsrErrorCode.PROVIDER_UNAVAILABLE,
                        f"Requested ASR provider '{requested_provider_id}' is not registered",
                        details={"provider_id": requested_provider_id},
                    )
                if not explicit.capabilities.supports_language(normalized_lang):
                    raise AsrError(
                        AsrErrorCode.UNSUPPORTED_LANGUAGE,
                        f"ASR provider '{requested_provider_id}' does not support language '{language}'",
                        details={
                            "provider_id": requested_provider_id,
                            "language": language,
                            "supported_languages": list(explicit.capabilities.supported_languages),
                        },
                    )
                return explicit

            if not self._providers:
                raise AsrError(
                    AsrErrorCode.PROVIDER_UNAVAILABLE,
                    "No ASR providers are registered",
                )

            if normalized_lang == "ja":
                kanaria = self._providers.get(self.DEFAULT_JAPANESE_PROVIDER_ID)
                if kanaria is not None and kanaria.capabilities.supports_language("ja"):
                    return kanaria

            local_matches = [
                provider
                for provider in self._providers.values()
                if provider.capabilities.kind is AsrProviderKind.LOCAL
                and provider.capabilities.supports_language(normalized_lang)
            ]
            if local_matches:
                return local_matches[0]

            external_matches = [
                provider
                for provider in self._providers.values()
                if provider.capabilities.kind is AsrProviderKind.EXTERNAL
                and provider.capabilities.supports_language(normalized_lang)
            ]
            if external_matches:
                if allow_external_fallback:
                    return external_matches[0]
                raise AsrError(
                    AsrErrorCode.EXTERNAL_FALLBACK_FORBIDDEN,
                    (
                        f"No local ASR provider supports language '{language}', and external fallback "
                        "is disabled (allow_external_fallback=False)"
                    ),
                    details={
                        "language": language,
                        "candidate_external_providers": [p.provider_id for p in external_matches],
                    },
                )

            raise AsrError(
                AsrErrorCode.UNSUPPORTED_LANGUAGE,
                f"No registered ASR provider supports language '{language}'",
                details={"language": language},
            )
