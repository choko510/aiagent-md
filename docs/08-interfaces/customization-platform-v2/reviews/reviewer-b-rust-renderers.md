# Independent Reviewer B — Phase 9 Final Acceptance Review
## Scope: Rust / UI IR v2 / Extension Host / Theme v2 / Compatibility / All 4 Renderers

- **Reviewer:** Independent Reviewer B (did not author any reviewed code)
- **Repository:** `/working_dir/c_8c4a41c3318841fd/repo`
- **Branch / Commit:** `integration/customization-platform-v2` @ `f426bcc2` (base PR `#168` `1bf7e4a6d750230467c01ba49348218b3cf7d34b`)
- **Date:** 2026-12-10
- **Final Verdict:** **FAIL**
- **Severity Counts:** **P0: 3** | **P1: 3** | **P2: 3**

---

## Executive Summary

The core Rust libraries (`client-ui-model`, `client-theme`, `client-core`, `client-view-model`, `client-transport`) are well-structured, strictly conform to `ADR-044` budgets and zero-dependency rules (`0` changes to `Cargo.toml`/`Cargo.lock`, `0` React/JS/TS resurrection), preserve UI IR v1 backward compatibility, and implement all 11 conflict categories, iterative bounded expression evaluation, pure-Rust SemVer 2.0.0, and revocation tombstones cleanly.

However, **final acceptance FAILS** due to **3 P0 blockers** in the renderer and platform integration layers:
1. **P0-1 (`CUI-T18` violation):** Unescaped raw HTML sink in Web Studio 2.0 (`customization_v2_ui.rs:547-551`).
2. **P0-2 (4-Platform Reachability):** Platform 2.0 is **not wired into the live application runtime or native bridges on any of the 4 platforms** (Desktop, Web, Android, iOS) — all Platform 2.0 shells/controllers/FFI/bridge actions are currently reachable only from unit/integration tests.
3. **P0-3 (`ADR-044` Decision 4 violation):** Web and Mobile renderers bypass the shared `client_view_model::html_surface::render_surface_v2_html` 29-component renderer; Web reimplements a partial stub renderer (missing `when`, `repeat`, `expr`, `data_model`, and 13 interactive/complex components), and Mobile renders only a summary card (`title` + `fallback_text` + 1st action).

---

## Audit Findings

### P0 — Release Blockers (3)

#### [P0-1] Unescaped raw HTML sink (`preview_html`) in Web Studio 2.0 violates CUI-T18
- **Location:** `client-ui-rs/crates/client-app-web/src/customization_v2_ui.rs:473, 547-551`
- **Details:** `render_studio_v2_html` appends `&state.preview_html` directly into the output HTML without escaping or passing it through `CuiT18Policy::audit_strict_csp_html`:
  ```rust
  if !state.preview_html.is_empty() {
      html.push_str("<div class=\"studio-v2-preview-frame\">");
      html.push_str(&state.preview_html);
      html.push_str("</div>");
  }
  ```
  Because `StudioV2WebState` derives `Deserialize` (`customization_v2_ui.rs:473`), any deserialized or externally supplied `preview_html` bypasses CUI-T18 and can inject `<script>`, `on*=`, or inline `style=` into the Studio DOM.
- **Required Fix:** Gate `state.preview_html` through `CuiT18Policy::audit_strict_csp_html` at the sink (failing closed to an escaped diagnostic notice on rejection), or better, store validated `SurfaceV2` in `StudioV2WebState` and render strictly via `client_view_model::render_surface_v2_html`.

