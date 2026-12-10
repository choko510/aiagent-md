# ADR-044: AI Customization Platform 2.0 Architecture, Single-Source Budgets & Dependency Policy

- **Status**: Accepted & R09-Reconciled (Phase 0 Final)
- **Date**: 2026-12-10
- **Branch**: `integration/customization-platform-v2` (stacked on PR `#168`)

## 1. Context
PR `#168` established Rust-first cross-platform clients (`client-ui-rs/`) and Tier 0/1 single-slot customization (`0064_ui_customization_releases`). Platform 2.0 adds concurrent multi-extension Tier 1 UI customization, rich Tier 0 semantic theming across all 4 platforms, deterministic compatibility & conflict resolution, safe recovery/bisect, and Studio 2.0 natural-language editing — without arbitrary code execution or mobile/WASM binary bloat.

## 2. Authoritative Decisions

1. **Zero New External Crate Dependencies for Core Platform 2.0 (R09 `P1-09` Reconciled)**:
   - Implement UI IR v2, bounded Expression AST, pure-Rust SemVer 2.0.0 parser/comparator (`client-ui-model/src/semver.rs`, mirrored 1:1 in Python), Extension Host, Compatibility Engine, Theme v2 WCAG contrast solver, and Bisect/`ddmin` using only existing workspace dependencies (`serde`, `serde_json`, `egui`, and existing `client-ui-model::sha256` — no external `semver` or `sha2` crate additions).
   - **Rationale**: Zero supply-chain risk, zero license friction, preserves `--locked` workspace builds, and keeps WASM/mobile binary size tightly bounded.
2. **Preserve UI IR v1 Integer `schemaVersion` & Migration `0001`–`0065` Immutability (R09 `P0-01`, `P0-02`)**:
   - `schemaVersion` is strictly an **integer**: `1` (UI IR v1) or `2` (UI IR v2). Strings (`"1.0"`, `"2.0"`) and unknown integers (`0`, `3`, etc.) fail closed with `INVALID_SCHEMA_VERSION`.
   - New DB tables live strictly in `0066_ui_customization_platform_v2.{up,down}.sql` (`APP_SCHEMA_VERSION = 66`, 7 canonical tables including `agent.ui_workspace_config_head` single-row CAS mutex and `agent.ui_release_dependencies`), backfilling existing `0064` installs via `COALESCE(active_release_id, lkg_release_id, previous_release_id)`.
3. **Strict Capability Taxonomy & No Direct `invoke_tool` (R09 `P0-04`)**:
   - All capability IDs use canonical 3-segment `CapabilityContractV2` format (`context.usage.read`, `context.compact.run`, `usage.summary.read`, `chat.message.translate`, `chat.messages.send`, `storage.kv.get`, `storage.kv.set`, `agent.task.read`, `ui.navigation.open`, `ui.composer.insert`) plus `ui.slot.*` mount permissions.
   - Direct `invoke_tool` actions in Manifest v2 are **forbidden**; external tools MUST use `ProposeToolIntent` routed through backend `agent.approval_records` (`host_approval_record`).
4. **CSP-Safe CSSOM Theme Application & Shared Declarative HTML/DOM Surface Renderer (R09 `P1-05`, `P1-07`)**:
   - Web, Android WebView, and iOS WKWebView apply Theme v2 tokens via CSP-safe CSSOM (`document.documentElement.style.setProperty` / `adoptedStyleSheets`) with zero inline `<style>` or `style=` relaxation, and share one pure-Rust CUI-T18-compliant 29-component HTML/DOM renderer (`client-view-model::html_surface`).

## 3. Authoritative Budget & Invariant Ledger (Single Source of Truth — R09 `P0-03`, `P2-01`, `P2-02`)

All client crates, Python validators, and docs MUST conform verbatim to these limits:

| Invariant / Budget | Authoritative Value | Notes |
| --- | --- | --- |
| `schemaVersion` | Integer `1` or `2` | Strings & other ints fail closed (`INVALID_SCHEMA_VERSION`) |
| `MAX_NODES` (per surface template) | `256` | Preserves 100% UI IR v1 compatibility |
| `MAX_EXPANDED_NODES_PER_SURFACE` | `512` | After bounded `repeat` expansion |
| `MAX_GLOBAL_EXPANDED_NODES` | `2048` | Across all concurrently active extensions |
| `MAX_EXPR_DEPTH` | `4` | Iterative evaluation only; zero recursion |
| `MAX_EXPR_NODES` | `16` | Per `ExprAst` / structured JSON `when` predicate |
| `MAX_EXPRS_PER_SURFACE` | `128` | Static validator limit |
| `MAX_EXPR_OPS_PER_RENDER` | `2048` | Runtime render budget; finite-only IEEE-754 arithmetic (`div/0` or non-finite -> `null`) |
| `MAX_STRING_BYTES_UTF8` | `8192` | Matches v1 `client-ui-model` |
| `MAX_COLLECTION_ITEMS` | `256` | Bounded repeat/list items; no `filter`/`sort`/`aggregate` lambdas |
| `MAX_EVENT_HOPS` | `3` | Runtime causal chain hop ceiling |
| `MAX_CHAIN_EVENTS` | `16` | Total events per causal chain |
| Event Subscriptions | `16` / ext, `128` global | Rate limit: `10 events/sec` per ext, `30 updates/sec` global surface queue |
| Extension KV Storage (`storage.kv.*`) | `64 KiB` total / ext | Max `32` keys, max `16 KiB` per key (API + SQL enforced) |
| Theme Assets | `<= 16` assets | `<= 256 KiB`/asset, `<= 1 MiB` total, `<= 2048x2048`, `<= 16 MiB` decoded RGBA desktop / `<= 8 MiB` mobile |
| Active Extensions Cap | Soft `24` (`WARNING`), Hard `50` (`BLOCKED` at `51+`) | Mobile simultaneous visible cap `12` (excess overflowed/deferred) |
| Safe Mode Boot Threshold | `3` consecutive failures | `failure 1 -> LKG[0]`, `failure 2 -> LKG[1]`, `failure >= 3 -> SafeMode` |
| Performance Targets | 100 installed / 20 enabled composition `p95 < 15 ms`; 50 enabled `p95 < 50 ms`; single expr `p99 < 1 ms` | Measured in release/benchmark harness |
| WASM Binary Size Cap | `<= 750 KB` gzip (`<= +15%` over `#168` `651 KB` baseline) | Zero new crates keeps delta minimal |
