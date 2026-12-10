"""Kanaria Japanese local RNN-T ASR provider.

ZERO top-level `onnxruntime` import: `onnxruntime` is imported lazily only when
`load()` or inference is invoked, raising `AsrError(AsrErrorCode.DEPENDENCY_MISSING, ...)`
if unavailable.

Provenance:
    `PredictorCache` and frame-synchronous RNN-T beam search are selectively
    adapted from `Parakeet-Inc/Parapper-ASR`
    `crates/parapper-models/src/asr/decoder/rnnt/frame_search.rs`
    @ `88f91f47b455d60bb4bba8e6362e25aaa4324c65` (MIT License).
"""

from __future__ import annotations

import ctypes
import gc
import json
import math
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from aiagent_multimodal.asr.config import AsrConfig
from aiagent_multimodal.asr.contracts import (
    AsrCapabilityDescriptor,
    AsrDecodingMode,
    AsrError,
    AsrErrorCode,
    AsrPrecision,
    AsrProviderKind,
    CancellationToken,
    TranscriptionProgress,
    TranscriptionRequest,
    TranscriptionResult,
    TranscriptionSegment,
)
from aiagent_multimodal.asr.fbank import KaldiFbankExtractor
from aiagent_multimodal.asr.model_manager import AsrModelManager

KANARIA_PROVIDER_ID = "kanaria"
EXPECTED_SAMPLE_RATE = 16000
EXPECTED_VOCAB_SIZE = 5238
EXPECTED_BLANK_ID = 0
EXPECTED_UNK_ID = 5222
EXPECTED_SOS_EOS_ID = 5223
MIN_FBANK_FRAMES = 9
MAX_FBANK_FRAMES = 6000
SILENCE_RMS_THRESHOLD = 1e-4
DEFAULT_DECODER_INITIAL_CONTEXT: tuple[int, ...] = (-1, 0)
DEFAULT_MAX_SYMBOLS_PER_FRAME = 1


def _import_onnxruntime() -> Any:
    try:
        import onnxruntime as ort
    except ImportError as exc:
        raise AsrError(
            AsrErrorCode.DEPENDENCY_MISSING,
            "onnxruntime is required for Kanaria local ASR inference; install the 'asr' extra",
            retryable=False,
            details={"dependency": "onnxruntime"},
        ) from exc
    return ort


def _build_session_options(
    ort: Any,
    *,
    intra_op_threads: int,
    inter_op_threads: int,
    enable_mem_arena: bool,
    enable_mem_pattern: bool,
) -> Any:
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = intra_op_threads
    opts.inter_op_num_threads = inter_op_threads
    opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    opts.enable_cpu_mem_arena = enable_mem_arena
    opts.enable_mem_pattern = enable_mem_pattern
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    return opts


def _extract_io_names(entries: Any) -> list[str]:
    if not isinstance(entries, list):
        return []
    names: list[str] = []
    for item in entries:
        if isinstance(item, str):
            names.append(item)
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            names.append(item["name"])
    return names


def _log_softmax(logits: NDArray[np.float32]) -> NDArray[np.float32]:
    max_val = float(np.max(logits))
    shifted = logits - np.float32(max_val)
    log_sum_exp = float(np.log(np.sum(np.exp(shifted, dtype=np.float64))))
    return (shifted - np.float32(log_sum_exp)).astype(np.float32)


def _log_add_exp(a: float, b: float) -> float:
    if a == -math.inf:
        return b
    if b == -math.inf:
        return a
    if a > b:
        return a + math.log1p(math.exp(b - a))
    return b + math.log1p(math.exp(a - b))


def _trim_linux_heap() -> None:
    if not sys.platform.startswith("linux"):
        return
    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.malloc_trim(0)
    except Exception:
        pass


