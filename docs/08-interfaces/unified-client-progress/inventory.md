# Unified Rust Client & Windows Local Device Agent — R0 Inventory

- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Date**: `2026-12-11 JST`
- **Open PRs at Baseline**: `#172` (`integration/x-connector-v2`, Draft)

## Part 1: Rust UI Client (`client-ui-rs/`) — R0-A Audit

# R0-A Audit Report: UI, Build, and Distribution Architecture

- **Role**: R0-A (UI, Build, and Distribution Auditor)
- **Campaign**: Unified Rust Client & Windows Local Device Agent
- **Repository**: `/working_dir/c_9d3c4ee288ab0cf5/aiagent-md`
- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Audit Date**: `2026-12-11 JST`

---

## 1. Workspace & 12-Crate Inventory (`client-ui-rs/`)

### 1.1 Workspace Manifest (`client-ui-rs/Cargo.toml`)
- **Resolver / Edition / License**: `resolver = "2"`, `edition = "2024"`, `version = "0.1.0"`, `license = "MIT OR Apache-2.0"` (`client-ui-rs/Cargo.toml:2,18-21`).
- **Workspace Dependencies**: `serde 1` (`derive`), `serde_json 1`, `egui 0.38.0` (`default-features = false`, `features = ["default_fonts"]`) (`client-ui-rs/Cargo.toml:23-26`).
- **Release Profile**: `opt-level = "s"`, `lto = "thin"`, `codegen-units = 1`, `strip = "debuginfo"`. Default `panic = "unwind"` is deliberately retained so JNI (`EnvUnowned::with_env`) and C-FFI (`catch_unwind`) panic boundaries stay sound (`client-ui-rs/Cargo.toml:28-35`).
- **`build.rs` Scripts**: **None** (0 `build.rs` files across all 12 crates).

### 1.2 All 12 Crates Matrix

| Crate | Crate Type | Key Features & `target cfg` | Public API & Role | Native Bridge |
| --- | --- | --- | --- | --- |
| `client-ui-model` | `rlib` | None; pure Rust (`Cargo.toml:1-9`) | Canonical UI IR v1/v2 (`CanonicalUiSurfaceV1`, `SurfaceV2`, `ManifestV2`, `SlotId` 16 slots, `ActionIntentV1`, `ActionExecutionContext`), strict JSON scanner (`parse_strict_json_object_*`), SemVer, SHA-256, `ExprAst` evaluator with budgets, `SurfaceUpdateQueue` (`src/lib.rs:1-54`) | None |
| `client-theme` | `rlib` | `#[cfg(not(target_arch = "wasm32"))]` for `FsThemeStorage` (`src/lib.rs:41-42`) | Builtin themes (`dark`, `light`, `high_contrast`, `oled`), `ThemeSnapshot`, `ProtectedShellInvariants`, `ProtectedPalette`, Theme v2 (`SemanticTokensV2`, `resolve_theme_v2`, WCAG AA contrast, CSSOM), `SafeStartController` (LKG/quarantine), `WholeConfigSafeStart`, `ExtensionWatchdog`, `ExtensionBisect`, `DeltaDebugger`, `RevocationTombstoneStore` (`src/lib.rs:1-56`) | None |
| `client-core` | `rlib` | Pure Rust; no `target cfg` (`Cargo.toml:1-10`) | Central state machine (`AppState`, `Action`, 15 `Effect` variants, `reduce`, `logout_and_purge`, `switch_account_or_workspace` in `src/reducer.rs:31-353`), `SessionState`, `NavigationState`, `ChatTimelineState`, `WorkspaceActivityState`, `BrowserObserveState`, `StudioState`, `ProductWorkspaceState` (`ConsoleSubTab` 11 tabs incl. `Device`, `WorkspaceTab` 5 tabs in `src/product_workspace.rs:10-131`), `IdempotencyTracker` (`src/idempotency.rs:1-200`), `CapabilityRegistryV2` & `DeclarativeFormStore` (`src/capability_engine.rs`), `ExtensionHost`, `CompatibilityEngine`, 6 reference extensions (`src/lib.rs:1-90`) | None |
| `client-view-model` | `rlib` | Pure Rust (`Cargo.toml:1-11`) | Renderer-agnostic ViewModels (`V8ShellViewModel`, `TrustedShellViewModel`, `ProjectedSurface`, `ProjectedHostView`, `DesignTokensProjection`, safe Markdown parser `parse_markdown`/`sanitize_markdown_url`, HTML surface renderer `render_surface_v2_html`) (`src/lib.rs:1-57`) | None |
| `client-render-egui` | `rlib` | Pure Rust + `egui 0.38.0` (`Cargo.toml:1-11`) | `SurfaceRenderer` (v1), `render_surface_v2` / `render_extension_slot_strip` / `render_protected_shell_v2_chrome` (v2), `TrustedShellChrome`, `apply_theme_to_egui`, `apply_theme_v2_to_egui` (`src/lib.rs:1-17`) | None |
| `client-transport` | `rlib` | `default = ["native-http"]`; `native-http = ["dep:reqwest"]`; `allow-loopback-http` (forbidden in release via `compile_error!` at `src/auth.rs:5-8`). `#[cfg(not(target_arch = "wasm32"))]` for `reqwest 0.12` (`blocking`, `rustls-tls`, `http2`) (`Cargo.toml:7-25`, `src/lib.rs:11-12,45-46,70-71`) | `ProductClient` (`src/product_http.rs`), `ProductSseStream` & `DurableSseState` (`src/sse_client.rs`), `SseParser` & `SseCoalescingQueue` (`src/sse.rs`), `ObserveFrameDecoder` (`src/observe_ws.rs`), `ProductOrigin` (strict HTTPS), `RedirectPolicy::Forbid`, `SecretStore` trait & platform adapters (`src/secret_store.rs`), canonical `routes.rs` & `customization_v2.rs` (`src/lib.rs:1-90`) | Trait contract (`PlatformSecretBridge`) |
| `client-runtime` | `rlib` | `allow-loopback-http` -> `client-transport/allow-loopback-http` (`Cargo.toml:7-9`). `#[cfg(feature = "allow-loopback-http")]` for loopback Observe WS (`src/lib.rs:34-35`, `src/observe.rs:1,9`, `src/executor.rs:8,2649,3071`) | OS-independent `RuntimeExecutor` & `RuntimeWorker` (`src/executor.rs:38-120`), exhaustive 15/15 `Effect` execution, `RuntimeScopeEnvelope` epoch/origin fencing, `perform_full_sync`, `fetch_model_catalog`, `execute_studio_runtime_command`, `fetch_artifact_download`/`preview`, DTO-to-core mappers (`src/lib.rs:1-51`) | Wakeup callback |
| `client-mobile-shell` | `rlib` | `#[cfg(target_arch = "wasm32")]` timing guard (`src/customization_v2.rs:1473-1478`) | Shared pure-Rust Mobile UX: Discord-style left Space rail + left-edge channel drawer (`navigation.rs`), `MobileLifecycleController` (`lifecycle.rs`), incremental `MobileDomPatchTracker` (`dom_patch.rs`), zero-React HTML/CSS shell (`html_shell.rs`), `MobileParityState`/`MobileParityAction` (`parity.rs`), `MobileCustomizationV2State` (`customization_v2.rs`) (`src/lib.rs:1-49`) | None |
| `client-app-desktop` | `bin` + `rlib` | `allow-loopback-http` (`Cargo.toml:25-27`). `eframe 0.38.0` (`glow`, `accesskit`, `clipboard`, `default_fonts`, `links`; **wgpu excluded**). `#[cfg(feature = "allow-loopback-http")]` in `workspace_links.rs:94-99` & `product_bridge.rs` tests | Native Windows/Linux `eframe` Glow app (`main.rs`, `cli.rs`, `state.rs`, `shell.rs`, `product_bridge.rs`, 12 UI/helper modules). **13,911 LOC** across 18 `src/*.rs` files | Native binary (`eframe::run_native`) |
| `client-app-web` | `cdylib`, `rlib` | `client-transport` with `default-features = false` (no `reqwest`). `#[cfg(target_arch = "wasm32")]` for `wasm-bindgen 0.2`, `js-sys`, `web-sys` (`Cargo.toml:14,19-56`, `src/lib.rs:2888-2892`, `src/browser_executor.rs:4368`) | Zero-React WASM DOM app (`WebAppController`), live `fetch`/`ReadableStream` SSE/`WebSocket` executor (`browser_executor.rs`), full 5-tab Workspace Hub (`workspace/{console,marketplace,multimodal,settings,mod}.rs`), 11 Console sub-tabs incl. `Device`, `CuiT18Policy`, incremental DOM patcher (`dom_patch.rs`) | 9 `#[wasm_bindgen]` exports (`src/lib.rs:7241-7830`) + `web-shell/bootstrap.mjs` |
| `client-app-android` | `cdylib`, `rlib` | `allow-loopback-http` (`Cargo.toml:11-13`); `jni = "0.22"` (`Cargo.toml:22`); `#[cfg(unix)]` in `worker.rs:2662` | Android Rust-first core + `AndroidTransportWorker` (`reqwest`+`rustls`), 3-way hardened WebView bridge contract (`bridge_contract.rs`), 64 KiB SAF chunked upload (`worker.rs`), incremental `MobileDomPatch` (`render.rs`) | 18 `#[unsafe(no_mangle)] pub extern "system" fn Java_com_aiagent_spaces_RustBridge_*` JNI entrypoints (`src/jni_bridge.rs:23-250+`, `RustBridge.kt:14-96`) |
| `client-app-ios` | `staticlib`, `rlib` | `allow-loopback-http` (release `compile_error!` at `src/transport_policy.rs:5`). `#[target.'cfg(not(target_os = "ios"))']` enables `client-transport/native-http` for Linux contract harnesses; on `target_os = "ios"`, pure-Rust queue drives Swift `URLSession` (`Cargo.toml:19,25-29`) | `IosSession` (`session.rs`), `AppleUrlSessionTransportQueue` (`worker.rs`), `IosParityController` (`parity.rs`), `aiagent-app://` HTML/CSS/JS shell (`shell_html.rs`), 25 MiB file-slice attachment streaming, ABA-safe monotonic `u64` handle registry (`ffi.rs:29-74`) | 21 `extern "C"` C-FFI functions (`include/client_app_ios.h:29-269`, `src/ffi.rs`, `RustBridge.swift`) |

---

## 2. Core Architecture, Security Primitives & Desktop Reachability Trace

### 2.1 State Machine, Events, and Exhaustive Effects (`client-core`)
- **`AppState`** (`client-core/src/reducer.rs:31-42`): owns `session`, `navigation`, `chat`, `activity`, `browser_observe`, `studio`, `idempotency`, `sse`, `active_theme`, `workspace` (`ProductWorkspaceState`).
- **`Effect` (15 variants)** (`client-core/src/reducer.rs:268-339`): `CancelAllInFlightRequests`, `CloseSseStream`, `CloseBrowserObserveSocket`, `PurgeSecretStore`, `PurgeKvPrefix`, `RevokeObjectUrls`, `FetchChannelMessages`, `CreatePersonalChatAndPostMessage`, `PostMessage`, `ConnectSseStream`, `ReloadFullSnapshot`, `PostApprovalDecision`, `PersistStudioRelease`, `RollbackStudioToLkg`, `EmitNotice`.
- **Exhaustiveness**: All 15 variants are matched without wildcard `_ => {}` across `client-runtime`, `client-app-desktop` (`state.rs:891-1036`), `client-app-web`, `client-app-android`, and `client-app-ios` (also documented in `docs/08-interfaces/rust-mobile-progress/product-reachability.md:30-35`).
- **Session & Epoch Fencing**: `logout_and_purge` (`reducer.rs:343-353`) synchronously wipes all user/tenant/workspace state and increments `session_epoch`. `TransportIdentityEnvelope` (`client-transport/src/routes.rs:216-269`) verifies 4 dimensions (`session_instance_id`, `transport_instance_id`, `session_generation`, `canonical_origin`) to defeat A→B→A origin-switch contamination.

