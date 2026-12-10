# R12 Independent Review Report — Reviewer A (Security, Backend, Consent, Receipt & Unresolved Ops)

- **Repository**: `/working_dir/c_8c4a41c3318841fd/repo`
- **Round 1 Audited Commit**: `955f565b0e63ba5fd1312ffb77e490ec0995756d` (`CHANGES_REQUESTED` — P0: 0 | P1: 2 | P2: 1 | P3/Info: 3)
- **Round 2 Audited Commit (HEAD)**: `06c76980e9c99aae096a7e0725c2b7c8dea69fac`
- **Diff Range**: `9c526b89a34b10523b4a36012b5b9d65e938d712..06c76980e9c99aae096a7e0725c2b7c8dea69fac`
- **Reviewer Role**: Independent Reviewer A (Security, Backend, Trusted Consent, Auth Session Binding, Stable Operation Identity & Receipt, Unresolved Operation Retention)
- **Round 2 Severity Counts**: **P0: 0 | P1: 0 | P2: 0 | P3/Info: 1** (P1-1, P1-2, P2-1, P3-1, P3-2 closed; P3-3 remains non-blocking Info)
- **Round 2 Verdict**: `APPROVE`

---

## Executive Summary

The R12 backend implementation delivers strong foundational security and idempotency guarantees:
- **R12-01 (Trusted Consent & Auth Session Binding)**: Typed per-capability `confirmationPreview` payloads (`actionTitle`, `summary`, `target`, `destination`, `sideEffects`, `riskLevel`, `structuredFields`, `capabilityId`, `extensionId`, `payloadSha256`) are generated server-side with secret redaction and no bare-SHA256-only consent; `userConfirmed` booleans are ignored; non-reversible double-SHA-256 `authSessionBinding` values are derived from active session cookies or bearer tokens and strictly enforced (`409 CONFIRMATION_SESSION_MISMATCH`) across challenge confirmation and token consumption with zero raw token/cookie/CSRF leakage in storage or responses.
- **R12-03 (Stable Operation Identity & Receipt)**: `confirmationToken` is cleanly separated from `Idempotency-Key` / `operationId`; stable `operationId` is preserved across challenge/token reissue; completed replays return stored receipts without consuming a new token while token reuse on a different key fails closed with `409 CONFIRMATION_ALREADY_USED`; both `GET /v1/idempotency/receipts/{key}?operationName=ui.v2.capability` and `GET /v1/ui/v2/capabilities/receipts/{key}` enforce tenant/user/workspace isolation and secret-free responses.
- **R12-04 (Unresolved Operation Retention & Reconciliation)**: `IN_PROGRESS` and `OUTCOME_UNKNOWN` guard rows are retained with `expires_at = 9999-12-31` (Postgres) / `float("inf")` (InMemory), never evicted by `gc_idempotency_guards`, and post-commit response validation failures transition to `OUTCOME_UNKNOWN` (`failureStage="RESPONSE_VALIDATION"`, `downstreamCommitted=True`).
- **Protected Files Check**: Verified `backend/migrations/0001..0066` are **completely untouched** (`git diff --name-only 9c526b89a34b10523b4a36012b5b9d65e938d712..06c76980e9c99aae096a7e0725c2b7c8dea69fac -- backend/migrations/` returned empty).

All **2 P1 race conditions**, **1 P2 validation defect**, and **2 of 3 P3 hardening items** from Round 1 have been remediated and verified in Round 2 at HEAD `06c76980e9c99aae096a7e0725c2b7c8dea69fac`.

---

## Round 1 Findings (Historical Record)

### [P1-1] Race Condition & State-Machine Corruption: `reconcile_idempotency_record` Can Overwrite `COMPLETED` with `RECONCILED_NOT_EXECUTED` *(CLOSED in Round 2)*

