# PR #162 — R9 Actual Service Startup & Final Safety Hotfix Acceptance Evidence

- **R9 Base HEAD:** `56da7b6341fcbd736b0d2bd2095bf254644891b8`
- **Final Safety Hotfix Base HEAD:** `37b249f19c555baa18b3ae7e3e69667a6a28c310`
- **Target PR:** `#162` (`integration/be-wave9-final` → `main`)
- **Schema Version:** `62` (`0061_r9_extraction_idempotency_and_authority` + `0062_r9_final_safety_hotfix`, forward-only; `0001..0061` untouched in hotfix)
- **Local Verification Runtime:** PostgreSQL 15.20 + `pgvector` 0.8.0 (`127.0.0.1:5432`), Python 3.13.18 (`backend/.venv`)

## 1. Pre-Fix Actual Service Startup Defect Reproduction (R9-01)

Before any code modifications on `56da7b6341fcbd736b0d2bd2095bf254644891b8`, running `python -m aiagent_core.migrate up` (schema `60`) followed by starting the real Model Gateway process as least-privilege role `aiagent_model_gateway` with `AIAGENT_PROFILE=development`, `AIAGENT_MEMORY_SEMANTIC_ENABLED=1`, `AIAGENT_MEMORY_EXTRACTION_ENABLED=1`, and `AIAGENT_MEMORY_AUTOSAVE_ENABLED=1` reproduced the exact startup crash:

```text
Traceback (most recent call last):
  File "<frozen runpy>", line 203, in _run_module_as_main
  File "<frozen runpy>", line 88, in _run_code
  File ".../backend/packages/gateways/src/aiagent_gateways/servers.py", line 1248, in <module>
    {"model": main_model, "tool": main_tool}[sys.argv[1]]()
  File ".../backend/packages/gateways/src/aiagent_gateways/servers.py", line 1122, in main_model
    extract_worker = build_memory_extraction_worker(db, gw, ingest, worker_id=f"mem0-extract-{os.getpid()}")
                     ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
NameError: name 'build_memory_extraction_worker' is not defined
```

### Post-Fix Actual Service `/readyz` Verification

All 5 real OS subprocesses started under their respective least-privilege PostgreSQL roles and returned `HTTP 200 {"ready": true, ...}`:

| Service Process | Module Command | DB Role | `/readyz` Status |
|---|---|---|---|
| Model Gateway | `python -m aiagent_gateways.servers model` | `aiagent_model_gateway` | `200 {"ready": true, "checks": {"resources": "normal", "database": "ok", "providers": "ok"}}` |
| Tool Gateway | `python -m aiagent_gateways.servers tool` | `aiagent_tool_gateway` | `200 {"ready": true, ...}` |
| Outbox Relay & Scheduler | `python -m aiagent_core.relay_main` | `aiagent_relay` | `200 {"ready": true, ...}` (including post-restart recovery) |
| Runtime Worker | `python -m aiagent_runtime.worker` | `aiagent_runtime` + `aiagent_checkpointer` | `200 {"ready": true, ...}` |
| API Server | `python -m aiagent_api.app` | `aiagent_api` | `200 {"ready": true, ...}` |

## 2. R9-01..R9-05 & Final Safety Hotfix Closure Matrix

