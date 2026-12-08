# PR #162 — R2 Actual Execution Integration & Call Graph Audit

- **Verdict:** `BACKEND_INCOMPLETE`
- **Merge Recommendation:** `NOT_MERGE_READY` (core R2-1/R2-2/R2-3 authority, durable Feedback->Runtime, Scheduler->Canonical Task, and durable Telegram paths are `WIRED_ACCEPTED`; remaining 14 standalone modules had dead R1 wrappers removed and are honestly tracked as `UNWIRED` until deep runtime execution integration is completed)
- **DB Schema Version:** `54` (`0053_backend_completion_durable` + `0054_r2_authority_and_settlement`; `0001`..`0052` untouched)

## 1. WIRED_ACCEPTED Features (All 8 R2 Criteria Verified on Real PostgreSQL)

1. **Feedback Learning (R2-03 / R2-B)**
   - **Normal Product Entry:** `POST /v1/feedback-learning`, `GET /v1/feedback-learning/resolve`, `POST /v1/feedback-learning/undo`
   - **Composition Root:** `aiagent_api.app.create_app()` -> `build_completion_router()` & `aiagent_runtime.adapter.DeepAgentsRuntime.run_segment()`
   - **Actual Call Site:** `aiagent_api/completion_routes.py` + `aiagent_runtime/adapter.py::_load_feedback_prompt()` -> `extra_system_prompt` -> `build_graph()`
   - **Authority:** Authenticated `Scope` + server-side `validate_scope_ownership()` (same-tenant multi-owner/workspace enforced) + PostgreSQL RLS (`api_tenant`)
   - **Canonical Persistence:** `agent.feedback_learning_entries` (Migration `0053`, CAS version PK)
   - **Product E2E Test:** `test_r2_t02_feedback_injected_into_real_runtime_context_and_removed_on_undo`, `test_r2_t06_t19_same_tenant_multi_owner_isolation_goals_feedback_telegram` -> **PASS**
   - **Status:** `WIRED_ACCEPTED`

2. **Persistent Goals & Automatic Scheduler Dispatch (R2-03 / R2-04 / R2-C)**
   - **Normal Product Entry:** `POST/GET/PATCH /v1/goals*`, `POST /v1/goals/{id}/{pause,resume,cancel}` + automatic `Scheduler.tick()` (no manual heartbeat POST)
   - **Composition Root:** `aiagent_api.app.create_app()` & `aiagent_core.scheduler.Scheduler.tick()`
   - **Actual Call Site:** `aiagent_core/scheduler.py::_tick_persistent_goals()` -> `commands.create_task_tx()` in the SAME PostgreSQL transaction
   - **Authority:** `Scope` + owner/workspace predicates + `scope_active()` + unexpired atomic `lease_token` + `expected_revision` CAS
   - **Canonical Persistence:** `agent.persistent_goals`, `agent.persistent_goal_events`, `agent.persistent_goal_settlements`, `agent.tasks`, `agent.runs`, `agent.outbox_messages`
   - **Recovery:** Expired lease rejection without successor, idempotent settlement, cancel propagation to `agent.tasks`, non-revival of cancelled goal on late settlement
   - **Product E2E Test:** `test_r2_t03_t04_t05_automatic_scheduler_dispatch_canonical_task_lease_expiry_settlement_and_cancel` -> **PASS**
   - **Status:** `WIRED_ACCEPTED`

3. **Durable Telegram Channel (R2-03 / R2-3)**
   - **Normal Product Entry:** `POST /v1/channels/telegram/pairing/{challenge,complete}`, `POST /v1/channels/telegram/inbound`
   - **Composition Root:** `aiagent_api.app.create_app()` -> `build_completion_router()`
   - **Actual Call Site:** `aiagent_api/completion_routes.py::telegram_inbound()` -> `commands.submit_task()` (`/task`) and `commands.cancel()` (`/cancel`)
   - **Authority:** Fail-closed `503` in `production` when `AIAGENT_TELEGRAM_PAIRING_SECRET` unset; single-use expiring HMAC challenge; owner/workspace chat binding; PostgreSQL replay defense
   - **Canonical Persistence:** `agent.telegram_pairing_challenges`, `agent.telegram_pairings`, `agent.telegram_seen_updates`, `agent.tasks`
   - **Product E2E Test:** `test_r2_t10_t20_durable_telegram_task_creation_replay_and_production_fail_closed` -> **PASS**
   - **Status:** `WIRED_ACCEPTED`

4. **Notification Intelligence Outbox Bridge (R2-3)**
   - **Normal Product Entry:** `POST /v1/notifications/evaluate`
   - **Composition Root:** `aiagent_api.app.create_app()` -> `build_completion_router()`
   - **Actual Call Site:** `completion_routes.py::evaluate_notification()` -> `PostgresNotificationDigestStore.enqueue()` -> `notifications.enqueue_notification_tx()` (when `binding_id` supplied; `delivered` stays `False` until `NotificationDeliveryWorker` receipt)
   - **Canonical Persistence:** `agent.notification_digest_queue` + `agent.notification_intents`
   - **Status:** `WIRED_ACCEPTED` (live HTTP transport receipt test pending in R2-T09)

## 2. Honestly Reclassified `UNWIRED` / `COMPONENT_VERIFIED` Modules (11 Dead R1 Wrappers Removed)
All 11 dead R1 factory functions/wrapper classes were deleted. The following standalone modules remain `COMPONENT` verified with unit/component tests, and are honestly marked **`UNWIRED`** until integrated into real worker/orchestrator execution loops:
- `aiagent_runtime.{planner,subagent,outcome_check,middleware,pipelines}`
- `aiagent_browser.{learned_actions,jev_adapter,takeover_controller}`
- `aiagent_skills.self_improvement`
- `aiagent_intelligence.autonomous_radar`
- `aiagent_web_extraction.search_and_adapters`
- `aiagent_artifact_generation.versioning_and_deckcraft`
- `aiagent_development.advanced_factory`
- `aiagent_gateways.device_routing`
- `aiagent_core.{resource_governor,recovery_observability}` (existing canonical `aiagent_core.resources.ResourceGovernor` remains wired in `RuntimeWorker`)

## 3. External Gates (`PARKED_EXTERNAL`)
- `BE-24` (Lightpanda binary), `BE-30..32,36` (live commercial API credentials), `BE-54` (physical Windows/Android/USB devices), `BE-55` (`/dev/kvm` 2VM host), `BE-60` (24h/72h staging soak).
