# Independent Reviewer B — Round 2 Re-Audit Report
## Scope: Rust, UI IR v2, Extension Host, 4-Platform Renderers, Shared HTML, `node.repeat`, & WCAG

- **Reviewer:** Independent Reviewer B (did not author any reviewed code)
- **Repository:** `/working_dir/c_8c4a41c3318841fd/repo`
- **Branch / Code HEAD:** `integration/customization-platform-v2` @ `0a6c164e4e9bc79fb72278814884318c33c21b00` (compared against Round 1 `f426bcc2` and PR `#168` base `1bf7e4a6d750230467c01ba49348218b3cf7d34b`)
- **Date:** 2026-12-10
- **Final Verdict:** **PASS**
- **Severity Counts:** **P0: 0** | **P1: 0** | **P2: 2**

---

## Executive Summary

All **3 P0** and **3 P1** findings from Round 1 (`reviewer-b-rust-renderers.md`) — plus all 3 Round 1 P2 polish items — have been cleanly remediated at `0a6c164e4e9bc79fb72278814884318c33c21b00` with **zero** newly introduced P0/P1 regressions, **zero** `Cargo.toml`/`Cargo.lock` changes, and **zero** React/JS/TS resurrection.

---

## Round 1 Finding-by-Finding Verification

| ID | Round 1 Finding | Status | Exact Verification Evidence (`file:line` & symbol) |
| --- | --- | --- | --- |
| **P0-1** | Unescaped raw HTML sink (`preview_html`) in Web Studio 2.0 (`CUI-T18`) | **RESOLVED** | `client-ui-rs/crates/client-app-web/src/customization_v2_ui.rs:331-346` (`render_studio_v2_html`): audits `&state.preview_html` via `CuiT18Policy::default().audit_strict_csp_html(&state.preview_html)` before emitting `.v2-studio-preview`, failing closed to an escaped alert banner on any violation. |
| **P0-2** | Platform 2.0 unreachable in live runtimes across all 4 platforms | **RESOLVED** | **Desktop:** `client-app-desktop/src/state.rs:24-25, 112-113, 315-316, 1396-1404` wires `platform_v2_shell: DesktopPlatformV2ShellState` and `studio_v2: DesktopStudioV2Controller` into `DesktopAppState` and renders both in `CenterView::Studio`. **Web:** `client-app-web/src/lib.rs:660-688, 1330-1336, 2349, 2372, 6435-6453` mounts `render_full_panel_html()` in Studio, mounts `render_slots_html()` into `#v8-customization-v2-slots` in the live shell, and exports `web_app_dispatch_v2_action`. **Android:** `client-app-android/src/lib.rs:357-374, 467, 515, 1827-1884, 1899-1900, 2808-2818` and `jni_bridge.rs:134-146` wire all 7 `AndroidCommand` v2 variants, `AndroidAppSession::customization_v2` (reset on `Logout`), `render_skeleton_html` -> `render_skeleton_with_customization_v2`, and JNI `nativeRenderExtensionsV2Html`. **iOS:** `client-app-ios/src/session.rs:574, 647, 898, 1604-1605`, `ffi.rs:692-772`, and `include/client_app_ios.h:177-198` move `customization_v2` onto `IosSession` (purged on `LogoutAndPurge`), wire `render_shell_html` -> `render_ios_shell_html_with_customization_v2`, and declare all 3 C-FFI symbols in `client_app_ios.h`. |
| **P0-3** | Web & Mobile bypass shared `client_view_model::html_surface::render_surface_v2_html` (`ADR-044` Decision 4) | **RESOLVED** | **Web:** `client-app-web/src/customization_v2_ui.rs:25, 154-179` removes the duplicate stub renderer and delegates `render_surface_v2_html` / `render_surface_v2_html_for_slot` directly to `client_view_model::html_surface::render_surface_v2_html`. **Mobile:** `client-mobile-shell/src/customization_v2.rs:28, 240-241, 365-373, 710, 850-859` renders every loaded `SurfaceV2` via `render_shared_surface_v2_html` and embeds the 29-component output in `.ext-card-surface`. |
| **P1-1** | `node.repeat` (`RepeatSpecV2`) unimplemented in renderers | **RESOLVED** | **Shared HTML (Web + Mobile):** `client-view-model/src/html_surface.rs:11-12, 151, 206-294` expands `node.repeat` with `item_var` + `$index` scoping, enforcing `repeat.max_items.unwrap_or(MAX_COLLECTION_ITEMS).min(MAX_COLLECTION_ITEMS)` and `MAX_EXPANDED_NODES_PER_SURFACE = 512` (tested at `:755-888`). **Desktop egui:** `client-render-egui/src/v2_renderer.rs:13-14, 226-228, 258-314` implements matching bounded `node.repeat` expansion with `ui.push_id` and `MAX_EXPANDED_NODES_PER_SURFACE = 512` (tested at `:892-1030`). |
| **P1-2** | WCAG AA contrast floor bypass on `foreground/surfaceElevated` & unverified `component_overrides` | **RESOLVED** | `client-theme/src/tokens_v2.rs:841-869` (`enforce_wcag_floor`) adds a cohesive post-fallback re-check across all 3 pairs (`foreground/background`, `foreground/surface`, `foreground/surface_elevated`) resetting all 4 tokens to `safe_defaults` if any pair remains `< 4.5:1`. `tokens_v2.rs:910-940` enforces `>= 4.5:1` on `component_overrides` `foreground`/`background` pairs (checked against resolved semantic counterparts when only one is overridden) and strips failing overrides. |
| **P1-3** | Android & iOS mount helpers inject inline `<style id="rust-theme-v2-tokens">` tags | **RESOLVED** | **Android:** `client-app-android/src/render.rs:588-601` removes `<style id="rust-theme-v2-tokens">` and passes escaped CSSOM JSON via `data-theme-v2-cssom` on `#v8-customization-v2-host`. **iOS:** `client-app-ios/src/shell_html.rs:346-354, 507-521` removes `<style id="rust-theme-v2-tokens">`, emits `data-theme-v2-cssom`, and applies it via `applyInitialThemeV2Cssom()` -> `window.aiagentApplyThemeV2Cssom` (blocking `--aiagent-protected-*` at `:339`). |