#### [P0-2] Platform 2.0 is unreachable in live runtimes across all 4 platforms (Desktop, Web, Android, iOS)
- **Locations:**
  - **Desktop:** `client-ui-rs/crates/client-app-desktop/src/state.rs:24-25, 111, 312, 1110` vs. `client-app-desktop/src/shell.rs:110, 221` and `client-app-desktop/src/studio_panel.rs:1048`.
    - The live desktop app (`state.rs`) only instantiates v1 `StudioPanelState` and calls v1 `render_trusted_desktop_shell_bar`. `DesktopPlatformV2ShellState`, `render_desktop_platform_v2_shell`, and `DesktopStudioV2Controller` have **zero** callers outside `client-app-desktop/tests/platform_v2_desktop_tests.rs`.
  - **Web:** `client-ui-rs/crates/client-app-web/src/lib.rs:350, 423, 6376-6398`.
    - `WebAppController` initializes `customization_v2: WebCustomizationV2Runtime::new_empty()` (`lib.rs:423`) and never populates it from `/v1/ui/customization/v2/*` or mounts `render_slots_html()`, `render_studio_v2_html()`, `render_extension_manager_html()`, or `render_safe_mode_bisect_html()` into `patch_dom()`. Only 3 read-only/static `#[wasm_bindgen]` helpers (`web_app_cui_t18_status_json`, `web_app_render_v2_slots_html`, `web_app_apply_theme_v2_cssom`) exist at `lib.rs:6376-6398`, with no load/mutate/action entrypoint and no frontend callers.
  - **Android:** `client-ui-rs/crates/client-app-android/src/bridge_contract.rs:422-469`, `client-app-android/src/render.rs:130, 580-606`, `client-app-android/src/jni_bridge.rs:127`, `client-app-android/src/lib.rs:2723-2726`.
    - `bridge_contract.rs` registers 7 `NativeOnly` Platform 2.0 actions (`apply_customization_v2`, `render_extensions_v2`, `enter_safe_mode_v2`, `exit_safe_mode_v2`, `studio_v2_generate`, `studio_v2_patch`, `studio_v2_rollback`), and `render.rs` defines `render_skeleton_with_customization_v2`, but `AndroidAppSession` does not store `MobileCustomizationV2State` or dispatch any of the 7 actions, `jni_bridge.rs:127` still calls v1 `render_skeleton_html` (leaving `<div id="v8-customization-v2-host"></div>` permanently empty), and `MainActivity.kt` has zero Platform 2.0 integration.
  - **iOS:** `client-ui-rs/crates/client-app-ios/src/ffi.rs:473-490, 705-815`, `client-app-ios/src/session.rs:894`, `client-app-ios/include/client_app_ios.h:1-182`, `client-app-ios/src/shell_html.rs:300, 497`.
    - `ffi.rs` exports 3 `extern "C"` functions (`aiagent_ios_apply_customization_v2_json`, `aiagent_ios_render_extensions_html`, `aiagent_ios_enter_safe_mode`), but none are declared in `include/client_app_ios.h` or called from Swift (`client-ui-rs/ios/`). `aiagent_ios_render_shell_html` calls `render_ios_shell_html` rather than `render_ios_shell_html_with_customization_v2`, leaving `#v8-customization-v2-host` empty on initial mount.
- **Required Fix:** Wire Platform 2.0 state, rendering, theme application, Studio 2.0, Extension Manager, and Safe Mode controls into the live entrypoints on Desktop (`state.rs`), Web (`lib.rs` `patch_dom` + transport), Android (`lib.rs` + `jni_bridge.rs` + `MainActivity.kt`), and iOS (`include/client_app_ios.h` + `session.rs` + Swift bridge).

#### [P0-3] Web and Mobile renderers bypass `client_view_model::html_surface::render_surface_v2_html`, violating `ADR-044` Decision 4
- **Locations:**
  - Spec: `docs/08-interfaces/customization-platform-v2/adr/ADR-044-customization-platform-v2.md:21-22`
  - Shared renderer (unused in production): `client-ui-rs/crates/client-view-model/src/html_surface.rs:109` (only called in `client-view-model/tests/host_and_html_v2_tests.rs`)
  - Web duplicate stub renderer: `client-ui-rs/crates/client-app-web/src/customization_v2_ui.rs:165-371`
  - Mobile summary-only renderer: `client-ui-rs/crates/client-mobile-shell/src/customization_v2.rs:326-401, 807-864`
