# Final Campaign Report: Docker-first Lightweight Self-hosting (D0–D8 + R1)

## 1. Campaign Summary

- **Campaign ID**: `docker-first-selfhosting-20261209` (including R1 Production Integration, Regression Repair & Evidence Hardening)
- **Base `main` SHA**: `9bf0036d8b773752c3c511004e8341acfdc53393`
- **Branch**: `integration/docker-first-selfhosting`
- **Draft PR**: `#169` (`https://github.com/choko510/aiagent-md/pull/169`)
- **Schema Version**: `62` (unchanged; 0 migrations added)
- **Verified CI Runs (`2742574`, 14/14 checks PASS)**:
  - Docker-first CI: `https://github.com/choko510/aiagent-md/actions/runs/48233355013`
  - Backend CI: `https://github.com/choko510/aiagent-md/actions/runs/48233354969`
  - Offline CI: `https://github.com/choko510/aiagent-md/actions/runs/48233355008`
  - Static Contracts CI: `https://github.com/choko510/aiagent-md/actions/runs/48233354968`
- **Final Verdict**: **`DOCKER_FIRST_CODE_ACCEPTED_WITH_EXTERNAL_GATES`** *(Secondary: `DOCKER_FIRST_READY_FOR_INTEGRATION` pending unmerged PR `#168`)*

## 2. R1 Remediation Summary (R1-01 through R1-10)

- **R1-01 (Playwright `libatomic.so.1` Regression)**: Restored `libatomic1` installation in `deploy/docker/Dockerfile` whenever Playwright is present, preserving `INSTALL_BROWSER=0` on control images (`api` = `539.3 MiB`, no Chromium) while keeping `compose-isolation` and `cell-and-compose` green.
- **R1-02 (Browser Cell cgroup v2 Regression)**: Verified `cgroup: private` + `seccomp-cell.json` (`MS_REMOUNT` flags `46`/`2097198` allowlist) + `apparmor=unconfined` on `cell` in `compose.yaml` (and `!override` in `compose.dev.yaml`), achieving `cgroupEnforced: true` in real production E2E Step 14 and full `compose-isolation` PASS.
- **R1-03 (Non-Circular Cold Bootstrap & Attestation Lifecycle)**: Implemented `UNINITIALIZED -> PRECHECK -> IMAGES_VERIFIED -> SECRETS_READY -> ISOLATION_PROBE_RUNNING -> ISOLATION_VERIFIED -> DATABASE_READY -> CONTROL_SERVICES_STARTING -> READY` in `install.sh` / `ops.py`, plus idempotent `memory-tombstone-init` in `compose.yaml`'s `migrate` one-shot and pre-owned `/var/lib/aiagent/memory-tombstones` (`10001:10001`) in `Dockerfile`.
- **R1-04 (20-Step Real Production Compose E2E)**: Executed all 20 steps in `AIAGENT_PROFILE=production` (`core-2g`, `20/20 PASS` in `206.74s`, `providerMode: local_test_fixture_via_sentinel`, `liveExternalProviderVerified: false`) covering cold bootstrap, PG16 migrations (Schema 62), 9 healthy services, `/healthz` + `/readyz`, Owner auth, HMAC RPC + invalid-key rejection, secret separation, sandbox execution, Browser Cell cgroup v2, Sentinel allow/deny + direct egress block, Memory + external tombstone log, graceful stop/restart persistence, and clean teardown.
- **R1-05 (Docker Isolation Attestation Hardening)**: Enforced active TCP/DNS/seccomp/cgroup/cap probes, full binding, separate `attestation_hmac_key`, and fail-closed rejection on unsigned/expired/tampered attestations.
- **R1-06 (Production Optimization Wiring)**: Wired `SandboxLifecycleManager`, `OnDemandBrowserManager`, `LazyResource`/`BoundedMemoryCache`/`ExtractionDeduplicator`, and `HostResourceGovernor` into production runtime paths with 0 conflicts against PR `#168`.
- **R1-07 (Real Full-Stack Docker Compose Resource Benchmark)**: Reclassified `docker_soak_bench.py` as `in_process_microbenchmark` and ran real full-stack `docker_compose_bench.py` across all 3 profiles (`core-2g`, `standard-4g`, `expanded-8g`) in CI:

