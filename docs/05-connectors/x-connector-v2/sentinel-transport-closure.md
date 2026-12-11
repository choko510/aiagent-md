# Sentinel Forward Proxy Egress Closure (X-P04)

- All 3 providers (`twifork`, `twscrape`, `official_x_api`) route outbound HTTP through Sentinel Forward Proxy (`SentinelHttpxTransport` / `ForwardProxyConnectorTransport`) with single-use permits.
- `require_forward_proxy=True` is enforced in `production`; missing proxy configuration or permit fails closed with `SENTINEL_DENIED` (zero direct HTTP fallback).
- SSRF targets (loopback, link-local metadata `169.254.169.254`, private CIDRs), non-X hosts, and unpermitted redirects are rejected.
