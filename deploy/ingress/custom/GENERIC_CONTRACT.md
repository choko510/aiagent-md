# Provider-Neutral Generic Ingress Contract (R2 / ADR-046)

Any reverse proxy, load balancer, VPN gateway, or tunnel provider can front `aiagent-md` as long as it satisfies this contract.

## Required Capabilities

| Requirement | Specification | Why |
|---|---|---|
| **Single Canonical Origin** | Serve all HTTP, SSE, and WebSocket routes under one `https://<host>[:port]` origin (`AIAGENT_PUBLIC_ORIGIN`). | Preserves Same-Origin CSRF checks, `Secure` session cookies, and client discovery verification. |
| **TLS 1.2+ Termination** | Terminate TLS with a valid public or private CA certificate for all non-loopback deployments. | Native and mobile clients fail closed on non-loopback plaintext `http://` / `ws://`. |
| **Host Preservation** | Forward the canonical `Host` header unchanged to Universal L7 Edge (`:8080`). | `api` rejects mismatched `Host` headers with `421 Misdirected Request`. |
| **Forwarded Header Sanitization** | Strip/overwrite client-supplied `X-Forwarded-For`, `X-Forwarded-Proto`, `X-Forwarded-Host`, and `Forwarded`. | Prevents IP/scheme/host spoofing. `api` only honors forwarded headers from `AIAGENT_TRUSTED_PROXY_CIDRS`. |
| **Non-Buffering SSE** | Disable response buffering (`proxy_buffering off`, `flush_interval -1`, `X-Accel-Buffering: no`) for `text/event-stream`. | Required for real-time task/campaign streaming (`/v1/tasks/{id}/events/stream`, `/v1/campaigns/{id}/events/stream`). |
| **WebSocket Upgrade + Subprotocol** | Support HTTP/1.1 `Upgrade: websocket`, `Connection: upgrade`, and pass `Sec-WebSocket-Protocol` verbatim. | Required for Browser Live Observation (`aiagent-observe-v1`) and Device Gateway (`aiagent-device.v1`). |
| **Idle Read Timeout** | `>= 120s` (recommended `300s`). | Works cleanly with `api`'s `<= 25s` SSE keepalive heartbeats and Device Gateway heartbeats. |
| **Request Body Limit** | `>= 64 MiB` (`67108864` bytes), aligned with `AIAGENT_MAX_REQUEST_BYTES`. | Prevents unexpected `413` errors on legitimate uploads while capping abuse. |
| **Zero Secret Exposure** | Ingress containers hold zero DB DSNs, zero RPC keys, and zero LLM/connector secrets. | Enforces the perimeter trust boundary (ADR-046). |

## Verification Checklist
1. `GET https://<canonical-origin>/.well-known/aiagent-md` returns `200 OK` with `Cache-Control: no-store` and `canonicalOrigin == "https://<canonical-origin>"`.
2. Forged `Host: evil.example` returns `421 Misdirected Request` (`{"error": "HOST_HEADER_MISMATCH"}`).
3. Forged `X-Forwarded-Proto: https` from an untrusted IP is ignored by `api`.
4. `POST /v1/auth/session` behind a trusted HTTPS proxy sets `Secure; HttpOnly; SameSite=Lax` cookie and passes same-origin check.
5. SSE streams flush chunks immediately without buffering.
6. WebSocket upgrade preserves `Sec-WebSocket-Protocol`.
