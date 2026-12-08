# PR #162 — R8 Final Executable Acceptance Evidence

- **Audited Base HEAD:** `fdca86b6f1ee211c6132c2b3b82cc69840575a2f`
- **Target PR:** `#162` (`integration/be-wave9-final` → `main`)
- **Schema Version:** `60` (`0060_r8_idempotent_memory_commit`, forward-only; `0001..0059` untouched)

## 1. P1-01..P1-05 Closure Matrix

| Item | Defect on `fdca86b6` | Concrete Fix | Classification | Acceptance Test (`tests/test_r8_final_executable_acceptance_pg.py`) |
|---|---|---|---|---|
| **P1-01** | `servers.py::main_model` instantiated `MemoryExtractionWorker` without `complete_fn` (always nacked as `EXTRACTION_PROVIDER_UNCONFIGURED`). | Added `ModelGateway.complete_background_extraction_sync` + `servers.build_memory_extraction_worker(db, gw, ingest)` wired directly into `servers.py::main_model`. | `PASS_PRODUCT_E2E` | `test_r8_p1_01_p1_04_composition_root_extraction_worker_idempotency_and_autosave_off_zero_llm` |
| **P1-02** | `ops.py::start_services` forced `AIAGENT_MEMORY_AUTOSAVE_ENABLED="0"` unconditionally; `config.py` rejected Compose `tcp:model-gateway:7101` & `unix:/...` formats. | `ops.py::start_services` aligns autosave with `config.semantic_autosave_availability_decision`; `config.py::_is_valid_http_endpoint` accepts `tcp:host:port` & `unix:/path`. | `PASS_SERVICE_INTEGRATION` | `test_r8_p1_02_compose_tcp_endpoint_format_and_ops_conditional_autosave` |
| **P1-03** | `ModelGateway.retrieve_owner_memory` returned empty `[]` when embedding provider was missing or returned empty vector. | Unified `_authorized_keyword_fallback` decrypting authorized `agent.memory_owner_fetch_authorized_ciphertexts` rows with CJK/ASCII keyword scoring on every fallback branch + `forbid_secrets` & `FAKE_EMBEDDING_PRODUCTION_DISABLED`. | `PASS_PRODUCT_E2E` | `test_r8_p1_03_retrieve_owner_memory_real_keyword_fallback_when_embedding_missing` |
| **P1-04** | `agent.memory_extract_commit_canonical` could insert duplicate `agent.memory_records` on crash-after-commit-before-ACK; autosave-OFF still invoked LLM. | Added `0060` `agent.memory_extraction_idempotency` + `agent.memory_extract_commit_canonical_idempotent`; `MemoryExtractionWorker` skips LLM call when `not autosave_ok` (`SKIP_AUTOSAVE_DISABLED`). | `PASS_PRODUCT_E2E` | `test_r8_p1_01_p1_04_composition_root_extraction_worker_idempotency_and_autosave_off_zero_llm` |
| **P1-05** | `RuntimeWorker._settle_persistent_goal_verified` overwrote cron goal `next_eval_at` with fixed interval; empty `expectedSubstring` auto-completed `one_shot`. | Preserved `next_after(cron_expr, "UTC", now_utc)` on settlement; rejected malformed/empty `achievement_criteria_json`. | `PASS_PRODUCT_E2E` | `test_r8_p1_05_cron_next_eval_preserved_and_empty_criteria_rejected` |

## 2. External Gates (`PARKED_EXTERNAL`)

- Real KVM host attestation generation (`/dev/kvm` separate guest kernel).
- Real external LLM / Embedding API network calls & billing feeds.
- Real physical devices & external browser targets.
