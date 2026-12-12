"""Resource governance, cgroup/process telemetry, admission control, and leak/recycle protection (W4-AI-02).

This module provides deterministic, secret-free resource accounting and bounded admission control for the Trusted
Control Plane without adding a separate authority ledger or exposing raw host resources to untrusted agents.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import ctypes
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from .config import ConfigError
from .config import profile as security_profile

if sys.platform != "win32":
    import resource as _posix_resource
else:  # pragma: no cover - Windows host fallback
    _posix_resource = None  # type: ignore[assignment]

PressureLevel = Literal["NORMAL", "SOFT_PRESSURE", "DRAINING", "EMERGENCY_STOP", "UNAVAILABLE"]
ResourceClass = Literal["run", "tool", "browser", "parser", "build", "embedding"]
ResourceProfileName = Literal["development-core-2g", "development-4g", "standard-8g", "expanded-16g"]

RESOURCE_CLASSES: tuple[ResourceClass, ...] = ("run", "tool", "browser", "parser", "build", "embedding")
HEAVY_RESOURCE_CLASSES: frozenset[ResourceClass] = frozenset({"browser", "parser", "build", "embedding"})
DEFAULT_RESOURCE_PROFILE: ResourceProfileName = "standard-8g"
_MAX_POOL_CAP = 64
_DEFAULT_HISTORY_MAX = 32


class ResourceExhaustedError(RuntimeError):
    """Raised when resource admission or pressure governance rejects new work."""

    def __init__(
        self,
        reason: str,
        *,
        retry_after_s: int = 5,
        pressure_level: PressureLevel = "SOFT_PRESSURE",
        http_status: int = 429,
    ) -> None:
        super().__init__(reason)
        self.code = "RESOURCE_EXHAUSTED"
        self.reason = reason
        self.retry_after_s = max(1, int(retry_after_s))
        self.pressure_level = pressure_level
        self.http_status = http_status


@dataclass(frozen=True, slots=True)
class ResourceClassPolicy:
    max_concurrency: int
    max_per_owner: int
    max_queue_depth: int
    deadline_s: float


@dataclass(frozen=True, slots=True)
class ResourceProfile:
    """Operational resource budget profile (separate axis from security profile)."""

    name: ResourceProfileName
    total_ram_mib: int
    os_vm_reserve_mib: int
    db_reserve_mib: int
    control_plane_reserve_mib: int
    runtime_workers: int
    runtime_memory_mib: int
    cell_headroom_mib: int
    worker_concurrency: int
    optional_workers_default: bool
    db_pools: dict[str, int]
    class_limits: dict[ResourceClass, ResourceClassPolicy]
    soft_pressure_ratio: float = 0.70
    soft_clear_ratio: float = 0.60
    drain_pressure_ratio: float = 0.85
    drain_clear_ratio: float = 0.75
    emergency_stop_ratio: float = 0.95
    sustained_samples: int = 3
    cooldown_s: float = 15.0
    soft_max_jobs: int = 100
    soft_max_age_s: float = 3600.0
    min_uptime_before_recycle_s: float = 30.0
    recycle_cooldown_s: float = 60.0
    max_cpu_pct: float = 90.0
    fd_pressure_ratio: float = 0.85
    max_open_fds: int | None = None

    @property
    def effective_budget_mib(self) -> int:
        return max(256, self.total_ram_mib - self.os_vm_reserve_mib)

    @property
    def min_required_mib(self) -> int:
        return self.os_vm_reserve_mib + self.db_reserve_mib + self.control_plane_reserve_mib + self.runtime_memory_mib


RESOURCE_PROFILES: dict[ResourceProfileName, ResourceProfile] = {
    "development-core-2g": ResourceProfile(
        name="development-core-2g",
        total_ram_mib=2048,
        os_vm_reserve_mib=384,
        db_reserve_mib=512,
        control_plane_reserve_mib=640,
        runtime_workers=1,
        runtime_memory_mib=384,
        cell_headroom_mib=128,
        worker_concurrency=1,
        optional_workers_default=False,
        db_pools={
            "api": 4,
            "runtime": 4,
            "model_gateway": 4,
            "tool_gateway": 4,
            "relay": 2,
            "checkpointer": 2,
        },
        class_limits={
            "run": ResourceClassPolicy(max_concurrency=1, max_per_owner=1, max_queue_depth=4, deadline_s=30.0),
            "tool": ResourceClassPolicy(max_concurrency=2, max_per_owner=1, max_queue_depth=8, deadline_s=15.0),
            "browser": ResourceClassPolicy(max_concurrency=1, max_per_owner=1, max_queue_depth=2, deadline_s=20.0),
            "parser": ResourceClassPolicy(max_concurrency=1, max_per_owner=1, max_queue_depth=2, deadline_s=15.0),
            "build": ResourceClassPolicy(max_concurrency=1, max_per_owner=1, max_queue_depth=2, deadline_s=30.0),
            "embedding": ResourceClassPolicy(max_concurrency=1, max_per_owner=1, max_queue_depth=4, deadline_s=10.0),
        },
        soft_max_jobs=50,
        soft_max_age_s=1800.0,
    ),
    "development-4g": ResourceProfile(
        name="development-4g",
        total_ram_mib=4096,
        os_vm_reserve_mib=512,
        db_reserve_mib=1024,
        control_plane_reserve_mib=1024,
        runtime_workers=1,
        runtime_memory_mib=768,
        cell_headroom_mib=768,
        worker_concurrency=2,
        optional_workers_default=True,
        db_pools={
            "api": 8,
            "runtime": 8,
            "model_gateway": 6,
            "tool_gateway": 6,
            "relay": 3,
            "checkpointer": 4,
        },
        class_limits={
            "run": ResourceClassPolicy(max_concurrency=2, max_per_owner=1, max_queue_depth=8, deadline_s=30.0),
            "tool": ResourceClassPolicy(max_concurrency=4, max_per_owner=2, max_queue_depth=16, deadline_s=15.0),
            "browser": ResourceClassPolicy(max_concurrency=1, max_per_owner=1, max_queue_depth=4, deadline_s=20.0),
            "parser": ResourceClassPolicy(max_concurrency=2, max_per_owner=1, max_queue_depth=4, deadline_s=15.0),
            "build": ResourceClassPolicy(max_concurrency=1, max_per_owner=1, max_queue_depth=4, deadline_s=30.0),
            "embedding": ResourceClassPolicy(max_concurrency=2, max_per_owner=1, max_queue_depth=8, deadline_s=10.0),
        },
        soft_max_jobs=100,
        soft_max_age_s=3600.0,
    ),
    "standard-8g": ResourceProfile(
        name="standard-8g",
        total_ram_mib=8192,
        os_vm_reserve_mib=1024,
        db_reserve_mib=2048,
        control_plane_reserve_mib=1536,
        runtime_workers=2,
        runtime_memory_mib=1024,
        cell_headroom_mib=1536,
        worker_concurrency=2,
        optional_workers_default=True,
        db_pools={
            "api": 16,
            "runtime": 16,
            "model_gateway": 8,
            "tool_gateway": 8,
            "relay": 4,
            "checkpointer": 8,
        },
        class_limits={
            "run": ResourceClassPolicy(max_concurrency=4, max_per_owner=2, max_queue_depth=16, deadline_s=30.0),
            "tool": ResourceClassPolicy(max_concurrency=8, max_per_owner=4, max_queue_depth=32, deadline_s=15.0),
            "browser": ResourceClassPolicy(max_concurrency=2, max_per_owner=1, max_queue_depth=8, deadline_s=20.0),
            "parser": ResourceClassPolicy(max_concurrency=4, max_per_owner=2, max_queue_depth=8, deadline_s=15.0),
            "build": ResourceClassPolicy(max_concurrency=2, max_per_owner=1, max_queue_depth=8, deadline_s=30.0),
            "embedding": ResourceClassPolicy(max_concurrency=4, max_per_owner=2, max_queue_depth=16, deadline_s=10.0),
        },
        soft_max_jobs=200,
        soft_max_age_s=3600.0,
    ),
    "expanded-16g": ResourceProfile(
        name="expanded-16g",
        total_ram_mib=16384,
        os_vm_reserve_mib=1536,
        db_reserve_mib=4096,
        control_plane_reserve_mib=2560,
        runtime_workers=4,
        runtime_memory_mib=2048,
        cell_headroom_mib=3072,
        worker_concurrency=4,
        optional_workers_default=True,
        db_pools={
            "api": 24,
            "runtime": 24,
            "model_gateway": 12,
            "tool_gateway": 12,
            "relay": 8,
            "checkpointer": 12,
        },
        class_limits={
            "run": ResourceClassPolicy(max_concurrency=8, max_per_owner=4, max_queue_depth=32, deadline_s=30.0),
            "tool": ResourceClassPolicy(max_concurrency=16, max_per_owner=8, max_queue_depth=64, deadline_s=15.0),
            "browser": ResourceClassPolicy(max_concurrency=4, max_per_owner=2, max_queue_depth=16, deadline_s=20.0),
            "parser": ResourceClassPolicy(max_concurrency=8, max_per_owner=4, max_queue_depth=16, deadline_s=15.0),
            "build": ResourceClassPolicy(max_concurrency=4, max_per_owner=2, max_queue_depth=16, deadline_s=30.0),
            "embedding": ResourceClassPolicy(max_concurrency=8, max_per_owner=4, max_queue_depth=32, deadline_s=10.0),
        },
        soft_max_jobs=400,
        soft_max_age_s=3600.0,
    ),
}


RESOURCE_PROFILE_ALIASES: dict[str, ResourceProfileName] = {
    "core-2g": "development-core-2g",
    "standard-4g": "development-4g",
    "expanded-8g": "standard-8g",
    "standard-16g": "expanded-16g",
}


def _normalize_profile_name(raw: str) -> ResourceProfileName:
    canonical = RESOURCE_PROFILE_ALIASES.get(raw, raw)
    if canonical not in RESOURCE_PROFILES:
        raise ConfigError(f"unknown AIAGENT_RESOURCE_PROFILE {raw!r}")
    return canonical  # type: ignore[return-value]


def active_resource_profile_name() -> ResourceProfileName:
    raw = os.environ.get("AIAGENT_RESOURCE_PROFILE", "").strip()
    if not raw:
        return DEFAULT_RESOURCE_PROFILE
    return _normalize_profile_name(raw)


def active_resource_profile() -> ResourceProfile:
    return RESOURCE_PROFILES[active_resource_profile_name()]


def db_pool_max_size(role: str, *, default: int | None = None) -> int:
    """Resolve finite DB pool size from env override, active resource profile, or role default."""
    raw = os.environ.get("AIAGENT_DB_POOL_MAX", "").strip()
    if raw:
        if not raw.isascii() or not raw.isdigit() or int(raw) < 1:
            raise ConfigError("AIAGENT_DB_POOL_MAX must be a positive integer")
        return min(int(raw), _MAX_POOL_CAP)
    prof_name = os.environ.get("AIAGENT_RESOURCE_PROFILE", "").strip()
    if prof_name:
        prof = RESOURCE_PROFILES[_normalize_profile_name(prof_name)]
        if role in prof.db_pools:
            return int(prof.db_pools[role])
    if default is not None:
        return max(1, min(default, _MAX_POOL_CAP))
    return RESOURCE_PROFILES[DEFAULT_RESOURCE_PROFILE].db_pools.get(role, 8)


def worker_concurrency_limit(*, default: int = 2) -> int:
    """Resolve worker concurrency bounded by active resource profile and sane finite ceiling."""
    prof_name = os.environ.get("AIAGENT_RESOURCE_PROFILE", "").strip()
    prof = active_resource_profile() if prof_name else None
    raw = os.environ.get("AIAGENT_WORKER_CONCURRENCY", "").strip()
    if raw:
        if not raw.isascii() or not raw.isdigit() or int(raw) < 1:
            raise ConfigError("AIAGENT_WORKER_CONCURRENCY must be a positive integer")
        val = int(raw)
        if prof is not None:
            return max(1, min(val, max(1, prof.worker_concurrency * 2)))
        return max(1, min(val, 16))
    if prof is not None:
        return prof.worker_concurrency
    return max(1, min(default, 16))


def optional_workers_allowed() -> bool:
    """Return whether optional background workers are permitted under the active resource profile."""
    prof = active_resource_profile()
    return prof.optional_workers_default


# --------------------------------------------------------------------------- telemetry (RES-01)


@dataclass(frozen=True, slots=True)
class CgroupMemoryEvents:
    oom: int = 0
    oom_kill: int = 0
    high: int = 0
    max_events: int = 0


@dataclass(frozen=True, slots=True)
class CgroupMemoryStat:
    anon_bytes: int = 0
    file_bytes: int = 0
    kernel_bytes: int = 0
    slab_bytes: int = 0
    sock_bytes: int = 0


@dataclass(frozen=True, slots=True)
class CgroupSnapshot:
    available: bool
    version: Literal["v2", "unavailable"]
    unavailable_reason: str | None = None
    memory_current_bytes: int | None = None
    memory_max_bytes: int | None = None
    memory_events: CgroupMemoryEvents | None = None
    memory_stat: CgroupMemoryStat | None = None
    psi_some_avg10: float | None = None
    psi_full_avg10: float | None = None
    pids_current: int | None = None
    pids_max: int | None = None
    cpu_usage_usec: int | None = None
    cpu_quota_us: int | None = None
    cpu_period_us: int | None = None


@dataclass(frozen=True, slots=True)
class ProcessResourceSnapshot:
    pid: int
    rss_bytes: int | None = None
    pss_bytes: int | None = None
    open_fds: int | None = None
    fd_limit: int | None = None
    child_processes: int | None = None
    threads: int | None = None


@dataclass(frozen=True, slots=True)
class ResourceSnapshot:
    captured_at_epoch: float
    cgroup: CgroupSnapshot
    process: ProcessResourceSnapshot
    host_mem_total_bytes: int | None = None
    host_mem_available_bytes: int | None = None
    memory_source: Literal["cgroup_v2", "proc_meminfo", "process_only", "unavailable"] = "unavailable"
    observed_ram_limit_bytes: int | None = None
    cpu_pct: float | None = None


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _parse_int_or_max(raw: str | None) -> int | None:
    if raw is None:
        return None
    s = raw.strip()
    if not s or s == "max":
        return None
    try:
        v = int(s)
        return v if v >= 0 else None
    except ValueError:
        return None


def _parse_kv_int(text: str | None) -> dict[str, int]:
    out: dict[str, int] = {}
    if not text:
        return out
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            with contextlib.suppress(ValueError):
                out[parts[0]] = int(parts[1])
    return out


def _parse_psi_avg10(text: str | None) -> tuple[float | None, float | None]:
    if not text:
        return None, None
    some_v: float | None = None
    full_v: float | None = None
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        kind = parts[0]
        for token in parts[1:]:
            if token.startswith("avg10="):
                with contextlib.suppress(ValueError):
                    val = float(token.split("=", 1)[1])
                    if kind == "some":
                        some_v = val
                    elif kind == "full":
                        full_v = val
    return some_v, full_v


def read_cgroup_v2(
    *,
    cgroup_root: Path | None = None,
    proc_self_cgroup: Path | None = None,
) -> CgroupSnapshot:
    """Read Linux cgroup v2 memory/cpu/pids/PSI counters without touching secrets or raising on unsupported OS."""
    if cgroup_root is None and sys.platform != "linux":
        return CgroupSnapshot(available=False, version="unavailable", unavailable_reason="UNSUPPORTED_OS")

    root = cgroup_root or Path("/sys/fs/cgroup")
    if not root.is_dir():
        return CgroupSnapshot(available=False, version="unavailable", unavailable_reason="CGROUP_ROOT_MISSING")

    proc_cg_path = proc_self_cgroup or Path("/proc/self/cgroup")
    rel = ""
    cg_text = _read_text(proc_cg_path)
    if cg_text:
        for line in cg_text.splitlines():
            if line.startswith("0::"):
                rel = line[3:].strip().lstrip("/")
                break

    target_dir = (root / rel) if rel else root
    if not (target_dir / "memory.current").is_file() and (root / "memory.current").is_file():
        target_dir = root

    mem_cur = _parse_int_or_max(_read_text(target_dir / "memory.current"))
    if mem_cur is None:
        return CgroupSnapshot(available=False, version="unavailable", unavailable_reason="CGROUP_V2_UNAVAILABLE")

    mem_max = _parse_int_or_max(_read_text(target_dir / "memory.max"))
    ev_map = _parse_kv_int(_read_text(target_dir / "memory.events"))
    stat_map = _parse_kv_int(_read_text(target_dir / "memory.stat"))
    psi_some, psi_full = _parse_psi_avg10(_read_text(target_dir / "memory.pressure"))
    pids_cur = _parse_int_or_max(_read_text(target_dir / "pids.current"))
    pids_max = _parse_int_or_max(_read_text(target_dir / "pids.max"))
    cpu_stat = _parse_kv_int(_read_text(target_dir / "cpu.stat"))
    cpu_quota_us: int | None = None
    cpu_period_us: int | None = None
    cpu_max_raw = _read_text(target_dir / "cpu.max")
    if cpu_max_raw:
        parts = cpu_max_raw.strip().split()
        if len(parts) >= 2:
            cpu_quota_us = _parse_int_or_max(parts[0])
            cpu_period_us = _parse_int_or_max(parts[1])

    return CgroupSnapshot(
        available=True,
        version="v2",
        memory_current_bytes=mem_cur,
        memory_max_bytes=mem_max,
        memory_events=CgroupMemoryEvents(
            oom=ev_map.get("oom", 0),
            oom_kill=ev_map.get("oom_kill", 0),
            high=ev_map.get("high", 0),
            max_events=ev_map.get("max", 0),
        ),
        memory_stat=CgroupMemoryStat(
            anon_bytes=stat_map.get("anon", 0),
            file_bytes=stat_map.get("file", 0),
            kernel_bytes=stat_map.get("kernel", 0),
            slab_bytes=stat_map.get("slab", 0),
            sock_bytes=stat_map.get("sock", 0),
        ),
        psi_some_avg10=psi_some,
        psi_full_avg10=psi_full,
        pids_current=pids_cur,
        pids_max=pids_max,
        cpu_usage_usec=cpu_stat.get("usage_usec"),
        cpu_quota_us=cpu_quota_us,
        cpu_period_us=cpu_period_us,
    )


def _windows_process_rss_bytes() -> int | None:
    if sys.platform != "win32":
        return None
    try:

        class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_uint32),
                ("PageFaultCount", ctypes.c_uint32),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = _PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        psapi = ctypes.windll.psapi  # type: ignore[attr-defined]
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        handle = kernel32.GetCurrentProcess()
        ok = psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
        if ok:
            return int(counters.WorkingSetSize)
    except Exception:
        return None
    return None


def _parse_proc_kb(text: str | None, key: str) -> int | None:
    if not text:
        return None
    prefix = f"{key}:"
    for line in text.splitlines():
        if line.startswith(prefix):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1]) * 1024
    return None


def _count_direct_children(proc_root: Path, parent_pid: int) -> int | None:
    if not proc_root.is_dir():
        return None
    count = 0
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        status_txt = _read_text(entry / "status")
        if not status_txt:
            continue
        for line in status_txt.splitlines():
            if line.startswith("PPid:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit() and int(parts[1]) == parent_pid:
                    count += 1
                break
    return count


def read_process_snapshot(*, proc_root: Path | None = None) -> ProcessResourceSnapshot:
    """Collect current process RSS/PSS/FD/child metrics without double-counting cgroup usage."""
    pid = os.getpid()
    p_root = proc_root or Path("/proc")
    fd_limit: int | None = None
    if _posix_resource is not None and hasattr(_posix_resource, "RLIMIT_NOFILE"):
        with contextlib.suppress(OSError, ValueError):
            soft, _ = _posix_resource.getrlimit(_posix_resource.RLIMIT_NOFILE)
            if soft >= 0:
                fd_limit = int(soft)

    self_dir = p_root / "self"
    if not self_dir.is_dir():
        return ProcessResourceSnapshot(
            pid=pid,
            rss_bytes=_windows_process_rss_bytes(),
            pss_bytes=None,
            open_fds=None,
            fd_limit=fd_limit,
            child_processes=None,
            threads=threading.active_count(),
        )

    status_txt = _read_text(self_dir / "status")
    smaps_txt = _read_text(self_dir / "smaps_rollup")
    rss_bytes = _parse_proc_kb(status_txt, "VmRSS")
    pss_bytes = _parse_proc_kb(smaps_txt, "Pss")
    threads: int | None = None
    if status_txt:
        for line in status_txt.splitlines():
            if line.startswith("Threads:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    threads = int(parts[1])
                break

    open_fds: int | None = None
    fd_dir = self_dir / "fd"
    with contextlib.suppress(OSError):
        if fd_dir.is_dir():
            open_fds = sum(1 for _ in fd_dir.iterdir())

    children = _count_direct_children(p_root, pid)
    return ProcessResourceSnapshot(
        pid=pid,
        rss_bytes=rss_bytes,
        pss_bytes=pss_bytes,
        open_fds=open_fds,
        fd_limit=fd_limit,
        child_processes=children,
        threads=threads if threads is not None else threading.active_count(),
    )


def read_host_meminfo(*, proc_root: Path | None = None) -> tuple[int | None, int | None]:
    p_root = proc_root or Path("/proc")
    txt = _read_text(p_root / "meminfo")
    if not txt:
        return None, None
    return _parse_proc_kb(txt, "MemTotal"), _parse_proc_kb(txt, "MemAvailable")


def collect_resource_snapshot(
    *,
    cgroup_root: Path | None = None,
    proc_root: Path | None = None,
    proc_self_cgroup: Path | None = None,
) -> ResourceSnapshot:
    """Collect a consistent snapshot of cgroup, process, and bounded memory telemetry."""
    cg = read_cgroup_v2(cgroup_root=cgroup_root, proc_self_cgroup=proc_self_cgroup)
    proc = read_process_snapshot(proc_root=proc_root)
    host_total, host_avail = read_host_meminfo(proc_root=proc_root)

    if cg.available:
        mem_source: Literal["cgroup_v2", "proc_meminfo", "process_only", "unavailable"] = "cgroup_v2"
    elif host_total is not None:
        mem_source = "proc_meminfo"
    elif proc.rss_bytes is not None:
        mem_source = "process_only"
    else:
        mem_source = "unavailable"

    candidates = [x for x in (cg.memory_max_bytes, host_total) if x is not None and x > 0]
    observed_limit = min(candidates) if candidates else None

    return ResourceSnapshot(
        captured_at_epoch=time.time(),
        cgroup=cg,
        process=proc,
        host_mem_total_bytes=host_total,
        host_mem_available_bytes=host_avail,
        memory_source=mem_source,
        observed_ram_limit_bytes=observed_limit,
    )


# --------------------------------------------------------------------------- feasibility (RES-02)


@dataclass(frozen=True, slots=True)
class ProfileFeasibility:
    profile: ResourceProfileName
    feasible: bool
    required_mib: int
    observed_mib: int | None
    recommended_profile: ResourceProfileName | None
    action: Literal["ok", "degrade", "refuse"]
    reason: str | None = None


def check_profile_feasibility(prof: ResourceProfile, snapshot: ResourceSnapshot) -> ProfileFeasibility:
    """Verify whether observed cgroup/VM memory meets the profile's minimum operational budget."""
    if snapshot.observed_ram_limit_bytes is None:
        return ProfileFeasibility(
            profile=prof.name,
            feasible=True,
            required_mib=prof.min_required_mib,
            observed_mib=None,
            recommended_profile=prof.name,
            action="ok",
            reason="MEMORY_OBSERVATION_UNAVAILABLE_CONSERVATIVE_CAPS",
        )
    observed_mib = snapshot.observed_ram_limit_bytes // (1024 * 1024)
    if observed_mib >= prof.min_required_mib:
        return ProfileFeasibility(
            profile=prof.name,
            feasible=True,
            required_mib=prof.min_required_mib,
            observed_mib=observed_mib,
            recommended_profile=prof.name,
            action="ok",
            reason=None,
        )
    fitting = [
        p.name
        for p in sorted(RESOURCE_PROFILES.values(), key=lambda x: x.total_ram_mib, reverse=True)
        if observed_mib >= p.min_required_mib
    ]
    rec: ResourceProfileName | None = fitting[0] if fitting else None
    action: Literal["degrade", "refuse"] = "degrade" if rec is not None else "refuse"
    return ProfileFeasibility(
        profile=prof.name,
        feasible=False,
        required_mib=prof.min_required_mib,
        observed_mib=observed_mib,
        recommended_profile=rec,
        action=action,
        reason=f"INSUFFICIENT_RAM_OBSERVED_{observed_mib}MIB_REQUIRES_{prof.min_required_mib}MIB",
    )