- **Locations**:
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:2955-3013` (`InMemoryUiCustomizationV2Store.reconcile_idempotency_record`)
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:5192-5270` (`PostgresUiCustomizationV2Store.reconcile_idempotency_record`)
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:6234-6348` (`CapabilityDispatcherV2.reconcile_unresolved_operation`)
  - `backend/packages/api/src/aiagent_api/ui_customization_v2_routes.py:631-651` (`POST /v1/ui/v2/capabilities/reconcile`)
- **Description**:
  `CapabilityDispatcherV2.reconcile_unresolved_operation` reads the guard record (line 6244) and queries downstream state (lines 6260–6283) outside any transaction or lock, then calls `reconcile_idempotency_record(..., outcome="RECONCILED_NOT_EXECUTED")` (line 6342) when `mark_not_executed_if_absent=True`.
  Inside `reconcile_idempotency_record`, **neither** `InMemoryUiCustomizationV2Store` (lines 2977–3005) **nor** `PostgresUiCustomizationV2Store` (lines 5223–5262, even though it acquires `SELECT ... FOR UPDATE`) verifies that `rec.get("state") in _UNRESOLVED_STATES` before overwriting the row.
- **Concrete Reproduction**:
  1. Worker 1 calls `execute()` for `chat.messages.send` with `operationId = "op-1"`, claiming `state = "IN_PROGRESS"`.
  2. While Worker 1's downstream DB write is still in-flight, a concurrent caller invokes `POST /v1/ui/v2/capabilities/reconcile` with `{"extensionId": "...", "operationId": "op-1", "markNotExecutedIfAbsent": true}`.
  3. The reconciler reads `state == "IN_PROGRESS"` (line 6244) and queries `agent.ui_messages` (line 6280), seeing no committed row yet.
  4. Worker 1 commits the message to `agent.ui_messages` and calls `complete_idempotency()`, transitioning the guard row to `state = "COMPLETED"` with the committed `envelope`.
  5. The reconciler enters `reconcile_idempotency_record(..., outcome="RECONCILED_NOT_EXECUTED")`, acquires `FOR UPDATE`, skips any state check, and **unconditionally overwrites** `state = "COMPLETED"` with `state = "RECONCILED_NOT_EXECUTED"` and `downstreamCommitted = False`.
- **Impact**:
  Corrupts an authoritative committed receipt into `RECONCILED_NOT_EXECUTED`. Subsequent receipt queries falsely report that the side effect did not execute, and retries receive `409 IDEMPOTENCY_RECONCILED_NOT_EXECUTED`, causing clients to generate a new `operationId` and **double-execute** the side effect. Additionally, `POST /v1/ui/v2/capabilities/reconcile` accepts `markNotExecutedIfAbsent: true` on an `IN_PROGRESS` operation with zero minimum-age/stale-lease check.
- **Recommended Fix**:
  1. Inside `reconcile_idempotency_record` (under `self._lock` in InMemory and `SELECT ... FOR UPDATE` in Postgres), check `if rec.get("state") not in _UNRESOLVED_STATES:` and refuse to overwrite terminal states (`COMPLETED`, `RECONCILED_NOT_EXECUTED`) — either returning the existing formatted receipt or raising `409 OPERATION_ALREADY_RESOLVED`.
  2. For `outcome == "RECONCILED_NOT_EXECUTED"` on `IN_PROGRESS` rows via `markNotExecutedIfAbsent=True`, enforce a minimum stale-age / lease-grace threshold (or require `state == "OUTCOME_UNKNOWN"` unless the `IN_PROGRESS` row is older than the worker timeout) so an active in-flight worker cannot be prematurely marked not-executed.

---

### [P1-2] TOCTOU Race Condition on `UNRESOLVED_OPERATIONS_LIMIT` (429) in `PostgresUiCustomizationV2Store.acquire_idempotency` *(CLOSED in Round 2)*

- **Locations**:
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:5012-5053` (`PostgresUiCustomizationV2Store.acquire_idempotency`)
  - Contrast with `backend/packages/core/src/aiagent_core/ui_customization_v2.py:2809-2880` (`InMemoryUiCustomizationV2Store.acquire_idempotency`)
- **Description**:
  In `InMemoryUiCustomizationV2Store.acquire_idempotency`, the `unresolved_count >= self._max_unresolved_operations` check and guard insertion are serialized under `with self._lock:`.
  In `PostgresUiCustomizationV2Store.acquire_idempotency`, `SELECT COUNT(*)::int AS cnt` (lines 5012–5025) and `INSERT ... ON CONFLICT DO NOTHING` (lines 5034–5051) execute under default `READ COMMITTED` isolation with **no workspace-level lock**.
