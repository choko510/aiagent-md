# Camp K2 — R17-03 Restore-Safe Erasure & R17-04 Durable Erasure/Retention Hardening

## Scope & Owned Files

- `backend/packages/core/src/aiagent_core/privacy.py`
- `backend/packages/api/src/aiagent_api/privacy_routes.py`
- `backend/packages/core/src/aiagent_core/ops.py` (strictly additive post-restore tombstone reconciliation hook; all R17-01 streaming AES-256-GCM logic untouched)
- `backend/tests/test_k2_privacy_lifecycle.py`
- `docs/19-production-foundation-camp-k/r17-restore-safe-erasure.md`

---

## R17-03: Restore-Safe Erasure

### 1. Independent External Erasure Tombstone Ledger (`ErasureTombstoneLog`)

Erasure tombstones are no longer stored solely inside the PostgreSQL database being backed up and restored. When `PrivacyService.confirm_erasure()` or `PrivacyService.resume_erasure_job()` completes erasure, an authenticated NDJSON entry is appended (under `fcntl.flock` + in-process `threading.RLock`, durable `fsync`) to an external tombstone ledger before DB commit:

- **Path configuration**: explicit `tombstone_log_path` argument or `AIAGENT_ERASURE_TOMBSTONE_LOG` environment variable.
- **HMAC-SHA256 authentication**: computed over canonical JSON (`sort_keys=True, separators=(",", ":")`) using `tombstone_hmac_key`, `AIAGENT_ERASURE_TOMBSTONE_HMAC_KEY` / `AIAGENT_ERASURE_TOMBSTONE_HMAC_KEY_FILE`, or the backup keyring HMAC key (`AIAGENT_BACKUP_KEYRING` / `AIAGENT_BACKUP_ENCRYPTION_KEY`). Production profiles fail closed (`ERASURE_TOMBSTONE_KEY_MISSING`) if no key is available.
- **Entry schema**: `tombstoneId`, `tenantId`, `subjectType`, `subjectId`, `jobId`, `receiptSha256`, `erasedAt`, `stores`, and `hmac`.
- **Verification (`read_verified`)**: enforces fail-closed validation on missing log (when `require_exists=True`), malformed JSON, missing/invalid fields, and HMAC mismatch (`ERASURE_TOMBSTONE_INTEGRITY_ERROR`).

### 2. Post-Restore Reconciliation Before Service Resume (`reapply_erasure_tombstones` + `ops.restore()`)

`reapply_erasure_tombstones(db, *, tombstone_log_path=None, hmac_key=None, blob_root=None, require_log=False, now=None) -> dict[str, Any]` is implemented in `aiagent_core.privacy` and hooked into `aiagent_core.ops.restore()`:

- **Pre-flight verification**: `ops.restore()` verifies the external tombstone ledger **before** mutating the target database (fail-closed `OpsError` if `require_tombstone_log=True` and log is missing, or if HMAC/JSON is tampered).
- **Post-restore reconciliation**: after `pg_restore` / `psql` and artifact restoration, and **before** `ops.restore()` completes and returns the restore report, `ops.restore()` invokes `reapply_erasure_tombstones(...)` against the restored database and all restored artifact/blob directories (`blob_root`, `restore_artifact_dirs`, `artifact_restore_dir` and its subdirectories).
- **Pre-backup & post-backup coverage**:
  - Re-applies deletion across all erasable DB tables (`ui_messages`, `ui_notes`, `ui_threads`, `ui_workspaces`, `runs`, `tasks`, `approvals`, `artifacts`, `context_artifacts`, `memory_records`, `memory_semantic_vectors`, `memory_index_cursors`, `memory_index_jobs`, `sessions`, `api_tokens`, `privacy_dsar_exports`, etc.) and restored Blob files.
  - Verifies zero residual rows across all erasable DB stores after deletion (fail-closed if any residual data remains).
  - For post-backup tombstones whose parent `privacy_jobs` row did not yet exist in the backup snapshot, upserts a synthetic completed `agent.privacy_jobs` row (`id = jobId`) before inserting into `agent.privacy_erasure_tombstones` so the `job_id` foreign key is satisfied.
- **Legal Hold & Audit Preservation**:
  - Skips subjects covered by an active Legal Hold (`skippedLegalHold`) while preserving the hold intact.
  - Never deletes legally required `agent.audit_records`.

### 3. Live PG15 E2E Proof

`test_r17_03_restore_safe_erasure_e2e_backup_before_erasure_and_fail_closed` executes the full lifecycle on live PostgreSQL 15:

1. Seeds user data across DB (`ui_messages`, `ui_notes`), Blob file, Memory (`memory_records`), Semantic Embedding (`memory_semantic_vectors`, `memory_index_cursors`, `memory_index_jobs`), an unrelated active Legal Hold, and `agent.audit_records`.
2. Takes encrypted **Backup A** via `ops.backup(...)`.
3. Executes full erasure via `PrivacyService.preview_erasure()` + `confirm_erasure(..., tombstone_log_path=...)`, writing the HMAC-signed external tombstone entry.
4. Restores **Backup A** into an isolated PostgreSQL database and artifact directory via `ops.restore(..., tombstone_log_path=..., require_tombstone_log=True)`.
5. Verifies `report["erasureReconciliation"]` ran before restore completion, all target stores (DB rows, restored Blob, Memory, Semantic Vectors) have zero reappearance, the tombstone exists in `agent.privacy_erasure_tombstones`, and both the unrelated Legal Hold and `agent.audit_records` are preserved.
6. Verifies fail-closed `OpsError` on both a tampered tombstone log HMAC and a missing tombstone log when `require_tombstone_log=True`.

