"""Sentinel-bound HTTP transport enforcing egress allowlists, permits, redirect safety, and byte caps."""

from __future__ import annotations

import ipaddress
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx

from aiagent_connectors.contracts import HARD_MAX_DEADLINE_S, HARD_MAX_RESPONSE_BYTES
from aiagent_connectors.x_v2.contracts import XErrorCode, XProviderError, XProviderId

ALLOWED_X_EGRESS_HOSTS: frozenset[str] = frozenset(
    {
        "x.com",
        "api.x.com",
        "abs.twimg.com",
        "pbs.twimg.com",
        "video.twimg.com",
        "upload.x.com",
    }
)

_SENSITIVE_HEADER_NAMES: frozenset[str] = frozenset(
    {"authorization", "cookie", "set-cookie", "x-csrf-token", "proxy-authorization"}
)


@dataclass(frozen=True)
class SentinelAuditRecord:
    """Secret-free outbound request audit entry."""

    timestamp_unix: float
    provider_id: XProviderId
    tenant_id: str
    method: str
    host: str
    path: str
    status_code: int | None
    allowed: bool
    reason: str
    response_bytes: int = 0


PermitVerifier = Callable[[str, str, str, str], Awaitable[bool] | bool]


@dataclass
class SentinelEgressPolicy:
    """Strict egress enforcement policy for X SDK HTTP traffic."""

    allowed_hosts: frozenset[str] = ALLOWED_X_EGRESS_HOSTS
    allowed_methods: frozenset[str] = field(default_factory=lambda: frozenset({"GET", "POST", "HEAD"}))
    max_response_bytes: int = HARD_MAX_RESPONSE_BYTES
    max_timeout_s: float = HARD_MAX_DEADLINE_S
    require_permit: bool = True
    permit_verifier: PermitVerifier | None = None
    audit_log: list[SentinelAuditRecord] = field(default_factory=list)

    def validate_url(self, url_str: str, method: str, *, provider_id: XProviderId, tenant_id: str) -> tuple[str, str]:
        parsed = urlparse(url_str)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        path = parsed.path or "/"
        upper_method = method.upper()

        if scheme != "https":
            self._record(provider_id, tenant_id, upper_method, host, path, None, False, f"disallowed_scheme:{scheme}")
            raise XProviderError(
                XErrorCode.SENTINEL_DENIED,
                f"Sentinel denied non-HTTPS scheme: {scheme!r}",
                provider_id=provider_id,
            )

        if parsed.username or parsed.password:
            self._record(provider_id, tenant_id, upper_method, host, path, None, False, "userinfo_denied")
            raise XProviderError(
                XErrorCode.SENTINEL_DENIED,
                "Sentinel denied URL containing embedded userinfo credentials",
                provider_id=provider_id,
            )

        try:
            port = parsed.port
        except ValueError:
            self._record(provider_id, tenant_id, upper_method, host, path, None, False, "invalid_port")
            raise XProviderError(
                XErrorCode.SENTINEL_DENIED,
                "Sentinel denied URL with invalid port",
                provider_id=provider_id,
            ) from None

        if port not in (None, 443):
            self._record(provider_id, tenant_id, upper_method, host, path, None, False, f"port_not_allowed:{port}")
            raise XProviderError(
                XErrorCode.SENTINEL_DENIED,
                f"Sentinel denied non-443 egress port: {port}",
                provider_id=provider_id,
            )

        # Block raw IP literals (including private / loopback / metadata ranges).
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            self._record(provider_id, tenant_id, upper_method, host, path, None, False, "ip_literal_denied")
            raise XProviderError(
                XErrorCode.SENTINEL_DENIED,
                f"Sentinel denied raw IP egress destination: {host!r}",
                provider_id=provider_id,
            )

        if host not in self.allowed_hosts:
            self._record(provider_id, tenant_id, upper_method, host, path, None, False, f"host_not_allowed:{host}")
            raise XProviderError(
                XErrorCode.SENTINEL_DENIED,
                f"Sentinel denied egress host not in X allowlist: {host!r}",
                provider_id=provider_id,
            )

        if upper_method not in self.allowed_methods:
            self._record(
                provider_id, tenant_id, upper_method, host, path, None, False, f"method_not_allowed:{upper_method}"
            )
            raise XProviderError(
                XErrorCode.SENTINEL_DENIED,
                f"Sentinel denied HTTP method: {upper_method!r}",
                provider_id=provider_id,
            )

        return host, path

    async def verify_permit(
        self, *, tenant_id: str, provider_id: XProviderId, method: str, host: str, path: str
    ) -> None:
        if not self.require_permit:
            return
        if self.permit_verifier is None:
            self._record(provider_id, tenant_id, method, host, path, None, False, "missing_permit_verifier")
            raise XProviderError(
                XErrorCode.SENTINEL_DENIED,
                "Sentinel permit verifier is not configured (fail-closed)",
                provider_id=provider_id,
            )
        verdict = self.permit_verifier(tenant_id, method, host, path)
        allowed = bool(await verdict) if hasattr(verdict, "__await__") else bool(verdict)
        if not allowed:
            self._record(provider_id, tenant_id, method, host, path, None, False, "permit_rejected")
            raise XProviderError(
                XErrorCode.SENTINEL_DENIED,
                f"Sentinel rejected egress permit for {method} https://{host}{path}",
                provider_id=provider_id,
            )

    def _record(
        self,
        provider_id: XProviderId,
        tenant_id: str,
        method: str,
        host: str,
        path: str,
        status_code: int | None,
        allowed: bool,
        reason: str,
        response_bytes: int = 0,
    ) -> None:
        self.audit_log.append(
            SentinelAuditRecord(
                timestamp_unix=time.time(),
                provider_id=provider_id,
                tenant_id=tenant_id,
                method=method,
                host=host,
                path=path,
                status_code=status_code,
                allowed=allowed,
                reason=reason,
                response_bytes=response_bytes,
            )
        )


