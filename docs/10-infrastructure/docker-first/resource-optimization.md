# D3, D6, R1 & R2 Lightweight Runtime & Resource Optimization

- **Campaign**: `docker-first-selfhosting-20261209` (R2 Final Remediation)
- **Verified `CODE_HEAD`**: `3e66f841c0143cbff5320dafedf7e0849100f492`
- **Real Full-Stack Benchmark Evidence**: GitHub Actions `Docker-first Self-hosting CI` Run `48248765580` (`ubuntu-24.04`, `linux/amd64`, `docker_compose_bench.py --workload-mode mixed`, measured `2026-12-09T07:18:50Z`).

## 1. Before / After Resource Allocation Comparison

| Metric | Before (Legacy KVM `compose.yaml`) | After (`compose.yaml` + `core-2g`) | After (`compose.yaml` + `standard-4g`) | After (`compose.yaml` + `expanded-8g`) |
| --- | ---: | ---: | ---: | ---: |
| Host Virtualization Overhead | 2 × KVM VMs (~2+ GiB hypervisor/guest OS) | **0 MiB** (native Docker) | **0 MiB** (native Docker) | **0 MiB** (native Docker) |
| Steady Container Limits Total | 6,208 MiB (+ 2nd VM) | **2,000 MiB** (9 containers) | **4,032 MiB** (9 containers) | **8,256 MiB** (10 containers) |
| `runtime` Replicas | 2 (`2 × 1024 MiB`) | 1 (`320 MiB`) | 1 (`640 MiB`) | 2 (`2 × 1024 MiB`) |
| `postgres` Limit / `shared_buffers` | 2,048 MiB / default 128 MB | 384 MiB / 64 MB (`pgvector/pgvector:pg16`, `max_connections=35`) | 1,024 MiB / 128 MB (`max_connections=60`) | 2,048 MiB / 128 MB (`max_connections=60`) |
| All Features Retained (Chat, Mem0, Automation, Browser, Sandbox) | Yes (2-VM only) | **Yes (100% retained via concurrency & on-demand)** | **Yes** | **Yes** |
| Control Image Browser Bloat | Chromium installed wherever `playwright` transitive | `INSTALL_BROWSER=0` on `api`/`runtime`/`sentinel`/`migrate` (`libatomic1` retained for driver) | Same | Same |

## 2. Real Full-Stack Docker Compose Mixed-Workload Measurements (R2-06)

Measured inside real `AIAGENT_PROFILE=production` Compose stacks with continuous 1.5s background peak sampling (`samplerErrorCount=0`) across `IDLE_STACK_BENCHMARK`, `AGENT_WORKLOAD_BENCHMARK`, `MEMORY_WORKLOAD_BENCHMARK`, `SANDBOX_WORKLOAD_BENCHMARK`, `BROWSER_WORKLOAD_BENCHMARK`, `CONCURRENT_WORKLOAD_BENCHMARK`, `HTTP_READ_BENCHMARK`, and `MIXED_WORKLOAD_SOAK`:

| Profile | Idle `docker stats` | Idle cgroup Current | Active Peak `docker stats` | Active Peak cgroup Current | Active Peak cgroup Peak | Post-Idle `docker stats` | Peak CPU | Peak PIDs | Peak PG Conns (Commits Δ) | Peak Chromium -> Post-Idle | Latency p50 / p95 | OOM / Restarts |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- | --- |
| `core-2g` | **588.89 MiB** | 670.18 MiB | **769.75 MiB** | 889.32 MiB | 989.26 MiB | 605.73 MiB | 68.33% | 99 | 14 (+758) | 3 -> **0** | 7.22 / 450.35 ms | **0 / 0** |
| `standard-4g` | **593.75 MiB** | 674.42 MiB | **638.11 MiB** | 747.66 MiB | 1,009.86 MiB | 625.17 MiB | 105.03% | 74 | 15 (+871) | 3 -> **0** | 8.26 / 80.90 ms | **0 / 0** |
| `expanded-8g` | **685.64 MiB** | 758.01 MiB | **740.20 MiB** | 832.73 MiB | 1,117.98 MiB | 717.67 MiB | 131.29% | 89 | 20 (+1,131) | 1 -> **0** | 8.61 / 74.00 ms | **0 / 0** |

