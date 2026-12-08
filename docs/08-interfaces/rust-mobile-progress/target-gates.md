# Target Acceptance Gates Ledger (20-Gate R8 Model)

This ledger separates **implementation & Linux-executable gates** (14 gates) from **strictly external OS/device/signing/60-min soak gates** (6 gates). No missing implementation or stub is classified as `PARKED_EXTERNAL`.

| Gate ID | Gate Name | Category | Status | Primary Evidence |
| --- | --- | --- | --- | --- |
| G-01 | Workspace Unit, Integration & Clippy (12 crates, strict HTTPS + loopback) | Core / Build | `PASS` | 166 passed, 0 failed; clippy 0 warnings (`--locked`) |
| G-02 | Canonical Backend API Route Unification (`client-transport::routes`) | Architecture | `PASS` | `client-transport/src/routes.rs`, `product-reachability.md` |
| G-03 | Exhaustive Effect Execution (Zero `_ => {}` Silent Drops) | Architecture | `PASS` | Verified across `client-runtime`, `web`, `android`, `ios`, `desktop` |
| G-04 | Shared Mobile DOM Patch Contract (`client-mobile-shell::dom_patch`) | Mobile UI | `PASS` | Adopted by Android & iOS; `#v8-composer`/`#v8-input` excluded |
| G-05 | iOS Session Instance Identity & Origin A->B->A Isolation | iOS Safety | `PASS` | `evidence/r8-ios-session-isolation.json` (14 A-01 + 16 other tests) |
| G-06 | iOS Monotonic FFI Handle Registry (ABA-proof) & C99 ABI Sync | iOS Safety | `PASS` | `client_app_ios.h` (`cc -std=c99 -Werror`), `a02_ffi_handles_*` |
| G-07 | iOS 25 MiB Chunked Attachment Upload & Apple Transport PG15 Contract | iOS Contract | `PASS` | `evidence/r8-ios-transport-contract.json` (6/6 flows, 14 routes, 15 SSE) |
| G-08 | Android Full Reachability, SAF Streaming & Live PG15 Contract | Android Contract | `PASS` | `evidence/r8-android-product-contract.json` (14/14 flows) |
| G-09 | Android JNI (`arm64-v8a` + `x86_64`) & Debug APK Build (`apksigner`) | Android Build | `PASS` | `evidence/r8-mobile-build.json` (`21,312,320 B`, `CN=Android Debug`) |
| G-10 | Desktop `ProductBridge` & Shared `client-runtime` Live PG15 Harnesses | Desktop Contract | `PASS` | `evidence/r8-desktop-product-bridge.json` (12/12), `r8-native-runtime-e2e.json` (10/10) |
| G-11 | Web Full-UI 16-Flow Real PG15 + Chromium E2E & CI Fail-Closed | Web E2E | `PASS` | `evidence/r8-web-full-e2e.json` (16/16 flows, 0 page errors) |
| G-12 | Web Performance, 10k Variable-Length PG15 History & 50Hz/100Hz SSE Stress | Web Perf | `PASS` | `r8-web-performance.json`, `r8-web-large-history.json`, `r8-web-streaming-stress.json` |
| G-13 | Security Boundaries (CUI-T18, Observe Hard-Off, Zero `web/` & `migrations/` Diff) | Security | `PASS` | `evidence/r8-security-audit.json`, `test_cui_t18_structured_dependency_audit_regressions` |
| G-14 | PR #162 (`integration/be-wave9-final`) Compatibility & Rebase Plan | Compatibility | `PASS` | `backend-162-compatibility.md` (zero API contract conflicts) |
| G-15 | Windows 11 Native GUI, MS-IME, Credential Manager & Authenticode Signing | External Gate | `PARKED_EXTERNAL` | `external-acceptance-runbook.md` §1 (opt-in `workflow_dispatch` preserved) |
| G-16 | macOS Xcode XCFramework Link & iOS Simulator Automated Tests | External Gate | `PARKED_EXTERNAL` | `external-acceptance-runbook.md` §2 (`aarch64-apple-ios` check PASS on Linux) |
| G-17 | Physical iOS Device `URLSession`/Keychain/IME & TestFlight Signing | External Gate | `PARKED_EXTERNAL` | `external-acceptance-runbook.md` §2 |
| G-18 | Android Emulator / Physical Device Gboard IME, SAF & Release AAB Signing | External Gate | `PARKED_EXTERNAL` | `external-acceptance-runbook.md` §3 |
| G-19 | Formal 60-Minute (3600s) Continuous Web Soak Gate | External Gate | `PARKED_EXTERNAL` | `evidence/r8-web-soak.json` (`PARTIAL_LOCAL_SOAK`: 91.46s PASS locally; 3600s external) |
| G-20 | Post-PR #162 Merge Migration Renumbering (`0063`–`0065`) & Final `main` Integration | External Gate | `PARKED_EXTERNAL` | `backend-162-compatibility.md` §2, `external-acceptance-runbook.md` §5 |

## Gate Summary
- **Implementation & Linux-Executable Gates (G-01..G-14)**: **14 / 14 PASS**
- **Strictly External OS / Device / Signing / 60-min Soak / Post-#162 Merge Gates (G-15..G-20)**: **6 / 6 `PARKED_EXTERNAL`** (documented with exact commands in `external-acceptance-runbook.md`).
