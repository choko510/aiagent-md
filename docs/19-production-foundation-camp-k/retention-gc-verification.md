# Bounded Global Retention GC Verification (`SPEC-GAP-0105`, R12)

- **Branch**: `integration/privacy-lifecycle-k2`
- **Commit**: `00a71063e6eefc77ee64a6b0a2c6608f312dcfc4`
- **Core Implementation**: `backend/packages/core/src/aiagent_core/privacy.py` (`upsert_retention_policy`, `list_retention_policies`, `run_retention_gc`)
- **HTTP Routes**:
  - `GET /v1/privacy/retention-policies`
  - `PUT /v1/privacy/retention-policies`
  - `POST /v1/privacy/retention-gc/run`
- **Live PG Verification**: `backend/tests/test_k2_privacy_lifecycle.py::test_retention_gc_respects_legal_holds_batch_limit_and_resource_governor` (**PASS**)

## 1. Retention Policy Contract

- Stored in `agent.privacy_retention_policies` with `UNIQUE (tenant_id, data_category)` and `CHECK (retention_days >= 1 AND retention_days <= 3650)`.
- `upsert_retention_policy()` performs an idempotent `INSERT ... ON CONFLICT (tenant_id, data_category) DO UPDATE` preserving the original policy `id`.
- Allowed `data_category` values: `messages`, `runs`, `domain_events`, `artifacts`, `memories`, `audit_logs`, `privacy_jobs`.

## 2. Bounded Retention GC Execution & Safety Controls

`PrivacyService.run_retention_gc(tenant_id, actor_id, *, batch_limit=500, resource_governor=None, now=None)` enforces four layered guardrails:

1. **Batch-Limit Bound (`1 <= batch_limit <= 10_000`)**:
   - Tracks `remaining = batch_limit` across all enabled policies and tables using `WHERE ctid IN (SELECT ctid ... ORDER BY created_at ASC LIMIT %s)`.
   - Sets `truncatedByBatchLimit = true` when the batch limit is reached, preventing unbounded table locks or WAL spikes.
2. **ResourceGovernor Backpressure**:
   - Before touching PostgreSQL data tables, acquires a `"parser"` lease from `ResourceGovernor.admit(...)` (which refreshes real-time host pressure per `SPEC-GAP-0106`).
   - On `ResourceExhaustedError` (e.g., manual drain, OOM/CPU/FD/queue pressure), persists a durable `agent.privacy_jobs` row with `status='queued'`, records `metrics.record_privacy_job("retention_gc", "deferred")`, and returns `HTTP 429` with `Retry-After` header.
   - Always releases the lease in a `finally` block.
3. **Legal-Hold Fail-Closed Enforcement**:
   - **Tenant-level active hold**: immediately blocks the entire tenant sweep (`status='blocked_legal_hold'`, `skippedLegalHold=true`, `HTTP 409`, 0 rows deleted).
   - **User-level & workspace-level active holds**: collects `held_user_ids` and `held_workspace_ids`, skips held users/workspaces across `messages`, `artifacts`, and `memories`, and records `heldUserIdsSkipped` and `heldWorkspaceIdsSkipped` in `receipt_json`.
4. **Durable Audit Receipt & Metrics**:
   - Persists a `completed` `agent.privacy_jobs` row containing `deletedCounts`, `totalDeleted`, `batchLimit`, `truncatedByBatchLimit`, `heldUserIdsSkipped`, `heldWorkspaceIdsSkipped`, and `executedAt`.
   - Emits `metrics.record_privacy_job("retention_gc", "completed")`.

## 3. Verified Live PostgreSQL Test Matrix

| Scenario | Verified Outcome |
|---|---|
| Idempotent policy upsert (`messages` 30d -> 14d) | Same policy `id`, `retentionDays=14` |
| `ResourceGovernor.enter_drain()` active | `deferred=True`, `status='queued'`, `totalDeleted=0` |
| Active `user` legal hold | `status='completed'`, `totalDeleted=0`, user in `heldUserIdsSkipped` |
| Active `tenant` legal hold | `status='blocked_legal_hold'`, `skippedLegalHold=True`, `totalDeleted=0` |
| Bounded `batch_limit=1` on 4 expired rows | `totalDeleted=1`, `truncatedByBatchLimit=True` |
| Full sweep (`batch_limit=50`) after holds released | Deletes remaining 3 expired rows; preserves 1 fresh artifact |

## 4. Independent Review Notes & Residual External Gates

- **`K2-REV-002` (P1)**: Require tenant-admin/compliance-officer authorization on `PUT /v1/privacy/retention-policies` and `POST /v1/privacy/retention-gc/run`.
- **`K2-REV-005` (P2)**: `run_retention_gc()` currently implements sweep logic for `messages`, `artifacts`, and `memories`; policies enabled for `runs`, `domain_events`, `audit_logs`, and `privacy_jobs` silently record `0` deletions without reporting `skippedRetainedCategories`.
- **`PARKED_EXTERNAL`**: Automated periodic scheduling (e.g., K8s CronJob / systemd timer calling `/v1/privacy/retention-gc/run` or a dedicated retention worker loop) remains an external deployment/operations gate.
