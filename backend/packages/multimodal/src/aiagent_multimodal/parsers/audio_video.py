"""Audio/Video ASR parser conforming to the multimodal Parser protocol (R11-02).

Pure Python at module import time: ZERO top-level ``numpy`` or ``onnxruntime``
imports so the API process can register and route audio/video artifacts to a
remote ``asr-worker`` via ``RemoteAsrClient`` without loading ONNX Runtime.
"""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Final

from ..errors import PARSER_ERROR_CODES, MmiError
from .base import BaseParser, Document, ParseInput, Section, TextBlock

AUDIO_FORMATS: Final[frozenset[str]] = frozenset({"wav", "mp3", "m4a", "flac", "ogg"})
VIDEO_FORMATS: Final[frozenset[str]] = frozenset({"webm", "mp4", "mkv", "mov"})
AUDIO_VIDEO_FORMATS: Final[frozenset[str]] = AUDIO_FORMATS | VIDEO_FORMATS

_UNAVAILABLE_ERROR_CODE: Final[str] = (
    "PARSER_UNAVAILABLE" if "PARSER_UNAVAILABLE" in PARSER_ERROR_CODES else "UNSUPPORTED_FORMAT"
)

_backend_lock = threading.RLock()
_default_asr_backend: Any | None = None


def set_default_asr_backend(backend: Any | None) -> None:
    """Configure the process-wide ASR backend (e.g. ``RemoteAsrClient`` or ``TranscriptionService``)."""
    global _default_asr_backend
    with _backend_lock:
        _default_asr_backend = backend


def get_default_asr_backend() -> Any | None:
    """Return the currently configured process-wide ASR backend, if any."""
    with _backend_lock:
        return _default_asr_backend


def _format_mmss(ms: int) -> str:
    total_seconds = max(0, int(ms)) // 1000
    return f"{total_seconds // 60:02d}:{total_seconds % 60:02d}"


def _format_citation(start_ms: int, end_ms: int) -> str:
    return f"[{_format_mmss(start_ms)}-{_format_mmss(end_ms)}]"


def _run_coro_sync(awaitable: Awaitable[Any]) -> Any:
    """Run an async awaitable from synchronous parser code without deadlocking an active loop."""

    async def _runner() -> Any:
        return await awaitable

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_runner())
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="mmi-asr-bridge") as pool:
        return pool.submit(asyncio.run, _runner()).result()


def _unavailable_error(detail: str) -> MmiError:
    return MmiError(
        _UNAVAILABLE_ERROR_CODE,
        f"PARSER_UNAVAILABLE: {detail}",
        http_status=503,
    )


def _translate_asr_exception(exc: Exception) -> MmiError:
    if isinstance(exc, MmiError):
        return exc
    # Avoid importing heavy ASR modules unless an AsrError is actually raised.
    code_obj = getattr(exc, "code", None)
    code_val = str(getattr(code_obj, "value", code_obj or ""))
    message = str(getattr(exc, "message", "") or type(exc).__name__)
    if code_val == "timeout":
        return MmiError("PARSE_TIMEOUT", "ASR transcription timed out", retryable=True)
    if code_val == "cancelled":
        return MmiError("CANCELLED", "ASR transcription was cancelled")
    if code_val in {"audio_too_large", "audio_too_long"}:
        return MmiError("MAX_INPUT", "audio/video input exceeds ASR limits")
    if code_val in {"unsupported_format", "invalid_audio", "unsupported_language"}:
        return MmiError("UNSUPPORTED_FORMAT", f"unsupported audio/video input ({code_val})")
    if code_val in {"rate_limited", "queue_full"}:
        return MmiError("RATE_LIMITED", "ASR backend capacity exceeded", retryable=True)
    if code_val in {"worker_unavailable", "model_not_found"}:
        return _unavailable_error(message)
    if code_val:
        return MmiError("PARSER_CRASH", f"ASR backend failed ({code_val})")
    return MmiError("PARSER_CRASH", f"ASR backend failed ({type(exc).__name__})")


def _pick_first_present(sources: tuple[Mapping[str, Any], ...], keys: tuple[str, ...]) -> tuple[bool, Any]:
    for src in sources:
        for key in keys:
            if key in src:
                return True, src[key]
    return False, None


