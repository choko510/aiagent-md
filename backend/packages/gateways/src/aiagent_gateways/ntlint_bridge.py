"""Framed ntlint Cell bridge over an already authenticated connection.

This module does not listen on a network socket or authenticate peers. A trusted
caller must bind the connection to one execution, current authority, deadline,
approved source and a sender that uses Sentinel and durable budget fencing.
No production entry point currently installs this bridge.
"""

from __future__ import annotations

import asyncio
import math
import struct
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

_MAX_FRAME = 1_048_576
_MAX_TOTAL = 16 * 1024 * 1024
_T = TypeVar("_T")


class NtlintBridgeError(RuntimeError):
    """Fixed error without request, response or credential content."""


async def _active(task: asyncio.Future[_T], revoked: asyncio.Event, deadline: float) -> _T:
    watcher = asyncio.create_task(revoked.wait())
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or revoked.is_set():
            raise NtlintBridgeError("NTLINT_BRIDGE_REVOKED")
        done, _ = await asyncio.wait((task, watcher), timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
        if watcher in done or task not in done or revoked.is_set():
            raise NtlintBridgeError("NTLINT_BRIDGE_REVOKED")
        return task.result()
    finally:
        watcher.cancel()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, watcher, return_exceptions=True)


async def serve_ntlint_bridge(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    send: Callable[[bytes], Awaitable[str]],
    revoked: asyncio.Event,
    deadline: float,
    max_requests: int = 64,
) -> None:
    """Forward bounded frames sequentially; any failure closes and revokes the run."""
    if not math.isfinite(deadline) or not time.monotonic() < deadline <= time.monotonic() + 300:
        raise NtlintBridgeError("NTLINT_BRIDGE_DEADLINE")
    if type(max_requests) is not int or not 1 <= max_requests <= 256:
        raise NtlintBridgeError("NTLINT_BRIDGE_LIMIT")
    count = 0
    total = 0
    try:
        while not revoked.is_set():
            try:
                header = await _active(asyncio.create_task(reader.readexactly(4)), revoked, deadline)
            except asyncio.IncompleteReadError as exc:
                if not exc.partial:
                    return
                raise NtlintBridgeError("NTLINT_BRIDGE_FRAME") from None
            size = struct.unpack(">I", header)[0]
            count += 1
            total += size
            if not 1 <= size <= _MAX_FRAME or count > max_requests or total > _MAX_TOTAL:
                raise NtlintBridgeError("NTLINT_BRIDGE_LIMIT")
            body = await _active(asyncio.create_task(reader.readexactly(size)), revoked, deadline)
            response = await _active(asyncio.ensure_future(send(body)), revoked, deadline)
            if not isinstance(response, str):
                raise NtlintBridgeError("NTLINT_BRIDGE_RESPONSE")
            encoded = response.encode("utf-8", "strict")
            if not 1 <= len(encoded) <= _MAX_FRAME:
                raise NtlintBridgeError("NTLINT_BRIDGE_RESPONSE")
            writer.write(struct.pack(">I", len(encoded) + 1) + b"\x00" + encoded)
            await _active(asyncio.create_task(writer.drain()), revoked, deadline)
    except asyncio.CancelledError:
        revoked.set()
        raise
    except Exception:
        revoked.set()
        # Fixed terminal response: never expose exceptions, source or credentials.
        try:
            writer.write(struct.pack(">I", 1) + b"\x01")
            await asyncio.wait_for(writer.drain(), timeout=1)
        except Exception:
            pass
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), timeout=1)
        except Exception:
            pass