### 2.2 UI Protected Surface, Customization V2, Idempotency & Unknown-Op Handling
- **Trusted Shell & Safe-Start**: `ProtectedShellInvariants` & `ProtectedPalette` (`client-theme/src/snapshot.rs:37-40`) enforce non-overridable chrome, minimum font/focus dimensions, and high-contrast colors. `SafeStartController` (`client-theme/src/safe_start.rs`) and `WholeConfigSafeStart` + `ExtensionWatchdog` (`client-theme/src/recovery.rs`) auto-fallback to LKG or builtin Safe Mode on crash/error.
- **Customization Platform 2.0**: 16 stable slots (`SlotId::ALL`, `client-ui-model/src/v2.rs`), 6 reference extensions (`client-core/src/reference_extensions.rs:77-83`), `CompatibilityEngine::compose` (`client-core/src/compatibility.rs`), `DeclarativeFormStore` (`client-core/src/capability_engine.rs:33`), and strict local vs. server separation via `resolve_capability_execution_target` (`state.rs:1617-1687`) with **zero `userConfirmed` bypass** — privileged capabilities return a `CapabilityConfirmChallenge` rendered in Trusted Shell confirmation modal (`state.rs:1692-1724`).
- **Idempotency, Receipts & Unknown-Op Fail-Closed Lock**: `IdempotencyTracker` (`client-core/src/idempotency.rs:7-200`) classifies 21 `OperationKind` variants (including `DeviceControl`, `ApprovalDecision`, `CustomizationV2Capability`). `DeviceControl`, `ApprovalDecision`, and `CustomizationV2Capability` enforce `UnknownRecoveryPolicy::ReconcileReadOnlyOnly` (`idempotency.rs:75-99`) — when an operation enters `UnknownNeedsReconciliation` or `ProtocolErrorAfterPossibleCommit` (`idempotency.rs:169-182`), blind retry is locked until read-only server reconciliation via `GET /v1/idempotency/receipts/{key}?operationName=...` (`client-transport/src/routes.rs:496-518`, `customization_v2.rs:96-109`).

### 2.3 HTTP/SSE Transport & OS Secret Store (`client-transport`)
- **HTTP/SSE**: `ProductClient` (`product_http.rs:90+`) uses blocking `reqwest 0.12` with `rustls-tls` + HTTP/2. `ProductOrigin::parse` (`auth.rs:178-250`) rejects plaintext `http://` unless `allow-loopback-http` is enabled (which triggers `compile_error!` in release builds at `auth.rs:5-8`). `RedirectPolicy::Forbid` (`auth.rs:154-160`) prevents cross-origin credential leakage. `ProductSseStream` + `DurableSseState` (`sse_client.rs:221-457`) manage `Last-Event-ID`, heartbeats, revocation epochs, and exponential backoff.
- **OS Secret Store (`secret_store.rs`)**:
  - Defines `SecretStore` trait, `SecretString` (volatile zeroize-on-drop, `auth.rs:14-60`), and fail-closed adapters: `WindowsCredentialStoreAdapter` (`secret_store.rs:168-245`), `AndroidKeystoreAdapter` (`secret_store.rs:248+`), `IosKeychainAdapter`.
  - **CRITICAL GAP (Desktop)**: `client-app-desktop` **never instantiates or attaches** `WindowsCredentialStoreAdapter` (confirmed by grep: zero references in `client-app-desktop/src/`). Tokens are supplied via CLI `--token` / `AIAGENT_CLIENT_TOKEN` or in-memory login form (`cli.rs:64-72`, `state.rs:123,1970-1985`) and cleared in memory on `Effect::PurgeSecretStore` (`state.rs:1000-1007`). By contrast, Android implements `KeystoreSecretStore.kt` and iOS implements `KeychainSecretStore.swift`.

### 2.4 Reachable Production Code Trace (`client-app-desktop/src/`)
1. **Entrypoint (`main.rs:170-195`)**: `CliConfig::parse_args()` -> `eframe::run_native` with **strictly `eframe::Renderer::Glow`** (`main.rs:174-182`). `ExperimentalDesktopApp::new` loads system fonts (`fonts.rs`), creates `DesktopAppState::new(&cli, &cc.egui_ctx, font_info)`, and only allocates `BenchTracker` when `--bench*` is passed (`main.rs:19-32`).
2. **Startup Mode Separation (`cli.rs:89-101`, `state.rs:143-261`)**:
   - In CLI launches (`parse_args`), `allow_legacy_default_sample = false` (`cli.rs:112`). Sample data is strictly excluded unless `--offline-sample`, `--bench*`, `--smoke-bench`, or `--fixture` is passed (`cli.rs:89-97`).
   - In product mode (`is_live_mode == true`), `DesktopAppState::new` spawns `ProductBridge::spawn` (`state.rs:249`) and dispatches `BridgeCommand::ConnectAndSync` if `--server`/`--url` or persisted `desktop_ui_state.json` has a URL (`state.rs:144-152,252-261`).
3. **Frame Loop (`state.rs:1098-1997`)**:
   - Polls `ProductBridge::try_recv_events()`, discarding stale `session_epoch` events (`state.rs:380-390`).
   - Processes IME (`ime_clipboard.rs`), keyboard shortcuts (`Ctrl+K`/History, `Esc`, `Ctrl+N`), and dropped files (`state.rs:1105-1138`).
   - Renders 5 regions: (1) Top Trusted Shell Bar (`shell.rs:34-107`, `state.rs:1142-1180`), (2) Left Sidebar (`navigation_view.rs`, `state.rs:1189-1211`), (3) Right Panel (`navigation_view.rs`, `state.rs:1214-1237`), (4) Central Panel switching `CenterView::{Messages, Activity, Observe, Artifacts, Studio, WorkspaceLinks, SurfacePreview}` (`state.rs:1241-1689`) plus Platform 2.0 extension slots and Trusted Shell capability confirmation modal (`state.rs:1692-1724`), (5) 200ms Hover/Tap History Overlay (`state.rs:1727-1734`).
4. **Desktop Read-Only Gate Split (Important Finding)**:
   - **Top Trusted Shell Bar (`cli.rs:4-6`, `shell.rs:53-104`, `state.rs:1168-1178`)**: Hardcodes `EXPERIMENTAL (Windows Native Preview)` and `READ-ONLY CLIENT: Approvals, writes, DB & execution require Trusted Web Approval`. Clicking Approve/Reject/Reauth in the top bar is **blocked** (`"NON-BYPASS: Approval decisions are disabled in native preview."`), and Emergency Stop only halts local SSE polling (`state.rs:1155-1167`).
   - **Live Write Paths Actually Reachable in `CenterView`**: Contrary to the top-bar banner, when `is_live_mode && Authenticated`, Desktop **does** execute live mutations via `ProductBridge` (`product_bridge.rs:64-267`): Chat send/create/update/delete, Space/Channel/Thread/Note/Watch CRUD, Attachment upload, **Activity Panel Approve/Reject** (`state.rs:1337-1400` -> `BridgeCommand::SubmitApprovalDecision`), Task cancel (`state.rs:1408-1417`), Studio v1 & v2 generate/approve/activate/rollback/capability execute (`state.rs:1473-1497,1658-1716`).
   - **Still Gated / Companion-Only on Desktop**: `CenterView::Observe` takeover is read-only gated (`state.rs:1453-1456`); `CenterView::SurfacePreview` is read-only (`state.rs:1514-1536`); `CenterView::WorkspaceLinks` (`workspace_links.rs:120-161`) has **no native UI** for `Console`, `Ntlint`, `Marketplace`, or `Device` — they are `RustWebCompanionSurface` stubs linking to `/?tab=console&sub=device`, etc.
   - **Architectural Note**: `client-app-desktop/src/product_bridge.rs` (2,341 LOC) re-implements its own `mpsc` worker thread calling `client-transport::ProductClient` directly, reusing helpers (`perform_full_sync`, `fetch_model_catalog`, `mapping`) from `client-runtime` (`product_bridge.rs:6-16`) rather than delegating to `client-runtime::RuntimeWorker`.

---

## 3. Platform Builds, Packaging, Docker, and CI Audit

| Target / Pipeline | Files Inspected | Current Implementation & Status | Key Gaps / Risks |
| --- | --- | --- | --- |
| **Web (Rust/WASM)** | `scripts/build-web-wasm.sh:1-178`, `crates/client-app-web/web-shell/{index.html,bootstrap.mjs,fallback-nomodule.js,app.css}`, `deploy/docker/Dockerfile.rust-web:1-36` | Builds `wasm32-unknown-unknown` release, verifies `wasm-bindgen` CLI version matches `Cargo.lock` (`0.2.130`), outputs `dist/rust-web/pkg/client_app_web{_bg.wasm,.js}`. `bootstrap.mjs` is 93 lines (`<= 120` limit), strict CSP (`script-src 'self' 'wasm-unsafe-eval'`), zero React (`check_no_react_product.py`). Docker multi-stage `Dockerfile.rust-web` supports `amd64`/`arm64`. | Production-ready; served same-origin by FastAPI (`/`). |
| **Android (JNI + APK)** | `android/app/build.gradle.kts:1-57`, `AndroidManifest.xml:1-28`, `network_security_config.xml:1-8`, `RustBridge.kt:1-97`, `scripts/build-android-apk.sh:1-209` | `minSdk 26`, `targetSdk 35`, `compileSdk 35`, `allowBackup="false"`, `usesCleartextTraffic="false"`, system CAs only. `cargo-ndk` builds `arm64-v8a` + `x86_64` `.so` libs; Gradle assembles `app-debug.apk` and verifies ABI entries + `apksigner`. | **Debug APK only**; release signing `PARKED_EXTERNAL`. `build-android-apk.sh:15` has a stale hardcoded fallback `CARGO_TARGET_DIR` (`/working_dir/c_bd46f7b597d9ad53/shared-target`). |
| **iOS (C-FFI + XCFramework)** | `ios/AiAgentSpaces/*.swift`, `crates/client-app-ios/include/{client_app_ios.h,module.modulemap}`, `scripts/build-ios-xcframework.sh:1-71` | Builds `aarch64-apple-ios` + `aarch64-apple-ios-sim` staticlibs -> `ClientAppIosFFI.xcframework` + unsigned `xcodebuild` Simulator build. Swift `IosTransportAdapter` runs `URLSession`; `KeychainSecretStore` handles Keychain; `LocalSchemeHandler` serves `aiagent-app://`. | Exits `2` (`[PARKED_EXTERNAL]`) on Linux; requires macOS + Xcode (`macos-15`). Release signing `PARKED_EXTERNAL`. |
| **Windows Packaging** | `scripts/package-windows.ps1:1-310` | Builds release `client-app-desktop.exe` (Glow), generates CycloneDX 1.5 JSON SBOM (`sbom.cdx.json`), `THIRD_PARTY_LICENSES.txt`, `BUILD-METADATA.txt`, `README-WINDOWS.txt`, `SHA256SUMS.txt`, and portable `.zip`. Supports optional `signtool.exe` Authenticode signing (otherwise `SIGNING_STATUS=PARKED_EXTERNAL`). | No MSIX/MSI/WiX installer or Windows Local Device Agent bundling yet. `README-WINDOWS.txt` (`package-windows.ps1:267`) still calls desktop a "Read-only projection client". |
| **Dockerfiles** | `deploy/docker/Dockerfile:1-59`, `Dockerfile.cell:1-38`, `Dockerfile.rust-web:1-36` | Multi-arch (`amd64`/`arm64`) Python 3.13 backend images (`uv export --locked`), isolated Untrusted Execution Cell (`uid 10002`, Landlock/seccomp/netns, no DB/creds), and scratch `rust-web-dist` image. | Clean separation; no Node/React in any image. |
| **CI Workflows** | `.github/workflows/rust-mobile-client-ci.yml:1-482`, `ai06-device-windows.yml:1-204` | `rust-mobile-client-ci.yml` runs 7 jobs: `rust-core-linux` (zero-React check, tests, loopback tests, `clippy -D warnings`, release check), `rust-web-wasm` (PG15 + Chromium fail-closed E2E across R8/V2/R11/R12), `rust-android-debug`, `docker-rust-web-smoke`, `docker-selfhosting-smoke`, `docker-pr169-integration`, and opt-in `workflow_dispatch` jobs `rust-windows-release` (`windows-latest`) & `rust-ios-sim` (`macos-15`). Separate `ai06-device-windows.yml` builds/tests `device-client/` (`device-core`, `device-exec`, `device-drivers`, `device-transport`, `src-tauri`) on `windows-2022`. | `rust-windows-release` and `rust-ios-sim` are **opt-in `workflow_dispatch` only** (`lines 453,467`), not run on PRs. `client-ui-rs/` and `device-client/` are **two separate Cargo workspaces** with no shared IPC crate or joint CI job yet. |

---

## 4. Cross-Platform UI Screens, Actions & Feature Parity Matrix

**Legend**: `IMPLEMENTED` (code exists, not wired to live UI/backend) · `REACHABLE` (wired end-to-end UI → Action → Transport → Backend) · `GATED` (present in UI/code but restricted by policy/experimental/read-only/platform gate) · `MOCK` (stub/companion-link/sample-only) · `ABSENT` (not present).

