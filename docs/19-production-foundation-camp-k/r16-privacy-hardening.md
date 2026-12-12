# CAMP-K Phase K2 — R16-01..R16-05 Privacy Hardening Report

**Branch:** `integration/privacy-lifecycle-k2`  
**Migration:** `0071_camp_k2_privacy_lifecycle.{up,down}.sql` (`APP_SCHEMA_VERSION = 71`)  
**Scope:** Backend Privacy Authority Closure (R16-01), Durable Multi-Store Erasure (R16-02), Full Store Coverage (R16-03), Async & Streaming DSAR Export (R16-04), Opt-In Retention Scheduler & Legal Hold Propagation (R16-05), and `test_combined_pg.py` dynamic schema version fix.

---

## 1. R16-01 — Privacy Job Authority Closure (P1)

- **Live DB RBAC & Active-State Verification:** `PrivacyService._verify_actor_authority` and `privacy_routes._verify_live_db_membership` query `agent.users.disabled_at IS NULL` and `agent.tenant_memberships (role_code, disabled_at IS NULL)` on every request — never trusting stale token scope attributes.
- **Full Ownership / Subject / Workspace Checks:** `GET /v1/privacy/jobs`, `GET /v1/privacy/jobs/{job_id}`, `GET /v1/privacy/dsar/{job_id}/download`, `POST /v1/privacy/dsar/{job_id}/cancel`, `POST /v1/privacy/erasure/{job_id}/confirm`, and `POST /v1/privacy/erasure/{job_id}/resume` enforce tenant isolation **plus** owner (`created_by`), subject (`subject_type`, `subject_id`), workspace (`workspace_id`), and current DB role (`admin`, `owner`, `compliance`, `system`).
- **Bound Single-Use Expiring Confirmation Tokens:** `compute_confirm_token_hash` binds the stored SHA-256 digest to `(confirm_token, job_id, tenant_id, subject_type, subject_id, actor_user_id, workspace_id, expires_at)` with a 15-minute default TTL (`DEFAULT_CONFIRM_TTL_SECONDS = 900`). Plaintext tokens are never persisted; tokens are consumed immediately upon `previewed -> running` transition (replay denied with `409 Conflict`).
- **Role Demotion & User Disablement Closure:** Re-verifying live DB state at `confirm_erasure()` time denies confirmation with `403 Forbidden` if an admin was demoted or a user/membership was disabled after preview.
- **Concurrency & Audit Trail:** `pg_advisory_xact_lock(hashtext('privacy_hold:' || tenant_id))` + `SELECT ... FOR UPDATE` on `agent.privacy_jobs` serialize Legal Hold placement vs. Erasure and Retention GC. Structured redacted audit records (`PRIVACY_LEGAL_HOLD_PLACED`, `PRIVACY_LEGAL_HOLD_RELEASED`, `PRIVACY_RETENTION_POLICY_UPSERTED`, `PRIVACY_RETENTION_GC_RUN`, `PRIVACY_ERASURE_CONFIRMED`, `PRIVACY_ERASURE_COMPLETED`, `PRIVACY_DSAR_EXPORT_REQUESTED`, `PRIVACY_DSAR_CANCELLED`) are persisted in `agent.audit_records`.

## 2. R16-02 — Durable Multi-Store Erasure (P1)

- **Schema (`0071`):** Added FORCE-RLS-enforced `agent.privacy_erasure_steps` (per-store execution plan with `status`, `attempt_count`, `max_attempts`, `lease_owner`, `lease_expires_at`, `deleted_count`, `verified_count`, `last_error`) and `agent.privacy_erasure_tombstones` (durable restore-reappearance prevention ledger keyed by `(tenant_id, subject_type, subject_id, store_id, job_id)` with `receipt_sha256`).
- **Strict Two-Phase Execution Order:**
  1. Phase 1 transitions `privacy_jobs` from `previewed -> running`, executes PostgreSQL store deletions/revocations with post-delete `verified_count` checks, records `blob_store_artifacts` as `pending`, and commits. The job is **never** marked `completed` before blob deletion finishes.
  2. Phase 2 executes post-commit blob unlinks under step lease/attempt tracking and verifies `verified_count == 0` on disk. Any `OSError` or crash after DB commit leaves the job in `partial` (or `failed` when retries exhaust) with zero tombstones and no final receipt.
  3. `resume_erasure_job()` (and `POST /v1/privacy/erasure/{job_id}/resume` / worker maintenance tick) skips already-`completed` steps idempotently, retries pending/retryable blob steps, verifies zero remaining targets, inserts `agent.privacy_erasure_tombstones`, and finalizes `status = 'completed'` with an immutable `receiptSha256`.

