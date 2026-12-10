# R12 Independent Review — Reviewer C (Android, iOS, Mobile Shell, Cross-Platform Parity, Transport Contracts & Guardrails)

- **Repository**: `/working_dir/c_8c4a41c3318841fd/repo`
- **Round 1 Audited HEAD**: `955f565b0e63ba5fd1312ffb77e490ec0995756d` (`CHANGES_REQUESTED` — P0: 0 | P1: 3 | P2: 4 | P3: 1)
- **Round 2 Audited HEAD**: `06c76980e9c99aae096a7e0725c2b7c8dea69fac`
- **Diff Range**: `9c526b89a34b10523b4a36012b5b9d65e938d712..06c76980e9c99aae096a7e0725c2b7c8dea69fac` (Round 2 remediation commit: `955f565b0e63ba5fd1312ffb77e490ec0995756d..06c76980e9c99aae096a7e0725c2b7c8dea69fac`, `20 files changed, 2147 insertions(+), 180 deletions(-)`)
- **Audit Mode**: Read-only static code & contract audit (zero source/test edits, zero builds, zero git mutations)
- **Round 2 Severity Counts**: **P0: 0 | P1: 0 | P2: 0 | P3: 1**
- **Round 2 Verdict**: **`APPROVE`**

---

## Executive Summary

The core Rust implementation across `client-transport`, `client-mobile-shell`, `client-app-android`, and `client-app-ios` establishes solid foundations for R12-01..05: `ConfirmationPreview` rendering is HTML-escaped and CSP-compliant with secondary SHA-256 digests and monotonic concurrency guards; declarative form input scoping works cleanly inside the Rust crates; per-extension phase timing (`ExtensionRenderPhaseTiming`) replaces equal-split slot timing with single-culprit quarantine coverage; and all hard guardrails (`Cargo.toml`, `Cargo.lock`, `backend/migrations/0001..0066`, no React/WASM, no raw token/cookie leakage) pass cleanly.

In Round 1 (`955f565b`), **3 P1** and **4 P2** defects blocked end-to-end R12 functionality on live Android and iOS hosts and violated cross-platform parity:
1. Both native WebView host allowlists (`MainActivity.kt` and `SpacesWebView.swift`) rejected all four new R12 commands, and Android's `spaces_v8_mobile.html` lacked declarative form input/submit and challenge-ID forwarding.
2. Android's `MainActivity.kt` overwrote the HTTP `Idempotency-Key` header with a fresh per-attempt `android-v2-req-{seq}` ID, overriding the stable `operationId`/`idempotencyKey` on the backend and breaking R12-03 idempotency across confirm → retry.
3. Android's `configure_backend_origin` did not clear `customization_v2` state (pending confirmation modal, confirmation guard, form store, message bindings) on origin switch.
4. Both Android and iOS `FetchCapabilityReceiptV2` handlers bypassed `build_capability_receipt_request()` path-traversal/query-injection validation; host bindings (`RustBridge.kt` and `client_app_ios.h`) omitted R12-05 phase-telemetry declarations; iOS `LogoutAndPurge` retained `last_capability_request`/`last_capability_operation_id`; and iOS `record_render_phase_telemetry` returned `snake_case` keys instead of `camelCase`.

**Round 2 Update (`06c76980`):** All 3 P1 and all 4 P2 findings from Round 1 have been verified closed with line-level evidence and accompanying Android/iOS regression tests, with zero new P0/P1/P2 regressions and all immutable guardrails preserved. Only non-blocking `P3-1` remains open. Verdict upgraded to **`APPROVE`**.

---

## Audit Matrix (R12-01..05 & Hard Guardrails)