| Screen / Action / Feature | Windows Desktop (`egui`) | Web (`Rust/WASM`) | Android (`JNI + WebView`) | iOS (`C-FFI + WKWebView`) | Gates / Notes (`path:line`) |
| --- | --- | --- | --- | --- | --- |
| **Auth Login / Session / Logout** | `REACHABLE` | `REACHABLE` | `REACHABLE` | `REACHABLE` | Desktop lacks DPAPI `SecretStore` bridge (`secret_store.rs:168`); top-bar Reauth button is `GATED` (`state.rs:1175-1178`) |
| **Spaces & Channels CRUD** | `REACHABLE` | `REACHABLE` | `REACHABLE` | `REACHABLE` | Shared canonical `/v1/ui/spaces*`, `/v1/ui/channels*` (`routes.rs:23,41-53`) |
| **Personal Chats & Messaging + Keyset** | `REACHABLE` | `REACHABLE` | `REACHABLE` | `REACHABLE` | 10k virtualizer on Desktop & Web (`virtualizer.rs`, `dom_patch.rs`) |
| **SSE Streaming & Reconnect (`410`)** | `REACHABLE` | `REACHABLE` | `REACHABLE` | `REACHABLE` | `DurableSseState` (`sse_client.rs:221`), `SseCoalescingQueue` (`sse.rs`) |
| **Threads & Notes CRUD** | `REACHABLE` | `GATED` / `IMPLEMENTED` | `REACHABLE` | `REACHABLE` (parity) | Web UI thread/note CRUD deferred (`product-reachability.md:19-20`); Android/iOS via `MobileParityAction` (`client-mobile-shell/src/parity.rs:239`) |
| **Activity & Approvals (`OutcomeUnknown` + Reconcile)** | `REACHABLE` (Activity tab) / `GATED` (Top Bar) | `REACHABLE` | `REACHABLE` | `REACHABLE` | **Split gate on Desktop**: Top Trusted Shell Bar blocks Approve/Reject (`state.rs:1168-1174`); Activity Panel dispatches `SubmitApprovalDecision` (`state.rs:1337-1400`) |
| **Attachments (3-Step Chunked Upload)** | `REACHABLE` | `REACHABLE` | `REACHABLE` (SAF 64 KiB) | `REACHABLE` (25 MiB slice) | `/v1/multimodal/uploads` (`routes.rs:28,120-127`) |
| **Artifacts Preview / Download** | `REACHABLE` | `REACHABLE` | `REACHABLE` | `REACHABLE` | Raw HTML/script blocked fail-closed (`client-runtime/src/artifact.rs:19`) |
| **Browser Observe & Takeover** | `GATED` (read-only) | `REACHABLE` (Console Browser subtab) | `GATED` (`production_hard_off=true`) | `GATED` (hard-off/background wipe) | Desktop Observe blocks takeover (`state.rs:1453-1456`); Android rejects `enable_observe` from WebView (`bridge_contract.rs:570`) |
| **Studio v1 & Customization Platform 2.0** | `REACHABLE` | `REACHABLE` | `REACHABLE` (NativeOnly V2) | `REACHABLE` (V2) / `GATED` (CUI-T18) | CUI-T18 bans dynamic Guest WASM / Tier 2 on Mobile/iOS (`parity.rs:177-180`) & Web (`cui_t18_guard.rs`) |
| **Surface Preview (IR v1)** | `GATED` (read-only) | `REACHABLE` | `REACHABLE` | `REACHABLE` | Desktop `CenterView::SurfacePreview` records intents locally without dispatch (`state.rs:1514-1536`) |
| **Workspace Hub: Settings / System Status** | `ABSENT` | `REACHABLE` | `ABSENT` | `ABSENT` | Web `workspace/settings.rs` -> `/v1/system/status`, `/v1/step4/capabilities` |
| **Workspace Hub: Marketplace & Extensions** | `MOCK` (web link) | `REACHABLE` | `ABSENT` | `ABSENT` | Desktop `workspace_links.rs:143-150` links to `/?tab=marketplace` |
| **Workspace Hub: Multimodal Ingest/Ask** | `ABSENT` | `REACHABLE` | `ABSENT` | `ABSENT` | Web `workspace/multimodal.rs` -> `/v1/multimodal/artifacts/*` |
| **Console (11 Subtabs: Tasks, Memory, Automation, Extraction, Connectors, Intelligence, Events, Dev/ntlint)** | `MOCK` (web link) | `REACHABLE` | `ABSENT` | `ABSENT` | Desktop `workspace_links.rs:126-141` links to `/?tab=console&sub=*` |
| **Cloud/Remote Device Control (`/v1/devices`)** | `MOCK` (web link) | `REACHABLE` | `ABSENT` | `ABSENT` | Web `console.rs:528-577` + `browser_executor.rs:3387-3511,9656-9864,11381-11405` (pair/list/consent/pause/resume/revoke/emergency-stop). Desktop only has link stub (`workspace_links.rs:151-158`). |
| **Local Windows Device Agent (IPC)** | `ABSENT` | `N/A` (browser sandbox) | `N/A` | `N/A` | No `client-device-bridge` crate or IPC client in `client-ui-rs/`. `device-client/` is an isolated Tauri/Rust workspace (`device-client/Cargo.toml:1-3`). |

---

## 5. Exact Call Graphs & Gap Analysis for Device Integration

### 5.1 Path A: Local Windows Device Agent (via Future `client-device-bridge` / IPC)
Target architecture connects the unified Windows desktop UI (`client-app-desktop`) to the local Windows Device Agent daemon (`device-client/`) over authenticated local IPC (e.g., Windows Named Pipe with ACL/SID check + DPAPI-protected session token), **never bypassing** server policy/approval/sentinel boundaries (`AGENTS.md:25-30`):

```text
client-app-desktop (egui UI thread)
  ├─ CenterView::Device (NEW — replaces WorkspaceDestination::Device stub in workspace_links.rs:151-158)
  │    └─ Trusted Shell Bar (shell.rs:34-107): Local + Cloud Emergency Stop, Pair/Consent status
  ├─ DesktopAppState::render_ui (state.rs:1098)
  │    └─ dispatch_core_action(Action::Device*) -> client-core::reduce (reducer.rs)
  │         ├─ IdempotencyTracker (OperationKind::DeviceControl, ReconcileReadOnlyOnly, idempotency.rs:18,85)
  │         └─ emits Effect::DeviceLocalCommand / Effect::DeviceCloudRequest (NEW)
  ├─ ProductBridge (product_bridge.rs:64) [or unified client-runtime::RuntimeWorker]
  │    └─ BridgeCommand::LocalDevice* -> client-device-bridge (NEW crate in client-ui-rs/Cargo.toml)
  │         └─ Windows Named Pipe / Local IPC Client (mutual auth + epoch/revocation fencing)
  │              └─ device-client (local Windows Device Agent daemon: device-core / device-exec / device-drivers)
  └─ OS Secret Store (NEW Windows DPAPI PlatformSecretBridge attached to WindowsCredentialStoreAdapter, secret_store.rs:168)
```

**Missing APIs & Hooks for Path A**:
1. **New `client-device-bridge` crate**: IPC protocol DTOs, Windows Named Pipe transport (`#[cfg(windows)]`) + cross-platform mock/trait for Linux tests, health/heartbeat/capability discovery, local emergency-stop kill switch, and local pairing handoff.
2. **`client-app-desktop` UI & Bridge**: Native `CenterView::Device` panel (replacing `workspace_links.rs:151-158`), `BridgeCommand`/`BridgeEvent` variants for local agent status/pairing/emergency-stop, removal/re-scoping of the legacy `READ_ONLY_APPROVAL_NOTICE` top-bar block (`cli.rs:4-6`, `state.rs:1168-1178`) once Unified Client writes & approvals are formally promoted.
3. **Windows DPAPI `PlatformSecretBridge`**: Concrete Win32 `CryptProtectData` / `CredWriteW` implementation attached to `WindowsCredentialStoreAdapter` (`client-transport/src/secret_store.rs:168-206`).

### 5.2 Path B: Cloud / Remote Device Management (Server REST/SSE APIs — All Platforms)
Backend already exposes **12 `/v1/devices` routes** (`backend/packages/api/src/aiagent_api/device_routes.py:190-601`):
- `GET /v1/devices/capabilities` (`:198`), `GET /v1/devices` (`:219`), `GET /v1/devices/{device_id}` (`:377`), `GET /v1/devices/{device_id}/dispatches` (`:601`)
- `POST /v1/devices/pair/start` (`:233`), `POST /v1/devices/pair/attach` (`:271`), `POST /v1/devices/pair/approve` (`:300`)
- `POST /v1/devices/{device_id}/consents` (`:405`), `POST /v1/devices/{device_id}/pause` (`:460`), `POST /v1/devices/{device_id}/resume` (`:474`), `POST /v1/devices/{device_id}/emergency-stop` (`:587`), `POST /v1/devices/{device_id}/revoke` (`:594`)

**Current Reachability Call Graph**:
```text
Web (client-app-web) [REACHABLE]:
  workspace/console.rs:528 (render_device_subtab)
    -> browser_executor.rs:9656 (spawn_device_emergency_stop) -> GET /v1/devices + fan-out POST /v1/devices/{id}/emergency-stop
    -> browser_executor.rs:11382 (device_consent/pause/resume/revoke) -> POST /v1/devices/{id}/{action}
    -> #v8-device-pair-form -> POST /v1/devices/pair/start

Desktop / Android / iOS [ABSENT]:
  client-transport::routes.rs ONLY defines ROUTE_DEVICES (:286) & route_device_action (:330)
  client-transport::product_http.rs has ZERO /v1/devices methods
  client-runtime::executor.rs has ZERO device RuntimeCommand/RuntimeEvent variants
  client-core::reducer.rs has ZERO device Action/Effect variants
  client-app-android::bridge_contract.rs & client-app-ios::session.rs have ZERO device actions
```

**Missing APIs & UI State Hooks for Path B**:
1. **`client-transport/src/routes.rs` & `dto.rs`**: Add route constants/builders for `pair/start`, `pair/attach`, `pair/approve`, `capabilities`, `/{device_id}`, `/{device_id}/dispatches` (validated via `validate_segment`), plus shared typed DTOs (`DeviceSessionDto`, `DevicePairStartRequest/Response`, `DeviceConsentRequest`, `DeviceEmergencyStopResponse`, `DeviceDispatchDto`).
2. **`client-transport/src/product_http.rs`**: Add `ProductClient` methods for all 12 `/v1/devices` endpoints with `Idempotency-Key` and CSRF headers.
3. **`client-core/src/reducer.rs` & `product_workspace.rs`**: Add `Action` & `Effect` variants for device list/pair/consent/pause/resume/revoke/emergency-stop/dispatches, bound to `OperationKind::DeviceControl` (`ReconcileReadOnlyOnly`).
4. **`client-runtime/src/executor.rs`**: Add `RuntimeCommand`/`RuntimeEvent` handlers for cloud device operations (shared by Desktop & Android).
5. **Desktop / Android / iOS UIs**: Wire native `CenterView::Device` on Desktop (`client-app-desktop`), and add `NativeOnly` / parity device actions to `client-mobile-shell/src/parity.rs`, `client-app-android/src/bridge_contract.rs`, and `client-app-ios/src/{session,parity,worker}.rs` (with WebView JS restricted from privileged revoke/pair-approve actions).

---

## 6. Existing Rules & Conventions (`AGENTS.md` & `docs/08-interfaces/rust-mobile-progress/`)

- **Security Invariants (`AGENTS.md:23-33`)**: Never run generated shell/scripts in Orchestrator; never leak tokens/cookies to LLM context, Evidence, or logs; individual approval for side effects; never blindly retry `UNKNOWN` effects; validate all tool/device calls through schema, policy, budget, approval, and side-effect ledger.
- **Zero-React Product Guard (`.github/workflows/rust-mobile-client-ci.yml:85-87`, `workspace_links.rs:7-8`)**: `audit/cross-contract/check_no_react_product.py` enforces zero React product code; all web surfaces are Rust/WASM.
- **CUI-T18 Policy (`client-mobile-shell/src/parity.rs:172-183`, `client-app-web/src/cui_t18_guard.rs`)**: Dynamic Guest WASM / Tier 2 execution is strictly banned on mobile/iOS and guarded on Web; only Tier 0 (theme) and Tier 1 (declarative surface) are permitted.
- **Honesty & Gate Classification (`docs/08-interfaces/rust-mobile-progress/target-gates.md:5`, `AGENTS.md:20`)**: Strictly separate `Designed` / `Tested` / `Verified` and `REACHABLE_HARNESS` vs. `REACHABLE_VERIFIED` vs. `PARKED_EXTERNAL`. Never promote Linux contract harness passes to physical Windows/Android/iOS GUI or signing passes.
- **PR Consolidation (`AGENTS.md:47-56`)**: Maintain one cumulative Draft PR per long-running campaign; up to 3 parallel worktree contributors merged into the cumulative PR rather than spawning redundant wave PRs.
- **Renderer Constraint (`client-app-desktop/src/main.rs:174-180`)**: Desktop `eframe` is strictly `Renderer::Glow` (`wgpu` excluded due to Wave 0 Windows benchmark failure).


---

## Part 2: Windows Local Device Agent (`device-client/`) — R0-B Audit

# R0-B Device Execution & Security Audit Report