class PredictorCache:
    """Bounded LRU cache for RNN-T predictor (decoder) outputs keyed by token context.

    Selectively adapted from `Parakeet-Inc/Parapper-ASR`
    `crates/parapper-models/src/asr/decoder/rnnt/frame_search.rs`
    @ `88f91f47b455d60bb4bba8e6362e25aaa4324c65` (MIT License).
    """

    def __init__(
        self,
        decoder_session: Any,
        input_name: str,
        output_name: str,
        *,
        max_entries: int = 256,
    ) -> None:
        self._session = decoder_session
        self._input_name = input_name
        self._output_name = output_name
        self._max_entries = max(1, max_entries)
        self._cache: OrderedDict[tuple[int, ...], NDArray[np.float32]] = OrderedDict()

    def get(self, context: tuple[int, ...]) -> NDArray[np.float32]:
        cached = self._cache.get(context)
        if cached is not None:
            self._cache.move_to_end(context)
            return cached

        ctx_arr = np.array([list(context)], dtype=np.int64)
        outputs = self._session.run([self._output_name], {self._input_name: ctx_arr})
        dec_out = np.asarray(outputs[0], dtype=np.float32)
        if dec_out.ndim == 3:
            dec_out = dec_out[:, -1, :]
        elif dec_out.ndim == 1:
            dec_out = dec_out[None, :]

        self._cache[context] = dec_out
        if len(self._cache) > self._max_entries:
            self._cache.popitem(last=False)
        return dec_out


@dataclass(slots=True)
class _BeamHypothesis:
    tokens: tuple[int, ...]
    context: tuple[int, ...]
    log_prob: float


