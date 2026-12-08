# D4 Platform Support Matrix

- **Campaign**: `docker-first-selfhosting-20261209`
- **Policy**: Build success is NEVER treated as runtime verification; Linux verification is NEVER treated as Windows/ARM64 verification. Statuses reflect strictly executed evidence.

| Platform / Target | Build Status | Runtime Status | Isolation Verification | E2E Status | Classification | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| **Ubuntu LTS x86_64** | Verified (`docker-first-ci.yml`) | Verified (CI + local PG15) | Verified (Docker Compose + seccomp + netns + Landlock) | Verified (CI Compose E2E) | `SUPPORTED` | Primary reference self-hosting platform |
| **Debian x86_64** | Verified (Debian bookworm/trixie base) | Verified (local PG15 + Python 3.13) | Verified (cgroup v2 + Landlock + seccomp) | External Gate (bare-metal Docker) | `SUPPORTED` (candidate -> verified via CI) | Compatible with Ubuntu LTS Docker Engine |
| **Linux ARM64 (`linux/arm64`)** | Verified via Buildx QEMU in CI | `BLOCKED_EXTERNAL` (no physical ARM64 host) | `BLOCKED_EXTERNAL` | `BLOCKED_EXTERNAL` | `NOT_VERIFIED` (build verified; runtime External Gate) | Never claim ARM64 runtime pass from QEMU build alone |
| **Windows 11 + WSL2** | `BLOCKED_EXTERNAL` | `BLOCKED_EXTERNAL` | `SUPPORTED_WITH_LIMITATIONS` (no native host `nftables`) | `BLOCKED_EXTERNAL` | `SUPPORTED_WITH_LIMITATIONS` (External Gate) | Tooling delivered (`deploy/scripts/install.ps1`); requires physical Windows 11 verification |
| **Windows + Docker Desktop Linux Containers** | `BLOCKED_EXTERNAL` | `BLOCKED_EXTERNAL` | `SUPPORTED_WITH_LIMITATIONS` | `BLOCKED_EXTERNAL` | `SUPPORTED_WITH_LIMITATIONS` (External Gate) | Linux Container Mode enforced by `install.ps1` |
| **macOS + Docker Linux VM** | `BLOCKED_EXTERNAL` | `BLOCKED_EXTERNAL` | `SUPPORTED_WITH_LIMITATIONS` | `BLOCKED_EXTERNAL` | `NOT_VERIFIED` (evaluation) | Evaluation-only; Linux recommended for production |
| **NAS Docker (Synology/QNAP/TrueNAS)** | `BLOCKED_EXTERNAL` | `BLOCKED_EXTERNAL` | `SUPPORTED_WITH_LIMITATIONS` (varies by kernel LSM) | `BLOCKED_EXTERNAL` | `NOT_VERIFIED` (evaluation) | Run `aiagent-ops platform-doctor` first |
| **Rootless Docker** | N/A | `UNSUPPORTED` for production `cell` | Fails `cell` UID drop / `CLONE_NEWNET` capability requirements | N/A | `UNSUPPORTED` (production cell) | Security boundaries are NOT weakened to accommodate Rootless Docker |
| **Windows Native Backend (no Linux containers)** | N/A | `UNSUPPORTED` | Lacks Linux namespaces/Landlock/seccomp | N/A | `UNSUPPORTED` | Explicitly out of scope (Section 9) |
