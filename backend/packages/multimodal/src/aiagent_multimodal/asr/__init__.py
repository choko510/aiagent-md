from __future__ import annotations

import importlib
from typing import Any

from aiagent_multimodal.asr.agent_bridge import (
    UNTRUSTED_TRANSCRIPT_WARNING,
    format_citation,
    format_timestamp_ms,
    format_transcript_for_agent,
    query_transcript_segments,
    to_memory_chunks,
)
from aiagent_multimodal.asr.config import (
    DYNAMIC_CONFIG_FIELDS,
    PERSISTABLE_OVERRIDE_FIELDS,
    RELOAD_CONFIG_FIELDS,
    RESTART_REQUIRED_FIELDS,
    AsrConfig,
    AsrResourcePreset,
    detect_available_cpus,
    detect_cgroup_cpu_limit,
    effective_cpu_count,
    load_runtime_overrides,
    save_runtime_overrides,
)
from aiagent_multimodal.asr.contracts import (
    AsrCapabilityDescriptor,
    AsrDecodingMode,
    AsrError,
    AsrErrorCode,
    AsrJobPriority,
    AsrJobState,
    AsrPrecision,
    AsrProvider,
    AsrProviderKind,
    AsrProviderRegistry,
    CancellationToken,
    ConfigGenerationState,
    TranscriptionProgress,
    TranscriptionRequest,
    TranscriptionResult,
    TranscriptionSegment,
    normalize_language_code,
)
from aiagent_multimodal.asr.observability import AsrMetrics, get_process_rss_mb
from aiagent_multimodal.asr.rpc_client import (
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_RPC_CALLER,
    DEFAULT_RPC_TIMEOUT_SECONDS,
    DEFAULT_UPLOAD_CHUNK_BYTES,
    RemoteAsrClient,
    load_rpc_key_from_env,
)

_LAZY_SUBMODULES: frozenset[str] = frozenset(
    {
        "admission",
        "fbank",
        "kanaria",
        "model_manager",
        "preprocessor",
        "realtime",
        "scheduler",
        "service",
        "vad",
        "worker",
    }
)

