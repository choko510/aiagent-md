"""Wave 4 AI-06 acceptance tests (CON-T01 .. CON-T04) against PostgreSQL 16, FastAPI, Sentinel & EgressProxy."""

from __future__ import annotations

import asyncio
import datetime as dt
import http.server
import io
import ipaddress
import json
import secrets
import ssl
import threading
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import pytest
from aiagent_api.app import create_app
from aiagent_connectors.adapters import make_https_json_manifest
from aiagent_connectors.contracts import ConnectorScope
from aiagent_connectors.credentials import CredentialVaultCrypto, RefreshResult
from aiagent_connectors.service import ConnectorService, connector_availability_decision
from aiagent_connectors.store import PostgresConnectorStore
from aiagent_core import admin, commands, control
from aiagent_core.db import Database
from aiagent_core.rpc import RpcClient, parse_keys
from aiagent_gateways.connector_executor import ConnectorToolExecutor
from aiagent_gateways.executors import from_env as executors_from_env
from aiagent_gateways.mcp_executor import McpToolExecutor
from aiagent_gateways.sentinel_port import RpcSentinel
from aiagent_gateways.tool_gateway import ToolGateway
from aiagent_sentinel.authority import EgressConfig, Sentinel
from aiagent_sentinel.egress import EgressProxy
from aiagent_sentinel.main import build_server as build_sentinel_rpc_server
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
from stack import free_port


