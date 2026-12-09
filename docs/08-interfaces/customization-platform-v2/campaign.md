# AI Customization Platform 2.0 — Campaign Plan

## 1. Objective
Deliver the full AI Customization Platform 2.0 product across Rust shared core (`client-ui-rs/`), Python Backend (`backend/`), PostgreSQL (`0066+`), and all 4 platform clients (Windows egui, Web WASM, Android, iOS) on stacked Draft PR branch `integration/customization-platform-v2` (base: PR `#168` `integration/rust-mobile-r5-final`).

## 2. Non-Goals & Hard Guardrails
- No Tier 2 local Guest WASM, no arbitrary JS/CSS/HTML injection, no `eval`/JIT, no native plugins, no unrestricted network/file access, no CUI-T18 relaxation.
- No React resurrection.
- Do not modify `0001`–`0065` migrations.
- Do not modify or push to `main`, `#168`, `#169`, or `#170`. No force-push. Do not un-draft or merge to `main`.
- Do not claim App Store / Play Store approval or mark unexecuted external device checks as PASS.

## 3. Phase DAG & Gate Criteria

| Phase | Scope | Key Deliverables | Gate |
| --- | --- | --- | --- |
| Phase 0 | Research & Architecture Audit (R01–R09) | `baseline.md`, `research/R01..R09`, `architecture.md`, `adr/`, `threat-model.md`, `compatibility-matrix.md`, `migration-plan.md`, `feature-parity.md` | R09 independent design review PASS (0 P0/P1) |
| Phase 1 | UI IR v2 | `client-ui-model` v2 schema/validator/bounded AST expressions + Python parity validator + golden fixtures + threat tests | v1 compat + determinism + negative controls PASS |
| Phase 2 | Extension Host & Theme Engine v2 | Slot registry (`Shared/Exclusive/Protected`), Manifest v2, Namespace isolation, Theme Engine v2 semantic tokens/assets/WCAG floor, Migration `0066` multi-install & snapshots | Multi-extension + theme composition + PG15 migration PASS |
| Phase 3 | Data Binding, Action & Event Engine | Typed Capability Registry (real backend APIs for context/usage/chat/agent/storage/ui), bounded expressions, multi-step Action Engine with per-step re-auth & `OutcomeUnknown`, Event Bus with cycle/hop budgets | Real API execution + auth/scope/cycle negative tests PASS |
| Phase 4 | Extension Compatibility Engine | SemVer resolver, 11-category conflict graph & deterministic composition planner, machine-readable diagnostics (`INFO/AUTO_RESOLVED/WARNING/USER_DECISION/BLOCKED`), DB CAS activation transaction | Composition + conflict resolution + TOCTOU/CAS PG15 PASS |
| Phase 5 | Cross-Platform Rendering | Wire Host + Theme v2 + UI IR v2 + 6 reference extensions into real Windows egui, Web WASM, Android, iOS renderers with adaptive mobile layouts | 4-platform reachability ledger + real UI control tests PASS |
| Phase 6 | Customization Studio 2.0 | NL generation/patch/repair via Model Gateway, multi-device preview, diff & conflict diagnostics, immutable digest approval binding, 6 reference sample extensions | End-to-end NL -> preview -> approve -> activate -> execute PASS |
| Phase 7 | Marketplace / Sync / Profiles | Immutable package/release lifecycle, multi-install management UI, desired vs applied config sync, device overrides, rollback/export/import, revocation/logout purge | Multi-install + sync + re-approval + recovery PASS |
| Phase 8 | Safety / Recovery / Performance | Whole-config content-addressed LKG, Safe Mode, Extension Bisect + `ddmin` delta debugging, per-extension watchdog/quotas, 100-extension benchmark & fault injection | Fault injection + bisect/ddmin + perf measurements PASS |
| Phase 9 | Final Acceptance & Independent Audit | Real PG15 + Chromium E2E, native/WASM/NDK/iOS-check builds, `#168`/`#169` integration audit, 3 independent reviewers (A/B/C), remediation & final verdict | 0 P0/P1, honest `acceptance-ledger.json` & final verdict |
