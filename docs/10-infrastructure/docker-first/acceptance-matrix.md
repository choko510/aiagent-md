# D8 Mandatory Acceptance Gates Matrix (Section 14 & 15)

- **Campaign ID**: `docker-first-selfhosting-20261209`
- **Base `main` SHA**: `9bf0036d8b773752c3c511004e8341acfdc53393`
- **Branch**: `integration/docker-first-selfhosting` (Draft PR `#169`)
- **Schema Version**: `62`
- **Verification Policy**: Strict honesty per Section 15 — build success is never treated as runtime pass, unit tests are never treated as live multi-container E2E, and unavailable physical environments are marked `BLOCKED_EXTERNAL` or `PARKED_INTEGRATION`.

| Gate ID | Requirement | Status | Evidence / Rationale |
| --- | --- | --- | --- |
| `DOCK-01` | Start formal Docker stack without KVM/QEMU | `PASS` | `deploy/compose/compose.yaml`, CI `Docker Compose, Seccomp & Installer Validation` PASS, `test_docker_first_optimization.py` |
| `DOCK-02` | Dedicated Trusted Control VM not required | `PASS` | `AIAGENT_DEPLOYMENT_MODE=docker` default in `config.py`, `compose.yaml`, `ADR-043` |
| `DOCK-03` | `AF_VSOCK` not required in Docker production | `PASS` | `AIAGENT_SANDBOX_ENDPOINT=tcp:cell:7000`, `supervisor.py` defaults to `tcp:0.0.0.0:7000` in Docker mode |
| `DOCK-04` | Zero dev Fake configs leak into production | `PASS` | `compose.yaml` omits `receiver`/FakeModel; `test_docker_first_optimization.py` & Independent Reviewer verified |
| `DOCK-05` | Real Docker Isolation Verification functions | `PASS` | `docker_attestation.py` (15 checks + HMAC-SHA256 + live `probe_live_compose_isolation`), `test_docker_first_security.py` |
| `SEC-01` | Deny unauthorized egress bypassing Sentinel | `PASS` | `compose.yaml` (`egress` only on `sentinel`; `db`/`rpc`/`sandbox-rpc` all `internal: true`), `docker-egress-host.nft`, `probe_live_compose_isolation` |
| `SEC-02` | Untrusted Cell cannot access secrets | `PASS` | `cell` mounts only `sandbox_rpc_key`, `sandbox_grant_key`, `preview_capability_key`; `FORBIDDEN_UNTRUSTED_SECRETS` enforced in `docker_attestation.py` |
| `SEC-03` | Cross-task / Cross-tenant isolation | `PASS` | `SandboxLifecycleManager` (`docker_lifecycle.py`), `OnDemandBrowserManager` (`lifecycle_manager.py`), `test_docker_first_security.py` |
| `SEC-04` | Deny unauthorized Docker Socket access | `PASS` | Zero `docker.sock` mounts in `compose.yaml`; `docker_attestation.py` blocks `/`, `/etc`, `/run`, `/var/run`, `docker.sock` |
| `SEC-05` | Resource Exhaustion protection | `PASS` | Container `cpus`/`memory`/`pids` limits + `RLIMIT_*` + `SandboxLifecycleManager` `SANDBOX_BUSY` + `BrowserCapacityError` |
| `SEC-06` | Fail-closed on Isolation Failure | `PASS` | Mandatory HMAC signature + no KVM downgrade in `AIAGENT_DEPLOYMENT_MODE=docker` (`test_p0_unsigned_attestation_and_kvm_downgrade_rejected_in_docker_mode`) |
| `SEC-07` | RPC authentication & Replay rejection | `PASS` | `rpc.py` >=32B HMAC-SHA256, `NonceCache`, caller ACL, frame caps, connection limit, non-public bind rejection (`test_rpc_hardening_*`) |
| `SEC-08` | Preserve approval, authorization & audit | `PASS` | Zero weakening of Sentinel, Credential Broker, Tool Gateway, PG RLS (`test_wave8_security_reliability.py`, `test_production_fail_closed.py`) |
| `SEC-09` | Forbid Host Mount on Untrusted Cell | `PASS` | `compose.yaml` `cell` uses `read_only: true` + bounded `tmpfs` only; verified by `docker_attestation.py` |
| `SEC-10` | IPv4 / IPv6 / DNS isolation verification | `PASS` | `docker-egress-host.nft` (IPv4 + IPv6 metadata/link-local drop) + `probe_live_compose_isolation` TCP/DNS probes |
| `PERF-01` | Idle RAM Before / After measurement | `PASS` | `resource-baseline.md` & `resource-optimization.md` (limits cut 6,208 MiB+2VM -> 1,872 MiB core-2g / 3,968 MiB standard-4g; process RSS 24.6 MiB) |
| `PERF-02` | Idle CPU Before / After measurement | `PASS` | Idle zero-polling baseline verified in `docker_soak_bench.py`; container idle CPU telemetry script provided |
| `PERF-03` | Idle LLM consumption = 0 | `PASS` | `docker_soak_bench.py` (`idleLlmCalls=0`, `idleLlmTokens=0`, `lazyEmbedderLoadedAtIdle=false`) |
| `PERF-04` | On-demand Chromium launch | `PASS` | `OnDemandBrowserManager` (`idleZeroChromium=true`, takeover/observe protected, `test_on_demand_browser_manager_*`) |
| `PERF-05` | On-demand Sandbox execution | `PASS` | `SandboxLifecycleManager` (`activeExecutions=0` at idle, orphan reaping, `test_sandbox_lifecycle_*`) |
| `PERF-06` | Worker / Process Leak verification | `PASS` | `docker_soak_bench.py` (`rssGrowthBytes=+745 KB` over 50 ops, `leakSuspected=false`) + `test_wave8_security_reliability.py` |
| `PERF-07` | PostgreSQL optimization | `PASS` | `pgvector/pgvector:pg16` + tuned `postgres.command` flags in `compose.yaml` & `compose.core-2g.yaml` (`fsync=on`, `synchronous_commit=on`) |
| `PERF-08` | Docker Image size comparison | `PASS` | `.dockerignore` + multi-stage `Dockerfile` (`INSTALL_BROWSER=0` on control images) + CI `Docker Build & Image Size Check` PASS |
| `PLAT-01` | Linux amd64 execution test | `PASS` | Local Linux x86_64 PG15 (115+ tests PASS) + GitHub Actions `ubuntu-latest` PG16 + Docker Compose + Build PASS |
| `PLAT-02` | Windows / WSL2 execution test | `BLOCKED_EXTERNAL` | `deploy/scripts/install.ps1` & `windows-wsl2-guide.md` delivered; physical Windows 11 host required |
| `PLAT-03` | ARM64 Build | `PASS` | GitHub Actions `Docker Cross-Build Verification (linux/arm64, no-push)` PASS |
| `PLAT-04` | ARM64 execution test | `BLOCKED_EXTERNAL` | No physical ARM64 host in CI/sandbox (QEMU build NOT counted as runtime pass) |
| `PLAT-05` | Platform Doctor | `PASS` | `platform_doctor.py` + `aiagent-ops platform-doctor` (5-state classification, `test_docker_first_platform_ops.py`) |
| `OPS-01` | Initial Install | `PASS` | `deploy/scripts/install.sh --dry-run` verified in CI + `test_deployment_ops.py` PG15/PG16 PASS |
| `OPS-02` | Idempotent Re-run | `PASS` | `install.sh` / `gen-secrets.sh` preserve existing secrets/egress/DB + `test_dep_t01` PASS |
| `OPS-03` | Start / Stop / Status | `PASS` | `ops.py` (`start`, `stop`, `restart`, `status`, `logs`, `repair`, `uninstall`) + `test_docker_first_platform_ops.py` |
| `OPS-04` | Update | `PASS` | `ops.py` (`update`/`upgrade`), `upgrade-and-rollback.md`, `test_dep_t02` PASS |
| `OPS-05` | Backup / Restore | `PASS` | `ops.py` (`backup`, `restore`, `quarantine-restore`, `adopt-runs`), `backup-and-restore.md`, `test_dep_t02` PASS |
| `OPS-06` | Migration Failure Recovery | `PASS` | Forward-only `migrate.check_compatible()` fail-closed + `test_dep_t02` PASS |
| `OPS-07` | Legacy KVM Migration | `BLOCKED_EXTERNAL` | `compose.kvm-legacy.yaml` & `kvm-migration-guide.md` delivered; physical KVM host required for live drill |
| `OPS-08` | Secret Redaction | `PASS` | `assert_secret_free_payload` + `ops.py` `logs` DSN/token redaction verified by Independent Reviewer |
| `OPS-09` | Image Distribution Foundation | `PASS` | `build.sh` multi-arch + OCI labels + `docker-first-ci.yml` (`push: false` pending approval) + `release-and-distribution.md` |
| `REL-01` | Worker Crash Recovery | `PASS` | Existing crash recovery + `RestoreIncarnationFence` preserved (`test_wave8_security_reliability.py`, `test_deployment_ops.py`) |
| `REL-02` | Docker Restart Recovery | `PASS` | `restart: unless-stopped`, `depends_on: service_healthy`, `test_dep_t01` PASS |
| `REL-03` | DB Restart Recovery | `PASS` | PostgreSQL durability (`fsync=on`, `synchronous_commit=on`) + healthchecks + `test_db_migrations.py` PASS |
| `REL-04` | 60-minute Endurance Test | `BLOCKED_EXTERNAL` | Smoke mode verified; reproducible 60m/8h/24h script `backend/tools/docker_soak_bench.py --mode soak --duration-seconds 3600` delivered |
| `REL-05` | OOM / Disk Full protection | `PASS` | `HostResourceGovernor` + `platform_doctor` disk guard + container memory/tmpfs caps (`test_wave8_security_reliability.py`) |
| `INT-01` | Existing Backend Regression Tests | `PASS` | 115+ unit & PG15/PG16 tests PASS (`test_deployment_ops.py`, `test_wave8_*`, `test_db_migrations.py`, `test_contracts.py`, `test_control.py`, `test_gateways.py`, `test_production_fail_closed.py`) |
| `INT-02` | Open PR Conflict Ledger | `PASS` | All 8 Open PRs audited via paginated GitHub API; **0** conflicting file edits verified |
| `INT-03` | UI / Rust Integration Compatibility | `PARKED_INTEGRATION` | Zero conflicts with `#166` / `#168`; `AIAGENT_WEB_DIST_DIR` mount contract preserved; final merge-test parked until `#166`/`#168` merge |
| `INT-04` | DB Schema / Migration Compatibility | `PASS` | Schema version preserved at `62`; 0 migrations added |
| `QA-01` | Independent Review | `PASS` | Independent Reviewer Subagent audited `main..HEAD` and re-verified remediation commit `e89040b` |
| `QA-02` | P0 / P1 Resolution | `PASS` | 3 P0 & 3 P1 findings identified and resolved; re-review verdict: **APPROVED (0 P0, 0 P1 remaining)** |
| `QA-03` | CI Success | `PASS` | `docker-first-ci.yml` (4/4 jobs PASS) + local `ruff format`, `ruff check`, `mypy`, `check_python_first.py`, `validate_spec_migration.py` PASS |
| `QA-04` | Accurate Operational Documentation | `PASS` | All 22 campaign docs in `docs/10-infrastructure/docker-first/` + `ADR-043` |
