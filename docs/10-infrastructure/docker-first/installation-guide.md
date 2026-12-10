# Installation Guide (Linux & WSL2)

- **Standard Runtime**: Docker Engine + Docker Compose v2 (no Python, JavaScript toolchain, Rust, or KVM host installation required)
- **Resource Profiles**: `core-2g` (2 GiB min), `standard-4g` (4 GiB recommended), `expanded-8g` (8 GiB+)

## 1. Prerequisites Check (Read-Only)

```bash
deploy/scripts/aiagent-ops platform-doctor --json
```

Verify overall status is `SUPPORTED` (or `SUPPORTED_WITH_LIMITATIONS` on WSL2). Never bypass `UNSUPPORTED` or `BLOCKED_BY_ENVIRONMENT` errors by weakening security settings.

## 2. Shortest Idempotent Installation

```bash
# Dry-run first (validates Compose & checks existing secrets without writing)
sh deploy/scripts/install.sh --profile standard-4g --dry-run

# Initialize secrets (idempotent — preserves existing secrets/DB) and start stack
sh deploy/scripts/install.sh --profile standard-4g
```

For a 2 GiB host:

```bash
sh deploy/scripts/install.sh --profile core-2g
```

## 3. Configure Real LLM Provider Key & Production Attestation

1. Write your LLM provider API key to the least-privilege secret file (never inline in Compose or shell history):
   ```bash
   sudo install -o 0 -g 10001 -m 0440 /dev/stdin deploy/compose/secrets/anthropic_api_key
   # paste key, press Ctrl-D
   ```
2. (Linux production host) Apply defense-in-depth host firewall rules:
   ```bash
   sudo nft -f deploy/nftables/docker-egress-host.nft
   ```
3. Run real-environment Docker isolation attestation:
   ```bash
   deploy/scripts/aiagent-ops docker-attest --project aiagent --out deploy/compose/isolation.json
   ```
4. Verify readiness:
   ```bash
   curl -sf http://127.0.0.1:8080/readyz
   ```

## 4. Operator Lifecycle Commands

```bash
deploy/scripts/aiagent-ops status --json
deploy/scripts/aiagent-ops restart --project aiagent
deploy/scripts/aiagent-ops logs --project aiagent --tail 100
deploy/scripts/aiagent-ops stop --project aiagent
deploy/scripts/aiagent-ops uninstall --project aiagent --dry-run   # protects PG data by default
```
