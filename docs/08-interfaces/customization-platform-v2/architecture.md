# Architecture — AI Customization Platform 2.0 (R09-Reconciled)

## 1. Architectural Principles
1. **Single Authoritative Contract**: Shared Rust crates (`client-ui-rs/crates/*`) and Python Backend (`backend/packages/core/src/aiagent_core/`) enforce identical UI IR v2 schemas (`schemaVersion: 1 | 2` integer), bounded expression rules, canonical `CapabilityContractV2` permissions, and compatibility composition diagnostics — verified by cross-language golden fixtures. All budgets conform verbatim to the Authoritative Budget & Invariant Ledger in `adr/ADR-044-customization-platform-v2.md`.
2. **Tier 0 / Tier 1 Pure Declarative Execution (Zero Arbitrary Code)**:
   - **Tier 0 (Theme Engine v2)**: Semantic design tokens, verified static asset references, light/dark auto-switching, allowed device visual overrides, immutable Protected Shell & WCAG AA accessibility floor. Applied via native styles on Desktop (`egui`) and CSP-safe CSSOM (`setProperty` / `adoptedStyleSheets`) on Web, Android WebView, and iOS WKWebView.
   - **Tier 1 (Extension Host + UI IR v2 + Data/Action/Event)**: Declarative 29-component catalog (`aiagent.rich.v2`, backward-compatible with `aiagent.basic.v1` 19 components), structured JSON `ExprAst` & `when` predicates (zero string parsers, zero recursion, zero dynamic API names, all string outputs escaped as plain text), typed capability registry routed through existing Gateway/Approval (no direct `invoke_tool`), bounded causal event bus.
   - **Explicit Non-Goals (Fail-Closed)**: No Tier 2 local Guest WASM, no arbitrary JS/CSS/HTML injection, no native plugins, no unrestricted file/network I/O. CUI-T18 remains strictly enforced.
3. **Host-Owned Composition & Safety**:
   - Standard UI, authentication, approval modals, emergency stop, recovery/Safe Mode, and permission badges live in **Protected Shell** (reserving both `protected.*` and `trusted_shell.*` namespaces) and are completely independent of the Extension Host.
   - Multiple Tier 1 extensions (up to soft cap `24`, hard cap `50`) operate concurrently alongside 1 active Theme.
   - Configuration transitions are atomic via whole-configuration content-addressed snapshots (`config_revision` + `snapshot_sha256` + `revocation_epoch`) fenced by `agent.ui_workspace_config_head` (`SELECT ... FOR UPDATE`).

## 2. Module Topology

### 2.1 Rust Shared Crates (`client-ui-rs/crates/`)
- **`client-ui-model`** (Phase 1):
  - `v2.rs`: UI IR v2 schema (`schemaVersion: 2` integer alongside v1 `1`), 29 components (`aiagent.rich.v2` = 19 v1 + `Metric`, `Callout`, `KeyValue`, `Accordion`, `List`, `Slider`, `NumberInput`, `DateTimeInput`, `ChoiceGroup`, `CodeBlock`), Manifest v2, 16 Slot IDs, canonical `CapabilityContractV2`, structured JSON `when` predicates.
  - `expr.rs`: Iterative bounded `ExprAst` evaluator (comparisons, logic, finite-only arithmetic, safe plain-text string formatting, strict `ADR-044` limits).
  - `semver.rs`: Pure-Rust SemVer 2.0.0 parser & range comparator (mirrored 1:1 in Python; zero external crates).
  - `validator.rs`: Dual v1/v2 fail-closed validator, unknown-field rejection, reserved prefix (`protected.*`, `trusted_shell.*`, `builtin.*`, `core.*`, `host.*`, `system.*`, `aiagent.*`) enforcement, CUI-T18 enforcement.
- **`client-theme`** (Phase 2 & 8):
  - `tokens_v2.rs`: Semantic token resolver (`background`, `foreground`, `surface`, `accent`, `border`, `spacing`, `radius`, typography, elevation, density, bounded motion), 4-layer precedence, WCAG AA contrast & Protected Shell floor enforcement, positive-allowlist font & CSS token validation, verified asset reference validator.
  - `recovery.rs` & `safe_start.rs`: Whole-configuration content-addressed LKG ring (`MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE = 3`), Safe Mode, `revocation_tombstones.json`, Extension Bisect, bounded `ddmin` Delta Debugging, per-extension watchdog & resource quotas.
