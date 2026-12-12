"""Comprehensive tests for R10-01 (Multi-hop Proxy Trust Hardening) and R10-04 (Ingress Resource & Abuse Protection)."""

from __future__ import annotations

import concurrent.futures
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import uvicorn
import yaml
from aiagent_api.app import create_app
from aiagent_api.connectivity import (
    ConnectivityASGIMiddleware,
    ForwardedHeaderError,
    SlidingWindowRateLimiter,
    SQLiteSlidingWindowRateLimiter,
    create_rate_limiter,
    resolve_trusted_forwarded_context,
    validate_host_header,
    validate_same_origin,
)
from aiagent_core import config
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel as _R10R2BaseModel
from starlette.datastructures import Headers

REPO_ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_port(port: int, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"Port {port} did not open within {timeout}s")


def _make_fake_request(
    *,
    scheme: str = "http",
    host: str = "127.0.0.1:8080",
    path: str = "/.well-known/aiagent-md",
    client_host: str = "127.0.0.1",
    headers: list[tuple[str, str]] | dict[str, str] | None = None,
) -> Any:
    raw_list: list[tuple[str, str]] = [("host", host)]
    if isinstance(headers, dict):
        raw_list.extend((k.lower(), v) for k, v in headers.items())
    elif isinstance(headers, list):
        raw_list.extend((k.lower(), v) for k, v in headers)
    url_host = host.split(":", maxsplit=1)[0] if ":" in host and not host.startswith("[") else host
    url_port: int | None = None
    if ":" in host and not host.startswith("["):
        p_str = host.rsplit(":", 1)[1]
        if p_str.isdigit():
            url_port = int(p_str)
    return SimpleNamespace(
        url=SimpleNamespace(scheme=scheme, hostname=url_host, port=url_port, path=path),
        headers=Headers(raw=[(k.encode("latin-1"), v.encode("latin-1")) for k, v in raw_list]),
        client=SimpleNamespace(host=client_host, port=54321),
    )


class _FakeSessionDb:
    def __init__(self) -> None:
        self.sessions: dict[bytes, dict[str, Any]] = {}

    def one(self, sql: str, params: tuple[Any, ...]) -> dict[str, Any] | None:
        if "create_web_session" in sql:
            _tok_sha, _sess_id, sess_sha, csrf_tok, ttl_s = params
            row = {
                "tenant_id": "t-r10",
                "user_id": "u-r10",
                "workspace_id": "w-r10",
                "csrf_token": csrf_tok,
                "expires_at": datetime.now(UTC) + timedelta(seconds=int(ttl_s)),
            }
            self.sessions[sess_sha] = row
            return row
        if "resolve_web_session" in sql:
            return self.sessions.get(params[0])
        if "revoke_web_session" in sql:
            self.sessions.pop(params[0], None)
            return {"revoked": True}
        return None

    def close(self) -> None:
        return None


# ---------------------------------------------------------------------------
# 1. R10-01 Config, Host Validation, and Trusted Forwarded Resolution
# ---------------------------------------------------------------------------


def test_r10_01_public_origin_rejects_quick_tunnel_and_cidrs_reject_zero_prefix() -> None:
    for quick in (
        "https://random-sub.trycloudflare.com",
        "https://trycloudflare.com",
        "https://UPPER.TRYCLOUDFLARE.COM/",
        "http://demo.trycloudflare.com:8080",
    ):
        with pytest.raises(config.ConfigError, match="trycloudflare"):
            config.public_origin({"AIAGENT_PUBLIC_ORIGIN": quick})

    # IPv4 /0 and IPv6 /0 CIDRs must always be rejected
    for bad_cidr in ("0.0.0.0/0", "10.0.0.0/0", "::/0", "2001:db8::/0", "127.0.0.1/32,0.0.0.0/0", "127.0.0.1/32,::/0"):
        with pytest.raises(config.ConfigError):
            config.trusted_proxy_cidrs({"AIAGENT_TRUSTED_PROXY_CIDRS": bad_cidr})


