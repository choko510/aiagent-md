"""Real TCP EgressProxy + LocalSentinel + ForwardProxyConnectorTransport E2E tests (AI-05)."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import Callable
from hashlib import sha256
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from aiagent_connectors.adapters import BUILTIN_ADAPTERS, GitHubPublicReadonlyAdapter, make_https_json_manifest
from aiagent_connectors.contracts import (
    ConnectorError,
    ConnectorExecutionContext,
    ConnectorScope,
    EgressSecurityError,
    RateLimitSpec,
    canonical_request_digest,
)
from aiagent_connectors.credentials import CredentialVaultCrypto, SecretMaterial
from aiagent_connectors.dispatcher import EgressDestination, ForwardProxyConnectorTransport
from aiagent_connectors.service import ConnectorService
from aiagent_connectors.store import InMemoryConnectorStore
from aiagent_core.control import Claim
from aiagent_gateways.executors import Destination
from aiagent_gateways.sentinel_port import LocalSentinel
from aiagent_sentinel.authority import EgressConfig
from aiagent_sentinel.egress import EgressProxy
from aiagent_sentinel.netpolicy import EgressDenied

SCOPE = ConnectorScope(
    tenant_id="01940000-0000-7000-8000-000000000001",
    owner_user_id="01940000-0000-7000-8000-000000000010",
    workspace_id="01940000-0000-7000-8000-000000000100",
)

_EMPTY_SHA256 = sha256(b"").hexdigest()


@pytest.fixture(autouse=True)
def _test_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")


class _InMemorySentinelAuthority:
    """In-memory single-use Sentinel authority implementing the exact EgressProxy & LocalSentinel contract."""

    def __init__(self) -> None:
        self._permits: dict[str, dict[str, Any]] = {}
        self.authorized_paths: list[str] = []
        self.consumed_permits: list[str] = []
        self.receipts: list[tuple[str, str, str, str]] = []

    def authorize(
        self,
        claim: Claim,
        intent_id: str,
        scheme: str,
        host: str,
        port: int,
        method: str,
        *,
        target_path: str | None = None,
        body_sha256: str | None = None,
    ) -> str:
        token = f"sp_{secrets.token_hex(16)}"
        pid = f"perm_{len(self._permits) + 1}"
        self._permits[token] = {
            "pid": pid,
            "tenant_id": claim.tenant_id,
            "intent_id": intent_id,
            "scheme": scheme,
            "host": host,
            "port": port,
            "method": method,
            "target_path": target_path,
            "body_sha256": body_sha256 or _EMPTY_SHA256,
            "used": False,
        }
        self.authorized_paths.append(f"{method} {scheme}://{host}:{port}{target_path or ''}")
        return token

    def verify_and_consume(
        self,
        token: str,
        scheme: str,
        host: str,
        port: int,
        method: str,
        *,
        target_path: str | None = None,
        body_sha256: str | None = None,
    ) -> tuple[str, str]:
        rec = self._permits.get(token)
        if rec is None:
            raise EgressDenied("PERMIT_UNKNOWN")
        if rec["used"]:
            raise EgressDenied("PERMIT_REUSED")
        if (rec["scheme"], rec["host"], rec["port"], rec["method"]) != (scheme, host, port, method):
            raise EgressDenied("PERMIT_BINDING")
        if rec["target_path"] is not None and rec["target_path"] != target_path:
            raise EgressDenied("PERMIT_PATH_MISMATCH")
        if rec["body_sha256"] and body_sha256 and rec["body_sha256"] != body_sha256:
            raise EgressDenied("PERMIT_BODY_MISMATCH")
        rec["used"] = True
        self.consumed_permits.append(rec["pid"])
        return rec["tenant_id"], rec["pid"]

    def receipt(self, tenant_id: str, pid: str, outcome: str, detail: str, host: str, port: int, ip: str) -> None:
        del port, ip
        self.receipts.append((tenant_id, pid, outcome, detail))


class _FixtureHttpServer:
    """Minimal asyncio HTTP/1.1 fixture server recording all requests & headers."""

    def __init__(self, handler: Callable[[str, str, dict[str, str]], tuple[int, list[tuple[str, str]], bytes]]) -> None:
        self.handler = handler
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self._server: asyncio.base_events.Server | None = None
        self.port = 0

    async def start(self) -> int:
        async def _conn(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            try:
                head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), timeout=5.0)
                lines = head[:-4].decode("latin-1").split("\r\n")
                parts = lines[0].split(" ", 2)
                method, path = parts[0], parts[1]
                hdrs: dict[str, str] = {}
                for ln in lines[1:]:
                    if ":" in ln:
                        k, _, v = ln.partition(":")
                        hdrs[k.strip().lower()] = v.strip()
                cl = int(hdrs.get("content-length", "0") or "0")
                if cl > 0:
                    await r.readexactly(cl)
                self.requests.append((method, path, hdrs))
                status, extra_hdrs, body = self.handler(method, path, hdrs)
                resp_lines = [f"HTTP/1.1 {status} OK", f"Content-Length: {len(body)}", "Connection: close"]
                for k, v in extra_hdrs:
                    resp_lines.append(f"{k}: {v}")
                w.write(("\r\n".join(resp_lines) + "\r\n\r\n").encode("latin-1") + body)
                await w.drain()
            finally:
                w.close()

        self._server = await asyncio.start_server(_conn, "127.0.0.1", 0)
        self.port = int(self._server.sockets[0].getsockname()[1])
        return self.port

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()


async def _start_proxy(sentinel: _InMemorySentinelAuthority, upstream_port: int) -> tuple[EgressProxy, int]:
    cfg_json = json.dumps(
        {
            "destinations": {
                "connector-api": {
                    "scheme": "http",
                    "host": "127.0.0.1",
                    "port": upstream_port,
                    "methods": ["GET", "HEAD", "POST"],
                    "needs_permit": True,
                    "identities": ["tool_gateway"],
                    "allow_private": ["127.0.0.1"],
                }
            }
        }
    )
    cfg = EgressConfig.from_json(cfg_json, production=False)

    async def _loopback_resolver(host: str, port: int) -> list[str]:
        del host, port
        return ["127.0.0.1"]

    proxy = EgressProxy(sentinel, cfg, resolver=_loopback_resolver)  # type: ignore[arg-type]
    proxy_port = await proxy.start("127.0.0.1", 0)
    return proxy, proxy_port


def _ctx(
    provider_id: str, op_id: str, args: dict[str, Any], *, max_pages: int | None = None, max_items: int | None = None
) -> ConnectorExecutionContext:
    return ConnectorExecutionContext(
        tenant_id=SCOPE.tenant_id,
        owner_user_id=SCOPE.owner_user_id,
        workspace_id=SCOPE.workspace_id,
        task_id="01940000-0000-7000-8000-000000000501",
        run_id="01940000-0000-7000-8000-000000000502",
        intent_id="01940000-0000-7000-8000-000000000503",
        attempt_id="01940000-0000-7000-8000-000000000504",
        lease_epoch=1,
        goal_revision=1,
        request_sha256=canonical_request_digest(provider_id, op_id, args),
        deadline_epoch_s=time.time() + 15.0,
        max_pages_override=max_pages,
        max_items_override=max_items,
    )


def _claim() -> Claim:
    return Claim(
        tenant_id=SCOPE.tenant_id,
        owner_user_id=SCOPE.owner_user_id,
        task_id="01940000-0000-7000-8000-000000000501",
        run_id="01940000-0000-7000-8000-000000000502",
        lease_epoch=1,
        goal_revision=1,
        worker_ref="w1",
        restore_incarnation=0,
    )


@pytest.mark.asyncio
async def test_e2e_paginated_fetch_via_local_sentinel_and_egress_proxy() -> None:
    def _handle(method: str, path: str, hdrs: dict[str, str]) -> tuple[int, list[tuple[str, str]], bytes]:
        assert method == "GET"
        assert hdrs.get("x-api-key") == "secret-fixture-key-9911"
        qs = parse_qs(urlsplit(path).query)
        cursor = qs.get("cursor", [None])[0]
        if cursor is None:
            doc = {"items": [{"id": "a1", "price": 1200}, {"id": "a2", "price": 2400}], "next_cursor": "p2"}
        elif cursor == "p2":
            doc = {"items": [{"id": "a3", "price": None}], "next_cursor": None}
        else:
            return 400, [], b"{}"
        return 200, [("Content-Type", "application/json")], json.dumps(doc).encode("utf-8")

    upstream = _FixtureHttpServer(_handle)
    up_port = await upstream.start()
    sentinel_core = _InMemorySentinelAuthority()
    local_sentinel = LocalSentinel(sentinel_core)
    proxy, proxy_port = await _start_proxy(sentinel_core, up_port)

    try:
        manifest = make_https_json_manifest(
            provider_id="catalog_fixture",
            display_name="Catalog Fixture",
            origin=f"http://127.0.0.1:{up_port}",
            operation_id="search_products",
            path_pattern="/api/v1/items",
            credential_type="api_key",
            scope="catalog:read",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {"q": {"type": "string", "minLength": 1}},
                "required": ["q"],
            },
            pagination={"style": "cursor", "cursor_param": "cursor"},
            output_mapping={
                "items_path": "items",
                "next_cursor_path": "next_cursor",
                "fields": {"item_id": "id", "price": "price"},
            },
            max_pages=3,
            allow_insecure_for_tests=True,
        )
        crypto = CredentialVaultCrypto({"v1": b"Z" * 32}, "v1")
        svc = ConnectorService(
            store=InMemoryConnectorStore(),
            crypto=crypto,
            transport=ForwardProxyConnectorTransport(proxy_url=f"http://127.0.0.1:{proxy_port}"),
            static_manifests=(manifest,),
            allow_insecure_for_tests=True,
        )
        svc.publish_staged_manifest(SCOPE, "catalog_fixture", reviewer_id="sec-admin")
        svc.bind_credential(
            SCOPE,
            provider_id="catalog_fixture",
            material=SecretMaterial(
                credential_type="api_key",
                _api_key="secret-fixture-key-9911",
                header_name="X-Api-Key",
                header_prefix="",
            ),
            granted_scopes=("catalog:read",),
        )

        def _permit_issuer(dest: EgressDestination) -> str:
            return local_sentinel.authorize(
                _claim(),
                "01940000-0000-7000-8000-000000000503",
                Destination(dest.scheme, dest.host, dest.port, dest.method, dest.target_path, dest.body_sha256),
            )

        args = {"q": "camera"}
        obs = await svc.invoke_readonly(
            SCOPE,
            _ctx("catalog_fixture", "search_products", args, max_pages=2),
            provider_id="catalog_fixture",
            operation_id="search_products",
            arguments=args,
            permit_issuer=_permit_issuer,
        )

        assert obs.status == "ok"
        assert len(obs.items) == 3
        assert obs.items[2] == {"item_id": "a3", "price": None}
        assert obs.missing_fields == ["price"]
        assert obs.pagination_coverage.pages_fetched == 2
        assert obs.pagination_coverage.items_returned == 3
        assert obs.pagination_coverage.complete is True
        assert obs.evidence.source_id == "catalog_fixture:search_products"
        assert obs.evidence.extractor_revision.startswith("1.0.0:")
        assert len(sentinel_core.consumed_permits) == 2
        assert len(sentinel_core.receipts) == 2
        assert "secret-fixture-key-9911" not in json.dumps(obs.to_wire())
    finally:
        await proxy.close()
        await upstream.close()


@pytest.mark.asyncio
async def test_e2e_429_retry_redirects_cursor_loop_and_github_readonly() -> None:
    call_seq: list[str] = []

    def _handle(method: str, path: str, hdrs: dict[str, str]) -> tuple[int, list[tuple[str, str]], bytes]:
        del method, hdrs
        call_seq.append(path)
        if path.startswith("/rl-once"):
            if len([p for p in call_seq if p.startswith("/rl-once")]) == 1:
                return 429, [("Retry-After", "0.02")], b'{"error":"slow_down"}'
            return 200, [], b'{"items":[{"id":"recovered"}]}'
        if path.startswith("/rl-huge"):
            return 429, [("Retry-After", "120")], b'{"error":"slow_down"}'
        if path.startswith("/redir-evil"):
            return 302, [("Location", "https://evil.example/steal")], b""
        if path.startswith("/redir-same"):
            return 302, [("Location", "/redir-final")], b""
        if path.startswith("/redir-final"):
            return 200, [], b'{"items":[{"id":"ok_after_redir"}]}'
        if path.startswith("/loop"):
            return 200, [], b'{"items":[{"id":"x"}],"next_cursor":"same_tok"}'
        if path.startswith("/repos/acme/demo"):
            return (
                200,
                [],
                json.dumps(
                    {
                        "id": 42,
                        "full_name": "acme/demo",
                        "description": "Public repo",
                        "default_branch": "main",
                        "stargazers_count": 12,
                        "open_issues_count": 3,
                        "license": {"spdx_id": "MIT"},
                        "archived": False,
                        "html_url": "https://github.com/acme/demo",
                        "updated_at": "2026-11-30T10:00:00Z",
                    }
                ).encode("utf-8"),
            )
        return 200, [], b'{"items":[{"id":1},{"id":2},{"id":3}]}'

    upstream = _FixtureHttpServer(_handle)
    up_port = await upstream.start()
    sentinel_core = _InMemorySentinelAuthority()
    local_sentinel = LocalSentinel(sentinel_core)
    proxy, proxy_port = await _start_proxy(sentinel_core, up_port)

    try:
        origin = f"http://127.0.0.1:{up_port}"
        common = dict(
            origin=origin,
            input_schema={"type": "object", "additionalProperties": False, "properties": {}},
            output_mapping={"items_path": "items", "next_cursor_path": "next_cursor"},
            pagination={"style": "cursor", "cursor_param": "cursor"},
            rate_limit=RateLimitSpec(max_retries=2, retry_after_cap_s=0.5),
            allow_insecure_for_tests=True,
        )
        m_rl1 = make_https_json_manifest(
            provider_id="p_rl1", display_name="RL1", operation_id="op", path_pattern="/rl-once", **common
        )  # type: ignore[arg-type]
        m_rlh = make_https_json_manifest(
            provider_id="p_rlh", display_name="RLH", operation_id="op", path_pattern="/rl-huge", **common
        )  # type: ignore[arg-type]
        m_re = make_https_json_manifest(
            provider_id="p_re", display_name="RE", operation_id="op", path_pattern="/redir-evil", **common
        )  # type: ignore[arg-type]
        m_rs = make_https_json_manifest(
            provider_id="p_rs", display_name="RS", operation_id="op", path_pattern="/redir-same", **common
        )  # type: ignore[arg-type]
        m_lp = make_https_json_manifest(
            provider_id="p_lp", display_name="LP", operation_id="op", path_pattern="/loop", **common
        )  # type: ignore[arg-type]
        m_path = make_https_json_manifest(
            provider_id="p_path",
            display_name="Path",
            origin=origin,
            operation_id="get",
            path_pattern="/items/{item_id}",
            input_schema={"type": "object", "properties": {"item_id": {"type": "string"}}, "required": ["item_id"]},
            allow_insecure_for_tests=True,
        )
        gh_fixture = make_https_json_manifest(
            provider_id="github_fixture",
            display_name="GH Fixture",
            origin=origin,
            operation_id="get_repo",
            path_pattern="/repos/{owner}/{repo}",
            input_schema={
                "type": "object",
                "properties": {"owner": {"type": "string"}, "repo": {"type": "string"}},
                "required": ["owner", "repo"],
            },
            allow_insecure_for_tests=True,
        ).model_copy(update={"adapter_kind": "github_public"}, deep=True)
        gh_fixture = gh_fixture.model_copy(update={"release_digest": gh_fixture.compute_digest()})

        svc = ConnectorService(
            store=InMemoryConnectorStore(),
            crypto=None,
            transport=ForwardProxyConnectorTransport(proxy_url=f"http://127.0.0.1:{proxy_port}"),
            static_manifests=(m_rl1, m_rlh, m_re, m_rs, m_lp, m_path, gh_fixture),
            adapters={**BUILTIN_ADAPTERS, "github_public": GitHubPublicReadonlyAdapter()},
            allow_insecure_for_tests=True,
        )
        for pid in ("p_rl1", "p_rlh", "p_re", "p_rs", "p_lp", "p_path", "github_fixture"):
            svc.publish_staged_manifest(SCOPE, pid, reviewer_id="sec-admin")

        def _issuer(dest: EgressDestination) -> str:
            return local_sentinel.authorize(
                _claim(),
                "01940000-0000-7000-8000-000000000503",
                Destination(dest.scheme, dest.host, dest.port, dest.method, dest.target_path, dest.body_sha256),
            )

        # 1) 429 Retry-After bounded retry succeeds on attempt 2 with a fresh Sentinel permit.
        obs_rl = await svc.invoke_readonly(
            SCOPE, _ctx("p_rl1", "op", {}), provider_id="p_rl1", operation_id="op", arguments={}, permit_issuer=_issuer
        )
        assert obs_rl.status == "ok" and obs_rl.items == [{"id": "recovered"}]

        # 2) Huge Retry-After (120s > cap 0.5s) returns bounded Retry-After & quota_exhausted fast.
        obs_rlh = await svc.invoke_readonly(
            SCOPE, _ctx("p_rlh", "op", {}), provider_id="p_rlh", operation_id="op", arguments={}, permit_issuer=_issuer
        )
        assert obs_rlh.status == "quota_exhausted"
        assert obs_rlh.retry_after_s == pytest.approx(0.5)

        # 3) Cross-origin redirect denied fail-closed.
        with pytest.raises(EgressSecurityError, match="CROSS_ORIGIN_REDIRECT_FORBIDDEN"):
            await svc.invoke_readonly(
                SCOPE,
                _ctx("p_re", "op", {}),
                provider_id="p_re",
                operation_id="op",
                arguments={},
                permit_issuer=_issuer,
            )

        # 4) Same-origin redirect re-authorized with fresh Sentinel permit.
        before_permits = len(sentinel_core.consumed_permits)
        obs_rs = await svc.invoke_readonly(
            SCOPE, _ctx("p_rs", "op", {}), provider_id="p_rs", operation_id="op", arguments={}, permit_issuer=_issuer
        )
        assert obs_rs.status == "ok" and obs_rs.items == [{"id": "ok_after_redir"}]
        assert len(sentinel_core.consumed_permits) - before_permits == 2

        # 5) Duplicate cursor loop rejected.
        with pytest.raises(ConnectorError, match="CURSOR_LOOP_DETECTED"):
            await svc.invoke_readonly(
                SCOPE,
                _ctx("p_lp", "op", {}),
                provider_id="p_lp",
                operation_id="op",
                arguments={},
                permit_issuer=_issuer,
            )

        # 6) Path tampering rejected before network call.
        for bad_id in ("../admin", "a%2fb", "foo/bar"):
            with pytest.raises(EgressSecurityError, match="PATH_TAMPER_REJECTED"):
                await svc.invoke_readonly(
                    SCOPE,
                    _ctx("p_path", "get", {"item_id": bad_id}),
                    provider_id="p_path",
                    operation_id="get",
                    arguments={"item_id": bad_id},
                    permit_issuer=_issuer,
                )

        # 7) GitHub Public Read-only metadata extraction works cleanly.
        obs_gh = await svc.invoke_readonly(
            SCOPE,
            _ctx("github_fixture", "get_repo", {"owner": "acme", "repo": "demo"}),
            provider_id="github_fixture",
            operation_id="get_repo",
            arguments={"owner": "acme", "repo": "demo"},
            permit_issuer=_issuer,
        )
        assert obs_gh.status == "ok"
        assert obs_gh.items[0]["full_name"] == "acme/demo"
        assert obs_gh.items[0]["license"] == "MIT"
    finally:
        await proxy.close()
        await upstream.close()