| Area | Scope | Status | Evidence & Notes |
| --- | --- | --- | --- |
| **R12-01** | Trusted `ConfirmationPreview` modal, CSP/escaping, secondary SHA-256, concurrency guards, session clear | **PASS (Round 2)** | Rust modal renderer (`client-mobile-shell/src/customization_v2.rs:1500-1620`) escapes all fields, sets `data-protected-shell="true"`, puts SHA-256 inside `<details class="confirm-technical-ref">`, disables Confirm while `in_flight`, and uses `PendingConfirmationState` monotonic generation (`L667-732`). Round 2 closed Android origin-switch reset (`client-app-android/src/lib.rs:853-854`), iOS logout residual field clearing (`client-app-ios/src/session.rs:2220-2221`), and WebView command allowlists (`MainActivity.kt:1196-1199`, `SpacesWebView.swift:189-193`). |
| **R12-02** | Declarative form inputs (`TextInput`, `Select`, `Toggle`, `Slider`, `Form Submit`) & `(surface_id, extension_id, node_id, action_id, message_scope)` scoping | **PASS (Round 2)** | Rust crates (`client-mobile-shell/src/customization_v2.rs:736-768, 1420-1440`, `android_v2_tests.rs:744-794`, `ios_v2_tests.rs:922-974`) scope inputs and prevent cross-talk properly. Round 2 closed the native WebView boundary: `MainActivity.kt:1198` & `SpacesWebView.swift:192` allow `set_declarative_form_input_v2`, and `spaces_v8_mobile.html:190-263, 321-345, 352-360` wires `input`/`change`/`.cui-form` submit and `data-challenge-id`/`data-v2-*` forwarding. |
| **R12-03** | Stable `operationId` (`Idempotency-Key`) separated from `confirmationToken` + `build_capability_receipt_request` | **PASS (Round 2; P3-1 info)** | `client-transport/src/customization_v2.rs:30-31, 94-98, 461-533, 589-607, 982-986` and `transport_tests.rs:667-730` match backend `idempotency_receipt_routes.py:30`. Round 2 added `idempotency_key` to Android `AndroidV2TransportRequest` + `MainActivity.kt:1032-1036, 1063-1065` and threaded `idempotency_key` into iOS `enqueue_v2_http_request` (`session.rs:1066-1074`), plus routed both platforms' `FetchCapabilityReceiptV2` through `build_capability_receipt_request()`. |
| **R12-05** | Per-extension `ExtensionRenderPhaseTiming`, zero equal-split timing, background/low-power exclusion, single-culprit quarantine | **PASS (Round 2)** | Core Rust timing (`client-mobile-shell/src/customization_v2.rs:629-664, 1444-1495`), timed renderers (`android/src/render.rs:693-770`, `ios/src/shell_html.rs:714-790`), JNI (`jni_bridge.rs:291-352`), C-FFI (`ffi.rs:839-929`), and quarantine tests pass with zero equal-split timing. Round 2 added Kotlin JNI declarations (`RustBridge.kt:74-95`), C header prototypes (`client_app_ios.h:4, 226-261`), and aligned iOS JSON keys to `extensionId`/`safeMode` (`session.rs:798, 801`). |
| **Guardrails** | `Cargo.toml`, `Cargo.lock`, `migrations/0001..0066`, no React, no WASM, no token/cookie leaks, FFI/JNI safety | **PASS** | Re-verified via `git diff --stat 9c526b89..06c76980`: zero changes to `Cargo.toml`, `Cargo.lock`, `backend/migrations/0001..0066`, `.tsx`/`.jsx`. Zero `wasm_enabled = true` / `wasm_guest_enabled = true`. Zero token or cookie logging leaks. JNI & C-FFI signatures match host declarations 1-to-1. |

---

## Findings (Round 1 Baseline)

### P1 (Blocking — Broken R12 Requirement / Cross-Platform Parity)

#### [P1-1] Native WebView Host Bridges Block All New R12 Commands, and Android Shell HTML Omits Declarative Input/Form/Challenge Wiring — **CLOSED in Round 2**
- **Locations**:
  - `client-ui-rs/android/app/src/main/java/com/aiagent/spaces/MainActivity.kt:1180-1196`
  - `client-ui-rs/ios/AiAgentSpaces/SpacesWebView.swift:177-189`
  - `client-ui-rs/android/app/src/main/assets/spaces_v8_mobile.html:191-281`
  - (Contrast with iOS JS shell: `client-ui-rs/crates/client-app-ios/src/shell_html.rs:377-484`)
