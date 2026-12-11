# Universal Connectivity Architecture

## 1. Current State (Pre-R1)

- **Single Loopback L4 Forwarder**: `deploy/compose/compose.yaml` exposes `${AIAGENT_BIND_HOST:-127.0.0.1}:${AIAGENT_PORT:-8080}:8080` via `edge` (`python -m aiagent_core.tcpforward 0.0.0.0:8080 api:8080`). `edge` holds zero secrets and sits on `[edge, web]`.
- **Internal Isolation**: `postgres`, `relay`, `runtime`, `model-gateway`, `tool-gateway`, `sentinel`, and `cell` sit on `internal: true` networks (`db`, `rpc`, `sandbox-rpc`). Only `sentinel` attaches to `egress`.
- **Missing Pieces**:
  - `edge` cannot route `/v1/device/*` WSS separately from `/` + `/v1/*` HTTP/SSE/WS, cannot terminate TLS, and cannot sanitize `X-Forwarded-*` headers.
  - `api` lacks Trusted Proxy / Public Origin / `Host` / `/.well-known/aiagent-md` discovery middleware.
  - `device-gateway` is not wired into Compose and is blocked by `DEVICE_PRODUCTION_DISABLED` and `DEVICE_MANAGEMENT_DISABLED_IN_PRODUCTION`.
  - Rust clients lack OS root CA trust, 30s SSE timeout fix, multi-server profiles, QR pairing, and mobile/desktop network-change recovery.

## 2. Target Universal Edge Architecture

```
Web / Windows / Android / iOS / Windows Device Agent
                    |
          HTTPS / SSE / WSS (Single Canonical Origin)
                    |
        User-Selected Ingress (Provider-Neutral)
   [Cloudflare Named Tunnel | Tailscale/Headscale | Caddy | Nginx | Traefik | WireGuard | frp | Pangolin | LAN]
                    |
         Universal Edge (L7 Reverse Proxy: Nginx/Caddy/Edge Contract)
           - Strips untrusted X-Forwarded-* / Forwarded
           - Validates Host against AIAGENT_PUBLIC_ORIGIN
           - Enforces request size & connection/rate limits
           - Non-buffering SSE (/stream, /events/stream)
           - WebSocket Upgrade + Subprotocol passthrough
                    |
        +-----------+-----------+
        |                       |
   api (:8080)          device-gateway (:8443, opt-in profile)
   HTTP / SSE / WS      WSS (/v1/device/connect, /v1/device/pair)
        |                       |
        +-----------+-----------+
                    | (internal rpc: HMAC-SHA256 + NonceCache)
       Tool Gateway / Sentinel / Runtime
                    | (internal db: per-service role + RLS)
                PostgreSQL
```

## 3. Trust Boundaries & Invariants

1. **Perimeter (`edge`)**: Zero DB credentials, zero RPC keys, zero LLM/connector secrets. Only perimeter TLS material (when TLS is terminated at `edge`) and routing rules.
2. **Application (`api`)**: Only trusts `X-Forwarded-Proto`, `X-Forwarded-Host`, and `X-Forwarded-For` when the immediate peer IP is in `AIAGENT_TRUSTED_PROXY_CIDRS`. Rejects mismatched `Host` headers when `AIAGENT_PUBLIC_ORIGIN` is configured.
3. **Device Gateway (`device-gateway`)**: Opt-in Compose profile (`device`), default OFF in production. Requires Ed25519 challenge-response, monotonic connection generation, signed dispatch receipts, local consent, emergency stop, revocation, and Effect Ledger reconciliation through `tool-gateway` and `sentinel`.
4. **PostgreSQL & Internal RPC**: Never published to host or external networks.