---

## R17-04: Durable Erasure & Retention Regression Audit & Fixes

All 7 audit items were inspected in `privacy.py` and `privacy_routes.py`, defects were fixed, and dedicated live PG15 regression tests were added to `backend/tests/test_k2_privacy_lifecycle.py`:

| # | Audit Item | Finding & Fix | Regression Test |
|---|---|---|---|
| 1 | **Blob Root unset** | Previously, missing `blob_root` silently skipped blob deletion and still marked the job `completed`. Fixed: when a blob store is targeted and `blob_root is None` (unless `allow_missing_blob_root=True` in non-production), the blob step is marked `retryable` with error `PRIVACY_STORAGE_UNCONFIGURED`, the job stays `partial`, and no external tombstone is finalized until re-run with a valid `blob_root`. | `test_r17_04_1_blob_root_unset_fails_closed_instead_of_false_completed` |
| 2 | **Multi-worker lease contention on same step** | Previously, concurrent `resume_erasure_job()` calls could race on the same `privacy_erasure_steps` row. Fixed: atomic lease acquisition using `SELECT ... FOR UPDATE SKIP LOCKED` combined with `UPDATE ... WHERE (lease_expires_at IS NULL OR lease_expires_at <= now())` ensures only one worker claims and executes a step at a time while concurrent workers observe the active lease cleanly without duplicating work. | `test_r17_04_2_multi_worker_lease_contention_single_step_execution` |
| 3 | **Legal Hold placed mid-erasure** | Previously, a Legal Hold created after `preview_erasure()` or between steps of a `partial`/`running` erasure could be missed, and `/erasure/{job_id}/resume` returned HTTP 200. Fixed: `confirm_erasure()` and `resume_erasure_job()` acquire a transaction-scoped advisory lock (`pg_advisory_xact_lock`) and re-check active Legal Holds (guarding `FOR SHARE` by role `UPDATE` privilege on `agent.privacy_legal_holds` so `aiagent_runtime` works cleanly), immediately transitioning the job to `blocked_legal_hold` without deleting further stores. Updated `POST /v1/privacy/erasure/{job_id}/resume` in `privacy_routes.py` to return HTTP `409 Conflict` when `blockedByLegalHold` is true. | `test_r17_04_3_legal_hold_placed_mid_erasure_fails_closed` |
| 4 | **New related data created before erasure finishes** | Previously, `verified_count` was not re-queried live against all erasable DB stores before finalization. Fixed: added `_verify_db_erasure_stores()` post-step verification; if residual rows exist (`verified_count > 0`, e.g., a new `ui_messages` row inserted mid-erasure), the step is marked `retryable` (`RESIDUAL_DATA_DETECTED`) and the job remains `partial` until a subsequent resume clears the residual row and verifies zero remaining rows. | `test_r17_04_4_new_data_inserted_before_finalization_detected_by_verification` |
| 5 | **Queued Retention Job draining** | Previously, `agent.privacy_list_pending_work()` only listed `dsar_export` and `erasure` jobs, leaving `queued` `retention_gc` jobs (e.g. deferred under `ResourceGovernor` drain) undrained by `run_scheduled_maintenance()`. Fixed: `run_scheduled_maintenance()` discovers and drains queued/lease-expired `retention_gc` jobs across tenants and passes `existing_job_id` into `run_retention_gc()` so the exact queued job transitions to `completed`. | `test_r17_04_5_queued_retention_job_drained_by_scheduled_maintenance` |
| 6 | **Retention Policy vs actual deletion target alignment** | Added explicit `SUPPORTED_RETENTION_CATEGORY_TARGETS` mapping every supported category to its real PostgreSQL tables. `upsert_retention_policy()` now rejects unsupported or retained-with-justification categories (`runs`, `domain_events`, `audit_logs`, `privacy_jobs`) with `RETENTION_CATEGORY_UNSUPPORTED`. As defense-in-depth, `run_retention_gc()` reports any pre-existing unsupported category policies in `unsupportedCategories` and never includes them in `deletedCounts` or marks their cursor completed. | `test_r17_04_6_retention_policy_target_alignment_and_unsupported_categories` |
| 7 | **Unsupported / retained-with-justification stores excluded from success counts** | Explicitly separated `DB_ERASABLE_STORE_IDS` from `RETAINED_WITH_JUSTIFICATION_STORE_IDS` (`audit_records`, `privacy_jobs`, `privacy_erasure_tombstones`, `privacy_legal_holds`). Erasure receipts (`deletedCounts`, `totalDeletedRows`, `completedSteps`, `verifiedStores`) only count genuinely erased/anonymized stores and never count retained-with-justification or unsupported stores as deleted. | `test_r17_04_7_retained_and_unsupported_stores_excluded_from_success_counts` |

