"""Universal Edge & Connectivity Contract (R1): Trusted Proxy, Host validation, Rate Limit, Discovery.

Implements:
- Anti-spoofing trusted-proxy resolution (`X-Forwarded-*` and RFC 7239 `Forwarded`) gated strictly by
  `AIAGENT_TRUSTED_PROXY_CIDRS`.
- `Host` header validation against `AIAGENT_PUBLIC_ORIGIN` / `AIAGENT_ALLOWED_HOSTS` (421 Misdirected Request)
  with loopback/internal healthcheck allowances for `/healthz` and `/readyz`.
- Same-origin validation for cookie mutations and WebSocket upgrades using trusted effective scheme/host/port.
- Lightweight HTTP middleware enforcing Host validation, Content-Length cap (413), and per-client-IP rate limit (429).
- Unauthenticated `GET /.well-known/aiagent-md` discovery contract (`Cache-Control: no-store`).
"""

from __future__ import annotations

import ipaddress
import os
import re
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from aiagent_core import config
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

_HEALTHCHECK_PATHS = frozenset({"/healthz", "/readyz"})
_INTERNAL_HEALTH_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "api", "edge", "testserver"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_SSE_HEARTBEAT_SECONDS = 25
_FORWARDED_PAIR_RE = re.compile(r'([a-zA-Z0-9_-]+)\s*=\s*(?:"([^"]*)"|([^;\s,]+))')

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


@dataclass(frozen=True, slots=True)
class EffectiveRequestOrigin:
    """Resolved effective origin and client IP after trusted-proxy evaluation."""

    scheme: str
    host: str
    port: int
    client_ip: str
    trusted_proxy: bool

    @property
    def origin(self) -> str:
        formatted_host = f"[{self.host}]" if ":" in self.host else self.host
        default_port = 443 if self.scheme == "https" else 80
        if self.port == default_port:
            return f"{self.scheme}://{formatted_host}"
        return f"{self.scheme}://{formatted_host}:{self.port}"

    @property
    def host_port(self) -> str:
        formatted_host = f"[{self.host}]" if ":" in self.host else self.host
        default_port = 443 if self.scheme == "https" else 80
        if self.port == default_port:
            return formatted_host
        return f"{formatted_host}:{self.port}"


def _parse_trusted_networks(env: Mapping[str, str] | None = None) -> tuple[IPNetwork, ...]:
    cidrs = config.trusted_proxy_cidrs(env)
    return tuple(ipaddress.ip_network(c, strict=False) for c in cidrs)


def _ip_in_networks(raw_ip: str, networks: tuple[IPNetwork, ...]) -> bool:
    cleaned = raw_ip.strip()
    if not cleaned:
        return False
    # Strip RFC 7239 IPv6 brackets and optional port if present
    if cleaned.startswith("["):
        end = cleaned.find("]")
        if end != -1:
            cleaned = cleaned[1:end]
    elif cleaned.count(":") == 1 and "." in cleaned:
        cleaned = cleaned.split(":", 1)[0]
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    return any(addr in net for net in networks)


def _parse_host_header(raw_host: str, default_scheme: str) -> tuple[str, int] | None:
    cleaned = raw_host.strip().lower()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return None
    if "/" in cleaned or "@" in cleaned or "\\" in cleaned:
        return None
    try:
        parsed = urlsplit(f"{default_scheme}://{cleaned}")
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if not host:
            return None
        port = parsed.port
    except ValueError:
        return None
    default_port = 443 if default_scheme == "https" else 80
    return host, (port if port is not None else default_port)


def _parse_rfc7239_forwarded(header_value: str) -> list[dict[str, str]]:
    """Parse RFC 7239 `Forwarded` header into a list of lowercased parameter dicts."""
    entries: list[dict[str, str]] = []
    for raw_element in header_value.split(","):
        element = raw_element.strip()
        if not element:
            continue
        params: dict[str, str] = {}
        for match in _FORWARDED_PAIR_RE.finditer(element):
            key = match.group(1).lower()
            val = match.group(2) if match.group(2) is not None else (match.group(3) or "")
            params[key] = val.strip()
        if params:
            entries.append(params)
    return entries


