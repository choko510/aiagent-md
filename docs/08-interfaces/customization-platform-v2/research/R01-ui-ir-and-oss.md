# R01 Research & Audit: UI IR v1/v2 & Upstream OSS Evaluation

- **Campaign**: AI Customization Platform 2.0
- **Workstream**: R01 (Research & Audit: UI IR v1/v2 & OSS)
- **Repository**: `choko510/aiagent-md`
- **Branch / Base**: `integration/customization-platform-v2` @ `1bf7e4a6d750230467c01ba49348218b3cf7d34b` (PR #168 HEAD)
- **Audit Date**: 2026-12-10
- **Status**: Complete (Research Deliverable — No production code modified)

---

## 1. Executive Summary

The existing **UI IR v1** (`schemaVersion: 1`, catalog `aiagent.basic.v1`) in this repository is a remarkably solid, fail-closed foundation with verified **1:1 Rust/Python parity** across 40 `RejectCode`s, 19 components, 5 action kinds, a strict pre-parse JSON scanner, WCAG 2.1 contrast/Protected Shell theme enforcement, and a bounded coalescing `SurfaceUpdateQueue`.

However, v1 is intentionally minimal: it lacks multi-property data binding, conditional visibility, bounded list repetition, a declarative local/settings state namespace, and granular data-model patching. Those gaps force AI-generated surfaces to either pre-expand repetitive nodes (rapidly hitting the 256-node cap) or round-trip to the backend for trivial UI state changes.

After auditing four upstream OSS projects as of **2026-12-10** (**Google A2UI**, **Vercel `json-render`**, **Microsoft Adaptive Cards**, and **EclipseSource JSON Forms**), we recommend a **design-borrowing-only strategy (zero direct code porting)**:

1. **Preserve 100% UI IR v1 backward compatibility** (`schemaVersion: 1`, `aiagent.basic.v1`, all 19 components, all 5 action kinds, all 40 `RejectCode`s, and all existing parity tests).
2. **Introduce UI IR v2** (`schemaVersion: 2`, catalog `aiagent.rich.v2`) with **10 pruned, non-overlapping cross-platform components** (total 29, all natively renderable in `client-render-egui` across Desktop/iOS/Android/Web without WebView, overlays, or raw media codecs).
3. **Adopt a bounded, pure, non-recursive Expression AST** (borrowing from `json-render`'s `VisibilityCondition` and A2UI's typed functions, while rejecting `eval`, string-template code, regex, and recursion), **RFC 6901 JSON Pointer bindings** separated into `/data` (read-only), `/local` (ephemeral), and `/settings` (persisted), **bounded `repeat`** with a hard global post-expansion node budget (`512`), and a **copy/move-free RFC 6902 `patch_data_model` op**.

---

## 2. Audit of Existing UI IR v1 Implementation

### 2.1 Source Inventory & Cross-Language Parity

| Layer | Exact Repository Path | Role & Verified Facts |
|---|---|---|
| Rust Model & Types | `client-ui-rs/crates/client-ui-model/src/types.rs` (556 LOC) | Defines `SCHEMA_VERSION = 1`, `CATALOG_ID = "aiagent.basic.v1"`, 13 resource/queue constants, 40 `RejectCode` variants, 19 `ComponentKind` variants, 5 `ActionKind` variants, `CanonicalUiSurfaceV1`, `ActionIntentV1`, `StreamPatchOp` (6 ops), `StreamEnvelopeV1`, `ThemeManifestV1`. |
| Rust Strict Scanner | `client-ui-rs/crates/client-ui-model/src/json_scanner.rs` (474 LOC) | Custom recursive-descent JSON scanner (`MAX_JSON_DEPTH = 64`) enforcing pre-parse `262,144`-byte UTF-8 cap, duplicate key rejection (after `\uXXXX` + surrogate-pair decoding), and `NaN`/`Infinity`/float-overflow rejection before `serde_json::Value` allocation. |
| Rust Validator | `client-ui-rs/crates/client-ui-model/src/validator.rs` (2,644 LOC) | Full surface, prop, binding, HTML/Markdown URI, action intent, and theme manifest validator with WCAG 2.1 sRGB luminance contrast calculation and single-parent tree DFS. |
| Rust Stream Queue | `client-ui-rs/crates/client-ui-model/src/queue.rs` (678 LOC) | `SurfaceUpdateQueue` enforcing 16 active surfaces, 32 global queued updates, 30 accepted updates/sec globally, 100 ms (10 Hz) per-surface throttle, snapshot coalescing, strict `seq == last_seq + 1`, `baseRevision` matching, and atomic stage-and-revalidate rollback. |
| Python Backend Validator | `backend/packages/domain/src/aiagent_domain/ui_ir.py` (1,683 LOC) | Mirror implementation of all 40 `RejectCode`s (verified 0-diff against Rust), 19 components, 5 action kinds, strict JSON parsing, semantic validation, theme contrast/protected shell checks, and `SurfaceUpdateQueue`. |
| Backend Integration | `backend/packages/api/src/aiagent_api/ui_spaces_routes.py`, `backend/packages/core/src/aiagent_core/ui_customization.py`, `backend/packages/gateways/src/aiagent_gateways/providers.py` | Enforces `validate_surface` before message persistence and customization artifact staging; enforces `ProposeToolIntent` requires `emit_action_intent` capability; prompts models for `CanonicalUiSurfaceV1`. |
| JSON Schema Contracts | `contracts/ui/v1/{catalog.v1.json, surface.schema.json, theme.schema.json, action-intent.schema.json}` | Draft 2020-12 JSON Schemas pinning v1 structural contracts (`PROVISIONAL` status). |
| Shared Parity Fixtures | `ui-shared/fixtures/ir-v1/{valid_usage_dashboard.json, valid_travel_itinerary_widget.json, valid_themes.json, adversarial_cases.json, stream_patch_cases.json}` | 2 valid surfaces covering all 19 components + 5 actions, 4 built-in themes, **37 adversarial cases** (>=41 assertions), and **6 stream patch scenarios** (`STREAM-01` through `STREAM-06`). |
| Parity Test Suites | `backend/tests/test_ui_ir_v1.py` (544 LOC) & `client-ui-rs/crates/client-ui-model/tests/parity_tests.rs` (703 LOC) | Both suites execute the exact same fixture corpus and generated boundary stress tests (`MAX_DEPTH=16`, `MAX_NODES=256`, `MAX_CHILDREN_PER_NODE=64`, `MAX_STRING_BYTES_UTF8=8192`, `MAX_TABLE_ROWS=500`, `MAX_CHART_POINTS=1000`). |
| Rust egui Renderer | `client-ui-rs/crates/client-render-egui/src/{catalog.rs, binding.rs, theme_bridge.rs, trusted_shell.rs}` | Renders all 19 components via `egui` with `SurfaceRenderer::render_or_fallback`, dot-path `resolve_binding`, and ad-hoc `SurfaceRenderState` maps (`toggles`, `selects`, `text_inputs`, `active_tabs`, `table_pages`). |
| Prior Research Baseline | `docs/08-interfaces/cross-platform-generative-ui-research.md` (366 lines) | Established D1–D6 (data-only IR, egui-first with fallback, Protected Shell, Tier 0/1/2 customization, resource budgets, and Wave 0–5 roadmap). Note: the repo has since progressed to a Rust-first `client-ui-rs` workspace (`client-app-desktop/ios/android/web`) with no `web/src` React app present on this branch. |

### 2.2 Verified v1 Security & Structural Invariants (Must Never Regress)

1. **Fail-Closed Parsing**: `MAX_SNAPSHOT_BYTES_UTF8 = 262,144` enforced *before* JSON parsing; duplicate keys (including escaped keys), `NaN`/`±Infinity`, overflow numbers, and nesting > 64 are rejected deterministically.
2. **Authority & Spoofing Defense**:
   - Rejects client-asserted authority fields (`tenantId`, `userId`, `ownerUserId`, `workspaceId`, `approved`, `approvalGrant`) with `FORBIDDEN_AUTHORITY_CLAIM`.
   - Rejects spoofed protected actions (`ApproveToolIntent`, `RejectToolIntent`, `DisableEmergencyStop`, `EmergencyStop`, `BypassApproval`, `GrantApproval`, `OverrideAuth`) and overlay/z-index props (`layer`, `zIndex`, `overlay`, `trustedOverlay`, `hideStop`, `hideApproval`, `bypassApproval`, `disableStop`) with `SPOOFED_PROTECTED_CONTROL`.
3. **Tree-Only Graph Invariant**: Enforces single-parent tree (rejects cycles `CYCLE_DETECTED`, DAG shared parents `SHARED_PARENT_FORBIDDEN`, dangling refs `DANGLING_NODE_REF`, unreachable nodes `UNREACHABLE_NODE`, missing root `MISSING_ROOT`).
4. **Content & Resource Sanitization**:
   - Rejects NUL, C0/C1 control chars (except `\n`, `\r`, `\t`), and Trojan-Source Bidi controls (`U+202A..202E`, `U+2066..2069`, `U+061C`) while explicitly permitting normal CJK and RTL text.
   - Rejects HTML tags and `on*=` event handlers in all text props (`HTML_INJECTION_FORBIDDEN`).
   - Restricts `Image.props.artifactRef` to opaque `artifact:<id>` refs and `RichText` markdown links to `https://` or `artifact:` schemes only.
   - Rejects dangerous binding keywords (`__proto__`, `prototype`, `constructor`, `process`, `secret`, `token`, `password`, `passwd`, `apikey`, `api_key`, `cookie`, `credential`, `privatekey`, `private_key`).
5. **Protected Shell & Theme Contrast**: Requires `minTextContrastRatio >= 4.5`, `minFocusOutlineWidthPx >= 2.0`, `minProtectedButtonFontSizePx >= 12.0`, `minProtectedButtonOpacity == 1.0`, `allowHideApprovalOrStop == false`, `allowMutateLayoutShell == false`, and verifies WCAG 2.1 contrast ratios across `background`/`surface`/`elevated`.
6. **Transactional Stream Patching**: Patches apply to a cloned candidate JSON surface and pass full `validate_surface` before committing; any failure preserves `last_valid_surface` (LKG rollback) and flags `needs_resync` on sequence gaps.

### 2.3 Structural Gaps in UI IR v1 Motivating v2

| Gap Area | Current v1 Limitation | Concrete Impact on Customization Platform 2.0 |
|---|---|---|
| **Data Binding** | Single `props.binding` string (`^[a-zA-Z][a-zA-Z0-9_]{0,63}(\.[a-zA-Z0-9_]{1,64}){0,7}$`) per node; `binding.rs` only traverses JSON objects (no array indexing, no multi-prop binding, no formatting). | A `Card` cannot bind both `title` and `subtitle`; a `Badge` cannot bind both `label` and `tone`; a `Text` cannot format a numeric currency/percentage without pre-formatting in the backend. |
| **Conditional Visibility** | None. | Generated widgets/dashboards cannot hide empty states, toggle advanced filters, or show conditional warnings based on live state without a server round-trip. |
| **List Repetition** | None (only `Table` rows and `Chart` series accept arrays). | Rendering a list of 12 approval items, tasks, or KPI cards forces the LLM to emit 12× duplicated node subtrees, inflating tokens and hitting `MAX_NODES = 256`. |
| **Local State & Widget Settings** | `SurfaceRenderState` in `catalog.rs` stores ephemeral per-node widget state in separate HashMaps disconnected from `dataModel`; no declarative `settingsSchema` for persistent widgets. | Interactive multi-step forms, client-side tabs/filters, and user-configurable persistent widgets (e.g., "refresh interval", "currency display") have no unified state contract. |
| **Stream Patch Granularity** | `StreamPatchOp::ReplaceDataModel` replaces the *entire* `dataModel` object. | Updating one streaming telemetry counter re-sends the whole `dataModel` (up to 256 KiB). |
| **Component Ergonomics** | 19 primitives cover basics well, but lack KPI `Metric`, `Callout`, `KeyValue`, `Accordion`, `List`, `Slider`, `NumberInput`, `DateTimeInput`, `ChoiceGroup`, and `CodeBlock`. | Agents either abuse `Card`+`Text` (inconsistent mobile/desktop layout) or `TextInput` for numbers/dates (poor validation/UX). |

---

## 3. Upstream OSS Audit (as of 2026-12-10)

### 3.1 Summary Matrix

| Project | Exact Repo URL | Latest Verified Release / Commit (as of 2026-12-10) | License | Adoption Decision | Strategy | Maintenance / Security Risk |
|---|---|---|---|---|---|---|
| **Google A2UI** | `https://github.com/a2ui-project/a2ui` | Spec `v1.0` (Jun 2026); `python/a2ui-core/v0.8.0` & `a2ui-agent-sdk/v0.13.0` (`90f4a8c`, Dec 2026); `v0.13.0+swift` & `cli-v0.6.0` (`f30d0c1`, Dec 2026) | **Apache-2.0** | **Adopt (selective concepts)** | **Design-borrowing only** (no code port) | **Medium**: Very active (releases days ago), but rapid breaking changes across v0.9 → v0.9.1 → v1.0; v1.0 removed `MAX_FUNC_CALL_DEPTH=5` in favor of global depth 50 (#4296) and had ReDoS fixes in `RegexSubset` (#4310). |
| **Vercel `json-render`** | `https://github.com/vercel-labs/json-render` | `v0.23.2` (`c926907`, Nov 18, 2026); Swift renderer added in `v0.23.0` (`6e19a59`), bounded in `v0.23.1` (`5e99a38`) | **Apache-2.0** | **Adopt (core expression/visibility/repeat patterns)** | **Design-borrowing only** (no code port) | **Medium**: Active Vercel Labs project (`0.x` pre-1.0); recent hardening PRs (#411 prototype/copy-growth bounds, #477 child-expansion bounds) prove the exact DoS classes we must statically cap. |
| **Microsoft Adaptive Cards** | `https://github.com/microsoft/AdaptiveCards` | `adaptivecards@3.0.6` (`bae9212`, Apr 7, 2026 — CVE-2026-27212 fix); WinUI3 `uwp-v4.0.1` (`6c84470`, May 2024); Mobile `mobile-v2.9.0` (`86269d4`, Jun 2023) | **MIT** | **Reject (borrow Host Config & FactSet concepts only)** | **Design-borrowing only** (no code port) | **High**: Slow/maintenance-only cadence for mobile & templating (`adaptivecards-templating` 2.3.1 untouched since Sep 2022); recent JS supply-chain CVE (`CVE-2026-27212`); string-based Adaptive Expressions & `data:` SVG URIs expand attack surface. |
| **EclipseSource JSON Forms** | `https://github.com/eclipsesource/jsonforms` | `v3.8.0` (`6075bce`, Jun 16, 2026); `v3.9.0` / `8a80d05` on `main` (late 2026) | **MIT** | **Adopt selectively (Widget Settings Schema & Rule effects)** | **Design-borrowing only** (no code port) | **Low–Medium**: Mature, steady maintenance, MIT-licensed, but web-framework coupled (React/Angular/Vue + AJV + lodash, ~1.17 MB unpacked core) and not portable to Rust/egui. |

---

### 3.2 Detailed Audit: Google A2UI

- **Repository**: `https://github.com/a2ui-project/a2ui` (Spec site: `https://a2ui.org/specification/v1.0-a2ui/`)
- **Latest Versions**:
  - Protocol Specification: **v1.0** (current; v0.9.1 transitional)
  - Python SDKs: `python/a2ui-core/v0.8.0`, `python/a2ui-agent-sdk/v0.13.0`, `python/a2ui-adk/v0.4.0`, `python/a2ui-a2a/v0.5.0` (commit `90f4a8c`, Dec 2026)
  - Swift / CLI: `v0.13.0+swift`, `cli-v0.6.0` (commit `f30d0c1`, Dec 2026)
- **License**: Apache-2.0
- **Key Architecture & Schema Concepts**:
  - **Flat Adjacency List + Surface Separation**: `createSurface`, `updateComponents`, `updateDataModel`, `deleteSurface`. Separates layout structure from data model so backend/tool code can inject deterministic data without routing through the LLM.
  - **Basic Catalog (v1.0)**: 18 components (`Row`, `Column`, `List`, `Card`, `Tabs`, `Modal`, `Divider`, `Text`, `Image`, `Icon`, `Video`, `AudioPlayer`, `Button`, `TextField`, `CheckBox`, `ChoicePicker`, `Slider`, `DateTimeInput`) and 14 typed functions (`formatString`, `formatNumber`, `formatCurrency`, `formatDate`, `pluralize`, `required`, `regex`, `length`, `numeric`, `email`, `openUrl`, `and`, `or`, `not`).
  - **Dynamic Bindings & Functions**: v1.0 prefixes binding keys with `@` (`{"@path": "/reservation/destination"}`, `{"@call": ...}`) and envelope metadata with `@` (`@catalogId`, `@accessibility`, `@metadata`, `@checks`). `updateDataModel` performs JSON Pointer upsert semantics (`value: null` deletes).
  - **Caller Boundary Enforcement**: v1.0 adds bidirectional RPC (`callRendererFunction` / `callAgentFunction`) with explicit `allowedCallers` (`agentOnly`, `rendererOnly`, `rendererOrAgent`) and `requiresUserActivation` gesture gating (enforced in PR #3774/#4336).
  - **Security Lessons from Upstream Changelogs**:
    - `RegexSubset` had to be hardened against catastrophic backtracking (`NESTED_QUANTIFIER` in #4236/#4310).
    - `DirectJsonParser` had to reject out-of-range doubles (`1e400` -> `inf`, #3847) — already solved by our v1 `json_scanner.rs`.
    - v1.0 relaxed `MAX_FUNC_CALL_DEPTH` from 5 to global depth 50 (#4296) — we should keep our much stricter bound (`MAX_EXPR_DEPTH = 4`).
- **Adopt vs. Reject**:
  - **Adopt (Design-Borrow)**: JSON Pointer `updateDataModel` semantics; `List`, `Slider`, `DateTimeInput`, `ChoicePicker` (`ChoiceGroup`) component semantics; `requiresUserActivation` gesture-gating principle for sensitive actions; UAX-31/ASCII strict identifier discipline.
  - **Reject**: Inline/remote catalog negotiation (`@catalogId` mixing), bidirectional arbitrary `callRendererFunction`/`callAgentFunction` RPC, `Modal` overlays, `Video`/`AudioPlayer` raw URL media, `openUrl` function without host mediation, and `regex` function in untrusted expressions (ReDoS vector).
- **Design-Borrowing vs. Code-Porting**: **Design-borrowing only**. A2UI has no Rust/egui renderer, its v1.0 Python/Swift SDKs carry A2A/ADK/RPC abstractions we do not want, and its wire format breaks v1 compatibility without adding security guarantees beyond our own validator.

---

### 3.3 Detailed Audit: Vercel `json-render`

- **Repository**: `https://github.com/vercel-labs/json-render` (Docs: `https://json-render.dev/docs`)
- **Latest Versions**:
  - `v0.23.2` (commit `c926907`, Nov 18, 2026) — Chat stream `CardSpecError` handling (#483).
  - `v0.23.1` (commit `5e99a38`, Nov 15, 2026) — Bounded Swift render tree child expansion & validator issue caps (#477).
  - `v0.23.0` (commit `6e19a59`, Nov 15, 2026) — Swift/SwiftUI renderer + cross-renderer conformance fixtures (#470).
  - `v0.21.3` (commit `c6f73d7`, Oct 23, 2026) — Own-property JSON Pointer hardening & bounded copy growth (#411).
- **License**: Apache-2.0
- **Key Architecture & Schema Concepts**:
  - **Flat Spec Model**: `{ root: string, elements: Record<string, UIElement>, state?: Record<string, unknown> }` where `UIElement` has `type`, `props`, `children`, `visible?`, `repeat?`, `on?`.
  - **6 Declarative Expression Types**: `$state` (RFC 6901 JSON Pointer), `$item` (repeat item field), `$index` (0-based repeat index), `$cond`/`$then`/`$else` (conditional prop), `$template` (`${/path}` interpolation), `$computed` (named app-registered pure function).
  - **Two-Way Form Binding**: `$bindState` and `$bindItem` directly on an input's natural value prop.
  - **Declarative `VisibilityCondition`**: Pure JSON AST supporting truthiness (`{$state: "/p"}`), negation (`not: true`), comparisons (`eq`, `neq`, `gt`, `gte`, `lt`, `lte`), repeat-scoped (`$item`, `$index`), and combinators (`$and`, `$or`, array implicit AND, boolean literal).
  - **Bounded `repeat`**: `{ statePath: "/items" | { "$item": "subitems" }, key?: "id" }` enabling dynamic list rendering across React, Vue, SwiftUI, PDF, and Chat cards.
  - **Streaming (`SpecStream`)**: JSONL stream of RFC 6902 JSON Patch ops (`add`, `replace`, `remove`, `move`, `copy`, `test`) + `diffToPatches`.
- **Adopt vs. Reject**:
  - **Adopt (Design-Borrow)**: Declarative `VisibilityCondition` AST; `repeat` with `$item`/`$index` and stable `key`; `$ref` (JSON Pointer) + `$cond` prop expressions; RFC 6902 `add`/`replace`/`remove` patch subset for `dataModel`; cross-renderer conformance fixtures (matching our existing `ui-shared/fixtures` architecture).
  - **Reject**: Partial/progressive unvalidated rendering of incomplete streamed JSONL lines (we keep atomic snapshot/patch commit + LKG rollback); RFC 6902 `copy` and `move` ops (copy-bomb amplification risk, explicitly patched in #411); `$computed` arbitrary JS host callbacks; free-form `${/path}` template strings (prefer structured `concat` AST to avoid template-injection confusion); `0.x` JS schema/runtime dependency.
- **Design-Borrowing vs. Code-Porting**: **Design-borrowing only**. `json-render` is a JS-ecosystem/Swift monorepo with no Rust or Python core, and its permissive partial-stream model conflicts with our fail-closed pre-parse security posture.

---

### 3.4 Detailed Audit: Microsoft Adaptive Cards

- **Repository**: `https://github.com/microsoft/AdaptiveCards`
- **Latest Versions**:
  - JS SDK: `adaptivecards@3.0.6` (commit `bae9212`, Apr 7, 2026 — security fix for **CVE-2026-27212** in `swiper` peer dependency; previous feature release `adaptivecards@3.04` / `e3dd4fa` May 23, 2024).
  - WinUI3 / C++ WinRT: `uwp-v4.0.1` (`6c84470`, May 23, 2024).
  - Mobile (iOS/Android, Schema 1.6): `mobile-v2.9.0` (`86269d4`, Jun 6, 2023).
  - Templating JS: `adaptivecards-templating@2.3.1` (last published Sep 2022).
- **License**: MIT
- **Key Architecture & Schema Concepts**:
  - **Host Config**: Strict separation between card JSON (semantic tokens like `accent`, `attention`, `default`) and Host Config (host-owned colors, fonts, spacing, action limits).
  - **Card Elements (v1.0–v1.6)**: `TextBlock`, `RichTextBlock`, `ColumnSet`/`Column`, `Container`, `FactSet`, `Image`/`ImageSet`, `Input.*`, `ActionSet`, `Table`, `Carousel`.
  - **Per-Element `fallback`**: Allows graceful degradation (`"drop"` or alternate element) when a host lacks a newer component.
  - **Templating (`$data`, `$when`)**: Backed by `adaptive-expressions`, a full string-parsed expression language supporting `${...}` interpolation and dozens of built-in functions.
- **Adopt vs. Reject**:
  - **Adopt (Design-Borrow)**: `FactSet` -> our `KeyValue` component; `Host Config` authority model (already aligned with our `ThemeManifestV1` + `ProtectedShell`); explicit forward-compatibility fallback semantics.
  - **Reject**: Adaptive Cards JSON schema, SDKs, `adaptive-expressions` string parser (large parsing/DoS surface), `Action.OpenUrl` / `Action.ShowCard` / `Action.Execute`, inline `data:image/svg+xml` URIs (XSS/parser risk), and unmaintained mobile/templating packages.
- **Design-Borrowing vs. Code-Porting**: **Reject code porting entirely** due to maintenance stagnation on mobile/templating, JS supply-chain exposure (`CVE-2026-27212`), and mismatch with our Rust-first architecture.

---

### 3.5 Detailed Audit: EclipseSource JSON Forms

- **Repository**: `https://github.com/eclipsesource/jsonforms` (Docs: `https://jsonforms.io/docs/uischema/rules`)
- **Latest Versions**:
  - Latest GitHub Release: `v3.8.0` (commit `6075bce`, Jun 16, 2026) — AJV `^8.18.0`, Angular 20–22, `separateReadonlyFromDisabled`, `oneOf` improvements.
  - Latest on `main`: `v3.9.0` / `v3.9.0-alpha.1` (commit `8a80d05`, late 2026).
- **License**: MIT
- **Key Architecture & Schema Concepts**:
  - **Two-Schema Separation**: Data Schema (JSON Schema defining types, defaults, constraints) vs. UI Schema (`VerticalLayout`, `HorizontalLayout`, `Group`, `Categorization`/`Category`, `Control` referencing `#/properties/...` via JSON Pointer).
  - **Declarative `Rule` System**: Attaches `effect: SHOW | HIDE | ENABLE | DISABLE` driven by `SchemaBasedCondition` (`{ scope, schema, failWhenUndefined? }`).
  - **Renderer Tester Registry**: Priority-ranked predicate functions (`rankWith`) pick the best widget for a field.
- **Adopt vs. Reject**:
  - **Adopt (Design-Borrow)**: Clean separation of **Widget Settings Data Schema** (`settingsSchema`) from UI layout for persistent user-configurable widgets; `SHOW`/`HIDE` (via `visible`) and `ENABLE`/`DISABLE` (via `disabled` expression) rule effects; `failWhenUndefined` fail-closed semantics (missing paths evaluate falsy, never throw).
  - **Reject**: Full JSON Schema Draft-07/2020-12 runtime evaluation (`AJV`) inside untrusted surfaces (ReDoS via `pattern`, `$ref` resolution bombs, `oneOf`/`anyOf` combinator complexity) and web-framework-coupled JS packages.
- **Design-Borrowing vs. Code-Porting**: **Design-borrowing only**. Borrow the flat `settingsSchema` pattern for persistent widget configuration; implement validation natively in Rust (`client-ui-model`) and Python (`aiagent_domain/ui_ir.py`).

---

## 4. UI IR v2 Architecture & Concrete Design Recommendations

### 4.1 Strict v1 Backward Compatibility Contract

1. **Dual-Version Dispatch**:
   - `schemaVersion: 1` with `catalog: "aiagent.basic.v1"` routes to the **unchanged v1 validator** (`validate_surface_v1`). All 37 adversarial fixtures, 6 stream patch scenarios, 2 valid v1 surfaces, and all 40 `RejectCode`s remain 100% green without modification.
   - `schemaVersion: 2` with `catalog: "aiagent.rich.v2"` routes to the **v2 validator** (`validate_surface_v2`), which accepts a strict superset of v1 components and actions.
2. **Preserved v1 Surface Vocabulary**:
   - **All 19 v1 components preserved verbatim**: `Text`, `RichText`, `Column`, `Row`, `Grid`, `Divider`, `Card`, `Image`, `Badge`, `Progress`, `Table`, `Chart`, `Button`, `Toggle`, `Select`, `TextInput`, `Form`, `Tabs`, `Error`.
   - **All 5 v1 action kinds preserved verbatim**: `LocalSelect`, `LocalToggle`, `ReadProjection`, `SubmitForm`, `ProposeToolIntent`.
   - **One additive v2 action kind**: `LocalSetState` (mutates `/local/...` only; never triggers backend side effects or approval flows).
3. **Internal Normalization (`upgrade_v1_to_v2`)**:
   - After `validate_surface_v1` succeeds, `client-ui-model` can losslessly lift `CanonicalUiSurfaceV1` into `CanonicalUiSurfaceV2` (mapping `dataModel` to `/data`, converting dot-path `props.binding: "a.b"` to `{"$ref": "/data/a/b"}`, and leaving `visible`/`repeat`/`settingsSchema` as `None`). This lets `client-render-egui` maintain **one** rendering pipeline while keeping strict wire-level v1/v2 validation parity.

---

### 4.2 Proposed UI IR v2 Component Catalog (`aiagent.rich.v2`)

Total components: **29** (19 preserved v1 + **10 new v2**). Every new component is chosen for high AI-customization utility and direct, lightweight native rendering in `egui` on Desktop, iOS, Android, and Web without WebViews or external codecs.

#### New v2 Components (10 Additions)

| # | Kind | Category | Allows Children | Required Props | Optional Props | Cross-Platform `egui` Rationale |
|---|---|---|---|---|---|---|
| 20 | `Metric` | display | No | `label`, (`value` or `binding`) | `unit`, `delta`, `deltaTone` (`neutral\|positive\|negative`), `caption` | Native KPI tile for usage/cost/RAM/latency dashboards; eliminates fragile nested `Card`+`Text` layouts. |
| 21 | `Callout` | feedback | No | `message`, `tone` (`info\|success\|warning\|danger`) | `title`, `dismissible` (local-only) | Semantic banner distinct from fatal `Error`; maps cleanly to theme `info`/`warning`/`danger`/`success` tokens. |
| 22 | `KeyValue` | data | No | `items` (1..64 `{key, value, tone?}`) or `binding` | `layout` (`stacked\|inline`), `dividers` | Borrowed from Adaptive Cards `FactSet`; far more readable than `Table` on narrow iOS/Android viewports. |
| 23 | `Accordion` | container | Yes (1:1 with `sections`) | `sections` (1..16 `{id, title, defaultOpen?}`) | `allowMultiple`, `actionId` | Mirrors `Tabs` child-count invariant (`sections.len() == children.len()`); uses `egui::CollapsingHeader`. |
| 24 | `List` | layout | Yes | *(none; supports `repeat`)* | `gap`, `dividers`, `emptyText`, `maxVisibleItems` | Semantic repeat host for dynamic item lists with built-in empty state and divider lines. |
| 25 | `Slider` | interactive | No | `label`, `min`, `max` | `step`, `value`, `bind`, `actionId`, `unit`, `disabled` | Borrowed from A2UI; maps 1:1 to `egui::Slider` for numeric tuning (temperature, budget, zoom). |
| 26 | `NumberInput` | interactive | No | `label` | `value`, `min`, `max`, `step`, `unit`, `bind`, `actionId`, `disabled` | Avoids string-to-number parsing errors in `TextInput`; maps to `egui::DragValue` / numeric `TextEdit`. |
| 27 | `DateTimeInput` | interactive | No | `label`, `mode` (`date\|time\|datetime`) | `value` (ISO-8601), `min`, `max`, `bind`, `actionId`, `disabled` | Borrowed from A2UI; strict ISO-8601 string validation (no locale-ambiguous date strings). |
| 28 | `ChoiceGroup` | interactive | No | `label`, `mode` (`single\|multi`), `options` (1..32) | `value` / `values`, `bind`, `actionId`, `orientation` (`vertical\|horizontal`), `disabled` | Radio (`single`) / Checkbox (`multi`) group; much better touch ergonomics on mobile than dropdown `Select`. |
| 29 | `CodeBlock` | display | No | `code` or `binding` | `language` (allowlisted tag, <=32 chars), `copyable` (bool), `maxLines` (1..200) | Safe monospace display for JSON/SQL/shell snippets with copy button; avoids `RichText` markdown injection edge cases. |

#### Explicitly Pruned / Rejected Component Candidates

- **Layout duplicates (`Stack`, `Box`, `VStack`, `HStack`, `Flex`, `Container`, `Spacer`)**: Redundant with `Column`, `Row`, `Grid`, `Card`, and `gap`/`padding` tokens.
- **Typography duplicates (`Heading`, `Paragraph`, `Label`)**: Already covered by `Text.props.variant` (`heading`, `subheading`, `body`, `caption`, `code`, `muted`).
- **Overlay / Chrome spoofing (`Modal`, `Dialog`, `Drawer`, `Popover`, `TooltipOverlay`, `Toast`)**: **Strictly forbidden** to preserve Protected Shell non-spoofing invariants (generated surfaces must never draw over Approval dialogs or Emergency Stop).
- **Unsafe Media / Embedded Code (`Video`, `AudioPlayer`, `WebView`, `Iframe`, `Canvas`, `SvgPath`)**: Rejected due to codec/GPU/egress/sandbox attack surface; media stays limited to opaque `artifact:` `Image`.
- **Raw External Links (`Link` with arbitrary `href`)**: Rejected to prevent phishing/autofetch; external navigation remains host-mediated.

---

### 4.3 Data Binding & 3-Namespace State Model

UI IR v2 replaces v1's single `props.binding` string with typed **Dynamic Values** over **RFC 6901 JSON Pointers** (strictly matching `^/(data|local|settings)(/[A-Za-z0-9_-]{1,64}){0,7}$`, max 256 UTF-8 bytes, own-property lookup only, rejecting all `FORBIDDEN_BINDING_KEYWORDS` and any `..` or `~` escape tricks).

| Namespace | Path Prefix | Mutability | Authority / Persistence |
|---|---|---|---|
| **Projection Data** | `/data/...` | **Read-only** from UI | Host-injected from authorized backend projections (e.g., usage, runs, tasks). UI actions can never write `/data/...`; updated only via `Snapshot` or `patch_data_model` from host. |
| **Local Ephemeral State** | `/local/...` | **Read/Write** via `bind` or `LocalSetState` | Client-only ephemeral UI state (active filters, form drafts, expanded accordions, selected rows). Cleared on surface close or account switch. Max **64 KiB** UTF-8. |
| **Widget Settings** | `/settings/...` | **Read/Write** via `bind` (validated against `settingsSchema`) | Persistent, non-secret user preferences for Tier 1 persistent widgets (e.g., `/settings/refreshIntervalSec`). Validated against `settingsSchema` (flat object, max **32** keys, primitive types `string\|number\|integer\|boolean\|enum` only, no `$ref`, no regex `pattern`, max **16 KiB** UTF-8) and saved via host CAS broker. |

#### Dynamic Value Forms (Allowed in Any Data-Bindable Prop)

```json
// 1. Static literal (exact v1 compatibility)
"text": "API Usage"

// 2. JSON Pointer read binding
"text": { "$ref": "/data/usage/monthlyLabel" }

// 3. Repeat-scoped item field or index (valid ONLY inside a repeat subtree)
"text": { "$item": "title" }
"label": { "$index": true }

// 4. Bounded pure expression AST
"tone": {
  "$expr": {
    "op": "if",
    "cond": { "op": "gte", "args": [{ "$ref": "/data/usage/pct" }, 90] },
    "then": "danger",
    "else": "success"
  }
}
```

Two-way form inputs (`Toggle`, `Select`, `TextInput`, `Slider`, `NumberInput`, `DateTimeInput`, `ChoiceGroup`) accept `props.bind: "/local/..." | "/settings/..."` (attempting to bind `/data/...` fails validation with `UNSAFE_STATE_WRITE_PATH`).

---

### 4.4 Bounded Expression AST (`ExprAst`)

To provide expressive conditional UI without ever introducing a Turing-complete language, string parser, or `eval`, v2 defines a **strictly typed, total, pure, non-recursive JSON AST**:

- **Zero Dynamic Execution**: No `eval`, no JS/Lua/WASM, no string expression parsing (unlike Adaptive Expressions), no `regex` (avoids ReDoS seen in A2UI #4310), no user-defined functions, no recursion, no prototype/property-chain traversal.
- **Allowed Operators (15 Pure Ops)**:
  - **Comparison**: `eq`, `neq`, `gt`, `gte`, `lt`, `lte` (2 args; numeric comparisons require finite numbers, else `false`).
  - **Boolean**: `and`, `or` (1..8 args, short-circuiting), `not` (1 arg).
  - **Null / Empty**: `exists` (1 arg -> bool), `isEmpty` (1 arg -> bool for null/`""`/`[]`/`{}`), `coalesce` (2..4 args -> first non-null).
  - **Conditional**: `if` (`cond`, `then`, `else`).
  - **Pure Formatting / Bounds**: `concat` (2..8 args -> string, output hard-capped at `MAX_STRING_BYTES_UTF8`), `formatNumber` (`value`, `decimals: 0..6` -> string), `clamp` (`value`, `min`, `max` -> finite number), `len` (1 arg: string UTF-8 char count or array length -> int).
- **Fail-Closed Semantics**:
  - Missing JSON Pointer paths evaluate to `null` (never throw; comparisons against `null` return `false`, matching JSON Forms `failWhenUndefined` safety).
  - Static validation enforces `MAX_EXPR_DEPTH = 4`, `MAX_EXPR_NODES = 16`, and `MAX_EXPRS_PER_SURFACE = 128`.
  - Runtime evaluation enforces a hard per-frame fuel cap (`MAX_EXPR_OPS_PER_RENDER = 2,048`); exceeding it aborts evaluation and falls back safely.

---

### 4.5 Conditional Visibility & Bounded Repeat

1. **Conditional Visibility (`node.visible`) & Conditional Disabled (`props.disabled`)**:
   - Any `UiNodeV2` *except `root`* may declare `"visible": true | false | { "$ref": "..." } | { "$item": "..." } | { "$expr": ExprAst }`.
   - If `visible` evaluates to falsy (`false` or `null`), the node and its subtree are skipped during layout/render (and its inputs are excluded from `SubmitForm` payload collection).
   - Interactive controls may similarly bind `props.disabled` to a boolean literal or boolean `ExprAst` (covering JSON Forms' `ENABLE`/`DISABLE` rules cleanly).
2. **Bounded Repeat (`node.repeat`)**:
   - Permitted **only** on container kinds `Column`, `Row`, `Grid`, `List`.
   - Shape:
     ```json
     "repeat": {
       "source": { "$ref": "/data/approvals" },
       "key": "id",
       "maxItems": 32
     }
     ```
     (`source` may also be `{ "$item": "subitems" }` for one level of nested repeat).
   - **Hard Anti-Amplification Limits** (directly addressing the amplification vector fixed in `json-render` #477):
     - `MAX_REPEAT_NESTING = 2` (validated statically on the template tree).
     - `MAX_REPEAT_ITEMS_PER_NODE = 64` (`repeat.maxItems` must be `1..=64`; default `64`).
     - `MAX_EXPANDED_NODES_TOTAL = 512`: Global counter across the entire surface during expansion/render. If `static_nodes + expanded_repeat_nodes > 512`, validation rejects static overflows with `REPEAT_EXPANSION_LIMIT_EXCEEDED` and runtime truncates with an inline truncation notice (never allocating unbounded widget trees).
     - All `$item` / `$index` references outside a `repeat` ancestor are rejected statically at validation time.

---

### 4.6 Diff / Patch Protocol v2

Keep the exact v1 transactional `StreamEnvelope` (`snapshot` | `patch`, monotonic `seq == last_seq + 1`, strict `baseRevision == current_revision`, `revision > current_revision`, atomic stage-and-revalidate, LKG rollback) and all **6 v1 `StreamPatchOp`s**:
- `replace_data_model`, `set_fallback_text`, `update_node_props`, `replace_node`, `upsert_node`, `remove_node`.

Add **3 bounded v2 ops**:
1. `patch_data_model`: Accepts `patches: [{ op: "add" | "replace" | "remove", path: "/data/..." | "/local/...", value?: ... }]`.
   - **Explicitly forbids `copy` and `move`** (eliminates RFC 6902 exponential copy-bomb DoS).
   - Hard cap: `MAX_DATA_PATCH_OPS_PER_FRAME = 64`; every `path` validated against the safe JSON Pointer allowlist; resulting `dataModel` re-checked against `MAX_DATA_MODEL_BYTES_UTF8 = 262,144`.
2. `upsert_action` / `remove_action`: Allows updating surface actions incrementally without re-sending the entire snapshot (subject to `MAX_ACTIONS = 64` and full action/node `actionId` referential re-validation).

---

### 4.7 Fail-Closed Resource Budgets & New v2 `RejectCode`s

#### Budget Table (v1 Preserved + v2 Additions)

| Limit Constant | v1 Value | v2 Value | Enforcement Point |
|---|---:|---:|---|
| `MAX_SNAPSHOT_BYTES_UTF8` | 262,144 | **262,144** (unchanged) | Pre-parse byte cap |
| `MAX_NODES` (template nodes) | 256 | **256** (unchanged) | Surface validator |
| `MAX_EXPANDED_NODES_TOTAL` *(new)* | N/A | **512** | Repeat validator & renderer |
| `MAX_DEPTH` | 16 | **16** (unchanged) | Tree DFS |
| `MAX_CHILDREN_PER_NODE` | 64 | **64** (unchanged) | Node validator |
| `MAX_STRING_BYTES_UTF8` | 8,192 | **8,192** (unchanged) | Recursive value scanner |
| `MAX_DATA_MODEL_BYTES_UTF8` | 262,144 | **262,144** (unchanged) | Surface & patch validator |
| `MAX_LOCAL_STATE_BYTES_UTF8` *(new)* | N/A | **65,536** (64 KiB) | Local state broker |
| `MAX_SETTINGS_BYTES_UTF8` *(new)* | N/A | **16,384** (16 KiB) | Settings validator |
| `MAX_SETTINGS_KEYS` *(new)* | N/A | **32** | Settings schema validator |
| `MAX_TABLE_ROWS` / `MAX_CHART_POINTS` | 500 / 1,000 | **500 / 1,000** (unchanged) | Component validator |
| `MAX_ACTIONS` | 64 | **64** (unchanged) | Surface validator |
| `MAX_EXPR_DEPTH` *(new)* | N/A | **4** | Expression AST validator |
| `MAX_EXPR_NODES` *(new)* | N/A | **16** | Expression AST validator |
| `MAX_EXPRS_PER_SURFACE` *(new)* | N/A | **128** | Surface validator |
| `MAX_EXPR_OPS_PER_RENDER` *(new)* | N/A | **2,048** | Runtime evaluator fuel |
| `MAX_REPEAT_NESTING` *(new)* | N/A | **2** | Tree DFS |
| `MAX_REPEAT_ITEMS_PER_NODE` *(new)* | N/A | **64** | Repeat validator & renderer |
| `MAX_PATCH_OPS_PER_FRAME` *(new)* | unbounded array | **64** | Stream patch validator |
| Queue limits (surfaces / queued / global/s / per-surface ms) | 16 / 32 / 30 / 100 | **16 / 32 / 30 / 100** (unchanged) | `SurfaceUpdateQueue` |

#### Additive v2 `RejectCode`s (Preserving All 40 v1 Codes)

1. `EXPR_INVALID_AST` — Unknown operator, wrong arity, invalid operand type, or `$item`/`$index` outside a `repeat` scope.
2. `EXPR_DEPTH_EXCEEDED` — Expression AST nesting > `MAX_EXPR_DEPTH` (4).
3. `EXPR_BUDGET_EXCEEDED` — Expression node count > 16 or total expressions per surface > 128.
4. `REPEAT_NESTING_EXCEEDED` — Nested `repeat` depth > `MAX_REPEAT_NESTING` (2) or `repeat` placed on a non-repeatable component.
5. `REPEAT_EXPANSION_LIMIT_EXCEEDED` — Static or expanded repeat count exceeds `MAX_REPEAT_ITEMS_PER_NODE` (64) or `MAX_EXPANDED_NODES_TOTAL` (512).
6. `UNSAFE_STATE_WRITE_PATH` — Two-way `bind` or `LocalSetState` targets `/data/...` or an invalid/forbidden JSON Pointer.
7. `INVALID_SETTINGS_SCHEMA` — Malformed `settingsSchema`, unsupported JSON Schema keywords (`$ref`, `pattern`, combinators), or > 32 keys.
8. `PATCH_OPS_LIMIT_EXCEEDED` — Stream patch frame exceeds 64 ops or uses forbidden `copy`/`move` RFC 6902 operations.

---

## 5. Recommended Implementation Sequence for Campaign 2.0

1. **Contract Freeze (`contracts/ui/v2/`)**: Author `catalog.v2.json`, `surface.v2.schema.json`, `expr.v2.schema.json`, and `settings.v2.schema.json` while leaving `contracts/ui/v1/` untouched.
2. **Dual-Language Parity Core**: Implement `schemaVersion: 2` validation, `ExprAst` evaluator, `upgrade_v1_to_v2`, and the 8 additive `RejectCode`s in both `client-ui-rs/crates/client-ui-model` and `backend/packages/domain/src/aiagent_domain/ui_ir.py`.
3. **Shared Conformance Corpus (`ui-shared/fixtures/ir-v2/`)**: Add v2 valid surfaces (covering all 29 components, `visible`, `repeat`, `ExprAst`, `settingsSchema`), adversarial cases for every new `RejectCode` (including copy-bomb patches, repeat multiplication bombs, `/data` write attempts, and expression depth > 4), and cross-check 1:1 parity in Rust (`parity_tests.rs`) and Python (`test_ui_ir_v2.py`).
4. **Renderer Upgrade (`client-render-egui`)**: Implement the 10 new v2 components, unified `/data` + `/local` + `/settings` store, bounded `repeat` expansion, and `ExprAst` evaluation inside `SurfaceRenderer` while retaining zero-regression fallback rendering for v1 surfaces.
