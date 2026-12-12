# Installer & Server Connectivity Contract (R3)

## 1. Default Security Posture
- External exposure is **OFF by default** (`ingressMode: "local_only"`, `externalExposureEnabled: false`, `bindHost: "127.0.0.1"`).
- Neither `install.sh`, `install.ps1`, nor `aiagent-ops` ever creates Cloudflare accounts, billing resources, DNS records, or Cloudflare Tunnels automatically.

## 2. Exposure Modes
1. `local_only` — Local / Private Only (default)
2. `cloudflare_tunnel` — Cloudflare Named Tunnel (recommended remote exposure; Quick Tunnels rejected)
3. `tailscale` — Tailscale / VPN
4. `reverse_proxy` — Existing Reverse Proxy (Caddy / Nginx / Traefik)
5. `custom` — Custom Ingress (frp / Pangolin / generic)

## 3. State Persistence, Upgrade Preservation & Rollback
- Connectivity configuration is stored in `deploy/compose/.aiagent-connectivity.json`.
- Running `install.sh` / `install.ps1` / `aiagent-ops bootstrap` without `--ingress` preserves an existing `.aiagent-connectivity.json` across upgrades.
- Updates write an atomic backup `.aiagent-connectivity.json.bak` and automatically restore the previous configuration if validation or apply fails.
- `aiagent-ops connectivity unpublish` immediately reverts exposure to `local_only` (`bindHost: "127.0.0.1"`).