| Profile | Containers | Limit Sum | Idle `docker stats` | Idle cgroup Current | Idle cgroup Peak | Idle PSS | Active `docker stats` | Post-Idle `docker stats` | PG Conns | Idle LLM Calls | Idle Chromium | OOM / Restarts |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `core-2g` | 9 | 2,000 MiB | 589.99 MiB | 668.89 MiB | 772.79 MiB | 634.52 MiB | 590.32 MiB | 589.36 MiB | 12 | 0 | 0 | 0 / 0 |
| `standard-4g` | 9 | 4,032 MiB | 592.78 MiB | 672.29 MiB | 773.95 MiB | 633.98 MiB | 593.45 MiB | 592.56 MiB | 12 | 0 | 0 | 0 / 0 |
| `expanded-8g` | 10 | 8,256 MiB | 676.40 MiB | 756.88 MiB | 870.89 MiB | 709.61 MiB | 677.23 MiB | 677.83 MiB | 15 | 0 | 0 | 0 / 0 |

- **R1-08 (Deployment Metadata Persistence)**: Persisted `.aiagent-deploy.json` across `install.sh`, `install.ps1`, and `ops.py` (`start`/`stop`/`restart`/`status`/`logs`/`update`/`repair`/`uninstall`), retaining Legacy KVM compatibility.
- **R1-09 (Unified Image Naming, Digest Pinning & 7-Image Verification)**: Unified `${AIAGENT_IMAGE_PREFIX:-aiagent}/<svc>:${TAG:-dev}`, pinned `pgvector/pgvector:pg16@sha256:e6d8e5e37ceb25639628e11ca011b90ff6f2b7beb9c2698b2575f3b0038a4c30`, and built/entrypoint-verified all 7 images (`sentinel`: 164.6 MiB, `migrate`: 165.0 MiB, `runtime`: 324.2 MiB, `api`: 539.3 MiB, `cell`: 1,316.2 MiB, `gateways`: 1,562.8 MiB, `all`: ~1.7 GB).
- **R1-10 (Mechanical 50-Gate Audit & Honest Evidence Separation)**: Mechanically audited all 50 Gate IDs in `acceptance-matrix.md` (`45 PASS`, `4 BLOCKED_EXTERNAL`, `1 PARKED_INTEGRATION`) with explicit `Evidence Level` separation (`27 PRODUCTION_E2E_VERIFIED`, `15 INTEGRATION_VERIFIED`, `3 UNIT_VERIFIED`, `4 IMPLEMENTED`, `1 NOT_VERIFIED`, `0 PHYSICAL_DEVICE_VERIFIED`).

## 3. External Gates & PR Governance

- **Remaining External Gates (`external-gates.md`)**: Physical Windows 11/WSL2 (`PLAT-02`), physical ARM64 runtime (`PLAT-04`), physical 2 GiB bare-metal/VM host, physical macOS/NAS, physical Legacy KVM migration (`OPS-07`), 60m/8h/24h endurance soak (`REL-04`), live paid LLM/Connectors/MCP (`EXT-LIVE-LLM`), GHCR production publish (`EXT-GHCR-PUB`), and post-merge PR `#168` integration (`INT-03`).
- **PR Governance**: Single cumulative Draft PR `#169` updated in place; 0 edits to PR `#168` or `.github/workflows/backend.yml`; 0 new DB migrations (Schema 62); 0 `force-push`; 0 auto-merges; 0 paid CI/APIs; 0 unauthorized GHCR pushes.
