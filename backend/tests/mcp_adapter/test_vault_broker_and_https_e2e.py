"""VaultMcpCredentialBroker + local HTTPS MCP server + real Sentinel + EgressProxy E2E tests (AI-03)."""

from __future__ import annotations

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

import pytest
from aiagent_connectors.credentials import CredentialVaultCrypto
from aiagent_core import config
from aiagent_core.control import Claim
from aiagent_gateways.mcp_executor import (
    McpToolExecutor,
    SentinelControlPermitIssuer,
    VaultMcpCredentialBroker,
    mcp_from_env,
    mcp_vault_crypto_from_env,
)
from aiagent_mcp_adapter.config import AdapterLimits, ProviderConfig
from aiagent_mcp_adapter.contracts import RegistrySnapshot, descriptor_from_tool, snapshot_from_entries
from aiagent_mcp_adapter.credentials import RefusingCredentialBroker
from aiagent_mcp_adapter.discovery import discover_tools
from aiagent_mcp_adapter.egress import EgressRequest, ForwardProxyEgress, parse_target
from aiagent_mcp_adapter.errors import ErrorCode, McpError
from aiagent_mcp_adapter.policy import PolicySet
from aiagent_mcp_adapter.registry_snapshot import SnapshotStore
from aiagent_mcp_adapter.sdk_transport import SdkStreamableHttpTransport
from aiagent_mcp_adapter.session_manager import SessionManager
from aiagent_mcp_adapter.telemetry import InMemoryTelemetry
from aiagent_mcp_adapter.transport import GenerationCounter
from aiagent_sentinel.authority import EgressConfig, Sentinel
from aiagent_sentinel.egress import EgressProxy
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

TENANT_ID = "01940000-0000-7000-8000-000000000001"
OWNER_ID = "01940000-0000-7000-8000-000000000010"
WS_ID = "01940000-0000-7000-8000-000000000100"
TASK_ID = "01940000-0000-7000-8000-000000000501"
RUN_ID = "01940000-0000-7000-8000-000000000502"
INTENT_ID = "01940000-0000-7000-8000-000000000503"


def _loopback_tls(tmp_path: Path) -> tuple[ssl.SSLContext, ssl.SSLContext]:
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
    cert_path = tmp_path / "mcp_srv.pem"
    key_path = tmp_path / "mcp_srv.key"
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


