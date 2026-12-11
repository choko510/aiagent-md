"""Pure-NumPy Kaldi-compatible log-Mel filterbank extractor for Kanaria ASR.

Provenance:
    Selectively adapted from `Parakeet-Inc/Parapper-ASR`
    `crates/parapper-models/src/asr/frontend/kaldi.rs`
    @ `88f91f47b455d60bb4bba8e6362e25aaa4324c65` (MIT License)
    to match `Parakeet-Inc/kanaria` `onnx/v1_0/model.json` 100%.
"""

from __future__ import annotations

import math
from typing import Any, cast

import numpy as np
from numpy.typing import NDArray

from aiagent_multimodal.asr.contracts import AsrError, AsrErrorCode


def _hz_to_mel_kaldi(freq_hz: float) -> float:
    return 1127.0 * math.log(1.0 + freq_hz / 700.0)


def _next_power_of_two(n: int) -> int:
    if n <= 1:
        return 1
    return 1 << (n - 1).bit_length()


class KaldiFbankExtractor:
    """Pure-NumPy Kaldi Fbank frontend matching `Parakeet-Inc/kanaria` `onnx/v1_0/model.json`.

    Specification:
    - Sample rate: 16 kHz
    - 80 Mel bins over 20.0 Hz - 7600.0 Hz using Kaldi Mel scale `1127 * ln(1 + f / 700)`
    - 25 ms frame length (400 samples), 10 ms frame shift (160 samples)
    - `snip_edges=False` exact reflection padding (including `len == 1`)
    - Per-frame DC offset removal
    - Preemphasis `0.97` with `x[0] *= 0.03`
    - Float64 Povey window cast to float32
    - 512-point rFFT, power spectrum, `ln(max(E, eps))`, no CMVN
    - Rejects NaN/Inf waveforms
    """

    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        num_mel_bins: int = 80,
        frame_length_ms: float = 25.0,
        frame_shift_ms: float = 10.0,
        low_freq: float = 20.0,
        high_freq: float = 7600.0,
        preemph_coeff: float = 0.97,
        remove_dc_offset: bool = True,
        snip_edges: bool = False,
        energy_floor: float | None = None,
    ) -> None:
        if sample_rate <= 0:
            raise ValueError("sample_rate must be > 0")
        if num_mel_bins <= 0:
            raise ValueError("num_mel_bins must be > 0")
        if frame_length_ms <= 0.0 or frame_shift_ms <= 0.0:
            raise ValueError("frame_length_ms and frame_shift_ms must be > 0")

        self.sample_rate = sample_rate
        self.num_mel_bins = num_mel_bins
        self.frame_length = round(sample_rate * frame_length_ms / 1000.0)
        self.frame_shift = round(sample_rate * frame_shift_ms / 1000.0)
        self.fft_size = _next_power_of_two(self.frame_length)
        self.low_freq = low_freq
        self.high_freq = high_freq if high_freq > 0.0 else (sample_rate / 2.0) + high_freq
        self.preemph_coeff = preemph_coeff
        self.remove_dc_offset = remove_dc_offset
        self.snip_edges = snip_edges
        self.energy_floor = float(np.finfo(np.float32).eps) if energy_floor is None else float(energy_floor)

        if not 0.0 <= self.low_freq < self.high_freq <= sample_rate / 2.0:
            raise ValueError(
                f"Invalid Mel frequency bounds: low={self.low_freq}, high={self.high_freq}, nyquist={sample_rate / 2.0}"
            )

        self._window: NDArray[np.float32] = self._build_povey_window(self.frame_length)
        self._mel_filterbank: NDArray[np.float32] = self._build_mel_filterbank()

    @staticmethod
    def _build_povey_window(frame_length: int) -> NDArray[np.float32]:
        if frame_length <= 1:
            return np.ones((frame_length,), dtype=np.float32)
        n = np.arange(frame_length, dtype=np.float64)
        hann = 0.5 - 0.5 * np.cos((2.0 * np.pi * n) / float(frame_length - 1))
        povey = np.power(np.maximum(hann, 0.0), 0.85)
        return povey.astype(np.float32)

    def _build_mel_filterbank(self) -> NDArray[np.float32]:
        num_fft_bins = self.fft_size // 2 + 1
        fft_bin_width = self.sample_rate / float(self.fft_size)
        mel_low = _hz_to_mel_kaldi(self.low_freq)
        mel_high = _hz_to_mel_kaldi(self.high_freq)
        mel_delta = (mel_high - mel_low) / float(self.num_mel_bins + 1)

        fb = np.zeros((num_fft_bins, self.num_mel_bins), dtype=np.float64)
        freqs = np.arange(num_fft_bins, dtype=np.float64) * fft_bin_width
        mels = 1127.0 * np.log(1.0 + freqs / 700.0)

        for bin_idx in range(self.num_mel_bins):
            left_mel = mel_low + bin_idx * mel_delta
            center_mel = mel_low + (bin_idx + 1) * mel_delta
            right_mel = mel_low + (bin_idx + 2) * mel_delta

            up_slope = (mels - left_mel) / (center_mel - left_mel)
            down_slope = (right_mel - mels) / (right_mel - center_mel)
            fb[:, bin_idx] = np.maximum(0.0, np.minimum(up_slope, down_slope))

        return fb.astype(np.float32)

    def num_frames(self, num_samples: int) -> int:
        if num_samples <= 0:
            return 0
        if self.snip_edges:
            if num_samples < self.frame_length:
                return 0
            return 1 + (num_samples - self.frame_length) // self.frame_shift
        return (num_samples + self.frame_shift // 2) // self.frame_shift

    def _frame_waveform(self, waveform: NDArray[np.float32]) -> NDArray[np.float32]:
        num_samples = int(waveform.shape[0])
        n_frames = self.num_frames(num_samples)
        if n_frames <= 0:
            return np.empty((0, self.frame_length), dtype=np.float32)

        if self.snip_edges:
            starts = np.arange(n_frames, dtype=np.int64) * self.frame_shift
            indices = starts[:, None] + np.arange(self.frame_length, dtype=np.int64)[None, :]
            return cast(NDArray[np.float32], waveform[indices].astype(np.float32, copy=True))

        # Exact Kaldi snip_edges=False half-sample symmetric reflection padding.
        # Handles num_samples == 1 cleanly (period == 2, all indices map to 0).
        starts = (
            np.arange(n_frames, dtype=np.int64) * self.frame_shift + (self.frame_shift // 2) - (self.frame_length // 2)
        )
        raw_indices = starts[:, None] + np.arange(self.frame_length, dtype=np.int64)[None, :]
        period = 2 * num_samples
        mod = np.mod(raw_indices, period)
        reflected = np.where(mod < num_samples, mod, period - 1 - mod)
        return cast(NDArray[np.float32], waveform[reflected].astype(np.float32, copy=True))

    def extract(self, waveform: NDArray[np.floating[Any]] | NDArray[np.float32]) -> NDArray[np.float32]:
        """Extract `(num_frames, num_mel_bins)` float32 log-Mel filterbank features."""
        arr = np.asarray(waveform, dtype=np.float32)
        if arr.ndim != 1:
            raise AsrError(
                AsrErrorCode.INVALID_AUDIO,
                f"Expected 1-D mono waveform, got shape {arr.shape}",
                details={"ndim": int(arr.ndim)},
            )
        if arr.size == 0:
            return np.empty((0, self.num_mel_bins), dtype=np.float32)
        if not bool(np.all(np.isfinite(arr))):
            raise AsrError(
                AsrErrorCode.INVALID_AUDIO,
                "Audio waveform contains NaN or Inf values",
            )

        frames = self._frame_waveform(arr)
        if frames.shape[0] == 0:
            return np.empty((0, self.num_mel_bins), dtype=np.float32)

        if self.remove_dc_offset:
            frames -= np.mean(frames, axis=1, keepdims=True, dtype=np.float32)

        if self.preemph_coeff != 0.0:
            preemph = np.empty_like(frames)
            coeff = np.float32(self.preemph_coeff)
            preemph[:, 0] = frames[:, 0] * np.float32(1.0 - self.preemph_coeff)
            preemph[:, 1:] = frames[:, 1:] - coeff * frames[:, :-1]
            frames = preemph

        frames *= self._window[None, :]

        spectrum = np.fft.rfft(frames, n=self.fft_size, axis=1)
        power = (spectrum.real * spectrum.real + spectrum.imag * spectrum.imag).astype(np.float32)

        mel_energies = power @ self._mel_filterbank
        floor = np.float32(self.energy_floor)
        log_mel = cast(NDArray[np.float32], np.log(np.maximum(mel_energies, floor)).astype(np.float32))
        return log_mel
