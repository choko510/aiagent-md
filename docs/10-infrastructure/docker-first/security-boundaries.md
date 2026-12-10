# D2 Security Boundaries, Container Hardening & Sandbox Lifecycle

- **Campaign**: `docker-first-selfhosting-20261209`

## 1. Container Security Posture

| Service | Trust Tier | User | Rootfs | Capabilities | Seccomp | Networks |
| --- | --- | --- | --- | --- | --- | --- |
| `postgres` | Trusted DB | `postgres` (999) | Named volume | Default minimal | Docker default | `db` (`internal: true`) |
| `api` | Trusted Control | `10001:10001` | `read_only: true` | `cap_drop: [ALL]` | Docker default + `no-new-privileges` | `db`, `web`, `rpc` |
| `edge` | Credential-free Edge | `10001:10001` | `read_only: true` | `cap_drop: [ALL]` | Docker default + `no-new-privileges` | `web`, `edge` (`127.0.0.1:8080`) |
| `relay` | Trusted Control | `10001:10001` | `read_only: true` | `cap_drop: [ALL]` | Docker default + `no-new-privileges` | `db` |
| `runtime` | Trusted Control | `10001:10001` | `read_only: true` | `cap_drop: [ALL]` | Docker default + `no-new-privileges` | `db`, `rpc` |
| `model-gateway` | Trusted Control | `10001:10001` | `read_only: true` | `cap_drop: [ALL]` | Docker default + `no-new-privileges` | `db`, `rpc` |
| `tool-gateway` | Trusted Control | `10001:10001` | `read_only: true` | `cap_drop: [ALL]` | Docker default + `no-new-privileges` | `db`, `rpc`, `sandbox-rpc` |
| `sentinel` | Trusted Egress | `10001:10001` | `read_only: true` | `cap_drop: [ALL]` | Docker default + `no-new-privileges` | `db`, `rpc`, `egress` |
| `cell` | **Untrusted Execution** | Supervisor drops to `10002:10002` | `read_only: true` + `tmpfs` | `cap_drop: [ALL]`, `cap_add: [SETUID, SETGID, SYS_ADMIN, CHOWN, KILL]` | `deploy/docker/seccomp-cell.json` | `sandbox-rpc` (`internal: true`) |

### Capability Audit for `cell`

`cell` retains only 5 capabilities solely for the trusted `aiagent_sandbox.supervisor` bootstrap process, which immediately drops to UID/GID `10002` with zero capabilities, `PR_SET_NO_NEW_PRIVS`, Landlock filesystem confinement, and `RLIMIT_*` before executing any untrusted child:
- `SETUID` / `SETGID` / `CHOWN`: Drop child process to dedicated unprivileged `10002:10002` and own per-task workspace.
- `SYS_ADMIN`: Create per-task isolated `CLONE_NEWNET` / `CLONE_NEWPID` / `CLONE_NEWUSER` namespaces.
- `KILL`: Reliably terminate entire child process trees (`os.killpg(SIGKILL)`) on timeout, cancellation, or grant revocation.
- **Explicitly Forbidden**: `privileged: true`, `docker.sock` mount, host root/etc mounts, host PID/IPC/network namespaces, DB DSNs, LLM API keys, Sentinel permit keys.

## 2. Network Segmentation (6 Logical Zones)

1. `edge` — External loopback (`127.0.0.1:8080`) into credential-free `edge` TCP forwarder only.
2. `web` (`internal: true`) — `edge` ↔ `api`.
3. `db` (`internal: true`, bridge `br-aiagent-db`) — Trusted control services ↔ `postgres`.
4. `rpc` (`internal: true`, bridge `br-aiagent-rpc`) — Authenticated internal HMAC-SHA256 RPC between control services.
5. `sandbox-rpc` (`internal: true`, bridge `br-aiagent-sbx`) — Dedicated authenticated RPC between `tool-gateway` and `cell` (isolates `cell` even from `api`, `runtime`, `model-gateway`, and `postgres`).
6. `egress` (bridge `br-aiagent-eg`) — **Only `sentinel`** attaches here. Combined with `deploy/nftables/docker-egress-host.nft` on Linux hosts.

## 3. Sandbox Lifecycle (`aiagent_sandbox.docker_lifecycle`)

- **Bounded Admission**: `SandboxLifecycleManager` enforces `max_concurrency` (`SANDBOX_BUSY` fail-closed backpressure).
- **Workspace Isolation**: Per-`(tenant_id, task_id)` directory under `/var/lib/aiagent/cells`, rejecting `..`, `/`, leading `.`, and symlink escapes.
- **Cleanup & Crash Recovery**: Per-execution `.tmp` cleanup on release, `cleanup_orphan_workspaces()` reaps idle workspaces past TTL without touching active executions, and `supervisor.py` persists consumed grant IDs to prevent replay across restarts.