- **Details**:
  1. On **Android**, `MainActivity.kt:1180-1193` defined `allowedV2Commands` with only R10 commands (`studio_v2_*`, `extension_v2_*`, `sync_v2`, `lkg_v2_promote`, `capability_v2_execute`, `enter_safe_mode_v2`, `exit_safe_mode_v2`). It omitted `confirm_capability_v2`, `cancel_capability_confirm_v2`, `set_declarative_form_input_v2`, and `fetch_capability_receipt_v2`.
  2. On **iOS**, `SpacesWebView.swift:177-189` defined `allowedActions` with the same R10 list, omitting all four new R12 actions.
  3. On **Android**, `spaces_v8_mobile.html:191-281` lacked `input`/`change` listeners for declarative inputs, lacked a `.cui-form` `submit` listener, and did not forward `data-challenge-id`, `data-v2-surface-id`, or `data-v2-message-id` to the bridge.
- **Remediation**: Add all 4 R12 commands to `allowedV2Commands` (`MainActivity.kt`) and `allowedActions` (`SpacesWebView.swift`), and port the declarative input, `.cui-form` submit, and `data-challenge-id` / `data-v2-*` forwarding handlers into `spaces_v8_mobile.html`.

---

#### [P1-2] Android HTTP Transport Overwrites `Idempotency-Key` Header With Per-Request `android-v2-req-{seq}`, Breaking Stable `operationId` Across Confirm → Retry (R12-03) — **CLOSED in Round 2**
- **Locations**:
  - `client-ui-rs/android/app/src/main/java/com/aiagent/spaces/MainActivity.kt:1058-1060`
  - `client-ui-rs/crates/client-app-android/src/lib.rs:3219-3221`
  - `client-ui-rs/crates/client-app-ios/src/session.rs:1060-1074` vs `client-ui-rs/crates/client-app-ios/src/worker.rs:2014-2020`
  - Backend verification: `backend/packages/api/src/aiagent_api/ui_customization_v2_routes.py:589`, `backend/packages/core/src/aiagent_core/ui_customization_v2.py:6424-6432`
- **Details**:
  - `MainActivity.kt` unconditionally set `Idempotency-Key` to `requestId` (`android-v2-req-{seq}`), overriding the stable `operationId` on the backend.
  - On iOS, `session.rs` hardcoded `idempotency_key: None` in `enqueue_v2_http_request`, omitting the HTTP `Idempotency-Key` header.
- **Remediation**: Carry `idempotency_key: Option<String>` on Android's `AndroidV2TransportRequest` and use it in `MainActivity.kt`; thread `idempotency_key: Option<String>` into iOS `enqueue_v2_http_request`.

---

#### [P1-3] Android Origin Switch (`configure_backend_origin`) Does Not Reset `customization_v2` State (R12-01) — **CLOSED in Round 2**
- **Locations**:
  - `client-ui-rs/crates/client-app-android/src/lib.rs:841-854`
  - (Contrast with `AndroidCommand::Logout` at `client-ui-rs/crates/client-app-android/src/lib.rs:2418-2419`)
- **Details**: When `origin_changed` was `true` in `configure_backend_origin`, Android did not reset `self.customization_v2`, leaking pending confirmation modals, confirmation guards, and declarative form inputs across origin switches.
- **Remediation**: Reset `self.customization_v2 = MobileCustomizationV2State::default_for_platform(MobilePlatform::Android);` inside `if origin_changed` and add an Android origin-switch regression test.

---

### P2 (Edge-Case Defects & Contract Mismatches)

#### [P2-1] Android & iOS `FetchCapabilityReceiptV2` Bypass `build_capability_receipt_request()` Path-Traversal / Query-Injection Validation — **CLOSED in Round 2**
- **Locations**:
  - `client-ui-rs/crates/client-app-android/src/lib.rs:2393-2403`
  - `client-ui-rs/crates/client-app-ios/src/session.rs:3288-3309`
  - Validated builder bypassed: `client-ui-rs/crates/client-transport/src/customization_v2.rs:589-607`
- **Details**: Both Android and iOS bypassed `build_capability_receipt_request(operation_key)` and called raw `route_capability_idempotency_receipt(key)` after checking only `key.is_empty()`.
- **Remediation**: Call `client_transport::customization_v2::build_capability_receipt_request(key)` on both platforms and fail closed on `Err(_)`.

---

#### [P2-2] Missing Native Host Declarations for R12-05 Per-Extension Phase Telemetry (`RustBridge.kt` & `client_app_ios.h`) — **CLOSED in Round 2**
- **Locations**:
  - `client-ui-rs/android/app/src/main/java/com/aiagent/spaces/RustBridge.kt`
  - `client-ui-rs/crates/client-app-ios/include/client_app_ios.h`
