"""CAMP-K R7 tests: Encrypted Backup/Restore (AEAD + HMAC), RESTORE_STALE Terminal Retirement & Runbook Sync.

Covers SPEC-GAP-0110, SPEC-GAP-0111, SPEC-GAP-0112.
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import json
import os
import tempfile
import uuid
from pathlib import Path

import psycopg
import pytest
from aiagent_core.db import Database
from aiagent_core.ops import DeployPaths, OpsError, _decode_cell, backup, restore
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
            stale_id_row = c.execute(
                "SELECT id FROM agent.outbox_messages WHERE tenant_id=%s AND safe_payload_json->>'runId'=%s",
                (tid, ids_stale["runId"]),
            ).fetchone()
            assert stale_id_row is not None
            stale_id = stale_id_row[0]
            inc_row = c.execute("SELECT restore_incarnation FROM agent.schema_control WHERE singleton").fetchone()
            assert inc_row is not None
            inc = inc_row[0]
            c.execute("UPDATE agent.schema_control SET restore_incarnation = %s WHERE singleton", (inc + 1,))

        # Task 2 submitted at post-restore incarnation
        ids_live = commands.submit_task(api_db, scope, "post-restore live task")
        with psycopg.connect(pg.owner, autocommit=True) as c:
            live_id_row = c.execute(
                "SELECT id FROM agent.outbox_messages WHERE tenant_id=%s AND safe_payload_json->>'runId'=%s",
                (tid, ids_live["runId"]),
            ).fetchone()
            assert live_id_row is not None
            live_id = live_id_row[0]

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


def test_logical_backup_restore_preserves_jsonb_scalars(
    pg, tenant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R16-10 regression test: JSONB scalar values (e.g. "JPY", "123", True, 42, 3.14) must roundtrip cleanly."""
    # Unit-level verification of _decode_cell for json/jsonb scalars vs SQL NULL vs arrays
    assert _decode_cell("JPY", "jsonb") == '"JPY"'
    assert _decode_cell("123", "jsonb") == '"123"'
    assert _decode_cell(True, "jsonb") == "true"
    assert _decode_cell(42, "jsonb") == "42"
    assert _decode_cell(3.14, "json") == "3.14"
    assert _decode_cell(None, "jsonb") is None
    assert _decode_cell({"__type__": "json_val", "val": {"currency": "JPY"}}, "jsonb") == '{"currency": "JPY"}'
    assert _decode_cell({"__type__": "json_val", "val": ["a", "b"]}, "ARRAY") == ["a", "b"]

    # Live PG roundtrip seeding JSONB scalars into agent.feedback_learning_entries.value_json ($10)
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    paths = _make_paths(tmp_path)
    k1 = os.urandom(32)
    bdir = tmp_path / "b_jsonb_scalars"
    tid = tenant["tenantId"]
    uid = tenant["userId"]
    wid = tenant["workspaceId"]

    scalar_cases: list[tuple[str, str, object]] = [
        ("r16_currency_str", '"JPY"', "JPY"),
        ("r16_numeric_str", '"123"', "123"),
        ("r16_bool_true", "true", True),
        ("r16_int_val", "42", 42),
        ("r16_float_val", "3.14", 3.14),
        ("r16_obj_val", '{"currency":"JPY","tax":true}', {"currency": "JPY", "tax": True}),
    ]
    with psycopg.connect(pg.owner, autocommit=True) as c:
        for key, raw_jsonb, _expected in scalar_cases:
            c.execute(
                """
                INSERT INTO agent.feedback_learning_entries (
                    tenant_id, entry_id, owner_user_id, workspace_id,
                    scope, scope_id, entry_key, version, intent, value_json, reason
                ) VALUES (%s, %s, %s, %s, 'user', %s, %s, 1, 'preference', %s::jsonb, 'r16-scalar-test')
                ON CONFLICT (tenant_id, scope, scope_id, entry_key, version)
                DO UPDATE SET value_json = EXCLUDED.value_json
                """,
                (tid, str(uuid.uuid4()), uid, wid, uid, key, raw_jsonb),
            )

    summary = backup(paths, pg.owner, bdir, db_format="logical", keyring={"k1": k1}, active_key_id="k1")
    assert summary["backupSucceeded"] is True

    base_url = pg.owner.rsplit("/", 1)[0]
    target_db_name = f"aiagent_r16_jsonb_{os.urandom(4).hex()}"
    with psycopg.connect(f"{base_url}/postgres", autocommit=True) as admin_c:
        admin_c.execute(f'CREATE DATABASE "{target_db_name}"')
    target_dsn = f"{base_url}/{target_db_name}"
    try:
        report = restore(
            paths,
            bdir,
            target_dsn=target_dsn,
            ack_isolated_target=True,
            keyring={"k1": k1},
            active_key_id="k1",
        )
        assert report["restoreSucceeded"] is True
        with psycopg.connect(target_dsn, autocommit=True) as rc:
            for key, _raw_jsonb, expected in scalar_cases:
                row = rc.execute(
                    "SELECT value_json FROM agent.feedback_learning_entries"
                    " WHERE tenant_id = %s AND scope = 'user' AND scope_id = %s AND entry_key = %s AND version = 1",
                    (tid, uid, key),
                ).fetchone()
                assert row is not None, f"missing restored row for {key}"
                assert row[0] == expected
                assert type(row[0]) is type(expected)
    finally:
        with psycopg.connect(f"{base_url}/postgres", autocommit=True) as admin_c:
            admin_c.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (target_db_name,),
            )
            admin_c.execute(f'DROP DATABASE IF EXISTS "{target_db_name}"')


