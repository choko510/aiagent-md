"""Real Full-Stack Docker Compose Resource Benchmark Runner (R1-07 / R2-06).

Measures real resource consumption against a live Docker Compose stack across
`core-2g`, `standard-4g`, and `expanded-8g` profiles (usable in CI on `ubuntu-24.04`
and locally by operators):

- Explicit benchmark classification enum/labels (`BenchmarkClass`) in JSON output
- Startup latency to `/readyz`
- Idle baseline, continuous peak sampling (1-2s background thread during active
  workload), active workload phases, and post-idle reclaim snapshots
- Real mixed workload mode (`--workload-mode mixed`):
  - Agent / API Task + Memory workload (owner bootstrap/auth, task create,
    encrypted memory source artifact put via `api -> model-gateway` RPC,
    memory create/retrieve/delete + tombstone log integrity)
  - Sandbox workload (real `tool-gateway -> cell` signed `exec.run` + cleanup)
  - Browser workload (real on-demand Chromium via `tool-gateway -> cell` with
    cgroup v2, session close, and post-idle `chromiumInCell == 0` reclaim check)
  - Concurrent workload (1 task, 2 concurrent tasks, and backpressure check
    exceeding profile concurrency limit)
- Per-container `docker stats` (CPU %, memory usage/limit, network Rx/Tx, block I/O, PIDs)
- Per-container `/proc/1/smaps_rollup` / `/proc/1/status` RSS/PSS/Threads and
  cgroup v2 `memory.current`/`memory.peak`/`memory.max`
- PostgreSQL container memory, active connections, and `pg_stat_database` txns
- Strict Honesty: any metric that cannot be measured emits `"NOT_VERIFIED"`
  (or `UNAVAILABLE` for legacy parser compatibility) — NEVER padded with `0`.

All parsers, sampler aggregation, and report builders are pure Python so unit
tests verify every schema invariant and zero-fabrication rule without Docker.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

UNAVAILABLE = "unavailable_in_environment"
NOT_VERIFIED = "NOT_VERIFIED"


class BenchmarkClass(StrEnum):
    """Canonical benchmark workload classification labels (R2-06)."""

    COMPONENT_MICROBENCHMARK = "COMPONENT_MICROBENCHMARK"
    IDLE_STACK_BENCHMARK = "IDLE_STACK_BENCHMARK"
    HTTP_READ_BENCHMARK = "HTTP_READ_BENCHMARK"
    AGENT_WORKLOAD_BENCHMARK = "AGENT_WORKLOAD_BENCHMARK"
    BROWSER_WORKLOAD_BENCHMARK = "BROWSER_WORKLOAD_BENCHMARK"
    SANDBOX_WORKLOAD_BENCHMARK = "SANDBOX_WORKLOAD_BENCHMARK"
    MEMORY_WORKLOAD_BENCHMARK = "MEMORY_WORKLOAD_BENCHMARK"
    CONCURRENT_WORKLOAD_BENCHMARK = "CONCURRENT_WORKLOAD_BENCHMARK"
    MIXED_WORKLOAD_SOAK = "MIXED_WORKLOAD_SOAK"


BENCHMARK_CLASSIFICATIONS: tuple[str, ...] = tuple(c.value for c in BenchmarkClass)

PROFILE_CONCURRENCY_LIMITS: dict[str, int] = {
    "core-2g": 2,
    "standard-4g": 4,
    "expanded-8g": 8,
}

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PROFILE_OVERLAY_MAP: dict[str, str] = {
    "core-2g": "deploy/compose/compose.core-2g.yaml",
    "standard-4g": "deploy/compose/compose.standard-4g.yaml",
    "expanded-8g": "deploy/compose/compose.expanded-8g.yaml",
}

_SIZE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]*)\s*$")
_UNIT_MULTIPLIERS: dict[str, int] = {
    "": 1,
    "b": 1,
    "kb": 1_000,
    "kib": 1024,
    "k": 1024,
    "mb": 1_000_000,
    "mib": 1024**2,
    "m": 1024**2,
    "gb": 1_000_000_000,
    "gib": 1024**3,
    "g": 1024**3,
    "tb": 1_000_000_000_000,
    "tib": 1024**4,
    "t": 1024**4,
}


# ---------------------------------------------------------------------------
# Pure-Python parsers & peak aggregation (unit-testable without Docker daemon)
# ---------------------------------------------------------------------------


def parse_human_bytes(raw: str | None) -> int | None:
    """Parse Docker human-readable byte strings (e.g. '128.5MiB', '2.0GB', '0B') into integer bytes."""
    if raw is None:
        return None
    text = raw.strip()
    if not text or text in ("--", "N/A", "n/a"):
        return None
    m = _SIZE_RE.match(text)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).lower()
    mult = _UNIT_MULTIPLIERS.get(unit)
    if mult is None:
        return None
    return round(val * mult)


def _parse_pair_bytes(raw: str | None) -> tuple[int | None, int | None]:
    if not raw or "/" not in raw:
        return None, None
    left, right = raw.split("/", 1)
    return parse_human_bytes(left), parse_human_bytes(right)


def _parse_percent(raw: str | None) -> float | None:
    if not raw:
        return None
    text = raw.strip().rstrip("%").strip()
    if not text or text in ("--", "N/A"):
        return None
    try:
        return round(float(text), 4)
    except ValueError:
        return None


def parse_docker_stats_line(line: str) -> dict[str, Any] | None:
    """Parse one JSON line from `docker stats --no-stream --format '{{json .}}'`."""
    text = line.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    mem_used, mem_limit = _parse_pair_bytes(str(obj.get("MemUsage", "")))
    net_rx, net_tx = _parse_pair_bytes(str(obj.get("NetIO", "")))
    blk_read, blk_write = _parse_pair_bytes(str(obj.get("BlockIO", "")))
    pids_raw = str(obj.get("PIDs", "")).strip()
    pids: int | None
    try:
        pids = int(pids_raw) if pids_raw and pids_raw != "--" else None
    except ValueError:
        pids = None
    return {
        "containerId": str(obj.get("ID") or ""),
        "name": str(obj.get("Name") or ""),
        "cpuPercent": _parse_percent(str(obj.get("CPUPerc", ""))),
        "memUsedBytes": mem_used,
        "memLimitBytes": mem_limit,
        "memPercent": _parse_percent(str(obj.get("MemPerc", ""))),
        "netRxBytes": net_rx,
        "netTxBytes": net_tx,
        "blockReadBytes": blk_read,
        "blockWriteBytes": blk_write,
        "pids": pids,
    }


def parse_cgroup_memory_metrics(
    current_raw: str | None,
    peak_raw: str | None,
    max_raw: str | None,
) -> dict[str, int | str | None]:
    """Parse cgroup v2 memory.current / memory.peak / memory.max without fabricating zeros."""

    def _parse_one(val: str | None) -> int | str | None:
        if val is None:
            return None
        s = val.strip()
        if not s:
            return None
        if s == "max":
            return "unlimited"
        try:
            return int(s)
        except ValueError:
            return None

    return {
        "memoryCurrentBytes": _parse_one(current_raw),
        "memoryPeakBytes": _parse_one(peak_raw),
        "memoryMaxBytes": _parse_one(max_raw),
    }


def parse_proc_rss_pss(smaps_rollup_text: str | None, status_text: str | None) -> dict[str, int | None]:
    """Parse RSS and PSS bytes from Linux `/proc/<pid>/smaps_rollup` and `/proc/<pid>/status`."""
    rss_bytes: int | None = None
    pss_bytes: int | None = None
    if smaps_rollup_text:
        for line in smaps_rollup_text.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                if parts[0] == "Rss:":
                    rss_bytes = int(parts[1]) * 1024
                elif parts[0] == "Pss:":
                    pss_bytes = int(parts[1]) * 1024
    if rss_bytes is None and status_text:
        for line in status_text.splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    rss_bytes = int(parts[1]) * 1024
                    break
    return {"rssBytes": rss_bytes, "pssBytes": pss_bytes}


def parse_proc_threads(status_text: str | None) -> int | None:
    """Parse `Threads:` count from Linux `/proc/<pid>/status` without fabricating zeros."""
    if not status_text:
        return None
    for line in status_text.splitlines():
        if line.startswith("Threads:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1])
    return None


def parse_pg_stat_database_row(raw_line: str | None) -> dict[str, int | None]:
    """Parse `psql -t -A -F '|'` output for `numbackends|xact_commit|xact_rollback|tup_fetched|blks_read|blks_hit`."""
    empty: dict[str, int | None] = {
        "activeConnections": None,
        "xactCommit": None,
        "xactRollback": None,
        "tupFetched": None,
        "blksRead": None,
        "blksHit": None,
    }
    if not raw_line:
        return empty
    line = raw_line.strip().splitlines()[0].strip() if raw_line.strip() else ""
    parts = [p.strip() for p in line.split("|")]
    if len(parts) < 6:
        return empty

    def _to_int(s: str) -> int | None:
        try:
            return int(s)
        except ValueError:
            return None

    return {
        "activeConnections": _to_int(parts[0]),
        "xactCommit": _to_int(parts[1]),
        "xactRollback": _to_int(parts[2]),
        "tupFetched": _to_int(parts[3]),
        "blksRead": _to_int(parts[4]),
        "blksHit": _to_int(parts[5]),
    }


def parse_llm_usage_row(raw_line: str | None, *, source: str) -> dict[str, Any]:
    """Parse `calls|input_tokens|output_tokens` from Postgres `agent.model_attempts`."""
    if not raw_line or not raw_line.strip():
        return {
            "source": source,
            "executedCalls": UNAVAILABLE,
            "inputTokens": UNAVAILABLE,
            "outputTokens": UNAVAILABLE,
            "totalTokens": UNAVAILABLE,
        }
    parts = [p.strip() for p in raw_line.strip().splitlines()[0].split("|")]
    if len(parts) < 3:
        return {
            "source": source,
            "executedCalls": UNAVAILABLE,
            "inputTokens": UNAVAILABLE,
            "outputTokens": UNAVAILABLE,
            "totalTokens": UNAVAILABLE,
        }
    try:
        calls = int(parts[0])
        in_tok = int(parts[1])
        out_tok = int(parts[2])
    except ValueError:
        return {
            "source": source,
            "executedCalls": UNAVAILABLE,
            "inputTokens": UNAVAILABLE,
            "outputTokens": UNAVAILABLE,
            "totalTokens": UNAVAILABLE,
        }
    return {
        "source": source,
        "executedCalls": calls,
        "inputTokens": in_tok,
        "outputTokens": out_tok,
        "totalTokens": in_tok + out_tok,
    }


def parse_docker_inspect_containers(raw_json: str) -> list[dict[str, Any]]:
    """Parse `docker inspect <ids...>` JSON array into OOMKilled/restart/status records."""
    try:
        data = json.loads(raw_json)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        raw_state = item.get("State")
        state: dict[str, Any] = raw_state if isinstance(raw_state, dict) else {}
        raw_config = item.get("Config")
        config: dict[str, Any] = raw_config if isinstance(raw_config, dict) else {}
        raw_labels = config.get("Labels")
        labels: dict[str, Any] = raw_labels if isinstance(raw_labels, dict) else {}
        out.append(
            {
                "name": str(item.get("Name") or "").lstrip("/"),
                "service": str(labels.get("com.docker.compose.service") or ""),
                "image": str(config.get("Image") or ""),
                "status": str(state.get("Status") or ""),
                "oomKilled": bool(state.get("OOMKilled", False)),
                "restartCount": int(item.get("RestartCount", 0) or 0),
                "exitCode": int(state.get("ExitCode", 0) or 0),
            }
        )
    return out


def parse_docker_image_inspect(raw_json: str) -> list[dict[str, Any]]:
    """Parse `docker image inspect <images...>` JSON array into exact byte sizes."""
    try:
        data = json.loads(raw_json)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        raw_tags = item.get("RepoTags")
        tags: list[Any] = raw_tags if isinstance(raw_tags, list) else []
        size_raw = item.get("Size")
        out.append(
            {
                "id": str(item.get("Id") or ""),
                "repoTags": [str(t) for t in tags],
                "sizeBytes": int(size_raw) if isinstance(size_raw, int) else None,
            }
        )
    return out


def parse_docker_system_df(raw_lines: str) -> list[dict[str, Any]]:
    """Parse newline-delimited JSON from `docker system df --format '{{json .}}'`."""
    rows: list[dict[str, Any]] = []
    for line in raw_lines.splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except ValueError:
            continue
        if isinstance(obj, dict):
            rows.append(
                {
                    "type": str(obj.get("Type") or ""),
                    "totalCount": str(obj.get("TotalCount") or ""),
                    "active": str(obj.get("Active") or ""),
                    "sizeRaw": str(obj.get("Size") or ""),
                    "sizeBytes": parse_human_bytes(str(obj.get("Size") or "")),
                    "reclaimableRaw": str(obj.get("Reclaimable") or ""),
                }
            )
    return rows


def parse_daemon_rss_kb(ps_output: str | None) -> int | str:
    """Parse `ps -o rss= -C dockerd` output into bytes, or UNAVAILABLE (never 0)."""
    if not ps_output:
        return UNAVAILABLE
    total_kb = 0
    found = False
    for line in ps_output.splitlines():
        tok = line.strip()
        if tok.isdigit():
            total_kb += int(tok)
            found = True
    if not found or total_kb <= 0:
        return UNAVAILABLE
    return total_kb * 1024


def parse_pgrep_count(stdout: str, returncode: int) -> int | str:
    """Parse `pgrep -c <pattern>` result: rc=0 -> int, rc=1 -> 0 matches, else UNAVAILABLE."""
    if returncode == 1:
        return 0
    if returncode == 0:
        tok = stdout.strip().splitlines()[0].strip() if stdout.strip() else ""
        if tok.isdigit():
            return int(tok)
    return UNAVAILABLE


def compute_latency_percentiles(latencies_ms: list[float]) -> dict[str, float | str]:
    """Compute p50/p95 latencies in milliseconds, or NOT_VERIFIED if empty (never padded with 0)."""
    if not latencies_ms:
        return {"p50": NOT_VERIFIED, "p95": NOT_VERIFIED, "sampleCount": 0, "status": NOT_VERIFIED}
    lats = sorted(latencies_ms)
    p50 = round(lats[len(lats) // 2], 4)
    p95 = round(lats[min(len(lats) - 1, int(len(lats) * 0.95))], 4)
    return {"p50": p50, "p95": p95, "sampleCount": len(lats), "status": "VERIFIED"}


def compute_task_success_rate(succeeded: int, attempted: int) -> float | str:
    """Compute task success rate in [0.0, 1.0], or NOT_VERIFIED when zero tasks were attempted."""
    if attempted <= 0:
        return NOT_VERIFIED
    return round(succeeded / attempted, 4)


def _max_or_not_verified(values: list[int | float]) -> int | float | str:
    if not values:
        return NOT_VERIFIED
    return max(values)


def _is_real_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_real_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def aggregate_continuous_samples(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate time-series resource samples into true peak metrics without fabricating zeros."""
    if not samples:
        return {
            "status": NOT_VERIFIED,
            "sampleCount": 0,
            "peakTotalContainerMemUsedBytes": NOT_VERIFIED,
            "peakTotalCgroupCurrentBytes": NOT_VERIFIED,
            "peakTotalCgroupPeakBytes": NOT_VERIFIED,
            "peakTotalRssBytes": NOT_VERIFIED,
            "peakTotalPssBytes": NOT_VERIFIED,
            "peakTotalCpuPercent": NOT_VERIFIED,
            "peakTotalPids": NOT_VERIFIED,
            "peakTotalThreads": NOT_VERIFIED,
            "peakProcessCounts": {
                "chromiumInToolGateway": NOT_VERIFIED,
                "chromiumInCell": NOT_VERIFIED,
                "sandboxSupervisorInCell": NOT_VERIFIED,
            },
            "peakPostgresActiveConnections": NOT_VERIFIED,
            "postgresTxnsDelta": {
                "xactCommit": NOT_VERIFIED,
                "xactRollback": NOT_VERIFIED,
            },
            "ioDelta": {
                "netRxBytes": NOT_VERIFIED,
                "netTxBytes": NOT_VERIFIED,
                "blockReadBytes": NOT_VERIFIED,
                "blockWriteBytes": NOT_VERIFIED,
            },
            "perContainerPeaks": {},
        }

    total_mem_series: list[int] = []
    total_cg_cur_series: list[int] = []
    total_cg_peak_series: list[int] = []
    total_rss_series: list[int] = []
    total_pss_series: list[int] = []
    total_cpu_series: list[float] = []
    total_pids_series: list[int] = []
    total_threads_series: list[int] = []

    proc_peaks: dict[str, list[int]] = {
        "chromiumInToolGateway": [],
        "chromiumInCell": [],
        "sandboxSupervisorInCell": [],
    }
    pg_conns: list[int] = []
    pg_commits: list[int] = []
    pg_rollbacks: list[int] = []

    per_container_raw: dict[str, dict[str, list[int | float]]] = {}
    io_first: dict[str, dict[str, int]] = {}
    io_last: dict[str, dict[str, int]] = {}

    for sample in samples:
        containers = sample.get("containers") or []
        s_mem: list[int] = []
        s_cg_cur: list[int] = []
        s_cg_peak: list[int] = []
        s_rss: list[int] = []
        s_pss: list[int] = []
        s_cpu: list[float] = []
        s_pids: list[int] = []
        s_threads: list[int] = []

        for c in containers:
            if not isinstance(c, dict):
                continue
            cname = str(c.get("name") or c.get("containerId") or "unknown")
            bucket = per_container_raw.setdefault(
                cname,
                {
                    "memUsedBytes": [],
                    "cgroupMemoryCurrentBytes": [],
                    "cgroupMemoryPeakBytes": [],
                    "rssBytes": [],
                    "pssBytes": [],
                    "cpuPercent": [],
                    "pids": [],
                    "threads": [],
                },
            )
            mem_used = c.get("memUsedBytes")
            if _is_real_int(mem_used):
                s_mem.append(mem_used)
                bucket["memUsedBytes"].append(mem_used)

            cpu = c.get("cpuPercent")
            if _is_real_num(cpu):
                s_cpu.append(float(cpu))
                bucket["cpuPercent"].append(float(cpu))

            pids = c.get("pids")
            if _is_real_int(pids):
                s_pids.append(pids)
                bucket["pids"].append(pids)

            cg = c.get("cgroup") or {}
            cg_cur = cg.get("memoryCurrentBytes")
            if _is_real_int(cg_cur):
                s_cg_cur.append(cg_cur)
                bucket["cgroupMemoryCurrentBytes"].append(cg_cur)
            cg_pk = cg.get("memoryPeakBytes")
            if _is_real_int(cg_pk):
                s_cg_peak.append(cg_pk)
                bucket["cgroupMemoryPeakBytes"].append(cg_pk)

            pr = c.get("proc") or {}
            rss = pr.get("rssBytes")
            if _is_real_int(rss):
                s_rss.append(rss)
                bucket["rssBytes"].append(rss)
            pss = pr.get("pssBytes")
            if _is_real_int(pss):
                s_pss.append(pss)
                bucket["pssBytes"].append(pss)
            threads = pr.get("threads")
            if _is_real_int(threads):
                s_threads.append(threads)
                bucket["threads"].append(threads)

            for io_key in ("netRxBytes", "netTxBytes", "blockReadBytes", "blockWriteBytes"):
                io_val = c.get(io_key)
                if _is_real_int(io_val):
                    io_first.setdefault(cname, {}).setdefault(io_key, io_val)
                    io_last.setdefault(cname, {})[io_key] = io_val

        if s_mem:
            total_mem_series.append(sum(s_mem))
        if s_cg_cur:
            total_cg_cur_series.append(sum(s_cg_cur))
        if s_cg_peak:
            total_cg_peak_series.append(sum(s_cg_peak))
        if s_rss:
            total_rss_series.append(sum(s_rss))
        if s_pss:
            total_pss_series.append(sum(s_pss))
        if s_cpu:
            total_cpu_series.append(round(sum(s_cpu), 4))
        if s_pids:
            total_pids_series.append(sum(s_pids))
        if s_threads:
            total_threads_series.append(sum(s_threads))

        pc = sample.get("processCounts") or {}
        for k in ("chromiumInToolGateway", "chromiumInCell", "sandboxSupervisorInCell"):
            v = pc.get(k)
            if _is_real_int(v):
                proc_peaks[k].append(v)

        pg = sample.get("postgres") or {}
        if _is_real_int(pg.get("activeConnections")):
            pg_conns.append(pg["activeConnections"])
        if _is_real_int(pg.get("xactCommit")):
            pg_commits.append(pg["xactCommit"])
        if _is_real_int(pg.get("xactRollback")):
            pg_rollbacks.append(pg["xactRollback"])

    io_delta: dict[str, int | str] = {}
    for io_key in ("netRxBytes", "netTxBytes", "blockReadBytes", "blockWriteBytes"):
        deltas: list[int] = []
        for cname, first_map in io_first.items():
            if io_key in first_map and io_key in io_last.get(cname, {}):
                deltas.append(max(0, io_last[cname][io_key] - first_map[io_key]))
        io_delta[io_key] = sum(deltas) if deltas else NOT_VERIFIED

    per_container_peaks: dict[str, dict[str, int | float | str]] = {}
    for cname, metrics in sorted(per_container_raw.items()):
        per_container_peaks[cname] = {
            k: (round(max(vals), 4) if k == "cpuPercent" and vals else _max_or_not_verified(vals))
            for k, vals in metrics.items()
        }

    return {
        "status": "VERIFIED",
        "sampleCount": len(samples),
        "peakTotalContainerMemUsedBytes": _max_or_not_verified(total_mem_series),
        "peakTotalCgroupCurrentBytes": _max_or_not_verified(total_cg_cur_series),
        "peakTotalCgroupPeakBytes": _max_or_not_verified(total_cg_peak_series),
        "peakTotalRssBytes": _max_or_not_verified(total_rss_series),
        "peakTotalPssBytes": _max_or_not_verified(total_pss_series),
        "peakTotalCpuPercent": _max_or_not_verified(total_cpu_series),
        "peakTotalPids": _max_or_not_verified(total_pids_series),
        "peakTotalThreads": _max_or_not_verified(total_threads_series),
        "peakProcessCounts": {k: _max_or_not_verified(v) for k, v in proc_peaks.items()},
        "peakPostgresActiveConnections": _max_or_not_verified(pg_conns),
        "postgresTxnsDelta": {
            "xactCommit": (pg_commits[-1] - pg_commits[0]) if len(pg_commits) >= 2 else NOT_VERIFIED,
            "xactRollback": (pg_rollbacks[-1] - pg_rollbacks[0]) if len(pg_rollbacks) >= 2 else NOT_VERIFIED,
        },
        "ioDelta": io_delta,
        "perContainerPeaks": per_container_peaks,
    }


