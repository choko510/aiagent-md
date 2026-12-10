# R12 Independent Review — Reviewer B (Web, Desktop, Declarative Forms, Watchdog Timing & E2E)

- **Repository**: `/working_dir/c_8c4a41c3318841fd/repo`
- **Round 1 Audited HEAD**: `955f565b0e63ba5fd1312ffb77e490ec0995756d` (`CHANGES_REQUESTED` — P0 = 0, P1 = 3, P2 = 2, P3 = 2)
- **Round 2 Audited HEAD**: `06c76980e9c99aae096a7e0725c2b7c8dea69fac`
- **Round 2 Diff Range**: `955f565b0e63ba5fd1312ffb77e490ec0995756d..06c76980e9c99aae096a7e0725c2b7c8dea69fac`
- **Round 2 Verdict**: **`APPROVE`**
- **Round 2 Finding Counts**: **P0 = 0, P1 = 0, P2 = 0, P3 = 3**

---

## Executive Summary

R12 delivers substantial, well-structured progress across `client-core`, `client-theme`, `client-app-web`, `client-app-desktop`, and PostgreSQL+Chromium E2E verification:

- **Trusted Consent UI & Strict CSP (R12-01)**: `ConfirmationPreview` + `build_fallback_confirmation_preview` (`client-core`) and the Web/Desktop modal renderers display human-readable action title, summary, target, destination, risk level, side effects, and structured fields while tucking SHA-256 digests into secondary reference `<details>` / `ui.collapsing(...)` sections. All Web modal and declarative form HTML interpolations are strictly escaped via `escape_html` / `v2_sanitize_class` with zero inline `style=`, `on*=`, `<script>`, or `<iframe>` (P0 = 0).
- **Stable Operation Identity (R12-03)**: `CapabilityOperationIdentity` cleanly separates stable `operationId` (`Idempotency-Key`) from single-use `confirmationToken` across 409 → confirm → 200 retry and receipt lookup (`GET /v1/idempotency/receipts/{key}?operationName=ui.v2.capability`).
- **Accurate Per-Extension Watchdog Timing (R12-05)**: Equal-split `total_ms / n` attribution has been eliminated from `client-theme`, `client-app-web`, and `client-app-desktop`; `ExtensionRenderPhaseTiming` distinguishes `ir_or_html_ms`, `dom_apply_ms`, and `frame_ms`, excludes background/low-power/OS-stall frames, and multi-extension overload tests prove only the single heavy extension is quarantined.
- **E2E Verification (`backend/tests/test_rust_web_v2_pg_e2e.py`)**: `test_pg_chromium_rust_wasm_r12_arbitrary_declarative_form_and_trusted_consent_e2e` genuinely exercises a non-reference custom extension (`ext.r12-custom-dispatch`) in real Chromium against PostgreSQL, asserting two forms sharing `chat.messages.send`, zero cross-talk, human-readable modal rendering, stable `Idempotency-Key` distinct from `confirmationToken`, and durable receipt lookup.

However, **3 P1** and **2 P2** defects require remediation before approval—primarily on Desktop's confirmation generation / logout lifecycle and arbitrary `actionId` resolution, plus Web's message-scoped attribute resolution order. *(All 3 P1 and 2 P2 defects were remediated and independently verified in Round 2 below.)*

---

## Findings (Round 1)

### P0 — Critical (0)

None. No XSS, CSP break, security bypass, or data-corruption defects were found in the audited scope.

---

### P1 — Blocking R12 Requirements (3)

#### [P1-1] R12-01 Desktop: `PendingConfirmationState` does not guard stale async outcomes or unrelated completions, and logout / session invalidation never clears pending confirmations or `DeclarativeFormStore`

- **Locations**:
  - `client-ui-rs/crates/client-app-desktop/src/studio_panel.rs:1119-1125` (`StudioV2Command::ConfirmCapability`)
  - `client-ui-rs/crates/client-app-desktop/src/studio_panel.rs:2179-2185` (`apply_server_outcome` for `"capability.execute"`)
  - `client-ui-rs/crates/client-app-desktop/src/studio_panel.rs:2467-2476` (`apply_server_error`)
  - `client-ui-rs/crates/client-app-desktop/src/state.rs:482-495` (`BridgeEvent::Unauthenticated`), `state.rs:843-845` (`BridgeEvent::LoggedOut`), `state.rs:996-1003` (`Effect::PurgeSecretStore` / `PurgeKvPrefix`), `state.rs:1030-1050` (`clear_live_projection_on_failure`)
