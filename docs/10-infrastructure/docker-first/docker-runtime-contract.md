# Docker Runtime & Attestation Contract

- **Schema Version**: `1.0` (Attestation), `62` (PostgreSQL DB Schema)
- **Default Mode**: `AIAGENT_DEPLOYMENT_MODE=docker`

## 1. Required Docker Attestation Fields (`AIAGENT_ISOLATION_ATTESTATION_FILE`)

In `AIAGENT_PROFILE=production` with `AIAGENT_DEPLOYMENT_MODE=docker`, `aiagent_core.config.require_isolation()` and `aiagent_core.docker_attestation.validate_docker_attestation()` fail closed unless the attestation JSON satisfies all of:

- `mode == "docker"`
- `verifier`: non-empty string (e.g., `aiagent-ops:docker-attest`)
- `verifiedAt`: valid UTC ISO-8601 timestamp
- `expiresAt`: valid UTC ISO-8601 timestamp strictly in the future (default TTL 24h)
- `containerDigests`: non-empty mapping of `{service: "<container_id_12>:<image_id_19>"}`
- `signature`: `hmac-sha256:<hex>` verified whenever `AIAGENT_ATTESTATION_HMAC_KEY_FILE` is configured
- All 15 boolean checks strictly `true`:
  1. `docker_non_root_services`
  2. `docker_cap_drop_all`
  3. `docker_no_new_privileges`
  4. `docker_read_only_rootfs`
  5. `docker_no_docker_socket`
  6. `docker_secret_separation`
  7. `docker_internal_networks`
  8. `egress_only_via_sentinel`
  9. `docker_direct_egress_blocked`
  10. `docker_rpc_authenticated`
  11. `docker_sandbox_limits_enforced`
  12. `docker_sandbox_workspace_isolated`
  13. `docker_seccomp_enforced`
  14. `docker_landlock_enforced`
  15. `docker_cgroup_enforced`

## 2. Authenticated Internal RPC Contract (`aiagent_core.rpc`)

- **Transport**: `tcp:<service>:<port>` on `internal: true` Docker networks (`rpc`, `sandbox-rpc`), `unix:<path>` (with `SO_PEERCRED`), or legacy `vsock:<cid>:<port>`.
- **Authentication**: Per-caller >=32-byte HMAC-SHA256 keys (`aiagent_domain.rpcwire`); Docker network attachment is NEVER treated as authentication.
- **Hardening Defaults**:
  - `max_connections = 64` (returns `OVERLOADED`)
  - `max_request_bytes = 4 MiB` (returns `FRAME_TOO_LARGE`)
  - `max_response_bytes = 16 MiB` (returns `RESPONSE_TOO_LARGE`)
  - `read_timeout_s = 10.0`
  - Non-public bind guard refuses binding RPC servers to public routable IPs.
