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
