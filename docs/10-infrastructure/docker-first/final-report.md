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
- **Gate Audit Summary (`acceptance-matrix.md`)**: **150 Total Gates** (50 D8+R1 + 50 R2 + 50 R3): `139 PASS`, `1 PARTIAL`, `7 BLOCKED_EXTERNAL`, `3 PARKED_INTEGRATION` (`85 PRODUCTION_E2E_VERIFIED`, `25 INTEGRATION_VERIFIED`, `33 UNIT_VERIFIED`, `6 IMPLEMENTED`, `1 NOT_VERIFIED`, `0 PHYSICAL_DEVICE_VERIFIED`).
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

## R3 Final Remediation Summary (CODE_HEAD / EVIDENCE_HEAD: `71171b7c1bbd231a99a5ad2b747f66eefbc02731`)

- **Base `main` SHA**: `9bf0036d8b773752c3c511004e8341acfdc53393` (Schema Version `62`)
- **R3 Start SHA**: `a8a5fca30a17928aa9d23cfd7e4e0aabf7eb6e7c`
- **R3 Verified `CODE_HEAD` / `EVIDENCE_HEAD`**: `71171b7c1bbd231a99a5ad2b747f66eefbc02731`
- **CI Verification (5/5 Workflows PASS)**:
  - `Docker-first Self-hosting CI`: https://github.com/choko510/aiagent-md/actions/runs/48276602743 (4/4 jobs PASS: Production Compose E2E **21/21**, User-Facing Installer E2E **7/7**, 3-Profile R3-04 Mixed-Workload Benchmark **PASS**)
  - `backend`: https://github.com/choko510/aiagent-md/actions/runs/48276602874 (8/8 jobs PASS)
  - `agent-runtime-conformance`: https://github.com/choko510/aiagent-md/actions/runs/48276602789 (PASS)
  - `dev-free-ai-offline`: https://github.com/choko510/aiagent-md/actions/runs/48276602816 (PASS)
  - `Specification and contract audits (static only)`: https://github.com/choko510/aiagent-md/actions/runs/48276602687 (PASS)
- **150-Gate Mechanical Audit**: **150 Total** — **142 PASS**, **0 PARTIAL**, **5 BLOCKED_EXTERNAL**, **3 PARKED_INTEGRATION** (`PRODUCTION_E2E_VERIFIED: 87`, `INTEGRATION_VERIFIED: 24`, `UNIT_VERIFIED: 32`, `IMPLEMENTED: 6`, `NOT_VERIFIED: 1`, `PHYSICAL_DEVICE_VERIFIED: 0`).

### R3-01 Production Caller Audit Table

