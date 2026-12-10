# ADR: iOS Production Transport Architecture (`client-app-ios`)

- **Status**: Accepted (R7-A)
- **Date**: 2026-12-08
- **Scope**: `client-ui-rs/crates/client-app-ios`, `client-ui-rs/ios/AiAgentSpaces`
- **Problem**: Previously, `client-app-ios/src/worker.rs` compiled a `#[cfg(target_os = "ios")]` stub that returned `apple_sdk_tls_transport_required` for every network operation (P0 defect), preventing real iOS device/simulator builds from authenticating, loading workspaces, sending messages, or streaming SSE.

## Context & Constraints

1. **Zero Business State in Swift**: All authentication state, scope epochs, workspace/channel/chat/model/message/attachment/approval/artifact/activity/studio/observe state machines, HTTP status handling (`401`/`403`/`410`/`429`/`5xx`), stale generation/epoch rejection, and exponential backoff policies stay in the shared core (`client-core` + `client-app-ios`).
2. **Apple OS Security & Lifecycle Compliance**: Production iOS builds must honor App Transport Security (ATS), iOS system TLS trust store (including enterprise/MDM root certificates), system proxy/VPN settings, HTTP/2 multiplexing, and immediate task cancellation on `.background`, `logout`, and `deinit`.
3. **Linux Cross-Check & macOS XCFramework Compatibility**: CI runs `cargo check --target aarch64-apple-ios -p client-app-ios` on Linux x86_64 hosts without an Apple Xcode SDK, while macOS runners build `ClientAppIosFFI.xcframework` (`aarch64-apple-ios` + `aarch64-apple-ios-sim`).
4. **No Production Stubs**: Cross-check-only stubs must never be compiled into `target_os = "ios"` production binaries.
5. **No Workspace Lockfile Churn**: Implementation must use existing `client-ui-rs/Cargo.lock` dependencies only.

## Options Evaluated

### Option 1: Apple SDK-Compatible Rust HTTP/TLS Stack (`reqwest` + `native-tls` / `rustls` + `Security.framework`)

- **Description**: Compile a Rust HTTP client directly for `aarch64-apple-ios` using `Security.framework` or `rustls`/`ring`.
- **Pros**:
  - Single Rust HTTP implementation across desktop/Android/iOS.
  - No extra C-FFI transport bridge functions.
- **Cons**:
  - `ring` / `cc` native C/assembly build scripts require Apple `xcrun`/`clang`/iOS SDK headers, breaking Linux `cargo check --target aarch64-apple-ios` CI verification.
  - Bypasses Apple `URLSession` ATS enforcement, system VPN/proxy routing, and OS-coordinated background suspension.
  - Duplicates TLS/HTTP2 stacks inside the `.ipa` binary and requires adding/changing workspace dependencies (`Cargo.toml`/`Cargo.lock`).
- **Verdict**: Rejected.

### Option 2 (Adopted): Swift `URLSession` Transport Adapter + Rust C-FFI Command/Response Queue

- **Description**: Rust (`AppleUrlSessionTransportQueue`) owns all request construction, credential/CSRF header assembly, response parsing, Durable SSE framing/cursoring, retry/backoff calculation, and business state transitions. Rust exposes a minimal, platform-independent 3-function C-FFI transport queue (`aiagent_ios_poll_transport_requests_json`, `aiagent_ios_submit_transport_response_json`, `aiagent_ios_submit_sse_event_json`). A thin Swift adapter (`IosTransportAdapter.swift`) executes queued HTTP and SSE requests via ephemeral `URLSession` + `URLSessionDataDelegate` on a background queue and feeds raw status/headers/body/SSE chunks back into Rust.
- **Pros**:
  - **OS ATS & Native TLS Trust Store**: Enforces strict ATS (`NSAllowsArbitraryLoads = false`), system trust evaluation (no TLS bypass), HTTP/2, and system proxy/VPN support automatically.
  - **Background-Safe Immediate Cancellation**: `IosTransportAdapter.cancelAll()` cancels every in-flight `URLSessionDataTask` immediately on `.background`, `logout`, origin switch, or `deinit`, paired with Rust generation/epoch fencing that discards any delayed callbacks.
  - **Linux Cross-Check & macOS XCFramework Compatible**: `client-app-ios` stays 100% pure Rust on `target_os = "ios"` with zero C/asm build script dependencies and zero production stubs. The exact same `AppleUrlSessionTransportQueue` code path is exercised in Linux unit/integration tests.
  - **Zero Business State Leakage to Swift**: Swift never parses domain DTOs, never decides auth/reauth state, and never stores session state outside Keychain.
  - **Strict Cross-Origin Redirect Isolation**: `URLSessionTaskDelegate.willPerformHTTPRedirection` rejects non-HTTPS or cross-origin redirects fail-closed so credentials (`Authorization`, `Cookie`, `X-CSRF-Token`) are never leaked across origins.