class KanariaAsrProvider:
    """Local Japanese RNN-T ASR provider backed by `Parakeet-Inc/kanaria` ONNX models."""

    def __init__(
        self,
        config: AsrConfig | None = None,
        model_manager: AsrModelManager | None = None,
    ) -> None:
        self._config = config if config is not None else AsrConfig()
        self._config.validate()
        self._model_manager = (
            model_manager
            if model_manager is not None
            else AsrModelManager(
                self._config.model_cache_dir,
                offline_mode=self._config.offline_mode,
            )
        )
        self._fbank = KaldiFbankExtractor(
            sample_rate=EXPECTED_SAMPLE_RATE,
            num_mel_bins=80,
            frame_length_ms=25.0,
            frame_shift_ms=10.0,
            low_freq=20.0,
            high_freq=7600.0,
            preemph_coeff=0.97,
            remove_dc_offset=True,
            snip_edges=False,
        )
        self._lock = threading.RLock()
        self._loaded = False
        self._model_acquired = False

        self._encoder_session: Any | None = None
        self._decoder_session: Any | None = None
        self._joiner_session: Any | None = None

        self._encoder_input_names: tuple[str, ...] = ()
        self._encoder_output_names: tuple[str, ...] = ()
        self._decoder_input_name: str = ""
        self._decoder_output_name: str = ""
        self._joiner_input_names: tuple[str, ...] = ()
        self._joiner_output_name: str = ""

        self._tokens: list[str] = []
        self._blank_id: int = EXPECTED_BLANK_ID
        self._unk_id: int = EXPECTED_UNK_ID
        self._sos_eos_id: int = EXPECTED_SOS_EOS_ID
        self._decoder_initial_context: tuple[int, ...] = DEFAULT_DECODER_INITIAL_CONTEXT
        self._max_symbols_per_frame: int = DEFAULT_MAX_SYMBOLS_PER_FRAME

    @property
    def provider_id(self) -> str:
        return KANARIA_PROVIDER_ID

    @property
    def capabilities(self) -> AsrCapabilityDescriptor:
        return AsrCapabilityDescriptor(
            provider_id=KANARIA_PROVIDER_ID,
            display_name="Kanaria Local Japanese ASR",
            kind=AsrProviderKind.LOCAL,
            supported_languages=("ja",),
            supported_decoding_modes=(AsrDecodingMode.GREEDY, AsrDecodingMode.BEAM_SEARCH),
            supported_precisions=(AsrPrecision.INT8, AsrPrecision.FP32),
            supports_streaming=False,
            supports_timestamps=False,
            max_audio_duration_seconds=self._config.max_audio_duration_seconds,
            requires_network=False,
            model_version="v1.0",
        )

    def is_loaded(self) -> bool:
        with self._lock:
            return self._loaded

    def _encoder_filename(self) -> str:
        manifest = self._model_manager.get_manifest(self._config.model_id)
        for spec in manifest.files:
            if spec.filename.startswith("encoder") and spec.filename.endswith(".onnx"):
                return spec.filename
        raise AsrError(
            AsrErrorCode.MODEL_CORRUPT,
            f"Manifest for '{self._config.model_id}' does not contain an encoder ONNX file",
        )

    @staticmethod
    def _load_and_validate_tokens(tokens_path: Path) -> list[str]:
        try:
            lines = tokens_path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise AsrError(
                AsrErrorCode.MODEL_CORRUPT,
                f"Failed to read tokens.txt: {exc}",
            ) from exc

        token_map: dict[int, str] = {}
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            parts = stripped.rsplit(maxsplit=1)
            if len(parts) != 2:
                raise AsrError(
                    AsrErrorCode.MODEL_CORRUPT,
                    f"Malformed entry in tokens.txt: {line!r}",
                )
            token_text, idx_raw = parts
            try:
                idx = int(idx_raw)
            except ValueError as exc:
                raise AsrError(
                    AsrErrorCode.MODEL_CORRUPT,
                    f"Non-integer token id in tokens.txt: {idx_raw!r}",
                ) from exc
            if idx in token_map:
                raise AsrError(
                    AsrErrorCode.MODEL_CORRUPT,
                    f"Duplicate token id {idx} in tokens.txt",
                )
            token_map[idx] = token_text

        if len(token_map) != EXPECTED_VOCAB_SIZE:
            raise AsrError(
                AsrErrorCode.MODEL_CORRUPT,
                f"Expected {EXPECTED_VOCAB_SIZE} tokens in tokens.txt, found {len(token_map)}",
                details={"expected": EXPECTED_VOCAB_SIZE, "actual": len(token_map)},
            )

        tokens: list[str] = []
        for idx in range(EXPECTED_VOCAB_SIZE):
            tok = token_map.get(idx)
            if tok is None:
                raise AsrError(
                    AsrErrorCode.MODEL_CORRUPT,
                    f"Non-contiguous tokens.txt: missing token id {idx}",
                    details={"missing_id": idx},
                )
            tokens.append(tok)

        if tokens[EXPECTED_BLANK_ID] != "<blk>":
            raise AsrError(
                AsrErrorCode.MODEL_CORRUPT,
                f"Expected token {EXPECTED_BLANK_ID} to be '<blk>', got {tokens[EXPECTED_BLANK_ID]!r}",
            )
        if tokens[EXPECTED_UNK_ID] != "<unk>":
            raise AsrError(
                AsrErrorCode.MODEL_CORRUPT,
                f"Expected token {EXPECTED_UNK_ID} to be '<unk>', got {tokens[EXPECTED_UNK_ID]!r}",
            )
        if tokens[EXPECTED_SOS_EOS_ID] != "<sos/eos>":
            raise AsrError(
                AsrErrorCode.MODEL_CORRUPT,
                f"Expected token {EXPECTED_SOS_EOS_ID} to be '<sos/eos>', got {tokens[EXPECTED_SOS_EOS_ID]!r}",
            )

        return tokens

    @staticmethod
    def _validate_session_io(
        session: Any,
        *,
        filename: str,
        model_meta: dict[str, Any],
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        actual_inputs = tuple(str(inp.name) for inp in session.get_inputs())
        actual_outputs = tuple(str(out.name) for out in session.get_outputs())

        files_meta = model_meta.get("files")
        if not isinstance(files_meta, dict) or filename not in files_meta:
            raise AsrError(
                AsrErrorCode.MODEL_CORRUPT,
                f"model.json is missing 'files' metadata for '{filename}'",
                details={"filename": filename},
            )

        file_spec = files_meta[filename]
        if not isinstance(file_spec, dict):
            raise AsrError(
                AsrErrorCode.MODEL_CORRUPT,
                f"model.json 'files[{filename!r}]' entry must be a mapping",
            )

        expected_inputs = tuple(_extract_io_names(file_spec.get("inputs")))
        expected_outputs = tuple(_extract_io_names(file_spec.get("outputs")))

        if expected_inputs and actual_inputs != expected_inputs:
            raise AsrError(
                AsrErrorCode.MODEL_CORRUPT,
                f"ONNX input signature mismatch for '{filename}': expected {expected_inputs}, got {actual_inputs}",
                details={"filename": filename, "expected": list(expected_inputs), "actual": list(actual_inputs)},
            )
        if expected_outputs and actual_outputs != expected_outputs:
            raise AsrError(
                AsrErrorCode.MODEL_CORRUPT,
                f"ONNX output signature mismatch for '{filename}': expected {expected_outputs}, got {actual_outputs}",
                details={"filename": filename, "expected": list(expected_outputs), "actual": list(actual_outputs)},
            )

        return actual_inputs, actual_outputs

    @staticmethod
    def _parse_decoding_meta(model_meta: dict[str, Any]) -> tuple[tuple[int, ...], int]:
        raw_rnnt = model_meta.get("rnnt")
        rnnt_meta: dict[str, Any] = raw_rnnt if isinstance(raw_rnnt, dict) else {}
        raw_decoding = model_meta.get("decoding")
        decoding_meta: dict[str, Any] = raw_decoding if isinstance(raw_decoding, dict) else {}

        raw_ctx = (
            model_meta.get("decoder_initial_context")
            or decoding_meta.get("decoder_initial_context")
            or rnnt_meta.get("decoder_initial_context")
        )
        if (
            isinstance(raw_ctx, list)
            and raw_ctx
            and all(isinstance(v, int) and not isinstance(v, bool) for v in raw_ctx)
        ):
            initial_context = tuple(int(v) for v in raw_ctx)
        else:
            initial_context = DEFAULT_DECODER_INITIAL_CONTEXT

        raw_max_sym = (
            model_meta.get("max_symbols_per_frame")
            if model_meta.get("max_symbols_per_frame") is not None
            else decoding_meta.get("max_symbols_per_frame")
            if decoding_meta.get("max_symbols_per_frame") is not None
            else rnnt_meta.get("max_symbols_per_frame")
        )
        max_symbols = (
            int(raw_max_sym)
            if isinstance(raw_max_sym, int) and not isinstance(raw_max_sym, bool) and raw_max_sym >= 1
            else DEFAULT_MAX_SYMBOLS_PER_FRAME
        )
        return initial_context, max_symbols

    def load(self) -> None:
        with self._lock:
            if self._loaded:
                return

            ort = _import_onnxruntime()
            model_dir = self._model_manager.acquire_model(self._config.model_id)
            self._model_acquired = True

            try:
                model_json_path = model_dir / "model.json"
                try:
                    model_meta = json.loads(model_json_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    raise AsrError(
                        AsrErrorCode.MODEL_CORRUPT,
                        f"Failed to parse model.json: {exc}",
                    ) from exc

                if not isinstance(model_meta, dict):
                    raise AsrError(AsrErrorCode.MODEL_CORRUPT, "model.json root must be a JSON object")

                raw_rnnt_meta = model_meta.get("rnnt")
                rnnt_sub: dict[str, Any] = raw_rnnt_meta if isinstance(raw_rnnt_meta, dict) else {}
                raw_dec_meta = model_meta.get("decoding")
                dec_sub: dict[str, Any] = raw_dec_meta if isinstance(raw_dec_meta, dict) else {}
                for key, expected in (("vocab_size", EXPECTED_VOCAB_SIZE), ("blank_id", EXPECTED_BLANK_ID)):
                    for container in (model_meta, rnnt_sub, dec_sub):
                        if key in container and container[key] is not None:
                            val = container[key]
                            if isinstance(val, bool) or not isinstance(val, int) or val != expected:
                                raise AsrError(
                                    AsrErrorCode.MODEL_CORRUPT,
                                    f"model.json {key} mismatch: expected {expected}, got {val!r}",
                                )

                tokens = self._load_and_validate_tokens(model_dir / "tokens.txt")
                initial_context, max_symbols = self._parse_decoding_meta(model_meta)

                encoder_filename = self._encoder_filename()
                enc_opts = _build_session_options(
                    ort,
                    intra_op_threads=self._config.encoder_threads,
                    inter_op_threads=self._config.inter_op_threads,
                    enable_mem_arena=self._config.enable_encoder_mem_arena,
                    enable_mem_pattern=self._config.enable_encoder_mem_pattern,
                )
                dec_opts = _build_session_options(
                    ort,
                    intra_op_threads=self._config.decoder_threads,
                    inter_op_threads=self._config.inter_op_threads,
                    enable_mem_arena=False,
                    enable_mem_pattern=False,
                )
                join_opts = _build_session_options(
                    ort,
                    intra_op_threads=self._config.joiner_threads,
                    inter_op_threads=self._config.inter_op_threads,
                    enable_mem_arena=False,
                    enable_mem_pattern=False,
                )

                providers = ["CPUExecutionProvider"]
                enc_sess = ort.InferenceSession(
                    str(model_dir / encoder_filename), sess_options=enc_opts, providers=providers
                )
                dec_sess = ort.InferenceSession(
                    str(model_dir / "decoder.onnx"), sess_options=dec_opts, providers=providers
                )
                join_sess = ort.InferenceSession(
                    str(model_dir / "joiner.onnx"), sess_options=join_opts, providers=providers
                )

                enc_in, enc_out = self._validate_session_io(enc_sess, filename=encoder_filename, model_meta=model_meta)
                dec_in, dec_out = self._validate_session_io(dec_sess, filename="decoder.onnx", model_meta=model_meta)
                join_in, join_out = self._validate_session_io(join_sess, filename="joiner.onnx", model_meta=model_meta)

                if len(enc_in) < 1 or len(enc_out) < 1:
                    raise AsrError(AsrErrorCode.MODEL_CORRUPT, "Encoder ONNX session has empty inputs or outputs")
                if len(dec_in) != 1 or len(dec_out) != 1:
                    raise AsrError(AsrErrorCode.MODEL_CORRUPT, "Decoder ONNX session must have 1 input and 1 output")
                if len(join_in) != 2 or len(join_out) != 1:
                    raise AsrError(AsrErrorCode.MODEL_CORRUPT, "Joiner ONNX session must have 2 inputs and 1 output")

                def _check_static_dim(shape: Any, axis: int, expected_dim: int, label: str) -> None:
                    if not isinstance(shape, (list, tuple)) or len(shape) <= axis:
                        return
                    dim_val = shape[axis]
                    if isinstance(dim_val, int) and not isinstance(dim_val, bool) and dim_val != expected_dim:
                        raise AsrError(
                            AsrErrorCode.MODEL_CORRUPT,
                            f"ONNX static dimension mismatch for {label} axis {axis}: "
                            f"expected {expected_dim}, got {dim_val}",
                        )

                _check_static_dim(enc_sess.get_inputs()[0].shape, 2, 80, f"{encoder_filename} input[0]")
                _check_static_dim(dec_sess.get_inputs()[0].shape, 1, len(initial_context), "decoder.onnx input[0]")
                _check_static_dim(join_sess.get_inputs()[0].shape, 1, 512, "joiner.onnx input[0]")
                _check_static_dim(join_sess.get_inputs()[1].shape, 1, 512, "joiner.onnx input[1]")
                _check_static_dim(join_sess.get_outputs()[0].shape, 1, EXPECTED_VOCAB_SIZE, "joiner.onnx output[0]")

                self._encoder_session = enc_sess
                self._decoder_session = dec_sess
                self._joiner_session = join_sess
                self._encoder_input_names = enc_in
                self._encoder_output_names = enc_out
                self._decoder_input_name = dec_in[0]
                self._decoder_output_name = dec_out[0]
                self._joiner_input_names = join_in
                self._joiner_output_name = join_out[0]
                self._tokens = tokens
                self._decoder_initial_context = initial_context
                self._max_symbols_per_frame = max_symbols
                self._loaded = True
            except Exception:
                self.unload()
                raise

    def unload(self) -> None:
        with self._lock:
            self._encoder_session = None
            self._decoder_session = None
            self._joiner_session = None
            self._tokens = []
            self._loaded = False
            if self._model_acquired:
                self._model_manager.release_model(self._config.model_id)
                self._model_acquired = False
            gc.collect()
            _trim_linux_heap()

    def _run_encoder(self, features: NDArray[np.float32]) -> NDArray[np.float32]:
        assert self._encoder_session is not None
        x = np.ascontiguousarray(features[None, :, :], dtype=np.float32)
        feed: dict[str, Any] = {self._encoder_input_names[0]: x}
        if len(self._encoder_input_names) >= 2:
            feed[self._encoder_input_names[1]] = np.array([features.shape[0]], dtype=np.int64)

        outputs = self._encoder_session.run(list(self._encoder_output_names), feed)
        enc_out = np.asarray(outputs[0], dtype=np.float32)
        if enc_out.ndim == 3:
            enc_out = enc_out[0]

        if len(outputs) >= 2:
            out_lens = np.asarray(outputs[1]).reshape(-1)
            if out_lens.size > 0:
                valid_len = int(out_lens[0])
                if valid_len < 0 or valid_len > enc_out.shape[0]:
                    raise AsrError(
                        AsrErrorCode.INFERENCE_FAILED,
                        f"Encoder returned invalid output length {valid_len} for tensor length {enc_out.shape[0]}",
                    )
                enc_out = enc_out[:valid_len]

        return enc_out

    def _run_joiner(
        self,
        enc_frame: NDArray[np.float32],
        dec_out: NDArray[np.float32],
    ) -> NDArray[np.float32]:
        assert self._joiner_session is not None
        feed = {
            self._joiner_input_names[0]: enc_frame,
            self._joiner_input_names[1]: dec_out,
        }
        outputs = self._joiner_session.run([self._joiner_output_name], feed)
        logits = np.asarray(outputs[0], dtype=np.float32).reshape(-1)
        if logits.shape[0] != len(self._tokens):
            raise AsrError(
                AsrErrorCode.INFERENCE_FAILED,
                f"Joiner logits length {logits.shape[0]} does not match vocab size {len(self._tokens)}",
            )
        if not bool(np.all(np.isfinite(logits))):
            raise AsrError(
                AsrErrorCode.INFERENCE_FAILED,
                "Joiner returned non-finite (NaN/Inf) logits",
            )
        return logits

    def _decode_greedy(
        self,
        encoder_out: NDArray[np.float32],
        cancel_token: CancellationToken | None,
    ) -> list[int]:
        assert self._decoder_session is not None
        cache = PredictorCache(
            self._decoder_session,
            self._decoder_input_name,
            self._decoder_output_name,
        )
        context: tuple[int, ...] = self._decoder_initial_context
        emitted: list[int] = []
        num_frames = int(encoder_out.shape[0])

        for t in range(num_frames):
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            enc_frame = encoder_out[t : t + 1]
            for _ in range(self._max_symbols_per_frame):
                dec_out = cache.get(context)
                logits = self._run_joiner(enc_frame, dec_out)
                token_id = int(np.argmax(logits))
                if token_id == self._blank_id:
                    break
                emitted.append(token_id)
                context = (*context[1:], token_id)

        return emitted

    def _decode_beam_search(
        self,
        encoder_out: NDArray[np.float32],
        beam_width: int,
        cancel_token: CancellationToken | None,
    ) -> list[int]:
        assert self._decoder_session is not None
        width = max(1, beam_width)
        cache = PredictorCache(
            self._decoder_session,
            self._decoder_input_name,
            self._decoder_output_name,
        )
        beam: list[_BeamHypothesis] = [
            _BeamHypothesis(
                tokens=(),
                context=self._decoder_initial_context,
                log_prob=0.0,
            )
        ]
        num_frames = int(encoder_out.shape[0])

        for t in range(num_frames):
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            enc_frame = encoder_out[t : t + 1]

            active: list[_BeamHypothesis] = beam
            next_map: dict[tuple[int, ...], _BeamHypothesis] = {}

            for step in range(self._max_symbols_per_frame):
                expanded_map: dict[tuple[int, ...], _BeamHypothesis] = {}
                is_last_step = step == self._max_symbols_per_frame - 1

                for hyp in active:
                    dec_out = cache.get(hyp.context)
                    log_probs = _log_softmax(self._run_joiner(enc_frame, dec_out))

                    # Blank transition advances to next frame
                    blank_lp = hyp.log_prob + float(log_probs[self._blank_id])
                    existing_next = next_map.get(hyp.tokens)
                    if existing_next is None:
                        next_map[hyp.tokens] = _BeamHypothesis(
                            tokens=hyp.tokens,
                            context=hyp.context,
                            log_prob=blank_lp,
                        )
                    else:
                        existing_next.log_prob = _log_add_exp(existing_next.log_prob, blank_lp)

                    # Top non-blank token expansions
                    k = min(width + 1, int(log_probs.shape[0]))
                    top_indices = np.argpartition(log_probs, -k)[-k:]
                    top_sorted = top_indices[np.argsort(log_probs[top_indices])[::-1]]

                    added = 0
                    for raw_idx in top_sorted:
                        tok_id = int(raw_idx)
                        if tok_id == self._blank_id:
                            continue
                        new_tokens = (*hyp.tokens, tok_id)
                        new_context = (*hyp.context[1:], tok_id)
                        new_lp = hyp.log_prob + float(log_probs[tok_id])
                        target_map = next_map if is_last_step else expanded_map
                        prev = target_map.get(new_tokens)
                        if prev is None:
                            target_map[new_tokens] = _BeamHypothesis(
                                tokens=new_tokens,
                                context=new_context,
                                log_prob=new_lp,
                            )
                        else:
                            prev.log_prob = _log_add_exp(prev.log_prob, new_lp)
                        added += 1
                        if added >= width:
                            break

                if is_last_step or not expanded_map:
                    break
                active = sorted(expanded_map.values(), key=lambda h: h.log_prob, reverse=True)[:width]

            beam = sorted(next_map.values(), key=lambda h: h.log_prob, reverse=True)[:width]
            if not beam:
                break

        if not beam:
            return []
        return list(beam[0].tokens)

    def _detokenize(self, token_ids: list[int]) -> str:
        pieces: list[str] = []
        for idx in token_ids:
            if idx in {self._blank_id, self._unk_id, self._sos_eos_id}:
                continue
            if 0 <= idx < len(self._tokens):
                pieces.append(self._tokens[idx])
        return "".join(pieces).replace("\u2581", " ").strip()

    def transcribe(self, request: TranscriptionRequest) -> TranscriptionResult:
        started = time.perf_counter()
        cancel_token = request.cancellation_token
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()

        if not self.capabilities.supports_language(request.language):
            raise AsrError(
                AsrErrorCode.UNSUPPORTED_LANGUAGE,
                f"Kanaria only supports Japanese ('ja'), not {request.language!r}",
                details={"language": request.language},
            )

        if request.audio_samples is None:
            raise AsrError(
                AsrErrorCode.INVALID_AUDIO,
                "KanariaAsrProvider requires decoded 1-D float32 `audio_samples` at 16 kHz",
            )

        if request.sample_rate != EXPECTED_SAMPLE_RATE:
            raise AsrError(
                AsrErrorCode.INVALID_AUDIO,
                f"Kanaria requires {EXPECTED_SAMPLE_RATE} Hz mono audio, got {request.sample_rate} Hz",
                details={"sample_rate": request.sample_rate},
            )

        waveform = np.asarray(request.audio_samples, dtype=np.float32)
        if waveform.ndim != 1:
            raise AsrError(
                AsrErrorCode.INVALID_AUDIO,
                f"Expected 1-D mono waveform, got shape {waveform.shape}",
            )
        if waveform.size > 0 and not bool(np.all(np.isfinite(waveform))):
            raise AsrError(
                AsrErrorCode.INVALID_AUDIO,
                "Audio waveform contains NaN or Inf values",
            )

        duration_seconds = float(waveform.size) / float(EXPECTED_SAMPLE_RATE)
        if duration_seconds > self._config.max_audio_duration_seconds:
            raise AsrError(
                AsrErrorCode.AUDIO_TOO_LONG,
                f"Audio duration {duration_seconds:.2f}s exceeds limit {self._config.max_audio_duration_seconds:.2f}s",
                details={
                    "duration_seconds": duration_seconds,
                    "max_audio_duration_seconds": self._config.max_audio_duration_seconds,
                },
            )

        decoding_mode = request.decoding_mode if request.decoding_mode is not None else self._config.decoding_mode

        # Silence fast-path: skip fbank and ONNX inference completely.
        if waveform.size == 0 or float(np.sqrt(np.mean(waveform * waveform, dtype=np.float64))) < SILENCE_RMS_THRESHOLD:
            elapsed = time.perf_counter() - started
            return TranscriptionResult(
                text="",
                language="ja",
                provider_id=self.provider_id,
                provider_kind=AsrProviderKind.LOCAL,
                model_id=self._config.model_id,
                duration_seconds=duration_seconds,
                processing_seconds=elapsed,
                decoding_mode=decoding_mode,
                segments=(),
                untrusted_data=True,
            )

        features = self._fbank.extract(waveform)
        num_frames = int(features.shape[0])
        if num_frames < MIN_FBANK_FRAMES:
            elapsed = time.perf_counter() - started
            return TranscriptionResult(
                text="",
                language="ja",
                provider_id=self.provider_id,
                provider_kind=AsrProviderKind.LOCAL,
                model_id=self._config.model_id,
                duration_seconds=duration_seconds,
                processing_seconds=elapsed,
                decoding_mode=decoding_mode,
                segments=(),
                untrusted_data=True,
                warnings=("audio_too_short",),
            )
        if num_frames > MAX_FBANK_FRAMES:
            raise AsrError(
                AsrErrorCode.AUDIO_TOO_LONG,
                f"Single-utterance feature length {num_frames} frames exceeds Kanaria maximum {MAX_FBANK_FRAMES} frames",
                details={"num_frames": num_frames, "max_frames": MAX_FBANK_FRAMES},
            )

        if cancel_token is not None:
            cancel_token.raise_if_cancelled()

        with self._lock:
            if not self._loaded:
                self.load()

            if cancel_token is not None:
                cancel_token.raise_if_cancelled()

            try:
                encoder_out = self._run_encoder(features)
                if decoding_mode is AsrDecodingMode.BEAM_SEARCH:
                    token_ids = self._decode_beam_search(encoder_out, self._config.beam_width, cancel_token)
                else:
                    token_ids = self._decode_greedy(encoder_out, cancel_token)
            except AsrError:
                raise
            except MemoryError as exc:
                raise AsrError(
                    AsrErrorCode.OUT_OF_MEMORY,
                    f"Out of memory during Kanaria inference: {exc}",
                    retryable=True,
                ) from exc
            except Exception as exc:
                raise AsrError(
                    AsrErrorCode.INFERENCE_FAILED,
                    f"Kanaria ONNX inference failed: {exc}",
                    retryable=False,
                ) from exc

            text = self._detokenize(token_ids)

        elapsed = time.perf_counter() - started
        segments = (TranscriptionSegment(text=text, start_seconds=0.0, end_seconds=duration_seconds),) if text else ()
        if request.progress_callback is not None:
            from aiagent_multimodal.asr.contracts import AsrJobState

            request.progress_callback(
                TranscriptionProgress(
                    state=AsrJobState.COMPLETED,
                    completed_chunks=1,
                    total_chunks=1,
                    processed_seconds=duration_seconds,
                    total_seconds=duration_seconds,
                )
            )

        return TranscriptionResult(
            text=text,
            language="ja",
            provider_id=self.provider_id,
            provider_kind=AsrProviderKind.LOCAL,
            model_id=self._config.model_id,
            duration_seconds=duration_seconds,
            processing_seconds=elapsed,
            decoding_mode=decoding_mode,
            segments=segments,
            untrusted_data=True,
        )
