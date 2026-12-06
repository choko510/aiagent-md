"""Wave 5 Gate tests: Telegram Bidirectional Adapter, DeckCraft Digest Verification, Artifact Versioning & Quality Repair (BE-30..42)."""

from __future__ import annotations

import hashlib
import secrets
from pathlib import Path

import pytest
from aiagent_artifact_generation.versioning_and_deckcraft import (
    ArtifactIntegrityError,
    ArtifactVersionStore,
    RendererBackend,
    inspect_and_repair_artifact,
    verify_deckcraft_binary,
)
from aiagent_connectors.telegram_adapter import (
    TelegramAuthError,
    TelegramBidirectionalAdapter,
    TelegramCommandKind,
)


def test_be36_telegram_bidirectional_pairing_replay_and_commands() -> None:
    tg = TelegramBidirectionalAdapter(pairing_secret=secrets.token_hex(16))
    tok = tg.issue_pairing_token(tenant_id="t1", user_id="u1", nonce="n1")

    with pytest.raises(TelegramAuthError, match="not paired"):
        tg.handle_inbound(update_id=1, chat_id=1001, text="/task hello")

    with pytest.raises(TelegramAuthError, match="invalid pairing"):
        tg.complete_pairing(chat_id=1001, tenant_id="t1", user_id="u1", nonce="n1", token="invalid"  # noqa: S106)

    tg.complete_pairing(chat_id=1001, tenant_id="t1", user_id="u1", nonce="n1", token=tok)
    cmd = tg.handle_inbound(update_id=10, chat_id=1001, text="/approve appr-42")
    assert cmd.kind == TelegramCommandKind.APPROVE and cmd.target_id == "appr-42" and cmd.tenant_id == "t1"

    # Replay rejected
    with pytest.raises(TelegramAuthError, match="replayed"):
        tg.handle_inbound(update_id=10, chat_id=1001, text="/approve appr-42")

    # Revoke blocks subsequent commands
    tg.revoke_chat(1001)
    with pytest.raises(TelegramAuthError, match="revoked"):
        tg.handle_inbound(update_id=11, chat_id=1001, text="/cancel task-1")


def test_be37_38_39_deckcraft_digest_artifact_versioning_and_quality_repair(tmp_path: Path) -> None:
    # Missing binary -> explicit FALLBACK_RENDERER
    fb = verify_deckcraft_binary(binary_path=None, expected_sha256=None)
    assert fb.backend == RendererBackend.FALLBACK_RENDERER and fb.verified is False

    # Pinned binary digest verification
    fake_bin = tmp_path / "deckcraft-mcp"
    fake_bin.write_bytes(b"pinned-binary-bytes")
    digest = hashlib.sha256(b"pinned-binary-bytes").hexdigest()
    ok = verify_deckcraft_binary(binary_path=fake_bin, expected_sha256=digest)
    assert ok.backend == RendererBackend.DECKCRAFT_REAL and ok.verified is True

    with pytest.raises(ArtifactIntegrityError, match="mismatch"):
        verify_deckcraft_binary(binary_path=fake_bin, expected_sha256="0" * 64)

    # Versioned incremental page editing + provenance
    store = ArtifactVersionStore(max_versions_per_artifact=5)
    v1 = store.create(
        tenant_id="t1",
        artifact_id="deck-1",
        fmt="pptx",
        renderer_backend=ok.backend,
        pages=["Slide 1: Summary [ev-1]", "Slide 2: Details"],
        source_evidence_ids=["ev-1"],
    )
    assert v1.version == 1
    v2 = store.edit_page(
        tenant_id="t1",
        artifact_id="deck-1",
        page_index=1,
        new_content="Slide 2: Updated Details [ev-1]",
        expected_version=1,
    )
    assert v2.version == 2 and v2.parent_version == 1
    assert len(store.history(tenant_id="t1", artifact_id="deck-1")) == 2

    # Quality inspection + bounded auto-repair
    repaired, report = inspect_and_repair_artifact(
        pages=["Slide 1", "   "],
        max_repairs=2,
        repair_fn=lambda pages, issues: [p if p.strip() else "Slide 2: Filled" for p in pages],
    )
    assert report.passed is True and report.repair_rounds_used == 1
    assert repaired[1] == "Slide 2: Filled"