_LAZY_ATTR_MAP: dict[str, tuple[str, str]] = {
    # fbank
    "KaldiFbankExtractor": ("aiagent_multimodal.asr.fbank", "KaldiFbankExtractor"),
    # kanaria
    "KANARIA_PROVIDER_ID": ("aiagent_multimodal.asr.kanaria", "KANARIA_PROVIDER_ID"),
    "KanariaAsrProvider": ("aiagent_multimodal.asr.kanaria", "KanariaAsrProvider"),
    "PredictorCache": ("aiagent_multimodal.asr.kanaria", "PredictorCache"),
    # model_manager
    "ALLOWED_EXACT_HOSTS": ("aiagent_multimodal.asr.model_manager", "ALLOWED_EXACT_HOSTS"),
    "ALLOWED_HOST_SUFFIXES": ("aiagent_multimodal.asr.model_manager", "ALLOWED_HOST_SUFFIXES"),
    "DISK_HEADROOM_BYTES": ("aiagent_multimodal.asr.model_manager", "DISK_HEADROOM_BYTES"),
    "KANARIA_REVISION": ("aiagent_multimodal.asr.model_manager", "KANARIA_REVISION"),
    "PINNED_MODELS": ("aiagent_multimodal.asr.model_manager", "PINNED_MODELS"),
    "SILERO_VAD_REVISION": ("aiagent_multimodal.asr.model_manager", "SILERO_VAD_REVISION"),
    "AsrModelManager": ("aiagent_multimodal.asr.model_manager", "AsrModelManager"),
    "ModelFileSpec": ("aiagent_multimodal.asr.model_manager", "ModelFileSpec"),
    "ModelManifest": ("aiagent_multimodal.asr.model_manager", "ModelManifest"),
    "ModelVerificationResult": ("aiagent_multimodal.asr.model_manager", "ModelVerificationResult"),
    "compute_sha256": ("aiagent_multimodal.asr.model_manager", "compute_sha256"),
    "is_allowed_download_host": ("aiagent_multimodal.asr.model_manager", "is_allowed_download_host"),
    "validate_download_url": ("aiagent_multimodal.asr.model_manager", "validate_download_url"),
    # preprocessor
    "SUPPORTED_AUDIO_EXTENSIONS": ("aiagent_multimodal.asr.preprocessor", "SUPPORTED_AUDIO_EXTENSIONS"),
    "SUPPORTED_MEDIA_EXTENSIONS": ("aiagent_multimodal.asr.preprocessor", "SUPPORTED_MEDIA_EXTENSIONS"),
    "SUPPORTED_VIDEO_EXTENSIONS": ("aiagent_multimodal.asr.preprocessor", "SUPPORTED_VIDEO_EXTENSIONS"),
    "TARGET_SAMPLE_RATE_HZ": ("aiagent_multimodal.asr.preprocessor", "TARGET_SAMPLE_RATE_HZ"),
    "AudioStreamInfo": ("aiagent_multimodal.asr.preprocessor", "AudioStreamInfo"),
    "MediaProbeInfo": ("aiagent_multimodal.asr.preprocessor", "MediaProbeInfo"),
    "probe_media": ("aiagent_multimodal.asr.preprocessor", "probe_media"),
    "resample_linear_f32": ("aiagent_multimodal.asr.preprocessor", "resample_linear_f32"),
    "stream_pcm_16k_mono": ("aiagent_multimodal.asr.preprocessor", "stream_pcm_16k_mono"),
    "validate_media_path": ("aiagent_multimodal.asr.preprocessor", "validate_media_path"),
    # realtime
    "RealtimeAsrEvent": ("aiagent_multimodal.asr.realtime", "RealtimeAsrEvent"),
    "RealtimeAsrSession": ("aiagent_multimodal.asr.realtime", "RealtimeAsrSession"),
    "RealtimeAsrSessionManager": ("aiagent_multimodal.asr.realtime", "RealtimeAsrSessionManager"),
    "RealtimeEventKind": ("aiagent_multimodal.asr.realtime", "RealtimeEventKind"),
    # scheduler
    "AsrInferenceScheduler": ("aiagent_multimodal.asr.scheduler", "AsrInferenceScheduler"),
    # service
    "AnnotatedTranscriptSegment": ("aiagent_multimodal.asr.service", "AnnotatedTranscriptSegment"),
    "AsrJobRecord": ("aiagent_multimodal.asr.service", "AsrJobRecord"),
    "FrameAnnotation": ("aiagent_multimodal.asr.service", "FrameAnnotation"),
    "TranscriptionService": ("aiagent_multimodal.asr.service", "TranscriptionService"),
    "VideoTranscriptionResult": ("aiagent_multimodal.asr.service", "VideoTranscriptionResult"),
    "VideoTranscriptionService": ("aiagent_multimodal.asr.service", "VideoTranscriptionService"),
    # vad
    "VAD_CHUNK_SAMPLES": ("aiagent_multimodal.asr.vad", "VAD_CHUNK_SAMPLES"),
    "VAD_SAMPLE_RATE_HZ": ("aiagent_multimodal.asr.vad", "VAD_SAMPLE_RATE_HZ"),
    "EnergyVad": ("aiagent_multimodal.asr.vad", "EnergyVad"),
    "SileroVadOnnx": ("aiagent_multimodal.asr.vad", "SileroVadOnnx"),
    "VadBackend": ("aiagent_multimodal.asr.vad", "VadBackend"),
    "VadSegmenter": ("aiagent_multimodal.asr.vad", "VadSegmenter"),
    "VadUtterance": ("aiagent_multimodal.asr.vad", "VadUtterance"),
    # worker
    "DEFAULT_WORKER_HOST": ("aiagent_multimodal.asr.worker", "DEFAULT_WORKER_HOST"),
    "DEFAULT_WORKER_PORT": ("aiagent_multimodal.asr.worker", "DEFAULT_WORKER_PORT"),
    "AsrWorkerRuntime": ("aiagent_multimodal.asr.worker", "AsrWorkerRuntime"),
}