def _normalize_transcription_payload(raw: Any) -> dict[str, Any]:
    """Normalize either a ``TranscriptionResult`` dataclass or an RPC dict payload."""
    if isinstance(raw, Mapping):
        inner = raw.get("result")
        outer: Mapping[str, Any] = inner if isinstance(inner, Mapping) else raw
        nested_tr = outer.get("transcription")
        data: Mapping[str, Any] = nested_tr if isinstance(nested_tr, Mapping) else outer
        segments_raw = data.get("segments") or outer.get("segments") or []
        segments: list[dict[str, Any]] = []
        for seg in segments_raw:
            if isinstance(seg, Mapping):
                start_s = float(seg.get("start_seconds", seg.get("startSeconds", 0.0)))
                end_s = float(seg.get("end_seconds", seg.get("endSeconds", start_s)))
                if "startMs" in seg or "start_ms" in seg:
                    start_ms = max(0, int(seg.get("startMs", seg.get("start_ms", 0))))
                else:
                    start_ms = max(0, round(start_s * 1000.0))
                if "endMs" in seg or "end_ms" in seg:
                    end_ms = max(start_ms, int(seg.get("endMs", seg.get("end_ms", start_ms))))
                else:
                    end_ms = max(start_ms, round(end_s * 1000.0))
                segments.append(
                    {
                        "start_ms": start_ms,
                        "end_ms": end_ms,
                        "text": str(seg.get("text", "")),
                    }
                )
            else:
                start_ms = max(0, round(float(getattr(seg, "start_seconds", 0.0)) * 1000.0))
                end_ms = max(start_ms, round(float(getattr(seg, "end_seconds", 0.0)) * 1000.0))
                segments.append(
                    {
                        "start_ms": start_ms,
                        "end_ms": end_ms,
                        "text": str(getattr(seg, "text", "")),
                    }
                )

        metadata: dict[str, Any] = {}
        raw_outer_meta = outer.get("metadata")
        if isinstance(raw_outer_meta, Mapping):
            metadata.update({str(k): v for k, v in raw_outer_meta.items()})
        raw_data_meta = data.get("metadata")
        if isinstance(raw_data_meta, Mapping):
            metadata.update({str(k): v for k, v in raw_data_meta.items()})

        lookup_sources: tuple[Mapping[str, Any], ...] = (outer, data, metadata)

        found_has_audio, raw_has_audio = _pick_first_present(lookup_sources, ("has_audio_track", "hasAudioTrack"))
        if found_has_audio and raw_has_audio is not None:
            metadata["has_audio_track"] = bool(raw_has_audio)

        found_track, raw_track_idx = _pick_first_present(lookup_sources, ("audio_track_index", "audioTrackIndex"))
        if found_track and raw_track_idx is not None:
            metadata["audio_track_index"] = int(raw_track_idx)

        found_dur_ms, raw_dur_ms = _pick_first_present(lookup_sources, ("durationMs", "duration_ms"))
        found_dur_s, raw_dur_s = _pick_first_present(lookup_sources, ("duration_seconds", "durationSeconds"))
        if found_dur_ms and raw_dur_ms is not None:
            duration_ms = max(0, int(raw_dur_ms))
        elif found_dur_s and raw_dur_s is not None:
            duration_ms = max(0, round(float(raw_dur_s) * 1000.0))
        else:
            duration_ms = 0

        return {
            "text": str(data.get("text", "")),
            "language": str(data.get("language", outer.get("language", "ja"))),
            "provider_id": str(
                data.get(
                    "provider_id", data.get("providerId", outer.get("provider_id", outer.get("providerId", "asr")))
                )
            ),
            "model_id": str(data.get("model_id", data.get("modelId", outer.get("model_id", outer.get("modelId", ""))))),
            "duration_ms": duration_ms,
            "has_audio_track": bool(metadata.get("has_audio_track", True)),
            "audio_track_index": metadata.get("audio_track_index"),
            "segments": segments,
            "metadata": metadata,
        }

    # Dataclass / TranscriptionResult-like object
    segments = []
    for seg in getattr(raw, "segments", ()) or ():
        start_ms = max(0, round(float(getattr(seg, "start_seconds", 0.0)) * 1000.0))
        end_ms = max(start_ms, round(float(getattr(seg, "end_seconds", 0.0)) * 1000.0))
        segments.append(
            {
                "start_ms": start_ms,
                "end_ms": end_ms,
                "text": str(getattr(seg, "text", "")),
            }
        )
    duration_ms = max(0, round(float(getattr(raw, "duration_seconds", 0.0)) * 1000.0))
    metadata = dict(getattr(raw, "metadata", None) or {})
    return {
        "text": str(getattr(raw, "text", "")),
        "language": str(getattr(raw, "language", "ja")),
        "provider_id": str(getattr(raw, "provider_id", "asr")),
        "model_id": str(getattr(raw, "model_id", "")),
        "duration_ms": duration_ms,
        "segments": segments,
        "metadata": metadata,
    }