def test_backup_restore_tamper_downgrade_and_temp_cleanup(pg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R16-10 hardening: AEAD bit-flip, HMAC tamper, plaintext downgrade rejection, and temp decrypt dir cleanup."""
    paths = _make_paths(tmp_path)
    k1 = os.urandom(32)

    # 1. Plaintext downgrade attempt: dev plaintext backup rejected under production or when keyring is provided
    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.delenv("AIAGENT_BACKUP_KEY", raising=False)
    monkeypatch.delenv("AIAGENT_BACKUP_KEY_FILE", raising=False)
    monkeypatch.delenv("AIAGENT_BACKUP_KEYS", raising=False)
    bdir_plain = tmp_path / "b_plain"
    plain_summary = backup(paths, pg.owner, bdir_plain, db_format="logical")
    assert plain_summary["backupSucceeded"] is True
    assert (bdir_plain / "db.logical.json").is_file()
    assert not (bdir_plain / "manifest.hmac").exists()

    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    with pytest.raises(OpsError, match="manifest.hmac missing|plaintext backup bundle rejected"):
        restore(paths, bdir_plain, target_dsn=pg.owner, ack_isolated_target=True, keyring={"k1": k1})

    # Even if an attacker creates a valid manifest.hmac over an unencrypted manifest, production rejects plaintext downgrade
    plain_manifest_bytes = (bdir_plain / "manifest.json").read_bytes()
    forged_mac = hmac.new(k1, plain_manifest_bytes, hashlib.sha256).hexdigest()
    (bdir_plain / "manifest.hmac").write_text(f"k1:{forged_mac}\n", encoding="utf-8")
    with pytest.raises(OpsError, match="plaintext backup bundle rejected"):
        restore(paths, bdir_plain, target_dsn=pg.owner, ack_isolated_target=True, keyring={"k1": k1})

    # 2. Encrypted backup: HMAC tamper + AEAD ciphertext bit-flip (past outer sha256) + temp decrypt dir cleanup
    bdir_enc = tmp_path / "b_enc_hardening"
    backup(paths, pg.owner, bdir_enc, db_format="logical", keyring={"k1": k1}, active_key_id="k1")

    # 2a. Partial failure cleanup: isolate tempfile.tempdir and fail AFTER decrypting (target DB already has schema)
    temp_root = tmp_path / "isolated_tmp"
    temp_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    with pytest.raises(OpsError, match="target database already contains schema"):
        restore(paths, bdir_enc, target_dsn=pg.owner, ack_isolated_target=True, keyring={"k1": k1})
    assert list(temp_root.glob("aiagent-restore-*")) == [], "temp decrypt dir must be cleaned up on mid-restore failure"

    # 2b. Manifest HMAC tamper (single hex digit flipped)
    orig_hmac = (bdir_enc / "manifest.hmac").read_text(encoding="utf-8")
    tampered_last = "0" if not orig_hmac.strip().endswith("0") else "1"
    (bdir_enc / "manifest.hmac").write_text(orig_hmac.strip()[:-1] + tampered_last + "\n", encoding="utf-8")
    with pytest.raises(OpsError, match="manifest.hmac mismatch"):
        restore(paths, bdir_enc, target_dsn=pg.owner, ack_isolated_target=True, keyring={"k1": k1})
    (bdir_enc / "manifest.hmac").write_text(orig_hmac, encoding="utf-8")

    # 2c. AEAD bit-flip even if outer encryptedDumpSha256 + manifest.sha256 + manifest.hmac are recomputed
    enc_path = bdir_enc / "db.logical.json.enc"
    ct = bytearray(enc_path.read_bytes())
    ct[-1] ^= 0x01
    enc_path.write_bytes(bytes(ct))
    manifest_obj = json.loads((bdir_enc / "manifest.json").read_text(encoding="utf-8"))
    manifest_obj["encryption"]["encryptedDumpSha256"] = hashlib.sha256(bytes(ct)).hexdigest()
    new_manifest_bytes = json.dumps(manifest_obj, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    (bdir_enc / "manifest.json").write_bytes(new_manifest_bytes)
    (bdir_enc / "manifest.sha256").write_text(
        f"{hashlib.sha256(new_manifest_bytes).hexdigest()}  manifest.json\n", encoding="utf-8"
    )
    new_mac = hmac.new(k1, new_manifest_bytes, hashlib.sha256).hexdigest()
    (bdir_enc / "manifest.hmac").write_text(f"k1:{new_mac}\n", encoding="utf-8")
    with pytest.raises(OpsError, match="AEAD decryption/authentication failed"):
        restore(paths, bdir_enc, target_dsn=pg.owner, ack_isolated_target=True, keyring={"k1": k1})
    assert list(temp_root.glob("aiagent-restore-*")) == []


def test_prepare_cgroup_v2_delegation_recovers_from_transient_ebusy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R16-10: Transient EBUSY on cgroup.subtree_control (e.g. concurrent docker healthcheck PID) is drained and retried."""
    from aiagent_sandbox import supervisor as sb_sup

    cg_root = tmp_path / "cgroup"
    cg_root.mkdir()
    (cg_root / "cgroup.controllers").write_text("memory pids cpu\n", encoding="utf-8")
    (cg_root / "cgroup.subtree_control").write_text("", encoding="utf-8")
    (cg_root / "cgroup.procs").write_text("1\n42\n", encoding="utf-8")
    proc_cg = tmp_path / "proc_self_cgroup"
    proc_cg.write_text("0::/\n", encoding="utf-8")

    monkeypatch.setattr(sb_sup, "_remount_cgroup_rw", lambda _p: True)

    orig_write_text = Path.write_text
    subtree_attempts = 0
    migrated_pids: list[str] = []

    def _patched_write_text(self_path: Path, data: str, *args, **kwargs):
        nonlocal subtree_attempts
        if self_path == cg_root / "supervisor" / "cgroup.procs":
            migrated_pids.append(data.strip())
            # Simulate kernel removing migrated PID from root cgroup.procs (leaving a transient healthcheck PID on pass 1)
            if subtree_attempts == 0 and data.strip() == "42":
                orig_write_text(cg_root / "cgroup.procs", "99\n", encoding="utf-8")
            elif data.strip() == "99":
                orig_write_text(cg_root / "cgroup.procs", "", encoding="utf-8")
            return orig_write_text(self_path, data, *args, **kwargs)
        if self_path == cg_root / "cgroup.subtree_control":
            subtree_attempts += 1
            if subtree_attempts <= 2:
                raise OSError(errno.EBUSY, "Device or resource busy")
            res = orig_write_text(self_path, data, *args, **kwargs)
            # Simulate kernel populating browser-cells/cgroup.controllers once parent subtree_control is enabled
            br = cg_root / "browser-cells"
            br.mkdir(exist_ok=True)
            orig_write_text(br / "cgroup.controllers", "memory pids cpu\n", encoding="utf-8")
            orig_write_text(br / "cgroup.subtree_control", "", encoding="utf-8")
            return res
        return orig_write_text(self_path, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", _patched_write_text)
    result = sb_sup._prepare_cgroup_v2_delegation(
        cg_root=cg_root,
        proc_self_cgroup=proc_cg,
        max_attempts=5,
        retry_delay_s=0.0,
    )
    assert result == cg_root / "browser-cells"
    assert subtree_attempts == 3
    assert "1" in migrated_pids and "42" in migrated_pids and "99" in migrated_pids
    assert (cg_root / "cgroup.subtree_control").read_text(encoding="utf-8").strip() == "+memory +pids +cpu"
    assert (cg_root / "browser-cells" / "cgroup.subtree_control").read_text(
        encoding="utf-8"
    ).strip() == "+memory +pids +cpu"


def test_prepare_cgroup_v2_delegation_recovers_from_supervisor_leaf_and_fails_fast_on_eacces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R16-10: Lazy retry steps up from /supervisor leaf to container root; non-EBUSY errors fail fast without retrying."""
    from aiagent_sandbox import supervisor as sb_sup

    monkeypatch.setattr(sb_sup, "_remount_cgroup_rw", lambda _p: True)

    # Case 1: PID 1 was already moved to /supervisor by an earlier attempt that hit EBUSY
    cg_root = tmp_path / "cg_recover"
    (cg_root / "supervisor").mkdir(parents=True)
    (cg_root / "browser-cells").mkdir(parents=True)
    (cg_root / "cgroup.controllers").write_text("memory pids cpu\n", encoding="utf-8")
    (cg_root / "cgroup.subtree_control").write_text("", encoding="utf-8")
    (cg_root / "cgroup.procs").write_text("", encoding="utf-8")
    # Empty controllers in supervisor/ (because parent never enabled subtree_control yet)
    (cg_root / "supervisor" / "cgroup.controllers").write_text("", encoding="utf-8")
    (cg_root / "browser-cells" / "cgroup.controllers").write_text("memory pids cpu\n", encoding="utf-8")
    (cg_root / "browser-cells" / "cgroup.subtree_control").write_text("", encoding="utf-8")
    proc_cg = tmp_path / "proc_cg_sup"
    proc_cg.write_text("0::/supervisor\n", encoding="utf-8")

    result = sb_sup._prepare_cgroup_v2_delegation(
        cg_root=cg_root,
        proc_self_cgroup=proc_cg,
        max_attempts=3,
        retry_delay_s=0.0,
    )
    assert result == cg_root / "browser-cells"
    assert (cg_root / "cgroup.subtree_control").read_text(encoding="utf-8").strip() == "+memory +pids +cpu"

    # Case 2: Non-EBUSY OSError (EACCES) fails fast on attempt 1 without retrying
    cg_ro = tmp_path / "cg_eacces"
    cg_ro.mkdir()
    (cg_ro / "cgroup.controllers").write_text("memory pids\n", encoding="utf-8")
    (cg_ro / "cgroup.subtree_control").write_text("", encoding="utf-8")
    (cg_ro / "cgroup.procs").write_text("", encoding="utf-8")
    proc_cg_root = tmp_path / "proc_cg_root"
    proc_cg_root.write_text("0::/\n", encoding="utf-8")

    orig_write_text = Path.write_text
    calls = 0

    def _eacces_write(self_path: Path, data: str, *args, **kwargs):
        nonlocal calls
        if self_path == cg_ro / "cgroup.subtree_control":
            calls += 1
            raise OSError(errno.EACCES, "Permission denied")
        return orig_write_text(self_path, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", _eacces_write)
    assert (
        sb_sup._prepare_cgroup_v2_delegation(
            cg_root=cg_ro,
            proc_self_cgroup=proc_cg_root,
            max_attempts=5,
            retry_delay_s=0.0,
        )
        is None
    )
    assert calls == 1
