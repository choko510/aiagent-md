# Independent Review A — Backend / DB / Security / Authorization

- **Campaign:** AI Customization Platform 2.0 (Phase 9 Final Acceptance)
- **Reviewer:** Independent Reviewer A (Backend / DB / Security / Authorization)
- **Repository:** `/working_dir/c_8c4a41c3318841fd/repo`
- **Branch / HEAD:** `integration/customization-platform-v2` @ `f426bcc2` (`Merge branch 'w3/android-ios-mobile-shell' into integration/customization-platform-v2`)
- **Audit Date:** 2026-12-10
- **Verdict:** **FAIL**

| Severity | Count | Status |
| --- | ---: | --- |
| **P0 (Critical — Release Blocker)** | **4** | Blocks acceptance |
| **P1 (High — Security / Correctness)** | **6** | Must fix before acceptance |
| **P2 (Medium / Low — Hardening)** | **4** | Recommended before GA |

---

## 1. Audit Scope & Verification Commands

### Files Independently Audited
- `backend/migrations/0066_ui_customization_platform_v2.up.sql` (264 lines) and `.down.sql` (23 lines)
- `backend/packages/domain/src/aiagent_domain/semver.py` (380 lines)
- `backend/packages/domain/src/aiagent_domain/ui_ir_v2.py` (2,328 lines)
- `backend/packages/core/src/aiagent_core/ui_customization_v2.py` (2,088 lines)
- `backend/packages/api/src/aiagent_api/ui_customization_v2_routes.py` (451 lines)
- `backend/packages/api/src/aiagent_api/app.py` (diff + `scope` / middleware / router wiring) and `multimodal_api.py` (`production_gate`)
- `backend/tests/test_ui_ir_v2.py` (302 lines), `test_ui_customization_v2_api.py` (671 lines), `test_ui_customization_v2_migration_pg.py` (602 lines)

### Independent Verification Executed
1. **Migration Immutability Check:**
   `git diff --stat origin/integration/rust-mobile-r5-final..HEAD -- backend/migrations/`
   - Result: **PASS** — Only `0066_ui_customization_platform_v2.up.sql` (+263) and `0066_ui_customization_platform_v2.down.sql` (+22) exist in the diff. Migrations `0001`–`0065` are 100% untouched.
2. **Unit & API Test Suite:**
   `uv run --no-sync pytest -v tests/test_ui_ir_v2.py tests/test_ui_customization_v2_api.py`
   - Result: **17 passed in 3.36s** (0 skipped). *(See Section 5 for Test Honesty findings.)*
3. **Real PostgreSQL 15 Migration & RLS Test Suite:**
   Executed against an ephemeral local PostgreSQL 15 instance (`AIAGENT_TEST_PG_URL="postgresql://postgres@127.0.0.1:55441/postgres" uv run --no-sync pytest -v -m pg tests/test_ui_customization_v2_migration_pg.py`).
   - Result: **4 passed in 2.46s** (`test_migration_0066_backfill_from_0064_and_down_roundtrip`, `test_migration_0066_forced_rls_all_seven_tables`, `test_migration_0066_concurrent_multi_extension_installs`, `test_migration_0066_snapshot_cas_and_storage_cap`).
4. **Live Reproducibility Checks (Python):**
   Independently reproduced and confirmed:
   - KV JSON-key secret filter bypass (`_validate_kv_key_and_value` accepted `{"password":"mySuperSecretPassword123","api_key":"plaintext_secret_key","token":"eyJ..."}`, size=115).
   - `client-theme` validation bypass (`create_release(..., extension_id="core.hijack", package_kind="client-theme", manifest={"evil":"<script>alert(1)</script>",...})` succeeded as `PENDING_APPROVAL`).
   - Nested CUI-T18 injection bypass (`validate_surface_v2` returned `valid=True` for `<script>alert(1)</script>` in `Select.props.options[].label`, `javascript:alert(1)` in `Table.props.columns[].label`, and `<img onerror=alert(1)>` in `Table.props.rows[]`).
   - Optional dependency schema mismatch (`validate_manifest_v2` rejected `{"ext.other": {"range": "^1.0.0", "optional": True}}` with `INVALID_SEMVER`).

---

## 2. P0 Findings (Critical — Release Blockers)

