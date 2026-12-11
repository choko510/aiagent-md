# Headscale (Self-Hosted Tailscale Control Plane) Ingress Preset (`tailscale`)

Use this preset when running your own **Headscale** coordination server instead of Tailscale SaaS.

## 1. Topology
```
Client (Tailscale client -> Headscale) --WireGuard--> Host (Caddy/Nginx TLS) -> 127.0.0.1:8080 (Universal L7 Edge)
```

## 2. TLS & DNS
Unlike Tailscale SaaS, Headscale does not automatically provision public Let's Encrypt certs via `tailscale cert` unless you configure DNS-01 ACME or a private CA:
1. Assign a DNS record (e.g., `ai.vpn.example.com`) pointing to the server's Headscale WireGuard IP (`100.64.x.y`).
2. Terminate TLS on the server with Caddy (`deploy/ingress/reverse-proxy/caddy/Caddyfile` using DNS-01 challenge) or Nginx + private CA.
3. If using a private CA, distribute the root CA certificate to clients (OS trust store or explicit CA PEM/SPKI pin — **never** disable TLS verification).

## 3. `aiagent-md` Environment
```bash
export AIAGENT_PUBLIC_ORIGIN="https://ai.vpn.example.com"
export AIAGENT_INGRESS_MODE="tailscale"
export AIAGENT_TRUSTED_PROXY_CIDRS="127.0.0.1/32,::1/128,172.16.0.0/12,10.0.0.0/8,192.168.0.0/16"
```

## 4. Verification
```bash
curl -i https://ai.vpn.example.com/.well-known/aiagent-md
```