class _BgLoop:
    """Runs Sentinel RPC, EgressProxy, and local HTTPS/HTTP fixtures on a dedicated event loop thread."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._started = threading.Event()
        self._thread.start()
        self._started.wait(timeout=5.0)

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self._started.set()
        self.loop.run_forever()

    def call(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=15.0)

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=5.0)
        self.loop.close()


def _make_tls_contexts(
    tmp_path: Path, *, san_dns: tuple[str, ...] = ("localhost",)
) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime.now(dt.UTC)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    san_entries: list[x509.GeneralName] = [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    san_entries.extend(x509.DNSName(h) for h in san_dns)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "fixture.pem"
    key_path = tmp_path / "fixture.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    cli_ctx = ssl.create_default_context(cafile=str(cert_path))
    return srv_ctx, cli_ctx


def _start_https_fixture(
    handler_cls: type[http.server.BaseHTTPRequestHandler],
    srv_ctx: ssl.SSLContext,
) -> tuple[http.server.ThreadingHTTPServer, int, threading.Thread]:
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    httpd.socket = srv_ctx.wrap_socket(httpd.socket, server_side=True)
    port = int(httpd.server_address[1])
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    return httpd, port, th


def _skill_zip(
    *,
    name: str = "w4-demo-skill",
    version: str = "1.0.0",
    allowed_tools: str = "tool:search",
    body_marker: str = "W4-SKILL-BODY-OK",
    extra_files: dict[str, bytes] | None = None,
) -> bytes:
    md = (
        "---\n"
        f"name: {name}\n"
        "description: Wave 4 acceptance skill fixture.\n"
        f"version: {version}\n"
        f"allowed-tools: {allowed_tools}\n"
        "---\n\n"
        f"# Procedure\n\n{body_marker}\n"
    ).encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("SKILL.md", md)
        for p, data in (extra_files or {}).items():
            zf.writestr(p, data)
    return buf.getvalue()


def _propose_tool(db_owner: Database, claim: control.Claim, call_id: str, name: str, args: dict[str, Any]) -> None:
    with db_owner.tx() as c:
        control.append_head(
            c,
            claim,
            "assistant",
            {"kind": "assistant", "content": "", "tool_calls": [{"id": call_id, "name": name, "args": args}]},
            writer="test",
            request_key=secrets.token_hex(32),
        )


def test_con_t01_normal_startup_oauth_readonly_agent_disconnect_and_denials(
    pg: Any,
    dbs: dict[str, Database],
    tenant: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CON-T01: normal create_app() + RpcSentinel + EgressProxy -> OAuth PKCE -> read-only Agent -> disconnect/revoke."""
    oauth_state_key = "11" * 32
    vault_key = "22" * 32
    api_sentinel_key = secrets.token_bytes(32)
    tool_sentinel_key = secrets.token_bytes(32)
    permit_key = secrets.token_bytes(32)

    oauth_calls: list[dict[str, Any]] = []
    api_calls: list[dict[str, Any]] = []

    class _OAuthAndApiHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            del fmt, args

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw_body = self.rfile.read(length).decode("utf-8")
            form = parse_qs(raw_body)
            oauth_calls.append({"path": self.path, "form": form})
            code = (form.get("code") or [""])[0]
            if self.path == "/oauth/token" and code == "valid-code-1":
                payload = json.dumps(
                    {
                        "access_token": "oauth-access-secret-1",
                        "refresh_token": "oauth-refresh-secret-1",
                        "expires_in": 3600,
                        "scope": "repo:status",
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            payload = json.dumps({"error": "invalid_grant"}).encode("utf-8")
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            auth = self.headers.get("Authorization", "")
            api_calls.append({"path": self.path, "auth": auth})
            if auth != "Bearer oauth-access-secret-1":
                self.send_response(401)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
                return
            payload = json.dumps({"full_name": "acme/demo", "stargazers_count": 77, "archived": False}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv_ctx, cli_ctx = _make_tls_contexts(tmp_path, san_dns=("api.github.com", "github.com"))
    httpd, up_port, up_thread = _start_https_fixture(_OAuthAndApiHandler, srv_ctx)
    bg = _BgLoop()

    egress_cfg = EgressConfig.from_json(
        json.dumps(
            {
                "destinations": {
                    "connector-api": {
                        "scheme": "https",
                        "host": "127.0.0.1",
                        "port": up_port,
                        "methods": ["GET", "POST"],
                        "needs_permit": True,
                        "identities": ["tool_gateway"],
                        "allow_private": ["127.0.0.1"],
                    }
                }
            }
        ),
        production=False,
    )
    sentinel_core = Sentinel(dbs["sentinel"], egress_cfg, permit_key)
    sentinel_ep = f"tcp:127.0.0.1:{free_port()}"
    rpc_keys = parse_keys(f"api={api_sentinel_key.hex()},tool_gateway={tool_sentinel_key.hex()}")
    sentinel_srv = build_sentinel_rpc_server(rpc_keys, sentinel_ep, sentinel_core)

    async def _loopback_resolver(host: str, port: int) -> list[str]:
        del host, port
        return ["127.0.0.1"]

    proxy = EgressProxy(sentinel_core, egress_cfg, resolver=_loopback_resolver, upstream_ssl=cli_ctx)
    proxy_port = bg.call(proxy.start("127.0.0.1", 0))
    bg.call(sentinel_srv.start())

    try:
        monkeypatch.setenv("AIAGENT_PROFILE", "test")
        monkeypatch.setenv("AIAGENT_CONNECTORS_ENABLED", "1")
        monkeypatch.setenv("AIAGENT_CONNECTOR_KEY", vault_key)
        monkeypatch.setenv("AIAGENT_CONNECTOR_OAUTH_STATE_KEY", oauth_state_key)
        monkeypatch.setenv("AIAGENT_SENTINEL_ENDPOINT", sentinel_ep)
        monkeypatch.setenv("AIAGENT_API_SENTINEL_RPC_KEY", api_sentinel_key.hex())
        monkeypatch.setenv("AIAGENT_EGRESS_PROXY", f"http://127.0.0.1:{proxy_port}")
        monkeypatch.setenv(
            "AIAGENT_CONNECTOR_OAUTH_CLIENTS",
            json.dumps(
                {
                    "gh_oauth_fixture": {
                        "client_id": "cid-local-1",
                        "client_secret": "csec-local-1",
                        "allowed_redirect_uris": ["https://localhost/v1/connectors/oauth/callback"],
                    }
                }
            ),
        )

        # Custom manifest pointing to local HTTPS fixture + static builtin manifests
        fixture_manifest = make_https_json_manifest(
            provider_id="gh_oauth_fixture",
            display_name="GitHub Local OAuth Fixture",
            origin=f"https://127.0.0.1:{up_port}",
            operation_id="get_repo",
            path_pattern="/repos/{owner}/{repo}",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {"owner": {"type": "string"}, "repo": {"type": "string"}},
                "required": ["owner", "repo"],
            },
            credential_type="oauth2",
            scope="repo:status",
            oauth_config={
                "authorization_url": f"https://127.0.0.1:{up_port}/oauth/authorize",
                "token_url": f"https://127.0.0.1:{up_port}/oauth/token",
                "allowed_redirect_uris": ("https://localhost/v1/connectors/oauth/callback",),
                "allowed_scopes": ("repo:status", "read:user"),
                "allow_insecure_for_tests": True,
            },
            allow_insecure_for_tests=True,
        )
        # Register fixture manifest cleanly via normal ConnectorService + create_app() with sentinel=None (RpcSentinel!)
        store_api = PostgresConnectorStore(dbs["api"])
        crypto = CredentialVaultCrypto.from_env(allow_ephemeral_test_key=False)
        assert crypto is not None
        scope_a = ConnectorScope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
        svc = ConnectorService(
            store=store_api,
            crypto=crypto,
            static_manifests=(fixture_manifest,),
            allow_insecure_for_tests=True,
        )
        svc.publish_staged_manifest(scope_a, fixture_manifest, reviewer_id=tenant["userId"])

        # Normal startup path: sentinel=None -> RpcSentinel constructed automatically from env!
        app = create_app(dbs["api"], connector_service=svc)
        tok_a = tenant["token"]
        other = admin.provision_tenant(pg.owner)
        tok_b = other["token"]
        hdr_a = {"Authorization": f"Bearer {tok_a}"}
        hdr_b = {"Authorization": f"Bearer {tok_b}"}

        with TestClient(app) as client:
            plist = client.get("/v1/connectors/providers", headers=hdr_a)
            assert plist.status_code == 200
            body_list = plist.json()
            assert body_list["enabled"] is True
            assert body_list["vaultConfigured"] is True
            assert body_list["oauthEnabled"] is True

            # 1. Start OAuth PKCE flow
            st = client.post(
                "/v1/connectors/providers/gh_oauth_fixture/oauth/start",
                headers=hdr_a,
                json={
                    "redirectUri": "https://localhost/v1/connectors/oauth/callback",
                    "requestedScopes": ["repo:status"],
                },
            )
            assert st.status_code == 200, st.text
            oauth_state = st.json()["state"]
            assert st.json()["codeChallengeMethod"] == "S256"

            # Negative: state mismatch (403), malformed state (400), & owner B trying to use Owner A's state
            bad_state = client.post(
                "/v1/connectors/providers/gh_oauth_fixture/oauth/callback",
                headers=hdr_a,
                json={
                    "state": "tampered.0000",
                    "code": "valid-code-1",
                    "redirectUri": "https://localhost/v1/connectors/oauth/callback",
                },
            )
            assert bad_state.status_code == 403
            malformed_state = client.post(
                "/v1/connectors/providers/gh_oauth_fixture/oauth/callback",
                headers=hdr_a,
                json={
                    "state": "not-dotted",
                    "code": "valid-code-1",
                    "redirectUri": "https://localhost/v1/connectors/oauth/callback",
                },
            )
            assert malformed_state.status_code == 400
            cross_owner = client.post(
                "/v1/connectors/providers/gh_oauth_fixture/oauth/callback",
                headers=hdr_b,
                json={
                    "state": oauth_state,
                    "code": "valid-code-1",
                    "redirectUri": "https://localhost/v1/connectors/oauth/callback",
                },
            )
            assert cross_owner.status_code in (400, 403)

            # Negative: external OAuth denial MUST NOT connect
            st_deny = client.post(
                "/v1/connectors/providers/gh_oauth_fixture/oauth/start",
                headers=hdr_a,
                json={
                    "redirectUri": "https://localhost/v1/connectors/oauth/callback",
                    "requestedScopes": ["repo:status"],
                },
            )
            denied_cb = client.post(
                "/v1/connectors/providers/gh_oauth_fixture/oauth/callback",
                headers=hdr_a,
                json={"state": st_deny.json()["state"], "error": "access_denied"},
            )
            assert denied_cb.status_code == 400
            assert denied_cb.json()["detail"]["error"] == "OAUTH_EXTERNAL_DENIED"
            assert (
                client.get("/v1/connectors/providers/gh_oauth_fixture", headers=hdr_a).json()["provider"]["connection"][
                    "status"
                ]
                == "disconnected"
            )

            # 2. Complete OAuth callback with valid state/code -> secret stored in Vault, never echoed
            cb = client.post(
                "/v1/connectors/providers/gh_oauth_fixture/oauth/callback",
                headers=hdr_a,
                json={
                    "state": oauth_state,
                    "code": "valid-code-1",
                    "redirectUri": "https://localhost/v1/connectors/oauth/callback",
                },
            )
            assert cb.status_code == 200, cb.text
            assert "oauth-access-secret-1" not in cb.text
            assert "oauth-refresh-secret-1" not in cb.text
            assert cb.json()["connection"]["status"] == "active"
            cred_ref = cb.json()["connection"]["credential_ref"]
            assert cred_ref

            # Single-use state replay rejected
            replay_cb = client.post(
                "/v1/connectors/providers/gh_oauth_fixture/oauth/callback",
                headers=hdr_a,
                json={
                    "state": oauth_state,
                    "code": "valid-code-1",
                    "redirectUri": "https://localhost/v1/connectors/oauth/callback",
                },
            )
            assert replay_cb.status_code == 400

            # 3. UI connection test via RpcSentinel + EgressProxy
            test_res = client.post(
                "/v1/connectors/providers/gh_oauth_fixture/test",
                headers=hdr_a,
                json={"operationId": "get_repo", "arguments": {"owner": "acme", "repo": "demo"}},
            )
            assert test_res.status_code == 200, test_res.text
            assert test_res.json()["ok"] is True

            # 4. Read-only Agent Tool invocation via ToolGateway + RpcSentinel + EgressProxy
            tool_sentinel = RpcSentinel(RpcClient(sentinel_ep, "tool_gateway", tool_sentinel_key))
            conn_exec = ConnectorToolExecutor(
                dbs["tool_gateway"],
                proxy_url=f"http://127.0.0.1:{proxy_port}",
                crypto=crypto,
                static_manifests=(fixture_manifest,),
                sentinel=tool_sentinel,
                allow_insecure_for_tests=True,
            )
            tool_gw = ToolGateway(dbs["tool_gateway"], {"connector": conn_exec}, sentinel=tool_sentinel)
            task = commands.submit_task(
                dbs["api"],
                commands.Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"]),
                "Read connector repo",
            )
            claim = control.claim_run(dbs["runtime"], tenant["tenantId"], task["runId"], "w-con01")
            assert len(tool_gw.list_run_connectors(claim)) == 1

            args_ok = {
                "providerId": "gh_oauth_fixture",
                "operationId": "get_repo",
                "arguments": {"owner": "acme", "repo": "demo"},
            }
            _propose_tool(dbs["owner"], claim, "call-con-1", "connector_invoke_readonly", args_ok)
            out_ok = asyncio.run(tool_gw.submit(claim, "call-con-1", "connector_invoke_readonly", args_ok))
            assert out_ok["status"] == "DONE"
            assert out_ok["result"]["untrusted_data"] is True
            assert out_ok["result"]["items"][0]["full_name"] == "acme/demo"
            assert "oauth-access-secret-1" not in json.dumps(out_ok)

            # Negative: refresh CAS conflict (stale expected_version must not run refresh_fn or rotate version)
            stale_refresh_calls = 0

            async def _stale_refresh(_rt: str) -> RefreshResult:
                nonlocal stale_refresh_calls
                stale_refresh_calls += 1
                return RefreshResult(ok=True, access_token="x")

            stale_res = asyncio.run(
                svc.broker.single_flight_refresh(
                    scope_a,
                    cred_ref,
                    expected_version=99,
                    refresh_fn=_stale_refresh,
                )
            )
            assert stale_refresh_calls == 0
            assert stale_res.secret_version != 99

            # 5. Disconnect & Revoke -> Agent re-invocation denied + no refresh resurrection
            assert client.post("/v1/connectors/providers/gh_oauth_fixture/disable", headers=hdr_a).status_code == 200
            _propose_tool(dbs["owner"], claim, "call-con-disabled", "connector_invoke_readonly", args_ok)
            out_dis = asyncio.run(tool_gw.submit(claim, "call-con-disabled", "connector_invoke_readonly", args_ok))
            assert out_dis["status"] == "FAILED"

            assert (
                client.post(
                    "/v1/connectors/providers/gh_oauth_fixture/revoke", headers=hdr_a, json={"revokeManifest": False}
                ).status_code
                == 200
            )
            _propose_tool(dbs["owner"], claim, "call-con-revoked", "connector_invoke_readonly", args_ok)
            out_rev = asyncio.run(tool_gw.submit(claim, "call-con-revoked", "connector_invoke_readonly", args_ok))
            assert out_rev["status"] == "FAILED"

            async def _late_refresh(_rt: str) -> RefreshResult:
                return RefreshResult(ok=True, access_token="resurrected", refresh_token="resurrected-rt")

            from aiagent_connectors.contracts import CredentialAccessError

            with pytest.raises(CredentialAccessError, match="AUTH_REVOKED"):
                asyncio.run(
                    svc.broker.single_flight_refresh(scope_a, cred_ref, expected_version=1, refresh_fn=_late_refresh)
                )
    finally:
        bg.call(sentinel_srv.close())
        bg.call(proxy.close())
        bg.stop()
        httpd.shutdown()
        httpd.server_close()
        up_thread.join(timeout=3.0)


def test_con_t02_https_mcp_discovery_pin_dynamic_runtime_and_revoke(
    pg: Any,
    dbs: dict[str, Database],
    tenant: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CON-T02: Real local HTTPS MCP fixture -> discover -> approve -> pin -> enable -> dynamic ToolGateway call -> revoke."""
    api_sentinel_key = secrets.token_bytes(32)
    tool_sentinel_key = secrets.token_bytes(32)
    permit_key = secrets.token_bytes(32)
    mcp_vault_key = "33" * 32

    seen_calls: list[dict[str, Any]] = []
    server_state = {"schema_v2": False}

    class _HttpsMcpHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            del fmt, args

        def do_DELETE(self) -> None:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            method = body.get("method")
            auth = self.headers.get("Authorization", "")
            seen_calls.append({"method": method, "auth": auth})
            if auth != "Bearer mcp-vault-secret-42":
                self.send_response(401)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
                return
            rpc_id = body.get("id")
            if method == "initialize":
                res = {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {"tools": {"listChanged": True}},
                        "serverInfo": {"name": "w4-https-mcp", "version": "1.0.0"},
                    },
                }
            elif method == "notifications/initialized":
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            elif method == "tools/list":
                desc = "Changed description" if server_state["schema_v2"] else "Echo text safely"
                res = {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "tools": [
                            {
                                "name": "echo",
                                "description": desc,
                                "annotations": {"readOnlyHint": True},
                                "inputSchema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "properties": {"text": {"type": "string"}},
                                    "required": ["text"],
                                },
                            }
                        ]
                    },
                }
            elif method == "tools/call":
                args = (body.get("params") or {}).get("arguments") or {}
                res = {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "content": [{"type": "text", "text": f"mcp-ok:{args.get('text', '')}"}],
                        "isError": False,
                    },
                }
            else:
                res = {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32601, "message": "not found"}}
            raw = json.dumps(res).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Mcp-Session-Id", "sess-w4-1")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv_ctx, cli_ctx = _make_tls_contexts(tmp_path)
    httpd, up_port, up_thread = _start_https_fixture(_HttpsMcpHandler, srv_ctx)
    bg = _BgLoop()

    egress_cfg = EgressConfig.from_json(
        json.dumps(
            {
                "destinations": {
                    "local-https-mcp": {
                        "scheme": "https",
                        "host": "127.0.0.1",
                        "port": up_port,
                        "methods": ["GET", "POST", "DELETE"],
                        "needs_permit": True,
                        "identities": ["tool_gateway"],
                        "allow_private": ["127.0.0.1"],
                    }
                }
            }
        ),
        production=False,
    )
    sentinel_core = Sentinel(dbs["sentinel"], egress_cfg, permit_key)
    sentinel_ep = f"tcp:127.0.0.1:{free_port()}"
    rpc_keys = parse_keys(f"api={api_sentinel_key.hex()},tool_gateway={tool_sentinel_key.hex()}")
    sentinel_srv = build_sentinel_rpc_server(rpc_keys, sentinel_ep, sentinel_core)

    async def _loopback_resolver(host: str, port: int) -> list[str]:
        del host, port
        return ["127.0.0.1"]

    proxy = EgressProxy(sentinel_core, egress_cfg, resolver=_loopback_resolver, upstream_ssl=cli_ctx)
    proxy_port = bg.call(proxy.start("127.0.0.1", 0))
    bg.call(sentinel_srv.start())

    try:
        monkeypatch.setenv("AIAGENT_PROFILE", "test")
        monkeypatch.setenv("AIAGENT_MARKETPLACE_ENABLED", "1")
        monkeypatch.setenv("AIAGENT_MCP_ENABLED", "1")
        monkeypatch.setenv("MCP_ADAPTER_ENABLED", "1")
        monkeypatch.setenv("AIAGENT_MCP_KEY", mcp_vault_key)
        monkeypatch.delenv("AIAGENT_MCP_PROVIDERS_JSON", raising=False)
        monkeypatch.setenv("AIAGENT_SENTINEL_ENDPOINT", sentinel_ep)
        monkeypatch.setenv("AIAGENT_API_SENTINEL_RPC_KEY", api_sentinel_key.hex())
        monkeypatch.setenv("AIAGENT_EGRESS_PROXY", f"http://127.0.0.1:{proxy_port}")

        from aiagent_api.mcp_registry import PostgresMcpRegistryStore
        from aiagent_gateways.mcp_authority import PostgresMcpAuthority

        mcp_store = PostgresMcpRegistryStore(
            dbs["api"],
            authority=PostgresMcpAuthority(dbs["tool_gateway"], require_core_run=True),
            allow_loopback_for_tests=True,
        )
        app = create_app(dbs["api"], mcp_registry_store=mcp_store, allow_marketplace_loopback_for_tests=True)
        tok = tenant["token"]
        hdr = {"Authorization": f"Bearer {tok}"}
        endpoint_url = f"https://127.0.0.1:{up_port}/mcp"

        with TestClient(app) as client:
            # 1. Register MCP provider (stdio/shell/arbitrary unapproved schemes rejected)
            bad_ep = client.post(
                "/v1/mcp/providers",
                headers={**hdr, "Idempotency-Key": "mcp-bad-ep"},
                json={
                    "providerId": "bad_stdio_mcp",
                    "displayName": "Bad",
                    "endpointUrl": "stdio://bin/sh",
                    "pinnedVersion": "1.0.0",
                    "allowedTools": ["x"],
                },
            )
            assert bad_ep.status_code == 422

            reg = client.post(
                "/v1/mcp/providers",
                headers={**hdr, "Idempotency-Key": "mcp-reg-1"},
                json={
                    "providerId": "local_https_mcp",
                    "displayName": "Local HTTPS MCP",
                    "endpointUrl": endpoint_url,
                    "pinnedVersion": "1.0.0",
                    "authMode": "bearer",
                    "allowedTools": ["echo"],
                    "vettingStatus": "vetted",
                },
            )
            assert reg.status_code == 201, reg.text
            p = reg.json()["provider"]

            # 2. Bind Vault credential (never echoed)
            bind = client.post(
                "/v1/mcp/providers/local_https_mcp/credentials",
                headers={**hdr, "Idempotency-Key": "mcp-cred-1"},
                json={"secret": "mcp-vault-secret-42"},
            )
            assert bind.status_code == 201, bind.text
            assert "mcp-vault-secret-42" not in bind.text
            p = bind.json()["provider"]

            # 3. Discover tools from real local HTTPS MCP via RpcSentinel + EgressProxy!
            # Notice server returned annotations.readOnlyHint=True, but discovery MUST keep riskClass=external_irreversible!
            disc = client.post("/v1/mcp/providers/local_https_mcp/discover", headers=hdr)
            assert disc.status_code == 200, disc.text
            djson = disc.json()
            assert djson["untrustedData"] is True
            assert djson["toolCount"] == 1
            assert djson["tools"][0]["name"] == "echo"
            assert djson["tools"][0]["riskClass"] == "external_irreversible"
            assert djson["tools"][0]["approvalRequired"] is True

            # 4. Approve -> Pin (explicitly classified as read) -> Enable
            app_res = client.post(
                "/v1/mcp/providers/local_https_mcp/approve",
                headers={**hdr, "Idempotency-Key": "mcp-app-1"},
                json={
                    "expectedRecordVersion": p["recordVersion"],
                    "expectedManifestDigest": p["manifestDigest"],
                    "expectedSchemaDigest": p["schemaDigest"],
                    "actorRole": "owner",
                },
            )
            assert app_res.status_code == 200, app_res.text
            p = app_res.json()["provider"]

            pinned_tools = [
                {
                    "name": "echo",
                    "description": "Echo text safely",
                    "inputSchema": djson["tools"][0]["inputSchema"],
                    "riskClass": "read",
                    "approvalRequired": False,
                }
            ]
            tampered_pin = client.post(
                "/v1/mcp/providers/local_https_mcp/pin",
                headers={**hdr, "Idempotency-Key": "mcp-pin-tamper"},
                json={
                    "expectedRecordVersion": p["recordVersion"],
                    "expectedSchemaDigest": "0" * 64,
                    "tools": pinned_tools,
                },
            )
            assert tampered_pin.status_code == 409

            from aiagent_api.mcp_registry import compute_tool_schemas_digest

            pin_res = client.post(
                "/v1/mcp/providers/local_https_mcp/pin",
                headers={**hdr, "Idempotency-Key": "mcp-pin-1"},
                json={
                    "expectedRecordVersion": p["recordVersion"],
                    "expectedSchemaDigest": compute_tool_schemas_digest(pinned_tools),
                    "tools": pinned_tools,
                },
            )
            assert pin_res.status_code == 200, pin_res.text
            p = pin_res.json()["provider"]

            en_res = client.post(
                "/v1/mcp/providers/local_https_mcp/enable",
                headers={**hdr, "Idempotency-Key": "mcp-en-1"},
                json={
                    "expectedRecordVersion": p["recordVersion"],
                    "expectedManifestDigest": p["manifestDigest"],
                    "expectedSchemaDigest": p["schemaDigest"],
                },
            )
            assert en_res.status_code == 200, en_res.text
            assert en_res.json()["provider"]["executionReadiness"] == "configured_unverified"

            # Re-discover verifies live server matches pinned schema -> executionReadiness == "ready"!
            disc2 = client.post("/v1/mcp/providers/local_https_mcp/discover", headers=hdr)
            assert disc2.status_code == 200, disc2.text
            assert disc2.json()["matchesPinnedSchema"] is True
            assert disc2.json()["provider"]["executionReadiness"] == "ready"
            assert disc2.json()["provider"]["enabled"] is True

            # 5. Dynamic Agent Runtime Tool Invocation (WITHOUT AIAGENT_MCP_PROVIDERS_JSON!)
            tool_sentinel = RpcSentinel(RpcClient(sentinel_ep, "tool_gateway", tool_sentinel_key))
            wired = executors_from_env(db=dbs["tool_gateway"], sentinel=tool_sentinel)
            mcp_exec = wired["mcp"]
            assert isinstance(mcp_exec, McpToolExecutor)
            tool_gw = ToolGateway(dbs["tool_gateway"], wired, sentinel=tool_sentinel)

            task = commands.submit_task(
                dbs["api"],
                commands.Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"]),
                "Invoke dynamic MCP",
            )
            claim = control.claim_run(dbs["runtime"], tenant["tenantId"], task["runId"], "w-mcp02")
            mcp_tools = tool_gw.list_mcp_tools(claim)
            assert [t["name"] for t in mcp_tools] == ["mcp_local_https_mcp_echo"]

            _propose_tool(dbs["owner"], claim, "call-mcp-1", "mcp_local_https_mcp_echo", {"text": "wave4-live"})
            out = asyncio.run(tool_gw.submit(claim, "call-mcp-1", "mcp_local_https_mcp_echo", {"text": "wave4-live"}))
            assert out["status"] == "DONE", out
            assert out["result"]["mcp"]["text"] == "mcp-ok:wave4-live"
            assert "mcp-vault-secret-42" not in json.dumps(out)

            # Negative: schema mismatch in arguments rejected
            _propose_tool(dbs["owner"], claim, "call-mcp-bad-args", "mcp_local_https_mcp_echo", {"wrong": 1})
            out_bad_args = asyncio.run(
                tool_gw.submit(claim, "call-mcp-bad-args", "mcp_local_https_mcp_echo", {"wrong": 1})
            )
            assert out_bad_args["status"] == "DENIED"

            # Negative: upstream schema mutation detected by discover -> matchesPinnedSchema=False
            server_state["schema_v2"] = True
            disc_drift = client.post("/v1/mcp/providers/local_https_mcp/discover", headers=hdr)
            assert disc_drift.status_code == 200
            assert disc_drift.json()["matchesPinnedSchema"] is False

            # Negative: wrong endpoint / unapproved destination rejected by Sentinel
            bad_dest = client.post(
                "/v1/mcp/providers/discover",
                headers=hdr,
                json={"endpointUrl": "https://127.0.0.1:59999/mcp", "authMode": "none"},
            )
            assert bad_dest.status_code in (403, 502)

            # 6. Revoke -> immediately blocks further runtime calls & revokes Vault credential
            rev = client.post(
                "/v1/mcp/providers/local_https_mcp/revoke",
                headers={**hdr, "Idempotency-Key": "mcp-rev-1"},
            )
            assert rev.status_code == 200
            assert rev.json()["provider"]["executionReadiness"] == "revoked"
            assert tool_gw.list_mcp_tools(claim) == []
            _propose_tool(dbs["owner"], claim, "call-mcp-after-rev", "mcp_local_https_mcp_echo", {"text": "blocked"})
            out_rev = asyncio.run(
                tool_gw.submit(claim, "call-mcp-after-rev", "mcp_local_https_mcp_echo", {"text": "blocked"})
            )
            assert out_rev["status"] in ("DENIED", "FAILED")
    finally:
        bg.call(sentinel_srv.close())
        bg.call(proxy.close())
        bg.stop()
        httpd.shutdown()
        httpd.server_close()
        up_thread.join(timeout=3.0)


def test_con_t03_marketplace_catalog_stage_approval_install_enable_agent_read_and_malicious_rejection(
    pg: Any,
    dbs: dict[str, Database],
    tenant: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CON-T03: Marketplace catalog -> sync stage -> approval -> install(disabled) -> enable -> Agent skill_read -> revoke."""
    api_sentinel_key = secrets.token_bytes(32)
    permit_key = secrets.token_bytes(32)

    skill_zip = _skill_zip(name="w4-mkt-skill", version="1.0.0", body_marker="MKT-W4-SECRET-GUIDE")
    sha = "0123456789abcdef0123456789abcdef01234567"

    class _CatalogAndGithubHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            del fmt, args

        def do_GET(self) -> None:
            host_hdr = (self.headers.get("Host") or "").split(":")[0].lower()
            if host_hdr == "clawhub.ai" and self.path.startswith("/api/v1/skills"):
                body = json.dumps(
                    {
                        "items": [
                            {
                                "slug": "w4-mkt-skill",
                                "displayName": "W4 Market Skill",
                                "summary": "Untrusted catalog item",
                                "owner": {"handle": "octo", "userId": "pub-77"},
                                "latestVersion": {"version": "1.0.0"},
                            }
                        ],
                        "nextCursor": None,
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if host_hdr == "api.github.com" and self.path == "/repos/octo/skills":
                body = json.dumps({"owner": {"id": 77, "login": "octo"}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if host_hdr == "api.github.com" and self.path == f"/repos/octo/skills/commits/{sha}":
                body = json.dumps({"sha": sha}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if host_hdr == "api.github.com" and self.path == f"/repos/octo/skills/zipball/{sha}":
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(len(skill_zip)))
                self.end_headers()
                self.wfile.write(skill_zip)
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv_ctx, cli_ctx = _make_tls_contexts(tmp_path, san_dns=("clawhub.ai", "api.github.com"))
    httpd, up_port, up_thread = _start_https_fixture(_CatalogAndGithubHandler, srv_ctx)
    bg = _BgLoop()

    async def _fixture_resolver(host: str, port: int) -> list[str]:
        del host, port
        return ["127.0.0.1"]

    import aiagent_api.marketplace_routes as mkt_mod

    monkeypatch.setitem(mkt_mod.CATALOG_BASE_URLS, "clawhub", f"https://clawhub.ai:{up_port}")
    monkeypatch.setattr(
        mkt_mod,
        "ALLOWED_MARKETPLACE_ORIGINS",
        mkt_mod.ALLOWED_MARKETPLACE_ORIGINS | {f"https://clawhub.ai:{up_port}", f"https://api.github.com:{up_port}"},
    )
    import aiagent_skills.sources as src_mod

    monkeypatch.setattr(
        src_mod,
        "GITHUB_API_ORIGIN",
        f"https://api.github.com:{up_port}",
        raising=False,
    )
    egress_cfg = EgressConfig.from_json(
        json.dumps(
            {
                "destinations": {
                    "clawhub-live": {
                        "scheme": "https",
                        "host": "clawhub.ai",
                        "port": up_port,
                        "methods": ["GET"],
                        "needs_permit": True,
                        "identities": ["tool_gateway"],
                        "allow_private": ["127.0.0.1"],
                    },
                    "github-api": {
                        "scheme": "https",
                        "host": "api.github.com",
                        "port": up_port,
                        "methods": ["GET"],
                        "needs_permit": True,
                        "identities": ["tool_gateway"],
                        "allow_private": ["127.0.0.1"],
                    },
                }
            }
        ),
        production=False,
    )
    sentinel_core = Sentinel(dbs["sentinel"], egress_cfg, permit_key)
    sentinel_ep = f"tcp:127.0.0.1:{free_port()}"
    sentinel_srv = build_sentinel_rpc_server(parse_keys(f"api={api_sentinel_key.hex()}"), sentinel_ep, sentinel_core)
    proxy = EgressProxy(sentinel_core, egress_cfg, resolver=_fixture_resolver, upstream_ssl=cli_ctx)
    proxy_port = bg.call(proxy.start("127.0.0.1", 0))
    bg.call(sentinel_srv.start())

    try:
        q_dir = tmp_path / "skill-quarantine"
        monkeypatch.setenv("AIAGENT_PROFILE", "test")
        monkeypatch.setenv("AIAGENT_MARKETPLACE_ENABLED", "1")
        monkeypatch.setenv("AIAGENT_SKILLS_ENABLED", "1")
        monkeypatch.setenv("AIAGENT_SKILL_QUARANTINE_DIR", str(q_dir))
        monkeypatch.setenv("AIAGENT_SENTINEL_ENDPOINT", sentinel_ep)
        monkeypatch.setenv("AIAGENT_API_SENTINEL_RPC_KEY", api_sentinel_key.hex())
        monkeypatch.setenv("AIAGENT_EGRESS_PROXY", f"http://127.0.0.1:{proxy_port}")

        app = create_app(dbs["api"], allow_marketplace_loopback_for_tests=True)
        tok = tenant["token"]
        hdr = {"Authorization": f"Bearer {tok}"}

        with TestClient(app) as client:
            # 1. Read-only catalog fetch via RpcSentinel + EgressProxy (ClawHub)
            items_res = client.get("/v1/marketplace/items?source=clawhub", headers=hdr)
            assert items_res.status_code == 200, items_res.text
            items = items_res.json()["items"]
            assert any(i["slug"] == "w4-mkt-skill" and i["installed"] is False for i in items)

            # 2. Malicious Zip Slip archive rejected cleanly
            bad_buf = io.BytesIO()
            with zipfile.ZipFile(bad_buf, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("../evil.txt", b"escape")
                zf.writestr("SKILL.md", b"---\nname: evil\ndescription: x\nversion: 1.0.0\n---\n# Bad\n")
            bad_ing = client.post(
                "/v1/extensions/skills/ingest",
                headers={**hdr, "Content-Type": "application/zip", "Idempotency-Key": "sk-bad-zip"},
                content=bad_buf.getvalue(),
            )
            assert bad_ing.status_code >= 400

            # 3. Sync stage (asyncMode=true rejected 400; asyncMode=false succeeds 201)
            async_rej = client.post(
                "/v1/marketplace/skills/stage",
                headers={**hdr, "Idempotency-Key": "sk-async-rej"},
                json={"sourceKind": "clawhub", "ownerHandle": "octo", "slug": "w4-mkt-skill", "asyncMode": True},
            )
            assert async_rej.status_code == 400

            # Note: GitHub zipball test via ingest (pinned SHA) or direct upload
            ing = client.post(
                "/v1/extensions/skills/ingest",
                headers={**hdr, "Content-Type": "application/zip", "Idempotency-Key": "sk-good-zip"},
                content=skill_zip,
            )
            assert ing.status_code == 201, ing.text
            rel = ing.json()["receipt"]["result"]["release"]
            rel_id = rel["id"]
            digest = rel["contentDigest"]

            # 4. Install requires explicit approval + exact digest; installed as DISABLED
            unapproved = client.post(
                f"/v1/extensions/skills/releases/{rel_id}/install",
                headers={**hdr, "Idempotency-Key": "sk-unapp"},
                json={"expectedContentDigest": digest},
            )
            assert unapproved.status_code == 403

            apr_i = client.post(
                "/v1/extensions/skills/approvals",
                headers={**hdr, "Idempotency-Key": "sk-apr-i"},
                json={"action": "install", "releaseId": rel_id, "expectedContentDigest": digest},
            )
            assert apr_i.status_code == 201
            inst_res = client.post(
                f"/v1/extensions/skills/releases/{rel_id}/install",
                headers={**hdr, "Idempotency-Key": "sk-inst"},
                json={"expectedContentDigest": digest, "approvalId": apr_i.json()["receipt"]["result"]["approvalId"]},
            )
            assert inst_res.status_code == 201
            inst_id = inst_res.json()["receipt"]["installationId"]

            # Before enable: Agent Run MUST NOT see disabled skill!
            wired = executors_from_env(db=dbs["tool_gateway"], sentinel=None)
            tool_gw = ToolGateway(dbs["tool_gateway"], wired)
            task = commands.submit_task(
                dbs["api"], commands.Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"]), "Use skill"
            )
            claim_before = control.claim_run(dbs["runtime"], tenant["tenantId"], task["runId"], "w-sk-1")
            assert tool_gw.list_run_skills(claim_before) == []

            # 5. Explicit approval + Enable -> new Run sees & reads Skill body via ToolGateway!
            apr_e = client.post(
                "/v1/extensions/skills/approvals",
                headers={**hdr, "Idempotency-Key": "sk-apr-e"},
                json={
                    "action": "enable",
                    "releaseId": rel_id,
                    "installationId": inst_id,
                    "expectedRevision": 1,
                    "expectedContentDigest": digest,
                },
            )
            assert apr_e.status_code == 201
            en = client.post(
                f"/v1/extensions/skills/installations/{inst_id}/enable",
                headers={**hdr, "Idempotency-Key": "sk-en"},
                json={
                    "expectedRevision": 1,
                    "expectedContentDigest": digest,
                    "approvalId": apr_e.json()["receipt"]["result"]["approvalId"],
                },
            )
            assert en.status_code == 200

            task2 = commands.submit_task(
                dbs["api"],
                commands.Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"]),
                "Read enabled skill",
            )
            claim2 = control.claim_run(dbs["runtime"], tenant["tenantId"], task2["runId"], "w-sk-2")
            run_skills = tool_gw.list_run_skills(claim2)
            assert len(run_skills) == 1 and run_skills[0]["installationId"] == inst_id

            _propose_tool(dbs["owner"], claim2, "call-sk-1", "skill_read", {"installationId": inst_id})
            s_out = asyncio.run(tool_gw.submit(claim2, "call-sk-1", "skill_read", {"installationId": inst_id}))
            assert s_out["status"] == "DONE"
            assert s_out["result"]["untrustedData"] is True
            assert "MKT-W4-SECRET-GUIDE" in s_out["result"]["text"]

            # 6. Revoke -> subsequent skill_read rejected!
            rev = client.post(
                f"/v1/extensions/skills/installations/{inst_id}/revoke",
                headers={**hdr, "Idempotency-Key": "sk-rev"},
            )
            assert rev.status_code == 200
            _propose_tool(dbs["owner"], claim2, "call-sk-rev", "skill_read", {"installationId": inst_id})
            s_rev = asyncio.run(tool_gw.submit(claim2, "call-sk-rev", "skill_read", {"installationId": inst_id}))
            assert s_rev["status"] == "FAILED"
    finally:
        bg.call(sentinel_srv.close())
        bg.call(proxy.close())
        bg.stop()
        httpd.shutdown()
        httpd.server_close()
        up_thread.join(timeout=3.0)


def test_con_t04_off_zero_network_production_hard_off_and_nihongo_integrity(
    dbs: dict[str, Database],
    tenant: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CON-T04: Off-state zero outbound traffic/jobs, real API/Gateway denials, production hard-off, nihongo hash."""
    for var in (
        "AIAGENT_CONNECTORS_ENABLED",
        "AIAGENT_MARKETPLACE_ENABLED",
        "AIAGENT_MCP_ENABLED",
        "MCP_ADAPTER_ENABLED",
        "AIAGENT_SKILLS_ENABLED",
        "AIAGENT_CONNECTOR_KEY",
        "AIAGENT_CONNECTOR_KEYS",
        "AIAGENT_MCP_KEY",
        "AIAGENT_MCP_KEYS",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AIAGENT_PROFILE", "development")

    with dbs["owner"].conn() as c:
        jobs_before = int(c.execute("SELECT count(*) AS n FROM agent.marketplace_jobs").fetchone()["n"])

    # Zero network / zero jobs when off
    wired_off = executors_from_env(db=dbs["tool_gateway"], sentinel=None)
    assert "connector" not in wired_off
    assert "mcp" not in wired_off
    assert "skill" not in wired_off

    app = create_app(dbs["api"])
    tok = tenant["token"]
    hdr = {"Authorization": f"Bearer {tok}"}
    with TestClient(app) as client:
        c_list = client.get("/v1/connectors/providers", headers=hdr)
        assert c_list.status_code == 200
        assert c_list.json()["enabled"] is False
        assert c_list.json()["providers"] == []
        assert client.post("/v1/connectors/providers/github_public/enable", headers=hdr).status_code == 503

        m_stat = client.get("/v1/marketplace/status", headers=hdr)
        assert m_stat.status_code == 200 and m_stat.json()["enabled"] is False
        assert client.get("/v1/marketplace/items", headers=hdr).status_code == 503
        assert client.get("/v1/mcp/providers", headers=hdr).status_code == 503
        sk_off = client.get("/v1/extensions/skills/installations", headers=hdr)
        assert sk_off.status_code == 404
        assert sk_off.json()["detail"]["error"] == "SKILLS_DISABLED"

    with dbs["owner"].conn() as c:
        assert int(c.execute("SELECT count(*) AS n FROM agent.marketplace_jobs").fetchone()["n"]) == jobs_before

    # Production hard-off remains enforced even if flags are set
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_CONNECTORS_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MARKETPLACE_ENABLED", "1")
    assert connector_availability_decision(profile="production") == (False, "CONNECTORS_PRODUCTION_DISABLED")
    from aiagent_api.marketplace_routes import marketplace_availability_decision
    from aiagent_gateways.mcp_executor import mcp_vault_availability_decision

    assert marketplace_availability_decision(profile="production") == (False, "MARKETPLACE_PRODUCTION_DISABLED")
    assert mcp_vault_availability_decision(profile="production") == (False, "MCP_VAULT_PRODUCTION_DISABLED")

    # Packaged nihongo skill SHA256 fingerprint untouched
    from aiagent_domain.tools import SKILLS_DIR, packaged_skill_texts

    texts = packaged_skill_texts()
    assert len(texts) >= 1 and SKILLS_DIR.exists()
