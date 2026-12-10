# Cross-Platform Runtime & Contract Unification (R8)

## 1. Unified Contracts Established in R8

| Shared Contract | Single Source of Truth | Consumers | Duplication Eliminated |
| --- | --- | --- | --- |
| Canonical Backend API Routes | `client-ui-rs/crates/client-transport/src/routes.rs` | `client-runtime`, `client-app-desktop`, `client-app-android`, `client-app-web`, `client-app-ios` (`routes.rs` mirror for `target_os = "ios"`) | Fixed `/v1/ui/models` -> `/v1/models` drift on iOS, `/v1/auth/login` -> `/v1/auth/session` on Desktop `ProductBridge`, and unified all 20+ endpoint paths. |
| Session & Transport Identity Fencing | `client-transport::routes::{SessionInstanceId, TransportInstanceId, TransportIdentityEnvelope}` | `client-runtime`, `client-app-desktop`, `client-app-android`, `client-app-ios` | Eliminated ad-hoc generation/origin checks; uniformly blocks `A -> B -> A` origin switch contamination and stale async callbacks across native & mobile. |
| Mobile Incremental DOM Patch | `client-ui-rs/crates/client-mobile-shell/src/dom_patch.rs` | `client-app-android` (`pub use`), `client-app-ios` (wire-identical contract + `window.aiagentApplyDomPatch`) | Removed duplicated `MobileDomPatch*` definitions from Android `render.rs` and unified `#v8-composer` / `#v8-input` exclusion invariant across Android and iOS. |
| Watch DTO Wire Alignment | `client-transport::dto::WatchDto` (`#[serde(alias = "watchId")]`) | `client-runtime`, `client-app-desktop`, `client-app-android` | Aligned `WatchDto::id` with Python Backend `POST/GET /v1/watches` `watchId` response field. |
| Exhaustive Effect Execution | `client-core::Effect` (15 variants) | `client-runtime`, `client-app-web`, `client-app-android`, `client-app-ios` | Removed every `_ => {}` catch-all in effect executors so new effects fail to compile until handled on all platforms. |

## 2. Intentional Platform-Specific Adapters Kept Thin
- **Web (`client-app-web`)**: Browser `fetch`, `ReadableStream` SSE, `WebSocket`, `Blob`/`ObjectURL`, and single-bind delegated DOM listeners.
- **Android (`client-ui-rs/android/`)**: Thin Kotlin `MainActivity.kt` WebView bridge (3-way parity verified with `bridge_contract.rs`), 64 KiB SAF `ContentResolver.openInputStream` chunked file staging, and Android Keystore.
- **iOS (`client-ui-rs/ios/`)**: Thin Swift `IosTransportAdapter.swift` (`URLSession` + `WeakURLSessionDelegateProxy` + `invalidateAndCancel()`), `KeychainSecretStore.swift`, `SpacesWebView.swift` (`window.aiagentApplyDomPatch` + `FileHandle` chunked SHA-256/slice upload), and monotonic `u64` C-FFI handle registry.
- **Desktop (`client-app-desktop`)**: `egui`/`eframe` shell + `ProductBridge` + OS Credential Manager (`SecretStore`).
