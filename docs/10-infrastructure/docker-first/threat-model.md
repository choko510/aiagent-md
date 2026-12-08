# Shared-Kernel Threat Model & Residual Risk Disclosure

- **Campaign**: `docker-first-selfhosting-20261209`
- **Governing ADR**: `ADR-043`

## 1. Explicit Non-Equivalence Statement

**Docker container isolation is NOT equivalent to independent KVM/QEMU guest-kernel isolation (`ADR-018`).**

In Docker-first mode, the Trusted Control Plane (`api`, `runtime`, `model-gateway`, `tool-gateway`, `sentinel`, `postgres`) and the Untrusted Execution Cell (`cell`) share the same Linux kernel (either the Linux host kernel or the WSL2 Linux VM kernel). A zero-day Linux kernel privilege-escalation vulnerability exploited by malicious AI-generated code or a compromised Chromium renderer inside `cell` could compromise the shared kernel and reach host memory or control-plane secrets.

## 2. Intended Trust Model

`aiagent-md` in Docker-first mode is designed for **trusted small-group self-hosting** (developer, family, friends). Trusting the human operators does **not** mean trusting:
- AI-generated code or shell commands
- External websites, redirects, or DNS responses
- Uploaded/fetched untrusted documents (PDF, Office, images)
- Third-party MCP servers, Skills, or external connectors
- Prompt injection payloads inside web pages, emails, or tool outputs

## 3. Defense-in-Depth Controls Preserved

| Threat | Control in Docker-first Production |
| --- | --- |
| Direct Internet / SSRF / metadata exfiltration from untrusted code | `cell` attached ONLY to `sandbox-rpc` (`internal: true`); per-execution `CLONE_NEWNET` inside `cell`; Linux host `deploy/nftables/docker-egress-host.nft` drops direct egress & `169.254.0.0/16` / `fd00:ec2::254`; Sentinel (`egress` network only) is sole egress authority. |
| Secret theft by untrusted code or compromised API | Per-service least-privilege `/run/secrets/*`. `cell` never mounts DB DSNs, LLM API keys, Sentinel permit keys, or user credential keys. `api` never mounts `sandbox_grant_key` or provider API keys. |
| Cross-task / cross-tenant file or process tampering | Per-execution Landlock ruleset, `CLONE_NEWPID`, non-root UID `10002`, `PR_SET_DUMPABLE=0`, symlink/path-traversal checks in `SandboxLifecycleManager`. |
| Container breakout via Docker API | Zero containers mount `/var/run/docker.sock`. Verified by `docker_attestation.py`. |
| Syscall attack surface on shared kernel | Control services run `cap_drop: [ALL]`, `no-new-privileges:true`, default seccomp, `read_only: true`. `cell` uses dedicated least-privilege `deploy/docker/seccomp-cell.json` (never `seccomp=unconfined` in production). |
| Replay / spoofing on internal TCP RPC | Per-caller >=32-byte HMAC-SHA256 (`aiagent_domain.rpcwire`), `NonceCache` replay protection, per-method caller ACL, connection/frame-size/timeout caps, non-public bind guard. |
| Resource exhaustion / fork bomb | Container `pids`, `memory`, `cpus` limits + per-execution `RLIMIT_CPU/AS/NPROC/NOFILE/FSIZE/CORE` + `SandboxLifecycleManager` concurrency backpressure. |

## 4. Residual Risks & When to Use Legacy KVM

1. **Shared Linux kernel zero-day**: Mitigated by seccomp, Landlock, cap_drop, and non-root execution, but not eliminated.
2. **WSL2 / Docker Desktop host-firewall gap**: `nftables` host rules apply to native Linux hosts; WSL2 / Docker Desktop relies on Docker `internal: true` networks + Sentinel + per-execution `CLONE_NEWNET`. Documented as `SUPPORTED_WITH_LIMITATIONS` where applicable.
3. **When Legacy KVM (`AIAGENT_DEPLOYMENT_MODE=kvm`) is required**: Multi-tenant untrusted third-party hosting, regulated environments requiring hardware virtualization boundaries, or adversarial code execution requiring separate guest kernels.
