from __future__ import annotations

import resource
import sys
import threading
from pathlib import Path
from typing import Any

from aiagent_multimodal.asr.contracts import AsrErrorCode


def get_process_rss_mb(*, proc_status_path: Path = Path("/proc/self/status")) -> float:
    """Return current process resident set size (RSS) in MiB.

    Prefers Linux `/proc/self/status` `VmRSS` for instantaneous RSS and falls
    back to `resource.getrusage(resource.RUSAGE_SELF).ru_maxrss`.
    """
    try:
        if proc_status_path.is_file():
            for line in proc_status_path.read_text(encoding="utf-8").splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) / 1024.0
    except (OSError, ValueError):
        pass

    try:
        maxrss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform == "darwin":
            return maxrss / (1024.0 * 1024.0)
        return maxrss / 1024.0
    except (OSError, ValueError):
        return 0.0


class AsrMetrics:
    """Thread-safe operational metrics collector for ASR inference.

    Stores strictly numeric and enum operational counters/gauges with zero PII,
    zero audio samples, and zero transcript text.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs_submitted: int = 0
        self._jobs_completed: int = 0
        self._jobs_failed: int = 0
        self._jobs_cancelled: int = 0
        self._jobs_timed_out: int = 0
        self._jobs_rejected_queue_full: int = 0
        self._active_jobs: int = 0
        self._queued_jobs: int = 0
        self._total_audio_seconds: float = 0.0
        self._total_processing_seconds: float = 0.0
        self._last_rtf: float = 0.0
        self._max_rtf: float = 0.0
        self._model_loads: int = 0
        self._model_unloads: int = 0
        self._idle_unloads: int = 0
        self._model_loaded: bool = False
        self._peak_rss_mb: float = 0.0
        self._error_counts: dict[str, int] = {}

    def _update_peak_rss_locked(self, rss_mb: float) -> None:
        self._peak_rss_mb = max(self._peak_rss_mb, rss_mb)

    def record_submit(self) -> None:
        with self._lock:
            self._jobs_submitted += 1
            self._queued_jobs += 1

    def record_dequeue(self) -> None:
        with self._lock:
            self._queued_jobs = max(0, self._queued_jobs - 1)

    def record_start(self) -> None:
        rss_mb = get_process_rss_mb()
        with self._lock:
            self._active_jobs += 1
            self._update_peak_rss_locked(rss_mb)

    def record_complete(self, *, duration_seconds: float, processing_seconds: float) -> None:
        rss_mb = get_process_rss_mb()
        rtf = processing_seconds / duration_seconds if duration_seconds > 0.0 else 0.0
        with self._lock:
            self._active_jobs = max(0, self._active_jobs - 1)
            self._jobs_completed += 1
            self._total_audio_seconds += max(0.0, duration_seconds)
            self._total_processing_seconds += max(0.0, processing_seconds)
            self._last_rtf = rtf
            self._max_rtf = max(self._max_rtf, rtf)
            self._update_peak_rss_locked(rss_mb)

    def record_error(self, code: AsrErrorCode, *, from_active: bool = True) -> None:
        with self._lock:
            if from_active:
                self._active_jobs = max(0, self._active_jobs - 1)
            self._jobs_failed += 1
            key = code.value
            self._error_counts[key] = self._error_counts.get(key, 0) + 1

    def record_cancel(self, *, from_active: bool = False) -> None:
        with self._lock:
            if from_active:
                self._active_jobs = max(0, self._active_jobs - 1)
            self._jobs_cancelled += 1
            key = AsrErrorCode.CANCELLED.value
            self._error_counts[key] = self._error_counts.get(key, 0) + 1

    def record_timeout(self, *, from_active: bool = True) -> None:
        with self._lock:
            if from_active:
                self._active_jobs = max(0, self._active_jobs - 1)
            self._jobs_timed_out += 1
            key = AsrErrorCode.TIMEOUT.value
            self._error_counts[key] = self._error_counts.get(key, 0) + 1

    def record_queue_rejected(self) -> None:
        with self._lock:
            self._jobs_rejected_queue_full += 1
            key = AsrErrorCode.QUEUE_FULL.value
            self._error_counts[key] = self._error_counts.get(key, 0) + 1

    def record_model_load(self) -> None:
        rss_mb = get_process_rss_mb()
        with self._lock:
            self._model_loads += 1
            self._model_loaded = True
            self._update_peak_rss_locked(rss_mb)

    def record_model_unload(self, *, idle: bool = False) -> None:
        with self._lock:
            self._model_unloads += 1
            if idle:
                self._idle_unloads += 1
            self._model_loaded = False

    def snapshot(self) -> dict[str, Any]:
        rss_mb = get_process_rss_mb()
        with self._lock:
            self._update_peak_rss_locked(rss_mb)
            avg_rtf = (
                self._total_processing_seconds / self._total_audio_seconds if self._total_audio_seconds > 0.0 else 0.0
            )
            return {
                "jobs_submitted": self._jobs_submitted,
                "jobs_completed": self._jobs_completed,
                "jobs_failed": self._jobs_failed,
                "jobs_cancelled": self._jobs_cancelled,
                "jobs_timed_out": self._jobs_timed_out,
                "jobs_rejected_queue_full": self._jobs_rejected_queue_full,
                "active_jobs": self._active_jobs,
                "queued_jobs": self._queued_jobs,
                "total_audio_seconds": round(self._total_audio_seconds, 4),
                "total_processing_seconds": round(self._total_processing_seconds, 4),
                "avg_rtf": round(avg_rtf, 6),
                "last_rtf": round(self._last_rtf, 6),
                "max_rtf": round(self._max_rtf, 6),
                "model_loads": self._model_loads,
                "model_unloads": self._model_unloads,
                "idle_unloads": self._idle_unloads,
                "model_loaded": self._model_loaded,
                "rss_mb": round(rss_mb, 3),
                "peak_rss_mb": round(self._peak_rss_mb, 3),
                "error_counts": dict(self._error_counts),
            }
