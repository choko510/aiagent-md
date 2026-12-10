"""Standalone Device Gateway server bridging authenticated WSS devices and ToolGateway/API RPC.

Production hard-off: refuses to run when `AIAGENT_PROFILE=production` until dedicated
device-gateway isolation & activation gates are separately approved.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import ssl
import sys
from collections import OrderedDict
from pathlib import Path
from typing import Any

from websockets.asyncio.server import serve as ws_serve
from websockets.typing import Subprotocol

from .agent_store import AgentPostgresDeviceStore
from .relay_rpc import build_device_relay_server
from .wss import MAX_WSS_FRAME_BYTES, DeviceWss

_LOGGER = logging.getLogger("aiagent.device-gateway")


class DeviceDispatchError(Exception):
    """Pre-dispatch rejection (no effect sent to device)."""


class DeviceOutcomeUnknown(Exception):
    """Post-send timeout, disconnect, or malformed receipt."""


class GatewayDeviceRegistry:
    """Bounded async registry mapping `(tenant_id, owner_user_id, device_id)` to active WSS channels."""

    def __init__(self, *, max_receipts: int = 2048) -> None:
        self._channels: dict[tuple[str, str, str], Any] = {}
        self._capabilities: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._last_control: OrderedDict[tuple[str, str, str], str] = OrderedDict()
        self._receipts: OrderedDict[tuple[str, str, str, str], dict[str, Any]] = OrderedDict()
        self._max_receipts = max(64, int(max_receipts))
        self._lock = asyncio.Lock()

    async def register(self, tenant_id: str, owner_user_id: str, device_id: str, sender: Any) -> None:
        key = (tenant_id, owner_user_id, device_id)
        async with self._lock:
            previous = self._channels.get(key)
            self._channels[key] = sender
            self._capabilities.pop(key, None)
        if previous is not None and previous is not sender:
            close_fn = getattr(previous, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    await close_fn("SUPERSEDED_BY_NEW_CONNECTION")
            else:
                abort_fn = getattr(previous, "abort_pending", None)
                if callable(abort_fn):
                    abort_fn(ConnectionError("SUPERSEDED_BY_NEW_CONNECTION"))

    async def unregister(self, tenant_id: str, owner_user_id: str, device_id: str, sender: Any | None = None) -> None:
        async with self._lock:
            key = (tenant_id, owner_user_id, device_id)
            if sender is None or self._channels.get(key) is sender:
                self._channels.pop(key, None)
                self._capabilities.pop(key, None)

    async def update_capabilities(
        self,
        tenant_id: str,
        owner_user_id: str,
        device_id: str,
        *,
        revision: int,
        capabilities: list[str],
        sender: Any | None = None,
    ) -> bool:
        key = (tenant_id, owner_user_id, device_id)
        async with self._lock:
            active = self._channels.get(key)
            if active is None or (sender is not None and active is not sender):
                return False
            existing = self._capabilities.get(key)
            if existing is not None and int(existing["revision"]) > revision:
                return True
            self._capabilities[key] = {
                "revision": int(revision),
                "capabilities": list(capabilities),
            }
            return True

    async def get_capabilities(self, tenant_id: str, owner_user_id: str, device_id: str) -> dict[str, Any]:
        key = (tenant_id, owner_user_id, device_id)
        async with self._lock:
            online = key in self._channels
            caps = self._capabilities.get(key) if online else None
            return {
                "online": online,
                "revision": int(caps["revision"]) if caps is not None else 0,
                "capabilities": list(caps["capabilities"]) if caps is not None else [],
                "lastControl": self._last_control.get(key),
            }

    async def handle_device_control(
        self,
        tenant_id: str,
        owner_user_id: str,
        device_id: str,
        *,
        action: str,
        sender: Any | None = None,
    ) -> bool:
        key = (tenant_id, owner_user_id, device_id)
        async with self._lock:
            if sender is not None and self._channels.get(key) is not sender:
                return False
            self._last_control[key] = action
            self._last_control.move_to_end(key)
            while len(self._last_control) > self._max_receipts:
                self._last_control.popitem(last=False)
            if action in ("STOP", "REVOKE", "DISCONNECT", "PAUSE"):
                self._capabilities.pop(key, None)
            return True

    async def send_control(
        self, tenant_id: str, owner_user_id: str, device_id: str, action: str
    ) -> bool:
        chan = await self.get(tenant_id, owner_user_id, device_id)
        if chan is None:
            return False
        delivered = False
        send_ctrl = getattr(chan, "send_control", None)
        if callable(send_ctrl):
            try:
                res = await send_ctrl(action)
                delivered = True if res is None else bool(res)
            except Exception:
                delivered = False
        elif action in ("STOP", "REVOKE"):
            close_fn = getattr(chan, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    await close_fn(f"DEVICE_{action}")
                    delivered = True
        if not delivered:
            await self.unregister(tenant_id, owner_user_id, device_id, chan)
            return False
        await self.handle_device_control(
            tenant_id, owner_user_id, device_id, action=action, sender=chan
        )
        if action in ("STOP", "REVOKE"):
            await self.unregister(tenant_id, owner_user_id, device_id, chan)
        return True

    async def get(self, tenant_id: str, owner_user_id: str, device_id: str) -> Any | None:
        async with self._lock:
            return self._channels.get((tenant_id, owner_user_id, device_id))

    async def record_receipt(
        self,
        tenant_id: str,
        tool_intent_id: str,
        receipt: dict[str, Any],
        *,
        owner_user_id: str | None = None,
        device_id: str | None = None,
    ) -> None:
        eff_owner = str(owner_user_id or receipt.get("ownerUserId") or "")
        eff_device = str(device_id or receipt.get("deviceId") or "")
        if not eff_owner or not eff_device:
            return
        key = (tenant_id, eff_owner, eff_device, tool_intent_id)
        async with self._lock:
            self._receipts[key] = dict(receipt)
            self._receipts.move_to_end(key)
            while len(self._receipts) > self._max_receipts:
                self._receipts.popitem(last=False)

    async def lookup_receipt(
        self, tenant_id: str, owner_user_id: str, device_id: str, tool_intent_id: str
    ) -> dict[str, Any] | None:
        async with self._lock:
            key = (tenant_id, owner_user_id, device_id, tool_intent_id)
            cached = self._receipts.get(key)
            if cached is not None:
                self._receipts.move_to_end(key)
                return dict(cached)
            chan = self._channels.get((tenant_id, owner_user_id, device_id))
        if chan is None:
            return None
        try:
            res: dict[str, Any] | None = await chan.query_receipt(tool_intent_id)
            return res
        except Exception:
            return None

    async def dispatch_to_device(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        device_id: str,
        envelope: dict[str, Any],
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        chan = await self.get(tenant_id, owner_user_id, device_id)
        if chan is None:
            raise DeviceDispatchError("DEVICE_OFFLINE")
        try:
            res = await asyncio.wait_for(chan.send_dispatch(envelope), timeout=timeout_s)
        except DeviceDispatchError:
            raise
        except TimeoutError as exc:
            raise DeviceOutcomeUnknown("DEVICE_DISPATCH_TIMEOUT") from exc
        except Exception as exc:
            raise DeviceOutcomeUnknown(f"DEVICE_DISPATCH_LOST: {type(exc).__name__}") from exc
        if not isinstance(res, dict):
            raise DeviceOutcomeUnknown("INVALID_DEVICE_RECEIPT")
        status = res.get("status")
        if status == "REJECTED_PRE_SEND":
            raise DeviceDispatchError(str(res.get("error") or "DEVICE_REJECTED_PRE_SEND"))
        if status != "COMPLETED":
            raise DeviceOutcomeUnknown(str(res.get("error") or "DEVICE_OUTCOME_UNKNOWN"))
        receipt = res.get("receipt")
        if not isinstance(receipt, str) or not receipt.strip() or len(receipt) > 120:
            raise DeviceOutcomeUnknown("MISSING_VALID_DEVICE_RECEIPT")
        intent_id = str(envelope.get("toolIntentId") or "")
        expected_dispatch_id = str(envelope.get("dispatchId") or "")
        if res.get("toolIntentId") is not None and str(res.get("toolIntentId")) != intent_id:
            raise DeviceOutcomeUnknown("DEVICE_RECEIPT_MISMATCH")
        if (
            res.get("dispatchId") is not None
            and expected_dispatch_id
            and str(res.get("dispatchId")) != expected_dispatch_id
        ):
            raise DeviceOutcomeUnknown("DEVICE_RECEIPT_MISMATCH")
        if intent_id:
            entry: dict[str, Any] = {
                "sent": True,
                "status": "COMPLETED",
                "receipt": receipt,
                "ownerUserId": owner_user_id,
                "deviceId": device_id,
                "toolIntentId": intent_id,
                "dispatchId": expected_dispatch_id or str(res.get("dispatchId") or ""),
            }
            for k_opt in ("receiptPayload", "receiptSignatureHex"):
                if isinstance(res.get(k_opt), str):
                    entry[k_opt] = res[k_opt]
            await self.record_receipt(
                tenant_id,
                intent_id,
                entry,
                owner_user_id=owner_user_id,
                device_id=device_id,
            )
        return res

    async def close_all(self) -> None:
        async with self._lock:
            channels = list(self._channels.values())
            self._channels.clear()
            self._capabilities.clear()
        for chan in channels:
            close_fn = getattr(chan, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    await close_fn("DEVICE_GATEWAY_SHUTDOWN")


def _read_secret(name: str) -> str | None:
    file_path = os.environ.get(f"{name}_FILE", "").strip()
    if file_path:
        return Path(file_path).read_text(encoding="utf-8").strip()
    raw = os.environ.get(name, "").strip()
    return raw or None


def _parse_keys(spec: str) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for raw in spec.replace("\n", ",").split(","):
        part = raw.strip()
        if not part:
            continue
        name, sep, hexkey = part.partition("=")
        if not sep:
            raise ValueError("invalid RPC key entry")
        key = bytes.fromhex(hexkey.strip())
        if len(key) < 32:
            raise ValueError("rpc keys must be at least 32 bytes")
        out[name.strip()] = key
    if not out:
        raise ValueError("no RPC keys configured")
    return out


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
        tls_context: ssl.SSLContext,
        health_host: str = "127.0.0.1",
        health_port: int | None = None,
        require_signed_receipt: bool = True,
        restore_incarnation: int = 0,
        recv_timeout_s: float = 15.0,
        pairing: Any = None,
    ) -> None:
        if os.environ.get("AIAGENT_PROFILE", "development").strip().lower() == "production":
            raise RuntimeError("DEVICE_PRODUCTION_DISABLED")
        if wss_host not in ("127.0.0.1", "::1") and os.environ.get("AIAGENT_DEVICE_ALLOW_NON_LOOPBACK", "0") != "1":
            raise ValueError("development-only loopback required unless explicitly allowed")
        if tls_context.protocol != ssl.PROTOCOL_TLS_SERVER or tls_context.minimum_version < ssl.TLSVersion.TLSv1_2:
            raise ValueError("TLS 1.2+ server context required")
        self.registry = GatewayDeviceRegistry()
        self.store = AgentPostgresDeviceStore(dsn, restore_incarnation=restore_incarnation)
        self.wss = DeviceWss(
            self.store,
            pairing=pairing,
            dispatcher=self.registry,
            require_signed_receipt=require_signed_receipt,
            recv_timeout_s=recv_timeout_s,
        )
        self.rpc_server = build_device_relay_server(rpc_keys, rpc_endpoint, self.registry)
        self._wss_host = wss_host
        self._wss_port = wss_port
        self._tls_context = tls_context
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
            max_queue=4,
            open_timeout=10,
            server_header=None,
            logger=_LOGGER,
        )
        if self._health_port is not None:
            self._health_server = await asyncio.start_server(self._handle_health, self._health_host, self._health_port)

    async def _handle_health(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=2.0)
            line = req.split(b"\r\n", 1)[0].decode("ascii", "replace")
            path = line.split(" ")[1] if len(line.split(" ")) >= 2 else "/"
            if path == "/healthz":
                status, body = 200, json.dumps({"status": "alive", "service": "device_gateway"})
            elif path == "/readyz":
                ready = not self.stopping.is_set() and self._wss_server is not None
                status = 200 if ready else 503
                body = json.dumps({"ready": ready, "service": "device_gateway"})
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
        await self.registry.close_all()
        if self._wss_server is not None:
            self._wss_server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._wss_server.wait_closed(), timeout=grace_s)
        await self.rpc_server.close(grace_s=grace_s)
        if self._health_server is not None:
            self._health_server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._health_server.wait_closed(), timeout=2.0)


async def _run_from_env() -> int:
    profile = os.environ.get("AIAGENT_PROFILE", "development").strip().lower()
    if profile == "production":
        print("device_gateway: production hard-off active (DEVICE_PRODUCTION_DISABLED)", file=sys.stderr)
        return 2
    if os.environ.get("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "0").strip().lower() not in {"1", "true", "yes", "on"}:
        print("device_gateway: AIAGENT_DEVICE_REAL_DRIVERS_ENABLED is off; exiting safely", file=sys.stderr)
        return 2
    dsn = _read_secret("AIAGENT_DEVICE_GATEWAY_DSN") or _read_secret("AIAGENT_TOOL_GATEWAY_DSN")
    rpc_keys_raw = _read_secret("AIAGENT_DEVICE_GATEWAY_RPC_KEYS") or _read_secret("AIAGENT_DEVICE_GATEWAY_RPC_KEY")
    rpc_endpoint = os.environ.get("AIAGENT_DEVICE_GATEWAY_ENDPOINT", "").strip()
    cert_path = os.environ.get("AIAGENT_DEVICE_TLS_CERT_FILE", "").strip()
    key_path = os.environ.get("AIAGENT_DEVICE_TLS_KEY_FILE", "").strip()
    if not (dsn and rpc_keys_raw and rpc_endpoint and cert_path and key_path):
        print("device_gateway: missing required DSN/RPC/TLS configuration", file=sys.stderr)
        return 2
    if "=" not in rpc_keys_raw:
        rpc_keys = {"tool_gateway": bytes.fromhex(rpc_keys_raw), "api": bytes.fromhex(rpc_keys_raw)}
    else:
        rpc_keys = _parse_keys(rpc_keys_raw)

    tls = build_tls_server_context(cert_path, key_path)
    srv = DeviceGatewayServer(
        dsn=dsn,
        rpc_keys=rpc_keys,
        rpc_endpoint=rpc_endpoint,
        wss_host=os.environ.get("AIAGENT_DEVICE_WSS_HOST", "127.0.0.1"),
        wss_port=int(os.environ.get("AIAGENT_DEVICE_WSS_PORT", "8443")),
        tls_context=tls,
        health_host=os.environ.get("AIAGENT_HEALTH_HOST", "127.0.0.1"),
        health_port=(int(os.environ["AIAGENT_HEALTH_PORT"]) if os.environ.get("AIAGENT_HEALTH_PORT") else None),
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