def test_r10_01_validate_host_header_enforces_allowed_hosts_without_public_origin() -> None:
    env = {
        "AIAGENT_ALLOWED_HOSTS": "allowed.example.com, alt.example.com:8443",
        "AIAGENT_TRUSTED_PROXY_CIDRS": "127.0.0.1/32",
    }
    # Matching allowed host succeeds even when AIAGENT_PUBLIC_ORIGIN is unset
    req_ok = _make_fake_request(scheme="https", host="allowed.example.com", client_host="127.0.0.1")
    assert validate_host_header(req_ok, env=env) == (True, None)

    req_ok_port = _make_fake_request(scheme="https", host="alt.example.com:8443", client_host="127.0.0.1")
    assert validate_host_header(req_ok_port, env=env) == (True, None)

    # Non-matching host fails closed with HOST_HEADER_MISMATCH
    req_bad = _make_fake_request(scheme="https", host="evil.example.com", client_host="127.0.0.1")
    assert validate_host_header(req_bad, env=env) == (False, "HOST_HEADER_MISMATCH")

    # Wrong port on explicit host:port entry fails closed
    req_bad_port = _make_fake_request(scheme="https", host="alt.example.com:443", client_host="127.0.0.1")
    assert validate_host_header(req_bad_port, env=env) == (False, "HOST_HEADER_MISMATCH")


def test_r10_01_rightmost_trusted_hop_and_conflicting_forwarded_headers_fail_closed() -> None:
    env = {"AIAGENT_TRUSTED_PROXY_CIDRS": "127.0.0.1/32,172.16.0.0/12"}

    # Rightmost trusted-hop RFC 7239 Forwarded ignores client-prepended untrusted entry
    req_multi_fwd = _make_fake_request(
        scheme="http",
        host="api:8080",
        client_host="172.18.0.2",
        headers={
            "forwarded": (
                'for=1.2.3.4;proto=http;host="spoofed.evil", for=198.51.100.7;proto=https;host="ai.example.com"'
            )
        },
    )
    eff = resolve_trusted_forwarded_context(req_multi_fwd, env=env)
    assert eff.trusted_proxy is True
    assert eff.scheme == "https"
    assert eff.host == "ai.example.com"
    assert eff.port == 443
    assert eff.client_ip == "198.51.100.7"

    # Consistent repeated X-Forwarded-Proto succeeds (rightmost)
    req_consistent = _make_fake_request(
        scheme="http",
        host="ai.example.com",
        client_host="172.18.0.2",
        headers={"x-forwarded-proto": "https, https", "x-forwarded-host": "ai.example.com, ai.example.com"},
    )
    eff_ok = resolve_trusted_forwarded_context(req_consistent, env=env)
    assert eff_ok.scheme == "https"
    assert eff_ok.host == "ai.example.com"

    # Conflicting X-Forwarded-Proto values (comma-separated or duplicate header lines) fail closed
    for bad_headers in (
        {"x-forwarded-proto": "http, https"},
        [("x-forwarded-proto", "http"), ("x-forwarded-proto", "https")],
        {"x-forwarded-host": "evil.example, ai.example.com"},
        [("x-forwarded-host", "evil.example"), ("x-forwarded-host", "ai.example.com")],
        {"x-forwarded-proto": "https", "forwarded": "for=198.51.100.7;proto=http"},
        {"x-forwarded-host": "ai.example.com", "forwarded": 'for=198.51.100.7;host="evil.example"'},
        {"x-forwarded-proto": "javascript"},
        {"x-forwarded-host": "evil.example/path"},
        {"forwarded": "not-valid-forwarded"},
    ):
        hdrs = (
            [("origin", "https://ai.example.com"), *bad_headers]
            if isinstance(bad_headers, list)
            else {"origin": "https://ai.example.com", **bad_headers}
        )
        req_conflict = _make_fake_request(
            scheme="http",
            host="ai.example.com",
            client_host="172.18.0.2",
            headers=hdrs,
        )
        with pytest.raises(ForwardedHeaderError):
            resolve_trusted_forwarded_context(req_conflict, env=env)
        assert validate_same_origin(req_conflict, require_origin=True, env=env) is False
        ok_host, err_host = validate_host_header(req_conflict, "https://ai.example.com", env=env)
        assert ok_host is False and err_host is not None

    # Untrusted peer sending spoofed/conflicting forwarded headers: headers are completely discarded
    req_untrusted = _make_fake_request(
        scheme="http",
        host="127.0.0.1:8080",
        client_host="203.0.113.55",
        headers={
            "x-forwarded-proto": "http, https",
            "x-forwarded-host": "evil.example, ai.example.com",
            "x-forwarded-for": "10.0.0.1",
        },
    )
    eff_untrusted = resolve_trusted_forwarded_context(req_untrusted, env=env)
    assert eff_untrusted.trusted_proxy is False
    assert eff_untrusted.scheme == "http"
    assert eff_untrusted.host == "127.0.0.1"
    assert eff_untrusted.port == 8080
    assert eff_untrusted.client_ip == "203.0.113.55"