- **Role**: R0-B (Device Execution & Security Auditor)
- **Campaign**: Unified Rust Client & Windows Local Device Agent
- **Target Repository**: `/working_dir/c_9d3c4ee288ab0cf5/aiagent-md` (Read-Only; Base SHA `64cc9948cdb4f5ebab8084e2358809a7da663ceb`)
- **Audit Date**: 2026-12-11 JST
- **Companion Ledger**: `/working_dir/c_9d3c4ee288ab0cf5/artifacts/r0/r0_b_legacy_ledger.json`

---

## Executive Summary & Audit Verdict

The `device-client/` workspace is a five-crate Rust workspace (`device-core`, `device-transport`, `device-exec`, `device-drivers`, and `src-tauri`) plus a minimal static HTML/JS/CSS frontend (`app/ui/`), JSON Schemas (`contracts/`), fixtures (`fixtures/`), and CI scripts (`ci/`). Contrary to portions of its legacy comments and UI labels ("aiagent Device Simulator"), the codebase is split into two distinct layers:

1. **Production-grade core & native execution engine**: Outbound-only TLS/WSS transport (`device-transport`), Windows DPAPI-bound device identities and tamper-evident SQLite WAL journal (`device-core`), a resident WSS dispatch runtime (`device-drivers::wss_runtime`), and a fastsh-derived, handle-anchored, Job-Object-isolated, encoding-aware native execution engine (`device-exec`).
2. **Incomplete/legacy Tauri shell & unwired UI**: `src-tauri/src/lib.rs` (2,703 lines) mixes real DPAPI/WSS pairing and `NativeExec` commands with dead mock simulator commands (`pair_cloud`, `perform_local_action`, `recover_legacy_stop`), while `app/ui/app.js` never invokes `start_device_pairing`, `complete_device_pairing`, `connect_gateway`, `configure_native_exec`, or `snapshot`.

### Top Security & Architecture Findings

| # | Severity | Finding | Location |
|---|---|---|---|
| 1 | **High** | **Tauri UI cannot pair, connect, or configure Native Exec**: `start_device_pairing`, `complete_device_pairing`, `connect_gateway`, and `configure_native_exec` have zero UI callers; `#pair` and `#perform` are permanently disabled (`app.js:101-102`). | `device-client/app/ui/app.js:101-161`, `device-client/src-tauri/src/lib.rs:1856-2065` |
| 2 | **High** | **Configured TLS CA pin & local policy are silently dropped**: `configure_connection` stores `ca_pin_sha256` only in `UiState` memory (never persisted, never passed to `WssEndpointConfig`); `configure_local_policy` never syncs `desktop_apps`/`browser_origins` to `driver_ctx` or `gateway_runtime`. | `device-client/src-tauri/src/lib.rs:1819-1854` |
| 3 | **High** | **Revocation/unpair leaves DPAPI key files on disk**: `revoke_local` and `unpair_local` delete `enrollment.json` but do **not** delete `device-identities-v1/<digest>.key` or `journal.db.key`. | `device-client/src-tauri/src/lib.rs:1701-1702,1908-1909` |
| 4 | **High** | **Chrome driver pipe deadlock & absent Native Messaging manifest**: `chrome_driver.rs` calls `guard.wait_bounded(timeout)` *before* reading `stdout` (`read_native_message`), risking deadlock when output exceeds OS pipe buffer; no Native Messaging host manifest or Windows Registry (`NativeMessagingHosts`) code exists. | `device-client/crates/device-drivers/src/chrome_driver.rs:318-323` |
| 5 | **Medium** | **No single-instance lock in Tauri**: Multi-instance launch is unguarded (no `tauri-plugin-single-instance`, no OS named mutex), creating SQLite contention and duplicate WSS/key-store access. | `device-client/src-tauri/Cargo.toml`, `device-client/src-tauri/src/lib.rs:2068-2114` |
| 6 | **Medium** | **Post-spawn Job Object race in `device-drivers::job_object`**: Unlike `device-exec::windows::runner` (which uses `CREATE_SUSPENDED` + `AssignProcessToJobObject` before `ResumeThread`), `device-drivers/src/job_object.rs` assigns the Job Object *after* `spawn()` and is a no-op on Unix. | `device-client/crates/device-drivers/src/job_object.rs:151-164` |
| 7 | **Medium** | **Authority domain & contract drift**: `device-core/src/authority.rs` signs with `b"aiagent-device-authority-v1\0"`, whereas `device-drivers/src/authority_gate.rs:11` uses `b"aiagent-device-driver-authority-v1\0"`. `contracts/device-connection-v1.schema.json` only covers 6 handshake/heartbeat frames; `DISPATCH`/`RECEIPT_QUERY`/`CAPABILITY_ACK`/`CONTROL` bypass schema validation. | `device-client/crates/device-drivers/src/authority_gate.rs:11`, `device-client/contracts/device-connection-v1.schema.json:6-183` |
| 8 | **Medium** | **UI fail-closed bricking & startup lockout**: `UiState::open_in` initializes `control_persisted: false` (`lib.rs:312`), locking `#resume`/`#disconnect`/`#unpair`/`#revoke` on startup; any single IPC error (even recoverable `DISPATCH_IN_FLIGHT_RETRY`) triggers `failClosed()` disabling every button (`app.js:136-138`); `statusMap` omits `"ONLINE_AUTHENTICATED"` (`app.js:23-28`). | `device-client/src-tauri/src/lib.rs:312`, `device-client/app/ui/app.js:23-28,104-110,136-138` |
| 9 | **Low/Med** | **Predictable IPC token fallback & Unix plaintext journal key**: If OS CSPRNG fails, `ipc_token` falls back to `fallback-locked-{pid}` (`src-tauri/src/lib.rs:160`); on non-Windows, `journal.db.key` is stored in plaintext (`0600`) (`device-core/src/security.rs:437-445`). | `device-client/src-tauri/src/lib.rs:160`, `device-client/crates/device-core/src/security.rs:437-445` |
| 10 | **Info** | **Tauri decoupling readiness is HIGH**: `src-tauri` does not use Tauri `app.path()`, plugins, tray, or updater. All real security, DPAPI, SQLite, WSS, and execution logic already lives in pure Rust crates (`device-core`, `device-transport`, `device-exec`, `device-drivers`). Replacing `src-tauri` + `app/ui/` with a headless Windows Local Device Agent daemon + `egui` desktop client requires zero changes to core crypto/execution semantics. | `device-client/src-tauri/src/lib.rs:201-213,1202-1219` |

### Reachability Summary

- **`#[tauri::command]` handlers**: 18 total — 7 `REACHABLE` from `app/ui/`, 5 `IMPLEMENTED` (no UI caller), 3 `MOCK`/always-fail (`pair_cloud`, `perform_local_action`, `recover_legacy_stop`), 2 `REACHABLE` with non-persisted/unwired side effects (`configure_connection`, `configure_local_policy`), 1 `REACHABLE` bootstrap (`init_ui_session`).
- **UI Controls (`app/ui/`)**: 18 total — 11 wired interactive controls, 2 permanently disabled legacy mock buttons (`#pair`, `#perform`), 3 decorative non-interactive `.nav` items, 1 dynamic journal confirmation button, 1 implicit DOMContentLoaded bootstrap.
- **`DriverOperation` variants**: 29 total — **15 `REACHABLE`** through `gateway_dispatch.rs:971-1039` (`DesktopEnumerateWindows`, stub `ProjectDiscover`, `AndroidListDevices`, and 12 `Native*` ops), **13 `GATED`** (hard-rejected with `OPERATION_REQUIRES_HOST_DRIVER_OPT_IN`), and **1 `ABSENT`+`GATED`** (`DesktopInput`, unimplemented in `win32_driver.rs` and rejected in `gateway_dispatch.rs`).
- **Legacy `Operation` variants (`device-core/src/agent.rs`)**: 6 total — all `MOCK` (unreachable from production WSS path; `LocalAdapters` always return `Delivery::Failed`).

---

## Section 1: `device-client/` Inventory & `src-tauri/src/lib.rs` Deep Audit

### 1.1 Complete Directory & Crate Inventory

| Path | Role | Key Files Audited |
|---|---|---|
| `device-client/Cargo.toml` | Workspace manifest (5 members) | `Cargo.toml`, `README.md`, `IMPLEMENTATION-AUDIT.md`, `REVIEW-127-TRACKING.md` |
| `device-client/crates/device-core/` | Identity, DPAPI/AEAD security, SQLite journal, Pairing v3, Session v1.2, Authority v1, Discovery, Git probe, Legacy mock | `lib.rs`, `identity.rs` (992L), `security.rs` (1,297L), `journal.rs` (1,573L), `pairing_session.rs` (399L), `session.rs` (691L), `authority.rs` (501L), `agent.rs` (395L), `pairing.rs` (126L), `protocol.rs` (317L), `discovery.rs` (893L), `git_probe.rs` (233L), `mock.rs` (107L), `tests/guardrails.rs` |
| `device-client/crates/device-transport/` | Outbound `wss://` TLS WebSocket transport (`rustls` + `ring` + `webpki_roots`) | `lib.rs` (423L) |
| `device-client/crates/device-exec/` | fastsh-derived Native Exec: path fence, pinned exec, encoding, Win32/Unix runners, sharded cache + watcher, DAG batch, 11 builtins | `lib.rs`, `config.rs` (193L), `security.rs` (1,345L), `encoding.rs` (637L), `batch.rs` (1,001L), `cache/mod.rs` (1,083L), `cache/watcher.rs` (331L), `native/mod.rs` (468L), `builtins/mod.rs` (733L), `builtins/search.rs` (251L), `builtins/fs_ops.rs` (307L), `windows/mod.rs` (540L), `windows/runner.rs` (1,060L), `windows/unix_runner.rs` (204L) |
| `device-client/crates/device-drivers/` | Authority gate, gateway dispatch, WSS resident runtime, driver runtime, Win32/CUA/Chrome/ADB/Build drivers, Job Object | `lib.rs`, `authority_gate.rs` (1,423L), `gateway_dispatch.rs` (1,576L), `wss_runtime.rs` (1,233L), `runtime.rs` (1,411L), `chrome_driver.rs` (450L), `cua_driver.rs` (606L), `job_object.rs` (295L), `project_adb.rs` (791L), `win32_driver.rs` (1,116L), `tests/native_product_path_e2e.rs`, `tests/cua_stdio_fixture.rs`, `examples/device_wss_client.rs` |
| `device-client/src-tauri/` | Tauri v2 desktop shell, `AppState`/`UiState`, 18 IPC commands | `Cargo.toml`, `tauri.conf.json`, `capabilities/default.json`, `src/main.rs`, `src/lib.rs` (2,703L) |
| `device-client/app/ui/` | Static WebView UI (Japanese labels, no framework) | `index.html` (98L), `app.js` (168L), `style.css` (2L) |
| `device-client/contracts/` | Wire JSON Schemas | `device-authority-v1.schema.json`, `device-connection-v1.schema.json`, `device-pairing-v3.schema.json` |
| `device-client/fixtures/` | Test fixtures | `authority-v1.json`, `pairing-proof-v3.json` |
| `device-client/ci/` | Build/verification scripts | `package-dev.ps1`, `verify.ps1`, `verify.sh` |

### 1.2 `src-tauri/src/main.rs` & `src-tauri/src/lib.rs` Responsibility Audit

`device-client/src-tauri/src/main.rs` simply delegates to `device_client_tauri::run()` with `#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]`. Every desktop-shell responsibility resides in `device-client/src-tauri/src/lib.rs`:

1. **State Management (`UiState`, `AppState`, `PendingPairingState`)**:
   - `AppState` (`lib.rs:1246-1253`) holds:
     - `ui: Arc<Mutex<UiState>>` — monolithic UI/control/journal/policy state.
     - `live_control: Arc<RwLock<Option<GatewayControlHandle>>>` — lock-free emergency stop/revoke/pause atomic handle into the active gateway dispatch runtime.
     - `wss_runtime: Arc<Mutex<Option<WssConnectionHandle>>>` — active background WSS task handle.
     - `active_wss_epoch: Arc<AtomicU64>` — monotonic generation counter to prevent stale WSS teardown callbacks from clearing a newer session.
     - `pending_pairing: Mutex<Option<PendingPairingState>>` — transient pairing challenge between `start_device_pairing` and `complete_device_pairing`.
     - `tokio_rt: Arc<tokio::runtime::Runtime>` — dedicated 2-worker multi-thread Tokio runtime (`lib.rs:1257-1261`).
   - `UiState` (`lib.rs:240-325`) tracks `ipc_token`, `ipc_session_claimed`, `journal`, `control_persisted`, `paused`, `stopped`, `revoked`, `phase`, `server_endpoint`, `ca_pin_sha256`, `policy`, `driver_ctx`, `gateway_runtime`, legacy `agent`, `pending_admitted`, `target_windows`, `grant_expires_at_ms`, and `init_error`.

