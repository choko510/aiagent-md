"""Pure ONNX Runtime Silero VAD v6.3, energy fallback VAD, and streaming segmenter (Wave 4).

IMPORTANT:
    ``onnxruntime`` is NEVER imported at module top level. It is imported lazily
    inside ``_import_onnxruntime()`` only when ``SileroVadOnnx.load()`` is invoked.
"""

from __future__ import annotations

import ctypes
import gc
import math
import sys
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import numpy as np
from numpy.typing import NDArray

from aiagent_multimodal.asr.config import AsrConfig
from aiagent_multimodal.asr.contracts import AsrError, AsrErrorCode
from aiagent_multimodal.asr.model_manager import AsrModelManager

VAD_SAMPLE_RATE_HZ: int = 16000
VAD_CHUNK_SAMPLES: int = 512
_SILERO_CONTEXT_SAMPLES: int = 64
_SILERO_MODEL_ID: str = "silero-vad-v6.3"
_HARD_MAX_UTTERANCE_MS: int = 55000
_FORCED_SPLIT_OVERLAP_MS: int = 320
_SILENCE_PEAK_THRESHOLD: float = 1e-6


def _import_onnxruntime() -> Any:
    """Lazily import ``onnxruntime``; raise ``DEPENDENCY_MISSING`` if unavailable."""
    try:
        import onnxruntime as ort
    except ImportError as exc:
        raise AsrError(
            AsrErrorCode.DEPENDENCY_MISSING,
            "onnxruntime is required for Silero VAD inference. Install with `aiagent-multimodal[asr]`.",
        ) from exc
    return ort


@runtime_checkable
class VadBackend(Protocol):
    """Protocol for frame-level voice activity detection backends."""

    def reset_state(self) -> None: ...

    def speech_probability(self, chunk_512_f32: NDArray[np.float32]) -> float: ...


