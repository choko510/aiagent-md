from __future__ import annotations

import uuid

from backend.device_gateway.connections import (
    MAX_CHALLENGES_PER_CHANNEL,
    ConnectionChannel,
)


def test_connection_channel_bounds_handshake_challenges() -> None:
    channel = ConnectionChannel()
    ident = uuid.uuid4()
    assert channel._bind("tenant-a", "owner-a", ident) is True
    assert channel._bind("tenant-b", "owner-a", ident) is False
    for _ in range(MAX_CHALLENGES_PER_CHANNEL):
        assert channel._consume_challenge_budget() is True
    assert channel._consume_challenge_budget() is False
