"""Comprehensive test suite for the Kanaria Native ASR subsystem (Waves 1-7 & 10)."""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from aiagent_api.asr_routes import AsrRuntimeContainer, build_asr_router
from aiagent_multimodal.asr import (
    AsrCapabilityDescriptor,
    AsrConfig,
    AsrDecodingMode,
    AsrError,
    AsrErrorCode,
    AsrInferenceScheduler,
    AsrJobPriority,
    AsrJobState,
    AsrMetrics,
    AsrModelManager,
    AsrPrecision,
    AsrProviderKind,
    AsrProviderRegistry,
    AsrResourcePreset,
    CancellationToken,
    KaldiFbankExtractor,
    KanariaAsrProvider,
    ModelFileSpec,
    ModelManifest,
    TranscriptionProgress,
    TranscriptionRequest,
    TranscriptionResult,
    TranscriptionSegment,
    detect_cgroup_cpu_limit,
    is_allowed_download_host,
    validate_download_url,
)
from aiagent_multimodal.asr.agent_bridge import (
    format_transcript_for_agent,
    query_transcript_segments,
    to_memory_chunks,
)
from aiagent_multimodal.asr.preprocessor import (
    resample_linear_f32,
    stream_pcm_16k_mono,
    validate_media_path,
)
from aiagent_multimodal.asr.realtime import (
    RealtimeAsrSessionManager,
    RealtimeEventKind,
)
from aiagent_multimodal.asr.service import (
    FrameAnnotation,
    TranscriptionService,
    VideoTranscriptionService,
)
from aiagent_multimodal.asr.vad import EnergyVad, SileroVadOnnx, VadSegmenter
from aiagent_multimodal.asr.worker import AsrWorkerRuntime
from fastapi import FastAPI
from fastapi.testclient import TestClient

# ---------------------------------------------------------------------------
# Helpers & Stubs
# ---------------------------------------------------------------------------


def _make_sine_f32(duration_s: float, *, freq_hz: float = 440.0, amp: float = 0.25, sr: int = 16000) -> np.ndarray:
    n = int(round(duration_s * sr))
    t = np.arange(n, dtype=np.float32) / float(sr)
    return (amp * np.sin(2.0 * math.pi * freq_hz * t)).astype(np.float32)


def _write_wav(
    path: Path,
    samples_f32: np.ndarray,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
) -> Path:
    pcm16 = np.clip(samples_f32 * 32767.0, -32768.0, 32767.0).astype("<i2")
    if channels == 2 and pcm16.ndim == 1:
        pcm16 = np.repeat(pcm16[:, None], 2, axis=1).reshape(-1)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())
    return path


class _StubProvider:
    """Fast deterministic ASR provider stub for unit & API tests."""

    def __init__(
        self,
        provider_id: str = "kanaria",
        *,
        kind: AsrProviderKind = AsrProviderKind.LOCAL,
        languages: tuple[str, ...] = ("ja",),
        text: str = "こんにちは世界",
        delay_seconds: float = 0.0,
    ) -> None:
        self._provider_id = provider_id
        self._kind = kind
        self._languages = languages
        self._text = text
        self._delay_seconds = delay_seconds
        self._loaded = False
        self.load_calls = 0
        self.unload_calls = 0
        self.transcribe_calls = 0
        self.call_order: list[str] = []
        self._lock = threading.Lock()

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def capabilities(self) -> AsrCapabilityDescriptor:
        return AsrCapabilityDescriptor(
            provider_id=self._provider_id,
            display_name=f"Stub {self._provider_id}",
            kind=self._kind,
            supported_languages=self._languages,
            supported_decoding_modes=(AsrDecodingMode.GREEDY, AsrDecodingMode.BEAM_SEARCH),
            supported_precisions=(AsrPrecision.INT8,),
            supports_streaming=False,
            supports_timestamps=False,
            requires_network=self._kind is AsrProviderKind.EXTERNAL,
            model_version="stub-1.0",
        )

    def is_loaded(self) -> bool:
        return self._loaded

    def load(self) -> None:
        with self._lock:
            self.load_calls += 1
            self._loaded = True

    def unload(self) -> None:
        with self._lock:
            self.unload_calls += 1
            self._loaded = False

    def transcribe(self, request: TranscriptionRequest) -> TranscriptionResult:
        if request.cancellation_token is not None:
            request.cancellation_token.raise_if_cancelled()
        if self._delay_seconds > 0.0:
            deadline = time.monotonic() + self._delay_seconds
            while time.monotonic() < deadline:
                if request.cancellation_token is not None:
                    request.cancellation_token.raise_if_cancelled()
                time.sleep(0.005)
        with self._lock:
            self.transcribe_calls += 1
            label = request.metadata.get("label", str(self.transcribe_calls))
            self.call_order.append(label)

        samples = request.audio_samples
        dur = float(len(samples)) / float(request.sample_rate) if samples is not None else 0.0
        seg = TranscriptionSegment(text=self._text, start_seconds=0.0, end_seconds=dur)
        return TranscriptionResult(
            text=self._text,
            language=request.language,
            provider_id=self._provider_id,
            provider_kind=self._kind,
            model_id="stub-model",
            duration_seconds=dur,
            processing_seconds=0.001,
            decoding_mode=request.decoding_mode or AsrDecodingMode.GREEDY,
            segments=(seg,),
            untrusted_data=True,
        )


@dataclass
class _StubScope:
    tenant_id: str = "tenant-a"
    user_id: str = "user-1"
    is_operator: bool = False
    role: str | None = None


# ---------------------------------------------------------------------------
# 1. Contracts & Provider Registry (Wave 1)
# ---------------------------------------------------------------------------


class TestContractsAndRegistry:
    def test_default_japanese_resolves_to_kanaria(self) -> None:
        reg = AsrProviderRegistry()
        other_local = _StubProvider("other_local", languages=("ja", "en"))
        kanaria = _StubProvider("kanaria", languages=("ja",))
        reg.register(other_local)
        reg.register(kanaria)

        assert reg.resolve("ja") is kanaria
        assert reg.resolve("ja-JP") is kanaria
        assert reg.resolve("JA_jp") is kanaria

    def test_explicit_user_provider_is_preserved(self) -> None:
        reg = AsrProviderRegistry()
        kanaria = _StubProvider("kanaria", languages=("ja",))
        custom = _StubProvider("custom_ja", languages=("ja",))
        reg.register(kanaria)
        reg.register(custom)

        assert reg.resolve("ja", requested_provider_id="custom_ja") is custom

    def test_non_japanese_never_assumes_kanaria_multilingual(self) -> None:
        reg = AsrProviderRegistry()
        kanaria = _StubProvider("kanaria", languages=("ja",))
        reg.register(kanaria)

        for lang in ("en", "fr", "zh"):
            with pytest.raises(AsrError) as exc_info:
                reg.resolve(lang)
            assert exc_info.value.code is AsrErrorCode.UNSUPPORTED_LANGUAGE

        en_provider = _StubProvider("whisper_en", languages=("en",))
        reg.register(en_provider)
        assert reg.resolve("en") is en_provider

    def test_external_fallback_forbidden_by_default(self) -> None:
        reg = AsrProviderRegistry()
        reg.register(_StubProvider("kanaria", languages=("ja",)))
        ext = _StubProvider("cloud_asr", kind=AsrProviderKind.EXTERNAL, languages=("en", "fr"))
        reg.register(ext)

        with pytest.raises(AsrError) as exc_info:
            reg.resolve("en", allow_external_fallback=False)
        assert exc_info.value.code is AsrErrorCode.EXTERNAL_FALLBACK_FORBIDDEN

        assert reg.resolve("en", allow_external_fallback=True) is ext

    def test_kanaria_capability_truthfulness_and_no_fabricated_fields(self, tmp_path: Path) -> None:
        cfg = AsrConfig(model_cache_dir=tmp_path)
        provider = KanariaAsrProvider(config=cfg)
        caps = provider.capabilities

        assert caps.provider_id == "kanaria"
        assert caps.kind is AsrProviderKind.LOCAL
        assert caps.supported_languages == ("ja",)
        assert caps.supports_streaming is False
        assert caps.supports_timestamps is False
        assert caps.requires_network is False
        assert caps.supports_language("ja") is True
        assert caps.supports_language("en") is False

        # Silence fast-path produces untrusted_data=True and never fabricates confidence/speaker/tokens.
        silence = np.zeros(16000, dtype=np.float32)
        res = provider.transcribe(TranscriptionRequest(audio_samples=silence, sample_rate=16000, language="ja"))
        assert res.text == ""
        assert res.untrusted_data is True
        assert res.segments == ()
        for seg in res.segments:
            assert seg.confidence is None
            assert seg.tokens == ()
            assert seg.speaker is None