*Unmeasurable metric honesty*: `postgres` container `/proc/<pid>/smaps_rollup` PSS is reported as `"NOT_VERIFIED"` where kernel permissions restrict cross-UID smaps reading; no synthetic estimates are substituted.

## 3. Process & Lifecycle Classification (D3-A..D3-G)

| Component | Mode | Implementation |
| --- | --- | --- |
| `postgres`, `api`, `edge`, `relay`, `runtime`, `model-gateway`, `tool-gateway`, `sentinel` | Always-on (lightweight) | Single-replica control plane by default; bounded DB pools (`db_pool_max_size`). |
| `cell` Supervisor | Always-on lightweight supervisor, On-demand execution children | `SandboxLifecycleManager` (`aiagent_sandbox.docker_lifecycle`): bounded concurrency, lazy workspace allocation, orphan reaping, 0 active execution processes at idle. |
| Chromium Browser | **On-demand** | `OnDemandBrowserManager` (`aiagent_browser.lifecycle_manager`): 0 Chromium processes at idle, peak 1–3 during browser phase, reclaimed to 0 post-idle without killing active Human Takeover or Live Observation sessions. |
| Mem0 / Embedding Client / Optional Local Models | **Lazy-initialized** | `LazyResource`, `BoundedMemoryCache` (tenant-invalidated on write/delete/tombstone), `ExtractionDeduplicator` (`aiagent_memory.lazy_runtime`): 0 idle LLM calls/tokens. |

## 4. In-Process Microbenchmark (`IN_PROCESS_MICROBENCHMARK` — Distinct from Container RAM)

`backend/tools/docker_soak_bench.py` measures Python-level lifecycle manager overhead (`in_process_microbenchmark` only — **never** equated with full-stack container RAM).

## 5. Long-Duration Endurance Soak Harness (External Gate `REL-04` / `R2-PERF-10`)

60-minute, 8-hour, and 24-hour endurance tests require a dedicated physical host/runner:

```bash
cd backend
uv run python tools/docker_compose_bench.py --profiles core-2g --workload-mode mixed --duration-s 3600 --output-json soak-60m.json
```

## R3 `core-2g` Memory Limit Rebalance & Verified Measurements (`71171b7`)

- During R3-04 real Agent+Tool execution benchmarking (`Run 48271749558`), `core-2g` `tool-gateway` idled at `129.8 MiB / 160 MiB` (`81.1%`), tripping `ResourceGovernor` `DRAINING` (`85%`) during `sandbox_exec`.
- Rebalanced `deploy/compose/compose.core-2g.yaml` with **zero net budget change (`2000 MiB` total preserved)**:
  - `api`: `192m -> 224m` (`+32m`)
  - `tool-gateway`: `160m -> 224m` (`+64m`)
  - `runtime`: `320m -> 224m` (`-96m`)
- Verified on `71171b7` (`Run 48276602743`): all 3 profiles (`core-2g`, `standard-4g`, `expanded-8g`) passed `MIXED_WORKLOAD_SOAK` (`taskSuccessRate=1.0`, `anyOomKilled=false`, `totalRestartCount=0`, `postIdleChromiumReclaimed=true`), with `core-2g` production-only Idle RAM at **`593.37 MiB`** (`612.59 MiB` including the `19.22 MiB` test-only `e2e-world` container).

## 6. Final Hotfix Benchmark Verification (`731b594`, Run `48313238386`)

- **Production Compose E2E**: `21/21` PASS (including Step 20 live revocation, cancellation, process reclamation, no duplicate side effects, and recovery).
- **Non-Root Installer E2E**: `7/7` PASS (`install.sh`, idempotent re-run `40/40` secrets preserved, `aiagent-ops stop`/`start`/`restart`).
- **3-Profile Mixed-Workload Benchmark (`PASS` across all 3 profiles, `0` OOM, `0` restarts, `taskSuccessRate=1.0`)**:
  - `core-2g`: Idle `627.05 MiB` (incl. `e2e-world`; ~595 MiB prod-only), Active Peak `675.80 MiB` (`docker stats`).
  - `standard-4g`: Idle `618.94 MiB` (incl. `e2e-world`), Active Peak `862.23 MiB`.
  - `expanded-8g`: Idle `701.96 MiB` (incl. `e2e-world`), Active Peak `921.72 MiB`.