class ContinuousResourceSampler:
    """Background thread that continuously polls live container/PG/process metrics during workload execution."""

    def __init__(
        self,
        sample_fn: Callable[[], dict[str, Any]],
        *,
        interval_s: float = 1.5,
    ) -> None:
        self._sample_fn = sample_fn
        self._interval_s = max(0.05, float(interval_s))
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._samples: list[dict[str, Any]] = []
        self._errors: list[str] = []
        self._thread: threading.Thread | None = None

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            try:
                snap = self._sample_fn()
                with self._lock:
                    self._samples.append(snap)
            except Exception as exc:
                with self._lock:
                    self._errors.append(f"{type(exc).__name__}: {exc}")
            elapsed = time.monotonic() - t0
            wait_s = max(0.01, self._interval_s - elapsed)
            self._stop_event.wait(wait_s)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="docker-bench-sampler", daemon=True)
        self._thread.start()

    def stop(self) -> dict[str, Any]:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=max(5.0, self._interval_s * 3.0))
        with self._lock:
            samples_copy = list(self._samples)
            errors_copy = list(self._errors)
        agg = aggregate_continuous_samples(samples_copy)
        agg["intervalSeconds"] = self._interval_s
        agg["samplerErrorCount"] = len(errors_copy)
        if errors_copy:
            agg["samplerErrors"] = errors_copy[:5]
        return agg