def enforce_startup_feasibility(
    component: str,
    *,
    snapshot: ResourceSnapshot | None = None,
) -> ProfileFeasibility:
    """Optionally refuse startup when observed RAM cannot satisfy the minimum control-plane + DB budget."""
    prof = active_resource_profile()
    snap = snapshot or collect_resource_snapshot()
    feas = check_profile_feasibility(prof, snap)
    enforce = os.environ.get("AIAGENT_RESOURCE_ENFORCE_STARTUP", "0").strip() in {"1", "true", "yes"}
    if enforce and not feas.feasible and feas.action == "refuse":
        raise ConfigError(
            f"{component}: resource profile {prof.name} infeasible ({feas.reason}); requires >= {feas.required_mib} MiB"
        )
    return feas


# --------------------------------------------------------------------------- admission + pressure + leak (RES-03..05)


@dataclass(frozen=True, slots=True)
class ResourceLease:
    token: str
    resource_class: ResourceClass
    owner_key: str
    task_id: str
    run_id: str
    lease_epoch: int
    acquired_at: float
    expires_at: float


@dataclass(frozen=True, slots=True)
class GovernorDecision:
    pressure_level: PressureLevel
    usage_ratio: float | None
    draining: bool
    blocked: bool
    block_reason: str | None
    retry_after_s: int | None
    cpu_pct: float | None = None
    fd_ratio: float | None = None


