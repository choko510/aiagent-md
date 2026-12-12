# Independent Security & Architecture Review — Round 1

- **Repository**: `https://github.com/choko510/aiagent-md`
- **Branch**: `integration/universal-connectivity`
- **Reviewed HEAD**: `f3feb5b98540113bc2ab7b43632c03d570e1b7dc`
- **Summary**: `0 P0`, `3 P1`, `12 P2`

## Reviewer A — Network / TLS / Auth / Ingress / Proxy

| Finding ID | Severity | Location | Summary |
| --- | --- | --- | --- |
| `R10-A-P1-01` | P1 | `deploy/ingress/edge/nginx.conf.template`, `Caddyfile.template`, `compose.edge-l7.yaml`, `connectivity.py` | Multi-hop `edge` unconditionally overwrites `X-Forwarded-Proto` with `http` and `X-Forwarded-For` with `$remote_addr`, breaking HTTPS Same-Origin/CSRF/WS behind TLS proxies and collapsing all external clients into one rate-limit bucket. |
| `R10-A-P2-01` | P2 | `connectivity.py:252-266`, `app.py:693-696` | `validate_host_header()` skips `AIAGENT_ALLOWED_HOSTS` when `AIAGENT_PUBLIC_ORIGIN` is unset; no production startup requirement when `ingress_mode != "local_only"`. |
| `R10-A-P2-02` | P2 | `connectivity.py:181-194` | Leftmost parsing of `X-Forwarded-Proto`, `X-Forwarded-Host`, and `Forwarded` instead of trusted-hop rightmost resolution. |
| `R10-A-P2-03` | P2 | `config.py:829-861` | Quick Tunnel (`trycloudflare.com`) exclusion enforced in setup CLI but not in runtime `config.public_origin()`. |
| `R10-A-P2-04` | P2 | `connectivity.py:360-369` | Request body size limit only inspects `Content-Length`, allowing `Transfer-Encoding: chunked` bypass. |
| `R10-A-P2-05` | P2 | `connectivity.py:303-336`, `traefik/dynamic.yml:29-31` | `SlidingWindowRateLimiter` FIFO eviction & single-process scope; Traefik preset lacks `X-Forwarded-Host` / `forwardedHeaders.insecure` hardening. |

## Reviewer B — Device Gateway / Authz / Effect Ledger / Recovery / Tenant Isolation

| Finding ID | Severity | Location | Summary |
| --- | --- | --- | --- |
| `R10-B-P1-01` | P1 | `executors.py:399-409`, `device_executor.py:386-395`, `gates.py:235-236` | `executors.py` reads legacy `AIAGENT_DEVICE_AUTHORITY_SIGNING_KEY` and falls back to ephemeral `DeviceAuthoritySigner()`, bypassing production `AIAGENT_DEVICE_CONTROL_SIGNING_KEY` gate via injected `signer`. |
| `R10-B-P1-02` | P1 | `executors.py:397,407`, `device_routes.py:597-607`, `gates.py:83-106` | RPC key env/format mismatch: `executors.py` and `device_routes.py` only parse singular `AIAGENT_DEVICE_GATEWAY_RPC_KEY` raw hex, breaking `AIAGENT_DEVICE_GATEWAY_RPC_KEYS` (`caller=hex`) dispatch and live disconnect. |
| `R10-B-P2-01` | P2 | `gates.py:152-163`, `device_executor.py:183-192` | Wildcard `/0` CIDRs (`0.0.0.0/0`, `::/0`) accepted in Device Gateway transport gate. |
| `R10-B-P2-02` | P2 | `device_routes.py:90-127,316-407` | API pairing routes omit Ed25519 proof-of-possession, curve-point validation, server binding check, and persistent failure lockout. |
| `R10-B-P2-03` | P2 | `gates.py:348-359` | `sanitize_audit_fields()` only inspects top-level dict keys (non-recursive). |
| `R10-B-P2-04` | P2 | `compose.device-gateway.yaml:26-44` | Compose overlay lacks opt-in production gate env/secret examples while keeping default OFF. |

## Reviewer C — Rust Client / Platform Isolation / Installer / Perf / Regressions

| Finding ID | Severity | Location | Summary |
| --- | --- | --- | --- |
| `R10-C-P2-01` | P2 | `client-transport/src/product_http.rs:334-340` | `probe_connectivity` reports `tls_ok: true` on pre-TLS `TransportError::Io` (DNS/TCP connection failure). |
| `R10-C-P2-02` | P2 | `client-transport/src/product_http.rs:1629-1635` | `ExplicitCaPem` uses single-cert `from_pem` instead of multi-cert PEM bundle `from_pem_bundle`. |
| `R10-C-P2-03` | P2 | `windows_secret_store.rs:240-247`, `product_http.rs:179-198` | Unzeroed `plain.clone()` copy after DPAPI decrypt; `ProductClient::purge_credentials` calls `purge_all()` when `profile_id` is `None`. |
