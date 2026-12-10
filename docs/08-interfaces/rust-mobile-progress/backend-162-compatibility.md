# PR #162 Live Integration Compatibility & Migration Verification (R8-Final)

- **Verified At (UTC)**: `2026-12-08`
- **`main` HEAD**: `9665cdcc4337afbf6ab425970a7fbdc2769b0282`
- **Backend PR #162 HEAD** (`origin/integration/be-wave9-final`): `d2c8627339c9c9faaf03afc3f953b6da55938b6a` (`APP_SCHEMA_VERSION=62`)
- **UI PR #168 Input HEAD**: `963d07028d0c9c4814066cdcd72afe607a73adc3` (`APP_SCHEMA_VERSION=55`, preserved untouched on PR #168)
- **Temporary Local Integration HEAD** (`temp/r8-final-be162-integration`): `684b177f8357ded745c45f463374af919eadb6ac` (`APP_SCHEMA_VERSION=65`, never pushed to `main`, `#162`, `#166`, or `#168`)
- **Evidence**: `evidence/r8-final-backend-integration.json`, `evidence/r8-final-migration-verification.json`

## Verdicts
- **Static Compatibility**: `STATIC_COMPATIBILITY_PASS`
- **Live Integration Harness**: `INTEGRATION_HARNESS_PASS` (`67 passed, 0 failed` across combined PG15/API/surface/E2E suites)
- **Migration Acceptance**: `MIGRATION_ACCEPTANCE_PASS`
- **Main Integration Status**: `FINAL_MAIN_INTEGRATION_PENDING` (awaits Owner approval to merge `#162` then rebase `#168`)

## Actual Merge Conflicts Found & Verified Resolutions
1. `backend/packages/core/src/aiagent_core/control.py` (1 hunk): Keep BOTH `#162` `memory_extract` outbox insertion AND `#168` `if terminal: _persist_ui_chat_terminal_reply(...)`.
2. `backend/packages/core/src/aiagent_core/migrate.py` (1 hunk): Bump `APP_SCHEMA_VERSION` from `62` / `55` to `65` on `main` integration.
3. `backend/packages/gateways/src/aiagent_gateways/servers.py` (1 hunk): Keep BOTH `#162` `memory.semantic.retrieve` AND `#168` `model.studio_complete` RPC registrations.
4. `backend/packages/runtime/src/aiagent_runtime/worker.py` (1 hunk): Keep `#162` `middleware_chain.run(mw_ctx)` guard wrapping `#168` `on_delta` streaming callback in the `else:` branch.
5. `backend/tests/test_combined_pg.py` (2 hunks) & `backend/tests/test_combined_surface.py` (2 hunks): Update expected schema version to `65` and migration list `1..65`.
6. Additional migration-filename/number test updates required when renumbering `0053..0055` -> `0063..0065`:
   - `backend/tests/test_ui_customization_pg.py` (`down(63) == [65, 64]`, `up() == [64, 65]`)
   - `backend/tests/test_ui_spaces_v8_api.py` (`0063_ui_spaces_v8`)
   - `backend/tests/test_ui_customization_api.py` (`0064_ui_customization_releases`)

## Migration Verification Matrix (PostgreSQL 15)
- **Clean Install `0 -> 65`**: `PASS` (all 65 migrations applied cleanly)
- **Upgrade `52 -> 65`**: `PASS` (`down(52)` + `up()` -> `53..65`)
- **Upgrade from `#162` `62 -> 65`**: `PASS` (`down(62)` -> `[65, 64, 63]`, `up()` -> `[63, 64, 65]`)
- **FORCED RLS Audit**: `ui_spaces`, `ui_channels`, `ui_messages`, `ui_customization_releases` all confirmed `rls=true, forceRls=true`.
- **Forward-Only Policy for Dev DBs on Schema 55**: PR `#168` is unmerged Draft; no production DB has applied UI `0053..0055`. Any local dev DB that applied UI `0053..0055` must downgrade to `52` or recreate before applying `0053..0065` rather than mutating applied history in-place.

## Router & OpenAPI Audit
- `create_app()` booted cleanly with **`237` OpenAPI paths** and **`0` method+path collisions**.
- Verified active registration of Completion, UI Spaces, UI Customization, Auth/Session, Models, Multimodal, Artifact Gen, Browser Observe, Extraction, Intelligence, Device, Skills, Watches, and Tasks routers.

## Executed Live PG15 Suites (`67 passed, 0 failed`, `96.53s`)
- `tests/test_combined_surface.py`
- `tests/test_combined_pg.py`
- `tests/test_rust_web_route.py`
- `tests/test_r9_actual_service_e2e_pg.py`
- `tests/test_ui_spaces_v8_pg.py`
- `tests/test_ui_customization_pg.py`
- `tests/test_ui_spaces_v8_api.py`
- `tests/test_ui_customization_api.py`
- `tests/test_ui_ir_v1.py`