class LeakDetector:
    """Detect sustained post-job / idle baseline growth without flagging cache warmups or single spikes."""

    def __init__(
        self,
        *,
        warmup_jobs: int = 3,
        window_samples: int = 5,
        min_growth_bytes: int = 32 * 1024 * 1024,
        min_growth_ratio: float = 1.25,
        min_fd_growth: int = 32,
        min_child_growth: int = 4,
    ) -> None:
        self._warmup_jobs = max(0, warmup_jobs)
        self._window_samples = max(3, window_samples)
        self._min_growth_bytes = max(1024 * 1024, min_growth_bytes)
        self._min_growth_ratio = max(1.05, min_growth_ratio)
        self._min_fd_growth = max(4, min_fd_growth)
        self._min_child_growth = max(2, min_child_growth)
        self._jobs_processed = 0
        self._idle_rss: collections.deque[int] = collections.deque(maxlen=_DEFAULT_HISTORY_MAX)
        self._idle_fds: collections.deque[int] = collections.deque(maxlen=_DEFAULT_HISTORY_MAX)
        self._idle_children: collections.deque[int] = collections.deque(maxlen=_DEFAULT_HISTORY_MAX)
        self._suspected = False
        self._reason: str | None = None

    @property
    def jobs_processed(self) -> int:
        return self._jobs_processed

    @property
    def suspected(self) -> bool:
        return self._suspected

    @property
    def reason(self) -> str | None:
        return self._reason

    @property
    def baseline_rss_bytes(self) -> int | None:
        return self._idle_rss[0] if self._idle_rss else None

    @property
    def latest_idle_rss_bytes(self) -> int | None:
        return self._idle_rss[-1] if self._idle_rss else None

    def record_job_completed(
        self,
        *,
        rss_bytes: int | None,
        open_fds: int | None,
        inflight_jobs: int,
        child_processes: int | None = None,
    ) -> bool:
        self._jobs_processed += 1
        if self._jobs_processed <= self._warmup_jobs or inflight_jobs > 0:
            return self._suspected

        if rss_bytes is not None and rss_bytes > 0:
            self._idle_rss.append(rss_bytes)
            if len(self._idle_rss) >= self._window_samples:
                tail = list(self._idle_rss)[-self._window_samples :]
                strictly_increasing = all(tail[i] < tail[i + 1] for i in range(len(tail) - 1))
                baseline = self._idle_rss[0]
                growth = tail[-1] - baseline
                if (
                    strictly_increasing
                    and growth >= self._min_growth_bytes
                    and tail[-1] >= baseline * self._min_growth_ratio
                ):
                    self._suspected = True
                    self._reason = "IDLE_BASELINE_RSS_MONOTONIC_GROWTH"

        if open_fds is not None and open_fds >= 0:
            self._idle_fds.append(open_fds)
            if len(self._idle_fds) >= self._window_samples:
                fd_tail = list(self._idle_fds)[-self._window_samples :]
                if (
                    all(fd_tail[i] < fd_tail[i + 1] for i in range(len(fd_tail) - 1))
                    and fd_tail[-1] - self._idle_fds[0] >= self._min_fd_growth
                ):
                    self._suspected = True
                    self._reason = self._reason or "IDLE_FD_MONOTONIC_GROWTH"

        if child_processes is not None and child_processes >= 0:
            self._idle_children.append(child_processes)
            if len(self._idle_children) >= self._window_samples:
                ch_tail = list(self._idle_children)[-self._window_samples :]
                if (
                    all(ch_tail[i] < ch_tail[i + 1] for i in range(len(ch_tail) - 1))
                    and ch_tail[-1] - self._idle_children[0] >= self._min_child_growth
                ):
                    self._suspected = True
                    self._reason = self._reason or "IDLE_CHILD_PROCESS_GROWTH"

        return self._suspected


