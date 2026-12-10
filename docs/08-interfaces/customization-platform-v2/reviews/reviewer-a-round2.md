# Independent Review A (Round 2 Re-Audit) — Backend / DB / Security / Authorization

- **Campaign:** AI Customization Platform 2.0 (Phase 9 Final Acceptance — Round 2 Re-Audit)
- **Reviewer:** Independent Reviewer A (Backend / DB / Security / Authorization)
- **Repository:** `/working_dir/c_8c4a41c3318841fd/repo`
- **Branch / Code HEAD:** `integration/customization-platform-v2` @ `0a6c164e4e9bc79fb72278814884318c33c21b00`
- **Prior Review:** `docs/08-interfaces/customization-platform-v2/reviews/reviewer-a-backend-security.md` (HEAD `f426bcc2`, Verdict: FAIL — 4 P0, 6 P1, 4 P2)
- **Audit Date:** 2026-12-10
- **Round 2 Verdict:** **PASS**

| Severity | Round 1 | Round 2 Open | Status |
| --- | ---: | ---: | --- |
| **P0 (Critical — Release Blocker)** | 4 | **0** | All 4 RESOLVED |
| **P1 (High — Security / Correctness)** | 6 | **0** | All 6 RESOLVED |
| **P2 (Medium / Low — Hardening)** | 4 | **4** | Non-blocking follow-ups |

---

## 1. Independent Verification Executed at `0a6c164e`

1. **Git Range & Migration Immutability:**
   - `git rev-parse HEAD` confirmed `0a6c164e4e9bc79fb72278814884318c33c21b00`.
   - `git diff --stat origin/integration/rust-mobile-r5-final..HEAD -- backend/migrations/` confirmed **only** `0066_ui_customization_platform_v2.up.sql` (+269) and `0066_ui_customization_platform_v2.down.sql` (+22) changed; migrations `0001`–`0065` remain 100% untouched.
2. **Unit & API Suite:**
   - `uv run --no-sync pytest -v tests/test_ui_ir_v2.py tests/test_ui_customization_v2_api.py`
   - Result: **26 passed in 7.07s** (0 skipped).
3. **Real PostgreSQL 15 Migration, RLS, & Standalone Store Persistence Suite:**
   - Executed against an ephemeral PostgreSQL 15 instance (`AIAGENT_TEST_PG_URL="postgresql://postgres@127.0.0.1:55442/postgres" uv run --no-sync pytest -v -m pg tests/test_ui_customization_v2_migration_pg.py`).
   - Result: **6 passed in 1.74s** (0 skipped), including `test_0066_head_snapshot_foreign_keys_enforced` and `test_postgres_ui_customization_v2_store_full_persistence_and_rls` (which instantiates a fresh `PostgresUiCustomizationV2Store(dbs["api"])` with zero in-memory state and verifies full persistence, CAS conflict, FORCED RLS isolation, disable/revoke cascade, rollback, device sync, 32-key KV quota, and marketplace install across all 7 tables).
4. **Live Re-Execution of All Round 1 Exploit Repros:**
   - `issubclass(PostgresUiCustomizationV2Store, InMemoryUiCustomizationV2Store)` → `False` (`1_PG_STANDALONE: OK`).
   - `_validate_kv_key_and_value("user_prefs", {"password": "...", "api_key": "...", "token": "eyJ..."})` → rejected with `UNSAFE_KV_VALUE` (HTTP 400).
   - `create_release(..., extension_id="core.hijack", package_kind="client-theme", manifest={"evil": "<script>...", ...})` → rejected with `NAMESPACE_VIOLATION` (HTTP 422).
   - `validate_surface_v2` with `<script>` in `Select.props.options[].label`, `javascript:` in `Table.props.columns[].label`, and `<img onerror=...>` in `Table.props.rows[]` → rejected with `HTML_INJECTION_FORBIDDEN`.
   - `validate_manifest_v2` with `dependencies={"ext.other": {"range": "^1.0.0", "optional": True}}` → `valid=True`.

---

## 2. Finding-by-Finding Verification Table (Round 1 P0 & P1)

