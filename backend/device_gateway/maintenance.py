"""Finite, caller-owned cleanup worker for the isolated development gateway.

The caller must supply independently authenticated scope and supervise the task.
This module does not install a scheduler or start a worker on import.
"""

from __future__ import annotations

import asyncio

from .pairing import AuthenticatedScope, PairingService


async def run_cleanup(
    service: PairingService,
    scope: AuthenticatedScope,
    stop: asyncio.Event,
    *,
    interval_seconds: int = 300,
    max_cycles: int = 288,
    batch_size: int = 100,
) -> None:
    if type(interval_seconds) is not int or not 1 <= interval_seconds <= 86400:
        raise ValueError("invalid cleanup interval")
    if type(max_cycles) is not int or not 1 <= max_cycles <= 1440:
        raise ValueError("invalid cleanup cycle limit")
    if type(batch_size) is not int or not 1 <= batch_size <= 100:
        raise ValueError("invalid cleanup batch size")
    for cycle in range(max_cycles):
        if stop.is_set():
            return
        # A Python thread cannot be cancelled. Delay cancellation until this
        # transaction has finished, including if cancellation is requested twice.
        work = asyncio.create_task(asyncio.to_thread(service.cleanup_expired, scope, batch_size))
        cancelled = False
        while True:
            try:
                await asyncio.shield(work)
                break
            except asyncio.CancelledError:
                if work.cancelled():
                    raise
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError
        if stop.is_set() or cycle + 1 == max_cycles:
            return
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
        except TimeoutError:
            continue
