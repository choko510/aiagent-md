# External Gates Ledger (Section 16 & R1-10)

- **Campaign**: `docker-first-selfhosting-20261209` (R1 Remediation)
- **Policy**: Environment-dependent gates that cannot be executed inside the Linux x86_64 sandbox or free GitHub-hosted `ubuntu-24.04` runner are explicitly tracked here as `BLOCKED_EXTERNAL` / `PARKED_INTEGRATION` and are **NEVER** marked `PASS`.
- **What R1 Moved OUT of External-Only Status (Now Verified in Real Production Compose CI)**:
  - Full 20-step `AIAGENT_PROFILE=production` Docker Compose E2E (`R1-04`, Run `48233355013`): Cold bootstrap attestation, PG16 migrations (Schema 62), all 9 production containers, `/healthz` + `/readyz`, Owner auth, internal HMAC RPC, secret separation, sandbox execution, Browser Cell cgroup v2 enforcement, Sentinel allow/deny + direct egress block, Memory + external tombstone log, graceful stop/restart persistence, and clean teardown.
  - Full-stack 3-profile Docker Compose resource benchmark (`R1-07`, Run `48233355013`): `core-2g`, `standard-4g`, and `expanded-8g` measured with real `docker stats`, cgroup v2 current/peak/max, `/proc` RSS/PSS, PostgreSQL connections, idle LLM calls (`0`), Chromium processes (`0`), and OOM/restart counts (`0`).
  - All 7 production Docker images built and entrypoint-verified (`R1-09`, Run `48233355013`), plus `pgvector/pgvector:pg16` pinned by multi-arch `@sha256:` digest.

| Gate ID | External Requirement | Current Status | Evidence Level | Deliverable / Verification Script Ready |
| --- | --- | --- | --- | --- |
| `EXT-WIN11` / `PLAT-02` | Physical Windows 11 + WSL2 / Docker Desktop Linux Containers execution | `BLOCKED_EXTERNAL` | `IMPLEMENTED` | `deploy/scripts/install.ps1` + `docs/10-infrastructure/docker-first/windows-wsl2-guide.md` |
| `EXT-ARM64` / `PLAT-04` | Physical Linux ARM64 runtime & isolation verification (QEMU cross-build verified in CI as `PLAT-03`, NOT counted as runtime PASS) | `BLOCKED_EXTERNAL` | `NOT_VERIFIED` | `deploy/docker/build.sh --platform linux/arm64` + `.github/workflows/docker-first-ci.yml` |
| `EXT-2GB` | Physical 2 GiB RAM bare-metal/VM host execution (cgroup-capped `core-2g` 2000 MiB stack verified in CI at 589.99 MiB idle / 772.79 MiB peak, NOT equivalent to physical 2 GiB host) | `BLOCKED_EXTERNAL` | `PRODUCTION_E2E_VERIFIED` (cgroup-capped) | `deploy/compose/compose.core-2g.yaml` + `backend/tools/docker_compose_bench.py --profiles core-2g` |
| `EXT-NAS-MAC` | Physical macOS / NAS (Synology/QNAP/TrueNAS) compatibility run | `BLOCKED_EXTERNAL` | `IMPLEMENTED` | `deploy/scripts/aiagent-ops platform-doctor --json` |
| `EXT-KVM` / `OPS-07` | Physical Legacy KVM 2-VM -> Docker-first cutover drill | `BLOCKED_EXTERNAL` | `IMPLEMENTED` | `deploy/compose/compose.kvm-legacy.yaml` + `docs/10-infrastructure/docker-first/kvm-migration-guide.md` |
| `EXT-LIVE-LLM` | Live external LLM provider / real Connector / real MCP server E2E (paid APIs; R1-04 used `local_test_fixture_via_sentinel`, `liveExternalProviderVerified: false`) | `BLOCKED_EXTERNAL` | `IMPLEMENTED` | `deploy/compose/compose.yaml` + `deploy/compose/egress.json.example` |
| `EXT-GHCR-PUB` | Production GHCR image publish (`push: true`), release signing, package visibility change (requires explicit user approval) | `BLOCKED_EXTERNAL` | `IMPLEMENTED` | `deploy/docker/build.sh --registry ghcr.io/choko510` + `docs/10-infrastructure/docker-first/release-and-distribution.md` |
| `EXT-SOAK-LONG` / `REL-04` | 60-minute / 8-hour / 24-hour physical endurance soak run (CI verified 15s active + 5s reclaim per profile) | `BLOCKED_EXTERNAL` | `IMPLEMENTED` | `backend/tools/docker_compose_bench.py --profiles core-2g --duration-s 3600` |
| `EXT-UI-INT` / `INT-03` | Final post-merge integration with unmerged Rust/Mobile PR `#168` | `PARKED_INTEGRATION` | `IMPLEMENTED` | Zero file conflicts verified against `#168` (415 files); `AIAGENT_WEB_DIST_DIR` mount contract preserved |
