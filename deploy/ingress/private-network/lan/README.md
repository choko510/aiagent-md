# Local Area Network (LAN) Ingress Preset (`local_only` / `reverse_proxy`)

Use this preset when accessing `aiagent-md` solely from devices on your home or office LAN without any external cloud dependency.

## 1. Loopback-Only (Single Machine)
Default configuration (`AIAGENT_BIND_HOST=127.0.0.1`, `AIAGENT_PORT=8080`):
```bash
export AIAGENT_PUBLIC_ORIGIN="http://127.0.0.1:8080"
export AIAGENT_INGRESS_MODE="local_only"
```
Clients on the same machine may connect over `http://127.0.0.1:8080`.

## 2. Multi-Device LAN (HTTPS Required for Non-Loopback)
Native and mobile clients fail closed on plaintext `http://` / `ws://` for non-loopback addresses. To serve phones, tablets, or other PCs on your LAN:
1. Provision a local CA (e.g., `mkcert` or `step-ca`) and issue a TLS certificate for your LAN hostname (e.g., `ai.home.arpa` or `ai.lan`).
2. Terminate TLS with Caddy (`deploy/ingress/reverse-proxy/caddy/Caddyfile` with `tls internal` or custom cert) or Nginx (`deploy/ingress/reverse-proxy/nginx/aiagent.conf`) forwarding to `127.0.0.1:8080`.
3. Install the local root CA certificate on client devices (or pin the CA PEM/SPKI in the client profile — **never** disable TLS verification).
4. Set `api` environment variables:
   ```bash
   export AIAGENT_PUBLIC_ORIGIN="https://ai.home.arpa"
   export AIAGENT_INGRESS_MODE="reverse_proxy"
   ```

## 3. Verification
```bash
curl --cacert ./local-ca.pem -i https://ai.home.arpa/.well-known/aiagent-md
```
