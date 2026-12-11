# R10 Final Acceptance & Handover Report

- **Campaign**: Unified Rust Client & Windows Local Device Agent (R0–R10)
- **Repository**: `https://github.com/choko510/aiagent-md`
- **Cumulative Draft PR**: `#173` (`https://github.com/choko510/aiagent-md/pull/173`, branch `integration/unified-rust-client`)
- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb` (`origin/main` verified `0` commits ahead at R10)
- **Final Acceptance Verdict**: **`UNIFIED_CLIENT_CODE_ACCEPTED_WITH_EXTERNAL_GATES`**

## 1. Verdict Rationale

All repository-verifiable architecture, consolidation, security, platform-isolation, UI parity, migration, packaging, CI, and 3-party independent audit requirements have been met (`0 P0 | 0 P1 | 0 P2` across Reviewers A, B, and C; 639/639 workspace tests PASS; 8/8 platform isolation targets PASS; Windows, Linux, Android, Web WASM, Docker, and Spec Provenance CI gates verified).

`UNIFIED_CLIENT_RELEASE_READY` is **not** claimed because external release gates requiring physical hardware, production signing keys, or long-running production soak environments cannot be executed inside the sandbox/CI environment and are explicitly tracked below as `NOT_RUN` / `BLOCKED_EXTERNAL`.

## 2. Core Requirements Verification Matrix

| # | Requirement | Status | Evidence |
|---|---|---|---|
| 1 | Single `client/` Cargo workspace (19 crates) + single `client/Cargo.lock`; legacy `client-ui-rs/` and `device-client/` removed | **PASS** | `client/Cargo.toml`, `client/Cargo.lock`, legacy docs archived in `legacy-device-client-archive/` |
| 2 | Windows-only Local Device Agent with **0** device/Tauri/rusqlite leakage into Web WASM, Android, iOS, Linux, macOS | **PASS** | `client/scripts/verify-platform-isolation.py` (**8/8 PASS** in local + CI) |
| 3 | Non-Windows platforms retain chat/Spaces/Agent/extensions + server-mediated remote Windows PC management (`/v1/devices/*`, zero direct phone-to-PC IPC) | **PASS** | `client-core`, `client-transport`, `client-runtime`, `client-view-model`, all 4 platform apps |
| 4 | `egui/eframe` canonical desktop GUI with 18/18 legacy control parity; legacy Tauri removed | **PASS** | `client/crates/client-app-desktop/src/device_panel.rs`, `legacy-feature-ledger.json` |
| 5 | Unified Windows package (`aiagent.exe` + `aiagent-device.exe`), separate processes, default-off `UiOnly`, opt-in `Unified`/`Headless`, per-user LocalAppData, opt-in HKCU Run, **NO** Session 0 SYSTEM service | **PASS** | `client/windows/packaging/{package-unified-windows.ps1,install-user.ps1,uninstall-user.ps1}`, `windows-build` & `Rust egui Windows release & unified packaging smoke` CI PASS |
| 6 | Strict UI HTTPS/SSE vs Device WSS transport/credential separation; no naive `https://` -> `wss://` replacement; TLS/hostname/CA-pin + anti-CSWSH (`origins=[None]`) preserved | **PASS** | `device-transport/src/lib.rs`, `linux-core` + `windows-device-e2e` live WSS E2E |
| 7 | Trusted Shell, Customization V2, idempotency/receipts, CloudGrant/StartPermit, fencing, journal, Stop/Revoke, Native Exec defenses preserved; local toggles never bypass cloud authority | **PASS** | `device-service`, `device-ipc`, `client-device-bridge`, Reviewer A & C `APPROVED` |
| 8 | Performance/size budgets (`0` non-Windows leakage; WASM delta `+0.786%` <= `max(1%, 128 KiB)`; `0` Windows `UiOnly` agent processes) | **PASS (sandbox/CI)** / **NOT_RUN (physical Windows GPU latency)** | `r8-ci-performance-report.md` |
| 9 | Guardrails: Draft PR only, no push/merge to `main`, no force-push, PR `#172` untouched, SQL migrations `0001`–`0066` untouched | **PASS** | `git diff 64cc9948..HEAD -- backend/migrations/` empty; PR `#172` untouched |

## 3. Remaining External Release Gates (`NOT_RUN` / `BLOCKED_EXTERNAL`)

Before promoting Draft PR `#173` to production release (`UNIFIED_CLIENT_RELEASE_READY`), execute the following external gates outside this sandbox:
1. **Physical Windows 11 Interactive Verification (`BLOCKED_EXTERNAL`)**: Run `install-user.ps1` on a real Windows 11 desktop; verify default `UiOnly` (`0` agent processes), opt-in `Unified` Named Pipe IPC + Trusted Shell Emergency Stop, tray/background behavior, HKCU login autostart, UAC/Lock-screen/RDP disconnect `InteractiveSessionGuard` blocking, and measure UI startup/RSS/p95 frame latency (`<= +5%` vs baseline).
2. **Windows Authenticode / EV Code Signing & SmartScreen (`BLOCKED_EXTERNAL`)**: Sign `aiagent.exe`, `aiagent-device.exe`, and release archives using production signing infrastructure (replacing `UNSIGNED_LOCAL_TEST_ONLY`).
3. **Physical Mobile Device Verification & Store Signing (`NOT_RUN` / `BLOCKED_EXTERNAL`)**: Run signed Android APK / iOS XCFramework on physical devices against a live gateway to verify server-mediated `/v1/devices/*` remote PC management end-to-end.
4. **60-Minute Production Soak & Live Cloudflare Tunnel Verification (`NOT_RUN` / `BLOCKED_EXTERNAL`)**: Validate sustained WSS reconnect/heartbeat stability, memory ceiling, and reverse-proxy/tunnel traversal.
5. **Follow-Up Additive DB Migration (`0067+`, Out-of-Scope for PR #173)**: Add `'workspace_read_native'` to `agent.device_consents.capability_kind` `CHECK` constraint in a separate migration PR (preserving immutability of `0001`–`0066`).
## R11 Addendum — Final Remediation Campaign Acceptance (`d7c8fb7c`)

- **R11 Verdict**: **`R11_CODE_ACCEPTED_WITH_EXTERNAL_GATES`**
- All 8 known independent-review findings and all newly discovered product-path P0/P1/P2 findings resolved and independently re-audited (`0 P0 / 0 P1 / 0 P2`, 3/3 `APPROVED`).
- Real-Binary Windows Product E2E (`48729441126`) and 8/8 `Rust-first / Mobile Client CI` including iOS XCFramework + Simulator (`48727757719`) verified GREEN.
- See `docs/08-interfaces/unified-client-progress/r11/final-acceptance-report.md` for complete R11 evidence index (27 files).
