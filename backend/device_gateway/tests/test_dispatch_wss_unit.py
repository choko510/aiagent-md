from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from backend.device_gateway.wss import DeviceWssChannel, InvalidFrame, decode_dispatch_frame


def test_decode_dispatch_frame_validation() -> None:
    good = json.dumps(
        {
            "version": "1.2",
            "kind": "DISPATCH_RESULT",
            "dispatchId": "disp-1",
            "toolIntentId": "intent-1",
            "status": "COMPLETED",
            "receipt": "rec-1",
        }
    )
    parsed = decode_dispatch_frame(good)
    assert parsed["dispatchId"] == "disp-1"

    with pytest.raises(InvalidFrame):
        decode_dispatch_frame(good.replace("COMPLETED", "INVALID_STATUS"))

    with pytest.raises(InvalidFrame):
        decode_dispatch_frame('{"version":"1.2","kind":"DISPATCH_RESULT","kind":"DISPATCH_RESULT"}')

    with pytest.raises(InvalidFrame):
        decode_dispatch_frame(
            json.dumps({"version": "1.2", "kind": "DISPATCH_RESULT", "dispatchId": "bad\nid", "status": "COMPLETED"})
        )

    with pytest.raises(InvalidFrame):
        decode_dispatch_frame(
            json.dumps(
                {
                    "version": "1.2",
                    "kind": "DISPATCH_RESULT",
                    "dispatchId": "d-2",
                    "status": "COMPLETED",
                    "publicKey": "a" * 64,
                }
            )
        )


def test_wss_channel_abort_transitions_pending_dispatch() -> None:
    class _FakeSocket:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send(self, data: str) -> None:
            self.sent.append(data)

    async def _run() -> None:
        sock = _FakeSocket()
        chan = DeviceWssChannel(sock, asyncio.Lock())  # type: ignore[arg-type]
        task = asyncio.create_task(chan.send_dispatch({"dispatchId": "d-1", "toolIntentId": "i-1"}))
        await asyncio.sleep(0)
        assert len(sock.sent) == 1
        frame: dict[str, Any] = json.loads(sock.sent[0])
        assert frame["kind"] == "DISPATCH"
        chan.abort_pending(ConnectionError("dropped"))
        with pytest.raises(ConnectionError, match="dropped"):
            await task

    asyncio.run(_run())


def test_decode_capability_and_control_frames() -> None:
    cap_ok = decode_dispatch_frame(
        json.dumps(
            {
                "version": "1.2",
                "kind": "CAPABILITY_UPDATE",
                "revision": "7",
                "capabilities": ["workspace_read_native"],
            }
        )
    )
    assert cap_ok["revision"] == "7"
    assert cap_ok["capabilities"] == ["workspace_read_native"]

    with pytest.raises(InvalidFrame):
        decode_dispatch_frame(
            json.dumps(
                {
                    "version": "1.2",
                    "kind": "CAPABILITY_UPDATE",
                    "revision": "not-a-number",
                    "capabilities": [],
                }
            )
        )

    with pytest.raises(InvalidFrame):
        decode_dispatch_frame(
            json.dumps(
                {
                    "version": "1.2",
                    "kind": "CAPABILITY_UPDATE",
                    "revision": "1",
                    "capabilities": ["bad/cap!"],
                }
            )
        )

    ctrl_ok = decode_dispatch_frame(json.dumps({"version": "1.2", "kind": "CONTROL", "action": "STOP"}))
    assert ctrl_ok["action"] == "STOP"

    with pytest.raises(InvalidFrame):
        decode_dispatch_frame(json.dumps({"version": "1.2", "kind": "CONTROL", "action": "SHELL_EXEC"}))


def test_registry_register_invalidates_superseded_connection() -> None:
    from backend.device_gateway.server import GatewayDeviceRegistry

    class _FakeChan:
        def __init__(self) -> None:
            self.closed_reason: str | None = None

        async def close(self, reason: str = "closed") -> None:
            self.closed_reason = reason

    async def _run() -> None:
        reg = GatewayDeviceRegistry()
        first = _FakeChan()
        second = _FakeChan()
        await reg.register("t1", "u1", "d1", first)
        await reg.update_capabilities("t1", "u1", "d1", revision=5, capabilities=["workspace_read_native"])
        caps1 = await reg.get_capabilities("t1", "u1", "d1")
        assert caps1["online"] is True
        assert caps1["capabilities"] == ["workspace_read_native"]

        # Registering a newer connection closes the superseded one and resets stale capabilities.
        await reg.register("t1", "u1", "d1", second)
        assert first.closed_reason == "SUPERSEDED_BY_NEW_CONNECTION"
        assert second.closed_reason is None
        caps2 = await reg.get_capabilities("t1", "u1", "d1")
        assert caps2["online"] is True
        assert caps2["capabilities"] == []

        # Unregistering the superseded first channel must not remove the active second channel.
        await reg.unregister("t1", "u1", "d1", first)
        assert await reg.get("t1", "u1", "d1") is second

    asyncio.run(_run())