- **Concrete Reproduction**:
  1. Configure `max_unresolved_operations = 2` with 1 existing unresolved row in workspace `W`.
  2. Launch 4 concurrent workers calling `acquire_idempotency` for workspace `W` with 4 distinct `idempotency_key`s (`op-a`, `op-b`, `op-c`, `op-d`).
  3. All 4 transactions read `unresolved_count = 1 < 2` concurrently, bypass the `429 UNRESOLVED_OPERATIONS_LIMIT` check, and insert 4 distinct `guard_key` rows (no conflict on primary key), resulting in 5 unresolved rows (`> 2`).
- **Impact**:
  InMemory/Postgres concurrency parity bug: concurrent requests with distinct `operationId`s can bypass the per-workspace unresolved capacity cap (`429 UNRESOLVED_OPERATIONS_LIMIT`) in PostgreSQL.
- **Recommended Fix**:
  Acquire a workspace-scoped transaction lock before the `SELECT COUNT(*)` + `INSERT` in `PostgresUiCustomizationV2Store.acquire_idempotency` — e.g., `SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))` keyed on `f"ui_v2_unresolved:{scope.tenant_id}:{scope.user_id}:{scope.workspace_id}"` (or `FOR UPDATE` on `agent.ui_workspace_config_head`).

---

### [P2-1] `Idempotency-Key` / `operationId` Length Mismatch (`<= 200` vs `agent.ui_messages` `CHECK <= 128`) Turns Client Input Errors into `504 IDEMPOTENCY_OUTCOME_UNKNOWN` *(CLOSED in Round 2)*

- **Locations**:
  - `backend/packages/api/src/aiagent_api/ui_customization_v2_routes.py:566,589,618` (no length cap on `Idempotency-Key`/`operationId` in `/capabilities/execute`; `<= 200` on `/capabilities/receipts/{operation_key}`)
  - `backend/packages/api/src/aiagent_api/idempotency_receipt_routes.py:625` (`len(key) > 200`)
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:6952` (`f"compact:{idempotency_key}"`) and `7212` (`idempotency_key`)
  - `backend/migrations/0063_ui_spaces_v8.up.sql:90` (`idempotency_key text CHECK (idempotency_key IS NULL OR length(idempotency_key) BETWEEN 1 AND 128)`)
- **Description**:
  `POST /v1/ui/v2/capabilities/execute` and `CapabilityDispatcherV2.execute` do not validate the maximum length of `Idempotency-Key` / `operationId` (while receipt routes allow up to 200 chars). However, `agent.ui_messages.idempotency_key` enforces `CHECK (length(idempotency_key) BETWEEN 1 AND 128)`, and `ProductionContextService.compact` prepends `"compact:"` (8 chars).
- **Concrete Reproduction**:
  1. Execute `chat.messages.send` with a 140-character `Idempotency-Key` (or `context.compact.run` with a 121-character `Idempotency-Key`) against Postgres.
  2. Challenge issuance, confirmation, and `acquire_idempotency` all succeed (claiming an `IN_PROGRESS` row).
  3. `ProductionChatService.send_message` / `ProductionContextService.compact` executes `INSERT INTO agent.ui_messages`, raising a PostgreSQL `CheckViolation`.
  4. `CapabilityDispatcherV2.execute` (lines 6666–6683) catches the non-`UiCustomizationV2Error` exception, marks the guard row `OUTCOME_UNKNOWN` (permanently consuming a workspace unresolved-op slot until reconciled), and returns `504 IDEMPOTENCY_OUTCOME_UNKNOWN` instead of `422 INVALID_OPERATION_ID`.
- **Recommended Fix**:
  Validate `1 <= len(effective_op_key) <= 120` (so both raw keys and `"compact:" + key` stay within `agent.ui_messages`'s 128-char `CHECK` constraint and `f"{ext}:{op_id}"` stays within `guard_key`'s 256-char limit) up front in `CapabilityDispatcherV2.execute`, `confirm_challenge`, and `ui_customization_v2_routes.py`, returning `422 INVALID_OPERATION_ID`.

---

### [P3-1] Info / Minor Hardening: Constant-Time Comparison for `authSessionBinding` & Standalone Fallback Precedence *(CLOSED in Round 2)*

- **Locations**:
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:2603,2688,4674,4801`
  - `backend/packages/api/src/aiagent_api/ui_customization_v2_routes.py:93-103` vs `backend/packages/api/src/aiagent_api/app.py:682-706`