@pytest.mark.asyncio
async def test_r10_01_production_startup_requires_public_origin_for_non_local_ingress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_INGRESS_MODE", "reverse_proxy")
    monkeypatch.delenv("AIAGENT_PUBLIC_ORIGIN", raising=False)

    app = create_app(db=_FakeSessionDb(), storage_key_ring=object())  # type: ignore[arg-type]
    with pytest.raises(config.ConfigError, match="AIAGENT_PUBLIC_ORIGIN"):
        async with app.router.lifespan_context(app):
            pass

    # Setting AIAGENT_PUBLIC_ORIGIN allows startup cleanly
    monkeypatch.setenv("AIAGENT_PUBLIC_ORIGIN", "https://ai.example.com")
    app_ok = create_app(db=_FakeSessionDb(), storage_key_ring=object())  # type: ignore[arg-type]
    async with app_ok.router.lifespan_context(app_ok):
        pass

    # local_only ingress mode does not require AIAGENT_PUBLIC_ORIGIN
    monkeypatch.setenv("AIAGENT_INGRESS_MODE", "local_only")
    monkeypatch.delenv("AIAGENT_PUBLIC_ORIGIN", raising=False)
    app_local = create_app(db=_FakeSessionDb(), storage_key_ring=object())  # type: ignore[arg-type]
    async with app_local.router.lifespan_context(app_local):
        pass


@pytest.mark.asyncio
async def test_r10_01_delete_cookie_matches_set_cookie_attributes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.setenv("AIAGENT_TRUSTED_PROXY_CIDRS", "127.0.0.1/32,172.16.0.0/12")
    monkeypatch.setenv("AIAGENT_PUBLIC_ORIGIN", "https://ai.example.com")
    monkeypatch.setenv("AIAGENT_RATE_LIMIT_RPM", "0")

    fake_db = _FakeSessionDb()
    app = create_app(db=fake_db)  # type: ignore[arg-type]
    transport = httpx.ASGITransport(app=app, client=("172.18.0.2", 55555))

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url="http://api") as cli:
            create_resp = await cli.post(
                "/v1/auth/session",
                json={"token": "dev-token-r10"},
                headers={
                    "Host": "ai.example.com",
                    "X-Forwarded-Proto": "https",
                    "Origin": "https://ai.example.com",
                },
            )
            assert create_resp.status_code == 201
            csrf_tok = create_resp.json()["csrfToken"]
            set_hdr = create_resp.headers["set-cookie"]
            assert "Secure" in set_hdr and "HttpOnly" in set_hdr and "SameSite=lax" in set_hdr
            cookie_val = set_hdr.split("aiagent_session=", 1)[1].split(";", 1)[0]

            del_resp = await cli.delete(
                "/v1/auth/session",
                headers={
                    "Host": "ai.example.com",
                    "X-Forwarded-Proto": "https",
                    "Origin": "https://ai.example.com",
                    "X-CSRF-Token": csrf_tok,
                    "Cookie": f"aiagent_session={cookie_val}",
                },
            )
            assert del_resp.status_code == 200
            del_hdr = del_resp.headers["set-cookie"]
            assert "aiagent_session=" in del_hdr
            assert "Secure" in del_hdr
            assert "HttpOnly" in del_hdr
            assert "SameSite=lax" in del_hdr


def test_r10_01_ingress_templates_hardening_invariants() -> None:
    nginx_tpl = (REPO_ROOT / "deploy" / "ingress" / "edge" / "nginx.conf.template").read_text(encoding="utf-8")
    assert "geo $remote_addr $aiagent_trusted_upstream" in nginx_tpl
    assert "${AIAGENT_EDGE_TRUSTED_PROXY_CIDR}" in nginx_tpl
    assert "$aiagent_effective_proto" in nginx_tpl
    assert "$aiagent_effective_xff" in nginx_tpl
    assert "$aiagent_effective_xfh" in nginx_tpl

    caddy_tpl = (REPO_ROOT / "deploy" / "ingress" / "edge" / "Caddyfile.template").read_text(encoding="utf-8")
    assert "trusted_proxies static {$AIAGENT_EDGE_TRUSTED_PROXY_CIDR:" in caddy_tpl
    assert "trusted_proxies_strict" in caddy_tpl
    assert "header_up X-Forwarded-Proto" not in caddy_tpl
    assert "header_up X-Forwarded-For" not in caddy_tpl

    traefik_yml = yaml.safe_load(
        (REPO_ROOT / "deploy" / "ingress" / "reverse-proxy" / "traefik" / "dynamic.yml").read_text(encoding="utf-8")
    )
    req_hdrs = traefik_yml["http"]["middlewares"]["aiagent-headers"]["headers"]["customRequestHeaders"]
    assert req_hdrs["X-Forwarded-Proto"] == "https"
    assert req_hdrs["X-Forwarded-Host"] == "ai.example.com"
    assert req_hdrs["Forwarded"] == ""

    traefik_readme = (REPO_ROOT / "deploy" / "ingress" / "reverse-proxy" / "traefik" / "README.md").read_text(
        encoding="utf-8"
    )
    assert "forwardedHeaders" in traefik_readme
    assert "insecure: false" in traefik_readme

    compose_edge = (REPO_ROOT / "deploy" / "compose" / "compose.edge-l7.yaml").read_text(encoding="utf-8")
    assert "AIAGENT_EDGE_TRUSTED_PROXY_CIDR" in compose_edge


