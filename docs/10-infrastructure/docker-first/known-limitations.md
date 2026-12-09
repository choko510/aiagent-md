# Known Limitations & Non-Goals

- **Campaign**: `docker-first-selfhosting-20261209` (R2 Final Remediation)

1. **Shared Linux Kernel (Not Equivalent to KVM 2-VM Isolation)**:
   Docker-first containers share the host Linux kernel (or WSL2 Linux VM kernel). A kernel zero-day inside `cell` could compromise the shared kernel. Users requiring hardware-virtualized separate kernels for untrusted multi-tenant workloads MUST use the Legacy KVM Isolation Profile (`AIAGENT_DEPLOYMENT_MODE=kvm` + `deploy/compose/compose.kvm-legacy.yaml`).
2. **Untrusted `cell` AppArmor & Minimal Capabilities for cgroup v2 / Namespace Isolation**:
   To enforce per-browser cgroup v2 (`memory.max`, `cpu.max`, `pids.max`, `cgroup.kill`) and per-task user/network/PID namespaces (`CLONE_NEWNET`, `CLONE_NEWPID`, `CLONE_NEWUSER`) inside `cell`, `compose.yaml` sets `cgroup: private`, `cap_add: [SETUID, SETGID, SYS_ADMIN, CHOWN, KILL]`, and `security_opt: ["seccomp=../docker/seccomp-cell.json", "apparmor=unconfined"]` (Ubuntu's `docker-default` AppArmor profile denies all `mount(2)`, which blocks `MS_REMOUNT` on private `/sys/fs/cgroup`). Compensating controls remain active and live-verified in R2: `seccomp-cell.json` restricts `mount(2)` strictly to `MS_REMOUNT` flags (`46` / `2097198`), `Seccomp: 2` + `EPERM` + child `CapEff == 0` are probed live, Landlock ABI 8 `restrict_self` is enforced on untrusted children, rootfs is `read_only: true`, `cell` is attached only to `sandbox-rpc` (`internal: true`), and `/run/secrets` holds only sandbox RPC/grant/preview keys.
3. **Non-Root Linux Host Secret Permissions Require POSIX ACL Support (`setfacl`)**:
   When `deploy/scripts/install.sh` / `gen-secrets.sh` runs as a non-root user on native Linux Docker, `gen-secrets.sh` keeps secret files owned by the operator (`0600`) and applies least-privilege POSIX ACLs (`u:0:r,u:10001:r,g:10001:r,o::---`) so containers can read mounted secrets without `sudo` or world-readable `0644`. Filesystems without POSIX ACL support require running `gen-secrets.sh` as root (`0440`, `0:10001`).
4. **Rootless Docker Unsupported for Production `cell`**:
   `aiagent_sandbox.supervisor` requires dropping each untrusted child to UID/GID `10002` (or unprivileged userns `65534`) with namespace and cgroup v2 delegation. Security constraints are NOT weakened to support Rootless Docker; `platform-doctor` reports Rootless Docker as `SUPPORTED_WITH_LIMITATIONS` / unsupported for production `cell`.
5. **WSL2 / Docker Desktop Host Firewall Gap**:
   Linux host `nftables` (`deploy/nftables/docker-egress-host.nft`) applies only to native Linux hosts. WSL2 and Docker Desktop rely on Docker `internal: true` networks, Sentinel egress proxy, and per-execution `CLONE_NEWNET`.
6. **Windows Native Containers Out of Scope**:
   Windows-native backend containers (without a Linux kernel) are explicitly unsupported.
7. **No Database Engine Replacement**:
   PostgreSQL 16 + `pgvector` remains mandatory (preserving RLS, transactional QueuePort, Lease/Fence/CAS, and schema 62). SQLite replacement is out of scope.
8. **Local Test Fixture vs. Live External LLM Provider in CI**:
   R1-04 (`20/20 PASS`) and R2-05 (`7/7 PASS`) verify real HTTPS TLS egress through Sentinel and production auth using local fixtures (`liveExternalProviderVerified: false`). Live paid Anthropic/OpenAI/Connector/MCP calls remain an external operator gate (`EXT-LIVE-LLM`).
9. **Unmerged Rust/Mobile PR (`#168`) Overlap**:
   PR `#168` (`34eb182`) overlaps PR `#169` (`731b594`) on 8 files (`.gitignore`, `deploy/compose/compose.dev.yaml`, `ops.py`, `commands.py`, `control.py`, `app.py`, `model_gateway.py`, `worker.py`), causing 4 deterministic Git merge conflicts and 4 clean auto-merges in temporary worktree tests (`88/88` docker-first pytest PASS). Final post-merge integration is parked until `#168` merges into `main`.

> **Final Hotfix Status (`731b594`, 2026-12-09)**: All 8 External Gates (`EXT-WIN11`, `EXT-ARM64`, `EXT-2GB`, `EXT-NAS-MAC`, `EXT-KVM`, `EXT-LIVE-LLM`, `EXT-GHCR-PUB`, `EXT-SOAK-LONG`) remain honestly classified as `BLOCKED_EXTERNAL` (`PHYSICAL_DEVICE_VERIFIED: 0`, `liveExternalProviderVerified: false`).