- **Notes**:
  1. `authSessionBinding` is compared with `!=`; using `hmac.compare_digest` when both operands are `str` is cleaner defense-in-depth (non-exploitable here since the binding is a server-derived double-SHA-256 hash).
  2. When mounted through `app.py`, `request.state.auth_session_binding` is always populated with `Authorization: Bearer` taking precedence over `aiagent_session` cookie. In `_derive_auth_session_binding` standalone fallback (lines 93–103), cookie is checked before bearer; swapping those two blocks aligns standalone behavior with `app.py`.

---

### [P3-2] Info / Minor Hardening: `InMemoryUiCustomizationV2Store.lookup_operation_receipt` Ordering Parity When `extensionId` Is Omitted *(CLOSED in Round 2)*

- **Locations**:
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:2772-2776` (InMemory) vs `4939-4940` (Postgres) and `backend/packages/api/src/aiagent_api/idempotency_receipt_routes.py:544-545`
- **Note**:
  When `extensionId` is omitted and two different extensions in the same workspace used the same `operationId`, Postgres returns the most recently updated guard (`ORDER BY updated_at DESC LIMIT 1`), whereas InMemory returns the first matching entry in dict insertion order. Selecting the match with the latest `updatedAt` in InMemory ensures exact parity.

---

### [P3-3] Info / Minor Hardening: `ProductionContextService.compact` Dispatches Background Task Before DB Channel Check *(OPEN — Non-Blocking Info)*

- **Locations**:
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:6899-6955` and `6649-6653`
- **Note**:
  If `self._task_dispatcher` is configured and the target channel is deleted concurrently between `read_usage` and the `SELECT space_id` inside `compact`, `compact` raises `UiCustomizationV2Error("CHANNEL_NOT_FOUND", 404)`, which is in `_DETERMINISTIC_PRE_SIDE_EFFECT_STATUSES` and releases the idempotency guard after `_task_dispatcher` was already invoked (mitigated because `_task_dispatcher` receives `idempotency_key=f"ctx-compact:{channel_id}:{idempotency_key}"`). Verifying channel existence before dispatching the task avoids this partial side effect.

---

## Audit Checklist Verification

| Area | Requirement | Status (Round 2) | Evidence |
|---|---|---|---|
| **R12-01** | Typed per-capability `confirmationPreview` (no bare-SHA256-only consent) | **PASS** | `ui_customization_v2.py:325-475, 6610-6646`; `test_r12_consent_receipt_and_unresolved_ops.py:162-298` |
| **R12-01** | Non-reversible `authSessionBinding` + `409 CONFIRMATION_SESSION_MISMATCH` on logout/re-login/rotation | **PASS** | `app.py:689,706`; `ui_customization_v2_routes.py:89-113`; `ui_customization_v2.py:282-287,2649,2734,4751,4878` |
| **R12-01** | Zero raw token/cookie/CSRF leakage | **PASS** | Hashed token keys (`_token_sha256`), double-SHA-256 session binding, `redact_prompt_secrets`, `_scan_forbidden_payload_keys`; verified in `test_r12_consent_receipt_and_unresolved_ops.py:341-350,595-596,613` |
| **R12-03** | `confirmationToken` separated from `Idempotency-Key` / `operationId`; preserved across reissue | **PASS** | `ui_customization_v2.py:6545-6685`; `test_r12_consent_receipt_and_unresolved_ops.py:473-552` |
| **R12-03** | Receipt lookup vs token reuse (`409 CONFIRMATION_ALREADY_USED`) & strict binding | **PASS** | `idempotency_receipt_routes.py:512-650`; `ui_customization_v2_routes.py:619-640`; `ui_customization_v2.py:2805-2841` |
| **R12-03** | Operation key length validation parity with downstream DB schema (`1..120`, `422 INVALID_OPERATION_ID`) | **PASS (P2-1 Closed)** | `ui_customization_v2.py:245,290-309,6361,6489,6545-6546`; `ui_customization_v2_routes.py:528-531,591-598,626-630,649-653`; `test_r12_consent_receipt_and_unresolved_ops.py:1204-1276` |
| **R12-04** | `IN_PROGRESS` / `OUTCOME_UNKNOWN` never evicted/re-executed on TTL expiry | **PASS** | `ui_customization_v2.py:2864,2900-2903,5065-5077`; `idempotency_receipt_routes.py:557-572` |
| **R12-04** | Post-commit response validation failure transitions to `OUTCOME_UNKNOWN` | **PASS** | `ui_customization_v2.py:6803-6833` |
| **R12-04** | `reconcile_unresolved_operation` state-machine safety under concurrency + active `IN_PROGRESS` lease guard | **PASS (P1-1 Closed)** | `ui_customization_v2.py:246,312-322,3004-3090,5284-5380,6351-6472`; `test_r12_consent_receipt_and_unresolved_ops.py:789-806,889-907,978-989,1008-1151` |
| **R12-04** | Per-workspace `429 UNRESOLVED_OPERATIONS_LIMIT` enforced atomically (InMemory & Postgres) | **PASS (P1-2 Closed)** | `ui_customization_v2.py:2858-2915,5088-5145`; `test_r12_consent_receipt_and_unresolved_ops.py:1154-1201` |
| **Protected** | `backend/migrations/0001..0066` untouched | **PASS** | `git diff --name-only 9c526b89a34b10523b4a36012b5b9d65e938d712..06c76980e9c99aae096a7e0725c2b7c8dea69fac -- backend/migrations/` empty |