### P0-1: `PostgresUiCustomizationV2Store` Is an Ephemeral In-Memory Hybrid — Zero Persistence Across HTTP Requests & Broken Production CAS
- **Locations:**
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:1675-1780`
  - `backend/packages/api/src/aiagent_api/ui_customization_v2_routes.py:94-100`
- **Issue:**
  `PostgresUiCustomizationV2Store` inherits from `InMemoryUiCustomizationV2Store` (`ui_customization_v2.py:1675`) and **only overrides `activate_release` and `revoke_release`**, delegating both back to `super().activate_release(...)` / `super().revoke_release(...)` against process-local `self._workspaces` dicts. It **never reads from or writes to** 6 of the 7 tables created in migration `0066` (`ui_customization_releases`, `ui_extension_installations`, `ui_config_snapshots`, `ui_release_dependencies`, `ui_device_sync_state`, `ui_extension_storage`, `ui_extension_marketplace_packages`).
- **Production Breakage:**
  In `ui_customization_v2_routes.py:94-100`, when neither `store` nor `app.state.ui_customization_v2_store` is injected (i.e., real `create_app()` in production), `_resolve_store()` constructs a **brand-new `PostgresUiCustomizationV2Store(get_db())` on every single HTTP request**:
  ```python
  def _resolve_store(request: Request) -> InMemoryUiCustomizationV2Store:
      if store is not None:
          return store
      st = getattr(request.app.state, "ui_customization_v2_store", None)
      if st is not None:
          return st
      return PostgresUiCustomizationV2Store(get_db())
  ```
  Each fresh instance starts with an empty `self._workspaces = {}`. Consequently, `POST /v1/ui/v2/releases` writes only to a throwaway in-memory dict that is immediately garbage-collected; the subsequent `POST /v1/ui/v2/releases/{id}/approve`, `POST /activate`, or `GET /state` hits a fresh empty instance and fails with `404 NOT_FOUND` or returns empty state.
- **CAS / TOCTOU Impact:**
  Even if a singleton were cached on `app.state`, `disable_extension`, `quarantine_extension`, `rollback`, `promote_lkg`, `kv_set`, `sync_device`, and `publish_marketplace_package` never touch PostgreSQL at all, breaking multi-worker consistency, durability, and cross-worker CAS fencing.
- **Required Fix:**
  Implement full PostgreSQL persistence for all store methods against the `0066` tables inside RLS-scoped transactions (`SET LOCAL aiagent.tenant_id`, `SET LOCAL aiagent.owner_user_id`), locking `ui_workspace_config_head ... FOR UPDATE` on all state-mutating operations (`activate`, `disable`, `quarantine`, `revoke`, `rollback`, `promote_lkg`) and removing the `InMemoryUiCustomizationV2Store` superclass from `PostgresUiCustomizationV2Store`.

### P0-2: Per-Request `CapabilityDispatcherV2` Memory Leak & Complete Bypass of T-11 Rate Limiting and Idempotency
- **Locations:**
  - `backend/packages/api/src/aiagent_api/ui_customization_v2_routes.py:92, 102-108`
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:1947-1951, 2002-2006, 2029-2038`
- **Issue:**
  `ui_customization_v2_routes.py:92, 102-108` caches `CapabilityDispatcherV2` instances in a closure dict `dispatchers: dict[int, CapabilityDispatcherV2]` keyed by `id(st)`. Because `_resolve_store()` returns a brand-new `PostgresUiCustomizationV2Store` on every production request (P0-1):
  1. Every capability request allocates a new `CapabilityDispatcherV2` with empty `_translate_timestamps` and `_idempotency_cache` dicts.
  2. T-11 `chat.message.translate` 20 req/min rate limiting (`ui_customization_v2.py:2029-2038`) and `context.compact.run` / `chat.messages.send` idempotency enforcement (`ui_customization_v2.py:2002-2006`) are **100% bypassed** in production.
  3. Entries accumulate unboundedly in `dispatchers` keyed by `id(st)` (memory leak / ABA object-ID aliasing after GC).
- **Required Fix:**
  Persist rate-limit windows and idempotency keys in PostgreSQL (or Redis/shared store scoped by `(tenant_id, owner_user_id, extension_id, capability)`), and remove the `id(st)` dict cache.

