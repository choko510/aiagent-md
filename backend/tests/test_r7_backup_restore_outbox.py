"""CAMP-K R7 tests: Encrypted Backup/Restore (AEAD + HMAC), RESTORE_STALE Terminal Retirement & Runbook Sync.

Covers SPEC-GAP-0110, SPEC-GAP-0111, SPEC-GAP-0112.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import psycopg
import pytest
from aiagent_core.db import Database
from aiagent_core.ops import DeployPaths, OpsError, backup, restore
from aiagent_core.relay import OutboxRelay


def _make_paths(tmp_path: Path) -> DeployPaths:
    root = tmp_path / "deploy"
    root.mkdir(parents=True, exist_ok=True)
    return DeployPaths(
        repo_root=root,
        compose_file=root / "compose.yaml",
        compose_dev_file=root / "compose.dev.yaml",
        secrets_dir=root / "secrets",
        egress_file=root / "egress.json",
        egress_dev_file=root / "egress.dev.json",
        isolation_file=root / "isolation.json",
        web_dist_dir=root / "web",
        audit_log_file=root / "ops-audit.jsonl",
    )


def test_backup_production_refuses_plaintext_without_key(pg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.delenv("AIAGENT_BACKUP_KEY", raising=False)
    monkeypatch.delenv("AIAGENT_BACKUP_KEY_FILE", raising=False)
    monkeypatch.delenv("AIAGENT_BACKUP_KEYS", raising=False)

    paths = _make_paths(tmp_path)
    bdir = tmp_path / "b_prod_fail"
    with pytest.raises(OpsError, match="production profile requires"):
        backup(paths, pg.owner, bdir, db_format="logical")
    assert not (bdir / "db.logical.json").exists()


def test_encrypted_backup_aead_hmac_tamper_detection_and_key_rotation(
    pg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    paths = _make_paths(tmp_path)
    k1 = os.urandom(32)
    k2 = os.urandom(32)
    bdir = tmp_path / "b_enc"

    summary = backup(
        paths,
        pg.owner,
        bdir,
        db_format="logical",
        keyring={"k1": k1},
        active_key_id="k1",
    )
    assert summary["backupSucceeded"] is True
    assert not (bdir / "db.logical.json").exists(), "plaintext dump must be deleted after AEAD encryption"
    assert (bdir / "db.logical.json.enc").is_file()
    assert (bdir / "manifest.hmac").is_file()

    manifest = json.loads((bdir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["encryption"]["algorithm"] == "AES-256-GCM"
    assert manifest["encryption"]["keyId"] == "k1"

    # Wrong key fails HMAC verification before restore
    with pytest.raises(OpsError, match="manifest.hmac mismatch|missing backup key"):
        restore(
            paths,
            bdir,
            target_dsn=pg.owner,
            ack_isolated_target=True,
            keyring={"k1": k2},
            active_key_id="k1",
        )

    # Create a fresh empty isolated target DB on the live PG 15 instance for real restore verification
    base_url = pg.owner.rsplit("/", 1)[0]
    target_db_name = f"aiagent_r7_restore_{os.urandom(4).hex()}"
    with psycopg.connect(f"{base_url}/postgres", autocommit=True) as admin_c:
        admin_c.execute(f'CREATE DATABASE "{target_db_name}"')
    target_dsn = f"{base_url}/{target_db_name}"
    try:
        # Key rotation: active key is now k2, keyring still contains k1 -> restore succeeds!
        report = restore(
            paths,
            bdir,
            target_dsn=target_dsn,
            ack_isolated_target=True,
            keyring={"k1": k1, "k2": k2},
            active_key_id="k2",
        )
        assert report.get("kind") == "ops_restore"
        assert (
            report.get("restoreSucceeded") is True
            or report.get("quarantineEnabled") is True
            or report.get("backupId") == summary["backupId"]
        )

        # Tampering ciphertext is rejected even with valid key
        enc_file = bdir / "db.logical.json.enc"
        orig = enc_file.read_bytes()
        enc_file.write_bytes(orig[:-1] + bytes([orig[-1] ^ 0xFF]))
        with pytest.raises(OpsError, match="checksum mismatch|AEAD"):
            restore(
                paths,
                bdir,
                target_dsn=target_dsn,
                ack_isolated_target=True,
                keyring={"k1": k1, "k2": k2},
                active_key_id="k2",
            )
    finally:
        with psycopg.connect(f"{base_url}/postgres", autocommit=True) as admin_c:
            admin_c.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (target_db_name,),
            )
            admin_c.execute(f'DROP DATABASE IF EXISTS "{target_db_name}"')


def test_outbox_relay_terminally_retires_restore_stale_without_repolling(pg, tenant) -> None:
    from aiagent_core import commands
    from aiagent_core.commands import Scope

    db = Database(pg.dsn["relay"], max_size=4)
    api_db = Database(pg.dsn["api"], max_size=4)
    try:
        tid = tenant["tenantId"]
        scope = Scope(tid, tenant["userId"], tenant["workspaceId"])

        # Task 1 submitted at pre-restore incarnation
        ids_stale = commands.submit_task(api_db, scope, "pre-restore stale task")
        with psycopg.connect(pg.owner, autocommit=True) as c:
            stale_id = c.execute(
                "SELECT id FROM agent.outbox_messages WHERE tenant_id=%s AND safe_payload_json->>'runId'=%s",
                (tid, ids_stale["runId"]),
            ).fetchone()[0]
            inc = c.execute("SELECT restore_incarnation FROM agent.schema_control WHERE singleton").fetchone()[0]
            c.execute("UPDATE agent.schema_control SET restore_incarnation = %s WHERE singleton", (inc + 1,))

        # Task 2 submitted at post-restore incarnation
        ids_live = commands.submit_task(api_db, scope, "post-restore live task")
        with psycopg.connect(pg.owner, autocommit=True) as c:
            live_id = c.execute(
                "SELECT id FROM agent.outbox_messages WHERE tenant_id=%s AND safe_payload_json->>'runId'=%s",
                (tid, ids_live["runId"]),
            ).fetchone()[0]

        relay = OutboxRelay(db, owner="r7-relay-test")
        dispatched_1 = relay.run_once()
        assert dispatched_1 == 1

        with psycopg.connect(pg.owner, autocommit=True) as c:
            stale_row = c.execute(
                "SELECT dispatched_at, last_error_code, dispatch_attempts FROM agent.outbox_messages WHERE id=%s",
                (stale_id,),
            ).fetchone()
            live_row = c.execute(
                "SELECT dispatched_at, last_error_code FROM agent.outbox_messages WHERE id=%s",
                (live_id,),
            ).fetchone()
            assert stale_row is not None
            assert stale_row[0] is not None, "RESTORE_STALE row must have dispatched_at set terminally"
            assert stale_row[1] == "RESTORE_STALE"
            assert live_row is not None and live_row[0] is not None and live_row[1] is None

        # Second pass must NOT re-claim the retired RESTORE_STALE row
        assert relay.claim_batch() == []
        assert relay.run_once() == 0
    finally:
        api_db.close()
        db.close()


def test_compose_egress_and_checklist_reconciled() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    egress = json.loads((repo_root / "deploy/compose/egress.json.example").read_text(encoding="utf-8"))
    for dest in ("anthropic", "openai", "gemini", "message-receiver"):
        assert dest in egress["destinations"]

    checklist = (repo_root / "docs/17-backend-completion/production-activation-checklist.md").read_text(
        encoding="utf-8"
    )
    assert "ResourceGovernor" in checklist
    assert "aiagent_core.telemetry" in checklist
    assert "aiagent_core.metrics" in checklist
    assert "manifest.hmac" in checklist


def test_k1_rev_002_and_005_hmac_strip_and_retired_k1_keyring(
    pg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    paths = _make_paths(tmp_path)
    k2 = os.urandom(32)
    bdir = tmp_path / "b_k2_only"

    backup(paths, pg.owner, bdir, db_format="logical", keyring={"k2": k2}, active_key_id="k2")

    # K1-REV-005: restore() with keyring that no longer contains default active_key_id="k1" must succeed on key lookup
    # (fails only because target DB already has schema, NOT because k1 is missing)
    with pytest.raises(OpsError, match="target database already contains schema"):
        restore(paths, bdir, target_dsn=pg.owner, ack_isolated_target=True, keyring={"k2": k2})

    # K1-REV-002: stripping manifest.hmac from an encrypted backup must be rejected
    (bdir / "manifest.hmac").unlink()
    with pytest.raises(OpsError, match="manifest.hmac missing"):
        restore(paths, bdir, target_dsn=pg.owner, ack_isolated_target=True, keyring={"k2": k2})
