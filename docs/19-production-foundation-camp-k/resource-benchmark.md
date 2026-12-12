# CAMP-K R3 ResourceGovernor Benchmark (`SPEC-GAP-0106`)

All numbers below were directly measured on the live Linux host environment after implementing automatic stale-snapshot pressure refresh, FD/CPU/queue/concurrency enforcement, context-managed lease release, and `HostResourceGovernor` unification.

## Measurement Environment

- **Measured at (UTC):** `2026-12-12T02:01:16.679166+00:00`
- **Git HEAD (base):** `ad6fc08d` (branch `integration/production-foundation-k1`)
- **Python:** `3.13.18` (`/tmp/aiagent-venv/bin/python`)
- **OS / Kernel:** `Linux-6.12.105+-x86_64-with-glibc2.36`
- **CPUs:** `2`
- **Host Memory:** `7947.71 MiB` total / `6827.08 MiB` available
- **Cgroup Telemetry:** `cgroup v2` (`available=true`)
- **Baseline Python Process RSS:** `19.86 MiB` (`VmRSS` from `/proc/self/status`), `19.73 MiB` (`resource.getrusage(RUSAGE_SELF).ru_maxrss`)

## 1. Snapshot & `admit()` Latency

| Operation | Samples | Min | p50 | p95 | p99 | Max | Throughput / Mean |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `collect_resource_snapshot()` (real `/proc` + cgroup v2) | 200 | 0.948 ms | 1.090 ms | 1.419 ms | 1.901 ms | 2.021 ms | mean 1.116 ms |
| `ResourceGovernor.admit()` + `release()` (cached, within `decision_max_age_s`) | 2000 | 4.27 µs | 5.13 µs | 6.35 µs | 9.55 µs | 26.81 µs | 182,955.4 ops/s |
| `ResourceGovernor.admit()` + `release()` (stale refresh, `decision_max_age_s=0.0`) | 200 | 0.973 ms | 1.158 ms | 2.030 ms | 2.084 ms | 2.152 ms | — |

With the default `decision_max_age_s=1.0`, steady-state admission stays on the ~5.13 µs cached fast path while guaranteeing automatic host-pressure re-evaluation at least once per second without requiring external `/readyz` polling.

## 2. Concurrent Lease Safety (8 Threads x 250 Ops)

- **Profile / Class:** `standard-8g` / `tool` (`max_concurrency=8`, `max_per_owner=4`)
- **Total Attempts:** `2000`
- **Admitted:** `2000`
- **429 Rejections:** `0`
- **Leaked Active Leases After Completion:** `0`
- **Total Wall Time:** `38.45 ms`

## 3. Real Process RSS Allocation & Backpressure Trigger / Recovery

Measured in-process using `/proc/self/status` (`VmRSS`) and `resource.getrusage(RUSAGE_SELF).ru_maxrss` with a 32 MiB `bytearray` allocation touched across every 4 KiB page, paired with `ResourceGovernor` (`development-4g`, `sustained_samples=1`, `cooldown_s=5.0`, `decision_max_age_s=0.5`) refreshing automatically on stale `admit()`:

| Metric | Measured Value |
| --- | --- |
| `VmRSS` before 32 MiB allocation | `21.41 MiB` |
| `VmRSS` after 32 MiB allocation | `53.41 MiB` (`+32.00 MiB` delta) |
| `ru_maxrss` peak | `53.24 MiB` |
| `VmRSS` after buffer release + `gc.collect()` | `21.41 MiB` |
| Stale `admit()` at 88% memory pressure (`DRAINING`) | HTTP `429` in `52.64 µs` |
| Stale `admit()` at 97% memory pressure (`EMERGENCY_STOP`) | HTTP `503` in `33.06 µs` |
| Step-down recovery (`EMERGENCY_STOP -> DRAINING -> SOFT_PRESSURE -> NORMAL`) | `NORMAL` in `117.31 µs` |

## 4. Operational Finding From Real Benchmark

Running the tight 200-iteration `decision_max_age_s=0.0` loop on the live 2-CPU Linux container initially triggered `CPU_PRESSURE_LIMIT` because computing cgroup v2 `cpu.stat` (`usage_usec`) deltas over ~1 ms windows amplifies single-thread micro-bursts to >90% utilization. Enforcing a 50 ms minimum sampling window (`dt >= 0.05s`) for cgroup v2 `usage_usec` delta calculation eliminated micro-burst false positives while preserving accurate CPU saturation detection under sustained load.