- **Details:**
  - `ADR-044` Decision 4 requires Web, Android WebView, and iOS WKWebView to *"share one pure-Rust CUI-T18-compliant 29-component HTML/DOM renderer (`client-view-model::html_surface`)"*.
  - `client-app-web/src/customization_v2_ui.rs` reimplements its own `render_node_html` (`lines 165-371`), ignoring `node.when`, `node.repeat`, `expr`, and `surface.data_model`, rendering 7 input components (`Toggle`, `Select`, `TextInput`, `NumberInput`, `DateTimeInput`, `Slider`, `ChoiceGroup`) as inert `<div><span>label</span></div>` placeholders (`lines 336-348`), and collapsing `Form`, `Tabs`, `Accordion`, `Table`, `Chart`, `Image` into generic `<div class="v2-widget">` wrappers (`lines 349-369`).
  - `client-mobile-shell/src/customization_v2.rs` (`render_extension_card`, `lines 807-864`) never renders `SurfaceV2` nodes at all — it only displays `title`, `fallback_text`, and `surface.actions.first()` (`line 359`), dropping every UI IR v2 component (`Metric`, `Progress`, `List`, `KeyValue`, `Callout`, etc.).
- **Required Fix:** Delegate both Web (`customization_v2_ui.rs`) and Mobile (`client-mobile-shell/src/customization_v2.rs`) surface rendering directly to `client_view_model::html_surface::render_surface_v2_html`.

---

### P1 — High / Major Issues (3)

#### [P1-1] `node.repeat` (`RepeatSpecV2`) is not implemented in any renderer
- **Locations:**
  - `client-ui-rs/crates/client-view-model/src/html_surface.rs:195-230` (`render_node_html`)
  - `client-ui-rs/crates/client-render-egui/src/v2_renderer.rs:241-272` (`render_node_v2`)
  - `client-ui-rs/crates/client-app-web/src/customization_v2_ui.rs:165-182` (`render_node_html`)
- **Details:** `v2.rs` validates `RepeatSpecV2` and `compatibility.rs:978-984` counts `repeat.max_items` toward `MAX_EXPANDED_NODES_PER_SURFACE (512)`, but none of the renderers inspect `node.repeat` or expand collections from `surface.data_model`. Any extension using `repeat` renders only a single unexpanded template node.
- **Required Fix:** Implement bounded iterative `node.repeat` expansion (capped by `min(repeat.max_items, MAX_COLLECTION_ITEMS)` and `MAX_EXPANDED_NODES_PER_SURFACE = 512`) in `client_view_model::html_surface` and `client_render_egui::v2_renderer`.

#### [P1-2] WCAG AA contrast floor bypass on `foreground/surfaceElevated` and unverified `component_overrides` color pairs
- **Locations:**
  - `client-ui-rs/crates/client-theme/src/tokens_v2.rs:788-818`
  - `client-ui-rs/crates/client-theme/src/tokens_v2.rs:743-764`
- **Details:**
  - In `enforce_wcag_floor`, when `foreground/surface_elevated` fails `< 4.5:1`, lines `806-818` reset `tokens.surface_elevated = safe_defaults.surface_elevated.clone()` **without** re-checking contrast against `tokens.foreground`. A custom dark palette (`background: #000000`, `foreground: #FFFFFF`, `surface: #111111`, `surface_elevated: #EEEEEE`) resolved under `Light` `safe_defaults` (`surface_elevated: #FFFFFF`) passes `foreground/background` and `foreground/surface`, then resets `surface_elevated` to `#FFFFFF` — leaving `#FFFFFF` text on `#FFFFFF` (`1.0:1` contrast). Similarly, resetting `tokens.foreground = safe_defaults.foreground` at `lines 799-803` does not re-verify contrast against `tokens.background`.
  - `component_overrides` (`lines 743-764`) validates `background`/`foreground` as opaque `#RRGGBB` but never checks WCAG AA (`>= 4.5:1`) contrast between overridden foreground and background.
