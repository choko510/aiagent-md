# D1 Docker-first Architecture & Contract Migration

- **Verified SHA**: `integration/docker-first-selfhosting` (based on `9bf0036d8b773752c3c511004e8341acfdc53393`)
- **Supersedes (as Default)**: `ADR-018` via `ADR-043` (KVM 2-VM preserved as Legacy Isolation Profile)

## 1. Before / After Architecture

| Dimension | Legacy KVM 2-VM (`ADR-018`) | Docker-first Standard (`ADR-043`) |
| --- | --- | --- |
| Standard Runtime | Ubuntu Server + KVM/QEMU + libvirt + 2 VMs | Docker Engine + Docker Compose v2 (Linux / WSL2 / Docker Desktop Linux Containers) |
| Hardware Requirement | CPU `vmx`/`svm` + `/dev/kvm` | Any Linux x86_64/ARM64 or Windows 11 + WSL2 host |
| Control ↔ Sandbox Transport | `AF_VSOCK` (`vsock:3:7000`) | Authenticated HMAC-SHA256 RPC over dedicated `internal: true` `sandbox-rpc` Docker network (`tcp:cell:7000`) |
| Production Attestation | `/etc/aiagent/isolation.json` (4 KVM VM booleans) | Real-environment `aiagent-ops docker-attest` (`mode="docker"`, 15 verified checks + container digests + TTL + optional HMAC-SHA256 signature) |
| Security Authority | Sentinel + Credential Broker + Tool Gateway + PG RLS | **Unchanged** (zero weakening of authorization, approval, secret separation, or audit trail) |
| Legacy KVM Profile | Mandatory default | Retained via `AIAGENT_DEPLOYMENT_MODE=kvm` + `deploy/compose/compose.kvm-legacy.yaml` + `deploy/kvm/*` |

## 2. Deployment Profiles & Modes

Two orthogonal axes govern deployment:

1. **Security Profile (`AIAGENT_PROFILE`)**:
   - `production` (default): Fail-closed isolation attestation, `_FILE` secrets only, real LLM provider required, zero Fake providers/receivers, zero `seccomp=unconfined`.
   - `development`: Local development overlay (`compose.dev.yaml`), allows FakeModel/mock receiver for offline dev. Never promoted to production.
   - `test`: Automated test harness.
2. **Deployment Mode (`AIAGENT_DEPLOYMENT_MODE`)**:
   - `docker` (default): Docker-first standard production deployment (`compose.yaml`).
   - `kvm`: Legacy two-VM KVM/QEMU isolation profile (`compose.yaml` + `compose.kvm-legacy.yaml`).
3. **Resource Profile (`AIAGENT_RESOURCE_PROFILE`)**:
   - `core-2g` (plus legacy alias `development-core-2g`): 2 GiB host target — all features retained via concurrency/pool caps and on-demand workers.
   - `standard-4g` (plus legacy alias `development-4g`): 4 GiB recommended host target.
   - `expanded-8g` (plus legacy alias `standard-8g`): 8 GiB+ expanded concurrency target.

## 3. Trust Boundaries

```
[Host Reverse Proxy / localhost:8080]
        │ (edge network)
        ▼
      [edge] (credential-free TCP forwarder)
        │ (web: internal)
        ▼
      [api] ──(rpc: internal, HMAC-SHA256)──► [model-gateway] ──(rpc)──► [sentinel] ──(egress)──► Internet
        │                                                                      ▲
        │ (db: internal)                                                       │ (rpc)
        ▼                                                                      │
   [postgres + pgvector] ◄──(db)── [relay] & [runtime] ──(rpc)──► [tool-gateway]
                                                                       │ (sandbox-rpc: internal, HMAC-SHA256)
                                                                       ▼
                                                                     [cell] (Untrusted Execution: Landlock + seccomp + netns + PID ns + uid 10002)
```
