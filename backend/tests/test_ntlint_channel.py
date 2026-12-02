"""Session-bound channel tests; the consume fixture is not durable authority."""

from __future__ import annotations

import asyncio
import json
import socket
import struct
import time

import pytest
from aiagent_domain import uuid7
from aiagent_domain.rpcwire import encode_frame, sign_request, sign_response
from aiagent_sandbox.ntlint_channel import (
    NtlintChannelClient,
    NtlintChannelContext,
    NtlintChannelError,
    serve_ntlint_channel,
)
from aiagent_sandbox.source_ticket import sign_source_ticket


@pytest.fixture(autouse=True)
def plaintext_test_fixture(monkeypatch):
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_NTLINT_BRIDGE_FIXTURE", "1")


def context(*, expires=None):
    payload = {
        "version": 1,
        "direction": "gateway-to-supervisor",
        "session": uuid7(),
        "tenant": "tenant",
        "owner": "owner",
        "task": "task",
        "run": "run",
        "goal": 1,
        "lease": 1,
        "execution": uuid7(),
        "attempt": uuid7(),
        "snapshot": uuid7(),
        "recipe": uuid7(),
        "binding_sha256": "a" * 64,
        "repository_binding": "binding",
        "revision": "1",
        "commit": "b" * 40,
        "tree": "c" * 40,
        "manifest_sha256": "d" * 64,
        "source_sha256": "e" * 64,
        "source_bytes": 10,
        "expires_at": expires or int(time.time()) + 30,
    }
    return NtlintChannelContext.from_ticket(b"t" * 32, sign_source_ticket(b"t" * 32, payload))


async def sockets():
    left, right = socket.socketpair()
    left.setblocking(False)
    right.setblocking(False)
    return await asyncio.open_connection(sock=left), await asyncio.open_connection(sock=right)


