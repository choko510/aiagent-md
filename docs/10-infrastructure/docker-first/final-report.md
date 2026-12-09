# Final Campaign Report: Docker-first Lightweight Self-hosting (D0–D8 + R1 + R2)

## 1. Campaign Summary

- **Campaign ID**: `docker-first-selfhosting-20261209` (D0–D8 + R1 + R2 Final Deployment Correctness, Security Hardening & Operational Acceptance)
- **Base `main` SHA**: `9bf0036d8b773752c3c511004e8341acfdc53393`
- **Branch**: `integration/docker-first-selfhosting`
- **Draft PR**: `#169` (`https://github.com/choko510/aiagent-md/pull/169`)
- **Schema Version**: `62` (unchanged; 0 migrations added)
- **Verified `CODE_HEAD` / `EVIDENCE_HEAD`**: `3e66f841c0143cbff5320dafedf7e0849100f492`
- **Verified CI Runs (`3e66f84`, 4/4 Workflows 100% PASS)**:
  - Docker-first Self-hosting CI: `https://github.com/choko510/aiagent-md/actions/runs/48248765580`
  - Backend CI: `https://github.com/choko510/aiagent-md/actions/runs/48248765669`
  - Offline CI: `https://github.com/choko510/aiagent-md/actions/runs/48248765572`
  - Static Contracts CI: `https://github.com/choko510/aiagent-md/actions/runs/48248765598`
- **Gate Audit Summary (`acceptance-matrix.md`)**: **100 Total Gates** (50 D8+R1 + 50 R2): `93 PASS`, `5 BLOCKED_EXTERNAL`, `2 PARKED_INTEGRATION` (`58 PRODUCTION_E2E_VERIFIED`, `18 INTEGRATION_VERIFIED`, `18 UNIT_VERIFIED`, `5 IMPLEMENTED`, `1 NOT_VERIFIED`, `0 PHYSICAL_DEVICE_VERIFIED`).
- **Final Verdict**: **`DOCKER_FIRST_CODE_ACCEPTED_WITH_EXTERNAL_GATES`** *(Secondary: `DOCKER_FIRST_READY_FOR_INTEGRATION` pending PR `#168` merge)*

## 2. R2 Remediation Summary (R2-01 through R2-11)

- **R2-01 (Attestation Failure Classification & Revocation)**: Implemented 12-reason failure classification and atomic revocation file fail-closed rejection in `docker_attestation.py`.
- **R2-02 (Actual Sandbox Isolation Enforcement Probes)**: Replaced passive checks with real Landlock ABI 8 `restrict_self` child probes, real cross-task/cross-tenant/symlink/hardlink/`/proc/1/environ`/secret/`docker.sock` denial probes (dropping to UID `10002`), cgroup v2 `cpu_ok` + enforcement checks, seccomp `Seccomp: 2` + `EPERM` + child `CapEff == 0`, and honest two-phase RPC separation (`BOOTSTRAP_PROBE` `NOT_RUN_IN_BOOTSTRAP` -> `FULL_RUNTIME_VERIFIED` live RPC verification).
- **R2-03 (Mandatory Runtime Attestation Binding)**: Bound attestations to `deploymentIdentity`, `composeProject`, `engineIdentity`, `effectiveComposeSha256`, `containerIds`, `imageDigests`, `attestationPhase`, `verifiedAt`, and `expiresAt`.
- **R2-04 (Bootstrap Readiness State Machine)**: Implemented full state machine (`UNINITIALIZED..FULL_RUNTIME_VERIFIED`, `SETUP_REQUIRED`, `READY`, `DEGRADED`, `BLOCKED`, `FAILED`) and bounded retry/backoff/timeout `wait_for_readiness()`.
- **R2-05 (Unified Non-Root Linux Installer & Real Installer E2E)**: Hardened `deploy/scripts/install.sh`, `gen-secrets.sh` (least-privilege POSIX ACLs `u:0:r,u:10001:r,g:10001:r,o::---` for non-root Linux without `sudo`), `aiagent-ops`, and `install.ps1`. Executed real non-root (UID `1001`) user-facing installer E2E (`docker_installer_e2e.py`, **7/7 PASS** in `292.82s` on Run `48248765580`): clean repo -> `install.sh` cold bootstrap -> PG 16.16 + Schema 62 + `/readyz` 200 -> auth/sandbox/browser -> idempotent `install.sh` re-run (`38/38` secrets unchanged) -> `aiagent-ops stop`/`start`/`restart` -> clean teardown.
- **R2-06 (Real Mixed-Workload Benchmark & Continuous Peak Sampling)**: Upgraded `docker_compose_bench.py` to execute real mixed workloads (`AGENT_WORKLOAD_BENCHMARK`, `MEMORY_WORKLOAD_BENCHMARK`, `SANDBOX_WORKLOAD_BENCHMARK`, `BROWSER_WORKLOAD_BENCHMARK`, `CONCURRENT_WORKLOAD_BENCHMARK`, `HTTP_READ_BENCHMARK`, `MIXED_WORKLOAD_SOAK`) with continuous 1.5s background peak sampling (`samplerErrorCount=0`) and explicit `"NOT_VERIFIED"` for unmeasurable fields (e.g., postgres PSS).
- **R2-07 (Single `DockerCommandBuilder` & State Precedence)**: Consolidated all Docker commands through `DockerCommandBuilder` passing `--context`, enforced `CLI > .aiagent-deploy.json > env > default` precedence, rejected `DOCKER_HOST` vs `DOCKER_CONTEXT` conflicts fail-closed, and locked `.aiagent-deploy.json` atomically with `flock`.
- **R2-08 (Attestation Renewal & Safe Restart/Update)**: Added `attest-renew`, `renew-schedule --print`, atomic directory bind-mount (`/run/aiagent/attestation:ro`), and fail-closed re-attestation on `restart` and `update`.
- **R2-09 (Real PR `#168` Temporary Worktree Merge Verification)**: Executed 4-way temporary worktree merge tests against live PR `#168` (`08c8169`, 388 files); documented exact 3 overlapping files (`.gitignore`, `ops.py`, `compose.dev.yaml` — 2 Git merge conflicts, 1 auto-merge) and semantic web-dist/schema-65 delta in `r2-integration-report.md`.
- **R2-10 & R2-11 (Maintainability, Mechanical Audit & Evidence Integrity)**: Verified clean `ruff`/`mypy`, mechanically audited all 100 gates (50 D8+R1 + 50 R2), and separated `CODE_HEAD` / `EVIDENCE_HEAD` / `FINAL_PR_HEAD`.

