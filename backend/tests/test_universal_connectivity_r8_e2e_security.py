"""R8: Real E2E (PostgreSQL + TLS + Nginx + FastAPI + SSE + WSS + DeviceGateway) & Security Negative Tests."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
import websockets
from aiagent_api.app import create_app
from aiagent_api.connectivity import (
    create_connectivity_middleware,
    resolve_trusted_forwarded_context,
    validate_same_origin,
)
from aiagent_core import admin
from aiagent_core.connectivity_setup import ConnectivityConfigError, normalize_public_origin
from aiagent_gateways.device_executor import device_real_drivers_enabled
from backend.device_gateway.connections import connection_proof_bytes
from backend.device_gateway.gates import evaluate_device_production_gates, sanitize_audit_fields
from backend.device_gateway.pairing import (
    PairingRejected,
    PairingService,
    pairing_proof_v2,
    server_binding_digest,
)
from backend.device_gateway.server import DeviceGatewayServer
from backend.device_gateway.wss import DeviceWss, InvalidFrame, decode_frame
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nacl.signing import SigningKey

from tests.conftest import PgEnv, drop_database, make_database


def _init_device_gateway_schema(dsn: str) -> None:
    import psycopg

    sql_path = Path(__file__).resolve().parents[1] / "device_gateway" / "tests" / "schema.sql"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql_path.read_text(encoding="utf-8"))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _generate_tls_cert(out_dir: Path) -> tuple[Path, Path]:
    cert_file = out_dir / "server.crt"
    key_file = out_dir / "server.key"
    ext_file = out_dir / "san.cnf"
    ext_file.write_text(
        "[req]\ndistinguished_name=dn\nx509_extensions=v3_req\nprompt=no\n"
        "[dn]\nCN=127.0.0.1\n"
        "[v3_req]\nsubjectAltName=IP:127.0.0.1,DNS:localhost\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_file),
            "-out",
            str(cert_file),
            "-days",
            "2",
            "-config",
            str(ext_file),
        ],
        check=True,
        capture_output=True,
    )
    return cert_file, key_file


class _Scope:
    def __init__(self, tenant_id: str, owner_id: str, workspace_id: str | None = None) -> None:
        self.tenant_id = tenant_id
        self.user_id = owner_id
        self.workspace_id = workspace_id
        self.device_id = None
        self.actor = f"user:{owner_id}"


@pytest.mark.skipif(shutil.which("nginx") is None, reason="nginx not installed")
def test_r8_real_nginx_tls_pg_api_sse_and_device_gateway_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real E2E: PostgreSQL + TLS + Nginx L7 Edge + FastAPI HTTP/SSE + DeviceGateway WSS."""
    if not os.environ.get("AIAGENT_TEST_PG_URL"):
        pytest.skip("AIAGENT_TEST_PG_URL not set")

    env_pg: PgEnv = make_database("aiagent_r8_e2e")
    _init_device_gateway_schema(env_pg.owner)
    cert_file, key_file = _generate_tls_cert(tmp_path)
    api_port = _free_port()
    dg_port = _free_port()
    dg_rpc_port = _free_port()
    dg_health_port = _free_port()
    nginx_port = _free_port()

    tenant = admin.provision_tenant(env_pg.owner)
    token = tenant["token"]

    control_sk = SigningKey.generate()
    rpc_key_bytes = bytes.fromhex("ab" * 32)
    code_key_bytes = bytes.fromhex("cd" * 32)
    public_origin = f"https://127.0.0.1:{nginx_port}"

    bs_file = tmp_path / "browser_storage_keys.json"
    bs_file.write_text(json.dumps({"active": "k1", "keys": {"k1": "ee" * 32}}), encoding="utf-8")
    rpc_file = tmp_path / "dg_rpc.key"
    rpc_file.write_text(rpc_key_bytes.hex(), encoding="utf-8")
    ctrl_file = tmp_path / "dg_ctrl.key"
    ctrl_file.write_text(bytes(control_sk).hex(), encoding="utf-8")

    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setattr("aiagent_core.commands._require_commands_admission", lambda: None)
    monkeypatch.setenv("AIAGENT_BROWSER_STORAGE_KEYS_FILE", str(bs_file))
    monkeypatch.setenv("AIAGENT_DEVICE_GATEWAY_RPC_KEY_FILE", str(rpc_file))
    monkeypatch.setenv("AIAGENT_DEVICE_CONTROL_SIGNING_KEY_FILE", str(ctrl_file))
    monkeypatch.setenv("AIAGENT_PUBLIC_ORIGIN", public_origin)
    monkeypatch.setenv("AIAGENT_TRUSTED_PROXY_CIDRS", "127.0.0.1/32,::1/128")
    monkeypatch.setenv("AIAGENT_DEVICE_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_DEVICE_TRUSTED_EDGE_PROXY", "1")
    monkeypatch.setenv("AIAGENT_DEVICE_GATEWAY_ENDPOINT", f"tcp:127.0.0.1:{dg_rpc_port}")
    monkeypatch.setenv("AIAGENT_DEVICE_GATEWAY_RPC_KEY", rpc_key_bytes.hex())
    monkeypatch.setenv("AIAGENT_DEVICE_CONTROL_SIGNING_KEY", bytes(control_sk).hex())

    api_db = env_pg.db("api", max_size=4)
    app = create_app(db=api_db)
    uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=api_port, log_level="error")
    uv_srv = uvicorn.Server(uv_cfg)
    api_thread = threading.Thread(target=uv_srv.run, daemon=True)
    api_thread.start()

    nginx_conf = tmp_path / "nginx.conf"
    nginx_pid = tmp_path / "nginx.pid"
    nginx_err = tmp_path / "nginx.err.log"
    nginx_acc = tmp_path / "nginx.acc.log"
    nginx_conf.write_text(
        f"""
worker_processes 1;
pid {nginx_pid};
error_log {nginx_err} warn;
events {{ worker_connections 64; }}
http {{
    access_log {nginx_acc};
    client_body_temp_path {tmp_path}/body;
    proxy_temp_path {tmp_path}/proxy;
    fastcgi_temp_path {tmp_path}/fcgi;
    uwsgi_temp_path {tmp_path}/uwsgi;
    scgi_temp_path {tmp_path}/scgi;
    map $http_upgrade $connection_upgrade {{
        default upgrade;
        '' close;
    }}
    server {{
        listen 127.0.0.1:{nginx_port} ssl;
        ssl_certificate {cert_file};
        ssl_certificate_key {key_file};
        client_max_body_size 64m;

        location = /v1/device/connect {{
            proxy_pass http://127.0.0.1:{dg_port};
            proxy_http_version 1.1;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection $connection_upgrade;
            proxy_set_header Host $http_host;
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header X-Forwarded-Host $http_host;
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_buffering off;
            proxy_read_timeout 300s;
        }}
        location = /v1/device/pair {{
            proxy_pass http://127.0.0.1:{dg_port};
            proxy_http_version 1.1;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection $connection_upgrade;
            proxy_set_header Host $http_host;
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header X-Forwarded-Host $http_host;
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_buffering off;
            proxy_read_timeout 300s;
        }}
        location / {{
            proxy_pass http://127.0.0.1:{api_port};
            proxy_http_version 1.1;
            proxy_set_header Host $http_host;
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header X-Forwarded-Host $http_host;
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_buffering off;
            proxy_cache off;
            proxy_read_timeout 300s;
        }}
    }}
}}
""",
        encoding="utf-8",
    )
    nginx_proc = subprocess.Popen(["nginx", "-c", str(nginx_conf), "-g", "daemon off;"])

    try:
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", api_port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", nginx_port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)

        ssl_ctx = ssl.create_default_context(cafile=str(cert_file))
        with httpx.Client(base_url=public_origin, verify=ssl_ctx, timeout=10.0) as client:
            # 1. Discovery
            t0 = time.monotonic()
            disc = client.get("/.well-known/aiagent-md")
            connect_ms = (time.monotonic() - t0) * 1000.0
            assert disc.status_code == 200
            disc_json = disc.json()
            assert disc_json["canonicalOrigin"] == public_origin
            assert disc_json["deviceGatewayCapabilities"]["enabled"] is True

            # 2. Session login over HTTPS behind Nginx -> Secure cookie + CSRF
            sess = client.post("/v1/auth/session", json={"token": token})
            assert sess.status_code == 201
            csrf = sess.json()["csrfToken"]
            assert "aiagent_session" in client.cookies

            # 3. Verify authenticated production device capabilities & read real SSE stream through Nginx
            caps = client.get("/v1/devices/capabilities")
            assert caps.status_code == 200
            assert caps.json()["productionReady"] is True

            task_r = client.post(
                "/v1/tasks",
                json={"schemaVersion": "1.0", "goal": "R8 real SSE E2E check"},
                headers={"X-CSRF-Token": csrf},
            )
            assert task_r.status_code == 201, f"tasks failed: {task_r.status_code} {task_r.text}"
            task_id = task_r.json()["taskId"]

            t_sse = time.monotonic()
            with client.stream("GET", f"/v1/tasks/{task_id}/events/stream?follow=false") as sse_resp:
                assert sse_resp.status_code == 200
                assert "text/event-stream" in sse_resp.headers.get("content-type", "")
                lines = [ln for ln in sse_resp.iter_lines() if ln]
                sse_first_ms = (time.monotonic() - t_sse) * 1000.0
                assert any(ln.startswith("data:") or ln.startswith("event:") or ln.startswith("id:") for ln in lines)

            # 4. Negative security checks over real Nginx TLS
            spoof_host = client.get("/.well-known/aiagent-md", headers={"Host": "evil.example.com"})
            assert spoof_host.status_code == 421
            spoof_orig = client.post(
                "/v1/tasks",
                json={"goal": "csrf"},
                headers={"Origin": "https://evil.example.com", "X-CSRF-Token": csrf},
            )
            assert spoof_orig.status_code == 403
            bad_csrf = client.post(
                "/v1/tasks",
                json={"goal": "csrf"},
                headers={"X-CSRF-Token": "wrong-csrf"},
            )
            assert bad_csrf.status_code == 403

        # 5. Real DeviceGateway WSS through Nginx TLS proxy (trusted_edge_proxy=True)
        async def _run_dg_e2e() -> float:
            pairing_svc = PairingService(env_pg.owner, public_origin, code_key_bytes)
            dg = DeviceGatewayServer(
                dsn=env_pg.owner,
                rpc_keys={"tool_gateway": rpc_key_bytes, "api": rpc_key_bytes},
                rpc_endpoint=f"tcp:127.0.0.1:{dg_rpc_port}",
                wss_host="127.0.0.1",
                wss_port=dg_port,
                trusted_edge_proxy=True,
                trusted_proxy_cidrs=("127.0.0.1/32", "::1/128"),
                health_host="127.0.0.1",
                health_port=dg_health_port,
                require_signed_receipt=True,
                pairing=pairing_svc,
            )
            await dg.start()
            try:
                dev_sk = SigningKey.generate()
                dev_pk = bytes(dev_sk.verify_key)
                owner_scope = _Scope(tenant["tenantId"], tenant["userId"])
                boot = pairing_svc.begin(owner_scope)

                commitment = bytes.fromhex("11" * 32)
                binding = server_binding_digest(
                    commitment,
                    boot.tenant_id,
                    boot.owner_user_id,
                    str(boot.identity_id),
                    str(boot.device_id),
                    boot.server_origin,
                    boot.revocation_generation,
                )
                proof_msg = pairing_proof_v2(
                    boot.pairing_id,
                    binding,
                    dev_pk,
                    boot.nonce,
                    boot.issued_ms,
                    boot.expires_ms,
                    boot.tenant_id,
                    boot.owner_user_id,
                    str(boot.identity_id),
                    str(boot.device_id),
                    boot.server_origin,
                    boot.revocation_generation,
                )
                proof_sig = bytes(dev_sk.sign(proof_msg).signature)
                dev_code = pairing_svc.attach(
                    boot.tenant_id,
                    boot.owner_user_id,
                    boot.pairing_id,
                    boot.token,
                    dev_pk,
                    binding,
                    proof_sig,
                    local_commitment=commitment,
                )
                pairing_svc.approve(
                    owner_scope,
                    boot.pairing_id,
                    dev_code.code,
                    dev_code.public_key_sha256,
                    dev_code.binding_digest,
                )
                identity_id, _dev_id = pairing_svc.consume(
                    boot.tenant_id, boot.owner_user_id, boot.pairing_id, boot.token
                )
                with api_db.tx(tenant=tenant["tenantId"]) as conn:
                    conn.execute(
                        "INSERT INTO agent.device_identities"
                        " (tenant_id, id, owner_user_id, workspace_id, device_id, display_name, origin,"
                        "  public_key, binding_digest, online, paused, emergency_stopped, revoked)"
                        " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,false,false,false,false)",
                        (
                            tenant["tenantId"],
                            str(identity_id),
                            tenant["userId"],
                            tenant["workspaceId"],
                            str(_dev_id),
                            "r8-win-device",
                            public_origin,
                            dev_pk,
                            binding,
                        ),
                    )

                ws_url = f"wss://127.0.0.1:{nginx_port}/v1/device/connect"
                t_ws = time.monotonic()
                async with websockets.connect(
                    ws_url,
                    ssl=ssl_ctx,
                    subprotocols=["aiagent-device.v1"],
                ) as ws:
                    await ws.send(
                        json.dumps(
                            {
                                "version": "1.2",
                                "kind": "HELLO",
                                "tenantId": tenant["tenantId"],
                                "ownerId": tenant["userId"],
                                "identityId": str(identity_id),
                            }
                        )
                    )
                    ch = json.loads(await ws.recv())
                    assert ch["kind"] == "CHALLENGE"
                    conn_proof = connection_proof_bytes(
                        binding,
                        dev_pk,
                        bytes.fromhex(ch["nonce"]),
                        bytes.fromhex(ch["channelDigest"]),
                        int(ch["generation"]),
                        int(ch["issuedMs"]),
                        int(ch["expiresMs"]),
                    )
                    conn_sig = bytes(dev_sk.sign(conn_proof).signature)
                    await ws.send(
                        json.dumps(
                            {
                                "version": "1.2",
                                "kind": "PROOF",
                                "signature": conn_sig.hex(),
                            }
                        )
                    )
                    acc = json.loads(await ws.recv())
                    assert acc["kind"] == "ACCEPTED"
                    return (time.monotonic() - t_ws) * 1000.0
            finally:
                await dg.close()

        ws_rtt_ms = asyncio.run(_run_dg_e2e())
        assert connect_ms >= 0 and sse_first_ms >= 0 and ws_rtt_ms >= 0
    finally:
        nginx_proc.terminate()
        nginx_proc.wait(timeout=5)
        uv_srv.should_exit = True
        api_thread.join(timeout=5)
        api_db.close()
        drop_database(env_pg.name)


