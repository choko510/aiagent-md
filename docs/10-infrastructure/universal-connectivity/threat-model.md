# Universal Connectivity Security Threat Model

## 1. Threat Surfaces & Mitigations

| Threat | Attack Vector | Mitigation (R1–R8) |
|---|---|---|
| **Host Header Spoofing** | Attacker sends `Host: evil.example` or internal service name | `api` and Universal Edge validate `Host` against `AIAGENT_PUBLIC_ORIGIN` (with explicit loopback allowance for `/healthz`, `/readyz`). |
| **Forwarded Header Spoofing** | External client injects `X-Forwarded-For`, `X-Forwarded-Proto: https`, `X-Forwarded-Host`, `CF-Connecting-IP` | Universal Edge strips/overwrites incoming `X-Forwarded-*` headers; `api` ignores `X-Forwarded-*` unless peer IP is in `AIAGENT_TRUSTED_PROXY_CIDRS`. |
| **Cross-Origin / CSRF / WS Hijack** | Malicious browser page opens `POST` or `WS` with cookies | Same-origin `Origin`/`Referer` check using trusted effective scheme+host, `X-CSRF-Token` constant-time check, `Sec-WebSocket-Protocol` ticket auth. |
| **Discovery SSRF / Open Redirect** | Malicious `/.well-known/aiagent-md` points client to attacker `canonicalOrigin` or `http://169.254.169.254` | Clients verify `canonicalOrigin` matches user-entered origin (scheme + host + port), reject non-HTTPS non-loopback URLs, and never follow cross-origin credential redirects. |
| **TLS Downgrade / Insecure Bypass** | Plaintext `http://`/`ws://` over non-loopback or disabling cert verification for private CA | Clients fail closed on non-loopback plaintext; private CAs require explicit CA PEM/SPKI pin, never `danger_accept_invalid_certs`. |
| **Device Gateway Unauthorized Access** | Enabling Device Gateway in production without auth/isolation | Default OFF (`AIAGENT_DEVICE_ENABLED=0`), explicit opt-in, Ed25519 challenge-response, short-lived challenge, monotonic connection generation, replay nonce cache. |
| **Replay / Stale Generation / Duplicate Dispatch** | Replaying old WSS frames or dispatching on stale socket or after Emergency Stop | Strict monotonic heartbeat sequence, `connection_generation` + `restore_incarnation` fencing, idempotency receipt + Effect Ledger verification. |
| **Tenant / Account Cross-Boundary** | Client or device accessing another account/tenant's data or dispatches | PostgreSQL RLS + `account_id`/`tenant_id`/`device_id` binding in `AgentPostgresDeviceStore`; client credential/cache/history isolation per `(server_profile_id, account_id)`. |
| **QR Pairing Abuse** | Long-lived secret leaked in QR code or implicit PC control grant on scan | QR payload contains only `protocolVersion`, `serverUrl`, `serverIdentity`, and optional short-lived enrollment ref; explicit user confirmation required; UI login separate from Device Agent grant. |
| **Cloudflare Access Token Extraction** | Embedding shared CF Access Service Token in distributed desktop/mobile binaries | Strictly prohibited. CF Access is an optional perimeter overlay only. |
| **DoS / Slowloris / Flood** | Huge WS frames, connection flood, slow SSE reader | `MAX_BYTES` frame caps (8 KiB pair, 69 KiB connect), `max_connections` semaphore, rate limiting, bounded queues + backpressure. |