class SentinelHttpxTransport(httpx.AsyncBaseTransport):
    """httpx AsyncBaseTransport enforcing Sentinel egress policy on every hop."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        policy: SentinelEgressPolicy,
        *,
        provider_id: XProviderId,
        tenant_id: str,
    ) -> None:
        self._inner = inner
        self._policy = policy
        self._provider_id = provider_id
        self._tenant_id = tenant_id

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        host, path = self._policy.validate_url(
            url_str,
            request.method,
            provider_id=self._provider_id,
            tenant_id=self._tenant_id,
        )
        await self._policy.verify_permit(
            tenant_id=self._tenant_id,
            provider_id=self._provider_id,
            method=request.method.upper(),
            host=host,
            path=path,
        )

        # Strip sensitive credentials if request targets static CDN (abs.twimg.com / pbs.twimg.com).
        if host.endswith(".twimg.com"):
            for h in list(request.headers.keys()):
                if h.lower() in _SENSITIVE_HEADER_NAMES:
                    del request.headers[h]

        response = await self._inner.handle_async_request(request)

        # Validate redirect target before returning so httpx cannot follow redirects outside allowlist.
        if response.status_code in {301, 302, 303, 307, 308}:
            location = response.headers.get("location")
            if location:
                target = str(request.url.join(location))
                redirect_method = request.method.upper() if response.status_code in {307, 308} else "GET"
                try:
                    self._policy.validate_url(
                        target,
                        redirect_method,
                        provider_id=self._provider_id,
                        tenant_id=self._tenant_id,
                    )
                except BaseException:
                    await response.aclose()
                    raise

        # Enforce hard response byte cap.
        content_length_hdr = response.headers.get("content-length")
        if content_length_hdr is not None:
            try:
                declared_len = int(content_length_hdr)
            except ValueError:
                declared_len = 0
            if declared_len > self._policy.max_response_bytes:
                await response.aclose()
                self._policy._record(
                    self._provider_id,
                    self._tenant_id,
                    request.method.upper(),
                    host,
                    path,
                    response.status_code,
                    False,
                    "response_too_large",
                    declared_len,
                )
                raise XProviderError(
                    XErrorCode.BUDGET_EXCEEDED,
                    f"Response size {declared_len} exceeds limit {self._policy.max_response_bytes}",
                    provider_id=self._provider_id,
                    http_status=response.status_code,
                )

        chunks: list[bytes] = []
        total_bytes = 0
        try:
            async for chunk in response.aiter_bytes():
                total_bytes += len(chunk)
                if total_bytes > self._policy.max_response_bytes:
                    await response.aclose()
                    self._policy._record(
                        self._provider_id,
                        self._tenant_id,
                        request.method.upper(),
                        host,
                        path,
                        response.status_code,
                        False,
                        "response_too_large",
                        total_bytes,
                    )
                    raise XProviderError(
                        XErrorCode.BUDGET_EXCEEDED,
                        f"Response body size {total_bytes} exceeds limit {self._policy.max_response_bytes}",
                        provider_id=self._provider_id,
                        http_status=response.status_code,
                    )
                chunks.append(chunk)
        finally:
            await response.aclose()
        body = b"".join(chunks)

        self._policy._record(
            self._provider_id,
            self._tenant_id,
            request.method.upper(),
            host,
            path,
            response.status_code,
            True,
            "ok",
            len(body),
        )
        return httpx.Response(
            status_code=response.status_code,
            headers=response.headers,
            content=body,
            request=request,
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


def sanitize_headers_for_log(headers: dict[str, Any]) -> dict[str, str]:
    """Redact all sensitive headers before any diagnostic or audit serialization."""
    out: dict[str, str] = {}
    for k, v in headers.items():
        if k.lower() in _SENSITIVE_HEADER_NAMES:
            out[k] = "[REDACTED]"
        else:
            out[k] = str(v)
    return out
