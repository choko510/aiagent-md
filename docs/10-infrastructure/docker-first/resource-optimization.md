# D3 & D6 Lightweight Runtime & Resource Optimization

- **Campaign**: `docker-first-selfhosting-20261209`
- **Measured At**: `2026-12-08T15:44:47Z` (`2026-12-09T00:44:47+09:00`)

## 1. Before / After Resource Allocation Comparison

| Metric | Before (Legacy KVM `compose.yaml`) | After (`compose.yaml` + `core-2g`) | After (`compose.yaml` + `standard-4g`) | After (`compose.yaml` + `expanded-8g`) |
| --- | ---: | ---: | ---: | ---: |
| Host Virtualization Overhead | 2 × KVM VMs (~2+ GiB hypervisor/guest OS) | **0 MiB** (native Docker) | **0 MiB** (native Docker) | **0 MiB** (native Docker) |
| Steady Container Limits Total | 6,208 MiB (+ 2nd VM) | **1,872 MiB** (fits 2 GiB host) | **3,968 MiB** (fits 4 GiB host) | **7,168 MiB** (8 GiB+ host) |
| `runtime` Replicas | 2 (`2 × 1024 MiB`) | 1 (`320 MiB`) | 1 (`640 MiB`) | 2 (`2 × 1024 MiB`) |
| `postgres` Limit / `shared_buffers` | 2,048 MiB / default 128 MB (no pgvector) | 384 MiB / 64 MB (`pgvector/pgvector:pg16`, `max_connections=35`) | 1,024 MiB / 128 MB (`max_connections=60`) | 2,048 MiB / 128 MB (`max_connections=60`) |
| All Features Retained (Chat, Mem0, Automation, Browser, Sandbox) | Yes (2-VM only; old 2G disabled Mem0/Watch/Observe) | **Yes (100% retained via concurrency & on-demand)** | **Yes** | **Yes** |
| Control Image Browser Bloat | Chromium installed wherever `playwright` transitive | `INSTALL_BROWSER=0` on `api`/`runtime`/`sentinel`/`migrate` (~450 MiB saved/image) | Same | Same |
| `.dockerignore` Build Context | Missing (copied `.git`, `node_modules`, `docs`) | Excluded via `.dockerignore` | Same | Same |

## 2. Process & Lifecycle Classification (D3-A..D3-G)

| Component | Mode | Implementation |
| --- | --- | --- |
| `postgres`, `api`, `edge`, `relay`, `runtime`, `model-gateway`, `tool-gateway`, `sentinel` | Always-on (lightweight) | Single-replica control plane by default; bounded DB pools (`db_pool_max_size`). |
| `cell` Supervisor | Always-on lightweight supervisor, On-demand execution children | `SandboxLifecycleManager` (`aiagent_sandbox.docker_lifecycle`): bounded concurrency, lazy workspace allocation, orphan reaping, 0 active execution processes at idle. |
| Chromium Browser | **On-demand** | `OnDemandBrowserManager` (`aiagent_browser.lifecycle_manager`): 0 Chromium processes at idle, tenant/task-isolated reuse, idle reaping that never kills active Human Takeover or Live Observation sessions. |
| Mem0 / Embedding Client / Optional Local Models | **Lazy-initialized** | `LazyResource`, `BoundedMemoryCache` (tenant-invalidated on write/delete/tombstone), `ExtractionDeduplicator` (`aiagent_memory.lazy_runtime`): 0 idle LLM calls/tokens. |

## 3. Measured Smoke Benchmark (`backend/tools/docker_soak_bench.py`)

Measured on Linux 6.12.105+ x86_64 (2 vCPU, Python 3.13.18), `profile=core-2g`, `burst-tasks=50`:

- **Idle Process RSS / PSS**: `24.59 MiB` (`25,780,224 B`) / `16.48 MiB` (`17,275,904 B`)
- **Idle LLM Calls / Tokens**: `0` / `0`
- **Lazy Embedder Loaded at Idle**: `false`
- **Active Chromium at Idle / Post-Workload**: `0` / `0`
- **Active Sandbox Executions at Idle / Post-Workload**: `0` / `0`
- **Extraction Deduplication**: `42 / 50` duplicate payloads skipped (`8` distinct digests tracked)
- **Workload Latency**: `p50 = 5.46 ms`, `p95 = 11.49 ms`
- **Post-Workload RSS Growth**: `+0.71 MiB` (`745,472 B`), zero leak

## 4. Endurance Soak Harness (D6-D / External Gate)

Full 60-minute, 8-hour, and 24-hour endurance tests are executed with the identical reproducible script:

```bash
cd backend
uv run python tools/docker_soak_bench.py --profile core-2g --mode soak --duration-seconds 3600 --out soak-60m.json
```

Container-level RAM (`docker stats`), image size (`docker images`), and startup latency are measured in GitHub Actions `docker-first-ci.yml`.