# ---------------------------------------------------------------------------
# 2. R10-04 Streaming Body Limit (413 without Content-Length) & SSE Preservation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r10_04_chunked_streaming_body_limit_413_without_content_length_and_sse_preserved() -> None:
    env = {
        "AIAGENT_MAX_REQUEST_BYTES": "128",
        "AIAGENT_RATE_LIMIT_RPM": "0",
    }
    app = FastAPI()
    app.add_middleware(ConnectivityASGIMiddleware, env=env)

    @app.post("/v1/upload")
    async def upload(request: Request) -> JSONResponse:
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
        return JSONResponse({"receivedBytes": total})

    @app.get("/v1/sse")
    async def sse_endpoint() -> StreamingResponse:
        async def gen() -> AsyncIterator[bytes]:
            yield b"event: ping\ndata: 1\n\n"
            yield b"event: ping\ndata: 2\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 55555))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as cli:
        # 1. Chunked upload within limit (NO Content-Length header) succeeds
        async def small_chunks() -> AsyncIterator[bytes]:
            yield b"a" * 64
            yield b"b" * 64

        r_ok = await cli.post("/v1/upload", content=small_chunks())
        assert r_ok.status_code == 200
        assert r_ok.json() == {"receivedBytes": 128}

        # 2. Chunked upload exceeding 128 bytes (NO Content-Length header) -> 413 without reading all chunks
        chunks_yielded = 0

        async def huge_chunks() -> AsyncIterator[bytes]:
            nonlocal chunks_yielded
            for _ in range(100):
                chunks_yielded += 1
                yield b"x" * 64

        r_big = await cli.post("/v1/upload", content=huge_chunks())
        assert r_big.status_code == 413
        assert r_big.json() == {"error": "PAYLOAD_TOO_LARGE", "maxBytes": 128}
        # Must abort immediately once 3rd 64-byte chunk crosses 128 bytes (never buffers all 100 chunks)
        assert chunks_yielded <= 4

        # 3. Lying Content-Length (claims 10 bytes, actually streams 200 bytes) -> 413
        async def lying_chunks() -> AsyncIterator[bytes]:
            yield b"z" * 100
            yield b"z" * 100

        r_lie = await cli.post("/v1/upload", content=lying_chunks(), headers={"Content-Length": "10"})
        assert r_lie.status_code == 413
        assert r_lie.json()["error"] == "PAYLOAD_TOO_LARGE"

        # 4. SSE streaming works through ConnectivityASGIMiddleware without buffering issues
        r_sse = await cli.get("/v1/sse")
        assert r_sse.status_code == 200
        assert "event: ping\ndata: 1\n\n" in r_sse.text
        assert "event: ping\ndata: 2\n\n" in r_sse.text


# ---------------------------------------------------------------------------
# 3. R10-04 Rate Limiter: Eviction Resistance, Concurrency Atomicity, Multi-Worker SQLite
# ---------------------------------------------------------------------------


def test_r10_04_rate_limiter_eviction_bypass_resistance_and_flood_saturation() -> None:
    limiter = SlidingWindowRateLimiter(window_seconds=60.0, max_tracked_keys=5)
    t0 = 1000.0

    # Attacker exhausts limit=2 -> becomes an active offending key
    assert limiter.allow("203.0.113.99", limit=2, now=t0) == (True, 0)
    assert limiter.allow("203.0.113.99", limit=2, now=t0 + 0.1) == (True, 0)
    allowed, retry = limiter.allow("203.0.113.99", limit=2, now=t0 + 0.2)
    assert allowed is False and retry >= 1

    # Attacker floods 25 distinct spoofed/new IPs (1 request each) trying to evict 203.0.113.99
    for i in range(25):
        ok, _ = limiter.allow(f"198.51.100.{i}", limit=2, now=t0 + 0.5 + i * 0.01)
        assert ok is True

    # Memory remains strictly bounded and offending key was NEVER evicted
    assert len(limiter._buckets) <= 5
    allowed_after, _ = limiter.allow("203.0.113.99", limit=2, now=t0 + 1.0)
    assert allowed_after is False

    # High-cardinality saturation: fill ALL 5 slots with active offending keys
    limiter.reset()
    for i in range(5):
        ip = f"198.51.100.{i}"
        assert limiter.allow(ip, limit=2, now=t0)[0] is True
        assert limiter.allow(ip, limit=2, now=t0 + 0.1)[0] is True
        assert limiter.allow(ip, limit=2, now=t0 + 0.2)[0] is False

    # 6th brand-new IP fails closed rather than evicting an offending key or growing unboundedly
    assert limiter.allow("198.51.100.250", limit=2, now=t0 + 0.3)[0] is False
    assert len(limiter._buckets) == 5

    # After window expires, stale keys are pruned and requests succeed again
    assert limiter.allow("198.51.100.250", limit=2, now=t0 + 61.0)[0] is True