- **Details**:
  1. **Stale async responses & unrelated completions**: `StudioV2Command::ConfirmCapability` does not carry `confirmation_generation` (or `operation_id` matching on completion). In `apply_server_outcome` (`studio_panel.rs:2181-2184`), *any* `"capability.execute"` outcome reads `let gen_now = self.confirmation_guard.generation();`, calls `self.confirmation_guard.complete(gen_now)`, and sets `self.pending_capability_confirmation = None`. Similarly, `apply_server_error` (`studio_panel.rs:2469-2475`) unconditionally clears `in_flight` using `self.confirmation_guard.generation()`.
     - **Repro A**: Open confirmation A (gen 1) → click Confirm (`in_flight = true`) → click Cancel (gen 2) → open confirmation B (gen 3). When stale response A returns `capability.execute`, Desktop reads `gen_now = 3`, **dismisses confirmation B**, and reflects stale output A into bindings.
     - **Repro B**: While confirmation B is open, any background read-only `capability.execute` completion unconditionally closes confirmation B.
  2. **Logout / session rotation does not purge pending confirmation or form state**: `clear_live_projection_on_failure`, `BridgeEvent::Unauthenticated`, `BridgeEvent::LoggedOut`, and `Effect::PurgeSecretStore` never call `self.studio_v2.confirmation_guard.purge_on_logout()`, never clear `self.studio_v2.pending_capability_confirmation`, and never clear `self.platform_v2_shell.form_store` / `scoped_surface_states`.
- **Recommended Fix**:
  - Thread `confirmation_generation: Option<u64>` (and `operation_id`) through `StudioV2Command::ConfirmCapability` and `StudioV2CommandOutcome`; only complete/fail `confirmation_guard` when both `operation_id` and `confirmation_generation` match the active pending confirmation, and drop stale confirm responses.
  - Add `DesktopStudioV2Controller::purge_on_logout(&mut self)` calling `self.confirmation_guard.purge_on_logout()`, clearing `pending_capability_confirmation`, `extension_data_models`, and `message_scoped_bindings`, and invoke it alongside `self.platform_v2_shell.form_store.clear()` and `self.platform_v2_shell.scoped_surface_states.clear()` in `clear_live_projection_on_failure`, `BridgeEvent::Unauthenticated`, `BridgeEvent::LoggedOut`, and `Effect::PurgeSecretStore`.

---

#### [P1-2] R12-02 Desktop: Arbitrary custom declarative forms with custom `actionId` fail closed in `state.rs`, and `sync_surface_state_to_form_store` misses `bind`/`binding`/`fieldName` props and nested layout containers

- **Locations**:
  - `client-ui-rs/crates/client-app-desktop/src/state.rs:1551-1604`
  - `client-ui-rs/crates/client-app-desktop/src/shell.rs:625-662` (`sync_surface_state_to_form_store`)
