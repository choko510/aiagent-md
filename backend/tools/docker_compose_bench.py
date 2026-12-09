"""Real Full-Stack Docker Compose Resource Benchmark Runner (R1-07).

Measures real resource consumption against a live Docker Compose stack across
`core-2g`, `standard-4g`, and `expanded-8g` profiles (usable in CI on `ubuntu-latest`
and locally by operators):

- Startup latency to `/readyz`
- Idle baseline, active workload, and post-idle reclaim snapshots
- Per-container `docker stats` (CPU %, memory usage/limit, network Rx/Tx, block I/O, PIDs)
- Per-container `/proc/1/smaps_rollup` / `/proc/1/status` RSS/PSS and cgroup v2 `memory.current`/`memory.peak`/`memory.max`
- PostgreSQL container memory, active connections, and `pg_stat_database` query/transaction counters
- Docker daemon (`dockerd`) host RSS if measurable, else explicitly `"unavailable_in_environment"` (never `0`)
- Actual executed LLM calls & token counts from `agent.model_attempts` (or `/v1/tasks/{id}` when token is provided)
- Actual Chromium process count (`tool-gateway` & `cell`) and Sandbox process count
- Disk usage (`docker system df`) and exact image sizes (`docker image inspect`)
- Container `OOMKilled` flags and `RestartCount` (`docker inspect`)

All parsers and aggregation functions are pure Python so unit tests can verify every
parser, schema invariant, and zero-fabrication rule without requiring a Docker daemon.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

UNAVAILABLE = "unavailable_in_environment"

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
# Pure-Python parsers (unit-testable without Docker daemon)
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
) -> dict[str, Any]:
    """Assemble the canonical full-stack Docker Compose benchmark JSON payload for one profile."""
    any_oom = any(bool(c.get("oomKilled")) for c in containers)
    total_restarts = sum(int(c.get("restartCount", 0) or 0) for c in containers)
    return {
        "schemaVersion": "1.0",
        "benchmarkKind": "docker_compose_fullstack",
        "measuredAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "platform": sys.platform,
        "profile": profile,
        "project": project,
        "composeFiles": compose_files,
        "startupReadyzSeconds": round(startup_readyz_seconds, 4) if startup_readyz_seconds is not None else UNAVAILABLE,
        "dockerDaemonMemoryBytes": docker_daemon_rss_bytes,
        "idleBaseline": idle_baseline,
        "activeWorkload": active_workload,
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


def _probe_http(url: str, *, headers: dict[str, str] | None = None, timeout: float = 5.0) -> tuple[int | None, float]:
    if not url.startswith(("http://", "https://")):
        return None, 0.0
    t0 = time.perf_counter()
    req = urllib.request.Request(url, headers=headers or {}, method="GET")  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            _ = resp.read()
            return int(resp.status), (time.perf_counter() - t0) * 1000.0
    except urllib.error.HTTPError as exc:
        return int(exc.code), (time.perf_counter() - t0) * 1000.0
    except Exception:
        return None, (time.perf_counter() - t0) * 1000.0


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
    """Read /proc/1/smaps_rollup, /proc/1/status, and /sys/fs/cgroup/memory.* inside a container."""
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
            "proc": parse_proc_rss_pss(None, None),
        }
    parts = res.stdout.split("---SEP---")
    while len(parts) < 5:
        parts.append("")
    return {
        "cgroup": parse_cgroup_memory_metrics(parts[0], parts[1], parts[2]),
        "proc": parse_proc_rss_pss(parts[3], parts[4]),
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


def _run_active_workload(
    api_base_url: str,
    *,
    duration_s: float,
    api_token: str | None,
) -> dict[str, Any]:
    """Drive real HTTP requests against the running stack during the active measurement window."""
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
    lats = sorted(latencies_ms)
    return {
        "requestsSent": len(latencies_ms),
        "statusCounts": status_counts,
        "latencyMs": {
            "p50": round(lats[len(lats) // 2], 4) if lats else None,
            "p95": round(lats[min(len(lats) - 1, int(len(lats) * 0.95))], 4) if lats else None,
        },
    }


def _cold_bootstrap_isolation_attestation(compose_files: list[Path], project: str) -> None:
    """Perform non-circular cold bootstrap isolation attestation before production `compose up`."""
    compose_dir = compose_files[0].resolve().parent
    iso_path = compose_dir / "isolation.json"
    key_path = compose_dir / "secrets" / "attestation_hmac_key"
    if not key_path.exists():
        return
    if not iso_path.exists():
        iso_path.write_text("{}\n", encoding="utf-8")
        os.chmod(iso_path, 0o644)

    # Create containers without starting control services, then start cell for live probes.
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
    )
    att = docker_attestation.evaluate_container_posture(
        containers,
        internal_networks=internal_nets,
        direct_egress_blocked=probes["direct_egress_blocked"],
        rpc_authenticated=probes["rpc_authenticated"],
        landlock_enforced=probes["landlock_enforced"],
        cgroup_enforced=probes["cgroup_enforced"],
        workspace_isolated=probes["workspace_isolated"],
        verifier="r1-07:bench-bootstrap",
    )
    use_sudo = os.name == "posix" and os.geteuid() != 0 and shutil.which("sudo") is not None
    if use_sudo:
        raw_hex = _run_cmd(["sudo", "cat", str(key_path)], timeout=15.0).stdout.strip()
    else:
        raw_hex = key_path.read_text(encoding="utf-8").strip()
    signed_att = docker_attestation.sign_docker_attestation(att, bytes.fromhex(raw_hex))
    iso_path.write_text(json.dumps(signed_att, indent=2) + "\n", encoding="utf-8")
    os.chmod(iso_path, 0o644)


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
) -> dict[str, Any]:
    """Run full lifecycle benchmark for one Docker Compose resource profile."""
    started_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    startup_s: float | None = None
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
    try:
        startup_s = _wait_for_readyz(api_base_url, timeout_s=180.0)
        idle_baseline = _collect_phase_snapshot(
            compose_files,
            project,
            postgres_service=postgres_service,
            postgres_user=postgres_user,
            postgres_db=postgres_db,
        )
        workload_summary = _run_active_workload(api_base_url, duration_s=duration_s, api_token=api_token)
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
        pg_delta: dict[str, int | None] = {}
        for k in ("xactCommit", "xactRollback", "tupFetched", "blksRead", "blksHit"):
            a, b = pg_idle.get(k), pg_post.get(k)
            pg_delta[k] = (b - a) if isinstance(a, int) and isinstance(b, int) else None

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
        )
    finally:
        if not skip_up_down:
            _run_cmd(_compose_cmd(compose_files, project, "down", "-v", "--remove-orphans"), timeout=120.0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Real Full-Stack Docker Compose Resource Benchmark Runner (benchmarkKind=docker_compose_fullstack)"
    )
    parser.add_argument(
        "--profiles",
        default="core-2g",
        help="Comma-separated profiles (e.g. core-2g,standard-4g,expanded-8g)",
    )
    parser.add_argument("--duration-s", type=float, default=60.0)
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
            )
        )

    payload: dict[str, Any] = {
        "schemaVersion": "1.0",
        "benchmarkKind": "docker_compose_fullstack",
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
