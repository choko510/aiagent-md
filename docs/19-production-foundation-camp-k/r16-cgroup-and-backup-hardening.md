# CAMP-K / R16-10: Cgroup v2 Delegation Race & Encrypted Backup/Restore Hardening

- **Branch**: `integration/production-foundation-k1`
- **Assigned Scope**:
  - `backend/packages/core/src/aiagent_core/ops.py`
  - `backend/packages/sandbox/src/aiagent_sandbox/supervisor.py`
  - `backend/tests/test_r7_backup_restore_outbox.py`
  - `docs/19-production-foundation-camp-k/r16-cgroup-and-backup-hardening.md`
- **Schema Impact**: None (`APP_SCHEMA_VERSION` unchanged).

## 1. PR #179 CI Failure: `test_encrypted_backup_aead_hmac_tamper_detection_and_key_rotation`

### Symptom
In PR #179 CI, `backend/tests/test_r7_backup_restore_outbox.py::test_encrypted_backup_aead_hmac_tamper_detection_and_key_rotation` failed during `_logical_restore_db()` with:

```text
psycopg.errors.InvalidTextRepresentation: invalid input syntax for type json
DETAIL:  Token "JPY" is invalid.
CONTEXT:  JSON data, line 1: JPY
unnamed portal parameter $10 = '...'
```

### Root Cause
1. In the full CI test run, earlier tests (`test_r1_product_e2e_pg.py`, `test_r2_actual_integration_pg.py`) seeded rows into the session PostgreSQL database, including `agent.feedback_learning_entries` where column `$10` (`value_json jsonb`) holds a **JSON scalar string** (`"JPY"`).
2. During `_logical_dump_db()` (`ops.py`), `psycopg` deserializes PostgreSQL `json`/`jsonb` columns into native Python objects: JSON objects/arrays become `dict`/`list`, while JSON scalars become `str`, `int`, `float`, or `bool`.
3. `_encode_cell()` wrapped `dict`/`list` values in `{"__type__": "json_val", "val": ...}`, but emitted `str`/`int`/`float`/`bool` as raw JSON primitives.
4. During `_logical_restore_db()`, `_decode_cell(value, data_type)` only called `json.dumps(...)` for `{"__type__": "json_val"}` and raw `dict`/`list`. For scalars (`"JPY"`, `"123"`, `True`, `42`, `3.14`) in columns with `data_type in ("json", "jsonb")`, it returned the raw Python value directly.
5. Passing raw Python `str` `"JPY"` to a PostgreSQL `jsonb` parameter caused PostgreSQL to parse `JPY` as JSON text and fail with `InvalidTextRepresentation` (and would also silently coerce numeric/boolean strings like `"123"` into JSON numbers, or fail type-checking on raw booleans/numbers).

### Fix (`ops.py`)
In `_decode_cell(value, data_type)`:
- After handling tagged wrappers (`bytes_b64`, `datetime_iso`, `json_val`) and `ARRAY` lists, serialize any non-`None` scalar value destined for `data_type in ("json", "jsonb")` via `json.dumps(value, ensure_ascii=False)`.
- SQL `NULL` (`value is None`) remains `None`; JSON objects/arrays wrapped as `json_val` are decoded once without double-encoding.

### Backup/Restore Hardening Verification (`test_r7_backup_restore_outbox.py`)
Added and verified automated tests covering:
- **JSONB scalar roundtrip** (`"JPY"`, `"123"`, `True`, `42`, `3.14`, nested objects) via live PostgreSQL logical `backup()` -> `restore()` into an isolated target database.
- **Tamper detection**: ciphertext bit-flip caught by outer `encryptedDumpSha256` AND by AES-256-GCM AEAD tag/AAD verification even when outer hashes and HMAC are recomputed; `manifest.hmac` single-character tamper and `manifest.hmac` stripping both rejected.
- **Plaintext downgrade rejection**: unencrypted development backups (with or without a forged `manifest.hmac`) are rejected under `AIAGENT_PROFILE=production` or whenever a backup keyring is configured.
- **Partial failure cleanup**: temporary `aiagent-restore-*` decryption directory is always removed via `finally:` on mid-restore errors (verified with an isolated `tempfile.tempdir`).
- **Key rotation & retired key decryption**: restoring a `k1`-encrypted backup with `active_key_id="k2"` and restoring a `k2`-encrypted backup after `k1` is retired from the keyring.