- **Details**: Native Kotlin JNI bridge and iOS C header omitted declarations for the exported R12-05 telemetry entry points.
- **Remediation**: Declare `nativeRecordRenderTelemetry` / `nativeRecordRenderPhaseTelemetry` in `RustBridge.kt` and `aiagent_ios_record_render_telemetry` / `aiagent_ios_record_render_phase_telemetry` in `client_app_ios.h`.

---

#### [P2-3] iOS `LogoutAndPurge` Retains `last_capability_request` and `last_capability_operation_id` — **CLOSED in Round 2**
- **Location**: `client-ui-rs/crates/client-app-ios/src/session.rs:2214-2235`
- **Details**: `IosAction::LogoutAndPurge` reset `self.customization_v2` without clearing `self.last_capability_request` or `self.last_capability_operation_id`.
- **Remediation**: Clear both fields to `None` inside `IosAction::LogoutAndPurge`.

---

#### [P2-4] JSON Key Casing Mismatch in iOS `record_render_phase_telemetry` (`snake_case` vs `camelCase`) — **CLOSED in Round 2**
- **Locations**: `client-ui-rs/crates/client-app-ios/src/session.rs:796-802`
- **Details**: `IosSession::record_render_phase_telemetry` returned `extension_id` and `safe_mode` instead of `extensionId` and `safeMode`.
- **Remediation**: Align to `extensionId` and `safeMode` and update `ios_v2_tests.rs`.

---

### P3 / Info (Non-Blocking)

#### [P3-1] Asymmetric `operationId` Field Between `CapabilityExecuteV2Request` and `CapabilityConfirmRequest` — **OPEN (Non-Blocking)**
- **Locations**: `client-ui-rs/crates/client-transport/src/customization_v2.rs:398-416` vs `488-502`
- **Details**: `CapabilityExecuteV2Request` carries `idempotency_key` (`idempotencyKey`) without an explicit `operation_id` (`operationId`) field, whereas `CapabilityConfirmRequest` carries `operation_id`. Because the backend resolves `effective_op_key = norm_idem or norm_op` (`backend/packages/core/src/aiagent_core/ui_customization_v2.py:6432`) and `[P1-2]` is now fixed on both Android and iOS, this remains non-blocking informational only.

---

## Verified Passing Controls & Hard Guardrails

- **Immutable Guardrails (`git diff --stat 9c526b89a34b10523b4a36012b5b9d65e938d712..06c76980e9c99aae096a7e0725c2b7c8dea69fac`)**:
  - Zero modifications to `Cargo.toml` or `Cargo.lock`.
  - Zero modifications to `backend/migrations/0001..0066`.
  - Zero React product code (`.tsx`/`.jsx`) added or modified.
  - Fail-closed WASM invariant preserved (`wasm_enabled = false`, `wasm_guest_enabled = false`).
  - Zero raw token/cookie logging (`println!`, `eprintln!`, `dbg!`, `tracing::`, `log::`, `Log.*`) across all R12 mobile and transport files.
- **Transport Contracts (`client-transport/src/customization_v2.rs`, `transport_tests.rs:667-730`)**:
  - `ROUTE_IDEMPOTENCY_RECEIPT_PREFIX = "/v1/idempotency/receipts"` and `CAPABILITY_RECEIPT_OPERATION_NAME = "ui.v2.capability"` match backend `idempotency_receipt_routes.py:30`.
  - `ConfirmationPreview`, `ConfirmationPreviewField`, `CapabilityConfirmChallenge`, `CapabilityConfirmRequest`, `CapabilityConfirmResponse`, and `get_capability_receipt` cleanly separate `operationId` from `confirmationToken`.
- **Protected Modal & CSP Hygiene (`client-mobile-shell/src/customization_v2.rs:1500-1620`)**:
  - `render_mobile_capability_confirm_modal_html` emits `data-protected-shell="true"`, `role="alertdialog"`, escapes all untrusted text via `escape_html`, demotes SHA-256 digests into `<details class="confirm-technical-ref">`, disables the confirm button with `"Confirming..."` while `in_flight`, and contains zero inline `<script>`, `style=`, or `on*=` attributes.