# ---------------------------------------------------------------------------
# 2. Kaldi Fbank, Model Manager & Security (Wave 2 & 6)
# ---------------------------------------------------------------------------


class TestFbankAndModelManager:
    def test_kaldi_fbank_1s_shape_and_len1_and_nan_rejection(self) -> None:
        extractor = KaldiFbankExtractor()
        wav_1s = _make_sine_f32(1.0)
        feats = extractor.extract(wav_1s)
        assert feats.dtype == np.float32
        assert feats.shape == (extractor.num_frames(16000), 80)
        assert feats.shape == (100, 80)
        assert np.all(np.isfinite(feats))

        # len == 1 reflection edge case must not crash or produce NaNs
        wav_1 = np.array([0.123], dtype=np.float32)
        feats_1 = extractor.extract(wav_1)
        assert feats_1.shape == (0, 80)
        # 80 samples (half a frame shift) produces 1 frame with reflection padding
        wav_80 = np.full(80, 0.1, dtype=np.float32)
        feats_80 = extractor.extract(wav_80)
        assert feats_80.shape == (1, 80)
        assert np.all(np.isfinite(feats_80))

        # NaN and Inf rejection
        for bad_val in (float("nan"), float("inf"), float("-inf")):
            bad = np.array([0.0, bad_val, 0.0], dtype=np.float32)
            with pytest.raises(AsrError) as exc_info:
                extractor.extract(bad)
            assert exc_info.value.code is AsrErrorCode.INVALID_AUDIO

    def test_model_manager_ssrf_and_host_allowlist(self) -> None:
        # Allowed hosts
        for allowed in (
            "huggingface.co",
            "us.aws.cdn.hf.co",
            "cas-bridge.xethub.hf.co",
            "raw.githubusercontent.com",
        ):
            assert is_allowed_download_host(allowed) is True

        # Disallowed hosts
        for blocked in ("evil.example.com", "cdn.hf.co", "xethub.hf.co", "127.0.0.1", ""):
            assert is_allowed_download_host(blocked) is False

        # Public DNS resolver stub for allowlist checks
        def _public_dns(_host: str, _port: int, **_kw: Any) -> list[Any]:
            return [(0, 0, 0, "", ("13.225.10.1", 443))]

        assert (
            validate_download_url(
                "https://huggingface.co/Parakeet-Inc/kanaria/resolve/main/model.json",
                resolver=_public_dns,
            )
            == "https://huggingface.co/Parakeet-Inc/kanaria/resolve/main/model.json"
        )
        assert (
            validate_download_url(
                "https://us.aws.cdn.hf.co/blob/abc",
                resolver=_public_dns,
            )
            == "https://us.aws.cdn.hf.co/blob/abc"
        )
        assert (
            validate_download_url(
                "https://cas-bridge.xethub.hf.co/xet/abc",
                resolver=_public_dns,
            )
            == "https://cas-bridge.xethub.hf.co/xet/abc"
        )

        # HTTP blocked
        with pytest.raises(AsrError) as exc_http:
            validate_download_url("http://huggingface.co/file.onnx", resolver=_public_dns)
        assert exc_http.value.code is AsrErrorCode.SSRF_BLOCKED

        # Private IP literal blocked
        with pytest.raises(AsrError) as exc_ip:
            validate_download_url("https://127.0.0.1/model.onnx", resolver=_public_dns)
        assert exc_ip.value.code is AsrErrorCode.SSRF_BLOCKED

        # Unlisted host blocked
        with pytest.raises(AsrError) as exc_host:
            validate_download_url("https://evil.example.com/model.onnx", resolver=_public_dns)
        assert exc_host.value.code is AsrErrorCode.SSRF_BLOCKED

        # DNS rebinding to private IP blocked even for allowlisted host
        def _private_dns(_host: str, _port: int, **_kw: Any) -> list[Any]:
            return [(0, 0, 0, "", ("127.0.0.1", 443))]

        with pytest.raises(AsrError) as exc_rebind:
            validate_download_url("https://huggingface.co/file.onnx", resolver=_private_dns)
        assert exc_rebind.value.code is AsrErrorCode.SSRF_BLOCKED

    def test_model_manager_path_traversal_offline_corrupt_and_in_use_delete(self, tmp_path: Path) -> None:
        dummy_bytes = b"kanaria-dummy-payload"
        import hashlib

        good_sha = hashlib.sha256(dummy_bytes).hexdigest()
        manifest = ModelManifest(
            model_id="test-model",
            repo_id="test/repo",
            revision="abc123",
            precision=AsrPrecision.INT8,
            license="MIT",
            files=(
                ModelFileSpec(
                    filename="weights.bin",
                    url="https://huggingface.co/test/repo/resolve/abc123/weights.bin",
                    size_bytes=len(dummy_bytes),
                    sha256=good_sha,
                ),
            ),
        )
        mgr = AsrModelManager(tmp_path, offline_mode=True, manifests={"test-model": manifest})

        # Path traversal blocked
        for bad_id in ("../escape", "kanaria/../../etc", ".."):
            with pytest.raises(AsrError) as exc_pt:
                mgr.model_dir(bad_id)
            assert exc_pt.value.code is AsrErrorCode.PATH_TRAVERSAL

        # Offline mode raises OFFLINE_MODEL_MISSING with zero network calls
        with pytest.raises(AsrError) as exc_off:
            mgr.ensure_model("test-model")
        assert exc_off.value.code is AsrErrorCode.OFFLINE_MODEL_MISSING

        # Write corrupt file (same size, wrong SHA-256)
        mdir = mgr.model_dir("test-model")
        mdir.mkdir(parents=True, exist_ok=True)
        (mdir / "weights.bin").write_bytes(b"X" * len(dummy_bytes))

        ver_corrupt = mgr.verify_model("test-model", check_hashes=True)
        assert ver_corrupt.is_valid is False
        assert "weights.bin" in ver_corrupt.corrupt_files

        # Write valid file and test acquire_model / delete_model in-use protection
        (mdir / "weights.bin").write_bytes(dummy_bytes)
        ver_ok = mgr.verify_model("test-model", check_hashes=True)
        assert ver_ok.is_valid is True

        acquired_path = mgr.acquire_model("test-model")
        assert acquired_path == mdir
        assert mgr.get_refcount("test-model") == 1

        with pytest.raises(AsrError) as exc_in_use:
            mgr.delete_model("test-model")
        assert exc_in_use.value.code is AsrErrorCode.PERMISSION_DENIED

        mgr.release_model("test-model")
        assert mgr.get_refcount("test-model") == 0
        assert mgr.delete_model("test-model") is True
        assert not mdir.exists()