def resolve_compose_files(profile: str, explicit_files: list[str] | None = None) -> list[Path]:
    """Resolve compose files for a given resource profile."""
    if explicit_files:
        return [Path(f) for f in explicit_files]
    base = _REPO_ROOT / "deploy" / "compose" / "compose.yaml"
    overlay_rel = _PROFILE_OVERLAY_MAP.get(profile)
    files = [base]
    if overlay_rel:
        files.append(_REPO_ROOT / overlay_rel)
    return files


def aggregate_profile_report(
    *,
    profile: str,
    project: str,
    compose_files: list[str],
    startup_readyz_seconds: float | None,
    idle_baseline: dict[str, Any],
    active_workload: dict[str, Any],
    post_idle_reclaim: dict[str, Any],
    postgres_delta: dict[str, Any],
    llm_usage: dict[str, Any],
    docker_daemon_rss_bytes: int | str,
    disk_usage: list[dict[str, Any]],
    images: list[dict[str, Any]],
    containers: list[dict[str, Any]],
    benchmark_classification: str = BenchmarkClass.IDLE_STACK_BENCHMARK,
    executed_classifications: list[str] | None = None,
    workload_mode: str = "idle",
    continuous_peaks: dict[str, Any] | None = None,
    workload_phases: dict[str, Any] | None = None,
    task_success_rate: float | str = NOT_VERIFIED,
    latency_ms: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble the canonical full-stack Docker Compose benchmark JSON payload for one profile."""
    if benchmark_classification not in BENCHMARK_CLASSIFICATIONS:
        raise ValueError(f"invalid benchmarkClassification: {benchmark_classification!r}")
    any_oom = any(bool(c.get("oomKilled")) for c in containers)
    total_restarts = sum(int(c.get("restartCount", 0) or 0) for c in containers)

    post_chrom = (post_idle_reclaim.get("processCounts") or {}).get("chromiumInCell")
    post_idle_reclaimed: bool | str = post_chrom == 0 if _is_real_int(post_chrom) else NOT_VERIFIED

    return {
        "schemaVersion": "2.0",
        "benchmarkKind": "docker_compose_fullstack",
        "benchmarkClassification": benchmark_classification,
        "executedClassifications": executed_classifications or [benchmark_classification],
        "workloadMode": workload_mode,
        "measuredAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "platform": sys.platform,
        "profile": profile,
        "project": project,
        "composeFiles": compose_files,
        "startupReadyzSeconds": round(startup_readyz_seconds, 4)
        if startup_readyz_seconds is not None
        else NOT_VERIFIED,
        "dockerDaemonMemoryBytes": docker_daemon_rss_bytes,
        "idleBaseline": idle_baseline,
        "activeWorkload": active_workload,
        "continuousPeakSampling": continuous_peaks
        if continuous_peaks is not None
        else aggregate_continuous_samples([]),
        "workloadPhases": workload_phases if workload_phases is not None else {"status": NOT_VERIFIED},
        "workloadMetrics": {
            "taskSuccessRate": task_success_rate,
            "latencyMs": latency_ms if latency_ms is not None else compute_latency_percentiles([]),
            "postIdleChromiumReclaimed": post_idle_reclaimed,
        },
        "postIdleReclaim": post_idle_reclaim,
        "postgresDelta": postgres_delta,
        "llmUsage": llm_usage,
        "diskUsage": disk_usage,
        "images": images,
        "containers": containers,
        "reliabilitySummary": {
            "anyOomKilled": any_oom,
            "totalRestartCount": total_restarts,
            "containerCount": len(containers),
        },
    }


# ---------------------------------------------------------------------------
# Live Docker Compose execution & probing helpers
# ---------------------------------------------------------------------------


def _run_cmd(cmd: list[str], *, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603


def _compose_cmd(compose_files: list[Path], project: str, *args: str) -> list[str]:
    cmd = ["docker", "compose", "-p", project]
    for cf in compose_files:
        cmd.extend(["-f", str(cf)])
    cmd.extend(args)
    return cmd


def _http_call(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 10.0,
) -> tuple[int | None, float, bytes]:
    if not url.startswith(("http://", "https://")):
        return None, 0.0, b""
    t0 = time.perf_counter()
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            data = resp.read()
            return int(resp.status), (time.perf_counter() - t0) * 1000.0, data
    except urllib.error.HTTPError as exc:
        return int(exc.code), (time.perf_counter() - t0) * 1000.0, exc.read()
    except Exception:
        return None, (time.perf_counter() - t0) * 1000.0, b""


def _probe_http(url: str, *, headers: dict[str, str] | None = None, timeout: float = 5.0) -> tuple[int | None, float]:
    status, lat_ms, _ = _http_call(url, headers=headers, timeout=timeout)
    return status, lat_ms


def _wait_for_readyz(api_base_url: str, *, timeout_s: float = 180.0) -> float | None:
    t0 = time.monotonic()
    deadline = t0 + timeout_s
    url = f"{api_base_url.rstrip('/')}/readyz"
    while time.monotonic() < deadline:
        status, _ = _probe_http(url, timeout=3.0)
        if status == 200:
            return time.monotonic() - t0
        time.sleep(1.0)
    return None


def _list_project_container_ids(compose_files: list[Path], project: str) -> list[str]:
    res = _run_cmd(_compose_cmd(compose_files, project, "ps", "-q"))
    if res.returncode != 0:
        return []
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def _collect_container_proc_and_cgroup(container_id: str) -> dict[str, Any]:
    """Read /proc/1/smaps_rollup, /proc/1/status (RSS/PSS/Threads), and /sys/fs/cgroup/memory.* inside a container."""
    script = (
        "cat /sys/fs/cgroup/memory.current 2>/dev/null || echo ''; echo '---SEP---'; "
        "cat /sys/fs/cgroup/memory.peak 2>/dev/null || echo ''; echo '---SEP---'; "
        "cat /sys/fs/cgroup/memory.max 2>/dev/null || echo ''; echo '---SEP---'; "
        "cat /proc/1/smaps_rollup 2>/dev/null || echo ''; echo '---SEP---'; "
        "cat /proc/1/status 2>/dev/null || echo ''"
    )
    res = _run_cmd(["docker", "exec", container_id, "sh", "-c", script], timeout=10.0)
    if res.returncode != 0:
        return {
            "cgroup": parse_cgroup_memory_metrics(None, None, None),
            "proc": {**parse_proc_rss_pss(None, None), "threads": None},
        }
    parts = res.stdout.split("---SEP---")
    while len(parts) < 5:
        parts.append("")
    proc_info = parse_proc_rss_pss(parts[3], parts[4])
    return {
        "cgroup": parse_cgroup_memory_metrics(parts[0], parts[1], parts[2]),
        "proc": {**proc_info, "threads": parse_proc_threads(parts[4])},
    }


def _collect_pg_stats(
    compose_files: list[Path],
    project: str,
    *,
    postgres_service: str,
    postgres_user: str,
    postgres_db: str,
) -> dict[str, int | None]:
    sql = (
        "SELECT numbackends, xact_commit, xact_rollback, tup_fetched, blks_read, blks_hit "
        "FROM pg_stat_database WHERE datname = current_database();"
    )
    res = _run_cmd(
        _compose_cmd(
            compose_files,
            project,
            "exec",
            "-T",
            postgres_service,
            "psql",
            "-U",
            postgres_user,
            "-d",
            postgres_db,
            "-t",
            "-A",
            "-F",
            "|",
            "-c",
            sql,
        ),
        timeout=15.0,
    )
    if res.returncode != 0:
        return parse_pg_stat_database_row(None)
    return parse_pg_stat_database_row(res.stdout)


def _collect_llm_usage_from_pg(
    compose_files: list[Path],
    project: str,
    *,
    postgres_service: str,
    postgres_user: str,
    postgres_db: str,
    since_iso: str,
) -> dict[str, Any]:
    sql = (
        "SELECT count(*)::bigint, "
        "COALESCE(sum(input_tokens), 0)::bigint, "
        "COALESCE(sum(output_tokens), 0)::bigint "
        f"FROM agent.model_attempts WHERE created_at >= '{since_iso}'::timestamptz;"
    )
    res = _run_cmd(
        _compose_cmd(
            compose_files,
            project,
            "exec",
            "-T",
            postgres_service,
            "psql",
            "-U",
            postgres_user,
            "-d",
            postgres_db,
            "-t",
            "-A",
            "-F",
            "|",
            "-c",
            sql,
        ),
        timeout=15.0,
    )
    source = "postgres.agent.model_attempts"
    if res.returncode != 0:
        return parse_llm_usage_row(None, source=source)
    return parse_llm_usage_row(res.stdout, source=source)


def _collect_process_count_in_service(
    compose_files: list[Path],
    project: str,
    service: str,
    pattern: str,
) -> int | str:
    py_script = (
        "import pathlib, sys; pat = sys.argv[1].lower(); cnt = 0\n"
        "for p in pathlib.Path('/proc').iterdir():\n"
        "  if not p.name.isdigit(): continue\n"
        "  try: cmd = (p / 'cmdline').read_bytes().replace(b'\\x00', b' ').decode('utf-8', 'ignore').lower()\n"
        "  except OSError: continue\n"
        "  if pat in cmd and 'cmdline' not in cmd: cnt += 1\n"
        "print(cnt)"
    )
    res = _run_cmd(
        _compose_cmd(compose_files, project, "exec", "-T", service, "python", "-c", py_script, pattern),
        timeout=10.0,
    )
    if res.returncode != 0:
        return UNAVAILABLE
    tok = res.stdout.strip().splitlines()[-1].strip() if res.stdout.strip() else ""
    return int(tok) if tok.isdigit() else UNAVAILABLE


def _collect_phase_snapshot(
    compose_files: list[Path],
    project: str,
    *,
    postgres_service: str,
    postgres_user: str,
    postgres_db: str,
) -> dict[str, Any]:
    container_ids = _list_project_container_ids(compose_files, project)
    stats_rows: list[dict[str, Any]] = []
    if container_ids:
        st = _run_cmd(["docker", "stats", "--no-stream", "--format", "{{json .}}", *container_ids], timeout=20.0)
        if st.returncode == 0:
            for line in st.stdout.splitlines():
                parsed = parse_docker_stats_line(line)
                if parsed is not None:
                    detail = _collect_container_proc_and_cgroup(parsed["containerId"])
                    parsed["cgroup"] = detail["cgroup"]
                    parsed["proc"] = detail["proc"]
                    stats_rows.append(parsed)
    total_mem = sum(r["memUsedBytes"] for r in stats_rows if isinstance(r.get("memUsedBytes"), int))
    pg_stats = _collect_pg_stats(
        compose_files,
        project,
        postgres_service=postgres_service,
        postgres_user=postgres_user,
        postgres_db=postgres_db,
    )
    chromium_tg = _collect_process_count_in_service(compose_files, project, "tool-gateway", "chrom")
    chromium_cell = _collect_process_count_in_service(compose_files, project, "cell", "chrom")
    sandbox_procs = _collect_process_count_in_service(compose_files, project, "cell", "aiagent_sandbox")
    return {
        "capturedAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "totalContainerMemUsedBytes": total_mem if stats_rows else None,
        "containers": stats_rows,
        "postgres": pg_stats,
        "processCounts": {
            "chromiumInToolGateway": chromium_tg,
            "chromiumInCell": chromium_cell,
            "sandboxSupervisorInCell": sandbox_procs,
        },
    }


def _collect_docker_daemon_rss() -> int | str:
    res = _run_cmd(["ps", "-o", "rss=", "-C", "dockerd"], timeout=5.0)
    if res.returncode != 0:
        return UNAVAILABLE
    return parse_daemon_rss_kb(res.stdout)


def _collect_disk_usage() -> list[dict[str, Any]]:
    res = _run_cmd(["docker", "system", "df", "--format", "{{json .}}"], timeout=15.0)
    if res.returncode != 0:
        return []
    return parse_docker_system_df(res.stdout)


def _collect_containers_and_images(
    compose_files: list[Path], project: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    cids = _list_project_container_ids(compose_files, project)
    if not cids:
        return [], []
    insp = _run_cmd(["docker", "inspect", *cids], timeout=15.0)
    containers = parse_docker_inspect_containers(insp.stdout) if insp.returncode == 0 else []
    image_names = sorted({c["image"] for c in containers if c.get("image")})
    images: list[dict[str, Any]] = []
    if image_names:
        img_insp = _run_cmd(["docker", "image", "inspect", *image_names], timeout=15.0)
        if img_insp.returncode == 0:
            images = parse_docker_image_inspect(img_insp.stdout)
    return containers, images


# ---------------------------------------------------------------------------
# Real Mixed Workload Phases (R2-06)
# ---------------------------------------------------------------------------


def _provision_bench_token(compose_files: list[Path], project: str) -> str | None:
    """Provision an Owner/Tenant Bearer token via the `migrate` container when no token was supplied."""
    prov = _run_cmd(
        _compose_cmd(
            compose_files,
            project,
            "run",
            "--rm",
            "--no-deps",
            "--entrypoint",
            "python",
            "migrate",
            "-m",
            "aiagent_core.admin",
            "tenant",
        ),
        timeout=60.0,
    )
    if prov.returncode != 0:
        return None
    token_line = next((ln for ln in prov.stdout.splitlines() if ln.startswith("token=")), "")
    if not token_line:
        return None
    return token_line.split("=", 1)[1].split()[0].strip()


def _run_agent_and_memory_workload(
    compose_files: list[Path],
    project: str,
    api_base_url: str,
    api_token: str | None,
) -> tuple[dict[str, Any], list[float], int, int]:
    """Execute real Agent/API Task + Memory lifecycle + tombstone log integrity verification."""
    if not api_token:
        return (
            {
                "classification": BenchmarkClass.AGENT_WORKLOAD_BENCHMARK,
                "memoryClassification": BenchmarkClass.MEMORY_WORKLOAD_BENCHMARK,
                "status": NOT_VERIFIED,
                "reason": "no_api_token_available",
            },
            [],
            0,
            0,
        )

    base = api_base_url.rstrip("/")
    auth_headers = {"Authorization": f"Bearer {api_token}"}
    auth_json = {**auth_headers, "Content-Type": "application/json"}
    latencies: list[float] = []
    attempted = 0
    succeeded = 0

    # 1. Task creation
    attempted += 1
    t_code, t_lat, t_body = _http_call(
        f"{base}/v1/tasks",
        method="POST",
        headers=auth_json,
        body=json.dumps({"schemaVersion": "1.0", "goal": "R2-06 mixed workload agent task"}).encode("utf-8"),
    )
    latencies.append(t_lat)
    if t_code not in (200, 201):
        return (
            {
                "classification": BenchmarkClass.AGENT_WORKLOAD_BENCHMARK,
                "memoryClassification": BenchmarkClass.MEMORY_WORKLOAD_BENCHMARK,
                "status": "FAIL",
                "error": f"POST /v1/tasks returned {t_code}",
            },
            latencies,
            succeeded,
            attempted,
        )
    succeeded += 1
    task_id = str(json.loads(t_body.decode("utf-8"))["taskId"])

    # 2. Encrypted memory source artifact put (`api -> model-gateway` RPC)
    src_code, src_lat, src_body = _http_call(
        f"{base}/v1/tasks/{task_id}/memory/source",
        method="POST",
        headers={**auth_headers, "Content-Type": "text/plain; charset=utf-8"},
        body=b"R2-06 real mixed workload encrypted memory source artifact",
    )
    latencies.append(src_lat)
    if src_code not in (200, 201):
        return (
            {
                "classification": BenchmarkClass.AGENT_WORKLOAD_BENCHMARK,
                "memoryClassification": BenchmarkClass.MEMORY_WORKLOAD_BENCHMARK,
                "status": "FAIL",
                "taskId": task_id,
                "error": f"POST memory/source returned {src_code}",
            },
            latencies,
            succeeded,
            attempted,
        )
    artifact_id = str(json.loads(src_body.decode("utf-8"))["artifactId"])

    # 3. Memory create
    now = datetime.now(UTC)
    mem_payload = {
        "schemaVersion": "1.0",
        "sourceArtifactRef": artifact_id,
        "projectionArtifactRef": artifact_id,
        "recipient": "anthropic",
        "consentBasis": "user_explicit",
        "observedAt": now.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "expiresAt": (now + timedelta(days=30)).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    }
    m_code, m_lat, m_body = _http_call(
        f"{base}/v1/tasks/{task_id}/memory",
        method="POST",
        headers=auth_json,
        body=json.dumps(mem_payload).encode("utf-8"),
    )
    latencies.append(m_lat)
    if m_code not in (200, 201):
        return (
            {
                "classification": BenchmarkClass.AGENT_WORKLOAD_BENCHMARK,
                "memoryClassification": BenchmarkClass.MEMORY_WORKLOAD_BENCHMARK,
                "status": "FAIL",
                "taskId": task_id,
                "artifactId": artifact_id,
                "error": f"POST memory returned {m_code}",
            },
            latencies,
            succeeded,
            attempted,
        )
    memory_id = str(json.loads(m_body.decode("utf-8"))["memoryId"])

    # 4. Memory retrieve
    g_code, g_lat, g_body = _http_call(f"{base}/v1/tasks/{task_id}/memory", headers=auth_headers)
    latencies.append(g_lat)
    items = json.loads(g_body.decode("utf-8")).get("items") or [] if g_code == 200 else []
    retrieved = any(str(it.get("id") or it.get("memoryId")) == memory_id for it in items)

    # 5. Memory delete + tombstone log integrity check
    d_code, d_lat, _ = _http_call(
        f"{base}/v1/tasks/{task_id}/memory/{memory_id}",
        method="DELETE",
        headers=auth_headers,
    )
    latencies.append(d_lat)
    deleted_ok = d_code in (200, 204)

    tombstone_verified: bool | str = NOT_VERIFIED
    tomb_check = _run_cmd(
        _compose_cmd(
            compose_files,
            project,
            "exec",
            "-T",
            "api",
            "python",
            "-c",
            (
                "import json\n"
                "from pathlib import Path\n"
                "d = Path('/var/lib/aiagent/memory-tombstones')\n"
                "files = sorted(d.glob('*')) if d.is_dir() else []\n"
                "lines = []\n"
                "for f in files:\n"
                "  if f.is_file():\n"
                "    lines.extend([ln for ln in f.read_text(errors='ignore').splitlines() if ln.strip()])\n"
                "print(json.dumps({'dirExists': d.is_dir(), 'fileCount': len(files), 'lineCount': len(lines)}))\n"
            ),
        ),
        timeout=15.0,
    )
    tombstone_meta: dict[str, Any] = {}
    if tomb_check.returncode == 0 and tomb_check.stdout.strip():
        try:
            tombstone_meta = json.loads(tomb_check.stdout.strip().splitlines()[-1])
            tombstone_verified = bool(tombstone_meta.get("dirExists")) and int(tombstone_meta.get("fileCount", 0)) >= 1
        except ValueError:
            tombstone_verified = NOT_VERIFIED

    ok = retrieved and deleted_ok
    return (
        {
            "classification": BenchmarkClass.AGENT_WORKLOAD_BENCHMARK,
            "memoryClassification": BenchmarkClass.MEMORY_WORKLOAD_BENCHMARK,
            "status": "PASS" if ok else "FAIL",
            "taskId": task_id,
            "artifactId": artifact_id,
            "memoryId": memory_id,
            "memoryRetrieved": retrieved,
            "memoryDeletedStatus": d_code,
            "tombstoneLogVerified": tombstone_verified,
            "tombstoneMeta": tombstone_meta,
            "latencyMs": compute_latency_percentiles(latencies),
        },
        latencies,
        succeeded,
        attempted,
    )


def _run_sandbox_workload(compose_files: list[Path], project: str) -> tuple[dict[str, Any], float | None]:
    """Execute real `tool-gateway -> cell` signed `exec.run` inside isolated sandbox workspace + cleanup."""
    exec_script = (
        "import asyncio, json, os, secrets, time\n"
        "from pathlib import Path\n"
        "from aiagent_core.rpc import RpcClient\n"
        "from aiagent_domain import uuid7\n"
        "from aiagent_sandbox.grant import Grant, sign\n"
        "gk = bytes.fromhex(Path(os.environ['AIAGENT_SANDBOX_GRANT_KEY_FILE']).read_text().strip())\n"
        "rk = bytes.fromhex(Path(os.environ['AIAGENT_SANDBOX_RPC_KEY_FILE']).read_text().strip())\n"
        "ep = os.environ['AIAGENT_SANDBOX_ENDPOINT']\n"
        "inner = (\n"
        "  'import json, os, pathlib, socket\\n'\n"
        "  'p = pathlib.Path(\"bench_probe.tmp\")\\n'\n"
        '  \'p.write_text("r2-06", encoding="utf-8")\\n\'\n'
        "  'val = p.read_text(encoding=\"utf-8\")\\n'\n"
        "  'p.unlink()\\n'\n"
        "  'net_blocked = False\\n'\n"
        "  'try:\\n'\n"
        "  '  socket.create_connection((\"1.1.1.1\", 443), timeout=2).close()\\n'\n"
        "  'except OSError:\\n'\n"
        "  '  net_blocked = True\\n'\n"
        '  \'print(json.dumps({"uid": os.getuid(), "netBlocked": net_blocked, "cleaned": not p.exists(), "val": val}))\'\n'
        ")\n"
        "argv = ('python', '-c', inner)\n"
        "g = Grant(\n"
        "  grant_id=f'grt-{secrets.token_hex(8)}',\n"
        "  tenant_id=uuid7(), task_id=uuid7(), run_id=uuid7(), intent_id=uuid7(),\n"
        "  lease_epoch=1, argv=argv, cwd='.',\n"
        "  wall_ms=15000, memory_bytes=256*1024*1024, expires=int(time.time())+60,\n"
        "  attempt_id=f'att-{secrets.token_hex(6)}', attempt_binding_version=1,\n"
        ")\n"
        "signed = sign(gk, g)\n"
        "async def run():\n"
        "  cli = RpcClient(ep, 'tool_gateway', rk, timeout_s=30.0)\n"
        "  return await cli.call('exec.run', {'grant': signed, 'argv': list(argv), 'cwdRelative': '.'})\n"
        "print(json.dumps(asyncio.run(run())))\n"
    )
    t0 = time.perf_counter()
    proc = _run_cmd(
        _compose_cmd(compose_files, project, "exec", "-T", "tool-gateway", "python", "-c", exec_script),
        timeout=60.0,
    )
    lat_ms = (time.perf_counter() - t0) * 1000.0
    if proc.returncode != 0:
        return (
            {
                "classification": BenchmarkClass.SANDBOX_WORKLOAD_BENCHMARK,
                "status": "FAIL",
                "error": proc.stderr.strip()[:400],
                "latencyMs": round(lat_ms, 4),
            },
            lat_ms,
        )
    try:
        res = json.loads(proc.stdout.strip().splitlines()[-1])
        inner = json.loads(res["stdout"].strip().splitlines()[-1])
        ok = (
            res.get("exitCode") == 0
            and inner.get("uid") in (10002, 65534)
            and inner.get("netBlocked") is True
            and inner.get("cleaned") is True
        )
        return (
            {
                "classification": BenchmarkClass.SANDBOX_WORKLOAD_BENCHMARK,
                "status": "PASS" if ok else "FAIL",
                "exitCode": res.get("exitCode"),
                "inner": inner,
                "latencyMs": round(lat_ms, 4),
            },
            lat_ms,
        )
    except Exception as exc:
        return (
            {
                "classification": BenchmarkClass.SANDBOX_WORKLOAD_BENCHMARK,
                "status": "FAIL",
                "error": f"{type(exc).__name__}: {exc}",
                "latencyMs": round(lat_ms, 4),
            },
            lat_ms,
        )


def _run_browser_workload(compose_files: list[Path], project: str) -> tuple[dict[str, Any], float | None]:
    """Launch real on-demand Chromium via `tool-gateway -> cell` with cgroup v2, then close & verify reclaim."""
    sock_name = f"/var/lib/aiagent/cells/prv-bench-{secrets.token_hex(4)}.sock"
    start_prv = _run_cmd(
        _compose_cmd(
            compose_files,
            project,
            "exec",
            "-T",
            "cell",
            "python",
            "-c",
            (
                "import json, os, subprocess, sys, time\n"
                "from pathlib import Path\n"
                f"sock = Path({sock_name!r})\n"
                "sock.unlink(missing_ok=True)\n"
                "code = '''\n"
                "import asyncio, os\n"
                "from pathlib import Path\n"
                f"sock = Path({sock_name!r})\n"
                "async def handle(r, w):\n"
                "  try:\n"
                "    await asyncio.wait_for(r.readuntil(b'\\\\r\\\\n\\\\r\\\\n'), timeout=5.0)\n"
                "    html = b'<!doctype html><html><body><div>r2-06-browser-bench</div></body></html>'\n"
                "    w.write(b'HTTP/1.1 200 OK\\\\r\\\\nContent-Type: text/html\\\\r\\\\nContent-Length: %d\\\\r\\\\nConnection: close\\\\r\\\\n\\\\r\\\\n%s' % (len(html), html))\n"
                "    await w.drain()\n"
                "  finally:\n"
                "    w.close()\n"
                "async def main():\n"
                "  srv = await asyncio.start_unix_server(handle, path=str(sock))\n"
                "  os.chmod(sock, 0o600)\n"
                "  await asyncio.sleep(60)\n"
                "  srv.close()\n"
                "asyncio.run(main())\n"
                "'''\n"
                "p = subprocess.Popen([sys.executable, '-c', code], start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                "for _ in range(50):\n"
                "  if sock.exists(): break\n"
                "  time.sleep(0.1)\n"
                "st = os.lstat(sock)\n"
                "print(json.dumps({'pid': p.pid, 'ino': st.st_ino, 'sock': str(sock)}))\n"
            ),
        ),
        timeout=30.0,
    )
    if start_prv.returncode != 0:
        return (
            {
                "classification": BenchmarkClass.BROWSER_WORKLOAD_BENCHMARK,
                "status": "FAIL",
                "error": f"failed starting preview server: {start_prv.stderr.strip()[:300]}",
            },
            None,
        )
    prv_meta = json.loads(start_prv.stdout.strip().splitlines()[-1])
    endpoint_ref = f"unix://{prv_meta['sock']}?ino={prv_meta['ino']}&pid={prv_meta['pid']}"

    try:
        t0 = time.perf_counter()
        dbg_proc = _run_cmd(
            _compose_cmd(
                compose_files,
                project,
                "exec",
                "-T",
                "tool-gateway",
                "python",
                "-c",
                (
                    "import asyncio, json, os, secrets, time\n"
                    "from pathlib import Path\n"
                    "from aiagent_core.rpc import RpcClient\n"
                    "from aiagent_domain import uuid7\n"
                    "from aiagent_sandbox.grant import PreviewCapability, sign_preview_capability\n"
                    "pk = bytes.fromhex(Path(os.environ['AIAGENT_PREVIEW_CAPABILITY_KEY_FILE']).read_text().strip())\n"
                    "rk = bytes.fromhex(Path(os.environ['AIAGENT_SANDBOX_RPC_KEY_FILE']).read_text().strip())\n"
                    "ep = os.environ['AIAGENT_SANDBOX_ENDPOINT']\n"
                    f"endpoint_ref = {endpoint_ref!r}\n"
                    "cap = PreviewCapability(\n"
                    "  capability_id=f'prvcap-{secrets.token_hex(12)}',\n"
                    "  tenant_id=uuid7(), owner_user_id=uuid7(), project_id='bench-p1', cycle_id='bench-c1',\n"
                    "  workspace_id=uuid7(), task_id=uuid7(), run_id=uuid7(), lease_id=uuid7(),\n"
                    "  preview_instance_id=uuid7(), instance_generation=1, target_port=4173,\n"
                    "  target_url='http://127.0.0.1:4173/', endpoint_ref=endpoint_ref, commit_sha='b'*40,\n"
                    "  wall_ms=30000, memory_bytes=384*1024*1024, pids_max=256, cpu_quota_us=100000,\n"
                    "  expires=int(time.time())+45, attempt_id='r2-bench-dbg',\n"
                    ")\n"
                    "signed = sign_preview_capability(pk, cap)\n"
                    "async def run():\n"
                    "  cli = RpcClient(ep, 'tool_gateway', rk, timeout_s=60.0)\n"
                    "  return await cli.call('preview.debug', {'capability': signed})\n"
                    "print(json.dumps(asyncio.run(run())))\n"
                ),
            ),
            timeout=90.0,
        )
        lat_ms = (time.perf_counter() - t0) * 1000.0
        if dbg_proc.returncode != 0:
            return (
                {
                    "classification": BenchmarkClass.BROWSER_WORKLOAD_BENCHMARK,
                    "status": "FAIL",
                    "error": dbg_proc.stderr.strip()[:400],
                    "latencyMs": round(lat_ms, 4),
                },
                lat_ms,
            )
        dbg = json.loads(dbg_proc.stdout.strip().splitlines()[-1])
        report = json.loads(dbg.get("stdout") or "{}")
        ok = dbg.get("status") == "EXITED" and dbg.get("exitCode") == 0 and dbg.get("cgroupEnforced") is True
        return (
            {
                "classification": BenchmarkClass.BROWSER_WORKLOAD_BENCHMARK,
                "status": "PASS" if ok else "FAIL",
                "exitCode": dbg.get("exitCode"),
                "cgroupEnforced": dbg.get("cgroupEnforced"),
                "browserReportStatus": report.get("status", NOT_VERIFIED),
                "latencyMs": round(lat_ms, 4),
            },
            lat_ms,
        )
    finally:
        _run_cmd(
            _compose_cmd(
                compose_files,
                project,
                "exec",
                "-T",
                "cell",
                "python",
                "-c",
                f"import os, signal; from pathlib import Path\ntry:\n os.kill({int(prv_meta['pid'])}, signal.SIGKILL)\nexcept OSError:\n pass\nPath({prv_meta['sock']!r}).unlink(missing_ok=True)\n",
            ),
            timeout=15.0,
        )


def _run_concurrent_workload(
    api_base_url: str,
    *,
    profile: str,
    api_token: str | None,
) -> tuple[dict[str, Any], list[float], int, int]:
    """Run 1 task, 2 concurrent tasks, and backpressure burst exceeding profile concurrency limit."""
    if not api_token:
        return (
            {
                "classification": BenchmarkClass.CONCURRENT_WORKLOAD_BENCHMARK,
                "status": NOT_VERIFIED,
                "reason": "no_api_token_available",
            },
            [],
            0,
            0,
        )

    base = api_base_url.rstrip("/")
    headers = {"Authorization": f"Bearer {api_token}", "Content-Type": "application/json"}
    profile_limit = PROFILE_CONCURRENCY_LIMITS.get(profile, 2)
    latencies: list[float] = []
    attempted = 0
    succeeded = 0

    def _create_one(label: str) -> tuple[int | None, float]:
        code, lat, _ = _http_call(
            f"{base}/v1/tasks",
            method="POST",
            headers=headers,
            body=json.dumps({"schemaVersion": "1.0", "goal": f"R2-06 concurrent {label}"}).encode("utf-8"),
            timeout=15.0,
        )
        return code, lat

    # 1. Single task
    c1, l1 = _create_one("single-1")
    attempted += 1
    latencies.append(l1)
    if c1 in (200, 201):
        succeeded += 1

    # 2. Two concurrent tasks
    two_statuses: list[int | None] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(_create_one, f"pair-{i}") for i in range(2)]
        for fut in concurrent.futures.as_completed(futs):
            c, lat = fut.result()
            attempted += 1
            latencies.append(lat)
            two_statuses.append(c)
            if c in (200, 201):
                succeeded += 1

    # 3. Backpressure burst exceeding profile concurrency limit (limit + 2)
    burst_n = profile_limit + 2
    burst_statuses: list[int | None] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=burst_n) as pool:
        futs = [pool.submit(_create_one, f"burst-{i}") for i in range(burst_n)]
        for fut in concurrent.futures.as_completed(futs):
            c, lat = fut.result()
            attempted += 1
            latencies.append(lat)
            burst_statuses.append(c)
            if c in (200, 201):
                succeeded += 1

    backpressure_codes = [c for c in burst_statuses if c in (429, 503)]
    all_burst_handled = all(c in (200, 201, 429, 503) for c in burst_statuses)
    return (
        {
            "classification": BenchmarkClass.CONCURRENT_WORKLOAD_BENCHMARK,
            "status": "PASS" if (c1 in (200, 201) and all_burst_handled) else "FAIL",
            "profileConcurrencyLimit": profile_limit,
            "singleTaskStatus": c1,
            "twoConcurrentStatuses": two_statuses,
            "overLimitBurstSize": burst_n,
            "overLimitBurstStatuses": burst_statuses,
            "backpressureRejectionCount": len(backpressure_codes),
            "taskSuccessRate": compute_task_success_rate(succeeded, attempted),
            "latencyMs": compute_latency_percentiles(latencies),
        },
        latencies,
        succeeded,
        attempted,
    )


def _run_active_workload(
    api_base_url: str,
    *,
    duration_s: float,
    api_token: str | None,
) -> dict[str, Any]:
    """Drive real HTTP read requests against the running stack during the active measurement window."""
    headers = {"Authorization": f"Bearer {api_token}"} if api_token else {}
    latencies_ms: list[float] = []
    status_counts: dict[str, int] = {}
    t_end = time.monotonic() + max(1.0, duration_s)
    endpoints = ["/healthz", "/readyz"]
    if api_token:
        endpoints.append("/v1/tasks")
    idx = 0
    while time.monotonic() < t_end:
        ep = endpoints[idx % len(endpoints)]
        code, lat_ms = _probe_http(f"{api_base_url.rstrip('/')}{ep}", headers=headers, timeout=5.0)
        key = str(code) if code is not None else "error"
        status_counts[key] = status_counts.get(key, 0) + 1
        latencies_ms.append(lat_ms)
        idx += 1
        time.sleep(0.25)
    return {
        "classification": BenchmarkClass.HTTP_READ_BENCHMARK,
        "requestsSent": len(latencies_ms),
        "statusCounts": status_counts,
        "latencyMs": compute_latency_percentiles(latencies_ms),
        "_rawLatenciesMs": latencies_ms,
    }


def _cold_bootstrap_isolation_attestation(compose_files: list[Path], project: str) -> None:
    """Perform non-circular cold bootstrap isolation attestation before production `compose up`."""
    compose_dir = compose_files[0].resolve().parent
    (compose_dir / "attestation").mkdir(parents=True, exist_ok=True)
    iso_path = compose_dir / "isolation.json"
    key_path = compose_dir / "secrets" / "attestation_hmac_key"
    if not key_path.exists():
        return
    if not iso_path.exists():
        iso_path.write_text("{}\n", encoding="utf-8")
        os.chmod(iso_path, 0o644)

    up_ns = _run_cmd(_compose_cmd(compose_files, project, "up", "--no-start"), timeout=120.0)
    if up_ns.returncode != 0:
        raise RuntimeError(f"cold-bootstrap up --no-start failed: {up_ns.stderr.strip()}")
    cell_up = _run_cmd(_compose_cmd(compose_files, project, "up", "-d", "--no-deps", "cell"), timeout=90.0)
    if cell_up.returncode != 0:
        raise RuntimeError(f"cold-bootstrap start cell failed: {cell_up.stderr.strip()}")

    ps_proc = _run_cmd(_compose_cmd(compose_files, project, "ps", "-a", "-q"), timeout=30.0)
    cids = [ln.strip() for ln in ps_proc.stdout.splitlines() if ln.strip()]
    if not cids:
        raise RuntimeError("cold-bootstrap found no containers")
    insp_proc = _run_cmd(["docker", "inspect", *cids], timeout=30.0)
    if insp_proc.returncode != 0:
        raise RuntimeError(f"cold-bootstrap docker inspect failed: {insp_proc.stderr.strip()}")
    raw_containers = json.loads(insp_proc.stdout)

    pkg_dir = _REPO_ROOT / "backend" / "packages"
    for p in sorted(pkg_dir.iterdir()):
        src = p / "src"
        if src.is_dir() and str(src) not in sys.path:
            sys.path.insert(0, str(src))
    from aiagent_core import docker_attestation

    containers: list[docker_attestation.ContainerInspection] = []
    network_names: set[str] = set()
    for item in raw_containers:
        cfg = item.get("Config") or {}
        hc = item.get("HostConfig") or {}
        ns = item.get("NetworkSettings") or {}
        labels = cfg.get("Labels") or {}
        svc = str(labels.get("com.docker.compose.service") or item.get("Name", "").lstrip("/"))
        nets = tuple(sorted((ns.get("Networks") or {}).keys()))
        network_names.update(nets)
        mounts: list[str] = []
        secret_names: list[str] = []
        for m in item.get("Mounts") or []:
            mount_src = str(m.get("Source") or "")
            mount_dst = str(m.get("Destination") or "")
            if mount_dst.startswith("/run/secrets/"):
                secret_names.append(mount_dst.removeprefix("/run/secrets/"))
            else:
                mounts.append(mount_src)
        containers.append(
            docker_attestation.ContainerInspection(
                service=svc,
                container_id=str(item.get("Id") or ""),
                image_id=str(item.get("Image") or ""),
                user=str(cfg.get("User") or ""),
                privileged=bool(hc.get("Privileged")),
                read_only_rootfs=bool(hc.get("ReadonlyRootfs")),
                cap_drop=tuple(hc.get("CapDrop") or ()),
                cap_add=tuple(hc.get("CapAdd") or ()),
                security_opt=tuple(hc.get("SecurityOpt") or ()),
                pid_mode=str(hc.get("PidMode") or ""),
                ipc_mode=str(hc.get("IpcMode") or ""),
                network_mode=str(hc.get("NetworkMode") or ""),
                networks=nets,
                mounts=tuple(mounts),
                secrets=tuple(sorted(set(secret_names))),
                memory_limit=int(hc.get("Memory") or 0),
                pids_limit=int(hc.get("PidsLimit") or 0),
            )
        )

    internal_nets: set[str] = set()
    if network_names:
        n_insp = _run_cmd(["docker", "network", "inspect", *sorted(network_names)], timeout=30.0)
        if n_insp.returncode == 0:
            for n in json.loads(n_insp.stdout):
                if n.get("Internal") is True and n.get("Name"):
                    internal_nets.add(str(n["Name"]))

    probes = docker_attestation.probe_live_compose_isolation(
        project,
        containers=containers,
        internal_networks=internal_nets,
        compose_files=tuple(compose_files),
        run_live_rpc_probe=False,
    )
    att = docker_attestation.evaluate_container_posture(
        containers,
        internal_networks=internal_nets,
        direct_egress_blocked=probes["direct_egress_blocked"],
        rpc_authenticated=probes["rpc_authenticated"],
        landlock_enforced=probes["landlock_enforced"],
        cgroup_enforced=probes["cgroup_enforced"],
        workspace_isolated=probes["workspace_isolated"],
        verifier="r2-06:bench-bootstrap",
        compose_project=project,
        attestation_phase=docker_attestation.AttestationPhase.BOOTSTRAP_PROBE.value,
        probe_details=probes.get("details") if isinstance(probes.get("details"), dict) else None,
    )
    try:
        raw_hex = key_path.read_text(encoding="utf-8").strip()
    except PermissionError:
        raw_hex = _run_cmd(["sudo", "cat", str(key_path)], timeout=15.0).stdout.strip()
    hmac_key = bytes.fromhex(raw_hex)
    signed_att = docker_attestation.sign_docker_attestation(att, hmac_key)
    ok, failures = docker_attestation.write_attestation_atomically(iso_path, signed_att, verify_key=hmac_key)
    if not ok:
        raise RuntimeError(f"bench bootstrap attestation invalid: {', '.join(failures)}")
    os.chmod(iso_path, 0o644)


def _upgrade_full_runtime_attestation(compose_files: list[Path], project: str) -> None:
    """Upgrade bootstrap attestation to FULL_RUNTIME_VERIFIED once all containers are running."""
    compose_dir = compose_files[0].resolve().parent
    iso_path = compose_dir / "isolation.json"
    key_path = compose_dir / "secrets" / "attestation_hmac_key"
    if not key_path.exists():
        return
    pkg_dir = _REPO_ROOT / "backend" / "packages"
    for p in sorted(pkg_dir.iterdir()):
        src = p / "src"
        if src.is_dir() and str(src) not in sys.path:
            sys.path.insert(0, str(src))
    from aiagent_core import docker_attestation

    containers, internal_nets = docker_attestation.inspect_running_compose_project(
        project,
        compose_files=tuple(compose_files),
    )
    probes = docker_attestation.probe_live_compose_isolation(
        project,
        containers=containers,
        internal_networks=internal_nets,
        compose_files=tuple(compose_files),
        run_live_rpc_probe=True,
    )
    att = docker_attestation.evaluate_container_posture(
        containers,
        internal_networks=internal_nets,
        direct_egress_blocked=probes["direct_egress_blocked"],
        rpc_authenticated=probes["rpc_authenticated"],
        landlock_enforced=probes["landlock_enforced"],
        cgroup_enforced=probes["cgroup_enforced"],
        workspace_isolated=probes["workspace_isolated"],
        verifier="r2-06:bench-full-runtime",
        compose_project=project,
        attestation_phase=docker_attestation.AttestationPhase.FULL_RUNTIME_VERIFIED.value,
        probe_details=probes.get("details") if isinstance(probes.get("details"), dict) else None,
    )
    try:
        raw_hex = key_path.read_text(encoding="utf-8").strip()
    except PermissionError:
        raw_hex = _run_cmd(["sudo", "cat", str(key_path)], timeout=15.0).stdout.strip()
    hmac_key = bytes.fromhex(raw_hex)
    signed_att = docker_attestation.sign_docker_attestation(att, hmac_key)
    ok, failures = docker_attestation.write_attestation_atomically(iso_path, signed_att, verify_key=hmac_key)
    if not ok:
        raise RuntimeError(f"bench full-runtime attestation invalid: {', '.join(failures)}")


def benchmark_profile(
    *,
    profile: str,
    project: str,
    compose_files: list[Path],
    duration_s: float,
    idle_reclaim_wait_s: float,
    api_base_url: str,
    api_token: str | None,
    postgres_service: str,
    postgres_user: str,
    postgres_db: str,
    skip_up_down: bool,
    workload_mode: str = "mixed",
    sample_interval_s: float = 1.5,
) -> dict[str, Any]:
    """Run full lifecycle benchmark for one Docker Compose resource profile."""
    started_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    startup_s: float | None = None
    prev_proj_env = os.environ.get("AIAGENT_COMPOSE_PROJECT")
    prev_att_dir_env = os.environ.get("AIAGENT_ATTESTATION_HOST_DIR")
    os.environ["AIAGENT_COMPOSE_PROJECT"] = project
    os.environ["AIAGENT_ATTESTATION_HOST_DIR"] = str(compose_files[0].resolve().parent / "attestation")
    if not skip_up_down:
        _cold_bootstrap_isolation_attestation(compose_files, project)
        up_res = _run_cmd(_compose_cmd(compose_files, project, "up", "-d", "--wait"), timeout=300.0)
        if up_res.returncode != 0:
            logs = _run_cmd(
                _compose_cmd(
                    compose_files,
                    project,
                    "logs",
                    "--tail=30",
                    "model-gateway",
                    "tool-gateway",
                    "api",
                    "sentinel",
                    "runtime",
                ),
                timeout=30.0,
            )
            _run_cmd(_compose_cmd(compose_files, project, "down", "-v", "--remove-orphans"), timeout=120.0)
            raise RuntimeError(
                f"docker compose up failed for {profile}: {up_res.stderr.strip()}\n{logs.stdout[-3000:]}"
            )
        _upgrade_full_runtime_attestation(compose_files, project)
    try:
        startup_s = _wait_for_readyz(api_base_url, timeout_s=180.0)
        idle_baseline = _collect_phase_snapshot(
            compose_files,
            project,
            postgres_service=postgres_service,
            postgres_user=postgres_user,
            postgres_db=postgres_db,
        )

        # Start continuous background peak sampler during active workload execution.
        sampler = ContinuousResourceSampler(
            lambda: _collect_phase_snapshot(
                compose_files,
                project,
                postgres_service=postgres_service,
                postgres_user=postgres_user,
                postgres_db=postgres_db,
            ),
            interval_s=sample_interval_s,
        )
        all_latencies: list[float] = []
        tasks_succeeded = 0
        tasks_attempted = 0
        executed_classes: list[str] = [BenchmarkClass.IDLE_STACK_BENCHMARK]
        workload_phases: dict[str, Any] = {}

        effective_token = api_token
        if workload_mode == "mixed" and not effective_token:
            effective_token = _provision_bench_token(compose_files, project)

        sampler.start()
        try:
            if workload_mode == "idle":
                time.sleep(max(1.0, min(duration_s, 5.0)))
                workload_summary: dict[str, Any] = {"status": NOT_VERIFIED, "reason": "idle_mode"}
                workload_phases = {
                    "agentMemory": {"status": NOT_VERIFIED},
                    "sandbox": {"status": NOT_VERIFIED},
                    "browser": {"status": NOT_VERIFIED},
                    "concurrent": {"status": NOT_VERIFIED},
                }
                primary_class = BenchmarkClass.IDLE_STACK_BENCHMARK
            elif workload_mode == "http":
                workload_summary = _run_active_workload(api_base_url, duration_s=duration_s, api_token=effective_token)
                all_latencies.extend(workload_summary.pop("_rawLatenciesMs", []))
                executed_classes.append(BenchmarkClass.HTTP_READ_BENCHMARK)
                workload_phases = {
                    "httpRead": workload_summary,
                    "agentMemory": {"status": NOT_VERIFIED},
                    "sandbox": {"status": NOT_VERIFIED},
                    "browser": {"status": NOT_VERIFIED},
                    "concurrent": {"status": NOT_VERIFIED},
                }
                primary_class = BenchmarkClass.HTTP_READ_BENCHMARK
            else:
                # Real Mixed Workload Mode (R2-06)
                agent_res, a_lats, a_ok, a_tot = _run_agent_and_memory_workload(
                    compose_files, project, api_base_url, effective_token
                )
                all_latencies.extend(a_lats)
                tasks_succeeded += a_ok
                tasks_attempted += a_tot
                if agent_res.get("status") != NOT_VERIFIED:
                    executed_classes.extend(
                        [BenchmarkClass.AGENT_WORKLOAD_BENCHMARK, BenchmarkClass.MEMORY_WORKLOAD_BENCHMARK]
                    )

                sandbox_res, sb_lat = _run_sandbox_workload(compose_files, project)
                if sb_lat is not None:
                    all_latencies.append(sb_lat)
                executed_classes.append(BenchmarkClass.SANDBOX_WORKLOAD_BENCHMARK)

                browser_res, br_lat = _run_browser_workload(compose_files, project)
                if br_lat is not None:
                    all_latencies.append(br_lat)
                executed_classes.append(BenchmarkClass.BROWSER_WORKLOAD_BENCHMARK)

                conc_res, c_lats, c_ok, c_tot = _run_concurrent_workload(
                    api_base_url, profile=profile, api_token=effective_token
                )
                all_latencies.extend(c_lats)
                tasks_succeeded += c_ok
                tasks_attempted += c_tot
                if conc_res.get("status") != NOT_VERIFIED:
                    executed_classes.append(BenchmarkClass.CONCURRENT_WORKLOAD_BENCHMARK)

                http_res = _run_active_workload(
                    api_base_url,
                    duration_s=min(duration_s, 8.0),
                    api_token=effective_token,
                )
                all_latencies.extend(http_res.pop("_rawLatenciesMs", []))
                executed_classes.append(BenchmarkClass.HTTP_READ_BENCHMARK)
                executed_classes.append(BenchmarkClass.MIXED_WORKLOAD_SOAK)

                workload_summary = http_res
                workload_phases = {
                    "agentMemory": agent_res,
                    "sandbox": sandbox_res,
                    "browser": browser_res,
                    "concurrent": conc_res,
                    "httpRead": http_res,
                }
                primary_class = BenchmarkClass.MIXED_WORKLOAD_SOAK
        finally:
            continuous_peaks = sampler.stop()

        active_snapshot = _collect_phase_snapshot(
            compose_files,
            project,
            postgres_service=postgres_service,
            postgres_user=postgres_user,
            postgres_db=postgres_db,
        )
        active_snapshot["workloadSummary"] = workload_summary

        if idle_reclaim_wait_s > 0:
            time.sleep(idle_reclaim_wait_s)
        post_idle = _collect_phase_snapshot(
            compose_files,
            project,
            postgres_service=postgres_service,
            postgres_user=postgres_user,
            postgres_db=postgres_db,
        )

        pg_idle = idle_baseline.get("postgres") or {}
        pg_post = post_idle.get("postgres") or {}
        pg_delta: dict[str, int | str] = {}
        for k in ("xactCommit", "xactRollback", "tupFetched", "blksRead", "blksHit"):
            a, b = pg_idle.get(k), pg_post.get(k)
            pg_delta[k] = (b - a) if isinstance(a, int) and isinstance(b, int) else NOT_VERIFIED

        llm_usage = _collect_llm_usage_from_pg(
            compose_files,
            project,
            postgres_service=postgres_service,
            postgres_user=postgres_user,
            postgres_db=postgres_db,
            since_iso=started_iso,
        )
        daemon_rss = _collect_docker_daemon_rss()
        disk_usage = _collect_disk_usage()
        containers, images = _collect_containers_and_images(compose_files, project)

        return aggregate_profile_report(
            profile=profile,
            project=project,
            compose_files=[str(p) for p in compose_files],
            startup_readyz_seconds=startup_s,
            idle_baseline=idle_baseline,
            active_workload=active_snapshot,
            post_idle_reclaim=post_idle,
            postgres_delta=pg_delta,
            llm_usage=llm_usage,
            docker_daemon_rss_bytes=daemon_rss,
            disk_usage=disk_usage,
            images=images,
            containers=containers,
            benchmark_classification=primary_class,
            executed_classifications=executed_classes,
            workload_mode=workload_mode,
            continuous_peaks=continuous_peaks,
            workload_phases=workload_phases,
            task_success_rate=compute_task_success_rate(tasks_succeeded, tasks_attempted),
            latency_ms=compute_latency_percentiles(all_latencies),
        )
    finally:
        if not skip_up_down:
            _run_cmd(_compose_cmd(compose_files, project, "down", "-v", "--remove-orphans"), timeout=120.0)
        if prev_proj_env is None:
            os.environ.pop("AIAGENT_COMPOSE_PROJECT", None)
        else:
            os.environ["AIAGENT_COMPOSE_PROJECT"] = prev_proj_env
        if prev_att_dir_env is None:
            os.environ.pop("AIAGENT_ATTESTATION_HOST_DIR", None)
        else:
            os.environ["AIAGENT_ATTESTATION_HOST_DIR"] = prev_att_dir_env


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Real Full-Stack Docker Compose Resource Benchmark Runner (R2-06)")
    parser.add_argument(
        "--profiles",
        default="core-2g",
        help="Comma-separated profiles (e.g. core-2g,standard-4g,expanded-8g)",
    )
    parser.add_argument(
        "--workload-mode",
        choices=["idle", "http", "mixed"],
        default="mixed",
        help="Workload execution mode: idle, http, or mixed (real agent+memory+sandbox+browser+concurrent)",
    )
    parser.add_argument("--duration-s", type=float, default=60.0)
    parser.add_argument("--sample-interval-s", type=float, default=1.5)
    parser.add_argument("--idle-reclaim-wait-s", type=float, default=15.0)
    parser.add_argument("--compose-files", default=None, help="Comma-separated compose file overrides")
    parser.add_argument("--project", default="aiagent-bench")
    parser.add_argument("--api-base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--api-token", default=None)
    parser.add_argument("--postgres-service", default="postgres")
    parser.add_argument("--postgres-user", default="postgres")
    parser.add_argument("--postgres-db", default="aiagent")
    parser.add_argument("--skip-up-down", action="store_true")
    parser.add_argument("--output-json", type=Path, default=None)
    ns = parser.parse_args(argv)

    profiles = [p.strip() for p in ns.profiles.split(",") if p.strip()]
    explicit_files = [f.strip() for f in ns.compose_files.split(",") if f.strip()] if ns.compose_files else None
    api_token = ns.api_token or os.environ.get("AIAGENT_BENCH_API_TOKEN") or None

    reports: list[dict[str, Any]] = []
    for prof in profiles:
        files = resolve_compose_files(prof, explicit_files)
        proj = ns.project if len(profiles) == 1 else f"{ns.project}-{prof}"
        reports.append(
            benchmark_profile(
                profile=prof,
                project=proj,
                compose_files=files,
                duration_s=ns.duration_s,
                idle_reclaim_wait_s=ns.idle_reclaim_wait_s,
                api_base_url=ns.api_base_url,
                api_token=api_token,
                postgres_service=ns.postgres_service,
                postgres_user=ns.postgres_user,
                postgres_db=ns.postgres_db,
                skip_up_down=ns.skip_up_down,
                workload_mode=ns.workload_mode,
                sample_interval_s=ns.sample_interval_s,
            )
        )

    top_class = (
        reports[0]["benchmarkClassification"]
        if len(reports) == 1
        else BenchmarkClass.MIXED_WORKLOAD_SOAK
        if ns.workload_mode == "mixed"
        else BenchmarkClass.HTTP_READ_BENCHMARK
        if ns.workload_mode == "http"
        else BenchmarkClass.IDLE_STACK_BENCHMARK
    )
    payload: dict[str, Any] = {
        "schemaVersion": "2.0",
        "benchmarkKind": "docker_compose_fullstack",
        "benchmarkClassification": top_class,
        "validClassifications": list(BENCHMARK_CLASSIFICATIONS),
        "workloadMode": ns.workload_mode,
        "measuredAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "profiles": reports,
    }
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    if ns.output_json is not None:
        ns.output_json.parent.mkdir(parents=True, exist_ok=True)
        ns.output_json.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
