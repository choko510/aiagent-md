# External Gates — Universal Connectivity & Remote Access

Campaign: `universal-connectivity`  
Branch: `integration/universal-connectivity`  
Base `main` HEAD: `74e1dcbf4cfc0a965572292237e0d9e6c8cbe190`

## Externally Blocked Items (`BLOCKED_EXTERNAL` / `NOT_RUN`)

| Gate ID | Category | Reason | Required User / Operator Action |
| --- | --- | --- | --- |
| `EXT-01` | Cloudflare Named Tunnel Live E2E | No Cloudflare account, API token, tunnel credentials, or live domain in sandbox | Create Named Tunnel in Cloudflare Zero Trust, configure `deploy/ingress/cloudflare-tunnel/cloudflared-config.yaml.template`, run `cloudflared tunnel run` |
| `EXT-02` | Cloudflare Access + IdP Live E2E | No Cloudflare Access tenant/policy or IdP configured in sandbox | Configure Access policy in Zero Trust dashboard (no shared Service Token embedded in client binaries) |
| `EXT-03` | Tailscale Serve / Funnel Live E2E | No Tailscale daemon/tailnet login in sandbox | Run `tailscale serve` / `tailscale funnel` per `deploy/ingress/private-network/tailscale/` |
| `EXT-04` | Windows Target Cross-Compile (`aarch64-pc-windows-msvc`) | Missing `clang` / Windows SDK in Linux x86_64 sandbox (`ring` crate build) | Run `cargo check --target aarch64-pc-windows-msvc` on Windows CI runner |
| `EXT-05` | Physical Android / iOS Device Pairing | No physical mobile hardware / APNs / Play Store env in sandbox | Verify QR/manual pairing on physical Android/iOS builds against live HTTPS origin |