class SileroVadOnnx:
    """Pure ONNX Runtime + NumPy Silero VAD v6.3 backend (zero PyTorch)."""

    def __init__(
        self,
        model_manager: AsrModelManager | None = None,
        *,
        model_path: str | Path | None = None,
        config: AsrConfig | None = None,
    ) -> None:
        self._config = config if config is not None else AsrConfig()
        self._model_manager = (
            model_manager
            if model_manager is not None
            else AsrModelManager(
                self._config.model_cache_dir,
                offline_mode=self._config.offline_mode,
            )
        )
        self._explicit_model_path: Path | None = Path(model_path) if model_path is not None else None

        self._lock = threading.RLock()
        self._session: Any | None = None
        self._managed_ref: bool = False
        self._in_input: str = "input"
        self._in_state: str = "state"
        self._in_sr: str = "sr"
        self._out_prob: str = "output"
        self._out_state: str = "stateN"

        self._state: NDArray[np.float32] = np.zeros((2, 1, 128), dtype=np.float32)
        self._context: NDArray[np.float32] = np.zeros((_SILERO_CONTEXT_SAMPLES,), dtype=np.float32)
        self._sr: NDArray[np.int64] = np.array(VAD_SAMPLE_RATE_HZ, dtype=np.int64)

    def is_loaded(self) -> bool:
        """Return True if the ONNX Runtime VAD session is currently loaded."""
        with self._lock:
            return self._session is not None

    def reset_state(self) -> None:
        """Reset recurrent LSTM state and 64-sample rolling context."""
        with self._lock:
            self._state = np.zeros((2, 1, 128), dtype=np.float32)
            self._context = np.zeros((_SILERO_CONTEXT_SAMPLES,), dtype=np.float32)

    def load(self) -> None:
        """Ensure Silero VAD v6.3 ONNX artifact exists and initialize ORT session."""
        with self._lock:
            if self._session is not None:
                return

            ort = _import_onnxruntime()
            acquired_ref = False
            if self._explicit_model_path is not None:
                onnx_path = self._explicit_model_path
                if not onnx_path.is_file():
                    raise AsrError(
                        AsrErrorCode.MODEL_NOT_FOUND,
                        f"Silero VAD ONNX file not found: '{onnx_path}'.",
                    )
            else:
                model_dir = self._model_manager.acquire_model(_SILERO_MODEL_ID)
                acquired_ref = True
                onnx_path = model_dir / "silero_vad.onnx"

            try:
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 1
                opts.inter_op_num_threads = 1
                opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
                opts.enable_cpu_mem_arena = False
                opts.enable_mem_pattern = False

                try:
                    session = ort.InferenceSession(
                        str(onnx_path),
                        sess_options=opts,
                        providers=["CPUExecutionProvider"],
                    )
                except MemoryError as exc:
                    raise AsrError(
                        AsrErrorCode.OUT_OF_MEMORY,
                        f"Out of memory loading Silero VAD ONNX session: {exc}",
                    ) from exc
                except Exception as exc:
                    raise AsrError(
                        AsrErrorCode.INFERENCE_FAILED,
                        f"Failed to initialize Silero VAD ONNX session: {exc}",
                    ) from exc

                input_names = [str(i.name) for i in session.get_inputs()]
                output_names = [str(o.name) for o in session.get_outputs()]
                required_inputs = {"input", "state", "sr"}
                required_outputs = {"output", "stateN"}
                if not required_inputs.issubset(set(input_names)) or not required_outputs.issubset(set(output_names)):
                    raise AsrError(
                        AsrErrorCode.MODEL_CORRUPT,
                        (f"Silero VAD v6.3 ONNX tensor name mismatch: inputs={input_names}, outputs={output_names}."),
                    )

                self._in_input = "input"
                self._in_state = "state"
                self._in_sr = "sr"
                self._out_prob = "output"
                self._out_state = "stateN"
                self._session = session
                self._managed_ref = acquired_ref
                self.reset_state()
            except Exception:
                if acquired_ref:
                    self._model_manager.release_model(_SILERO_MODEL_ID)
                raise

    def unload(self) -> None:
        """Release ONNX Runtime session, decrement model refcount, and reset state."""
        with self._lock:
            if self._session is None:
                return
            self._session = None
            if self._managed_ref:
                self._model_manager.release_model(_SILERO_MODEL_ID)
                self._managed_ref = False
            self.reset_state()
            gc.collect()
            if sys.platform.startswith("linux"):
                try:
                    ctypes.CDLL("libc.so.6").malloc_trim(0)
                except Exception:
                    pass

    def speech_probability(self, chunk_512_f32: NDArray[np.float32]) -> float:
        """Compute speech probability in ``[0.0, 1.0]`` for a 512-sample 16 kHz chunk."""
        arr = np.ascontiguousarray(np.asarray(chunk_512_f32, dtype=np.float32))
        if arr.ndim != 1:
            raise AsrError(
                AsrErrorCode.INVALID_AUDIO,
                f"Silero VAD expects 1-D float32 audio chunk, got shape {arr.shape}.",
            )
        if arr.size > 0 and not bool(np.all(np.isfinite(arr))):
            raise AsrError(
                AsrErrorCode.INVALID_AUDIO,
                "Silero VAD audio chunk contains non-finite (NaN/Inf) values.",
            )
        if arr.shape[0] > VAD_CHUNK_SAMPLES:
            raise AsrError(
                AsrErrorCode.INVALID_AUDIO,
                f"Silero VAD expects <= {VAD_CHUNK_SAMPLES} samples per chunk, got {arr.shape[0]}.",
            )
        if arr.shape[0] < VAD_CHUNK_SAMPLES:
            padded = np.zeros((VAD_CHUNK_SAMPLES,), dtype=np.float32)
            padded[: arr.shape[0]] = arr
            arr = padded

        with self._lock:
            if self._session is None:
                self.load()
            session = self._session
            if session is None:
                raise AsrError(AsrErrorCode.PROVIDER_UNAVAILABLE, "Silero VAD session is not loaded.")

            x = np.concatenate((self._context, arr), axis=0).reshape(1, _SILERO_CONTEXT_SAMPLES + VAD_CHUNK_SAMPLES)
            x = np.ascontiguousarray(x, dtype=np.float32)
            next_context = arr[-_SILERO_CONTEXT_SAMPLES:].copy()

            try:
                out_prob, out_state = session.run(
                    [self._out_prob, self._out_state],
                    {
                        self._in_input: x,
                        self._in_state: self._state,
                        self._in_sr: self._sr,
                    },
                )
            except MemoryError as exc:
                raise AsrError(
                    AsrErrorCode.OUT_OF_MEMORY,
                    f"Out of memory during Silero VAD inference: {exc}",
                ) from exc
            except Exception as exc:
                raise AsrError(
                    AsrErrorCode.INFERENCE_FAILED,
                    f"Silero VAD inference failed: {exc}",
                ) from exc

            out_state_arr = np.ascontiguousarray(np.asarray(out_state, dtype=np.float32))
            if out_state_arr.shape != (2, 1, 128) or not bool(np.all(np.isfinite(out_state_arr))):
                raise AsrError(
                    AsrErrorCode.INFERENCE_FAILED,
                    f"Silero VAD returned invalid state tensor shape={out_state_arr.shape}.",
                )
            prob = float(np.asarray(out_prob, dtype=np.float32).reshape(-1)[0])
            if not math.isfinite(prob):
                raise AsrError(
                    AsrErrorCode.INFERENCE_FAILED,
                    "Silero VAD returned non-finite speech probability.",
                )

            self._context = next_context
            self._state = out_state_arr
            return float(max(0.0, min(1.0, prob)))


