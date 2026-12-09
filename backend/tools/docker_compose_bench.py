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
import shutil
import subprocess
import sys
import tempfile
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
NOT_APPLICABLE = "NOT_APPLICABLE"

REQUIRED_BINDING_ENV_VARS: tuple[str, ...] = (
    "AIAGENT_DEPLOYMENT_IDENTITY",
    "AIAGENT_COMPOSE_PROJECT",
    "AIAGENT_ENGINE_IDENTITY",
    "AIAGENT_EFFECTIVE_COMPOSE_SHA256",
)

PROVIDER_MODE_FIXTURE = "local_test_fixture_via_sentinel"
PROVIDER_MODE_UNCONFIGURED = "unconfigured_or_external"
LIVE_EXTERNAL_PROVIDER_VERIFIED = False

AGENT_EXECUTION_BENCHMARK = "AGENT_EXECUTION_BENCHMARK"
MEMORY_API_BENCHMARK = "MEMORY_API_BENCHMARK"
CONCURRENT_AGENT_BENCHMARK = "CONCURRENT_AGENT_BENCHMARK"

TERMINAL_RUN_STATES: frozenset[str] = frozenset(
    {"SUCCEEDED", "FAILED", "CANCELLED", "EXPIRED", "BUDGET_EXHAUSTED", "PARTIAL"}
)

LATENCY_CATEGORIES: tuple[str, ...] = (
    "httpAdmissionMs",
    "httpReadMs",
    "queueWaitMs",
    "agentExecutionMs",
    "toolExecutionMs",
    "sandboxRpcMs",
    "browserDebugMs",
    "endToEndTaskMs",
)


class PhaseStatus(StrEnum):
    """Canonical phase execution status (R3-04)."""

    PASS = "PASS"  # noqa: S105
    FAIL = "FAIL"
    NOT_VERIFIED = "NOT_VERIFIED"
    NOT_APPLICABLE = "NOT_APPLICABLE"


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