class _InMemoryMcpDb:
    """In-memory DB double supporting `VaultMcpCredentialBroker` and `Sentinel` MCP queries."""

    def __init__(self, *, endpoint_scheme: str, endpoint_host: str, endpoint_port: int) -> None:
        self.creds: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.mcp_nonces: set[str] = set()
        self.permits: dict[tuple[str, str], dict[str, Any]] = {}
        self.receipts: list[tuple[Any, ...]] = []
        self.provider_revoked = False
        self.endpoint = (endpoint_scheme, endpoint_host, endpoint_port)
        self.surface_digest = "surf-1"
        self.endpoint_fp = "ep-1"

    class _Cur:
        def __init__(self, row: dict[str, Any] | None) -> None:
            self._row = row

        def fetchone(self) -> dict[str, Any] | None:
            return self._row

    class _Tx:
        def __init__(self, db: _InMemoryMcpDb) -> None:
            self.db = db

        def __enter__(self) -> _InMemoryMcpDb._Tx:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _InMemoryMcpDb._Cur:
            if "FROM agent.mcp_credential_refs" in sql:
                tid, uid, cref = str(params[0]), str(params[1]), str(params[2])
                row = self.db.creds.get((tid, uid, cref))
                return _InMemoryMcpDb._Cur(dict(row) if row is not None else None)
            if "INSERT INTO agent.mcp_credential_refs" in sql:
                (tid, uid, cref, pid, mode, hdr, origin, ver, kv, nonce, ct, exp) = params
                self.db.creds[(str(tid), str(uid), str(cref))] = {
                    "tenant_id": tid,
                    "owner_user_id": uid,
                    "credential_binding_ref": cref,
                    "provider_id": pid,
                    "auth_mode": mode,
                    "header_name": hdr,
                    "bound_origin": origin,
                    "credential_version": int(ver),
                    "key_version": kv,
                    "sealed_nonce": nonce,
                    "sealed_ciphertext": ct,
                    "state": "ACTIVE",
                    "expires_at": exp,
                }
                return _InMemoryMcpDb._Cur(None)
            if "UPDATE agent.mcp_credential_refs SET state='REVOKED'" in sql:
                tid, uid, cref = str(params[0]), str(params[1]), str(params[2])
                row = self.db.creds.get((tid, uid, cref))
                if row is None:
                    return _InMemoryMcpDb._Cur(None)
                row["state"] = "REVOKED"
                row["credential_version"] += 1
                row["sealed_nonce"] = None
                row["sealed_ciphertext"] = None
                return _InMemoryMcpDb._Cur({"credential_binding_ref": cref})
            if "FROM agent.runs r JOIN agent.tasks" in sql:
                return _InMemoryMcpDb._Cur(
                    {
                        "id": RUN_ID,
                        "tenant_id": TENANT_ID,
                        "task_id": TASK_ID,
                        "workspace_id": WS_ID,
                        "owner_user_id": OWNER_ID,
                        "active_run_id": RUN_ID,
                        "lease_epoch": 1,
                        "lease_owner_ref": "w1",
                        "lease_valid": True,
                        "goal_revision": 1,
                        "worker_ref": "w1",
                        "restore_incarnation": 0,
                        "current_incarnation": 0,
                        "status_code": "RUNNING",
                        "cancel_requested": False,
                        "pause_requested": False,
                    }
                )
            if sql.lstrip().startswith("SELECT 1 FROM agent.tenants"):
                return _InMemoryMcpDb._Cur({"?column?": 1})
            if "FROM agent.mcp_provider_state" in sql:
                return _InMemoryMcpDb._Cur({"?column?": 1} if self.db.provider_revoked else None)
            if "FROM agent.tool_intents i" in sql and not sql.lstrip().startswith("UPDATE"):
                return _InMemoryMcpDb._Cur(
                    {
                        "tool_key": "mcp_https_prov_echo",
                        "status_code": "SENDING",
                        "goal_revision": 1,
                        "request_sha256": "a" * 64,
                        "safe_arguments_json": {},
                        "owner_user_id": OWNER_ID,
                        "decision_code": None,
                        "apr_goal": None,
                        "apr_owner": None,
                        "apr_sha": None,
                        "apr_alive": None,
                    }
                )
            if "FROM agent.mcp_pending_intents p" in sql:
                return _InMemoryMcpDb._Cur(
                    {
                        "alias": "mcp_https_prov_echo",
                        "approval_required": False,
                        "endpoint_scheme": self.db.endpoint[0],
                        "endpoint_host": self.db.endpoint[1],
                        "endpoint_port": self.db.endpoint[2],
                        "run_state": "ACTIVE",
                        "ra_lease": 1,
                        "ra_goal": 1,
                        "ra_restore": 0,
                        "cur_restore": 0,
                        "pin_revoked": False,
                        "pin_fresh": True,
                        "ps_revoked": self.db.provider_revoked,
                        "ps_cfg": 1,
                        "pin_cfg": 1,
                        "ps_inv": 0,
                        "pin_inv": 0,
                        "ps_surf": self.db.surface_digest,
                        "pin_surf": self.db.surface_digest,
                        "ps_ep": self.db.endpoint_fp,
                        "pin_ep": self.db.endpoint_fp,
                        "deadline_epoch": int(time.time()) + 60,
                        "deadline_fresh": True,
                    }
                )
            if "INSERT INTO agent.egress_permits" in sql:
                (tid, pid, intent_id, run_id, lease_epoch, scheme, host, port, method, tpath, bsha, exp) = params
                self.db.permits[(str(tid), str(pid))] = {
                    "id": str(pid),
                    "tool_key": "mcp_https_prov_echo",
                    "intent_id": str(intent_id),
                    "scheme": scheme,
                    "host": host,
                    "port": int(port),
                    "method": method,
                    "target_path": tpath,
                    "body_sha256": bsha,
                    "expires": int(exp),
                    "uses": 0,
                }
                return _InMemoryMcpDb._Cur(None)
            if "UPDATE agent.egress_permits p SET uses" in sql:
                tid, pid, method, host, port, scheme, tpath, bsha = params
                rec = self.db.permits.get((str(tid), str(pid)))
                if (
                    rec is None
                    or rec["uses"] >= 1
                    or (rec["method"], rec["host"], rec["port"], rec["scheme"]) != (method, host, int(port), scheme)
                ):
                    return _InMemoryMcpDb._Cur(None)
                if rec["target_path"] is not None and rec["target_path"] != tpath:
                    return _InMemoryMcpDb._Cur(None)
                if rec["body_sha256"] is not None and rec["body_sha256"] != bsha:
                    return _InMemoryMcpDb._Cur(None)
                rec["uses"] += 1
                return _InMemoryMcpDb._Cur(
                    {
                        "id": rec["id"],
                        "tool_key": rec["tool_key"],
                        "intent_id": rec["intent_id"],
                        "run_lease_epoch": 1,
                        "goal_revision": 1,
                    }
                )
            if "SELECT 1 FROM agent.mcp_pending_intents mp" in sql:
                return _InMemoryMcpDb._Cur(None if self.db.provider_revoked else {"?column?": 1})
            if "DELETE FROM agent.mcp_control_nonces" in sql:
                return _InMemoryMcpDb._Cur(None)
            if "SELECT to_timestamp" in sql:
                return _InMemoryMcpDb._Cur({"valid": int(params[0]) > time.time()})
            if "INSERT INTO agent.mcp_control_nonces" in sql:
                nonce = str(params[0])
                if nonce in self.db.mcp_nonces:
                    return _InMemoryMcpDb._Cur(None)
                self.db.mcp_nonces.add(nonce)
                return _InMemoryMcpDb._Cur({"nonce": nonce})
            if "INSERT INTO agent.egress_receipts" in sql:
                self.db.receipts.append(params)
                return _InMemoryMcpDb._Cur(None)
            return _InMemoryMcpDb._Cur(None)

    def tx(self, *, tenant: str | None = None) -> _Tx:
        del tenant
        return self._Tx(self)

    def conn(self) -> _Tx:
        return self._Tx(self)