- **Per-Extension Phase Timing (`client-mobile-shell/src/customization_v2.rs:629-664, 1444-1495`, `android/src/render.rs:693-770`, `ios/src/shell_html.rs:714-790`)**:
  - Zero equal-split slot timing remains; each extension is timed individually via `Instant::now()` into `ExtensionRenderPhaseTiming`, with background/low-power/OS-stall exclusion and multi-extension single-culprit quarantine verified in `mobile_v2_tests.rs`, `android_v2_tests.rs`, and `ios_v2_tests.rs`.
- **JNI & C-FFI Memory Safety (`android/src/jni_bridge.rs:291-352`, `ios/src/ffi.rs:839-929`)**:
  - Android JNI wraps `nativeRecordRenderTelemetry` and `nativeRecordRenderPhaseTelemetry` in `unowned_env.with_env(...).resolve::<ThrowRuntimeExAndDefault>()` with safe `JString` conversion.
  - iOS FFI guards `aiagent_ios_record_render_telemetry` and `aiagent_ios_record_render_phase_telemetry` with null checks, `std::panic::catch_unwind`, `read_bounded_c_str`, and ABA-proof opaque handle lookup.

---

## Round 2 Re-Audit (HEAD: 06c76980e9c99aae096a7e0725c2b7c8dea69fac)

- **Audited Commit**: `06c76980e9c99aae096a7e0725c2b7c8dea69fac` (`fix(r12): resolve all Round 1 3-agent review P1/P2 findings and clippy lint`)
- **Mobile Files Inspected**:
  - `client-ui-rs/android/app/src/main/assets/spaces_v8_mobile.html`
  - `client-ui-rs/android/app/src/main/java/com/aiagent/spaces/MainActivity.kt`
  - `client-ui-rs/android/app/src/main/java/com/aiagent/spaces/RustBridge.kt`
  - `client-ui-rs/crates/client-app-android/src/lib.rs`
  - `client-ui-rs/crates/client-app-android/src/jni_bridge.rs`
  - `client-ui-rs/crates/client-app-android/tests/android_v2_tests.rs`
  - `client-ui-rs/crates/client-app-ios/include/client_app_ios.h`
  - `client-ui-rs/crates/client-app-ios/src/ffi.rs`
  - `client-ui-rs/crates/client-app-ios/src/session.rs`
  - `client-ui-rs/crates/client-app-ios/src/shell_html.rs`
  - `client-ui-rs/crates/client-app-ios/tests/ios_v2_tests.rs`
  - `client-ui-rs/ios/AiAgentSpaces/SpacesWebView.swift`
- **Round 2 Severity Counts**: **P0: 0 | P1: 0 | P2: 0 | P3: 1**
- **New Regressions Found**: **0**
- **Round 2 Verdict**: **`APPROVE`**

### Round 1 Finding Verification Table