### Round 1 P2 Items Also Verified Resolved
- **Round 1 P2-1 (Desktop Safe Mode button styling & theme reset):** Resolved in `client-render-egui/src/v2_renderer.rs:850-884` (explicit `ProtectedShellTokens` styling on `Exit Safe Mode`, `Run Bisect`, `Rollback LKG`) and `client-app-desktop/src/shell.rs:199-201` + `studio_panel.rs:1214-1220` (resets `theme_v2` to built-in defaults on `enter_safe_mode`).
- **Round 1 P2-2 (Web `tone` class sanitization):** Resolved automatically via delegation to `client_view_model::html_surface` (`sanitize_token_class`).
- **Round 1 P2-3 (`component_overrides` `radius`/`padding` bounds):** Resolved in `client-theme/src/tokens_v2.rs:763-783` (`0..=24px` for `radius`, `0..=32px` for `padding`).

---

## Remaining P2 Polish Items (Non-Blocking, 2)

1. **[P2-1] Web `data-v2-*` HTML action attribute names vs. `handle_*_action` dispatch strings**
   - **Locations:** `client-app-web/src/customization_v2_ui.rs:371, 386, 398, 426, 436` vs. `:618-721`; `client-app-web/src/lib.rs:6435-6453`.
   - **Details:** Rendered buttons emit `data-v2-mgr-action="toggle"|"revoke"|"install-pkg"|"promote-lkg"`, `data-v2-safe-action="restore-standard"|"rollback-lkg"`, and `data-v2-bisect-action="abort"`, whereas `handle_manager_action` / `handle_safe_mode_action` / `handle_bisect_action` match `"enable"|"disable"|"install_marketplace"`, `"enter"|"exit"|"rollback_lkg"`, and `"start"|"reset"`. Aligning these action strings and connecting the DOM click delegate to `web_app_dispatch_v2_action` will make every Web control button click end-to-end functional without JS glue mapping.
2. **[P2-2] Mobile host asset boot hooks (`spaces_v8_mobile.html` & legacy PR `#168` iOS CSP `unsafe-inline`)**
   - **Locations:** `client-ui-rs/android/app/src/main/assets/spaces_v8_mobile.html`, `client-ui-rs/crates/client-app-ios/src/shell_html.rs:75`.
   - **Details:** Android's bundled `spaces_v8_mobile.html` does not yet mirror iOS's `applyInitialThemeV2Cssom()` helper to consume `data-theme-v2-cssom` automatically on mount, and `shell_html.rs:75` retains the pre-existing PR `#168` `style-src 'unsafe-inline'; script-src 'unsafe-inline'` for the host WebView bridge script (`317-459`). Moving the PR `#168` host bridge script/styles to static `aiagent-app://` assets can follow in a dedicated CSP hardening pass.

---

## Regression & Dependency Invariance Check

- **`Cargo.toml` / `Cargo.lock` diff from PR `#168` base (`1bf7e4a6`):** **0 changes** (PASS).
- **React / JS / TS / `package.json` diff from PR `#168` base (`1bf7e4a6`):** **0 files** (PASS).
- **New P0/P1 regressions introduced in Round 2 remediation:** **0** (PASS).

---

## Final Verdict

**PASS** — **P0: 0 | P1: 0 | P2: 2**. Approved for Phase 9 Final Acceptance from the Rust / UI IR v2 / Extension Host / Theme v2 / 4-Platform Renderer audit perspective.