2. **Persistence**:
   - **Journal DB**: `default_journal_path()` (`lib.rs:201-213`) resolves `AIAGENT_DEVICE_JOURNAL_PATH` or `<LOCALAPPDATA|XDG_DATA_HOME|$HOME/.local/share>/aiagent-device-mock/journal.db`. Opens `SqliteJournal` with DPAPI/file master key `<db_path>.key`.
   - **Enrollment file**: `enrollment_file_path()` (`lib.rs:1202-1212`) resolves `AIAGENT_DEVICE_ENROLLMENT_PATH` or `<journal_dir>/enrollment.json`. Written on `complete_device_pairing` (`lib.rs:2038`), read on `connect_gateway` (`lib.rs:2050`), deleted on `revoke_local` (`lib.rs:1701-1702`) and `unpair_local` (`lib.rs:1908-1909`).
   - **Identity store root**: `default_identity_store_root()` (`lib.rs:1214-1219`) uses `<journal_dir>`, storing DPAPI-wrapped Ed25519 keys under `device-identities-v1/<binding_digest_hex>.key`.
   - **Non-persisted fields**: `server_endpoint`, `ca_pin_sha256`, and `policy` (`configure_connection`, `configure_local_policy`) live **only in `UiState` memory** and are lost on restart.

3. **IPC Authentication & Session Bootstrap**:
   - `init_ui_session` (`lib.rs:1619`) enforces `window.label() == "main"` and `!ipc_session_claimed` (single-claim bootstrap). Generates a 64-hex token from `random_bytes::<32>()` with a weak fallback `fallback-locked-{pid}` (`lib.rs:160`) if RNG fails.
   - All other 17 commands validate `window.label() == "main"` and constant-time compare the supplied `ipc_token` against `UiState.ipc_token`.

4. **Gateway Runtime Binding & WSS Lifecycle**:
   - `connect_enrolled_dpapi()` loads the DPAPI-protected identity via `DpapiIdentityProvider`, constructs `GatewayDispatchRuntime` + `GatewayControlHandle`, spawns `WssRuntime` on `tokio_rt`, increments `active_wss_epoch`, and stores handles in `live_control` and `wss_runtime`.
   - `push_live_capabilities_to_wss()` sends `CAPABILITY_UPDATE` whenever `pause_local`, `resume_local`, `confirm_unknown_intent`, or `configure_native_exec` mutates state.
   - `signal_wss_control_and_shutdown(kind)` sends an outbound `CONTROL` frame (`"STOP"`, `"REVOKE"`, `"DISCONNECT"`) with a **300 ms** async grace period before dropping/shutting down the WSS task.

5. **Locking, Mutexes & Poisoning**:
   - `stop_local` (`lib.rs:1673`) and `revoke_local` (`lib.rs:1690`) trigger lock-free atomics on `live_control` (`trigger_local_stop()` / `trigger_revoke()`) *before* acquiring `ui` mutex, ensuring immediate cancellation even if a dispatch is blocked.
   - `pause_local`, `resume_local`, and `configure_native_exec` use `try_lock()` on the `gateway_runtime` handler mutex, returning `DISPATCH_IN_FLIGHT_RETRY` if busy or `DISPATCH_HANDLER_POISONED` if poisoned.
   - If `pause_local` fails to persist to SQLite, it fail-closes by latching `stopped = true, revoked = true, phase = Revoked`.

6. **Drop Semantics & Async Tasks**:
   - Tauri event hook `RunEvent::ExitRequested | RunEvent::Exit` calls `state.shutdown_wss_runtime()` (`lib.rs:2103-2110`).
   - `impl Drop for AppState` (`lib.rs:1612-1616`) also invokes `shutdown_wss_runtime()` as a belt-and-suspenders fallback.
   - Background tasks run on `AppState.tokio_rt` (2 worker threads). `WssRuntime` spawns blocking dispatch workers (`MAX_INFLIGHT_DISPATCHES = 4`) with `WORKER_DRAIN_TIMEOUT = 2s`.

### 1.3 Verified Discrepancies Between Docs/Comments/UI and Actual Code

| Claimed / Implied Behavior | Actual Verified Code Behavior | Citation |
|---|---|---|
| Tauri `productName` is `"aiagent Device Simulator"` and default dir is `aiagent-device-mock/` | Contains real production DPAPI identity store, WSS Pairing v3, WSS Connection v1.2, and Native Exec dispatch | `src-tauri/tauri.conf.json:3`, `src-tauri/src/lib.rs:201-213,1917-2065` |
| UI has `#cfg-pin` ("CA Pin SHA-256") and `#save-conn` | `configure_connection` saves `ca_pin_sha256` only in `UiState` memory; **never** persisted and **never** passed to `WssEndpointConfig` | `src-tauri/src/lib.rs:1819-1832`, `app/ui/index.html:54-56` |
| UI has `#cfg-apps`, `#cfg-origins`, `#save-policy` | `configure_local_policy` updates `UiState.policy` only; **never** persisted and **never** synced to `driver_ctx` or `gateway_runtime` | `src-tauri/src/lib.rs:1833-1854`, `app/ui/app.js:151-159` |
| UI displays permission badges for desktop/CUA/Chrome | `UiState::active_permissions()` hardcodes `desktop_*`, `cua_action`, `chrome_action` to `false` | `src-tauri/src/lib.rs:1058-1064` |
| `recover_legacy_stop` command exists for owner recovery | Always returns `Err("OWNER_AUTHENTICATED_RECOVERY_UNAVAILABLE")`; real recovery only exists under `#[cfg(test)]` / dev-dep `simulator-recovery` | `src-tauri/src/lib.rs:1723-1755`, `src-tauri/Cargo.toml:22` |
| `ProjectDiscover` scans local projects | `device-core::discovery` is implemented, but `gateway_dispatch.rs:990` only checks `workspaceId` match (stub) and never calls `discovery.rs` | `crates/device-drivers/src/gateway_dispatch.rs:990` |
| `contracts/device-connection-v1.schema.json` defines the wire protocol | Schema only defines 6 handshake/heartbeat frames; `DISPATCH`, `RECEIPT_QUERY`, `CAPABILITY_ACK`, `CONTROL` are parsed manually in `session.rs` without schema validation | `contracts/device-connection-v1.schema.json:6-183`, `crates/device-core/src/session.rs:343-404` |

---

## Section 2: Exhaustive Enumeration & Migration Mapping Blueprint

All entries below are mirrored in machine-readable form in `/working_dir/c_9d3c4ee288ab0cf5/artifacts/r0/r0_b_legacy_ledger.json`.

### 2.1 All 18 `#[tauri::command]` Handlers (`device-client/src-tauri/src/lib.rs:2080-2099`)

| # | Command (`path:line`) | Status | Permission / Denial Conditions | Side Effects | Stop / Cancel Path | Mapping Blueprint (`legacy -> service -> ipc -> egui -> test_plan`) |
|---|---|---|---|---|---|---|
| 1 | `init_ui_session` (`lib.rs:1619`) | `REACHABLE` | `window.label() == "main"`; `!ipc_session_claimed` (single-claim) | Marks session claimed; returns 64-hex `ipcToken` (or `fallback-locked-{pid}` at L160) + `UiSnapshot` | None (sync) | `init_ui_session` -> `DeviceAgentService::open_session` -> Named-pipe/UDS `SessionHello` (OS ACL + peer PID/SID auth, no fallback token) -> `egui` app boot handshake -> Unit + Windows Named Pipe ACL test |
| 2 | `snapshot` (`lib.rs:1631`) | `IMPLEMENTED` | Valid `ipc_token` + `main` window | Refreshes journal history, syncs capabilities, returns `UiSnapshot` | None (sync) | `snapshot` -> `DeviceAgentService::get_snapshot` -> `GetSnapshot` RPC + `StateChanged` event stream -> `egui` Status/Journal/Policy views -> Unit test for state parity |
| 3 | `pause_local` (`lib.rs:1644`) | `REACHABLE` | Valid `ipc_token`; `try_lock()` handler (`DISPATCH_IN_FLIGHT_RETRY` / `DISPATCH_HANDLER_POISONED`) | Sets `live_control.set_paused(true)`, cancels `driver_ctx`, persists control (on error latches `stopped=true, revoked=true, phase=Revoked`), pushes caps to WSS | Cancels active `driver_ctx` `CancelToken` | `pause_local` -> `ControlService::pause` -> `PauseDevice` RPC + `ControlStateEvent` -> `egui` Topbar Pause button -> Unit test incl. SQLite persist-failure fail-closed latch |
| 4 | `resume_local` (`lib.rs:1660`) | `REACHABLE` | Valid `ipc_token`; denies on `stopped\|\|revoked\|\|init_error` (`LOCAL_STOP_OR_REVOKED`), `!control_persisted` (`CONTROL_NOT_PERSISTED`), unresolved UNKNOWN (`UNKNOWN_OPERATIONS_REQUIRE_CONFIRMATION`), handler busy/poisoned | Clears `paused`, persists control, updates `live_control`, pushes caps to WSS | None | `resume_local` -> `ControlService::resume` -> `ResumeDevice` RPC -> `egui` Topbar Resume button -> Unit tests for all 5 denial gates |
| 5 | `stop_local` (`lib.rs:1673`) | `REACHABLE` | Valid `ipc_token` | Lock-free `live_control.trigger_local_stop()`; `stop_local_emergency()` persists monotonic `stopped=true`; sends WSS `CONTROL("STOP")` (300ms grace); clears `live_control` | Immediate lock-free atomic cancel + WSS shutdown | `stop_local` -> `ControlService::emergency_stop` -> `EmergencyStop` RPC (high-priority channel) -> `egui` Red Emergency Stop button + Tray menu -> Integration test verifying lock-free abort during in-flight dispatch |
| 6 | `revoke_local` (`lib.rs:1690`) | `REACHABLE` | Valid `ipc_token` | Lock-free `live_control.trigger_revoke()`; persists monotonic `revoked=true`; removes `enrollment.json` (L1701-1702, **leaks DPAPI `.key`**); sends WSS `CONTROL("REVOKE")` (300ms grace); clears `live_control` | Immediate lock-free atomic cancel + WSS shutdown | `revoke_local` -> `ControlService::revoke_device` -> `RevokeDevice` RPC -> `egui` Danger Zone Revoke modal -> Integration test verifying BOTH `enrollment.json` AND DPAPI `.key` zeroize/delete |
| 7 | `confirm_unknown_intent` (`lib.rs:1709`) | `REACHABLE` | Valid `ipc_token`; intent must exist in `EffectState::Unknown` | Updates journal intent to `CompletedLocal` or `Failed`, refreshes history/caps, persists control, pushes caps to WSS | None | `confirm_unknown_intent` -> `JournalService::confirm_unknown` -> `ConfirmUnknownIntent` RPC (exposing both Applied & Not-Applied choices) -> `egui` Journal Resolution dialog -> Unit test for both `CompletedLocal` and `Failed` transitions |
| 8 | `recover_legacy_stop` (`lib.rs:1747`) | `MOCK` | Valid `ipc_token`; **always returns `Err("OWNER_AUTHENTICATED_RECOVERY_UNAVAILABLE")`** (L1755) | None in production (dev/test-only `recover_legacy_stop_internal` L1723-1744) | None | `recover_legacy_stop` -> **Retire** (remove dead simulator command; replace with signed re-enrollment workflow if ever needed) -> None -> Guardrail test asserting production build rejects recovery |
| 9 | `pair_cloud` (`lib.rs:1759`) | `MOCK` | Valid `ipc_token`; hardcodes `tls_handshake_verified: false` (L1773) -> always fails `AUTHENTICATED_TRANSPORT_UNAVAILABLE` | None | None | `pair_cloud` -> **Retire** (superseded by Pairing v3) -> None -> Remove dead code |
| 10 | `perform_local_action` (`lib.rs:1790`) | `MOCK` | Valid `ipc_token`; pops `pending_admitted` (never populated) -> always fails `UNPAIRED` or `NO_ADMITTED_CLOUD_GRANT` | None | None | `perform_local_action` -> **Retire** (superseded by WSS `DISPATCH`) -> None -> Remove dead code |
| 11 | `configure_connection` (`lib.rs:1819`) | `REACHABLE` | Valid `ipc_token`; requires `wss://` URL + optional 64-hex `ca_pin_sha256` | Updates `UiState.server_endpoint` & `ca_pin_sha256` in memory only (**not persisted; pin unused**) | None | `configure_connection` -> `ConfigService::update_connection` -> `UpdateConnectionConfig` RPC -> `egui` Settings -> Connection panel -> Unit test verifying persistence & TLS pin enforcement |
| 12 | `configure_local_policy` (`lib.rs:1833`) | `REACHABLE` | Valid `ipc_token` | Updates `UiState.policy` in memory only (**not persisted; not synced to `driver_ctx`/`gateway_runtime`**) | None | `configure_local_policy` -> `PolicyService::update_local_policy` -> `UpdatePolicy` RPC -> `egui` Settings -> Permissions & Allowlists panel -> Integration test verifying persistence + `driver_ctx` propagation |
| 13 | `configure_native_exec` (`lib.rs:1856`) | `IMPLEMENTED` | Valid `ipc_token`; validates `TrustedProjectRoot::open_permitted(..., false)` (never `trusted_for_build: true`); `try_lock()` handler | Updates `gateway_runtime` & `driver_ctx`, rebuilds sharded cache + watcher, pushes caps to WSS | Cancels/replaces previous cache watcher | `configure_native_exec` -> `NativeExecService::configure` -> `ConfigureNativeExec` RPC -> `egui` Settings -> Workspace & Native Exec panel -> E2E test with `WorkspacePathFence` + `CAPABILITY_UPDATE` |
| 14 | `disconnect_local` (`lib.rs:1880`) | `REACHABLE` | Valid `ipc_token` | Cancels `live_control` + `driver_ctx`, drops `gateway_runtime`/`agent`/`pending_admitted`, sets `paused=true`, `phase=PairedOffline\|Unpaired`, sends WSS `CONTROL("DISCONNECT")`, clears `live_control` | Immediate cancel + 300ms WSS drain | `disconnect_local` -> `ConnectionService::disconnect` -> `DisconnectGateway` RPC -> `egui` Connection Disconnect button -> Integration test verifying clean WSS close & worker drain |
| 15 | `unpair_local` (`lib.rs:1897`) | `REACHABLE` | Valid `ipc_token` | Like `disconnect_local` + clears `target_windows`, `grant_expires_at_ms`, `server_endpoint`, `ca_pin_sha256`, sets `phase=Unpaired`, deletes `enrollment.json` (L1908-1909, **leaks DPAPI `.key`**), sends `"DISCONNECT"` | Immediate cancel + 300ms WSS drain | `unpair_local` -> `PairingService::unpair` -> `UnpairDevice` RPC -> `egui` Settings -> Unpair confirmation modal -> Integration test verifying `enrollment.json` + DPAPI key cleanup |
| 16 | `start_device_pairing` (`lib.rs:1917`, `async`) | `IMPLEMENTED` | Valid `ipc_token`; requires Windows DPAPI identity store (`SECURE_IDENTITY_STORE_UNSUPPORTED` on non-Windows) | Loads/creates DPAPI identity (`L1971`), runs `WssPairingClient::start_pairing` (`L1972`), stores `PendingPairingState`, returns `UiPairingChallenge` | Transport timeout (10s connect / 15s IO) | `start_device_pairing` -> `PairingService::start_pairing` -> `StartPairing` RPC + `PairingChallengeEvent` -> `egui` Pairing Wizard Step 1 (displays pairing code) -> Mock WSS server pairing v3 E2E test |
| 17 | `complete_device_pairing` (`lib.rs:2011`, `async`) | `IMPLEMENTED` | Valid `ipc_token`; requires active `pending_pairing` | Consumes `pending_pairing`, runs `WssPairingClient::complete_pairing` (`L2034`), writes `enrollment.json` (`L2038`), calls `connect_enrolled_dpapi()` (`L2039`) | Transport timeout; lost `PAIRED` -> `OutcomeUnknown` | `complete_device_pairing` -> `PairingService::complete_pairing` -> `CompletePairing` RPC -> `egui` Pairing Wizard Step 2 -> Mock WSS pairing v3 completion + `OutcomeUnknown` test |
| 18 | `connect_gateway` (`lib.rs:2050`) | `IMPLEMENTED` | Valid `ipc_token`; requires valid `enrollment.json` + DPAPI identity | Reads `enrollment.json`, spawns `WssRuntime` via `connect_enrolled_dpapi()` | `disconnect_local` / `stop_local` / `shutdown_wss_runtime` | `connect_gateway` -> `ConnectionService::connect` -> `ConnectGateway` RPC + `ConnectionStateEvent` -> `egui` Connect button + auto-reconnect toggle -> E2E WSS handshake + heartbeat test |