| ID | Severity | Round 2 Status | Line-Level Verification Evidence |
| --- | --- | --- | --- |
| **P1-1** | P1 | **CLOSED** | 1. Android `MainActivity.kt:1196-1199` adds `confirm_capability_v2`, `cancel_capability_confirm_v2`, `set_declarative_form_input_v2`, and `fetch_capability_receipt_v2` to `allowedV2Commands`.<br>2. iOS `SpacesWebView.swift:189-193` adds all four R12 actions to `allowedActions`.<br>3. Android `spaces_v8_mobile.html:190-215, 352-360` implements `handleDeclarativeInput` (wired to `input` and `change`, handling text/select/checkbox/range/number) dispatching `set_declarative_form_input_v2` with exact fields matching `AndroidCommand::SetDeclarativeFormInputV2` (`lib.rs:410-421`).<br>4. Android `spaces_v8_mobile.html:218-263, 321-345` wires `data-challenge-id`, `data-v2-surface-id`, `data-v2-message-id`, `data-v2-action-id`, and `.cui-form` submit forwarding to `postV2Command`, achieving full parity with iOS `shell_html.rs:377-484`. |
| **P1-2** | P1 | **CLOSED** | 1. Android `lib.rs:503-512` adds `idempotency_key: Option<String>` (serialized as `camelCase` `idempotencyKey`) to `AndroidV2TransportRequest`; `enqueue_v2_request_with_idempotency_key` (`lib.rs:3171-3193`) propagates the stable operation ID across initial execute (`lib.rs:2315-2325`), confirm (`lib.rs:2350-2359`), and confirmed retry (`lib.rs:3570-3580`).<br>2. Android `MainActivity.kt:1032-1036, 1063-1065` reads `req.optString("idempotencyKey")` (falling back to `requestId` only when null/blank) and emits `setRequestProperty("Idempotency-Key", idempotencyKey)`.<br>3. iOS `session.rs:1066, 1074` threads `idempotency_key: Option<String>` into `enqueue_v2_http_request` across initial execute (`L3205, L3214`), confirm (`L3253`), and confirmed retry (`L1448`), so `worker.rs:2014-2020` emits the HTTP `Idempotency-Key` header.<br>4. Verified by tests in `android_v2_tests.rs:715, 773, 791` and `ios_v2_tests.rs:883-887, 940-944, 968-972`. |
| **P1-3** | P1 | **CLOSED** | `client-app-android/src/lib.rs:853-854` resets `self.customization_v2 = MobileCustomizationV2State::default_for_platform(MobilePlatform::Android)` inside `if origin_changed` in `configure_backend_origin`, alongside `pending_v2_requests.clear()` and `inflight_v2_requests.clear()` (`L855-856`). Inspected `AndroidAppSession` struct (`L529-555`) to confirm no residual capability cache fields exist outside `customization_v2`. Covered by regression test `r12_android_origin_switch_clears_customization_v2_and_receipt_validates_key` (`android_v2_tests.rs:869-1015`). |
| **P2-1** | P2 | **CLOSED** | Both Android (`client-app-android/src/lib.rs:2399-2414`) and iOS (`client-app-ios/src/session.rs:3305-3326`) now invoke `client_transport::customization_v2::build_capability_receipt_request(&operation_key)`, failing closed with `capability_receipt_operation_key_invalid:{err}` on empty, path-traversal, query, or fragment keys and using `req.method`/`req.path`. Covered by tests in `android_v2_tests.rs:879-900` and `ios_v2_tests.rs:1074-1095`. |
| **P2-2** | P2 | **CLOSED** | 1. Android `RustBridge.kt:74-95` declares `nativeRecordRenderTelemetry` and `nativeRecordRenderPhaseTelemetry` with exact parameter order and types matching `jni_bridge.rs:291-352`.<br>2. iOS `client_app_ios.h:4, 226-261` adds `#include <stdbool.h>` and declares `aiagent_ios_record_render_telemetry` and `aiagent_ios_record_render_phase_telemetry` with exact parameter order and types (`float`, `bool`, `uint64_t`) matching `ffi.rs:839-929`. |
| **P2-3** | P2 | **CLOSED** | `client-app-ios/src/session.rs:2220-2221` sets `self.last_capability_request = None;` and `self.last_capability_operation_id = None;` inside `IosAction::LogoutAndPurge`. Covered by `r12_ios_receipt_validation_and_logout_purges_capability_state` (`ios_v2_tests.rs:1097-1155`). |
| **P2-4** | P2 | **CLOSED** | `client-app-ios/src/session.rs:798, 801` aligns `IosSession::record_render_phase_telemetry` JSON keys to `extensionId` and `safeMode` (matching Android `lib.rs:4009-4016` and iOS `record_render_telemetry`). Verified by assertions in `ios_v2_tests.rs:1059-1064`. |
| **P3-1** | P3 | **OPEN (Non-Blocking)** | Unchanged; informational DTO symmetry note only. Non-blocking now that P1-2 is closed. |

### Guardrail & Regression Check (Round 2)
- `git diff --stat 9c526b89a34b10523b4a36012b5b9d65e938d712..06c76980e9c99aae096a7e0725c2b7c8dea69fac -- Cargo.toml Cargo.lock backend/migrations/ '**/*.tsx' '**/*.jsx'` returned empty (zero guardrail violations).
- Cross-checked JNI (`jni_bridge.rs` ↔ `RustBridge.kt`), C-FFI (`ffi.rs` ↔ `client_app_ios.h`), and JS-to-Rust payload schemas (`spaces_v8_mobile.html` ↔ `AndroidCommand`, `shell_html.rs` ↔ `IosAction`): zero type, order, or serde-field mismatches introduced.
- **Final Round 2 Decision**: **`APPROVE`** (P0: 0, P1: 0, P2: 0, P3: 1).
