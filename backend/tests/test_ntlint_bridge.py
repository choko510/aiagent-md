"""Bounded bridge framing and revocation, using synthetic connected sockets."""

from __future__ import annotations

import asyncio
import socket
import struct
import time

import pytest
from aiagent_gateways.ntlint_bridge import serve_ntlint_bridge


@pytest.mark.asyncio
async def test_success_is_sequential_and_normal_eof_is_not_revocation():
    left, right = socket.socketpair()
    left.setblocking(False)
    right.setblocking(False)
    reader, writer = await asyncio.open_connection(sock=left)
    client_reader, client_writer = await asyncio.open_connection(sock=right)
    revoked, seen = asyncio.Event(), []

    async def send(body):
        seen.append(body)
        return '{"answer":1}'

    task = asyncio.create_task(
        serve_ntlint_bridge(reader, writer, send=send, revoked=revoked, deadline=time.monotonic() + 5)
    )
    for body in (b"one", b"two"):
        client_writer.write(struct.pack(">I", len(body)) + body)
        await client_writer.drain()
        length = struct.unpack(">I", await client_reader.readexactly(4))[0]
        assert await client_reader.readexactly(length) == b'\x00{"answer":1}'
    client_writer.close()
    await client_writer.wait_closed()
    await task
    assert seen == [b"one", b"two"] and not revoked.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["oversized", "failure", "revoke"])
async def test_invalid_or_unknown_request_revokes_and_never_retries(mode):
    left, right = socket.socketpair()
    left.setblocking(False)
    right.setblocking(False)
    reader, writer = await asyncio.open_connection(sock=left)
    client_reader, client_writer = await asyncio.open_connection(sock=right)
    revoked, seen, entered = asyncio.Event(), [], asyncio.Event()

    async def send(body):
        seen.append(body)
        entered.set()
        if mode == "revoke":
            await asyncio.Event().wait()
        raise RuntimeError("synthetic private provider detail")

    task = asyncio.create_task(
        serve_ntlint_bridge(reader, writer, send=send, revoked=revoked, deadline=time.monotonic() + 5)
    )
    if mode == "oversized":
        client_writer.write(struct.pack(">I", 1_048_577))
    else:
        client_writer.write(struct.pack(">I", 3) + b"one")
    await client_writer.drain()
    if mode == "revoke":
        await asyncio.wait_for(entered.wait(), 5)
        revoked.set()
    await asyncio.wait_for(task, 5)
    reply = await client_reader.read()
    assert revoked.is_set() and b"private" not in reply
    assert len(seen) == (0 if mode == "oversized" else 1)
    client_writer.close()
    await client_writer.wait_closed()
