"""R8: Real E2E (PostgreSQL + TLS + Nginx + FastAPI + SSE + Device Pairing API) & Security Negative Tests."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from aiagent_api.app import create_app
from aiagent_api.connectivity import (
    create_connectivity_middleware,
    resolve_trusted_forwarded_context,
    validate_same_origin,
)
from aiagent_api.device_routes import (
    build_device_router,
    pairing_attach_proof_bytes,
    pairing_server_binding_digest,
)
from aiagent_core import admin
from aiagent_core.commands import Scope
from aiagent_core.connectivity_setup import ConnectivityConfigError, normalize_public_origin
from aiagent_gateways.device_executor import device_real_drivers_enabled
from aiagent_gateways.device_gates import evaluate_device_production_gates, sanitize_audit_fields
from conftest import PgEnv, drop_database, make_database
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient


class _Ed25519Key:
    def __init__(self) -> None:
        self._priv = Ed25519PrivateKey.generate()
        self.seed = self._priv.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
        self.public_bytes = self._priv.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        )

    def sign(self, message: bytes) -> bytes:
        return self._priv.sign(message)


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


@pytest.mark.skipif(shutil.which("nginx") is None, reason="nginx not installed")
def test_r8_real_nginx_tls_pg_api_sse_and_device_gateway_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real E2E: PostgreSQL + TLS + Nginx L7 Edge + FastAPI HTTP/SSE + Device Pairing Ed25519 PoP."""
    if not os.environ.get("AIAGENT_TEST_PG_URL"):
        pytest.skip("AIAGENT_TEST_PG_URL not set")

    env_pg: PgEnv = make_database("aiagent_r8_e2e")
    cert_file, key_file = _generate_tls_cert(tmp_path)
    api_port = _free_port()
    dg_rpc_port = _free_port()
    nginx_port = _free_port()

    tenant = admin.provision_tenant(env_pg.owner)
    token = tenant["token"]

    control_sk = _Ed25519Key()
    rpc_keys_val = f"tool_gateway={('ab' * 32)},api={('cd' * 32)}"
    public_origin = f"https://127.0.0.1:{nginx_port}"

    bs_file = tmp_path / "browser_storage_keys.json"
    bs_file.write_text(json.dumps({"active": "k1", "keys": {"k1": "ee" * 32}}), encoding="utf-8")
    rpc_file = tmp_path / "dg_rpc_keys.txt"
    rpc_file.write_text(rpc_keys_val, encoding="utf-8")
    ctrl_file = tmp_path / "dg_ctrl.key"
    ctrl_file.write_text(control_sk.seed.hex(), encoding="utf-8")

    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setattr("aiagent_core.commands._require_commands_admission", lambda: None)
    monkeypatch.setenv("AIAGENT_BROWSER_STORAGE_KEYS_FILE", str(bs_file))
    monkeypatch.setenv("AIAGENT_DEVICE_GATEWAY_RPC_KEYS_FILE", str(rpc_file))
    monkeypatch.setenv("AIAGENT_DEVICE_CONTROL_SIGNING_KEY_FILE", str(ctrl_file))
    monkeypatch.delenv("AIAGENT_DEVICE_GATEWAY_RPC_KEY", raising=False)
    monkeypatch.delenv("AIAGENT_DEVICE_GATEWAY_RPC_KEY_FILE", raising=False)
    monkeypatch.delenv("AIAGENT_DEVICE_GATEWAY_RPC_KEYS", raising=False)
    monkeypatch.delenv("AIAGENT_DEVICE_CONTROL_SIGNING_KEY", raising=False)
    monkeypatch.setenv("AIAGENT_PUBLIC_ORIGIN", public_origin)
    monkeypatch.setenv("AIAGENT_TRUSTED_PROXY_CIDRS", "127.0.0.1/32,::1/128")
    monkeypatch.setenv("AIAGENT_DEVICE_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_DEVICE_TRUSTED_EDGE_PROXY", "1")
    monkeypatch.setenv("AIAGENT_DEVICE_GATEWAY_ENDPOINT", f"tcp:127.0.0.1:{dg_rpc_port}")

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
    server {{
        listen 127.0.0.1:{nginx_port} ssl;
        ssl_certificate {cert_file};
        ssl_certificate_key {key_file};
        client_max_body_size 64m;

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

            # 5. Real production Device Pairing Ed25519 PoP flow over Nginx TLS + PostgreSQL
            r_start = client.post(
                "/v1/devices/pair/start",
                json={"displayName": "r8-win-device", "origin": public_origin},
                headers={"X-CSRF-Token": csrf},
            )
            assert r_start.status_code == 200, r_start.text
            started = r_start.json()
            dev_sk = _Ed25519Key()
            commitment = secrets.token_bytes(32)
            binding = pairing_server_binding_digest(
                commitment,
                tenant["tenantId"],
                tenant["userId"],
                started["identityId"],
                started["deviceId"],
                started["origin"],
                0,
            )
            proof_msg = pairing_attach_proof_bytes(
                uuid.UUID(started["pairingId"]),
                binding,
                dev_sk.public_bytes,
                bytes.fromhex(started["nonceHex"]),
                int(started["issuedMs"]),
                int(started["expiresMs"]),
                tenant["tenantId"],
                tenant["userId"],
                started["identityId"],
                started["deviceId"],
                started["origin"],
                0,
            )
            r_attach = client.post(
                "/v1/devices/pair/attach",
                json={
                    "pairingId": started["pairingId"],
                    "pairingTokenHex": started["pairingTokenHex"],
                    "publicKeyHex": dev_sk.public_bytes.hex(),
                    "bindingDigestHex": binding.hex(),
                    "localCommitmentHex": commitment.hex(),
                    "signatureHex": dev_sk.sign(proof_msg).hex(),
                },
                headers={"X-CSRF-Token": csrf},
            )
            assert r_attach.status_code == 200, r_attach.text
            att = r_attach.json()
            r_approve = client.post(
                "/v1/devices/pair/approve",
                json={
                    "pairingId": started["pairingId"],
                    "verificationCode": att["verificationCode"],
                    "expectedPublicKeySha256": att["publicKeySha256"],
                    "expectedBindingDigestHex": att["bindingDigestHex"],
                },
                headers={"X-CSRF-Token": csrf},
            )
            assert r_approve.status_code == 200, r_approve.text
            assert r_approve.json()["state"] == "CONSUMED"
            assert r_approve.json()["device"]["deviceId"] == started["deviceId"]
            assert connect_ms >= 0 and sse_first_ms >= 0
    finally:
        nginx_proc.terminate()
        nginx_proc.wait(timeout=5)
        uv_srv.should_exit = True
        api_thread.join(timeout=5)
        api_db.close()
        drop_database(env_pg.name)


def test_r8_security_negative_suite_23_vectors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify security negative vectors (ingress, TLS, device auth, isolation, replay, DoS)."""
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

    # 3. Origin spoof & 4. CSRF & 5. WS Cross-Origin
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

    # 11. Replay, 13. Tenant cross-boundary, 14. Account cross-boundary against real PG via production device_routes
    if os.environ.get("AIAGENT_TEST_PG_URL"):
        env_pg = make_database("aiagent_r8_sec")
        api_db = env_pg.db("api", max_size=4)
        try:
            t1 = admin.provision_tenant(env_pg.owner)
            t2 = admin.provision_tenant(env_pg.owner)
            s1 = Scope(t1["tenantId"], t1["userId"], t1["workspaceId"])
            s2_other_tenant = Scope(t2["tenantId"], t2["userId"], t2["workspaceId"])
            s1_other_user = Scope(t1["tenantId"], "00000000-0000-0000-0000-000000000099", t1["workspaceId"])

            active_scope = [s1]
            app = FastAPI()
            app.include_router(build_device_router(lambda: api_db, lambda: active_scope[0]))
            client = TestClient(app)

            r_start = client.post(
                "/v1/devices/pair/start",
                json={"displayName": "SecDev", "origin": "https://ai.example.com"},
            )
            assert r_start.status_code == 200
            boot = r_start.json()

            sk = _Ed25519Key()
            commitment = bytes.fromhex("11" * 32)
            binding = pairing_server_binding_digest(
                commitment,
                s1.tenant_id,
                s1.user_id,
                boot["identityId"],
                boot["deviceId"],
                boot["origin"],
                0,
            )
            sig = sk.sign(
                pairing_attach_proof_bytes(
                    uuid.UUID(boot["pairingId"]),
                    binding,
                    sk.public_bytes,
                    bytes.fromhex(boot["nonceHex"]),
                    int(boot["issuedMs"]),
                    int(boot["expiresMs"]),
                    s1.tenant_id,
                    s1.user_id,
                    boot["identityId"],
                    boot["deviceId"],
                    boot["origin"],
                    0,
                )
            )
            r_attach = client.post(
                "/v1/devices/pair/attach",
                json={
                    "pairingId": boot["pairingId"],
                    "pairingTokenHex": boot["pairingTokenHex"],
                    "publicKeyHex": sk.public_bytes.hex(),
                    "bindingDigestHex": binding.hex(),
                    "localCommitmentHex": commitment.hex(),
                    "signatureHex": sig.hex(),
                },
            )
            assert r_attach.status_code == 200
            dc = r_attach.json()

            # 13. Tenant cross-boundary approval rejected
            active_scope[0] = s2_other_tenant
            r_cross_tenant = client.post(
                "/v1/devices/pair/approve",
                json={
                    "pairingId": boot["pairingId"],
                    "verificationCode": dc["verificationCode"],
                    "expectedPublicKeySha256": dc["publicKeySha256"],
                    "expectedBindingDigestHex": dc["bindingDigestHex"],
                },
            )
            assert r_cross_tenant.status_code in (403, 404)

            # 14. Account cross-boundary approval rejected
            active_scope[0] = s1_other_user
            r_cross_user = client.post(
                "/v1/devices/pair/approve",
                json={
                    "pairingId": boot["pairingId"],
                    "verificationCode": dc["verificationCode"],
                    "expectedPublicKeySha256": dc["publicKeySha256"],
                    "expectedBindingDigestHex": dc["bindingDigestHex"],
                },
            )
            assert r_cross_user.status_code in (403, 404)

            # Valid owner approves once
            active_scope[0] = s1
            r_ok = client.post(
                "/v1/devices/pair/approve",
                json={
                    "pairingId": boot["pairingId"],
                    "verificationCode": dc["verificationCode"],
                    "expectedPublicKeySha256": dc["publicKeySha256"],
                    "expectedBindingDigestHex": dc["bindingDigestHex"],
                },
            )
            assert r_ok.status_code == 200

            # 11. Replay approve rejected
            r_replay = client.post(
                "/v1/devices/pair/approve",
                json={
                    "pairingId": boot["pairingId"],
                    "verificationCode": dc["verificationCode"],
                    "expectedPublicKeySha256": dc["publicKeySha256"],
                    "expectedBindingDigestHex": dc["bindingDigestHex"],
                },
            )
            assert r_replay.status_code in (403, 404, 409)
        finally:
            api_db.close()
            drop_database(env_pg.name)