### P0-3: `CapabilityDispatcherV2` Returns Fake Hardcoded Stub Responses for Six Unwired Capabilities
- **Locations:**
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:2011-2072`
  - `backend/tests/test_ui_customization_v2_api.py:183-193`
- **Issue:**
  `CapabilityDispatcherV2.dispatch()` fabricates static mock payloads and reports HTTP 200 success for capabilities that are not connected to any real backend service:
  - `context.usage.read` (`L2012`): returns hardcoded `{"usedTokens": 4200, "maxTokens": 128000, "usagePct": 3.28}`.
  - `context.compact.run` (`L2014`): returns fake `{"compacted": True, "savedTokens": 1800}` without compacting any conversation context.
  - `usage.summary.read` (`L2016`): returns hardcoded `{"sessionUsd": 0.14, "monthUsd": 4.82, "requests": 19}`.
  - `chat.message.translate` (`L2041`): returns fake string `f"[{target_lang}] {text[:2048]}"` instead of calling a translation utility/model.
  - `chat.messages.send` (`L2050`): returns fake `{"queued": True, "messageId": uuid7()}` without enqueueing or sending any message.
  - `agent.task.read` (`L2052`): returns hardcoded `[{"id": "task-1", "status": "running", "progress": 60}]`.
- **Required Fix:**
  Wire each capability to its real backend service (or return an explicit `501 NOT_IMPLEMENTED` / `CAPABILITY_UNAVAILABLE` error when a service dependency is not configured rather than returning fabricated success payloads).

### P0-4: Direct KV Endpoints Bypass Extension/Permission Authorization & Secret Redaction Regex Is Bypassed by Standard JSON Keys
- **Locations:**
  - `backend/packages/api/src/aiagent_api/ui_customization_v2_routes.py:355-391`
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:970-986, 1560-1613`
- **Issue (Part A — Missing Extension & Permission Checks):**
  `PUT / GET / DELETE /v1/ui/v2/kv/{extension_id}/{key}` (`ui_customization_v2_routes.py:355-391`) call `st.kv_set` / `st.kv_get` / `st.kv_delete` directly with any caller-supplied `extension_id`. Neither the route nor the store checks that:
  - `extension_id` is a valid extension ID format;
  - the extension is installed, `ACTIVE`, and not `REVOKED`/`QUARANTINED`; or
  - the active release has been granted `storage.kv.set` / `storage.kv.get` permissions.
  A revoked or uninstalled extension's KV namespace remains freely readable/writable via the direct HTTP endpoints.
- **Issue (Part B — Confirmed Plaintext Secret Filter Bypass):**
  `_validate_kv_key_and_value` (`ui_customization_v2.py:974-985`) checks `SECRET_REDACT_PATTERNS` against `raw = json.dumps(value, ensure_ascii=False)`. However, `SECRET_REDACT_PATTERNS` uses `(api[_-]?key|password|secret|token)\s*[:=]` (`ui_customization_v2.py:960`). In JSON, object keys are double-quoted (`"password":"mySuperSecretPassword123"`), so the `"` sits between `password` and `:`, causing the regex to **never match JSON object keys**.
  - **Live Reproduction Confirmed:**
    `_validate_kv_key_and_value("user_prefs", {"password": "mySuperSecretPassword123", "api_key": "plaintext_secret_key", "token": "eyJhbGciOiJIUzI1NiJ9.payload.sig"})` **succeeded** (`size=115`).
  - It also fails to catch common token prefixes (`ghp_`, `github_pat_`, `AIza`, `xoxb-`, `eyJ` JWTs) or JSON `\uXXXX` Unicode-escaped key/value payloads.
- **Required Fix:**
  1. Require the target `extension_id` to have an `ACTIVE` installation with `storage.kv.get` / `storage.kv.set` permission granted on its active release before allowing KV access.
  2. Recursively walk all nested dicts/lists in `value`, rejecting any dict key matching `SECRET_KEY_PATTERN` (case-insensitive) as well as scanning all decoded string values for secret patterns (including JWTs, `ghp_`, `AIza`, `xoxb-`, `sk-`, `Bearer `, and high-entropy credentials).

---

## 3. P1 Findings (High — Security & Correctness)

### P1-1: `client-theme` Releases Completely Bypass Manifest & Security Validation
- **Location:** `backend/packages/core/src/aiagent_core/ui_customization_v2.py:1149-1157`
- **Issue:**
  `create_release()` only invokes `validate_manifest_v2(manifest)` when `package_kind == "client-ui"`. When `package_kind == "client-theme"`, **no validation of any kind** is run on `manifest` or `extension_id` (no theme schema check, no Protected Shell invariant check, no reserved `core.*` prefix check, no external URL ban, no CUI-T18 scan).