- **Cons**:
  - Introduces 3 C-FFI JSON entrypoints for transport request polling and response/SSE submission.
- **Verdict**: **Accepted**.

### Option 3: Direct `client-transport` Apple Build

- **Description**: Remove the `cfg(not(target_os = "ios"))` gate on `client-transport` in `client-app-ios/Cargo.toml` and build `reqwest` + `ring` directly for iOS.
- **Pros**:
  - Reuses `ProductClient` directly without a transport queue.
- **Cons**:
  - Immediately breaks Linux `cargo check --target aarch64-apple-ios` due to `ring` / `cc` requiring Apple SDK toolchains.
  - Shares all Option 1 drawbacks regarding ATS bypass, binary bloat, and lack of native `URLSession` background task lifecycle integration.
- **Verdict**: Rejected.

## Decision Details & C-FFI Contract

### C-FFI Entrypoints (`include/client_app_ios.h`)

| Function | Direction | Purpose |
| --- | --- | --- |
| `aiagent_ios_poll_transport_requests_json(session)` | Rust -> Swift | Drains pending `IosTransportRequest` items (`request_id`, `generation`, `session_epoch`, `method`, `url`, `headers`, `body`/`body_base64`, `is_sse`) plus `cancelled_before_generation` fence. |
| `aiagent_ios_submit_transport_response_json(session, response_json)` | Swift -> Rust | Delivers raw HTTP response (`request_id`, `generation`, `session_epoch`, `status`, `headers`, `body`, `error`) into Rust for parsing, error/backoff handling (`401`/`403`/`410`/`429`/`5xx`), and state updates. |
| `aiagent_ios_submit_sse_event_json(session, event_json)` | Swift -> Rust | Delivers raw SSE chunks, connection state, HTTP status (`200`/`401`/`403`/`410`/`429`/`5xx`), and disconnect signals into Rust's Durable SSE parser and `client-core` reducer. |

### Security & Lifecycle Invariants

- **Strict HTTPS-Only**: Both Rust (`validate_session_origin`) and Swift (`IosTransportAdapter` + `NativeAuthView`) reject `http://`, `ws://`, `file://`, userinfo, and malformed origins in production builds.
- **Ephemeral `URLSession`**: `URLSessionConfiguration.ephemeral` prevents HTTP cache and cookie jar persistence to disk; credentials live exclusively in iOS Keychain (`kSecAttrAccessibleWhenUnlockedThisDeviceOnly`, `kSecAttrSynchronizable = false`) scoped by normalized backend origin.
- **Stale Generation & Epoch Fencing**: Every `on_background`, `logout`, and session reset bumps `generation` / `session_epoch`. Any late `URLSession` response or SSE chunk from an older generation/epoch is discarded in Rust with zero state mutation.
- **FFI Lifetime Safety**: `AiAgentIosSession` is backed by a thread-safe handle registry mapping opaque handles to `Arc<SessionSlot>` (`Mutex<Option<IosSession>>` + `AtomicU64` generation + `AtomicBool` destroyed), protecting concurrent `dispatch`/`poll`/`render`/`destroy` calls and post-destroy delayed callbacks against use-after-free and double-free.