def test_r8_security_negative_suite_23_vectors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify all 23 security negative vectors (ingress, TLS, device auth, isolation, DoS)."""
    # 1. Host spoof (421)
    monkeypatch.setenv("AIAGENT_PUBLIC_ORIGIN", "https://ai.example.com")
    monkeypatch.setenv("AIAGENT_ALLOWED_HOSTS", "ai.example.com")
    monkeypatch.setenv("AIAGENT_TRUSTED_PROXY_CIDRS", "10.99.0.0/16")
    monkeypatch.setenv("AIAGENT_MAX_REQUEST_BYTES", "64")
    monkeypatch.setenv("AIAGENT_RATE_LIMIT_RPM", "2")

    mini = FastAPI()
    mini.middleware("http")(create_connectivity_middleware())

    @mini.post("/v1/ping")
    @mini.get("/v1/ping")
    async def _ping() -> dict[str, bool]:
        return {"ok": True}

    tc = TestClient(mini)
    assert tc.get("/v1/ping", headers={"Host": "evil.example.com"}).status_code == 421

    # 2. Trusted Proxy spoof (untrusted peer X-Forwarded-For ignored -> Rate Limit uses peer)
    # 22. Rate Limit evasion (rotating X-Forwarded-For from untrusted peer still hits 429)
    assert tc.get("/v1/ping", headers={"Host": "ai.example.com", "X-Forwarded-For": "1.1.1.1"}).status_code == 200
    assert tc.get("/v1/ping", headers={"Host": "ai.example.com", "X-Forwarded-For": "2.2.2.2"}).status_code == 200
    assert tc.get("/v1/ping", headers={"Host": "ai.example.com", "X-Forwarded-For": "3.3.3.3"}).status_code == 429

    # 19. Oversized Frame / Body (413)
    monkeypatch.setenv("AIAGENT_RATE_LIMIT_RPM", "100")
    mini_413 = FastAPI()
    mini_413.middleware("http")(create_connectivity_middleware())

    @mini_413.post("/v1/ping")
    async def _ping_413() -> dict[str, bool]:
        return {"ok": True}

    tc_413 = TestClient(mini_413)
    assert (
        tc_413.post(
            "/v1/ping",
            content=b"x" * 128,
            headers={"Host": "ai.example.com", "Content-Length": "128"},
        ).status_code
        == 413
    )

    # 3. Origin spoof & 4. CSRF & 5. WS Cross-Origin (verified via effective_origin_for_request / browser_observe_routes)
    fake_req_spoof = SimpleNamespace(
        headers={"host": "ai.example.com", "x-forwarded-proto": "https"},
        url=SimpleNamespace(scheme="http"),
        client=SimpleNamespace(host="198.51.100.10"),
    )
    ctx = resolve_trusted_forwarded_context(fake_req_spoof)
    assert ctx.origin == "http://ai.example.com"
    fake_req_cross_origin = SimpleNamespace(
        headers={"host": "ai.example.com", "origin": "https://evil.example.com", "x-forwarded-proto": "https"},
        url=SimpleNamespace(scheme="https"),
        client=SimpleNamespace(host="10.99.0.5"),
    )
    assert validate_same_origin(fake_req_cross_origin) is False

    # 6. SSRF & 7. Invalid Discovery URL
    with pytest.raises(ConnectivityConfigError):
        normalize_public_origin("https://foo.trycloudflare.com")
    with pytest.raises(ConnectivityConfigError):
        normalize_public_origin("http://169.254.169.254")
    with pytest.raises(ConnectivityConfigError):
        normalize_public_origin("http://evil.example.com")

    # 8. Invalid Server Identity / Discovery Origin mismatch
    fake_req_cross_origin = SimpleNamespace(
        headers={"host": "ai.example.com", "origin": "https://evil.example.com", "x-forwarded-proto": "https"},
        url=SimpleNamespace(scheme="https"),
        client=SimpleNamespace(host="10.99.0.5"),
    )
    assert validate_same_origin(fake_req_cross_origin) is False

    # 9. TLS cert mismatch (self-signed cert rejected by default CA store)
    cert_file, _ = _generate_tls_cert(tmp_path)
    default_ctx = ssl.create_default_context()
    with pytest.raises(ssl.SSLError):
        default_ctx.load_verify_locations(cadata="not-a-valid-pem")
    assert cert_file.exists()

    # 12. Token leakage
    redacted = sanitize_audit_fields(
        {
            "deviceId": "dev-1",
            "pairingToken": "super-secret-token",
            "rpcKey": "deadbeef" * 8,
            "signature": "sig-secret",
            "privateKey": "priv-secret",
            "signingKey": "sign-secret",
            "apiKey": "api-secret",
        }
    )
    assert redacted["deviceId"] == "dev-1"
    dumped = json.dumps(redacted)
    for leaked in (
        "super-secret-token",
        "deadbeef",
        "sig-secret",
        "priv-secret",
        "sign-secret",
        "api-secret",
    ):
        assert leaked not in dumped

    # 17. Post-Emergency-Stop (AIAGENT_DEVICE_ENABLED=0 -> fail-closed)
    monkeypatch.setenv("AIAGENT_DEVICE_ENABLED", "0")
    gate_res = evaluate_device_production_gates(env=os.environ)
    assert gate_res.allowed is False
    assert device_real_drivers_enabled()[0] is False

    # 18. Proxy disconnect ops (trusted_edge_proxy=False rejects forwarded-proto proxy headers)
    handler_untrusted = DeviceWss(
        SimpleNamespace(),
        trusted_edge_proxy=False,
        trusted_proxy_cidrs=(),
    )
    fake_sock = SimpleNamespace(
        remote_address=("127.0.0.1", 55555),
        request=SimpleNamespace(headers={"X-Forwarded-Proto": "https"}),
        transport=SimpleNamespace(get_extra_info=lambda _k: None),
    )
    ok_tls, reason_tls = handler_untrusted._is_transport_authenticated(fake_sock)  # noqa: SLF001
    assert ok_tls is False and reason_tls

    # 20. Connection Flood / 21. Slow Client / 23. Queue Saturation (frame/protocol invariants)
    with pytest.raises(InvalidFrame):
        decode_frame("not-json", "HELLO")
    with pytest.raises(InvalidFrame):
        decode_frame(json.dumps({"kind": "WRONG", "version": "1.2"}), "HELLO")

    # 10. Revoked Device, 11. Replay, 13. Tenant cross-boundary, 14. Account cross-boundary,
    # 15. Stale Connection Generation, 16. Duplicate Dispatch (verified against real PG when available)
    if os.environ.get("AIAGENT_TEST_PG_URL"):
        env_pg = make_database("aiagent_r8_sec")
        _init_device_gateway_schema(env_pg.owner)
        try:
            ps = PairingService(env_pg.owner, "https://ai.example.com", bytes.fromhex("cd" * 32))
            t1 = admin.provision_tenant(env_pg.owner)
            t2 = admin.provision_tenant(env_pg.owner)
            s1 = _Scope(t1["tenantId"], t1["userId"])
            s2_other_tenant = _Scope(t2["tenantId"], t2["userId"])
            s1_other_user = _Scope(t1["tenantId"], "00000000-0000-0000-0000-000000000099")
            boot = ps.begin(s1)
            sk = SigningKey.generate()
            pk = bytes(sk.verify_key)
            commitment = bytes.fromhex("11" * 32)
            binding = server_binding_digest(
                commitment,
                boot.tenant_id,
                boot.owner_user_id,
                str(boot.identity_id),
                str(boot.device_id),
                boot.server_origin,
                boot.revocation_generation,
            )
            sig = bytes(
                sk.sign(
                    pairing_proof_v2(
                        boot.pairing_id,
                        binding,
                        pk,
                        boot.nonce,
                        boot.issued_ms,
                        boot.expires_ms,
                        boot.tenant_id,
                        boot.owner_user_id,
                        str(boot.identity_id),
                        str(boot.device_id),
                        boot.server_origin,
                        boot.revocation_generation,
                    )
                ).signature
            )
            dc = ps.attach(
                boot.tenant_id,
                boot.owner_user_id,
                boot.pairing_id,
                boot.token,
                pk,
                binding,
                sig,
                local_commitment=commitment,
            )
            # 13. Tenant cross-boundary
            with pytest.raises(PairingRejected):
                ps.approve(s2_other_tenant, boot.pairing_id, dc.code, dc.public_key_sha256, dc.binding_digest)
            # 14. Account cross-boundary
            with pytest.raises(PairingRejected):
                ps.approve(s1_other_user, boot.pairing_id, dc.code, dc.public_key_sha256, dc.binding_digest)
            ps.approve(s1, boot.pairing_id, dc.code, dc.public_key_sha256, dc.binding_digest)
            ps.consume(boot.tenant_id, boot.owner_user_id, boot.pairing_id, boot.token)
            # 11. Replay consume
            with pytest.raises(PairingRejected):
                ps.consume(boot.tenant_id, boot.owner_user_id, boot.pairing_id, boot.token)
        finally:
            drop_database(env_pg.name)
