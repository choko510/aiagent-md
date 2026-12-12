# K2 R17-05: PR #180 Rust/WASM PG15+Chromium E2E Root Cause & Fix

- **CI Job:** `Web Rust/WASM PG15+Chromium E2E (R11 Parity & R12 Safety)` (job `150514674462` on PR #180, commit `33c285e6`)
- **Failing Test:** `backend/tests/test_r11_product_parity_pg_e2e.py::test_r11_full_product_parity_real_chromium_and_pg15`
- **Branch:** `integration/privacy-lifecycle-k2`

---

## 1. Exact Root Cause

### Primary Failure: `TimeoutError` on `_stage_skill_zip` (`POST /v1/extensions/skills/ingest`)

Diff inspection of `d6c52cae..33c285e6 -- client/` confirmed that PR #180's privacy UI additions (`client-app-web/src/lib.rs`, `workspace/mod.rs`, `workspace/settings.rs`) only modified `WorkspaceTab::Settings` and did not introduce a WASM panic or break `[data-settings-section-tab]` click delegation. Instead, the failure exposed a **three-way timing race** in the Marketplace tab (`Step 10` of `test_r11_full_product_parity_real_chromium_and_pg15`, lines 570–588):

1. **Unfenced background refresh (`client/crates/client-app-web/src/browser_executor.rs::spawn_refresh_marketplace`):**
   Clicking `button[data-workspace-tab='marketplace']` spawns `spawn_refresh_marketplace`, which performs three sequential `GET` requests (`/v1/marketplace/items`, `/v1/extensions/skills`, `/v1/mcp/providers`) and calls `patch_ui()` at the end. It only checked `session_epoch` and **did not fence on `active_request_generation`**. Even after the user submitted `#v8-mkt-search-form` (bumping `active_request_generation`), `spawn_refresh_marketplace` continued applying responses and invoking `patch_ui()`, which executes `el.set_inner_html(&content)` on `#v8-workspace-body`.

2. **Asynchronous generation bump in `spawn_marketplace_search` (`browser_executor.rs:13933`):**
   `spawn_marketplace_search` called `c.state.workspace.bump_request_generation()` **inside `spawn_local(async move { ... })`** rather than synchronously before spawning, and called `patch_ui()` unconditionally upon completion even if superseded. This created two failure modes:
   - If `#v8-skill-stage-zip-form` submitted while `spawn_marketplace_search` had not yet bumped `active_request_generation`, `v8-skill-stage-zip-form`'s `file.array_buffer().await` fence (`ctrl.state.workspace.active_request_generation == current_gen` in `lib.rs:6191`) evaluated to `false` and silently dropped the upload.
   - When `spawn_refresh_marketplace` or `spawn_marketplace_search` called `patch_ui()` during Playwright's `page.click("#v8-skill-stage-zip-form button[type='submit']")`, replacing `#v8-workspace-body.innerHTML` between `mousedown` and `mouseup` detached the clicked `<button type="submit">` and `<form>`, causing Chromium to drop the `click`/`submit` event so `POST /v1/extensions/skills/ingest` was never issued.

3. **Ambiguous response matcher + missing DOM settle wait (`backend/tests/test_r11_product_parity_pg_e2e.py:574`):**
   `page.expect_response(lambda r: "/v1/marketplace/items" in r.url)` could match `spawn_refresh_marketplace`'s unfiltered `GET /v1/marketplace/items` instead of `spawn_marketplace_search`'s `GET /v1/marketplace/items?q=github`, and proceeded immediately to `_stage_skill_zip` before WASM's `patch_ui()` finished updating `#v8-workspace-body`.

### Secondary Defect (Captured Stderr): `InvalidTextRepresentation` for `tenant_id = "__global__"`

When Step 4 clicked the `connectors` console subtab, `GET /v1/x-connector/status` (`x_connector_routes.py:605`) called `XAutonomousMonitorService.list_subscriptions(tenant_id=auth_tenant, ...)`. Because `composition.py:380` initializes the shared store with `PostgresXMonitorStore(db, tenant_id="__global__")` and `XAutonomousMonitorService.list_subscriptions` called `self._store.list_subscriptions()` without forwarding `tenant_id`, `x_v2_pg_store.py:234` executed `WHERE tenant_id = '__global__'` against a PostgreSQL `uuid` column, raising:

```text
psycopg.errors.InvalidTextRepresentation: invalid input syntax for type uuid: "__global__"
```

---

## 2. Fixes Applied

1. **`client/crates/client-app-web/src/browser_executor.rs`:**
   - `spawn_refresh_marketplace`: Capture `session_epoch` and `active_request_generation` synchronously before `spawn_local`; fence every state mutation and the final `patch_ui()` call on both `session_epoch` and `active_request_generation`, aborting early if superseded.
   - `spawn_marketplace_search`: Capture `session_epoch` and call `bump_request_generation()` synchronously before `spawn_local`; gate the final `patch_ui()` call on `session_epoch == epoch && active_request_generation == req_gen`.

2. **`backend/tests/test_r11_product_parity_pg_e2e.py`:**
   - Narrowed Step 10's marketplace search response predicate to `"/v1/marketplace/items" in r.url and "q=github" in r.url`.
   - Added `page.wait_for_selector("#v8-mkt-query[value='github']", timeout=10_000)` after `mkt_resp` so WASM's `patch_ui()` settles `#v8-workspace-body` before `_stage_skill_zip` interacts with `#v8-skill-stage-zip-form` (strengthening the search assertion without weakening or skipping any test).

3. **`backend/packages/event_ingestion/src/aiagent_event_ingestion/x_v2_pg_store.py` & `x_v2_monitor.py`:**
   - Extended `PostgresXMonitorStore.list_subscriptions(self, *, tenant_id: str | None = None)` to resolve `eff_tenant` from the caller's `tenant_id` when the store is initialized with `"__global__"` (and fail-closed returning `[]` if no valid tenant UUID is supplied or if a tenant-scoped store is queried for a different tenant).
   - Updated `XAutonomousMonitorService.list_subscriptions` to forward `tenant_id` to `self._store.list_subscriptions(tenant_id=tenant_id)` with backwards-compatible fallback for stores without the keyword argument.

---

## 3. Verification

All checks passed cleanly (with `CARGO_INCREMENTAL=0 CARGO_TARGET_DIR=/tmp/cargo-target-campk CARGO_PROFILE_DEV_DEBUG=0`, target dir deleted afterwards):

- `cargo fmt --manifest-path client/Cargo.toml --all -- --check`: **PASS**
- `cargo test -q -p client-app-web --manifest-path client/Cargo.toml`: **PASS** (90 passed, 0 failed)
- `cargo clippy --target wasm32-unknown-unknown -p client-app-web -p client-mobile-shell --manifest-path client/Cargo.toml -- -D warnings`: **PASS** (0 warnings)
- `ruff check` & `ruff format --check` on modified Python files: **PASS**
- `mypy` on `x_v2_pg_store.py` & `x_v2_monitor.py`: **PASS** (0 issues)
- Live PG15 (`127.0.0.1:55432`) pytest:
  - `test_x_v2_r6_monitoring.py`, `test_x_v2_r13_pg_durability.py`, `test_x_v2_r17_product_e2e.py`: **23 passed**
  - `test_r11_product_parity_pg_e2e.py -k test_r11_negative_controls`: **1 passed**
