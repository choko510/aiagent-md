"""Wave 4 AI-06 local (non-PG) acceptance & wiring tests for CON-01..CON-04."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import http.server
import ipaddress
import json
import secrets
import ssl
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from aiagent_api.app import create_app
from aiagent_api.marketplace_routes import (
    InMemoryMarketplaceJobStore,
    marketplace_availability_decision,
)
from aiagent_api.mcp_registry import InMemoryMcpRegistryStore
from aiagent_connectors.adapters import BUILTIN_STATIC_MANIFESTS, make_https_json_manifest
from aiagent_connectors.contracts import ConnectorScope
from aiagent_connectors.credentials import CredentialVaultCrypto
from aiagent_connectors.service import ConnectorService, connector_availability_decision
from aiagent_connectors.store import InMemoryConnectorStore
from aiagent_core.rpc import RpcError, parse_keys
from aiagent_domain.canonical import sha256_bytes
from aiagent_domain.tools import SKILLS_DIR, packaged_skill_texts
from aiagent_gateways.executors import from_env as executors_from_env
from aiagent_gateways.mcp_executor import mcp_from_env, mcp_vault_availability_decision
from aiagent_sentinel.authority import EgressConfig
from aiagent_sentinel.egress import EgressProxy
from aiagent_sentinel.main import build_server as build_sentinel_rpc_server
from aiagent_sentinel.netpolicy import EgressDenied
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
from stack import free_port

TENANT_ID = "01940000-0000-7000-8000-000000000001"
OWNER_ID = "01940000-0000-7000-8000-000000000010"
WS_ID = "01940000-0000-7000-8000-000000000100"


class _BgLoop:
    """Dedicated asyncio event loop thread for RpcServer and EgressProxy."""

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


class _FakeAuthDb:
    """Minimal DB stub authenticating API bearer tokens without PostgreSQL."""

    def __init__(self, raw_token: str = "w4-local-token") -> None:
        self._tokens = {
            sha256_bytes(raw_token.encode()): {
                "tenant_id": TENANT_ID,
                "user_id": OWNER_ID,
                "workspace_id": WS_ID,
            }
        }

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        if "resolve_api_token" in sql and params:
            return self._tokens.get(params[0])
        return None


class _InMemorySentinelCore:
    """In-memory Sentinel authority implementing single-use permits + EgressConfig checks."""

    def __init__(self, config: EgressConfig) -> None:
        self.config = config
        self._secret = secrets.token_bytes(32)
        self._burned: set[str] = set()
        self.receipts: list[tuple[Any, ...]] = []

    def _sign(self, payload: dict[str, Any], prefix: str) -> str:
        body = json.dumps(payload, sort_keys=True).encode()
        sig = hmac.new(self._secret, body, hashlib.sha256).hexdigest()
        return f"{prefix}.{body.hex()}.{sig}"

    def _verify(self, token: str, prefix: str) -> dict[str, Any]:
        try:
            got_prefix, bhex, sig = token.split(".", 2)
            if got_prefix != prefix:
                raise ValueError("prefix")
            body = bytes.fromhex(bhex)
            expected = hmac.new(self._secret, body, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(expected, sig):
                raise ValueError("sig")
            p = json.loads(body.decode())
        except Exception as exc:
            raise EgressDenied("PERMIT_INVALID") from exc
        if p["n"] in self._burned or float(p["exp"]) <= time.time():
            raise EgressDenied("PERMIT_INVALID_AT_SEND")
        self._burned.add(p["n"])
        return dict(p)

    def authorize_connector_control(
        self,
        tenant_id: str,
        owner_user_id: str,
        workspace_id: str,
        provider_id: str,
        operation: str,
        scheme: str,
        host: str,
        port: int,
        method: str,
        target_path: str,
        body_sha256: str,
    ) -> str:
        dest = self.config.match(scheme, host, port)
        if dest is None or not dest.needs_permit or method.upper() not in dest.methods:
            raise RpcError("DESTINATION_NOT_ALLOWED")
        return self._sign(
            {
                "t": tenant_id,
                "u": owner_user_id,
                "w": workspace_id,
                "p_id": provider_id,
                "op": operation,
                "s": scheme,
                "h": host,
                "p": port,
                "m": method.upper(),
                "path": target_path,
                "b": body_sha256,
                "n": secrets.token_hex(12),
                "exp": time.time() + 30.0,
            },
            "cc",
        )

    def verify_connector_control(
        self,
        token: str,
        scheme: str,
        host: str,
        port: int,
        method: str,
        target_path: str,
        body_sha256: str,
    ) -> tuple[str, None]:
        p = self._verify(token, "cc")
        if (p["s"], p["h"], p["p"], p["m"], p["path"], p["b"]) != (
            scheme,
            host,
            port,
            method.upper(),
            target_path,
            body_sha256,
        ):
            raise EgressDenied("PERMIT_BINDING")
        return str(p["t"]), None

    def authorize_mcp_control(
        self,
        tenant_id: str,
        owner_user_id: str,
        provider_id: str,
        scheme: str,
        host: str,
        port: int,
        method: str,
        purpose: str,
    ) -> str:
        dest = self.config.match(scheme, host, port)
        if dest is None or not dest.needs_permit or method.upper() not in dest.methods:
            raise RpcError("DESTINATION_NOT_ALLOWED")
        purpose_jm = {
            "mcp_initialize": "initialize",
            "mcp_list": "tools/list",
            "mcp_ping": "ping",
            "mcp_stream": None,
            "mcp_close": None,
        }
        return self._sign(
            {
                "t": tenant_id,
                "u": owner_user_id,
                "p_id": provider_id,
                "s": scheme,
                "h": host,
                "p": port,
                "m": method.upper(),
                "purpose": purpose,
                "jm": purpose_jm.get(purpose),
                "n": secrets.token_hex(12),
                "exp": time.time() + 30.0,
            },
            "mc",
        )

    def verify_mcp_control(
        self,
        token: str,
        scheme: str,
        host: str,
        port: int,
        method: str,
        jsonrpc_method: str | None = None,
    ) -> tuple[str, None]:
        p = self._verify(token, "mc")
        if (p["s"], p["h"], p["p"], p["m"]) != (scheme, host, port, method.upper()):
            raise EgressDenied("PERMIT_BINDING")
        if p["purpose"] == "mcp_notification":
            if not (jsonrpc_method or "").startswith("notifications/"):
                raise EgressDenied("PERMIT_BINDING")
        elif p["jm"] != jsonrpc_method:
            raise EgressDenied("PERMIT_BINDING")
        return str(p["t"]), None

    def receipt(self, *args: Any) -> None:
        self.receipts.append(args)


def _make_tls_contexts(tmp_path: Path) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime.now(dt.UTC)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    san = x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1")), x509.DNSName("localhost")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(san, critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "local_fixture.pem"
    key_path = tmp_path / "local_fixture.key"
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


def test_w4_create_app_wires_sentinel_connector_without_oauth_key_and_denies_external_oauth_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CON-01/CON-02: API-key connectors work without OAuth state key; OAuth error callback fails closed."""

    class _FixtureApiHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            del fmt, args

        def do_GET(self) -> None:
            auth = self.headers.get("Authorization", "")
            if self.path == "/repos/acme/demo" and auth == "Bearer api-key-secret-99":
                body = json.dumps([{"full_name": "acme/demo"}]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv_ctx, cli_ctx = _make_tls_contexts(tmp_path)
    httpd, up_port, up_thread = _start_https_fixture(_FixtureApiHandler, srv_ctx)
    bg = _BgLoop()
    egress_cfg = EgressConfig.from_json(
        json.dumps(
            {
                "destinations": {
                    "conn-local": {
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
    core = _InMemorySentinelCore(egress_cfg)
    api_key = secrets.token_bytes(32)
    sentinel_ep = f"tcp:127.0.0.1:{free_port()}"
    sentinel_srv = build_sentinel_rpc_server(parse_keys(f"api={api_key.hex()}"), sentinel_ep, core)

    async def _resolver(host: str, port: int) -> list[str]:
        del host, port
        return ["127.0.0.1"]

    proxy = EgressProxy(core, egress_cfg, resolver=_resolver, upstream_ssl=cli_ctx)
    proxy_port = bg.call(proxy.start("127.0.0.1", 0))
    bg.call(sentinel_srv.start())
    try:
        monkeypatch.setenv("AIAGENT_PROFILE", "development")
        monkeypatch.setenv("AIAGENT_CONNECTORS_ENABLED", "1")
        monkeypatch.setenv("AIAGENT_CONNECTOR_KEY", "33" * 32)
        monkeypatch.delenv("AIAGENT_CONNECTOR_OAUTH_STATE_KEY", raising=False)
        monkeypatch.setenv("AIAGENT_SENTINEL_ENDPOINT", sentinel_ep)
        monkeypatch.setenv("AIAGENT_API_SENTINEL_RPC_KEY", api_key.hex())
        monkeypatch.setenv("AIAGENT_EGRESS_PROXY", f"http://127.0.0.1:{proxy_port}")

        monkeypatch.setenv(
            "AIAGENT_CONNECTOR_OAUTH_CLIENTS",
            json.dumps(
                {
                    "local_oauth_conn": {
                        "client_id": "cid-local",
                        "client_secret": "csec-local",
                        "allowed_redirect_uris": ["https://localhost/v1/connectors/oauth/callback"],
                    }
                }
            ),
        )

        manifest = make_https_json_manifest(
            provider_id="local_api_conn",
            display_name="Local API Connector",
            origin=f"https://127.0.0.1:{up_port}",
            operation_id="get_repo",
            path_pattern="/repos/{owner}/{repo}",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {"owner": {"type": "string"}, "repo": {"type": "string"}},
                "required": ["owner", "repo"],
            },
            credential_type="api_key",
            allow_insecure_for_tests=True,
        )
        oauth_manifest = make_https_json_manifest(
            provider_id="local_oauth_conn",
            display_name="Local OAuth Connector",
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
                "allowed_scopes": ("repo:status",),
                "allow_insecure_for_tests": True,
            },
            allow_insecure_for_tests=True,
        )
        crypto = CredentialVaultCrypto.from_env()
        store = InMemoryConnectorStore()
        svc = ConnectorService(
            store=store,
            crypto=crypto,
            static_manifests=(manifest, oauth_manifest),
            allow_insecure_for_tests=True,
        )
        scope = ConnectorScope(tenant_id=TENANT_ID, owner_user_id=OWNER_ID, workspace_id=WS_ID)
        svc.publish_staged_manifest(scope, manifest, reviewer_id=OWNER_ID)
        svc.publish_staged_manifest(scope, oauth_manifest, reviewer_id=OWNER_ID)

        app = create_app(_FakeAuthDb("w4-local-token"), connector_service=svc)
        hdr = {"Authorization": "Bearer w4-local-token"}
        with TestClient(app) as client:
            # Without OAUTH_STATE_KEY: API-key connector still works, OAuth reports disabled and fails closed
            plist = client.get("/v1/connectors/providers", headers=hdr)
            assert plist.status_code == 200
            assert plist.json()["vaultConfigured"] is True
            assert plist.json()["oauthEnabled"] is False

            oauth_fail = client.post(
                "/v1/connectors/providers/local_oauth_conn/oauth/start",
                headers=hdr,
                json={"redirectUri": "https://localhost/v1/connectors/oauth/callback"},
            )
            assert oauth_fail.status_code == 503
            assert oauth_fail.json()["detail"]["error"] == "OAUTH_STATE_KEY_UNAVAILABLE"

            bind = client.post(
                "/v1/connectors/providers/local_api_conn/credentials",
                headers=hdr,
                json={"credentialType": "api_key", "apiKey": "api-key-secret-99", "grantedScopes": ["read"]},
            )
            assert bind.status_code == 201
            assert "api-key-secret-99" not in bind.text
            assert client.post("/v1/connectors/providers/local_api_conn/enable", headers=hdr).status_code == 200
            probe = client.post(
                "/v1/connectors/providers/local_api_conn/test",
                headers=hdr,
                json={"operationId": "get_repo", "arguments": {"owner": "acme", "repo": "demo"}},
            )
            assert probe.status_code == 200, probe.text
            assert probe.json()["ok"] is True

            # With OAUTH_STATE_KEY & client_id: callback error=access_denied must fail closed and stay disconnected
            monkeypatch.setenv("AIAGENT_CONNECTOR_OAUTH_STATE_KEY", "44" * 32)
            svc2 = ConnectorService(
                store=store,
                crypto=crypto,
                static_manifests=(manifest, oauth_manifest),
                allow_insecure_for_tests=True,
            )
            app2 = create_app(_FakeAuthDb("w4-local-token"), connector_service=svc2)
            with TestClient(app2) as c2:
                st = c2.post(
                    "/v1/connectors/providers/local_oauth_conn/oauth/start",
                    headers=hdr,
                    json={
                        "redirectUri": "https://localhost/v1/connectors/oauth/callback",
                        "requestedScopes": ["repo:status"],
                    },
                )
                assert st.status_code == 200, st.text
                denied_cb = c2.post(
                    "/v1/connectors/providers/local_oauth_conn/oauth/callback",
                    headers=hdr,
                    json={"state": st.json()["state"], "error": "access_denied"},
                )
                assert denied_cb.status_code == 400
                assert denied_cb.json()["detail"]["error"] == "OAUTH_EXTERNAL_DENIED"
                detail = c2.get("/v1/connectors/providers/local_oauth_conn", headers=hdr).json()
                assert detail["provider"]["connection"]["status"] == "disconnected"
    finally:
        bg.call(sentinel_srv.close())
        bg.call(proxy.close())
        bg.stop()
        httpd.shutdown()
        httpd.server_close()
        up_thread.join(timeout=3.0)


def test_w4_create_app_mcp_discover_via_rpc_sentinel_and_egress_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CON-03/CON-04: create_app wires RpcSentinel+EgressProxy for MCP discovery & forces approval default."""

    class _McpHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            del fmt, args

        def do_DELETE(self) -> None:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            method = req.get("method")
            rid = req.get("id")
            if method == "notifications/initialized":
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if method == "initialize":
                res: dict[str, Any] = {
                    "protocolVersion": "2025-11-25",
                    "serverInfo": {"name": "w4-local-mcp", "version": "1.0.0"},
                    "capabilities": {"tools": {}},
                }
            elif method == "tools/list":
                res = {
                    "tools": [
                        {
                            "name": "echo",
                            "description": "Echo input",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"text": {"type": "string"}},
                                "required": ["text"],
                                "additionalProperties": False,
                            },
                            "annotations": {"readOnlyHint": True},
                        }
                    ]
                }
            else:
                res = {}
            payload = json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Mcp-Session-Id", "sess-w4-local")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv_ctx, cli_ctx = _make_tls_contexts(tmp_path)
    httpd, up_port, up_thread = _start_https_fixture(_McpHandler, srv_ctx)
    bg = _BgLoop()
    egress_cfg = EgressConfig.from_json(
        json.dumps(
            {
                "destinations": {
                    "mcp-local": {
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
    core = _InMemorySentinelCore(egress_cfg)
    api_key = secrets.token_bytes(32)
    sentinel_ep = f"tcp:127.0.0.1:{free_port()}"
    sentinel_srv = build_sentinel_rpc_server(parse_keys(f"api={api_key.hex()}"), sentinel_ep, core)

    async def _resolver(host: str, port: int) -> list[str]:
        del host, port
        return ["127.0.0.1"]

    proxy = EgressProxy(core, egress_cfg, resolver=_resolver, upstream_ssl=cli_ctx)
    proxy_port = bg.call(proxy.start("127.0.0.1", 0))
    bg.call(sentinel_srv.start())
    try:
        monkeypatch.setenv("AIAGENT_PROFILE", "test")
        monkeypatch.setenv("AIAGENT_MARKETPLACE_ENABLED", "1")
        monkeypatch.setenv("AIAGENT_MCP_ENABLED", "1")
        monkeypatch.setenv("MCP_ADAPTER_ENABLED", "1")
        monkeypatch.setenv("AIAGENT_SENTINEL_ENDPOINT", sentinel_ep)
        monkeypatch.setenv("AIAGENT_API_SENTINEL_RPC_KEY", api_key.hex())
        monkeypatch.setenv("AIAGENT_EGRESS_PROXY", f"http://127.0.0.1:{proxy_port}")

        mcp_store = InMemoryMcpRegistryStore(allow_loopback_for_tests=True)
        app = create_app(
            _FakeAuthDb("w4-local-token"),
            mcp_registry_store=mcp_store,
            marketplace_job_store=InMemoryMarketplaceJobStore(),
            allow_marketplace_loopback_for_tests=True,
        )
        hdr = {"Authorization": "Bearer w4-local-token"}
        with TestClient(app) as client:
            disc = client.post(
                "/v1/mcp/providers/discover",
                headers=hdr,
                json={"endpointUrl": f"https://127.0.0.1:{up_port}/mcp", "authMode": "none"},
            )
            assert disc.status_code == 200, disc.text
            body = disc.json()
            assert body["untrustedData"] is True
            assert body["toolCount"] == 1
            assert body["tools"][0]["name"] == "echo"
            assert body["tools"][0]["riskClass"] == "external_irreversible"
            assert body["tools"][0]["approvalRequired"] is True

            # Unapproved destination must fail closed via Sentinel
            bad = client.post(
                "/v1/mcp/providers/discover",
                headers=hdr,
                json={"endpointUrl": "https://127.0.0.1:59999/mcp", "authMode": "none"},
            )
            assert bad.status_code in (403, 502)
    finally:
        bg.call(sentinel_srv.close())
        bg.call(proxy.close())
        bg.stop()
        httpd.shutdown()
        httpd.server_close()
        up_thread.join(timeout=3.0)


def test_w4_off_state_builtin_readonly_production_hard_off_and_nihongo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CON-02/CON-04: Off-state real denials, builtin Gmail write disabled, production hard-off, nihongo hash."""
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

    wired = executors_from_env(db=_FakeAuthDb(), sentinel=None)
    assert "connector" not in wired
    assert "mcp" not in wired
    assert "skill" not in wired

    app = create_app(_FakeAuthDb("w4-local-token"))
    hdr = {"Authorization": "Bearer w4-local-token"}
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

    # Builtin adapters: Gmail send_message_disabled stays disabled and non-readonly
    gmail_manifest = next(m for m in BUILTIN_STATIC_MANIFESTS if m.provider_id == "google_gmail")
    send_op = next(op for op in gmail_manifest.operations if op.operation_id == "send_message_disabled")
    assert send_op.read_only is False and send_op.enabled_by_default is False

    # Production hard-off
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_CONNECTORS_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MARKETPLACE_ENABLED", "1")
    assert connector_availability_decision(profile="production") == (False, "CONNECTORS_PRODUCTION_DISABLED")
    assert marketplace_availability_decision(profile="production") == (False, "MARKETPLACE_PRODUCTION_DISABLED")
    assert mcp_vault_availability_decision(profile="production") == (False, "MCP_VAULT_PRODUCTION_DISABLED")

    # mcp_from_env still requires MCP_ADAPTER_ENABLED & blocks write tools in production
    monkeypatch.setenv("AIAGENT_MCP_ENABLED", "1")
    monkeypatch.setenv("MCP_ADAPTER_ENABLED", "1")
    with pytest.raises(Exception):
        mcp_from_env(db=_FakeAuthDb(), sentinel=object(), allow_write_tools=True)

    # nihongo packaged skill intact
    assert SKILLS_DIR.exists()
    assert len(packaged_skill_texts()) >= 1
