# Known Limitations & Non-Goals

- **Campaign**: `docker-first-selfhosting-20261209` (R1 Remediation)

1. **Shared Linux Kernel (Not Equivalent to KVM 2-VM Isolation)**:
   Docker-first containers share the host Linux kernel (or WSL2 Linux VM kernel). A kernel zero-day inside `cell` could compromise the shared kernel. Users requiring hardware-virtualized separate kernels for untrusted multi-tenant workloads MUST use the Legacy KVM Isolation Profile (`AIAGENT_DEPLOYMENT_MODE=kvm` + `deploy/compose/compose.kvm-legacy.yaml`).
2. **Untrusted `cell` AppArmor & Minimal Capabilities for cgroup v2 / Namespace Isolation**:
   To enforce per-browser cgroup v2 (`memory.max`, `cpu.max`, `pids.max`, `cgroup.kill`) and per-task user/network/PID namespaces (`CLONE_NEWNET`, `CLONE_NEWPID`, `CLONE_NEWUSER`) inside `cell`, `compose.yaml` sets `cgroup: private`, `cap_add: [SETUID, SETGID, SYS_ADMIN, CHOWN, KILL]`, and `security_opt: ["seccomp=../docker/seccomp-cell.json", "apparmor=unconfined"]` (Ubuntu's `docker-default` AppArmor profile denies all `mount(2)`, which blocks `MS_REMOUNT` on private `/sys/fs/cgroup`). Compensating controls remain active: `seccomp-cell.json` restricts `mount(2)` strictly to `MS_REMOUNT` flags (`46` / `2097198`), rootfs is `read_only: true`, `cell` is attached only to `sandbox-rpc` (`internal: true`), and `/run/secrets` holds only sandbox RPC/grant/preview keys.
3. **Rootless Docker Unsupported for Production `cell`**:
   `aiagent_sandbox.supervisor` requires dropping each untrusted child to UID/GID `10002` (or unprivileged userns `65534`) with namespace and cgroup v2 delegation. Security constraints are NOT weakened to support Rootless Docker; `platform-doctor` reports Rootless Docker as `SUPPORTED_WITH_LIMITATIONS` / unsupported for production `cell`.
4. **WSL2 / Docker Desktop Host Firewall Gap**:
   Linux host `nftables` (`deploy/nftables/docker-egress-host.nft`) applies only to native Linux hosts. WSL2 and Docker Desktop rely on Docker `internal: true` networks, Sentinel egress proxy, and per-execution `CLONE_NEWNET`.
5. **Windows Native Containers Out of Scope**:
   Windows-native backend containers (without a Linux kernel) are explicitly unsupported.
6. **No Database Engine Replacement**:
   PostgreSQL 16 + `pgvector` remains mandatory (preserving RLS, transactional QueuePort, Lease/Fence/CAS, and schema 62). SQLite replacement is out of scope.
7. **Local Test Fixture vs. Live External LLM Provider in CI**:
   R1-04 Production Compose E2E (`20/20 PASS`) verifies real HTTPS TLS egress through Sentinel using a local fixture (`providerMode: local_test_fixture_via_sentinel`, `liveExternalProviderVerified: false`). Live paid Anthropic/OpenAI/Connector/MCP calls remain an external operator gate (`EXT-LIVE-LLM`).
8. **Unmerged Rust/Mobile PR (`#168`)**:
   Final integration testing with PR `#168` (`integration/rust-mobile-r5-final`) is parked until `#168` merges into `main`, preserving zero file conflicts.
