# CAMP-K Phase K1 Backup/Restore, Outbox Retirement & Runbook Verification (`SPEC-GAP-0110/0111/0112`)

- **Modules & Docs**:
  - `backend/packages/core/src/aiagent_core/ops.py`
  - `backend/packages/core/src/aiagent_core/relay.py`
  - `deploy/compose/egress.json.example`
  - `docs/17-backend-completion/production-activation-checklist.md`
- **Commit**: `7e98775d73d76c0da17fdb7502df880a27086c04` (`feat(ops): add AES-256-GCM/HMAC backup-restore, RESTORE_STALE terminal retirement, and runbook sync`)
- **Schema Impact**: Zero DB migrations (`APP_SCHEMA_VERSION` remains `70`).

## 1. Authenticated Encrypted Backup & Restore (`SPEC-GAP-0110`)

- **Keyring resolution (`_load_backup_keyring`, `ops.py:3654-3690`)**:
  - Supports explicit `keyring: dict[str, bytes]` + `active_key_id`, single 32-byte `encryption_key`, JSON `AIAGENT_BACKUP_KEYS` (`{"active": "<kid>", "keys": {"<kid>": "<64-hex>"}}`), or single-key `AIAGENT_BACKUP_KEY` / `AIAGENT_BACKUP_KEY_FILE`.
- **Production fail-closed backup (`ops.py:3806-3808`)**:
  - Under `AIAGENT_PROFILE=production`, `backup()` deletes the staging dump and raises `OpsError` if no backup encryption key is configured.
- **AEAD encryption & manifest authentication (`ops.py:3693-3857`)**:
  - Encrypts the DB dump with **AES-256-GCM** (`cryptography.hazmat.primitives.ciphers.aead.AESGCM`, random 12-byte nonce prepended to ciphertext + tag) bound to AAD `aiagent-backup-v1:<backup_id>:<dump_name>:<key_id>`.
  - Deletes the plaintext dump from the backup directory (`dump_path.unlink()`), emits `manifest.json` (`schemaVersion: 2`, `encryption: {algorithm, keyId, encryptedDumpFile, encryptedDumpSha256}`), writes `manifest.sha256`, and signs `manifest.json` bytes with **HMAC-SHA256** into `manifest.hmac` (`<key_id>:<hex_mac>`).
- **Restore verification & key rotation (`ops.py:3880-4027`)**:
  - Verifies `manifest.sha256`, `manifest.hmac` (when present), `encryptedDumpSha256`, AES-256-GCM AAD decryption, and post-decryption `dbDumpSha256`.
  - Multi-key `keyring` allows restoring older backups signed/encrypted under a prior key ID (`k1`) after rotating `active_key_id` to `k2`.
- **Independent Review Remediation Items**:
  - **P1-2 (`ops.py:3905-3948`)**: `restore()` must **require** `manifest.hmac` (and refuse unencrypted bundles) in `production`, when `manifest["encryption"]` is present, or when a backup key/keyring is configured, to prevent HMAC-stripping / plaintext-downgrade attacks.
  - **P2-2 (`ops.py:3936-4024`)**: Wrap `_temp_decrypt_dir` usage in `try ... finally: _temp_decrypt_dir.cleanup()` so decrypted SQL dumps are never left in `/tmp` on error.
  - **P2-3 (`ops.py:3660-3665`, `ops.py:3905-3907`)**: Do not require default `active_key_id="k1"` to exist in `keyring` during `restore()` (breaks restore after `k1` is retired), and validate 32-byte key lengths in explicit `keyring` dicts.

## 2. Transactional Outbox `RESTORE_STALE` Terminal Retirement (`SPEC-GAP-0112`)

- **Mechanism (`relay.py:68-105`)**:
  - `OutboxRelay.mark(m, error="RESTORE_STALE", terminal=True)` executes:
    `UPDATE agent.outbox_messages SET dispatched_at=now(), relay_lease_until=NULL, last_error_code='RESTORE_STALE' WHERE ... AND dispatched_at IS NULL`.
  - Because `claim_batch()` filters `WHERE dispatched_at IS NULL`, pre-restore rows whose `restore_incarnation != agent.schema_control.restore_incarnation` are **permanently retired** on first encounter, preserved for audit with `last_error_code='RESTORE_STALE'`, never published, and never re-polled — without requiring any DB schema migration.
  - Emits `record_outbox_event("restore_stale")` (and `"dispatched"` / `"failed"` on normal delivery) and restores W3C trace context via `with_restored_trace_context(m.payload, "outbox.publish", kind="PRODUCER", ...)`.

## 3. Egress Example & Production Runbook Sync (`SPEC-GAP-0111`)

- `deploy/compose/egress.json.example`: Added `openai` (`api.openai.com:443`) and `gemini` (`generativelanguage.googleapis.com:443`) model gateway destinations alongside `anthropic`.
- `docs/17-backend-completion/production-activation-checklist.md`: Updated Section 4 to reference `aiagent_core.capability_gate.capability_matrix(profile="production")`, `aiagent_core.fault_injection.validate_fault_injection_config()`, current `APP_SCHEMA_VERSION = 70`, AES-256-GCM + `manifest.hmac` backup/restore, `OutboxRelay` terminal `RESTORE_STALE` retirement, `ResourceGovernor`, `aiagent_core.telemetry`, and `aiagent_core.metrics`.

## 4. Verification Results

Executed against live PostgreSQL (`AIAGENT_TEST_PG_URL=postgresql://postgres:postgres@127.0.0.1:55432/aiagent_test`):
- `backend/tests/test_r7_backup_restore_outbox.py`: **4/4 passed** (`test_backup_production_refuses_plaintext_without_key`, `test_encrypted_backup_aead_hmac_tamper_detection_and_key_rotation`, `test_outbox_relay_terminally_retires_restore_stale_without_repolling`, `test_compose_egress_and_checklist_reconciled`).
- `backend/tests/test_deployment_ops.py`: **passed** (zero regressions).
