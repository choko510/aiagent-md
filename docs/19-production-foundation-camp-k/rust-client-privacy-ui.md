# Rust Client Privacy Lifecycle UI Reachability & Clippy/Fmt Remediation (`CAMP-K` / `R16-08`, `R16-10`, `R16-REV-002`, `R16-REV-004`)

- **Branch**: `integration/privacy-lifecycle-k2`
- **Scope**: Strictly additive unified Rust client changes across `client-transport`, `client-ui-model`, `client-core`, `client-view-model`, `client-render-egui`, `client-app-desktop`, and `client-app-web` (zero React, zero legacy Tauri revival, zero breaking changes to existing Desktop/Web UI or tests).

## 1. R16-10 / R16-REV-002 — Clippy Root-Cause Fix & Workspace Formatting

- **Clippy Root Cause (`R16-10`)**: `PrivacyViewModelState::apply_erasure_preview` in `client/crates/client-view-model/src/privacy.rs` previously accepted 8 positional arguments (`&mut self` + 7 parameters), failing `cargo clippy -- -D warnings` on both native and `wasm32-unknown-unknown` targets.
  - Introduced structured `ErasurePreviewInput` in `client/crates/client-view-model/src/privacy.rs` (exported from `client_view_model`) with a manual `fmt::Debug` implementation that redacts `confirm_token` as `"<REDACTED>"`.
  - Refactored `PrivacyViewModelState::apply_erasure_preview(&mut self, input: ErasurePreviewInput)` to take 2 arguments with zero `#[allow(...)]` suppressions.
- **Formatting CI Remediation (`R16-REV-002`)**:
  - Ran `cargo fmt --manifest-path client/Cargo.toml --all` across the entire `client/` workspace (resolving unsorted `pub mod privacy;` in `client/crates/client-transport/src/lib.rs`, unsorted imports in `client/crates/client-transport/src/product_http.rs`, and all touched crates).
  - Verified `cargo fmt --manifest-path client/Cargo.toml --all -- --check` exits `0`.

## 2. R16-08 / R16-REV-004 — Shipped Desktop & Web Binary Settings Reachability

### Desktop Binary (`client-app-desktop`)
- **In-App Navigation Path**: Top navigation bar `"Settings"` (`CenterView::Settings`) -> Settings section bar (`render_settings_section_bar`) -> `SettingsSectionId::Privacy` (`"Privacy & Data Lifecycle"`), or directly via `DesktopAppState::open_privacy_settings()` and the `"Open Privacy & Data Lifecycle"` button inside `SettingsSectionId::General`.
- **Panel & Action Wiring**:
  - `client/crates/client-app-desktop/src/state.rs`: mounts `SlotId::SettingsSections`, `render_settings_section_bar`, and `SettingsPrivacyPanel::render` inside `CenterView::Settings`, owns `privacy_state: PrivacyViewModelState`, `privacy_draft: SettingsPrivacyDraft`, and `last_privacy_events: SettingsPrivacyEvents`, syncs `privacy_admin` from `core.workspace.privacy_admin`, and purges privacy state on logout/session reset.
  - `client/crates/client-app-desktop/src/product_bridge.rs`: adds `BridgeCommand::ExecutePrivacy`, `BridgeEvent::PrivacyOutcome`, and `PrivacyBridgeOutcome`, routing all 11 `PrivacyActionIntent` actions (`RefreshAll`, DSAR export request/cancel/download, Erasure preview/confirm/retry, Retention policy update, Admin Legal Hold place/release, and Retention GC trigger) to `ProductClient` HTTP endpoints.
  - `client/crates/client-app-desktop/tests/privacy_settings_desktop_tests.rs`: headless egui & bridge outcome tests proving `CenterView::Settings` mounts and renders `SettingsPrivacyPanel` with fail-closed `member` vs `admin` role gating, two-step erasure confirmation enablement, and full DSAR/erasure/retention/admin state transitions.

### Web WASM Binary (`client-app-web`)
- **In-App Navigation Path**: Workspace Hub `Settings` tab (`WorkspaceTab::Settings`) -> Settings section tabs (`data-testid="settings-section-tabs"`, `data-settings-section-tab="general|privacy"`) -> `SettingsSectionId::Privacy` (`#v8-settings-privacy`), or directly via `WebAppController::open_privacy_settings()` / `ProductWorkspaceState::open_privacy_settings()`.
- **Direct URL / Deep-Link Routes** (`WebAppController::apply_legacy_url_query` -> `client_core::parse_legacy_url_query`):
  - `?tab=settings&section=privacy` -> `WorkspaceTab::Settings` + `SettingsSectionId::Privacy`
  - `?tab=privacy` -> `WorkspaceTab::Settings` + `SettingsSectionId::Privacy`
  - `?section=dsar` / `?section=erasure` / `?section=retention` -> `WorkspaceTab::Settings` + `SettingsSectionId::Privacy`
