# Traefik v3 Reverse Proxy Preset for `aiagent-md` (R2 / R10-01)

Use this preset when terminating TLS with Traefik v3 in front of the Universal L7 `edge` service (`http://127.0.0.1:8080`).

## Required Static Configuration (`traefik.yml`)

**Never enable `forwardedHeaders.insecure: true`** on internet-facing entryPoints. Leaving `forwardedHeaders.insecure: false` (the safe default) ensures Traefik strips client-spoofed `X-Forwarded-For`, `X-Forwarded-Proto`, and `X-Forwarded-Host` headers and writes the real client IP from the TCP peer.

```yaml
entryPoints:
  web:
    address: ":80"
    http:
      redirections:
        entryPoint:
          to: websecure
          scheme: https
  websecure:
    address: ":443"
    forwardedHeaders:
      insecure: false
      # Only set trustedIPs if a known L4/L7 proxy (e.g. cloud LB) sits in front of Traefik:
      # trustedIPs:
      #   - "10.0.0.0/8"

certificatesResolvers:
  letsencrypt:
    acme:
      email: ops@example.com
      storage: /letsencrypt/acme.json
      tlsChallenge: {}

providers:
  file:
    filename: /etc/traefik/dynamic.yml
    watch: true
```

## Dynamic Configuration (`dynamic.yml`)

1. Replace `ai.example.com` in both `http.routers.aiagent.rule` and `http.middlewares.aiagent-headers.headers.customRequestHeaders.X-Forwarded-Host` with your canonical domain.
2. `aiagent-headers` pins `X-Forwarded-Proto: https` and `X-Forwarded-Host: ai.example.com`, and strips RFC 7239 `Forwarded` (`""`) so `edge` and `api` receive a single consistent header set.
3. `aiagent-body-limit` enforces the 64 MiB (`67108864` bytes) request body cap matching `AIAGENT_MAX_REQUEST_BYTES`.
4. `responseForwarding.flushInterval: "-1"` disables response buffering for Server-Sent Events (`/events/stream`).

## Matching `edge` and `api` Environment Settings

Configure the downstream `edge` and `api` containers so multi-hop trust stays fail-closed:

- On `edge` (`deploy/compose/compose.edge-l7.yaml`):
  - `AIAGENT_EDGE_TRUSTED_PROXY_CIDR`: set to Traefik's source CIDR reaching `edge` (default `127.0.0.1/32` when Traefik runs on the host and proxies to `127.0.0.1:8080`).
- On `api`:
  - `AIAGENT_INGRESS_MODE=reverse_proxy`
  - `AIAGENT_PUBLIC_ORIGIN=https://ai.example.com`
  - `AIAGENT_TRUSTED_PROXY_CIDRS`: include the `edge` container subnet and Traefik's IP/CIDR (never `*`, `0.0.0.0/0`, or `::/0`).
