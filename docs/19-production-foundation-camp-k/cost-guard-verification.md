# CAMP-K Phase K1 Cost Guard Verification (`SPEC-GAP-0103`)

- **Module**: `backend/packages/gateways/src/aiagent_gateways/model_gateway.py`
- **Commit**: `53cc742221c2b1cbfad6d912f9b61b7b51cc768a` (`feat(cost-guard): fail closed on unknown paid model pricing under budget cap`)
- **Schema Impact**: Zero DB migrations (`APP_SCHEMA_VERSION` remains `70`). Pricing classification is returned in gateway payloads (`pricingSource`, `estimatedCostMicroUsd`) and retained in bounded in-memory ledger metadata (`ModelGateway.cost_ledger_metadata(usage_key)`, capped at 4,096 entries).

## 1. Explicit `PricingSource` Taxonomy

Defined in `model_gateway.py:62-69`:

| `PricingSource` | Meaning | Cost Estimation Behavior |
|---|---|---|
| `OBSERVED` | Known rate with `observed_at` timestamp and `MEASURED` usage quality | Computed via `rate.estimate_micro_usd(...)` |
| `ESTIMATED` | Known rate without `observed_at`, estimated usage quality, or explicit `fallback_route_rate` | Computed via `rate.estimate_micro_usd(...)` |
| `VERIFIED_FREE` | Explicitly verified zero-cost local, fake, or allowlisted model/provider | `estimatedCostMicroUsd = 0`; never blocked as unknown |
| `UNKNOWN` | No pricing rate available and not verified-free (or `usage_quality == "UNKNOWN"`) | **Never coerced to `0`**; `estimatedCostMicroUsd = None`; blocked fail-closed under any active budget cap |

## 2. Fail-Closed Enforcement Under Active Budget Caps (`COST_UNKNOWN_MODEL_BLOCKED`)

When any micro-USD budget cap is active (`run_micro_usd_limit`, per-run `max_cost_micro_usd`, `daily_micro_usd_limit`, studio `max_cost_micro_usd`, or `_memory_daily_micro_usd_limit()`), an `UNKNOWN`-priced paid model is rejected with `COST_UNKNOWN_MODEL_BLOCKED` across all 5 gateway entry points:

1. **Main run admission (`_admit` → `_cost_budget_denial`)** and **fallback route recheck (`_recheck_fallback_route` / `_stream_with_retry`)**: Returns/raises `COST_UNKNOWN_MODEL_BLOCKED` before dispatching to the provider.
2. **Embedding admission (`_admit_embed`)**: Rejects with `COST_UNKNOWN_MODEL_BLOCKED` when `has_cost_cap` is true and `embed_pricing_source == "UNKNOWN"`.
3. **Model Studio (`invoke_model_studio`)**: Raises `RpcError("COST_UNKNOWN_MODEL_BLOCKED", "STUDIO_COST_UNKNOWN_MODEL")`.
4. **Background memory extraction (`_background_extract_memory`)**: Raises `RuntimeError("COST_UNKNOWN_MODEL_BLOCKED")` when daily/memory cost caps are active; settles unknown post-call costs with `action="UNKNOWN"` rather than `0`.
5. **Background semantic search (`semantic_search`)**: Degrades safely to authorized keyword fallback with `reason="COST_UNKNOWN_MODEL_BLOCKED"` and `pricingSource="UNKNOWN"`.

If no budget cap is configured, unknown-priced calls remain permitted for backwards compatibility, but their cost is tagged `pricingSource="UNKNOWN"` with `estimatedCostMicroUsd=None` (never silently billed as `0`).

If an operator configures an explicit `fallback_route_rate`, unknown paid models use that conservative rate and are tagged `pricingSource="ESTIMATED"` while still enforcing the micro-USD cap.

## 3. Verified-Free Preservation

`_is_verified_free()` (`model_gateway.py:676-714`) preserves zero-cost execution under budget caps for:
- Explicit `verified_free_models` entries (matching model name, provider model, provider name, or `provider:model`).
- `FakeModelProvider` and `FakeEmbeddingProvider` instances.
- Providers/routes with `external_recipient is False` (local/self-hosted).
- Built-in local/free provider names (`fake`, `mock`, `local`, `ollama`, `lmstudio`, `vllm`, `llama.cpp`, `llamacpp`, `self_hosted`, `self-hosted`) and prefixes (`local:`, `local-`, `local_`, `ollama:`, `ollama-`, `ollama_`, `mock:`, `mock-`, `mock_`, `fake:`, `fake-`, `fake_`).
- Explicit zero-rate `RouteRates` or `rate.source in ("verified_free", "verified-free", "free")`.

## 4. Verification Results

Executed against live PostgreSQL (`AIAGENT_TEST_PG_URL=postgresql://postgres:postgres@127.0.0.1:55432/aiagent_test`):
- `backend/tests/test_r6_cost_guard.py`: **7/7 passed** (`test_known_priced_model_observed_and_estimated_budget_enforcement`, `test_verified_free_local_and_fake_models_allowed_under_budget_cap`, `test_unknown_paid_model_blocked_fail_closed_under_budget_caps`, `test_unknown_paid_model_with_explicit_fallback_rate_uses_estimated`, `test_unknown_paid_model_without_budget_cap_tagged_unknown_never_zero`, `test_studio_complete_fail_closed_for_unknown_and_allows_verified_free`, `test_background_extraction_and_retrieve_memories_cost_guard`).