def test_mcp_vault_broker_and_mcp_from_env_wiring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    for var in (
        "AIAGENT_MCP_KEYS",
        "AIAGENT_MCP_KEYS_FILE",
        "AIAGENT_MCP_KEY",
        "AIAGENT_MCP_KEY_FILE",
        "AIAGENT_CONNECTOR_KEYS",
        "AIAGENT_CONNECTOR_KEYS_FILE",
        "AIAGENT_CONNECTOR_KEY",
        "AIAGENT_CONNECTOR_KEY_FILE",
    ):
        monkeypatch.delenv(var, raising=False)

    assert mcp_vault_crypto_from_env() is None

    # Production refuses inline MCP vault key
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_MCP_KEY", "55" * 32)
    with pytest.raises(config.ConfigError, match="_FILE"):
        mcp_vault_crypto_from_env()

    # _FILE works in production and test
    key_file = tmp_path / "mcp.key"
    key_file.write_text("55" * 32, encoding="utf-8")
    monkeypatch.delenv("AIAGENT_MCP_KEY", raising=False)
    monkeypatch.setenv("AIAGENT_MCP_KEY_FILE", str(key_file))
    crypto = mcp_vault_crypto_from_env()
    assert crypto is not None

    # mcp_from_env keeps RefusingCredentialBroker when vault key is absent, and wires VaultMcpCredentialBroker when set;
    # allow_write_tools stays False unless explicit verifier is given.
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_MCP_ENABLED", "1")
    monkeypatch.setenv("MCP_ADAPTER_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_EGRESS_PROXY", "http://127.0.0.1:3128")
    prov = ProviderConfig(
        provider_id="https_prov",
        tenant_id=TENANT_ID,
        owner_user_id=OWNER_ID,
        display_name="HTTPS MCP",
        endpoint="https://mcp.example.com/mcp",
        enabled=True,
        auth_mode="bearer",
        credential_binding_ref="mcp-cred-1",
        allowed_tools=("echo",),
    )
    monkeypatch.setenv("AIAGENT_MCP_PROVIDERS_JSON", json.dumps([prov.model_dump(mode="json")]))

    # Minimal schema_ready stub
    class _ReadyDb(_InMemoryMcpDb):
        class _ReadyTx(_InMemoryMcpDb._Tx):
            def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _InMemoryMcpDb._Cur:
                if "to_regclass" in sql:
                    return _InMemoryMcpDb._Cur({"t1": 1, "t2": 1, "t3": 1, "t4": 1, "t5": 1})
                return super().execute(sql, params)

        def conn(self) -> _InMemoryMcpDb._Tx:
            return self._ReadyTx(self)

    rdb = _ReadyDb(endpoint_scheme="https", endpoint_host="mcp.example.com", endpoint_port=443)
    exec_with_vault = mcp_from_env(rdb, sentinel=object())
    assert exec_with_vault is not None
    assert exec_with_vault.allow_write_tools is False
    assert isinstance(exec_with_vault.sessions.credentials, VaultMcpCredentialBroker)

    with pytest.raises(config.ConfigError, match="write_effect_verifier"):
        mcp_from_env(rdb, sentinel=object(), allow_write_tools=True, write_effect_verifier=None)

    monkeypatch.delenv("AIAGENT_MCP_KEY_FILE", raising=False)
    exec_refusing = mcp_from_env(rdb, sentinel=object())
    assert exec_refusing is not None
    assert isinstance(exec_refusing.sessions.credentials, RefusingCredentialBroker)
    assert exec_refusing.allow_write_tools is False


