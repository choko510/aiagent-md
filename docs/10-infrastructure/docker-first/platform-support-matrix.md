# D4 + R2 Platform Support Matrix

- **Campaign**: `docker-first-selfhosting-20261209` (R2 Final Remediation)
- **Verified `CODE_HEAD`**: `3e66f841c0143cbff5320dafedf7e0849100f492` (Run `48248765580`)
- **Policy**: Build success is NEVER treated as runtime verification; Linux verification is NEVER treated as Windows/ARM64 verification. Statuses reflect strictly executed evidence.

| Platform / Target | Build Status | Runtime Status | Isolation Verification | E2E Status | Classification | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| **Ubuntu LTS x86_64** | Verified (`docker-first-ci.yml`, 7 images) | Verified (PG16 + 9/10 production containers) | Verified (Landlock ABI 8 `restrict_self`, Cross-task/symlink/hardlink denial, cgroup v2 `cpu_ok`, `Seccomp: 2` + `CapEff == 0`, live HMAC RPC) | Verified (R1-04 20/20 PASS + R2-05 non-root UID `1001` `install.sh` 7/7 PASS + R2-06 mixed-workload 3/3 profiles) | `SUPPORTED` | Primary reference self-hosting platform |
| **Debian x86_64** | Verified (Debian bookworm/trixie container base) | Compatible (Ubuntu/Debian Docker Engine) | Verified in container base (cgroup v2 + Landlock + seccomp) | External Gate (bare-metal Debian host) | `SUPPORTED` (Docker Engine parity) | Requires POSIX ACL (`setfacl`) for non-root `gen-secrets.sh` |
| **Linux ARM64 (`linux/arm64`)** | Verified via Buildx QEMU in CI (Run `48248765580`) | `BLOCKED_EXTERNAL` (no physical ARM64 host) | `BLOCKED_EXTERNAL` | `BLOCKED_EXTERNAL` | `NOT_VERIFIED` (build verified; runtime External Gate) | Never claim ARM64 runtime pass from QEMU build alone |
| **Windows 11 + WSL2** | `BLOCKED_EXTERNAL` | `BLOCKED_EXTERNAL` | `SUPPORTED_WITH_LIMITATIONS` (no native host `nftables`) | `BLOCKED_EXTERNAL` | `SUPPORTED_WITH_LIMITATIONS` (External Gate) | Hardened `deploy/scripts/install.ps1` delivered; requires physical Windows 11 verification |
| **Windows + Docker Desktop Linux Containers** | `BLOCKED_EXTERNAL` | `BLOCKED_EXTERNAL` | `SUPPORTED_WITH_LIMITATIONS` | `BLOCKED_EXTERNAL` | `SUPPORTED_WITH_LIMITATIONS` (External Gate) | Linux Container Mode enforced by `install.ps1` |
| **macOS + Docker Linux VM** | `BLOCKED_EXTERNAL` | `BLOCKED_EXTERNAL` | `SUPPORTED_WITH_LIMITATIONS` | `BLOCKED_EXTERNAL` | `NOT_VERIFIED` (evaluation) | Evaluation-only; Linux recommended for production |
| **NAS Docker (Synology/QNAP/TrueNAS)** | `BLOCKED_EXTERNAL` | `BLOCKED_EXTERNAL` | `SUPPORTED_WITH_LIMITATIONS` (varies by kernel LSM) | `BLOCKED_EXTERNAL` | `NOT_VERIFIED` (evaluation) | Run `aiagent-ops platform-doctor` first |
| **Rootless Docker** | N/A | `UNSUPPORTED` for production `cell` | Fails `cell` UID drop / `CLONE_NEWNET` capability requirements | N/A | `UNSUPPORTED` (production cell) | Security boundaries are NOT weakened to accommodate Rootless Docker |
| **Windows Native Backend (no Linux containers)** | N/A | `UNSUPPORTED` | Lacks Linux namespaces/Landlock/seccomp | N/A | `UNSUPPORTED` | Explicitly out of scope (Section 9) |