| ID | Round 1 Finding | Status | Exact Code Evidence (`file:line` & symbols) |
| --- | --- | --- | --- |
| **P0-1** | `PostgresUiCustomizationV2Store` inherited `InMemoryUiCustomizationV2Store`, did not persist to PG, and was recreated per HTTP request | **RESOLVED** | `ui_customization_v2.py:2049-3389` (`PostgresUiCustomizationV2Store` is now standalone, zero in-memory state, implements full parameterized SQL across all 7 `0066` tables + `ui_customization_releases` with `_set_owner_rls` at `L2059` and `_ensure_and_lock_head` `FOR UPDATE` at `L2062-2102`); `ui_customization_v2_routes.py:103-105` caches `PostgresUiCustomizationV2Store(get_db())` on `request.app.state.ui_customization_v2_store`; verified on real PG15 in `test_ui_customization_v2_migration_pg.py:634-793`. |
| **P0-2** | Per-request `CapabilityDispatcherV2` memory leak via `id(st)` dict & T-11 rate-limit/idempotency bypass | **RESOLVED** | Removed `dispatchers: dict[int, CapabilityDispatcherV2]` in `ui_customization_v2_routes.py:92-126`; added bounded, thread-safe LRU `CapabilityRuntimeTracker` (`ui_customization_v2.py:3636-3683`) cached once on `request.app.state.ui_v2_capability_tracker` (`ui_customization_v2_routes.py:107-112`) and injected into `CapabilityDispatcherV2` (`L114-126`). *(See P2-1 for multi-worker scaling note.)* |
| **P0-3** | `CapabilityDispatcherV2` returned fabricated hardcoded stub data for 6 unwired capabilities | **RESOLVED** | `ui_customization_v2.py:3700-3718, 3776-3823`: `CapabilityDispatcherV2` now accepts real service dependencies (`context_service`, `usage_service`, `translate_service`, `chat_service`, `agent_service`) and returns explicit HTTP 501 `CAPABILITY_UNAVAILABLE` when any service is not configured; verified in `test_ui_customization_v2_api.py` (`test_p0_3_unwired_capabilities_return_501_and_navigation_allowlist`). |
| **P0-4** | Direct KV routes bypassed extension active/permission checks; JSON-keyed secrets bypassed regex filter | **RESOLVED** | `ui_customization_v2.py:1257-1278` (`require_kv_capability` verifies `ACTIVE`, not `quarantined`/`REVOKED`, and `storage.kv.get`/`storage.kv.set` in both `approvedCapabilities` and `permissions`) wired into all 4 `/v1/ui/v2/kv/*` routes (`ui_customization_v2_routes.py:407-460`); `_validate_kv_key_and_value` (`ui_customization_v2.py:1218-1254`) recursively walks all nested dicts/lists checking `KV_FORBIDDEN_KEY_SUBSTRINGS` (`L135-150`), `_PROTO_POLLUTION_KEYS` (`L152`), and expanded `SECRET_REDACT_PATTERNS` (`L120-125`, including `xox*`, `eyJ` JWTs, `Bearer`, private keys). Live repro confirmed blocked (`UNSAFE_KV_VALUE`, 400). |
| **P1-1** | `client-theme` releases bypassed all manifest/security validation on `create_release` | **RESOLVED** | `_validate_release_inputs` (`ui_customization_v2.py:1293-1310`) routes `client-theme` to `_validate_theme_manifest_v2` (`L283-350`), enforcing `EXTENSION_ID_RE`, `RESERVED_NAMESPACE_PREFIXES`, `THEME_MANIFEST_TOP_KEYS` allowlist, recursive `_PROTO_POLLUTION_KEYS` & `_THEME_UNSAFE_PATTERNS` (HTML/JS/`https?://`/`url(`/ `@import`/`data:`), `ALLOWED_THEME_COLOR_KEYS` + hex regex, and WCAG AA `>= 4.5:1` contrast floor. Also invoked in `compose_configuration` (`L510-515`). Live repro confirmed blocked. |
| **P1-2** | Nested CUI-T18 HTML/`javascript:` injection bypass in `validate_surface_v2` (`Select.options`, `Table.columns`/`rows`, `dataModel`/`localState`) | **RESOLVED** | `ui_ir_v2.py:1683-1719` adds iterative `_scan_nested_cui_t18_and_proto` (blocking `_PROTO_POLLUTION_KEYS` and `_has_html_or_code_injection` across nested dicts/lists/keys/strings) and invokes it on `dataModel` (`L1799`), `localState` (`L1809`), and every node's `props` (`L1981-1985`, exempting only `CodeBlock.code`). Live repro confirmed blocked (`HTML_INJECTION_FORBIDDEN`). |
| **P1-3** | `approve_release` lacked strict `PENDING_APPROVAL` guard, `approvedCapabilities`, and digest re-verification; `import_release` skipped empty sha; `install_marketplace_package` skipped digest check | **RESOLVED** | Both `InMemoryUiCustomizationV2Store` (`ui_customization_v2.py:1496-1536, 1860-1878, 2016-2031`) and `PostgresUiCustomizationV2Store` (`L2472-2535, 3010-3028, 3361-3388`) plus `ui_customization_v2_routes.py:267-279` now require `status == "PENDING_APPROVAL"`, exact `approvedCapabilities == permissions`, recomputed `canonical_sha256(manifest)` on approve/activate/marketplace install, and mandatory non-empty `artifactSha256` on `import_release`. |
| **P1-4** | `activate_release` made `expectedConfigRevision` optional and ignored epoch/snapshot; `disable_extension` did not cascade; quarantine/revoke used historical edges | **RESOLVED** | `ui_customization_v2_routes.py:289-307` and `ui_customization_v2.py:1550-1569, 2549-2567` make `expectedConfigRevision` mandatory (422 if missing) and enforce `expectedRevocationEpoch` + `expectedSnapshotSha256` (409 on conflict); `disable_extension` (`L1676-1684`, `L2730-2741`) cascade-disables active dependents; `_active_dependency_edges` (`L1368`) and `_fetch_active_dep_edges_pg` (`L2206-2222`) restrict reverse-dependency edges strictly to currently `ACTIVE` installations. |
| **P1-5** | Optional dependency object schema mismatch; missing `minHostVersion` & expanded `repeat` node budget; unbounded `/compose/preview` `releaseIds`; unvalidated `ui.navigation.open` route | **RESOLVED** | `ui_ir_v2.py:2175-2201` accepts `{"range": ..., "optional": bool}` with strict field/type validation; `compose_configuration` enforces `minHostVersion` (`ui_customization_v2.py:579-595`) and `_estimate_expanded_surface_nodes` (`L352-389, 628-641`); `ui_customization_v2_routes.py:29, 235-242` caps `releaseIds <= 64`; `_validate_navigation_route` (`ui_customization_v2.py:211-213, 3685-3694, 3839`) strictly allowlists safe internal routes and blocks `..`, `//`, `javascript:`, and external URLs. |
| **P1-6** | Migration `0066` lacked FKs on `active_snapshot_id`/`lkg_snapshot_id` and transactional KV quota locking | **RESOLVED** | `0066_ui_customization_platform_v2.up.sql:76-80` adds `FOREIGN KEY` constraints (`ON DELETE SET NULL`) for both `active_snapshot_id` and `lkg_snapshot_id` referencing `agent.ui_config_snapshots(id)` (and `.down.sql:20` drops `ui_workspace_config_head` before `ui_config_snapshots`); `PostgresUiCustomizationV2Store.kv_set` (`ui_customization_v2.py:3138-3172`) acquires `FOR UPDATE` on both `ui_workspace_config_head` and `ui_extension_storage` before checking 32-key / 64-KiB quotas. Verified on real PG15 (`test_0066_head_snapshot_foreign_keys_enforced`, `test_postgres_ui_customization_v2_store_full_persistence_and_rls`). |