# ---------------------------------------------------------------------------
# 3. Config, cgroup & Scheduler (Wave 3)
# ---------------------------------------------------------------------------


class TestConfigAndScheduler:
    def test_low_resource_defaults_and_cgroup_parsing(self, tmp_path: Path) -> None:
        cfg = AsrConfig()
        assert cfg.preset is AsrResourcePreset.LOW_RESOURCE
        assert cfg.encoder_threads == 1
        assert cfg.max_concurrency == 1
        assert cfg.enable_encoder_mem_arena is False
        assert cfg.enable_encoder_mem_pattern is False
        assert cfg.idle_unload_seconds == 120.0
        assert cfg.auto_update is False

        # cgroup v2 cpu.max
        v2 = tmp_path / "cpu.max"
        v2.write_text("200000 100000\n", encoding="utf-8")
        assert detect_cgroup_cpu_limit(
            cgroup_v2_cpu_max=v2,
            cgroup_v1_quota=tmp_path / "missing_q",
            cgroup_v1_period=tmp_path / "missing_p",
        ) == pytest.approx(2.0)

        # cgroup v2 unlimited falls through to v1
        v2.write_text("max 100000\n", encoding="utf-8")
        v1_q = tmp_path / "cpu.cfs_quota_us"
        v1_p = tmp_path / "cpu.cfs_period_us"
        v1_q.write_text("150000\n", encoding="utf-8")
        v1_p.write_text("100000\n", encoding="utf-8")
        assert detect_cgroup_cpu_limit(
            cgroup_v2_cpu_max=v2,
            cgroup_v1_quota=v1_q,
            cgroup_v1_period=v1_p,
        ) == pytest.approx(1.5)

    @pytest.mark.asyncio
    async def test_scheduler_shared_provider_queue_full_fairness_cancel_idle_unload(self) -> None:
        provider = _StubProvider(delay_seconds=0.04)
        cfg = AsrConfig(max_concurrency=1, max_queue_size=4, idle_unload_seconds=0.08)
        metrics = AsrMetrics()
        scheduler = AsrInferenceScheduler(provider, config=cfg, metrics=metrics)

        wav = _make_sine_f32(0.2)

        # 1. Single shared provider reused across concurrent calls + priority 3:1 fairness
        # Submit 1 active job to occupy worker slot, then 4 interactive + 1 batch -> queue_full on 6th
        t0 = asyncio.create_task(
            scheduler.submit(
                TranscriptionRequest(audio_samples=wav, priority=AsrJobPriority.INTERACTIVE, metadata={"label": "i0"})
            )
        )
        await asyncio.sleep(0.01)  # let t0 enter active execution

        t_b1 = asyncio.create_task(
            scheduler.submit(
                TranscriptionRequest(audio_samples=wav, priority=AsrJobPriority.BATCH, metadata={"label": "b1"})
            )
        )
        t_i1 = asyncio.create_task(
            scheduler.submit(
                TranscriptionRequest(audio_samples=wav, priority=AsrJobPriority.INTERACTIVE, metadata={"label": "i1"})
            )
        )
        t_i2 = asyncio.create_task(
            scheduler.submit(
                TranscriptionRequest(audio_samples=wav, priority=AsrJobPriority.INTERACTIVE, metadata={"label": "i2"})
            )
        )
        t_i3 = asyncio.create_task(
            scheduler.submit(
                TranscriptionRequest(audio_samples=wav, priority=AsrJobPriority.INTERACTIVE, metadata={"label": "i3"})
            )
        )

        await asyncio.sleep(0)  # let queued tasks enter submit()
        # Queue is now full (4 queued)
        with pytest.raises(AsrError) as exc_qf:
            await scheduler.submit(
                TranscriptionRequest(audio_samples=wav, priority=AsrJobPriority.BATCH, metadata={"label": "overflow"})
            )
        assert exc_qf.value.code is AsrErrorCode.QUEUE_FULL
        assert metrics.snapshot()["jobs_rejected_queue_full"] == 1

        results = await asyncio.gather(t0, t_b1, t_i1, t_i2, t_i3)
        assert len(results) == 5
        assert provider.load_calls == 1  # single shared session loaded once
        # Fairness check: i0 ran first (consecutive=1), then i1 (2), i2 (3), then b1 (fairness!), then i3
        assert provider.call_order == ["i0", "i1", "i2", "b1", "i3"]

        # 2. Cooperative cancellation on queued work increments jobs_cancelled
        blocker = asyncio.create_task(
            scheduler.submit(
                TranscriptionRequest(audio_samples=wav, priority=AsrJobPriority.INTERACTIVE, metadata={"label": "blk"})
            )
        )
        await asyncio.sleep(0.01)
        cancel_tok = CancellationToken()
        queued_job = asyncio.create_task(
            scheduler.submit(
                TranscriptionRequest(
                    audio_samples=wav,
                    priority=AsrJobPriority.BATCH,
                    cancellation_token=cancel_tok,
                    metadata={"label": "to-cancel"},
                )
            )
        )
        await asyncio.sleep(0)  # allow queued_job to enter queue before cancelling
        cancel_tok.cancel("user aborted")
        with pytest.raises(AsrError) as exc_cancel:
            await queued_job
        assert exc_cancel.value.code is AsrErrorCode.CANCELLED
        await blocker
        assert metrics.snapshot()["jobs_cancelled"] >= 1

        # 3. Idle unload fires automatically after idle_unload_seconds
        await asyncio.sleep(0.18)
        assert provider.is_loaded() is False
        assert provider.unload_calls >= 1
        assert metrics.snapshot()["idle_unloads"] >= 1

        await scheduler.shutdown()


# ---------------------------------------------------------------------------
# 4. VAD, Preprocessor, Service & Video (Wave 4 & 5)
# ---------------------------------------------------------------------------