def __getattr__(name: str) -> Any:
    if name in _LAZY_SUBMODULES:
        return importlib.import_module(f"aiagent_multimodal.asr.{name}")
    target = _LAZY_ATTR_MAP.get(name)
    if target is not None:
        mod_name, attr_name = target
        module = importlib.import_module(mod_name)
        return getattr(module, attr_name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _LAZY_SUBMODULES | set(_LAZY_ATTR_MAP))


__all__ = [
    "ALLOWED_EXACT_HOSTS",
    "ALLOWED_HOST_SUFFIXES",
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_RPC_CALLER",
    "DEFAULT_RPC_TIMEOUT_SECONDS",
    "DEFAULT_UPLOAD_CHUNK_BYTES",
    "DEFAULT_WORKER_HOST",
    "DEFAULT_WORKER_PORT",
    "DISK_HEADROOM_BYTES",
    "DYNAMIC_CONFIG_FIELDS",
    "KANARIA_PROVIDER_ID",
    "KANARIA_REVISION",
    "PERSISTABLE_OVERRIDE_FIELDS",
    "PINNED_MODELS",
    "RELOAD_CONFIG_FIELDS",
    "RESTART_REQUIRED_FIELDS",
    "SILERO_VAD_REVISION",
    "SUPPORTED_AUDIO_EXTENSIONS",
    "SUPPORTED_MEDIA_EXTENSIONS",
    "SUPPORTED_VIDEO_EXTENSIONS",
    "TARGET_SAMPLE_RATE_HZ",
    "UNTRUSTED_TRANSCRIPT_WARNING",
    "VAD_CHUNK_SAMPLES",
    "VAD_SAMPLE_RATE_HZ",
    "AnnotatedTranscriptSegment",
    "AsrCapabilityDescriptor",
    "AsrConfig",
    "AsrDecodingMode",
    "AsrError",
    "AsrErrorCode",
    "AsrInferenceScheduler",
    "AsrJobPriority",
    "AsrJobRecord",
    "AsrJobState",
    "AsrMetrics",
    "AsrModelManager",
    "AsrPrecision",
    "AsrProvider",
    "AsrProviderKind",
    "AsrProviderRegistry",
    "AsrResourcePreset",
    "AsrWorkerRuntime",
    "AudioStreamInfo",
    "CancellationToken",
    "ConfigGenerationState",
    "EnergyVad",
    "FrameAnnotation",
    "KaldiFbankExtractor",
    "KanariaAsrProvider",
    "MediaProbeInfo",
    "ModelFileSpec",
    "ModelManifest",
    "ModelVerificationResult",
    "PredictorCache",
    "RealtimeAsrEvent",
    "RealtimeAsrSession",
    "RealtimeAsrSessionManager",
    "RealtimeEventKind",
    "RemoteAsrClient",
    "SileroVadOnnx",
    "TranscriptionProgress",
    "TranscriptionRequest",
    "TranscriptionResult",
    "TranscriptionSegment",
    "TranscriptionService",
    "VadBackend",
    "VadSegmenter",
    "VadUtterance",
    "VideoTranscriptionResult",
    "VideoTranscriptionService",
    "compute_sha256",
    "detect_available_cpus",
    "detect_cgroup_cpu_limit",
    "effective_cpu_count",
    "format_citation",
    "format_timestamp_ms",
    "format_transcript_for_agent",
    "get_process_rss_mb",
    "is_allowed_download_host",
    "load_rpc_key_from_env",
    "load_runtime_overrides",
    "normalize_language_code",
    "probe_media",
    "query_transcript_segments",
    "resample_linear_f32",
    "save_runtime_overrides",
    "stream_pcm_16k_mono",
    "to_memory_chunks",
    "validate_download_url",
    "validate_media_path",
]