- **Details**:
  1. **Broken arbitrary `actionId` resolution**: When a custom declarative surface defines two forms sharing the same capability (e.g., `act_send_primary` and `act_send_secondary`, both targeting `chat.messages.send` via `capability` or `target`), `client-render-egui/src/v2_renderer.rs` emits `"act_send_primary"` in `triggered_actions`. Although `state.rs:1551-1567` finds `action_def` by `a.id == capability_id`, line `1600-1604` passes the raw `&capability_id` (`"act_send_primary"`)—instead of `action_def.capability.or(action_def.target)`—to `client_core::resolve_capability_execution_target`. `build_typed_capability_payload` (`capability_engine.rs:1802-1804`) then fails closed with `Err("unsupported capability 'act_send_primary'")`. (Compare Web's correct resolution in `customization_v2_ui.rs:2777-2780`.)
  2. **Incomplete field-name and nested `actionId` extraction**: `shell.rs:647-662` only inspects `props.name` and `props.field` (ignoring `fieldName`, `bind`, and `binding`, e.g., `"bind": "/local/text"` used in the R12 E2E custom manifest), and `shell.rs:625-645` propagates `actionId` only one level to direct `node.children`, leaving inputs inside nested `Column`/`Row`/`Grid`/`Card` containers unscoped (`bound_action_id = None`) and vulnerable to cross-talk between two forms on the same surface.
- **Recommended Fix**:
  - In `state.rs:1556-1604`, match `a.target.as_deref()` as well as `a.capability.as_deref()` and `a.id`, and resolve `let resolved_cap_id = action_def.as_ref().and_then(|a| a.capability.as_deref().or(a.target.as_deref())).unwrap_or(capability_id.as_str());` before calling `resolve_capability_execution_target`.
  - In `shell.rs:sync_surface_state_to_form_store`, recursively propagate `actionId` / `submitActionId` down descendant layout nodes and reuse the same field-name resolution rules (`name`, `fieldName`, `field`, `bind`, `binding`) as Web (`customization_v2_ui.rs:178-203`).

---

#### [P1-3] R12-02 Web: `resolve_v2_attr_with_ancestor` prefers control-level `data-v2-message-id` over ancestor `data-v2-scope-key`, breaking message-scoped `DeclarativeFormStore` persistence and cross-chat/session isolation

- **Locations**:
  - `client-ui-rs/crates/client-app-web/src/customization_v2_ui.rs:451-467`, `2343`, `2370`, `2388`
  - `client-ui-rs/crates/client-app-web/src/lib.rs:5395-5422` (`resolve_v2_attr_with_ancestor`), `5459-5462` (`capture_v2_declarative_control`), `5580-5583` (`dispatch_v2_declarative_action`)
- **Details**:
  - When rendering message slots (`chat.message.actions` / `chat.message.footer`), `render_slot_with_bindings_and_watchdog_timed` passes `msg_scope_str = Some("{epoch}:{chat_id}:{msg_id}")` into `render_surface_v2_html_for_slot_scoped` (`customization_v2_ui.rs:2343, 2370`) and writes `data-v2-scope-key="{safe_scope}"` onto the ancestor `.v2-msg-ext-item` (`line 2388`). However, each rendered control in `render_web_declarative_node_single` (`customization_v2_ui.rs:451-467`) emits `data-v2-message-id="{msg_id}"` directly on the control, without `data-v2-scope-key`.
  - When the user edits the control, `capture_v2_declarative_control` (`lib.rs:5459`) calls `resolve_v2_attr_with_ancestor(el, "data-v2-scope-key", &["data-v2-message-id", "data-message-id", "data-msg-id"])`. Because `resolve_v2_attr_with_ancestor` checks all `fallbacks` on `el` *before* searching ancestors for `primary`, it returns `Some("msg-1")` instead of the ancestor's `Some("1:chat-1:msg-1")`.
  - **Impact**:
    1. On the next DOM patch/re-render, `render_web_declarative_node_single` (`customization_v2_ui.rs:458-464`) queries `form_store.get_field(..., Some("1:chat-1:msg-1"))`, misses the `"msg-1"` entry, and resets the displayed input to its default value.
    2. `DeclarativeFormStore::retain_session_epoch(active_epoch)` (`capability_engine.rs:2612`) evicts `"msg-1"` because it lacks the `"{active_epoch}:"` prefix.
    3. Two chats/sessions sharing a `message_id` collide under `"msg-1"` instead of isolating by `{epoch}:{chat_id}:{msg_id}`.
- **Recommended Fix**:
  - Emit `data-v2-scope-key` directly in `common_ctrl_attrs` (and `<form>` / `<button>`) when `rctx.message_scope` is `Some(...)`, and/or change `resolve_v2_attr_with_ancestor` to check `primary` on `el` and ancestors before falling back to `fallbacks`.

---

### P2 — Concrete Edge-Case Defects (2)

#### [P2-1] R12-01 Web: Passive session invalidation (`apply_auth_session_response` with `!dto.authenticated`) and session rotation (`set_authenticated_session`) skip `customization_v2.purge_on_logout()`

- **Locations**:
  - `client-ui-rs/crates/client-app-web/src/browser_executor.rs:1613-1624`
  - `client-ui-rs/crates/client-app-web/src/lib.rs:508-553`
- **Details**: Explicit logout (`browser_executor.rs:4084`) and 401 expiry (`browser_executor.rs:5124`) call `purge_ephemeral_ui_state()` → `customization_v2.purge_on_logout()`, which clears pending confirmations and `form_store`. However, `apply_auth_session_response` with `!dto.authenticated` only dispatches `Action::LogoutAndPurge { reason: None }`, and `set_authenticated_session` only dispatches `Action::LoginSucceeded`, neither of which triggers `customization_v2.purge_on_logout()`.
- **Recommended Fix**: Invoke `self.customization_v2.purge_on_logout()` inside `WebAppController::dispatch` when handling `Action::LogoutAndPurge` and whenever `Action::LoginSucceeded` rotates `session_epoch`.

#### [P2-2] R12-05 Web: `dom_apply_ms` is skipped for multi-extension slots (`visible_exts.len() > 1`), and slots with `host_mutations` bypass phase telemetry

- **Locations**:
  - `client-ui-rs/crates/client-app-web/src/lib.rs:3175-3188`
  - `client-ui-rs/crates/client-app-web/src/customization_v2_ui.rs:2476-2483`
- **Details**: Equal-split timing (`total_ms / n`) is properly eliminated. However, because `lib.rs:3135` patches the entire slot container via a single `el.set_inner_html(&content)`, `dom_apply_ms` is only recorded when `visible_exts.len() == 1` (`lib.rs:3177`), leaving `dom_apply_ms` unmeasured whenever 2+ extensions share a slot. Additionally, `render_slot_for_anchor_instrumented` (`customization_v2_ui.rs:2481`) falls back to uninstrumented `render_slot_for_anchor` whenever `has_slot_mutations` is true, skipping `ir_or_html_ms` telemetry for mutated slots.
- **Recommended Fix**: Record per-extension `ir_or_html_ms` even when `has_slot_mutations` is true, and consider per-extension DOM mount wrappers inside shared slots so `dom_apply_ms` can be measured per extension without equal-splitting.

---

### P3 / Info — Non-Blocking Notes (2)

1. **[P3-1] R12-03 Desktop (`studio_panel.rs:1514-1556`)**: `execute_studio_v2_command` preserves `retry_op_id` across 409 → confirm → 200 retry correctly, but does not construct `client_core::CapabilityOperationIdentity` to assert `confirm_resp.confirmation_token != retry_op_id` at runtime (unlike Web at `browser_executor.rs:6841-6844`).
2. **[P3-2] R12-02 E2E (`backend/tests/test_rust_web_v2_pg_e2e.py:772-1288`)**: The Chromium+PG E2E test is thorough for `TextInput`, `Select`, `Toggle`, `Slider`, two-form isolation, human-readable modal, stable `Idempotency-Key`, and receipt lookup. Adding a multiline `TextArea` control and a live concurrent-click check (clicking Form B while Form A's modal is open) would further tighten browser-level regression coverage (both are already unit-tested in `web_v2_tests.rs`).

---

## Audit Checklist Summary (Round 1)

| Scope Item | Status | Notes |
|---|---|---|
| R12-01 Human-readable `ConfirmationPreview`, HTML escaping, strict CSP, SHA-256 in secondary reference | **PASS** | Verified on Web (`customization_v2_ui.rs:1408-1533`) and Desktop (`shell.rs:1174-1244`). |
| R12-01 `PendingConfirmationState` overwrite / double-confirm / stale-async / logout clearing | **FAIL (P1-1, P2-1)** | Web strong (minor P2-1 on passive session probe/rotation); Desktop fails stale-async & logout clearing (P1-1). |
| R12-02 Eliminate fixed empty `form_inputs`, wire controls to `DeclarativeFormStore` & typed payload builder, zero cross-talk, no reference hardcoding | **FAIL (P1-2, P1-3)** | Fixed empty `form_inputs` removed; Web message-scope key mismatch (P1-3) and Desktop custom `actionId` / `bind` / nested-form wiring broken (P1-2). |
| R12-02 E2E Rigor (`test_rust_web_v2_pg_e2e.py`) | **PASS (P3-2)** | Real PG + Chromium + arbitrary custom extension + 2 forms + 409→confirm→200 + receipt check. |
| R12-03 Stable `operationId` (`Idempotency-Key`) distinct from `confirmationToken` | **PASS (P3-1)** | Verified in `client-core`, Web (`browser_executor.rs`), Desktop (`studio_panel.rs`), and E2E. |
| R12-05 Per-extension watchdog timing, no equal-split, OS/background/low-power exclusion, multi-extension overload tests | **PASS w/ P2-2** | Zero equal-split remaining; `ExtensionRenderPhaseTiming` & tests verified across `client-theme`, Web, Desktop (P2-2 edge gaps noted). |

---

## Round 2 Re-Audit (HEAD: 06c76980e9c99aae096a7e0725c2b7c8dea69fac)

- **Verdict**: **`APPROVE`**
- **Round 2 Finding Counts**: **P0 = 0, P1 = 0, P2 = 0, P3 = 3** (0 new regressions introduced)
- **Test Verification**:
  - `cargo test -p client-app-web --test web_v2_tests`: **23 passed, 0 failed** (including `r12_fix_p1_3_web_message_scoped_controls_emit_scope_key_and_isolate_across_rerender_and_epoch`, `r12_fix_p2_1_web_passive_session_invalidation_and_epoch_rotation_purge_v2_state`, and `r12_fix_p2_2_web_slot_mutations_still_record_phase_telemetry`).
  - `cargo test -p client-app-desktop --test platform_v2_desktop_tests`: **16 passed, 0 failed** (including `r12_fix_p1_1_desktop_confirmation_generation_stale_async_background_and_logout_purge` and `r12_fix_p1_2_desktop_arbitrary_custom_action_id_nested_containers_and_bind_prop`).

### Round 1 Finding Disposition & Line-Level Evidence

| ID | Status | Line-Level Evidence at `06c76980e9c99aae096a7e0725c2b7c8dea69fac` |
|---|---|---|
| **[P1-1]** Desktop confirmation generation, stale async, background completion, and logout purge | **CLOSED** | `StudioV2Command::ConfirmCapability` (`client-app-desktop/src/studio_panel.rs:1122-1126`) and `StudioV2CommandOutcome` (`studio_panel.rs:1228-1233`) now thread `confirmation_generation: Option<u64>` and `operation_id: Option<String>`, populated on dispatch at `state.rs:1706-1715`. `execute_studio_v2_command` (`studio_panel.rs:1549-1633`) preserves both fields across both success (`"capability.execute"`) and failure (`"capability.confirm_error"`), while background `ExecuteCapability` sets `confirmation_generation: None` (`studio_panel.rs:1515-1522`). `apply_server_outcome` (`studio_panel.rs:2256-2295`) and `apply_server_error_with_context` (`studio_panel.rs:2587-2619`) require exact `confirmation_generation` + `operation_id` match before completing or failing `in_flight` on the active confirmation, dropping stale confirm outcomes before binding mutation and leaving active confirmations intact on unrelated background executions or generic errors. `DesktopStudioV2Controller::purge_on_logout()` (`studio_panel.rs:2578-2585`) clears `confirmation_guard`, `pending_capability_confirmation`, `pending_operation`, `extension_data_models`, and `message_scoped_bindings`, and is wired alongside `platform_v2_shell.form_store.clear()`, `scoped_surface_states.clear()`, and `message_scoped_bindings.clear()` in `BridgeEvent::Unauthenticated` (`state.rs:482-495` via `clear_live_projection_on_failure` at `state.rs:1056-1059`), `BridgeEvent::LoggedOut` (`state.rs:843-848`), and `Effect::PurgeSecretStore` (`state.rs:1000-1007`). Covered by `platform_v2_desktop_tests.rs:761-958`. |
| **[P1-2]** Desktop arbitrary `actionId` resolution, recursive nested container propagation, and `bind`/`binding`/`fieldName` extraction | **CLOSED** | `state.rs:1563-1574` matches `a.id`, `a.capability`, and `a.target`, and `state.rs:1613-1621` resolves `resolved_cap_id = action_def.as_ref().and_then(|a| a.capability.as_deref().or(a.target.as_deref())).unwrap_or(capability_id.as_str())` before invoking `client_core::resolve_capability_execution_target`. `shell.rs:618-695` introduces `extract_node_action_id`, cycle-guarded `propagate_action_id_recursive` (`depth > 64`), and `declarative_field_name` supporting `name`, `fieldName`, `field`, `bind`, and `binding` (stripping `$.`, `form.`, `/local/`, `/settings/`, `/form/`, `/`), wired into `sync_surface_state_to_form_store` (`shell.rs:704-795`). Covered by `platform_v2_desktop_tests.rs:960-1164`. |
| **[P1-3]** Web message-scoped `data-v2-scope-key` emission and `resolve_v2_attr_with_ancestor` precedence | **CLOSED** | `client-app-web/src/customization_v2_ui.rs:455-458, 470, 696, 791, 806, 830` emits escaped `data-v2-scope-key` directly on all declarative controls (`common_ctrl_attrs`), `<button>`, `<form>`, form submit `<button>`, and `<button role="tab">`. `client-app-web/src/lib.rs:5415-5451` updates `resolve_v2_attr_with_ancestor` to check `primary` on `el` and all ancestors (`el.closest(&format!("[{primary}]"))`) before consulting `fallbacks` on `el` or ancestors, fixing both `capture_v2_declarative_control` (`lib.rs:5487-5491`) and `dispatch_v2_declarative_action` (`lib.rs:5609-5613`). Covered by `web_v2_tests.rs:1825-1986`. |
| **[P2-1]** Web passive session invalidation and epoch-rotating login purge | **CLOSED** | `WebAppController::dispatch` (`client-app-web/src/lib.rs:508-544`) bumps `session_epoch` when `Action::LoginSucceeded` changes `account_id` or `workspace_id`, and invokes `self.customization_v2.purge_on_logout()` on `Action::LogoutAndPurge`, `Action::AuthFailed`, `Action::SwitchAccountOrWorkspace`, or any `session_epoch` change. `apply_auth_session_response` (`client-app-web/src/browser_executor.rs:1614-1621`) also calls `ctrl.customization_v2.purge_on_logout()` directly when `!dto.authenticated` while already unauthenticated. Covered by `web_v2_tests.rs:1988-2080`. |
| **[P2-2]** Web `render_slot_for_anchor_instrumented` phase telemetry on mutated slots | **CLOSED** | `client-app-web/src/customization_v2_ui.rs:2177-2320` (`render_slot_for_anchor_timed`) and `2512-2532` (`render_slot_for_anchor_instrumented`) remove the `has_slot_mutations` bypass and measure per-extension `ir_or_html_ms` across base slot items as well as `Replace`, `Insert`, and `Append` host mutations with zero equal-split attribution. Covered by `web_v2_tests.rs:2082-2114`. *(The optional future enhancement for per-extension DOM mount wrappers to also measure `dom_apply_ms` in multi-extension slots is tracked as non-blocking P3-3 below.)* |

### Remaining Non-Blocking Notes (P3 / Info — 3)

1. **[P3-1]** (Carried over) Desktop `execute_studio_v2_command` (`studio_panel.rs:1549-1633`) preserves `retry_op_id` cleanly across 409 → confirm → 200 retry, but could optionally construct `client_core::CapabilityOperationIdentity` to assert `confirm_resp.confirmation_token != retry_op_id` at runtime (matching Web).
2. **[P3-2]** (Carried over) `backend/tests/test_rust_web_v2_pg_e2e.py:772-1288` could optionally add a `TextArea` control and live concurrent-click assertion in Chromium (both already unit-tested in `web_v2_tests.rs`).
3. **[P3-3]** (Reclassified from P2-2 optional recommendation) Web `lib.rs:3195-3207` intentionally skips `dom_apply_ms` attribution when `visible_exts.len() > 1` to strictly avoid equal-splitting a shared `set_inner_html` call (while every extension's `ir_or_html_ms` is individually measured). Per-extension DOM mount wrappers inside shared slots remain a clean optional future enhancement.

### Round 2 Audit Checklist Summary

| Scope Item | Round 2 Status |
|---|---|
| R12-01 Human-readable `ConfirmationPreview`, HTML escaping, strict CSP, SHA-256 in secondary reference | **PASS** |
| R12-01 `PendingConfirmationState` overwrite / double-confirm / stale-async / logout & rotation clearing (Web & Desktop) | **PASS** |
| R12-02 Declarative controls wired to `DeclarativeFormStore` & typed payload builder, arbitrary `actionId`, nested containers, message-scope isolation, zero cross-talk | **PASS** |
| R12-02 E2E Rigor (`test_rust_web_v2_pg_e2e.py`) | **PASS (P3-2)** |
| R12-03 Stable `operationId` (`Idempotency-Key`) distinct from `confirmationToken` | **PASS (P3-1)** |
| R12-05 Per-extension watchdog timing, no equal-split, mutated-slot instrumentation, OS/background/low-power exclusion | **PASS (P3-3)** |
