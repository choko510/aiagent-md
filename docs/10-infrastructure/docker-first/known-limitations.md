# Known Limitations & Non-Goals

- **Campaign**: `docker-first-selfhosting-20261209`

1. **Shared Linux Kernel (Not Equivalent to KVM 2-VM Isolation)**:
   Docker-first containers share the host Linux kernel (or WSL2 Linux VM kernel). A kernel zero-day inside `cell` could compromise the shared kernel. Users requiring hardware-virtualized separate kernels for untrusted multi-tenant workloads MUST use the Legacy KVM Isolation Profile (`AIAGENT_DEPLOYMENT_MODE=kvm` + `deploy/compose/compose.kvm-legacy.yaml`).
2. **Rootless Docker Unsupported for Production `cell`**:
   `aiagent_sandbox.supervisor` requires dropping each untrusted child to UID/GID `10002` with `CLONE_NEWNET`/`CLONE_NEWPID`/`CLONE_NEWUSER` namespaces and Landlock. Security constraints are NOT weakened to support Rootless Docker; `platform-doctor` reports Rootless Docker as `SUPPORTED_WITH_LIMITATIONS` / unsupported for production `cell`.
3. **WSL2 / Docker Desktop Host Firewall Gap**:
   Linux host `nftables` (`deploy/nftables/docker-egress-host.nft`) applies only to native Linux hosts. WSL2 and Docker Desktop rely on Docker `internal: true` networks, Sentinel egress proxy, and per-execution `CLONE_NEWNET`.
4. **Windows Native Containers Out of Scope**:
   Windows-native backend containers (without a Linux kernel) are explicitly unsupported.
5. **No Database Engine Replacement**:
   PostgreSQL 16 + `pgvector` remains mandatory (preserving RLS, transactional QueuePort, Lease/Fence/CAS, and schema 62). SQLite replacement is out of scope.
6. **Unmerged UI / Rust PRs (`#166`, `#168`)**:
   UI onboarding screens and Rust web-asset serving changes are parked until `#166` / `#168` merge into `main`, preserving zero file conflicts.
