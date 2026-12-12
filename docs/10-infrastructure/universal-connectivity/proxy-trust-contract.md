# Multi-Hop Proxy Trust & Forwarded Header Contract (R10-01 / R10-04)

## 1. Core Invariants (Provider-Agnostic)
This contract applies identically across Cloudflare Tunnel, Tailscale Serve/Funnel, Nginx, Caddy, Traefik, or any custom TLS reverse proxy:

1. **Direct Peer Trust Gate**: Upstream `X-Forwarded-Proto`, `X-Forwarded-For`, `X-Forwarded-Host`, and RFC 7239 `Forwarded` headers are accepted **only** when the direct peer IP matches an explicit CIDR in `AIAGENT_TRUSTED_PROXY_CIDRS` (API) or `AIAGENT_EDGE_TRUSTED_PROXY_CIDR` (Edge L7).
2. **Untrusted Peer Stripping**: Direct connections from untrusted peers ignore and overwrite all spoofed forwarded headers (`scheme` falls back to direct transport scheme, `client_ip` to peer IP, `host` to `Host`).
3. **No Wildcard `/0` CIDRs**: Both IPv4 (`0.0.0.0/0`, `10.0.0.0/0`) and IPv6 (`::/0`) `/0` CIDRs are rejected fail-closed in `aiagent_core.config.trusted_proxy_cidrs()` and `device_gateway.gates.parse_trusted_proxy_cidrs()`.
4. **Rightmost Trusted-Hop IP Resolution**: Client IP is extracted by walking the `X-Forwarded-For` / `Forwarded` chain from **right to left** across trusted proxy hops, returning the first untrusted IP (never blindly taking the leftmost value).
5. **Fail-Closed Header Conflict Handling**: Conflicting multi-value `X-Forwarded-Proto`/`X-Forwarded-Host`, malformed `Forwarded` headers, or contradictions between `Forwarded` and `X-Forwarded-*` fail closed with `400`.
6. **Allowed Hosts & Quick Tunnel Enforcement**:
   - `AIAGENT_ALLOWED_HOSTS` is enforced even when `AIAGENT_PUBLIC_ORIGIN` is unset (`421`).
   - Production startup fails closed when `AIAGENT_INGRESS_MODE != "local_only"` and `AIAGENT_PUBLIC_ORIGIN` is missing.
   - `trycloudflare.com` and `*.trycloudflare.com` are rejected at runtime in `public_origin()`.

## 2. Edge L7 Templates
- **Nginx (`deploy/ingress/edge/nginx.conf.template`)**: Uses `geo $remote_addr $aiagent_trusted_upstream` gated by `${AIAGENT_EDGE_TRUSTED_PROXY_CIDR}` to conditionally adopt upstream `X-Forwarded-Proto` (`~*^https$`/`~*^http$`), `X-Forwarded-For`, and `X-Forwarded-Host`; strips `Forwarded ""`.
- **Caddy (`deploy/ingress/edge/Caddyfile.template`)**: Configures `trusted_proxies static` + `trusted_proxies_strict` and strips `-Forwarded`.
- **Traefik (`deploy/ingress/reverse-proxy/traefik/dynamic.yml`, `README.md`)**: Mandates `forwardedHeaders.insecure: false`, pins `X-Forwarded-Proto` / `X-Forwarded-Host`, and strips `Forwarded`.

## 3. Pure ASGI Resource & Abuse Protection (R10-04)
- `ConnectivityASGIMiddleware` is registered outermost (`app.user_middleware[0]`) in `aiagent_api/app.py` (ahead of `production_gate`).
- Wraps raw ASGI `receive` to incrementally enforce `AIAGENT_MAX_REQUEST_BYTES` on chunked/HTTP2/missing-`Content-Length` streams without unbounded buffering, suppressing inner framework `400` fallbacks so Pydantic routes consistently return `413 PAYLOAD_TOO_LARGE`.
- `SlidingWindowRateLimiter` (LRU `OrderedDict` + `threading.Lock`, offending-key eviction protection) and `SQLiteSlidingWindowRateLimiter` (`BEGIN IMMEDIATE` + WAL when `AIAGENT_RATE_LIMIT_STORE_PATH` is set) enforce per-client-IP rate limits without Redis.
