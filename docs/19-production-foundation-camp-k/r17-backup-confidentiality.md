# CAMP-K / R17-01: Backup Confidentiality & Bounded-Memory Streaming AES-256-GCM

- **Branch**: `integration/production-foundation-k1`
- **Assigned Scope**:
  - `backend/packages/core/src/aiagent_core/ops.py`
  - `backend/tests/test_r7_backup_restore_outbox.py`
  - `docs/19-production-foundation-camp-k/r17-backup-confidentiality.md`
- **Schema Impact**: None (`APP_SCHEMA_VERSION = 70`, 0 migrations).

## 1. Pre-Flight Key Validation (Zero Plaintext Before Validation)

`ops.backup()` now resolves and validates the active backup encryption key via `_load_backup_keyring()` **before** creating `backup_dir`, opening a PostgreSQL connection, invoking `pg_dump` or `_logical_dump_db()`, or copying/staging any artifact.

- Supported key sources (in precedence order): explicit `keyring` / `encryption_key`, `AIAGENT_BACKUP_KEYS` (JSON keyring), `AIAGENT_BACKUP_ENCRYPTION_KEY` / `AIAGENT_BACKUP_ENCRYPTION_KEY_FILE`, and `AIAGENT_BACKUP_KEY` / `AIAGENT_BACKUP_KEY_FILE`.
- Malformed JSON keyrings, invalid hex keys, wrong-length keys (`!= 32` bytes), missing/empty `*_KEY_FILE` paths, or missing keys under `AIAGENT_PROFILE=production` fail closed immediately with `OpsError` and **zero files or directories written**.
- When `reuse_backup_dir` is supplied, its `manifest.json`, `manifest.sha256`, `manifest.hmac`, and encryption metadata are also verified at pre-flight before `backup_dir` is created.

## 2. Bounded-Memory Streaming AES-256-GCM (`64 KiB` Chunks)

All full-file `Path.read_bytes()` calls on DB dumps and artifacts were removed from `ops.backup()` and `ops.restore()` and replaced with streaming NIST SP 800-38D AES-256-GCM (`_BACKUP_STREAM_CHUNK_BYTES = 65536`) using `cryptography.hazmat.primitives.ciphers.Cipher(algorithms.AES(key), modes.GCM(nonce))`:

- **Wire format**: `nonce (12 bytes) || ciphertext (N bytes) || gcm_tag (16 bytes)` — 100% byte-for-byte compatible with `AESGCM(key).encrypt(nonce, plaintext, aad)`.
- **Single-pass streaming encryption (`_backup_aead_encrypt_file`)**: Generates a fresh CSPRNG 96-bit nonce per file, binds AAD, streams plaintext in 64 KiB chunks, computes both plaintext `sha256` and ciphertext `encryptedSha256` incrementally, and writes the 16-byte GCM tag. Partial ciphertext outputs are unlinked on any exception.
- **Verify-before-release streaming decryption (`_backup_aead_decrypt_file`)**: Verifies minimum envelope size (`>= 28` bytes), streaming `encryptedSha256`, and 12-byte nonce match against `manifest.json`; streams ciphertext in 64 KiB chunks into a private `0o600` temp file inside a `0o700` temp directory (`aiagent-restore-*`); and calls `decryptor.finalize()` to authenticate the 16-byte GCM tag and verifies plaintext `sha256` **before** releasing plaintext to `pg_restore`, `_logical_restore_db()`, or `artifact_restore_dir`.
- **Zero-leftover temp file guarantee**: Both `ops.backup()` (staging plaintext DB dumps in a `0o700` `aiagent-backup-stage-*` temp directory outside `backup_dir`) and `ops.restore()` (decrypting into a `0o700` `aiagent-restore-*` temp directory) unconditionally clean up temporary directories in `try / finally` blocks on success, AEAD failure, or mid-stream `OSError`. Plaintext DB dumps never touch `backup_dir` in encrypted mode.

