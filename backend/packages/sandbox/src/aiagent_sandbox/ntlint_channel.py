"""Session-bound authenticated ntlint request channel; no listener or authority.

Frames reuse the existing RPC MAC/nonce format and a key derived from the
one-shot Source Broker ticket. Production callers must supply a mutually
authenticated TLS transport, durable one-shot consumption and live authority.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import math
import os
import ssl
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from aiagent_domain import canonical_json
from aiagent_domain.rpcwire import (
    NonceCache,
    decode_length,
    encode_frame,
    sign_request,
    sign_response,
    verify_request,
    verify_response,
)

from .source_ticket import source_binding, source_transfer_key, verify_source_ticket

_MAX_BODY = 1_048_576
_T = TypeVar("_T")


class NtlintChannelError(RuntimeError):
    """Fixed failure; request, response and key material are never included."""


class _ChannelEof(Exception):
    pass


def require_ntlint_tls(
    writer: asyncio.StreamWriter, *, server_side: bool, allow_plaintext_fixture: bool = False
) -> None:
    """Require a verified TLS peer; plain sockets are restricted to test fixtures."""
    tls = writer.get_extra_info("ssl_object")
    if tls is None:
        if (
            allow_plaintext_fixture is True
            and os.environ.get("AIAGENT_PROFILE") == "test"
            and os.environ.get("AIAGENT_NTLINT_BRIDGE_FIXTURE") == "1"
        ):
            return
        raise NtlintChannelError("NTLINT_CHANNEL_TLS_REQUIRED")
    if (
        not isinstance(tls, ssl.SSLObject)
        or tls.server_side is not server_side
        or tls.context.verify_mode != ssl.CERT_REQUIRED
        or (not server_side and (not tls.context.check_hostname or not tls.server_hostname))
        or tls.version() not in ("TLSv1.2", "TLSv1.3")
        or not tls.getpeercert(binary_form=True)
    ):
        raise NtlintChannelError("NTLINT_CHANNEL_TLS_REQUIRED")


@dataclass(frozen=True, slots=True)
class NtlintChannelContext:
    session: str
    execution: str
    attempt: str
    binding_sha256: str
    expires_at: int
    key: bytes = field(repr=False)

    @classmethod
    def from_ticket(cls, ticket_key: bytes, ticket: dict[str, Any]) -> NtlintChannelContext:
        payload = verify_source_ticket(ticket_key, ticket)
        binding = source_binding(
            payload["session"],
            payload["execution"],
            payload["attempt"],
            payload["binding_sha256"],
            payload["snapshot"],
            payload["source_bytes"],
            payload["source_sha256"],
        )
        source_key = source_transfer_key(ticket_key, payload["session"])
        key = hmac.digest(source_key, b"aiagent-ntlint-channel-v1\x00" + binding, "sha256")
        return cls(
            payload["session"],
            payload["execution"],
            payload["attempt"],
            payload["binding_sha256"],
            payload["expires_at"],
            key,
        )


async def _active(
    task: asyncio.Future[_T], active: Callable[[], bool], revoked: asyncio.Event, deadline: float, expires: int
) -> _T:
    try:
        while not task.done():
            remaining = min(deadline - time.monotonic(), expires - time.time())
            if remaining <= 0 or revoked.is_set() or not active():
                raise NtlintChannelError("NTLINT_CHANNEL_REVOKED")
            await asyncio.wait((task,), timeout=min(remaining, 0.1))
        if time.monotonic() >= deadline or time.time() >= expires or revoked.is_set() or not active():
            raise NtlintChannelError("NTLINT_CHANNEL_REVOKED")
        return task.result()
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _read_frame(
    reader: asyncio.StreamReader, active: Callable[[], bool], revoked: asyncio.Event, deadline: float, expires: int
) -> dict[str, Any]:
    try:
        header = await _active(asyncio.create_task(reader.readexactly(4)), active, revoked, deadline, expires)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            raise _ChannelEof from None
        raise NtlintChannelError("NTLINT_CHANNEL_FRAME") from None
    size = decode_length(header)
    if not 1 <= size <= 1_500_000:
        raise NtlintChannelError("NTLINT_CHANNEL_FRAME")
    try:
        raw = await _active(asyncio.create_task(reader.readexactly(size)), active, revoked, deadline, expires)
    except asyncio.IncompleteReadError:
        raise NtlintChannelError("NTLINT_CHANNEL_FRAME") from None
    obj = json.loads(raw)
    if not isinstance(obj, dict) or canonical_json(obj).encode("utf-8") != raw:
        raise NtlintChannelError("NTLINT_CHANNEL_FRAME")
    return obj


def _identity(context: NtlintChannelContext, sequence: int, payload: bytes) -> dict[str, object]:
    return {
        "session": context.session,
        "execution": context.execution,
        "attempt": context.attempt,
        "binding_sha256": context.binding_sha256,
        "sequence": sequence,
        "payload": base64.b64encode(payload).decode("ascii"),
    }


class NtlintChannelClient:
    """Single connection, ordered requests, terminal on any uncertain outcome."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        context: NtlintChannelContext,
        *,
        active: Callable[[], bool],
        revoked: asyncio.Event,
        deadline: float,
        allow_plaintext_fixture: bool = False,
    ) -> None:
        if (
            not isinstance(context.key, bytes)
            or len(context.key) != 32
            or not math.isfinite(deadline)
            or not time.monotonic() < deadline <= time.monotonic() + 300
        ):
            raise NtlintChannelError("NTLINT_CHANNEL_CONFIG")
        require_ntlint_tls(writer, server_side=False, allow_plaintext_fixture=allow_plaintext_fixture)
        self._reader, self._writer, self._context = reader, writer, context
        self._active, self._revoked, self._deadline = active, revoked, deadline
        self._sequence = 0
        self._lock = asyncio.Lock()
        self._terminal = False

    async def send(self, body: bytes) -> str:
        if self._terminal or not isinstance(body, bytes) or not 1 <= len(body) <= _MAX_BODY:
            raise NtlintChannelError("NTLINT_CHANNEL_UNAVAILABLE")
        if self._lock.locked():
            self._terminal = True
            self._revoked.set()
            raise NtlintChannelError("NTLINT_CHANNEL_CONCURRENT")
        async with self._lock:
            if self._terminal:
                raise NtlintChannelError("NTLINT_CHANNEL_UNAVAILABLE")
            context = self._context
            try:
                if (
                    time.monotonic() >= self._deadline
                    or time.time() >= context.expires_at
                    or self._revoked.is_set()
                    or not self._active()
                ):
                    raise NtlintChannelError("NTLINT_CHANNEL_REVOKED")
                envelope = sign_request(
                    context.key, "ntlint_cell", "ntlint.provider", _identity(context, self._sequence, body)
                )
                self._writer.write(encode_frame(envelope))
                await _active(
                    asyncio.create_task(self._writer.drain()),
                    self._active,
                    self._revoked,
                    self._deadline,
                    context.expires_at,
                )
                frame = await _read_frame(self._reader, self._active, self._revoked, self._deadline, context.expires_at)
                result = verify_response(context.key, envelope["nonce"], frame)
                if (
                    set(result) != {"type", "data", "re"}
                    or result["type"] != "result"
                    or not isinstance(result["data"], str)
                ):
                    raise NtlintChannelError("NTLINT_CHANNEL_RESPONSE")
                data = base64.b64decode(result["data"], validate=True)
                if not 1 <= len(data) <= _MAX_BODY:
                    raise NtlintChannelError("NTLINT_CHANNEL_RESPONSE")
                self._sequence += 1
                return data.decode("utf-8", "strict")
            except asyncio.CancelledError:
                self._terminal = True
                self._revoked.set()
                raise
            except Exception:
                self._terminal = True
                self._revoked.set()
                raise NtlintChannelError("NTLINT_CHANNEL_UNKNOWN") from None

    async def close(self) -> None:
        self._terminal = True
        self._writer.close()
        try:
            await asyncio.wait_for(self._writer.wait_closed(), 1)
        except Exception:
            pass


