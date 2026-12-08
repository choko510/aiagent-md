# R8 Independent Review & Remediation Log

## Round 1 Review (Reviewed HEAD: `8e02cc3341f5d858c119dada934dd3229850e590`)

Three independent read-only reviewers audited the R8 integration branch in parallel:

### Reviewer 1 — Security & Concurrency (`NEEDS_FIX` -> Remediated)
- **P0 (`client-app-android/src/jni_bridge.rs:17-24`)**: `decode_handle` had unconditional recursion for `handle > 0`.
  - **Fix**: Replaced with `u64::try_from(handle).unwrap_or(0)`, added `decode_handle_is_non_recursive_and_rejects_non_positive` unit test, and rebuilt `arm64-v8a` / `x86_64` JNI `.so` and `app-debug.apk` (`21,326,904 B`, `apksigner` PASS).
- **P1 (`client-app-desktop/src/product_bridge.rs`)**: `BridgeEvent` did not carry/verify `TransportIdentityEnvelope`.
  - **Fix**: Added `IdentityEventSender` (stamping active identity on worker events and pinning current identity on spawned SSE threads) and enforced `self.verify_event_identity(&ev_identity).is_ok()` inside `ProductBridge::try_recv_events()`.
- **P1 (`client-app-ios/src/worker.rs:1739, 2612`)**: `submit_response` and `submit_sse_chunk` skipped identity verification when `identity` was `None`.
  - **Fix**: Enforced fail-closed `ignored_stale: true` whenever `identity` is `None`, and updated legacy R7 fixtures in `ios_ffi_tests.rs` to pass exact `TransportIdentityEnvelope`.
- **P2 (`IosTransportAdapter.swift`, `RustBridge.swift`)**: Added `activeTransportInstanceId` checks to all 3 `URLSession` delegate callbacks (`handleDidReceiveResponse`, `handleDidReceiveData`, `handleDidComplete`) and a bounded 350ms grace window before `invalidate(reason: "logout")` while purging local state and Keychain immediately.

### Reviewer 2 — Product Reachability & API Contracts (`NEEDS_FIX` -> Remediated)
- **P1-1 (`client-runtime/src/executor.rs:1641`)**: `RuntimeCommand::Login` called `c.login(&req)` (`/v1/auth/login`) instead of `c.create_session(&req)` (`/v1/auth/session`).
  - **Fix**: Switched to `c.create_session(&req)`.
- **P1-2 (`client-app-android/src/lib.rs:955-977`, `worker.rs`)**: `Effect::CreatePersonalChatAndPostMessage` skipped `POST /v1/ui/chats`.
  - **Fix**: Added `WorkerCommand::CreatePersonalChatAndSendMessage` calling `prod.create_chat(...)` first, then `prod.send_channel_message(&real_channel_id, ...)`.
- **P1-3 (`product-reachability.md`)**: Overstated Thread/Note/Watch on Web & iOS and Studio Generate/Release & Task Control on iOS.
  - **Fix**: Updated `product-reachability.md` to exact honest statuses (`PARTIAL_CORE_ONLY` / `PARTIAL_HARNESS`).
- **P2-1 (`client-app-web/src/browser_executor.rs:1990-2018`)**: `Effect::PostMessage` ignored `thread_id`.
  - **Fix**: Routed `Some(tid)` to `routes::route_ui_thread_messages(&clean_tid, None)`.

### Reviewer 3 — Verification, Performance & Evidence Honesty (`NEEDS_FIX` -> Remediated)
- **P1-1 (`test_rust_web_scale_and_soak_pg.py`)**: `_sample_browser_memory_js()` read non-existent `diag.wasmLinearMemoryBytes` / `diag.listenerBindCount` (yielding `null` -> coerced `0`/`true`).
  - **Fix**: Switched to `window.__RUST_V8_DIAG__.wasmMemoryBytes()` and `diag.listenerBindInvocations`, added fail-closed non-null assertions, and re-ran C-02/C-03/C-04 against live PG15 + Chromium (`wasmLinearMemoryBytes: 1507328`, `wasmLinearMemoryDeltaBytes: 65536`, `listenerBindCount: 1`).
- **P1-2 (`desktop_product_bridge_harness.rs`)**: Reported `realSseAndAssistantReplyPersisted: true` when `sseEventsReceived == 0`.
  - **Fix**: Split into honest `realSseReceived` (`false` when 0) and `assistantReplyPersisted` (`true`), and regenerated `r8-desktop-product-bridge.json`.
- **P1-3 (`external-acceptance-runbook.md`)**: Fixed `run_windows_release` -> `run_windows_and_ios`, `AiAgentMobile` -> `AiAgentSpaces`, `AIAGENT_SOAK_DURATION_SECONDS` -> `AIAGENT_R8_SOAK_SECONDS`, and `client-ui-rs/crates/client-app-web/dist` -> `client-ui-rs/dist/rust-web`.
- **P2s**: Derived C-03 `status` dynamically from all 5 `thresholdsPassed` flags; captured pre-logout `messagesInChannel` in `android_product_contract_harness.rs`; updated `campaign.md` title `(R0 – R8)` and R7 row SHA `5d92fc8`.

## Round 2 Re-Review
- Verified on `92271d77`: All code, security, concurrency, API-contract, and runbook remediations (Items 1–7 and Item 8 code/runbook) **PASS**.
- Final 1:1 ledger sync applied for regenerated `r8-web-{large-history,streaming-stress,soak}.json` (`251.45 ms`/`92.93 ms`, `52.47 Hz`/`98.6 Hz`, `60.7 s`/`74` ops) and regenerated `r8-android-product-contract.json` (`messagesInChannel` captured pre-logout).
- **Final Verdict**: `ACCEPT` (14/14 implementation & Linux-executable gates PASS; 6/6 strictly external target-OS/device/signing/60-min soak gates `PARKED_EXTERNAL`).