class EnergyVad:
    """Lightweight RMS energy VAD requiring zero external model files."""

    def __init__(self, *, energy_threshold: float = 0.015, scale: float = 0.005) -> None:
        if energy_threshold <= 0.0:
            raise ValueError("energy_threshold must be > 0.0")
        if scale <= 0.0:
            raise ValueError("scale must be > 0.0")
        self._energy_threshold = float(energy_threshold)
        self._scale = float(scale)

    def reset_state(self) -> None:
        """Reset state (no-op for stateless energy VAD)."""

    def speech_probability(self, chunk_512_f32: NDArray[np.float32]) -> float:
        """Return a smooth ``[0.0, 1.0]`` speech probability estimate from chunk RMS energy."""
        arr = np.asarray(chunk_512_f32, dtype=np.float32).reshape(-1)
        if arr.size == 0:
            return 0.0
        if not bool(np.all(np.isfinite(arr))):
            raise AsrError(
                AsrErrorCode.INVALID_AUDIO,
                "Energy VAD audio chunk contains non-finite (NaN/Inf) values.",
            )
        rms = float(np.sqrt(np.mean(np.square(arr, dtype=np.float64))))
        if rms < _SILENCE_PEAK_THRESHOLD:
            return 0.0
        z = (rms - self._energy_threshold) / self._scale
        z = max(-40.0, min(40.0, z))
        return 1.0 / (1.0 + math.exp(-z))


@dataclass(frozen=True)
class VadUtterance:
    """A single speech utterance segmented by ``VadSegmenter`` with exact sample offsets."""

    start_sample: int
    end_sample: int
    start_ms: int
    end_ms: int
    pcm_f32: NDArray[np.float32]
    forced_split: bool = False


