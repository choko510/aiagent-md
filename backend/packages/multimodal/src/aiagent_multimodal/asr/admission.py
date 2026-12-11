"""End-to-end admission control and resource accounting for Native ASR (R11-05).

Pure Python stdlib module: ZERO ``numpy`` or ``onnxruntime`` imports so it can be
imported safely in lightweight API or control-plane processes.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Any

from aiagent_multimodal.asr.config import AsrConfig
from aiagent_multimodal.asr.contracts import AsrError, AsrErrorCode


def _rate_limited_code() -> AsrErrorCode:
    return getattr(AsrErrorCode, "RATE_LIMITED", AsrErrorCode.QUEUE_FULL)


@dataclass(frozen=True, slots=True)
class AsrAdmissionLimits:
    """Bounded concurrency, spool, rate, and memory budgets across all ASR stages."""

    max_active_jobs: int = 16
    max_tenant_concurrent_jobs: int = 8
    max_user_concurrent_jobs: int = 4
    max_concurrent_uploads: int = 8
    max_spool_bytes: int = 1024 * 1024 * 1024  # 1 GiB
    max_ffmpeg_processes: int = 4
    max_vad_concurrency: int = 4
    max_concurrent_sessions: int = 16
    max_tenant_realtime_sessions: int = 8
    max_user_realtime_sessions: int = 4
    max_tickets_per_user_per_minute: int = 30
    max_ticket_store_size: int = 1024
    max_result_cache_bytes: int = 32 * 1024 * 1024  # 32 MiB

    def validate(self) -> None:
        for field_name in (
            "max_active_jobs",
            "max_tenant_concurrent_jobs",
            "max_user_concurrent_jobs",
            "max_concurrent_uploads",
            "max_spool_bytes",
            "max_ffmpeg_processes",
            "max_vad_concurrency",
            "max_concurrent_sessions",
            "max_tenant_realtime_sessions",
            "max_user_realtime_sessions",
            "max_tickets_per_user_per_minute",
            "max_ticket_store_size",
            "max_result_cache_bytes",
        ):
            if int(getattr(self, field_name)) < 1:
                raise ValueError(f"{field_name} must be >= 1")

    @classmethod
    def from_config(cls, config: AsrConfig | None) -> AsrAdmissionLimits:
        if config is None:
            return cls()
        defaults = cls()
        limits = cls(
            max_active_jobs=max(
                1,
                int(
                    getattr(
                        config,
                        "max_active_jobs",
                        max(defaults.max_active_jobs, config.max_concurrency + config.max_queue_size),
                    )
                ),
            ),
            max_tenant_concurrent_jobs=max(
                1, int(getattr(config, "max_tenant_concurrent_jobs", defaults.max_tenant_concurrent_jobs))
            ),
            max_user_concurrent_jobs=max(
                1, int(getattr(config, "max_user_concurrent_jobs", defaults.max_user_concurrent_jobs))
            ),
            max_concurrent_uploads=max(
                1, int(getattr(config, "max_concurrent_uploads", defaults.max_concurrent_uploads))
            ),
            max_spool_bytes=max(1, int(getattr(config, "max_spool_bytes", defaults.max_spool_bytes))),
            max_ffmpeg_processes=max(1, int(getattr(config, "max_ffmpeg_processes", defaults.max_ffmpeg_processes))),
            max_vad_concurrency=max(1, int(getattr(config, "max_vad_concurrency", defaults.max_vad_concurrency))),
            max_concurrent_sessions=max(
                1,
                int(
                    getattr(
                        config,
                        "max_concurrent_sessions",
                        getattr(config, "max_realtime_sessions", defaults.max_concurrent_sessions),
                    )
                ),
            ),
            max_tenant_realtime_sessions=max(
                1, int(getattr(config, "max_tenant_realtime_sessions", defaults.max_tenant_realtime_sessions))
            ),
            max_user_realtime_sessions=max(
                1, int(getattr(config, "max_user_realtime_sessions", defaults.max_user_realtime_sessions))
            ),
            max_tickets_per_user_per_minute=max(
                1, int(getattr(config, "max_tickets_per_user_per_minute", defaults.max_tickets_per_user_per_minute))
            ),
            max_ticket_store_size=max(1, int(getattr(config, "max_ticket_store_size", defaults.max_ticket_store_size))),
            max_result_cache_bytes=max(
                1, int(getattr(config, "max_result_cache_bytes", defaults.max_result_cache_bytes))
            ),
        )
        limits.validate()
        return limits


class AsrAdmissionController:
    """Thread-safe and async-safe admission controller covering all 11 ASR resource stages."""

    def __init__(
        self,
        limits: AsrAdmissionLimits | None = None,
        *,
        config: AsrConfig | None = None,
    ) -> None:
        self._limits = limits if limits is not None else AsrAdmissionLimits.from_config(config)
        self._limits.validate()
        self._lock = threading.Lock()
        self._ffmpeg_cond = threading.Condition(self._lock)
        self._vad_cond = threading.Condition(self._lock)

        # Stage counters
        self._active_jobs: int = 0
        self._tenant_jobs: dict[str, int] = {}
        self._user_jobs: dict[tuple[str, str], int] = {}

        self._active_uploads: int = 0
        self._spool_bytes: int = 0

        self._active_ffmpeg: int = 0
        self._active_vad: int = 0

        self._active_sessions: int = 0
        self._tenant_sessions: dict[str, int] = {}
        self._user_sessions: dict[tuple[str, str], int] = {}

        self._ticket_windows: dict[tuple[str, str], deque[float]] = {}
        self._result_cache_bytes: int = 0
        self._rejections_by_stage: dict[str, int] = {}

    @property
    def limits(self) -> AsrAdmissionLimits:
        with self._lock:
            return self._limits

    @property
    def max_result_cache_bytes(self) -> int:
        with self._lock:
            return self._limits.max_result_cache_bytes

    def update_limits(self, limits: AsrAdmissionLimits) -> None:
        limits.validate()
        with self._lock:
            self._limits = limits
            self._ffmpeg_cond.notify_all()
            self._vad_cond.notify_all()

    def apply_config(self, config: AsrConfig) -> None:
        self.update_limits(AsrAdmissionLimits.from_config(config))

    def _reject(
        self,
        stage: str,
        *,
        code: AsrErrorCode,
        message: str,
        limit: int,
        retry_after_seconds: float = 1.0,
    ) -> AsrError:
        self._rejections_by_stage[stage] = self._rejections_by_stage.get(stage, 0) + 1
        return AsrError(
            code,
            message,
            retryable=True,
            details={
                "stage": stage,
                "limit": limit,
                "retry_after_seconds": round(max(0.1, retry_after_seconds), 2),
            },
        )

    # ------------------------------------------------------------------
    # 1. Active Job Admission (global, per-tenant, per-user)
    # ------------------------------------------------------------------

    def acquire_job(self, tenant_id: str, user_id: str) -> None:
        user_key = (tenant_id, user_id)
        with self._lock:
            lim = self._limits
            if self._active_jobs >= lim.max_active_jobs:
                raise self._reject(
                    "active_jobs_global",
                    code=AsrErrorCode.QUEUE_FULL,
                    message=f"Global active ASR job limit reached ({lim.max_active_jobs}).",
                    limit=lim.max_active_jobs,
                    retry_after_seconds=2.0,
                )
            if tenant_id and self._tenant_jobs.get(tenant_id, 0) >= lim.max_tenant_concurrent_jobs:
                raise self._reject(
                    "active_jobs_tenant",
                    code=_rate_limited_code(),
                    message=f"Tenant concurrent ASR job limit reached ({lim.max_tenant_concurrent_jobs}).",
                    limit=lim.max_tenant_concurrent_jobs,
                    retry_after_seconds=2.0,
                )
            if user_id and self._user_jobs.get(user_key, 0) >= lim.max_user_concurrent_jobs:
                raise self._reject(
                    "active_jobs_user",
                    code=_rate_limited_code(),
                    message=f"User concurrent ASR job limit reached ({lim.max_user_concurrent_jobs}).",
                    limit=lim.max_user_concurrent_jobs,
                    retry_after_seconds=2.0,
                )
            self._active_jobs += 1
            if tenant_id:
                self._tenant_jobs[tenant_id] = self._tenant_jobs.get(tenant_id, 0) + 1
            if user_id:
                self._user_jobs[user_key] = self._user_jobs.get(user_key, 0) + 1

    def release_job(self, tenant_id: str, user_id: str) -> None:
        user_key = (tenant_id, user_id)
        with self._lock:
            self._active_jobs = max(0, self._active_jobs - 1)
            if tenant_id and tenant_id in self._tenant_jobs:
                nxt = self._tenant_jobs[tenant_id] - 1
                if nxt <= 0:
                    self._tenant_jobs.pop(tenant_id, None)
                else:
                    self._tenant_jobs[tenant_id] = nxt
            if user_id and user_key in self._user_jobs:
                nxt_u = self._user_jobs[user_key] - 1
                if nxt_u <= 0:
                    self._user_jobs.pop(user_key, None)
                else:
                    self._user_jobs[user_key] = nxt_u

    @contextmanager
    def job_slot(self, tenant_id: str, user_id: str) -> Iterator[None]:
        self.acquire_job(tenant_id, user_id)
        try:
            yield
        finally:
            self.release_job(tenant_id, user_id)

    # ------------------------------------------------------------------
    # 2. Concurrent Upload & Spool Byte Budget
    # ------------------------------------------------------------------

    def acquire_upload(self, expected_bytes: int = 0) -> None:
        delta = max(0, int(expected_bytes))
        with self._lock:
            lim = self._limits
            if self._active_uploads >= lim.max_concurrent_uploads:
                raise self._reject(
                    "concurrent_uploads",
                    code=AsrErrorCode.QUEUE_FULL,
                    message=f"Concurrent ASR upload limit reached ({lim.max_concurrent_uploads}).",
                    limit=lim.max_concurrent_uploads,
                    retry_after_seconds=1.0,
                )
            if delta > 0 and (self._spool_bytes + delta) > lim.max_spool_bytes:
                raise self._reject(
                    "spool_bytes",
                    code=AsrErrorCode.QUEUE_FULL,
                    message=f"ASR upload spool byte budget exceeded ({lim.max_spool_bytes} bytes).",
                    limit=lim.max_spool_bytes,
                    retry_after_seconds=2.0,
                )
            self._active_uploads += 1
            self._spool_bytes += delta

    def reserve_spool_bytes(self, delta_bytes: int) -> None:
        delta = max(0, int(delta_bytes))
        if delta == 0:
            return
        with self._lock:
            lim = self._limits
            if (self._spool_bytes + delta) > lim.max_spool_bytes:
                raise self._reject(
                    "spool_bytes",
                    code=AsrErrorCode.QUEUE_FULL,
                    message=f"ASR upload spool byte budget exceeded ({lim.max_spool_bytes} bytes).",
                    limit=lim.max_spool_bytes,
                    retry_after_seconds=2.0,
                )
            self._spool_bytes += delta

    def release_spool_bytes(self, delta_bytes: int) -> None:
        delta = max(0, int(delta_bytes))
        if delta == 0:
            return
        with self._lock:
            self._spool_bytes = max(0, self._spool_bytes - delta)

    def release_upload(self, spooled_bytes: int = 0) -> None:
        delta = max(0, int(spooled_bytes))
        with self._lock:
            self._active_uploads = max(0, self._active_uploads - 1)
            self._spool_bytes = max(0, self._spool_bytes - delta)

    @contextmanager
    def upload_slot(self, expected_bytes: int = 0) -> Iterator[None]:
        self.acquire_upload(expected_bytes)
        try:
            yield
        finally:
            self.release_upload(expected_bytes)

    # ------------------------------------------------------------------
    # 3. FFmpeg Process Semaphore
    # ------------------------------------------------------------------

    def acquire_ffmpeg(self, *, timeout_seconds: float | None = 0.0) -> None:
        with self._ffmpeg_cond:
            if timeout_seconds is None:
                while self._active_ffmpeg >= self._limits.max_ffmpeg_processes:
                    self._ffmpeg_cond.wait()
            elif timeout_seconds > 0.0:
                deadline = time.monotonic() + timeout_seconds
                while self._active_ffmpeg >= self._limits.max_ffmpeg_processes:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        break
                    self._ffmpeg_cond.wait(timeout=remaining)

            if self._active_ffmpeg >= self._limits.max_ffmpeg_processes:
                raise self._reject(
                    "ffmpeg_processes",
                    code=AsrErrorCode.QUEUE_FULL,
                    message=f"Concurrent FFmpeg process limit reached ({self._limits.max_ffmpeg_processes}).",
                    limit=self._limits.max_ffmpeg_processes,
                    retry_after_seconds=1.0,
                )
            self._active_ffmpeg += 1

    def release_ffmpeg(self) -> None:
        with self._ffmpeg_cond:
            self._active_ffmpeg = max(0, self._active_ffmpeg - 1)
            self._ffmpeg_cond.notify()

    @contextmanager
    def ffmpeg_slot(self, *, timeout_seconds: float | None = 5.0) -> Iterator[None]:
        self.acquire_ffmpeg(timeout_seconds=timeout_seconds)
        try:
            yield
        finally:
            self.release_ffmpeg()

    @asynccontextmanager
    async def async_ffmpeg_slot(self, *, timeout_seconds: float | None = 5.0) -> AsyncIterator[None]:
        await asyncio.to_thread(self.acquire_ffmpeg, timeout_seconds=timeout_seconds)
        try:
            yield
        finally:
            self.release_ffmpeg()

    # ------------------------------------------------------------------
    # 4. VAD Concurrency Semaphore
    # ------------------------------------------------------------------

    def acquire_vad(self, *, timeout_seconds: float | None = 0.0) -> None:
        with self._vad_cond:
            if timeout_seconds is None:
                while self._active_vad >= self._limits.max_vad_concurrency:
                    self._vad_cond.wait()
            elif timeout_seconds > 0.0:
                deadline = time.monotonic() + timeout_seconds
                while self._active_vad >= self._limits.max_vad_concurrency:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        break
                    self._vad_cond.wait(timeout=remaining)

            if self._active_vad >= self._limits.max_vad_concurrency:
                raise self._reject(
                    "vad_concurrency",
                    code=AsrErrorCode.QUEUE_FULL,
                    message=f"Concurrent VAD limit reached ({self._limits.max_vad_concurrency}).",
                    limit=self._limits.max_vad_concurrency,
                    retry_after_seconds=0.5,
                )
            self._active_vad += 1

    def release_vad(self) -> None:
        with self._vad_cond:
            self._active_vad = max(0, self._active_vad - 1)
            self._vad_cond.notify()

    @contextmanager
    def vad_slot(self, *, timeout_seconds: float | None = 5.0) -> Iterator[None]:
        self.acquire_vad(timeout_seconds=timeout_seconds)
        try:
            yield
        finally:
            self.release_vad()

    @asynccontextmanager
    async def async_vad_slot(self, *, timeout_seconds: float | None = 5.0) -> AsyncIterator[None]:
        await asyncio.to_thread(self.acquire_vad, timeout_seconds=timeout_seconds)
        try:
            yield
        finally:
            self.release_vad()

    # ------------------------------------------------------------------
    # 5. Realtime Session Admission (global, per-tenant, per-user)
    # ------------------------------------------------------------------

    def acquire_realtime_session(self, tenant_id: str, user_id: str) -> None:
        user_key = (tenant_id, user_id)
        with self._lock:
            lim = self._limits
            if self._active_sessions >= lim.max_concurrent_sessions:
                raise self._reject(
                    "realtime_sessions_global",
                    code=AsrErrorCode.QUEUE_FULL,
                    message=f"Maximum concurrent realtime ASR sessions reached ({lim.max_concurrent_sessions}).",
                    limit=lim.max_concurrent_sessions,
                    retry_after_seconds=2.0,
                )
            if tenant_id and self._tenant_sessions.get(tenant_id, 0) >= lim.max_tenant_realtime_sessions:
                raise self._reject(
                    "realtime_sessions_tenant",
                    code=_rate_limited_code(),
                    message=(
                        f"Tenant concurrent realtime ASR session limit reached ({lim.max_tenant_realtime_sessions})."
                    ),
                    limit=lim.max_tenant_realtime_sessions,
                    retry_after_seconds=2.0,
                )
            if user_id and self._user_sessions.get(user_key, 0) >= lim.max_user_realtime_sessions:
                raise self._reject(
                    "realtime_sessions_user",
                    code=_rate_limited_code(),
                    message=(f"User concurrent realtime ASR session limit reached ({lim.max_user_realtime_sessions})."),
                    limit=lim.max_user_realtime_sessions,
                    retry_after_seconds=2.0,
                )
            self._active_sessions += 1
            if tenant_id:
                self._tenant_sessions[tenant_id] = self._tenant_sessions.get(tenant_id, 0) + 1
            if user_id:
                self._user_sessions[user_key] = self._user_sessions.get(user_key, 0) + 1

    def release_realtime_session(self, tenant_id: str, user_id: str) -> None:
        user_key = (tenant_id, user_id)
        with self._lock:
            self._active_sessions = max(0, self._active_sessions - 1)
            if tenant_id and tenant_id in self._tenant_sessions:
                nxt = self._tenant_sessions[tenant_id] - 1
                if nxt <= 0:
                    self._tenant_sessions.pop(tenant_id, None)
                else:
                    self._tenant_sessions[tenant_id] = nxt
            if user_id and user_key in self._user_sessions:
                nxt_u = self._user_sessions[user_key] - 1
                if nxt_u <= 0:
                    self._user_sessions.pop(user_key, None)
                else:
                    self._user_sessions[user_key] = nxt_u

    @contextmanager
    def realtime_session_slot(self, tenant_id: str, user_id: str) -> Iterator[None]:
        self.acquire_realtime_session(tenant_id, user_id)
        try:
            yield
        finally:
            self.release_realtime_session(tenant_id, user_id)

    # ------------------------------------------------------------------
    # 6. Ticket Issuance Rate Limit & Store Cap
    # ------------------------------------------------------------------

    def check_ticket_issue(
        self,
        tenant_id: str,
        user_id: str,
        *,
        current_store_size: int = 0,
        now_monotonic: float | None = None,
    ) -> None:
        now = time.monotonic() if now_monotonic is None else now_monotonic
        cutoff = now - 60.0
        user_key = (tenant_id, user_id)
        with self._lock:
            lim = self._limits
            if current_store_size >= lim.max_ticket_store_size:
                raise self._reject(
                    "ticket_store_size",
                    code=AsrErrorCode.QUEUE_FULL,
                    message=f"Unused realtime ticket capacity reached ({lim.max_ticket_store_size}).",
                    limit=lim.max_ticket_store_size,
                    retry_after_seconds=5.0,
                )
            window = self._ticket_windows.get(user_key)
            if window is None:
                window = deque()
                self._ticket_windows[user_key] = window
            while window and window[0] <= cutoff:
                window.popleft()
            if len(window) >= lim.max_tickets_per_user_per_minute:
                retry_after = max(0.5, 60.0 - (now - window[0]))
                raise self._reject(
                    "ticket_rate_limit",
                    code=_rate_limited_code(),
                    message=(
                        f"Realtime ticket issuance rate limit exceeded ({lim.max_tickets_per_user_per_minute}/min)."
                    ),
                    limit=lim.max_tickets_per_user_per_minute,
                    retry_after_seconds=retry_after,
                )
            window.append(now)
            # Prune empty windows lazily to keep memory bounded
            if len(self._ticket_windows) > 4096:
                stale = [k for k, dq in self._ticket_windows.items() if not dq or dq[-1] <= cutoff]
                for k in stale:
                    self._ticket_windows.pop(k, None)

    # ------------------------------------------------------------------
    # 7. Result Cache Byte Accounting & Observability Snapshot
    # ------------------------------------------------------------------

    def update_result_cache_bytes(self, total_bytes: int) -> None:
        with self._lock:
            self._result_cache_bytes = max(0, int(total_bytes))

    def snapshot(self) -> dict[str, Any]:
        """Return a zero-PII snapshot of current admission usage, limits, and rejections."""
        with self._lock:
            lim = self._limits
            return {
                "active_jobs": self._active_jobs,
                "active_uploads": self._active_uploads,
                "spool_bytes": self._spool_bytes,
                "active_ffmpeg": self._active_ffmpeg,
                "active_vad": self._active_vad,
                "active_realtime_sessions": self._active_sessions,
                "result_cache_bytes": self._result_cache_bytes,
                "rejections_by_stage": dict(self._rejections_by_stage),
                "limits": {
                    "max_active_jobs": lim.max_active_jobs,
                    "max_tenant_concurrent_jobs": lim.max_tenant_concurrent_jobs,
                    "max_user_concurrent_jobs": lim.max_user_concurrent_jobs,
                    "max_concurrent_uploads": lim.max_concurrent_uploads,
                    "max_spool_bytes": lim.max_spool_bytes,
                    "max_ffmpeg_processes": lim.max_ffmpeg_processes,
                    "max_vad_concurrency": lim.max_vad_concurrency,
                    "max_concurrent_sessions": lim.max_concurrent_sessions,
                    "max_tenant_realtime_sessions": lim.max_tenant_realtime_sessions,
                    "max_user_realtime_sessions": lim.max_user_realtime_sessions,
                    "max_tickets_per_user_per_minute": lim.max_tickets_per_user_per_minute,
                    "max_ticket_store_size": lim.max_ticket_store_size,
                    "max_result_cache_bytes": lim.max_result_cache_bytes,
                },
            }


__all__ = [
    "AsrAdmissionController",
    "AsrAdmissionLimits",
]
