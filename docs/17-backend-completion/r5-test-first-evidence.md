# PR #162 — R5 Test-First Product Execution Closure Evidence

- **Audited Base HEAD:** `9a04a883bde9d110f4c84ac880458aa22783dae0`
- **Target PR:** `#162` (`integration/be-wave9-final` → `main`)
- **Schema Version:** `56` (`0056_r5_unknown_usage_guard`, forward-only; `0001..0055` untouched)
- **Method:** Test-First Acceptance Harness (`backend/tests/test_r5_test_first_acceptance_pg.py`) written and executed **before** production edits to capture pre-fix FAIL evidence, then fixed without weakening assertions.

## 1. Pre-Fix FAIL → Post-Fix PASS Evidence

| Acceptance Test (`tests/test_r5_test_first_acceptance_pg.py`) | Pre-Fix Result | Exact Pre-Fix Failure | Post-Fix Result | Production Fix |
|---|---|---|---|---|
| `test_r5_1_production_activation_rejects_forged_expired_and_weak_configs` | **FAIL** (`9a04a883`) | `AssertionError: forged minimal {'verified': true} attestation must be rejected (assert True is False)` | **PASS** | `aiagent_core/config.py`: validates all 4 `REQUIRED_ATTESTATION` keys (`is True`), non-expired `expiresAt`, 32-byte base64/hex encryption key, positive integer `AIAGENT_RUN_MAX_MICRO_USD`, `http://`/`https://` endpoints, `MEM0_TELEMETRY=false`, and operator opt-in. `aiagent_memory/mem0_adapter.py`: delegates default availability decision to `aiagent_core.config.semantic_memory_availability_decision`. |
| `test_r5_2_runtime_worker_autonomous_post_task_memory_extraction_via_model_gateway` | **FAIL** (`d81115f9`) | `AssertionError: RuntimeWorker must automatically invoke ModelGateway for post-task extraction (assert 0 == 1)` | **PASS** | `aiagent_runtime/worker.py`: `_run_post_task_memory_extraction()` invoked automatically on `FINAL` outcome before `_finish()` while `claim` is live & fenced; checks `config.memory_extraction_availability_decision()` + canonical `agent.memory_consent_granted(...)`, calls `ModelGateway` `model.complete` on `stream='subagent:memory_extract'` with pinned `mem0ai==2.2.1` prompt, filters via `ManagedMem0Extractor`, and persists consented facts to PostgreSQL. |
| `test_r5_3_memory_extract_rejects_unverified_source_ref` | **FAIL** (`9a04a883`) | `AssertionError: unverified source_ref must not be saved as trusted memory (assert 1 == 0)` | **PASS** | `aiagent_api/completion_routes.py`: removed hardcoded `trusted_source=True`; verifies `source_ref` is a valid UUID owned by `(tenant_id, owner_user_id, workspace_id)` in `agent.tasks` before granting `trusted_source=True`. |
| `test_r5_4_goal_crash_reconciliation_unknown_usage_and_failed_run_not_counted` | **FAIL** (`9a04a883`) | `AssertionError: reconciliation must clear active_task_id after SIGKILL` | **PASS** | `0056_r5_unknown_usage_guard` (`agent.run_has_unknown_usage` SECURITY DEFINER) + `aiagent_runtime/worker.py`: defers settlement to `persistent_goal_pending_settlements` when `UNKNOWN` usage exists; increments `completed_cycles` only on `SUCCEEDED`; discovers SIGKILL-orphaned terminal runs directly via `JOIN agent.runs` in `reconcile_pending_goal_settlements()`. |

## 2. CI Regression Repair (`409 MEMORY_RESTORE_RECONCILIATION_REQUIRED`)

- Root cause on `9a04a883` CI run `47674999574`: `test_r3_mem0_and_autonomy_pg.py::test_m0_t02_through_t19...` and `test_r4_real_mem0_and_goal_closure_pg.py::test_r4_mt01_mt07_mt08...` used the session-scoped `pg` fixture whose `restore_incarnation` was incremented by earlier restore tests.
- Fix: switched both consent-granting tests to the isolated `memory_pg` fixture and supplied real owned `agent.tasks` UUIDs for `source_ref` (aligned with R5-3).

## 3. Classification Table (R5-5)

| Area / Requirement | Classification | Evidence / Boundary Note |
|---|---|---|
| R5-1 Production Activation Fail-Closed (`config.py`, `mem0_adapter.py`) | `PASS_SERVICE_INTEGRATION` | Verified negative cases (forged JSON, empty, invalid JSON, expired `expiresAt`, weak key, zero/non-numeric budget, invalid URL, `MEM0_TELEMETRY=true`, missing opt-in) + unified decision path. |
| R5-2 Autonomous Post-Task Extraction (`RuntimeWorker` → `ModelGateway` → `ManagedMem0Extractor` → PG) | `PASS_PRODUCT_E2E` | Verified via `POST /v1/tasks` → `OutboxRelay` → `QueuePort` → `RuntimeWorker.handle()` → `ModelGateway` (`stream='subagent:memory_extract'`) → PostgreSQL → `/v1/memory/managed/retrieve` (with zero helper extract API calls), plus no-consent fail-closed negative test. |
| R5-3 Memory Authority (`completion_routes.py`, `agent.memory_consents`, `agent.tasks`) | `PASS_PRODUCT_E2E` | Verified via FastAPI + PostgreSQL RLS: client `consent_granted` spoof rejected, unowned `source_ref` rejected, owned Task + canonical consent persisted and injected into `DeepAgentsRuntime`. |
| R5-4 Durable Goal Budget, SIGKILL Reconciliation & `UNKNOWN` Usage Guard (`worker.py`, `0056`) | `PASS_PRODUCT_E2E` | Verified via FastAPI `/v1/goals` + `Scheduler.tick()` + `control.finish_segment` + `RuntimeWorker.reconcile_pending_goal_settlements()` on PostgreSQL. |
| Real KVM Host / Real External LLM / Real External Telegram / Real Physical Devices | `PARKED_EXTERNAL` | External environment dependencies intentionally mocked at allowed fixture boundaries. |