class TestVadPreprocessorServiceAndVideo:
    def test_vad_segmenter_speech_silence_and_forced_split(self) -> None:
        vad = EnergyVad(energy_threshold=0.02, scale=0.005)
        seg = VadSegmenter(
            vad,
            threshold=0.5,
            min_speech_ms=160,
            min_silence_ms=160,
            speech_pad_ms=64,
            max_utterance_ms=1000,
        )

        # Pure silence yields nothing
        silence = np.zeros(16000, dtype=np.float32)
        utts: list[Any] = []
        for off in range(0, len(silence), 512):
            utts.extend(seg.process_chunk(silence[off : off + 512]))
        utts.extend(seg.flush())
        assert utts == []

        # Speech surrounded by silence
        seg.reset()
        signal = np.concatenate(
            [
                np.zeros(8000, dtype=np.float32),
                _make_sine_f32(0.5, amp=0.3),
                np.zeros(8000, dtype=np.float32),
            ]
        )
        utts = []
        for off in range(0, len(signal), 512):
            chunk = signal[off : off + 512]
            if len(chunk) == 512:
                utts.extend(seg.process_chunk(chunk))
        utts.extend(seg.flush())
        assert len(utts) == 1
        assert utts[0].forced_split is False
        assert utts[0].start_ms < 500  # pre-padding pulled start earlier than 500ms
        assert utts[0].end_ms >= 1000  # post-padding extended past speech end
        assert utts[0].start_ms == int(utts[0].start_sample * 1000 // 16000)
        assert utts[0].end_ms == int(utts[0].end_sample * 1000 // 16000)

        # Long continuous speech triggers max_utterance_ms forced split
        seg.reset()
        long_speech = _make_sine_f32(2.5, amp=0.3)
        utts = []
        for off in range(0, len(long_speech), 512):
            chunk = long_speech[off : off + 512]
            if len(chunk) == 512:
                utts.extend(seg.process_chunk(chunk))
        utts.extend(seg.flush())
        assert len(utts) >= 2
        assert any(u.forced_split for u in utts)
        for u in utts:
            assert u.end_sample > u.start_sample
            assert u.start_ms == int(u.start_sample * 1000 // 16000)
            assert u.end_ms == int(u.end_sample * 1000 // 16000)

    def test_preprocessor_wav_decode_resample_and_path_guards(self, tmp_path: Path) -> None:
        # 16kHz mono
        wav16 = _write_wav(tmp_path / "a16.wav", _make_sine_f32(0.5, sr=16000), sample_rate=16000, channels=1)
        chunks16 = list(stream_pcm_16k_mono(wav16, chunk_samples=512))
        total16 = sum(len(c) for c in chunks16)
        assert abs(total16 - 8000) <= 512

        # 8kHz mono -> resampled to 16kHz
        wav8 = _write_wav(tmp_path / "a8.wav", _make_sine_f32(0.5, sr=8000), sample_rate=8000, channels=1)
        chunks8 = list(stream_pcm_16k_mono(wav8, chunk_samples=512))
        total8 = sum(len(c) for c in chunks8)
        assert abs(total8 - 8000) <= 1024

        # 44.1kHz stereo -> downmixed + resampled to 16kHz
        wav44 = _write_wav(tmp_path / "a44.wav", _make_sine_f32(0.5, sr=44100), sample_rate=44100, channels=2)
        chunks44 = list(stream_pcm_16k_mono(wav44, chunk_samples=512))
        total44 = sum(len(c) for c in chunks44)
        assert abs(total44 - 8000) <= 1024

        # Linear resampler sanity
        resamp = resample_linear_f32(np.ones(800, dtype=np.float32), 8000, 16000)
        assert len(resamp) == 1600

        # Path traversal rejected
        outside = tmp_path.parent / "outside.wav"
        outside.write_bytes(b"RIFF")
        with pytest.raises(AsrError) as exc_pt:
            validate_media_path(outside, allowed_root=tmp_path)
        assert exc_pt.value.code is AsrErrorCode.PATH_TRAVERSAL

        # Leading-dash filename rejected (ffmpeg flag injection prevention)
        with pytest.raises(AsrError) as exc_dash:
            validate_media_path("-evil.wav", allowed_root=tmp_path)
        assert exc_dash.value.code is AsrErrorCode.PATH_TRAVERSAL

    @pytest.mark.asyncio
    async def test_transcription_service_dedup_progress_cancel_and_tenant_isolation(self, tmp_path: Path) -> None:
        wav_path = _write_wav(
            tmp_path / "speech.wav",
            np.concatenate([np.zeros(4000, dtype=np.float32), _make_sine_f32(0.6, amp=0.3)]),
            sample_rate=16000,
        )
        provider = _StubProvider(text="テスト発話")
        cfg = AsrConfig(model_cache_dir=tmp_path, vad_min_speech_ms=100, vad_min_silence_ms=100, vad_speech_pad_ms=32)
        reg = AsrProviderRegistry()
        reg.register(provider)
        scheduler = AsrInferenceScheduler(provider, config=cfg)
        service = TranscriptionService(
            config=cfg,
            registry=reg,
            scheduler=scheduler,
            vad_backend=EnergyVad(energy_threshold=0.02),
            allowed_media_root=tmp_path,
        )

        progress_events: list[TranscriptionProgress] = []
        res1 = await service.transcribe(
            TranscriptionRequest(audio_path=wav_path, language="ja"),
            tenant_id="tenant-a",
            user_id="user-1",
            progress_callback=progress_events.append,
            job_id="job-1",
        )
        assert res1.text == "テスト発話"
        assert res1.untrusted_data is True
        assert any(p.state is AsrJobState.COMPLETED for p in progress_events)
        calls_after_first = provider.transcribe_calls
        assert calls_after_first >= 1

        # Deduplication cache hit on identical second call
        res2 = await service.transcribe(
            TranscriptionRequest(audio_path=wav_path, language="ja"),
            tenant_id="tenant-a",
            user_id="user-1",
            job_id="job-2",
        )
        assert res2.text == res1.text
        assert provider.transcribe_calls == calls_after_first

        # Tenant/user isolation on get_job / cancel_job
        assert service.get_job("job-1", "tenant-a", "user-1") is not None
        assert service.get_job("job-1", "tenant-b", "user-1") is None
        assert service.get_job("job-1", "tenant-a", "user-2") is None
        assert service.cancel_job("job-1", "tenant-b", "user-1") is False

        # Cancellation mid-stream / pre-cancelled token
        tok = CancellationToken()
        tok.cancel("stop now")
        with pytest.raises(AsrError) as exc_c:
            await service.transcribe(
                TranscriptionRequest(audio_path=wav_path, language="ja"),
                tenant_id="tenant-a",
                user_id="user-1",
                cancel_token=tok,
                job_id="job-cancelled",
            )
        assert exc_c.value.code is AsrErrorCode.CANCELLED

        await service.shutdown()

    @pytest.mark.skipif(
        shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
        reason="ffmpeg/ffprobe not installed in CI runner",
    )
    @pytest.mark.asyncio
    async def test_video_transcription_silent_and_audio_mp4(self, tmp_path: Path) -> None:
        silent_mp4 = tmp_path / "silent.mp4"
        audio_mp4 = tmp_path / "with_audio.mp4"

        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=64x64:d=1",
                "-c:v",
                "mpeg4",
                str(silent_mp4),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=blue:s=64x64:d=1",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=1",
                "-c:v",
                "mpeg4",
                "-c:a",
                "aac",
                "-shortest",
                str(audio_mp4),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        provider = _StubProvider(text="動画の音声")
        cfg = AsrConfig(model_cache_dir=tmp_path, vad_min_speech_ms=100, vad_min_silence_ms=100, vad_speech_pad_ms=32)
        reg = AsrProviderRegistry()
        reg.register(provider)
        scheduler = AsrInferenceScheduler(provider, config=cfg)
        tx_svc = TranscriptionService(
            config=cfg,
            registry=reg,
            scheduler=scheduler,
            vad_backend=EnergyVad(energy_threshold=0.01),
            allowed_media_root=tmp_path,
        )
        vid_svc = VideoTranscriptionService(tx_svc, allowed_media_root=tmp_path)

        # Silent MP4 returns has_audio_track=False gracefully
        res_silent = await vid_svc.transcribe_video(silent_mp4, tenant_id="t1", user_id="u1")
        assert res_silent.has_audio_track is False
        assert res_silent.transcription is None
        assert res_silent.untrusted_data is True

        # MP4 with audio extracts speech and aligns FrameAnnotation by timestamp overlap
        annotations = [
            FrameAnnotation(timestamp_ms=300, description="Slide 1 visible"),
            FrameAnnotation(timestamp_ms=99999, description="Far future frame"),
        ]
        res_audio = await vid_svc.transcribe_video(
            audio_mp4,
            tenant_id="t1",
            user_id="u1",
            frame_annotations=annotations,
        )
        assert res_audio.has_audio_track is True
        assert res_audio.transcription is not None
        assert res_audio.transcription.text == "動画の音声"
        assert len(res_audio.annotated_segments) >= 1
        aligned_descs = [ann.description for seg in res_audio.annotated_segments for ann in seg.frame_annotations]
        assert "Slide 1 visible" in aligned_descs
        assert "Far future frame" not in aligned_descs

        await tx_svc.shutdown()


# ---------------------------------------------------------------------------
# 5. Realtime, Agent Bridge & Worker (Wave 5 & 7)
# ---------------------------------------------------------------------------


class TestRealtimeAgentBridgeAndWorker:
    @pytest.mark.asyncio
    async def test_realtime_session_utterance_final_backpressure_epoch_isolation_and_finish(
        self, tmp_path: Path
    ) -> None:
        provider = _StubProvider(text="リアルタイム発話")
        cfg = AsrConfig(model_cache_dir=tmp_path, vad_min_speech_ms=96, vad_min_silence_ms=128, vad_speech_pad_ms=32)
        scheduler = AsrInferenceScheduler(provider, config=cfg)
        mgr = RealtimeAsrSessionManager(scheduler, config=cfg)

        sess_a, started_a = mgr.create_session(
            tenant_id="t1",
            user_id="u1",
            vad_backend=EnergyVad(energy_threshold=0.02),
            max_buffer_seconds=1.0,
        )
        assert started_a.event_kind is RealtimeEventKind.SESSION_STARTED

        # Tenant/user/session isolation: wrong tenant/user cannot look up or close sess_a
        assert mgr.get_session("t1", "u1", sess_a.session_id) is sess_a
        assert mgr.get_session("t2", "u1", sess_a.session_id) is None
        assert mgr.get_session("t1", "u2", sess_a.session_id) is None
        assert mgr.close_session("t2", "u1", sess_a.session_id) is None

        # Push speech + trailing silence -> emits utterance_final
        speech = _make_sine_f32(0.35, amp=0.3)
        silence = np.zeros(4096, dtype=np.float32)
        events: list[Any] = []
        events.extend(await sess_a.push_audio(speech))
        events.extend(await sess_a.push_audio(silence))

        finals = [e for e in events if e.event_kind is RealtimeEventKind.UTTERANCE_FINAL]
        assert len(finals) >= 1
        assert all(e.mode == "utterance_final" for e in finals)
        assert finals[0].segment is not None
        assert finals[0].segment.text == "リアルタイム発話"

        # Bounded buffer triggers BACKPRESSURE on oversized single frame
        huge = _make_sine_f32(2.0, amp=0.2)
        bp_events = await sess_a.push_audio(huge)
        assert any(e.event_kind is RealtimeEventKind.BACKPRESSURE for e in bp_events)

        # finish() flushes residual speech
        sess_b, _ = mgr.create_session(
            tenant_id="t1",
            user_id="u2",
            vad_backend=EnergyVad(energy_threshold=0.02),
        )
        await sess_b.push_audio(_make_sine_f32(0.25, amp=0.3))
        finish_events = await sess_b.finish()
        assert any(e.event_kind is RealtimeEventKind.UTTERANCE_FINAL for e in finish_events)

        # Epoch bump discards stale results from slow inference
        slow_provider = _StubProvider(text="古い結果", delay_seconds=0.06)
        slow_sched = AsrInferenceScheduler(slow_provider, config=cfg)
        slow_mgr = RealtimeAsrSessionManager(slow_sched, config=cfg)
        sess_c, _ = slow_mgr.create_session(
            tenant_id="t1",
            user_id="u1",
            vad_backend=EnergyVad(energy_threshold=0.02),
        )
        await sess_c.push_audio(_make_sine_f32(0.25, amp=0.3))
        finish_task = asyncio.create_task(sess_c.finish())
        await asyncio.sleep(0.01)
        prev_epoch = sess_c.epoch
        new_epoch = sess_c.reset_epoch()
        assert new_epoch == prev_epoch + 1
        stale_events = await finish_task
        assert not any(e.event_kind is RealtimeEventKind.UTTERANCE_FINAL for e in stale_events)

        mgr.close_all()
        slow_mgr.close_all()
        await scheduler.shutdown()
        await slow_sched.shutdown()

    def test_agent_bridge_formatting_querying_and_memory_chunks(self) -> None:
        result = TranscriptionResult(
            text="議事録の開始です。予算は来週確定します。",
            language="ja",
            provider_id="kanaria",
            provider_kind=AsrProviderKind.LOCAL,
            model_id="kanaria-v1.0-int8",
            duration_seconds=75.0,
            processing_seconds=1.2,
            decoding_mode=AsrDecodingMode.GREEDY,
            segments=(
                TranscriptionSegment(text="議事録の開始です。", start_seconds=0.0, end_seconds=5.0),
                TranscriptionSegment(text="予算は来週確定します。", start_seconds=62.0, end_seconds=70.0),
            ),
            untrusted_data=True,
        )

        payload = format_transcript_for_agent(result)
        assert payload["untrustedData"] is True
        assert "[00:00-00:05]" in payload["summaryText"]
        assert "[01:02-01:10]" in payload["summaryText"]

        # Query by time range and keyword
        q_time = query_transcript_segments(result, start_ms=60000, end_ms=72000)
        assert len(q_time) == 1
        assert q_time[0]["text"] == "予算は来週確定します。"
        assert q_time[0]["untrustedData"] is True

        q_kw = query_transcript_segments(result, query="議事録")
        assert len(q_kw) == 1
        assert q_kw[0]["citation"] == "[00:00-00:05]"

        # Memory chunks tag tenant_id and untrusted_data=True
        chunks = to_memory_chunks(result, tenant_id="tenant-xyz", artifact_id="art-42")
        assert len(chunks) >= 1
        for chunk in chunks:
            assert chunk["tenant_id"] == "tenant-xyz"
            assert chunk["artifact_id"] == "art-42"
            assert chunk["untrusted_data"] is True

    def test_worker_runtime_healthz_readyz_and_metrics(self, tmp_path: Path) -> None:
        cfg = AsrConfig(model_cache_dir=tmp_path, offline_mode=True)
        runtime = AsrWorkerRuntime(config=cfg, host="127.0.0.1", port=0, enabled=True)
        server = runtime.build_server()
        host, port = runtime.server_address
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()

        try:
            with urllib.request.urlopen(f"http://{host}:{port}/healthz", timeout=3) as resp:
                assert resp.status == 200
                assert json.loads(resp.read()) == {"status": "ok"}

            with urllib.request.urlopen(f"http://{host}:{port}/readyz", timeout=3) as resp:
                assert resp.status == 200
                ready_body = json.loads(resp.read())
                assert ready_body["status"] == "model_not_downloaded"
                assert ready_body["model_installed"] is False

            with urllib.request.urlopen(f"http://{host}:{port}/metrics", timeout=3) as resp:
                assert resp.status == 200
                metrics_body = json.loads(resp.read())
                assert isinstance(metrics_body["jobs_submitted"], int)
                assert isinstance(metrics_body["rss_mb"], (int, float))
                # Ensure zero PII/transcript keys
                for forbidden in ("text", "transcript", "audio", "user_id", "tenant_id"):
                    assert forbidden not in metrics_body
        finally:
            runtime.stop()
            thread.join(timeout=2)

        # Disabled worker reports status="disabled"
        disabled_rt = AsrWorkerRuntime(config=cfg, host="127.0.0.1", port=0, enabled=False)
        assert disabled_rt.readyz_payload()["status"] == "disabled"
        disabled_rt.stop()


# ---------------------------------------------------------------------------
# 6. FastAPI Routes (Wave 5 & 6)
# ---------------------------------------------------------------------------


class TestFastApiAsrRoutes:
    def test_asr_http_and_websocket_routes(self, tmp_path: Path) -> None:
        current_scope = _StubScope(tenant_id="tenant-a", user_id="user-1", is_operator=True)

        def _scope_dep() -> _StubScope:
            return current_scope

        cfg = AsrConfig(model_cache_dir=tmp_path, vad_min_speech_ms=96, vad_min_silence_ms=128, vad_speech_pad_ms=32)
        provider = _StubProvider(provider_id="kanaria", text="API文字起こし結果")
        reg = AsrProviderRegistry()
        reg.register(provider)
        scheduler = AsrInferenceScheduler(provider, config=cfg)
        container = AsrRuntimeContainer(
            config=cfg,
            enabled=True,
            registry=reg,
            scheduler=scheduler,
            vad_backend_factory=lambda: EnergyVad(energy_threshold=0.02),
        )

        app = FastAPI()
        app.include_router(build_asr_router(_scope_dep, container=container))

        with TestClient(app) as client:
            # GET /v1/asr/capabilities
            r_cap = client.get("/v1/asr/capabilities")
            assert r_cap.status_code == 200
            cap_json = r_cap.json()
            assert cap_json["enabled"] is True
            assert cap_json["defaultProvider"] == "kanaria"
            assert len(cap_json["providers"]) == 1

            # GET /v1/asr/health
            r_health = client.get("/v1/asr/health")
            assert r_health.status_code == 200
            assert r_health.json()["status"] in {"model_not_downloaded", "ready"}

            # GET /v1/asr/metrics
            r_met = client.get("/v1/asr/metrics")
            assert r_met.status_code == 200
            assert "jobs_submitted" in r_met.json()

            # GET & PATCH /v1/asr/config
            r_cfg = client.get("/v1/asr/config")
            assert r_cfg.status_code == 200
            assert r_cfg.json()["preset"] == "low_resource"

            r_patch = client.patch("/v1/asr/config", json={"decoding_mode": "beam_search", "beam_width": 3})
            assert r_patch.status_code == 200
            assert r_patch.json()["decoding_mode"] == "beam_search"
            assert r_patch.json()["beam_width"] == 3

            # GET /v1/asr/models
            r_models = client.get("/v1/asr/models")
            assert r_models.status_code == 200
            assert "kanaria-v1.0-int8" in r_models.json()["models"]

            # POST /v1/asr/transcriptions (WAV upload) + tenant isolation on GET /v1/asr/transcriptions/{job_id}
            wav_path = _write_wav(
                tmp_path / "upload.wav",
                np.concatenate([np.zeros(4000, dtype=np.float32), _make_sine_f32(0.5, amp=0.3)]),
                sample_rate=16000,
            )
            with wav_path.open("rb") as fh:
                r_tx = client.post(
                    "/v1/asr/transcriptions",
                    files={"file": ("upload.wav", fh, "audio/wav")},
                    data={"language": "ja"},
                )
            assert r_tx.status_code == 200
            tx_json = r_tx.json()
            assert tx_json["text"] == "API文字起こし結果"
            assert tx_json["untrustedData"] is True
            job_id = tx_json["jobId"]

            # Owner can retrieve job
            r_job_ok = client.get(f"/v1/asr/transcriptions/{job_id}")
            assert r_job_ok.status_code == 200
            assert r_job_ok.json()["jobId"] == job_id

            # Different tenant gets 404
            current_scope.tenant_id = "tenant-other"
            r_job_denied = client.get(f"/v1/asr/transcriptions/{job_id}")
            assert r_job_denied.status_code == 404
            current_scope.tenant_id = "tenant-a"

            # Mint short-lived WS ticket & connect to WS /v1/asr/realtime
            r_ticket = client.post("/v1/asr/realtime/ticket")
            assert r_ticket.status_code == 200
            ticket_token = r_ticket.json()["ticket"]
            assert isinstance(ticket_token, str) and len(ticket_token) >= 16

            with client.websocket_connect(
                "/v1/asr/realtime?language=ja",
                headers={"x-asr-ticket": ticket_token},
            ) as ws:
                started = ws.receive_json()
                assert started["eventKind"] == "session_started"

                pcm_speech = (_make_sine_f32(0.35, amp=0.3) * 32767.0).astype("<i2").tobytes()
                ws.send_bytes(pcm_speech)
                ws.send_text(json.dumps({"type": "finish"}))

                collected: list[dict[str, Any]] = []
                for _ in range(10):
                    evt = ws.receive_json()
                    collected.append(evt)
                    if evt.get("eventKind") == "utterance_final":
                        break
                assert any(e.get("eventKind") == "utterance_final" for e in collected)
                ws.send_text(json.dumps({"type": "close"}))


# ---------------------------------------------------------------------------
# 6b. Review C Security & Reliability Regressions (Wave 9)
# ---------------------------------------------------------------------------


class TestReviewCSecurityAndReliabilityRegressions:
    def _build_api_client(
        self,
        tmp_path: Path,
        *,
        scope: _StubScope,
        cfg: AsrConfig | None = None,
        operator_auth: Any = None,
    ) -> tuple[FastAPI, AsrRuntimeContainer, _StubProvider]:
        eff_cfg = cfg or AsrConfig(
            model_cache_dir=tmp_path,
            vad_min_speech_ms=96,
            vad_min_silence_ms=128,
            vad_speech_pad_ms=32,
        )
        provider = _StubProvider(provider_id="kanaria", text="セキュア文字起こし")
        reg = AsrProviderRegistry()
        reg.register(provider)
        scheduler = AsrInferenceScheduler(provider, config=eff_cfg)
        container = AsrRuntimeContainer(
            config=eff_cfg,
            enabled=True,
            registry=reg,
            scheduler=scheduler,
            vad_backend_factory=lambda: EnergyVad(energy_threshold=0.02),
        )
        app = FastAPI()
        app.include_router(build_asr_router(lambda: scope, container=container, operator_auth=operator_auth))
        return app, container, provider

    def test_ws_rejects_unauthenticated_query_params_cross_origin_and_replay(self, tmp_path: Path) -> None:
        from starlette.websockets import WebSocketDisconnect

        scope = _StubScope(tenant_id="tenant-a", user_id="user-1", is_operator=False)
        app, _container, _provider = self._build_api_client(tmp_path, scope=scope)

        with TestClient(app) as client:
            # 1. Missing ticket rejected before accept
            with pytest.raises(WebSocketDisconnect) as exc_unauth:
                with client.websocket_connect("/v1/asr/realtime?language=ja"):
                    pass
            assert exc_unauth.value.code == 1008

            # Mint valid ticket
            r_ticket = client.post("/v1/asr/realtime/ticket")
            assert r_ticket.status_code == 200
            ticket = r_ticket.json()["ticket"]

            # 2. Forbidden query params rejected even with valid ticket header
            for bad_qs in (
                "tenant_id=tenant-a&language=ja",
                "user_id=user-1&language=ja",
                f"ticket={ticket}&language=ja",
            ):
                with pytest.raises(WebSocketDisconnect) as exc_qs:
                    with client.websocket_connect(
                        f"/v1/asr/realtime?{bad_qs}",
                        headers={"x-asr-ticket": ticket},
                    ):
                        pass
                assert exc_qs.value.code == 1008

            # 3. Cross-origin Origin header rejected
            with pytest.raises(WebSocketDisconnect) as exc_origin:
                with client.websocket_connect(
                    "/v1/asr/realtime?language=ja",
                    headers={"x-asr-ticket": ticket, "origin": "https://evil.example"},
                ):
                    pass
            assert exc_origin.value.code == 1008

            # 4. Valid same-origin connection succeeds and consumes ticket
            with client.websocket_connect(
                "/v1/asr/realtime?language=ja",
                headers={"x-asr-ticket": ticket, "origin": "http://testserver"},
            ) as ws:
                started = ws.receive_json()
                assert started["eventKind"] == "session_started"
                ws.send_text(json.dumps({"type": "close"}))

            # 5. Single-use ticket replay rejected
            with pytest.raises(WebSocketDisconnect) as exc_replay:
                with client.websocket_connect(
                    "/v1/asr/realtime?language=ja",
                    headers={"x-asr-ticket": ticket},
                ):
                    pass
            assert exc_replay.value.code == 1008

    def test_ws_accepts_subprotocol_ticket_and_rejects_oversized_frame(self, tmp_path: Path) -> None:
        from starlette.websockets import WebSocketDisconnect

        scope = _StubScope(tenant_id="tenant-a", user_id="user-1", is_operator=False)
        app, _container, _provider = self._build_api_client(tmp_path, scope=scope)

        with TestClient(app) as client:
            ticket = client.post("/v1/asr/realtime/ticket").json()["ticket"]
            with client.websocket_connect(
                "/v1/asr/realtime?language=ja",
                subprotocols=[f"asr-ticket.{ticket}"],
            ) as ws:
                started = ws.receive_json()
                assert started["eventKind"] == "session_started"
                ws.send_bytes(b"\x00" * (262_144 + 64))
                with pytest.raises(WebSocketDisconnect) as exc_big:
                    ws.receive_json()
                assert exc_big.value.code == 1009

    def test_operator_endpoints_fail_closed_403_and_accept_operator_token(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scope = _StubScope(tenant_id="tenant-a", user_id="user-1", is_operator=False)
        app, _container, _provider = self._build_api_client(tmp_path, scope=scope)

        with TestClient(app) as client:
            assert client.get("/v1/asr/metrics").status_code == 403
            assert client.patch("/v1/asr/config", json={"beam_width": 3}).status_code == 403
            assert client.post("/v1/asr/models/kanaria-v1.0-int8/download").status_code == 403
            assert client.delete("/v1/asr/models/kanaria-v1.0-int8").status_code == 403

            # Token header matching AIAGENT_ASR_OPERATOR_TOKEN grants access
            monkeypatch.setenv("AIAGENT_ASR_OPERATOR_TOKEN", "s3cr3t-op-token")
            assert client.get("/v1/asr/metrics", headers={"X-ASR-Operator-Token": "wrong"}).status_code == 403
            r_ok = client.get("/v1/asr/metrics", headers={"X-ASR-Operator-Token": "s3cr3t-op-token"})
            assert r_ok.status_code == 200

            # Role-based operator also succeeds
            scope.role = "admin"
            assert client.get("/v1/asr/metrics").status_code == 200

    def test_same_tenant_cross_user_dedup_isolation(self, tmp_path: Path) -> None:
        cfg = AsrConfig(model_cache_dir=tmp_path, vad_min_speech_ms=96, vad_min_silence_ms=128, vad_speech_pad_ms=32)
        provider = _StubProvider(provider_id="kanaria", text="ユーザー分離テスト")
        reg = AsrProviderRegistry()
        reg.register(provider)
        scheduler = AsrInferenceScheduler(provider, config=cfg)
        svc = TranscriptionService(
            registry=reg,
            scheduler=scheduler,
            config=cfg,
            vad_backend=EnergyVad(energy_threshold=0.02),
        )
        wav_path = _write_wav(
            tmp_path / "shared.wav",
            np.concatenate([np.zeros(4000, dtype=np.float32), _make_sine_f32(0.5, amp=0.3)]),
            sample_rate=16000,
        )

        async def _run() -> None:
            r1 = await svc.transcribe(
                TranscriptionRequest(audio_path=wav_path, language="ja"), tenant_id="t1", user_id="u1"
            )
            r2 = await svc.transcribe(
                TranscriptionRequest(audio_path=wav_path, language="ja"), tenant_id="t1", user_id="u2"
            )
            r1_again = await svc.transcribe(
                TranscriptionRequest(audio_path=wav_path, language="ja"), tenant_id="t1", user_id="u1"
            )
            assert r1.text == "ユーザー分離テスト"
            assert r2.text == "ユーザー分離テスト"
            assert r1_again.text == "ユーザー分離テスト"
            # User 1 and User 2 must not share dedup cache entries (2 calls, not 1)
            assert provider.transcribe_calls == 2
            await scheduler.shutdown()

        asyncio.run(_run())

    def test_atomic_config_patch_rollback_and_realtime_disable_propagation(self, tmp_path: Path) -> None:
        scope = _StubScope(tenant_id="tenant-a", user_id="user-1", is_operator=True)
        app, container, _provider = self._build_api_client(tmp_path, scope=scope)

        with TestClient(app) as client:
            orig_beam = container.config.beam_width
            # Valid beam_width paired with invalid vad_threshold must roll back atomically
            r_bad = client.patch("/v1/asr/config", json={"beam_width": 7, "vad_threshold": 2.5})
            assert r_bad.status_code == 400
            assert container.config.beam_width == orig_beam

            # Disabling ASR propagates to realtime_manager too
            r_off = client.patch("/v1/asr/config", json={"enabled": False})
            assert r_off.status_code == 200
            assert container.enabled is False
            assert container.realtime_manager._enabled is False  # noqa: SLF001

    def test_transcription_upload_validation_and_cross_tenant_cancel(self, tmp_path: Path) -> None:
        scope = _StubScope(tenant_id="tenant-a", user_id="user-1", is_operator=True)
        cfg = AsrConfig(
            model_cache_dir=tmp_path,
            max_input_bytes=1024,
            vad_min_speech_ms=96,
            vad_min_silence_ms=128,
            vad_speech_pad_ms=32,
        )
        app, _container, _provider = self._build_api_client(tmp_path, scope=scope, cfg=cfg)

        with TestClient(app) as client:
            # Empty upload -> 400
            r_empty = client.post("/v1/asr/transcriptions", files={"file": ("empty.wav", b"", "audio/wav")})
            assert r_empty.status_code == 400

            # Oversized upload -> 413
            r_big = client.post("/v1/asr/transcriptions", files={"file": ("big.wav", b"x" * 2048, "audio/wav")})
            assert r_big.status_code == 413

            # Cross-tenant cancel -> 404
            r_cancel = client.post("/v1/asr/transcriptions/nonexistent-job/cancel")
            assert r_cancel.status_code == 404

    def test_audio_bytes_extension_validation_and_duration_cap(self, tmp_path: Path) -> None:
        cfg = AsrConfig(
            model_cache_dir=tmp_path,
            max_audio_duration_seconds=1.0,
            vad_min_speech_ms=96,
            vad_min_silence_ms=128,
            vad_speech_pad_ms=32,
        )
        provider = _StubProvider(provider_id="kanaria", text="ok")
        reg = AsrProviderRegistry()
        reg.register(provider)
        scheduler = AsrInferenceScheduler(provider, config=cfg)
        svc = TranscriptionService(
            registry=reg,
            scheduler=scheduler,
            config=cfg,
            vad_backend=EnergyVad(energy_threshold=0.02),
        )

        wav_path = _write_wav(tmp_path / "long.wav", _make_sine_f32(2.0, amp=0.3), sample_rate=16000)
        wav_bytes = wav_path.read_bytes()

        async def _run() -> None:
            for bad_ext in ("../evil.wav", ".exe", "wav/bad"):
                with pytest.raises(AsrError) as exc_ext:
                    await svc.transcribe(
                        TranscriptionRequest(
                            audio_bytes=wav_bytes,
                            language="ja",
                            metadata={"extension": bad_ext},
                        )
                    )
                assert exc_ext.value.code is AsrErrorCode.UNSUPPORTED_FORMAT

            with pytest.raises(AsrError) as exc_dur:
                await svc.transcribe(
                    TranscriptionRequest(
                        audio_bytes=wav_bytes,
                        language="ja",
                        metadata={"extension": ".wav"},
                    )
                )
            assert exc_dur.value.code is AsrErrorCode.AUDIO_TOO_LONG
            await scheduler.shutdown()

        asyncio.run(_run())

    def test_agent_bridge_max_chars_enforced_on_segments_and_summary(self) -> None:
        segs = tuple(
            TranscriptionSegment(text=f"発話{i:02d} " + ("あ" * 30), start_seconds=float(i), end_seconds=float(i + 1))
            for i in range(10)
        )
        result = TranscriptionResult(
            text=" ".join(s.text for s in segs),
            language="ja",
            provider_id="kanaria",
            provider_kind=AsrProviderKind.LOCAL,
            model_id="kanaria-v1.0-int8",
            duration_seconds=10.0,
            processing_seconds=0.1,
            decoding_mode=AsrDecodingMode.GREEDY,
            segments=segs,
            untrusted_data=True,
        )
        payload = format_transcript_for_agent(result, max_chars=120)
        assert payload["truncated"] is True
        assert len(payload["summaryText"]) <= 120
        assert len(payload["segments"]) < len(segs)
        reconstructed = "\n".join(f"[{s['citation']}] {s['text']}" for s in payload["segments"])
        assert len(reconstructed) <= 120

    def test_model_manager_rejects_non_443_port(self) -> None:
        def _fake_resolver(_host: str, port: int, **_kwargs: Any) -> list[Any]:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        assert validate_download_url("https://huggingface.co/model.onnx", resolver=_fake_resolver)
        assert validate_download_url("https://huggingface.co:443/model.onnx", resolver=_fake_resolver)
        with pytest.raises(AsrError) as exc_info:
            validate_download_url("https://huggingface.co:8443/model.onnx", resolver=_fake_resolver)
        assert exc_info.value.code is AsrErrorCode.SSRF_BLOCKED

    def test_vad_segmenter_nan_rejection_non_512_buffering_and_small_max_utterance(self) -> None:
        seg = VadSegmenter(
            EnergyVad(energy_threshold=0.05),
            min_speech_ms=64,
            min_silence_ms=96,
            speech_pad_ms=32,
            max_utterance_ms=500,
        )
        # NaN samples rejected
        bad = np.zeros(512, dtype=np.float32)
        bad[10] = float("nan")
        with pytest.raises(AsrError) as exc_nan:
            seg.process_chunk(bad)
        assert exc_nan.value.code is AsrErrorCode.INVALID_AUDIO

        # Non-512-sample chunks buffered cleanly without dropping samples
        speech = _make_sine_f32(1.2, amp=0.35)
        emitted = []
        for idx in range(0, len(speech), 300):
            emitted.extend(seg.process_chunk(speech[idx : idx + 300]))
        emitted.extend(seg.flush())
        assert len(emitted) >= 2
        # Small max_utterance_ms should not thrash into dozens of tiny fragments
        assert len(emitted) <= 6

    def test_scheduler_immediate_queued_cancel_and_timeout_not_double_counted(self, tmp_path: Path) -> None:
        cfg = AsrConfig(model_cache_dir=tmp_path)
        provider = _StubProvider(provider_id="kanaria", text="slow", delay_seconds=0.35)
        scheduler = AsrInferenceScheduler(provider, config=cfg)

        async def _run() -> None:
            try:
                # 1. Queued job cancelled while worker is busy wakes immediately
                blocker = asyncio.create_task(
                    scheduler.submit(
                        TranscriptionRequest(
                            audio_samples=_make_sine_f32(0.1),
                            sample_rate=16000,
                            priority=AsrJobPriority.BATCH,
                        ),
                    )
                )
                await asyncio.sleep(0.03)
                tok = CancellationToken()
                queued = asyncio.create_task(
                    scheduler.submit(
                        TranscriptionRequest(
                            audio_samples=_make_sine_f32(0.1),
                            sample_rate=16000,
                            priority=AsrJobPriority.BATCH,
                            cancellation_token=tok,
                        ),
                    )
                )
                await asyncio.sleep(0.02)
                t0 = time.monotonic()
                tok.cancel("immediate")
                with pytest.raises(AsrError) as exc_cancel:
                    await queued
                elapsed = time.monotonic() - t0
                assert exc_cancel.value.code is AsrErrorCode.CANCELLED
                assert elapsed < 0.25
                await blocker

                # 2. Timeout must NOT double-count jobs_cancelled
                before_cancelled = scheduler.metrics.snapshot()["jobs_cancelled"]
                before_timed_out = scheduler.metrics.snapshot()["jobs_timed_out"]
                with pytest.raises(AsrError) as exc_timeout:
                    await scheduler.submit(
                        TranscriptionRequest(
                            audio_samples=_make_sine_f32(0.1),
                            sample_rate=16000,
                            priority=AsrJobPriority.INTERACTIVE,
                            timeout_seconds=0.05,
                        ),
                    )
                assert exc_timeout.value.code is AsrErrorCode.TIMEOUT
                snap = scheduler.metrics.snapshot()
                assert snap["jobs_timed_out"] == before_timed_out + 1
                assert snap["jobs_cancelled"] == before_cancelled
            finally:
                await scheduler.shutdown()

        asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. Opt-in Real Model Tests (Wave 10 CI separation)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    os.getenv("AIAGENT_ASR_REAL_MODEL_TESTS") != "1",
    reason="Set AIAGENT_ASR_REAL_MODEL_TESTS=1 to run real Kanaria ONNX model tests",
)
class TestRealKanariaOnnxModels:
    def test_real_kanaria_int8_loads_and_transcribes(self) -> None:
        cache_dir = Path(os.environ.get("AIAGENT_ASR_MODEL_CACHE_DIR", str(AsrConfig().model_cache_dir)))
        cfg = AsrConfig(model_cache_dir=cache_dir, offline_mode=True)
        provider = KanariaAsrProvider(config=cfg)
        provider.load()
        try:
            assert provider.is_loaded() is True
            audio = _make_sine_f32(1.0, amp=0.1)
            result = provider.transcribe(TranscriptionRequest(audio_samples=audio, sample_rate=16000, language="ja"))
            assert result.provider_id == "kanaria"
            assert result.untrusted_data is True
            assert isinstance(result.text, str)
        finally:
            provider.unload()
            assert provider.is_loaded() is False

    def test_real_silero_vad_v63_scores_audio(self) -> None:
        cache_dir = Path(os.environ.get("AIAGENT_ASR_MODEL_CACHE_DIR", str(AsrConfig().model_cache_dir)))
        cfg = AsrConfig(model_cache_dir=cache_dir, offline_mode=True)
        mgr = AsrModelManager(cache_dir, offline_mode=True)
        vad = SileroVadOnnx(model_manager=mgr, config=cfg)
        vad.load()
        try:
            assert vad.is_loaded() is True
            prob = vad.speech_probability(np.zeros(512, dtype=np.float32))
            assert 0.0 <= prob <= 1.0
        finally:
            vad.unload()