## 3. Real R1 vs R2 Full-Stack Docker Compose Performance Comparison

| Profile | Containers (Limit Sum) | R1 Idle `docker stats` / cgroup | R2 Idle `docker stats` / cgroup | R1 Active (`HTTP_READ`) | R2 Active Peak (`MIXED_WORKLOAD_SOAK`, `docker stats` / cgroup current / cgroup peak) | R2 Post-Idle `docker stats` | R2 Peak Chromium -> Post-Idle | R2 Latency p50 / p95 | R2 OOM / Restarts |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `core-2g` | 9 (2,000 MiB) | 589.99 / 668.89 MiB | **588.89 / 670.18 MiB** | 590.32 MiB *(NOT_COMPARABLE)* | **769.75 / 889.32 / 989.26 MiB** | 605.73 MiB | 3 -> **0** | 7.22 / 450.35 ms | **0 / 0** |
| `standard-4g` | 9 (4,032 MiB) | 592.78 / 672.29 MiB | **593.75 / 674.42 MiB** | 593.45 MiB *(NOT_COMPARABLE)* | **638.11 / 747.66 / 1,009.86 MiB** | 625.17 MiB | 3 -> **0** | 8.26 / 80.90 ms | **0 / 0** |
| `expanded-8g` | 10 (8,256 MiB) | 676.40 / 756.88 MiB | **685.64 / 758.01 MiB** | 677.23 MiB *(NOT_COMPARABLE)* | **740.20 / 832.73 / 1,117.98 MiB** | 717.67 MiB | 1 -> **0** | 8.61 / 74.00 ms | **0 / 0** |

*Note*: R1 active figures were `HTTP_READ_BENCHMARK` only and are marked `NOT_COMPARABLE` to R2's full `MIXED_WORKLOAD_SOAK` (Agent + Memory + Tombstone + Sandbox + Browser + Concurrent Burst + HTTP Read). Idle RAM remained within the ~600 MiB envelope (`core-2g`: `-1.10 MiB` vs R1).

## 4. External Gates & PR Governance

- **Remaining External Gates (`external-gates.md`)**: Physical Windows 11/WSL2 (`PLAT-02`), physical ARM64 runtime (`PLAT-04`), physical 2 GiB bare-metal/VM host (`EXT-2GB`), physical macOS/NAS (`EXT-NAS-MAC`), physical Legacy KVM migration (`OPS-07`), 60m/8h/24h endurance soak (`REL-04` / `R2-PERF-10`), live paid LLM/Connectors/MCP (`EXT-LIVE-LLM`), GHCR production publish (`EXT-GHCR-PUB`), and post-merge PR `#168` integration (`INT-03` / `R2-INT-05`).
- **PR Governance**: Single cumulative Draft PR `#169` updated in place; 0 edits to PR `#168` or `.github/workflows/backend.yml`; 0 new DB migrations (Schema 62); 0 `force-push`; 0 auto-merges; 0 paid CI/APIs; 0 unauthorized GHCR pushes.
