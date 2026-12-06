"""Wave 4 cross-process DeviceGatewayServer <-> Rust Windows DPAPI dispatch integration tests (BD-03..05 / BD-T03)."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import http.client
import json
import os
import secrets
import shutil
import ssl
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from backend.device_gateway.pairing import (
    DeviceCode,
    PairingRejected,
    pairing_proof_v2,
    server_binding_digest,
)
from backend.device_gateway.server import DeviceGatewayServer, build_tls_server_context
from backend.device_gateway.tests.test_relay_live_unit import _FakeAgentDb, _rpc_call
from backend.device_gateway.wss import RECEIPT_DOMAIN
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from nacl.signing import SigningKey, VerifyKey

DRIVER_AUTHORITY_DOMAIN = b"aiagent-device-driver-authority-v1\0"


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _signed_authority_envelope(
    signing: SigningKey,
    *,
    kind: str,
    device_id: str,
    user_id: str,
    tenant_id: str,
    workspace_id: str,
    run_id: str,
    attempt_id: str,
    tool_intent_id: str,
    operation: str,
    args_digest: str,
    connection_generation: int,
    now_ms: int,
    grant_nonce: str,
    permit_nonce: str | None = None,
) -> dict[str, str]:
    ttl_ms = 10_000 if kind == "START_PERMIT" else 30_000
    payload_obj = {
        "kind": kind,
        "deviceId": device_id,
        "userId": user_id,
        "tenantId": tenant_id,
        "workspaceId": workspace_id,
        "runId": run_id,
        "attemptId": attempt_id,
        "toolIntentId": tool_intent_id,
        "operation": operation,
        "windowIdentity": "",
        "windowGeneration": "",
        "argsDigest": args_digest,
        "deviceClaimEpoch": "1",
        "leaseEpoch": "1",
        "goalRevision": "1",
        "restoreIncarnation": "0",
        "connectionGeneration": str(connection_generation),
        "policyRevision": "1",
        "revocationGeneration": "0",
        "issuedAtMs": str(now_ms),
        "expiresAtMs": str(now_ms + ttl_ms),
        "grantNonce": grant_nonce,
        "permitNonce": permit_nonce,
    }
    payload_str = json.dumps(payload_obj, separators=(",", ":"), ensure_ascii=False)
    sig = signing.sign(DRIVER_AUTHORITY_DOMAIN + payload_str.encode("utf-8")).signature
    return {"payload": payload_str, "signatureHex": sig.hex()}


@dataclass
class _MemPairing:
    agent_db: _FakeAgentDb
    tenant_id: str
    owner_id: str
    identity_id: uuid.UUID
    device_id: uuid.UUID
    origin: str
    token: bytes
    nonce: bytes
    issued_ms: int
    expires_ms: int
    request_id: uuid.UUID = field(default_factory=lambda: uuid.UUID(int=1))
    code: str = ""
    public_key: bytes = b""
    binding_digest: bytes = b""
    approved: bool = False
    consumed: bool = False

    def attach(
        self,
        tenant_hint: str,
        owner_hint: str,
        request_id: uuid.UUID,
        token: bytes,
        public_key: bytes,
        binding_digest: bytes,
        signature: bytes,
        local_commitment: bytes = b"",
    ) -> DeviceCode:
        del request_id
        if tenant_hint != self.tenant_id or owner_hint != self.owner_id:
            raise PairingRejected()
        if not hmac.compare_digest(token, self.token):
            raise PairingRejected()
        expected_binding = server_binding_digest(
            local_commitment,
            self.tenant_id,
            self.owner_id,
            str(self.identity_id),
            str(self.device_id),
            self.origin,
            0,
        )
        if not hmac.compare_digest(binding_digest, expected_binding):
            raise PairingRejected()
        payload = pairing_proof_v2(
            self.request_id,
            binding_digest,
            public_key,
            self.nonce,
            self.issued_ms,
            self.expires_ms,
            self.tenant_id,
            self.owner_id,
            str(self.identity_id),
            str(self.device_id),
            self.origin,
            0,
        )
        VerifyKey(public_key).verify(payload, signature)
        self.code = f"{secrets.randbelow(100_000_000):08d}"
        self.public_key = public_key
        self.binding_digest = binding_digest
        return DeviceCode(self.code, hashlib.sha256(public_key).hexdigest(), binding_digest)

    def approve(self, code: str) -> None:
        if not hmac.compare_digest(code, self.code):
            raise PairingRejected()
        self.approved = True
        self.agent_db.identities[(self.tenant_id, self.owner_id, str(self.identity_id))] = {
            "tenant_id": self.tenant_id,
            "owner_user_id": self.owner_id,
            "id": str(self.identity_id),
            "device_id": str(self.device_id),
            "public_key": self.public_key,
            "binding_digest": self.binding_digest,
            "revocation_generation": 0,
            "connection_generation": 0,
            "authority_incarnation": 0,
            "revoked": False,
            "emergency_stopped": False,
            "online": False,
            "last_seen_at": None,
        }

    def consume(self, tenant: str, owner: str, request_id: uuid.UUID, token: bytes) -> tuple[uuid.UUID, uuid.UUID]:
        if (
            tenant != self.tenant_id
            or owner != self.owner_id
            or request_id != self.request_id
            or not hmac.compare_digest(token, self.token)
            or not self.approved
            or self.consumed
        ):
            raise PairingRejected()
        self.consumed = True
        return self.identity_id, self.device_id


def _find_rust_dispatch_fixture() -> str | None:
    explicit = os.environ.get("AIAGENT_RUST_DISPATCH_FIXTURE", "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    candidates: list[Path] = []
    if os.environ.get("CARGO_TARGET_DIR"):
        candidates.append(
            Path(os.environ["CARGO_TARGET_DIR"]) / "debug" / "examples" / "cross_gateway_dispatch_fixture.exe"
        )
    repo_root = Path(__file__).resolve().parents[3]
    candidates.append(
        repo_root / "device-client" / "target" / "debug" / "examples" / "cross_gateway_dispatch_fixture.exe"
    )
    for c in candidates:
        if c.is_file():
            return str(c)
    return shutil.which("cross_gateway_dispatch_fixture")


def _build_self_signed_tls(tmp_path: Path) -> tuple[ssl.SSLContext, Path]:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime.now(dt.UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(private.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(minutes=10))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False)
        .sign(private, hashes.SHA256())
    )
    cert_pem = tmp_path / "cert.pem"
    cert_der = tmp_path / "cert.der"
    key_path = tmp_path / "key.pem"
    cert_pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    cert_der.write_bytes(cert.public_bytes(serialization.Encoding.DER))
    key_path.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return build_tls_server_context(str(cert_pem), str(key_path)), cert_der


def test_device_gateway_server_production_hard_off(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    tls_ctx, _ = _build_self_signed_tls(tmp_path)
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    with pytest.raises(RuntimeError, match="DEVICE_PRODUCTION_DISABLED"):
        DeviceGatewayServer(
            dsn=_FakeAgentDb(),
            rpc_keys={"tool_gateway": secrets.token_bytes(32)},
            rpc_endpoint="tcp:127.0.0.1:0",
            wss_host="127.0.0.1",
            wss_port=0,
            tls_context=tls_ctx,
        )


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI Rust client required")
def test_w4_bd_t03_cross_process_device_gateway_rust_dpapi_dispatch_and_reconcile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    exe = _find_rust_dispatch_fixture()
    if exe is None:
        if os.environ.get("AIAGENT_REQUIRE_RUST_FIXTURE") == "1":
            pytest.fail("cross_gateway_dispatch_fixture.exe not found")
        pytest.skip("cross_gateway_dispatch_fixture.exe not built")

    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    tls_ctx, cert_der = _build_self_signed_tls(tmp_path)
    rpc_key = secrets.token_bytes(32)
    server_signing = SigningKey.generate()
    server_pub_hex = bytes(server_signing.verify_key).hex()

    db = _FakeAgentDb()
    tenant_id = str(uuid.uuid4())
    owner_id = str(uuid.uuid4())
    workspace_id = str(uuid.uuid4())
    task_id = str(uuid.uuid4())
    run_id = str(uuid.uuid4())
    pairing_id = uuid.uuid4()
    identity_id = uuid.uuid4()
    device_id = uuid.uuid4()
    now_ms = int(time.time() * 1000)

    # Pick an ephemeral health port
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        health_port = int(s.getsockname()[1])

    pairing = _MemPairing(
        agent_db=db,
        tenant_id=tenant_id,
        owner_id=owner_id,
        identity_id=identity_id,
        device_id=device_id,
        origin="https://localhost:1",
        token=secrets.token_bytes(32),
        nonce=secrets.token_bytes(32),
        issued_ms=now_ms - 1000,
        expires_ms=now_ms + 115_000,
        request_id=pairing_id,
    )

    async def _run() -> None:
        srv = DeviceGatewayServer(
            dsn=db,
            rpc_keys={"tool_gateway": rpc_key, "api": rpc_key},
            rpc_endpoint="tcp:127.0.0.1:0",
            wss_host="127.0.0.1",
            wss_port=0,
            tls_context=tls_ctx,
            health_port=health_port,
            pairing=pairing,
            require_signed_receipt=True,
            recv_timeout_s=15.0,
        )
        await srv.start()
        try:
            pairing.origin = f"https://localhost:{srv.wss_port}"

            # Verify /healthz & /readyz (off event loop so asyncio health server can respond)
            def _get_json(path: str) -> tuple[int, dict[str, Any]]:
                conn = http.client.HTTPConnection("127.0.0.1", health_port, timeout=3)
                try:
                    conn.request("GET", path)
                    resp = conn.getresponse()
                    return int(resp.status), json.loads(resp.read().decode("utf-8"))
                finally:
                    conn.close()

            st_h, body_h = await asyncio.to_thread(_get_json, "/healthz")
            assert st_h == 200 and body_h["status"] == "alive"
            st_r, body_r = await asyncio.to_thread(_get_json, "/readyz")
            assert st_r == 200 and body_r["ready"] is True

            id_root = tmp_path / "rust-dpapi-root"
            id_root.mkdir()
            proc = await asyncio.create_subprocess_exec(
                exe,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
                intent_1 = "intent-w4-1"
                cfg = {
                    "root": str(id_root),
                    "tenant": tenant_id,
                    "owner": owner_id,
                    "identity": str(identity_id),
                    "device": str(device_id),
                    "origin": pairing.origin,
                    "workspace": workspace_id,
                    "task": task_id,
                    "serverVerifyingKeyHex": server_pub_hex,
                    "certDer": str(cert_der),
                    "pairUrl": f"wss://localhost:{srv.wss_port}/v1/device/pair",
                    "url": f"wss://localhost:{srv.wss_port}/v1/device/connect",
                    "pairingIdHex": pairing_id.hex,
                    "nonceHex": pairing.nonce.hex(),
                    "issuedMs": str(pairing.issued_ms),
                    "expiresMs": str(pairing.expires_ms),
                    "tokenHex": pairing.token.hex(),
                    "closeAfterDispatches": 1,
                    "watchIntentId": intent_1,
                    "reconnectAfterFirst": True,
                }
                proc.stdin.write((json.dumps(cfg) + "\n").encode("utf-8"))
                await proc.stdin.drain()

                async def _read_json_line() -> dict[str, Any]:
                    raw = await asyncio.wait_for(proc.stdout.readline(), 20)
                    if not raw:
                        err = (await proc.stderr.read()).decode("utf-8", "replace")
                        rc = await proc.wait()
                        raise AssertionError(f"Rust fixture exited rc={rc} stderr={err!r}")
                    return dict(json.loads(raw))

                code_msg = await _read_json_line()
                assert code_msg["kind"] == "CODE"
                pairing.approve(code_msg["code"])
                proc.stdin.write(b"CONTINUE\n")
                await proc.stdin.drain()

                conn_msg = await _read_json_line()
                assert conn_msg == {"kind": "CONNECTED", "generation": 1}

                for _ in range(50):
                    if await srv.registry.get(tenant_id, owner_id, str(device_id)) is not None:
                        break
                    await asyncio.sleep(0.02)

                args_1 = {"deviceId": str(device_id), "operation": "desktop_enumerate_windows"}
                args_sha_1 = hashlib.sha256(_canonical_json(args_1).encode("utf-8")).hexdigest()
                now_d1 = int(time.time() * 1000)
                gn1 = secrets.token_hex(32)
                pn1 = secrets.token_hex(32)
                grant_1 = _signed_authority_envelope(
                    server_signing,
                    kind="CLOUD_GRANT",
                    device_id=str(device_id),
                    user_id=owner_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    run_id=run_id,
                    attempt_id="att-1",
                    tool_intent_id=intent_1,
                    operation="desktop_enumerate_windows",
                    args_digest=args_sha_1,
                    connection_generation=1,
                    now_ms=now_d1,
                    grant_nonce=gn1,
                )
                permit_1 = _signed_authority_envelope(
                    server_signing,
                    kind="START_PERMIT",
                    device_id=str(device_id),
                    user_id=owner_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    run_id=run_id,
                    attempt_id="att-1",
                    tool_intent_id=intent_1,
                    operation="desktop_enumerate_windows",
                    args_digest=args_sha_1,
                    connection_generation=1,
                    now_ms=now_d1,
                    grant_nonce=gn1,
                    permit_nonce=pn1,
                )

                disp_1 = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "tool_gateway",
                    rpc_key,
                    "device.dispatch",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "envelope": {
                            "schemaVersion": "device-action/1",
                            "dispatchId": "disp-w4-1",
                            "deviceId": str(device_id),
                            "toolIntentId": intent_1,
                            "attemptId": "att-1",
                            "operation": "desktop_enumerate_windows",
                            "argsSha256": args_sha_1,
                            "arguments": args_1,
                            "grant": grant_1,
                            "startPermit": permit_1,
                        },
                    },
                )
                assert disp_1["outcome"] == "COMPLETED", disp_1
                res_1 = disp_1["response"]
                assert res_1["status"] == "COMPLETED"
                assert res_1["result"]["readOnly"] is True
                # Verify DPAPI Ed25519 receipt signature with persisted public_key
                VerifyKey(pairing.public_key).verify(
                    RECEIPT_DOMAIN + res_1["receiptPayload"].encode("utf-8"),
                    bytes.fromhex(res_1["receiptSignatureHex"]),
                )

                handled_1 = json.loads(await asyncio.wait_for(proc.stdout.readline(), 20))
                assert handled_1 == {"kind": "HANDLED_DISPATCH", "status": "COMPLETED"}

                reconn_msg = json.loads(await asyncio.wait_for(proc.stdout.readline(), 20))
                assert reconn_msg == {"kind": "RECONNECTED", "generation": 2}
                for _ in range(50):
                    ch = await srv.registry.get(tenant_id, owner_id, str(device_id))
                    if (
                        ch is not None
                        and db.identities[(tenant_id, owner_id, str(identity_id))]["connection_generation"] == 2
                    ):
                        break
                    await asyncio.sleep(0.02)

                # Tampered argsSha256 MUST be rejected pre-send
                tampered_disp = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "tool_gateway",
                    rpc_key,
                    "device.dispatch",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "envelope": {
                            "schemaVersion": "device-action/1",
                            "dispatchId": "disp-w4-tamper",
                            "deviceId": str(device_id),
                            "toolIntentId": "intent-w4-tamper",
                            "attemptId": "att-2",
                            "operation": "desktop_enumerate_windows",
                            "argsSha256": "f" * 64,
                            "arguments": args_1,
                            "grant": grant_1,
                            "startPermit": permit_1,
                        },
                    },
                )
                assert tampered_disp["outcome"] == "REJECTED_PRE_SEND"

                # Stale connection_generation=1 grant MUST be rejected after reconnect (generation=2)
                stale_disp = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "tool_gateway",
                    rpc_key,
                    "device.dispatch",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "envelope": {
                            "schemaVersion": "device-action/1",
                            "dispatchId": "disp-w4-stale",
                            "deviceId": str(device_id),
                            "toolIntentId": "intent-w4-stale",
                            "attemptId": "att-3",
                            "operation": "desktop_enumerate_windows",
                            "argsSha256": args_sha_1,
                            "arguments": args_1,
                            "grant": grant_1,
                            "startPermit": permit_1,
                        },
                    },
                )
                assert stale_disp["outcome"] == "REJECTED_PRE_SEND"
                assert "CONNECTION_GENERATION_MISMATCH" in str(stale_disp.get("error", ""))

                # Clear server receipt cache -> RECEIPT_QUERY over WSS recovers signed receipt without re-exec
                srv.registry._receipts.clear()
                reconciled = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "tool_gateway",
                    rpc_key,
                    "device.lookup_receipt",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "toolIntentId": intent_1,
                    },
                )
                assert reconciled["receipt"] is not None
                assert reconciled["receipt"]["receipt"] == res_1["receipt"]
                assert reconciled["receipt"]["status"] == "COMPLETED"

                # Emergency-stop / revoke disconnect RPC closes live Rust WSS session cleanly
                disc = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "api",
                    rpc_key,
                    "device.disconnect",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "reason": "EMERGENCY_STOP",
                    },
                )
                assert disc["disconnected"] is True
                rc = await asyncio.wait_for(proc.wait(), 15)
                assert rc == 0, (await proc.stderr.read()).decode("utf-8", "replace")
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
        finally:
            await srv.close()

    asyncio.run(_run())
