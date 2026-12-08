# D0 Baseline, Dependency & Conflict Audit

- **Verified SHA**: `9bf0036d8b773752c3c511004e8341acfdc53393`
- **Audit Date**: `2026-12-09T00:35:00+09:00`
- **Execution Environment**: Linux 6.12.105+ x86_64 (2 vCPU, 7.8 GiB RAM), Python 3.13.18 (`uv`), PostgreSQL 15.20 local, no local Docker daemon (GitHub Actions `ubuntu-latest` used for Docker/Compose/Buildx verification).

## 1. KVM / QEMU / vsock / Isolation Dependency Inventory (D0-A)

| Component / File | Dependency Type | Current Call Path & Failure Behavior | Docker-first Action |
| --- | --- | --- | --- |
| `backend/packages/core/src/aiagent_core/config.py` | `REQUIRED_ATTESTATION` (`trusted_control_vm`, `untrusted_execution_vm_separate_kernel`, `egress_only_via_sentinel`, `no_docker_socket`), `isolation_attestation()`, `require_isolation()`, `_is_valid_isolation_attestation()`, `verify_mem0_production_preconditions()` | In `AIAGENT_PROFILE=production`, raises `ConfigError` if `/etc/aiagent/isolation.json` lacks the 4 KVM VM booleans. Mem0 production preconditions also require this attestation. | Support `AIAGENT_DEPLOYMENT_MODE` (`docker` default, `kvm` legacy) and Docker-native real-environment attestation (`mode="docker"` with container hardening, network isolation, no Docker socket, Sentinel egress, RPC auth, sandbox limits, and verifier timestamp/digest) while retaining full Legacy KVM attestation support (`mode="kvm"`). |
| `backend/packages/core/src/aiagent_core/ops.py` | `/dev/kvm`, `qemu-system-x86_64`, `virsh`, `isolation.json`, `environment_label()`, `doctor()`, `verify_production_preflight()` | `environment_label("production")` hardcodes `"two-VM KVM isolation required"`. `doctor()` checks `/dev/kvm` and CPU `vmx`/`svm` for production. `verify_production_preflight()` checks KVM attestation only. | Make Docker Production the standard mode; add comprehensive `Platform Doctor` (`SUPPORTED`, `SUPPORTED_WITH_LIMITATIONS`, `UNSUPPORTED`, `BLOCKED_BY_ENVIRONMENT`, `NOT_VERIFIED`); check KVM/libvirt only in Legacy KVM mode; add `docker-attest`, `restart`, `logs`, `repair`, `uninstall`, `update` alias. |
| `backend/packages/core/src/aiagent_core/recovery_observability.py` | `evaluate_production_preflight(kvm_attested=...)` | Requires `kvm_attested=True` in production. | Preserve backward-compatible `kvm_attested` parameter while supporting `isolation_attested` / `deployment_mode="docker"`. |
| `backend/packages/core/src/aiagent_core/rpc.py` | `AF_VSOCK` (`vsock:CID:PORT`) in `RpcClient._open()` | Connects over `AF_VSOCK` when `endpoint.kind == "vsock"`, or `unix:` / `tcp:` otherwise. Uses per-caller HMAC-SHA256 + `NonceCache` replay protection + per-method caller ACL. | Retain `vsock:` for Legacy KVM; harden `tcp:` / `unix:` for Docker Production with explicit connection limits, request/response size caps, timeouts, and fail-closed non-public bind/caller validation. |
| `backend/packages/sandbox/src/aiagent_sandbox/supervisor.py` | `AF_VSOCK` listen (`vsock:...`), Landlock, seccomp, cgroup v2, `unshare(CLONE_NEWUSER|CLONE_NEWNET|CLONE_NEWPID)`, `setuid`/`setgid`, `setrlimit` | Listens on `vsock:` in KVM or `tcp:`/`unix:` in Docker. Drops privileges to `10002`, enforces Landlock + RLIMITs + PID/netns + consumed grant persistence. | Make authenticated `tcp:` on dedicated internal `sandbox-rpc` network the first-class Docker Production transport, retain `vsock:` for Legacy KVM, enforce concurrent execution caps, idle/orphan cleanup, and explicit capability/seccomp audit. |
| `deploy/compose/compose.yaml` | `AIAGENT_SANDBOX_ENDPOINT: vsock:3:7000`, `/etc/aiagent/isolation.json:/run/aiagent/isolation.json:ro`, `deploy.replicas: 2`, `postgres:16` | Assumes it runs inside Trusted Control VM; omits `cell` container; defaults `runtime` to 2 replicas (2 GiB total limit). | Make `compose.yaml` a complete, standalone Docker-first Production stack including hardened `cell` service on isolated `sandbox-rpc` network, `pgvector/pgvector:pg16`, tuned PostgreSQL settings, and Docker attestation verification — with zero Fake providers or dev tokens. |
| `deploy/compose/compose.dev.yaml` | `seccomp=unconfined`, `apparmor=unconfined`, `CAP_SYS_ADMIN`, `FakeModel`, `mock_receiver`, `AIAGENT_PROFILE=development`, `AIAGENT_WEB_FETCH_ALLOW_PRIVATE` | Mixes dev-only fakes and unconfined security_opt for `tool-gateway` and `cell`. | Keep strictly development-only (`compose.dev.yaml`); never promote dev fakes/unconfined settings to production. Remove unnecessary `seccomp=unconfined` on `tool-gateway` in production. |
| `deploy/kvm/*` & `deploy/nftables/*` | KVM/QEMU XML, `provision.sh`, `verify-topology.sh`, `acceptance.py`, `vsock_probe.py`, nftables rules | Legacy 2-VM provisioning and attestation. | Preserve intact as Legacy Isolation Profile (no new KVM features). Add Docker host firewall / egress verification equivalents. |

