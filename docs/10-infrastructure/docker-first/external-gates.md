# External Gates Ledger (Section 16, R1-10 & R2-11)

- **Campaign**: `docker-first-selfhosting-20261209` (R2 Final Remediation)
- **Verified `CODE_HEAD`**: `3e66f841c0143cbff5320dafedf7e0849100f492` (Run `48248765580`)
- **Policy**: Environment-dependent gates that cannot be executed inside the Linux x86_64 sandbox or free GitHub-hosted `ubuntu-24.04` runner are explicitly tracked here as `BLOCKED_EXTERNAL` / `PARKED_INTEGRATION` and are **NEVER** marked `PASS`.
- **What R1 + R2 Verified in Real Production Compose CI**:
  - **R1-04 (20/20 PASS, Run `48248765580`)**: Full `AIAGENT_PROFILE=production` E2E with two-phase `BOOTSTRAP_PROBE` -> `FULL_RUNTIME_VERIFIED` attestation, real Landlock ABI 8 `restrict_self`, real Cross-task/symlink/hardlink/secret denial, real cgroup v2 & seccomp `Seccomp: 2`, live HMAC RPC verification, Sentinel allow/deny + direct egress block, Memory + external tombstone log, graceful stop/restart persistence, and clean teardown.
  - **R2-05 (7/7 PASS, Run `48248765580`)**: Real non-root (UID `1001`) user-facing `deploy/scripts/install.sh` cold bootstrap, idempotent re-run (`38/38` secrets preserved), and `aiagent-ops stop`/`start`/`restart` lifecycle on Linux amd64.
  - **R2-06 (3/3 Profiles PASS, Run `48248765580`)**: Real mixed-workload Docker Compose benchmark (`core-2g`, `standard-4g`, `expanded-8g`) with continuous 1.5s background peak sampling, real Agent/Memory/Sandbox/Browser/Concurrent/HTTP phases, and post-idle Chromium reclaim (`0` OOM, `0` restarts).

| Gate ID | External Requirement | Current Status | Evidence Level | Deliverable / Verification Script Ready |
| --- | --- | --- | --- | --- |
| `EXT-WIN11` / `PLAT-02` | Physical Windows 11 + WSL2 / Docker Desktop Linux Containers execution | `BLOCKED_EXTERNAL` | `IMPLEMENTED` | Hardened `deploy/scripts/install.ps1` + `docs/10-infrastructure/docker-first/windows-wsl2-guide.md` |
| `EXT-ARM64` / `PLAT-04` | Physical Linux ARM64 runtime & isolation verification (QEMU cross-build verified in CI as `PLAT-03`, NOT counted as runtime PASS) | `BLOCKED_EXTERNAL` | `NOT_VERIFIED` | `deploy/docker/build.sh --platform linux/arm64` + `.github/workflows/docker-first-ci.yml` |
| `EXT-2GB` | Physical 2 GiB RAM bare-metal/VM host execution (cgroup-capped `core-2g` 2000 MiB stack verified in CI at 588.89 MiB idle / 769.75 MiB active peak `docker stats` / 989.26 MiB cgroup peak, NOT equivalent to physical 2 GiB host) | `BLOCKED_EXTERNAL` | `PRODUCTION_E2E_VERIFIED` (cgroup-capped) | `deploy/compose/compose.core-2g.yaml` + `backend/tools/docker_compose_bench.py --profiles core-2g --workload-mode mixed` |
| `EXT-NAS-MAC` | Physical macOS / NAS (Synology/QNAP/TrueNAS) compatibility run | `BLOCKED_EXTERNAL` | `IMPLEMENTED` | `deploy/scripts/aiagent-ops platform-doctor --json` |
| `EXT-KVM` / `OPS-07` | Physical Legacy KVM 2-VM -> Docker-first cutover drill | `BLOCKED_EXTERNAL` | `IMPLEMENTED` | `deploy/compose/compose.kvm-legacy.yaml` + `docs/10-infrastructure/docker-first/kvm-migration-guide.md` |
| `EXT-LIVE-LLM` | Live external LLM provider / real Connector / real MCP server E2E (paid APIs; R1-04/R2-05 used local test fixtures, `liveExternalProviderVerified: false`) | `BLOCKED_EXTERNAL` | `IMPLEMENTED` | `deploy/compose/compose.yaml` + `deploy/compose/egress.json.example` |
| `EXT-GHCR-PUB` | Production GHCR image publish (`push: true`), release signing, package visibility change (requires explicit user approval) | `BLOCKED_EXTERNAL` | `IMPLEMENTED` | `deploy/docker/build.sh --registry ghcr.io/choko510` + `docs/10-infrastructure/docker-first/release-and-distribution.md` |
| `EXT-SOAK-LONG` / `REL-04` / `R2-PERF-10` | 60-minute / 8-hour / 24-hour physical endurance soak run (CI verified short mixed-workload soak per profile) | `BLOCKED_EXTERNAL` | `IMPLEMENTED` | `backend/tools/docker_compose_bench.py --profiles core-2g --workload-mode mixed --duration-s 3600` |
| `EXT-UI-INT` / `INT-03` / `R2-INT-05` | Final post-merge integration with unmerged Rust/Mobile PR `#168` (`08c8169`) | `PARKED_INTEGRATION` | `INTEGRATION_VERIFIED` | 4-way temporary worktree merge test & exact 2-file Git conflict resolution documented in `r2-integration-report.md` |

> **R3 Status (`71171b7`, 2026-12-09)**: All 5 External Gates (physical macOS, physical Windows 11, physical ARM64, live external LLM provider, and 60m/8h/24h endurance soak) remain honestly classified as `BLOCKED_EXTERNAL` (`PHYSICAL_DEVICE_VERIFIED: 0`, `liveExternalProviderVerified: false`).