## 3. R16-03 — Privacy Data Coverage (P1)

- Audited all persistent `agent.*` tables across migrations `0001`–`0071`.
- Expanded `PRIVACY_DATA_INVENTORY` and `docs/19-production-foundation-camp-k/privacy-data-inventory.json` to **24 stores** covering:
  - Mem0 / embeddings / memory derived data (`pg_memory_records`, `pg_memory_semantic_vectors`)
  - Connector credentials / X-connector metadata (`pg_connector_credentials`)
  - Browser sessions & learned actions (`pg_browser_sessions`)
  - Event subscriptions & automation watches (`pg_event_subscriptions_and_watches`)
  - Tasks, goal revisions, runs, checkpoints, persistent goals, and intelligence evidence (`pg_tasks`, `pg_task_goal_revisions`, `pg_runs`, `pg_persistent_goals`, `pg_intel_evidence`)
  - Multimodal & audio/video ASR intermediate ingestion (`pg_mmi_artifacts`)
  - Device identities, consents, pairings, and dispatches (`pg_devices`)
  - Notifications & transactional outbox (`pg_notifications_and_outbox`)
  - Backup/restore reappearance prevention (`pg_privacy_erasure_tombstones`, `memory_tombstone_log`)
- Verified via live PostgreSQL 15 test (`test_r16_03_privacy_inventory_matches_live_pg_tables_and_json`) that every `implementedTables` entry exists in `information_schema.tables` and matches `privacy-data-inventory.json` 1:1.

## 4. R16-04 — Async & Streaming DSAR Export (P1)

- **Streaming Architecture:** Replaced unbounded in-memory record list accumulation with bounded `LIMIT/OFFSET` paging (`batch_size = 200`) streaming directly to gzip-compressed JSONL artifacts (`<export_root>/<tenant_id>/<job_id>.jsonl.gz`) with per-record `_scrub_secrets`, streaming SHA-256 digest, `max_output_bytes` fail-closed quota (`413`), `ResourceGovernor` admission, progress checkpoints (`processedRecords`, `processedStores`, `bytesWritten`), mid-stream cancellation (`POST /v1/privacy/dsar/{job_id}/cancel`), authorized streaming download (`GET /v1/privacy/dsar/{job_id}/download` with expiry `410`), and expired-lease restart recovery.
- **Measured Large-Dataset Streaming Peak RSS Benchmark (Live PG 15):**
  - Dataset: **2,402 exported records** (2,000 `agent.ui_messages` + 400 `agent.ui_notes` with 200-byte payloads and embedded secrets + workspace/audit metadata)
  - Batch size: `200`, `include_inline_bundle=False`
  - Uncompressed JSONL size: **1,676,113 bytes** (~1.60 MiB)
  - Compressed `.jsonl.gz` artifact size: **48,883 bytes** (~47.7 KiB)
  - `tracemalloc` Peak Python Heap: **1,073,179 bytes (1.02 MiB)**
  - Process `VmHWM` (Peak RSS): **53,756 KiB -> 55,288 KiB** (**53.99 MiB** total, **+1,532 KiB / +1.50 MiB** delta)

## 5. R16-05 — Retention Scheduler & Legal Hold (P1)

- **Opt-In Retention Safety:** `agent.privacy_retention_policies.enabled` defaults to `false`. Tenants with no configured policies or disabled policies have **zero** rows deleted under default settings.
- **Legal Hold Expiry & Scope Propagation:** Added `expires_at` and `scope_propagation` (`cascade` / `strict`) on `agent.privacy_legal_holds`. Expired holds automatically cease blocking; `cascade` tenant holds block workspace/user erasure and retention, and `cascade` workspace holds block user erasure and retention within that workspace.
- **Durable Cursors & Production Worker Hook:** Added `agent.privacy_retention_cursors` and narrow `SECURITY DEFINER` work discovery (`agent.privacy_list_pending_work`) with strict `FORCE ROW LEVEL SECURITY` preserved across all privacy tables. Wired `RuntimeWorker.run_scheduled_privacy_maintenance()` into `backend/packages/runtime/src/aiagent_runtime/worker.py` (preserving all R16-07 telemetry spans/metrics) so queued DSAR exports, partial/retryable erasure jobs, and enabled retention policies are actively processed by the worker loop.
