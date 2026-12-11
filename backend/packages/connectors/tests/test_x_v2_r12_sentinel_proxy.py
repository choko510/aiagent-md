"""R12 (X-P04) tests: Sentinel Forward Proxy routing, single-use permits, redirect hops, and fail-closed enforcement."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import httpx
import pytest
from aiagent_connectors.x_v2.contracts import XErrorCode, XProviderError
from aiagent_connectors.x_v2.sentinel_transport import SentinelEgressPolicy, SentinelHttpxTransport


def _make_denial_proof(permit: str, reason_code: str) -> str:
    key = hashlib.sha256(permit.encode("utf-8")).digest()
    mac = hmac.new(key, f"DENIED:{reason_code}".encode(), hashlib.sha256).hexdigest()
    return f"{reason_code}:{mac}"


@dataclass
class _LoopbackSentinelProxy:
    """Minimal loopback HTTP/1.1 Forward Proxy enforcing single-use Aiagent permits."""

    expected_identity: str = "connector_control"
    valid_permits: set[str] = field(default_factory=set)
    consumed_permits: set[str] = field(default_factory=set)
    received_requests: list[dict[str, str]] = field(default_factory=list)
    route_responses: dict[str, tuple[int, list[tuple[str, str]], bytes]] = field(default_factory=dict)
    _server: asyncio.AbstractServer | None = None
    proxy_url: str = ""

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0)
        sock = self._server.sockets[0]
        host, port = sock.getsockname()[:2]
        self.proxy_url = f"http://{host}:{port}"

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head[:-4].decode("latin-1").split("\r\n")
            req_parts = lines[0].split(" ")
            method, target_url = req_parts[0], req_parts[1]
            headers: dict[str, str] = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, _, v = ln.partition(":")
                    headers[k.strip().lower()] = v.strip()
            content_len = int(headers.get("content-length", "0"))
            body = await reader.readexactly(content_len) if content_len > 0 else b""

            auth = headers.get("proxy-authorization", "")
            self.received_requests.append(
                {
                    "method": method,
                    "target_url": target_url,
                    "host": headers.get("host", ""),
                    "proxy_authorization": auth,
                    "content_length": headers.get("content-length", ""),
                    "body": body.decode("utf-8", "replace"),
                }
            )

            prefix = f"Aiagent {self.expected_identity}:"
            if not auth.startswith(prefix):
                raw = (
                    "HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                ).encode("latin-1")
                writer.write(raw)
                await writer.drain()
                return

            permit = auth[len(prefix) :].strip()
            if permit in self.consumed_permits:
                proof = _make_denial_proof(permit, "PERMIT_REPLAYED")
                raw = (
                    "HTTP/1.1 403 Forbidden\r\n"
                    "X-Aiagent-Egress: denied\r\n"
                    f"X-Aiagent-Egress-Proof: {proof}\r\n"
                    "Content-Length: 0\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("latin-1")
                writer.write(raw)
                await writer.drain()
                return

            if permit not in self.valid_permits:
                proof = _make_denial_proof(permit, "PERMIT_INVALID")
                raw = (
                    "HTTP/1.1 403 Forbidden\r\n"
                    "X-Aiagent-Egress: denied\r\n"
                    f"X-Aiagent-Egress-Proof: {proof}\r\n"
                    "Content-Length: 0\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("latin-1")
                writer.write(raw)
                await writer.drain()
                return

            self.consumed_permits.add(permit)
            status, resp_hdrs, resp_body = self.route_responses.get(
                target_url,
                (200, [("Content-Type", "application/json")], b'{"ok":true}'),
            )
            out_lines = [f"HTTP/1.1 {status} OK", f"Content-Length: {len(resp_body)}", "Connection: close"]
            for hk, hv in resp_hdrs:
                out_lines.append(f"{hk}: {hv}")
            writer.write(("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1") + resp_body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.fixture
async def loopback_proxy() -> AsyncIterator[_LoopbackSentinelProxy]:
    proxy = _LoopbackSentinelProxy()
    await proxy.start()
    try:
        yield proxy
    finally:
        await proxy.stop()


@pytest.mark.asyncio
async def test_forward_proxy_valid_single_use_permit_succeeds_without_direct_calls(
    loopback_proxy: _LoopbackSentinelProxy,
) -> None:
    direct_calls = 0

    def direct_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal direct_calls
        direct_calls += 1
        return httpx.Response(200, json={"direct": True})

    counter = 0

    def issue_permit(tenant_id: str, method: str, host: str, path: str) -> str:
        nonlocal counter
        counter += 1
        token = f"permit_{tenant_id}_{method}_{host}_{counter}"
        loopback_proxy.valid_permits.add(token)
        return token

    policy = SentinelEgressPolicy(
        require_permit=True,
        egress_proxy_url=loopback_proxy.proxy_url,
        permit_issuer=issue_permit,
        gateway_identity="connector_control",
        require_forward_proxy=True,
    )
    transport = SentinelHttpxTransport(
        httpx.MockTransport(direct_handler),
        policy,
        provider_id="twifork",
        tenant_id="t1",
    )

    async with httpx.AsyncClient(transport=transport) as client:
        resp = await client.post("https://api.x.com/2/tweets/search/recent", content=b'{"q":"ai"}')

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert direct_calls == 0
    assert len(loopback_proxy.received_requests) == 1
    req = loopback_proxy.received_requests[0]
    assert req["method"] == "POST"
    assert req["target_url"] == "https://api.x.com/2/tweets/search/recent"
    assert req["content_length"] == "10"
    assert req["proxy_authorization"].startswith("Aiagent connector_control:permit_t1_POST_api.x.com_1")


@pytest.mark.asyncio
async def test_forward_proxy_missing_or_empty_permit_fails_closed(
    loopback_proxy: _LoopbackSentinelProxy,
) -> None:
    policy_no_issuer = SentinelEgressPolicy(
        egress_proxy_url=loopback_proxy.proxy_url,
        permit_issuer=None,
        require_forward_proxy=True,
    )
    transport = SentinelHttpxTransport(
        httpx.MockTransport(lambda _r: httpx.Response(200)),
        policy_no_issuer,
        provider_id="twifork",
        tenant_id="t1",
    )
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(XProviderError) as exc_info:
            await client.get("https://x.com/i/api/graphql/test")
    assert exc_info.value.code == XErrorCode.SENTINEL_DENIED
    assert loopback_proxy.received_requests == []

    policy_empty_issuer = SentinelEgressPolicy(
        egress_proxy_url=loopback_proxy.proxy_url,
        permit_issuer=lambda _t, _m, _h, _p: "",
        require_forward_proxy=True,
    )
    transport2 = SentinelHttpxTransport(
        httpx.MockTransport(lambda _r: httpx.Response(200)),
        policy_empty_issuer,
        provider_id="twifork",
        tenant_id="t1",
    )
    async with httpx.AsyncClient(transport=transport2) as client:
        with pytest.raises(XProviderError) as exc_empty:
            await client.get("https://x.com/i/api/graphql/test")
    assert exc_empty.value.code == XErrorCode.SENTINEL_DENIED
    assert loopback_proxy.received_requests == []


@pytest.mark.asyncio
async def test_forward_proxy_replayed_permit_denied_as_sentinel_denied(
    loopback_proxy: _LoopbackSentinelProxy,
) -> None:
    loopback_proxy.valid_permits.add("static_single_use_permit")
    policy = SentinelEgressPolicy(
        egress_proxy_url=loopback_proxy.proxy_url,
        permit_issuer=lambda _t, _m, _h, _p: "static_single_use_permit",
        require_forward_proxy=True,
    )
    transport = SentinelHttpxTransport(
        httpx.MockTransport(lambda _r: httpx.Response(200)),
        policy,
        provider_id="twifork",
        tenant_id="t1",
    )
    async with httpx.AsyncClient(transport=transport) as client:
        first = await client.get("https://api.x.com/2/users/me")
        assert first.status_code == 200
        with pytest.raises(XProviderError) as exc_replay:
            await client.get("https://api.x.com/2/users/me")
    assert exc_replay.value.code == XErrorCode.SENTINEL_DENIED
    assert exc_replay.value.http_status == 403


@pytest.mark.asyncio
async def test_forward_proxy_redirect_hop_mints_fresh_permit_and_blocks_disallowed_target(
    loopback_proxy: _LoopbackSentinelProxy,
) -> None:
    issued: list[tuple[str, str, str]] = []

    def issue_permit(_tenant_id: str, method: str, host: str, path: str) -> str:
        token = f"hop_{len(issued) + 1}_{host}"
        issued.append((method, host, path))
        loopback_proxy.valid_permits.add(token)
        return token

    loopback_proxy.route_responses["https://x.com/old"] = (
        302,
        [("Location", "https://api.x.com/new")],
        b"",
    )
    loopback_proxy.route_responses["https://api.x.com/new"] = (
        200,
        [("Content-Type", "application/json")],
        b'{"redirected":true}',
    )
    loopback_proxy.route_responses["https://x.com/evil-redirect"] = (
        302,
        [("Location", "https://evil.example/steal")],
        b"",
    )

    policy = SentinelEgressPolicy(
        egress_proxy_url=loopback_proxy.proxy_url,
        permit_issuer=issue_permit,
        require_forward_proxy=True,
    )
    transport = SentinelHttpxTransport(
        httpx.MockTransport(lambda _r: httpx.Response(200)),
        policy,
        provider_id="twifork",
        tenant_id="t1",
    )

    async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
        resp = await client.get("https://x.com/old")
        assert resp.status_code == 200
        assert resp.json() == {"redirected": True}
        assert issued == [("GET", "x.com", "/old"), ("GET", "api.x.com", "/new")]

        with pytest.raises(XProviderError) as exc_evil:
            await client.get("https://x.com/evil-redirect")
        assert exc_evil.value.code == XErrorCode.SENTINEL_DENIED
        # Hop 2 to evil.example was blocked before minting a permit or contacting the proxy.
        assert len(issued) == 3


@pytest.mark.asyncio
async def test_require_forward_proxy_without_url_fails_closed_with_zero_direct_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    direct_calls = 0

    def direct_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal direct_calls
        direct_calls += 1
        return httpx.Response(200)

    policy = SentinelEgressPolicy(
        egress_proxy_url=None,
        permit_issuer=lambda _t, _m, _h, _p: "p1",
        require_forward_proxy=True,
    )
    transport = SentinelHttpxTransport(
        httpx.MockTransport(direct_handler),
        policy,
        provider_id="twifork",
        tenant_id="t1",
    )
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(XProviderError) as exc_info:
            await client.get("https://api.x.com/2/tweets")
    assert exc_info.value.code == XErrorCode.SENTINEL_DENIED
    assert direct_calls == 0

    # Production profile auto-enforces forward proxy on real AsyncHTTPTransport (zero direct fallback).
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    prod_policy = SentinelEgressPolicy(egress_proxy_url=None, permit_issuer=None, require_forward_proxy=False)
    prod_transport = SentinelHttpxTransport(
        httpx.AsyncHTTPTransport(),
        prod_policy,
        provider_id="twifork",
        tenant_id="t1",
    )
    async with httpx.AsyncClient(transport=prod_transport) as client:
        with pytest.raises(XProviderError) as exc_prod:
            await client.get("https://api.x.com/2/tweets")
    assert exc_prod.value.code == XErrorCode.SENTINEL_DENIED