class AudioVideoAsrParser(BaseParser):
    """Multimodal parser for audio/video formats backed by a remote or injected ASR backend."""

    format = "*"

    def __init__(
        self,
        *,
        transcribe_fn: Callable[..., Any] | None = None,
        backend: Any | None = None,
    ) -> None:
        self._transcribe_fn = transcribe_fn
        self._backend = backend

    def _invoke_backend(self, inp: ParseInput) -> Any:
        if inp.options.get("asr_enabled") is False:
            raise _unavailable_error("ASR is disabled by request options")

        fn = inp.options.get("asr_transcribe_fn") or self._transcribe_fn
        backend = inp.options.get("asr_backend") or self._backend or get_default_asr_backend()
        if fn is None and backend is None:
            raise _unavailable_error("no ASR backend is configured")

        raw_tenant = inp.options.get("tenant_id")
        raw_user = inp.options.get("user_id")
        tenant_id = raw_tenant.strip() if isinstance(raw_tenant, str) else ""
        user_id = raw_user.strip() if isinstance(raw_user, str) else ""
        if not tenant_id or not user_id:
            raise MmiError(
                "POLICY_DENIED",
                "AUTH_REQUIRED: authenticated tenant_id and user_id are required for ASR parsing",
                http_status=403,
            )

        is_video = inp.format in VIDEO_FORMATS
        filename = str(inp.options.get("file_name") or f"{inp.source_artifact_id}.{inp.format}")
        language = str(inp.options.get("language") or "ja")
        raw_track = inp.options.get("audio_track_index")
        audio_track_index = int(raw_track) if raw_track is not None else None
        idempotency_key = inp.options.get("idempotency_key")
        timeout_seconds: float | None = None
        if inp.deadline_monotonic is not None:
            remaining = inp.deadline_monotonic - time.monotonic()
            if remaining <= 0:
                raise MmiError("PARSE_TIMEOUT", "parser deadline exceeded before ASR invocation")
            timeout_seconds = remaining

        call_kwargs: dict[str, Any] = {
            "audio_bytes": inp.data,
            "filename": filename,
            "tenant_id": tenant_id,
            "user_id": user_id,
            "language": language,
            "is_video": is_video,
            "audio_track_index": audio_track_index,
            "idempotency_key": str(idempotency_key) if idempotency_key is not None else None,
            "timeout_seconds": timeout_seconds,
        }

        try:
            if fn is not None:
                res = fn(**call_kwargs)
            elif backend is not None and hasattr(backend, "transcribe_sync"):
                res = backend.transcribe_sync(**call_kwargs)
            elif backend is not None and hasattr(backend, "transcribe_bytes"):
                res = backend.transcribe_bytes(
                    audio_bytes=call_kwargs["audio_bytes"],
                    filename=call_kwargs["filename"],
                    tenant_id=call_kwargs["tenant_id"],
                    user_id=call_kwargs["user_id"],
                    language=call_kwargs["language"],
                    decoding_mode=call_kwargs.get("decoding_mode", inp.options.get("decoding_mode")),
                    is_video=call_kwargs["is_video"],
                    audio_track_index=call_kwargs["audio_track_index"],
                    idempotency_key=call_kwargs["idempotency_key"],
                )
            elif backend is not None and callable(backend):
                res = backend(**call_kwargs)
            else:
                raise _unavailable_error("configured ASR backend does not implement transcribe_sync")

            if inspect.isawaitable(res):
                res = _run_coro_sync(res)
            return res
        except MmiError:
            raise
        except Exception as exc:
            raise _translate_asr_exception(exc) from exc

    def parse(self, inp: ParseInput) -> Document:
        if inp.format not in AUDIO_VIDEO_FORMATS:
            raise MmiError("UNSUPPORTED_FORMAT", "format is not a supported audio/video format")
        inp.check_deadline()

        raw_result = self._invoke_backend(inp)
        inp.check_deadline()
        normalized = _normalize_transcription_payload(raw_result)

        is_video = inp.format in VIDEO_FORMATS
        meta = normalized["metadata"]
        has_audio_track_raw = meta.get("has_audio_track", meta.get("hasAudioTrack", True))
        has_audio_track = bool(has_audio_track_raw)

        raw_track = meta.get("audio_track_index", meta.get("audioTrackIndex", inp.options.get("audio_track_index")))
        audio_track_index = int(raw_track) if raw_track is not None else (0 if has_audio_track else None)
        duration_ms = int(normalized["duration_ms"])

        raw_workspace = inp.options.get("workspace_id")
        workspace_id = raw_workspace.strip() if isinstance(raw_workspace, str) and raw_workspace.strip() else None
        asr_meta: dict[str, Any] = {
            "providerId": normalized["provider_id"],
            "modelId": normalized["model_id"],
            "language": normalized["language"],
            "durationMs": duration_ms,
            "segmentCount": len(normalized["segments"]),
            "untrustedData": True,
        }
        doc_metadata: dict[str, Any] = {
            "media": {
                "format": inp.format,
                "isVideo": is_video,
                "hasAudioTrack": has_audio_track,
                "audioTrackIndex": audio_track_index,
                "durationMs": duration_ms,
            },
            "asr": asr_meta,
        }
        if workspace_id is not None:
            asr_meta["workspaceId"] = workspace_id
            doc_metadata["workspaceId"] = workspace_id

        doc = self._document(
            inp,
            metadata=doc_metadata,
        )

        section_locator = self._locator(
            inp,
            kind="media_time",
            start_ms=0,
            end_ms=duration_ms,
            audio_track_index=audio_track_index,
        )
        section = Section(
            section_id="transcript:1",
            kind="transcript",
            ordinal1=1,
            label="Transcript",
            locator=section_locator,
        )

        if is_video and not has_audio_track:
            doc.warnings = (*doc.warnings, "VIDEO_NO_AUDIO_TRACK")
            section.blocks.append(
                TextBlock(
                    block_id="asr:no_audio",
                    kind="note",
                    text=f"{_format_citation(0, duration_ms)} Video contains no audio track.",
                    locator=self._locator(
                        inp,
                        kind="media_time",
                        start_ms=0,
                        end_ms=duration_ms,
                        audio_track_index=None,
                    ),
                    ordinal1=1,
                    extraction_method="asr",
                    flags=("untrusted_asr_transcript", "video_no_audio_track"),
                )
            )
            doc.sections.append(section)
            return doc.finalize()

        segments: list[dict[str, Any]] = normalized["segments"]
        max_blocks = max(1, int(getattr(inp.limits, "max_asr_segments", inp.limits.max_docx_paragraphs)))
        truncated = len(segments) > max_blocks
        for idx, seg in enumerate(segments[:max_blocks], start=1):
            start_ms = int(seg["start_ms"])
            end_ms = max(start_ms, int(seg["end_ms"]))
            seg_text = str(seg["text"]).strip()
            if not seg_text:
                continue
            citation = _format_citation(start_ms, end_ms)
            locator = self._locator(
                inp,
                kind="media_time",
                start_ms=start_ms,
                end_ms=end_ms,
                audio_track_index=audio_track_index,
            )
            section.blocks.append(
                TextBlock(
                    block_id=f"asr:{idx}",
                    kind="paragraph",
                    text=f"{citation} {seg_text}",
                    locator=locator,
                    ordinal1=idx,
                    extraction_method="asr",
                    flags=("untrusted_asr_transcript",),
                )
            )

        if not section.blocks and normalized["text"].strip():
            citation = _format_citation(0, duration_ms)
            section.blocks.append(
                TextBlock(
                    block_id="asr:1",
                    kind="paragraph",
                    text=f"{citation} {normalized['text'].strip()}",
                    locator=section_locator,
                    ordinal1=1,
                    extraction_method="asr",
                    flags=("untrusted_asr_transcript",),
                )
            )

        if truncated:
            doc.partial = True
            doc.warnings = (*doc.warnings, "ASR_SEGMENTS_TRUNCATED")
        if not section.blocks:
            doc.warnings = (*doc.warnings, "ASR_NO_SPEECH")

        doc.sections.append(section)
        return doc.finalize()


__all__ = [
    "AUDIO_FORMATS",
    "AUDIO_VIDEO_FORMATS",
    "VIDEO_FORMATS",
    "AudioVideoAsrParser",
    "get_default_asr_backend",
    "set_default_asr_backend",
]