- **`client-core`** (Phase 2, 3, 4, 7):
  - `extension_host.rs`: Contribution Registry, 16 stable Slot IDs (`Shared` / `Exclusive` / `Protected`), Namespace isolation, deterministic slot ordering & overflow/fallback.
  - `compatibility.rs`: SemVer dependency resolver, 11-category conflict detector & deterministic Composition Planner (`INFO / AUTO_RESOLVED / WARNING / USER_DECISION / BLOCKED`), pairwise risk testing.
  - `capability_engine.rs`: Typed Capability Registry, multi-step Action Engine (per-step re-auth, immutable intent binding, `OutcomeUnknown` fencing), Event Bus (static cycle detection + `MAX_EVENT_HOPS = 3` / `MAX_CHAIN_EVENTS = 16`, coalescing, backpressure, visibility-aware suspension), namespaced KV storage (`64 KiB`/ext).
  - `studio.rs`: Studio 2.0 state (generate, CAS patch, preview, diff, conflict diagnostics, approval digest binding, 6 reference sample extensions).
  - `sync.rs`: Desired vs Applied config sync, device overrides, revocation fence, logout purge matrix.
- **`client-view-model`** (Phase 5):
  - `host_projection.rs`: Projects active `CompositionPlan` + `ResolvedThemeV2` into adaptive platform-neutral view models (desktop sidebar -> mobile bottom sheet, toolbar -> overflow, touch alternatives, keyboard/a11y metadata).
  - `html_surface.rs` (R09 `P1-07`): Shared, pure-Rust, CUI-T18-compliant declarative HTML/DOM UI IR v2 renderer for Web, Android WebView, and iOS WKWebView (strict HTML escaping, zero inline `style=`/`on*=`, ARIA roles, `44px` touch targets, `data-action` dispatch, mandatory `[Extension: <displayName>]` provenance chrome on notifications).
- **4 Platform Apps** (Phase 5, 6, 7, 8):
  - `client-render-egui` & `client-app-desktop`: Real `egui` rendering of Theme v2 (fixing `"client_theme"` -> `"client-theme"`), UI IR v2 29 components, 16 slots, Studio 2.0, Extension Manager, Safe Mode.
  - `client-app-web`: Real Rust/WASM DOM rendering via `html_surface.rs` + CSP-safe CSSOM Theme v2 (`cui_t18_guard.rs` updated for v2 manifests while keeping `wasm_guest_enabled = false`), Studio 2.0, Extension Manager, Safe Mode/Bisect.
  - `client-mobile-shell`, `client-app-android`, `client-app-ios`: Shared `html_surface.rs` + CSP-safe CSSOM Theme v2 (fixing Android `mobile.css` `.trusted-shell-bar` `--aiagent-protected-*` and `--v8-color-*` variables), adaptive mobile navigation/bottom sheet, Studio 2.0, Safe Mode.

### 2.2 Python Backend (`backend/`)
- **`backend/migrations/0066_ui_customization_platform_v2.{up,down}.sql`** (`APP_SCHEMA_VERSION = 66`): 7 canonical tables with FORCED RLS + `0064` backfill.
- **`backend/packages/core/src/aiagent_core/ui_customization_v2.py`**: UI IR v2 + `ExprAst` + SemVer 2.0.0 parity validators, Compatibility Engine, Typed Capability Dispatcher, Multi-extension `InMemory` & `Postgres` CAS store, Studio 2.0 generator & CAS patcher (`baseReleaseId` + `expectedBaseArtifactSha256`).
- **`backend/packages/api/src/aiagent_api/ui_customization_v2_routes.py`**: Mounted in `app.py` via minimal 2-line `include_router` (minimizing `#169` merge surface, inheriting all `#169` `UntrustedAdmissionError` & Gateway admission middleware). Legacy `/v1/ui/studio/*` mutating routes also lock `ui_workspace_config_head` to prevent v1/v2 desync.

## 3. Six Reference Production Extensions (Canonical `CapabilityContractV2` IDs — R09 `P0-04`)

| Extension ID | Target Slots | Canonical Capabilities | Approval Tier |
| --- | --- | --- | --- |
| `ext.context-meter` | `chat.header.widgets` | `context.usage.read`, `context.compact.run` | `read`: `never`; `compact`: `user_confirm` |
| `ext.cost-tracker` | `chat.header.widgets` | `usage.summary.read` | `never` |
| `ext.message-translator` | `chat.message.actions`, `chat.message.footer` | `chat.message.translate` | `never` (strict rate/token cap, non-agentic) |
| `ext.quick-prompts` | `composer.actions`, `composer.shortcuts` | `ui.composer.insert`, `chat.messages.send`, `storage.kv.get`, `storage.kv.set` | `insert`/`storage`: `never`; `send`: `user_confirm` |
| `ext.agent-progress` | `workspace.panels` | `agent.task.read` | `never` |
| `ext.custom-home` | `home.layout` (Exclusive), `home.widgets` | `usage.summary.read`, `context.usage.read`, `ui.navigation.open` | `never` |