## 2. Production Compose E2E Step 14: Cgroup v2 Delegation `EBUSY` Root-Cause Analysis

### Symptom
- **PR #179 run `48918102035` (`35b457f9`)** failed at step 14 (`browser_execution_and_cgroup_v2`) with:
  1. At `cell` startup: `WARNING aiagent.sandbox cgroup v2 delegation setup failed at /sys/fs/cgroup: [Errno 16] Device or resource busy`
  2. At browser cell launch: `RpcError: GRANT_BROWSER_CGROUP_REQUIRED` caused by `[Errno 13] Permission denied: '/sys/fs/cgroup/supervisor/.../memory.max'`
- **PR #179 run `48921148113` (`1979da28`)** passed step 14 without code changes to `supervisor.py`.

### Root Cause
1. **Linux cgroup v2 "No Internal Processes" rule (`EBUSY`)**: In a `cgroup: private` Docker container (`deploy/compose/compose.yaml`), `/sys/fs/cgroup` is the container's cgroup v2 root. The Linux kernel rejects writes enabling controllers (`+memory +pids +cpu`) in `/sys/fs/cgroup/cgroup.subtree_control` with `EBUSY` (`errno 16`) if **any** process resides in `/sys/fs/cgroup/cgroup.procs`.
2. **TOCTOU race with concurrent container processes (Docker healthcheck / `runc exec`)**:
   - `deploy/compose/compose.yaml` configures a Docker `healthcheck` on `cell` (`test: ["CMD", "python", "-c", ...]`, `interval: 15s`, `start_period: 10s`). `start_period` only ignores failed probe results during startup; Docker still executes healthcheck probes immediately via `runc exec`, which places the transient healthcheck PID into the container's **root** cgroup (`/sys/fs/cgroup/cgroup.procs`) — not into `/sys/fs/cgroup/supervisor`.
   - Previously, `_prepare_cgroup_v2_delegation()` performed a **single-pass** read of `base/cgroup.procs`, migrated those PIDs into `base/supervisor/cgroup.procs`, and immediately wrote `base/cgroup.subtree_control` with **no drain verification and no retry on `EBUSY`**.
   - If a transient healthcheck (`runc exec`) or forked child PID entered `/sys/fs/cgroup/cgroup.procs` between the single read and the `cgroup.subtree_control` write (or was still present during the write), the kernel returned `EBUSY`.
3. **Permanent failure cascade (why `[Errno 13]` referenced `/sys/fs/cgroup/supervisor/.../memory.max`)**:
   - PID 1 (the supervisor) had **already** been moved into `/sys/fs/cgroup/supervisor` before the `EBUSY` occurred.
   - `_prepare_cgroup_v2_delegation()` returned `None`, leaving `Supervisor.cgroup_root = None` permanently for the lifetime of the container.
   - Later, when step 14 invoked `_BrowserCgroup.create(cgroup_root=None)`, it read `/proc/self/cgroup` (`0::/supervisor`), resolved `base = /sys/fs/cgroup/supervisor`, created a child directory inside `supervisor/`, and attempted to write `memory.max` — which failed because `memory` had never been enabled in `/sys/fs/cgroup/cgroup.subtree_control`.

### Fix (`supervisor.py`)
1. **Multi-pass PID drain + bounded `EBUSY` retry in `_prepare_cgroup_v2_delegation()`**:
   - Re-reads and drains all PIDs from `base/cgroup.procs` into `base/supervisor/cgroup.procs` (up to 3 immediate drain passes per attempt).
   - Retries `base/cgroup.subtree_control` up to `max_attempts=10` (with `retry_delay_s=0.05`s backoff) specifically when `exc.errno == errno.EBUSY`, while failing fast on non-`EBUSY` errors (e.g., `EACCES`, `EPERM`, `EROFS`).
2. **Supervisor-leaf parent recovery**:
   - If `/proc/self/cgroup` already points to `.../supervisor` (from an earlier partial migration before an `EBUSY`), `_prepare_cgroup_v2_delegation()` resolves `base` back to `base.parent` so controller delegation targets the container cgroup root instead of the un-delegated `supervisor/` leaf.
3. **Lazy recovery in `Supervisor.debug_preview()`**:
   - If `self.cgroup_root is None and self.require_browser_cgroup`, lazily re-runs `_prepare_cgroup_v2_delegation()` before creating the browser cgroup so a transient startup-window `EBUSY` cannot permanently disable browser cgroup enforcement.