- **Required Fix:** After resetting `surface_elevated` (or `foreground`), re-check all three pairs (`foreground/background`, `foreground/surface`, `foreground/surface_elevated`) and fall back to cohesive `safe_defaults` if any pair remains `< 4.5:1`. Also enforce `>= 4.5:1` on `component_overrides` when both `foreground` and `background` are specified (or against resolved semantic counterparts when only one is specified).

#### [P1-3] Mobile mount helpers inject inline `<style>` tags and iOS shell CSP retains `'unsafe-inline'`
- **Locations:**
  - `client-ui-rs/crates/client-app-android/src/render.rs:77, 594-599`
  - `client-ui-rs/crates/client-app-ios/src/shell_html.rs:75, 307, 317-449, 504-509`
- **Details:** `ADR-044` Decision 4 mandates CSP-safe CSSOM application (`document.documentElement.style.setProperty` / `adoptedStyleSheets`) with zero inline `<style>` or `style=` relaxation. While `theme_v2_cssom_json` and `window.aiagentApplyThemeV2Cssom` exist, `render_skeleton_with_customization_v2` and `render_ios_shell_html_with_customization_v2` inject `<style id="rust-theme-v2-tokens">...</style>`, and `shell_html.rs:75` retains `style-src 'unsafe-inline'; script-src 'unsafe-inline'` (hosting the pre-existing PR `#168` WebView bridge `<script>` at `lines 317-449` and `onsubmit=` at `line 307`). Note that `theme_v2_root_css_vars` (`client-mobile-shell/src/customization_v2.rs:640-646`) strips `<`, `>`, `;`, `{`, `}` from values, so there is no direct CSS/HTML breakout via Theme v2 tokens, but strict zero-`unsafe-inline` CSP is not yet met on iOS/Android initial mount.
- **Required Fix:** Apply initial Theme v2 tokens via CSSOM `setProperty` (or `adoptedStyleSheets`) on both Android and iOS, and move the iOS host bridge script/styles to bundled `aiagent-app://` static assets so `unsafe-inline` can be removed from `shell_html.rs:75`.

---

### P2 — Minor / Polish Issues (3)

#### [P2-1] Desktop Safe Mode recovery buttons inherit active `egui::Style` and `enter_safe_mode` does not reset `theme_v2`
- **Locations:** `client-ui-rs/crates/client-render-egui/src/v2_renderer.rs:788-796`, `client-ui-rs/crates/client-app-desktop/src/shell.rs:196-199, 226`
- **Details:** Unlike `EMERGENCY STOP` (`v2_renderer.rs:765-771`), `Exit Safe Mode`, `Run Bisect`, and `Rollback LKG` use default `ui.button(...)` without explicit `ProtectedShellTokens` colors/font-size. Additionally, `DesktopPlatformV2ShellState::enter_safe_mode` (`shell.rs:196-199`) sets `in_safe_mode = true` without resetting `self.theme_v2` to built-in defaults, and `render_desktop_platform_v2_shell` (`shell.rs:226`) applies `state.theme_v2` to `egui::Context` before returning early for Safe Mode.
- **Recommendation:** Style all recovery buttons explicitly from `ProtectedShellTokens`, and apply built-in `SemanticTokensV2` whenever `safe_start.in_safe_mode` is `true`.

#### [P2-2] Web `Badge`/`Callout` `tone` uses `escape_html` instead of CSS-class allowlist sanitization
- **Location:** `client-ui-rs/crates/client-app-web/src/customization_v2_ui.rs:256, 279`
- **Details:** `class="v2-badge v2-tone-{}"` uses `escape_html(tone)`, allowing whitespace-separated arbitrary class names (though quotes/tags are escaped). Resolved automatically once P0-3 delegates to `client_view_model::html_surface` (which uses `sanitize_token_class`).

#### [P2-3] `ExtensionHost::resolve_slot` auto-activates a single `Exclusive` slot claimant; `component_overrides` `radius`/`padding` lack numeric bounds
- **Locations:**
  - `client-ui-rs/crates/client-core/src/extension_host.rs:352-361`
  - `client-ui-rs/crates/client-theme/src/tokens_v2.rs:743-764`