- **Panel & Event Wiring**:
  - `client/crates/client-app-web/src/workspace/settings.rs` & `client/crates/client-app-web/src/workspace/mod.rs`: renders the `SettingsSectionId` tab bar and mounts `client_view_model::render_privacy_settings_section_html(&PrivacyControlViewModel)` when `SettingsSectionId::Privacy` is active (strict CSP: zero inline `style=`, zero `<script>`, XSS-escaped).
  - `client/crates/client-app-web/src/lib.rs`: owns `privacy_state: PrivacyViewModelState` on `WebAppController` (purged on logout/session switch), honors `route.settings_section` in `apply_legacy_url_query`, and handles `[data-settings-section-tab]` clicks in the delegated DOM listener.
  - `client/crates/client-app-web/src/workspace/mod.rs` (`web_settings_mounts_privacy_section_and_honors_deep_links`): proves Settings section tabs, `open_privacy_settings()`, `?tab=settings&section=privacy` / `?tab=privacy` / `?section=dsar` deep links, strict CSP, and fail-closed `member` vs `admin` rendering.

### Library Crate Wiring Summary
1. **`client-transport`**: privacy routes, path-traversal validation, DTOs (`PrivacyJobStatus::{Partial, Cancelled}`, async DSAR cancel/download, partial erasure retry, legal hold release, retention GC), and `ProductClient` methods.
2. **`client-ui-model`**: `SettingsSectionId::{General, Privacy}` alongside `SlotId::SettingsSections`.
3. **`client-core`**: `ProductWorkspaceState::{active_settings_section, privacy_admin, open_settings_section, open_privacy_settings, set_privacy_admin}`, URL query routing in `parse_legacy_url_query`, and fail-closed `purge()`.
4. **`client-view-model`**: `PrivacyViewModelState`, `ErasurePreviewInput`, `PrivacyActionIntent`, two-step erasure (`ack` + `"ERASE"` phrase + partial retry), role-aware admin gating (`PRIVACY_ADMIN_GATE_MESSAGE`), and `render_privacy_settings_section_html`.
5. **`client-render-egui`**: `render_settings_section_bar`, `SettingsPrivacyPanel::render`, `SettingsPrivacyDraft`, and `SettingsPrivacyEvents`.

## 3. Verified Command & Test Results

All commands run with `CARGO_INCREMENTAL=0 CARGO_TARGET_DIR=/tmp/cargo-target-campk CARGO_PROFILE_DEV_DEBUG=0` (followed by removing `/tmp/cargo-target-campk` so `/tmp` remains at 39% disk usage):

- **Workspace Formatting Check (`R16-REV-002`)**:
  `cargo fmt --manifest-path client/Cargo.toml --all -- --check`
  - **PASS** (exit code `0`)
- **Native Unit & Integration Tests (`client-transport`, `client-view-model`, `client-ui-model`, `client-core`, `client-render-egui`, `client-app-desktop`)**:
  `cargo test -q -p client-transport -p client-view-model -p client-ui-model -p client-core -p client-render-egui -p client-app-desktop --manifest-path client/Cargo.toml`
  - **PASS** (258 passed, 0 failed across all 6 crates, including `client-app-desktop` `privacy_settings_desktop_tests` 2 passed)
- **Web App Unit & Integration Tests (`client-app-web`)**:
  `cargo test -q -p client-app-web --manifest-path client/Cargo.toml`
  - **PASS** (90 passed, 0 failed, including `workspace::tests::web_settings_mounts_privacy_section_and_honors_deep_links`)
- **Native Clippy (`-D warnings`)**:
  `cargo clippy -p client-transport -p client-view-model -p client-ui-model -p client-core -p client-render-egui -p client-app-desktop --all-targets --manifest-path client/Cargo.toml -- -D warnings`
  - **PASS** (0 warnings, exit code `0`)
- **WASM Clippy (`-D warnings`)**:
  `cargo clippy --target wasm32-unknown-unknown -p client-app-web -p client-mobile-shell --manifest-path client/Cargo.toml -- -D warnings`
  - **PASS** (0 warnings, exit code `0`)
