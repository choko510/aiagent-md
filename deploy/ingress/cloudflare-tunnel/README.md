# Cloudflare Named Tunnel Ingress Preset (`cloudflare_tunnel`)

This preset exposes `aiagent-md` over a **Cloudflare Named Tunnel** without opening inbound ports on your firewall or modifying core `aiagent-md` services.

> **Important**: Cloudflare Quick Tunnels (`*.trycloudflare.com`) are **not supported** because they do not support Server-Sent Events (SSE) and rotate hostnames on every restart. Always use a **Named Tunnel** on a domain you control.

## 1. Remotely-Managed vs. Locally-Managed Tunnels

| Mode | Configuration Source | Best For |
|---|---|---|
| **Remotely-Managed** (`compose.cloudflared.yaml` + `TUNNEL_TOKEN`) | Cloudflare Zero Trust Dashboard (Public Hostnames -> `http://edge:8080`) | Fast setup, centralized token rotation |
| **Locally-Managed** (`config.yml.example` + credentials JSON) | GitOps / IaC file on host (`cloudflared tunnel create`) | Strict TLS origin verification (`originServerName` + `caPool`), reproducible config |

### Remotely-Managed Quickstart
1. In Cloudflare Zero Trust -> **Networks -> Tunnels**, create a Named Tunnel and copy `TUNNEL_TOKEN`.
2. Add a Public Hostname:
   - Hostname: `ai.example.com`
   - Service: `http://edge:8080` (over the isolated Docker `edge` network)
   - Under **Additional application settings -> HTTP Settings**, enable **HTTP Host Header** = `ai.example.com` and disable response buffering if configured.
3. Start the stack with the optional `cloudflare` profile:
   ```bash
   export AIAGENT_PUBLIC_ORIGIN="https://ai.example.com"
   export AIAGENT_INGRESS_MODE="cloudflare_tunnel"
   export TUNNEL_TOKEN="<your-tunnel-token>"
   docker compose \
     -f deploy/compose/compose.yaml \
     -f deploy/compose/compose.edge-l7.yaml \
     -f deploy/ingress/cloudflare-tunnel/compose.cloudflared.yaml \
     --profile cloudflare up -d
   ```

### Locally-Managed Quickstart
1. Authenticate and create a tunnel:
   ```bash
   cloudflared tunnel login
   cloudflared tunnel create aiagent-md
   ```
2. Copy `config.yml.example` to `config.yml`, fill in your tunnel UUID, credentials file path, and origin CA (`caPool` + `originServerName`). **Never** set `noTLSVerify: true`.
3. Create the DNS CNAME record pointing your canonical hostname to the tunnel:
   ```bash
   cloudflared tunnel route dns aiagent-md ai.example.com
   ```

## 2. Token Rotation
- **Remotely-Managed**: Rotate the tunnel token in Cloudflare Zero Trust Dashboard, update `TUNNEL_TOKEN` in your secret manager / `.env`, and recreate only the `cloudflared` container (`docker compose ... up -d --force-recreate cloudflared`).
- **Locally-Managed**: Run `cloudflared tunnel token` or recreate credentials JSON via `cloudflared tunnel create` and swap the DNS CNAME with zero downtime.

## 3. Cloudflare Access (Optional Perimeter Overlay)
Cloudflare Tunnel is strictly a **transport layer** and never replaces `aiagent-md`'s own Bearer token, Web Session + CSRF, or Ed25519 Device Gateway authentication.

- **Web Clients**: May use Cloudflare Access browser login (OIDC/SAML/OTP) in front of `ai.example.com`. Users still sign in to `aiagent-md` via `/v1/auth/session`.
- **Native Clients (Windows / Android / iOS)**: Use direct `aiagent-md` Bearer tokens over HTTPS, or configure Cloudflare Access device-posture / interactive OIDC login if Access is enabled.
- **Device Gateway (`/v1/device/connect`, `/v1/device/pair`)**: Authenticates with Ed25519 challenge-response over WSS. If Cloudflare Access is enabled on the hostname, either bypass Access for `/v1/device/*` (relying on `aiagent-md`'s Ed25519 mutual challenge-response) or use per-device mTLS certificates.
- **STRICT PROHIBITION**: **Never embed Cloudflare Access Service Tokens (`CF-Access-Client-Id` / `CF-Access-Client-Secret`) in distributed desktop or mobile client binaries.** Any embedded service token can be extracted from the binary and grants unauthorized perimeter access.

## 4. Request Size & Streaming Limits
- `aiagent-md` defaults `AIAGENT_MAX_REQUEST_BYTES` to `67108864` (64 MiB), safely under Cloudflare's 100 MB free/pro upload ceiling.
- SSE streams emit `: keepalive` heartbeats every `<= 25s`, well below Cloudflare's 100-second idle read timeout.

## 5. Diagnostics
```bash
# 1. Verify discovery endpoint through Cloudflare
curl -i https://ai.example.com/.well-known/aiagent-md

# 2. Verify Host spoofing is rejected (expect HTTP 421)
curl -i -H "Host: evil.example" http://127.0.0.1:8080/healthz
curl -i -H "Host: evil.example" http://127.0.0.1:8080/.well-known/aiagent-md

# 3. Verify tunnel connector status
docker compose --profile cloudflare logs -f cloudflared
```