@pytest.mark.asyncio
async def test_bound_channel_preserves_order_and_hides_key_in_repr():
    ctx = context()
    (server_reader, server_writer), (client_reader, client_writer) = await sockets()
    revoked, consumed, seen = asyncio.Event(), set(), []

    async def consume(session):
        if session in consumed:
            raise ValueError("replay")
        consumed.add(session)

    async def send(body):
        seen.append(body)
        return '{"ok":true}'

    deadline = time.monotonic() + 10
    server = asyncio.create_task(
        serve_ntlint_channel(
            server_reader,
            server_writer,
            ctx,
            consume=consume,
            send=send,
            active=lambda: True,
            revoked=revoked,
            deadline=deadline,
        )
    )
    client = NtlintChannelClient(
        client_reader,
        client_writer,
        ctx,
        active=lambda: True,
        revoked=revoked,
        deadline=deadline,
        allow_plaintext_fixture=True,
    )
    assert await client.send(b"one") == '{"ok":true}'
    assert await client.send(b"two") == '{"ok":true}'
    await client.close()
    await server
    assert seen == [b"one", b"two"] and consumed == {ctx.session} and not revoked.is_set()
    assert ctx.key.hex() not in repr(ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("attack", ["replay", "tamper", "truncated", "wrong_session"])
async def test_invalid_or_replayed_frames_revoke_before_a_second_send(attack):
    ctx = context()
    (server_reader, server_writer), (client_reader, client_writer) = await sockets()
    revoked, seen, consumed = asyncio.Event(), [], []

    async def consume(session):
        consumed.append(session)

    async def send(body):
        seen.append(body)
        return '{"ok":true}'

    server = asyncio.create_task(
        serve_ntlint_channel(
            server_reader,
            server_writer,
            ctx,
            consume=consume,
            send=send,
            active=lambda: True,
            revoked=revoked,
            deadline=time.monotonic() + 10,
        )
    )
    body = {
        "session": ctx.session,
        "execution": ctx.execution,
        "attempt": ctx.attempt,
        "binding_sha256": ctx.binding_sha256,
        "sequence": 0,
        "payload": "b25l",
    }
    envelope = sign_request(ctx.key, "ntlint_cell", "ntlint.provider", body)
    if attack == "wrong_session":
        envelope = sign_request(ctx.key, "ntlint_cell", "ntlint.provider", {**body, "session": uuid7()})
    if attack == "tamper":
        envelope["body"]["payload"] = "dHdv"
    wire = encode_frame(envelope)
    if attack == "truncated":
        client_writer.write(struct.pack(">I", 100))
        await client_writer.drain()
        client_writer.write_eof()
    else:
        client_writer.write(wire)
        await client_writer.drain()
    if attack == "replay":
        header = await client_reader.readexactly(4)
        await client_reader.readexactly(struct.unpack(">I", header)[0])
        client_writer.write(wire)
        await client_writer.drain()
    await asyncio.wait_for(server, 5)
    assert revoked.is_set() and seen == ([b"one"] if attack == "replay" else [])
    assert consumed == ([ctx.session] if attack == "replay" else [])
    client_writer.close()
    await client_writer.wait_closed()


def test_expired_ticket_is_rejected():
    with pytest.raises(ValueError):
        context(expires=int(time.time()) - 1)


@pytest.mark.asyncio
async def test_consumed_session_cannot_reconnect():
    ctx = context()
    used = set()
    sent = []

    async def consume(session):
        if session in used:
            raise ValueError("already consumed")
        used.add(session)

    async def send(body):
        sent.append(body)
        return "{}"

    for index in range(2):
        (sr, sw), (cr, cw) = await sockets()
        revoked = asyncio.Event()
        deadline = time.monotonic() + 5
        server = asyncio.create_task(
            serve_ntlint_channel(
                sr, sw, ctx, consume=consume, send=send, active=lambda: True, revoked=revoked, deadline=deadline
            )
        )
        client = NtlintChannelClient(
            cr, cw, ctx, active=lambda: True, revoked=revoked, deadline=deadline, allow_plaintext_fixture=True
        )
        if index == 0:
            assert await client.send(b"one") == "{}"
        else:
            with pytest.raises(NtlintChannelError):
                await client.send(b"two")
        await client.close()
        await server
    assert sent == [b"one"]


@pytest.mark.asyncio
async def test_forged_response_is_rejected():
    ctx = context()
    (sr, sw), (cr, cw) = await sockets()
    revoked = asyncio.Event()

    async def fake_server():
        header = await sr.readexactly(4)
        envelope = json.loads(await sr.readexactly(struct.unpack(">I", header)[0]))
        forged = sign_response(b"x" * 32, envelope["nonce"], {"type": "result", "data": "e30="})
        sw.write(encode_frame(forged))
        await sw.drain()
        sw.close()
        await sw.wait_closed()

    server = asyncio.create_task(fake_server())
    client = NtlintChannelClient(
        cr, cw, ctx, active=lambda: True, revoked=revoked, deadline=time.monotonic() + 5, allow_plaintext_fixture=True
    )
    with pytest.raises(NtlintChannelError):
        await client.send(b"one")
    assert revoked.is_set()
    await client.close()
    await server


@pytest.mark.asyncio
async def test_concurrent_requests_revoke_instead_of_queueing():
    ctx = context()
    (sr, sw), (cr, cw) = await sockets()
    revoked, entered, calls = asyncio.Event(), asyncio.Event(), []

    async def consume(_session):
        return None

    async def send(body):
        calls.append(body)
        entered.set()
        await asyncio.Event().wait()
        return "{}"

    deadline = time.monotonic() + 5
    server = asyncio.create_task(
        serve_ntlint_channel(
            sr, sw, ctx, consume=consume, send=send, active=lambda: True, revoked=revoked, deadline=deadline
        )
    )
    client = NtlintChannelClient(
        cr, cw, ctx, active=lambda: True, revoked=revoked, deadline=deadline, allow_plaintext_fixture=True
    )
    first = asyncio.create_task(client.send(b"one"))
    await asyncio.wait_for(entered.wait(), 5)
    with pytest.raises(NtlintChannelError, match="CONCURRENT"):
        await client.send(b"two")
    with pytest.raises(NtlintChannelError):
        await first
    await client.close()
    await server
    assert calls == [b"one"] and revoked.is_set()
