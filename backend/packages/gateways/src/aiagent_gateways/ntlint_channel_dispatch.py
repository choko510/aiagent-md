"""Bind an authenticated ntlint channel to the canonical source-session fence.

This is not a listener or an egress authorization. Callers must supply a
confidential transport, live authority watchdog, and independently authorized
sender before this can be used outside a synthetic fixture.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from aiagent_development.workspace_authority import PreparedExecution
from aiagent_sandbox.ntlint_channel import NtlintChannelContext, require_ntlint_tls, serve_ntlint_channel
from aiagent_sandbox.source_ticket import verify_source_ticket

from .execution_lifecycle import ExecutionLifecycle


async def serve_execution_ntlint_channel(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    lifecycle: ExecutionLifecycle,
    prepared: PreparedExecution,
    ticket_key: bytes,
    ticket: dict[str, Any],
    send: Callable[[bytes], Awaitable[str]],
    active: Callable[[], bool],
    revoked: asyncio.Event,
    deadline: float,
    allow_plaintext_fixture: bool = False,
) -> None:
    """Fence the first authenticated frame in PostgreSQL before invoking send."""
    try:
        require_ntlint_tls(writer, server_side=True, allow_plaintext_fixture=allow_plaintext_fixture)
        payload = verify_source_ticket(ticket_key, ticket)
        if (
            payload["execution"] != prepared.id
            or payload["attempt"] != prepared.attempt_id
            or payload["snapshot"] != prepared.snapshot_id
            or payload["recipe"] != prepared.recipe_id
            or payload["binding_sha256"] != prepared.binding_sha256
        ):
            raise ValueError("source session binding mismatch")
        context = NtlintChannelContext.from_ticket(ticket_key, ticket)

        async def consume(session_id: str) -> None:
            await asyncio.to_thread(lifecycle.consume_ntlint_channel, prepared, session_id, deadline=deadline)

        await serve_ntlint_channel(
            reader, writer, context, consume=consume, send=send, active=active, revoked=revoked, deadline=deadline
        )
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