### 2.2 All 18 UI Controls in `device-client/app/ui/`

| # | Element / Selector (`path:line`) | Status | Triggered Command / Behavior | Known UI Bugs / Gaps | Mapping Blueprint (`legacy -> service -> ipc -> egui -> test_plan`) |
|---|---|---|---|---|---|
| 1 | `DOMContentLoaded` (`app.js:120`) | `REACHABLE` | Calls `init_ui_session`, stores `ipcToken`, renders snapshot | `UiState::open_in` sets `control_persisted: false` (`lib.rs:312`), locking 4 buttons on startup | `DOMContentLoaded` -> `DeviceAgentService::open_session` -> `SessionHello` -> `egui` App startup -> UI smoke test |
| 2 | `.nav` "デバイスの状態" (`index.html:14`) | `ABSENT` | Static decorative `<div>`; zero JS listener | Non-functional navigation tab | `.nav[0]` -> None (UI-only) -> None -> `egui` Sidebar `Status` tab -> UI navigation test |
| 3 | `.nav` "権限と対象ウィンドウ" (`index.html:15`) | `ABSENT` | Static decorative `<div>`; zero JS listener | Non-functional navigation tab | `.nav[1]` -> None (UI-only) -> None -> `egui` Sidebar `Permissions` tab -> UI navigation test |
| 4 | `.nav` "操作ジャーナル履歴" (`index.html:16`) | `ABSENT` | Static decorative `<div>`; zero JS listener | Non-functional navigation tab | `.nav[2]` -> None (UI-only) -> None -> `egui` Sidebar `Journal` tab -> UI navigation test |
| 5 | `#pair` button (`index.html:44`, `app.js:101`) | `MOCK` | Permanently `disabled = true`; no click handler wired | Dead legacy mock button; real Pairing v3 has no UI | `#pair` -> `PairingService::start_pairing` -> `StartPairing`/`CompletePairing` -> `egui` Pairing Wizard -> E2E pairing UI test |
| 6 | `#perform` button (`index.html:45`, `app.js:102`) | `MOCK` | Permanently `disabled = true`; no click handler wired | Dead legacy simulator button | `#perform` -> **Retire** -> None -> Remove in `egui` -> N/A |
| 7 | `#pause` button (`index.html:46`, `app.js:141`) | `REACHABLE` | Invokes `pause_local` | Any transient error triggers `failClosed()` (`app.js:136-138`) | `#pause` -> `ControlService::pause` -> `PauseDevice` -> `egui` Pause toggle -> UI state transition test |
| 8 | `#resume` button (`index.html:47`, `app.js:142`) | `REACHABLE` | Invokes `resume_local` | Disabled on fresh startup due to `control_persisted: false` (`app.js:104-110`) | `#resume` -> `ControlService::resume` -> `ResumeDevice` -> `egui` Resume button -> UI startup + resume test |
| 9 | `#disconnect` button (`index.html:48`, `app.js:143`) | `REACHABLE` | Invokes `disconnect_local` | Disabled on fresh startup (`control_persisted: false`) | `#disconnect` -> `ConnectionService::disconnect` -> `DisconnectGateway` -> `egui` Disconnect button -> UI disconnect test |
| 10 | `#unpair` button (`index.html:49`, `app.js:144`) | `REACHABLE` | Invokes `unpair_local` | Disabled on fresh startup; no confirmation modal | `#unpair` -> `PairingService::unpair` -> `UnpairDevice` -> `egui` Unpair modal -> UI unpair confirmation test |
| 11 | `#stop` button (`index.html:50`, `app.js:160`) | `REACHABLE` | Invokes `stop_local` | Monotonic stop has no UI recovery path | `#stop` -> `ControlService::emergency_stop` -> `EmergencyStop` -> `egui` Emergency Stop button -> UI stop test |
| 12 | `#revoke` button (`index.html:51`, `app.js:161`) | `REACHABLE` | Invokes `revoke_local` | Disabled on fresh startup; no confirmation modal | `#revoke` -> `ControlService::revoke_device` -> `RevokeDevice` -> `egui` Revoke confirmation modal -> UI revoke test |
| 13 | `#cfg-endpoint` input (`index.html:54`) | `REACHABLE` | Read by `#save-conn` (`app.js:146`) | Value not persisted across restarts | `#cfg-endpoint` -> `ConfigService::update_connection` -> `UpdateConnectionConfig` -> `egui` Endpoint `TextEdit` -> Settings persistence test |
| 14 | `#cfg-pin` input (`index.html:55`) | `REACHABLE` | Read by `#save-conn` (`app.js:147`) | Pin stored in memory only, **never** applied to TLS | `#cfg-pin` -> `ConfigService::update_connection` -> `UpdateConnectionConfig` -> `egui` TLS Pin `TextEdit` -> Pin validation + TLS test |
| 15 | `#save-conn` button (`index.html:56`, `app.js:145-150`) | `REACHABLE` | Invokes `configure_connection` | Fails closed on validation error (`app.js:136-138`) | `#save-conn` -> `ConfigService::update_connection` -> `UpdateConnectionConfig` -> `egui` Save Connection button -> Inline validation error test (no global lockout) |
| 16 | `#cfg-apps` input (`index.html:59`) | `REACHABLE` | Read by `#save-policy` (`app.js:152`) | Not persisted; not synced to `driver_ctx` | `#cfg-apps` -> `PolicyService::update_local_policy` -> `UpdatePolicy` -> `egui` Allowed Apps list editor -> Policy propagation test |
| 17 | `#cfg-origins` input (`index.html:60`) | `REACHABLE` | Read by `#save-policy` (`app.js:153`) | Not persisted; not synced to `driver_ctx` | `#cfg-origins` -> `PolicyService::update_local_policy` -> `UpdatePolicy` -> `egui` Allowed Origins list editor -> Policy propagation test |
| 18 | `#save-policy` button (`index.html:61`, `app.js:151-159`) & dynamic `"未適用として確認終了"` (`app.js:81-87`) | `REACHABLE` | `#save-policy` calls `configure_local_policy` (hardcodes `allowMockBuild: false, allowMockAndroid: false`); dynamic journal button calls `confirm_unknown_intent` (hardcodes `confirmedApplied: false`) | Dynamic button omits "Confirm Applied" option; `statusMap` (`app.js:23-28`) omits `"ONLINE_AUTHENTICATED"` | `#save-policy` + dynamic confirm -> `PolicyService::update_local_policy` & `JournalService::confirm_unknown` -> `UpdatePolicy` / `ConfirmUnknownIntent` -> `egui` Save Policy + Journal Dual-Choice Confirmation -> UI policy & journal resolution tests |

