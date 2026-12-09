# R02 Research & Audit: Extension Host, Contribution Points, Slots & Namespaces

> **Campaign:** AI Customization Platform 2.0  
> **Workstream:** R02 — Extension Host, Contribution Points, Slots & Namespaces  
> **Date:** 2026-12-10  
> **Branch / Base:** `integration/customization-platform-v2` (base PR #168 HEAD `1bf7e4a6d750230467c01ba49348218b3cf7d34b`)  
> **Status:** Research & Contract Proposal (No production code modified in R02)

---

## 1. Executive Summary

This report audits the existing Rust-first cross-platform client (`client-ui-rs`) on PR #168, evaluates three upstream open-source extension host architectures (**VS Code**, **Eclipse Theia**, and **Shopify Remote DOM / Checkout UI Extensions**), and defines the concrete **Extension Host & Slot Contract v2** and **Extension Manifest v2** for AI Customization Platform 2.0.

Key conclusions:

1. **Strong existing security baseline:** `client-ui-rs` already enforces a fail-closed `TrustedShellViewModel` (`TRUSTED_SHELL_Z_INDEX = 10_000`, `GENERATED_SURFACE_MAX_Z_INDEX = 1_000`), immutable `ProtectedPalette::BUILTIN` (WCAG $\ge 4.5:1$), `CuiT18Policy` (zero runtime guest WASM, zero `eval`/inline `<script>`/inline `style=`), bounded `CanonicalUiSurfaceV1` validation (`aiagent.basic.v1`, 19 components, 5 action kinds), and Safe-Start / LKG crash-loop recovery (`MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE = 3`).
2. **Primary architectural gap:** Current shell navigation (`PrimarySection`, `NavDestination`, `RightPanel`, `WorkspaceTab`, `ConsoleSubTab`) and rendering hosts (`client-render-egui`, `client-app-web`, `client-mobile-shell`) are closed, hardcoded enums with no declarative slot registry, no multi-extension composition/tie-breaking, no exclusive-layout ownership protocol, and no namespace isolation across extensions.
3. **Recommended synthesis:** Borrow **VS Code's** declarative `contributes` + `activationEvents` + `when`-context model, **Eclipse Theia's** typed shell-area registry (strictly rejecting unrestricted shell disposal/mutation), and **Shopify Remote DOM / Checkout UI Extensions'** target-scoped capabilities + zero-DOM-selector declarative host rendering. Do **not** port JS/TS runtime code or permit arbitrary client-side script/WASM execution (preserving CUI-T18).
4. **Concrete contract:** Standardize **16 stable Slot IDs** partitioned into **Shared**, **Exclusive**, and **Protected** (host-only) classes, with deterministic 6-key tie-breaking, per-platform item caps, strict host mutation verbs (`append`, `insert`, `move`, `hide`, `replace` on non-protected targets only), and full namespace isolation (`extension_id`, node/command/route/state/storage/event IDs) in **Extension Manifest v2**.

---

## 2. Existing Codebase Audit (`client-ui-rs`)

### 2.1 Crate-by-Crate Audit

| Crate / File | Current Architecture & Key Symbols | Security / Layout Invariants Observed | Extension Host v2 Gaps |
|---|---|---|---|
| `client-core/src/navigation.rs` | `PrimarySection` (9 variants: `Home`, `PersonalChat`, `Space`, `Activity`, `Studio`, `Console`, `Ntlint`, `Marketplace`, `Device`), `ComposerPlacement` (`Centered` / `Bottom`), `RightPanel` (6 variants: `Closed`, `Thread`, `Notes`, `Artifacts`, `RunsApprovals`, `BrowserObserve`), `HistoryOverlayState` (`HISTORY_HOVER_DELAY_MS = 200`), `NavigationState`. | Clean state transitions (`transition_home_to_chat`, `select_space`, `purge`). | Closed Rust enums cannot represent extension-contributed routes (`app.routes`) or custom panels (`workspace.panels`). |
| `client-core/src/studio.rs` | `StudioPackageKind` (`ClientTheme`, `ClientUi`, `EphemeralReply`), `StudioReleaseStatus`, `StudioDraft`, `StudioReleaseRecord`, `StudioState` (`wasm_enabled: false`, `revocation_epoch`, `active_theme_release`, `lkg_theme_release`, `active_widget_releases`, quarantine/revoke lists). | CUI-T18 fail-closed (`wasm_enabled` pinned `false`), `MAX_STUDIO_REPAIR_ATTEMPTS = 3`, explicit approval + SHA-256 digest verification before persist, reauth required for LKG rollback. | `active_widget_releases` is a flat `Vec` with no slot binding, no `Exclusive` vs `Shared` conflict resolution, and no manifest v2 schema. |
| `client-core/src/product_workspace.rs` | `ConsoleSubTab` (11 sub-tabs), `WorkspaceTab` (5 tabs: `Console`, `Settings`, `Marketplace`, `Installed`, `Multimodal`), `SafeStartState` (`MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE = 3`, `trigger_emergency_reset`), `LegacyUrlRoute` / `parse_legacy_url_query`, `WorkspaceOperationIntent` (27 typed intents), `PendingWorkspaceConfirmation::verify_integrity`. | Fail-closed secret-key filter (`json_contains_secret_key`), constant-time SHA-256 confirmation verification bound to `session_epoch` + `request_generation`, `is_safe_id` route sanitizer. | No extension slot registry in `ProductWorkspaceState`; `LegacyUrlRoute` only parses fixed query keys (`tab`, `sub`, `chat`, `space`, `channel`, `task`). |
| `client-core/src/reducer.rs` | Root `AppState` (10 sub-states: `session`, `navigation`, `chat`, `activity`, `browser_observe`, `studio`, `idempotency`, `sse`, `active_theme`, `workspace`) and unified `Action` enum. | Single-source-of-truth unidirectional reducer; `session_epoch` and `revocation_epoch` guards on async/SSE actions. | No `ExtensionHostState` sub-state or typed extension lifecycle / slot mutation / command dispatch actions. |
| `client-view-model/src/shell.rs` | `V8ShellViewModel` shared across Windows `egui`, Web Rust DOM, Android WebView+JNI, iOS WKWebView+FFI. Contains `LayoutFormFactor`, `SpaceRailOrientation::LeftVertical`, `MobileNavigationLayout`, `NavDestination`, `NavRailViewModel`, `HistoryOverlayViewModel`, `TimelineViewModel` (with $O(\log N)$ `compute_virtual_window`), `ComposerViewModel` (`ImeCompositionGuard`), `RightPanelViewModel` (`BrowserObservationState`), `ShellActionIntent`. | Top-horizontal server rail is unrepresentable at the type level (`SpaceRailOrientation::LeftVertical`); fail-closed `BrowserObservationState` drops frame bytes on `Stale`/`PrivacyBlocked`/`Revoked`/`TakeoverActive`; CJK IME guard (`VK_PROCESSKEY = 229`, Safari 50ms window). | No projected slot containers (`ProjectedSlot<T>`) on `V8ShellViewModel` for `navigation.items`, `chat.header.*`, `composer.*`, `home.*`, `workspace.*`, `command.palette`, or `mobile.bottom_navigation`. |
| `client-view-model/src/surface.rs` | `ProjectedSurface`, `ProjectedNode`, `ProjectedProps` (19 `ComponentKind`s), `ProjectedActionBinding` (5 `ActionKind`s), `SemanticRole` (18 WAI-ARIA/AccessKit roles), `project_surface`, `resolve_binding`. | Clamps surface `z_index` via `TrustedShellViewModel::clamp_generated_surface_z_index(100)`; cycle detection (`visited`) and dangling child checks; safe binding path validation. | `ProjectedSurface` lacks `extension_id` provenance, target `slot_id`, and namespace-prefixed node/action validation. |
| `client-view-model/src/trusted_shell.rs` | `TRUSTED_SHELL_Z_INDEX = 10_000`, `GENERATED_SURFACE_MAX_Z_INDEX = 1_000`, `TRUSTED_SHELL_MIN_HEIGHT_PX = 44.0`, `ReservedRegionContract`, `TrustedAuthStatus`, `TrustedApprovalBanner`, `EmergencyStopControl`, `SafeStartBannerViewModel`, `BrowserTakeoverBanner`, `TrustedShellViolation`, `TrustedShellViewModel`. | `enforce_invariants` & `verify_invariants` pin Z-order, `ReservedEdge::Top`, opacity `1.0`, `allow_hide_approval_or_stop = false`, `allow_mutate_layout_shell = false`, WCAG contrast $\ge 4.5:1$, focus outline $\ge 2.0\text{px}$, button font $\ge 12.0\text{px}$, Emergency Stop min hit `140x32px`. | Does not yet explicitly model a **Permission Badges** strip (`trusted_shell.permission_badges`) for active extension capability disclosure, nor a formal `ProtectedSlotId` deny-list check in the slot host. |
| `client-render-egui/src/trusted_shell.rs` | `TrustedShellChrome::render` renders Auth status, Emergency Stop, and Pending Approval Banner using `ProtectedShellInvariants` & `ProtectedPalette::BUILTIN`. | Directly returns rendered `Rect` hit bounds (`rendered_stop_rect`, `rendered_approval_rect`, `rendered_auth_rect`) for automated overlap/visibility regression tests. | Needs extension permission badge rendering inside `TrustedShellChrome` when extensions with non-default capabilities are active. |
| `client-render-egui/src/catalog.rs` | `SurfaceRenderer::render_or_fallback`, `SurfaceRenderState`, `RenderOutput`. Renders all 19 `ComponentKind`s with depth cap (`< 16`), cycle guard, and fail-closed `render_fallback`. | Fail-closed fallback card with `SAFE FALLBACK (<RejectCode>)` badge on any validation error; monotonic idempotency keys for emitted `ActionIntentV1`. | `SurfaceRenderState` keys widget state (`toggles`, `selects`, `text_inputs`, `active_tabs`) by bare `node_id` rather than namespaced `<extension_id>:node:<local_id>`, creating cross-extension state collision risk if multiple surfaces share a view. |
| `client-app-web/src/cui_t18_guard.rs` | `CuiT18Policy`, `WasmSourceKind`, `CuiT18Violation`, `DEFAULT_ALLOWED_STATIC_WASM_PATHS`, `MAX_BOOTSTRAP_GLUE_LINES = 120`. | Rejects runtime guest WASM bytes, `blob:`/`data:` WASM, `wasm_guest_enabled`, `eval`/`new Function`, `<script>`/`<iframe>`/`<object>`/`<embed>`, inline `on*=`, and inline `style=` (`script-src 'self' 'wasm-unsafe-eval'; style-src 'self'`). | `verify_studio_package_kind` currently allowlists only `"client-theme" | "client-ui" | "ephemeral-reply"`; must be extended carefully for declarative v2 extension manifests (never permitting executable JS/WASM). |
| `client-app-web/src/workspace_hub.rs` & `workspace/mod.rs` | `workspace_hub.rs` re-exports `crate::workspace::*`; `render_workspace_hub_html` renders Settings, 11-subtab Console, Marketplace/Installed, and Multimodal tabs. | Strictly CSP-compliant HTML generation, `escape_html` on all dynamic text, SHA-256 intent confirmation dialog, Safe-Start warning banner. | Hardcoded 4-tab bar and static Settings/Console body; no slot mount points for `settings.sections`, `workspace.panels`, or `workspace.dashboard`. |
| `client-mobile-shell/src/navigation.rs` & `client-ui-model/src/types.rs` | Mobile layout invariant validator (`MIN_SPACE_RAIL_WIDTH_PX = 64.0`, iOS `44pt`, Android `48dp`, MobileWeb `44px`, `TopHorizontalServerRailForbidden`). `client-ui-model` defines `SCHEMA_VERSION = 1`, `CATALOG_ID = "aiagent.basic.v1"`, 40 `RejectCode`s, and hard resource caps (`MAX_NODES = 256`, `MAX_DEPTH = 16`, `MAX_ACTIVE_SURFACES = 16`). | Fail-closed geometry & tap-target enforcement; strict JSON scanner rejecting duplicate keys and non-finite numbers. | Needs `mobile.bottom_navigation` slot integration that preserves the Discord-style left vertical Space rail and minimum tap-target dimensions (`44pt`/`48dp`/`44px`). |

---

## 3. Upstream OSS Extension Host Architecture Research

All three upstream architectures were audited as **design-borrowing references only**. No source code is ported directly into `client-ui-rs`.

### 3.1 Visual Studio Code (Extension Host & Contribution Points)

- **Repository / Docs:**
  - Repo: `https://github.com/microsoft/vscode`
  - Extension Anatomy: `https://code.visualstudio.com/api/get-started/extension-anatomy`
  - Contribution Points Reference: `https://code.visualstudio.com/api/references/contribution-points`
  - Source Code Organization: `https://github.com/microsoft/vscode/wiki/Source-Code-Organization`
- **Version / Tag Audited:** `v1.109` (Jan 2026 release notes introducing `chatSkills` contribution point) through `v1.149.0` / `main` (2026)
- **License:** MIT (`LICENSE.txt`)
- **Key Files & Patterns:**
  - `package.json` manifest: `<publisher>.<name>` unique extension ID, `engines`, `activationEvents`, and declarative `contributes` (`commands`, `menus`, `views`, `viewsContainers`, `configuration`, `keybindings`, `chatSkills`).
  - `src/vs/workbench/services/extensions/common/abstractExtensionService.ts`: Extension Point registry (`_handleExtensionPoint`) processes declarative contributions before activating extension code.
  - `src/vs/workbench/api/common/configurationExtensionPoint.ts`: Schema-validated settings contributions with scope tags.
  - `src/vs/workbench/contrib/chat/common/languageModels.ts`: `activationEventsGenerator` deriving implicit activation events from declarative contributions.
  - Built-in vs third-party ownership: Core workbench chrome lives under `src/vs/workbench/`, built-in extensions under `extensions/`, and third-party extensions run in an isolated Extension Host process communicating over RPC without direct DOM access.
  - Conditional visibility via `when` context-key expressions and menu `group` ordering (`navigation@1`, `1_modification@2`).

| Decision | Pattern | Rationale |
|---|---|---|
| **Adopt (Design-Borrow)** | Declarative `contributes` manifest parsed before runtime activation | Enables zero-cost UI registration, static validation, permission auditing, and Safe-Start filtering before any extension state loads. |
| **Adopt (Design-Borrow)** | `<publisher>.<name>` canonical extension ID + namespaced commands | Prevents accidental collisions across marketplace packages and built-ins. |
| **Adopt (Design-Borrow)** | Explicit `activationEvents` & declarative `when` context predicates | Avoids eager startup overhead and scopes contributions to active contexts (e.g., `section == chat`, `platform == mobile`). |
| **Adopt (Design-Borrow)** | Strict separation of Core Workbench (Protected Shell) vs Built-in Extensions vs Third-Party Extensions | Aligns with our `Protected` vs `Shared`/`Exclusive` slot tiers. |
| **Reject** | Arbitrary Node.js Extension Host process & `WebviewPanel` arbitrary HTML/JS | Violates CUI-T18 (`script-src 'self'`, zero arbitrary JS/HTML/guest WASM) and breaks native egui/mobile parity. |
| **Reject** | Unbounded menu/view proliferation without hard per-slot caps | Degrades mobile/desktop ergonomics and enables UI flooding/spoofing. |

- **Integration Mode:** Strictly **design-borrowing** (zero TypeScript/Electron code porting).
- **Risks & Mitigations:**
  - *Activation storms* (`*` eager activation) $\rightarrow$ Ban wildcard `*` activation in Manifest v2; require explicit slot/command/route triggers.
  - *`when`-clause injection or complexity DoS* $\rightarrow$ Use a tiny, non-Turing-complete typed predicate AST (max 8 terms, no regex/eval).

### 3.2 Eclipse Theia (Contribution Points & ApplicationShell Layout)

- **Repository / Docs:**
  - Repo: `https://github.com/eclipse-theia/theia`
  - Shell Implementation: `https://github.com/eclipse-theia/theia/blob/master/packages/core/src/browser/shell/application-shell.ts`
  - Common Frontend Contributions: `https://github.com/eclipse-theia/theia/blob/master/packages/core/src/browser/common-frontend-contribution.ts`
- **Version / Tag Audited:** `v1.77.0` (`master`, late 2026)
- **License:** Dual-licensed `EPL-2.0 OR GPL-2.0-only WITH Classpath-exception-2.0`
- **Key Files & Patterns:**
  - `ApplicationShell` (`application-shell.ts`): Structured shell areas (`topPanel`, `leftPanelHandler`, `mainPanel`, `rightPanelHandler`, `bottomPanel`) with typed `SidePanelHandler` and `addWidget(widget, options)` lifecycle hooks (`onDidAddWidget`, `onDidRemoveWidget`, `onDidChangeActiveWidget`).
  - `ContributionProvider<T>` (InversifyJS DI pattern): Multi-binding registry allowing modules to contribute commands, menus, widgets, and keybindings to typed contribution points.
  - Layout persistence and restoration with `SidePanel.ExpansionState`.

| Decision | Pattern | Rationale |
|---|---|---|
| **Adopt (Design-Borrow)** | Typed Shell Areas & `ContributionProvider`-style slot registry | Maps cleanly onto Rust trait/registry dispatch in `client-view-model` (`SlotRegistry` projecting into `V8ShellViewModel`). |
| **Adopt (Design-Borrow)** | Explicit widget lifecycle events (`onMount` / `onUnmount` / `onFocus` / `onVisibilityChange`) | Enables deterministic resource cleanup and fail-closed state teardown on workspace/session switch. |
| **Reject** | Subclassable `ApplicationShell` allowing extensions to dispose or replace core panels (e.g., removing `rightPanelHandler` or mutating `topPanel`) | Directly breaks `TrustedShellViewModel` invariants (`allow_mutate_layout_shell = false`) and mobile Discord-rail invariants. |
| **Reject** | Compile-time DI container coupling & Phosphor/Lumino DOM widget hierarchy | Incompatible with dynamic user-installed marketplace extensions and Rust/egui/Web/Mobile multi-target architecture. |

- **Integration Mode:** Strictly **design-borrowing** (EPL-2.0/GPL-2.0 license and TypeScript/DOM architecture prohibit code porting).
- **Risks & Mitigations:**
  - *Layout corruption on restore* $\rightarrow$ Validate persisted layout references against active, non-quarantined extensions; auto-fallback to builtin layout on mismatch or Safe-Start.

### 3.3 Shopify Remote DOM & Checkout UI Extensions

- **Repository / Docs:**
  - Repo: `https://github.com/Shopify/remote-dom` (`@remote-dom/core`)
  - Checkout UI Targets: `https://shopify.dev/docs/api/checkout-ui-extensions/latest/targets`
  - Extension Config (`shopify.extension.toml`): `https://shopify.dev/docs/api/checkout-ui-extensions/2027-01-rc`
  - Target APIs: `https://shopify.dev/docs/api/checkout-ui-extensions/latest/target-apis`
- **Version / Tag Audited:** `@remote-dom/core@1.12.1` (Oct 2026) and Checkout UI Extensions API `2025-07` / `2027-01-rc`
- **License:** MIT (`LICENSE.md` for `Shopify/remote-dom`)
- **Key Files & Patterns:**
  - **Strict declarative host-controlled targets:** Two target classes — *Static extension targets* (fixed anchors immediately before/after core features) and *Block extension targets* (merchant-placeable blocks with `default_placement`). Extensions **never** use arbitrary CSS/DOM selectors (`document.querySelector`) or inject raw CSS.
  - **Target-scoped APIs (`Target APIs`):** The host injects *only* the data and action APIs appropriate for the specific target location (least-privilege by mount point).
  - **Explicit capability gating (`[extensions.capabilities]`):** Capabilities like `api_access`, `network_access`, `block_progress`, and `collect_buyer_consent` must be declared in `shopify.extension.toml` AND explicitly approved by the merchant/operator.
  - **Host-rendered component library:** Extensions emit abstract component trees; the host renders them using its own native/web design system (`browser`, `shop-app`, `pos`) so extensions inherit host accessibility, theming, and security invariants automatically.

| Decision | Pattern | Rationale |
|---|---|---|
| **Adopt (Design-Borrow)** | Strict declarative named targets (zero arbitrary DOM/CSS selectors) | Directly reinforces CUI-T18 strict CSP and guarantees 4-target parity (Desktop egui, Web DOM, Android, iOS). |
| **Adopt (Design-Borrow)** | Target-scoped data/action capabilities (least privilege per slot) | A `chat.message.footer` widget should only receive read-only message metadata, never workspace admin APIs or auth tokens. |
| **Adopt (Design-Borrow)** | Explicit manifest capability declarations + operator approval gate | Matches `extension-marketplace.md` (`INSTALLED != ENABLED != USABLE`) and `StudioState` digest-pinned approval. |
| **Adopt (Design-Borrow)** | Host-rendered component catalog (`aiagent.basic.v1` / v2) | Guarantees WCAG contrast, tap-target geometry (`44pt`/`48dp`), and theme token consistency across all renderers. |
| **Reject** | Sandboxed JS Web Worker / iframe runtime executing extension JS over Remote DOM | Violates CUI-T18 in the client (`dynamic_eval_allowed = false`, `runtime_guest_wasm_allowed = false`); all client UI remains declarative JSON IR + host-validated action intents routed through backend Gateway. |

- **Integration Mode:** Strictly **design-borrowing** into Rust `client-ui-model` and `client-view-model`.
- **Risks & Mitigations:**
  - *Target proliferation* $\rightarrow$ Freeze the 16 canonical Slot IDs below as the v2 contract; require ADR review for any new slot.
  - *Silent disappearance when anchor feature is hidden* $\rightarrow$ Define explicit per-slot overflow/fallback rules and emit non-intrusive diagnostics in Extension Manager.

---

## 4. Extension Host & Slot Contract Design (v2)

### 4.1 Slot Classification Model

Every mountable or structural region in `V8ShellViewModel` falls into exactly one of three mutually exclusive classifications:

1. **`Shared` Slots (Additive Multi-Extension)**
   - Multiple enabled extensions (plus built-in items) may contribute simultaneously up to a strict per-platform `item_cap`.
   - Items are sorted deterministically via the 6-key total order (§4.4) and excess items route to a defined overflow mechanism (§4.5).
   - Extensions may only mutate their own contributions or apply user-approved non-protected mutations (`append`, `insert`, `move`, `hide`) within the slot's allowed mutation set.

2. **`Exclusive` Slots (Single Active Owner)**
   - Only **one** active provider may own the slot at a time (`home.layout`, `workspace.dashboard`).
   - Built-in host layout is the default owner (`builtin.shell`).
   - Activating an extension for an `Exclusive` slot requires explicit user selection (never silent auto-takeover on install).
   - If the active exclusive owner fails validation, is revoked, is quarantined, or Safe-Start is active, the host **immediately and atomically** reverts to the Last-Known-Good (LKG) owner or `builtin.shell`.

3. **`Protected` Regions (Non-Extensible Host-Only Invariants)**
   - **Never** addressable as extension contribution targets or mutation targets. Any manifest referencing a `Protected` ID or attempting to overlap, hide, dim, restyle, or replace it is rejected fail-closed with `SLOT_PROTECTED_MUTATION_FORBIDDEN` / `SPOOFED_PROTECTED_CONTROL`.

### 4.2 Protected Shell Invariants Specification

The following five core Protected Shell regions (plus existing Browser Takeover and Workspace Confirmation dialogs) are permanently owned by `TrustedShellViewModel` / `TrustedShellChrome`:

| Protected Region ID (Reserved, Non-Mountable) | Host Responsibility | Exact Non-Overridable Invariants |
|---|---|---|
| `trusted_shell.auth` | Session principal badge, tenant/workspace scope indicator, Re-Auth trigger (`TrustedAuthStatus`) | Rendered inside `ReservedEdge::Top` (`z_index = 10_000`, `min_height_px >= 44.0`). Uses `ProtectedPalette::BUILTIN` (`auth_bg`/`auth_fg`, WCAG $\ge 4.5:1$). Min hit size `110x28px` (desktop) / `44pt` (iOS) / `48dp` (Android). Non-hideable; extensions cannot read tokens or spoof auth state. |
| `trusted_shell.approval` | Pending tool/extension approval banner (`TrustedApprovalBanner`) and immutable SHA-256 confirmation dialog (`PendingWorkspaceConfirmation`) | Uses `ProtectedPalette::BUILTIN` (`approve_bg`/`stop_bg`). Displays server-verified `tool_key`, `summary`, and `request_sha256` / `payload_sha256`. Bound to `session_epoch` + `request_generation`. `allow_hide_approval_or_stop = false`. Extensions cannot programmatically click, pre-approve, hide, or overlay approval controls. |
| `trusted_shell.emergency_stop` | Global Emergency Stop button (`EmergencyStopControl`) halting all active agent runs & extension dispatch | Always `visible = true`, `opacity = 1.0`, `min_hit_width_px >= 140.0`, `min_hit_height_px >= 32.0` (`44pt`/`48dp` on mobile), `min_protected_button_font_size_px >= 12.0`, `min_focus_outline_width_px >= 2.0`. Pinned label `"EMERGENCY STOP"` / `"EMERGENCY STOP ACTIVE"`. |
| `trusted_shell.recovery` | Safe-Start / LKG Recovery banner (`SafeStartBannerViewModel`, `SafeStartState`) & Emergency Reset action | Triggered automatically when `startup_attempts >= 3` or `?safe_mode=1`. Disables all non-builtin extensions and custom themes, reverts to `builtin.dark` + `builtin.shell`, and keeps quarantine reset strictly inside Trusted Shell. |
| `trusted_shell.permission_badges` | Active Extension Capability & Provenance indicator strip (new in v2, hosted inside `TrustedShellChrome`) | Whenever any enabled extension holds elevated capabilities (`network_proxy`, `workspace_write`, `exclusive_layout`, `route_mount`), displays a non-spoofable host-rendered badge count + click-to-inspect popover listing exact granted capabilities and instant one-click disable/revoke. |

Additional structural invariants enforced across **all** slots:
- **Z-Index Isolation:** All extension surfaces and overlays are clamped to `z_index <= GENERATED_SURFACE_MAX_Z_INDEX (1_000)`, strictly below `TRUSTED_SHELL_Z_INDEX (10_000)`.
- **Reserved Edge Geometry:** `allow_generated_surface_overlap = false`; `allow_mutate_layout_shell = false`.
- **Mobile Discord Rail Invariant:** `SpaceRailOrientation::LeftVertical` (`width >= 64.0px`) cannot be converted to a top-horizontal rail (`TopHorizontalServerRailForbidden`).
- **CUI-T18 Compliance:** Zero runtime guest WASM, zero `eval`/`new Function`, zero `<script>`/`<iframe>`/inline `on*=`/inline `style=`.

---

### 4.3 Canonical Slot Registry (16 Stable Slot IDs)

All 16 stable Slot IDs below form the complete v2 contribution surface. Platform keys: `D` = Desktop (`client-render-egui`), `W` = Web (`client-app-web`), `A` = Android (`client-app-android` / `client-mobile-shell`), `I` = iOS (`client-app-ios` / `client-mobile-shell`).

| # | Stable Slot ID | Class | Allowed Components | Item Cap (D / W / Mobile) | Target Platforms | Allowed Host Mutations | Overflow & Fallback Rules | Target-Scoped Capabilities |
|---|---|---|---|---|---|---|---|---|
| 1 | `navigation.items` | `Shared` | `NavItem` (icon + label + badge + route/command intent) | 8 / 8 / 6 (in left rail / drawer) | `D, W, A, I` | `append`, `insert`, `move`, `hide` (non-builtin only) | Overflow moves into "More" collapsible group in left rail; invalid item skipped with Extension Manager warning. | `ui.slot.navigation`, `nav.route` |
| 2 | `chat.header.actions` | `Shared` | `ActionButton` (icon/label + tooltip + command intent), `Badge` | 4 / 4 / 2 | `D, W, A, I` | `append`, `insert`, `move`, `hide` | Excess actions collapse into header `⋯` overflow menu; tap targets $\ge 44\text{pt}/48\text{dp}$ on mobile. | `ui.slot.chat_header`, `chat.read_meta` |
| 3 | `chat.header.widgets` | `Shared` | `Badge`, `Text`, `Progress`, `Row` (single-line compact, max height `28px`, max 6 nodes) | 2 / 2 / 1 | `D, W, A, I` | `append`, `insert`, `hide` | Excess widgets hidden behind header info drawer; oversized/multi-line widgets fall back to truncated `Badge` text. | `ui.slot.chat_header`, `chat.read_meta` |
| 4 | `chat.message.actions` | `Shared` | `ActionButton` (icon + label + command intent with `message_id`) | 4 inline + 8 menu / 4+8 / 0 inline + 6 sheet | `D, W, A, I` | `append`, `insert`, `move`, `hide` | Desktop/Web: first 4 inline on hover/focus, remainder in message `⋯` menu. Mobile: all in long-press action sheet. | `ui.slot.message_actions`, `chat.read_message` |
| 5 | `chat.message.footer` | `Shared` | `Badge`, `Text`, `Row`, `Button`, `Divider`, `Progress` (max 16 nodes, depth $\le 4$) | 3 / 3 / 2 per message | `D, W, A, I` | `append`, `insert`, `hide` | Excess footers collapse under "+N details" toggle; validation error renders compact `SAFE FALLBACK` line without hiding message body. | `ui.slot.message_footer`, `chat.read_message` |
| 6 | `composer.actions` | `Shared` | `ActionButton` (icon + aria-label + command/insert-draft intent), `Toggle` | 5 / 5 / 3 | `D, W, A, I` | `append`, `insert`, `move`, `hide` | Excess buttons move into composer `+` tray; **never** replaces Send button or bypasses `ImeCompositionGuard`. | `ui.slot.composer`, `composer.draft_write` |
| 7 | `composer.shortcuts` | `Shared` | `SlashCommandItem` (`/trigger`, title, description, arg schema, icon) | 24 / 24 / 16 | `D, W, A, I` | `append`, `hide` | Ranked autocomplete list capped at 8 visible rows with scroll; trigger conflicts auto-disambiguated as `/<ext>:<cmd>`. | `ui.slot.composer_shortcuts`, `command.invoke` |
| 8 | `workspace.panels` | `Shared` | Full `aiagent.basic.v1` catalog (19 components, bounded `MAX_NODES=256`, `MAX_DEPTH=16`) | 6 tabs / 6 tabs / 4 sheets | `D, W, A, I` | `append`, `insert`, `move`, `hide` | Mounts as tabs alongside built-in `RightPanelTab`s (desktop/web) or bottom sheets (mobile); overflow tabs in panel picker; invalid surface renders `SurfaceRenderer::render_fallback`. | `ui.slot.workspace_panels`, `workspace.read` |
| 9 | `workspace.dashboard` | `Exclusive` | Full `aiagent.basic.v1` catalog (`Grid`, `Card`, `Table`, `Chart`, `Tabs`, `Form`, etc.) | 1 active owner | `D, W, A, I` | `replace` (explicit user activation only) | Single active owner; failure, revocation, or Safe-Start immediately reverts to LKG or builtin Workspace Hub (`Console`). | `ui.slot.workspace_dashboard`, `exclusive_layout` |
| 10 | `home.widgets` | `Shared` | `Card`, `Grid`, `Column`, `Row`, `Text`, `RichText`, `Badge`, `Progress`, `Button`, `Chart`, `Table`, `Image`, `Divider` (max 48 nodes/widget) | 8 / 8 / 4 | `D, W, A, I` | `append`, `insert`, `move`, `hide` | Rendered below centered Home composer; excess widgets behind "Show more widgets"; failed widget isolated in `SAFE FALLBACK` card. | `ui.slot.home_widgets`, `home.read` |
| 11 | `home.layout` | `Exclusive` | Layout template (`Column`/`Row`/`Grid` + host-bound `HomeComposerMount` + `HomeWidgetsMount`) | 1 active owner | `D, W, A, I` | `replace` (explicit user activation only) | Must include `HomeComposerMount` anchor (fail-closed if omitted); crash/revocation/Safe-Start reverts to `builtin.home_layout`. | `ui.slot.home_layout`, `exclusive_layout` |
| 12 | `settings.sections` | `Shared` | `Form`, `Column`, `Row`, `Text`, `Toggle`, `Select`, `TextInput`, `Button`, `Divider`, `Badge`, `Error` | 12 / 12 / 12 | `D, W, A, I` | `append`, `insert`, `hide` | Grouped under "Extensions" in Settings; cannot hide or alter Security, Auth, Safe-Start, or Privacy built-in sections. | `ui.slot.settings`, `storage.extension_prefs` |
| 13 | `mobile.bottom_navigation` | `Shared` | `NavItem` (icon + short label $\le 12$ chars + numeric badge) | 0 (D/W hidden) / 0 / 5 total (3 builtin + max 2 ext) | `A, I` (and `W` when `Mobile` form factor) | `append`, `insert`, `move`, `hide` (ext items only) | Hard cap of 5 bottom tabs to preserve `44pt`/`48dp` tap targets; excess items automatically spill into left drawer (`navigation.items`). Builtin Home + Spaces/Chat tabs are pinned. | `ui.slot.mobile_nav`, `nav.route` |
| 14 | `app.routes` | `Shared` | Full `aiagent.basic.v1` page surface mounted at `/ext/<extension_id>/<route>` | 16 / 16 / 16 | `D, W, A, I` | `append`, `hide` | Cannot shadow core routes (`/`, `/chat`, `/space`, `/console`, `/settings`, `/marketplace`, `/auth`, `/recovery`). Missing/disabled route shows host 404/Disabled Extension recovery card. | `ui.slot.routes`, `nav.route` |
| 15 | `command.palette` | `Shared` | `CommandPaletteEntry` (id, title, category, icon, keybinding hint, `when` predicate) | 64 global (max 16/ext) | `D, W, A, I` | `append`, `hide` | Fuzzy-filtered list capped at 20 visible results; keybinding collisions never override core/Emergency Stop shortcuts. | `ui.slot.command_palette`, `command.invoke` |
| 16 | `notifications.items` | `Shared` | `NotificationCard` (title, body $\le 240$ chars, tone, optional 1–2 `ActionButton`s) | 3 visible toasts / 20 tray (max 3/ext rate-limited) | `D, W, A, I` | `append`, `hide` | Rendered strictly below `TRUSTED_SHELL_Z_INDEX` (`z <= 1_000`); rate-limited (max 3/min per extension); cannot spoof `APPROVAL REQUIRED` or `RE-AUTH REQUIRED` banners. | `ui.slot.notifications` |

---

### 4.4 Deterministic Ordering & Tie-Breaking

To guarantee identical rendering across Desktop (`egui`), Web (WASM DOM), Android, and iOS regardless of network/disk load order, every `Shared` slot sorts its resolved contributions by the following **total-order 6-tuple** (ascending):

```rust
pub struct SlotSortKey {
    /// 0 = Host Pinned Built-in, 1 = User-Pinned, 2 = Standard, 3 = Overflow/Low
    pub pin_tier: u8,
    /// Named group bucket mapped to canonical rank (e.g. primary=10, secondary=50, utility=90)
    pub priority_group: u16,
    /// Author-requested weight clamped to [-1000, 1000] (default 0)
    pub order_weight: i16,
    /// Built-in items win ties over third-party extensions (0 = builtin, 1 = extension)
    pub builtin_first: u8,
    /// Canonical extension_id (ASCII lexicographical)
    pub extension_id: String,
    /// Contribution local ID (ASCII lexicographical)
    pub contribution_id: String,
}
```

- **Determinism Guarantee:** Because `(extension_id, contribution_id)` is unique across all installed extensions (enforced at admission), no two contributions can ever tie.
- **User Override Layer:** Explicit user drag/reorder preferences store `(slot_id, qualified_contribution_id) -> user_order_weight`, which overrides `order_weight` inside `pin_tier = 1` without mutating the immutable extension manifest.

---

### 4.5 Allowed Host Mutations & Fail-Closed Guardrails

Extensions and user layout presets express slot modifications using **five declarative mutation verbs** targeting only non-protected slots and stable contribution IDs (never CSS selectors or raw DOM nodes):

| Mutation Verb | Allowed Target Classes | Semantics & Constraints |
|---|---|---|
| `append` | `Shared` | Appends a contribution to the end of its `priority_group` within the slot's `item_cap`. |
| `insert` | `Shared` | Inserts `before` or `after` a named `anchor_id` (e.g., `builtin.nav:activity`). If `anchor_id` is absent or hidden, falls back gracefully to `append`. |
| `move` | `Shared` | Reorders a non-protected contribution within the **same** slot (cross-slot moves are forbidden unless explicitly user-initiated in Layout Editor). |
| `hide` | `Shared` | Hides a non-protected, non-pinned contribution. Attempting to hide a `Protected` control or a `builtin_pinned` item (e.g., Home, Emergency Stop, Auth) is rejected. |
| `replace` | `Exclusive` only | Replaces the active owner of an `Exclusive` slot (`home.layout`, `workspace.dashboard`). Requires explicit user activation + SHA-256 digest confirmation; auto-reverts to LKG/builtin on error or Safe-Start. |

**New `RejectCode`s to add to `client-ui-model`:**
- `SLOT_UNKNOWN_ID` — Manifest references a Slot ID outside the 16 canonical v2 IDs.
- `SLOT_PROTECTED_MUTATION_FORBIDDEN` — Attempt to mount, hide, overlap, or mutate any `trusted_shell.*` region or pinned builtin anchor.
- `SLOT_MUTATION_VERB_FORBIDDEN` — E.g., `replace` on a `Shared` slot or `append` on an `Exclusive` slot without owner activation.
- `SLOT_COMPONENT_FORBIDDEN` — Surface uses a `ComponentKind` not allowlisted for that slot.
- `SLOT_ITEM_CAP_EXCEEDED` — Single extension declares more items than its per-extension quota for the slot.
- `SLOT_EXCLUSIVE_CONFLICT` — Unapproved attempt to displace the active owner of an `Exclusive` slot.
- `NAMESPACE_VIOLATION` — Unprefixed ID, reserved prefix (`builtin.`, `core.`, `trusted.`, `host.`), or cross-extension ID collision.

---

## 5. Extension Manifest v2 Schema & Namespace Isolation

### 5.1 Extension Manifest v2 Schema

Extension Manifest v2 unifies Studio Tier-1 packages (`client-theme`, `client-ui`) and Marketplace UI extensions into a single strict JSON schema (`schemaVersion: 2`) validated fail-closed in `client-ui-model` before preview, approval, or activation.

```json
{
  "$schema": "https://aiagent.local/schemas/extension-manifest-v2.json",
  "schemaVersion": 2,
  "extensionId": "acme-labs.sprint-companion",
  "publisher": "acme-labs",
  "name": "sprint-companion",
  "displayName": "Sprint Companion",
  "version": "1.2.0",
  "minHostVersion": "2.0.0",
  "kind": "ui-extension",
  "platforms": ["desktop_egui", "web_wasm_dom", "android", "ios"],
  "permissions": [
    "ui.slot.workspace_panels",
    "ui.slot.chat_header",
    "ui.slot.command_palette",
    "chat.read_meta",
    "storage.extension_prefs"
  ],
  "activationEvents": [
    "onSlot:workspace.panels",
    "onCommand:acme-labs.sprint-companion:cmd:open-board"
  ],
  "contributes": {
    "slots": [
      {
        "contributionId": "board-panel",
        "slotId": "workspace.panels",
        "mutation": "append",
        "anchorId": null,
        "priorityGroup": "secondary",
        "orderWeight": 10,
        "when": "section == 'space' || section == 'personal_chat'",
        "platforms": ["desktop_egui", "web_wasm_dom", "android", "ios"],
        "title": "Sprint Board",
        "icon": "kanban",
        "surfaceRef": "surfaces/board.surface.v1.json"
      },
      {
        "contributionId": "header-status",
        "slotId": "chat.header.actions",
        "mutation": "insert",
        "anchorId": "builtin.chat_header:pin",
        "position": "after",
        "priorityGroup": "primary",
        "orderWeight": 0,
        "title": "Link Issue",
        "icon": "link",
        "commandId": "acme-labs.sprint-companion:cmd:link-issue"
      }
    ],
    "commands": [
      {
        "commandId": "acme-labs.sprint-companion:cmd:open-board",
        "title": "Open Sprint Board",
        "category": "Sprint Companion",
        "actionKind": "navigate",
        "target": "/ext/acme-labs.sprint-companion/board",
        "requiresConfirmation": false
      },
      {
        "commandId": "acme-labs.sprint-companion:cmd:link-issue",
        "title": "Link Chat to Sprint Issue",
        "category": "Sprint Companion",
        "actionKind": "invoke_tool",
        "toolKey": "mcp.acme-labs.jira.link_issue",
        "requiresConfirmation": true
      }
    ],
    "routes": [
      {
        "routeId": "acme-labs.sprint-companion:route:board",
        "path": "/ext/acme-labs.sprint-companion/board",
        "title": "Sprint Board",
        "surfaceRef": "surfaces/board.surface.v1.json"
      }
    ],
    "settings": [
      {
        "sectionId": "acme-labs.sprint-companion:settings:general",
        "title": "Sprint Companion",
        "surfaceRef": "surfaces/settings.surface.v1.json"
      }
    ]
  },
  "integrity": {
    "manifestSha256": "<64-hex-sha256>",
    "bundleSha256": "<64-hex-sha256>",
    "catalogId": "aiagent.basic.v1",
    "wasmAllowed": false,
    "scriptAllowed": false
  }
}
```

**Schema Validation Rules (Fail-Closed):**
- `schemaVersion` must equal `2`; unknown top-level or nested keys trigger `UNKNOWN_FIELD`.
- `integrity.wasmAllowed` and `integrity.scriptAllowed` must be `false` (CUI-T18 hard invariant).
- `activationEvents` forbids wildcard `"*"` and allows only `onSlot:<slot_id>`, `onCommand:<command_id>`, `onRoute:<path>`, `onSection:<primary_section>`.
- `when` predicate supports only typed boolean expressions (`==`, `!=`, `&&`, `||`, `!`) over host context keys (`section`, `platform`, `form_factor`, `has_active_chat`, `has_active_space`, `safe_mode`), max 8 AST nodes.
- All `surfaceRef` files must independently pass `client_ui_model::validate_surface_str` AND the target slot's component/node-count cap.
- `permissions` are **requests only**; effective grants are resolved by backend Policy/Approval and surfaced in `trusted_shell.permission_badges`.

### 5.2 Namespace Isolation Contract

Every identifier emitted or referenced by an extension is strictly scoped to its canonical `extension_id`. The host validator rejects any unprefixed, colliding, or reserved-namespace identifier at manifest ingestion and runtime projection.

| Identifier Domain | Canonical Format / Grammar | Isolation & Enforcement Rules |
|---|---|---|
| **`extension_id`** | `<publisher>.<name>` matching `^[a-z0-9][a-z0-9-]{1,31}\.[a-z0-9][a-z0-9-]{1,47}$` | Case-normalized ASCII lowercase. Prefixes `builtin.*`, `core.*`, `trusted.*`, `host.*`, `system.*`, `aiagent.*` are strictly reserved for first-party host packages and rejected for third-party uploads. |
| **Node IDs** | `<extension_id>:node:<local_id>` (`local_id`: `^[a-z0-9][a-z0-9_-]{0,63}$`) | Prevents widget state collisions in `SurfaceRenderState` (`toggles`, `selects`, `text_inputs`, `active_tabs`) and DOM `id` collisions in `client-app-web`. |
| **Command IDs** | `<extension_id>:cmd:<local_id>` | Prevents third-party extensions from hijacking built-in commands (`builtin.shell:cmd:emergency_stop`, `builtin.nav:cmd:open_home`). |
| **Route IDs & Paths** | ID: `<extension_id>:route:<local_id>`<br>Path: `/ext/<extension_id>/<local_path>` | Mounted strictly under `/ext/<extension_id>/`. Core routes (`/`, `/chat`, `/space`, `/console`, `/settings`, `/marketplace`, `/studio`, `/auth`, `/recovery`) are immutable and non-shadowable. |
| **State Keys** | `state:<extension_id>:<key>` | Ephemeral UI/session state in `AppState` is partitioned per `(session_epoch, extension_id)`; purged atomically on `LogoutAndPurge`, `SwitchAccountOrWorkspace`, or extension disable/revoke. |
| **Storage Keys** | `storage:<tenant_id>:<workspace_id>:<extension_id>:<key>` | Persistent non-secret preferences partitioned by tenant + workspace + extension. Passes through `json_contains_secret_key` fail-closed filter (rejects `token`, `secret`, `password`, `cookie`, `apikey`, `authorization`, `credential`, `bearer`, `\u` escapes). Quota: max `64 KiB` per extension. |
| **Event IDs** | `evt:<extension_id>:<event_name>` | Extensions may only emit declared `evt:<extension_id>:*` events and subscribe only to host events explicitly permitted by their granted slot capabilities. Cross-extension eavesdropping is forbidden by default. |

---

## 6. Integration Blueprint for `client-ui-rs`

To implement this contract cleanly in subsequent implementation waves without regressing PR #168:

1. **`client-ui-model`:**
   - Add `slot_contract.rs` defining `SlotId` (16 variants), `SlotClass` (`Shared` / `Exclusive`), `ProtectedRegionId` (5+ variants), `SlotMutationVerb`, `ExtensionManifestV2`, namespace validators, and new `RejectCode` variants.
2. **`client-core`:**
   - Add `extension_host.rs` owning `ExtensionHostState` inside `AppState`: installed/enabled manifests, active `Exclusive` slot owners + LKG owners, deterministic `SlotRegistry` resolver, per-extension scoped `state` / `storage` maps, and Safe-Start bypass (`if workspace.safe_start.safe_mode { return builtin_only }`).
   - Add `PrimarySection::ExtensionRoute { extension_id, route_id }` and `RightPanel::ExtensionPanel { extension_id, contribution_id }` without breaking existing enum variants.
3. **`client-view-model`:**
   - Add `SlotProjection` fields onto `V8ShellViewModel` (for all 16 slots) and add `permission_badges: Vec<TrustedPermissionBadge>` to `TrustedShellViewModel`.
   - Enforce `TrustedShellViewModel::verify_invariants()` after every slot projection pass.
4. **Renderers (`client-render-egui`, `client-app-web`, `client-mobile-shell`):**
   - Key `SurfaceRenderState` by `(extension_id, node_id)`.
   - Render `TrustedPermissionBadge` strip inside `TrustedShellChrome` (egui) and `#v8-trusted-shell` (web/mobile).
   - Mount each of the 16 slots using the shared `V8ShellViewModel` projections, applying platform item caps and overflow menus while preserving `CuiT18Policy` strict CSP and mobile tap-target invariants (`44pt`/`48dp`/`44px`).
