# Independent Review C — Round 2 Re-Audit (Studio 2.0, Recovery/LKG/Watchdog/Bisect/ddmin, Golden Parity, Transport & Scale)

- **Reviewer**: Independent Reviewer C (Read-Only Re-Audit)
- **Target Branch / Commit**: `integration/customization-platform-v2` @ `0a6c164e4e9bc79fb72278814884318c33c21b00`
- **Baseline Compared Against**: Round 1 HEAD `f426bcc2` (`docs/08-interfaces/customization-platform-v2/reviews/reviewer-c-studio-ux-perf.md`)
- **Date**: 2026-12-10
- **Verdict**: **FAIL (1 Newly Introduced Code P1 Regression; All 6 Round 1 P0s & All 6 Round 1 Code P1s RESOLVED)**
- **Open Issue Counts (Code)**: **0 P0 / 1 P1 (`P1-R1`) / 3 P2** *(Round 1 `P1-7` docs/ledger sync is tracked separately as pending the final docs commit, not a code blocker.)*

---

## 1. Executive Summary

All **6 Round 1 P0s (`P0-1` through `P0-6`)** and all **6 Round 1 code P1s (`P1-1` through `P1-6`)** are **RESOLVED** at `0a6c164e4e9bc79fb72278814884318c33c21b00`, and **2 of 4 Round 1 P2s (`P2-1`, `P2-4`)** are also **RESOLVED**. Every independent Python (`26 passed, 6 skipped` PG15 external) and Rust (`57 passed, 0 failed` across 6 crates) test suite passed with zero failures.

However, Round 2 regression inspection uncovered **1 newly introduced Code P1 regression (`P1-R1`)** in the new `WebCustomizationV2Runtime` action dispatcher (`client-ui-rs/crates/client-app-web/src/customization_v2_ui.rs`): 7 of the `data-v2-mgr-action`, `data-v2-safe-action`, and `data-v2-bisect-action` attribute values emitted in the rendered Web HTML do not match the `match action` arms in `handle_manager_action`, `handle_safe_mode_action`, and `handle_bisect_action`, causing clicks on those buttons routed through `web_app_dispatch_v2_action` to fail with `Err("unsupported ... action")`. Fixing `P1-R1` will bring Code P0/P1 counts to **0 P0 / 0 P1** for full code sign-off.

---

## 2. Finding-by-Finding Verification Table (Round 1 → Round 2)

