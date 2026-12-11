# Pangolin (Self-Hosted WireGuard + Traefik Tunnel) Ingress Preset (`custom`)

[Pangolin](https://github.com/fosrl/pangolin) provides a self-hosted alternative to Cloudflare Tunnel using a public VPS running Traefik + WireGuard (`Gerbil`) and a local `Newt` connector agent on your `aiagent-md` host.

## 1. Setup
1. Deploy Pangolin on your VPS and create a **Site** for your `aiagent-md` host.
2. Run the `newt` connector on the `aiagent-md` host (or on the Docker `edge` network) targeting `http://127.0.0.1:8080` (or `http://edge:8080`).
3. Create a Pangolin **Resource**:
   - Domain: `ai.example.com` (HTTPS with automatic Let's Encrypt TLS)
   - Target: `127.0.0.1:8080` (or `edge:8080`)
   - Disable Pangolin SSO bypass conflicts on `/v1/device/*` if using Device Gateway, or rely on `aiagent-md`'s built-in Bearer/Session+CSRF and Ed25519 authentication.
   - Ensure Traefik response flushing (`flushInterval: -1`) and `maxRequestBodyBytes >= 67108864` (64 MiB) are enabled for SSE and uploads.

## 2. `aiagent-md` Environment
```bash
export AIAGENT_PUBLIC_ORIGIN="https://ai.example.com"
export AIAGENT_INGRESS_MODE="custom"
export AIAGENT_TRUSTED_PROXY_CIDRS="127.0.0.1/32,::1/128,172.16.0.0/12,10.0.0.0/8,192.168.0.0/16"
```

## 3. Verification
```bash
curl -i https://ai.example.com/.well-known/aiagent-md
```