def test_r10_04_rate_limiter_thread_concurrency_atomicity() -> None:
    limiter = SlidingWindowRateLimiter(window_seconds=60.0, max_tracked_keys=100)
    barrier = threading.Barrier(16)

    def hit() -> bool:
        barrier.wait()
        ok, _ = limiter.allow("203.0.113.42", limit=10, now=5000.0)
        return ok

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(lambda _: hit(), range(16)))

    assert results.count(True) == 10
    assert results.count(False) == 6


def test_r10_04_sqlite_rate_limiter_multi_worker_consistency(tmp_path: Path) -> None:
    db_file = tmp_path / "rate_limit.sqlite3"
    # Verify factory selects SQLiteSlidingWindowRateLimiter when AIAGENT_RATE_LIMIT_STORE_PATH is set
    rl = create_rate_limiter(env={"AIAGENT_RATE_LIMIT_STORE_PATH": str(db_file)})
    assert isinstance(rl, SQLiteSlidingWindowRateLimiter)
    rl.close()

    # Spawn 2 separate OS worker processes hitting the same shared SQLite store concurrently with limit=5
    worker_code = (
        "import sys, time\n"
        "from aiagent_api.connectivity import SQLiteSlidingWindowRateLimiter\n"
        "rl = SQLiteSlidingWindowRateLimiter(sys.argv[1], window_seconds=60.0, max_tracked_keys=100)\n"
        "allowed = 0\n"
        "for _ in range(6):\n"
        "    ok, _ = rl.allow('203.0.113.77', limit=5)\n"
        "    if ok:\n"
        "        allowed += 1\n"
        "rl.close()\n"
        "print(allowed)\n"
    )
    p1 = subprocess.Popen(
        [sys.executable, "-c", worker_code, str(db_file)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    p2 = subprocess.Popen(
        [sys.executable, "-c", worker_code, str(db_file)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out1, err1 = p1.communicate(timeout=15)
    out2, err2 = p2.communicate(timeout=15)
    assert p1.returncode == 0, err1
    assert p2.returncode == 0, err2
    total_allowed = int(out1.strip()) + int(out2.strip())
    assert total_allowed == 5


# ---------------------------------------------------------------------------
# 4. Live Multi-Hop E2E: Client -> TLS Reverse Proxy (Nginx) -> Edge (Nginx) -> FastAPI
#    and Direct Client -> Edge (Nginx) -> FastAPI anti-spoofing
# ---------------------------------------------------------------------------


def test_r10_e2e_multihop_nginx_tls_proxy_to_edge_to_api_and_direct_spoofing_blocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nginx_bin = shutil.which("nginx") or ("/usr/sbin/nginx" if Path("/usr/sbin/nginx").is_file() else None)
    openssl_bin = shutil.which("openssl")
    if not nginx_bin or not openssl_bin:
        pytest.skip("nginx and openssl are required for live multi-hop E2E test")

    api_port = _free_port()
    edge_port = _free_port()
    edge_untrusted_port = _free_port()
    tls_proxy_port = _free_port()

    # Self-signed TLS cert for reverse proxy
    cert_path = tmp_path / "fullchain.pem"
    key_path = tmp_path / "privkey.pem"
    subprocess.run(
        [
            openssl_bin,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "1",
            "-subj",
            "/CN=ai.example.com",
        ],
        check=True,
        capture_output=True,
    )

    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.setenv("AIAGENT_PUBLIC_ORIGIN", "https://ai.example.com")
    monkeypatch.setenv("AIAGENT_TRUSTED_PROXY_CIDRS", "127.0.0.1/32,::1/128")
    monkeypatch.setenv("AIAGENT_RATE_LIMIT_RPM", "10")

    fake_db = _FakeSessionDb()
    api_app = create_app(db=fake_db)  # type: ignore[arg-type]

    @api_app.get("/v1/r10-sse")
    async def r10_sse() -> StreamingResponse:
        async def gen() -> AsyncIterator[bytes]:
            yield b"event: hello\ndata: multihop\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    @api_app.get("/v1/r10-inspect")
    async def r10_inspect(request: Request) -> JSONResponse:
        eff = resolve_trusted_forwarded_context(request)
        return JSONResponse(
            {
                "scheme": eff.scheme,
                "host": eff.host,
                "port": eff.port,
                "clientIp": eff.client_ip,
                "origin": eff.origin,
                "xff": request.headers.get("x-forwarded-for"),
                "xfp": request.headers.get("x-forwarded-proto"),
            }
        )

    uv_config = uvicorn.Config(api_app, host="127.0.0.1", port=api_port, log_level="warning")
    server = uvicorn.Server(uv_config)
    api_thread = threading.Thread(target=server.run, daemon=True)
    api_thread.start()

    # Render Edge Nginx (trusted upstream = 127.0.0.1/32 for multi-hop TLS proxy)
    edge_tpl = (REPO_ROOT / "deploy" / "ingress" / "edge" / "nginx.conf.template").read_text(encoding="utf-8")
    edge_trusted_conf = (
        edge_tpl.replace("listen 8080;", f"listen 127.0.0.1:{edge_port};")
        .replace("${AIAGENT_API_UPSTREAM}", f"http://127.0.0.1:{api_port}")
        .replace("${AIAGENT_DEVICE_GATEWAY_UPSTREAM}", f"http://127.0.0.1:{api_port}")
        .replace("${AIAGENT_EDGE_TRUSTED_PROXY_CIDR}", "127.0.0.1/32")
    )
    edge_trusted_inc = tmp_path / "edge-trusted.conf"
    edge_trusted_inc.write_text(edge_trusted_conf, encoding="utf-8")
    edge_trusted_wrapper = tmp_path / "nginx-edge-trusted.conf"
    edge_trusted_wrapper.write_text(
        f"daemon off;\npid {tmp_path}/edge-t.pid;\nerror_log {tmp_path}/edge-t.err;\n"
        "events { worker_connections 64; }\n"
        "http {\n"
        f"  client_body_temp_path {tmp_path}/body1;\n"
        f"  proxy_temp_path {tmp_path}/proxy1;\n"
        f"  fastcgi_temp_path {tmp_path}/fastcgi1;\n"
        f"  uwsgi_temp_path {tmp_path}/uwsgi1;\n"
        f"  scgi_temp_path {tmp_path}/scgi1;\n"
        f"  access_log {tmp_path}/edge-t.access;\n"
        f"  include {edge_trusted_inc};\n"
        "}\n",
        encoding="utf-8",
    )

    # Render second Edge Nginx (trusted upstream = 198.51.100.0/24 -> 127.0.0.1 is UNTRUSTED!)
    edge_untrusted_conf = (
        edge_tpl.replace("listen 8080;", f"listen 127.0.0.1:{edge_untrusted_port};")
        .replace("${AIAGENT_API_UPSTREAM}", f"http://127.0.0.1:{api_port}")
        .replace("${AIAGENT_DEVICE_GATEWAY_UPSTREAM}", f"http://127.0.0.1:{api_port}")
        .replace("${AIAGENT_EDGE_TRUSTED_PROXY_CIDR}", "198.51.100.0/24")
    )
    edge_untrusted_inc = tmp_path / "edge-untrusted.conf"
    edge_untrusted_inc.write_text(edge_untrusted_conf, encoding="utf-8")
    edge_untrusted_wrapper = tmp_path / "nginx-edge-untrusted.conf"
    edge_untrusted_wrapper.write_text(
        f"daemon off;\npid {tmp_path}/edge-u.pid;\nerror_log {tmp_path}/edge-u.err;\n"
        "events { worker_connections 64; }\n"
        "http {\n"
        f"  client_body_temp_path {tmp_path}/body2;\n"
        f"  proxy_temp_path {tmp_path}/proxy2;\n"
        f"  fastcgi_temp_path {tmp_path}/fastcgi2;\n"
        f"  uwsgi_temp_path {tmp_path}/uwsgi2;\n"
        f"  scgi_temp_path {tmp_path}/scgi2;\n"
        f"  access_log {tmp_path}/edge-u.access;\n"
        f"  include {edge_untrusted_inc};\n"
        "}\n",
        encoding="utf-8",
    )

    # Render TLS Reverse Proxy Nginx (from deploy/ingress/reverse-proxy/nginx/aiagent.conf)
    rp_tpl = (REPO_ROOT / "deploy" / "ingress" / "reverse-proxy" / "nginx" / "aiagent.conf").read_text(encoding="utf-8")
    rp_conf = (
        rp_tpl.replace("/etc/letsencrypt/live/ai.example.com/fullchain.pem", str(cert_path))
        .replace("/etc/letsencrypt/live/ai.example.com/privkey.pem", str(key_path))
        .replace("listen 80;", f"listen 127.0.0.1:{_free_port()};")
        .replace("listen [::]:80;", "# ipv6 disabled in test")
        .replace("listen 443 ssl http2;", f"listen 127.0.0.1:{tls_proxy_port} ssl;")
        .replace("listen [::]:443 ssl http2;", "# ipv6 disabled in test")
        .replace("proxy_pass http://127.0.0.1:8080;", f"proxy_pass http://127.0.0.1:{edge_port};")
    )
    rp_inc = tmp_path / "rp.conf"
    rp_inc.write_text(rp_conf, encoding="utf-8")
    rp_wrapper = tmp_path / "nginx-rp.conf"
    rp_wrapper.write_text(
        f"daemon off;\npid {tmp_path}/rp.pid;\nerror_log {tmp_path}/rp.err;\n"
        "events { worker_connections 64; }\n"
        "http {\n"
        f"  client_body_temp_path {tmp_path}/body3;\n"
        f"  proxy_temp_path {tmp_path}/proxy3;\n"
        f"  fastcgi_temp_path {tmp_path}/fastcgi3;\n"
        f"  uwsgi_temp_path {tmp_path}/uwsgi3;\n"
        f"  scgi_temp_path {tmp_path}/scgi3;\n"
        f"  access_log {tmp_path}/rp.access;\n"
        f"  include {rp_inc};\n"
        "}\n",
        encoding="utf-8",
    )

    procs: list[subprocess.Popen[str]] = []
    try:
        _wait_for_port(api_port)
        for cfg in (edge_trusted_wrapper, edge_untrusted_wrapper, rp_wrapper):
            procs.append(
                subprocess.Popen([nginx_bin, "-c", str(cfg)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            )
        _wait_for_port(edge_port)
        _wait_for_port(edge_untrusted_port)
        _wait_for_port(tls_proxy_port)

        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE

        # --- Part A: Multi-hop Client -> TLS Proxy (Nginx) -> Edge (Nginx) -> FastAPI ---
        with httpx.Client(verify=ssl_ctx, base_url=f"https://127.0.0.1:{tls_proxy_port}", timeout=5.0) as cli:
            # 1. HTTPS origin preserved through 2 Nginx hops
            r_insp = cli.get("/v1/r10-inspect", headers={"Host": "ai.example.com"})
            assert r_insp.status_code == 200
            insp = r_insp.json()
            assert insp["scheme"] == "https"
            assert insp["host"] == "ai.example.com"
            assert insp["port"] == 443
            assert insp["origin"] == "https://ai.example.com"

            # 2. Cookie + CSRF flow over multi-hop TLS proxy -> Edge -> API
            r_sess = cli.post(
                "/v1/auth/session",
                json={"token": "multihop-secret-token"},
                headers={"Host": "ai.example.com", "Origin": "https://ai.example.com"},
            )
            assert r_sess.status_code == 201
            csrf = r_sess.json()["csrfToken"]
            set_cookie = r_sess.headers["set-cookie"]
            assert "Secure" in set_cookie and "HttpOnly" in set_cookie and "SameSite=lax" in set_cookie
            cookie_val = set_cookie.split("aiagent_session=", 1)[1].split(";", 1)[0]

            r_del = cli.delete(
                "/v1/auth/session",
                headers={
                    "Host": "ai.example.com",
                    "Origin": "https://ai.example.com",
                    "X-CSRF-Token": csrf,
                    "Cookie": f"aiagent_session={cookie_val}",
                },
            )
            assert r_del.status_code == 200
            del_cookie = r_del.headers["set-cookie"]
            assert "Secure" in del_cookie and "HttpOnly" in del_cookie and "SameSite=lax" in del_cookie

            # 3. SSE streaming through TLS Proxy -> Edge -> API
            r_sse = cli.get("/v1/r10-sse", headers={"Host": "ai.example.com"})
            assert r_sse.status_code == 200
            assert "event: hello\ndata: multihop\n\n" in r_sse.text
            assert r_sse.headers.get("x-accel-buffering") == "no"

            # 4. Per-client-IP rate limiting triggers 429 after 10 total requests
            got_429 = False
            for _ in range(12):
                rr = cli.get("/.well-known/aiagent-md", headers={"Host": "ai.example.com"})
                if rr.status_code == 429:
                    got_429 = True
                    break
            assert got_429 is True

        # --- Part B: Direct Client -> Edge (Nginx, untrusted peer) -> FastAPI ---
        # Client spoofs X-Forwarded-Proto: https and X-Forwarded-For: 198.51.100.88.
        # Because 127.0.0.1 is NOT in edge's AIAGENT_EDGE_TRUSTED_PROXY_CIDR (198.51.100.0/24),
        # Edge MUST strip/overwrite them with http and 127.0.0.1 -> API rejects with 421 (port 80 != 443)!
        with httpx.Client(base_url=f"http://127.0.0.1:{edge_untrusted_port}", timeout=5.0) as raw_cli:
            r_spoof = raw_cli.get(
                "/v1/r10-inspect",
                headers={
                    "Host": "ai.example.com",
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-For": "198.51.100.88",
                    "X-Forwarded-Host": "ai.example.com",
                },
            )
            # Edge overwrote X-Forwarded-Proto to http (port 80), which fails AIAGENT_PUBLIC_ORIGIN (https:443)
            assert r_spoof.status_code == 421
            assert r_spoof.json() == {"error": "HOST_HEADER_MISMATCH"}

            # Even without AIAGENT_PUBLIC_ORIGIN, spoofed XFF/XFP are overwritten by Edge
            monkeypatch.delenv("AIAGENT_PUBLIC_ORIGIN", raising=False)
            monkeypatch.setenv("AIAGENT_RATE_LIMIT_RPM", "0")
            r_direct = raw_cli.get(
                "/v1/r10-inspect",
                headers={
                    "Host": "ai.example.com",
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-For": "198.51.100.88",
                    "X-Forwarded-Host": "spoofed.evil",
                },
            )
            assert r_direct.status_code == 200
            d_data = r_direct.json()
            assert d_data["scheme"] == "http"
            assert d_data["host"] == "ai.example.com"
            assert d_data["clientIp"] == "127.0.0.1"
    finally:
        for p in procs:
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
        server.should_exit = True
        api_thread.join(timeout=5)


class _R10R2Item(_R10R2BaseModel):
    data: str


def test_r10_r2_pydantic_route_chunked_body_returns_413_not_400() -> None:
    """R10-R2-A-P2-01: FastAPI Pydantic body routes must return 413 PAYLOAD_TOO_LARGE, not 400."""
    app = FastAPI()
    env = {"AIAGENT_MAX_REQUEST_BYTES": "128", "AIAGENT_RATE_LIMIT_RPM": "0"}
    app.add_middleware(ConnectivityASGIMiddleware, env=env)

    @app.post("/pydantic-echo")
    async def pydantic_echo(item: _R10R2Item) -> dict[str, int]:
        return {"len": len(item.data)}

    # Send a chunked ASGI request with no Content-Length exceeding 128 bytes
    async def _run() -> list[dict[str, object]]:
        sent: list[dict[str, object]] = []
        payload = b'{"data":"' + b"x" * 200 + b'"}'
        chunks = [payload[:80], payload[80:]]
        idx = 0

        async def _recv() -> dict[str, object]:
            nonlocal idx
            if idx < len(chunks):
                chunk = chunks[idx]
                idx += 1
                return {"type": "http.request", "body": chunk, "more_body": idx < len(chunks)}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send(msg: dict[str, object]) -> None:
            sent.append(msg)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/pydantic-echo",
            "raw_path": b"/pydantic-echo",
            "query_string": b"",
            "headers": [(b"host", b"localhost"), (b"content-type", b"application/json")],
            "client": ("127.0.0.1", 55000),
            "server": ("127.0.0.1", 8000),
        }
        await app(scope, _recv, _send)
        return sent

    import asyncio

    messages = asyncio.run(_run())
    starts = [m for m in messages if m.get("type") == "http.response.start"]
    assert len(starts) == 1
    assert starts[0]["status"] == 413
    body_bytes = b"".join(m.get("body", b"") for m in messages if m.get("type") == "http.response.body")
    assert b"PAYLOAD_TOO_LARGE" in body_bytes


def test_r10_r2_production_middleware_ordering_connectivity_outermost(monkeypatch: pytest.MonkeyPatch) -> None:
    """R10-R2-A-P2-02: ConnectivityASGIMiddleware must run outside production_gate in production."""
    from aiagent_api.app import create_app

    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_PUBLIC_ORIGIN", "https://ai.example.com")
    monkeypatch.setenv("AIAGENT_RATE_LIMIT_RPM", "100")

    class _DummyDb:
        def close(self) -> None:
            pass

    app = create_app(db=_DummyDb())  # type: ignore[arg-type]
    # First middleware in user_middleware is outermost in Starlette
    assert app.user_middleware[0].cls is ConnectivityASGIMiddleware