| ID | Severity | Round 1 Summary | Round 2 Status | Exact File, Symbol & Line Evidence |
|---|---|---|---|---|
| **P0-1** | P0 | Fake/hardcoded capability responses across all 6 reference extensions | **RESOLVED** | `backend/packages/core/src/aiagent_core/ui_customization_v2.py:3697-3859` (`CapabilityDispatcherV2`): removed all fabricated responses; delegates to injected `_context_service`, `_usage_service`, `_translate_service`, `_chat_service`, `_agent_service`, and fails closed with HTTP `501 CAPABILITY_UNAVAILABLE` when unwired (`:3776-3823`). Also enforces Threat T-11 sliding-window rate limit (`CapabilityRuntimeTracker`, `:3636-3683`), `user_confirmed` + `idempotency_key` replay cache (`:3763-3771, 3856-3858`), and strict internal route allowlist (`_validate_navigation_route`, `:3685-3694`). |
| **P0-2** | P0 | Rust vs. Python Manifest v2 schema divergence & missing Rust golden fixture parity | **RESOLVED** | `client-ui-rs/crates/client-ui-model/tests/v2_tests.rs:785-962` (`golden_fixtures_v2_100_percent_parity`): loads `contracts/ui_ir_v2_golden_fixtures.json` via `include_str!` and validates all 2 `valid_surfaces_v2`, 6 `valid_manifests_v2`, all `semver_vectors` (5 valid, 10 invalid, 9 compare, 14 matches, 5 legacy_v1), all `expr_vectors` (10 valid, 6 invalid), and all 22 `negative_threat_cases`. |
| **P0-3** | P0 | Rust `client-transport` vs. FastAPI `/v1/ui/v2/*` route & DTO mismatch | **RESOLVED** | `client-ui-rs/crates/client-transport/src/customization_v2.rs:13-88, 185-410`: aligned all route paths (`/v1/ui/v2/state`, `/compose/preview`, `/releases/{release_id}/activate`, `/lkg/promote`, `/releases/import`, `/extensions/{ext_id}/disable`, `/extensions/{ext_id}/quarantine`, `/devices/sync`, `/kv/{ext_id}/{key}`) and request DTOs (`ComposeV2Request.release_ids`, `ActivateV2Request.expected_artifact_sha256`, `RollbackV2Request.target_revision`, `CapabilityExecuteV2Request.user_confirmed`, `DeviceSyncV2Request.device_id`). |
| **P0-4** | P0 | `PostgresUiCustomizationV2Store` ephemeral in-memory & instantiated per-request | **RESOLVED** | `backend/packages/core/src/aiagent_core/ui_customization_v2.py:2049-3410` (`PostgresUiCustomizationV2Store`): full PostgreSQL 0066 CAS implementation across all 7 tables + `ui_customization_releases` with FORCED RLS (`_set_owner_rls`, `:2059-2060`) and `SELECT ... FOR UPDATE` on `agent.ui_workspace_config_head` (`_ensure_and_lock_head`, `:2062-2102`). `backend/packages/api/src/aiagent_api/ui_customization_v2_routes.py:97-105` (`_resolve_store`) caches the store singleton on `request.app.state.ui_customization_v2_store`. |
| **P0-5** | P0 | Studio 2.0, Extension Manager & Safe Mode/Bisect UIs unwired across Desktop, Web, Mobile | **RESOLVED** *(see `P1-R1`)* | **Desktop**: `client-app-desktop/src/state.rs:112-113, 315-316, 1397-1404` wires `DesktopPlatformV2ShellState` & `DesktopStudioV2Controller` into `DesktopAppState` / `CenterView::Studio`; `studio_panel.rs:1192-1211, 1390-1476` adds `patch_draft_cas` and Studio 2.0 UI controls. **Web**: `client-app-web/src/lib.rs:661-688, 1331-1336, 2349, 2372, 6436-6453` wires `WebCustomizationV2Runtime` and `web_app_dispatch_v2_action`. **Mobile**: `client-mobile-shell/src/customization_v2.rs` uses shared `render_surface_v2_html`; `client-app-android/src/lib.rs:357-374, 467, 1827-1899, 2808-2818` and `client-app-ios/src/ffi.rs` wire Platform 2.0 state, commands, logout reset, and HTML rendering. |
| **P0-6** | P0 | Whole-config LKG fallback bypasses individual extension/theme quarantine | **RESOLVED** | `client-ui-rs/crates/client-theme/src/recovery.rs:297-309` (`WholeConfigSafeStart::select_lkg_from`): checks `snapshot_sha256`, `theme_sha256`, and all `active_extensions.values()` against `quarantined_releases`. Verified by `lkg_selection_skips_quarantined_theme_or_extension_and_logout_purges_lkg` (`theme_v2_and_recovery_tests.rs:543-575`). |
| **P1-1** | P1 | `purge_ephemeral_on_logout` retains previous account's `lkg_ring` | **RESOLVED** | `client-ui-rs/crates/client-theme/src/recovery.rs:268-274` (`purge_ephemeral_on_logout`): clears `self.lkg_ring` and `self.quarantined_releases` while keeping revocation tombstones retained separately. Verified at `theme_v2_and_recovery_tests.rs:571-574`. |
| **P1-2** | P1 | `GlobalWatchdogBudget.max_global_updates_per_sec` (30/s) never enforced | **RESOLVED** | `client-ui-rs/crates/client-theme/src/recovery.rs:617-656` (`ExtensionWatchdog::record_frame_and_events`): aggregates `last_events_per_sec` across extensions and throttles highest-rate extensions when aggregate exceeds `max_global_updates_per_sec` (30/s). Verified at `theme_v2_and_recovery_tests.rs:578-600`. |
| **P1-3** | P1 | Single quarantined extension can escalate global watchdog state to `SafeMode` | **RESOLVED** | `client-ui-rs/crates/client-theme/src/recovery.rs:589-599`: caps per-extension escalation at `WatchdogState::Quarantined` and caps `global_state` propagation at `<= WatchdogState::Quarantined`. |
| **P1-4** | P1 | `DeltaDebugger` (`ddmin`) lacks `side_effects_disabled` guard and empty-set host-fault check | **RESOLVED** | `client-ui-rs/crates/client-theme/src/recovery.rs:902-977` (`DeltaDebugger::run`): adds `side_effects_disabled: bool` (defaults `true`; returns `DeltaDebugOutcome::Inconclusive { probes_used: 0 }` if `false`) and probes `&[]` first to detect host-level faults before minimizing extensions. Verified at `theme_v2_and_recovery_tests.rs:602-616`. |
| **P1-5** | P1 | `StudioV2Service.generate_v2` / `patch_v2` are static templates without LLM gateway hook | **RESOLVED** | `backend/packages/core/src/aiagent_core/ui_customization_v2.py:3429-3571` (`StudioV2Service`): adds injectable `invoker`, calls `_try_llm_manifest` on secret-redacted prompts, validates output via `_validate_release_inputs`, and reports `"generationMode": "llm_gateway"` vs `"deterministic_template"` honestly. `ui_customization_v2_routes.py:128-132` resolves `app.state.ui_v2_studio_invoker`. |
| **P1-6** | P1 | Scale benchmarks cover only `CompatibilityEngine::compose`, omitting overflow, watchdog & render/eval budgets | **RESOLVED** | `client-ui-rs/crates/client-core/tests/platform_v2_tests.rs:993-1135` (`composition_scale_100_installed_20_enabled_50_enabled_51_blocked`): benchmarks `CompatibilityEngine::compose`, `ExtensionHost` overflow grouping (`visible=6`, `overflow=count-6`), `ExprAst` evaluation, `EventBusV2` dispatch, and `ExtensionWatchdog` global fairness at 20-enabled (100 installed) and 50-enabled scale, plus 51-enabled fail-closed blocking. |
| **P1-7** | P1 | Campaign/ledger/parity docs unreconciled (`campaign.json`, `feature-parity.md`, `acceptance-ledger.json`) | **PENDING FINAL DOCS COMMIT** | Expected to be reconciled in the final docs commit right after Round 2 code sign-off (not a code blocker). |
| **P2-1** | P2 | Stale v1 package kind & tier labels in Desktop `studio_panel.rs` | **RESOLVED** | `client-ui-rs/crates/client-app-desktop/src/studio_panel.rs:28, 35-36`: updated to `"client-theme"`, `"Client Theme (Tier 0)"`, `"UI Widget (Tier 1)"`. Verified by `desktop_safe_mode_resets_theme_v2_to_builtin_defaults_and_tier_labels_are_0_and_1` and `studio_package_kind_client_theme_uses_hyphenated_contract_r09_p1_10`. |
| **P2-2** | P2 | `DesktopStudioV2Controller::rollback_to_lkg` skips tombstone revocation check | **OPEN** | `client-ui-rs/crates/client-app-desktop/src/studio_panel.rs:1307-1326`: `rollback_to_lkg` still pops from `lkg_ring` without verifying `!self.tombstones.is_snapshot_revoked(&lkg)`. |
| **P2-3** | P2 | `DesktopStudioV2Controller::run_bisect` `recently_changed` index bug | **OPEN** | `client-ui-rs/crates/client-app-desktop/src/studio_panel.rs:1344-1354`: still compares `idx == self.candidates.len().saturating_sub(1)` against unfiltered `candidates.len()`. |
| **P2-4** | P2 | Unaudited `preview_html` splice in Web Studio renderer | **RESOLVED** | `client-ui-rs/crates/client-app-web/src/customization_v2_ui.rs:331-346`: now audits `state.preview_html` via `CuiT18Policy::default().audit_strict_csp_html(&state.preview_html)` before embedding; verified by `studio_v2_preview_html_blocks_script_event_handler_and_inline_style`. |

