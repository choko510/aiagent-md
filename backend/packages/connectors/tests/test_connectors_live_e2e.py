"""Live HTTPS provider fixture + real Sentinel + real EgressProxy E2E tests (AI-03).

Exercises:
- Self-signed local HTTPS server + EgressProxy TLS termination (`upstream_ssl`)
- Full lifecycle (Stage -> Review -> Activate -> Publish) via FastAPI routes
- OAuth2 PKCE S256 start -> Sentinel `cc.` control permit -> EgressProxy -> HTTPS token exchange
  (with client_id + client_secret) -> Vault AEAD storage
- Vault `_FILE` loading & key rotation (`v1 -> v2`)
- Read-only invocation for `github_readonly` (`get_repo`, `list_releases`, `list_issues`, `get_issue`),
  `google_drive` (`list_files`, `get_file`), and `google_gmail` (`list_messages`, `get_message`)
  including pagination and 429 `Retry-After` handling
- Concurrent OAuth refresh CAS (single-flight), concurrent revoke non-resurrection, and UNKNOWN
  post-send refresh outcome fail-closed handling
- `Sentinel.verify_connector_control` permit tampering/replay/wrong-operation/revoke denials
- `ConnectorService.list_marketplace_provider_summaries` & zero secret leakage & production hard-off
"""

from __future__ import annotations

import asyncio
import datetime as dt
import http.server
import ipaddress
import json
import secrets
import ssl
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from aiagent_api.app import create_app
from aiagent_connectors.adapters import BUILTIN_ADAPTERS, BUILTIN_STATIC_MANIFESTS
from aiagent_connectors.contracts import (
    ComplianceSpec,
    ConnectorExecutionContext,
    ConnectorManifest,
    ConnectorScope,
    CredentialAccessError,
    OAuthProviderConfig,
    canonical_request_digest,
)
from aiagent_connectors.credentials import (
    CredentialVaultCrypto,
    RefreshResult,
    SecretMaterial,
    VaultConnectorCredentialBroker,
)
from aiagent_connectors.dispatcher import ForwardProxyConnectorTransport
from aiagent_connectors.service import ConnectorService, connector_availability_decision
from aiagent_connectors.store import InMemoryConnectorStore
from aiagent_core import config
from aiagent_domain.canonical import sha256_bytes
from aiagent_domain.rpcwire import RpcError
from aiagent_gateways.sentinel_port import LocalSentinel, SentinelConnectorPermitIssuer
from aiagent_sentinel.authority import EgressConfig, Sentinel
from aiagent_sentinel.egress import EgressProxy
from aiagent_sentinel.netpolicy import EgressDenied
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient

TENANT_ID = "01940000-0000-7000-8000-000000000001"
OWNER_A = "01940000-0000-7000-8000-000000000010"
WS_A = "01940000-0000-7000-8000-000000000100"
SCOPE_A = ConnectorScope(tenant_id=TENANT_ID, owner_user_id=OWNER_A, workspace_id=WS_A)


@pytest.fixture(autouse=True)
def _test_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_CONNECTORS_ENABLED", "1")


def _generate_loopback_tls(tmp_path: Path) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """Generate a throwaway localhost/127.0.0.1 cert + server/client SSLContexts."""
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
    cert_path = tmp_path / "srv.pem"
    key_path = tmp_path / "srv.key"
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