- **Live Reproduction Confirmed:**
  `store.create_release(scope, extension_id="core.hijack", version="1.0.0", package_kind="client-theme", manifest={"evil": "<script>alert(1)</script>", "extensionId": "core.hijack", "url": "https://evil.example/exfil"})` returned `status="PENDING_APPROVAL"`.
- **Required Fix:**
  Validate `client-theme` manifests against the strict theme token schema (allowlisted CSS variable/token keys, color/contrast bounds, no external URLs, no HTML/script strings, reserved `extension_id` prefix check).

### P1-2: Nested CUI-T18 / HTML & `javascript:` Injection Bypass in `validate_surface_v2`
- **Location:** `backend/packages/domain/src/aiagent_domain/ui_ir_v2.py:1208-1215, 1393, 1424, 1459`
- **Issue:**
  Step 4 of `_validate_node_v2` (`ui_ir_v2.py:1208-1215`) only checks `_has_html_or_code_injection` on top-level string values in `props` whose keys are in `TEXT_PROP_KEYS_V2`. Nested structures inside `props` — specifically `Select.props.options[].label`, `Table.props.columns[].label`, `Table.props.rows[]` cell values, `Chart.props.series[].name`, and `localState`/`dataModel` strings — are **never scanned** for HTML tags, `<script>`, `onerror=`, or `javascript:` URIs.
- **Live Reproduction Confirmed:**
  `validate_surface_v2` returned `valid=True` for a surface containing `Select.props.options[0].label = "<script>alert(1)</script>"`, `Table.props.columns[0].label = "javascript:alert(1)"`, and `Table.props.rows[0].c1 = "<img onerror=alert(1)>"`.
- **Required Fix:**
  Apply recursive string scanning across all nested props (except explicitly exempted `CodeBlock.props.code` if rendered strictly as escaped plain text) and `localState`/`dataModel` values, plus reject prototype-pollution keys (`__proto__`, `constructor`, `prototype`) in `localState`/`dataModel`.

### P1-3: Digest Verification & Approval State-Machine Gaps (`approve_release`, `import_release`, `install_marketplace_package`)
- **Locations:**
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:1187-1209` (`approve_release`)
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:1511-1513` (`import_release`)
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:1659-1672` (`install_marketplace_package`)
- **Issues:**
  1. `approve_release` only checks `status != "REVOKED"` (`L1196`), allowing already-`ACTIVE`, `APPROVED`, or `QUARANTINED` releases to be re-approved and their status overwritten. It also does not require an explicit `approvedCapabilities` list matching `manifest["permissions"]`, nor does it recompute `canonical_sha256(rel["manifest"]) == rel["artifactSha256"]` to detect DB-side tampering.
  2. `import_release` (`L1511-1513`) uses `if expected_sha and canonical_sha256(manifest) != expected_sha:` — if the caller omits `artifactSha256` or passes `""`, integrity verification is silently skipped.
  3. `install_marketplace_package` (`L1659-1672`) never re-verifies `canonical_sha256(pkg["manifest"]) == pkg["artifactSha256"]` before installing.
- **Required Fix:**
  Enforce strict `status == "PENDING_APPROVAL"` in `approve_release`, require explicit `approvedCapabilities` equality with `permissions`, recompute `canonical_sha256(manifest)` on approve/activate/marketplace install, and make `artifactSha256` mandatory on `import_release`.

### P1-4: Remaining CAS / TOCTOU Gaps & Broken Dependency Cascade Semantics
- **Locations:**
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:1211-1258, 1318-1336, 1358, 1469`
  - `backend/packages/api/src/aiagent_api/ui_customization_v2_routes.py:238-259`
- **Issues:**
  1. `expectedConfigRevision` in `POST /v1/ui/v2/releases/{id}/activate` is optional (`None` skips CAS completely), and neither `expectedRevocationEpoch` nor `expectedSnapshotSha256` (from `/compose/preview`) is accepted or checked. A concurrent revocation or configuration drift between preview and activation goes undetected when `expectedConfigRevision` is omitted.
  2. `disable_extension` (`L1318-1336`) does **not** check or cascade-disable active dependents (unlike `quarantine_extension` and `revoke_release`), leaving active dependent extensions running with a missing required dependency.
  3. `quarantine_extension` (`L1358`) and `revoke_release` (`L1469`) iterate over `ws.dependencies`, which accumulates edges from **all historical/inactive/revoked releases** rather than only currently active releases, causing false-positive cascade disables of unrelated extensions.
