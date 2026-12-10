# Independent Review C — Studio 2.0, Recovery, Bisect/ddmin, Watchdog, Performance, UX & Test Evidence

- **Reviewer**: Independent Reviewer C (Phase 9 Final Acceptance)
- **Repository**: `/working_dir/c_8c4a41c3318841fd/repo`
- **Branch / HEAD**: `integration/customization-platform-v2` @ `f426bcc2`
- **Review Date**: 2026-12-10
- **Overall Verdict**: **FAIL**

---

## Executive Summary & Severity Tally

| Severity | Count | Release Gate Impact |
| --- | ---: | --- |
| **P0 (Blocker)** | **6** | **Blocks Phase 9 acceptance** |
| **P1 (High)** | **7** | **Blocks Phase 9 acceptance** |
| **P2 (Medium / Polish)** | **4** | Non-blocking; recommended before GA |
| **Total** | **17** | **VERDICT: FAIL** |

While several isolated building blocks are well-engineered (notably the SHA-256 content-addressed `ConfigSnapshotLkg` integrity verification, scoped `RevocationTombstoneStore`, 3-failure Safe Mode threshold, bounded `ExtensionBisect`, CUI-T18 strict CSP HTML escaping in Web/Mobile renderers, and deterministic 11-category conflict composition in `client-core`), the system **fails Phase 9 acceptance** on six release-blocking defects:

1. **Fake capability execution across all 6 reference extensions** (`CapabilityDispatcherV2` returns hardcoded numbers/strings and a fake `"[ja] ..."` translation stub instead of executing real backend services).
2. **Broken cross-language Rust/Python Manifest v2 parity** (`contracts/ui_ir_v2_golden_fixtures.json` is never loaded by Rust, and Rust/Python enforce mutually incompatible Manifest v2 schemas that reject each other's outputs).
3. **Broken Rust `client-transport` vs. FastAPI `/v1/ui/v2/*` wire contract** (9 route URLs and multiple request DTOs mismatch between `client-transport` and `ui_customization_v2_routes.py`, causing 404/403 on live calls).
4. **Non-persistent `PostgresUiCustomizationV2Store`** (instantiated fresh per HTTP request and backed by an ephemeral in-memory dict for all tables except two `UPDATE` statements on `ui_workspace_config_head`).
5. **Unwired Studio 2.0 / Extension Manager / Safe Mode UIs** across Desktop, Web, and Mobile (static HTML / standalone test structs never wired into live app shells or backend transport, with missing CAS Patch / Approve / Bisect controls).
6. **Whole-config LKG fallback bypasses individual release quarantine** (`WholeConfigSafeStart::select_lkg_from` checks only `snapshot_sha256`, not `theme_sha256` or `active_extensions` values).

---

## 1. Independent Test Execution & Evidence Audit

All commands below were executed independently against HEAD `f426bcc2` without modifying repository files.

| Suite | Command | Observed Result | Status |
| --- | --- | --- | --- |
| Python UI IR v2 + Golden Fixtures | `backend/.venv/bin/pytest -q tests/test_ui_ir_v2.py` | 10 passed | **VERIFIED PASS** |
| Python Customization v2 API (InMemory) | `backend/.venv/bin/pytest -q tests/test_ui_customization_v2_api.py` | 7 passed (`17 passed in 3.30s` combined) | **VERIFIED PASS (InMemory stub only)** |
| Python Migration 0066 (Real PG15) | `backend/.venv/bin/pytest -q tests/test_ui_customization_v2_migration_pg.py` | **4 skipped in 0.02s** (no live PG15 instance in sandbox) | **BLOCKED_EXTERNAL** |
| Rust `client-theme` (Theme v2 + Recovery/Bisect/ddmin/Watchdog) | `cargo test -p client-theme --test theme_v2_and_recovery_tests` | 6 passed, 0 failed, 0 ignored (`0.00s`) | **VERIFIED PASS** |
| Rust `client-core` (Host/Compat/Action/Event/Scale) | `cargo test -p client-core --test platform_v2_tests` | 20 passed, 0 failed, 0 ignored (`0.02s`) | **VERIFIED PASS** |
| Rust `client-ui-model` (UI IR v2 / SemVer / Expr) | `cargo test -p client-ui-model --test v2_tests` | 9 passed, 0 failed, 0 ignored (`0.01s`) | **VERIFIED PASS (no golden file check)** |
| Rust `client-app-web` (Web v2 DOM/CSP/DTOs) | `cargo test -p client-app-web --test web_v2_tests` | 5 passed, 0 failed, 0 ignored (`0.01s`) | **VERIFIED PASS (unit/HTML only)** |
| Rust `client-mobile-shell` (Mobile v2 Adaptive/CSP) | `cargo test -p client-mobile-shell --test mobile_v2_tests` | 5 passed, 0 failed, 0 ignored (`0.00s`) | **VERIFIED PASS (unit/HTML only)** |
| Rust `client-app-desktop` (Desktop v2 Shell/Studio) | `cargo test -p client-app-desktop --test platform_v2_desktop_tests` | 4 passed, 0 failed, 0 ignored (`0.08s`) | **VERIFIED PASS (headless egui only)** |
| Live PG15 CAS/RLS + Chromium WASM E2E + Windows Native + Android NDK/APK + iOS Xcode | Not executed in sandbox | Not run | **BLOCKED_EXTERNAL** |

**Honesty assessment**:
- No fabricated logs were observed in the audited test files, and all 49 Rust + 17 Python unit tests pass cleanly when run.
- However, `test_ui_customization_v2_migration_pg.py` silently skips (4 skipped) without a live PostgreSQL 15 instance, and `campaign.json` / `feature-parity.md` have not been updated with verified vs. `BLOCKED_EXTERNAL` status (see P1-7).

---

## 2. Detailed Findings

### P0 — Release Blockers (6)

#### P0-1: Fake / Hardcoded Capability Execution Responses Across All 6 Reference Extensions
- **Locations**:
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:2011-2073`
  - `client-ui-rs/crates/client-core/src/reference_extensions.rs:13-453`
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:712-858`
- **Evidence**:
  - In `CapabilityDispatcherV2.execute` (`ui_customization_v2.py:2011-2052`):
    - `context.usage.read` (lines 2011–2012) returns hardcoded `{"usedTokens": 4200, "maxTokens": 128000, "usagePct": 3.28}`.
    - `context.compact.run` (lines 2013–2014) returns hardcoded `{"compacted": True, "savedTokens": 1800, "idempotencyKey": idempotency_key}` without compacting any conversation.
    - `usage.summary.read` (lines 2015–2016) returns hardcoded `{"sessionUsd": 0.14, "monthUsd": 4.82, "requests": 19}`.
    - `chat.message.translate` (lines 2040–2045) returns a fake stub `f"[{target_lang}] {text[:TRANSLATE_MAX_OUTPUT_TOKENS]}"` without invoking any translation provider/model.
    - `chat.messages.send` (lines 2046–2050) returns hardcoded `{"queued": True, "messageId": uuid7(), ...}` without writing or queueing any chat message.
    - `agent.task.read` (lines 2051–2052) returns hardcoded `{"activeTasks": [{"id": "task-1", "status": "running", "progress": 60}]}`.
  - On the client side, all 6 Rust reference extension manifests (`reference_extensions.rs:13-453`) hardcode display literals (`"62%"`, `"$0.14"`, `"75"`, `"3 / 4"`, `"2"`) directly in `nodes[*].props` instead of binding to live capability responses.
- **Impact**: Directly violates Phase 3/6/9 acceptance criteria ("6 reference extensions working simultaneously without fake success").
- **Required Fix**: Wire each capability in `CapabilityDispatcherV2` to the real backend services (or fail honestly with `501 NOT_IMPLEMENTED` / explicit capability unavailable status rather than returning fabricated success payloads), and bind reference extension surfaces to live data projections.

#### P0-2: Cross-Language Rust vs. Python Manifest v2 Schema Divergence & Missing Rust Golden Fixture Parity
- **Locations**:
  - `contracts/ui_ir_v2_golden_fixtures.json:593-800`
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:675-696`
  - `backend/tests/test_ui_ir_v2.py:36-43,178-196`
  - `client-ui-rs/crates/client-ui-model/src/v2.rs:2878-2910`
  - `client-ui-rs/crates/client-ui-model/tests/v2_tests.rs:580-620`
  - `client-ui-rs/crates/client-core/src/reference_extensions.rs:13-453`
- **Evidence**:
  - `contracts/ui_ir_v2_golden_fixtures.json` is referenced **zero times** anywhere in `client-ui-rs/` (only Python `backend/tests/test_ui_ir_v2.py` loads it).
  - Python and Rust enforce **mutually incompatible Manifest v2 schemas**:
    - **Python / Golden Fixtures**: top-level keys `contributes` (`slots[].slotId`, `commands`), `permissions`, `integrity` (`catalogId`, `wasmAllowed`, `scriptAllowed`), `kind`, `name`, `displayName`, `minHostVersion`, `platforms: ["desktop_egui", "web_wasm_dom", "android", "ios"]`.
    - **Rust `client-ui-model`**: strict `MANIFEST_V2_TOP_KEYS` rejecting unknown keys with `RejectCode::UNKNOWN_FIELD` (`v2.rs:2901-2908`), expecting `contributions` (`[].slot`, `[].surfaceId`), `surfaces`, `capabilities`, top-level `catalogId`, `fallback`, `license`, `provenance`, `platforms: ["desktop", "web", "android", "ios"]`.
- **Impact**: Any Manifest v2 generated or exported by the Python backend (or from `contracts/ui_ir_v2_golden_fixtures.json`) is rejected by Rust clients, and any Rust reference manifest is rejected by the Python backend.
- **Required Fix**: Unify Manifest v2 schema and platform identifiers across Rust, Python, and `contracts/ui_ir_v2_golden_fixtures.json`, and add a Rust integration test in `client-ui-model` that loads and validates every section (`valid_surfaces_v2`, `valid_manifests_v2`, `semver_vectors`, `expr_vectors`, `negative_threat_cases`) of `contracts/ui_ir_v2_golden_fixtures.json`.

#### P0-3: Rust `client-transport` vs. Backend FastAPI `/v1/ui/v2/*` Route & DTO Contract Mismatch
- **Locations**:
  - `client-ui-rs/crates/client-transport/src/customization_v2.rs:12-55`
  - `client-ui-rs/crates/client-app-web/tests/web_v2_tests.rs:247-377`
  - `backend/packages/api/src/aiagent_api/ui_customization_v2_routes.py:89-450`
- **Evidence**: Nine route paths and multiple request DTOs disagree between Rust `client-transport` and the FastAPI router:
  - `ROUTE_UI_V2_INSTALLATIONS` (`/v1/ui/v2/installations`) -> **404** (backend only exposes `GET /v1/ui/v2/state`).
  - `ROUTE_UI_V2_COMPOSE` (`/v1/ui/v2/compose`, field `candidateReleaseIds`) vs. `POST /v1/ui/v2/compose/preview` (field `releaseIds`) -> **404**.
  - `ROUTE_UI_V2_ACTIVATE` (`/v1/ui/v2/activate`, `releaseIds` + `expectedSnapshotSha256`) vs. `POST /v1/ui/v2/releases/{release_id}/activate` (`expectedArtifactSha256`) -> **404**.
  - `ROUTE_UI_V2_PROMOTE_LKG` (`/v1/ui/v2/promote-lkg`) vs. `POST /v1/ui/v2/lkg/promote` -> **404**.
  - `ROUTE_UI_V2_IMPORT` (`/v1/ui/v2/import`) vs. `POST /v1/ui/v2/releases/import` -> **404**.
  - `route_ui_v2_release_disable` / `quarantine` (`/v1/ui/v2/releases/{id}/disable|quarantine`) vs. `POST /v1/ui/v2/extensions/{extension_id}/disable|quarantine` -> **404**.
  - `route_ui_v2_sync_device` (`/v1/ui/v2/sync/{device_id}`) vs. `POST /v1/ui/v2/devices/sync` -> **404**.
  - `route_ui_v2_extension_storage_key` (`/v1/ui/v2/extensions/{ext}/storage/{key}`) vs. `/v1/ui/v2/kv/{extension_id}/{key}` -> **404**.
  - `CapabilityExecuteV2Request` omits `userConfirmed` (backend requires `userConfirmed: true` for `user_confirm` tier -> **403 `USER_CONFIRM_REQUIRED`**); `RollbackV2Request` sends `targetSnapshotId` while backend reads `targetRevision` (int).
- **Impact**: Rust clients (Desktop/Web/Mobile) cannot talk to the live backend API.
- **Required Fix**: Align `client-transport/src/customization_v2.rs` and `ui_customization_v2_routes.py` on a single canonical route table and JSON schema, verified by an end-to-end Rust-to-FastAPI contract test.

#### P0-4: `PostgresUiCustomizationV2Store` Is Ephemeral In-Memory & Instantiated Per-Request
- **Locations**:
  - `backend/packages/api/src/aiagent_api/ui_customization_v2_routes.py:94-100`
  - `backend/packages/api/src/aiagent_api/app.py:784`
  - `backend/packages/core/src/aiagent_core/ui_customization_v2.py:1675-1780`
- **Evidence**:
  - `_resolve_store` (`ui_customization_v2_routes.py:100`) executes `return PostgresUiCustomizationV2Store(get_db())` on every request whenever `app.state.ui_customization_v2_store` is not pre-populated (`app.py:784` does not set it).
  - `PostgresUiCustomizationV2Store` (`ui_customization_v2.py:1675-1780`) subclasses `InMemoryUiCustomizationV2Store` and only overrides `activate_release` and `revoke_release` to lock/update `agent.ui_workspace_config_head`. All other methods (`create_release`, `approve_release`, `get_state`, `list_releases`, `promote_lkg`, `rollback`, `disable_extension`, `quarantine_extension`, `sync_device`, `kv_*`, `marketplace_*`) read/write only `self._workspaces` in memory and never persist to the 0066 PostgreSQL tables.
- **Impact**: In real PostgreSQL deployments, state created in one HTTP request vanishes on the next request (`404 NOT_FOUND`), and migration 0066 tables remain unused by the API layer.
- **Required Fix**: Implement full PostgreSQL SQL persistence across all 7 tables from migration `0066` inside `PostgresUiCustomizationV2Store` (under `FORCED RLS` `aiagent.tenant_id` / `aiagent.owner_user_id`), and cover full API lifecycle tests against real PG15.

#### P0-5: Studio 2.0, Extension Manager & Safe Mode/Bisect UIs Are Unwired Dead Shells Across Desktop, Web, and Mobile
- **Locations**:
  - Desktop: `client-ui-rs/crates/client-app-desktop/src/studio_panel.rs:1048-1412`, `client-ui-rs/crates/client-app-desktop/src/shell.rs:110-224`
  - Web: `client-ui-rs/crates/client-app-web/src/customization_v2_ui.rs:495-740`, `client-ui-rs/crates/client-app-web/src/lib.rs:350,423`
  - Mobile: `client-ui-rs/crates/client-mobile-shell/src/customization_v2.rs:665-938`
- **Evidence**:
  - **Desktop**: `DesktopStudioV2Controller` and `render_desktop_platform_v2_shell` are never invoked from the main desktop application shell (only from `platform_v2_desktop_tests.rs`). Inside `DesktopStudioV2Controller::render` (`studio_panel.rs:1325-1411`), there is **no** prompt text input, **no** Generate button, **no** CAS Patch button, **no** Approve button, and **no** Bisect trigger. `patch_draft` (`studio_panel.rs:1173-1184`) accepts raw JSON without any `expected_base_artifact_sha256` CAS check and makes no HTTP call.
  - **Web**: `render_studio_v2_html`, `render_extension_manager_html`, and `render_safe_mode_bisect_html` emit buttons with `data-v2-studio-action`, `data-v2-mgr-action`, `data-v2-safe-action`, and `data-v2-bisect-action` attributes that have **zero** event listeners or action handlers anywhere in `client-app-web/src/`. `WebAppController.customization_v2` is initialized to `new_empty()` and never rendered.
  - **Mobile**: `render_mobile_customization_v2_html` is re-exported in `lib.rs` but has no action handler wiring for `studio_v2_generate`, `studio_v2_rollback`, `toggle_extension`, or `invoke_extension_action`. `render_studio_v2_sheet` (`customization_v2.rs:866-893`) omits CAS Patch, manifest diff/diagnostics, digest-bound Approve, and Extension Bisect controls completely.
- **Impact**: Users cannot actually trigger Studio 2.0 generation/patching/approval, extension toggling, or bisect from the live Desktop, Web, or Mobile UIs.
- **Required Fix**: Wire Platform 2.0 shells, Studio 2.0 controls (prompt, generate, CAS patch, preview/diff/diagnostics, digest-bound approve), Extension Manager, and Safe Mode/Bisect flows into the live Desktop, Web, and Mobile controllers and transport layer.

#### P0-6: Whole-Config LKG Fallback Bypasses Individual Extension/Theme Quarantine
- **Locations**: `client-ui-rs/crates/client-theme/src/recovery.rs:255-261,295-301`
- **Evidence**:
  - `WholeConfigSafeStart::validate_sync_desired` (lines 255–261) correctly checks `snapshot_sha256`, `theme_sha256`, AND every `rel_sha` in `active_extensions.values()` against `self.quarantined_releases`.
  - However, `WholeConfigSafeStart::select_lkg_from` (lines 295–301) checks **only** `!self.quarantined_releases.contains(&candidate.snapshot_sha256)` — omitting `candidate.theme_sha256` and `candidate.active_extensions.values()`.
- **Impact**: An extension or theme quarantined at runtime (e.g., due to crashes or watchdog escalation) can be silently re-loaded if it was part of a prior LKG snapshot, breaking the anti-unquarantine safety invariant.
- **Required Fix**: Apply the exact same `snapshot_sha256` + `theme_sha256` + `active_extensions.values()` quarantine check inside `select_lkg_from`.

---

### P1 — High-Priority Defects (7)

#### P1-1: `WholeConfigSafeStart::purge_ephemeral_on_logout` Retains Previous Account's `lkg_ring`
- **Location**: `client-ui-rs/crates/client-theme/src/recovery.rs:268-272`
- **Evidence**: `purge_ephemeral_on_logout` clears `pending_candidate`, `consecutive_failures`, and `in_safe_mode`, but leaves `lkg_ring` (which holds `payload_json`, `active_extensions`, `theme_release_id`) and `quarantined_releases` intact.
- **Impact**: Reusing the recovery controller across logout/account-switch or workspace-switch risks cross-account LKG snapshot leakage while `RevocationTombstoneStore` is properly scoped by `(canonical_origin, principal_hash)`.
- **Required Fix**: Clear `lkg_ring` (and scope/clear ephemeral `quarantined_releases`) on logout while retaining `RevocationTombstoneStore` on disk.

#### P1-2: `GlobalWatchdogBudget.max_global_updates_per_sec` (30/s) Is Never Enforced
- **Location**: `client-ui-rs/crates/client-theme/src/recovery.rs:14,456,591-639`
- **Evidence**: `DEFAULT_GLOBAL_MAX_UPDATES_PER_SEC = 30` and `GlobalWatchdogBudget.max_global_updates_per_sec` are defined, but `ExtensionWatchdog::enforce_global_fairness` (lines 591–639) only checks `max_global_nodes` and `max_global_render_ms` and never tracks or enforces global update rate.
- **Required Fix**: Aggregate per-extension `events_per_sec` (or update counts) in `enforce_global_fairness` and throttle/degrade the highest-rate extension when global updates exceed `max_global_updates_per_sec`.

#### P1-3: Single Quarantined Extension Can Escalate Global Watchdog State to `SafeMode`
- **Location**: `client-ui-rs/crates/client-theme/src/recovery.rs:563-585`
- **Evidence**: `ExtensionWatchdog::record_sample` increments `rec.violations` and steps `rec.state` from `Quarantined` -> `FallbackToLkg` -> `SafeMode`, then copies `rec.state` directly into `self.global_state`. Once an extension is `Quarantined`, it should be isolated rather than permitted to escalate the entire host into global `SafeMode`.
- **Required Fix**: Cap single-extension escalation at `Quarantined` (ignoring further samples from already-quarantined extensions) and reserve `FallbackToLkg` / `SafeMode` for multi-extension / host-level global budget exhaustion or repeated startup failures.

#### P1-4: `DeltaDebugger` (`ddmin`) Lacks `side_effects_disabled` Guard and Empty-Set Host-Fault Check
- **Location**: `client-ui-rs/crates/client-theme/src/recovery.rs:883-997`
- **Evidence**: Unlike `ExtensionBisect` (lines 715–729), `DeltaDebugger` has no `side_effects_disabled` flag/guard and does not probe `&[]` before minimizing. If the host fails even with zero extensions enabled, `DeltaDebugger::minimize` can waste probe budget or report a misleading minimal subset instead of `Inconclusive`.
- **Required Fix**: Add `side_effects_disabled: bool` enforcement (returning `Inconclusive` if `false`) and an initial `&[]` host-fault probe to `DeltaDebugger::minimize`.

#### P1-5: `StudioV2Service.generate_v2` and `patch_v2` Are Static Template Builders, Not Model-Gateway NL Generation
- **Location**: `backend/packages/core/src/aiagent_core/ui_customization_v2.py:1788-1936`
- **Evidence**: `generate_v2` never calls the Model Gateway (`model_routes` / LLM); it either clones `REFERENCE_EXTENSIONS[extension_id]` or inserts `sanitized_prompt[:200]` into a single `Text` node. `patch_v2` ignores `prompt` semantics entirely (after regex filtering) and only bumps `version`, optionally updates `displayName`, and appends `add_capabilities`.
- **Required Fix**: Integrate real Model Gateway structured generation/patching (with JSON schema validation + repair loop) or clearly scope and document deterministic template mode vs. LLM mode.

#### P1-6: Scale & Performance Benchmarks Cover Only `CompatibilityEngine::compose`, Omitting Overflow, Watchdog & Render Budgets
- **Location**: `client-ui-rs/crates/client-core/tests/platform_v2_tests.rs:943-1000`
- **Evidence**: `composition_scale_100_installed_20_enabled_50_enabled_51_blocked` verifies 100 installed / 20 enabled (`< 250ms`), 50 enabled (`ACTIVE_EXTENSIONS_SOFT_CAP_EXCEEDED`, `< 500ms`), and 51 blocked (`ACTIVE_EXTENSIONS_HARD_CAP_EXCEEDED`), but uses 1-node surfaces with no expressions, no event subscriptions, no `ExtensionHost` overflow grouping verification at 20/50 scale, no `ExtensionWatchdog` global fairness check at scale, and no Desktop/Web/Mobile render frame-time measurement.
- **Required Fix**: Extend the scale benchmark to exercise `ExtensionHost` slot overflow grouping, `ExprAst` evaluation, `EventBusV2`, `ExtensionWatchdog`, and headless egui / Web DOM / Mobile HTML render timings at 20 and 50 active extensions.

#### P1-7: Phase 9 Campaign & Test Evidence Tracking Unreconciled (`campaign.json`, `feature-parity.md`, `acceptance-ledger.json`)
- **Locations**:
  - `docs/08-interfaces/customization-platform-v2/campaign.json:23-34`
  - `docs/08-interfaces/customization-platform-v2/feature-parity.md:5-17`
  - `backend/tests/test_ui_customization_v2_migration_pg.py:19`
- **Evidence**:
  - `campaign.json` still lists `phase_0: IN_PROGRESS` and `phase_1..phase_9: PENDING`; `feature-parity.md` still lists every platform cell as `PLANNED`.
  - No `acceptance-ledger.json` exists separating locally verified tests from `BLOCKED_EXTERNAL` items (live PG15 migration/RLS suite which skipped `4/4` here, Chromium WASM E2E, Windows native egui, Android NDK/APK, iOS Xcode).
- **Required Fix**: Produce an honest `acceptance-ledger.json` and update `campaign.json` and `feature-parity.md` with exact commands, pass/fail/skip counts, and explicit `BLOCKED_EXTERNAL` classifications.

---

### P2 — Medium / Polish Findings (4)

1. **P2-1 — Stale v1 Package Kind & Tier Labels in Desktop `studio_panel.rs`**:
   - `client-ui-rs/crates/client-app-desktop/src/studio_panel.rs:19-39` still labels `ClientTheme` as `"Client Theme (Tier 1)"` and `UiWidget` as `"UI Widget (Tier 2)"` (`as_str() -> "ui_widget"`), conflicting with Platform 2.0 Tier 0 (Theme) / Tier 1 (`client-ui` UI IR v2).
2. **P2-2 — `DesktopStudioV2Controller::rollback_to_lkg` Skips Tombstone Revocation Check**:
   - `client-ui-rs/crates/client-app-desktop/src/studio_panel.rs:1271-1290` calls `lkg.verify_integrity()` but does not verify `!self.tombstones.is_snapshot_revoked(&lkg)` before restoring active extensions.
3. **P2-3 — `DesktopStudioV2Controller::run_bisect` `recently_changed` Index Bug**:
   - `client-ui-rs/crates/client-app-desktop/src/studio_panel.rs:1308-1318` filters `c.enabled` and then checks `idx == self.candidates.len().saturating_sub(1)` against the unfiltered vector length, so `recently_changed` is always `false` whenever any extension is disabled.
4. **P2-4 — Unaudited `preview_html` Splice in Web Studio Renderer**:
   - `client-ui-rs/crates/client-app-web/src/customization_v2_ui.rs:547-551` appends `&state.preview_html` directly into the Studio 2.0 HTML string without auditing it via `CuiT18Policy::audit_strict_csp_html` at render time.

---

## 3. Verified Strengths (What Passed Audit)

- **Recovery Primitives (`client-theme/src/recovery.rs`)**: Content-addressed SHA-256 `ConfigSnapshotLkg` integrity verification (`lines 24-100`), 3-failure Safe Mode threshold (`MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE = 3`), zero-PII `(canonical_origin, principal_hash)` `RevocationTombstoneStore` persistence (`lines 115-182`), and bounded `ExtensionBisect` with `side_effects_disabled` guard, empty-set host-fault check, and honest `NonReproducible` / `MultiExtensionInteraction` / `Inconclusive` reporting (`lines 708-829`).
- **CSP & XSS Defenses (`client-app-web/src/customization_v2_ui.rs`, `client-mobile-shell/src/customization_v2.rs`)**: Strict HTML escaping, CSSOM `--aiagent-*` property validation (`is_safe_cssom_property`), zero inline `style=` / `on*=` / `<script>`, mandatory `[Extension: <displayName>]` provenance chrome, `44px`/`48dp` touch targets, and `MOBILE_MAX_VISIBLE_CONTRIBUTIONS = 12` overflow drawer.
- **Scale Cap Enforcement (`client-core/tests/platform_v2_tests.rs:943-1000`)**: Soft cap (24 -> `WARNING`) and hard cap (50 -> 51 `BLOCKED`) are enforced deterministically and fast (`< 20ms` total test time for 100 installed / 20 / 50 / 51).
- **Python Golden Corpus & Threat T-11 Controls (`test_ui_ir_v2.py`, `test_ui_customization_v2_api.py`)**: All 29 UI IR v2 components, 16 slots, SemVer 2.0.0 vectors, bounded `ExprAst` fuel, 18+ negative threat cases, KV quotas (16 KiB/key, 64 KiB/ext, 32 keys), and translate 16 KiB / 20 req/min caps pass cleanly in Python.