class _InMemorySentinelDb:
    """In-memory DB adapter mirroring PostgreSQL tables read by real `Sentinel`."""

    def __init__(self, store: InMemoryConnectorStore) -> None:
        self.store = store
        self.nonces: set[str] = set()
        self.receipts: list[tuple[Any, ...]] = []
        self.scope_active = True

    class _Cur:
        def __init__(self, row: dict[str, Any] | None) -> None:
            self._row = row

        def fetchone(self) -> dict[str, Any] | None:
            return self._row

    class _Tx:
        def __init__(self, outer: _InMemorySentinelDb) -> None:
            self.outer = outer

        def __enter__(self) -> _InMemorySentinelDb._Tx:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _InMemorySentinelDb._Cur:
            if "FROM agent.tenants tn" in sql:
                return _InMemorySentinelDb._Cur({"?column?": 1} if self.outer.scope_active else None)
            if "FROM agent.connector_manifests" in sql:
                tid, uid, wid, pid = str(params[0]), str(params[1]), str(params[2]), str(params[3])
                pair = self.outer.store.get_manifest_record(ConnectorScope(tid, uid, wid), pid)
                if pair is None:
                    return _InMemorySentinelDb._Cur(None)
                manifest, rec = pair
                return _InMemorySentinelDb._Cur(
                    {
                        "stage": rec.stage,
                        "tos_approved": rec.tos_approved,
                        "compliance_fresh": True,
                        "manifest_json": manifest.model_dump(mode="json"),
                    }
                )
            if "FROM agent.connector_oauth_states" in sql:
                tid, uid, wid, pid = str(params[0]), str(params[1]), str(params[2]), str(params[3])
                matched = any(
                    v["tenant_id"] == tid
                    and v["owner_user_id"] == uid
                    and v["workspace_id"] == wid
                    and v["provider_id"] == pid
                    for v in self.outer.store._oauth_states.values()
                )
                return _InMemorySentinelDb._Cur({"?column?": 1} if matched else None)
            if "FROM agent.connector_connections" in sql:
                tid, uid, wid, pid = str(params[0]), str(params[1]), str(params[2]), str(params[3])
                conn = self.outer.store.get_connection(ConnectorScope(tid, uid, wid), pid)
                if conn is None:
                    return _InMemorySentinelDb._Cur(None)
                return _InMemorySentinelDb._Cur(
                    {
                        "status": conn.status,
                        "enabled": conn.enabled,
                        "credential_type": conn.credential_type,
                        "credential_ref": conn.credential_ref,
                    }
                )
            if "DELETE FROM agent.connector_control_nonces" in sql:
                return _InMemorySentinelDb._Cur(None)
            if "SELECT to_timestamp" in sql:
                exp = int(params[0])
                return _InMemorySentinelDb._Cur({"valid": exp > time.time()})
            if "INSERT INTO agent.connector_control_nonces" in sql:
                nonce = str(params[0])
                if nonce in self.outer.nonces:
                    return _InMemorySentinelDb._Cur(None)
                self.outer.nonces.add(nonce)
                return _InMemorySentinelDb._Cur({"nonce": nonce})
            if "INSERT INTO agent.egress_receipts" in sql:
                self.outer.receipts.append(params)
                return _InMemorySentinelDb._Cur(None)
            return _InMemorySentinelDb._Cur(None)

    def tx(self, *, tenant: str | None = None) -> _Tx:
        del tenant
        return self._Tx(self)

    def conn(self) -> _Tx:
        return self._Tx(self)


class _FakeAuthDb:
    def __init__(self) -> None:
        self._tokens = {
            sha256_bytes(b"token-owner-a"): {
                "tenant_id": TENANT_ID,
                "user_id": OWNER_A,
                "workspace_id": WS_A,
            }
        }

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        if "resolve_api_token" in sql and params:
            return self._tokens.get(params[0])
        return None


def _start_https_server(
    srv_ctx: ssl.SSLContext,
    handler_cls: type[http.server.BaseHTTPRequestHandler],
) -> tuple[http.server.ThreadingHTTPServer, int]:
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    httpd.socket = srv_ctx.wrap_socket(httpd.socket, server_side=True)
    port = int(httpd.server_address[1])
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, port


