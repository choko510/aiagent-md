"""Host Resource Governor with admission control, bounded queues, backpressure, leak detection, OOM shed, and idle shutdown (BE-56)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class AdmissionAction(StrEnum):
    ALLOW = "allow"
    REJECT_QUEUE_FULL = "reject_queue_full"
    REJECT_MEMORY_PRESSURE = "reject_memory_pressure"
    REJECT_CPU_PRESSURE = "reject_cpu_pressure"
    REJECT_FD_LIMIT = "reject_fd_limit"
    REJECT_DRAINING = "reject_draining"


@dataclass(frozen=True)
class ResourceLimits:
    max_ram_mb: int = 4096
    ram_high_watermark_pct: float = 85.0
    max_cpu_pct: float = 90.0
    max_queue_depth: int = 128
    max_open_fds: int = 1024
    max_worker_rss_mb: int = 768
    leak_monotonic_samples: int = 4
    idle_shutdown_seconds: float = 300.0


@dataclass(frozen=True)
class HostTelemetry:
    used_ram_mb: int
    cpu_pct: float
    queue_depth: int
    open_fds: int


@dataclass(frozen=True)
class AdmissionDecision:
    allowed: bool
    action: AdmissionAction
    reason: str = ""


@dataclass
class WorkerHealthState:
    worker_id: str
    last_active_epoch: float
    rss_samples_mb: list[int] = field(default_factory=list)
    recycled: bool = False


class HostResourceGovernor:
    """Enforces bounded resource admission, leak detection, OOM drain, and idle worker recycling."""

    def __init__(self, limits: ResourceLimits | None = None) -> None:
        self._limits = limits or ResourceLimits()
        self._draining = False
        self._workers: dict[str, WorkerHealthState] = {}

    def enter_drain(self) -> None:
        self._draining = True

    def exit_drain(self) -> None:
        self._draining = False

    def admit(self, telemetry: HostTelemetry) -> AdmissionDecision:
        if self._draining:
            return AdmissionDecision(False, AdmissionAction.REJECT_DRAINING, "governor is draining")
        if telemetry.queue_depth >= self._limits.max_queue_depth:
            return AdmissionDecision(
                False,
                AdmissionAction.REJECT_QUEUE_FULL,
                f"queue depth {telemetry.queue_depth} >= {self._limits.max_queue_depth}",
            )
        ram_pct = (telemetry.used_ram_mb / self._limits.max_ram_mb) * 100.0 if self._limits.max_ram_mb > 0 else 100.0
        if ram_pct >= self._limits.ram_high_watermark_pct:
            return AdmissionDecision(
                False,
                AdmissionAction.REJECT_MEMORY_PRESSURE,
                f"RAM pressure {ram_pct:.1f}% >= {self._limits.ram_high_watermark_pct:.1f}%",
            )
        if telemetry.cpu_pct >= self._limits.max_cpu_pct:
            return AdmissionDecision(
                False,
                AdmissionAction.REJECT_CPU_PRESSURE,
                f"CPU {telemetry.cpu_pct:.1f}% >= {self._limits.max_cpu_pct:.1f}%",
            )
        if telemetry.open_fds >= self._limits.max_open_fds:
            return AdmissionDecision(
                False, AdmissionAction.REJECT_FD_LIMIT, f"open FDs {telemetry.open_fds} >= {self._limits.max_open_fds}"
            )
        return AdmissionDecision(True, AdmissionAction.ALLOW, "admitted")

    def record_worker_sample(self, *, worker_id: str, rss_mb: int, now_epoch: float) -> bool:
        """Record worker RSS and return True if worker must be recycled (OOM cap or monotonic leak)."""
        st = self._workers.setdefault(worker_id, WorkerHealthState(worker_id=worker_id, last_active_epoch=now_epoch))
        st.last_active_epoch = now_epoch
        st.rss_samples_mb.append(rss_mb)
        if len(st.rss_samples_mb) > self._limits.leak_monotonic_samples:
            st.rss_samples_mb = st.rss_samples_mb[-self._limits.leak_monotonic_samples :]

        if rss_mb >= self._limits.max_worker_rss_mb:
            st.recycled = True
            return True

        n = self._limits.leak_monotonic_samples
        if len(st.rss_samples_mb) == n and all(st.rss_samples_mb[i] < st.rss_samples_mb[i + 1] for i in range(n - 1)):
            st.recycled = True
            return True

        return False

    def idle_workers_to_shutdown(self, *, now_epoch: float) -> list[str]:
        return [
            wid
            for wid, st in self._workers.items()
            if (now_epoch - st.last_active_epoch) >= self._limits.idle_shutdown_seconds
        ]
