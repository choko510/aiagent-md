# PR #162 — R9 Actual Service Startup & Final Closure Acceptance Evidence

- **Audited Base HEAD:** `56da7b6341fcbd736b0d2bd2095bf254644891b8`
- **Target PR:** `#162` (`integration/be-wave9-final` → `main`)
- **Schema Version:** `61` (`0061_r9_extraction_idempotency_and_authority`, forward-only; `0001..0060` untouched)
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

After moving `build_memory_extraction_worker` ahead of `main_model` / `if __name__ == "__main__":` and fixing unlimited cgroup fallback in `resources.py`, all 5 real OS subprocesses started under their respective least-privilege PostgreSQL roles and returned `HTTP 200 {"ready": true, ...}`:

| Service Process | Module Command | DB Role | `/readyz` Status |
|---|---|---|---|
| Model Gateway | `python -m aiagent_gateways.servers model` | `aiagent_model_gateway` | `200 {"ready": true, "checks": {"resources": "normal", "database": "ok", "providers": "ok"}}` |
| Tool Gateway | `python -m aiagent_gateways.servers tool` | `aiagent_tool_gateway` | `200 {"ready": true, ...}` |
| Outbox Relay & Scheduler | `python -m aiagent_core.relay_main` | `aiagent_relay` | `200 {"ready": true, ...}` (including post-restart recovery) |
| Runtime Worker | `python -m aiagent_runtime.worker` | `aiagent_runtime` + `aiagent_checkpointer` | `200 {"ready": true, ...}` |
| API Server | `python -m aiagent_api.app` | `aiagent_api` | `200 {"ready": true, ...}` |

## 2. R9-01..R9-05 Closure Matrix & Strict Test Classification

