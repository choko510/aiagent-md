# ADR-046: Provider-Neutral Universal Edge & L7 Ingress Architecture

- **Status**: Accepted (R0 Audit Verified)
- **Date**: 2026-12-11
- **Context**: `aiagent-md` currently uses a 43-line L4 TCP forwarder (`aiagent_core.tcpforward`) on `edge:8080 -> api:8080`. It cannot demultiplex `/v1/device/connect` and `/v1/device/pair` (WSS) to `device-gateway` on the same canonical origin, cannot sanitize `X-Forwarded-*` headers, cannot disable proxy buffering for SSE per route, and cannot terminate TLS. Meanwhile, users deploy behind diverse ingress layers (Cloudflare Named Tunnel, Tailscale/Headscale, Caddy, Nginx, Traefik, WireGuard, frp, Pangolin, or direct LAN).

## Decision

1. **Provider-Neutral Connectivity Contract**:
   - `aiagent-md` speaks standard HTTP/1.1 + HTTP/2 + SSE + WebSocket on a single canonical origin (`AIAGENT_PUBLIC_ORIGIN`, e.g., `https://ai.example.com`).
   - All ingress providers (Cloudflare Named Tunnel, Tailscale, Caddy, Nginx, Traefik, WireGuard, frp, Pangolin) are treated strictly as transport layers; none may replace `aiagent-md` session/CSRF/Bearer authentication or Ed25519 device authentication.
   - Cloudflare Quick Tunnels (`trycloudflare.com`) are formally excluded because they do not support SSE and rotate hostnames.

2. **Minimal-Footprint L7 Universal Edge**:
   - Retain `aiagent_core.tcpforward` only for backward-compatible loopback/legacy setups when no L7 routing is needed, and introduce a lightweight L7 Universal Edge configuration using **Nginx (`nginx:alpine-slim`, ~6-12 MiB RSS)** as the default Docker L7 edge (fitting comfortably inside `core-2g`'s 48 MiB `edge` memory budget) alongside **Caddy (`caddy:2-alpine`, ~20-40 MiB RSS)** as the optional auto-TLS/ACME edge preset.
   - Both edge templates route:
     - `/v1/device/connect` and `/v1/device/pair` -> `device-gateway` (with WebSocket Upgrade, `Sec-WebSocket-Protocol` preservation, no buffering, 300s read timeout, and optional TLS re-encryption).
     - `/*` -> `api:8080` (with `proxy_buffering off` for SSE, `Host` preservation, and strict `X-Forwarded-*` overwriting so external clients cannot spoof forwarded headers).

3. **Explicit Trusted Proxy & Public Origin Enforcement in `api`**:
   - `api` validates `Host` against `AIAGENT_PUBLIC_ORIGIN` (plus loopback healthchecks) when configured.
   - `api` only honors `X-Forwarded-Proto` / `X-Forwarded-Host` / `X-Forwarded-For` when the direct TCP peer IP matches `AIAGENT_TRUSTED_PROXY_CIDRS` (defaulting to loopback + Docker `web` bridge, never `*` on public interfaces).
   - `/.well-known/aiagent-md` exposes minimal non-sensitive server discovery metadata (`protocolVersion`, `serverIdentity`, `canonicalOrigin`, `apiBase`, `authCapabilities`, `sseCapabilities`, `deviceGatewayCapabilities`, `clientCompatibility`).

## Consequences

- `core-2g` remains within its 2000 MiB total limit without adding heavy proxies or mandatory `cloudflared` containers.
- Existing `core-2g`, `standard-4g`, `expanded-8g`, and `kvm-legacy` profiles remain intact.
- Cloudflare outages or account removal never break LAN, VPN, or direct reverse proxy operation.