- **Required Fix:**
  Make `expectedConfigRevision` (and `expectedRevocationEpoch` / `expectedSnapshotSha256` when activating from preview) mandatory on activation; add safe cascade-disable (or block with diagnostic) to `disable_extension`; compute reverse dependencies strictly from currently `ACTIVE` installations.

### P1-5: Compatibility Engine Schema Mismatch, Missing Budget/Version Checks, Unbounded Preview Input, and Unvalidated Navigation Route
- **Locations:**
  - `backend/packages/domain/src/aiagent_domain/ui_ir_v2.py:2133` vs. `backend/packages/core/src/aiagent_core/ui_customization_v2.py:504-506, 1182-1183`
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:252-659, 2067-2069`
  - `backend/packages/api/src/aiagent_api/ui_customization_v2_routes.py:203-224`
- **Issues:**
  1. **Optional Dependency Schema Mismatch (Live-Reproduced):** `compose_configuration` (`L504-506`) and `create_release` (`L1182-1183`) expect `dependencies[dep_id]` to accept `{"range": "^1.0.0", "optional": true}`, but `validate_manifest_v2` (`ui_ir_v2.py:2133`) only accepts bare `str` values and rejects object-form optional dependencies with `INVALID_SEMVER`.
  2. **Incomplete Compatibility Checks:** `compose_configuration` does not check `minHostVersion` against the current host version, and node-budget accounting only counts raw `len(surf["nodes"])` (plus a hardcoded `+4` for `surfaceRef`), ignoring post-`repeat` expansion (`MAX_EXPANDED_NODES_PER_SURFACE = 512`).
  3. **Unbounded `/compose/preview` Input:** `ui_customization_v2_routes.py:203-224` accepts an unbounded `releaseIds` list (DoS vector).
  4. **Unvalidated `ui.navigation.open` Route:** `ui_customization_v2.py:2067-2069` accepts any string as `route` (including `javascript:` or `https://evil.example`) without restricting to safe allowlisted internal routes or `/ext/...`.
- **Required Fix:**
  Align `validate_manifest_v2` with object-form optional dependencies, enforce `minHostVersion` and expanded node limits in `compose_configuration`, cap `releaseIds` (e.g., `<= 64`), and strictly allowlist `ui.navigation.open` routes.

### P1-6: Migration `0066` Missing Snapshot Foreign Keys & Transactional KV Quota Enforcement
- **Location:** `backend/migrations/0066_ui_customization_platform_v2.up.sql:14-15, 107-120`
- **Issue:**
  1. `ui_workspace_config_head.active_snapshot_id` and `lkg_snapshot_id` (`L14-15`) have no `FOREIGN KEY` constraint referencing `agent.ui_config_snapshots(id)`, allowing dangling snapshot pointers.
  2. While `ui_extension_storage` has a per-row `CHECK (octet_length(value_json::text) <= 16384)` (`L115`), the 32-key / 64-KiB per-extension quota has no DB-level enforcement or transactional `FOR UPDATE` locking in `PostgresUiCustomizationV2Store`, allowing concurrent `kv_set` requests to race past the 32-key / 64-KiB cap once PG persistence is wired.
- **Required Fix:**
  Add `REFERENCES agent.ui_config_snapshots(id)` (via `ALTER TABLE` after `ui_config_snapshots` creation) and enforce per-extension KV count/byte quotas inside a `FOR UPDATE` transaction (or trigger) when persisting to `ui_extension_storage`.

---

## 4. P2 Findings (Medium / Low — Hardening)

- **P2-1 (`ui_ir_v2.py:99`, `ui_customization_v2.py:32`):** `MAX_EVENT_HOPS = 3` is imported in `ui_customization_v2.py` but never referenced or enforced at runtime.
- **P2-2 (`semver.py`, `ui_customization_v2.py`):** `is_legacy_v1_version` is implemented and unit-tested in `test_ui_ir_v2.py` but not wired into `ui_customization_v2.py` when handling migrated `0064` v1 rows.
- **P2-3 (`ui_customization_v2.py:173`):** `canonical_sha256` uses `json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False)` rather than strict RFC 8785 JCS; float serialization (`1.0` vs `1`) can diverge between Python and Rust `serde_json` clients verifying snapshot digests.
- **P2-4 (`test_ui_customization_v2_migration_pg.py`):** Tests execute raw SQL directly against `0066` tables and never instantiate `PostgresUiCustomizationV2Store` against PostgreSQL — which allowed P0-1 to pass CI undetected.

