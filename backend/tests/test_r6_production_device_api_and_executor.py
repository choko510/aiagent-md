"""R6 Production Device API & DeviceExecutor fail-closed integration tests.

Verifies the workspace-package side (`aiagent_api.device_routes`, `aiagent_gateways.device_executor`,
`aiagent_gateways.device_gates`) in `backend.yml` (Python 3.12 & 3.13, zero PyNaCl dependency):
- Default-OFF fail-closed in production (`DEVICE_PRODUCTION_DISABLED` / `DEVICE_MANAGEMENT_DISABLED_IN_PRODUCTION`)
- Missing-gate fail-closed with exact `remainingGates` reporting in `GET /v1/devices/capabilities` & `503` on `/v1/devices`
- Short (<32-byte) RPC key fail-closed rejection
- All-gates-met `READY_PRODUCTION` activation in `GET /v1/devices/capabilities`
- `DeviceExecutor` fail-closed behavior (`FAILED` vs `UNKNOWN`) when Device Gateway is down or unreachable
"""

from __future__ import annotations

import asyncio
import datetime
import secrets
from pathlib import Path
from typing import Any

import pytest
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
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi import FastAPI
from fastapi.testclient import TestClient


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
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, use_edge_proxy: bool = False
) -> dict[str, Any]:
    _clear_device_env(monkeypatch)
    rpc_key = secrets.token_bytes(32)
    signing_key = secrets.token_bytes(32)
    rpc_key_file = tmp_path / "rpc.key"
    signing_key_file = tmp_path / "signing.key"
    rpc_key_file.write_text(rpc_key.hex(), encoding="utf-8")
    signing_key_file.write_text(signing_key.hex(), encoding="utf-8")

    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_DEVICE_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_DEVICE_GATEWAY_ENDPOINT", "tcp:127.0.0.1:7104")
    monkeypatch.setenv("AIAGENT_DEVICE_GATEWAY_RPC_KEY_FILE", str(rpc_key_file))
    monkeypatch.setenv("AIAGENT_DEVICE_CONTROL_SIGNING_KEY_FILE", str(signing_key_file))
    monkeypatch.setenv("AIAGENT_DEVICE_REQUIRE_SIGNED_RECEIPT", "1")

    cert_path, key_path = _build_self_signed_tls(tmp_path)
    if use_edge_proxy:
        monkeypatch.setenv("AIAGENT_DEVICE_TRUSTED_EDGE_PROXY", "1")
        monkeypatch.setenv("AIAGENT_TRUSTED_PROXY_CIDRS", "127.0.0.1/32,::1/128")
    else:
        monkeypatch.setenv("AIAGENT_DEVICE_TLS_CERT_FILE", str(cert_path))
        monkeypatch.setenv("AIAGENT_DEVICE_TLS_KEY_FILE", str(key_path))

    return {
        "rpc_key": rpc_key,
        "signing_key": signing_key,
        "cert_path": cert_path,
        "key_path": key_path,
    }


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


def test_r6_default_off_production_fail_closed_across_executor_and_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_device_env(monkeypatch)
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")

    assert device_real_drivers_enabled(profile="production") == (False, "DEVICE_PRODUCTION_DISABLED")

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
    assert "AIAGENT_DEVICE_CONTROL_SIGNING_KEY" not in body["remainingGates"]  # R11-02: tool-gateway only
    assert "DEVICE_TRANSPORT_TLS_OR_TRUSTED_EDGE_PROXY" in body["remainingGates"]

    list_resp = client.get("/v1/devices")
    assert list_resp.status_code == 503
    assert list_resp.json()["detail"]["error"] == "DEVICE_MANAGEMENT_DISABLED_IN_PRODUCTION"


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
def test_r6_missing_any_single_gate_fails_closed_in_api_and_executor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, unset_var: str, expected_gate: str
) -> None:
    _set_all_production_gates(monkeypatch, tmp_path, use_edge_proxy=False)
    monkeypatch.delenv(unset_var, raising=False)

    status = evaluate_device_production_gates(profile="production")
    assert status.allowed is False
    assert status.reason == "DEVICE_PRODUCTION_GATES_UNMET"
    assert status.remaining_gates == (expected_gate,)

    client = _make_capabilities_client()
    caps = client.get("/v1/devices/capabilities").json()
    if expected_gate == "AIAGENT_DEVICE_CONTROL_SIGNING_KEY":
        # R11-02: API service does not hold or require the tool-gateway control signing key.
        assert caps["enabled"] is True
        assert caps["productionReady"] is True
    else:
        assert caps["enabled"] is False
        assert caps["productionReady"] is False
        assert caps["managementAvailable"] is False
        assert caps["reason"] == "DEVICE_PRODUCTION_GATES_UNMET"
        assert caps["remainingGates"] == [expected_gate]

        list_resp = client.get("/v1/devices")
        assert list_resp.status_code == 503
        assert list_resp.json()["detail"]["error"] == "DEVICE_PRODUCTION_GATES_UNMET"
        assert list_resp.json()["detail"]["remainingGates"] == [expected_gate]


def test_r6_short_rpc_key_fails_closed_and_all_gates_ready_in_api(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_all_production_gates(monkeypatch, tmp_path, use_edge_proxy=False)
    assert device_real_drivers_enabled(profile="production") == (True, "ok")

    client = _make_capabilities_client()
    caps = client.get("/v1/devices/capabilities").json()
    assert caps["state"] == "READY_PRODUCTION"
    assert caps["enabled"] is True
    assert caps["productionReady"] is True
    assert caps["managementAvailable"] is True
    assert caps["remainingGates"] == []
    assert caps["productionGates"]["transportMode"] == "direct_tls"

    short_key_file = tmp_path / "short.key"
    short_key_file.write_text(secrets.token_bytes(16).hex(), encoding="utf-8")
    monkeypatch.setenv("AIAGENT_DEVICE_GATEWAY_RPC_KEY_FILE", str(short_key_file))
    status = evaluate_device_production_gates(profile="production")
    assert status.allowed is False
    assert "AIAGENT_DEVICE_GATEWAY_RPC_KEY" in status.remaining_gates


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
