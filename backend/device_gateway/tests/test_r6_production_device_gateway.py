"""R6 Production Device Gateway unit and integration tests.

Verifies:
- Default-OFF fail-closed in production (`DEVICE_PRODUCTION_DISABLED` / `DEVICE_MANAGEMENT_DISABLED_IN_PRODUCTION`)
- Missing-gate fail-closed with exact `remainingGates` reporting in `GET /v1/devices/capabilities`
- All-gates-met production activation (both direct TLS and trusted L7 edge proxy modes)
- Trusted-edge-hop (peer CIDR + `X-Forwarded-Proto: https`) vs untrusted plain WS rejection
- Ed25519 device auth, replay protection (nonce & monotonic heartbeat sequence), stale generation fencing
- Post-E-stop rejection and tenant/account cross-boundary isolation
- Graceful shutdown draining active connections, `/healthz` & `/readyz`, and redacted structured audit logging
- Fail-closed behavior in `DeviceExecutor` when gateway is unreachable/down
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import secrets
import uuid
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("aiagent_api")
from aiagent_api.device_routes import build_device_router
from aiagent_core.commands import Scope
from aiagent_domain import uuid7
from aiagent_gateways.device_dispatch import DeviceAuthoritySigner
from aiagent_gateways.device_executor import (
    DeviceExecutor,
    device_real_drivers_enabled,
    evaluate_device_production_gates,
)
from aiagent_gateways.executors import ExecutorFailed, ExecutorUnknown
from backend.device_gateway.connections import (
    CHALLENGE_TTL_MS,
    HEARTBEAT_DOMAIN,
    Challenge,
    ConnectionChannel,
    ConnectionRejected,
    Session,
    connection_proof_bytes,
)
from backend.device_gateway.gates import (
    evaluate_device_production_gates as gw_evaluate_gates,
)
from backend.device_gateway.gates import sanitize_audit_fields
from backend.device_gateway.server import (
    DeviceGatewayServer,
    build_tls_server_context,
)
from backend.device_gateway.wss import DeviceWss
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nacl.signing import SigningKey
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed
from websockets.typing import Subprotocol


def _build_self_signed_tls(tmp_path: Path) -> tuple[Path, Path]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "gw.crt"
    key_path = tmp_path / "gw.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


def _clear_device_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "AIAGENT_PROFILE",
        "AIAGENT_DEVICE_ENABLED",
        "AIAGENT_DEVICE_REAL_DRIVERS_ENABLED",
        "AIAGENT_DEVICE_GATEWAY_ENDPOINT",
        "AIAGENT_DEVICE_GATEWAY_RPC_KEY",
        "AIAGENT_DEVICE_GATEWAY_RPC_KEY_FILE",
        "AIAGENT_DEVICE_GATEWAY_RPC_KEYS",
        "AIAGENT_DEVICE_GATEWAY_RPC_KEYS_FILE",
        "AIAGENT_DEVICE_CONTROL_SIGNING_KEY",
        "AIAGENT_DEVICE_CONTROL_SIGNING_KEY_FILE",
        "AIAGENT_DEVICE_REQUIRE_SIGNED_RECEIPT",
        "AIAGENT_DEVICE_TLS_CERT_FILE",
        "AIAGENT_DEVICE_TLS_KEY_FILE",
        "AIAGENT_DEVICE_TRUSTED_EDGE_PROXY",
        "AIAGENT_TRUSTED_PROXY_CIDRS",
    ):
        monkeypatch.delenv(var, raising=False)


def _set_all_production_gates(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    use_edge_proxy: bool = False,
) -> dict[str, Any]:
    _clear_device_env(monkeypatch)
    rpc_key = secrets.token_bytes(32)
    signing_seed = secrets.token_bytes(32)
    rpc_key_file = tmp_path / "rpc.key"
    signing_key_file = tmp_path / "control_signing.key"
    rpc_key_file.write_text(rpc_key.hex(), encoding="utf-8")
    signing_key_file.write_text(signing_seed.hex(), encoding="utf-8")

    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_DEVICE_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_DEVICE_GATEWAY_ENDPOINT", "tcp:127.0.0.1:0")
    monkeypatch.setenv("AIAGENT_DEVICE_GATEWAY_RPC_KEY_FILE", str(rpc_key_file))
    monkeypatch.setenv("AIAGENT_DEVICE_CONTROL_SIGNING_KEY_FILE", str(signing_key_file))
    monkeypatch.setenv("AIAGENT_DEVICE_REQUIRE_SIGNED_RECEIPT", "1")

    info: dict[str, Any] = {"rpc_key": rpc_key, "signing_seed": signing_seed}
    if use_edge_proxy:
        monkeypatch.setenv("AIAGENT_DEVICE_TRUSTED_EDGE_PROXY", "1")
        monkeypatch.setenv("AIAGENT_TRUSTED_PROXY_CIDRS", "127.0.0.1/32,::1/128")
    else:
        cert_path, key_path = _build_self_signed_tls(tmp_path)
        monkeypatch.setenv("AIAGENT_DEVICE_TLS_CERT_FILE", str(cert_path))
        monkeypatch.setenv("AIAGENT_DEVICE_TLS_KEY_FILE", str(key_path))
        info["cert_path"] = cert_path
        info["key_path"] = key_path
    return info


class _InMemoryDeviceStore:
    """In-memory store enforcing Ed25519 auth, 60s challenge, replay, generation, E-stop, and tenant/owner isolation."""

    def __init__(self, *, restore_incarnation: int = 0) -> None:
        self._restore = restore_incarnation
        self._identities: dict[tuple[str, str, uuid.UUID], dict[str, Any]] = {}
        self._challenges: dict[tuple[str, uuid.UUID, bytes], dict[str, Any]] = {}
        self._sessions: dict[tuple[str, uuid.UUID], dict[str, Any]] = {}

    def add_identity(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        identity_id: uuid.UUID,
        device_id: uuid.UUID,
        public_key: bytes,
        binding_digest: bytes,
        revoked: bool = False,
        emergency_stopped: bool = False,
        authority_incarnation: int = 0,
    ) -> None:
        self._identities[(tenant_id, owner_id, identity_id)] = {
            "tenant_id": tenant_id,
            "owner_id": owner_id,
            "identity_id": identity_id,
            "device_id": device_id,
            "public_key": public_key,
            "binding_digest": binding_digest,
            "connection_generation": 0,
            "revocation_generation": 0,
            "authority_incarnation": authority_incarnation,
            "revoked": revoked,
            "emergency_stopped": emergency_stopped,
        }

    def trigger_estop(self, tenant_id: str, owner_id: str, identity_id: uuid.UUID) -> None:
        rec = self._identities[(tenant_id, owner_id, identity_id)]
        rec["emergency_stopped"] = True
        sess = self._sessions.get((tenant_id, identity_id))
        if sess is not None:
            sess["valid"] = False

    def challenge(self, tenant: str, owner: str, identity_id: uuid.UUID, channel: ConnectionChannel) -> Challenge:
        if not channel._bind(tenant, owner, identity_id) or not channel._consume_challenge_budget():
            raise ConnectionRejected()
        rec = self._identities.get((tenant, owner, identity_id))
        if rec is None or rec["revoked"] or rec["emergency_stopped"] or rec["authority_incarnation"] > self._restore:
            raise ConnectionRejected()
        now_ms = int(datetime.datetime.now(datetime.UTC).timestamp() * 1000)
        nonce = secrets.token_bytes(32)
        gen = rec["connection_generation"] + 1
        ch = Challenge(nonce, channel._digest, gen, now_ms, now_ms + CHALLENGE_TTL_MS)
        self._challenges[(tenant, identity_id, channel._digest)] = {
            "challenge": ch,
            "used": False,
            "restore": self._restore,
            "revocation": rec["revocation_generation"],
        }
        return ch

    def authenticate(
        self, tenant: str, owner: str, identity_id: uuid.UUID, channel: ConnectionChannel, signature: bytes
    ) -> Session:
        from nacl.exceptions import BadSignatureError
        from nacl.signing import VerifyKey

        rec = self._identities.get((tenant, owner, identity_id))
        entry = self._challenges.get((tenant, identity_id, channel._digest))
        if rec is None or entry is None or entry["used"] or rec["revoked"] or rec["emergency_stopped"]:
            raise ConnectionRejected()
        ch: Challenge = entry["challenge"]
        now_ms = int(datetime.datetime.now(datetime.UTC).timestamp() * 1000)
        if now_ms >= ch.expires_ms or ch.generation != rec["connection_generation"] + 1:
            raise ConnectionRejected()
        msg = connection_proof_bytes(
            rec["binding_digest"],
            rec["public_key"],
            ch.nonce,
            ch.channel_digest,
            ch.generation,
            ch.issued_ms,
            ch.expires_ms,
        )
        try:
            VerifyKey(rec["public_key"]).verify(msg, signature)
        except (ValueError, BadSignatureError) as exc:
            raise ConnectionRejected() from exc
        entry["used"] = True
        rec["connection_generation"] = ch.generation
        token = secrets.token_bytes(32)
        self._sessions[(tenant, identity_id)] = {
            "owner": owner,
            "generation": ch.generation,
            "token_digest": hashlib.sha256(token).digest(),
            "channel_digest": channel._digest,
            "heartbeat_sequence": 0,
            "valid": True,
        }
        return Session(token, ch.generation, now_ms + 300_000)

    def signed_heartbeat(
        self,
        tenant: str,
        owner: str,
        identity_id: uuid.UUID,
        channel: ConnectionChannel,
        generation: int,
        token: bytes,
        sequence: int,
        signature: bytes,
    ) -> None:
        from nacl.exceptions import BadSignatureError
        from nacl.signing import VerifyKey

        rec = self._identities.get((tenant, owner, identity_id))
        sess = self._sessions.get((tenant, identity_id))
        if (
            rec is None
            or sess is None
            or not sess["valid"]
            or rec["revoked"]
            or rec["emergency_stopped"]
            or sess["owner"] != owner
            or sess["generation"] != generation
            or generation != rec["connection_generation"]
            or sequence != sess["heartbeat_sequence"] + 1
            or sess["channel_digest"] != channel._digest
            or hashlib.sha256(token).digest() != sess["token_digest"]
        ):
            raise ConnectionRejected()
        msg = (
            HEARTBEAT_DOMAIN
            + rec["binding_digest"]
            + rec["public_key"]
            + channel._digest
            + generation.to_bytes(8, "big")
            + sequence.to_bytes(8, "big")
        )
        try:
            VerifyKey(rec["public_key"]).verify(msg, signature)
        except (ValueError, BadSignatureError) as exc:
            raise ConnectionRejected() from exc
        sess["heartbeat_sequence"] = sequence

    def disconnect(self, tenant: str, owner: str, identity_id: uuid.UUID, channel: ConnectionChannel) -> None:
        channel._close(tenant, owner, identity_id)
        sess = self._sessions.get((tenant, identity_id))
        if sess is not None and sess["channel_digest"] == channel._digest:
            sess["valid"] = False

    def device_id_for_identity(self, tenant: str, owner: str, identity_id: uuid.UUID) -> uuid.UUID | None:
        rec = self._identities.get((tenant, owner, identity_id))
        return rec["device_id"] if rec is not None else None

    def public_key_for_identity(self, tenant: str, owner: str, identity_id: uuid.UUID) -> bytes | None:
        rec = self._identities.get((tenant, owner, identity_id))
        if rec is None or rec["revoked"] or rec["emergency_stopped"]:
            return None
        return bytes(rec["public_key"])


class _DummyDb:
    def tx(self, *, tenant: str) -> Any:
        del tenant
        raise AssertionError("DB should not be touched when production gate fails closed")


def _make_capabilities_client() -> TestClient:
    app = FastAPI()

    def _scope() -> Scope:
        return Scope(tenant_id=uuid7(), user_id=uuid7(), workspace_id=uuid7())

    app.include_router(build_device_router(_DummyDb, _scope))
    return TestClient(app)


# ---------------------------------------------------------------------------
# 1. Default OFF fail-closed in production & capabilities reporting
# ---------------------------------------------------------------------------


def test_r6_default_off_production_fail_closed_across_gateway_executor_and_routes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_device_env(monkeypatch)
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    cert_path, key_path = _build_self_signed_tls(tmp_path)
    tls_ctx = build_tls_server_context(str(cert_path), str(key_path))

    # Gateway refuses to start with DEVICE_PRODUCTION_DISABLED when AIAGENT_DEVICE_ENABLED is unset/0
    with pytest.raises(RuntimeError, match="DEVICE_PRODUCTION_DISABLED"):
        DeviceGatewayServer(
            dsn=_DummyDb(),
            rpc_keys={"tool_gateway": secrets.token_bytes(32)},
            rpc_endpoint="tcp:127.0.0.1:0",
            wss_host="127.0.0.1",
            wss_port=0,
            tls_context=tls_ctx,
        )

    # Executor reports DEVICE_PRODUCTION_DISABLED
    assert device_real_drivers_enabled(profile="production") == (False, "DEVICE_PRODUCTION_DISABLED")

    # API capabilities reports default-off + exact remaining gates, and management endpoints return 503
    client = _make_capabilities_client()
    caps = client.get("/v1/devices/capabilities")
    assert caps.status_code == 200
    body = caps.json()
    assert body["enabled"] is False
    assert body["productionReady"] is False
    assert body["managementAvailable"] is False
    assert body["reason"] == "DEVICE_PRODUCTION_DISABLED"
    assert "AIAGENT_DEVICE_ENABLED" in body["remainingGates"]
    assert "AIAGENT_DEVICE_GATEWAY_ENDPOINT" in body["remainingGates"]
    assert "AIAGENT_DEVICE_GATEWAY_RPC_KEY" in body["remainingGates"]
    assert "AIAGENT_DEVICE_CONTROL_SIGNING_KEY" in body["remainingGates"]
    assert "DEVICE_TRANSPORT_TLS_OR_TRUSTED_EDGE_PROXY" in body["remainingGates"]

    list_resp = client.get("/v1/devices")
    assert list_resp.status_code == 503
    assert list_resp.json()["detail"]["error"] == "DEVICE_MANAGEMENT_DISABLED_IN_PRODUCTION"


# ---------------------------------------------------------------------------
# 2. Missing-gate fail-closed in production (each gate individually)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("unset_var", "expected_gate"),
    [
        ("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "AIAGENT_DEVICE_REAL_DRIVERS_ENABLED"),
        ("AIAGENT_DEVICE_GATEWAY_ENDPOINT", "AIAGENT_DEVICE_GATEWAY_ENDPOINT"),
        ("AIAGENT_DEVICE_GATEWAY_RPC_KEY_FILE", "AIAGENT_DEVICE_GATEWAY_RPC_KEY"),
        ("AIAGENT_DEVICE_CONTROL_SIGNING_KEY_FILE", "AIAGENT_DEVICE_CONTROL_SIGNING_KEY"),
        ("AIAGENT_DEVICE_TLS_CERT_FILE", "DEVICE_TRANSPORT_TLS_OR_TRUSTED_EDGE_PROXY"),
    ],
)
def test_r6_missing_any_single_gate_fails_closed_with_exact_remaining_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, unset_var: str, expected_gate: str
) -> None:
    _set_all_production_gates(monkeypatch, tmp_path, use_edge_proxy=False)
    monkeypatch.delenv(unset_var, raising=False)

    status = evaluate_device_production_gates(profile="production")
    assert status.allowed is False
    assert status.reason == "DEVICE_PRODUCTION_GATES_UNMET"
    assert status.remaining_gates == (expected_gate,)

    gw_status = gw_evaluate_gates(profile="production")
    assert gw_status.allowed is False
    assert gw_status.remaining_gates == (expected_gate,)

    client = _make_capabilities_client()
    caps = client.get("/v1/devices/capabilities").json()
    assert caps["enabled"] is False
    assert caps["productionReady"] is False
    assert caps["managementAvailable"] is False
    assert caps["reason"] == "DEVICE_PRODUCTION_GATES_UNMET"
    assert caps["remainingGates"] == [expected_gate]

    list_resp = client.get("/v1/devices")
    assert list_resp.status_code == 503
    assert list_resp.json()["detail"]["error"] == "DEVICE_PRODUCTION_GATES_UNMET"
    assert list_resp.json()["detail"]["remainingGates"] == [expected_gate]


def test_r6_require_signed_receipt_false_and_short_rpc_key_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    info = _set_all_production_gates(monkeypatch, tmp_path, use_edge_proxy=False)
    cert_path, key_path = info["cert_path"], info["key_path"]
    tls_ctx = build_tls_server_context(str(cert_path), str(key_path))

    # require_signed_receipt=False must fail closed in production
    with pytest.raises(RuntimeError, match="REQUIRE_SIGNED_RECEIPT"):
        DeviceGatewayServer(
            dsn=_DummyDb(),
            rpc_keys={"tool_gateway": info["rpc_key"]},
            rpc_endpoint="tcp:127.0.0.1:0",
            wss_host="127.0.0.1",
            wss_port=0,
            tls_context=tls_ctx,
            require_signed_receipt=False,
        )

    # Short (<32 byte) RPC key must fail closed
    short_key_file = tmp_path / "short.key"
    short_key_file.write_text(secrets.token_bytes(16).hex(), encoding="utf-8")
    monkeypatch.setenv("AIAGENT_DEVICE_GATEWAY_RPC_KEY_FILE", str(short_key_file))
    status = evaluate_device_production_gates(profile="production")
    assert status.allowed is False
    assert "AIAGENT_DEVICE_GATEWAY_RPC_KEY" in status.remaining_gates


# ---------------------------------------------------------------------------
# 3. All-gates-met production activation (direct TLS & trusted L7 edge proxy)
# ---------------------------------------------------------------------------


def test_r6_all_gates_met_production_activation_capabilities_and_healthz_readyz(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    info = _set_all_production_gates(monkeypatch, tmp_path, use_edge_proxy=False)
    assert device_real_drivers_enabled(profile="production") == (True, "ok")

    client = _make_capabilities_client()
    caps = client.get("/v1/devices/capabilities").json()
    assert caps["state"] == "READY_PRODUCTION"
    assert caps["enabled"] is True
    assert caps["productionReady"] is True
    assert caps["managementAvailable"] is True
    assert caps["remainingGates"] == []
    assert caps["productionGates"]["transportMode"] == "direct_tls"

    # Server starts cleanly in production when all gates are met, serves /healthz and /readyz, and shuts down cleanly
    tls_ctx = build_tls_server_context(str(info["cert_path"]), str(info["key_path"]))

    async def _run() -> None:
        srv = DeviceGatewayServer(
            dsn=_DummyDb(),
            rpc_keys={"tool_gateway": info["rpc_key"], "api": info["rpc_key"]},
            rpc_endpoint="tcp:127.0.0.1:0",
            wss_host="127.0.0.1",
            wss_port=0,
            tls_context=tls_ctx,
            health_port=0,
            require_signed_receipt=True,
        )
        await srv.start()
        try:

            async def _http_get(path: str) -> tuple[int, dict[str, Any]]:
                r, w = await asyncio.open_connection("127.0.0.1", srv.health_port)
                w.write(f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode("ascii"))
                await w.drain()
                raw = await r.read()
                w.close()
                head, _, body_b = raw.partition(b"\r\n\r\n")
                code = int(head.split(b" ")[1])
                return code, json.loads(body_b.decode("utf-8"))

            hz_code, hz_body = await _http_get("/healthz")
            assert hz_code == 200 and hz_body["status"] == "alive"
            rz_code, rz_body = await _http_get("/readyz")
            assert rz_code == 200 and rz_body["ready"] is True and rz_body["transportMode"] == "direct_tls"

            # Mark stopping -> /readyz must immediately return 503
            srv.stopping.set()
            rz_down_code, rz_down_body = await _http_get("/readyz")
            assert rz_down_code == 503 and rz_down_body["ready"] is False
        finally:
            await srv.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Trusted L7 edge hop vs untrusted plain WS rejection + Ed25519/replay/E-stop/isolation/shutdown
# ---------------------------------------------------------------------------


async def _ed25519_handshake(
    ws: Any,
    *,
    tenant_id: str,
    owner_id: str,
    identity_id: uuid.UUID,
    signing_key: SigningKey,
    binding_digest: bytes,
    tamper_sig: bool = False,
) -> tuple[int, bytes, bytes]:
    await ws.send(
        json.dumps(
            {
                "version": "1.2",
                "kind": "HELLO",
                "tenantId": tenant_id,
                "ownerId": owner_id,
                "identityId": str(identity_id),
            }
        )
    )
    ch = json.loads(await ws.recv())
    assert ch["kind"] == "CHALLENGE"
    nonce = bytes.fromhex(ch["nonce"])
    chan_digest = bytes.fromhex(ch["channelDigest"])
    gen = int(ch["generation"])
    issued_ms = int(ch["issuedMs"])
    expires_ms = int(ch["expiresMs"])
    assert expires_ms - issued_ms == CHALLENGE_TTL_MS

    msg = connection_proof_bytes(
        binding_digest,
        bytes(signing_key.verify_key),
        nonce,
        chan_digest,
        gen,
        issued_ms,
        expires_ms,
    )
    sig = bytearray(signing_key.sign(msg).signature)
    if tamper_sig:
        sig[0] ^= 0xFF
    await ws.send(json.dumps({"version": "1.2", "kind": "PROOF", "signature": bytes(sig).hex()}))
    acc = json.loads(await ws.recv())
    assert acc["kind"] == "ACCEPTED"
    assert int(acc["generation"]) == gen
    return gen, chan_digest, bytes(signing_key.verify_key)


def test_r6_trusted_edge_hop_vs_untrusted_plain_ws_and_auth_security(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    info = _set_all_production_gates(monkeypatch, tmp_path, use_edge_proxy=True)

    # Capabilities in trusted_edge_proxy mode
    client = _make_capabilities_client()
    caps = client.get("/v1/devices/capabilities").json()
    assert caps["state"] == "READY_PRODUCTION"
    assert caps["productionGates"]["transportMode"] == "trusted_edge_proxy"

    tenant_a = str(uuid.uuid4())
    tenant_b = str(uuid.uuid4())
    owner_a = str(uuid.uuid4())
    owner_b = str(uuid.uuid4())
    ident_a = uuid.uuid4()
    dev_a = uuid.uuid4()
    sk_a = SigningKey.generate()
    binding_a = secrets.token_bytes(32)

    store = _InMemoryDeviceStore()
    store.add_identity(
        tenant_id=tenant_a,
        owner_id=owner_a,
        identity_id=ident_a,
        device_id=dev_a,
        public_key=bytes(sk_a.verify_key),
        binding_digest=binding_a,
    )

    async def _run() -> None:
        # A. Plain WS WITHOUT trusted_edge_proxy must fail closed even if X-Forwarded-Proto: https is spoofed
        wss_no_edge = DeviceWss(store, trusted_edge_proxy=False)
        from websockets.asyncio.server import serve as ws_serve

        async with ws_serve(
            wss_no_edge.handler,
            "127.0.0.1",
            0,
            subprotocols=[Subprotocol("aiagent-device.v1")],
        ) as srv_no_edge:
            port_no = int(srv_no_edge.sockets[0].getsockname()[1])
            async with ws_connect(
                f"ws://127.0.0.1:{port_no}/v1/device/connect",
                subprotocols=[Subprotocol("aiagent-device.v1")],
                additional_headers={"X-Forwarded-Proto": "https"},
            ) as ws:
                with pytest.raises(ConnectionClosed):
                    await ws.recv()

        # B. Plain WS with trusted_edge_proxy=True but peer IP outside CIDR must fail closed
        wss_other_cidr = DeviceWss(store, trusted_edge_proxy=True, trusted_proxy_cidrs="10.20.0.0/16")
        async with ws_serve(
            wss_other_cidr.handler,
            "127.0.0.1",
            0,
            subprotocols=[Subprotocol("aiagent-device.v1")],
        ) as srv_other:
            port_other = int(srv_other.sockets[0].getsockname()[1])
            async with ws_connect(
                f"ws://127.0.0.1:{port_other}/v1/device/connect",
                subprotocols=[Subprotocol("aiagent-device.v1")],
                additional_headers={"X-Forwarded-Proto": "https"},
            ) as ws:
                with pytest.raises(ConnectionClosed):
                    await ws.recv()

        # C. Production DeviceGatewayServer in trusted_edge_proxy mode
        srv = DeviceGatewayServer(
            dsn=_DummyDb(),
            rpc_keys={"tool_gateway": info["rpc_key"], "api": info["rpc_key"]},
            rpc_endpoint="tcp:127.0.0.1:0",
            wss_host="127.0.0.1",
            wss_port=0,
            tls_context=None,
            trusted_edge_proxy=True,
            trusted_proxy_cidrs="127.0.0.1/32,::1/128",
            require_signed_receipt=True,
        )
        # Swap in-memory store into wss for isolated integration test without live Postgres
        srv.wss._service = store
        await srv.start()
        try:
            url = f"ws://127.0.0.1:{srv.wss_port}/v1/device/connect"

            # C1. Trusted CIDR but X-Forwarded-Proto: http (or missing) must be rejected
            for bad_headers in ({}, {"X-Forwarded-Proto": "http"}):
                async with ws_connect(
                    url,
                    subprotocols=[Subprotocol("aiagent-device.v1")],
                    additional_headers=bad_headers,
                ) as ws:
                    with pytest.raises(ConnectionClosed):
                        await ws.recv()

            # C2. Cross-tenant / cross-owner identity spoofing must be rejected
            for bad_t, bad_o in ((tenant_b, owner_a), (tenant_a, owner_b)):
                async with ws_connect(
                    url,
                    subprotocols=[Subprotocol("aiagent-device.v1")],
                    additional_headers={"X-Forwarded-Proto": "https"},
                ) as ws:
                    await ws.send(
                        json.dumps(
                            {
                                "version": "1.2",
                                "kind": "HELLO",
                                "tenantId": bad_t,
                                "ownerId": bad_o,
                                "identityId": str(ident_a),
                            }
                        )
                    )
                    with pytest.raises(ConnectionClosed):
                        await ws.recv()

            # C3. Invalid Ed25519 signature must be rejected
            async with ws_connect(
                url,
                subprotocols=[Subprotocol("aiagent-device.v1")],
                additional_headers={"X-Forwarded-Proto": "https"},
            ) as ws:
                with pytest.raises(ConnectionClosed):
                    await _ed25519_handshake(
                        ws,
                        tenant_id=tenant_a,
                        owner_id=owner_a,
                        identity_id=ident_a,
                        signing_key=sk_a,
                        binding_digest=binding_a,
                        tamper_sig=True,
                    )

            # C4. Valid Ed25519 auth + monotonic heartbeat + replay rejection
            async with ws_connect(
                url,
                subprotocols=[Subprotocol("aiagent-device.v1")],
                additional_headers={"X-Forwarded-Proto": "https"},
            ) as ws:
                gen, chan_digest, pub = await _ed25519_handshake(
                    ws,
                    tenant_id=tenant_a,
                    owner_id=owner_a,
                    identity_id=ident_a,
                    signing_key=sk_a,
                    binding_digest=binding_a,
                )

                def _hb_frame(g: int, seq: int) -> str:
                    hb_msg = (
                        HEARTBEAT_DOMAIN + binding_a + pub + chan_digest + g.to_bytes(8, "big") + seq.to_bytes(8, "big")
                    )
                    hb_sig = sk_a.sign(hb_msg).signature
                    return json.dumps(
                        {
                            "version": "1.2",
                            "kind": "HEARTBEAT",
                            "generation": str(g),
                            "sequence": str(seq),
                            "signature": hb_sig.hex(),
                        }
                    )

                await ws.send(_hb_frame(gen, 1))
                ack1 = json.loads(await ws.recv())
                assert ack1["kind"] == "HEARTBEAT_ACK" and ack1["sequence"] == "1"

                # Verify tenant/owner isolation in live registry (guaranteed registered once HEARTBEAT_ACK arrives)
                assert await srv.registry.get(tenant_a, owner_a, str(dev_a)) is not None
                assert await srv.registry.get(tenant_b, owner_a, str(dev_a)) is None
                assert await srv.registry.get(tenant_a, owner_b, str(dev_a)) is None

                # Replay sequence=1 must close connection fail-closed
                await ws.send(_hb_frame(gen, 1))
                with pytest.raises(ConnectionClosed):
                    await ws.recv()

            # C5. Stale generation fencing + graceful shutdown draining active connection
            async with ws_connect(
                url,
                subprotocols=[Subprotocol("aiagent-device.v1")],
                additional_headers={"X-Forwarded-Proto": "https"},
            ) as ws_active:
                gen2, chan_digest2, pub2 = await _ed25519_handshake(
                    ws_active,
                    tenant_id=tenant_a,
                    owner_id=owner_a,
                    identity_id=ident_a,
                    signing_key=sk_a,
                    binding_digest=binding_a,
                )
                assert gen2 > gen
                hb2_msg = (
                    HEARTBEAT_DOMAIN
                    + binding_a
                    + pub2
                    + chan_digest2
                    + gen2.to_bytes(8, "big")
                    + (1).to_bytes(8, "big")
                )
                await ws_active.send(
                    json.dumps(
                        {
                            "version": "1.2",
                            "kind": "HEARTBEAT",
                            "generation": str(gen2),
                            "sequence": "1",
                            "signature": sk_a.sign(hb2_msg).signature.hex(),
                        }
                    )
                )
                ack2 = json.loads(await ws_active.recv())
                assert ack2["kind"] == "HEARTBEAT_ACK" and ack2["sequence"] == "1"
                assert await srv.registry.active_count() == 1

                # Graceful shutdown closes active connection cleanly
                await srv.close(grace_s=2.0)
                with pytest.raises(ConnectionClosed):
                    await ws_active.recv()
                assert await srv.registry.active_count() == 0

            # C6. Post-E-stop rejection
            store.trigger_estop(tenant_a, owner_a, ident_a)
            with pytest.raises(ConnectionRejected):
                store.challenge(tenant_a, owner_a, ident_a, ConnectionChannel())
        finally:
            if not srv.stopping.is_set():
                await srv.close(grace_s=2.0)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. Structured audit log redaction & DeviceExecutor fail-closed on gateway down
# ---------------------------------------------------------------------------


def test_r6_audit_log_redacts_tokens_keys_signatures_and_nonces() -> None:
    redacted = sanitize_audit_fields(
        {
            "tenant_id": "t-1",
            "token": "super-secret-token",
            "rpc_key": "deadbeef" * 8,
            "signing_key": "cafebabe" * 8,
            "signature": "00" * 64,
            "nonce": "11" * 32,
            "raw_bytes": b"\x01\x02\x03",
        }
    )
    assert redacted["tenant_id"] == "t-1"
    assert redacted["token"] == "[REDACTED]"  # noqa: S105
    assert redacted["rpc_key"] == "[REDACTED]"
    assert redacted["signing_key"] == "[REDACTED]"
    assert redacted["signature"] == "[REDACTED]"
    assert redacted["nonce"] == "[REDACTED]"
    assert redacted["raw_bytes"] == "<bytes:3>"


def test_r6_device_executor_fails_closed_when_gateway_down_or_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")

    class _DownDispatcher:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        async def dispatch_to_device(self, **_kwargs: Any) -> dict[str, Any]:
            raise self._exc

        async def lookup_receipt(self, *_args: Any) -> dict[str, Any] | None:
            return None

    statuses: list[tuple[str, str, dict[str, Any] | None]] = []

    def _run_case(exc: Exception) -> None:
        statuses.clear()
        executor = DeviceExecutor(
            _DummyDb(),  # type: ignore[arg-type]
            dispatcher=_DownDispatcher(exc),  # type: ignore[arg-type]
            signer=DeviceAuthoritySigner(),
        )
        tenant_id = uuid7()
        owner_id = uuid7()
        device_id = uuid7()
        dispatch_id = uuid7()
        intent_id = uuid7()
        effect_key = f"{tenant_id}:{intent_id}"
        executor.context[effect_key] = {"tenant_id": tenant_id, "owner_user_id": owner_id}

        executor._admit_and_mint_tx = lambda _ctx, _args: (  # type: ignore[method-assign]
            tenant_id,
            owner_id,
            dispatch_id,
            {
                "dispatchId": dispatch_id,
                "deviceId": device_id,
                "toolIntentId": intent_id,
                "operation": "desktop_enumerate_windows",
                "argsSha256": "0" * 64,
            },
            b"\x01" * 32,
        )
        executor._mark_dispatch_status = (  # type: ignore[method-assign]
            lambda _t, d_id, st, receipt_ref=None, result_json=None: statuses.append((d_id, st, result_json))
        )

        if isinstance(exc, ConnectionRefusedError):
            with pytest.raises(ExecutorFailed, match="DEVICE_GATEWAY_UNAVAILABLE"):
                asyncio.run(
                    executor.execute(
                        effect_key, {"deviceId": device_id, "operation": "desktop_enumerate_windows"}, None
                    )
                )
            assert statuses[-1][1] == "FAILED"
        else:
            with pytest.raises(ExecutorUnknown, match="DEVICE_GATEWAY_UNREACHABLE"):
                asyncio.run(
                    executor.execute(
                        effect_key, {"deviceId": device_id, "operation": "desktop_enumerate_windows"}, None
                    )
                )
            assert statuses[-1][1] == "UNKNOWN"

    _run_case(ConnectionRefusedError("gateway port closed"))
    _run_case(TimeoutError("gateway socket hung"))