---

## 3. Newly Introduced Regressions & Operational Notes (Round 2)

### NEW P1-R1 (Code Blocker): Web HTML `data-v2-*-action` Attributes Mismatch `WebCustomizationV2Runtime` Action Handlers
- **Locations**:
  - Rendered HTML buttons: `client-ui-rs/crates/client-app-web/src/customization_v2_ui.rs:371, 386, 398, 426, 436`
  - Action handlers: `client-ui-rs/crates/client-app-web/src/customization_v2_ui.rs:612-723`
  - WASM entrypoint: `client-ui-rs/crates/client-app-web/src/lib.rs:6436-6453` (`web_app_dispatch_v2_action`)
- **Defect**: `web_app_dispatch_v2_action` forwards DOM action strings verbatim to `handle_manager_action`, `handle_safe_mode_action`, and `handle_bisect_action`, but 7 button action values emitted by the HTML renderers are not accepted by the handlers:
  - `data-v2-mgr-action` emits `"promote-lkg"` (`:371`), `"toggle"` (`:386`), `"revoke"` (`:386`), and `"install-pkg"` (`:398`), whereas `handle_manager_action` (`:617-655`) only matches `"enable" | "disable" | "rollback" | "sync" | "install_marketplace"`.
  - `data-v2-safe-action` emits `"restore-standard"` and `"rollback-lkg"` (`:426`), whereas `handle_safe_mode_action` (`:660-680`) only matches `"enter" | "exit" | "rollback_lkg"`.
  - `data-v2-bisect-action` emits `"abort"` (`:436`), whereas `handle_bisect_action` (`:685-722`) only matches `"start" | "good" | "bad" | "reset"`.
