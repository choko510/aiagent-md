# PR #162 — R6 Mandatory Residual Closure Evidence & Package Ledger

- **Audited Base HEAD:** `bb4a6ea97d83a14c1c2e4aaee80c203c0a76634d`
- **Target PR:** `#162` (`integration/be-wave9-final` → `main`)
- **Schema Version:** `58` (`0057_r6_residual_closure` + `0058_r6_memory_and_c_closure`, forward-only; `0001..0056` untouched)

## 1. Package Status Ledger

| Package | Status | Implemented & Verified Production Paths | External Gates (`PARKED_EXTERNAL`) |
|---|---|---|---|
| **R6-A (Memory Completion)** | `CODE_ACCEPTED` | **A-01:** `memory_writer.persist_candidates_to_canonical_memory()` encrypts via `MemoryIngest` (`KeyRing` → `agent.context_artifacts`) and persists into canonical `agent.memory_records` + `agent.memory_index_jobs` (for `MemoryIndexWorker` → `pgvector`).<br>**A-02:** `control.finish_segment(SUCCEEDED)` transactionally enqueues `agent.outbox_messages(topic='memory_extract')` → `OutboxRelay` → `queue.jobs('memory_extract')` → `MemoryExtractionWorker` using `agent.memory_extract_fetch_run_source` (zero claim forgery).<br>**A-03:** `normalize_mem0_raw_output()` handles official `mem0ai==2.2.1` string-array `{"facts": ["..."]}` + markdown-fenced JSON.<br>**A-04:** `0058` `agent.memory_semantic_candidates_owner` + `ModelGateway.retrieve_owner_memory` + `servers.py` `memory.semantic.retrieve` RPC with canonical re-authorization & graceful keyword fallback.<br>**A-05:** `config.py` + `ops.py` conditional production activation unified while preserving all other hard-offs.<br>**A-06:** `completion_routes.py` never trusts client `explicit_human_approved` or `source_revision`. | Real KVM host attestation generation, real external LLM/Embedding APIs. |
| **R6-B (Autonomy Completion)** | `CODE_ACCEPTED` | **B-01:** `RuntimeWorker.run()` automatic startup + periodic goal settlement reconciliation, zero `fake_claim`, DB-verified `agent.runs.status_code`, `FOR UPDATE SKIP LOCKED`, `FAILED` settlement in `_finish`.<br>**B-02:** `0057` `agent.runs.max_cost_micro_usd`, atomic reservation in `Scheduler._tick_persistent_goals` propagated via `create_task_tx`, `ModelGateway._cost_budget_exceeded` enforcement, `agent.run_cost_settlement_summary` 5-state classification (`VERIFIED`/`ESTIMATED`/`UNKNOWN`/`PENDING`/`ZERO_COST`).<br>**B-03:** `eval_interval_seconds`, `cron_expr`, `achievement_criteria_json`, `deadline_bound` 422 validation, `one_shot` non-empty verification, `completed_cycles` only on `SUCCEEDED`. | Real external LLM billing/usage feeds. |
| **R6-C (Remaining Backend Completion)** | `CODE_ACCEPTED` | **C-01:** `MiddlewareChain` (`BEFORE_PLAN`) + `ResultVerifier` (`FINAL`) invoked in `RuntimeWorker.handle`.<br>**C-02:** `BrowserSessionService._operation` enforces Takeover control (`assert_session_agent_allowed`) + `0058` `agent.learned_browser_actions` durable PG table with RLS.<br>**C-03:** `SkillRegistry.record_experience_and_propose` connects `SelfImprovingSkillEngine` (`TaskExperience` → `extract_candidate`).<br>**C-04:** `ArtifactGenerationService.generate` integrates `_inspect_and_repair` hook alongside PG+blob versioning.<br>**C-05:** `AutonomousDevelopmentOrchestrator.run_cycle` invokes `review_preferences` + `perf_guard` gate before `CODE_READY`.<br>**C-06:** `RpcDeviceDispatcher.dispatch_to_device` checks `router` emergency-stop & `handoff_manager` fallback alongside HMAC RPC + Ed25519 receipts.<br>**C-07:** `queue.enqueue` enforces bounded pending queue backpressure (`AIAGENT_QUEUE_MAX_PENDING`) alongside `ResourceGovernor` pressure/recycle/drain.<br>**C-08:** `IntelligenceService.run_radar` connects `discovery_planner` & `event_ordering`. | Real physical devices, real external browser targets, real KVM host. |

## 2. Test-First Acceptance Suite (`tests/test_r6_memory_and_autonomy_pg.py`)

| Test | Pre-Fix Result | Post-Fix Result |
|---|---|---|
| `test_r6a_a03_real_mem0_string_facts_and_fenced_json_normalization` | **FAIL** (`JSONDecodeError`) | **PASS** |
| `test_r6a_a05_ops_conditional_production_activation_preserves_other_hard_offs` | **FAIL** | **PASS** |
| `test_r6a_a06_api_never_trusts_client_explicit_human_approved` | Verified | **PASS** |
| `test_r6a_a02_finish_segment_enqueues_durable_memory_extract_outbox_and_relays_to_queue` | New `0057` durable outbox | **PASS** |
| `test_r6a_a01_a02_memory_extraction_worker_persists_canonical_memory_records_and_index_jobs` | New `0058` canonical PG bridge | **PASS** |
| `test_r6b_b01_b02_b03_automatic_worker_startup_recovery_budget_binding_and_periodic_interval` | **FAIL** (`reserved_micro_usd == 0`) | **PASS** |
| `test_r6b_b02_missing_usage_record_for_billed_attempt_is_pending_not_zero` | New `0057` 5-state summary | **PASS** |
| `test_r6c_c07_queue_backpressure_enforced_when_configured` | New `queue.enqueue` backpressure | **PASS** |
