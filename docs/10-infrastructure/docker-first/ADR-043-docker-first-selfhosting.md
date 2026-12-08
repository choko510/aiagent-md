# ADR-043: Docker-first Lightweight Self-hosting Standard Deployment

- **Date**: `2026-12-09`
- **Status**: `PROPOSED` (implemented in `integration/docker-first-selfhosting`, PR #169)
- **Supersedes (as Default Standard Deployment)**: `ADR-018` (two-VM KVM/QEMU baseline in `docs/00-foundation/architecture-decisions.md`). **ADR-018 is preserved intact in history** and retained as the **Legacy Isolation Profile** (`AIAGENT_DEPLOYMENT_MODE=kvm`, `deploy/compose/compose.kvm-legacy.yaml`, `deploy/kvm/*`).
- **Note on Muse Spec Provenance**: Stored under `docs/10-infrastructure/docker-first/` to preserve the frozen 88-module Muse spec provenance manifest (`audit/muse/validate_spec_migration.py`).

## Context

`aiagent-md` targets trusted small-group self-hosters (developer, family, friends) on standard Linux servers, mini-PCs, NAS devices, and Windows 11 + WSL2 / Docker Desktop. Requiring KVM/QEMU/libvirt/`AF_VSOCK`/2-VM provisioning as the mandatory default blocks non-KVM hardware, Windows/WSL2, and low-RAM hosts while adding 2+ GiB of hypervisor overhead.

## Decision

1. **Docker Compose is the formal standard production runtime** (`AIAGENT_DEPLOYMENT_MODE=docker`). `/dev/kvm`, QEMU, libvirt, dedicated Trusted Control VM, dedicated Untrusted Execution VM, and `AF_VSOCK` are no longer required for standard production deployment.
2. **Zero weakening of security authority invariants**: Sentinel remains final authority for external egress (`ADR-019`), Credential Broker remains external to untrusted cells (`ADR-020`), Tool Gateway enforces approvals/idempotency/fencing, and PostgreSQL RLS + encrypted artifacts + memory tombstones remain mandatory.
3. **Real-environment HMAC-signed Docker Isolation Attestation**: `aiagent_core.docker_attestation` inspects live containers, networks, capabilities, read-only rootfs, secret separation, seccomp/Landlock/cgroup posture, and runs live direct-egress probes, signing the attestation with HMAC-SHA256 bound to container digests and TTL. Production services fail closed if the attestation or HMAC key is missing, incomplete, tampered, or expired, and NEVER downgrade to legacy KVM attestation when `AIAGENT_DEPLOYMENT_MODE=docker`.
4. **Authenticated internal RPC over isolated Docker networks** (`rpc` and `sandbox-rpc`, both `internal: true`) replaces `AF_VSOCK` in Docker mode, retaining per-caller >=32-byte HMAC-SHA256 keys, `NonceCache` replay protection, caller ACLs, connection limits, and request/response size caps.
5. **Explicit Shared-Kernel Threat Model Disclosure**: Docker containers share the host Linux kernel (or WSL2 Linux VM kernel) and are explicitly **NOT** equivalent to independent KVM guest-kernel isolation (`ADR-018`). See `threat-model.md`.