## 2. Existing Docker Configuration Audit (D0-B)

Audited all 5 compose files (`compose.yaml`, `compose.dev.yaml`, `compose.core-2g.yaml`, `compose.dev-4g.yaml`, `compose.standard-8g.yaml`) and both Dockerfiles (`Dockerfile`, `Dockerfile.cell`):

- **Production Strengths Already Present**:
  - `read_only: true`, `user: "10001:10001"`, `cap_drop: [ALL]`, `security_opt: ["no-new-privileges:true"]`, `tmpfs` caps on all control services.
  - Per-service least-privilege secrets via `/run/secrets/*` (e.g., `api` never sees `sandbox_grant_key` or provider API keys).
  - Strict network segmentation (`db`, `rpc`, `web` all `internal: true`; only `sentinel` on `egress`; only credential-free `edge` on `edge`).
  - No service mounts `/var/run/docker.sock`.
- **Gaps Identified for Docker-first Production**:
  1. `compose.yaml` lacks the `cell` execution service (it assumed a separate KVM VM on `vsock:3:7000`).
  2. `compose.yaml` uses `postgres:16` instead of a pgvector-enabled PostgreSQL 16 image (`pgvector/pgvector:pg16`), and lacks low-RAM PostgreSQL tuning flags (`shared_buffers`, `work_mem`, `max_connections`, `checkpoint_completion_target`).
  3. `compose.dev.yaml` sets `seccomp=unconfined` and `apparmor=unconfined` on `tool-gateway` (unneeded for `tool-gateway`) and `cell` (needed only if unshare/userns is blocked by default seccomp; we provide a custom least-privilege seccomp profile for `cell`).
  4. `compose.core-2g.yaml` disables `AIAGENT_MEMORY_SEMANTIC_ENABLED=0`, `AIAGENT_BROWSER_LIVE_OBSERVE_ENABLED=0`, `AIAGENT_WATCH_AUTO_DISPATCH_ENABLED=0`, `AIAGENT_EVENT_INGESTION_AUTO_WORKER=0` — violating Section 1.2 ("軽量化は機能削減ではない") for production profiles. Production Core 2GB / Standard 4GB / Expanded 8GB+ overlays must keep features enabled and govern them via concurrency, pool caps, lazy init, and on-demand workers.
  5. `Dockerfile` installs Playwright + Chromium into every image that pulls `playwright` (including `api` or `all` if transitive), inflating disk size and build time. Separating browser/cell layers and adding `.dockerignore` cuts context and image bloat.
  6. `gen-secrets.sh` requires `sudo` on Linux and has no PowerShell / WSL2 equivalent or idempotent operator CLI wrapper.

## 3. Baseline Test Execution (D0-D)

Executed against `main` (`9bf0036d8b773752c3c511004e8341acfdc53393`) with local PostgreSQL 15.20 (`AIAGENT_TEST_PG_URL=postgresql://postgres@127.0.0.1:5432/postgres`):

- **Total tests collected**: `1,198`
- **Ruff lint (`core`, `sandbox`, `sentinel`)**: `PASS` (0 errors)
- **Baseline targeted verification**:
  - `tests/test_deployment_ops.py`: `PASS` (all tests passed with local PG15)
  - `tests/test_wave8_security_reliability.py`: `PASS`
  - `tests/test_db_migrations.py`: `PASS`
  - `tests/test_contracts.py`, `tests/test_control.py`, `tests/test_command_authority.py`: `PASS`
  - `tests/test_compose_isolation.py`: `SKIPPED` locally (`AIAGENT_COMPOSE_PROJECT` unset; no Docker daemon in sandbox VM — executed in GitHub Actions `docker-first-ci.yml`).
- **Baseline vs. New Failures**: Zero pre-existing failures in core/ops/migration/security suites when PostgreSQL is running and `PYTHONPATH` is clean.
