from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from aiagent_multimodal.asr.contracts import AsrDecodingMode, AsrPrecision


class AsrResourcePreset(StrEnum):
    LOW_RESOURCE = "low_resource"
    BALANCED = "balanced"
    QUALITY = "quality"


def _default_model_cache_dir() -> Path:
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache:
        return Path(xdg_cache) / "aiagent_multimodal" / "asr"
    return Path.home() / ".cache" / "aiagent_multimodal" / "asr"


def detect_cgroup_cpu_limit(
    *,
    cgroup_v2_cpu_max: Path = Path("/sys/fs/cgroup/cpu.max"),
    cgroup_v1_quota: Path = Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us"),
    cgroup_v1_period: Path = Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us"),
) -> float | None:
    """Detect effective CPU quota from Linux cgroup v2 or v1, or return None if unlimited/unavailable."""
    try:
        if cgroup_v2_cpu_max.is_file():
            raw = cgroup_v2_cpu_max.read_text(encoding="utf-8").strip()
            parts = raw.split()
            if len(parts) >= 2 and parts[0] != "max":
                quota = int(parts[0])
                period = int(parts[1])
                if quota > 0 and period > 0:
                    return quota / period
    except (OSError, ValueError):
        pass

    try:
        if cgroup_v1_quota.is_file() and cgroup_v1_period.is_file():
            quota = int(cgroup_v1_quota.read_text(encoding="utf-8").strip())
            period = int(cgroup_v1_period.read_text(encoding="utf-8").strip())
            if quota > 0 and period > 0:
                return quota / period
    except (OSError, ValueError):
        pass

    return None


def effective_cpu_count() -> int:
    """Return usable CPU count respecting process CPU affinity and container cgroup limits."""
    host_cpus: int
    try:
        host_cpus = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        host_cpus = os.cpu_count() or 1
    host_cpus = max(1, host_cpus)

    cgroup_limit = detect_cgroup_cpu_limit()
    if cgroup_limit is not None:
        return max(1, min(host_cpus, int(cgroup_limit)))
    return host_cpus


def _parse_bool(value: str, *, field_name: str) -> bool:
    lowered = value.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value for {field_name}: {value!r}")


