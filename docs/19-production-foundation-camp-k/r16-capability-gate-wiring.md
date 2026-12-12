# R16-06: Production Capability Gate Wiring & SPEC-AUDIT-01 Alignment

- **Campaign / Task**: `CAMP-K` / `R16-06` (`integration/production-foundation-k1`)
- **SPEC-AUDIT-01 Baseline**: `8dacdc11a69049af098524333dccd3bba6a4b715:docs/18-specification-product-audit/development-campaigns.md` & `findings.json`
- **Covered Findings**: `SPEC-GAP-0108`, `SPEC-GAP-0109`, `SPEC-GAP-0115`

## 1. Architecture & Responsibility Boundary

`backend/packages/core/src/aiagent_core/capability_gate.py` is the unified control-plane policy evaluator and fail-closed enforcement layer (`evaluate_capability()`, `require_capability()`, `assert_capability_enabled()`, `CapabilityDeniedError`, `capability_matrix()`). It does **not** replace or weaken domain-specific safety gates; instead it composes with them:

1. **No static `production_ready` runtime bypass**: The static `"production_ready"` category has been removed and replaced by `"live_runtime_gated"`. Shipped subsystems from merged PRs (`x_connector_v2` PR #172, `kanaria_asr_worker` PR #175, `universal_connectivity` PR #177) now evaluate live environment flags and live runtime prerequisites on every call rather than returning static `allowed=True`.
2. **Delegation to existing subsystem safety gates**:
   - **X Connector 2.0 (PR #172)**: `capability_gate` checks live kill-switch (`AIAGENT_X_CONNECTOR_ENABLED`), Vault key presence (`AIAGENT_CONNECTOR_KEYS` / `AIAGENT_CONNECTOR_KEY` or `*_FILE`), and Sentinel forward proxy (`AIAGENT_EGRESS_PROXY`), matching `resolve_x_vault_crypto()` and `SentinelEgressPolicy(require_forward_proxy=True)`. Per-request tenant admin checks, browser handoff, and Sentinel permit verification remain enforced inside `x_connector_routes.py` and `aiagent_connectors.x_v2`.
   - **Kanaria ASR Worker (PR #175)**: `capability_gate` evaluates live `AIAGENT_ASR_ENABLED`, `AIAGENT_ASR_EXECUTION_MODE=worker`, `AIAGENT_ASR_WORKER_ENDPOINT`, and 32-byte hex `AIAGENT_API_ASR_RPC_KEY(_FILE)`, mirroring `aiagent_multimodal.limits.asr_worker_production_ready()`. Low-memory admission, queue limits, and operator tokens remain enforced inside `asr_routes.py` and `aiagent_multimodal.asr`.
   - **Universal Connectivity & Device Control (PR #177)**: `universal_connectivity` delegates live config validation to `aiagent_core.config.{public_origin, allowed_hosts, trusted_proxy_cidrs}` and enforces HTTPS for non-loopback production origins. `device_control` delegates live evaluation directly to `aiagent_gateways.device_gates.evaluate_device_production_gates()`.
   - **Mem0 Semantic Memory**: `memory_semantic` delegates live evaluation directly to `aiagent_core.config.semantic_memory_availability_decision()` and `verify_mem0_production_preconditions()`.
3. **Real HTTP runtime wiring**:
   - `backend/packages/api/src/aiagent_api/artifact_gen_routes.py`: `get_service()` enforces `require_capability("artifact_generation", ..., runtime_probe=_artgen_runtime_probe)` and `GET /v1/artifacts/generated/capabilities` evaluates `evaluate_capability(...)` and exposes `capabilityGate`.
   - `backend/packages/api/src/aiagent_api/extraction_routes.py`: `_service()` enforces `require_capability("web_extraction", ..., runtime_probe=_web_extraction_runtime_probe)` and `GET /v1/web-extraction/capabilities` evaluates `evaluate_capability(...)` and exposes `capabilityGate`.
   - `backend/packages/api/src/aiagent_api/multimodal_api.py`: `production_gate` middleware, `get_service()`, and `GET /v1/multimodal/capabilities` all evaluate/enforce `capability_gate` (`multimodal_general`) composed with `mmi_availability_decision()`, dynamically admitting `OK_ASR_WORKER_ONLY` in production only when live Kanaria ASR worker RPC prerequisites are satisfied.
4. **Fail-closed non-regression**: All 13 `intentional_safety_gate` and `unimplemented_or_pending_campaign` contracts remain unconditionally closed in `production`, even if an external `runtime_probe` erroneously returns `allowed=True`.

## 2. SPEC-AUDIT-01 Campaign Reconciliation

Cross-checking `CAPABILITY_CONTRACTS` against `SPEC-AUDIT-01` (`development-campaigns.md` / `findings.json`) identified and corrected 14 owning campaign mismatches:

| `feature_id` | Previous `owner_campaign` | Canonical `SPEC-AUDIT-01` Campaign | Audit Basis |
|---|---|---|---|
| `memory_autosave` | `CAMP-C` | **`CAMP-B`** | `SPEC-GAP-0030`/`0031`, `backend/packages/memory` |
| `memory_semantic` | `CAMP-C` | **`CAMP-B`** | `SPEC-GAP-0031`, `backend/packages/memory` |
| `device_control` | `CAMP-B` | **`CAMP-J`** | `SPEC-GAP-0094`/`0095`/`0096` (Device Client Native Execution) |
| `multimodal_general` | `CAMP-H` | **`CAMP-G`** | `SPEC-GAP-0066`, `backend/packages/multimodal` |
| `artifact_generation` | `CAMP-H` | **`CAMP-G`** | `SPEC-GAP-0065`/`0066`, `backend/packages/artifact_generation` |
| `x_connector_v2` | `PR-172` | **`CAMP-H`** | `SPEC-GAP-0053`/`0058` (explicitly coordinated under `CAMP-H`, delivered by PR #172) |
| `kanaria_asr_worker` | `PR-175` | **`CAMP-G`** | `backend/packages/multimodal/src/aiagent_multimodal/asr` (delivered by PR #175) |
| `universal_connectivity` | `PR-177` | **`CAMP-J`** | `SPEC-GAP-0094`, Device Gateway / Remote Access (delivered by PR #177) |
| `change_intelligence` | `CAMP-F` | **`CAMP-H`** | `SPEC-GAP-0057` |
| `connectors_generic` | `CAMP-E` | **`CAMP-F`** | `SPEC-GAP-0044` (Commerce & Travel Connectors) |
| `event_ingestion` | `CAMP-F` | **`CAMP-H`** | `SPEC-GAP-0051`/`0057`/`0059` |
| `intelligence` | `CAMP-F` | **`CAMP-C`** | `SPEC-GAP-0055`/`0056`, `backend/packages/intelligence` |
| `marketplace` | `CAMP-G` | **`CAMP-I`** | `SPEC-GAP-0088`/`0092`, `backend/marketplace/` |
| `mcp_vault` | `CAMP-G` | **`CAMP-F`** | `SPEC-GAP-0054` |
| `watch_auto_dispatch` | `CAMP-F` | **`CAMP-H`** | `SPEC-GAP-0057` (relay auto-worker wiring tracked in `CAMP-J` `SPEC-GAP-0098`) |

## 3. Complete 19-Contract Wiring Matrix

| # | `capability_id` | Category | Owning Campaign (SPEC-AUDIT-01) | Runtime Caller(s) | Existing Safety Gate Delegation | Test Evidence (`test_r2_capability_gate.py`) |
|---|---|---|---|---|---|---|
| 1 | `fake_embedding` | `intentional_safety_gate` | `CAMP-K` | `gateways/model_gateway.py`, `gateways/memory_indexer.py` | Rejects `fake` embedding provider in production (`FAKE_EMBEDDING_PRODUCTION_DISABLED`) | `test_production_capability_gate_never_blanket_unlocks_disabled_features`, `test_spec_audit_01_canonical_campaign_ownership` |
| 2 | `fault_injection` | `intentional_safety_gate` | `CAMP-K` | `core/fault_injection.py`, `api/app.py`, `runtime/worker.py`, `core/relay.py` | `maybe_fault()` & `validate_fault_injection_config()` (strictly `AIAGENT_PROFILE=test`) | `test_production_capability_gate_never_blanket_unlocks_disabled_features`, `test_spec_audit_01_canonical_campaign_ownership` |
| 3 | `memory_autosave` | `intentional_safety_gate` | `CAMP-B` | `core/config.py`, `memory/mem0_adapter.py` | `semantic_autosave_availability_decision()` (`MEMORY_AUTOSAVE_PRODUCTION_DISABLED`) | `test_production_capability_gate_never_blanket_unlocks_disabled_features`, `test_spec_audit_01_canonical_campaign_ownership` |
| 4 | `device_control` | `gated_by_contract` | `CAMP-J` | `gateways/device_executor.py`, `api/device_routes.py`, `core/ops.py` | Live delegation to `aiagent_gateways.device_gates.evaluate_device_production_gates()` | `test_gated_by_contract_evaluates_live_delegated_gates_and_explicit_overrides`, `test_fail_closed_profile_defaults_when_env_unset` |
| 5 | `memory_semantic` | `gated_by_contract` | `CAMP-B` | `core/config.py`, `memory/managed_mem0.py`, `memory/mem0_adapter.py` | Live delegation to `semantic_memory_availability_decision()` + `verify_mem0_production_preconditions()` | `test_gated_by_contract_evaluates_live_delegated_gates_and_explicit_overrides` |
| 6 | `multimodal_general` | `gated_by_contract` | `CAMP-G` | `api/multimodal_api.py` (`production_gate`, `get_service`, `/capabilities`), `gateways/multimodal_executor.py` | Live delegation to `mmi_availability_decision()` + live `kanaria_asr_worker` probe (`OK_ASR_WORKER_ONLY`) | `test_multimodal_routes_and_production_gate_wired_to_capability_gate`, `test_gated_by_contract_evaluates_live_delegated_gates_and_explicit_overrides`, `test_capabilities_endpoints_require_auth` |
| 7 | `x_connector_v2` | `live_runtime_gated` | `CAMP-H` | `api/app.py` (`build_x_connector_bundle`), `api/x_connector_routes.py`, `connectors/x_v2/composition.py` | Live check of `AIAGENT_X_CONNECTOR_ENABLED`, `AIAGENT_CONNECTOR_KEYS`/`KEY`, `AIAGENT_EGRESS_PROXY` mirroring `resolve_x_vault_crypto()` + `SentinelEgressPolicy` | `test_live_runtime_gated_subsystems_evaluate_live_prerequisites`, `test_require_and_assert_capability_helpers` |
| 8 | `kanaria_asr_worker` | `live_runtime_gated` | `CAMP-G` | `api/asr_routes.py`, `api/multimodal_api.py`, `multimodal/limits.py` | Live check of `AIAGENT_ASR_ENABLED`, `AIAGENT_ASR_EXECUTION_MODE=worker`, `AIAGENT_ASR_WORKER_ENDPOINT`, 32-byte hex `AIAGENT_API_ASR_RPC_KEY(_FILE)` mirroring `asr_worker_production_ready()` | `test_live_runtime_gated_subsystems_evaluate_live_prerequisites`, `test_multimodal_routes_and_production_gate_wired_to_capability_gate` |
| 9 | `universal_connectivity` | `live_runtime_gated` | `CAMP-J` | `api/connectivity.py` (`ConnectivityASGIMiddleware`), `api/app.py`, `core/connectivity_setup.py` | Live delegation to `config.{public_origin, allowed_hosts, trusted_proxy_cidrs}` + production non-loopback HTTPS enforcement | `test_live_runtime_gated_subsystems_evaluate_live_prerequisites`, `test_capability_matrix_returns_all_contracts` |
| 10 | `artifact_generation` | `unimplemented_or_pending_campaign` | `CAMP-G` | `api/artifact_gen_routes.py` (`get_service`, `/capabilities`), `artifact_generation/contracts.py` | Composed via `require_capability` / `evaluate_capability` with `artgen_availability_decision()` | `test_artifact_gen_routes_wired_to_capability_gate`, `test_production_capability_gate_never_blanket_unlocks_disabled_features`, `test_capabilities_endpoints_require_auth` |
| 11 | `browser_live_observe` | `unimplemented_or_pending_campaign` | `CAMP-D` | `api/browser_observe_routes.py`, `browser/live_observe.py` | `browser_live_observe_availability_decision()` (`BROWSER_LIVE_OBSERVE_PRODUCTION_DISABLED`) | `test_production_capability_gate_never_blanket_unlocks_disabled_features`, `test_fail_closed_profile_defaults_when_env_unset` |
| 12 | `change_intelligence` | `unimplemented_or_pending_campaign` | `CAMP-H` | `api/change_routes.py` | `change_intelligence_availability_decision()` (`CHANGE_INTELLIGENCE_PRODUCTION_DISABLED`) | `test_production_capability_gate_never_blanket_unlocks_disabled_features`, `test_fail_closed_profile_defaults_when_env_unset` |
| 13 | `connectors_generic` | `unimplemented_or_pending_campaign` | `CAMP-F` | `connectors/service.py`, `api/connector_routes.py` | `connector_availability_decision()` (`CONNECTORS_PRODUCTION_DISABLED`) | `test_production_capability_gate_never_blanket_unlocks_disabled_features` |
| 14 | `event_ingestion` | `unimplemented_or_pending_campaign` | `CAMP-H` | `event_ingestion/contracts.py`, `core/ops.py` | `event_ingestion_availability_decision()` (`EVENT_INGESTION_PRODUCTION_DISABLED`) | `test_production_capability_gate_never_blanket_unlocks_disabled_features` |
| 15 | `intelligence` | `unimplemented_or_pending_campaign` | `CAMP-C` | `intelligence/contracts.py` | `intelligence_availability_decision()` (`INTELLIGENCE_PRODUCTION_DISABLED`) | `test_production_capability_gate_never_blanket_unlocks_disabled_features`, `test_fail_closed_profile_defaults_when_env_unset` |
| 16 | `marketplace` | `unimplemented_or_pending_campaign` | `CAMP-I` | `api/marketplace_routes.py` | `marketplace_availability_decision()` (`MARKETPLACE_PRODUCTION_DISABLED`) | `test_production_capability_gate_never_blanket_unlocks_disabled_features` |
| 17 | `mcp_vault` | `unimplemented_or_pending_campaign` | `CAMP-F` | `gateways/mcp_executor.py`, `api/mcp_registry.py`, `api/marketplace_routes.py` | `mcp_vault_availability_decision()` (`MCP_VAULT_PRODUCTION_DISABLED`) | `test_production_capability_gate_never_blanket_unlocks_disabled_features` |
| 18 | `watch_auto_dispatch` | `unimplemented_or_pending_campaign` | `CAMP-H` | `automation/watch_runner.py`, `core/ops.py` | `watch_auto_dispatch_availability_decision()` (`WATCH_AUTO_DISPATCH_PRODUCTION_DISABLED`) | `test_production_capability_gate_never_blanket_unlocks_disabled_features` |
| 19 | `web_extraction` | `unimplemented_or_pending_campaign` | `CAMP-D` | `api/extraction_routes.py` (`_service`, `/capabilities`), `web_extraction/service.py` | Composed via `require_capability` / `evaluate_capability` with `web_extraction_availability_decision()` | `test_extraction_routes_wired_to_capability_gate`, `test_production_capability_gate_never_blanket_unlocks_disabled_features`, `test_capabilities_endpoints_require_auth` |

## 4. Verification Summary

- `ruff check` on all 5 edited Python files: **PASS** (0 issues)
- `ruff format --check` on all 5 edited Python files: **PASS** (5 files formatted)
- `mypy` on all 5 edited Python files: **PASS** (`Success: no issues found in 5 source files`)
- `pytest -q backend/tests/test_r2_capability_gate.py`: **14 passed**
- Targeted route regression suite (`test_multimodal_api.py`, `test_api_and_security.py`, `test_e2e_fetch_gateway_and_api.py`): **11 passed**