- **Impact**: Clicking any of those 7 rendered buttons in the Web UI fails with `Err("unsupported ... action: ...")`. The unit test `live_web_app_controller_mounts_v2_slots_panel_and_dispatches_actions` bypassed this by invoking `"enable"`, `"rollback_lkg"`, and `"reset"` directly rather than testing the rendered attribute values.
- **Remediation**: Align the emitted `data-v2-*-action` values and `match action` arms (handling `promote-lkg`, `toggle`, `revoke`, `install-pkg`/`install_marketplace`, `restore-standard`, `rollback-lkg`/`rollback_lkg`, and `abort`/`reset`), and add a parity assertion in `web_v2_tests.rs` verifying every `data-v2-*-action` value present in rendered HTML dispatches cleanly.

### NEW P2-5 (Non-Blocking Operational Note): Default Production Service Wiring in `app.py` & Local Draft Seed in Desktop Studio UI
- `backend/packages/api/src/aiagent_api/app.py:784` mounts `build_ui_customization_v2_router(get_db, scope)` without populating `app.state.ui_v2_capability_services` or `app.state.ui_v2_studio_invoker`. Behavior is strictly fail-closed (`501 CAPABILITY_UNAVAILABLE` and `"generationMode": "deterministic_template"`), so this is not a fake-success defect, but production deployment requires wiring live service adapters into `app.state`.
- `client-ui-rs/crates/client-app-desktop/src/studio_panel.rs:1443-1461` wires the egui `Generate Draft` and `CAS Patch Draft` buttons to local `generate_draft_from_json(..., EXT_CONTEXT_METER_JSON)` and `patch_draft_cas(..., EXT_COST_TRACKER_JSON)` calls rather than an async transport call to `/v1/ui/v2/studio/generate` and `/v1/ui/v2/studio/patch`.

---

## 4. Independent Test Execution Evidence (Round 2 @ `0a6c164e`)

All tests were executed directly against HEAD `0a6c164e4e9bc79fb72278814884318c33c21b00` with zero modifications to code files:

