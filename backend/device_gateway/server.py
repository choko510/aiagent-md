"""Standalone Device Gateway server bridging authenticated WSS devices and ToolGateway/API RPC.

Production default-OFF: refuses to run when `AIAGENT_PROFILE=production` unless
explicitly opted in (`AIAGENT_DEVICE_ENABLED=1` + `AIAGENT_DEVICE_REAL_DRIVERS_ENABLED=1`)
and ALL R6 production gates (RPC endpoint/key, Ed25519 control signing key,
`require_signed_receipt=True`, and direct TLS or verified trusted L7 edge proxy) pass.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import signal
import ssl
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from websockets.asyncio.server import serve as ws_serve
from websockets.typing import Subprotocol

from .agent_store import AgentPostgresDeviceStore, AgentPostgresPairingBridge
from .gates import (
    ALLOWED_RPC_CALLERS,
    RpcKeyConfigError,
    emit_audit_log,
    evaluate_device_production_gates,
    is_truthy,
    parse_trusted_proxy_cidrs,
    read_secret_value,
    resolve_rpc_keys,
)
from .registry import (
    DeviceDispatchError,
    DeviceOutcomeUnknown,
    GatewayDeviceRegistry,
)
from .relay_rpc import build_device_relay_server
from .wss import MAX_WSS_FRAME_BYTES, DeviceWss

_LOGGER = logging.getLogger("aiagent.device-gateway")

__all__ = [
    "DeviceDispatchError",
    "DeviceGatewayServer",
    "DeviceOutcomeUnknown",
    "GatewayDeviceRegistry",
    "build_tls_server_context",
]


def build_tls_server_context(cert_path: str, key_path: str) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
    return ctx


class DeviceGatewayServer:
    """Coordinated WSS listener + HMAC RPC relay server + optional HTTP health endpoint."""

    def __init__(
        self,
        *,
        dsn: str | Any,
        rpc_keys: dict[str, bytes],
        rpc_endpoint: str,
        wss_host: str,
        wss_port: int,
        tls_context: ssl.SSLContext | None = None,
        trusted_edge_proxy: bool = False,
        trusted_proxy_cidrs: str | list[str] | tuple[str, ...] = (),
        max_connections: int = 32,
        max_queue: int = 4,
        health_host: str = "127.0.0.1",
        health_port: int | None = None,
        require_signed_receipt: bool = True,
        restore_incarnation: int = 0,
        recv_timeout_s: float = 15.0,
        pairing: Any = None,
        enable_pairing: bool = True,
    ) -> None:
        if type(max_connections) is not int or not 1 <= max_connections <= 256:
            raise ValueError("max_connections must be between 1 and 256")
        if type(max_queue) is not int or not 1 <= max_queue <= 32:
            raise ValueError("max_queue must be between 1 and 32")
        if not rpc_keys:
            raise RpcKeyConfigError("RPC_KEY_MISSING")
        for caller_name, caller_key in rpc_keys.items():
            if caller_name not in ALLOWED_RPC_CALLERS:
                raise RpcKeyConfigError(f"UNKNOWN_RPC_CALLER:{caller_name}")
            if not isinstance(caller_key, bytes) or len(caller_key) < 32:
                raise RpcKeyConfigError(f"RPC_KEY_TOO_SHORT:{caller_name}")

        has_direct_tls = tls_context is not None
        if tls_context is not None:
            if tls_context.protocol != ssl.PROTOCOL_TLS_SERVER or tls_context.minimum_version < ssl.TLSVersion.TLSv1_2:
                raise ValueError("TLS 1.2+ server context required")
        else:
            networks = parse_trusted_proxy_cidrs(trusted_proxy_cidrs)
            if not (trusted_edge_proxy and networks):
                raise ValueError("TLS 1.2+ server context or trusted_edge_proxy with valid CIDRs required")

        profile = os.environ.get("AIAGENT_PROFILE", "development").strip().lower()
        if profile == "production":
            gate_status = evaluate_device_production_gates(
                profile="production",
                require_signed_receipt=require_signed_receipt,
                has_direct_tls_context=has_direct_tls,
                rpc_endpoint_override=rpc_endpoint,
                rpc_keys_override=rpc_keys,
                trusted_edge_proxy_override=trusted_edge_proxy,
                trusted_proxy_cidrs_override=trusted_proxy_cidrs,
                service_role="device_gateway",
            )
            if not gate_status.device_enabled:
                raise RuntimeError("DEVICE_PRODUCTION_DISABLED")
            if not gate_status.allowed:
                raise RuntimeError(f"DEVICE_PRODUCTION_GATES_UNMET:{','.join(gate_status.remaining_gates)}")
        elif wss_host not in ("127.0.0.1", "::1") and os.environ.get("AIAGENT_DEVICE_ALLOW_NON_LOOPBACK", "0") != "1":
            raise ValueError("development-only loopback required unless explicitly allowed")

        self.registry = GatewayDeviceRegistry()
        self.store = AgentPostgresDeviceStore(dsn, restore_incarnation=restore_incarnation)
        effective_pairing = pairing if pairing is not None else (AgentPostgresPairingBridge(dsn) if enable_pairing else None)
        self.pairing = effective_pairing
        self.wss = DeviceWss(
            self.store,
            pairing=effective_pairing,
            max_connections=max_connections,
            dispatcher=self.registry,
            require_signed_receipt=require_signed_receipt,
            recv_timeout_s=recv_timeout_s,
            trusted_edge_proxy=trusted_edge_proxy,
            trusted_proxy_cidrs=trusted_proxy_cidrs,
        )
        self.rpc_server = build_device_relay_server(rpc_keys, rpc_endpoint, self.registry)
        self._wss_host = wss_host
        self._wss_port = wss_port
        self._tls_context = tls_context
        self._transport_mode = "direct_tls" if has_direct_tls else "trusted_edge_proxy"
        self._max_queue = max_queue
        self._health_host = health_host
        self._health_port = health_port
        self._wss_server: Any = None
        self._health_server: asyncio.base_events.Server | None = None
        self.stopping = asyncio.Event()

    @property
    def wss_port(self) -> int:
        assert self._wss_server is not None
        return int(self._wss_server.sockets[0].getsockname()[1])

    @property
    def rpc_port(self) -> int:
        return int(self.rpc_server.port)

    @property
    def health_port(self) -> int:
        assert self._health_server is not None
        return int(self._health_server.sockets[0].getsockname()[1])

    async def start(self) -> None:
        await self.rpc_server.start()
        self._wss_server = await ws_serve(
            self.wss.handler,
            self._wss_host,
            self._wss_port,
            ssl=self._tls_context,
            origins=[None],
            subprotocols=[Subprotocol("aiagent-device.v1")],
            compression=None,
            max_size=MAX_WSS_FRAME_BYTES,
            max_queue=self._max_queue,
            open_timeout=10,
            server_header=None,
            logger=_LOGGER,
        )
        if self._health_port is not None:
            self._health_server = await asyncio.start_server(self._handle_health, self._health_host, self._health_port)
        emit_audit_log(
            _LOGGER,
            "device_gateway_started",
            wss_host=self._wss_host,
            wss_port=self.wss_port,
            transport_mode=self._transport_mode,
        )

    async def _handle_health(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=2.0)
            line = req.split(b"\r\n", 1)[0].decode("ascii", "replace")
            path = line.split(" ")[1] if len(line.split(" ")) >= 2 else "/"
            if path == "/healthz":
                status, body = 200, json.dumps({"status": "alive", "service": "device_gateway"})
            elif path == "/readyz":
                ready = not self.stopping.is_set() and self._wss_server is not None
                active = await self.registry.active_count()
                status = 200 if ready else 503
                body = json.dumps(
                    {
                        "ready": ready,
                        "service": "device_gateway",
                        "activeConnections": active,
                        "transportMode": self._transport_mode,
                        "pairingEnabled": self.pairing is not None,
                        "restoreIncarnation": self.store._restore,
                    }
                )
            else:
                status, body = 404, "{}"
            payload = body.encode("utf-8")
            hdr = (
                f"HTTP/1.1 {status} {'OK' if status == 200 else 'ERROR'}\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
            ).encode("ascii")
            writer.write(hdr + payload)
            await writer.drain()
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.close()

    async def close(self, grace_s: float = 10.0) -> None:
        self.stopping.set()
        active_before = await self.registry.active_count()
        emit_audit_log(_LOGGER, "device_gateway_shutdown_start", active_connections=active_before)
        if self._wss_server is not None:
            self._wss_server.close()
        await self.registry.close_all()
        if self._wss_server is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._wss_server.wait_closed(), timeout=grace_s)
        await self.rpc_server.close(grace_s=grace_s)
        if self._health_server is not None:
            self._health_server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._health_server.wait_closed(), timeout=2.0)
        emit_audit_log(_LOGGER, "device_gateway_shutdown_complete", drained_connections=active_before)


def verify_production_isolation_attestation(env: Mapping[str, str] | None = None) -> tuple[bool, str]:
    """Fail-closed Docker isolation attestation verifier for standalone Device Gateway (R11-02/R11-07)."""
    e = env if env is not None else os.environ
    if not is_truthy(e.get("AIAGENT_DOCKER_ISOLATION_REQUIRED", "0")):
        return True, "not_required"
    att_file = e.get("AIAGENT_ISOLATION_ATTESTATION_FILE", "").strip()
    if not att_file:
        return False, "ATTESTATION_FILE_MISSING"
    try:
        att = json.loads(Path(att_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, "ATTESTATION_UNREADABLE"
    if not isinstance(att, dict) or not att.get("verified"):
        return False, "ATTESTATION_NOT_VERIFIED"
    if str(att.get("phase") or "").upper() in ("REVOKED", "EXPIRED"):
        return False, "ATTESTATION_REVOKED_OR_EXPIRED"

    raw_exp = att.get("expiresAt")
    if not isinstance(raw_exp, str) or not raw_exp.strip():
        return False, "ATTESTATION_EXPIRY_MISSING"
    try:
        exp_dt = datetime.fromisoformat(raw_exp.strip().replace("Z", "+00:00"))
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=UTC)
    except ValueError:
        return False, "ATTESTATION_EXPIRY_INVALID"
    if exp_dt <= datetime.now(UTC):
        return False, "ATTESTATION_EXPIRED"

    verify_key_path = (
        e.get("AIAGENT_ATTESTATION_VERIFY_KEY_FILE", "").strip()
        or e.get("AIAGENT_ATTESTATION_HMAC_KEY_FILE", "").strip()
    )
    if not verify_key_path:
        return False, "ATTESTATION_VERIFY_KEY_MISSING"
    try:
        key_bytes = Path(verify_key_path).read_bytes().strip()
    except OSError:
        return False, "ATTESTATION_VERIFY_KEY_UNREADABLE"

    raw_sig = att.get("signature")
    if not isinstance(raw_sig, str):
        return False, "ATTESTATION_SIGNATURE_MISSING"
    payload = json.dumps(
        {k: v for k, v in att.items() if k != "signature"},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")

    sig_ok = False
    if raw_sig.startswith("ed25519:") and key_bytes.lstrip().startswith(b"-----BEGIN "):
        try:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
            from cryptography.hazmat.primitives.serialization import load_pem_public_key

            pub = load_pem_public_key(key_bytes)
            if isinstance(pub, Ed25519PublicKey):
                pub.verify(bytes.fromhex(raw_sig.removeprefix("ed25519:")), payload)
                sig_ok = True
        except (ValueError, InvalidSignature):
            sig_ok = False
    elif raw_sig.startswith("hmac-sha256:") and not key_bytes.lstrip().startswith(b"-----BEGIN ") and len(key_bytes) >= 32:
        expected = hmac.new(key_bytes, payload, hashlib.sha256).hexdigest()
        sig_ok = hmac.compare_digest(raw_sig.removeprefix("hmac-sha256:"), expected)
    if not sig_ok:
        return False, "ATTESTATION_SIGNATURE_INVALID"

    expected_engine = e.get("AIAGENT_ENGINE_IDENTITY", "").strip()
    if expected_engine and str(att.get("engineIdentity") or "").strip() != expected_engine:
        return False, "ATTESTATION_ENGINE_MISMATCH"
    expected_compose = e.get("AIAGENT_EFFECTIVE_COMPOSE_SHA256", "").strip()
    if expected_compose and str(att.get("effectiveComposeSha256") or "").strip() != expected_compose:
        return False, "ATTESTATION_COMPOSE_MISMATCH"
    return True, "ok"


async def _run_from_env() -> int:
    profile = os.environ.get("AIAGENT_PROFILE", "development").strip().lower()
    gate_status = evaluate_device_production_gates(profile=profile, service_role="device_gateway")
    if profile == "production":
        if not gate_status.device_enabled:
            print("device_gateway: production default-off active (DEVICE_PRODUCTION_DISABLED)", file=sys.stderr)
            return 2
        if not gate_status.allowed:
            missing = ",".join(gate_status.remaining_gates)
            print(f"device_gateway: production gates unmet ({missing})", file=sys.stderr)
            return 2
        att_ok, att_reason = verify_production_isolation_attestation(os.environ)
        if not att_ok:
            print(f"device_gateway: isolation attestation failed ({att_reason})", file=sys.stderr)
            return 2
    elif not gate_status.real_drivers_enabled:
        print("device_gateway: AIAGENT_DEVICE_REAL_DRIVERS_ENABLED is off; exiting safely", file=sys.stderr)
        return 2

    dsn = read_secret_value("AIAGENT_DEVICE_GATEWAY_DSN") or read_secret_value("AIAGENT_TOOL_GATEWAY_DSN")
    try:
        rpc_keys = resolve_rpc_keys(required=True)
    except RpcKeyConfigError as exc:
        print(f"device_gateway: invalid RPC key configuration ({exc})", file=sys.stderr)
        return 2
    rpc_endpoint = os.environ.get("AIAGENT_DEVICE_GATEWAY_ENDPOINT", "").strip()
    cert_path = os.environ.get("AIAGENT_DEVICE_TLS_CERT_FILE", "").strip()
    key_path = os.environ.get("AIAGENT_DEVICE_TLS_KEY_FILE", "").strip()
    trusted_edge = is_truthy(os.environ.get("AIAGENT_DEVICE_TRUSTED_EDGE_PROXY", "0"))
    trusted_cidrs = os.environ.get("AIAGENT_TRUSTED_PROXY_CIDRS", "").strip()

    has_direct_tls = bool(cert_path and key_path)
    if not (dsn and rpc_endpoint and (has_direct_tls or (trusted_edge and trusted_cidrs))):
        print("device_gateway: missing required DSN/RPC/transport configuration", file=sys.stderr)
        return 2

    try:
        restore_incarnation = int(os.environ.get("AIAGENT_DEVICE_RESTORE_INCARNATION", "0").strip() or "0")
    except ValueError:
        print("device_gateway: invalid AIAGENT_DEVICE_RESTORE_INCARNATION", file=sys.stderr)
        return 2

    tls = build_tls_server_context(cert_path, key_path) if has_direct_tls else None
    max_connections = int(os.environ.get("AIAGENT_DEVICE_MAX_CONNECTIONS", "32"))
    max_queue = int(os.environ.get("AIAGENT_DEVICE_MAX_QUEUE", "4"))
    srv = DeviceGatewayServer(
        dsn=dsn,
        rpc_keys=rpc_keys,
        rpc_endpoint=rpc_endpoint,
        wss_host=os.environ.get("AIAGENT_DEVICE_WSS_HOST", "127.0.0.1"),
        wss_port=int(os.environ.get("AIAGENT_DEVICE_WSS_PORT", "8443")),
        tls_context=tls,
        trusted_edge_proxy=trusted_edge,
        trusted_proxy_cidrs=trusted_cidrs,
        max_connections=max_connections,
        max_queue=max_queue,
        health_host=os.environ.get("AIAGENT_HEALTH_HOST", "127.0.0.1"),
        health_port=(int(os.environ["AIAGENT_HEALTH_PORT"]) if os.environ.get("AIAGENT_HEALTH_PORT") else None),
        require_signed_receipt=gate_status.require_signed_receipt,
        restore_incarnation=restore_incarnation,
        pairing=AgentPostgresPairingBridge(dsn),
    )
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, srv.stopping.set)
    await srv.start()
    try:
        await srv.stopping.wait()
    finally:
        await srv.close()
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(_run_from_env()))


if __name__ == "__main__":
    main()