async def serve_ntlint_channel(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    context: NtlintChannelContext,
    *,
    consume: Callable[[str], Awaitable[None]],
    send: Callable[[bytes], Awaitable[str]],
    active: Callable[[], bool],
    revoked: asyncio.Event,
    deadline: float,
    max_requests: int = 64,
) -> None:
    """Serve one already-authenticated channel after durable session consumption."""
    if (
        type(max_requests) is not int
        or not 1 <= max_requests <= 256
        or not isinstance(context.key, bytes)
        or len(context.key) != 32
        or not math.isfinite(deadline)
        or not time.monotonic() < deadline <= time.monotonic() + 300
    ):
        raise NtlintChannelError("NTLINT_CHANNEL_CONFIG")
    nonces = NonceCache()
    sequence = 0
    total = 0
    consumed = False
    try:
        while not revoked.is_set():
            try:
                envelope = await _read_frame(reader, active, revoked, deadline, context.expires_at)
            except _ChannelEof:
                return
            caller, method, body, nonce = verify_request({"ntlint_cell": context.key}, envelope, nonces)
            if (
                caller != "ntlint_cell"
                or method != "ntlint.provider"
                or set(body) != {"session", "execution", "attempt", "binding_sha256", "sequence", "payload"}
                or body["session"] != context.session
                or body["execution"] != context.execution
                or body["attempt"] != context.attempt
                or body["binding_sha256"] != context.binding_sha256
                or type(body["sequence"]) is not int
                or body["sequence"] != sequence
                or not isinstance(body["payload"], str)
                or sequence >= max_requests
            ):
                raise NtlintChannelError("NTLINT_CHANNEL_SCOPE")
            data = base64.b64decode(body["payload"], validate=True)
            total += len(data)
            if not 1 <= len(data) <= _MAX_BODY or total > 16 * _MAX_BODY:
                raise NtlintChannelError("NTLINT_CHANNEL_LIMIT")
            if not consumed:
                # Do not burn the one-shot session for an unauthenticated or
                # malformed peer. The trusted consumer must atomically fence
                # concurrent valid first frames across restarts.
                await _active(
                    asyncio.ensure_future(consume(context.session)), active, revoked, deadline, context.expires_at
                )
                consumed = True
            response = await _active(asyncio.ensure_future(send(data)), active, revoked, deadline, context.expires_at)
            if not isinstance(response, str):
                raise NtlintChannelError("NTLINT_CHANNEL_RESPONSE")
            raw = response.encode("utf-8", "strict")
            if not 1 <= len(raw) <= _MAX_BODY:
                raise NtlintChannelError("NTLINT_CHANNEL_RESPONSE")
            writer.write(
                encode_frame(
                    sign_response(context.key, nonce, {"type": "result", "data": base64.b64encode(raw).decode("ascii")})
                )
            )
            await _active(asyncio.create_task(writer.drain()), active, revoked, deadline, context.expires_at)
            sequence += 1
    except asyncio.CancelledError:
        revoked.set()
        raise
    except Exception:
        revoked.set()
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), 1)
        except Exception:
            pass