1. **Backend Python (`backend/.venv/bin/pytest -q tests/test_ui_ir_v2.py tests/test_ui_customization_v2_api.py tests/test_ui_customization_v2_migration_pg.py`)**:
   - **Result**: `26 passed, 6 skipped in 7.04s`
   - **Honest Status**: 26 unit/API/IR parity tests verified (`PASS`); 6 PostgreSQL 15 migration/RLS integration tests in `test_ui_customization_v2_migration_pg.py` remain `BLOCKED_EXTERNAL` in this sandbox (no live PostgreSQL 15 instance).
2. **Rust Workspace (`cargo test` across all 6 Platform 2.0 crates)**:
   - `client-ui-model --test v2_tests`: **10 passed, 0 failed** (`0.01s`) — includes `golden_fixtures_v2_100_percent_parity`.
   - `client-theme --test theme_v2_and_recovery_tests`: **9 passed, 0 failed** (`0.00s`) — includes LKG quarantine/logout purge, 30/s watchdog cap, single-ext quarantine isolation, and `ddmin` safety guards.
   - `client-core --test platform_v2_tests`: **20 passed, 0 failed** (`0.02s`) — includes 100-installed / 20-enabled / 50-enabled / 51-blocked scale test with overflow, `ExprAst`, `EventBusV2`, and `ExtensionWatchdog`.
   - `client-app-web --test web_v2_tests`: **7 passed, 0 failed** (`0.01s`) — includes strict CSP `preview_html` blocking and `WebAppController` v2 wiring.
   - `client-mobile-shell --test mobile_v2_tests`: **5 passed, 0 failed** (`0.00s`) — includes 16 slots, 6 reference extensions, and CUI-T18 XSS blocking.
   - `client-app-desktop --test platform_v2_desktop_tests`: **6 passed, 0 failed** (`0.23s`) — includes CAS patch enforcement, live `DesktopAppState` wiring, Tier 0/1 labels, and hyphenated `client-theme`.
   - **Total Rust**: **57 passed, 0 failed, 0 ignored**.

---

## 5. Round 2b Sign-Off (@ `9c7c5c48`)

- **Final Code HEAD**: `9c7c5c48dad4eb9d12e240dfb2fa696073ee43ed`
- **Updated Code Verdict**: **PASS (0 P0 / 0 Code P1 / 3 P2)** *(Round 1 `P1-7` campaign/ledger/parity docs sync remains pending the final docs commit, non-code-blocker.)*
- **`P1-R1` Verification (`RESOLVED`)**:
  - Inspected `git show 9c7c5c48dad4eb9d12e240dfb2fa696073ee43ed`:
    - `client-ui-rs/crates/client-app-web/src/customization_v2_ui.rs:618-775` now handles all 7 previously mismatched rendered HTML button actions: `toggle` (inverts enabled state + recomposes), `revoke` (disables + sets `inst.quarantined = true` + recomposes), `promote-lkg`/`promote_lkg`, `install-pkg`/`install_marketplace`, `restore-standard`/`restore_standard` (resets theme to built-in defaults, disables all extensions, and recomposes), `rollback-lkg`/`rollback_lkg`, and `abort`/`reset`.
    - `client-ui-rs/crates/client-app-web/tests/web_v2_tests.rs:493-579` (`rendered_html_v2_action_attributes_match_runtime_dispatchers_100_percent`) dynamically parses every `data-v2-mgr-action`, `data-v2-safe-action`, and `data-v2-bisect-action` attribute from `render_full_panel_html()` and asserts every action dispatches `Ok(...)`.
  - Independently executed `cargo test -p client-app-web --test web_v2_tests`: **8 passed, 0 failed** (`0.01s`), zero regressions.
- **Final Code Sign-Off**: All 6 Round 1 P0s, all 6 Round 1 Code P1s, and `P1-R1` are **RESOLVED**. Reviewer C grants **CODE PASS** at `9c7c5c48dad4eb9d12e240dfb2fa696073ee43ed`.
