# Feature Parity & 4-Platform Reachability Ledger — AI Customization Platform 2.0

Every feature is traced end-to-end: `Backend Contract -> Rust Core -> Transport -> Platform Adapter -> Real UI Control -> State Update`.

## R10 Final Parity Reconciliation (`490f304b89fbf853d83b9906978b6fec25274487`, 2026-12-10)

| Capability / Area | Windows (`egui`) | Web (`WASM`) | Android (`JNI/WebView`) | iOS (`C-FFI/WKWebView`) | Backend (`PG15 / Schema 66`) | Verification Status |
| --- | --- | --- | --- | --- | --- | --- |
| Tier 0 Theme Engine v2 (4-layer + WCAG AA >= 4.5:1 + Protected Shell) | Implemented & wired | Implemented (CSSOM, strict CSP) | Implemented (`data-theme-v2-cssom`, auto-apply) | Implemented (`applyInitialThemeV2Cssom`, strict CSP `frame-ancestors 'none'`) | Validated & persisted (7 tables, FORCED RLS) | **PASS** (18/18 CI); Physical device `BLOCKED_EXTERNAL` |
| Tier 1 UI IR v2 (29 components, 16 real product slots, non-protected host mutations) | All 16 slots + mutations + `triggered_actions` | All 16 slots (`dom_patch.rs`) + mutations + `CUI-T18` | All 16 slots (`html_surface`) + WebView bridge | All 16 slots (`html_surface`) + `SpacesWebView` bridge | Golden 100% Rust<->Python parity | **PASS** (18/18 CI) |
| Production Capability Services & Multi-Worker Guard (`R10-01`) | Wired (`capabilities/execute`) | Wired (surface buttons -> `/v1/ui/v2/capabilities/execute`) | Wired (canonical schema -> HTTP drain) | Wired (canonical schema -> `URLSession`) | Real Context/Usage/Translate/Chat/Agent + PG T-11 guard + fail-closed `501` | **PASS** (18/18 CI) |
| Studio 2.0, Extension Manager, Marketplace, Sync v2 (`R10-02`/`03`/`04`) | Non-blocking async transport, zero hardcoded manifests, unified Host | All `data-v2-*` DOM events -> live `/v1/ui/v2/*` (2xx gated) | JNI/Kotlin HTTP drain loop, nested `release` reconciliation | `IosSession` + `URLSession`, nested `release` reconciliation | Full `/v1/ui/v2/*` API + Model Gateway Studio invoker | **PASS** (18/18 CI); Live external LLM key `BLOCKED_EXTERNAL` |
| Whole-Config LKG, Safe Mode, Real Bisect & `ddmin`, Watchdog (`R10-06`) | Real diagnostic probes + interactive Good/Bad + `ddmin` | Real LKG/Safe Mode/Rollback/Export-Import | Real LKG promote/rollback/Safe Mode | Real LKG promote/rollback/Safe Mode | LKG restore re-validation (revocation/tombstone/quarantine/digest/deps/caps) | **PASS** (18/18 CI); Live frame timing `P2-W1`; 60m soak `BLOCKED_EXTERNAL` |

Detailed R10-07 audit matrix and all 16 slot placements: `r10-closure-audit.md`.
