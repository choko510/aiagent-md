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