def _clean_ip_token(raw: str) -> str | None:
    token = raw.strip().strip('"')
    if not token or token.lower() == "unknown" or token.startswith("_"):
        return None
    if token.startswith("["):
        end = token.find("]")
        if end == -1:
            return None
        token = token[1:end]
    elif token.count(":") == 1 and "." in token:
        token = token.split(":", 1)[0]
    try:
        return str(ipaddress.ip_address(token))
    except ValueError:
        return None


def _extract_client_ip_from_chain(candidates: list[str], trusted_nets: tuple[IPNetwork, ...], fallback: str) -> str:
    """Walk forwarded chain right-to-left, returning the first IP outside trusted proxy CIDRs."""
    valid = [ip for raw in candidates if (ip := _clean_ip_token(raw)) is not None]
    if not valid:
        return fallback
    for ip in reversed(valid):
        if not _ip_in_networks(ip, trusted_nets):
            return ip
    return valid[0]


def resolve_trusted_forwarded_context(
    request: Any,
    *,
    env: Mapping[str, str] | None = None,
) -> EffectiveRequestOrigin:
    """Resolve effective scheme, host, port, and client IP, trusting forwarded headers ONLY from trusted proxies."""
    trusted_nets = _parse_trusted_networks(env)
    peer_host = (request.client.host if getattr(request, "client", None) is not None else "") or ""
    trusted_proxy = _ip_in_networks(peer_host, trusted_nets)

    raw_scheme = (getattr(request.url, "scheme", "http") or "http").lower()
    scheme = "https" if raw_scheme in ("https", "wss") else "http"

    headers = request.headers
    host_hdr = (headers.get("host") or "").strip()
    parsed_host = _parse_host_header(host_hdr, scheme) if host_hdr else None
    if parsed_host is not None:
        host, port = parsed_host
    else:
        url_host = (getattr(request.url, "hostname", None) or "localhost").lower()
        url_port = getattr(request.url, "port", None)
        host = url_host
        port = int(url_port) if url_port is not None else (443 if scheme == "https" else 80)

    client_ip = _clean_ip_token(peer_host) or (peer_host or "unknown")

    if trusted_proxy:
        fwd_entries = _parse_rfc7239_forwarded(headers.get("forwarded") or "")
        # 1. Effective scheme (X-Forwarded-Proto takes precedence, then RFC 7239 Forwarded proto)
        xfp = (headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
        fwd_proto = fwd_entries[0].get("proto", "").lower() if fwd_entries else ""
        eff_proto = xfp or fwd_proto
        if eff_proto in ("http", "https") and eff_proto != scheme:
            # Re-evaluate default port if Host had no explicit port
            had_explicit_port = _host_has_explicit_port(host_hdr)
            scheme = eff_proto
            if not had_explicit_port:
                port = 443 if scheme == "https" else 80

        # 2. Effective host/port (X-Forwarded-Host takes precedence, then RFC 7239 Forwarded host)
        xfh = (headers.get("x-forwarded-host") or "").split(",", 1)[0].strip()
        fwd_host = fwd_entries[0].get("host", "") if fwd_entries else ""
        eff_host_raw = xfh or fwd_host
        if eff_host_raw:
            parsed_xfh = _parse_host_header(eff_host_raw, scheme)
            if parsed_xfh is not None:
                host, port = parsed_xfh

        # 3. Effective client IP (X-Forwarded-For takes precedence, then RFC 7239 Forwarded for)
        xff = headers.get("x-forwarded-for") or ""
        if xff.strip():
            client_ip = _extract_client_ip_from_chain(xff.split(","), trusted_nets, client_ip)
        elif fwd_entries:
            fwd_fors = [entry["for"] for entry in fwd_entries if "for" in entry]
            if fwd_fors:
                client_ip = _extract_client_ip_from_chain(fwd_fors, trusted_nets, client_ip)

    return EffectiveRequestOrigin(
        scheme=scheme,
        host=host,
        port=port,
        client_ip=client_ip,
        trusted_proxy=trusted_proxy,
    )


def _host_has_explicit_port(host_hdr: str) -> bool:
    cleaned = host_hdr.strip()
    if not cleaned:
        return False
    if cleaned.startswith("["):
        return "]:" in cleaned
    return ":" in cleaned


def _matches_allowed_host(eff: EffectiveRequestOrigin, entry: str) -> bool:
    if _host_has_explicit_port(entry):
        parsed = _parse_host_header(entry, eff.scheme)
        if parsed is None:
            return False
        return eff.host == parsed[0] and eff.port == parsed[1]
    cleaned = entry.strip().lower().strip("[]").rstrip(".")
    return eff.host == cleaned


def validate_host_header(
    request: Request,
    public_origin: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[bool, str | None]:
    """Validate request Host/effective host against `AIAGENT_PUBLIC_ORIGIN` and `AIAGENT_ALLOWED_HOSTS`.

    Allows `/healthz` and `/readyz` on loopback and internal Docker service hostnames.
    """
    eff = resolve_trusted_forwarded_context(request, env=env)
    path = request.url.path
    if path in _HEALTHCHECK_PATHS and eff.host in _INTERNAL_HEALTH_HOSTS:
        return True, None

    pub = public_origin if public_origin is not None else config.public_origin(env)
    if not pub:
        return True, None

    parsed_pub = urlsplit(pub)
    pub_scheme = parsed_pub.scheme.lower()
    pub_host = (parsed_pub.hostname or "").lower().rstrip(".")
    pub_port = parsed_pub.port or (443 if pub_scheme == "https" else 80)

    if eff.host == pub_host and eff.port == pub_port:
        return True, None

    for allowed in config.allowed_hosts(env):
        if _matches_allowed_host(eff, allowed):
            return True, None

    return False, "HOST_HEADER_MISMATCH"


def validate_same_origin(
    request: Any,
    *,
    require_origin: bool = False,
    allow_referer: bool = True,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Verify Origin (or Referer for HTTP) matches the trusted effective origin (scheme, host, port)."""
    headers = request.headers
    origin_raw = (headers.get("origin") or "").strip()
    referer_raw = (headers.get("referer") or "").strip() if allow_referer else ""
    candidate = origin_raw or referer_raw
    if not candidate:
        return not require_origin

    try:
        cu = urlsplit(candidate)
        c_scheme = cu.scheme.lower()
        c_host = (cu.hostname or "").strip().lower().rstrip(".")
        if c_scheme not in ("http", "https") or not c_host:
            return False
        c_port = cu.port or (443 if c_scheme == "https" else 80)
    except ValueError:
        return False

    eff = resolve_trusted_forwarded_context(request, env=env)
    return c_scheme == eff.scheme and c_host == eff.host and c_port == eff.port


class SlidingWindowRateLimiter:
    """Thread-safe per-client-IP sliding-window rate limiter with bounded cardinality."""

    def __init__(self, *, window_seconds: float = 60.0, max_tracked_keys: int = 10_000) -> None:
        self._window_s = window_seconds
        self._max_keys = max_tracked_keys
        self._buckets: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, *, limit: int, now: float | None = None) -> tuple[bool, int]:
        """Return `(allowed, retry_after_seconds)` for `key` under `limit` requests per window."""
        if limit <= 0:
            return True, 0
        ts = time.monotonic() if now is None else now
        cutoff = ts - self._window_s
        with self._lock:
            if len(self._buckets) >= self._max_keys and key not in self._buckets:
                # Evict stale buckets first, then oldest key
                stale = [k for k, q in self._buckets.items() if not q or q[-1] <= cutoff]
                for k in stale[: max(1, len(stale))]:
                    self._buckets.pop(k, None)
                if len(self._buckets) >= self._max_keys:
                    oldest = next(iter(self._buckets))
                    self._buckets.pop(oldest, None)

            q = self._buckets.get(key)
            if q is None:
                q = deque()
                self._buckets[key] = q
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit:
                retry_after = max(1, int(self._window_s - (ts - q[0])) + 1)
                return False, retry_after
            q.append(ts)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


def create_connectivity_middleware(
    *,
    rate_limiter: SlidingWindowRateLimiter | None = None,
    env: Mapping[str, str] | None = None,
) -> Callable[[Request, Callable[[Request], Awaitable[Response]]], Awaitable[Response]]:
    """Build the R1 Universal Edge HTTP middleware (Host check, Content-Length cap, per-IP rate limit)."""
    limiter = rate_limiter or SlidingWindowRateLimiter()

    async def connectivity_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        # 1. Host header validation (421 Misdirected Request)
        host_ok, host_err = validate_host_header(request, env=env)
        if not host_ok:
            return JSONResponse({"error": host_err or "HOST_HEADER_MISMATCH"}, status_code=421)

        # 2. Content-Length cap (413 Payload Too Large)
        content_len_raw = (request.headers.get("content-length") or "").strip()
        if content_len_raw:
            if not content_len_raw.isascii() or not content_len_raw.isdigit():
                return JSONResponse({"error": "INVALID_CONTENT_LENGTH"}, status_code=400)
            max_bytes = config.max_request_body_bytes(env)
            if int(content_len_raw) > max_bytes:
                return JSONResponse(
                    {"error": "PAYLOAD_TOO_LARGE", "maxBytes": max_bytes},
                    status_code=413,
                )

        # 3. Per-client-IP sliding-window rate limiter (429 Too Many Requests; exempts healthchecks)
        if request.url.path not in _HEALTHCHECK_PATHS:
            rpm = config.rate_limit_rpm(env)
            if rpm > 0:
                eff = resolve_trusted_forwarded_context(request, env=env)
                allowed, retry_after = limiter.allow(eff.client_ip, limit=rpm)
                if not allowed:
                    return JSONResponse(
                        {"error": "RATE_LIMIT_EXCEEDED"},
                        status_code=429,
                        headers={"Retry-After": str(retry_after)},
                    )

        return await call_next(request)

    return connectivity_middleware


def _device_gateway_enabled(env: Mapping[str, str] | None = None) -> bool:
    e = env if env is not None else os.environ
    for key in ("AIAGENT_DEVICE_ENABLED", "AIAGENT_DEVICE_REAL_DRIVERS_ENABLED"):
        if e.get(key, "0").strip().lower() in _TRUTHY:
            return True
    return False


def build_connectivity_router(*, env: Mapping[str, str] | None = None) -> APIRouter:
    """Build the unauthenticated `/.well-known/aiagent-md` discovery router."""
    router = APIRouter(tags=["connectivity"])

    @router.get("/.well-known/aiagent-md")
    async def well_known_discovery(request: Request) -> JSONResponse:
        eff = resolve_trusted_forwarded_context(request, env=env)
        canonical_origin = config.public_origin(env) or eff.origin
        payload: dict[str, Any] = {
            "schemaVersion": "1.0",
            "protocolVersion": "1.0",
            "serverIdentity": config.server_identity_id(env),
            "canonicalOrigin": canonical_origin,
            "apiBase": "/v1",
            "authCapabilities": {
                "bearerToken": True,
                "webSessionCookie": True,
                "csrfRequiredForCookieMutations": True,
            },
            "sseCapabilities": {
                "supported": True,
                "heartbeatSeconds": _SSE_HEARTBEAT_SECONDS,
                "lastEventIdSupported": True,
                "cursorRecovery": True,
            },
            "deviceGatewayCapabilities": {
                "enabled": _device_gateway_enabled(env),
                "wssConnectPath": "/v1/device/connect",
                "wssPairPath": "/v1/device/pair",
                "subprotocol": "aiagent-device.v1",
            },
            "clientCompatibility": {
                "minClientVersion": "0.1.0",
                "supportedPlatforms": ["web", "windows", "android", "ios"],
            },
        }
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    return router