| Entrypoint | Current Admission Authority | Attestation Check | Grant / Capability Issuance | Execution Boundary | Revocation Behavior | Cancellation / Retry / Recovery Behavior |
| --- | --- | --- | --- | --- | --- | --- |
| API Task Create / Resume / Message / Approve (`commands.py`, `app.py`) | `_require_commands_admission()` | `config.require_untrusted_admission("commands")` | Task/Run DB admission | `api` -> `postgres` | HTTP `503 ATTESTATION_REQUIRED` (non-secret detail); `/healthz`, `/readyz`, `/v1/system/status`, cancel/pause stay 200 | Fails closed immediately; resumes HTTP 201 after atomic `FULL_RUNTIME_VERIFIED` re-attestation (verified live in R1-04 Step 20) |
| API Browser Live / Takeover (`app.py`) | `config.require_untrusted_admission("api_browser")` | Live stat-keyed `FULL_RUNTIME_VERIFIED` check | Browser session observe/takeover | `api` -> `tool-gateway` | HTTP `503 ATTESTATION_REQUIRED` | Rejects new observe/takeover; resumes after valid re-attestation |
| Control Plane Fence (`control_fence.py`) | `config.require_untrusted_admission("control_fence")` | Live `FULL_RUNTIME_VERIFIED` check | Lease/fence authorization | Control plane boundary | Raises `UntrustedAdmissionError` | Blocks unauthorized lease progression until re-attested |
| Relay & Scheduler Dispatch (`relay.py`, `scheduler.py`) | `config.require_untrusted_admission("relay"/"scheduler")` | Live `FULL_RUNTIME_VERIFIED` check | Heartbeat / automation / persistent-goal dispatch | `relay` -> queue | Skips/blocks dispatch fail-closed | Resumes scheduled dispatch automatically after re-attestation |
| Runtime Worker Claim & Segment (`worker.py`) | `config.require_untrusted_admission("runtime_worker")` | Checked on claim, segment start, and heartbeat | Lease claim + model/tool loop | `runtime` worker | Denies new claims; cancels active untrusted runs on heartbeat revocation | Safe cancellation without corrupting lease state; resumes claiming on re-attestation |
| Model Gateway (`model_gateway.py`) | `config.require_untrusted_admission("model_gateway")` | Live `FULL_RUNTIME_VERIFIED` check on model/embed RPC | Provider API call via Sentinel | `model-gateway` -> `sentinel` | `RpcError("ATTESTATION_REQUIRED")` | Denies retries while revoked; resumes immediately on re-attestation |
| Tool Gateway (`tool_gateway.py`) | `ToolGateway._require_attestation()` | Live `FULL_RUNTIME_VERIFIED` check on `submit()` | Tool intent / external MCP execution | `tool-gateway` -> `cell` / MCP | `RpcError("ATTESTATION_REQUIRED")` | Denies tool retries while revoked; resumes on re-attestation |
| Sandbox Executor / Grant Signer (`executors.py`) | `config.require_untrusted_admission("sandbox_executor")` | Checked immediately before `sign(gk, Grant)` | Signed Ed25519/HMAC Sandbox Grant | `tool-gateway` -> `cell` RPC | `ExecutorFailed("ATTESTATION_REQUIRED")` (no Grant issued) | Prevents any unattested `exec.run` inside `cell` |
| Browser Executor (`browser_executor.py`) | `authorize()` & `_execute_on_loop()` | Live `FULL_RUNTIME_VERIFIED` check | Browser capability & session | `tool-gateway` -> `cell` Chromium | Closes active browser sessions (`_close_active_sessions_on_revocation()`) + raises `ATTESTATION_REQUIRED` | Clean session teardown; new sessions allowed only after re-attestation |
| Sentinel Authority & Egress (`authority.py`, `egress.py`) | `_require_sentinel_admission()` & `check_untrusted_admission_allowed("sentinel_egress")` | Live `FULL_RUNTIME_VERIFIED` check | Egress permit & HTTP/CONNECT proxy | `sentinel` egress boundary | `RpcError("ATTESTATION_REQUIRED")` / `EgressDenied("ATTESTATION_REQUIRED")` | Blocks external side effects fail-closed until re-attestation |

### R2 vs R3 Measured Performance Comparison

> **Measurement Condition Note**: R2 (`3e66f84`, Run `48248765580`) ran 9/9/10 production containers without the test-only `e2e-world` mock provider container and did not loop `--duration-s` waves with real PostgreSQL-verified Agent+Tool completion. R3 (`71171b7`, Run `48276602743`) adds `e2e-world` (~19.2 MiB) for real Sentinel-proxied Agent+Tool execution (`completedModelAttempts=2`, `confirmedSandboxExecAttempts=1`) and true 25s multi-wave looping (`2–3 iterations`). Active peak and latency rows are marked `NOT_COMPARABLE` where workload intensity differs.

