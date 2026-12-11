# Tailscale Serve Ingress Preset (`tailscale`)

Expose `aiagent-md` privately to your Tailnet with automatic MagicDNS HTTPS certificates (Let's Encrypt via Tailscale) — no public IP, no port forwarding, and no third-party tunnel credentials in client apps.

## 1. Prerequisites
- Enable **MagicDNS** and **HTTPS Certificates** in the Tailscale Admin Console.
- Run `aiagent-md` with Universal L7 Edge listening on `127.0.0.1:8080`.
- Configure `api`:
  ```bash
  export AIAGENT_PUBLIC_ORIGIN="https://aiagent.tail1234.ts.net"
  export AIAGENT_INGRESS_MODE="tailscale"
  export AIAGENT_TRUSTED_PROXY_CIDRS="127.0.0.1/32,::1/128,172.16.0.0/12,10.0.0.0/8,192.168.0.0/16"
  ```

## 2. Configure `tailscale serve`
Use the CLI directly:
```bash
tailscale serve --bg https / http://127.0.0.1:8080
```
Or apply `serve.json` (for containerized Tailscale sidecars using `TS_SERVE_CONFIG=/config/serve.json`):
- Mount `deploy/ingress/private-network/tailscale/serve.json` into the Tailscale container.
- Replace `${TS_CERT_DOMAIN}` with your node's MagicDNS FQDN if not using the official Tailscale container substitution.

## 3. Security Notes
- Prefer `tailscale serve` (Tailnet-only) over `tailscale funnel` (public Internet). If you intentionally enable Funnel, enforce `AIAGENT_PUBLIC_ORIGIN` and `AIAGENT_RATE_LIMIT_RPM`.
- Tailscale ACLs restrict network reachability; `aiagent-md` still enforces Bearer/Session+CSRF authentication and Ed25519 device authentication on every request.

## 4. Verification
```bash
tailscale serve status
curl -i https://aiagent.tail1234.ts.net/.well-known/aiagent-md
```