---

## Verification Results

### Ruff Lint & Format

```bash
(cd backend && /tmp/aiagent-venv/bin/ruff check \
  packages/core/src/aiagent_core/privacy.py \
  packages/core/src/aiagent_core/ops.py \
  packages/api/src/aiagent_api/privacy_routes.py \
  tests/test_k2_privacy_lifecycle.py \
&& /tmp/aiagent-venv/bin/ruff format --check \
  packages/core/src/aiagent_core/privacy.py \
  packages/core/src/aiagent_core/ops.py \
  packages/api/src/aiagent_api/privacy_routes.py \
  tests/test_k2_privacy_lifecycle.py)
```

- Result: **`All checks passed!` / `4 files already formatted`** (exit code 0).

### Live PostgreSQL 15 Pytest Suites

1. `test_k2_privacy_lifecycle.py` (standalone):
   ```bash
   AIAGENT_TEST_PG_URL="postgresql://postgres@127.0.0.1:55432/aiagent_test" \
     /tmp/aiagent-venv/bin/pytest -q backend/tests/test_k2_privacy_lifecycle.py
   ```
   - Result: **`23 passed in 6.49s`** (all 15 pre-existing tests + 1 R17-03 E2E test + 7 R17-04 regression tests).

2. `test_r7_backup_restore_outbox.py` (standalone):
   ```bash
   AIAGENT_TEST_PG_URL="postgresql://postgres@127.0.0.1:55432/aiagent_test" \
     /tmp/aiagent-venv/bin/pytest -q backend/tests/test_r7_backup_restore_outbox.py
   ```
   - Result: **`13 passed in 11.70s`**.

3. Combined single-process run:
   ```bash
   AIAGENT_TEST_PG_URL="postgresql://postgres@127.0.0.1:55432/aiagent_test" \
     /tmp/aiagent-venv/bin/pytest -q backend/tests/test_k2_privacy_lifecycle.py backend/tests/test_r7_backup_restore_outbox.py
   ```
   - Result: **`35 passed, 1 failed in 18.28s`**.
   - Note on the 1 failure: `test_r17_large_dump_and_artifact_bounded_streaming_memory` asserts `backup_peak_bytes < 8 MiB` via process-wide `tracemalloc` during `ops.backup()`. When run in the same Python process immediately after the 23 privacy tests, `tracemalloc` measures ~10.0 MiB (pre-existing baseline behavior — also observed before any R17-03/R17-04 edits at ~9.6 MiB). `ops.backup()` and all R17-01 streaming AES-256-GCM code were left completely untouched, and the test passes cleanly (`13 passed`) when `test_r7_backup_restore_outbox.py` is executed standalone.

---

## Final Restore Integrity Hotfix (Scope Integrity, Anti-Rewind & Legal Hold Quarantine Gate)

1. **Migration `0071` (`agent.privacy_restore_state`)**: Added system-wide post-restore erasure reconciliation tracking table (`restore_incarnation`, `status`, `external_generation`, `tombstone_chain_head`, `tombstones_processed`, `conflict_count`, `conflicts_json`, `reconciled_at`, `reconciled_by`, `updated_at`), mirroring `agent.memory_restore_state`.
2. **Erasure Scope Integrity (`approvedScope` + `cutoff_at`)**: Completed erasures persist `approvedScope` (`erasedAt`, `deletedStorageKeys`, `deletedBlobPaths`, `deletedRecordIds`) in both `privacy_jobs.receipt_json` and the external `ErasureTombstoneLog`. During `reapply_erasure_tombstones()`, DB deletion/verification and blob unlinking strictly enforce `created_at <= cutoff_at` / `approvedScope` so post-erasure data created after erasure is never deleted when restoring a post-erasure backup.
3. **Hash-Chained Ledger, Sealed `.head` & Anti-Rewind**: Upgraded `ErasureTombstoneLog` with monotonic `generation`, `prevHash`, `chainHead`, atomic fsynced `<log>.head` sidecar, explicit `initialize()` for generation-0 ledgers, and DB-vs-external anti-rewind cross-checking (`TOMBSTONE_LOG_REWIND_DETECTED`). In `production` profile, `ops.restore()` defaults `require_tombstone_log=True`.
4. **Legal Hold Conflict & Quarantine Gate**: Active Legal Holds encountered during post-restore reconciliation preserve held data, record `blocked_legal_hold` (`RESTORE_TOMBSTONE_LEGAL_HOLD_CONFLICT`) in `privacy_jobs`, append audit action `PRIVACY_RESTORE_TOMBSTONE_LEGAL_HOLD_CONFLICT`, and persist `status='conflict_legal_hold'` in `agent.privacy_restore_state`. `admin.assert_erasure_reconciliation_complete()` blocks both `adopt_runs_after_restore()` and `ops.start_services(..., owner_dsn=...)` until conflicts are resolved and `erasure-reconcile` marks the incarnation `'reconciled'`.