## 3. At-Rest Artifact Encryption & Pre-Encrypted Reuse Verification

- **All artifacts encrypted at rest**: When encryption is active, every file under `artifact_dirs` is stream-encrypted to `artifacts/<label>/<relativePath>.enc` with a unique per-artifact 96-bit nonce and bound AAD (`aiagent-backup-artifact-v1:<backup_id>:<label>/<relativePath>:<key_id>`). Each entry in the HMAC-SHA256-signed `manifest.json` records `sha256`, `encryptedSha256`, `nonce`, `keyId`, `cipher: "AES-256-GCM"`, and `aad`.
- **Fail-closed restore verification**: Under `AIAGENT_PROFILE=production`, or whenever a keyring or encrypted manifest is present, `ops.restore()` rejects any plaintext backup bundle (`manifest.encryption` missing), missing/tampered `manifest.hmac`, path traversal in manifest paths, or any artifact missing `cipher == "AES-256-GCM"` and valid AEAD authentication (verifying all encrypted artifacts even when `artifact_restore_dir=None`).
- **Pre-encrypted artifact reuse (`reuse_backup_dir`)**: Before reusing an already-encrypted `.enc` artifact from a prior backup, `_verify_reusable_encrypted_artifact()` verifies:
  1. Prior bundle `manifest.sha256` and `manifest.hmac` against the active keyring.
  2. Confidentiality envelope (`cipher == "AES-256-GCM"`, valid 12-byte `nonce`, `keyId` in keyring, exact ciphertext size `plaintext_bytes + 28` — rejecting raw plaintext or truncated files).
  3. Full streaming integrity (`encryptedSha256`, leading 12-byte nonce match, 16-byte GCM tag via `decryptor.finalize()`, and decrypted plaintext `sha256` without writing plaintext to disk).
  Any mismatch fails closed with `OpsError`.

## 4. Measured Bounded-Memory Results (16 MiB Payload)

Measured on Linux x86_64 with Python 3.13 (`tracemalloc` peak + `/proc/self/status` `VmRSS` delta) using a 16 MiB (`16,777,216` bytes) synthetic dump and 16 MiB synthetic artifact on live PostgreSQL:

| Operation (16 MiB Payload) | `tracemalloc` Peak | % of Payload Size | `VmRSS` Delta |
| --- | ---: | ---: | ---: |
| `_backup_aead_encrypt_file` (16 MiB dump, warm) | 211,834 B (206.9 KiB) | 1.26% | +1,804 KiB |
| `_backup_aead_decrypt_file` (16 MiB dump, warm) | 213,008 B (208.0 KiB) | 1.27% | +308 KiB |
| Full `ops.backup()` (live PG + 16 MiB artifact) | 668,982 B (653.3 KiB) | 3.99% | +2,632 KiB (52,432 -> 55,064 KiB) |
| Full `ops.restore()` (live PG + 16 MiB artifact) | 709,212 B (692.6 KiB) | 4.23% | +920 KiB (55,064 -> 55,984 KiB) |

Compared to the prior `read_bytes()` + in-memory `AESGCM` implementation (which allocated >= 2x–3x payload size, i.e., 32–48 MiB for a 16 MiB file), streaming AES-256-GCM bounds peak Python memory to ~207 KiB for crypto operations and < 700 KiB end-to-end.

## 5. Verification Commands

- `(cd backend && /tmp/aiagent-venv/bin/ruff check packages/core/src/aiagent_core/ops.py tests/test_r7_backup_restore_outbox.py && /tmp/aiagent-venv/bin/ruff format --check packages/core/src/aiagent_core/ops.py tests/test_r7_backup_restore_outbox.py)`
- `AIAGENT_TEST_PG_URL="postgresql://postgres@127.0.0.1:55432/aiagent_test" /tmp/aiagent-venv/bin/pytest -q backend/tests/test_r7_backup_restore_outbox.py`