---

## 5. Security Checklist & Test Honesty Audit

### Security Checklist Summary
| Check | Status | Notes |
| --- | --- | --- |
| Migrations `0001`–`0065` untouched | **PASS** | Verified via `git diff origin/integration/rust-mobile-r5-final..HEAD -- backend/migrations/`. |
| Migration `0066` RLS (`ENABLE` + `FORCE` + tenant/owner + `aiagent_ops` SELECT-only) | **PASS** | Verified in SQL (`0066:226-241`) and real PG15 test (`4 passed in 2.46s`). |
| SQL Injection | **PASS** | All queries in `PostgresUiCustomizationV2Store` (`L1697-1778`) use parameterized `%s` placeholders. |
| `#169` Admission & Auth Surface | **PASS** | `app.py` wires `build_ui_customization_v2_router(get_db, scope)` with Bearer/session + `_same_origin_request` + `x-csrf-token` on mutating verbs; `production_gate` on `/v1/multimodal/*` (`multimodal_api.py:33-44`) is untouched; no tenant/owner IDs read from request bodies. |
| Expression Evaluator DoS (`ui_ir_v2.py`) | **PASS** | Strict AST depth/node caps, allowlisted pure ops, no loops/eval/prototype traversal; `semver.py` has no ReDoS. |
| CAS / TOCTOU Fencing | **FAIL** | Broken by **P0-1** (ephemeral per-request store) and **P1-4** (optional `expectedConfigRevision`, missing epoch/snapshot binding). |
| Digest Integrity | **FAIL** | **P1-3** (`import_release` skips empty sha, `approve_release` & `install_marketplace_package` do not re-verify). |
| T-11 Utility Translate / Compact Abuse | **FAIL** | **P0-2** (rate-limit & idempotency bypassed per-request in production) and **P0-3** (fake stub implementations). |
| KV Quota & Secret Protection | **FAIL** | **P0-4** (missing extension/permission check + confirmed JSON-key secret regex bypass) and **P1-6** (no transactional quota lock). |
| CUI-T18 / XSS / Theme Validation | **FAIL** | **P1-1** (`client-theme` completely unvalidated) and **P1-2** (nested `Select.options`/`Table` props bypass CUI-T18 scan). |

### Test Honesty Audit
1. **Mock-Backed PG Store Test Masks Complete Persistence Failure (`test_ui_customization_v2_api.py:649-670`):**
   `test_postgres_store_uses_for_update_cas_and_revocation_epoch` reuses a single in-process `PostgresUiCustomizationV2Store` instance with a stub `_AuthDb` returning hardcoded `{"config_revision": 1, "revocation_epoch": 1}` and only asserts `"ui_workspace_config_head" in all_sql` and `"FOR UPDATE" in all_sql`. It never tests multi-request persistence or verifies writes to the other 6 tables, hiding **P0-1**.
2. **Stub Capability Responses Asserted as Real Success (`test_ui_customization_v2_api.py:183-193`):**
   Tests assert `resp.status_code == 200` on hardcoded stub outputs from `CapabilityDispatcherV2` (**P0-3**).
3. **PG Migration Tests Skip Silently Without `AIAGENT_TEST_PG_URL` (`conftest.py:72-73`):**
   Running `pytest` without `AIAGENT_TEST_PG_URL` skips all 4 PG tests; when run with a real PG15 instance, all 4 pass, but they only test raw SQL rather than `PostgresUiCustomizationV2Store` (**P2-4**).

---

## 6. Final Verdict

**FAIL — Do not accept Phase 9.**
Resolve **P0-1 through P0-4** and **P1-1 through P1-6**, and add real PostgreSQL integration tests that exercise `PostgresUiCustomizationV2Store` through FastAPI across separate HTTP requests (verifying persistence, multi-request CAS rejection, RLS isolation, KV authorization/secret rejection, theme validation, and nested CUI-T18 rejection) before re-submitting for acceptance.