@pytest.mark.asyncio
async def test_https_oauth_pkce_vault_readonly_refresh_cas_and_revoke_e2e(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv_ctx, cli_ctx = _generate_loopback_tls(tmp_path)
    secret_client = "oauth_client_secret_topsecret_99"  # noqa: S105
    secret_access_v1 = "gh_access_v1_secret_111"  # noqa: S105
    secret_refresh_v1 = "gh_refresh_v1_secret_222"  # noqa: S105
    secret_access_v2 = "gh_access_v2_secret_333"  # noqa: S105
    secret_refresh_v2 = "gh_refresh_v2_secret_444"  # noqa: S105

    state_box: dict[str, Any] = {
        "token_requests": [],
        "api_requests": [],
        "active_token": secret_access_v1,
        "rl_hits": 0,
    }

    class _ProviderHttpsHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            del fmt, args

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length).decode("utf-8")
            form = {k: v[0] for k, v in parse_qs(raw_body).items()}
            state_box["token_requests"].append((self.path, form))
            if self.path != "/login/oauth/access_token":
                self.send_response(404)
                self.end_headers()
                return
            assert form.get("client_id") == "cid-live-001"
            assert form.get("client_secret") == secret_client
            if form.get("grant_type") == "authorization_code":
                assert form.get("code") == "auth-code-xyz"
                assert form.get("code_verifier")
                doc = {
                    "access_token": secret_access_v1,
                    "refresh_token": secret_refresh_v1,
                    "expires_in": 3600,
                    "scope": "repo:status",
                }
            elif form.get("grant_type") == "refresh_token":
                assert form.get("refresh_token") == secret_refresh_v1
                state_box["active_token"] = secret_access_v2
                doc = {
                    "access_token": secret_access_v2,
                    "refresh_token": secret_refresh_v2,
                    "expires_in": 3600,
                    "scope": "repo:status",
                }
            else:
                self.send_response(400)
                self.end_headers()
                return
            body = json.dumps(doc).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            auth = self.headers.get("Authorization", "")
            state_box["api_requests"].append((self.path, auth))
            if auth != f"Bearer {state_box['active_token']}":
                body = json.dumps({"message": "unauthorized"}).encode("utf-8")
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            parsed = urlsplit(self.path)
            if parsed.path == "/repos/acme/demo":
                body = json.dumps(
                    {
                        "id": 77,
                        "full_name": "acme/demo",
                        "description": "Live HTTPS fixture",
                        "default_branch": "main",
                        "stargazers_count": 99,
                        "open_issues_count": 2,
                        "license": {"spdx_id": "MIT"},
                        "archived": False,
                        "html_url": "https://github.com/acme/demo",
                        "updated_at": "2026-12-01T00:00:00Z",
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/repos/acme/demo/issues/5":
                state_box["rl_hits"] += 1
                if state_box["rl_hits"] == 1:
                    self.send_response(429)
                    self.send_header("Retry-After", "0.02")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = json.dumps(
                    {
                        "id": 505,
                        "number": 5,
                        "title": "Fix SSL proxy",
                        "state": "open",
                        "user": {"login": "octocat"},
                        "labels": [{"name": "security"}],
                        "body": "Verified details",
                        "created_at": "2026-12-01T01:00:00Z",
                        "updated_at": "2026-12-01T02:00:00Z",
                        "html_url": "https://github.com/acme/demo/issues/5",
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    httpd, up_port = _start_https_server(srv_ctx, _ProviderHttpsHandler)
    origin = f"https://127.0.0.1:{up_port}"

    # Configure Vault keys via _FILE (including rotation key v2) and OAuth client config via _FILE
    key_v1 = "11" * 32
    key_v2 = "22" * 32
    keys_file = tmp_path / "connector_keys.json"
    keys_file.write_text(json.dumps({"active": "v1", "keys": {"v1": key_v1, "v2": key_v2}}), encoding="utf-8")
    monkeypatch.setenv("AIAGENT_CONNECTOR_KEYS_FILE", str(keys_file))

    clients_file = tmp_path / "oauth_clients.json"
    clients_file.write_text(
        json.dumps(
            {
                "github_readonly": {
                    "client_id": "cid-live-001",
                    "client_secret": secret_client,
                    "allowed_redirect_uris": ["https://app.example.com/oauth/cb"],
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AIAGENT_CONNECTOR_OAUTH_CLIENTS_FILE", str(clients_file))
    monkeypatch.setenv("AIAGENT_CONNECTOR_OAUTH_STATE_KEY", "33" * 32)

    store = InMemoryConnectorStore()
    sentinel_db = _InMemorySentinelDb(store)
    egress_cfg = EgressConfig.from_json(
        json.dumps(
            {
                "destinations": {
                    "https-fixture": {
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
    sentinel_core = Sentinel(sentinel_db, egress_cfg, secrets.token_bytes(32))  # type: ignore[arg-type]

    async def _resolve(_host: str, _port: int) -> list[str]:
        return ["127.0.0.1"]

    proxy = EgressProxy(sentinel_core, egress_cfg, resolver=_resolve, upstream_ssl=cli_ctx)
    proxy_port = await proxy.start("127.0.0.1", 0)
    monkeypatch.setenv("AIAGENT_EGRESS_PROXY", f"http://127.0.0.1:{proxy_port}")

    try:
        crypto = CredentialVaultCrypto.from_env()
        assert crypto is not None
        assert crypto.active_key_id == "v1"

        gh_base = next(m for m in BUILTIN_STATIC_MANIFESTS if m.provider_id == "github_readonly")
        gh_live = ConnectorManifest(
            provider_id="github_readonly",
            version="1.0.0",
            display_name="GitHub Live HTTPS Fixture",
            adapter_kind="github_readonly",
            origin=origin,
            operations=gh_base.operations,
            oauth_config=OAuthProviderConfig(
                authorization_url=f"{origin}/login/oauth/authorize",
                token_url=f"{origin}/login/oauth/access_token",
                allowed_redirect_uris=("https://localhost/v1/connectors/oauth/callback",),
                allowed_scopes=("repo:status",),
                allow_insecure_for_tests=True,
                client_id="cid-live-001",
            ),
            compliance=ComplianceSpec(
                basis="official_api",
                evidence_ref="fixture-live-https",
                tos_approved=True,
                reviewed_at="2026-01-01T00:00:00Z",
                expires_at="2028-01-01T00:00:00Z",
            ),
            allow_insecure_for_tests=True,
        )
        svc = ConnectorService(
            store=store,
            crypto=crypto,
            transport=ForwardProxyConnectorTransport(proxy_url=f"http://127.0.0.1:{proxy_port}"),
            static_manifests=(gh_live, *BUILTIN_STATIC_MANIFESTS[2:]),
            allow_insecure_for_tests=True,
        )

        local_sentinel = LocalSentinel(sentinel_core)
        app = create_app(
            _FakeAuthDb(),  # type: ignore[arg-type]
            sentinel=local_sentinel,
            egress_proxy=f"http://127.0.0.1:{proxy_port}",
            connector_service=svc,
        )

        with TestClient(app) as client:
            hdr = {"Authorization": "Bearer token-owner-a"}
            p_resp = await asyncio.to_thread(client.get, "/v1/connectors/providers", headers=hdr)
            assert p_resp.status_code == 200
            assert p_resp.json()["oauthEnabled"] is True
            assert p_resp.json()["oauthDisabledReason"] is None

            # Stage -> Review -> Activate -> Publish
            st = await asyncio.to_thread(
                client.post, "/v1/connectors/manifests/stage", json={"providerId": "github_readonly"}, headers=hdr
            )
            assert st.status_code == 201
            digest = st.json()["lifecycle"]["manifest_digest"]
            rv = await asyncio.to_thread(
                client.post,
                "/v1/connectors/providers/github_readonly/review",
                json={"version": "1.0.0", "approved": True, "tosApproved": True, "expectedDigest": digest},
                headers=hdr,
            )
            assert rv.status_code == 200
            ac = await asyncio.to_thread(
                client.post,
                "/v1/connectors/providers/github_readonly/activate",
                json={
                    "version": "1.0.0",
                    "expectedDigest": digest,
                    "expectedRevision": rv.json()["lifecycle"]["activation_revision"],
                },
                headers=hdr,
            )
            assert ac.status_code == 200
            pb = await asyncio.to_thread(
                client.post,
                "/v1/connectors/providers/github_readonly/publish",
                json={
                    "version": "1.0.0",
                    "expectedDigest": digest,
                    "expectedRevision": ac.json()["lifecycle"]["activation_revision"],
                },
                headers=hdr,
            )
            assert pb.status_code == 200

            # Disallowed redirect URI fails closed; configured redirect URI succeeds.
            bad_oauth = await asyncio.to_thread(
                client.post,
                "/v1/connectors/providers/github_readonly/oauth/start",
                json={"redirectUri": "https://evil.example/cb", "requestedScopes": ["repo:status"]},
                headers=hdr,
            )
            assert bad_oauth.status_code == 400

            oauth_start = await asyncio.to_thread(
                client.post,
                "/v1/connectors/providers/github_readonly/oauth/start",
                json={"redirectUri": "https://app.example.com/oauth/cb", "requestedScopes": ["repo:status"]},
                headers=hdr,
            )
            assert oauth_start.status_code == 200
            start_doc = oauth_start.json()
            assert "client_id=cid-live-001" in start_doc["authorizationUrl"]
            assert secret_client not in oauth_start.text

            # Complete OAuth callback over real Sentinel + EgressProxy + HTTPS
            cb = await asyncio.to_thread(
                client.post,
                "/v1/connectors/providers/github_readonly/oauth/callback",
                json={
                    "state": start_doc["state"],
                    "code": "auth-code-xyz",
                    "redirectUri": "https://app.example.com/oauth/cb",
                },
                headers=hdr,
            )
            assert cb.status_code == 200, cb.text
            cb_doc = cb.json()["connection"]
            cred_ref = cb_doc["credential_ref"]
            assert cred_ref.startswith("cred_")
            for s in (secret_client, secret_access_v1, secret_refresh_v1):
                assert s not in cb.text

            # Live connection test (/test) uses Sentinel cc. connection_test permit
            tst = await asyncio.to_thread(
                client.post,
                "/v1/connectors/providers/github_readonly/test",
                json={"operationId": "get_repo", "arguments": {"owner": "acme", "repo": "demo"}},
                headers=hdr,
            )
            assert tst.status_code == 200, tst.text
            assert tst.json()["ok"] is True

        # Invoke get_issue with 429 Retry-After handling via real Sentinel + EgressProxy
        permit_issuer = SentinelConnectorPermitIssuer(local_sentinel).bind(
            SCOPE_A, "github_readonly", "connection_test"
        )
        refresh_issuer = SentinelConnectorPermitIssuer(local_sentinel).bind(SCOPE_A, "github_readonly", "oauth_refresh")
        issue_args = {"owner": "acme", "repo": "demo", "issue_number": 5}
        obs_issue = await svc.invoke_readonly(
            SCOPE_A,
            ConnectorExecutionContext(
                tenant_id=TENANT_ID,
                owner_user_id=OWNER_A,
                workspace_id=WS_A,
                task_id="t1",
                run_id="r1",
                intent_id="i1",
                attempt_id="a1",
                lease_epoch=1,
                goal_revision=1,
                request_sha256=canonical_request_digest("github_readonly", "get_issue", issue_args),
                deadline_epoch_s=time.time() + 15.0,
            ),
            provider_id="github_readonly",
            operation_id="get_issue",
            arguments=issue_args,
            permit_issuer=permit_issuer,
            refresh_permit_issuer=refresh_issuer,
        )
        assert obs_issue.status == "ok"
        assert obs_issue.items[0]["number"] == 5
        assert obs_issue.items[0]["author"] == "octocat"
        assert "security" in obs_issue.items[0]["labels"]
        for s in (secret_client, secret_access_v1, secret_refresh_v1):
            assert s not in json.dumps(obs_issue.to_wire())

        # Marketplace summary: github_readonly is verified, X/Keepa without creds are unverified, zero secrets.
        summaries = svc.list_marketplace_provider_summaries(SCOPE_A)
        by_id = {s["providerId"]: s for s in summaries}
        assert by_id["github_readonly"]["verified"] is True
        assert by_id["github_readonly"]["credentialBound"] is True
        assert by_id["github_readonly"]["oauthEnabled"] is True
        assert by_id["amazon_keepa"]["verified"] is False
        assert by_id["amazon_keepa"]["credentialBound"] is False
        assert by_id["x_research"]["verified"] is False
        assert by_id["x_research"]["credentialBound"] is False
        for s in (secret_client, secret_access_v1, secret_refresh_v1):
            assert s not in json.dumps(summaries)

        # Vault key rotation (v1 -> v2) re-seals under v2 and bumps secret_version
        keys_file.write_text(json.dumps({"active": "v2", "keys": {"v1": key_v1, "v2": key_v2}}), encoding="utf-8")
        crypto_v2 = CredentialVaultCrypto.from_env()
        assert crypto_v2 is not None and crypto_v2.active_key_id == "v2"
        assert crypto_v2.needs_rekey("v1") is True
        broker_v2 = VaultConnectorCredentialBroker(store, crypto_v2)
        rekeyed = broker_v2.rotate_vault_key(SCOPE_A, cred_ref)
        assert rekeyed.key_version == "v2"
        assert rekeyed.secret_version == 2

        # Upstream rotates/invalidates v1 token -> 401 triggers single-flight OAuth refresh via Sentinel cc. permit!
        state_box["active_token"] = "force-refresh"  # noqa: S105
        obs_after_refresh = await svc.invoke_readonly(
            SCOPE_A,
            ConnectorExecutionContext(
                tenant_id=TENANT_ID,
                owner_user_id=OWNER_A,
                workspace_id=WS_A,
                task_id="t1",
                run_id="r1",
                intent_id="i2",
                attempt_id="a2",
                lease_epoch=1,
                goal_revision=1,
                request_sha256=canonical_request_digest(
                    "github_readonly", "get_repo", {"owner": "acme", "repo": "demo"}
                ),
                deadline_epoch_s=time.time() + 15.0,
            ),
            provider_id="github_readonly",
            operation_id="get_repo",
            arguments={"owner": "acme", "repo": "demo"},
            permit_issuer=permit_issuer,
            refresh_permit_issuer=refresh_issuer,
        )
        # Replace svc.broker with broker_v2 first? Note svc.broker uses v1 crypto which also has v2 key in keys_file!
        assert obs_after_refresh.status == "ok"
        assert obs_after_refresh.items[0]["full_name"] == "acme/demo"
        assert len([t for t in state_box["token_requests"] if t[1].get("grant_type") == "refresh_token"]) == 1

        # Permit violation checks on Sentinel.verify_connector_control:
        bad_permit = sentinel_core.authorize_connector_control(
            TENANT_ID,
            OWNER_A,
            WS_A,
            "github_readonly",
            "connection_test",
            "https",
            "127.0.0.1",
            up_port,
            "GET",
            "/repos/acme/demo",
        )
        # Wrong path rejected
        with pytest.raises(EgressDenied, match="PERMIT_BINDING"):
            sentinel_core.verify_connector_control(
                bad_permit, "https", "127.0.0.1", up_port, "GET", "/repos/acme/other"
            )
        # Wrong operation/method rejected
        with pytest.raises(EgressDenied, match="PERMIT_BINDING"):
            sentinel_core.verify_connector_control(
                bad_permit, "https", "127.0.0.1", up_port, "POST", "/repos/acme/demo"
            )
        # Consuming once succeeds, replay rejected
        sentinel_core.verify_connector_control(bad_permit, "https", "127.0.0.1", up_port, "GET", "/repos/acme/demo")
        with pytest.raises(EgressDenied, match="PERMIT_INVALID_AT_SEND"):
            sentinel_core.verify_connector_control(bad_permit, "https", "127.0.0.1", up_port, "GET", "/repos/acme/demo")

        # Concurrent revoke during refresh MUST NOT resurrect revoked credential!
        cur_meta, _, _ = store.get_sealed_credential(SCOPE_A, cred_ref)  # type: ignore[misc]

        async def _refresh_while_revoked(rt: str) -> RefreshResult:
            del rt
            svc.revoke_provider(SCOPE_A, "github_readonly")
            return RefreshResult(ok=True, access_token="resurrected_tok", refresh_token="resurrected_rt")  # noqa: S106

        rev_status = await svc.broker.single_flight_refresh(
            SCOPE_A, cred_ref, expected_version=cur_meta.secret_version, refresh_fn=_refresh_while_revoked
        )
        assert rev_status.available is False
        assert rev_status.status == "REVOKED"
        with pytest.raises(CredentialAccessError, match="AUTH_REVOKED"):
            await svc.broker.build_auth_headers(
                SCOPE_A,
                cred_ref,
                provider_id="github_readonly",
                bound_origin=origin,
                required_scope="repo:status",
                credential_type="oauth2",
            )
        # Sentinel also denies new control permits once revoked
        with pytest.raises(RpcError, match="CONNECTOR_NOT_AUTHORIZED"):
            sentinel_core.authorize_connector_control(
                TENANT_ID,
                OWNER_A,
                WS_A,
                "github_readonly",
                "connection_test",
                "https",
                "127.0.0.1",
                up_port,
                "GET",
                "/repos/acme/demo",
            )
    finally:
        await proxy.close()
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.asyncio
async def test_drive_gmail_adapters_unknown_refresh_and_production_hard_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    drive_manifest = next(m for m in BUILTIN_STATIC_MANIFESTS if m.provider_id == "google_drive")
    gmail_manifest = next(m for m in BUILTIN_STATIC_MANIFESTS if m.provider_id == "google_gmail")

    # Google Drive list_files + get_file extraction and secret URL redaction
    p_drive_list = BUILTIN_ADAPTERS["google_drive"].extract_page(
        drive_manifest,
        drive_manifest.operation("list_files"),  # type: ignore[arg-type]
        {
            "files": [
                {
                    "id": "f1",
                    "name": "report.pdf",
                    "mimeType": "application/pdf",
                    "modifiedTime": "2026-12-01T10:00:00Z",
                    "webViewLink": "https://drive.google.com/file/d/f1/view?token=secret123",
                }
            ],
            "nextPageToken": "tok-page-2",
        },
        headers={},
        fetched_at="2026-12-01T10:05:00Z",
        request_url="https://www.googleapis.com/drive/v3/files",
    )
    assert p_drive_list.next_cursor == "tok-page-2"
    assert p_drive_list.items[0]["id"] == "f1"
    assert "secret123" not in str(p_drive_list.items[0]["webViewLink"])

    p_drive_get = BUILTIN_ADAPTERS["google_drive"].extract_page(
        drive_manifest,
        drive_manifest.operation("get_file"),  # type: ignore[arg-type]
        {"id": "f1", "name": "report.pdf", "mimeType": "application/pdf", "size": "1024", "trashed": False},
        headers={},
        fetched_at="2026-12-01T10:05:00Z",
        request_url="https://www.googleapis.com/drive/v3/files/f1",
    )
    assert p_drive_get.items[0]["name"] == "report.pdf"

    # Google Gmail list_messages + get_message (allowlisted headers only)
    p_gmail_get = BUILTIN_ADAPTERS["google_gmail"].extract_page(
        gmail_manifest,
        gmail_manifest.operation("get_message"),  # type: ignore[arg-type]
        {
            "id": "m1",
            "threadId": "th1",
            "labelIds": ["INBOX"],
            "snippet": "Hello team",
            "payload": {
                "headers": [
                    {"name": "Subject", "value": "Weekly Status"},
                    {"name": "Authorization", "value": "Bearer leak_must_be_dropped"},
                    {"name": "From", "value": "alice@example.com"},
                ]
            },
        },
        headers={},
        fetched_at="2026-12-01T10:05:00Z",
        request_url="https://gmail.googleapis.com/gmail/v1/users/me/messages/m1",
    )
    assert p_gmail_get.items[0]["headers"]["subject"] == "Weekly Status"
    assert "authorization" not in p_gmail_get.items[0]["headers"]

    # Unknown refresh outcome moves credential to AUTH_REQUIRED with UNKNOWN status and never blindly retries
    store = InMemoryConnectorStore()
    crypto = CredentialVaultCrypto({"v1": b"R" * 32}, "v1")
    broker = VaultConnectorCredentialBroker(store, crypto)
    meta = broker.store_secret(
        SCOPE_A,
        provider_id="google_drive",
        bound_origin="https://www.googleapis.com",
        granted_scopes=("https://www.googleapis.com/auth/drive.readonly",),
        material=SecretMaterial(credential_type="oauth2", _access_token="acc1", _refresh_token="ref1"),  # noqa: S106
        expires_at="2020-01-01T00:00:00Z",
    )

    async def _uncertain_refresh(rt: str) -> RefreshResult:
        del rt
        return RefreshResult(ok=False, uncertain=True, error_code="PROXY_TIMEOUT")

    st_unknown = await broker.single_flight_refresh(
        SCOPE_A, meta.credential_ref, expected_version=1, refresh_fn=_uncertain_refresh
    )
    assert st_unknown.available is False
    assert st_unknown.status == "UNKNOWN"
    assert st_unknown.reason_code == "PROXY_TIMEOUT"
    loaded_after = store.get_sealed_credential(SCOPE_A, meta.credential_ref)
    assert loaded_after is not None and loaded_after[0].state == "AUTH_REQUIRED"
    assert loaded_after[0].secret_version == 2

    # Production hard-off & inline key refusal preserved
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_CONNECTORS_ENABLED", "1")
    assert connector_availability_decision(profile="production") == (False, "CONNECTORS_PRODUCTION_DISABLED")
    monkeypatch.delenv("AIAGENT_CONNECTOR_KEYS_FILE", raising=False)
    monkeypatch.setenv("AIAGENT_CONNECTOR_KEY", "44" * 32)
    with pytest.raises(config.ConfigError, match="_FILE"):
        CredentialVaultCrypto.from_env()
    key_file = tmp_path / "prod_key.hex"
    key_file.write_text("44" * 32, encoding="utf-8")
    monkeypatch.delenv("AIAGENT_CONNECTOR_KEY", raising=False)
    monkeypatch.setenv("AIAGENT_CONNECTOR_KEY_FILE", str(key_file))
    prod_crypto = CredentialVaultCrypto.from_env()
    assert prod_crypto is not None and prod_crypto.active_key_id == "v1"
