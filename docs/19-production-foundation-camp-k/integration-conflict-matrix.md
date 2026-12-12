# CAMP-K Integration Conflict Matrix (`R0-04`)

This matrix maps high-contention shared files touched by recent upstream PRs (`#172`, `#173`, `#175`, `#176`, `#177`, `#178`) against `CAMP-K` Phase K1 (`K-WS1`..`K-WS6`) and Phase K2 (`K-WS7`) workstreams to prevent merge conflicts and CI regressions.

## 1. High-Contention Shared Files

| Shared File | Recent Upstream PRs | `CAMP-K` Workstreams | Contention Risk | Coordination Protocol |
|---|---|---|---|---|
| `backend/packages/api/src/aiagent_api/app.py` | `#172`, `#173`, `#175`, `#177` (4 PRs) | `K-WS4` (OTel middleware/metrics), `K-WS7` (`/v1/privacy/*` router mount) | **HIGH** | Keep `app.py` edits strictly additive (single middleware registration + single router include); put all logic in dedicated modules (`aiagent_core/telemetry.py`, `aiagent_api/privacy_routes.py`). |
| `backend/packages/core/src/aiagent_core/migrate.py` | `#172`, `#173`, `#175`, `#177` (4 PRs) | `K-WS7` (Phase K2 only: `APP_SCHEMA_VERSION` bump) | **HIGH** | Phase K1 touches **0** migrations (`APP_SCHEMA_VERSION` stays `70`). Phase K2 bumps `APP_SCHEMA_VERSION` only immediately before merge after rebasing onto latest `main`. |
| `backend/tests/test_combined_pg.py` & `test_combined_surface.py` | `#172`, `#173`, `#175`, `#177` (4 PRs) | `K-WS2`, `K-WS7` | **HIGH** | Add new `CAMP-K` tests in dedicated `backend/tests/test_camp_k_*.py` files; only update `test_combined_pg.py` if schema version assertions require syncing in K2. |
| `backend/pyproject.toml` & `backend/uv.lock` | `#172`, `#175`, `#177` (3 PRs) | `K-WS4` (`opentelemetry-api`, `opentelemetry-sdk`, `opentelemetry-exporter-otlp`) | **MEDIUM-HIGH** | Lock OTel dependencies once in `K-WS4` after confirming clean `uv lock --check` and verifying `core-2g` startup RAM budget (`< 2 GiB`). |
| `backend/packages/core/src/aiagent_core/ops.py` | `#173`, `#177` (2 PRs) | `K-WS2` (L815 profile default), `K-WS6` (`backup()`/`restore()` signing & AEAD encryption) | **MEDIUM** | Keep backup crypto helpers in a dedicated module (e.g., `aiagent_core/backup_crypto.py`) and call from `ops.py` to minimize diff surface. |
| `backend/packages/gateways/src/aiagent_gateways/model_gateway.py` | `#172`..`#177` (line shifts) | `K-WS1` (`fault()`), `K-WS3` (`governor.admit()`), `K-WS4` (spans), `K-WS5` (`_cost_budget_exceeded()`) | **MEDIUM** | Sequence `K-WS1` -> `K-WS3` -> `K-WS5` cleanly on `integration/production-foundation-k1` to avoid intra-campaign merge conflicts. |
| `backend/packages/gateways/src/aiagent_gateways/tool_gateway.py` | `#177` (device executor wiring) | `K-WS1` (`fault()`), `K-WS3` (`governor.admit()`), `K-WS4` (spans) | **MEDIUM** | Delegate fault guard to `aiagent_core.fault_injection` and pressure refresh inside `ResourceGovernor.admit()` so gateway diffs stay minimal. |
| `backend/packages/core/src/aiagent_core/relay.py` | Stable | `K-WS1` (`_fault()`), `K-WS4` (trace context), `K-WS6` (`RESTORE_STALE` retirement) | **LOW-MEDIUM** | Coordinate `K-WS1` and `K-WS6` sequentially; verify `runtime-faults` CI job remains green under `AIAGENT_PROFILE=test`. |
| `deploy/compose/compose.yaml` & `deploy/scripts/gen-secrets.sh` | `#175`, `#177` | `K-WS5` (rate config), `K-WS6` (provider secret mounts, cell attestation, egress example), `K-WS7` (retention GC) | **MEDIUM** | Validate every edit with `Docker Compose, Seccomp & Installer Validation` and `Real Production Compose E2E` in `docker-first-ci.yml`. |
| `.github/workflows/backend.yml` & `docker-first-ci.yml` | `#172`, `#175`, `#176`, `#177` | `K-WS1`..`K-WS7` (test discovery) | **LOW** | Avoid workflow edits where possible by placing tests under existing auto-discovered `backend/tests/` paths covered by `core` / `core-shard-2` / `e2e`. |

## 2. Explicit Non-Conflict Boundaries

- **Client Rust/Mobile/Windows (`client/**`, `client-ui-rs/**`)**: Zero files modified by `CAMP-K` (owned by `CAMP-I` and `CAMP-J`).
- **PR `#174` (`audit/spec-to-product-exhaustive`)**: Zero files modified; `docs/18-specification-product-audit/` is untouched.
- **Unrelated Feature Unlocks**: `CAMP-K` does **not** unlock the remaining hard-disabled `*_PRODUCTION_DISABLED` guards (owned by `CAMP-B`..`CAMP-H`).
