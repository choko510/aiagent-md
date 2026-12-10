# R03: 4-Platform Audit, Design Token Standards, App Store Policies & Tier 0 Theme Engine v2 Specification

- **Campaign**: AI Customization Platform 2.0
- **Role**: R03 (Research & Audit: 4 Platforms, Theme/Design Tokens, Mobile Layout & App Store Policies)
- **Repository**: `/working_dir/c_8c4a41c3318841fd/repo`
- **Branch / Base HEAD**: `integration/customization-platform-v2` (`1bf7e4a6d750230467c01ba49348218b3cf7d34b`, base PR #168)
- **Date**: 2026-12-10

---

## Executive Summary

An end-to-end code audit of `client-theme`, `client-mobile-shell`, and all four client platforms (Desktop `egui`, Web WASM, Android WebView/JNI, iOS `WKWebView`/FFI) shows that **foundational safety primitives exist** (`ThemeManifestV1`, `SafeStartController`, `ProtectedPalette::BUILTIN`, `DesignTokensProjection`, CUI-T18 dynamic Guest WASM ban, and mobile safe-area/IME geometry), **but no platform currently closes the full Customization Studio -> Active Theme Renderer loop**:

1. **Desktop (`client-app-desktop`)**: Has the richest Studio UI (`studio_panel.rs`) and the only live `SafeStartController` (`FsThemeStorage`), **but** `BridgeEvent::StudioOutcome` never parses an activated `client-theme` artifact into `self.theme` or calls `apply_theme_to_egui`. Worse, `StudioPackageKind::as_str()` emits `"client_theme"` (underscore) instead of `"client-theme"` (hyphen used by Web/iOS/runtime).
2. **Web (`client-app-web`)**: Renders Studio controls and calls `/v1/ui/studio/*`, **but** `WebAppController::theme_css_root_block()` is never injected into the DOM, `DomPatchRegion` has no `ThemeTokens` region, `web-shell/app.css` hardcodes only three static `[data-theme="..."]` blocks, `SafeStartController` is not wired, and there is no Tier 1 `CanonicalUiSurfaceV1` renderer.
3. **Android (`client-app-android` + `android/`)**: Contains a **silent CSS token namespace bug**—`render.rs` emits `--aiagent-color-*` and `--bg/--side`, while `android/app/src/main/assets/mobile.css` reads undefined `--v8-color-*` variables, causing all theme switches to fall back to hardcoded dark hex values. Additionally, `MainActivity.kt::ALLOWED_WEB_ACTIONS` excludes all Studio and `set_theme_json` actions, `AndroidCommand` lacks release lifecycle commands (`approve`/`install`/`activate`/`revoke`), and `render.rs` has no Studio UI or Tier 1 surface renderer.
4. **iOS (`client-app-ios` + `ios/`)**: Properly consumes `--aiagent-color-*` in `shell_html.rs` and allowlists 8 `studio_*` actions in `SpacesWebView.swift`, **but** `dom_patch.rs` only renders two Studio buttons (`Refresh Studio`, `Recover LKG`), `session.rs` never applies an activated Studio theme artifact to `app.active_theme`, `SafeStartController` is not persisted, and there is no Tier 1 surface renderer.

To unify all four platforms under Customization Platform 2.0 while staying strictly declarative and policy-aligned for Apple App Store and Google Play, this report specifies **Tier 0 Theme Engine v2**, aligned with **W3C DTCG 2025.10** (Format & Resolver Modules, 28 October 2025), **WCAG 2.2 AA**, **Apple HIG**, and **Material Design 3** adaptive layouts.

---

## 1. Codebase Audit: Theme Engine & 4-Platform Feature Reachability

### 1.1 Theme Engine & Shared Primitives (`client-theme`, `client-ui-model`, `client-view-model`)

| Component | Source Files | Current Capabilities | Verified Gaps / Limitations |
|---|---|---|---|
| **Manifest Schema & Validator** | `client-ui-model/src/types.rs` (L485–555), `validator.rs` (L140–218, L1959–2320) | `ThemeManifestV1` (`schemaVersion: 1`), 4 `ThemeBase` (`dark`, `light`, `oled`, `high_contrast`), 18 colors (14 opaque `#RRGGBB` + 4 alpha `#RRGGBBAA`), 8 required / 14 allowed radii, 7 spacing tokens (`xxs..xxl`), 3 typography fields, 3 density modes, 3 motion fields, 4 opacity fields, `assetRefs` (`<= 32`, `builtin:` / `artifact:` only), `protectedShell` invariants, WCAG contrast check (`text` vs `background`/`surface`/`elevated` >= 4.5:1; `muted`/`background` >= 3.0:1; `onAccent`/`accentSolid` >= 3.0:1). | No DTCG semantic aliasing, no elevation/shadow tokens, no typography scale (headings/mono/weights), no icon style, no component-level slots, no light/dark auto-switch pair in one theme, no device overrides. `assetRefs` checks string prefix only (no MIME, dimensions, byte size, decode budget, or license/provenance). |
| **Built-in Themes & Snapshot** | `client-theme/src/builtins.rs`, `snapshot.rs` | 4 built-ins (`builtin.dark`, `builtin.light`, `builtin.oled`, `builtin.high_contrast`); `ProtectedPalette::BUILTIN` with `verify_wcag_contrast()`; `ProtectedShellInvariants::from_manifest()`. | `builtins.rs` defines 14 radii keys, but `ThemeRadii::from_map()` (`snapshot.rs:216–232`) drops 6 of them (`glyph`, `spaceActive`, `avatar`, `threadAvatar`, `composerWelcome`, `spaceIdle`). `builtin_warm_light()` is duplicated separately in `client-app-web/src/lib.rs` and `client-mobile-shell/src/html_shell.rs` instead of living in `client-theme`. |
| **Safe-Start & Storage** | `client-theme/src/safe_start.rs`, `storage.rs` | `SafeStartController` with `lkg.json`, `startup_attempt.json`, `quarantine.json`; crash-loop detection, SHA-256 verification, automatic fallback `Requested -> LKG -> BuiltinSafeStart`; `ThemeStorage` trait with `FsThemeStorage` (atomic temp + `sync_all` + rename) and `MemoryThemeStorage`. | Only wired on **Desktop** (`client-app-desktop/src/state.rs:127`). **Not wired** on Web (`localStorage`/IndexedDB), Android (AppDir), or iOS (AppGroup/Keychain). |
| **Token Projection** | `client-view-model/src/tokens.rs` (L136–310) | `DesignTokensProjection::from_theme()` emits V8 shorthand (`--bg`, `--side`, `--fg`, ...), semantic `--aiagent-*` CSS custom properties, immutable `--aiagent-protected-*` tokens, and `NumericDesignTokens` for `egui`. | Does **not** emit `--v8-color-*` (breaking Android `mobile.css`). Does not project `density` into spacing multipliers or touch-target floors. |

### 1.2 End-to-End Feature Reachability Matrix (All 4 Platforms)

Trace path audited: `Backend (/v1/ui/studio/*)` -> `Rust Core (client-core / client-theme)` -> `Transport` -> `Platform Adapter` -> `Real UI Control` -> `Renderer State Update`.

| Feature / Path | Desktop (`client-app-desktop`) | Web (`client-app-web`) | Android (`client-app-android` + `android/`) | iOS (`client-app-ios` + `ios/`) |
|---|---|---|---|---|
| **Built-in Theme Switch** | **REACHABLE**: Sidebar selector -> `NavUiIntent::RequestThemeSwitch` -> `switch_builtin_theme()` -> `apply_theme_to_egui()` + `SafeStartController` LKG update (`state.rs:348–357`). | **PARTIAL (Static CSS only)**: Topbar `#btn-theme-cycle` & Settings buttons -> `set_theme()` -> sets `data-theme` attr matching hardcoded `app.css` blocks (`lib.rs:552`, `app.css:8–75`). `theme_css_root_block()` is unused. | **BROKEN AT RENDERER**: Topbar `#v8-theme-label` (`data-action="cycle_theme"`) -> `MainActivity` -> JNI -> `render_theme_css()` updates `<style id="rust-theme-tokens">` with `--aiagent-color-*`, **but `mobile.css` reads undefined `--v8-color-*`** (`mobile.css:25–188`). | **REACHABLE (Presets)**: `set_theme` allowlisted in `SpacesWebView.swift:129` -> `IosAction::SetTheme` -> `render_theme_tokens_css()` -> `<style id="rust-theme-tokens">` consumed by `shell_html.rs` (`--aiagent-color-*`). *Gap*: no visible theme-cycle button in `shell_html.rs` (`#v8-theme-label` is `hidden`, L252). |
| **Custom / Studio Theme Apply (Tier 0)** | **BROKEN AT STATE UPDATE**: `studio_panel.rs` calls `Activate`, `state.rs:778–787` updates `self.studio` metadata only; **never** parses `rel.artifact` into `ThemeSnapshot`, **never** calls `apply_theme_to_egui()`. Only `--theme-file` CLI flag loads custom JSON at boot. | **BROKEN AT RENDERER**: `browser_executor.rs:1909–1932` stores `active_theme_release` metadata only; **never** parses artifact into `active_theme` and has no `<style id="rust-theme-tokens">` DOM patch region (`dom_patch.rs:91–111`). | **BROKEN AT ADAPTER + UI + RENDERER**: `AndroidCommand::SetThemeJson` exists in Rust (`lib.rs:1139`), **blocked** by `MainActivity.kt::ALLOWED_WEB_ACTIONS` (L1116–1131), no UI control, and `WorkerEvent::StudioStateLoaded`/`StudioMutated` never apply theme artifact. | **BROKEN AT STATE UPDATE**: `session.rs` updates `parity.studio` metadata only; never parses activated `client-theme` artifact into `self.app.active_theme`. |
| **Studio Generate / Preview** | **PARTIAL**: `studio_panel.rs` wires `Generate` & `Preview` via `ProductBridge` -> `/v1/ui/studio/*`. **Bug**: emits `"client_theme"` / `"ui_widget"` (underscore) vs backend/web `"client-theme"` / `"client-ui"` (`studio_panel.rs:28–29, 613`). Preview approval buttons (`approve_preview_proposal` / `persist_approved_proposal`) are unexposed in `render()`. | **REACHABLE (RPC)**: `#v8-studio-generate-form` (`client-theme`, `client-ui`, `ephemeral-reply`) & `#btn-studio-proposal` -> `browser_executor.rs:4412` -> `/v1/ui/studio/generate` & `space-proposal`. | **BROKEN AT ADAPTER + UI**: `AndroidCommand::GetStudioState` & `StudioGenerate` exist in `lib.rs` / `worker.rs`, **blocked** by `MainActivity.kt::ALLOWED_WEB_ACTIONS`, zero Studio UI in `render.rs`. | **BROKEN AT UI**: `SpacesWebView.swift:160–167` allowlists all 8 `studio_*` actions & `parity.rs` routes them, **but `dom_patch.rs:245–248` only renders `Refresh Studio` and `Recover LKG`** (no generate/preview form). |
| **Studio Lifecycle (`Approve`/`Install`/`Activate`/`Revoke`/`Rollback`)** | **REACHABLE (RPC + `confirm_reauth` dialog)**: All 5 actions wired in `studio_panel.rs:781–807, 920–965` -> `ProductBridge` -> `ProductClient`. | **REACHABLE (RPC)**: Buttons `data-studio-action="approve\|install\|activate\|revoke"` and `data-studio-rollback="lkg"` in `lib.rs:1208, 1235` -> `browser_executor.rs:3501–3554, 4460`. | **INCOMPLETE IN RUST + NO UI**: Only `StudioRollback` exists in `AndroidCommand`; `Approve`/`Install`/`Activate`/`Revoke` are absent from `AndroidCommand`, `worker.rs`, `bridge_contract.rs`, and `render.rs`. | **BROKEN AT UI**: `studio_approve_release`, `studio_release_action`, `studio_rollback` exist in `parity.rs` and `SpacesWebView.swift`, but **zero buttons** exist in `dom_patch.rs`. |
| **Tier 1 Declarative Surface (`CanonicalUiSurfaceV1`)** | **PARTIAL**: `chat_view.rs` validates and renders via `client_render_egui::SurfaceRenderer` and captures `SurfaceIntentsCaptured`. | **MISSING**: Zero references to `CanonicalUiSurfaceV1` or `validate_surface` in `client-app-web/src/`. | **MISSING RENDERER**: `AndroidCommand::ValidateSurface` validates JSON (`lib.rs:1378`), blocked from WebView, and `render.rs` has no surface renderer. | **MISSING RENDERER**: `parity.rs` accepts `Tier1DeclarativeSurface` in Studio metadata, but `dom_patch.rs` has no `CanonicalUiSurfaceV1` renderer. |
| **Safe-Start / LKG / Quarantine** | **REACHABLE**: `SafeStartController` (`FsThemeStorage`) wired in `state.rs:127–134, 343, 353`. | **PARTIAL**: `settings.rs:72` has Safe-Start reset button (`Ctrl+Alt+Shift+R`) resetting in-memory `active_theme = builtin_dark()`, but `SafeStartController` is not persisted. | **MISSING**: `SafeStartController` not instantiated in `client-app-android`. | **IN-MEMORY ONLY**: `IosParityAction::StudioEnterSafeStart` / `StudioRecoverLkg` toggle in-memory flags (`parity.rs:781`), not backed by `SafeStartController` persistence. |
| **Protected Shell Invariants** | **ENFORCED**: `shell.rs` renders non-overridable bar using `ProtectedPalette::BUILTIN` + `TrustedShellChrome::render()`. | **ENFORCED**: `TrustedShellViewModel::enforce_invariants()` (`lib.rs:888–895`). | **PARTIAL**: `TrustedShellViewModel` enforced in Rust (`lib.rs:637–644`), but `mobile.css:45` styles `.trusted-shell-bar` with `--v8-color-surface` instead of `--aiagent-protected-bg`. | **ENFORCED (HTML/CSS)**: `shell_html.rs` enforces `TRUSTED_SHELL_Z_INDEX`, `min-height`, and native `NativeAuthView.swift`. |
| **CUI-T18 Dynamic Guest WASM Ban** | Enforced via server policy flag (`studio_state.policy.wasm_enabled`). | **ENFORCED**: `cui_t18_guard.rs` + `state.studio.wasm_enabled = false` fail-closed. | **ENFORCED**: Fail-closed `wasm_enabled = false` (`lib.rs:471, 652, 2317`). | **ENFORCED**: `IosStudioTier::parse_cui_t18_checked()` rejects Tier 2 / WASM (`parity.rs:124–126`). |

### 1.3 `client-mobile-shell` Audit

`client-ui-rs/crates/client-mobile-shell/src/` provides a strong shared mobile contract:
- **`dom_patch.rs`**: Defines `MobileDomPatchRegion` (`ThemeLabel`, `ThemeTokens`, `MessageList`, etc.) and explicitly excludes composer/input nodes so incremental patches never disrupt focus or Japanese IME composition.
- **`navigation.rs`**: Enforces platform minimum tap targets (`44pt` iOS, `48dp` Android, `44px` Mobile Web), validates safe-area and keyboard insets, and computes `bottom_offset = keyboard.height.max(safe_area.bottom)` so the software keyboard does not double-stack with the home-indicator inset.
- **`lifecycle.rs`**: Implements `MobileLifecycleController` with fail-closed background re-authorization locking for `StudioApproveOrRollback`, message sends, and approvals.
- **`html_shell.rs`**: Projects `DesignTokensProjection` into `:root` CSS variables and binds `--safe-area-*` and `--composer-bottom-offset`.
- **Gaps**: (1) `mobile.css` on Android diverges from `html_shell.rs` variable names (`--v8-color-*` vs `--aiagent-*`); (2) neither `html_shell.rs`, Android `mobile.css`, iOS `shell_html.rs`, nor Web `app.css` includes `@media (prefers-reduced-motion: reduce)` or `@media (prefers-contrast: more)` CSS rules; (3) no shared adaptive breakpoint/bottom-sheet/overflow-toolbar primitives yet.

---

## 2. Upstream Standards & Official Platform Policies

### 2.1 W3C Design Tokens Community Group (DTCG) 2025.10

The W3C Design Tokens Community Group published its stable **2025.10** specifications on **28 October 2025** (Final Community Group Reports under the W3C Community Final Specification Agreement):

1. **Design Tokens Format Module 2025.10** — [https://www.designtokens.org/TR/2025.10/format/](https://www.designtokens.org/TR/2025.10/format/)
   - **Media Type & Extensions**: `application/design-tokens+json` (or `application/json`), file extensions `.tokens` / `.tokens.json`.
   - **Token & Group Structure**: Reserved `$`-prefixed metadata (`$value`, `$type`, `$description`, `$deprecated`, `$extensions`, `$root` for group root tokens, `$extends` for group inheritance equivalent to JSON Schema 2020-12 `$ref` deep merge). Token/group names MUST NOT start with `$` or contain `{`, `}`, or `.`.
   - **Aliasing & References**: Supports curly-brace complete-token aliases (`{color.brand.primary}`) and RFC 6901 JSON Pointer `$ref` (`#/colors/blue/$value/components/0`) for property-level references; tools MUST detect and reject circular references.
   - **Standardized Primitive Types**: `color` (Color Module: `colorSpace` e.g. `srgb`, `components`, `alpha`, optional `hex`), `dimension` (`{ value, unit: "px" | "rem" }`, where `px` maps to `dp` on Android and `pt` on iOS, and `1rem` maps to `16sp` on Android), `fontFamily`, `fontWeight` (`1..1000` or named aliases), `duration` (`ms` | `s`), `cubicBezier` (`[P1x, P1y, P2x, P2y]` with `x in [0, 1]`), `number`.
   - **Standardized Composite Types**: `strokeStyle`, `border`, `transition`, `shadow` (single object or array of shadows with `color`, `offsetX`, `offsetY`, `blur`, `spread`, optional `inset`), `gradient`, `typography` (`fontFamily`, `fontSize`, `fontWeight`, `letterSpacing`, `lineHeight`).

2. **Design Tokens Resolver Module 2025.10** — [https://www.designtokens.org/TR/2025.10/resolver/](https://www.designtokens.org/TR/2025.10/resolver/)
   - **Filetype**: `.resolver.json` (`version: "2025.10"`).
   - **Multi-Context Resolution**: Separates unconditional `sets` from conditional `modifiers` (e.g., `theme: light | dark | oled | high_contrast`, `device: compact | medium | expanded`, `a11y: default | reduced_motion | high_contrast`), ordered explicitly in `resolutionOrder`.
   - **Deterministic 4-Stage Pipeline**: (1) Input validation -> (2) Ordering & flattening (`resolutionOrder`, last-wins on conflict) -> (3) Alias resolution (with cycle detection & type checks) -> (4) Final resolved token map.
   - **Bundling**: Supports single-file self-contained bundles via inlining or `$defs` (eliminating external network fetches at runtime, matching our zero-external-URL security invariant).

### 2.2 Apple App Store & Google Play Store Policies

> **Compliance Disclaimer**: Designing Tier 0 (theme tokens) and Tier 1 (declarative UI surfaces) as pure data packages without executable code aligns our architecture with Apple and Google policies and reduces review-rejection risk. **However, we do NOT claim guaranteed App Store or Google Play approval.** Store review decisions remain solely at Apple's and Google's discretion, and non-code requirements (UGC moderation, privacy disclosures, age ratings, accurate review notes, and payment rules) apply independently.

#### Apple App Store Review Guidelines
- **Source**: [https://developer.apple.com/app-store/review/guidelines/](https://developer.apple.com/app-store/review/guidelines/) (edition updated **16 October 2026**; see also [Mini Apps Partner Program](https://developer.apple.com/programs/mini-apps-partner/)).
- **Guideline 2.5.2 (Software Requirements — Self-Contained Bundles & Executable Code)**: Apps must be self-contained in their bundles and may not read/write outside their container or *"download, install, or execute code which introduces or changes features or functionality of the app, including other apps."*
  - **Architectural alignment**: Tier 0 (`client-theme` JSON tokens) and Tier 1 (`CanonicalUiSurfaceV1` bounded declarative component trees rendered by native/bundled Rust code) contain **zero downloaded executable code** (no JS, no WASM, no native libraries, no arbitrary HTML/CSS injection). All component renderers and action handlers are statically compiled into the shipped binary.
- **Guideline 2.5.6**: Apps that browse the web on iOS must use WebKit (`WKWebView`), which `client-app-ios` already uses (`SpacesWebView.swift`).
- **Guideline 2.5.19**: No hidden, dormant, or undocumented features. All Studio customization capabilities must be clearly described in App Review notes.
- **Guideline 4.7 (4.7.1–4.7.5 — Mini Apps, Chatbots, Plug-ins)**: Permits non-embedded HTML5/JS mini-apps/plug-ins only under strict obligations: privacy & UGC moderation/reporting/blocking (4.7.1), no exposing native platform APIs without Apple's prior permission (4.7.2), explicit per-instance consent for data/privacy sharing (4.7.3), an approved software index with universal links (4.7.4), and verified/declared age restriction mechanisms (4.7.5).
  - **Architectural alignment**: By keeping mobile Customization Platform 2.0 strictly **Tier 0/Tier 1 declarative data** (and maintaining the **CUI-T18 dynamic Guest WASM ban** on mobile), we avoid shipping arbitrary third-party HTML5/JS mini-app code and avoid triggering 4.7 native-API exposure risks. If community-shared themes/templates are later offered, **Guideline 1.2 / 1.2.1 (User-Generated / Creator Content)** still requires content filtering, reporting, user blocking, and age-appropriate moderation.

#### Google Play Developer Program Policies
- **Source**: [Device and Network Abuse — Play Console Help](https://support.google.com/googleplay/android-developer/answer/16559646?hl=en).
- **Dynamic Code Loading & Self-Updates**: *"An app distributed via Google Play may not modify, replace, or update itself using any method other than Google Play's update mechanism. Likewise, an app may not download executable code (such as dex, JAR, .so files) from a source other than Google Play."* While code running in a VM/interpreter with indirect Android API access (such as JS in a WebView) is excepted, interpreted code loaded at runtime *"must not allow potential violations of Google Play policies"* or introduce security vulnerabilities, and the rule applies equally to third-party SDKs.
- **Architectural alignment**: Tier 0/Tier 1 packages are pure schema-validated JSON data (zero `.dex`/`.jar`/`.so`/`.wasm`/JS downloads), with `MainActivity.kt` enforcing an explicit WebView action allowlist and strict CSP (`default-src 'self'`, no inline scripts/styles).

### 2.3 Mobile Responsive/Adaptive Layout, Input, IME, CJK & Accessibility Standards

| Dimension | Authoritative Standard & Source | Concrete Platform Requirement for Customization Platform 2.0 |
|---|---|---|
| **Adaptive Breakpoints** | [Material Design 3 Layout](https://m3.material.io/foundations/layout/layout-overview) (May 2026 update): Compact (`<600dp`), Medium (`600–839dp`), Expanded (`840–1199dp`), Large (`1200–1599dp`), Extra-Large (`>=1600dp`). | Map into 3 canonical layout modes: `compact` (`<600px`: single pane + bottom sheet/edge drawer), `medium` (`600–1023px`: rail + drawer/sheet), `expanded` (`>=1024px`: 3-pane desktop with docked sidebars). |
| **Sidebar -> Bottom Sheet / Drawer** | Material 3 Canonical Layouts (List-Detail, Supporting Pane); Apple HIG Layout. | Desktop left Channel sidebar -> left-edge overlay drawer on `compact`; Desktop right panel (Activity / Studio / Observe / Threads) -> modal bottom sheet with drag handle + backdrop scrim on `compact` (never cramping timeline below `280px` width). |
| **Toolbar -> Overflow Menu** | Material 3 Bars & Rails; Apple HIG Toolbars. | Top bar keeps at most 2–3 primary touch actions (Drawer toggle, Primary context/Studio trigger, Overflow `⋯`). Secondary actions (Theme switcher, Export, Safe-Start reset) collapse into an accessible overflow sheet on `compact`. |
| **Hover -> Tap / Long-Press** | WCAG 2.2 SC 2.5.1 / 2.5.2; Apple HIG & Material 3 touch ergonomics. | Never hide essential actions (Approve, Revoke, Copy, Branch Thread, Pin) behind `:hover`. Expose via explicit visible icon buttons or tap-to-reveal action row + optional long-press context sheet. |
| **Touch Target Floor** | [WCAG 2.2 SC 2.5.8 Target Size (Minimum)](https://www.w3.org/WAI/WCAG22/quickref/) (`24x24` CSS px AA); [Apple HIG](https://developer.apple.com/design/human-interface-guidelines/designing-for-games) (`44x44 pt` iOS/iPadOS); Material 3 (`48x48 dp` Android). | Enforce immutable platform floors: `>= 48dp` Android, `>= 44pt` iOS, `>= 44px` Mobile Web, `>= 24px` (target `32px`) Desktop pointer controls. Themes cannot shrink hit targets below these floors. |
| **Contrast & Focus** | [WCAG 2.2](https://www.w3.org/TR/WCAG22/) (12 Dec 2024): SC 1.4.3 (`>= 4.5:1` normal text, `>= 3:1` large text), SC 1.4.11 (`>= 3:1` UI components & focus borders), SC 2.4.7 / 2.4.11 (Focus Visible & Not Obscured). | Enforce `>= 4.5:1` for primary/secondary text on `background`/`surface`/`elevated` (`>= 7.0:1` in High Contrast), `>= 3.0:1` for `muted`, `border` on interactive controls, and `onAccent`/`accentSolid`, plus `>= 2px` focus ring. |
| **Reduce Motion** | WCAG 2.2 SC 2.3.3; OS `prefers-reduced-motion` / iOS Reduce Motion / Android Animator Duration Scale. | Bind OS reduced-motion signal as a Layer 3 override that forces `motion.transitionMs = 0`, disables decorative elevation/scale animations, and adds `@media (prefers-reduced-motion: reduce)` across Web/Android/iOS stylesheets. |
| **IME & Safe Area** | Android `WindowInsetsCompat.Type.ime()`; iOS `UIResponder.keyboardWillChangeFrameNotification` & `safeAreaInsets`; W3C `compositionstart`/`compositionend`. | Never patch `#v8-composer` / `#v8-input` during streaming; gate Enter-to-submit on `!isComposing` + post-composition guard window; apply `bottom_offset = max(keyboard_height, safe_area_bottom)` and `env(safe-area-inset-*)` + native inset push. |
| **CJK Typography & Text Resize** | WCAG 2.2 SC 1.4.4 (200% text resize without loss of content); Apple Dynamic Type; Android `sp`. | Default CJK-safe font stacks (`Hiragino Sans`, `Yu Gothic UI`, `Noto Sans CJK JP`, `PingFang SC`, `Noto Sans KR`), minimum `baseLineHeight >= 1.5` (recommended `1.65` for Japanese/CJK), `overflow-wrap: anywhere` / `word-break: normal`, and fluid containers tested at 200% font scale. |

---

## 3. Tier 0 Theme Engine v2 Specification

### 3.1 Semantic Token Schema (`schemaVersion: 2`)

Theme Engine v2 upgrades `ThemeManifestV1` to a **DTCG 2025.10-compatible, single-file self-contained JSON manifest** (`application/design-tokens+json` / `schemaVersion: 2`) while retaining backward-compatible loading of `schemaVersion: 1` manifests via an automatic v1->v2 upgrader in `client-theme`.

#### Top-Level Structure
```json
{
  "schemaVersion": 2,
  "id": "theme.midnight-ink",
  "name": "Midnight Ink",
  "version": "1.0.0",
  "colorModePolicy": {
    "defaultMode": "dark",
    "autoSwitch": "system",
    "supportedModes": ["dark", "light"]
  },
  "tokens": {
    "background": { ... },
    "foreground": { ... },
    "surface": { ... },
    "accent": { ... },
    "border": { ... },
    "spacing": { ... },
    "radius": { ... },
    "typography": { ... },
    "elevation": { ... },
    "opacity": { ... },
    "density": { ... },
    "iconStyle": { ... },
    "motion": { ... },
    "componentStyles": { ... }
  },
  "modes": {
    "light": { /* partial semantic token overrides for light mode */ },
    "dark": { /* partial semantic token overrides for dark mode */ }
  },
  "deviceOverrides": {
    "compact": { /* bounded spacing/typography/density adjustments for mobile */ },
    "medium": { ... },
    "expanded": { ... }
  },
  "assets": { ... },
  "protectedShell": { ... }
}
```

#### Complete Semantic Token Groups & Bounds

| Group | Semantic Token Keys | DTCG 2025.10 `$type` | Validation Bounds & Notes |
|---|---|---|---|
| **`background`** | `canvas`, `rail`, `input`, `codeBlock`, `scrim` | `color` (sRGB hex `#RRGGBB` or `#RRGGBBAA` for `scrim`) | `canvas`, `rail`, `input`, `codeBlock` MUST be opaque (`alpha == 1.0`). |
| **`foreground`** | `primary`, `secondary`, `muted`, `inverse`, `onAccent`, `onDanger`, `link` | `color` (opaque sRGB) | `primary` vs `background.canvas`/`surface.*` >= 4.5:1; `muted` vs `background.canvas` >= 3.0:1; `onAccent` vs `accent.solid` >= 4.5:1 (upgraded from v1's 3.0:1 for button legibility). |
| **`surface`** | `base`, `elevated`, `sunken`, `hover`, `selected`, `popover` | `color` | `base`, `elevated`, `sunken`, `popover` opaque; `hover`, `selected` may carry alpha. |
| **`accent`** | `primary`, `solid`, `subtle`, `focus`, `selection`, `success`, `warning`, `danger`, `info` | `color` | `focus` vs `background.canvas` and `surface.base` >= 3.0:1 (WCAG 1.4.11). |
| **`border`** | `subtle`, `default`, `strong`, `focus`, `divider` | `color` / `border` | Interactive control `border.default` or `surface` edge >= 3.0:1 against adjacent background when border is the primary affordance. |
| **`spacing`** | `xxs`, `xs`, `sm`, `md`, `lg`, `xl`, `xxl` | `dimension` (`px` or `rem`) | Monotonic non-negative, bounded `[0px, 64px]`. |
| **`radius`** | `none`, `badge`, `indicator`, `control`, `chip`, `card`, `composer`, `dialog`, `avatar`, `sheet`, `pill` | `dimension` (`px`) | Bounded `[0px, 999px]` (`pill` capped at `999px`; all 14 v1 radii preserved without dropping keys). |
| **`typography`** | `fontFamilySans`, `fontFamilyMono`, `fontFamilyCjkFallback`, `scale` (`xs`, `sm`, `base`, `lg`, `xl`, `heading`), `weights` (`regular`, `medium`, `semibold`, `bold`), `lineHeight` (`tight`, `base`, `relaxed`) | `typography` / `fontFamily` / `dimension` / `fontWeight` / `number` | `scale.base` in `[12px, 22px]`; `lineHeight.base` in `[1.35, 2.0]` (CJK default `1.65`); font names sanitized against CSS injection (`;` `{` `}` `url(` rejected). |
| **`elevation`** | `none`, `sm`, `md`, `lg`, `popover`, `sheet` | `shadow` (DTCG composite: `color`, `offsetX`, `offsetY`, `blur`, `spread`) | Max 2 shadow layers per token; `blur <= 48px`, `spread <= 16px`, `|offset| <= 32px` (GPU/WebView perf budget). |
| **`opacity`** | `surface`, `elevated`, `backdrop`, `disabled` | `number` | `surface`/`elevated` in `[0.85, 1.0]`; `backdrop` in `[0.30, 0.85]`; `disabled` in `[0.38, 0.70]`. |
| **`density`** | `preset` (`compact` \| `comfortable` \| `spacious`), `spacingScale`, `rowPaddingY` | enum + `number` / `dimension` | `spacingScale` in `[0.80, 1.35]`. Never reduces interactive hit targets below platform floor (`44pt`/`48dp`). |
| **`iconStyle`** | `family` (`outlined` \| `rounded` \| `sharp` \| `filled`), `strokeWidthPx`, `sizeSm`, `sizeMd`, `sizeLg` | enum + `dimension` | Uses bundled vector icon sets only; `strokeWidthPx` in `[1.0, 2.5]`. |
| **`motion`** | `reducedMotion`, `durationFastMs`, `durationBaseMs`, `durationSlowMs`, `toastDurationMs`, `easingStandard` (`cubicBezier`) | `duration` / `cubicBezier` / `boolean` | Hard caps: `durationFastMs <= 150ms`, `durationBaseMs <= 300ms`, `durationSlowMs <= 500ms`, `toastDurationMs in [1500ms, 8000ms]`, `cubicBezier` `x in [0, 1]`. No infinite/looping decorative animations. |
| **`componentStyles`** | Bounded slots for `messageBubble` (radius, border, surface), `composer` (radius, border, elevation), `sidebar` (surface, itemRadius), `card` (radius, border, elevation), `badge` (radius, fillStyle), `button` (radius, primaryElevation) | token aliases (`{...}`) or typed primitives | Strictly allowlisted slot keys; **zero** arbitrary CSS properties, selectors, or layout geometry (`position`, `z-index`, `display`, `visibility`, `pointer-events` forbidden). |

#### Light/Dark Auto-Switch & Device Overrides
- **`colorModePolicy.autoSwitch`**: `"system"` (follows OS `prefers-color-scheme` / Android `Configuration.UI_MODE_NIGHT_MASK` / iOS `UITraitCollection.userInterfaceStyle` / Windows `egui` system theme) or `"manual"` (pinned to `defaultMode`).
- **`modes`**: A single Theme Package v2 can ship both `dark` and `light` (and optionally `oled`, `high_contrast`) modifier tables, resolved via DTCG Resolver `modifiers.theme`. If a theme omits the OS-requested mode, the resolver falls back cleanly to `defaultMode` without crashing or mixing partial palettes.
- **`deviceOverrides`**: Scoped strictly to `compact`, `medium`, and `expanded` breakpoints and restricted to `spacing`, `density`, `typography.scale`, `radius.sheet`, and `elevation` (cannot weaken contrast or protected shell rules).

### 3.2 Deterministic 5-Layer Resolution Precedence

Aligned with DTCG Resolver 2025.10 (`resolutionOrder`: Input validation -> Layer flattening -> Alias resolution -> Immutable floor verification):

```text
Layer 1: Built-in Defaults (builtin.dark / builtin.light / builtin.oled / builtin.high_contrast)
   │  (overridden by)
   ▼
Layer 2: Active Theme Package (validated Tier 0 `client-theme` v2 release + resolved colorMode modifier)
   │  (overridden by)
   ▼
Layer 3: Allowed Device & User Overrides
         • Device breakpoint (`deviceOverrides[compact|medium|expanded]`)
         • User accessibility & OS signals (OS `prefers-color-scheme`, `prefers-reduced-motion`,
           `prefers-contrast: more`, Dynamic Type / font scale `0.85x..2.0x`, user density preference)
   │  (overridden by)
   ▼
Layer 4: Allowed Local Styles (scoped surface / workspace / channel accent or density overrides
         strictly limited to allowlisted non-protected semantic tokens)
   │  (clamped & verified by)
   ▼
Layer 5: IMMUTABLE Protected Shell & Accessibility Floor  [CANNOT BE OVERRIDDEN]
         • TrustedShellChrome palette pinned to `ProtectedPalette::BUILTIN`
         • `allowHideApprovalOrStop == false`, `allowMutateLayoutShell == false`
         • `minProtectedButtonOpacity == 1.0`, `minProtectedButtonFontSizePx >= 13.0`
         • WCAG AA text contrast >= 4.5:1 (7.0:1 in High Contrast), non-text/focus >= 3.0:1
         • Focus outline width >= 2.0px (3.0px in High Contrast)
         • Min touch target: 48dp Android / 44pt iOS / 44px Mobile Web / 24px Desktop
         • OS `prefers-reduced-motion == true` => forces `transitionMs = 0`, `reducedMotion = true`
```

**Fail-Closed Behavior**:
- If Layer 2 (Active Theme) fails schema, alias-cycle, asset, or WCAG contrast validation at parse time, it is **rejected and quarantined** via `SafeStartController`, falling back to `LKG` -> `BuiltinSafeStart`.
- If Layer 3 or Layer 4 produces a combined token that violates Layer 5 (e.g., a local accent color lowers `onAccent` contrast below 4.5:1), the resolver **rejects the offending local override** (falling back to the Layer 2/Layer 1 value for that slot) and emits a structured diagnostic warning—never rendering unreadable text or obscured controls.

### 3.3 Verified Asset References Contract

Tier 0 Theme Engine v2 replaces v1's bare `assetRefs: Map<String, String>` with a strictly verified `assets` manifest table:

```json
"assets": {
  "chatWallpaper": {
    "ref": "artifact:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "slot": "canvas_background_pattern",
    "mimeType": "image/webp",
    "byteSize": 48120,
    "widthPx": 512,
    "heightPx": 512,
    "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "provenance": {
      "source": "studio_bundled",
      "licenseSpdx": "CC0-1.0",
      "attribution": "Built-in geometric tile"
    }
  }
}
```

#### Hard Security & Resource Invariants
1. **Opaque References Only**: `ref` MUST match `^builtin:[a-z0-9._-]{1,64}$` or `^artifact:[a-f0-9]{64}$`. Any `http://`, `https://`, `data:`, `blob:`, `file:`, `javascript:`, or relative path traversal (`..`) is rejected with `THEME_EXTERNAL_URL_FORBIDDEN`.
2. **Strict MIME Allowlist (Zero Active Content)**:
   - **Allowed**: `image/png`, `image/webp`, `image/avif` (static raster only; animated WebP/AVIF rejected when `reducedMotion` or exceeding frame limit `1`).
   - **Explicitly Forbidden**: `image/svg+xml` (prevents SVG `<script>`, `<foreignObject>`, SMIL, and external `<use>`), `text/css`, `text/html`, `application/javascript`, `application/wasm`, arbitrary font binaries unless shipped in the app bundle (`builtin:` font stacks only in Phase 1).
3. **Byte, Dimension & Decode Memory Budgets**:
   - Max `16` asset entries per theme (down from v1's unverified `32`).
   - Max single asset size: `256 KiB`; max total theme asset payload: `1,024 KiB` (`1 MiB`).
   - Max image dimensions: `2048 x 2048` px (`<= 4,194,304` pixels per image).
   - Max total decoded RGBA memory budget per active theme: `16 MiB` (`sum(width * height * 4) <= 16_777_216`), preventing decompression bombs on mobile WebViews and `egui` GPU textures.
   - Magic-byte verification + full decode check MUST match declared `mimeType`, `widthPx`, `heightPx`, and `sha256` before activation.
4. **License & Provenance**: Every non-builtin asset MUST declare `provenance.source`, `provenance.licenseSpdx` (validated against an allowlist or `"USER_OWNED"`), and optional `attribution` so creator/UGC attribution and audit trails are preserved.
5. **Contrast Over Background Assets**: Any `canvas_background_pattern` asset is composited with an enforced scrim overlay (`opacity <= 0.15` or solid backing card) so text readability over patterned backgrounds never violates WCAG 1.4.3.

---

## 4. Cross-Platform Unification & Remediation Roadmap

To close every reachability gap audited in Section 1 using Theme Engine v2:

1. **Unify `client-theme` v2 + `DesignTokensProjection`**:
   - Add `ThemeManifestV2`, DTCG 2025.10 resolver (`resolve_theme(defaults, active, device_user, local) -> ResolvedThemeSnapshot`), and v1->v2 upgrader in `client-theme`.
   - Move `builtin_warm_light()` into `client-theme/src/builtins.rs` (eliminating Web/Mobile duplication).
   - Add `prefers-reduced-motion` and `prefers-contrast` CSS media rules to `DesignTokensProjection::to_css_root_block()` and `client-mobile-shell/src/html_shell.rs`.
2. **Fix Desktop (`client-app-desktop`)**:
   - Standardize `StudioPackageKind::as_str()` to `"client-theme"` / `"client-ui"` (fixing the underscore mismatch in `studio_panel.rs:28–29, 613`).
   - Wire `BridgeEvent::StudioOutcome(Activated | RolledBack)` in `state.rs:778` to validate `rel.artifact` via `client-theme`, update `self.theme` + `self.core.active_theme`, call `apply_theme_to_egui(ctx, &self.theme)`, and persist LKG via `SafeStartController::mark_startup_succeeded()`.
   - Wire `approve_preview_proposal()` / `persist_approved_proposal()` buttons in `studio_panel.rs::render()`.
3. **Fix Web (`client-app-web`)**:
   - Add `DomPatchRegion::ThemeTokens` (`<style id="rust-theme-tokens">`) to `dom_patch.rs`, inject `theme_css_root_block()` on mount and theme change, and migrate `web-shell/app.css` from 3 hardcoded `[data-theme]` blocks to `--aiagent-*` variables.
   - Parse `active_theme_release.artifact` inside `apply_studio_state_response()` into `ctrl.state.active_theme` and persist `SafeStartController` state via a `WebStorageThemeStorage` adapter (`localStorage`).
   - Implement a shared HTML renderer for Tier 1 `CanonicalUiSurfaceV1` (usable by Web, Android, and iOS).
4. **Fix Android (`client-app-android` + `android/`)**:
   - **P0 Bugfix**: Replace all `--v8-color-*` references in `android/app/src/main/assets/mobile.css` with `--aiagent-color-*` (and `--aiagent-protected-*` for `.trusted-shell-bar`) so theme switching immediately renders on Android.
   - Add missing `StudioApprove`, `StudioInstall`, `StudioActivate`, `StudioRevoke` commands to `AndroidCommand`, `worker.rs`, and `bridge_contract.rs`; add declarative Studio panel UI (bottom sheet on `compact`) in `render.rs`; expose vetted Studio + `set_theme_json` actions in `MainActivity.kt::ALLOWED_WEB_ACTIONS` (with native re-auth gate for rollback/approve).
   - Wire `SafeStartController` backed by Android `filesDir` (`FsThemeStorage`) and apply activated Studio themes to `session.state.active_theme`.
5. **Fix iOS (`client-app-ios` + `ios/`)**:
   - Complete Studio UI controls in `dom_patch.rs` (generate form, preview, approve, install, activate, revoke, rollback with native re-auth) inside an adaptive bottom sheet, and expose a visible theme/Studio entry button in `shell_html.rs`.
   - Apply activated `client-theme` release artifacts to `session.app.active_theme` -> `MobileDomPatchRegion::ThemeTokens`, and back `SafeStartController` with app-sandbox file storage (`FsThemeStorage`).

---

## 5. Verification & Source References

- **Repository files audited** (HEAD `1bf7e4a6d750230467c01ba49348218b3cf7d34b`):
  - `client-ui-rs/crates/client-theme/src/{lib.rs,builtins.rs,safe_start.rs,snapshot.rs,storage.rs}`
  - `client-ui-rs/crates/client-ui-model/src/{types.rs,validator.rs}`
  - `client-ui-rs/crates/client-view-model/src/tokens.rs`
  - `client-ui-rs/crates/client-render-egui/src/theme_bridge.rs`
  - `client-ui-rs/crates/client-app-desktop/src/{shell.rs,studio_panel.rs,product_bridge.rs,chat_view.rs,state.rs}`
  - `client-ui-rs/crates/client-app-web/src/{lib.rs,dom_patch.rs,browser_adapter.rs,browser_executor.rs,workspace/settings.rs}` & `web-shell/app.css`
  - `client-ui-rs/crates/client-app-android/src/{lib.rs,render.rs,worker.rs,bridge_contract.rs,jni_bridge.rs}` & `android/app/src/main/{java/com/aiagent/spaces/MainActivity.kt,assets/mobile.css,assets/spaces_v8_mobile.html}`
  - `client-ui-rs/crates/client-app-ios/src/{session.rs,dom_patch.rs,shell_html.rs,parity.rs}` & `ios/AiAgentSpaces/SpacesWebView.swift`
  - `client-ui-rs/crates/client-mobile-shell/src/{dom_patch.rs,html_shell.rs,lifecycle.rs,navigation.rs,parity.rs}`
- **External Specifications & Policies**:
  - W3C Design Tokens Community Group, *Design Tokens Format Module 2025.10* (Final Community Group Report, 28 Oct 2025): [https://www.designtokens.org/TR/2025.10/format/](https://www.designtokens.org/TR/2025.10/format/)
  - W3C Design Tokens Community Group, *Design Tokens Resolver Module 2025.10* (Final Community Group Report, 28 Oct 2025): [https://www.designtokens.org/TR/2025.10/resolver/](https://www.designtokens.org/TR/2025.10/resolver/)
  - Apple Developer, *App Review Guidelines* (updated 16 Oct 2026 — §§ 1.2, 1.2.1, 2.5.2, 2.5.6, 2.5.19, 4.7, 4.7.1–4.7.5): [https://developer.apple.com/app-store/review/guidelines/](https://developer.apple.com/app-store/review/guidelines/)
  - Apple Developer, *Mini Apps Partner Program*: [https://developer.apple.com/programs/mini-apps-partner/](https://developer.apple.com/programs/mini-apps-partner/)
  - Google Play Console Help, *Device and Network Abuse*: [https://support.google.com/googleplay/android-developer/answer/16559646?hl=en](https://support.google.com/googleplay/android-developer/answer/16559646?hl=en)
  - W3C, *Web Content Accessibility Guidelines (WCAG) 2.2* (W3C Recommendation, 12 Dec 2024): [https://www.w3.org/TR/WCAG22/](https://www.w3.org/TR/WCAG22/) and [Quick Reference](https://www.w3.org/WAI/WCAG22/quickref/)
  - Google Material Design 3, *Layout & Adaptive Breakpoints* (May 2026 update): [https://m3.material.io/foundations/layout/layout-overview](https://m3.material.io/foundations/layout/layout-overview)
  - Apple Human Interface Guidelines, *Layout & Touch Targets*: [https://developer.apple.com/design/human-interface-guidelines/designing-for-games](https://developer.apple.com/design/human-interface-guidelines/designing-for-games)
