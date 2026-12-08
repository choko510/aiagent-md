# External Gates Ledger (Section 16)

- **Campaign**: `docker-first-selfhosting-20261209`
- **Policy**: Environment-dependent gates that cannot be executed inside the Linux x86_64 sandbox or free GitHub-hosted `ubuntu-latest` runner are explicitly tracked here as `BLOCKED_EXTERNAL` / `PARKED_INTEGRATION` and are **NEVER** marked `PASS`.

| Gate ID | External Requirement | Current Status | Deliverable / Verification Script Ready |
| --- | --- | --- | --- |
| `EXT-WIN11` / `PLAT-02` | Physical Windows 11 + WSL2 / Docker Desktop Linux Containers execution | `BLOCKED_EXTERNAL` | `deploy/scripts/install.ps1` + `docs/10-infrastructure/docker-first/windows-wsl2-guide.md` |
| `EXT-ARM64` / `PLAT-04` | Physical Linux ARM64 runtime & isolation verification (QEMU cross-build verified in CI, not counted as runtime PASS) | `BLOCKED_EXTERNAL` | `deploy/docker/build.sh --platform linux/arm64` + `.github/workflows/docker-first-ci.yml` |
| `EXT-2GB` | Physical 2 GiB RAM bare-metal/VM host execution | `BLOCKED_EXTERNAL` | `deploy/compose/compose.core-2g.yaml` + `backend/tools/docker_soak_bench.py --profile core-2g` |
| `EXT-NAS-MAC` | Physical macOS / NAS (Synology/QNAP/TrueNAS) compatibility run | `BLOCKED_EXTERNAL` | `deploy/scripts/aiagent-ops platform-doctor --json` |
| `EXT-KVM` / `OPS-07` | Physical Legacy KVM 2-VM -> Docker-first cutover drill | `BLOCKED_EXTERNAL` | `deploy/compose/compose.kvm-legacy.yaml` + `docs/10-infrastructure/docker-first/kvm-migration-guide.md` |
| `EXT-LIVE-LLM` | Live external LLM provider / real Connector / real MCP server E2E (paid APIs) | `BLOCKED_EXTERNAL` | `deploy/compose/compose.yaml` + `egress.json.example` |
| `EXT-GHCR-PUB` | Production GHCR image publish (`push: true`), release signing, package visibility change (requires explicit user approval) | `BLOCKED_EXTERNAL` | `deploy/docker/build.sh --registry ghcr.io/choko510` + `docs/10-infrastructure/docker-first/release-and-distribution.md` |
| `EXT-SOAK-LONG` / `REL-04` | 60-minute / 8-hour / 24-hour endurance soak run | `BLOCKED_EXTERNAL` | `backend/tools/docker_soak_bench.py --profile core-2g --mode soak --duration-seconds 3600` |
| `EXT-UI-INT` / `INT-03` | Final post-merge integration with unmerged UI PR `#166` and Rust/Mobile PR `#168` | `PARKED_INTEGRATION` | Zero file conflicts verified; `AIAGENT_WEB_DIST_DIR` mount contract preserved |