def build_latency_by_category(
    raw_by_category: dict[str, list[float]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute per-category latency percentiles without mixing distinct workload latency domains."""
    raw = raw_by_category or {}
    return {cat: compute_latency_percentiles(list(raw.get(cat) or [])) for cat in LATENCY_CATEGORIES}


def compute_sweep_line_concurrency(run_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute exact simultaneous RUNNING overlap, queue wait, and terminal counts from `agent.runs` rows."""
    events: list[tuple[float, int]] = []
    queue_waits_ms: list[float] = []
    succeeded = 0
    failed = 0
    cancelled = 0
    other_terminal = 0
    non_terminal = 0

    for row in run_rows:
        status = str(row.get("statusCode") or row.get("status_code") or "").upper()
        if status == "SUCCEEDED":
            succeeded += 1
        elif status == "FAILED":
            failed += 1
        elif status == "CANCELLED":
            cancelled += 1
        elif status in TERMINAL_RUN_STATES:
            other_terminal += 1
        else:
            non_terminal += 1

        created = row.get("createdAtEpoch")
        started = row.get("startedAtEpoch")
        ended = row.get("endedAtEpoch")
        if _is_real_num(created) and _is_real_num(started):
            queue_waits_ms.append(max(0.0, (float(started) - float(created)) * 1000.0))
        if _is_real_num(started) and _is_real_num(ended) and float(ended) >= float(started):
            # End events (-1) sort before start events (+1) at identical timestamps.
            events.append((float(started), 1))
            events.append((float(ended), -1))

    events.sort(key=lambda item: (item[0], item[1]))
    cur = 0
    max_running = 0
    for _, delta in events:
        cur += delta
        max_running = max(max_running, cur)

    return {
        "maxSimultaneousRunning": max_running if events else (0 if run_rows else NOT_VERIFIED),
        "queueWaitMs": compute_latency_percentiles(queue_waits_ms),
        "rawQueueWaitMs": queue_waits_ms,
        "succeededCount": succeeded,
        "failedCount": failed,
        "cancelledCount": cancelled,
        "otherTerminalCount": other_terminal,
        "nonTerminalCount": non_terminal,
        "observedRunCount": len(run_rows),
    }


def evaluate_benchmark_gate(report: dict[str, Any]) -> dict[str, Any]:
    """Strict pass/fail gate evaluator for a single profile benchmark report (R3-04)."""
    failures: list[str] = []
    workload_mode = str(report.get("workloadMode") or "idle")
    reliability = report.get("reliabilitySummary") or {}
    if reliability.get("anyOomKilled") is True:
        failures.append("container_oom_killed")

    metrics = report.get("workloadMetrics") or {}
    reclaimed = metrics.get("postIdleChromiumReclaimed")
    phases = report.get("workloadPhases") if isinstance(report.get("workloadPhases"), dict) else {}
    browser_phase = phases.get("browser") if isinstance(phases.get("browser"), dict) else {}
    browser_ran = browser_phase.get("status") in (PhaseStatus.PASS.value, PhaseStatus.FAIL.value)
    if reclaimed is False:
        failures.append("post_idle_chromium_not_reclaimed")
    elif (workload_mode == "mixed" or browser_ran) and reclaimed is not True:
        failures.append("post_idle_chromium_reclaim_not_verified")

    required_phases: tuple[str, ...]
    if workload_mode == "mixed":
        required_phases = ("agentMemory", "sandbox", "browser", "concurrent", "httpRead")
    elif workload_mode == "http":
        required_phases = ("httpRead",)
    else:
        required_phases = ()

    for req_phase in required_phases:
        pdata = phases.get(req_phase)
        if not isinstance(pdata, dict):
            failures.append(f"required_phase_missing:{req_phase}")
            continue
        pstatus = str(pdata.get("status") or NOT_VERIFIED)
        if pstatus == PhaseStatus.FAIL.value:
            failures.append(f"phase_failed:{req_phase}")
        elif pstatus != PhaseStatus.PASS.value:
            failures.append(f"required_phase_not_verified:{req_phase}:{pstatus}")

    for pname, pdata in phases.items():
        if not isinstance(pdata, dict):
            continue
        pstatus = str(pdata.get("status") or "")
        if pstatus == PhaseStatus.FAIL.value and f"phase_failed:{pname}" not in failures:
            failures.append(f"phase_failed:{pname}")

    agent_phase = phases.get("agentMemory")
    if isinstance(agent_phase, dict) and agent_phase.get("status") not in (None, PhaseStatus.NOT_APPLICABLE.value):
        if agent_phase.get("tombstoneLogVerified") is not True:
            failures.append("tombstone_verification_failed")
        if "runState" in agent_phase and agent_phase.get("runState") != "SUCCEEDED":
            failures.append(f"agent_run_not_succeeded:{agent_phase.get('runState')}")
        elif agent_phase.get("agentExecutionVerified") is False:
            failures.append("agent_execution_not_verified")

    conc_phase = phases.get("concurrent")
    if isinstance(conc_phase, dict) and conc_phase.get("status") not in (None, PhaseStatus.NOT_APPLICABLE.value):
        failed_cnt = conc_phase.get("failedCount")
        non_term_cnt = conc_phase.get("nonTerminalCount")
        if isinstance(failed_cnt, int) and failed_cnt > 0:
            failures.append(f"concurrent_agent_failed:{failed_cnt}")
        if isinstance(non_term_cnt, int) and non_term_cnt > 0:
            failures.append(f"concurrent_agent_non_terminal:{non_term_cnt}")

    ok = len(failures) == 0
    return {
        "ok": ok,
        "status": PhaseStatus.PASS.value if ok else PhaseStatus.FAIL.value,
        "failures": failures,
    }


def _max_or_not_verified(values: list[int | float]) -> int | float | str:
    if not values:
        return NOT_VERIFIED
    return max(values)


def _is_real_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_real_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _peak_with_timestamp(series: list[tuple[int | float, str | None]]) -> tuple[int | float | str, str | None]:
    if not series:
        return NOT_VERIFIED, None
    best_val, best_ts = max(series, key=lambda pair: pair[0])
    return best_val, best_ts


def _sum_per_container_peaks(
    per_container_peaks: dict[str, dict[str, int | float | str]], metric: str
) -> int | float | str:
    vals = [m.get(metric) for m in per_container_peaks.values() if _is_real_num(m.get(metric))]
    if not vals:
        return NOT_VERIFIED
    total = sum(vals)  # type: ignore[arg-type]
    return round(total, 4) if metric == "cpuPercent" else int(total)


def aggregate_continuous_samples(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate time-series resource samples into simultaneous peaks and lifetime peak sums without fabricating zeros."""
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
            "simultaneousPeaks": {
                "peakTimestamp": NOT_VERIFIED,
                "peakTotalContainerMemUsedBytes": NOT_VERIFIED,
                "peakContainerMemTimestamp": NOT_VERIFIED,
                "peakTotalCgroupCurrentBytes": NOT_VERIFIED,
                "peakCgroupCurrentTimestamp": NOT_VERIFIED,
                "peakTotalRssBytes": NOT_VERIFIED,
                "peakRssTimestamp": NOT_VERIFIED,
                "peakTotalPssBytes": NOT_VERIFIED,
                "peakPssTimestamp": NOT_VERIFIED,
                "peakTotalCpuPercent": NOT_VERIFIED,
                "peakCpuTimestamp": NOT_VERIFIED,
                "peakTotalPids": NOT_VERIFIED,
                "peakPidsTimestamp": NOT_VERIFIED,
                "peakTotalThreads": NOT_VERIFIED,
                "peakThreadsTimestamp": NOT_VERIFIED,
            },
            "lifetimePeakSums": {
                "sumOfPerContainerCgroupPeakBytes": NOT_VERIFIED,
                "sumOfPerContainerMemUsedPeakBytes": NOT_VERIFIED,
                "sumOfPerContainerRssPeakBytes": NOT_VERIFIED,
                "sumOfPerContainerPssPeakBytes": NOT_VERIFIED,
                "sumOfPerContainerCpuPeakPercent": NOT_VERIFIED,
                "sumOfPerContainerPidsPeak": NOT_VERIFIED,
                "sumOfPerContainerThreadsPeak": NOT_VERIFIED,
            },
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

    total_mem_series: list[tuple[int, str | None]] = []
    total_cg_cur_series: list[tuple[int, str | None]] = []
    total_cg_peak_series: list[int] = []
    total_rss_series: list[tuple[int, str | None]] = []
    total_pss_series: list[tuple[int, str | None]] = []
    total_cpu_series: list[tuple[float, str | None]] = []
    total_pids_series: list[tuple[int, str | None]] = []
    total_threads_series: list[tuple[int, str | None]] = []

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
        ts_raw = sample.get("capturedAt")
        ts = str(ts_raw) if isinstance(ts_raw, str) and ts_raw else None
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
            total_mem_series.append((sum(s_mem), ts))
        if s_cg_cur:
            total_cg_cur_series.append((sum(s_cg_cur), ts))
        if s_cg_peak:
            total_cg_peak_series.append(sum(s_cg_peak))
        if s_rss:
            total_rss_series.append((sum(s_rss), ts))
        if s_pss:
            total_pss_series.append((sum(s_pss), ts))
        if s_cpu:
            total_cpu_series.append((round(sum(s_cpu), 4), ts))
        if s_pids:
            total_pids_series.append((sum(s_pids), ts))
        if s_threads:
            total_threads_series.append((sum(s_threads), ts))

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

    sim_mem, sim_mem_ts = _peak_with_timestamp(total_mem_series)
    sim_cg_cur, sim_cg_cur_ts = _peak_with_timestamp(total_cg_cur_series)
    sim_rss, sim_rss_ts = _peak_with_timestamp(total_rss_series)
    sim_pss, sim_pss_ts = _peak_with_timestamp(total_pss_series)
    sim_cpu, sim_cpu_ts = _peak_with_timestamp(total_cpu_series)
    sim_pids, sim_pids_ts = _peak_with_timestamp(total_pids_series)
    sim_threads, sim_threads_ts = _peak_with_timestamp(total_threads_series)

    lifetime_cg_peak_sum = _sum_per_container_peaks(per_container_peaks, "cgroupMemoryPeakBytes")

    return {
        "status": "VERIFIED",
        "sampleCount": len(samples),
        "peakTotalContainerMemUsedBytes": sim_mem,
        "peakTotalCgroupCurrentBytes": sim_cg_cur,
        "peakTotalCgroupPeakBytes": _max_or_not_verified(total_cg_peak_series),
        "peakTotalRssBytes": sim_rss,
        "peakTotalPssBytes": sim_pss,
        "peakTotalCpuPercent": sim_cpu,
        "peakTotalPids": sim_pids,
        "peakTotalThreads": sim_threads,
        "simultaneousPeaks": {
            "peakTimestamp": sim_mem_ts if sim_mem_ts is not None else NOT_VERIFIED,
            "peakTotalContainerMemUsedBytes": sim_mem,
            "peakContainerMemTimestamp": sim_mem_ts if sim_mem_ts is not None else NOT_VERIFIED,
            "peakTotalCgroupCurrentBytes": sim_cg_cur,
            "peakCgroupCurrentTimestamp": sim_cg_cur_ts if sim_cg_cur_ts is not None else NOT_VERIFIED,
            "peakTotalRssBytes": sim_rss,
            "peakRssTimestamp": sim_rss_ts if sim_rss_ts is not None else NOT_VERIFIED,
            "peakTotalPssBytes": sim_pss,
            "peakPssTimestamp": sim_pss_ts if sim_pss_ts is not None else NOT_VERIFIED,
            "peakTotalCpuPercent": sim_cpu,
            "peakCpuTimestamp": sim_cpu_ts if sim_cpu_ts is not None else NOT_VERIFIED,
            "peakTotalPids": sim_pids,
            "peakPidsTimestamp": sim_pids_ts if sim_pids_ts is not None else NOT_VERIFIED,
            "peakTotalThreads": sim_threads,
            "peakThreadsTimestamp": sim_threads_ts if sim_threads_ts is not None else NOT_VERIFIED,
        },
        "lifetimePeakSums": {
            "sumOfPerContainerCgroupPeakBytes": lifetime_cg_peak_sum,
            "sumOfPerContainerMemUsedPeakBytes": _sum_per_container_peaks(per_container_peaks, "memUsedBytes"),
            "sumOfPerContainerRssPeakBytes": _sum_per_container_peaks(per_container_peaks, "rssBytes"),
            "sumOfPerContainerPssPeakBytes": _sum_per_container_peaks(per_container_peaks, "pssBytes"),
            "sumOfPerContainerCpuPeakPercent": _sum_per_container_peaks(per_container_peaks, "cpuPercent"),
            "sumOfPerContainerPidsPeak": _sum_per_container_peaks(per_container_peaks, "pids"),
            "sumOfPerContainerThreadsPeak": _sum_per_container_peaks(per_container_peaks, "threads"),
        },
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
    latency_by_category_ms: dict[str, Any] | None = None,
    provider_mode: str = PROVIDER_MODE_UNCONFIGURED,
    live_external_provider_verified: bool = LIVE_EXTERNAL_PROVIDER_VERIFIED,
    workload_duration: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble the canonical full-stack Docker Compose benchmark JSON payload for one profile."""
    if benchmark_classification not in BENCHMARK_CLASSIFICATIONS:
        raise ValueError(f"invalid benchmarkClassification: {benchmark_classification!r}")
    any_oom = any(bool(c.get("oomKilled")) for c in containers)
    total_restarts = sum(int(c.get("restartCount", 0) or 0) for c in containers)

    post_chrom = (post_idle_reclaim.get("processCounts") or {}).get("chromiumInCell")
    post_idle_reclaimed: bool | str = post_chrom == 0 if _is_real_int(post_chrom) else NOT_VERIFIED

    report: dict[str, Any] = {
        "schemaVersion": "2.1",
        "benchmarkKind": "docker_compose_fullstack",
        "benchmarkClassification": benchmark_classification,
        "executedClassifications": executed_classifications or [benchmark_classification],
        "workloadMode": workload_mode,
        "providerMode": provider_mode,
        "liveExternalProviderVerified": live_external_provider_verified,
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
        "workloadDuration": workload_duration
        if workload_duration is not None
        else {"iterationsCompleted": 0, "targetDurationS": NOT_VERIFIED, "actualDurationS": NOT_VERIFIED},
        "workloadMetrics": {
            "taskSuccessRate": task_success_rate,
            "latencyMs": latency_ms if latency_ms is not None else compute_latency_percentiles([]),
            "latencyByCategoryMs": latency_by_category_ms
            if latency_by_category_ms is not None
            else build_latency_by_category(),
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
    report["gate"] = evaluate_benchmark_gate(report)
    return report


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


def _read_tombstone_stats(compose_files: list[Path], project: str) -> dict[str, Any] | None:
    """Inspect `/var/lib/aiagent/memory-tombstones` inside `api` container."""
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
    if tomb_check.returncode == 0 and tomb_check.stdout.strip():
        try:
            data = json.loads(tomb_check.stdout.strip().splitlines()[-1])
            if isinstance(data, dict):
                return data
        except ValueError:
            return None
    return None


def _poll_task_terminal(
    api_base_url: str,
    task_id: str,
    api_token: str,
    *,
    timeout_s: float = 45.0,
    poll_interval_s: float = 0.4,
) -> tuple[str | None, float]:
    """Poll `GET /v1/tasks/{taskId}` until a terminal run state is reached or deadline expires."""
    base = api_base_url.rstrip("/")
    headers = {"Authorization": f"Bearer {api_token}"}
    t0 = time.perf_counter()
    deadline = time.monotonic() + max(1.0, timeout_s)
    last_state: str | None = None
    while time.monotonic() < deadline:
        code, _, body = _http_call(f"{base}/v1/tasks/{task_id}", headers=headers, timeout=10.0)
        if code == 200 and body:
            try:
                data = json.loads(body.decode("utf-8"))
                run_obj = data.get("run") if isinstance(data.get("run"), dict) else {}
                state = str(run_obj.get("state") or data.get("state") or "").upper() or None
                if state:
                    last_state = state
                if state in TERMINAL_RUN_STATES:
                    return state, (time.perf_counter() - t0) * 1000.0
            except ValueError:
                pass
        time.sleep(poll_interval_s)
    return last_state, (time.perf_counter() - t0) * 1000.0


def _psql_query(
    compose_files: list[Path],
    project: str,
    *,
    postgres_service: str,
    postgres_user: str,
    postgres_db: str,
    sql: str,
    timeout: float = 15.0,
) -> str | None:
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
        timeout=timeout,
    )
    if res.returncode != 0:
        return None
    return res.stdout


def _query_agent_task_pg_evidence(
    compose_files: list[Path],
    project: str,
    *,
    postgres_service: str,
    postgres_user: str,
    postgres_db: str,
    task_id: str,
) -> dict[str, Any]:
    """Query PostgreSQL for real agent run completion, model attempts, and confirmed sandbox_exec tool attempts."""
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", task_id):
        return {
            "runState": NOT_VERIFIED,
            "leaseEpoch": 0,
            "completedModelAttempts": 0,
            "confirmedSandboxExecAttempts": 0,
            "agentExecutionMs": None,
            "queueWaitMs": None,
            "toolExecutionMs": None,
        }
    run_sql = (
        "SELECT status_code, COALESCE(lease_epoch, 0), "
        "COALESCE(EXTRACT(EPOCH FROM (ended_at - started_at)) * 1000.0, -1), "
        "COALESCE(EXTRACT(EPOCH FROM (started_at - created_at)) * 1000.0, -1) "
        f"FROM agent.runs WHERE task_id = '{task_id}'::uuid ORDER BY attempt_no DESC LIMIT 1;"
    )
    model_sql = (
        "SELECT count(*)::bigint FROM agent.model_attempts "
        f"WHERE task_id = '{task_id}'::uuid AND status_code = 'COMPLETED';"
    )
    tool_sql = (
        "SELECT count(*)::bigint, "
        "COALESCE(MAX(EXTRACT(EPOCH FROM (ta.ended_at - ta.started_at)) * 1000.0), -1) "
        "FROM agent.tool_attempts ta "
        "JOIN agent.tool_intents ti ON ti.tenant_id = ta.tenant_id AND ti.id = ta.tool_intent_id "
        f"WHERE ti.task_id = '{task_id}'::uuid AND ti.tool_key = 'sandbox_exec' AND ta.status_code = 'CONFIRMED';"
    )

    run_state: str = NOT_VERIFIED
    lease_epoch = 0
    agent_exec_ms: float | None = None
    queue_wait_ms: float | None = None
    run_out = _psql_query(
        compose_files,
        project,
        postgres_service=postgres_service,
        postgres_user=postgres_user,
        postgres_db=postgres_db,
        sql=run_sql,
    )
    if run_out and run_out.strip():
        parts = [x.strip() for x in run_out.strip().splitlines()[0].split("|")]
        if len(parts) >= 4:
            run_state = parts[0] or NOT_VERIFIED
            try:
                lease_epoch = int(parts[1])
            except ValueError:
                lease_epoch = 0
            try:
                v_exec = float(parts[2])
                if v_exec >= 0:
                    agent_exec_ms = round(v_exec, 4)
            except ValueError:
                pass
            try:
                v_qw = float(parts[3])
                if v_qw >= 0:
                    queue_wait_ms = round(v_qw, 4)
            except ValueError:
                pass

    completed_models = 0
    model_out = _psql_query(
        compose_files,
        project,
        postgres_service=postgres_service,
        postgres_user=postgres_user,
        postgres_db=postgres_db,
        sql=model_sql,
    )
    if model_out and model_out.strip():
        try:
            completed_models = int(model_out.strip().splitlines()[0].strip())
        except ValueError:
            completed_models = 0

    confirmed_tools = 0
    tool_exec_ms: float | None = None
    tool_out = _psql_query(
        compose_files,
        project,
        postgres_service=postgres_service,
        postgres_user=postgres_user,
        postgres_db=postgres_db,
        sql=tool_sql,
    )
    if tool_out and tool_out.strip():
        tparts = [x.strip() for x in tool_out.strip().splitlines()[0].split("|")]
        if len(tparts) >= 2:
            try:
                confirmed_tools = int(tparts[0])
            except ValueError:
                confirmed_tools = 0
            try:
                v_tool = float(tparts[1])
                if v_tool >= 0:
                    tool_exec_ms = round(v_tool, 4)
            except ValueError:
                pass

    return {
        "runState": run_state,
        "leaseEpoch": lease_epoch,
        "completedModelAttempts": completed_models,
        "confirmedSandboxExecAttempts": confirmed_tools,
        "agentExecutionMs": agent_exec_ms,
        "queueWaitMs": queue_wait_ms,
        "toolExecutionMs": tool_exec_ms,
    }


def _query_concurrent_runs_pg(
    compose_files: list[Path],
    project: str,
    *,
    postgres_service: str,
    postgres_user: str,
    postgres_db: str,
    task_ids: list[str],
) -> list[dict[str, Any]]:
    """Query `agent.runs` timing & terminal status rows for a batch of concurrent task IDs."""
    valid_ids = [tid for tid in task_ids if re.fullmatch(r"[0-9a-fA-F-]{36}", tid)]
    if not valid_ids:
        return []
    in_clause = ", ".join(f"'{tid}'::uuid" for tid in valid_ids)
    sql = (
        "SELECT task_id::text, status_code, "
        "COALESCE(EXTRACT(EPOCH FROM created_at)::text, ''), "
        "COALESCE(EXTRACT(EPOCH FROM started_at)::text, ''), "
        "COALESCE(EXTRACT(EPOCH FROM ended_at)::text, '') "
        f"FROM agent.runs WHERE task_id IN ({in_clause});"
    )
    out = _psql_query(
        compose_files,
        project,
        postgres_service=postgres_service,
        postgres_user=postgres_user,
        postgres_db=postgres_db,
        sql=sql,
    )
    if not out:
        return []
    rows: list[dict[str, Any]] = []
    for line in out.splitlines():
        text = line.strip()
        if not text:
            continue
        parts = [x.strip() for x in text.split("|")]
        if len(parts) < 5:
            continue

        def _f(val: str) -> float | None:
            if not val:
                return None
            try:
                return float(val)
            except ValueError:
                return None

        rows.append(
            {
                "taskId": parts[0],
                "statusCode": parts[1],
                "createdAtEpoch": _f(parts[2]),
                "startedAtEpoch": _f(parts[3]),
                "endedAtEpoch": _f(parts[4]),
            }
        )
    return rows


def _run_agent_and_memory_workload(
    compose_files: list[Path],
    project: str,
    api_base_url: str,
    api_token: str | None,
    *,
    postgres_service: str = "postgres",
    postgres_user: str = "postgres",
    postgres_db: str = "aiagent",
    agent_timeout_s: float = 45.0,
) -> tuple[dict[str, Any], dict[str, list[float]], int, int]:
    """Execute real Agent+Tool completion (AGENT_EXECUTION_BENCHMARK) + Memory API + Tombstone delta check."""
    cat_lats: dict[str, list[float]] = {
        "httpAdmissionMs": [],
        "endToEndTaskMs": [],
        "queueWaitMs": [],
        "agentExecutionMs": [],
        "toolExecutionMs": [],
    }
    if not api_token:
        return (
            {
                "classification": AGENT_EXECUTION_BENCHMARK,
                "memoryClassification": MEMORY_API_BENCHMARK,
                "status": PhaseStatus.NOT_VERIFIED.value,
                "reason": "no_api_token_available",
            },
            cat_lats,
            0,
            0,
        )

    base = api_base_url.rstrip("/")
    auth_headers = {"Authorization": f"Bearer {api_token}"}
    auth_json = {**auth_headers, "Content-Type": "application/json"}
    attempted = 1
    succeeded = 0

    # 1. Submit real Agent+Tool task (`[BENCH_TOOL:sandbox_exec]`)
    t_code, t_lat, t_body = _http_call(
        f"{base}/v1/tasks",
        method="POST",
        headers=auth_json,
        body=json.dumps(
            {
                "schemaVersion": "1.0",
                "profile": "sandbox",
                "goal": "[BENCH_TOOL:sandbox_exec] R3-04 real agent+tool completion",
            }
        ).encode("utf-8"),
    )
    cat_lats["httpAdmissionMs"].append(t_lat)
    if t_code not in (200, 201):
        return (
            {
                "classification": AGENT_EXECUTION_BENCHMARK,
                "memoryClassification": MEMORY_API_BENCHMARK,
                "status": PhaseStatus.FAIL.value,
                "error": f"POST /v1/tasks returned {t_code}",
            },
            cat_lats,
            succeeded,
            attempted,
        )
    task_id = str(json.loads(t_body.decode("utf-8"))["taskId"])

    # 2. Poll until terminal run state and verify PostgreSQL run/model/tool records
    polled_state, e2e_ms = _poll_task_terminal(api_base_url, task_id, api_token, timeout_s=agent_timeout_s)
    cat_lats["endToEndTaskMs"].append(e2e_ms)
    pg_ev = _query_agent_task_pg_evidence(
        compose_files,
        project,
        postgres_service=postgres_service,
        postgres_user=postgres_user,
        postgres_db=postgres_db,
        task_id=task_id,
    )
    run_state = pg_ev["runState"] if pg_ev["runState"] != NOT_VERIFIED else (polled_state or NOT_VERIFIED)
    lease_epoch = int(pg_ev["leaseEpoch"])
    completed_models = int(pg_ev["completedModelAttempts"])
    confirmed_tools = int(pg_ev["confirmedSandboxExecAttempts"])
    if _is_real_num(pg_ev.get("agentExecutionMs")):
        cat_lats["agentExecutionMs"].append(float(pg_ev["agentExecutionMs"]))
    if _is_real_num(pg_ev.get("queueWaitMs")):
        cat_lats["queueWaitMs"].append(float(pg_ev["queueWaitMs"]))
    if _is_real_num(pg_ev.get("toolExecutionMs")):
        cat_lats["toolExecutionMs"].append(float(pg_ev["toolExecutionMs"]))

    agent_execution_verified = (
        run_state == "SUCCEEDED" and lease_epoch >= 1 and completed_models >= 2 and confirmed_tools >= 1
    )
    if agent_execution_verified:
        succeeded += 1

    # 3. Encrypted memory source artifact put (`api -> model-gateway` RPC)
    src_code, src_lat, src_body = _http_call(
        f"{base}/v1/tasks/{task_id}/memory/source",
        method="POST",
        headers={**auth_headers, "Content-Type": "text/plain; charset=utf-8"},
        body=b"R3-04 real mixed workload encrypted memory source artifact",
    )
    cat_lats["httpAdmissionMs"].append(src_lat)
    if src_code not in (200, 201):
        return (
            {
                "classification": AGENT_EXECUTION_BENCHMARK,
                "memoryClassification": MEMORY_API_BENCHMARK,
                "status": PhaseStatus.FAIL.value,
                "taskId": task_id,
                "runState": run_state,
                "leaseEpoch": lease_epoch,
                "completedModelAttempts": completed_models,
                "confirmedSandboxExecAttempts": confirmed_tools,
                "agentExecutionVerified": agent_execution_verified,
                "error": f"POST memory/source returned {src_code}",
            },
            cat_lats,
            succeeded,
            attempted,
        )
    artifact_id = str(json.loads(src_body.decode("utf-8"))["artifactId"])

    # 4. Memory create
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
    cat_lats["httpAdmissionMs"].append(m_lat)
    if m_code not in (200, 201):
        return (
            {
                "classification": AGENT_EXECUTION_BENCHMARK,
                "memoryClassification": MEMORY_API_BENCHMARK,
                "status": PhaseStatus.FAIL.value,
                "taskId": task_id,
                "artifactId": artifact_id,
                "runState": run_state,
                "leaseEpoch": lease_epoch,
                "completedModelAttempts": completed_models,
                "confirmedSandboxExecAttempts": confirmed_tools,
                "agentExecutionVerified": agent_execution_verified,
                "error": f"POST memory returned {m_code}",
            },
            cat_lats,
            succeeded,
            attempted,
        )
    memory_id = str(json.loads(m_body.decode("utf-8"))["memoryId"])

    # 5. Memory retrieve
    g_code, g_lat, g_body = _http_call(f"{base}/v1/tasks/{task_id}/memory", headers=auth_headers)
    cat_lats["httpAdmissionMs"].append(g_lat)
    items = json.loads(g_body.decode("utf-8")).get("items") or [] if g_code == 200 else []
    retrieved = any(str(it.get("id") or it.get("memoryId")) == memory_id for it in items)

    # 6. Capture tombstone BEFORE delete, delete memory, then capture tombstone AFTER delete
    tomb_before = _read_tombstone_stats(compose_files, project) or {}
    d_code, d_lat, _ = _http_call(
        f"{base}/v1/tasks/{task_id}/memory/{memory_id}",
        method="DELETE",
        headers=auth_headers,
    )
    cat_lats["httpAdmissionMs"].append(d_lat)
    deleted_ok = d_code in (200, 204)
    tomb_after = _read_tombstone_stats(compose_files, project) or {}

    tombstone_verified: bool | str = NOT_VERIFIED
    if tomb_after:
        before_lines = int(tomb_before.get("lineCount", 0)) if tomb_before else 0
        after_lines = int(tomb_after.get("lineCount", 0))
        tombstone_verified = (
            bool(tomb_after.get("dirExists"))
            and int(tomb_after.get("fileCount", 0)) >= 1
            and after_lines > before_lines
        )

    memory_ok = retrieved and deleted_ok and (tombstone_verified is True)
    ok = agent_execution_verified and memory_ok
    return (
        {
            "classification": AGENT_EXECUTION_BENCHMARK,
            "memoryClassification": MEMORY_API_BENCHMARK,
            "status": PhaseStatus.PASS.value if ok else PhaseStatus.FAIL.value,
            "agentExecutionStatus": PhaseStatus.PASS.value if agent_execution_verified else PhaseStatus.FAIL.value,
            "memoryApiStatus": PhaseStatus.PASS.value if memory_ok else PhaseStatus.FAIL.value,
            "taskId": task_id,
            "runState": run_state,
            "leaseEpoch": lease_epoch,
            "completedModelAttempts": completed_models,
            "confirmedSandboxExecAttempts": confirmed_tools,
            "agentExecutionVerified": agent_execution_verified,
            "artifactId": artifact_id,
            "memoryId": memory_id,
            "memoryRetrieved": retrieved,
            "memoryDeletedStatus": d_code,
            "tombstoneLogVerified": tombstone_verified,
            "tombstoneBefore": tomb_before,
            "tombstoneAfter": tomb_after,
            "latencyMs": compute_latency_percentiles(cat_lats["httpAdmissionMs"]),
            "endToEndTaskMs": round(e2e_ms, 4),
        },
        cat_lats,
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
    compose_files: list[Path] | None = None,
    project: str | None = None,
    postgres_service: str = "postgres",
    postgres_user: str = "postgres",
    postgres_db: str = "aiagent",
    timeout_s: float = 60.0,
) -> tuple[dict[str, Any], dict[str, list[float]], int, int]:
    """Submit burst_n = profile_limit + 2 tasks concurrently with [BENCH_DELAY_MS:1200] and verify real overlap."""
    cat_lats: dict[str, list[float]] = {
        "httpAdmissionMs": [],
        "queueWaitMs": [],
        "endToEndTaskMs": [],
    }
    if not api_token:
        return (
            {
                "classification": CONCURRENT_AGENT_BENCHMARK,
                "status": PhaseStatus.NOT_VERIFIED.value,
                "reason": "no_api_token_available",
            },
            cat_lats,
            0,
            0,
        )

    base = api_base_url.rstrip("/")
    headers = {"Authorization": f"Bearer {api_token}", "Content-Type": "application/json"}
    profile_limit = PROFILE_CONCURRENCY_LIMITS.get(profile, 2)
    burst_n = profile_limit + 2

    def _create_one(label: str) -> tuple[int | None, float, str | None]:
        code, lat, body = _http_call(
            f"{base}/v1/tasks",
            method="POST",
            headers=headers,
            body=json.dumps(
                {
                    "schemaVersion": "1.0",
                    "goal": f"[BENCH_DELAY_MS:1200] R3-04 concurrent {label}",
                }
            ).encode("utf-8"),
            timeout=15.0,
        )
        tid: str | None = None
        if code in (200, 201) and body:
            try:
                tid = str(json.loads(body.decode("utf-8")).get("taskId") or "") or None
            except ValueError:
                tid = None
        return code, lat, tid

    burst_statuses: list[int | None] = []
    created_task_ids: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=burst_n) as pool:
        futs = [pool.submit(_create_one, f"burst-{i}") for i in range(burst_n)]
        for fut in concurrent.futures.as_completed(futs):
            c, lat, tid = fut.result()
            cat_lats["httpAdmissionMs"].append(lat)
            burst_statuses.append(c)
            if tid:
                created_task_ids.append(tid)

    # Poll all admitted tasks concurrently to terminal state
    polled_states: dict[str, str | None] = {}
    if created_task_ids:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(created_task_ids)) as pool:
            poll_futs = {
                pool.submit(_poll_task_terminal, api_base_url, tid, api_token, timeout_s=timeout_s): tid
                for tid in created_task_ids
            }
            for fut in concurrent.futures.as_completed(poll_futs):
                tid = poll_futs[fut]
                st, e2e_ms = fut.result()
                polled_states[tid] = st
                cat_lats["endToEndTaskMs"].append(e2e_ms)

    # Query PostgreSQL agent.runs for exact sweep-line overlap and queue wait
    run_rows: list[dict[str, Any]] = []
    if compose_files and project and created_task_ids:
        run_rows = _query_concurrent_runs_pg(
            compose_files,
            project,
            postgres_service=postgres_service,
            postgres_user=postgres_user,
            postgres_db=postgres_db,
            task_ids=created_task_ids,
        )
    sweep = compute_sweep_line_concurrency(run_rows)
    cat_lats["queueWaitMs"].extend(sweep.pop("rawQueueWaitMs", []))

    backpressure_codes = [c for c in burst_statuses if c in (429, 503)]
    all_burst_handled = all(c in (200, 201, 429, 503) for c in burst_statuses)
    succeeded_cnt = int(sweep["succeededCount"])
    failed_cnt = int(sweep["failedCount"])
    cancelled_cnt = int(sweep["cancelledCount"])
    non_term_cnt = int(sweep["nonTerminalCount"])
    attempted = len(created_task_ids) if created_task_ids else burst_n
    ok = (
        all_burst_handled
        and len(created_task_ids) >= 1
        and failed_cnt == 0
        and non_term_cnt == 0
        and succeeded_cnt == len(created_task_ids)
    )
    return (
        {
            "classification": CONCURRENT_AGENT_BENCHMARK,
            "status": PhaseStatus.PASS.value if ok else PhaseStatus.FAIL.value,
            "profileConcurrencyLimit": profile_limit,
            "overLimitBurstSize": burst_n,
            "overLimitBurstStatuses": burst_statuses,
            "admittedTaskCount": len(created_task_ids),
            "backpressureRejectionCount": len(backpressure_codes),
            "maxSimultaneousRunning": sweep["maxSimultaneousRunning"],
            "queueWaitMs": sweep["queueWaitMs"],
            "succeededCount": succeeded_cnt,
            "failedCount": failed_cnt,
            "cancelledCount": cancelled_cnt,
            "otherTerminalCount": sweep["otherTerminalCount"],
            "nonTerminalCount": non_term_cnt,
            "taskSuccessRate": compute_task_success_rate(succeeded_cnt, attempted),
            "latencyMs": compute_latency_percentiles(cat_lats["httpAdmissionMs"]),
        },
        cat_lats,
        succeeded_cnt,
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


def _load_bench_attestation_keys(compose_dir: Path) -> tuple[bytes, bytes] | None:
    """Load Ed25519 signing/verify PEM keys if present, else HMAC hex key."""
    secrets_dir = compose_dir / "secrets"
    signing_p = secrets_dir / "attestation_signing_key"
    verify_p = secrets_dir / "attestation_verify_key"
    if signing_p.exists() and verify_p.exists():

        def _read_bytes(p: Path) -> bytes:
            try:
                return p.read_bytes().strip()
            except PermissionError:
                return _run_cmd(["sudo", "cat", str(p)], timeout=15.0).stdout.encode("utf-8").strip()

        return _read_bytes(signing_p), _read_bytes(verify_p)
    hmac_p = secrets_dir / "attestation_hmac_key"
    if not hmac_p.exists():
        return None
    try:
        raw_hex = hmac_p.read_text(encoding="utf-8").strip()
    except PermissionError:
        raw_hex = _run_cmd(["sudo", "cat", str(hmac_p)], timeout=15.0).stdout.strip()
    key = bytes.fromhex(raw_hex)
    return key, key


def build_bench_binding_env(
    *,
    project: str,
    compose_dir: Path,
    engine_identity: str,
    effective_compose_sha256: str = "",
) -> dict[str, str]:
    """Build the canonical binding environment variables for Docker Compose production benchmarks."""
    return {
        "AIAGENT_DEPLOYMENT_IDENTITY": f"bench-{project}",
        "AIAGENT_COMPOSE_PROJECT": project,
        "AIAGENT_ENGINE_IDENTITY": engine_identity,
        "AIAGENT_EFFECTIVE_COMPOSE_SHA256": effective_compose_sha256,
        "AIAGENT_ATTESTATION_HOST_DIR": str(compose_dir / "attestation"),
    }


def _query_bench_engine_identity() -> str:
    proc = _run_cmd(["docker", "info", "--format", "{{.ID}}"], timeout=15.0)
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip().splitlines()[0].strip()
    return "bench-local-engine"


def _cold_bootstrap_isolation_attestation(compose_files: list[Path], project: str) -> None:
    """Perform non-circular cold bootstrap isolation attestation before production `compose up`."""
    compose_dir = compose_files[0].resolve().parent
    att_dir = compose_dir / "attestation"
    att_dir.mkdir(parents=True, exist_ok=True)
    att_dir_iso = att_dir / "isolation.json"
    iso_path = compose_dir / "isolation.json"
    keys = _load_bench_attestation_keys(compose_dir)
    if keys is None:
        return
    signing_key, verify_key = keys
    if not att_dir_iso.exists():
        att_dir_iso.write_text("{}\n", encoding="utf-8")
        os.chmod(att_dir_iso, 0o644)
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
    effective_sha, _, _ = docker_attestation.inspect_effective_compose_config(
        project,
        compose_files=tuple(compose_files),
    )
    engine_id = _query_bench_engine_identity()
    os.environ.update(
        build_bench_binding_env(
            project=project,
            compose_dir=compose_dir,
            engine_identity=engine_id,
            effective_compose_sha256=effective_sha,
        )
    )
    att = docker_attestation.evaluate_container_posture(
        containers,
        internal_networks=internal_nets,
        direct_egress_blocked=probes["direct_egress_blocked"],
        rpc_authenticated=probes["rpc_authenticated"],
        landlock_enforced=probes["landlock_enforced"],
        cgroup_enforced=probes["cgroup_enforced"],
        workspace_isolated=probes["workspace_isolated"],
        verifier="r3:bench-bootstrap",
        deployment_identity=f"bench-{project}",
        engine_identity=engine_id,
        compose_project=project,
        effective_compose_sha256=effective_sha,
        attestation_phase=docker_attestation.AttestationPhase.BOOTSTRAP_PROBE.value,
        attestation_generation=1,
        deployment_generation=1,
        probe_details=probes.get("details") if isinstance(probes.get("details"), dict) else None,
    )
    signed_att = docker_attestation.sign_docker_attestation(att, signing_key)
    ok, failures = docker_attestation.write_attestation_atomically(att_dir_iso, signed_att, verify_key=verify_key)
    if not ok:
        raise RuntimeError(f"bench bootstrap attestation invalid: {', '.join(failures)}")
    os.chmod(att_dir_iso, 0o644)
    if iso_path.exists():
        os.chmod(iso_path, 0o644)


def _upgrade_full_runtime_attestation(compose_files: list[Path], project: str) -> None:
    """Upgrade bootstrap attestation to FULL_RUNTIME_VERIFIED once all containers are running."""
    compose_dir = compose_files[0].resolve().parent
    att_dir = compose_dir / "attestation"
    att_dir.mkdir(parents=True, exist_ok=True)
    att_dir_iso = att_dir / "isolation.json"
    iso_path = compose_dir / "isolation.json"
    keys = _load_bench_attestation_keys(compose_dir)
    if keys is None:
        return
    signing_key, verify_key = keys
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
    effective_sha, _, _ = docker_attestation.inspect_effective_compose_config(
        project,
        compose_files=tuple(compose_files),
    )
    engine_id = _query_bench_engine_identity()
    os.environ.update(
        build_bench_binding_env(
            project=project,
            compose_dir=compose_dir,
            engine_identity=engine_id,
            effective_compose_sha256=effective_sha,
        )
    )
    att = docker_attestation.evaluate_container_posture(
        containers,
        internal_networks=internal_nets,
        direct_egress_blocked=probes["direct_egress_blocked"],
        rpc_authenticated=probes["rpc_authenticated"],
        landlock_enforced=probes["landlock_enforced"],
        cgroup_enforced=probes["cgroup_enforced"],
        workspace_isolated=probes["workspace_isolated"],
        verifier="r3:bench-full-runtime",
        deployment_identity=f"bench-{project}",
        engine_identity=engine_id,
        compose_project=project,
        effective_compose_sha256=effective_sha,
        attestation_phase=docker_attestation.AttestationPhase.FULL_RUNTIME_VERIFIED.value,
        attestation_generation=2,
        deployment_generation=1,
        probe_details=probes.get("details") if isinstance(probes.get("details"), dict) else None,
    )
    signed_att = docker_attestation.sign_docker_attestation(att, signing_key)
    ok, failures = docker_attestation.write_attestation_atomically(att_dir_iso, signed_att, verify_key=verify_key)
    if not ok:
        raise RuntimeError(f"bench full-runtime attestation invalid: {', '.join(failures)}")
    os.chmod(att_dir_iso, 0o644)
    if iso_path.exists():
        os.chmod(iso_path, 0o644)


def _stage_provider_fixture(compose_dir: Path) -> tuple[Path, dict[str, str], Path]:
    """Auto-stage ephemeral TLS cert, e2e-ca-bundle.pem, egress.json & mock_llm_provider for `--provider-fixture`."""
    tmp = Path(tempfile.mkdtemp(prefix="aiagent-bench-fixture-"))
    os.chmod(tmp, 0o755)  # noqa: S103
    tls_dir = tmp / "e2e-tls"
    tls_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(tls_dir, 0o755)  # noqa: S103

    mock_dst = tmp / "mock_llm_provider.py"
    shutil.copy2(_REPO_ROOT / "backend" / "tools" / "mock_llm_provider.py", mock_dst)
    os.chmod(mock_dst, 0o644)

    cert_file = tls_dir / "server.crt"
    key_file = tls_dir / "server.key"
    openssl_proc = _run_cmd(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "2",
            "-subj",
            "/CN=e2e-world",
            "-addext",
            "subjectAltName=DNS:e2e-world,IP:198.51.101.10",
            "-keyout",
            str(key_file),
            "-out",
            str(cert_file),
        ],
        timeout=30.0,
    )
    if openssl_proc.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError(f"openssl failed staging provider fixture cert: {openssl_proc.stderr.strip()}")
    os.chmod(cert_file, 0o644)
    os.chmod(key_file, 0o644)

    image_prefix = os.environ.get("AIAGENT_IMAGE_PREFIX", "aiagent")
    tag = os.environ.get("TAG", "dev")
    gw_ref = f"{image_prefix}/gateways:{tag}"
    certifi_path = "/opt/venv/lib/python3.13/site-packages/certifi/cacert.pem"
    certifi_proc = _run_cmd(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "python",
            gw_ref,
            "-c",
            "import certifi, pathlib; p = certifi.where(); print(p); print('---PEM---'); print(pathlib.Path(p).read_text())",
        ],
        timeout=30.0,
    )
    if certifi_proc.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError(f"failed inspecting certifi path in {gw_ref}: {certifi_proc.stderr.strip()}")
    first_part, _, base_pem = certifi_proc.stdout.partition("---PEM---\n")
    if first_part.strip():
        certifi_path = first_part.strip()
    ca_bundle = tmp / "e2e-ca-bundle.pem"
    ca_bundle.write_text(base_pem.rstrip() + "\n\n" + cert_file.read_text(encoding="utf-8"), encoding="utf-8")
    os.chmod(ca_bundle, 0o644)

    egress_cfg = {
        "destinations": {
            "anthropic": {
                "scheme": "https",
                "host": "e2e-world",
                "port": 8443,
                "methods": ["POST", "GET"],
                "identities": ["model_gateway"],
                "needs_permit": False,
            },
            "e2e-probe": {
                "scheme": "http",
                "host": "e2e-world",
                "port": 8099,
                "methods": ["GET"],
                "identities": ["model_gateway"],
                "needs_permit": False,
            },
        }
    }
    egress_path = compose_dir / "egress.json"
    egress_path.write_text(json.dumps(egress_cfg, indent=2) + "\n", encoding="utf-8")
    os.chmod(egress_path, 0o644)

    overlay_path = _REPO_ROOT / "deploy" / "compose" / "compose.prod-e2e.test.yaml"
    extra_env = {
        "AIAGENT_E2E_CA_BUNDLE_FILE": str(ca_bundle),
        "AIAGENT_E2E_CERTIFI_PATH": certifi_path,
        "AIAGENT_E2E_MOCK_PROVIDER_FILE": str(mock_dst),
        "AIAGENT_E2E_TLS_CERT_FILE": str(cert_file),
        "AIAGENT_E2E_TLS_KEY_FILE": str(key_file),
    }
    return tmp, extra_env, overlay_path


def _append_unique(items: list[str], value: str) -> None:
    if value not in items:
        items.append(value)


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
    provider_fixture: bool = False,
) -> dict[str, Any]:
    """Run full lifecycle benchmark for one Docker Compose resource profile."""
    started_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    startup_s: float | None = None
    effective_compose_files = list(compose_files)
    compose_dir = effective_compose_files[0].resolve().parent

    prev_env: dict[str, str | None] = {
        "AIAGENT_COMPOSE_PROJECT": os.environ.get("AIAGENT_COMPOSE_PROJECT"),
        "AIAGENT_ATTESTATION_HOST_DIR": os.environ.get("AIAGENT_ATTESTATION_HOST_DIR"),
    }
    for extra_k in (
        "AIAGENT_DEPLOYMENT_IDENTITY",
        "AIAGENT_ENGINE_IDENTITY",
        "AIAGENT_EFFECTIVE_COMPOSE_SHA256",
    ):
        prev_env[extra_k] = os.environ.get(extra_k)
    existing_sha = ""
    att_iso_cand = compose_dir / "attestation" / "isolation.json"
    if att_iso_cand.is_file():
        try:
            existing_sha = str(json.loads(att_iso_cand.read_text(encoding="utf-8")).get("effectiveComposeSha256") or "")
        except ValueError:
            existing_sha = ""
    os.environ.update(
        build_bench_binding_env(
            project=project,
            compose_dir=compose_dir,
            engine_identity=_query_bench_engine_identity(),
            effective_compose_sha256=existing_sha,
        )
    )

    fixture_tmp: Path | None = None
    provider_mode = PROVIDER_MODE_FIXTURE if provider_fixture else PROVIDER_MODE_UNCONFIGURED
    if provider_fixture and not skip_up_down:
        fixture_tmp, fixture_env, overlay_path = _stage_provider_fixture(compose_dir)
        for k, v in fixture_env.items():
            prev_env[k] = os.environ.get(k)
            os.environ[k] = v
        if overlay_path not in effective_compose_files:
            effective_compose_files.append(overlay_path)

    if not skip_up_down:
        _cold_bootstrap_isolation_attestation(effective_compose_files, project)
        up_res = _run_cmd(_compose_cmd(effective_compose_files, project, "up", "-d", "--wait"), timeout=300.0)
        if up_res.returncode != 0:
            logs = _run_cmd(
                _compose_cmd(
                    effective_compose_files,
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
            _run_cmd(_compose_cmd(effective_compose_files, project, "down", "-v", "--remove-orphans"), timeout=120.0)
            raise RuntimeError(
                f"docker compose up failed for {profile}: {up_res.stderr.strip()}\n{logs.stdout[-3000:]}"
            )
        _upgrade_full_runtime_attestation(effective_compose_files, project)
    try:
        startup_s = _wait_for_readyz(api_base_url, timeout_s=180.0)
        idle_baseline = _collect_phase_snapshot(
            effective_compose_files,
            project,
            postgres_service=postgres_service,
            postgres_user=postgres_user,
            postgres_db=postgres_db,
        )

        # Start continuous background peak sampler during active workload execution.
        sampler = ContinuousResourceSampler(
            lambda: _collect_phase_snapshot(
                effective_compose_files,
                project,
                postgres_service=postgres_service,
                postgres_user=postgres_user,
                postgres_db=postgres_db,
            ),
            interval_s=sample_interval_s,
        )
        all_latencies: list[float] = []
        raw_lats_by_cat: dict[str, list[float]] = {cat: [] for cat in LATENCY_CATEGORIES}
        tasks_succeeded = 0
        tasks_attempted = 0
        executed_classes: list[str] = [BenchmarkClass.IDLE_STACK_BENCHMARK]
        workload_phases: dict[str, Any] = {}
        workload_duration: dict[str, Any] = {
            "iterationsCompleted": 0,
            "targetDurationS": round(duration_s, 4),
            "actualDurationS": 0.0,
        }

        effective_token = api_token
        if workload_mode == "mixed" and not effective_token:
            effective_token = _provision_bench_token(effective_compose_files, project)

        sampler.start()
        t_work_start = time.monotonic()
        try:
            if workload_mode == "idle":
                time.sleep(max(1.0, min(duration_s, 5.0)))
                workload_summary: dict[str, Any] = {"status": PhaseStatus.NOT_APPLICABLE.value, "reason": "idle_mode"}
                workload_phases = {
                    "agentMemory": {"status": PhaseStatus.NOT_APPLICABLE.value},
                    "sandbox": {"status": PhaseStatus.NOT_APPLICABLE.value},
                    "browser": {"status": PhaseStatus.NOT_APPLICABLE.value},
                    "concurrent": {"status": PhaseStatus.NOT_APPLICABLE.value},
                    "httpRead": {"status": PhaseStatus.NOT_APPLICABLE.value},
                }
                workload_duration["iterationsCompleted"] = 1
                primary_class = BenchmarkClass.IDLE_STACK_BENCHMARK
            elif workload_mode == "http":
                workload_summary = _run_active_workload(api_base_url, duration_s=duration_s, api_token=effective_token)
                http_lats = workload_summary.pop("_rawLatenciesMs", [])
                all_latencies.extend(http_lats)
                raw_lats_by_cat["httpReadMs"].extend(http_lats)
                http_ok = int(workload_summary.get("requestsSent") or 0) > 0 and not workload_summary.get(
                    "statusCounts", {}
                ).get("error")
                workload_summary["status"] = PhaseStatus.PASS.value if http_ok else PhaseStatus.FAIL.value
                _append_unique(executed_classes, BenchmarkClass.HTTP_READ_BENCHMARK)
                workload_phases = {
                    "httpRead": workload_summary,
                    "agentMemory": {"status": PhaseStatus.NOT_APPLICABLE.value},
                    "sandbox": {"status": PhaseStatus.NOT_APPLICABLE.value},
                    "browser": {"status": PhaseStatus.NOT_APPLICABLE.value},
                    "concurrent": {"status": PhaseStatus.NOT_APPLICABLE.value},
                }
                workload_duration["iterationsCompleted"] = 1
                primary_class = BenchmarkClass.HTTP_READ_BENCHMARK
            else:
                # Real Mixed Workload Mode (R3-04): honor --duration-s by looping waves until deadline
                deadline = t_work_start + max(1.0, duration_s)
                iterations = 0
                agent_res: dict[str, Any] = {"status": PhaseStatus.NOT_VERIFIED.value}
                sandbox_res: dict[str, Any] = {"status": PhaseStatus.NOT_VERIFIED.value}
                browser_res: dict[str, Any] = {"status": PhaseStatus.NOT_VERIFIED.value}
                conc_res: dict[str, Any] = {"status": PhaseStatus.NOT_VERIFIED.value}
                http_res: dict[str, Any] = {"status": PhaseStatus.NOT_VERIFIED.value}
                total_http_reqs = 0
                merged_http_counts: dict[str, int] = {}

                while True:
                    iterations += 1
                    cur_agent, a_cats, a_ok, a_tot = _run_agent_and_memory_workload(
                        effective_compose_files,
                        project,
                        api_base_url,
                        effective_token,
                        postgres_service=postgres_service,
                        postgres_user=postgres_user,
                        postgres_db=postgres_db,
                    )
                    for ck, vals in a_cats.items():
                        raw_lats_by_cat[ck].extend(vals)
                    all_latencies.extend(a_cats["httpAdmissionMs"])
                    tasks_succeeded += a_ok
                    tasks_attempted += a_tot
                    if iterations == 1 or cur_agent.get("status") == PhaseStatus.FAIL.value:
                        agent_res = cur_agent
                    if cur_agent.get("status") in (PhaseStatus.PASS.value, PhaseStatus.FAIL.value):
                        _append_unique(executed_classes, BenchmarkClass.AGENT_WORKLOAD_BENCHMARK)
                        _append_unique(executed_classes, BenchmarkClass.MEMORY_WORKLOAD_BENCHMARK)

                    cur_sb, sb_lat = _run_sandbox_workload(effective_compose_files, project)
                    if sb_lat is not None:
                        all_latencies.append(sb_lat)
                        raw_lats_by_cat["sandboxRpcMs"].append(sb_lat)
                    if iterations == 1 or cur_sb.get("status") == PhaseStatus.FAIL.value:
                        sandbox_res = cur_sb
                    if cur_sb.get("status") in (PhaseStatus.PASS.value, PhaseStatus.FAIL.value):
                        _append_unique(executed_classes, BenchmarkClass.SANDBOX_WORKLOAD_BENCHMARK)

                    if iterations == 1:
                        browser_res, br_lat = _run_browser_workload(effective_compose_files, project)
                        if br_lat is not None:
                            all_latencies.append(br_lat)
                            raw_lats_by_cat["browserDebugMs"].append(br_lat)
                        if browser_res.get("status") in (PhaseStatus.PASS.value, PhaseStatus.FAIL.value):
                            _append_unique(executed_classes, BenchmarkClass.BROWSER_WORKLOAD_BENCHMARK)

                        conc_res, c_cats, c_ok, c_tot = _run_concurrent_workload(
                            api_base_url,
                            profile=profile,
                            api_token=effective_token,
                            compose_files=effective_compose_files,
                            project=project,
                            postgres_service=postgres_service,
                            postgres_user=postgres_user,
                            postgres_db=postgres_db,
                        )
                        for ck, vals in c_cats.items():
                            raw_lats_by_cat[ck].extend(vals)
                        all_latencies.extend(c_cats["httpAdmissionMs"])
                        tasks_succeeded += c_ok
                        tasks_attempted += c_tot
                        if conc_res.get("status") in (PhaseStatus.PASS.value, PhaseStatus.FAIL.value):
                            _append_unique(executed_classes, BenchmarkClass.CONCURRENT_WORKLOAD_BENCHMARK)

                    remaining_s = max(1.0, min(4.0, deadline - time.monotonic()))
                    cur_http = _run_active_workload(
                        api_base_url,
                        duration_s=remaining_s,
                        api_token=effective_token,
                    )
                    h_lats = cur_http.pop("_rawLatenciesMs", [])
                    all_latencies.extend(h_lats)
                    raw_lats_by_cat["httpReadMs"].extend(h_lats)
                    total_http_reqs += int(cur_http.get("requestsSent") or 0)
                    for k_st, v_cnt in (cur_http.get("statusCounts") or {}).items():
                        merged_http_counts[k_st] = merged_http_counts.get(k_st, 0) + int(v_cnt)
                    http_ok = total_http_reqs > 0 and merged_http_counts.get("error", 0) == 0
                    http_res = {
                        "classification": BenchmarkClass.HTTP_READ_BENCHMARK,
                        "status": PhaseStatus.PASS.value if http_ok else PhaseStatus.FAIL.value,
                        "requestsSent": total_http_reqs,
                        "statusCounts": merged_http_counts,
                        "latencyMs": compute_latency_percentiles(raw_lats_by_cat["httpReadMs"]),
                    }
                    _append_unique(executed_classes, BenchmarkClass.HTTP_READ_BENCHMARK)

                    if time.monotonic() >= deadline:
                        break

                _append_unique(executed_classes, BenchmarkClass.MIXED_WORKLOAD_SOAK)
                workload_duration["iterationsCompleted"] = iterations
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
            workload_duration["actualDurationS"] = round(time.monotonic() - t_work_start, 4)
            continuous_peaks = sampler.stop()

        active_snapshot = _collect_phase_snapshot(
            effective_compose_files,
            project,
            postgres_service=postgres_service,
            postgres_user=postgres_user,
            postgres_db=postgres_db,
        )
        active_snapshot["workloadSummary"] = workload_summary

        if idle_reclaim_wait_s > 0:
            time.sleep(idle_reclaim_wait_s)
        post_idle = _collect_phase_snapshot(
            effective_compose_files,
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
            effective_compose_files,
            project,
            postgres_service=postgres_service,
            postgres_user=postgres_user,
            postgres_db=postgres_db,
            since_iso=started_iso,
        )
        daemon_rss = _collect_docker_daemon_rss()
        disk_usage = _collect_disk_usage()
        containers, images = _collect_containers_and_images(effective_compose_files, project)

        return aggregate_profile_report(
            profile=profile,
            project=project,
            compose_files=[str(p) for p in effective_compose_files],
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
            latency_by_category_ms=build_latency_by_category(raw_lats_by_cat),
            provider_mode=provider_mode,
            live_external_provider_verified=LIVE_EXTERNAL_PROVIDER_VERIFIED,
            workload_duration=workload_duration,
        )
    finally:
        if not skip_up_down:
            _run_cmd(_compose_cmd(effective_compose_files, project, "down", "-v", "--remove-orphans"), timeout=120.0)
        if fixture_tmp is not None and fixture_tmp.exists():
            shutil.rmtree(fixture_tmp, ignore_errors=True)
        for k, prev_val in prev_env.items():
            if prev_val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev_val


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Real Full-Stack Docker Compose Resource Benchmark Runner (R2-06 / R3-04)"
    )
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
    parser.add_argument(
        "--provider-fixture",
        action="store_true",
        help="Auto-stage local Sentinel+TLS mock_llm_provider overlay for deterministic real Agent+Tool completion",
    )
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
                provider_fixture=ns.provider_fixture,
            )
        )

    profile_gates = {str(r.get("profile") or idx): evaluate_benchmark_gate(r) for idx, r in enumerate(reports)}
    all_passed = bool(reports) and all(g["ok"] for g in profile_gates.values())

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
        "schemaVersion": "2.1",
        "benchmarkKind": "docker_compose_fullstack",
        "benchmarkClassification": top_class,
        "validClassifications": list(BENCHMARK_CLASSIFICATIONS),
        "workloadMode": ns.workload_mode,
        "providerMode": PROVIDER_MODE_FIXTURE if ns.provider_fixture else PROVIDER_MODE_UNCONFIGURED,
        "liveExternalProviderVerified": LIVE_EXTERNAL_PROVIDER_VERIFIED,
        "measuredAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "gate": {
            "ok": all_passed,
            "status": PhaseStatus.PASS.value if all_passed else PhaseStatus.FAIL.value,
            "profileGates": profile_gates,
        },
        "profiles": reports,
    }
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    if ns.output_json is not None:
        ns.output_json.parent.mkdir(parents=True, exist_ok=True)
        ns.output_json.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
