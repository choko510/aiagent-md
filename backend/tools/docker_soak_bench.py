"""In-Process Component Microbenchmark & Endurance Soak Harness (D6-C, D6-D, R1-07).

IMPORTANT CLASSIFICATION:
This harness is an `"in_process_microbenchmark"` that exercises Python lifecycle/governor
components (`ResourceGovernor`, `SandboxLifecycleManager`, `OnDemandBrowserManager`,
`LazyResource`, `BoundedMemoryCache`, `ExtractionDeduplicator`) inside a single Python process.
It does NOT measure full-stack Docker Compose container memory, PostgreSQL, or LLM gateway calls.
For full-stack Docker Compose resource measurement, run `backend/tools/docker_compose_bench.py`.

Supports:
- `--mode smoke` (default, ~5s): fast CI/local in-process regression check.
- `--mode soak --duration-seconds 3600`: longer in-process endurance loop for leak-slope checks.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aiagent_browser.lifecycle_manager import OnDemandBrowserManager
from aiagent_core import resources
from aiagent_memory.lazy_runtime import BoundedMemoryCache, ExtractionDeduplicator, LazyResource
from aiagent_sandbox.docker_lifecycle import SandboxLifecycleManager


def run_benchmark(
    *,
    profile: str = "core-2g",
    mode: str = "smoke",
    duration_seconds: float = 5.0,
    burst_tasks: int = 50,
) -> dict[str, Any]:
    os.environ["AIAGENT_RESOURCE_PROFILE"] = profile
    t0 = time.monotonic()
    gov = resources.ResourceGovernor()

    # 1. Idle baseline for in-process lifecycle components
    lazy_embedder: LazyResource[str] = LazyResource(lambda: "loaded-embedder")
    mem_cache = BoundedMemoryCache(max_entries=128)
    dedup = ExtractionDeduplicator(max_digests=256)
    browser_mgr = OnDemandBrowserManager(max_sessions=1 if profile == "core-2g" else 2, idle_timeout_s=10.0)

    with tempfile.TemporaryDirectory(prefix="aiagent-bench-") as tmpdir:
        sbx_mgr = SandboxLifecycleManager(Path(tmpdir) / "cells", max_concurrency=1 if profile == "core-2g" else 2)
        idle_snap = resources.collect_resource_snapshot()
        idle_rss = idle_snap.process.rss_bytes
        idle_pss = idle_snap.process.pss_bytes

        assert not lazy_embedder.is_loaded
        assert browser_mgr.status()["idleZeroChromium"] is True
        assert sbx_mgr.health_summary()["idle"] is True

        # 2. Mixed in-process workload cycles (admission + lifecycle + memory cache/dedup)
        rss_samples: list[int] = [idle_rss] if idle_rss is not None else []
        latencies_ms: list[float] = []
        cycles = 0
        end_at = time.monotonic() + (duration_seconds if mode == "soak" else 0.0)

        while True:
            for idx in range(max(1, burst_tasks)):
                step_t0 = time.perf_counter()
                lease = gov.admit(
                    "run",
                    owner_key="bench-user",
                    task_id=f"t-{cycles}-{idx}",
                    run_id=f"r-{cycles}-{idx}",
                    lease_epoch=1,
                )
                ex = sbx_mgr.admit(
                    execution_id=f"ex-{cycles}-{idx}",
                    tenant_id="tenant-1",
                    task_id=f"t-{cycles}-{idx}",
                    wall_seconds=10.0,
                )
                sbx_mgr.release(ex.execution_id)

                if idx % 10 == 0:
                    browser_mgr.acquire(
                        session_id=f"bs-{cycles}-{idx}",
                        tenant_id="tenant-1",
                        user_id="user-1",
                        task_id=f"t-{cycles}-{idx}",
                    )
                    browser_mgr.close_session(f"bs-{cycles}-{idx}")

                mem_cache.put("tenant-1", f"q-{idx % 16}", {"hits": 1})
                dedup.should_extract("tenant-1", "conv-1", f"msg-{idx % 8}")

                gov.release(lease, run_id=f"r-{cycles}-{idx}", lease_epoch=1)
                gov.record_job_completed(inflight_jobs=0)
                latencies_ms.append((time.perf_counter() - step_t0) * 1000.0)

            cycles += 1
            snap = resources.collect_resource_snapshot()
            if snap.process.rss_bytes is not None:
                rss_samples.append(snap.process.rss_bytes)
            if mode != "soak" or time.monotonic() >= end_at:
                break
            time.sleep(min(1.0, max(0.05, end_at - time.monotonic())))

        post_snap = resources.collect_resource_snapshot()
        post_rss = post_snap.process.rss_bytes
        lats = sorted(latencies_ms)
        p50 = lats[len(lats) // 2] if lats else 0.0
        p95 = lats[min(len(lats) - 1, int(len(lats) * 0.95))] if lats else 0.0

        rss_growth = (post_rss - idle_rss) if (post_rss is not None and idle_rss is not None) else None
        peak_rss = max(rss_samples) if rss_samples else None

        return {
            "schemaVersion": "1.1",
            "benchmarkKind": "in_process_microbenchmark",
            "scope": "in_process_python_components_only",
            "measuredAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "platform": sys.platform,
            "mode": mode,
            "resourceProfile": profile,
            "cycles": cycles,
            "totalOps": len(latencies_ms),
            "durationSeconds": round(time.monotonic() - t0, 4),
            "idle": {
                "processRssBytes": idle_rss,
                "processPssBytes": idle_pss,
                "lazyEmbedderLoadedAtIdle": lazy_embedder.is_loaded,
                "chromiumActiveAtIdle": browser_mgr.status()["activeChromiumSessions"],
                "sandboxActiveAtIdle": sbx_mgr.health_summary()["activeExecutions"],
            },
            "postWorkload": {
                "processRssBytes": post_rss,
                "rssGrowthBytes": rss_growth,
                "peakRssBytes": peak_rss,
                "chromiumActiveAfter": browser_mgr.status()["activeChromiumSessions"],
                "sandboxActiveAfter": sbx_mgr.health_summary()["activeExecutions"],
                "memoryCacheStats": mem_cache.stats(),
                "extractionDedupStats": dedup.stats(),
            },
            "latencyMs": {
                "p50": round(p50, 4),
                "p95": round(p95, 4),
            },
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "In-process Python component microbenchmark & endurance soak harness "
            "(benchmarkKind=in_process_microbenchmark; NOT a full-stack Docker Compose measurement)"
        )
    )
    parser.add_argument("--profile", default="core-2g", choices=["core-2g", "standard-4g", "expanded-8g"])
    parser.add_argument("--mode", default="smoke", choices=["smoke", "soak"])
    parser.add_argument("--duration-seconds", type=float, default=5.0)
    parser.add_argument("--burst-tasks", type=int, default=50)
    parser.add_argument("--out", type=Path, default=None)
    ns = parser.parse_args(argv)
    report = run_benchmark(
        profile=ns.profile,
        mode=ns.mode,
        duration_seconds=ns.duration_seconds,
        burst_tasks=ns.burst_tasks,
    )
    text = json.dumps(report, indent=2, ensure_ascii=False)
    if ns.out is not None:
        ns.out.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