| Item | Concrete Fix | Classification | Verified Test (`tests/test_r9_actual_service_e2e_pg.py`) |
|---|---|---|---|
| **R9-01** | Moved `build_memory_extraction_worker` before `main_model`; expanded `memory.semantic.retrieve` to `{"api", "runtime"}`; fixed unlimited cgroup fallback in `resources.py`. | `PASS_PRODUCT_E2E` | `test_r9_e2e_a_actual_five_services_memory_lifecycle_and_revocation` |
| **R9-02** | Added `BackgroundExtractionUnknownError`; integrated `complete_background_extraction_sync` with ModelGateway authorization/governor/attempts/cost ledger; hydrated decrypted `text` in `retrieve_owner_memory`. | `PASS_PRODUCT_E2E` | `test_r9_e2e_a_actual_five_services_memory_lifecycle_and_revocation` |
| **R9-03** | Added `DeepAgentsRuntime._load_canonical_memory_prompt`; unified `POST /v1/memory/managed/retrieve` onto `memory.semantic.retrieve` (`authority: "canonical_memory"`). | `PASS_PRODUCT_E2E` | `test_r9_e2e_a_actual_five_services_memory_lifecycle_and_revocation` |
| **R9-04** | Migration `0061`: durable execution state machine, advisory-locked `memory_extract_commit_canonical_idempotent`, least-privilege `GRANT`s, pgvector `search_path`. | `PASS_SERVICE_INTEGRATION` | `test_r9_04_concurrent_commit_reuse_extracted_and_unknown_park` |
| **R9-05 (E2E-A)** | 5-service OS subprocess memory lifecycle (Consent → Task A → Relay → Extraction → pgvector → Retrieve → Task B upstream HTTP injection → Revoke → Task C upstream HTTP exclusion). | `PASS_PRODUCT_E2E` | `test_r9_e2e_a_actual_five_services_memory_lifecycle_and_revocation` |
| **R9-05 (E2E-B)** | 5-service periodic cron goal (`*/5 * * * *`) → Cycle 1 + `next_eval_at` preservation → `relay_main` OS subprocess restart → Cycle 2 + Cost Ledger verification. | `PASS_PRODUCT_E2E` | `test_r9_e2e_b_actual_five_services_periodic_goal_restart_and_ledger` |
| **Hotfix 1: Extraction Data Protection** | Migration `0062` (`CHECK (facts_json IS NULL)` + `facts_key_id/nonce/ciphertext/expires_at`). Pre-persistence secret/injection/NOOP filtering via `ManagedMem0Extractor`, AES-GCM encryption via existing `KeyRing`, guaranteed erasure on `COMPLETED`, `managed_mem0` consent revoke (`memory_extract_purge_owner_facts`), and retention expiry (`memory_extract_purge_expired_facts`), while preserving 0-LLM `REUSE_EXTRACTED` recovery. | `PASS_SERVICE_INTEGRATION` | `test_r9_hotfix1_extraction_data_protection_encryption_filtering_and_erasure` |
| **Hotfix 2: Crash-Safe Extraction** | Migration `0062`: `DISPATCHED` state recorded before provider HTTP send (`on_dispatch` + `model_attempts.status_code='STREAMING'`). Expired `DISPATCHED` transitions to `UNKNOWN` (`PARK_UNKNOWN`, 0 provider resends) with `UNKNOWN` cost record; expired unsent `IN_FLIGHT` retries safely; `EXTRACTED` enforces active lease & `worker_id` fence (`BUSY_IN_FLIGHT`). Verified with real OS subprocess `SIGKILL` after provider POST arrival. | `PASS_SERVICE_INTEGRATION` | `test_r9_hotfix2_crash_safe_extraction_sigkill_after_send_and_extracted_lease_fence` |
| **Hotfix 3: Background Cost Enforcement** | Migration `0062`: atomic `agent.background_cost_reserve` / `agent.background_cost_settle` using existing `agent.cost_usage_records` and `agent.persistent_goals` (no independent billing platform). Enforces pre-send reservation, `persistent_goals` budget & terminal-goal freeze (`TERMINAL_GOAL_BUDGET_FROZEN`), explicit `AIAGENT_MEMORY_DAILY_MICRO_USD_LIMIT`, `UNKNOWN` cost parking, semantic search budget fallback, and concurrent 4-thread barrier overspend prevention. | `PASS_SERVICE_INTEGRATION` | `test_r9_hotfix3_background_cost_enforcement_goal_memory_terminal_unknown_and_concurrency` |

## 3. E2E-C Coverage & Explicit Unverified Items

Existing backend tests executed in this campaign (`test_r7_execution_closure_pg.py`, `test_r8_final_executable_acceptance_pg.py`, `test_wave8_security_reliability.py`, `test_combined_pg.py`, `test_combined_surface.py`) verify PostgreSQL persistence, role grants, migration roundtrips, learned browser action storage, skill signature rejection, and fail-closed production preflight (`22/22 passed`).

The following **E2E-C items remain UNVERIFIED in this sandbox/CI environment** and are explicitly NOT claimed as complete:
- **Real Browser Automation E2E against live external websites / Lightpanda binary** (`BE-24`, `PARKED_EXTERNAL`).
- **Physical Device Gateway E2E** on real Windows / Android / USB host hardware (`BE-54`, `PARKED_EXTERNAL`).
- **Two-VM KVM Hypervisor & Real Guest Kernel Attestation E2E** (`/dev/kvm` unavailable in sandbox/hosted CI, `BE-55`, `PARKED_EXTERNAL`).
- **Live Commercial External Provider APIs & Billing Feeds** (OpenAI/Anthropic/Gemini/Amazon/Keepa/X/Hotel/Telegram real credentials, `BE-30..32`, `BE-36`, `PARKED_EXTERNAL`).
- **24h / 72h Production Soak & Long-Horizon Stability Verification** (`BE-60`, `PARKED_EXTERNAL`).

## 4. Local Verification Summary

- `pytest -v tests/test_r9_actual_service_e2e_pg.py tests/test_r8_final_executable_acceptance_pg.py tests/test_r7_execution_closure_pg.py tests/test_wave8_security_reliability.py tests/test_combined_pg.py tests/test_combined_surface.py`: **28 passed, 0 failed** (PostgreSQL 15.20 + `pgvector` 0.8.0)
- `ruff check .`: **All checks passed!**
- `ruff format --check .`: **616 files already formatted**
- `mypy --config-file pyproject.toml packages/*/src ../deploy/kvm`: **Success: no issues found in 352 source files**

**Final Verdict:** `BACKEND_CODE_ACCEPTED_WITH_EXTERNAL_GATES / MERGE_READY_WITH_EXPLICIT_GATES`
