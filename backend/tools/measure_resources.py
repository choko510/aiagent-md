"""Baseline resource benchmark tool (RES-07 / RES-T01): measures idle, single-task, and burst-task resource usage."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aiagent_core import resources


def _git_sha() -> str | None:
    git_bin = shutil.which("git")
    if not git_bin:
        return None
    try:
        return (
            subprocess.check_output(  # noqa: S603
                [git_bin, "rev-parse", "HEAD"], stderr=subprocess.DEVNULL, text=True, timeout=3
            ).strip()
            or None
        )
    except Exception:
        return None


def measure_baseline(*, profile: str, tasks: int = 20) -> dict[str, Any]:
    os.environ["AIAGENT_RESOURCE_PROFILE"] = profile
    gov = resources.ResourceGovernor()
    idle_snap = resources.collect_resource_snapshot()
    idle_proj = gov.projection(role="runtime", snapshot=idle_snap)

    peak_rss = idle_snap.process.rss_bytes or 0
    peak_fds = idle_snap.process.open_fds or 0
    peak_cg = idle_snap.cgroup.memory_current_bytes or 0

    for idx in range(max(1, tasks)):
        lease = gov.admit(
            "run",
            owner_key="bench-owner",
            task_id=f"bench-task-{idx}",
            run_id=f"bench-run-{idx}",
            lease_epoch=1,
        )
        snap = resources.collect_resource_snapshot()
        peak_rss = max(peak_rss, snap.process.rss_bytes or 0)
        peak_fds = max(peak_fds, snap.process.open_fds or 0)
        peak_cg = max(peak_cg, snap.cgroup.memory_current_bytes or 0)
        gov.release(lease, run_id=f"bench-run-{idx}", lease_epoch=1)
        gov.record_job_completed(inflight_jobs=0, snapshot=snap)

    post_snap = resources.collect_resource_snapshot()
    post_proj = gov.projection(role="runtime", snapshot=post_snap)
    return {
        "schemaVersion": "1.0",
        "measuredAt": datetime.now(UTC).isoformat(),
        "gitSha": _git_sha(),
        "platform": sys.platform,
        "resourceProfile": profile,
        "tasksExecuted": tasks,
        "idle": {
            "processRssBytes": idle_snap.process.rss_bytes,
            "processPssBytes": idle_snap.process.pss_bytes,
            "openFds": idle_snap.process.open_fds,
            "cgroupMemoryBytes": idle_snap.cgroup.memory_current_bytes,
            "memorySource": idle_snap.memory_source,
        },
        "peak": {
            "processRssBytes": peak_rss or None,
            "openFds": peak_fds or None,
            "cgroupMemoryBytes": peak_cg or None,
        },
        "steadyPostBurst": {
            "processRssBytes": post_snap.process.rss_bytes,
            "openFds": post_snap.process.open_fds,
            "cgroupMemoryBytes": post_snap.cgroup.memory_current_bytes,
            "leakSuspected": post_proj["leakMonitor"]["suspected"],
            "pressureLevel": post_proj["pressureLevel"],
        },
        "feasibility": idle_proj["feasibility"],
        "pools": post_proj["pools"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure aiagent-md baseline resource footprint")
    parser.add_argument("--profile", default="development-core-2g", choices=sorted(resources.RESOURCE_PROFILES))
    parser.add_argument("--tasks", type=int, default=20)
    parser.add_argument("--out", type=Path, default=None)
    ns = parser.parse_args(argv)
    t0 = time.monotonic()
    report = measure_baseline(profile=ns.profile, tasks=ns.tasks)
    report["durationSeconds"] = round(time.monotonic() - t0, 4)
    text = json.dumps(report, indent=2, ensure_ascii=False)
    if ns.out is not None:
        ns.out.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
