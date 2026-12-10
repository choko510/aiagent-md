# D0 Resource Baseline

- **Measured SHA**: `9bf0036d8b773752c3c511004e8341acfdc53393`
- **Measured At**: `2026-12-08T15:33:46Z` (`2026-12-09T00:33:46+09:00`)
- **Host Environment**: Linux 6.12.105+ x86_64, 2 vCPU, 7.8 GiB RAM, cgroup v2, Python 3.13.18.
- **Note on KVM & Docker Daemon**: Neither `/dev/kvm` nor a local Docker daemon is available inside this sandbox container. No KVM or Docker cgroup numbers are fabricated; container-level before/after RAM, image size, and startup latency are measured in GitHub Actions `ubuntu-latest` (`docker-first-ci.yml`) and recorded separately.

## 1. Existing Compose Resource Allocation (Before Optimization)

| Service | `compose.yaml` (Legacy KVM Control VM) | `compose.core-2g.yaml` (Old Dev-only 2G) | `compose.dev-4g.yaml` (Old Dev-only 4G) |
| --- | --- | --- | --- |
| `postgres` | `2048 MiB`, 2 CPU, `shm 256m` | `512 MiB`, 1.0 CPU, `shm 128m` | `1024 MiB`, 1.5 CPU, `shm 256m` |
| `api` | `512 MiB`, 1.0 CPU | `192 MiB`, 0.5 CPU | `384 MiB`, 0.75 CPU |
| `edge` | `64 MiB`, 0.25 CPU | `48 MiB`, 0.25 CPU | `64 MiB`, 0.25 CPU |
| `relay` | `256 MiB`, 0.5 CPU | `96 MiB`, 0.25 CPU | `192 MiB`, 0.5 CPU |
| `runtime` | `2 × 1024 MiB = 2048 MiB`, 2 CPU | `1 × 384 MiB`, 0.75 CPU | `1 × 768 MiB`, 1.0 CPU |
| `model-gateway` | `512 MiB`, 1.0 CPU | `192 MiB`, 0.5 CPU | `384 MiB`, 0.75 CPU |
| `tool-gateway` | `512 MiB`, 1.0 CPU | `128 MiB`, 0.5 CPU | `384 MiB`, 0.75 CPU |
| `sentinel` | `256 MiB`, 1.0 CPU | `96 MiB`, 0.25 CPU | `192 MiB`, 0.5 CPU |
| `cell` | Separate Untrusted Execution VM (2+ GiB VM overhead) | `256 MiB`, 0.5 CPU (dev only) | `768 MiB`, 1.0 CPU (dev only) |
| **Total Container Limits** | **6,208 MiB** (+ 2-VM KVM overhead) | **1,968 MiB** (disabled Mem0/Observe/Watch) | **4,160 MiB** (dev only) |
| **Container Count (steady)** | 9 (Control VM) + 2nd VM | 10 (incl. mock `receiver`) | 10 (incl. mock `receiver`) |

## 2. Measured Python Process Baseline (`backend/tools/measure_resources.py`)

| Profile | Idle RSS | Idle PSS | Peak RSS (20 tasks) | Open FDs | `requiredMib` | DB Pool Max | Checkpointer Pool | Duration (20 admits) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `development-core-2g` | 17.95 MiB (`18,817,024 B`) | 12.82 MiB (`13,438,976 B`) | 18.14 MiB (`19,021,824 B`) | 4 | 1,920 MiB | 4 | 2 | 0.0946 s |
| `development-4g` | 18.02 MiB (`18,898,944 B`) | 12.81 MiB (`13,436,928 B`) | 18.22 MiB (`19,103,744 B`) | 4 | 3,328 MiB | 8 | 4 | 0.0940 s |
| `standard-8g` | 18.03 MiB (`18,903,040 B`) | 12.82 MiB (`13,447,168 B`) | 18.22 MiB (`19,107,840 B`) | 4 | 5,632 MiB | 16 | 8 | 0.0941 s |

## 3. Baseline Bottlenecks Identified for D3/D6

1. **Duplicate `runtime` replicas by default**: `compose.yaml` runs `replicas: 2` (`2 × 1 GiB`) even for single-user / small-group self-hosting.
2. **Eager Playwright/Chromium installation in control images**: `Dockerfile` runs `playwright install --with-deps chromium` whenever `/opt/venv/bin/playwright` exists in the venv, pulling ~400–600 MiB of Chromium + system libs into images that don't run a browser.
3. **No `.dockerignore`**: Docker build context copies `.git`, `web/node_modules`, `docs/`, `audit/`, etc.
4. **Feature disabling in 2GB profile**: Old `compose.core-2g.yaml` turned off Mem0, Browser Live Observation, Watch auto-dispatch, and Event Ingestion instead of keeping them enabled with lazy initialization and tight concurrency/pool budgets.
5. **Untuned PostgreSQL**: Default `postgres:16` settings (`shared_buffers=128MB`, `max_connections=100`, no `pgvector`) are not tuned for 2GB/4GB self-hosting profiles.