class VadSegmenter:
    """Streaming VAD state machine consuming 512-sample (32 ms) chunks at 16 kHz.

    Guarantees:
    - Exact sample-accurate ``start_sample`` / ``end_sample`` and millisecond timestamps.
    - Bounded pre-speech ring buffer (``speech_pad_ms``) so word onsets are never clipped.
    - Discards spurious bursts shorter than ``min_speech_ms`` and never emits pure silence.
    - Enforces hard ``max_utterance_ms`` (capped <= 55,000 ms under Kanaria's 60 s ceiling),
      splitting at the lowest-energy frame in the trailing window with ~320 ms overlap.
    """

    def __init__(
        self,
        backend: VadBackend,
        *,
        threshold: float = 0.5,
        min_speech_ms: int = 250,
        min_silence_ms: int = 400,
        speech_pad_ms: int = 150,
        max_utterance_ms: int = 25000,
        sample_rate_hz: int = VAD_SAMPLE_RATE_HZ,
    ) -> None:
        if not 0.0 <= threshold <= 1.0:
            raise ValueError("threshold must be within [0.0, 1.0]")
        if min_speech_ms <= 0:
            raise ValueError("min_speech_ms must be > 0")
        if min_silence_ms < 0:
            raise ValueError("min_silence_ms must be >= 0")
        if speech_pad_ms < 0:
            raise ValueError("speech_pad_ms must be >= 0")
        if sample_rate_hz <= 0:
            raise ValueError("sample_rate_hz must be > 0")

        capped_max_ms = min(int(max_utterance_ms), _HARD_MAX_UTTERANCE_MS)
        if capped_max_ms < min_speech_ms:
            raise ValueError("max_utterance_ms must be >= min_speech_ms")

        self._backend = backend
        self._threshold = float(threshold)
        self._sample_rate_hz = int(sample_rate_hz)
        self._min_speech_samples = max(1, round(min_speech_ms * self._sample_rate_hz / 1000.0))
        self._min_silence_samples = round(min_silence_ms * self._sample_rate_hz / 1000.0)
        self._speech_pad_samples = round(speech_pad_ms * self._sample_rate_hz / 1000.0)
        self._max_utterance_samples = round(capped_max_ms * self._sample_rate_hz / 1000.0)
        self._overlap_chunks = max(
            1,
            round(_FORCED_SPLIT_OVERLAP_MS * self._sample_rate_hz / 1000.0 / VAD_CHUNK_SAMPLES),
        )
        self._pre_pad_chunks = (
            max(1, math.ceil(self._speech_pad_samples / VAD_CHUNK_SAMPLES)) if self._speech_pad_samples > 0 else 0
        )

        self._pre_speech_buffer: deque[tuple[int, NDArray[np.float32]]] = deque(
            maxlen=self._pre_pad_chunks if self._pre_pad_chunks > 0 else None
        )
        self._sample_offset: int = 0
        self._in_speech: bool = False
        self._speech_chunks: list[tuple[int, NDArray[np.float32]]] = []
        self._speech_chunk_is_voiced: list[bool] = []
        self._voiced_samples: int = 0
        self._buffered_samples: int = 0
        self._trailing_silence_samples: int = 0
        self._pending_pcm: NDArray[np.float32] = np.empty((0,), dtype=np.float32)

    @property
    def in_speech(self) -> bool:
        """Return True if the segmenter is currently inside an active speech utterance."""
        return self._in_speech

    @property
    def sample_offset(self) -> int:
        """Return total cumulative input samples processed so far."""
        return self._sample_offset

    def reset(self) -> None:
        """Reset both segmenter buffers and underlying VAD backend state."""
        self._backend.reset_state()
        self._pre_speech_buffer.clear()
        self._sample_offset = 0
        self._in_speech = False
        self._speech_chunks.clear()
        self._speech_chunk_is_voiced.clear()
        self._voiced_samples = 0
        self._buffered_samples = 0
        self._trailing_silence_samples = 0
        self._pending_pcm = np.empty((0,), dtype=np.float32)

    def _samples_to_ms(self, samples: int) -> int:
        return round((samples * 1000.0) / float(self._sample_rate_hz))

    def _build_utterance(
        self,
        chunks: list[tuple[int, NDArray[np.float32]]],
        *,
        forced_split: bool,
    ) -> VadUtterance | None:
        if not chunks:
            return None
        pcm = np.ascontiguousarray(np.concatenate([c for _, c in chunks], axis=0), dtype=np.float32)
        if pcm.size == 0 or float(np.max(np.abs(pcm))) < _SILENCE_PEAK_THRESHOLD:
            return None
        start_sample = chunks[0][0]
        end_sample = chunks[-1][0] + int(chunks[-1][1].shape[0])
        return VadUtterance(
            start_sample=start_sample,
            end_sample=end_sample,
            start_ms=self._samples_to_ms(start_sample),
            end_ms=self._samples_to_ms(end_sample),
            pcm_f32=pcm,
            forced_split=forced_split,
        )

    def _trim_trailing_silence(
        self,
    ) -> tuple[list[tuple[int, NDArray[np.float32]]], list[tuple[int, NDArray[np.float32]]]]:
        """Keep up to ``speech_pad_samples`` after the last voiced chunk; return (kept, excess)."""
        last_voiced_idx = -1
        for idx in range(len(self._speech_chunk_is_voiced) - 1, -1, -1):
            if self._speech_chunk_is_voiced[idx]:
                last_voiced_idx = idx
                break

        if last_voiced_idx < 0:
            return [], list(self._speech_chunks)

        keep_end = last_voiced_idx + 1
        pad_acc = 0
        while keep_end < len(self._speech_chunks) and pad_acc < self._speech_pad_samples:
            pad_acc += int(self._speech_chunks[keep_end][1].shape[0])
            keep_end += 1

        return self._speech_chunks[:keep_end], self._speech_chunks[keep_end:]

    def _force_split(self) -> VadUtterance | None:
        """Split an over-long continuous speech segment at the lowest-energy trailing frame."""
        chunks = self._speech_chunks
        voiced_flags = self._speech_chunk_is_voiced
        n = len(chunks)
        if n == 0:
            return None

        search_start = max(1, int(n * 0.8))
        if search_start >= n:
            search_start = max(0, n - 1)

        min_energy = math.inf
        split_idx = n - 1
        for idx in range(search_start, n):
            chunk_arr = chunks[idx][1]
            energy = float(np.mean(np.square(chunk_arr, dtype=np.float64)))
            if energy < min_energy:
                min_energy = energy
                split_idx = idx

        emit_chunks = chunks[: split_idx + 1]
        utterance = self._build_utterance(emit_chunks, forced_split=True)

        if n > 1:
            clamped_overlap = min(self._overlap_chunks, max(0, split_idx))
            retain_start = max(1, split_idx + 1 - clamped_overlap)
        else:
            retain_start = 1
        self._speech_chunks = list(chunks[retain_start:])
        self._speech_chunk_is_voiced = list(voiced_flags[retain_start:])
        self._buffered_samples = sum(int(c.shape[0]) for _, c in self._speech_chunks)
        self._voiced_samples = sum(
            int(c.shape[0])
            for (_, c), is_v in zip(self._speech_chunks, self._speech_chunk_is_voiced, strict=True)
            if is_v
        )
        self._trailing_silence_samples = 0
        for (_, c), is_v in zip(
            reversed(self._speech_chunks),
            reversed(self._speech_chunk_is_voiced),
            strict=True,
        ):
            if is_v:
                break
            self._trailing_silence_samples += int(c.shape[0])

        return utterance

    def _clear_active_speech(self) -> None:
        self._in_speech = False
        self._speech_chunks.clear()
        self._speech_chunk_is_voiced.clear()
        self._voiced_samples = 0
        self._buffered_samples = 0
        self._trailing_silence_samples = 0

    def _process_single_chunk(self, chunk: NDArray[np.float32]) -> list[VadUtterance]:
        chunk_len = int(chunk.shape[0])
        if chunk_len == 0:
            return []

        chunk_start = self._sample_offset
        self._sample_offset += chunk_len
        chunk_copy = np.ascontiguousarray(chunk, dtype=np.float32).copy()

        if chunk_len < VAD_CHUNK_SAMPLES:
            padded = np.zeros((VAD_CHUNK_SAMPLES,), dtype=np.float32)
            padded[:chunk_len] = chunk_copy
            prob = self._backend.speech_probability(padded)
        else:
            prob = self._backend.speech_probability(chunk_copy)

        is_speech = prob >= self._threshold
        emitted: list[VadUtterance] = []

        if not self._in_speech:
            if is_speech:
                self._in_speech = True
                for pre_start, pre_chunk in self._pre_speech_buffer:
                    self._speech_chunks.append((pre_start, pre_chunk))
                    self._speech_chunk_is_voiced.append(False)
                    self._buffered_samples += int(pre_chunk.shape[0])
                self._pre_speech_buffer.clear()

                self._speech_chunks.append((chunk_start, chunk_copy))
                self._speech_chunk_is_voiced.append(True)
                self._buffered_samples += chunk_len
                self._voiced_samples = chunk_len
                self._trailing_silence_samples = 0
            elif self._pre_pad_chunks > 0:
                self._pre_speech_buffer.append((chunk_start, chunk_copy))
            return emitted

        self._speech_chunks.append((chunk_start, chunk_copy))
        self._speech_chunk_is_voiced.append(is_speech)
        self._buffered_samples += chunk_len

        if is_speech:
            self._voiced_samples += chunk_len
            self._trailing_silence_samples = 0
        else:
            self._trailing_silence_samples += chunk_len
            if self._trailing_silence_samples >= self._min_silence_samples:
                kept, excess = self._trim_trailing_silence()
                if self._voiced_samples >= self._min_speech_samples:
                    utt = self._build_utterance(kept, forced_split=False)
                    if utt is not None:
                        emitted.append(utt)
                self._clear_active_speech()
                if self._pre_pad_chunks > 0:
                    for item in excess[-self._pre_pad_chunks :]:
                        self._pre_speech_buffer.append(item)
                return emitted

        if self._buffered_samples >= self._max_utterance_samples:
            forced_utt = self._force_split()
            if forced_utt is not None:
                emitted.append(forced_utt)

        return emitted

    def process_chunk(self, chunk_512: NDArray[np.float32]) -> list[VadUtterance]:
        """Process a 512-sample (or arbitrary 1-D) float32 PCM chunk and emit finished utterances."""
        arr = np.ascontiguousarray(np.asarray(chunk_512, dtype=np.float32))
        if arr.ndim != 1:
            raise AsrError(
                AsrErrorCode.INVALID_AUDIO,
                f"VadSegmenter expects 1-D float32 PCM chunk, got shape {arr.shape}.",
            )
        if arr.size == 0:
            return []
        if not bool(np.all(np.isfinite(arr))):
            raise AsrError(
                AsrErrorCode.INVALID_AUDIO,
                "VadSegmenter audio chunk contains non-finite (NaN/Inf) values.",
            )

        combined = np.concatenate((self._pending_pcm, arr), axis=0) if self._pending_pcm.size > 0 else arr
        total = int(combined.shape[0])
        full_end = (total // VAD_CHUNK_SAMPLES) * VAD_CHUNK_SAMPLES

        results: list[VadUtterance] = []
        for offset in range(0, full_end, VAD_CHUNK_SAMPLES):
            results.extend(self._process_single_chunk(combined[offset : offset + VAD_CHUNK_SAMPLES]))

        if full_end < total:
            self._pending_pcm = np.ascontiguousarray(combined[full_end:], dtype=np.float32).copy()
        else:
            self._pending_pcm = np.empty((0,), dtype=np.float32)
        return results

    def flush(self) -> list[VadUtterance]:
        """Flush any pending sub-512 tail and active buffered speech at end-of-stream."""
        emitted: list[VadUtterance] = []
        if self._pending_pcm.size > 0:
            tail = self._pending_pcm
            self._pending_pcm = np.empty((0,), dtype=np.float32)
            emitted.extend(self._process_single_chunk(tail))
        if self._in_speech and self._speech_chunks:
            kept, _ = self._trim_trailing_silence()
            if self._voiced_samples >= self._min_speech_samples:
                utt = self._build_utterance(kept, forced_split=False)
                if utt is not None:
                    emitted.append(utt)
        self._clear_active_speech()
        self._pre_speech_buffer.clear()
        return emitted


__all__ = [
    "VAD_CHUNK_SAMPLES",
    "VAD_SAMPLE_RATE_HZ",
    "EnergyVad",
    "SileroVadOnnx",
    "VadBackend",
    "VadSegmenter",
    "VadUtterance",
]