| Item | Defect Addressed | Concrete Fix | Classification | Verified Test |
|---|---|---|---|---|
| **R9-01** | `servers.py` defined `build_memory_extraction_worker` after `if __name__ == "__main__":` (`NameError` on real startup); `memory.semantic.retrieve` excluded `runtime` caller. | Moved `build_memory_extraction_worker` before `main_model`; expanded `memory.semantic.retrieve` allowed callers to `{"api", "runtime"}`; added unlimited cgroup fallback in `resources.py::_compute_usage_ratio`. | `PASS_PRODUCT_E2E` | `test_r9_e2e_a_actual_five_services_memory_lifecycle_and_revocation` |
| **R9-02** | `complete_background_extraction_sync` bypassed ModelGateway authorization/governor/attempts/cost ledger and used wrong message key (`"role"`) & event attr (`.kind`); `retrieve_owner_memory` omitted decryption hydration on `pgvector_semantic` and mis-called `provider.embed`. | Added `BackgroundExtractionUnknownError`; integrated `forbid_secrets`, DB `scope_active`/`memory_consent_granted('managed_mem0')`, `self.consent`, `routes`/`_breaker`/`require_provider_hard_cap`, `require_known_rates`, `daily_micro_usd_limit` (`agent.cost_usage_records`), `governor.admit("embedding")` / `governor.release(gov_lease)`, `agent.model_attempts` (`stream='background:memory_extract'`, `run_lease_epoch=0`), `provider.stream(..., [{"kind": "user", ...}])`, `.type`/`.kind` event handling, and `agent.cost_usage_records` (`model_memory_extract_tokens`). Hydrated decrypted `text` via `_decrypt_authorized_memory_texts` in `retrieve_owner_memory`. | `PASS_PRODUCT_E2E` | `test_r9_e2e_a_actual_five_services_memory_lifecycle_and_revocation` |
| **R9-03** | Runtime did not inject canonical owner memories into `extra_system_prompt`; `POST /v1/memory/managed/retrieve` had dual authority against `feedback_learning`. | Added `DeepAgentsRuntime._load_canonical_memory_prompt` calling `memory.semantic.retrieve` into `extra_system_prompt`; unified `POST /v1/memory/managed/retrieve` onto ModelGateway RPC `memory.semantic.retrieve` (`authority: "canonical_memory"`). | `PASS_PRODUCT_E2E` | `test_r9_e2e_a_actual_five_services_memory_lifecycle_and_revocation` |
| **R9-04** | Extraction worker lacked durable execution state machine (`IN_FLIGHT`/`EXTRACTED`/`UNKNOWN`/`COMPLETED`) and advisory-locked concurrent commit protection. | Added Migration `0061`: `agent.memory_extraction_executions`, `agent.memory_extract_acquire_execution`, `agent.memory_extract_record_execution_state`, advisory-locked `agent.memory_extract_commit_canonical_idempotent`, least-privilege `GRANT`s, and `search_path = pg_catalog, agent, public` on pgvector `SECURITY DEFINER` routines. Wired `MemoryExtractionWorker.run_once()` with pre-commit re-verification and `UNKNOWN` parking. | `PASS_SERVICE_INTEGRATION` | `test_r9_04_concurrent_commit_reuse_extracted_and_unknown_park` |
| **R9-05 (E2E-A)** | Full 5-service actual OS subprocess memory lifecycle + upstream HTTP system context verification + revocation exclusion. | Consent (`managed_mem0` + `fake`) → Task A (`POST /v1/tasks`) → real RuntimeWorker → real OutboxRelay → real MemoryExtractionWorker (`model_attempts` `stream='background:memory_extract'`, `run_lease_epoch=0`, `COMPLETED`, `cost_usage_records` `model_memory_extract_tokens`) → pgvector `agent.memory_semantic_vectors` → `POST /v1/memory/managed/retrieve` (`authority=="canonical_memory"`) → Task B (upstream HTTP fixture verified system prompt contained extracted fact) → `DELETE /v1/tasks/{task_a_id}/memory/{memory_id}` → Task C (upstream HTTP fixture verified revoked fact excluded). | `PASS_PRODUCT_E2E` | `test_r9_e2e_a_actual_five_services_memory_lifecycle_and_revocation` |
| **R9-05 (E2E-B)** | Full 5-service periodic cron goal + real Scheduler + RuntimeWorker + Cost Ledger + `relay_main` OS subprocess stop/restart. | `POST /v1/goals` (`goal_kind="periodic"`, `cron_expr="*/5 * * * *"`, `budget_micro_usd=500000`) → Cycle 1 completed with future `next_eval_at` preserved → `relay_main` terminated & restarted → `/readyz` 200 → Cycle 2 completed with distinct task & cost ledger rows. | `PASS_PRODUCT_E2E` | `test_r9_e2e_b_actual_five_services_periodic_goal_restart_and_ledger` |
| **E2E-C (Existing)** | Browser, Device, Skill, Development, and Security/Reliability surfaces. | Verified via existing PostgreSQL & component suites: `test_r7_execution_closure_pg.py`, `test_wave8_security_reliability.py`, `test_combined_pg.py`, `test_combined_surface.py` (plus `test_r8_final_executable_acceptance_pg.py`). | `PASS_SERVICE_INTEGRATION` / `PASS_COMPONENT` | 22/22 passed alongside 3/3 new R9 tests (25/25 total) |

## 3. Local Verification Summary

- `pytest -v tests/test_r9_actual_service_e2e_pg.py tests/test_r8_final_executable_acceptance_pg.py tests/test_r7_execution_closure_pg.py tests/test_wave8_security_reliability.py tests/test_combined_pg.py tests/test_combined_surface.py`: **25 passed, 0 failed** (PostgreSQL 15.20 + pgvector 0.8.0)
- `ruff check .`: **All checks passed!**
- `ruff format --check .`: **616 files already formatted**
- `mypy --config-file pyproject.toml packages/*/src ../deploy/kvm`: **Success: no issues found in 352 source files**

## 4. Remaining External Gates (`PARKED_EXTERNAL`)

No internal backend defects remain. Only external hardware/credential/soak gates remain outside sandbox/hosted CI:
1. Real KVM host attestation (`/dev/kvm` separate guest kernel, `BE-55`).
2. Physical Windows/Android/USB devices (`BE-54`).
3. Live commercial API credentials (OpenAI/Anthropic/Gemini/Amazon/Keepa/X/Hotel/Telegram, `BE-30..32, BE-36`).
4. Lightpanda binary availability (`BE-24`).
5. Dedicated 24h/72h production soak host (`BE-60`).

**Final Verdict:** `BACKEND_CODE_ACCEPTED_WITH_EXTERNAL_GATES / MERGE_READY_WITH_EXPLICIT_GATES`