| Profile | Metric | R2 (`3e66f84`, 9/9/10 containers) | R3 (`71171b7`, 10/10/11 containers incl. `e2e-world`) | Comparison / Notes |
| --- | --- | --- | --- | --- |
| `core-2g` | Idle RAM (`docker stats`, prod-only) | `588.89 MiB` | `593.37 MiB` (total `612.59 MiB` incl. `19.22 MiB` `e2e-world`) | `+4.48 MiB` (~600 MiB target preserved) |
| `core-2g` | Active Simultaneous Peak (`docker stats` / cgroup) | `769.75 / 889.32 MiB` | `727.02 / 880.41 MiB` (lifetime cgroup sum `1046.24 MiB`) | `NOT_COMPARABLE` (real Agent+Tool + 3 waves in R3) |
| `core-2g` | Real Agent+Tool & Concurrent Success | `NOT_VERIFIED` (HTTP 201 only) | `SUCCEEDED` (`models=2`, `sandbox_exec=1`, `4/4` concurrent, `taskSuccessRate=1.0`) | Verified in PostgreSQL (`tombstone 2->3`) |
| `core-2g` | OOM / Restarts / Chromium Reclaim | `0 / 0 / true` | `0 / 0 / true` | Identical (`core-2g` limits rebalanced within `2000 MiB`) |
| `standard-4g` | Idle RAM (`docker stats`, prod-only) | `593.75 MiB` | `610.86 MiB` (total `630.09 MiB` incl. `19.23 MiB` `e2e-world`) | `+17.11 MiB` (well within `4032 MiB` cap) |
| `standard-4g` | Active Simultaneous Peak (`docker stats` / cgroup) | `638.11 / 747.66 MiB` | `850.72 / 749.75 MiB` (lifetime cgroup sum `1040.78 MiB`) | `NOT_COMPARABLE` (real Agent+Tool + 2 waves in R3) |
| `standard-4g` | Real Agent+Tool & Concurrent Success | `NOT_VERIFIED` | `SUCCEEDED` (`models=2`, `sandbox_exec=1`, `6/6` concurrent, `maxSimul=5`, `taskSuccessRate=1.0`) | Verified in PostgreSQL (`tombstone 2->3`) |
| `expanded-8g` | Idle RAM (`docker stats`, prod-only) | `685.64 MiB` | `694.20 MiB` (total `713.42 MiB` incl. `19.22 MiB` `e2e-world`) | `+8.56 MiB` (well within `8256 MiB` cap) |
| `expanded-8g` | Active Simultaneous Peak (`docker stats` / cgroup) | `740.20 / 832.73 MiB` | `922.12 / 840.02 MiB` (lifetime cgroup sum `1151.14 MiB`) | `NOT_COMPARABLE` (real Agent+Tool + 3 waves in R3) |
| `expanded-8g` | Real Agent+Tool & Concurrent Success | `NOT_VERIFIED` | `SUCCEEDED` (`models=2`, `sandbox_exec=1`, `10/10` concurrent, `maxSimul=2`, `taskSuccessRate=1.0`) | Verified in PostgreSQL (`tombstone 2->3`) |

## Final Hotfix Summary (`731b594cc84a167b69b36a5682377fff854aa37a`)

- **CI Verification (5/5 Workflows PASS on `731b594`)**:
  - `Docker-first Self-hosting CI`: https://github.com/choko510/aiagent-md/actions/runs/48313238386 (Prod E2E **21/21**, Installer E2E **7/7**, 3-Profile Benchmark **PASS**)
  - `backend`: https://github.com/choko510/aiagent-md/actions/runs/48313238347
  - `agent-runtime-conformance`: https://github.com/choko510/aiagent-md/actions/runs/48313238356
  - `dev-free-ai-offline`: https://github.com/choko510/aiagent-md/actions/runs/48313238507
  - `Specification and contract audits (static only)`: https://github.com/choko510/aiagent-md/actions/runs/48313238368
- **Hotfix Scope Resolved**:
  1. **Attestation Fallback Fix**: `AIAGENT_ATTESTATION_DIR` sole source of truth in Docker Production; legacy bind-mount fallback prohibited; fail-closed on missing/corrupt/revoked.
  2. **Runtime Binding Hardening**: Mandatory expected `deploymentIdentity`, `composeProject`, `engineIdentity`, `effectiveComposeSha256`; persistent generation floor; container/digest/network verification without exposing Docker socket or signing keys.
  3. **Drift Detection & Immediate Revocation**: Lightweight ~1m drift check separated from ~6h full renewal; immediate revocation on drift; lifecycle lock (`_attestation_lifecycle_lock`) + `start_services()` two-phase `bootstrap-probe` -> `full-runtime` recovery.
  4. **Live Revocation E2E (`Step 20`)**: Verified 503 dispatch/scheduler/gateway rejection, `5.99s` running-task safe cancellation, 0 orphan cell processes, 0 duplicate side effects, 200 admin/health/status, legacy fallback blocked, and recovery to 201 `SUCCEEDED`.
  5. **150-Gate Semantic Audit**: Re-audited all 150 gates (`139 PASS`, `1 PARTIAL`, `7 BLOCKED_EXTERNAL`, `3 PARKED_INTEGRATION`) with zero inflated claims.
  6. **PR `#168` (`34eb182`) Readiness**: Verified 8 overlapping files / 4 conflicts in temporary worktree merge (`88/88` docker-first pytest PASS).
