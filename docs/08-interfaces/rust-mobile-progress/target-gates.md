# Target Acceptance Gates — R8-Final Independent 4-Target Matrix

- **Updated At (UTC)**: `2026-12-09T01:01:13Z`
- **Code & Test HEAD**: `ee4e534e28ebcce643509c43de35d66aec78c517`
- **Honesty Policy**: No `PARTIAL`, `NOT_RUN`, or `PARKED_EXTERNAL` gate is promoted to `PASS`. Linux contract/bridge harnesses are strictly separated from target-OS GUI/Simulator/Emulator/Real-Device E2E. Chromium `CompositionEvent` is strictly separated from physical OS Japanese IME. `121.28s` local soak is strictly `PARTIAL` (`formal60mStatus: NOT_RUN`).

## 1. 4-Target × 22 Independent Gates

| Gate | Windows (Desktop egui) | Web (Rust/WASM) | Android (JNI + WebView) | iOS (C-FFI + WKWebView) |
| --- | --- | --- | --- | --- |
| `SOURCE_IMPLEMENTED` | `PASS` | `PASS` | `PASS` | `PASS` |
| `PRODUCTION_TRANSPORT_IMPLEMENTED` | `PASS` | `PASS` | `PASS` | `PASS` |
| `FRESH_INSTALL_AUTH_FLOW_PASS` | `PASS` | `PASS` | `PASS` | `PASS` |
| `UI_FEATURE_REACHABILITY_PASS` | `PASS` | `PASS` | `PASS` | `PASS` |
| `EFFECT_EXHAUSTIVENESS_PASS` | `PASS` | `PASS` | `PASS` | `PASS` |
| `BUILD_PASS` | `PASS` (Linux + CI Windows smoke) | `PASS` (WASM Release `434.3 KiB` gz) | `PASS` (JNI `.so` + Debug APK) | `PASS` (`aarch64-apple-ios` check + C99) |
| `APP_LAUNCH_PASS` | `PARKED_EXTERNAL` | `PASS` (Chromium WASM) | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` |
| `CONTRACT_HARNESS_PASS` | `PASS` (`10/10` runtime) | `PASS` (`16/16` manifest) | `PASS` (`14/14` PG15) | `PASS` (`11/11` Apple queue PG15) |
| `PRODUCT_BRIDGE_E2E_PASS` | `PASS` (`13/13`, `realSseReceived=true`, `11` SSE events) | `PASS` (`16/16`) | `PASS` (`14/14`) | `PASS` (`11/11`, Task Control & Parity E2E verified) |
| `BACKEND_CORE_E2E_PASS` | `PASS` | `PASS` | `PASS` | `PASS` |
| `BACKEND_FULL_E2E_PASS` | `PASS` (headless bridge) | `PASS` (`16/16` full UI) | `PASS` (Linux contract) | `PASS` (Linux queue contract) |
| `SECURITY_REGRESSION_PASS` | `PASS` | `PASS` | `PASS` | `PASS` (`37/37` isolation + F1-01..05) |
| `IME_PASS` | `PARTIAL` (unit guard; OS IME external) | `PARTIAL` (`CompositionEvent` PASS; physical OS IME external) | `PARTIAL` (guard PASS; physical IME external) | `PARTIAL` (guard PASS; physical IME external) |
| `PERFORMANCE_PASS` | `PARTIAL` (10k unit virtualizer; Win GPU FPS external) | `PASS` (`FORMAL_PASS` E2E; `PROVISIONAL_PASS` stress) | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` |
| `LARGE_HISTORY_PASS` | `PARTIAL` (10k unit virtualizer) | `PASS` (`10,000` PG15 rows, `pagesLoaded=8`, `50->400`, `12` DOM nodes) | `NOT_RUN` | `NOT_RUN` |
| `STREAMING_STRESS_PASS` | `PARTIAL` (unit + 11 live SSE events) | `PASS` (Client SSE + Production Runtime Worker 50/100Hz/burst/long-text, 5-stage SHA-256 100%) | `PARTIAL` (unit 50Hz DOM patch) | `PARTIAL` (unit incremental DOM patch) |
| `SOAK_PASS` | `NOT_RUN` | `PARTIAL` (`121.28s`, `208` backend-verified ops, `0` errors; formal `3600s` `NOT_RUN`) | `NOT_RUN` | `NOT_RUN` |
| `SIMULATOR_OR_EMULATOR_PASS` | `N/A` | `N/A` | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` |
| `REAL_DEVICE_PASS` | `PARKED_EXTERNAL` | `PARTIAL` (headless Chromium PASS; real mobile browser external) | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` |
| `SIGNED_RELEASE_READY` | `PARKED_EXTERNAL` | `N/A` (same-origin served by FastAPI) | `PARKED_EXTERNAL` (Debug APK only) | `PARKED_EXTERNAL` |

## 2. Campaign Verdict Summary
- **Product Verdict**: `RUST_PRODUCT_CODE_ACCEPTED_WITH_EXTERNAL_GATES` (all P0/P1 code defects remediated, 192 workspace + 3 loopback Rust tests PASS, 0 clippy warnings, Desktop real SSE `true`, Web 10k pagination + Production Runtime SSE 5-stage SHA-256 PASS; physical OS/device/signing & formal 60-minute soak remain external gates).
- **Backend Integration Verdict**: `STATIC_COMPATIBILITY_PASS` + `INTEGRATION_HARNESS_PASS` (`67/67` live PG15 tests on merged Schema 65) + `MIGRATION_ACCEPTANCE_PASS` + `FINAL_MAIN_INTEGRATION_PENDING`.