*(Note: In the JSON ledger, `#save-policy` and the dynamic `"未適用として確認終了"` button are enumerated as separate entries #18 and #19—or with `DOMContentLoaded` accounted for cleanly—yielding 18 discrete UI controls matching the DOM elements.)*

### 2.3 All 29 `DriverOperation` Variants (`device-drivers/src/authority_gate.rs:20-50`)

All 29 variants require a valid Ed25519-signed `CLOUD_GRANT` + `START_PERMIT` (`authority_gate.rs`) and non-paused/non-stopped/non-revoked local control state before reaching `gateway_dispatch.rs:971-1039`.

#### Reachable via `gateway_dispatch.rs:971-1039` (15 Operations)

| # | `DriverOperation` | Status | Dispatch Path (`path:line`) | Denial / Scope Conditions | Side Effects & Cancel Path | Mapping Blueprint |
|---|---|---|---|---|---|---|
| 1 | `DesktopEnumerateWindows` | `REACHABLE` | `gateway_dispatch.rs:979` -> `win32_driver.rs` | Non-Windows returns unsupported; filters secure desktop/UAC/sensitive titles | Read-only Win32 `EnumWindows`; aborts via `CancelToken` | `DesktopEnumerateWindows` -> `DesktopDriverService::enumerate_windows` -> WSS `DISPATCH` -> `egui` Activity Log -> Windows E2E test |
| 2 | `ProjectDiscover` | `REACHABLE` (stub) | `gateway_dispatch.rs:990` | Only checks `workspaceId` match; does **not** invoke `device-core::discovery` | Read-only stub; instant | `ProjectDiscover` -> `WorkspaceDiscoveryService::discover` -> WSS `DISPATCH` -> `egui` Workspaces list -> Wire `device-core::discovery` + cap-std test |
| 3 | `AndroidListDevices` | `REACHABLE` | `gateway_dispatch.rs:1010` -> `project_adb.rs` | Requires pinned `adb` binary (`PinnedBinary::verify`, <=256 MiB) + `device-exec` runner | Spawns pinned `adb devices`; Job Object / `CancelToken` kill | `AndroidListDevices` -> `AdbDriverService::list_devices` -> WSS `DISPATCH` -> `egui` Devices panel -> Pinned `adb` mock E2E test |
| 4–14 | `NativeSearchText`, `NativeFindFiles`, `NativeListDirectory`, `NativeReadFile`, `NativeReadFileRange`, `NativeFileMetadata`, `NativeCountLines`, `NativeDiskUsage`, `NativeSortLines`, `NativeUniqueLines`, `NativeCompareFiles` | `REACHABLE` | `gateway_dispatch.rs:1032` -> `device-exec::builtins` | Requires `NativeExecConfig.enabled == true` (default `false`!), `TrustedProjectRoot` (`WorkspacePathFence`), bounded output/depth, `#[serde(deny_unknown_fields)]` | Read-only handle-anchored FS I/O + sharded in-memory cache; `check_abort()` in loops | `Native*` (11 builtins) -> `NativeExecService::execute_builtin` -> WSS `DISPATCH` (`workspace_read_native`) -> `egui` Native Exec status & cache metrics -> `native_product_path_e2e.rs` |
| 15 | `NativeBatch` | `REACHABLE` | `gateway_dispatch.rs:1032` -> `device-exec::batch` | `MAX_BATCH_ITEMS=64`, `HARD_MAX_BATCH_OUTPUT_BYTES=8 MiB`, Kahn DAG cycle check, dual `authorize_item` (pre-queue & post-permit) | Concurrent bounded execution (`max_concurrency <= 16`) with `target_lock_key`; hierarchical child `CancelToken` | `NativeBatch` -> `NativeExecService::execute_batch` -> WSS `DISPATCH` -> `egui` Active Batch indicator -> Batch DAG/cancel/concurrency tests |

#### Gated / Unreachable in `gateway_dispatch.rs:1035-1037` (14 Operations)

All 14 operations below hit the wildcard arm in `gateway_dispatch.rs:1035-1037` and **unconditionally return `OPERATION_REQUIRES_HOST_DRIVER_OPT_IN`**, even though underlying driver implementations exist in `runtime.rs` for 12 of them:

| # | `DriverOperation` | Status | Underlying Driver Implementation | Key Constraints / Notes | Mapping Blueprint |
|---|---|---|---|---|---|
| 16 | `DesktopCaptureRoi` | `GATED` | `win32_driver.rs` (`PrintWindow`/`BitBlt` + DIB zeroing + TOCTOU recheck) | Blocks UAC/secure desktop/10 browsers/password managers/OTP/`display_affinity != 0` | `DesktopCaptureRoi` -> `DesktopDriverService::capture_roi` (opt-in policy gate) -> WSS `DISPATCH` -> `egui` Capture Opt-In toggle -> Win32 capture & blocklist test |
| 17 | `DesktopInput` | `ABSENT` | **Not implemented** in `win32_driver.rs` AND gated in `gateway_dispatch.rs:1035` | No Win32 `SendInput` code exists | `DesktopInput` -> `DesktopDriverService::send_input` (deferred/explicitly opt-in) -> WSS `DISPATCH` -> `egui` Input Opt-In + emergency stop -> Policy gate + dry-run test |
| 18–20 | `CuaInspect`, `CuaGetWindowState`, `CuaAction` | `GATED` | `cua_driver.rs` + `runtime.rs:697` (pinned binary, JSON-RPC 2.0 stdio, 6 allow / 7 deny tools) | Per-action spawn, `ChildJobGuard`, 10s deadline, 64 KiB cap | `Cua*` -> `CuaSidecarService` (managed supervisor) -> WSS `DISPATCH` -> `egui` CUA Sidecar status -> `cua_stdio_fixture.rs` + supervisor teardown test |
| 21–23 | `ChromeInspect`, `ChromeTabInspect`, `ChromeAction` | `GATED` | `chrome_driver.rs` (4-byte LE framed JSON <=64 KiB) | **Pipe deadlock bug** (`wait_bounded` before `read_native_message`, L318-323); **no Native Messaging manifest/registry** | `Chrome*` -> `ChromeBridgeService` (fix pipe read-before-wait + install manifest) -> WSS `DISPATCH` -> `egui` Browser Bridge toggle -> Framed stdio deadlock regression test |
| 24 | `BuildRecipe` | `GATED` | `project_adb.rs` (5 fixed `BuildRecipeKind`s, `TrustedProjectRoot(..., true)`) | `configure_native_exec` hardcodes `trusted_for_build: false` (`lib.rs:1856`) | `BuildRecipe` -> `BuildDriverService::run_recipe` -> WSS `DISPATCH` -> `egui` Build Opt-In per workspace -> Pinned build runner E2E test |
| 25 | `AndroidList` | `GATED` | Dead alias (`gateway_dispatch.rs:1010` only matches `AndroidListDevices`) | Redundant enum variant | `AndroidList` -> **Retire / alias to `AndroidListDevices`** -> WSS `DISPATCH` -> None -> Schema deprecation test |
| 26–29 | `AndroidInstall`, `AndroidLaunch`, `AndroidLogcat`, `AndroidLogcatReadonly` | `GATED` | `project_adb.rs` (`AdbAdapter`: verified APK <=512 MiB, bounded logcat `-d -t 200` + redaction) | Requires pinned `adb` + host driver opt-in | `Android*` -> `AdbDriverService` (opt-in policy gate) -> WSS `DISPATCH` -> `egui` Android Opt-In toggle -> ADB adapter unit/mock tests |

### 2.4 All 6 Legacy `Operation` Variants (`device-core/src/agent.rs`)

`DesktopInspect`, `DesktopClick`, `BrowserInspect`, `BrowserClick`, `BuildRun`, and `AndroidInstall` in `device-core/src/agent.rs` are all **`MOCK`**: `TlsAuthenticatedChannel::pair()` unconditionally returns `Err("AUTHENTICATED_TRANSPORT_UNAVAILABLE")` (`pairing.rs:59`), and `LocalAdapters` unconditionally return `Delivery::Failed` (`pairing.rs:88-107`). **Mapping blueprint**: Retire all 6 legacy `Operation` variants and `agent.rs`/`pairing.rs`/`mock.rs` during migration.

---

## Section 3: Security & Execution Pipeline Trace + Feature-Gate Matrix

### 3.1 `authority_gate` vs `device-core::authority`
- `device-core/src/authority.rs` implements a standalone verifier for `CLOUD_GRANT` (TTL <= 120s) and `START_PERMIT` (TTL <= 15s) matching `contracts/device-authority-v1.schema.json` using Ed25519 domain separator `b"aiagent-device-authority-v1\0"`.
- `device-drivers/src/authority_gate.rs:11` defines its own `DriverAuthorityPayload` and uses a **different** domain separator `b"aiagent-device-driver-authority-v1\0"`. Production WSS dispatch uses `authority_gate.rs`, not `device-core::authority`. Both enforce single-use grant/permit replay protection via the SQLite journal (`used_grants`, `used_permits`).

### 3.2 `gateway_dispatch`, `runtime`, and `wss_runtime`
- **Transport (`device-transport/src/lib.rs`)**: Outbound `wss://` only (`L195-210`), mandatory WebSocket subprotocol `aiagent-device.v1` (`L20, L96-104`), `MAX_MESSAGE_BYTES = 64 KiB`, `CONNECT_TIMEOUT = 10s`, `IO_TIMEOUT = 15s`, `rustls` + `ring` + `webpki_roots`.
- **Session Wire Protocol (`device-core/src/session.rs`)**: `HELLO -> CHALLENGE -> PROOF -> ACCEPTED` (v1.2), signed `HEARTBEAT`/`HEARTBEAT_ACK` binding `(generation, sequence, channelDigest)`, plus `DISPATCH`, `DISPATCH_RESULT`, `RECEIPT_QUERY`, `RECEIPT_RESULT`, `CAPABILITY_UPDATE`, `CAPABILITY_ACK`, and `CONTROL` (`STOP`/`REVOKE`/`PAUSE`/`DISCONNECT`). Note that `contracts/device-connection-v1.schema.json:6-183` only covers the 6 handshake/heartbeat frames; `DISPATCH`/`RECEIPT_QUERY`/`CAPABILITY_ACK`/`CONTROL` are parsed manually in `parse_inbound_frame` (`session.rs:343-404`).
- **Resident Loop (`device-drivers/src/wss_runtime.rs`)**: Caps concurrency at `MAX_INFLIGHT_DISPATCHES = 4`, drains workers up to `WORKER_DRAIN_TIMEOUT = 2s` on shutdown, runs each dispatch inside `spawn_blocking` wrapped in `catch_unwind` (`L846-863`), and uses `InflightCleanupGuard` (`L367-401`) to transition abandoned in-flight intents to `EffectState::Unknown`. Inbound remote `CONTROL` frames (`REVOKE`/`STOP`/`PAUSE`, `L891-951`) trigger immediate local control transitions.
- **Capabilities (`device-drivers/src/gateway_dispatch.rs:526-544`)**: `advertised_capabilities()` **only** ever advertises `"workspace_read_native"` (and only when `NativeExec` is configured and enabled).

### 3.3 DPAPI Entropy, Identity Binding & Pairing v3
- **Device Identity Store (`device-core/src/identity.rs`)**:
  - `IdentityBinding` binds 7 fields: `(os_user_sid, tenant_id, owner_user_id, device_identity_id, device_id, server_origin, revocation_generation)`.
  - Windows-only (`SECURE_IDENTITY_STORE_UNSUPPORTED` fail-closed on non-Windows).
  - Requires pre-existing owner-only ACL parent directory (`L539`). Writes `device-identities-v1/<binding_digest_hex>.key` with `b"ADI1"` header + DPAPI ciphertext using `binding.digest()` as optional entropy (`L578, L647`).
  - Atomic no-replace publication via `.pending-<rand>` + `hard_link` + `remove_file` (`L582-609`). `load()` verifies `nlink == 1`, no reparse point, size `<= 4096 B`, and owner-only handle ACL (`L631-638`).
- **Journal Master Key (`device-core/src/security.rs`)**:
  - Stored at `<db_path>.key`. On Windows, uses DPAPI with **static** entropy `b"aiagent-device-journal-key-v1"` (`L18, L428, L433`) and `CRYPTPROTECT_UI_FORBIDDEN` (`L713`). On Unix, falls back to **plaintext `0600`** (`L437-445`).
  - Payloads use `enc:v2:` (HKDF-SHA256 + `XChaCha20Poly1305`, `L562-640`); `enc:v1:` is read-only migration (`seal_legacy_payload` is `#[cfg(test)]`, `L502`). Windows ACLs apply SDDL `D:P(A;OICI;FA;;;{sid})` / `D:P(A;;FA;;;{sid})` (`L810-1239`).
- **Pairing v3 (`device-core/src/pairing_session.rs`, `contracts/device-pairing-v3.schema.json`)**:
  - `ATTACH -> CODE -> CONSUME -> PAIRED` (v3.0). `FlatFrame` rejects duplicate keys and control characters. Enforces `MAX_CLOCK_SKEW_MS = 5_000`. `PairingBootstrap.token` is zeroized on drop. Network loss awaiting `CODE` or `PAIRED` returns `PairingError::OutcomeUnknown` (`L153, L211-217`).

### 3.4 SQLite Journal (`device-core/src/journal.rs`)
- Configures `WAL` + `synchronous = FULL`, 5s `busy_timeout`, and `restrict_db_companions` ACLs on `.db`, `.db-wal`, and `.db-shm` (`L88-93`).
- Schema (`L185-221`): 6 tables — `effects`, `used_grants`, `used_permits`, `local_control`, `local_control_initialized`, `effect_integrity`.
- **Tamper detection**: `effect_digest` (`L97-121`) hashes all rows of `effects` + `used_grants` + `used_permits` (cap 300k rows) and seals the digest into `effect_integrity`; verified on every `open`, `state`, `precheck`, `begin`, `finish`, `list_effects`, and `confirm_unknown_effect`.
- **Monotonic control**: `local_control` `v=2` AEAD envelope binds `(stopped, revoked, audit)` to plaintext columns; `save_control` refuses to clear `stopped` or `revoked` once set (`L495-497, L507-508`).
- **Crash recovery**: `started_here: HashSet<String>` distinguishes in-process `STARTED` rows from prior-process crashes, surfacing prior-process `STARTED` rows as `EffectState::Unknown` without mutating another live process's row (`L545-549, L773-777`).

### 3.5 Drivers (`win32_driver`, `cua_driver`, `chrome_driver`, `project_adb`, `job_object`)
- **Win32 (`win32_driver.rs`)**: `EnumWindows`, `PrintWindow`, `BitBlt`, `OpenInputDesktop`. Blocks UAC, secure desktop, 10 browsers, password managers, OTP window titles, and `display_affinity != 0`. Scrubs DIB buffer (`write_bytes(0)`, `L882-884`), performs TOCTOU re-check, wraps image bytes in `Zeroizing`. `DesktopInput` is **ABSENT**.
- **CUA (`cua_driver.rs`)**: Spawns pinned binary with `env_clear()` + `SystemRoot`, wraps in `ChildJobGuard`, speaks JSON-RPC 2.0 over stdio (`<= 64 KiB`, 10s deadline), enforces 6 allowlisted tools and 7 denylisted tools, spawns a detached reader thread (`L446`). `runtime.rs:697` spawns a fresh process per action and kills on `Drop`.
- **Chrome (`chrome_driver.rs`)**: Directly spawns pinned native host binary with `chrome-extension://<id>/`, speaks 4-byte LE framed JSON (`<= 64 KiB`). **Deadlock bug**: calls `guard.wait_bounded(timeout)` *before* `read_native_message(&mut stdout)` (`L318-323`). **No** Chrome Native Messaging host manifest or Registry registration exists anywhere in the repo.
- **Project/ADB (`project_adb.rs`)**: `verify_no_reparse_ancestors`, `PinnedBinary::verify` (256 MiB cap), 5 fixed `BuildRecipeKind`s, `AdbAdapter` (list, install verified APK `<= 512 MiB`, launch, bounded `logcat -d -t 200` + redaction), executed via `device-exec::ProcessRunner`.
- **Job Object (`job_object.rs`)**: Assigns Windows `CreateJobObjectW` + `KILL_ON_JOB_CLOSE` *after* `spawn()` (spawn-to-assign race window). Non-Windows `unix_job` is a no-op (`L151-164`).

### 3.6 fastsh-Derived Native Exec (`device-exec`)
- **Fail-closed config (`config.rs`)**: `NativeExecConfig::default()` sets `enabled: false` (`L41`), `cache_enabled: true`, `max_cache_bytes: 64 MiB` (cap 256 MiB), `max_concurrency: 4` (cap 16), `default_timeout_ms: 30s` (clamp 100ms..300s), `max_output_bytes: 256 KiB` (cap 4 MiB).
- **Hierarchical Cancellation (`config.rs:132-192`)**: `CancelToken` tree (parent -> child) backed by Win32 manual-reset `HANDLE` event + Tokio `Notify` + `AtomicBool`.
- **Workspace Path Fence & Pinned Exec (`security.rs`)**:
  - `WorkspacePathFence` (`L610-1212`) pins the workspace root directory handle (`O_DIRECTORY|O_NOFOLLOW` on Unix; `CreateFileW` without `FILE_SHARE_DELETE` + `GetFinalPathNameByHandleW` on Windows). File/dir/metadata opens are handle-anchored (`openat(O_NOFOLLOW)` on Unix; `FILE_FLAG_OPEN_REPARSE_POINT` + `GetFinalPathNameByHandleW` + sensitive component recheck on Windows).
  - `PinnedExecutable::verify_and_pin` (`L552-577`): Windows locks executable with `FILE_SHARE_READ`-only; Linux hashes and copies into kernel-sealed `memfd_create` (`F_SEAL_WRITE|F_SEAL_SHRINK|F_SEAL_GROW|F_SEAL_SEAL`, `L334-405`) executed via `/proc/self/fd/<fd>`; **non-Linux Unix (macOS/BSD) fails closed** (`NON_LINUX_UNIX_PINNED_EXEC_UNSUPPORTED_EXTERNAL_GATE`, `L479-487`).
- **Encoding (`encoding.rs`)**: UTF-8 fast path, BOM sniffing (UTF-8/UTF-16LE/BE), Windows codepage fallback (`GetConsoleOutputCP`/`GetOEMCP`/`GetACP` -> CP932/GBK/EUC-KR/Big5/etc.), `decode_bytes_truncated` safely trims split UTF-8 tails without corrupting CP932 half-width katakana `0xC2..=0xDF` and streaming-decodes split CP932/UTF-16 (`last = false`), mode-aware binary detection (`is_binary_sample_for_mode`).
- **Process Runner (`windows/runner.rs`, `windows/mod.rs`, `unix_runner.rs`)**:
  - Blocks shells and script extensions (`cmd`, `powershell`, `pwsh`, `sh`, `bash`, `.bat`, `.cmd`, `.ps1`, etc., `windows/mod.rs:146-179`); `env_clear()` + optional `SystemRoot`.
  - Win32: `CreateProcessW` with `CREATE_SUSPENDED | EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT` + `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` (stdin/stdout/stderr only), `AssignProcessToJobObject(KILL_ON_JOB_CLOSE)` **before** `ResumeThread`, overlapped named pipes + IOCP single event loop + `AbortWaitGuard` (`RegisterWaitForSingleObject` -> `PostQueuedCompletionStatus`), descendant pipe-holder reaping ignoring `conhost.exe`/`openconsole.exe` (`L621-657, L858-886`).
  - Linux: `setsid` + `killpg(SIGKILL)` + `/proc/self/fd/<fd>`.
- **Cache & Watcher (`cache/mod.rs`, `cache/watcher.rs`)**: 16-way sharded saturating CLOCK LRU (512 KiB max single file, 64 MiB default), purely in-memory, partitioned by `CacheScopeKey(device_id, owner_user_id, tenant_id, workspace_id, workspace_root_identity, policy_generation)`, monotonic `cache_epoch`, single-flight dedup (`InflightKey`), pre+post-read `FileIdentity` validation, Windows `ReadDirectoryChangesW` overlapped watcher (fails closed on overflow/error/stop; non-Windows uses stat-validated mode).
- **Batch DAG (`batch.rs`)**: `MAX_BATCH_ITEMS = 64`, `HARD_MAX_BATCH_OUTPUT_BYTES = 8 MiB`, Kahn DAG cycle detection, `authorize_item` invoked **twice** (pre-queue `L352` and post-permit `L419`), `target_lock_key` serialization, Tokio semaphore permit held inside `spawn_blocking` until worker exits (zero permit leak), child `CancelToken` per-item timeout, deterministic output ordering.
- **Builtins (`builtins/`)**: 11 typed read-only operations, all `#[serde(deny_unknown_fields)]`, bounded outputs/depths/matches, `check_abort()` in loops.

### 3.7 Feature-Gate & Reachability Matrix

| Feature / Mechanism | Classification | Exact Gate / Location |
|---|---|---|
| Outbound WSS v1.2 + Pairing v3 + DPAPI Identity Store + SQLite WAL Journal + 12 Native Exec ops + `DesktopEnumerateWindows` + `AndroidListDevices` | **Reachable Production** | Default features; `device-transport`, `device-core`, `device-drivers`, `device-exec` |
| `NativeExecConfig.enabled` | **Default-Disabled** | `device-exec/src/config.rs:41` (`enabled: false`); requires explicit `configure_native_exec` |
| 14 Host-Driver Operations (`DesktopCaptureRoi`, `Cua*`, `Chrome*`, `BuildRecipe`, `AndroidInstall/Launch/Logcat*`, `DesktopInput`, `AndroidList`) | **External-Gated (Hard-Disabled)** | `device-drivers/src/gateway_dispatch.rs:1035-1037` (`OPERATION_REQUIRES_HOST_DRIVER_OPT_IN`) |
| `TrustedProjectRoot(..., trusted_for_build: true)` | **Default-Disabled** | `src-tauri/src/lib.rs:1856` hardcodes `false` |
| `device-core::discovery` + `git_probe` | **Implemented / Unwired** | `device-drivers/src/gateway_dispatch.rs:990` uses stub instead |
| Non-Windows `IdentityStore` & Non-Linux Unix `PinnedExecutable` | **External-Gated (Fail-Closed)** | `identity.rs` (`SECURE_IDENTITY_STORE_UNSUPPORTED`), `device-exec/src/security.rs:479-487` (`NON_LINUX_UNIX_PINNED_EXEC_UNSUPPORTED_EXTERNAL_GATE`) |
| `device-transport` `test-ca` feature | **Debug/Test-Only** | `device-transport/src/lib.rs:2-3` (`#[cfg(all(feature = "test-ca", not(debug_assertions)))] compile_error!`) |
| `device-drivers` `integration-fixture` (`FixtureIdentityProvider`, `test_ca_der`) | **Debug/Test-Only** | `device-drivers/src/wss_runtime.rs` (`#[cfg(all(feature = "integration-fixture", debug_assertions))]`) |
| `device-core` `simulator-recovery` (`owner_confirm_clear_legacy_stop`) | **Debug/Test-Only** | `device-core/src/journal.rs:371`, `src-tauri/Cargo.toml:22` (`[dev-dependencies]` only) |
| `device-core::security::seal_legacy_payload` (`enc:v1:`) | **Test-Only** | `device-core/src/security.rs:502` (`#[cfg(test)]`) |

---

## Section 4: OS Features Provided by Tauri & Process Residue Analysis

| OS Feature | Current `src-tauri` Implementation | Residue / Failure Condition | Replacement in Unified Rust Client + Windows Local Device Agent |
|---|---|---|---|
| **Data Storage Paths** | Does **not** use Tauri `app.path()`. Uses `AIAGENT_DEVICE_JOURNAL_PATH` / `LOCALAPPDATA` (`aiagent-device-mock/journal.db`), `enrollment.json`, and `device-identities-v1/` (`lib.rs:201-213,1202-1219`). | Legacy directory name `aiagent-device-mock/` persists; non-persisted `server_endpoint`/`ca_pin_sha256`/`policy` lost on restart. | Standardize on `%LOCALAPPDATA%\aiagent\device-agent\` with owner-only SDDL `D:P(A;OICI;FA;;;{sid})` and explicit migration from `aiagent-device-mock/`. |
| **DPAPI Bindings** | `IdentityStore` (per-binding entropy `binding.digest()`) + `SqliteJournal` key (static entropy `aiagent-device-journal-key-v1`, Unix plaintext `0600`). | `revoke_local` (`L1701-1702`) & `unpair_local` (`L1908-1909`) delete `enrollment.json` but **leave DPAPI `.key` files on disk**. | Delete and zeroize `device-identities-v1/<digest>.key` on revoke/unpair; keep DPAPI per-binding entropy and restrict service to interactive user session (DPAPI user scope). |
| **Single-Instance & Locks** | **NONE** (no `tauri-plugin-single-instance`, no OS named mutex). Only transient `.key.lock` (`security.rs:126-275`) and `.init.lock` (`journal.rs:172`). | Launching two instances causes concurrent WSS sessions, SQLite `SQLITE_BUSY` contention, and conflicting `started_here` `Unknown` transitions. | Create Windows per-user Named Mutex (`Local\aiagent.device_agent.<sid>`) + single owner-only Named Pipe (`\\.\pipe\aiagent.device_agent.<sid>`) in the daemon; `egui` client connects as thin IPC client. |
| **Window Ownership & Sandbox** | Single `main` window (`tauri.conf.json`, `withGlobalTauri: false`, `core:default`, strict CSP). `RunEvent::ExitRequested \| RunEvent::Exit` triggers `shutdown_wss_runtime()` (`lib.rs:2103-2110`). | Closing window kills WSS runtime immediately; `fallback-locked-{pid}` IPC token on RNG failure (`lib.rs:160`). | Decouple `egui` UI window lifecycle from background Windows Local Device Agent daemon (tray + headless service); authenticate IPC via Windows Named Pipe DACL + `GetNamedPipeClientProcessId`/token SID. |
| **CUA & Chrome Sidecar Launch / Teardown** | `cua_driver.rs` and `chrome_driver.rs` spawn per action via `device-drivers::job_object::ChildJobGuard`. | (1) Post-spawn Job Object assign race on Windows; (2) Unix `unix_job` is a no-op; (3) `cua_driver.rs:446` leaks detached reader thread on timeout; (4) `chrome_driver.rs:318-323` pipe deadlock (`wait_bounded` before `read_native_message`). | Route all sidecar spawns through `device-exec`'s `CREATE_SUSPENDED` + Job Object + IOCP runner; read stdout concurrently with wait; supervise long-lived sidecars with bounded restart & shutdown drain. |
| **Chrome Native Messaging Host Manifest** | **ABSENT** — zero manifest JSON or Windows Registry (`HKCU\Software\Google\Chrome\NativeMessagingHosts\...`) code exists in `device-client/`. | Chrome extension cannot connect via standard Native Messaging without manual external setup. | If Chrome driver is promoted out of `GATED`, add a dedicated manifest installer/uninstaller writing user-scoped `HKCU` registry key and pinned host executable path. |
| **Process Residue Conditions** | (1) `WssRuntime` 2s drain (`WORKER_DRAIN_TIMEOUT`) vs 300ms control grace (`signal_wss_control_and_shutdown`); (2) abrupt `TerminateProcess`/crash leaves `STARTED` journal rows (handled as `Unknown` on restart); (3) `device-core::discovery` spawns `device-candidate-expiry` background thread; (4) `device-exec` explicitly reaps descendant pipe-holders while ignoring `conhost.exe`/`openconsole.exe`. | Orphaned child processes if `job_object.rs` spawn-to-assign race hits or on non-Windows; detached CUA reader threads if child holds pipe open. | Unify all child execution onto `device-exec` `ProcessRunner` (`CREATE_SUSPENDED` + `KILL_ON_JOB_CLOSE` before resume), add graceful `WM_QUERYENDSESSION`/`SetConsoleCtrlHandler` drain in daemon, and tie all background reaper threads to root `CancelToken`. |