def test_r8_audit_hardening_frames_stale_sender_and_rbac() -> None:
    import secrets

    from backend.device_gateway.relay_rpc import build_device_relay_server
    from backend.device_gateway.server import GatewayDeviceRegistry

    # G-P2-1: reject non-ASCII digits, leading zeros, and extra keys on CAPABILITY_UPDATE / CONTROL
    for bad in (
        {"version": "1.2", "kind": "CAPABILITY_UPDATE", "revision": "²", "capabilities": []},
        {"version": "1.2", "kind": "CAPABILITY_UPDATE", "revision": "01", "capabilities": []},
        {"version": "1.2", "kind": "CAPABILITY_UPDATE", "revision": "1", "capabilities": [], "extra": 1},
        {"version": "1.2", "kind": "CONTROL", "action": "STOP", "extra": "x"},
    ):
        with pytest.raises(InvalidFrame):
            decode_dispatch_frame(json.dumps(bad))

    class _FakeChan:
        def __init__(self, deliver_ctrl: bool = True) -> None:
            self.closed_reason: str | None = None
            self.deliver_ctrl = deliver_ctrl

        async def send_control(self, action: str) -> bool:
            del action
            return self.deliver_ctrl

        async def close(self, reason: str = "closed") -> None:
            self.closed_reason = reason

    async def _run() -> None:
        reg = GatewayDeviceRegistry()
        first = _FakeChan()
        second = _FakeChan()
        await reg.register("t1", "u1", "d1", first)
        await reg.register("t1", "u1", "d1", second)

        # G-P1-1: superseded first channel cannot overwrite second channel's capabilities or control state
        assert (
            await reg.update_capabilities("t1", "u1", "d1", revision=99, capabilities=["stale"], sender=first) is False
        )
        assert (
            await reg.update_capabilities(
                "t1", "u1", "d1", revision=1, capabilities=["workspace_read_native"], sender=second
            )
            is True
        )
        assert await reg.handle_device_control("t1", "u1", "d1", action="STOP", sender=first) is False
        caps = await reg.get_capabilities("t1", "u1", "d1")
        assert caps["capabilities"] == ["workspace_read_native"]
        assert caps["lastControl"] is None

        # G-P1-2: failed send_control returns False and unregisters dead channel
        dead = _FakeChan(deliver_ctrl=False)
        await reg.register("t1", "u1", "d2", dead)
        assert await reg.send_control("t1", "u1", "d2", "STOP") is False
        assert await reg.get("t1", "u1", "d2") is None

        # G-P2-3: HMAC RPC RBAC rejects tool_gateway calling device.control and rejects invalid action
        import hashlib
        import hmac
        import os
        import struct
        import time

        async def _raw_rpc(port: int, caller: str, key_b: bytes, method: str, body: dict[str, Any]) -> dict[str, Any]:
            env: dict[str, Any] = {
                "v": 1,
                "caller": caller,
                "ts": int(time.time() * 1000),
                "nonce": os.urandom(16).hex(),
                "method": method,
                "body": body,
            }

            def canon(obj: Any) -> bytes:
                return json.dumps(
                    obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
                ).encode("utf-8")

            env["mac"] = hmac.new(key_b, canon(env), hashlib.sha256).hexdigest()
            raw = canon(env)
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                writer.write(struct.pack(">I", len(raw)) + raw)
                await writer.drain()
                (n,) = struct.unpack(">I", await reader.readexactly(4))
                return dict(json.loads(await reader.readexactly(n)))
            finally:
                writer.close()
                await writer.wait_closed()

        key = secrets.token_bytes(32)
        rpc = build_device_relay_server({"tool_gateway": key, "api": key}, "tcp:127.0.0.1:0", reg)
        await rpc.start()
        try:
            r_forbid = await _raw_rpc(
                rpc.port,
                "tool_gateway",
                key,
                "device.control",
                {"tenantId": "t1", "ownerUserId": "u1", "deviceId": "d1", "action": "STOP"},
            )
            assert r_forbid["type"] == "error"
            assert r_forbid["code"] == "FORBIDDEN_METHOD"

            r_bad = await _raw_rpc(
                rpc.port,
                "api",
                key,
                "device.control",
                {"tenantId": "t1", "ownerUserId": "u1", "deviceId": "d1", "action": "SHELL_EXEC"},
            )
            assert r_bad["type"] == "error"
            assert r_bad["code"] == "BAD_REQUEST"
        finally:
            await rpc.close()

    asyncio.run(_run())


def test_r10_device_wss_wildcard_cidr_and_frame_invariants() -> None:
    """Verify DeviceWss rejects /0 wildcard CIDRs, untrusted forwarded-proto headers, and invalid frames."""
    import json
    from types import SimpleNamespace

    from backend.device_gateway.wss import DeviceWss, decode_frame

    for bad_cidr in ("0.0.0.0/0", "::/0", "127.0.0.1/32,0.0.0.0/0", "10.0.0.0/0"):
        with pytest.raises(ValueError, match="wildcard /0"):
            DeviceWss(object(), trusted_edge_proxy=True, trusted_proxy_cidrs=bad_cidr)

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
    ok_tls, reason_tls = handler_untrusted._is_transport_authenticated(fake_sock)
    assert ok_tls is False and reason_tls

    with pytest.raises(InvalidFrame):
        decode_frame("not-json", "HELLO")
    with pytest.raises(InvalidFrame):
        decode_frame(json.dumps({"kind": "WRONG", "version": "1.2"}), "HELLO")


def test_r10_device_gates_canonical_mirror_identical() -> None:
    """Verify canonical `backend/device_gateway/gates.py` and packaged `aiagent_gateways/device_gates.py` match byte-for-byte."""
    import hashlib
    from pathlib import Path

    backend_dir = Path(__file__).resolve().parents[2]
    canonical = backend_dir / "device_gateway" / "gates.py"
    mirror = backend_dir / "packages" / "gateways" / "src" / "aiagent_gateways" / "device_gates.py"
    assert canonical.is_file()
    if mirror.is_file():
        assert hashlib.sha256(canonical.read_bytes()).hexdigest() == hashlib.sha256(mirror.read_bytes()).hexdigest()