@dataclass
class AsrConfig:
    """Operational configuration for local ASR inference and model management.

    Defaults to `LOW_RESOURCE`: empirically verified 1.5x-2.2x faster on 2-vCPU
    containers with `encoder_threads=1`, arenas/patterns disabled, and greedy decoding.
    """

    preset: AsrResourcePreset = AsrResourcePreset.LOW_RESOURCE
    model_id: str = "kanaria-v1.0-int8"
    precision: AsrPrecision = AsrPrecision.INT8
    model_cache_dir: Path = field(default_factory=_default_model_cache_dir)

    encoder_threads: int = 1
    decoder_threads: int = 1
    joiner_threads: int = 1
    inter_op_threads: int = 1
    enable_encoder_mem_arena: bool = False
    enable_encoder_mem_pattern: bool = False

    max_concurrency: int = 1
    max_queue_size: int = 8
    idle_unload_seconds: float = 120.0

    decoding_mode: AsrDecodingMode = AsrDecodingMode.GREEDY
    beam_width: int = 4

    auto_update: bool = False
    offline_mode: bool = False
    allow_external_fallback: bool = False

    vad_threshold: float = 0.5
    vad_min_speech_ms: int = 250
    vad_min_silence_ms: int = 400
    vad_speech_pad_ms: int = 150
    vad_max_utterance_ms: int = 25000

    max_input_bytes: int = 500 * 1024 * 1024
    max_audio_duration_seconds: float = 14400.0
    timeout_seconds: float = 600.0

    def apply_preset(
        self,
        preset: AsrResourcePreset | None = None,
        *,
        cpu_count: int | None = None,
    ) -> AsrConfig:
        target = preset if preset is not None else self.preset
        cpu = max(1, cpu_count if cpu_count is not None else effective_cpu_count())
        self.preset = target

        if target is AsrResourcePreset.LOW_RESOURCE:
            self.encoder_threads = 1
            self.decoder_threads = 1
            self.joiner_threads = 1
            self.inter_op_threads = 1
            self.enable_encoder_mem_arena = False
            self.enable_encoder_mem_pattern = False
            self.max_concurrency = 1
            self.max_queue_size = 8
            self.idle_unload_seconds = 120.0
            self.decoding_mode = AsrDecodingMode.GREEDY
            self.beam_width = 4
        elif target is AsrResourcePreset.BALANCED:
            self.encoder_threads = min(2, cpu)
            self.decoder_threads = 1
            self.joiner_threads = 1
            self.inter_op_threads = 1
            self.enable_encoder_mem_arena = False
            self.enable_encoder_mem_pattern = False
            self.max_concurrency = 1
            self.max_queue_size = 8
            self.idle_unload_seconds = 300.0
            self.decoding_mode = AsrDecodingMode.GREEDY
            self.beam_width = 4
        elif target is AsrResourcePreset.QUALITY:
            self.encoder_threads = cpu
            self.decoder_threads = 1
            self.joiner_threads = 1
            self.inter_op_threads = 1
            self.enable_encoder_mem_arena = True
            self.enable_encoder_mem_pattern = True
            self.max_concurrency = 1
            self.max_queue_size = 8
            self.idle_unload_seconds = 0.0
            self.decoding_mode = AsrDecodingMode.BEAM_SEARCH
            self.beam_width = 4

        max_enc = max(1, cpu // max(1, self.max_concurrency))
        self.encoder_threads = min(self.encoder_threads, max_enc)
        return self

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> AsrConfig:
        source = os.environ if env is None else env
        preset_raw = source.get("AIAGENT_ASR_PRESET", AsrResourcePreset.LOW_RESOURCE.value).strip().lower()
        preset = AsrResourcePreset(preset_raw)
        cfg = cls(preset=preset).apply_preset(preset)

        if "AIAGENT_ASR_MODEL_ID" in source:
            cfg.model_id = source["AIAGENT_ASR_MODEL_ID"].strip()
        if "AIAGENT_ASR_PRECISION" in source:
            cfg.precision = AsrPrecision(source["AIAGENT_ASR_PRECISION"].strip().lower())
            if "AIAGENT_ASR_MODEL_ID" not in source:
                cfg.model_id = "kanaria-v1.0-fp32" if cfg.precision is AsrPrecision.FP32 else "kanaria-v1.0-int8"
        if "AIAGENT_ASR_MODEL_CACHE_DIR" in source:
            cfg.model_cache_dir = Path(source["AIAGENT_ASR_MODEL_CACHE_DIR"]).expanduser()
        elif "AIAGENT_ASR_MODEL_DIR" in source:
            cfg.model_cache_dir = Path(source["AIAGENT_ASR_MODEL_DIR"]).expanduser()

        if "AIAGENT_ASR_ENCODER_THREADS" in source:
            cfg.encoder_threads = int(source["AIAGENT_ASR_ENCODER_THREADS"])
        if "AIAGENT_ASR_DECODER_THREADS" in source:
            cfg.decoder_threads = int(source["AIAGENT_ASR_DECODER_THREADS"])
        if "AIAGENT_ASR_JOINER_THREADS" in source:
            cfg.joiner_threads = int(source["AIAGENT_ASR_JOINER_THREADS"])
        if "AIAGENT_ASR_INTER_OP_THREADS" in source:
            cfg.inter_op_threads = int(source["AIAGENT_ASR_INTER_OP_THREADS"])
        if "AIAGENT_ASR_ENABLE_ENCODER_MEM_ARENA" in source:
            cfg.enable_encoder_mem_arena = _parse_bool(
                source["AIAGENT_ASR_ENABLE_ENCODER_MEM_ARENA"],
                field_name="AIAGENT_ASR_ENABLE_ENCODER_MEM_ARENA",
            )
        if "AIAGENT_ASR_ENABLE_ENCODER_MEM_PATTERN" in source:
            cfg.enable_encoder_mem_pattern = _parse_bool(
                source["AIAGENT_ASR_ENABLE_ENCODER_MEM_PATTERN"],
                field_name="AIAGENT_ASR_ENABLE_ENCODER_MEM_PATTERN",
            )

        if "AIAGENT_ASR_MAX_CONCURRENCY" in source:
            cfg.max_concurrency = int(source["AIAGENT_ASR_MAX_CONCURRENCY"])
        if "AIAGENT_ASR_MAX_QUEUE_SIZE" in source:
            cfg.max_queue_size = int(source["AIAGENT_ASR_MAX_QUEUE_SIZE"])
        if "AIAGENT_ASR_IDLE_UNLOAD_SECONDS" in source:
            cfg.idle_unload_seconds = float(source["AIAGENT_ASR_IDLE_UNLOAD_SECONDS"])

        if "AIAGENT_ASR_DECODING_MODE" in source:
            cfg.decoding_mode = AsrDecodingMode(source["AIAGENT_ASR_DECODING_MODE"].strip().lower())
        if "AIAGENT_ASR_BEAM_WIDTH" in source:
            cfg.beam_width = int(source["AIAGENT_ASR_BEAM_WIDTH"])

        if "AIAGENT_ASR_AUTO_UPDATE" in source:
            cfg.auto_update = _parse_bool(source["AIAGENT_ASR_AUTO_UPDATE"], field_name="AIAGENT_ASR_AUTO_UPDATE")
        if "AIAGENT_ASR_OFFLINE_MODE" in source:
            cfg.offline_mode = _parse_bool(source["AIAGENT_ASR_OFFLINE_MODE"], field_name="AIAGENT_ASR_OFFLINE_MODE")
        if "AIAGENT_ASR_ALLOW_EXTERNAL_FALLBACK" in source:
            cfg.allow_external_fallback = _parse_bool(
                source["AIAGENT_ASR_ALLOW_EXTERNAL_FALLBACK"],
                field_name="AIAGENT_ASR_ALLOW_EXTERNAL_FALLBACK",
            )

        if "AIAGENT_ASR_VAD_THRESHOLD" in source:
            cfg.vad_threshold = float(source["AIAGENT_ASR_VAD_THRESHOLD"])
        if "AIAGENT_ASR_VAD_MIN_SPEECH_MS" in source:
            cfg.vad_min_speech_ms = int(source["AIAGENT_ASR_VAD_MIN_SPEECH_MS"])
        if "AIAGENT_ASR_VAD_MIN_SILENCE_MS" in source:
            cfg.vad_min_silence_ms = int(source["AIAGENT_ASR_VAD_MIN_SILENCE_MS"])
        if "AIAGENT_ASR_VAD_SPEECH_PAD_MS" in source:
            cfg.vad_speech_pad_ms = int(source["AIAGENT_ASR_VAD_SPEECH_PAD_MS"])
        if "AIAGENT_ASR_VAD_MAX_UTTERANCE_MS" in source:
            cfg.vad_max_utterance_ms = int(source["AIAGENT_ASR_VAD_MAX_UTTERANCE_MS"])

        if "AIAGENT_ASR_MAX_INPUT_BYTES" in source:
            cfg.max_input_bytes = int(source["AIAGENT_ASR_MAX_INPUT_BYTES"])
        if "AIAGENT_ASR_MAX_AUDIO_DURATION_SECONDS" in source:
            cfg.max_audio_duration_seconds = float(source["AIAGENT_ASR_MAX_AUDIO_DURATION_SECONDS"])
        if "AIAGENT_ASR_TIMEOUT_SECONDS" in source:
            cfg.timeout_seconds = float(source["AIAGENT_ASR_TIMEOUT_SECONDS"])

        avail_cpu = max(1, effective_cpu_count())
        max_enc_threads = max(1, avail_cpu // max(1, cfg.max_concurrency))
        cfg.encoder_threads = min(cfg.encoder_threads, max_enc_threads)

        cfg.validate()
        return cfg

    def validate(self) -> None:
        if not self.model_id.strip():
            raise ValueError("model_id must be non-empty")
        for attr in ("encoder_threads", "decoder_threads", "joiner_threads", "inter_op_threads"):
            if getattr(self, attr) < 1:
                raise ValueError(f"{attr} must be >= 1")
        if self.max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        if self.max_queue_size < 1:
            raise ValueError("max_queue_size must be >= 1")
        if self.idle_unload_seconds < 0.0:
            raise ValueError("idle_unload_seconds must be >= 0.0")
        if self.beam_width < 1:
            raise ValueError("beam_width must be >= 1")
        if not 0.0 <= self.vad_threshold <= 1.0:
            raise ValueError("vad_threshold must be between 0.0 and 1.0")
        if self.vad_min_speech_ms < 0:
            raise ValueError("vad_min_speech_ms must be >= 0")
        if self.vad_min_silence_ms < 0:
            raise ValueError("vad_min_silence_ms must be >= 0")
        if self.vad_speech_pad_ms < 0:
            raise ValueError("vad_speech_pad_ms must be >= 0")
        if self.vad_max_utterance_ms < 1000:
            raise ValueError("vad_max_utterance_ms must be >= 1000")
        if self.max_input_bytes <= 0:
            raise ValueError("max_input_bytes must be > 0")
        if self.max_audio_duration_seconds <= 0.0:
            raise ValueError("max_audio_duration_seconds must be > 0.0")
        if self.timeout_seconds <= 0.0:
            raise ValueError("timeout_seconds must be > 0.0")

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "preset": self.preset.value,
            "model_id": self.model_id,
            "precision": self.precision.value,
            "encoder_threads": self.encoder_threads,
            "decoder_threads": self.decoder_threads,
            "joiner_threads": self.joiner_threads,
            "inter_op_threads": self.inter_op_threads,
            "enable_encoder_mem_arena": self.enable_encoder_mem_arena,
            "enable_encoder_mem_pattern": self.enable_encoder_mem_pattern,
            "max_concurrency": self.max_concurrency,
            "max_queue_size": self.max_queue_size,
            "idle_unload_seconds": self.idle_unload_seconds,
            "decoding_mode": self.decoding_mode.value,
            "beam_width": self.beam_width,
            "auto_update": self.auto_update,
            "offline_mode": self.offline_mode,
            "allow_external_fallback": self.allow_external_fallback,
            "vad_threshold": self.vad_threshold,
            "vad_min_speech_ms": self.vad_min_speech_ms,
            "vad_min_silence_ms": self.vad_min_silence_ms,
            "vad_speech_pad_ms": self.vad_speech_pad_ms,
            "vad_max_utterance_ms": self.vad_max_utterance_ms,
            "max_input_bytes": self.max_input_bytes,
            "max_audio_duration_seconds": self.max_audio_duration_seconds,
            "timeout_seconds": self.timeout_seconds,
        }
