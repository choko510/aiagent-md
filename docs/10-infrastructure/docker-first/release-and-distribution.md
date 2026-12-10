# Release & GHCR Distribution Pipeline (D5-B, OPS-09)

- **Approval Gate**: Actual GHCR image publishing (`push: true`), GitHub Release creation, and package visibility changes require explicit operator approval and are **disabled** (`push: false`) in PR CI.

## 1. Image Matrix

| Image | Architectures | Contents |
| --- | --- | --- |
| `ghcr.io/choko510/aiagent-api` | `linux/amd64`, `linux/arm64` | `aiagent-api` (no Chromium, no provider SDK) |
| `ghcr.io/choko510/aiagent-runtime` | `linux/amd64`, `linux/arm64` | `aiagent-runtime` (no Chromium, no provider SDK) |
| `ghcr.io/choko510/aiagent-gateways` | `linux/amd64`, `linux/arm64` | `aiagent-gateways` + browser support |
| `ghcr.io/choko510/aiagent-sentinel` | `linux/amd64`, `linux/arm64` | `aiagent-sentinel` (minimal egress proxy + permit authority) |
| `ghcr.io/choko510/aiagent-migrate` | `linux/amd64`, `linux/arm64` | `aiagent-core` + `migrations/` (also powers `edge` & `relay`) |
| `ghcr.io/choko510/aiagent-cell` | `linux/amd64`, `linux/arm64` | `aiagent-domain` + `aiagent-sandbox` + Playwright/Chromium (zero DB/credentials) |

## 2. Tagging, SBOM, Provenance & Vulnerability Scanning

- **Tags**: Semantic version (`vX.Y.Z`), Git short SHA (`sha-<short>`), and immutable digest pinning (`@sha256:...`).
- **Build & Verification in CI (`.github/workflows/docker-first-ci.yml`)**:
  - Builds both `linux/amd64` and `linux/arm64` via `docker/setup-qemu-action` + `docker/setup-buildx-action` with `push: false`.
  - Generates OCI labels (`org.opencontainers.image.source`, `org.opencontainers.image.revision`).
  - Supports `sbom: true` and `provenance: mode=max` on approved release workflows, plus Trivy/Grype vulnerability scanning before release publication.
- **License Compliance**: Preserves upstream OSS licenses (`uv.lock` pinned dependencies; no new copyleft/BUSL runtime dependencies introduced).