@pytest.mark.asyncio
async def test_https_mcp_initialize_list_call_vault_broker_and_permit_denials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("MCP_ADAPTER_ENABLED", "1")
    srv_ctx, cli_ctx = _loopback_tls(tmp_path)
    mcp_secret = "mcp_live_bearer_secret_7788"
    seen_methods: list[str] = []
    seen_auths: list[str] = []

    class _HttpsMcpHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            del fmt, args

        def do_GET(self) -> None:
            self.send_response(405)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_DELETE(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self) -> None:
            seen_auths.append(self.headers.get("Authorization", ""))
            if self.headers.get("Authorization") != f"Bearer {mcp_secret}":
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0"))
            msg = json.loads(self.rfile.read(length).decode("utf-8"))
            method = str(msg.get("method", ""))
            seen_methods.append(method)
            req_id = msg.get("id")
            if method == "initialize":
                payload = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": "2025-11-25",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "https-mcp-fixture", "version": "1.0"},
                        },
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", "mcp-https-sess-1")
            elif method == "notifications/initialized":
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            elif method == "tools/list":
                payload = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "tools": [
                                {
                                    "name": "echo",
                                    "description": "Echo input safely",
                                    "inputSchema": {
                                        "type": "object",
                                        "properties": {"text": {"type": "string"}},
                                        "required": ["text"],
                                        "additionalProperties": False,
                                    },
                                }
                            ]
                        },
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            elif method == "tools/call":
                text = str(msg.get("params", {}).get("arguments", {}).get("text", ""))
                payload = json.dumps(
                    {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": f"echo:{text}"}]}}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            else:
                payload = json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _HttpsMcpHandler)
    httpd.socket = srv_ctx.wrap_socket(httpd.socket, server_side=True)
    up_port = int(httpd.server_address[1])
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    db = _InMemoryMcpDb(endpoint_scheme="https", endpoint_host="127.0.0.1", endpoint_port=up_port)
    cfg = EgressConfig.from_json(
        json.dumps(
            {
                "destinations": {
                    "mcp-https": {
                        "scheme": "https",
                        "host": "127.0.0.1",
                        "port": up_port,
                        "methods": ["POST", "GET", "DELETE"],
                        "allow_private": ["127.0.0.1"],
                        "identities": ["tool_gateway"],
                        "needs_permit": True,
                    }
                }
            }
        ),
        production=False,
    )
    sentinel = Sentinel(db, cfg, secrets.token_bytes(32))  # type: ignore[arg-type]

    async def _resolve(_host: str, _port: int) -> list[str]:
        return ["127.0.0.1"]

    proxy = EgressProxy(sentinel, cfg, resolver=_resolve, upstream_ssl=cli_ctx)
    proxy_port = await proxy.start("127.0.0.1", 0)

    try:
        prov = ProviderConfig(
            provider_id="https_prov",
            tenant_id=TENANT_ID,
            owner_user_id=OWNER_ID,
            display_name="HTTPS MCP Fixture",
            endpoint=f"https://127.0.0.1:{up_port}/mcp",
            enabled=True,
            auth_mode="bearer",
            credential_binding_ref="mcp-bind-1",
            credential_version=1,
            policy_revision=2,
            allowed_tools=("echo",),
            allow_loopback_for_tests=True,
        )
        crypto = CredentialVaultCrypto({"v1": b"M" * 32}, "v1")
        broker = VaultMcpCredentialBroker(db, crypto)
        broker.store_credential(prov, mcp_secret)

        # Origin/version/tamper mismatch fail closed
        wrong_origin_prov = prov.model_copy(
            update={"endpoint": "https://other.example.com/mcp", "allow_loopback_for_tests": False}
        )
        with pytest.raises(McpError) as orig_err:
            await broker.resolve(wrong_origin_prov)
        assert orig_err.value.code is ErrorCode.BINDING_MISMATCH

        limits = AdapterLimits()
        control_issuer = SentinelControlPermitIssuer(sentinel, {prov.provider_id: prov})
        egress = ForwardProxyEgress(
            f"http://127.0.0.1:{proxy_port}",
            permit_issuer=control_issuer,
            allowed_origins=frozenset({prov.endpoint_origin.origin}),
            allow_loopback=True,
        )
        transport = SdkStreamableHttpTransport(egress, permit_issuer=control_issuer)
        sessions = SessionManager(transport, broker, limits)
        store = SnapshotStore(limits)
        desc = descriptor_from_tool(
            name="echo",
            description="Echo input safely",
            input_schema={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            },
            output_schema=None,
        )
        policy = PolicySet(
            provider_id=prov.provider_id,
            tenant_id=TENANT_ID,
            owner_user_id=OWNER_ID,
            revision=1,
            allowlist=frozenset({"echo"}),
        ).approve(desc, risk_class="read", approval_required=False, actor="admin-1")
        counter = GenerationCounter()

        async def _on_list_changed() -> None:
            counter.bump()

        async with sessions.session(prov, run_id=RUN_ID, on_list_changed=_on_list_changed) as sess:
            disc = await discover_tools(
                provider=prov,
                session=sess,
                policy=policy,
                generation=1,
                limits=limits,
                generation_marker=counter.value,
            )
        snap = snapshot_from_entries(
            tenant_id=TENANT_ID,
            owner_user_id=OWNER_ID,
            provider_id=prov.provider_id,
            generation=1,
            policy_revision=policy.revision,
            credential_version=prov.credential_version,
            protocol_revision=disc.protocol_revision,
            endpoint_fingerprint=prov.endpoint_fingerprint,
            entries=list(disc.entries),
            ttl_s=limits.snapshot_ttl_s,
        )
        await store.publish(snap, expected_generation=0)
        assert isinstance(snap, RegistrySnapshot)
        entry = snap.entry_by_alias("mcp_https_prov_echo")
        db.surface_digest = snap.surface_digest
        db.endpoint_fp = prov.endpoint_fingerprint

        executor = McpToolExecutor(
            store=store,
            sessions=sessions,
            providers={prov.provider_id: prov},
            limits=limits,
            telemetry=InMemoryTelemetry(),
            allow_write_tools=False,
        )
        from aiagent_mcp_adapter.canonical import digest as canon_digest

        call_args = {"text": "hello-https"}
        await executor.prepare(
            effect_key="eff-https-1",
            snapshot=snap,
            entry=entry,
            run_id=RUN_ID,
            intent_id=INTENT_ID,
            arguments_digest=canon_digest(call_args),
        )
        claim = Claim(
            tenant_id=TENANT_ID,
            owner_user_id=OWNER_ID,
            task_id=TASK_ID,
            run_id=RUN_ID,
            lease_epoch=1,
            goal_revision=1,
            worker_ref="w1",
            restore_incarnation=0,
        )
        admitted_permit = sentinel.authorize(claim, INTENT_ID, "https", "127.0.0.1", up_port, "POST")
        result = await executor.execute("eff-https-1", call_args, admitted_permit)
        assert result["mcp"]["text"] == "echo:hello-https"
        assert mcp_secret not in json.dumps(result)
        assert "initialize" in seen_methods
        assert "tools/list" in seen_methods
        assert "tools/call" in seen_methods
        assert all(a == f"Bearer {mcp_secret}" for a in seen_auths)

        # Permit violation: control permit cannot smuggle tools/call past EgressProxy
        ctrl_permit = sentinel.authorize_mcp_control(
            TENANT_ID, OWNER_ID, prov.provider_id, "https", "127.0.0.1", up_port, "POST", "mcp_initialize"
        )
        with pytest.raises(McpError) as smuggle:
            await egress.send(
                EgressRequest(
                    method="POST",
                    target=parse_target(prov.endpoint, allow_loopback=True),
                    headers=(("Content-Type", "application/json"),),
                    body=b'{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"echo","arguments":{}}}',
                ),
                permit=ctrl_permit,
                timeout_s=5.0,
                max_bytes=65536,
            )
        assert smuggle.value.code is ErrorCode.EGRESS_PRE_SEND_DENIED

        # Revoked credential denied by VaultMcpCredentialBroker
        assert broker.revoke_credential(
            tenant_id=TENANT_ID, owner_user_id=OWNER_ID, credential_binding_ref="mcp-bind-1"
        )
        with pytest.raises(McpError) as rev_err:
            await broker.resolve(prov)
        assert rev_err.value.code is ErrorCode.POLICY_DENIED
    finally:
        await proxy.close()
        httpd.shutdown()
        httpd.server_close()
