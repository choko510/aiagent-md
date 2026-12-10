# Independent Security & Correctness Review — HF-02 (Authoritative Reconciliation Safety)

- **Round 1 Commit**: `86de1cbf3f3a96d732361adb2a5dc9af3290474b` (`CHANGES_REQUESTED`: P0 = 0 | P1 = 1 | P2 = 1 | P3 = 2)
- **Round 2 HEAD Commit**: `d6065efee9465a8c13eb36394b3afa7c078f2c86` (diff `86de1cbf3f3a96d732361adb2a5dc9af3290474b..d6065efee9465a8c13eb36394b3afa7c078f2c86`)
- **Scope Audited**:
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py`
  - `backend/packages/api/src/aiagent_api/ui_customization_v2_routes.py`
  - `backend/tests/test_r12_consent_receipt_and_unresolved_ops.py`
  - `backend/migrations/0001`–`0066` (verified untouched across both commits)
- **Round 2 Open Findings**: **P0 = 0 | P1 = 0 | P2 = 0 | P3 = 0**
- **Final Verdict**: **`APPROVE`**

---

## Round 2 Remediation Verification (`d6065efee9465a8c13eb36394b3afa7c078f2c86`)

| Round 1 Finding | Status | Verification Evidence |
|---|---|---|
| **[P1]** Broken SQL `ESCAPE '\'` (`ESCAPE ''`) in `PostgresUiCustomizationV2Store.lookup_downstream_side_effects` | **RESOLVED** | `ui_customization_v2.py:5663–5676` now escapes `!`, `%`, `_` with `!` (`op_id.replace("!", "!!").replace("%", "!%").replace("_", "!_")`) and executes `AND operation_key LIKE %s ESCAPE '!'`. Verified in PG15 test with `op_full = f"op_hf02_full%100_{secrets.token_hex(4)}"` (`test_r12_consent_receipt_and_unresolved_ops.py:1914`). |
| **[P2]** Overly broad `OR operation_key = %s` fallback without `operation_name` filter in `lookup_downstream_side_effects` | **RESOLVED** | `ui_customization_v2.py:5671–5677` removes `OR operation_key = %s` and filters `AND operation_name = 'task.submit'` (matching `commands.py:286`). Verified by negative PG15 test inserting an unrelated `memory.write` row with bare `op_rev` (`test_r12_consent_receipt_and_unresolved_ops.py:2048–2078`). |
| **[P3-1]** Direct store `reconcile_idempotency_record` did not require non-empty `non_execution_proof` for `OUTCOME_UNKNOWN` | **RESOLVED** | Both `InMemoryUiCustomizationV2Store.reconcile_idempotency_record` (`ui_customization_v2.py:3131`) and `PostgresUiCustomizationV2Store.reconcile_idempotency_record` (`:5502`) now uniformly enforce `if not proven_not_executed or not has_proof_payload:`. Covered by PG15 regression check (`test_r12_consent_receipt_and_unresolved_ops.py:1188–1198`). |
| **[P3-2]** Stale docstring reference to `IN_PROGRESS_RECONCILE_MIN_AGE_S` and missing reverse partial-commit / wildcard `operationId` tests | **RESOLVED** | Docstring updated (`test_r12_consent_receipt_and_unresolved_ops.py:1051–1052`); reverse partial commit (`compact_summary_message` `COMMITTED` + `compact_task` `ABSENT`), unrelated `memory.write` negative check, and `_`/`%` `operationId` cases added (`:1914`, `:2013–2078`). |

---

## HF-02 Requirements Verification Matrix (Final — `d6065efee9465a8c13eb36394b3afa7c078f2c86`)

| Requirement | Status | Evidence / Notes |
|---|---|---|
| Age alone (`>= 30s`) never transitions `IN_PROGRESS` to `RECONCILED_NOT_EXECUTED` | **PASS** | `IN_PROGRESS_RECONCILE_MIN_AGE_S` removed (`ui_customization_v2.py:242–248`); neither store uses elapsed time in `reconcile_idempotency_record` (`:3051–3161`, `:5426–5551`). |
| Absence distinguished from authoritative non-execution proof; `markNotExecutedIfAbsent` without proof stays `STILL_UNRESOLVED` | **PASS** | `ui_customization_v2_routes.py:656` preserves strict boolean parsing; `CapabilityDispatcherV2.reconcile_unresolved_operation` ignores `mark_not_executed_if_absent` (`:6700`) and returns `reconciliationStatus="STILL_UNRESOLVED"`, `nonExecutionProofRequired=True`, `reason="ABSENCE_IS_NOT_PROOF_OF_NON_EXECUTION"` (`:6905–6911`). |
| Lease (`leaseToken`), generation (`executionGeneration`), and fencing (`fenced`) block stale/delayed workers across `complete`, `mark_outcome_unknown`, and `release` | **PASS** | `acquire_idempotency` mints `leaseToken=uuid7()`, `executionGeneration=1`, `fenced=False` (`:2926–2943`, `:5131–5146`). `reconcile_idempotency_record` verifies `expected_generation` under lock / `FOR UPDATE`, bumps `executionGeneration`, and sets `fenced=True` (`:3094–3154`, `:5473–5524`). All worker mutators enforce state, `fenced is True`, and `_lease_matches` (`:311–325`, `:2969–2974`, `:3023–3028`, `:3179–3182`, `:5300–5305`, `:5381–5386`, `:5757–5760`). `execute()` threads lease/generation and maps fenced completion to authoritative `COMPLETED` replay or `409 STALE_EXECUTION_LEASE` (`:7127–7134`, `:7314–7349`). |
| Multi-side-effect operations (`context.compact.run`: `agent.ui_messages` + `agent.api_idempotency`) verify all side effects; partial commits stay `PARTIAL_SIDE_EFFECTS_UNRESOLVED` | **PASS** | `lookup_downstream_side_effects` (`:5643–5719`) inspects both `agent.ui_messages` (`compact:<op_id>`) and `agent.api_idempotency` (`operation_name = 'task.submit' AND operation_key LIKE 'ctx-compact:%:<escaped_op>' ESCAPE '!'`). Partial commits in either direction remain `PARTIAL_SIDE_EFFECTS_UNRESOLVED` (`:6879–6884`). |
| Real PG15 tests cover `>30s` running worker + concurrent reconcile, delayed completion/error/release fencing, disconnect/`OUTCOME_UNKNOWN`, and multi-side-effect reconciliation | **PASS** | Full coverage across `test_r12_p1_1` (`:1043–1211`) and the four HF-02 PG15 tests (`:1436–2079`). |
| Zero changes to `backend/migrations/0001`–`0066` | **PASS** | Verified empty migration diff across both `86de1cbf` and `d6065efe`. |
