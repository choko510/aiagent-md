# Multi-Store Erasure & Legal Hold Specification (`SPEC-GAP-0105`, R11–R12)

- **Branch**: `integration/privacy-lifecycle-k2`
- **Commit**: `00a71063e6eefc77ee64a6b0a2c6608f312dcfc4`
- **Core Implementation**: `backend/packages/core/src/aiagent_core/privacy.py` (`preview_erasure`, `confirm_erasure`, `place_legal_hold`, `release_legal_hold`, `list_legal_holds`)
- **HTTP Routes**:
  - `POST /v1/privacy/erasure/preview`
  - `POST /v1/privacy/erasure/{job_id}/confirm`
  - `GET /v1/privacy/legal-holds`, `POST /v1/privacy/legal-holds`, `POST /v1/privacy/legal-holds/{hold_id}/release`
- **Live PG Verification**: `backend/tests/test_k2_privacy_lifecycle.py::test_erasure_workflow_legal_hold_token_validation_and_blob_deletion` (**PASS**)

## 1. Two-Step Erasure Protocol

No single API call can delete personal data. Destructive erasure requires a two-step workflow:

1. **Step 1 — Non-Destructive Preview (`POST /v1/privacy/erasure/preview`)**:
   - Evaluates active legal holds for `(tenant_id, subject_type, subject_id)` and tenant-wide holds.
   - Counts matching rows across `agent.ui_messages`, `agent.ui_notes`, `agent.web_extraction_artifacts`, `agent.generated_artifacts` (`revoked_at IS NULL`), `agent.mmi_artifacts` (`revoked_at IS NULL`), `agent.memory_records` (`revoked_at IS NULL`), and matching filesystem blobs under `blob_root`.
   - **If blocked by an active legal hold**: persists an `agent.privacy_jobs` row with `status='blocked_legal_hold'`, `error_code='LEGAL_HOLD_ACTIVE'`, `confirm_token_sha256=NULL`, and returns `confirmToken: null` (`blockedByLegalHold: true`).
   - **If unblocked**: generates a single-use token `"erasure_" + secrets.token_urlsafe(32)`, stores **only** `SHA-256(confirm_token)` in `agent.privacy_jobs.confirm_token_sha256` (never plaintext), sets `status='previewed'`, and returns the token once to the caller.

2. **Step 2 — Confirmed Execution (`POST /v1/privacy/erasure/{job_id}/confirm`)**:
   - Locks the `agent.privacy_jobs` row with `SELECT ... FOR UPDATE` inside `self._db.tx(tenant=tid)`.
   - Rejects non-`previewed` jobs (`409 ERASURE_JOB_INVALID_STATE`, or `409 LEGAL_HOLD_ACTIVE` if already blocked), preventing single-use token replay.
   - Validates `confirm_token` in constant time (`hmac.compare_digest(stored_hash, sha256(presented))`), returning `403 INVALID_CONFIRM_TOKEN` on mismatch without modifying any data.
   - **Fail-Closed Legal-Hold Re-Check**: re-queries `agent.privacy_legal_holds` to catch holds placed between preview and confirm. If a hold is now active, clears `confirm_token_sha256=NULL`, transitions the job to `blocked_legal_hold`, and returns `409 Conflict` without deleting any records or blobs.
   - **Multi-Store Execution**:
     - `DELETE` from `agent.ui_messages`, `agent.ui_notes`, and `agent.web_extraction_artifacts`.
     - Tombstone `agent.generated_artifacts` (`status='revoked', revoked_at=now()`) and `agent.mmi_artifacts` (`quarantine_state='revoked', revoked_at=now()`).
     - Tombstone `agent.memory_records` (`revoked_at=now(), revision=revision+1, updated_at=now()`) respecting `guard_memory_record` trigger and memory RLS settings.
     - Unlink matching blob files under `blob_root` (path-traversal-safe via `Path.resolve().relative_to(resolved_root)`).
   - **Durable Receipt**: computes `receiptSha256` over canonical JSON (`deletedCounts`, `totalDeletedRows`, `deletedBlobs`, `completedAt`), clears `confirm_token_sha256=NULL`, persists `receipt_json` with `status='completed'`, and emits `metrics.record_privacy_job("erasure", "completed")`.

## 2. Legal Hold Lifecycle

- `place_legal_hold()`: inserts an active row (`released_at IS NULL`) into `agent.privacy_legal_holds` scoped to `user`, `workspace`, or `tenant` with non-empty `reason` and optional `metadata_json`.
- `release_legal_hold()`: locks row `FOR UPDATE`, rejects already-released holds (`409 LEGAL_HOLD_ALREADY_RELEASED`), and stamps `released_at = now(), released_by = actor_id` (audit trail preserved; no `DELETE` grant on `privacy_legal_holds`).
- `list_legal_holds(active_only=...)`: returns tenant-isolated hold history via FORCE RLS.

## 3. Independent Review Findings Affecting Erasure & Legal Holds

- **`K2-REV-002` (P1)**: Add self-scope vs. tenant-admin authorization checks on `/v1/privacy/erasure/*` and `/v1/privacy/legal-holds*`.
- **`K2-REV-003` (P2)**: Extend `_find_active_legal_holds()` so `subject_type='user'` erasure also checks active `workspace`-level legal holds on workspaces owned by or holding data for that user.
- **`K2-REV-004` (P2)**: Move filesystem blob `unlink()` outside the open PostgreSQL transaction (post-commit) and record any `OSError` failures explicitly in `receipt_json` instead of silently ignoring them.
- **`K2-REV-001` (P1)**: Align Rust `ErasurePreviewResponse` and `create_privacy_legal_hold` DTOs with live FastAPI JSON payloads.