- **Details:** Single-claimant `Exclusive` slots (`home.layout`, `workspace.dashboard`) auto-activate without an explicit `prefs.exclusive_owners` entry (multi-claimant properly emits `UserDecision`), and `component_overrides` `radius`/`padding` only check `is_safe_css_value` without numeric pixel caps.

---

## Verification Matrix (4 Mandatory Audit Axes)

| Audit Axis | Status | Verified Evidence (`file:line`) |
| --- | --- | --- |
| **1. CUI-T18 Compliance** (`<script>`, `eval`, `on*=`, `style=`, Guest WASM, escaping) | **FAIL** (`P0-1`, `P1-3`) | **Pass:** `cui_t18_guard.rs:1-413` locks Guest WASM (`wasm_enabled: false`) and audits HTML; `html_surface.rs:1-681` escapes all text/attrs and emits zero `<script>`/`on*=`/`style=`; `client-mobile-shell/src/customization_v2.rs:665-939` escapes all fields; `bridge_contract.rs:524-748` enforces duplicate-key-free, depth/size-bounded JSON. **Fail:** `customization_v2_ui.rs:547-551` raw `preview_html` sink (`P0-1`); inline `<style>` & iOS CSP `unsafe-inline` (`P1-3`). |
| **2. Protected Shell Immutability** (`protected.*`, `trusted_shell.*`, `.trusted-shell-bar`, WCAG floor) | **PARTIAL FAIL** (`P1-2`, `P2-1`) | **Pass:** `v2.rs:45-53, 455-461` rejects all 7 `RESERVED_PREFIXES` as `SPOOFED_PROTECTED_CONTROL`; `tokens_v2.rs:28-36, 281-299, 906` makes `ProtectedShellTokens` immutable post-resolution; `mobile.css:33-39, 69-79, 336-360` and `shell_html.rs:100-123, 339` pin `.trusted-shell-bar`/`.trusted-shell-header`/`.protected-recovery-bar` to `--aiagent-protected-*` and block CSSOM override. **Fail:** `tokens_v2.rs:788-818, 743-764` WCAG edge case on `surface_elevated` & `component_overrides` (`P1-2`); Safe Mode button/theme reset on desktop (`P2-1`). |
| **3. UI IR v1 Compat, `ADR-044` Budgets, 11 Conflict Categories, 4-Platform Reachability** | **FAIL** (`P0-2`, `P0-3`, `P1-1`) | **Pass:** `v2.rs:560-598, 2149-2169, 2892-2898` strict integer `schemaVersion` (`1\|2`) & v1 upgrade; `v2.rs:28-43`, `expr.rs:8-12`, `tokens_v2.rs`, `capability_engine.rs`, `compatibility.rs`, `client-mobile-shell/src/customization_v2.rs:33` match `ADR-044` ledger verbatim; `compatibility.rs:63-86` implements all 11 `ConflictCategory` variants + deterministic `snapshot_sha256`; `reference_extensions.rs:1-524` defines all 6 reference extensions; `sync_v2.rs:1-325` enforces monotonic `revocation_epoch` and tombstone retention across logout. **Fail:** 4-platform live wiring (`P0-2`), shared HTML renderer bypass (`P0-3`), unimplemented `node.repeat` (`P1-1`). |
| **4. Zero `Cargo.toml`/`Cargo.lock` Bloat & Zero React Resurrection** | **PASS** | `git diff --stat 1bf7e4a6d750230467c01ba49348218b3cf7d34b..HEAD -- '*Cargo.toml' '*Cargo.lock'` is **empty** (`0` changes). `git diff --name-status` shows **0** `.tsx`/`.jsx`/`.ts`/`.js`/`package.json` files added or modified. Pure-Rust SemVer 2.0.0 (`semver.rs:1-464`) and existing `sha256` used with zero new external crates. |

---

## Final Verdict

**FAIL** — Block merge/release until **P0-1**, **P0-2**, and **P0-3** are resolved (and strongly recommend resolving **P1-1** and **P1-2** in the same remediation pass).
