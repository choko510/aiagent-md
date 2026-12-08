# Spaces V8 Approved Mock & Research Correspondence

This companion document preserves the exact lineage from PR [#149](https://github.com/choko510/aiagent-md/pull/149) and PR [#158](https://github.com/choko510/aiagent-md/pull/158) into the unified cross-platform client implementation (PR [#168](https://github.com/choko510/aiagent-md/pull/168)), while leaving the recovered originals (`spaces-v8.html`, `IMPLEMENTATION_ORCHESTRATOR.md`, `cross-platform-generative-ui-research.md`) **100% byte-identical**.

## Preserved Originals
- `docs/08-interfaces/ui-reference/spaces-v8.html` — Owner-approved V8 interaction reference (`blob=1477d026e6f3f2b70421cb970c5f6e785033d606`, `sha256=5e90de33d7da4030f54fbedd08e4f3e0589060ecf12b2d9651707adc9fd4e5b1`).
- `docs/08-interfaces/ui-reference/IMPLEMENTATION_ORCHESTRATOR.md` — Original Wave 0–4 handoff (`blob=50aab6bbcf7ee25c7a6c33db87d9940fbbdc34a2`).
- `docs/08-interfaces/cross-platform-generative-ui-research.md` — Historical non-normative cross-platform & generative UI research (`blob=76ccbc03e9af91403797ecc3724aa71e75c99820`).

## Correspondence with Current Implementation (UI Wave 0–4 & Rust R0–R8 Final)

| V8 Mock / Research Concept | Current Implementation | Status / Notes |
| --- | --- | --- |
| Left vertical primary rail (Personal Chat / Spaces / Activity / Studio / Theme) | `web/` (React V8), `client-app-web` (Rust/WASM), `client-app-desktop` (egui), `client-mobile-shell` (Android/iOS) | Implemented across all 4 targets; mobile preserves left vertical rail even at 360px/390px viewports |
| Personal Chat history overlay + Space channel panel | `client-core/src/navigation.rs`, `client-app-web`, `client-mobile-shell` | Implemented; R8-Final completes Thread/Note/Watch reachability on Web & iOS |
| Right slide-over panel (Artifacts / Runs & Approvals / Observe / Notes) | `RightPanel` in `client-core`, `client-app-web`, `client-app-desktop`, `client-mobile-shell` | Observe remains fail-closed `production_hard_off = true` per security ADR |
| AI UI Customization Studio (Tier 0 themes / Tier 1 declarative IR) | `client-ui-model`, `client-theme`, `backend/packages/api` Studio router | Adopted via Canonical IR v1 + LKG/Quarantine/Safe-Start; dynamic Guest WASM prohibited per CUI-T18 |
| Python Backend as single Source of Truth | `backend/` FastAPI + PostgreSQL 15 + Durable SSE | Strictly maintained per ADR-036..040 |

## Intentional Design Changes & Deferred UX Polish
- **Strict CSP & Zero Inline Style/Script**: `spaces-v8.html` is a standalone single-file mockup with inline CSS/JS; production `client-app-web` and `client-mobile-shell` enforce strict CSP (`script-src 'self' 'wasm-unsafe-eval'`, zero inline styles/handlers) and incremental region patching that never recreates `#v8-composer` / `#v8-input`.
- **Dynamic Guest WASM Prohibited (CUI-T18)**: Research hypotheses in `#149` regarding dynamic user-supplied WASM plugins are explicitly superseded by CUI-T18; only declarative Canonical IR + validated static theme tokens are allowed.
- **Unreflected Visual Polish (Post-R8 UX Phase)**: Micro-animations, custom typography fine-tuning, and advanced drag-and-drop ergonomics are deferred to the post-R8 UX iteration phase without altering backend or transport contracts.