---

## 3. Regression Check & Remaining P2 Items

### Regression Check
- **RLS & Cross-Tenant Isolation:** Every query in `PostgresUiCustomizationV2Store` executes inside `self._db.tx(tenant=scope.tenant_id)` with `set_config('aiagent.owner_user_id', scope.user_id, true)` (`L2059-2060`) and explicit `(tenant_id, owner_user_id, workspace_id)` predicates. Verified on real PG15 with a second provisioned tenant returning empty list / 404.
- **SQL Injection:** All newly added SQL statements in `PostgresUiCustomizationV2Store` (`L2060-3388`) use parameterized `%s` placeholders exclusively.
- **Auth / CSRF / `#169` Admission:** `app.py` and `multimodal_api.py` were not modified in the remediation commits; Bearer/session + CSRF + `production_gate` invariants remain intact.

### Remaining P2 Items (Non-Blocking Hardening)
1. **P2-1 (`ui_customization_v2.py:3636-3683`, `ui_customization_v2_routes.py:107-112`):** `CapabilityRuntimeTracker` is bounded and thread-safe per-process (`app.state`), which is solid for single-worker self-hosted Docker deployments, but multi-worker/multi-replica deployments should back T-11 rate limits and idempotency keys with PostgreSQL or Redis.
2. **P2-2 (`ui_customization_v2.py:3755`):** `CapabilityDispatcherV2.execute` checks `capability_id in rel.get("permissions", [])`. Adding an explicit `approvedCapabilities` check (matching `require_kv_capability` at `L1271-1272`) would provide extra defense-in-depth against out-of-band DB tampering.
3. **P2-3 (`ui_customization_v2.py:247`):** `canonical_sha256` uses `json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False)` rather than strict RFC 8785 JCS (float serialization such as `1.0` vs `1` can diverge against Rust `serde_json` if floats appear in manifests).
4. **P2-4 (`ui_ir_v2.py:99`, `semver.py`):** `MAX_EVENT_HOPS` and `is_legacy_v1_version` remain defined/tested but unused in `ui_customization_v2.py`.

---

## 4. Final Verdict

**PASS — Accepted for Phase 9 (Backend / DB / Security / Authorization).**
All 4 P0 and 6 P1 findings from Round 1 are verified resolved in code at `0a6c164e4e9bc79fb72278814884318c33c21b00`, with 26/26 unit/API tests and 6/6 real PostgreSQL 15 migration/RLS/store-persistence tests passing and zero P0/P1 regressions introduced.