class ResourceGovernor:
    """Thread-safe resource admission, pressure state machine (with hysteresis/cooldown), and leak monitor."""

    def __init__(
        self,
        profile: ResourceProfile | None = None,
        *,
        snapshot_provider: Callable[[], ResourceSnapshot] | None = None,
        decision_max_age_s: float = 1.0,
    ) -> None:
        self.profile = profile or active_resource_profile()
        self._snapshot_provider = snapshot_provider or collect_resource_snapshot
        self._decision_max_age_s = max(0.0, float(decision_max_age_s))
        self._lock = threading.Lock()
        self._pressure: PressureLevel = "NORMAL"
        self._manual_drain = False
        self._above_soft_streak = 0
        self._above_drain_streak = 0
        self._above_emerg_streak = 0
        self._last_transition_at = 0.0
        self._last_evaluated_at: float | None = None
        self._last_decision: GovernorDecision | None = None
        self._last_oom_total: int | None = None
        self._last_oom_kill_total: int | None = None
        self._last_cpu_usage_usec: int | None = None
        self._last_cpu_sample_at: float | None = None
        self._last_cpu_source_explicit: bool | None = None
        self._last_cpu_pct: float | None = None
        self._last_snapshot: ResourceSnapshot | None = None
        self._history: collections.deque[tuple[float, PressureLevel, float | None]] = collections.deque(
            maxlen=_DEFAULT_HISTORY_MAX
        )
        self._leases: dict[str, ResourceLease] = {}
        self._queued: dict[ResourceClass, int] = {c: 0 for c in RESOURCE_CLASSES}
        self._started_at = time.monotonic()
        self._last_recycle_at: str | None = None
        self._recycle_count = 0
        self.leak_detector = LeakDetector()

    @property
    def is_draining(self) -> bool:
        with self._lock:
            return self._manual_drain or self._pressure in ("DRAINING", "EMERGENCY_STOP")

    def enter_drain(self) -> None:
        """Manually place the governor into draining mode, rejecting new admissions."""
        with self._lock:
            self._manual_drain = True

    def exit_drain(self) -> None:
        """Clear manual draining mode."""
        with self._lock:
            self._manual_drain = False

    def set_queue_depth(self, resource_class: ResourceClass, depth: int) -> None:
        """Set the observed queue depth for `resource_class`."""
        with self._lock:
            self._queued[resource_class] = max(0, int(depth))

    def increment_queue(self, resource_class: ResourceClass, delta: int = 1) -> int:
        """Adjust the tracked queue depth for `resource_class` by `delta` and return the new depth."""
        with self._lock:
            new_val = max(0, self._queued[resource_class] + int(delta))
            self._queued[resource_class] = new_val
            return new_val

    def queue_depth(self, resource_class: ResourceClass) -> int:
        with self._lock:
            return self._queued[resource_class]

    def active_leases(self, resource_class: ResourceClass | None = None, *, now: float | None = None) -> int:
        """Return count of active (non-expired) leases, optionally filtered by `resource_class`."""
        t_now = time.monotonic() if now is None else now
        with self._lock:
            self._reap_expired_locked(t_now)
            if resource_class is None:
                return len(self._leases)
            return sum(1 for ls in self._leases.values() if ls.resource_class == resource_class)

    def _compute_usage_ratio(self, snap: ResourceSnapshot) -> tuple[float | None, bool]:
        """Return (usage_ratio, oom_triggered)."""
        oom_triggered = False
        if snap.cgroup.available and snap.cgroup.memory_events is not None:
            ev = snap.cgroup.memory_events
            if self._last_oom_total is not None and (
                ev.oom > self._last_oom_total or ev.oom_kill > (self._last_oom_kill_total or 0)
            ):
                oom_triggered = True
            self._last_oom_total = ev.oom
            self._last_oom_kill_total = ev.oom_kill

        if (
            snap.cgroup.available
            and snap.cgroup.memory_current_bytes is not None
            and snap.cgroup.memory_max_bytes is not None
            and snap.cgroup.memory_max_bytes > 0
        ):
            return snap.cgroup.memory_current_bytes / snap.cgroup.memory_max_bytes, oom_triggered

        if snap.host_mem_total_bytes and snap.host_mem_available_bytes is not None:
            used = max(0, snap.host_mem_total_bytes - snap.host_mem_available_bytes)
            return used / snap.host_mem_total_bytes, oom_triggered

        if snap.process.rss_bytes is not None:
            budget_bytes = self.profile.runtime_memory_mib * 1024 * 1024
            if budget_bytes > 0:
                return snap.process.rss_bytes / budget_bytes, oom_triggered

        return None, oom_triggered

    def _compute_cpu_pct(
        self, snap: ResourceSnapshot, t_now: float, *, explicit_snapshot: bool = False
    ) -> float | None:
        """Compute CPU percentage from explicit snapshot field or cgroup v2 usage_usec delta."""
        if snap.cpu_pct is not None:
            self._last_cpu_pct = float(snap.cpu_pct)
            self._last_cpu_source_explicit = explicit_snapshot
            return self._last_cpu_pct

        if snap.cgroup.available and snap.cgroup.cpu_usage_usec is not None:
            cur_usec = snap.cgroup.cpu_usage_usec
            prev_usec = self._last_cpu_usage_usec
            prev_t = self._last_cpu_sample_at
            prev_explicit = self._last_cpu_source_explicit
            if prev_explicit is not None and prev_explicit != explicit_snapshot:
                self._last_cpu_usage_usec = cur_usec
                self._last_cpu_sample_at = t_now
                self._last_cpu_source_explicit = explicit_snapshot
                self._last_cpu_pct = None
                return None
            if prev_usec is None or prev_t is None:
                self._last_cpu_usage_usec = cur_usec
                self._last_cpu_sample_at = t_now
                self._last_cpu_source_explicit = explicit_snapshot
                return self._last_cpu_pct
            dt = t_now - prev_t
            if dt < 0.05:
                return self._last_cpu_pct
            delta_usec = cur_usec - prev_usec
            self._last_cpu_usage_usec = cur_usec
            self._last_cpu_sample_at = t_now
            self._last_cpu_source_explicit = explicit_snapshot
            if delta_usec >= 0:
                if (
                    snap.cgroup.cpu_quota_us is not None
                    and snap.cgroup.cpu_period_us is not None
                    and snap.cgroup.cpu_quota_us > 0
                    and snap.cgroup.cpu_period_us > 0
                ):
                    eff_cores = snap.cgroup.cpu_quota_us / snap.cgroup.cpu_period_us
                else:
                    eff_cores = float(os.cpu_count() or 1)
                pct = (delta_usec / (dt * 1_000_000.0 * max(0.01, eff_cores))) * 100.0
                self._last_cpu_pct = pct
                return pct
            return self._last_cpu_pct

        self._last_cpu_pct = None
        self._last_cpu_source_explicit = explicit_snapshot
        return None

    def _compute_fd_pressure(self, snap: ResourceSnapshot) -> tuple[float | None, bool]:
        """Return (fd_ratio, fd_exceeded) from process open_fds against profile and OS limits."""
        open_fds = snap.process.open_fds
        if open_fds is None or open_fds < 0:
            return None, False
        fd_limit = snap.process.fd_limit
        ratio: float | None = None
        exceeded = False
        if fd_limit is not None and fd_limit > 0:
            ratio = open_fds / fd_limit
            if ratio >= self.profile.fd_pressure_ratio:
                exceeded = True
        if self.profile.max_open_fds is not None and open_fds >= self.profile.max_open_fds:
            exceeded = True
            if ratio is None and self.profile.max_open_fds > 0:
                ratio = open_fds / self.profile.max_open_fds
        return ratio, exceeded

    def evaluate(self, snapshot: ResourceSnapshot | None = None, *, now: float | None = None) -> GovernorDecision:
        explicit_snapshot = snapshot is not None
        snap = snapshot or self._snapshot_provider()
        t_now = time.monotonic() if now is None else now
        with self._lock:
            self._last_snapshot = snap
            ratio, oom_triggered = self._compute_usage_ratio(snap)
            cpu_pct = self._compute_cpu_pct(snap, t_now, explicit_snapshot=explicit_snapshot)
            fd_ratio, _ = self._compute_fd_pressure(snap)

            if ratio is None and not oom_triggered:
                self._pressure = "DRAINING" if self._manual_drain else "UNAVAILABLE"
                self._history.append((t_now, self._pressure, None))
                dec = GovernorDecision(
                    pressure_level=self._pressure,
                    usage_ratio=None,
                    draining=self._manual_drain,
                    blocked=False,
                    block_reason="MANUAL_DRAIN" if self._manual_drain else None,
                    retry_after_s=int(max(5, self.profile.cooldown_s)) if self._manual_drain else None,
                    cpu_pct=cpu_pct,
                    fd_ratio=fd_ratio,
                )
                self._last_evaluated_at = t_now
                self._last_decision = dec
                return dec

            r = ratio or 0.0
            if r >= self.profile.emergency_stop_ratio:
                self._above_emerg_streak += 1
            else:
                self._above_emerg_streak = 0
            if r >= self.profile.drain_pressure_ratio:
                self._above_drain_streak += 1
            else:
                self._above_drain_streak = 0
            if r >= self.profile.soft_pressure_ratio:
                self._above_soft_streak += 1
            else:
                self._above_soft_streak = 0

            sustained = max(1, self.profile.sustained_samples)
            if oom_triggered or self._above_emerg_streak >= sustained:
                if self._pressure != "EMERGENCY_STOP":
                    self._pressure = "EMERGENCY_STOP"
                    self._last_transition_at = t_now
            elif self._above_drain_streak >= sustained:
                if self._pressure in ("NORMAL", "UNAVAILABLE", "SOFT_PRESSURE"):
                    self._pressure = "DRAINING"
                    self._last_transition_at = t_now
            elif self._above_soft_streak >= sustained:
                if self._pressure in ("NORMAL", "UNAVAILABLE"):
                    self._pressure = "SOFT_PRESSURE"
                    self._last_transition_at = t_now
            elif self._pressure == "UNAVAILABLE":
                self._pressure = "NORMAL"

            # Hysteresis + cooldown step-down
            if (t_now - self._last_transition_at) >= self.profile.cooldown_s:
                if self._pressure == "EMERGENCY_STOP" and not oom_triggered and r < self.profile.drain_clear_ratio:
                    self._pressure = "DRAINING"
                    self._last_transition_at = t_now
                elif self._pressure == "DRAINING" and r < self.profile.drain_clear_ratio:
                    self._pressure = "SOFT_PRESSURE"
                    self._last_transition_at = t_now
                elif self._pressure == "SOFT_PRESSURE" and r < self.profile.soft_clear_ratio:
                    self._pressure = "NORMAL"
                    self._last_transition_at = t_now

            eff_pressure: PressureLevel = (
                "DRAINING" if self._manual_drain and self._pressure != "EMERGENCY_STOP" else self._pressure
            )
            self._history.append((t_now, eff_pressure, ratio))
            draining = eff_pressure in ("DRAINING", "EMERGENCY_STOP")
            blocked = eff_pressure == "EMERGENCY_STOP"
            reason = (
                "MEMORY_OOM_OR_CRITICAL_PRESSURE"
                if eff_pressure == "EMERGENCY_STOP"
                else (
                    "MANUAL_DRAIN"
                    if self._manual_drain
                    else ("MEMORY_DRAIN_PRESSURE" if eff_pressure == "DRAINING" else None)
                )
            )
            retry_after = int(max(5, self.profile.cooldown_s)) if eff_pressure != "NORMAL" else None
            dec = GovernorDecision(
                pressure_level=eff_pressure,
                usage_ratio=ratio,
                draining=draining,
                blocked=blocked,
                block_reason=reason,
                retry_after_s=retry_after,
                cpu_pct=cpu_pct,
                fd_ratio=fd_ratio,
            )
            self._last_evaluated_at = t_now
            self._last_decision = dec
            return dec

    def current_decision(self, *, max_age_s: float | None = None, now: float | None = None) -> GovernorDecision:
        eff_max_age = self._decision_max_age_s if max_age_s is None else max(0.0, float(max_age_s))
        t_now = time.monotonic() if now is None else now
        with self._lock:
            if (
                self._last_decision is not None
                and self._last_evaluated_at is not None
                and 0.0 <= (t_now - self._last_evaluated_at) <= eff_max_age
            ):
                return self._last_decision
        return self.evaluate(now=t_now)

    def _reap_expired_locked(self, t_now: float) -> int:
        expired = [tok for tok, lease in self._leases.items() if lease.expires_at <= t_now]
        for tok in expired:
            self._leases.pop(tok, None)
        return len(expired)

    def reap_expired(self, *, now: float | None = None) -> int:
        t_now = time.monotonic() if now is None else now
        with self._lock:
            return self._reap_expired_locked(t_now)

    def can_claim(self, *, now: float | None = None) -> tuple[bool, str]:
        decision = self.evaluate(now=now)
        if decision.pressure_level in ("DRAINING", "EMERGENCY_STOP"):
            return False, decision.block_reason or f"PRESSURE_{decision.pressure_level}"
        return True, "OK"

    def admit(
        self,
        resource_class: ResourceClass,
        *,
        owner_key: str,
        task_id: str,
        run_id: str,
        lease_epoch: int,
        deadline_s: float | None = None,
        now: float | None = None,
        max_age_s: float | None = None,
        refresh: bool = True,
        queue_depth: int | None = None,
    ) -> ResourceLease:
        """Reserve an ownership-bound slot for `resource_class`, refreshing stale pressure automatically."""
        policy = self.profile.class_limits[resource_class]
        t_now = time.monotonic() if now is None else now
        eff_deadline = policy.deadline_s if deadline_s is None else max(0.5, float(deadline_s))

        if refresh:
            self.current_decision(max_age_s=max_age_s, now=t_now)

        with self._lock:
            self._reap_expired_locked(t_now)
            if self._pressure == "EMERGENCY_STOP":
                raise ResourceExhaustedError(
                    "MEMORY_EMERGENCY_STOP",
                    retry_after_s=int(max(5, self.profile.cooldown_s)),
                    pressure_level=self._pressure,
                    http_status=503,
                )
            if self._manual_drain:
                raise ResourceExhaustedError(
                    "MANUAL_DRAIN",
                    retry_after_s=int(max(5, self.profile.cooldown_s)),
                    pressure_level="DRAINING",
                    http_status=429,
                )
            if self._pressure == "DRAINING":
                raise ResourceExhaustedError(
                    "WORKER_DRAINING_HIGH_PRESSURE",
                    retry_after_s=int(max(5, self.profile.cooldown_s)),
                    pressure_level=self._pressure,
                    http_status=429,
                )
            if self._pressure == "SOFT_PRESSURE" and resource_class in HEAVY_RESOURCE_CLASSES:
                raise ResourceExhaustedError(
                    f"SOFT_PRESSURE_THROTTLED:{resource_class}",
                    retry_after_s=int(max(3, self.profile.cooldown_s // 2)),
                    pressure_level=self._pressure,
                    http_status=429,
                )

            if self._last_snapshot is not None:
                _, fd_exceeded = self._compute_fd_pressure(self._last_snapshot)
                if fd_exceeded:
                    raise ResourceExhaustedError(
                        "FD_LIMIT_PRESSURE",
                        retry_after_s=int(max(5, self.profile.cooldown_s)),
                        pressure_level=self._pressure,
                        http_status=429,
                    )

            if self._last_cpu_pct is not None and self._last_cpu_pct >= self.profile.max_cpu_pct:
                raise ResourceExhaustedError(
                    "CPU_PRESSURE_LIMIT",
                    retry_after_s=int(max(3, self.profile.cooldown_s // 2)),
                    pressure_level=self._pressure,
                    http_status=429,
                )

            eff_queue = self._queued[resource_class] if queue_depth is None else max(0, int(queue_depth))
            if eff_queue >= policy.max_queue_depth:
                raise ResourceExhaustedError(
                    f"QUEUE_DEPTH_LIMIT:{resource_class}",
                    retry_after_s=2,
                    pressure_level=self._pressure,
                    http_status=429,
                )

            class_leases = [ls for ls in self._leases.values() if ls.resource_class == resource_class]
            if len(class_leases) >= policy.max_concurrency:
                raise ResourceExhaustedError(
                    f"CLASS_CONCURRENCY_LIMIT:{resource_class}",
                    retry_after_s=2,
                    pressure_level=self._pressure,
                    http_status=429,
                )
            owner_leases = [ls for ls in class_leases if ls.owner_key == owner_key]
            if len(owner_leases) >= policy.max_per_owner:
                raise ResourceExhaustedError(
                    f"OWNER_FAIRNESS_LIMIT:{resource_class}",
                    retry_after_s=2,
                    pressure_level=self._pressure,
                    http_status=429,
                )

            token = uuid.uuid4().hex
            lease = ResourceLease(
                token=token,
                resource_class=resource_class,
                owner_key=owner_key,
                task_id=task_id,
                run_id=run_id,
                lease_epoch=lease_epoch,
                acquired_at=t_now,
                expires_at=t_now + eff_deadline,
            )
            self._leases[token] = lease
            return lease

    @contextlib.contextmanager
    def lease(
        self,
        resource_class: ResourceClass,
        *,
        owner_key: str,
        task_id: str,
        run_id: str,
        lease_epoch: int,
        deadline_s: float | None = None,
        now: float | None = None,
        max_age_s: float | None = None,
        refresh: bool = True,
        queue_depth: int | None = None,
    ) -> Iterator[ResourceLease]:
        """Context manager that admits a slot and guarantees release even if the work raises."""
        acquired = self.admit(
            resource_class,
            owner_key=owner_key,
            task_id=task_id,
            run_id=run_id,
            lease_epoch=lease_epoch,
            deadline_s=deadline_s,
            now=now,
            max_age_s=max_age_s,
            refresh=refresh,
            queue_depth=queue_depth,
        )
        try:
            yield acquired
        finally:
            self.release(acquired, run_id=run_id, lease_epoch=lease_epoch)

    def renew_lease(
        self,
        lease: ResourceLease,
        *,
        extend_s: float,
        run_id: str | None = None,
        lease_epoch: int | None = None,
        now: float | None = None,
    ) -> ResourceLease | None:
        """Extend an active lease's TTL if ownership matches and it has not expired."""
        t_now = time.monotonic() if now is None else now
        ext = max(0.5, float(extend_s))
        with self._lock:
            self._reap_expired_locked(t_now)
            existing = self._leases.get(lease.token)
            if existing is None:
                return None
            if run_id is not None and existing.run_id != run_id:
                return None
            if lease_epoch is not None and existing.lease_epoch != lease_epoch:
                return None
            updated = ResourceLease(
                token=existing.token,
                resource_class=existing.resource_class,
                owner_key=existing.owner_key,
                task_id=existing.task_id,
                run_id=existing.run_id,
                lease_epoch=existing.lease_epoch,
                acquired_at=existing.acquired_at,
                expires_at=t_now + ext,
            )
            self._leases[existing.token] = updated
            return updated

    def release(
        self,
        lease: ResourceLease,
        *,
        run_id: str | None = None,
        lease_epoch: int | None = None,
    ) -> bool:
        """Release a slot only when the caller matches the lease's run/epoch ownership."""
        with self._lock:
            existing = self._leases.get(lease.token)
            if existing is None:
                return False
            if run_id is not None and existing.run_id != run_id:
                return False
            if lease_epoch is not None and existing.lease_epoch != lease_epoch:
                return False
            self._leases.pop(lease.token, None)
            return True

    def should_recycle(self, *, now: float | None = None) -> tuple[bool, str | None]:
        """Decide whether a worker should perform a safe graceful drain & exit, avoiding restart storms."""
        t_now = time.monotonic() if now is None else now
        decision = self.evaluate(now=t_now)
        with self._lock:
            uptime = t_now - self._started_at
            if decision.pressure_level == "EMERGENCY_STOP":
                return True, "PRESSURE_EMERGENCY_STOP"
            if uptime < self.profile.min_uptime_before_recycle_s:
                return False, None
            if decision.pressure_level == "DRAINING":
                return True, "PRESSURE_DRAINING"
            if self.leak_detector.suspected:
                return True, self.leak_detector.reason or "LEAK_SUSPECTED"
            if self.leak_detector.jobs_processed >= self.profile.soft_max_jobs:
                return True, "SOFT_MAX_JOBS"
            if uptime >= self.profile.soft_max_age_s:
                return True, "SOFT_MAX_AGE"
            return False, None

    def mark_recycle(self) -> None:
        with self._lock:
            self._recycle_count += 1
            self._last_recycle_at = datetime.now(UTC).isoformat()

    def record_job_completed(self, *, inflight_jobs: int, snapshot: ResourceSnapshot | None = None) -> bool:
        snap = snapshot or self._snapshot_provider()
        with self._lock:
            self._last_snapshot = snap
            return self.leak_detector.record_job_completed(
                rss_bytes=snap.process.rss_bytes,
                open_fds=snap.process.open_fds,
                child_processes=snap.process.child_processes,
                inflight_jobs=inflight_jobs,
            )

    def projection(self, *, role: str = "api", snapshot: ResourceSnapshot | None = None) -> dict[str, Any]:
        """Build a secret-free resource governance projection for control/UI consumption (RES-07 / AI-04)."""
        snap = snapshot or self._snapshot_provider()
        decision = self.evaluate(snap)
        feas = check_profile_feasibility(self.profile, snap)
        with self._lock:
            self._reap_expired_locked(time.monotonic())
            admission_summary = {
                cls: {
                    "active": sum(1 for ls in self._leases.values() if ls.resource_class == cls),
                    "limit": self.profile.class_limits[cls].max_concurrency,
                    "perOwnerLimit": self.profile.class_limits[cls].max_per_owner,
                    "queued": self._queued[cls],
                }
                for cls in RESOURCE_CLASSES
            }
            ev = snap.cgroup.memory_events
            return {
                "schemaVersion": "1.0",
                "resourceProfile": self.profile.name,
                "securityProfile": security_profile(),
                "pressureLevel": decision.pressure_level,
                "draining": decision.draining,
                "blocked": decision.blocked,
                "blockReason": decision.block_reason,
                "recovery": {
                    "status": "DRAINING" if decision.draining else "STEADY",
                    "action": "SAFE_RECYCLE" if decision.draining else None,
                    "retryAfterSeconds": decision.retry_after_s,
                    "lastRecycleAt": self._last_recycle_at,
                    "recycleCount": self._recycle_count,
                },
                "memory": {
                    "currentBytes": snap.cgroup.memory_current_bytes,
                    "maxBytes": snap.cgroup.memory_max_bytes,
                    "usageRatio": round(decision.usage_ratio, 4) if decision.usage_ratio is not None else None,
                    "budgetMib": self.profile.effective_budget_mib,
                    "source": snap.memory_source,
                    "processRssBytes": snap.process.rss_bytes,
                    "processPssBytes": snap.process.pss_bytes,
                    "oomEvents": ev.oom if ev is not None else None,
                    "oomKillEvents": ev.oom_kill if ev is not None else None,
                },
                "process": {
                    "openFds": snap.process.open_fds,
                    "fdLimit": snap.process.fd_limit,
                    "childProcesses": snap.process.child_processes,
                    "threads": snap.process.threads,
                    "cpuPct": round(self._last_cpu_pct, 2) if self._last_cpu_pct is not None else None,
                },
                "pools": {
                    "dbPoolMax": db_pool_max_size(role),
                    "checkpointerPoolMax": self.profile.db_pools.get("checkpointer", 2),
                },
                "admission": admission_summary,
                "leakMonitor": {
                    "suspected": self.leak_detector.suspected,
                    "reason": self.leak_detector.reason,
                    "baselineRssBytes": self.leak_detector.baseline_rss_bytes,
                    "latestIdleRssBytes": self.leak_detector.latest_idle_rss_bytes,
                    "jobsProcessed": self.leak_detector.jobs_processed,
                },
                "feasibility": {
                    "feasible": feas.feasible,
                    "requiredMib": feas.required_mib,
                    "observedMib": feas.observed_mib,
                    "recommendedProfile": feas.recommended_profile,
                    "action": feas.action,
                    "reason": feas.reason,
                },
            }


def build_resource_projection(
    *,
    governor: ResourceGovernor | None = None,
    role: str = "api",
    snapshot: ResourceSnapshot | None = None,
) -> dict[str, Any]:
    gov = governor or ResourceGovernor()
    return gov.projection(role=role, snapshot=snapshot)


def _git_head_sha() -> str | None:
    git_bin = shutil.which("git")
    if not git_bin:
        return None
    try:
        out = subprocess.check_output(  # noqa: S603
            [git_bin, "rev-parse", "HEAD"], stderr=subprocess.DEVNULL, text=True, timeout=3
        )
        return out.strip() or None
    except Exception:
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aiagent_core.resources")
    sub = parser.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("measure", help="Emit secret-free resource snapshot and profile feasibility JSON")
    m.add_argument("--role", default="api")
    ns = parser.parse_args(argv)
    if ns.cmd == "measure":
        gov = ResourceGovernor()
        report = {
            "measuredAt": datetime.now(UTC).isoformat(),
            "gitSha": _git_head_sha(),
            "platform": sys.platform,
            "projection": gov.projection(role=ns.role),
        }
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
