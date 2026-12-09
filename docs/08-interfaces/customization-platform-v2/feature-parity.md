# Feature Parity & 4-Platform Reachability Ledger — AI Customization Platform 2.0

Every feature must be traced end-to-end: `Backend Contract -> Rust Core -> Transport -> Platform Adapter -> Real UI Control -> State Update`.

| Feature | Backend | Rust Core | Windows (`egui`) | Web (`WASM`) | Android (JNI/WebView) | iOS (C-FFI/WKWebView) |
| --- | --- | --- | --- | --- | --- | --- |
| UI IR v2 Schema + Bounded Expressions | PLANNED (P1) | PLANNED (P1) | PLANNED (P5) | PLANNED (P5) | PLANNED (P5) | PLANNED (P5) |
| Theme Engine v2 (Semantic Tokens + WCAG Floor + Sync) | PLANNED (P2) | PLANNED (P2) | PLANNED (P5) | PLANNED (P5) | PLANNED (P5) | PLANNED (P5) |
| Extension Host + 16 Stable Slots (`Shared/Exclusive/Protected`) | PLANNED (P2) | PLANNED (P2) | PLANNED (P5) | PLANNED (P5) | PLANNED (P5) | PLANNED (P5) |
| Multi-Extension Concurrent Activation (`0066` + CAS) | PLANNED (P2/P4) | PLANNED (P4) | PLANNED (P5) | PLANNED (P5) | PLANNED (P5) | PLANNED (P5) |
| Typed Capability Registry + Action/Event Engine | PLANNED (P3) | PLANNED (P3) | PLANNED (P5) | PLANNED (P5) | PLANNED (P5) | PLANNED (P5) |
| Compatibility Engine (11 Categories + Diagnostics) | PLANNED (P4) | PLANNED (P4) | PLANNED (P6) | PLANNED (P6) | PLANNED (P6) | PLANNED (P6) |
| 6 Reference Extensions (Context/Cost/Translate/QuickPrompts/Agent/Home) | PLANNED (P3/P6) | PLANNED (P3/P6) | PLANNED (P5/P6) | PLANNED (P5/P6) | PLANNED (P5/P6) | PLANNED (P5/P6) |
| Studio 2.0 (NL Generate/Patch/Preview/Diff/Approve) | PLANNED (P6) | PLANNED (P6) | PLANNED (P6) | PLANNED (P6) | PLANNED (P6) | PLANNED (P6) |
| Marketplace / Sync / Device Overrides / Rollback / Export-Import | PLANNED (P7) | PLANNED (P7) | PLANNED (P7) | PLANNED (P7) | PLANNED (P7) | PLANNED (P7) |
| Safe Mode / Whole-Config LKG / Bisect / `ddmin` / Watchdog | PLANNED (P8) | PLANNED (P8) | PLANNED (P8) | PLANNED (P8) | PLANNED (P8) | PLANNED (P8) |

*(Updated progressively in Phases 1–9 with verified file paths, test IDs, and honest PASS / BLOCKED_EXTERNAL status.)*

## Phase 9 Final Parity Reconciliation (`9c7c5c48dad4eb9d12e240dfb2fa696073ee43ed`, 2026-12-10)

| Capability / Area | Windows (`egui`) | Web (`WASM`) | Android (`JNI/WebView`) | iOS (`C-FFI/WKWebView`) | Backend (`PG15 / Schema 66`) | Verification Status |
|---|---|---|---|---|---|---|
| Tier 0 Theme Engine v2 (4-layer + WCAG AA >= 4.5:1 + Protected Shell) | Implemented & wired | Implemented (CSSOM, strict CSP) | Implemented (`data-theme-v2-cssom`) | Implemented (`applyInitialThemeV2Cssom`) | Validated & persisted (7 tables) | **PASS** (Automated); Physical device `BLOCKED_EXTERNAL` |
| Tier 1 UI IR v2 (29 components, 16 slots, AST Expr, `node.repeat`) | Implemented (`v2_renderer.rs`) | Shared `html_surface` | Shared `html_surface` | Shared `html_surface` | Golden 100% Rust<->Python parity | **PASS** (Automated) |
| Extension Host, 11-Cat Compatibility, Capabilities & Event Bus v2 | Implemented & wired | Implemented & wired | Implemented & wired | Implemented & wired | Full PG15 CAS + FORCED RLS + fail-closed 501 | **PASS** (Automated) |
| Studio 2.0, Extension Manager, Marketplace, Sync v2 | Wired in `CenterView::Studio` | Wired in `WebAppController` | Wired in `AndroidAppSession` | Wired in `IosSession` + `client_app_ios.h` | Full `/v1/ui/v2/*` API + LLM hook | **PASS** (Automated) |
| Whole-Config LKG, Safe Mode, Watchdog (30/s cap), Bisect & `ddmin` | Implemented & tested | Implemented & tested | Implemented & tested | Implemented & tested | LKG promote/rollback/quarantine/tombstones | **PASS** (Automated); 60m soak `BLOCKED_EXTERNAL` |