---

## Round 2 Re-Audit (HEAD: 06c76980e9c99aae096a7e0725c2b7c8dea69fac)

- **Verdict**: `APPROVE`
- **Remaining Findings**: **P0: 0 | P1: 0 | P2: 0 | P3/Info: 1** (`P3-3`, non-blocking)
- **Regressions Introduced**: **None**

### Finding-by-Finding Verification

| ID | Round 1 Issue | Round 2 Status | Exact Line-Level Evidence at `06c76980e9c99aae096a7e0725c2b7c8dea69fac` |
|---|---|---|---|
| **P1-1** | `reconcile_idempotency_record` could overwrite `COMPLETED` with `RECONCILED_NOT_EXECUTED`; no stale-age lease guard for `IN_PROGRESS` | **CLOSED** | - **InMemory** (`ui_customization_v2.py:3004-3090`): Validates `outcome` up front (lines 3016–3017). Under `self._lock`, checks `if current_state not in _UNRESOLVED_STATES:` (lines 3031–3043) and returns the existing formatted receipt without overwriting terminal `COMPLETED` / `RECONCILED_NOT_EXECUTED` records. For `RECONCILED_NOT_EXECUTED` on `IN_PROGRESS`, computes `_in_memory_record_age_s(rec)` (lines 312–322) and rejects records younger than `IN_PROGRESS_RECONCILE_MIN_AGE_S = 30.0` (line 246) with `409 OPERATION_STILL_IN_PROGRESS` (lines 3064–3076).<br>- **Postgres** (`ui_customization_v2.py:5284-5380`): Acquires `SELECT ... EXTRACT(EPOCH FROM (now() - updated_at)) AS age_seconds ... FOR UPDATE` (lines 5303–5311), refuses to overwrite when `current_state not in _UNRESOLVED_STATES` (lines 5320–5328), and enforces `age_s < min_in_progress_age_s` -> `409 OPERATION_STILL_IN_PROGRESS` on `IN_PROGRESS` rows (lines 5341–5354) while still allowing immediate reconciliation of `OUTCOME_UNKNOWN`.<br>- **Dispatcher** (`ui_customization_v2.py:6459-6468`): Preserves immediate bypass only when downstream explicitly returns `provenNotExecuted=True` (`min_in_progress_age_s=0.0`), enforcing `30.0s` otherwise.<br>- **Tests**: `test_r12_p1_1_reconcile_never_overwrites_completed_and_guards_active_in_progress` (`test_r12_consent_receipt_and_unresolved_ops.py:1008-1151`) plus active-guard checks at lines 789–806, 889–907, 978–989. |
| **P1-2** | TOCTOU race on `429 UNRESOLVED_OPERATIONS_LIMIT` in Postgres `acquire_idempotency` | **CLOSED** | - **Postgres** (`ui_customization_v2.py:5088-5145`): On miss (`pre_row is None`), acquires workspace-scoped `SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))` keyed on `f"ui_v2_unresolved:{scope.tenant_id}:{scope.user_id}:{scope.workspace_id}"` (lines 5089–5092), performs double-checked `SELECT` for `guard_key` (lines 5093–5102), and executes `SELECT COUNT(*)` + `429 UNRESOLVED_OPERATIONS_LIMIT` check + `INSERT ... ON CONFLICT DO NOTHING` atomically inside the locked transaction (lines 5103–5145). Existing-key replays skip the advisory lock on the fast path; no lock-order inversion with `DELETE` or `reconcile_idempotency_record`.<br>- **Tests**: `test_r12_p1_2_pg15_concurrent_unresolved_operations_limit_atomic` (`test_r12_consent_receipt_and_unresolved_ops.py:1154-1201`) synchronizes 6 threads via `threading.Barrier(6)` against PG15 with `max_unresolved_operations=2`, asserting strictly 2 `CLAIMED`, 4 `429 UNRESOLVED_OPERATIONS_LIMIT`, and `retainedUnresolved == 2`. |
| **P2-1** | Missing `operationId` / `Idempotency-Key` length cap (`<= 120`) allowed Postgres `agent.ui_messages` `CHECK (1..128)` failure -> `504 IDEMPOTENCY_OUTCOME_UNKNOWN` | **CLOSED** | - **Core** (`ui_customization_v2.py:245, 290-309`): Adds `MAX_OPERATION_ID_LENGTH = 120` and `validate_operation_id(raw, *, required=False)` raising `422 INVALID_OPERATION_ID` with `maxLength`/`length`. Called up front in `CapabilityDispatcherV2.reconcile_unresolved_operation` (line 6361), `confirm_challenge` (line 6489), and `execute` (lines 6545–6546). Both raw keys (`<= 120`) and `"compact:" + key` (`<= 128`) stay within `0063_ui_spaces_v8.up.sql:90`.<br>- **Routes** (`ui_customization_v2_routes.py`): Applied across `/capabilities/confirm` (lines 528–531), `/capabilities/execute` (lines 591–598), `/capabilities/receipts/{operation_key}` (lines 626–630), and `/capabilities/reconcile` (lines 649–653).<br>- **Tests**: `test_r12_p2_1_operation_id_max_length_422_and_zero_unresolved_rows_pg15` (`test_r12_consent_receipt_and_unresolved_ops.py:1204-1276`) verifies 121-char and 140-char keys return `422 INVALID_OPERATION_ID` on all 4 endpoints with 0 unresolved rows and 0 downstream side effects. |
| **P3-1** | Constant-time `authSessionBinding` comparison & Bearer-before-cookie fallback precedence | **CLOSED** | - `_auth_session_binding_matches` using `hmac.compare_digest` (`ui_customization_v2.py:282-287`) applied at all 4 store checks (`ui_customization_v2.py:2649, 2734, 4751, 4878`).<br>- `_derive_auth_session_binding` (`ui_customization_v2_routes.py:95-105`) now checks `Authorization: Bearer` (lines 95–100) before `aiagent_session` cookie (lines 102–105), matching `app.py:682-706`. |
| **P3-2** | `InMemoryUiCustomizationV2Store.lookup_operation_receipt` latest `updatedAt` ordering parity when `extensionId` is omitted | **CLOSED** | - `ui_customization_v2.py:2815-2825` selects the matching guard with the latest `updatedAt` (falling back to `completedAt`/`createdAt`), matching Postgres `ORDER BY updated_at DESC LIMIT 1`.<br>- Covered by `test_r12_p3_2_in_memory_lookup_operation_receipt_returns_latest_updated_at` (`test_r12_consent_receipt_and_unresolved_ops.py:1279-1317`). |
| **P3-3** | `ProductionContextService.compact` background task dispatch order before DB channel check | **OPEN (Info)** | Unchanged in `06c76980e9c99aae096a7e0725c2b7c8dea69fac`; remains a non-blocking minor hardening note (mitigated by deterministic task idempotency key `ctx-compact:{channel_id}:{idempotency_key}`). |

### Verification Run
- Executed `uv run pytest tests/test_r12_consent_receipt_and_unresolved_ops.py -v` in `/working_dir/c_8c4a41c3318841fd/repo/backend`: **2 passed, 6 skipped** (both InMemory tests `test_r12_04_in_memory_unresolved_retention_gc_and_capacity_limit` and `test_r12_p3_2_in_memory_lookup_operation_receipt_returns_latest_updated_at` passed; the 6 PG15 integration tests skip in this sandbox without a live PG15 instance and were audited statically line-by-line).
- Confirmed `git diff --name-only 9c526b89a34b10523b4a36012b5b9d65e938d712..06c76980e9c99aae096a7e0725c2b7c8dea69fac -- backend/migrations/` is empty and no code files were modified during this audit.
