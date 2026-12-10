# Docker-first Lightweight Self-hosting Campaign (D0–D8)

This directory is the canonical ledger, architecture specification, operational handbook, and verification record for migrating `aiagent-md` from a 2-VM KVM/QEMU baseline to a **Docker-first lightweight self-hosting architecture** while retaining **Legacy KVM** as a supported migration/isolation profile.

## Campaign Identity

- **Campaign ID**: `docker-first-selfhosting-20261209`
- **Base `main` SHA**: `9bf0036d8b773752c3c511004e8341acfdc53393` (PR #162 merged)
- **Branch**: `integration/docker-first-selfhosting`
- **Database Schema Version**: `62` (preserved; no new migrations introduced)
- **Target Audience**: Trusted small-group self-hosters (developer, family, friends) on Linux x86_64/ARM64 servers, mini-PCs, and Windows 11 + WSL2 / Docker Desktop Linux Containers.

## Document Index

| Document | Scope |
| --- | --- |
| `campaign.json` | Machine-readable campaign state, SHAs, waves, and gate ledger |
| `baseline-audit.md` | D0 dependency, Compose, security, and test baseline audit |
| `open-pr-conflict-ledger.md` | Live Open PR inventory, file-level & semantic conflict matrix |
| `file-ownership.md` | Wave-by-wave file ownership and protected-path boundaries |
| `architecture.md` | D1 Docker-first architecture, deployment profiles, and ADR-043 |
| `threat-model.md` | Shared-kernel threat model and residual risk disclosure |
| `security-boundaries.md` | D2 container hardening, network isolation, and sandbox lifecycle |
| `resource-baseline.md` | D0 measured resource footprint before optimization |
| `resource-optimization.md` | D3/D6 process, browser, sandbox, memory, PostgreSQL, and image optimizations |
| `docker-runtime-contract.md` | Production Docker Compose contract, attestation schema, and RPC security |
| `platform-support-matrix.md` | D4 verified vs. external-gated OS/architecture support matrix |
| `installation-guide.md` | D5 Linux quickstart and idempotent operator installation |
| `windows-wsl2-guide.md` | D4/D5 Windows 11 + WSL2 / Docker Desktop deployment guide |
| `upgrade-and-rollback.md` | D5 safe upgrades, digest verification, and forward-only schema recovery |
| `backup-and-restore.md` | D5 encrypted backup, quarantined restore, and incarnation fencing |
| `kvm-migration-guide.md` | D5 step-by-step migration from Legacy KVM 2-VM to Docker-first |
| `release-and-distribution.md` | D5 GHCR multi-arch build, SBOM, provenance, and verification pipeline |
| `acceptance-matrix.md` | D0–D8 mandatory acceptance gates (`DOCK-*`, `SEC-*`, `PERF-*`, `PLAT-*`, `OPS-*`, `REL-*`, `INT-*`, `QA-*`) |
| `external-gates.md` | Environment-dependent gates requiring physical/external hardware or approval |
| `known-limitations.md` | Explicit limitations, residual risks, and non-goals |
| `final-report.md` | D8 executive summary, before/after comparison, and final verdict |
