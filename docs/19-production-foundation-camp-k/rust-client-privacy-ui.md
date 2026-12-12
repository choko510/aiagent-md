# Rust Client Privacy Lifecycle UI Reachability & Clippy Root-Cause Fix (`CAMP-K` / `R16-08`, `R16-10`)

- **Branch**: `integration/privacy-lifecycle-k2`
- **Scope**: Strictly additive unified Rust client changes across `client-transport`, `client-ui-model`, `client-core`, `client-view-model`, and `client-render-egui` (zero React, zero legacy Tauri revival, zero modifications to out-of-scope app crates).

## 1. R16-10 — Rust/WASM Clippy Root-Cause Fix (`clippy::too_many_arguments`)

- **Root Cause**: `PrivacyViewModelState::apply_erasure_preview` in `client/crates/client-view-model/src/privacy.rs` previously accepted 8 positional arguments (`&mut self` + 7 parameters), failing `cargo clippy -- -D warnings` on both native and `wasm32-unknown-unknown` targets.
- **Fix (no `#[allow(...)]` suppression)**:
  - Introduced structured `ErasurePreviewInput` in `client/crates/client-view-model/src/privacy.rs` (exported from `client_view_model`) with a manual `fmt::Debug` implementation that redacts `confirm_token` as `"<REDACTED>"`.
  - Refactored `PrivacyViewModelState::apply_erasure_preview(&mut self, input: ErasurePreviewInput)` to take 2 arguments and updated all callers and tests in `client/crates/client-view-model/tests/privacy_viewmodel_tests.rs` and `client/crates/client-render-egui/tests/privacy_settings_render_tests.rs`.

## 2. R16-08 — Unified Settings Screen Privacy UI Reachability & Crate Wiring

### Settings UI Reachability Paths
- **In-App Settings Navigation**: `WorkspaceTab::Settings` -> Settings section switcher (`render_settings_section_bar` in `client-render-egui`) -> `SettingsSectionId::Privacy` (`"Privacy & Data Lifecycle"`), wired into `ProductWorkspaceState::active_settings_section` (`open_settings_section(SettingsSectionId::Privacy)` / `open_privacy_settings()`).
- **Direct URL / Deep-Link Routes** (`client_core::parse_legacy_url_query`):
  - `?tab=settings&section=privacy` -> `WorkspaceTab::Settings` + `SettingsSectionId::Privacy`
  - `?tab=privacy` -> `WorkspaceTab::Settings` + `SettingsSectionId::Privacy`
  - `?section=dsar` / `?section=erasure` / `?section=retention` -> `WorkspaceTab::Settings` + `SettingsSectionId::Privacy`
- **Cross-Platform Rendering**:
  - **Desktop / egui**: `client_render_egui::{render_settings_section_bar, SettingsPrivacyPanel, SettingsPrivacyDraft, SettingsPrivacyEvents}` renders directly inside the existing `egui` + `ProtectedShellInvariants` Settings layout.
  - **Web WASM & Mobile WebView**: `client_view_model::render_privacy_settings_section_html(&PrivacyControlViewModel)` renders a strict-CSP (zero inline `style=`, zero `<script>`), XSS-escaped HTML fragment for `#v8-settings-privacy` (`data-settings-section="privacy"`).

### Crate-by-Crate Wiring
1. **`client-transport`**:
   - `src/routes.rs`: added `ROUTE_PRIVACY_RETENTION_GC_RUN`, `route_privacy_dsar_cancel`, `route_privacy_dsar_download`, and `route_privacy_erasure_retry` (all path-traversal validated).
   - `src/privacy.rs`: added `PrivacyJobStatus::{Partial, Cancelled}`, `PrivacyJobDetailResponse`, `DsarCancelResponse`, `DsarDownloadResponse`, `ReleaseLegalHoldResponse`, `RunRetentionGcRequest`, `RunRetentionGcResponse`, `progress_pct`/`cancelable` on `DsarExportResponse`, `active_legal_holds` on `ErasurePreviewResponse`, `retryable`/`failed_stores`/`blocked_by_legal_hold` on `ErasureConfirmResponse`, and `#[serde(alias = "inventory")]` on `PrivacyInventoryResponse::categories`.
   - `src/product_http.rs`: added `get_privacy_job`, `cancel_dsar_export`, `download_dsar_export`, `retry_privacy_erasure`, `release_privacy_legal_hold`, and `run_privacy_retention_gc` on `ProductClient`.
2. **`client-ui-model`**:
   - `src/v2.rs` & `src/lib.rs`: added `SettingsSectionId::{General, Privacy}`, `SETTINGS_SECTION_GENERAL`, and `SETTINGS_SECTION_PRIVACY` alongside `SlotId::SettingsSections`.
3. **`client-core`**:
   - `src/product_workspace.rs` & `src/lib.rs`: added `active_settings_section: SettingsSectionId` and fail-closed `privacy_admin: bool` on `ProductWorkspaceState`, `open_settings_section`/`open_privacy_settings`/`set_privacy_admin` helpers, URL query routing in `parse_legacy_url_query`, and fail-closed reset in `ProductWorkspaceState::purge()`.
4. **`client-view-model`**:
   - `src/privacy.rs` & `src/lib.rs`:
     - **DSAR Export**: `DsarExportViewState::{Idle, Submitting, InProgress, Ready, Cancelled, Failed}`, `apply_dsar_export_progress`, `cancel_dsar_export`, `apply_dsar_export_cancelled`, `request_dsar_download`, and projected `can_cancel_dsar` / `can_download_dsar`.
     - **Two-Step Erasure**: requires preview (`ErasurePreviewInput`) -> explicit irreversibility checkbox (`set_erasure_irreversible_acknowledged(true)`) + explicit confirmation phrase (`set_erasure_confirmation_text("ERASE")` or preview token) before `can_confirm_erasure` becomes `true`; supports `ErasureWorkflowState::PartialFailure` with `apply_erasure_partial` and `retry_erasure` (`can_retry_erasure`), plus `Completed` receipt display.
     - **Retention Policies & Role-Aware Admin Controls**: fail-closed `is_privacy_admin: bool` (default `false`); gates `request_retention_policy_update`, `request_place_legal_hold`, `request_release_legal_hold`, and `request_retention_gc` with `PrivacyWorkflowError::AdminRoleRequired` for non-admin `member` users and surfaces `PRIVACY_ADMIN_GATE_MESSAGE`.
5. **`client-render-egui`**:
   - `src/privacy_settings.rs` & `src/lib.rs`: `render_settings_section_bar` and `SettingsPrivacyPanel::render` exposing DSAR export/progress/cancel/download, two-step erasure preview/hold-block/ack+phrase-gate/confirm/partial-retry/receipt, retention policies (read-only for members, editable for admins), and role-aware Admin Controls (Legal Hold list/place/release + Retention GC trigger hidden/gated with explanation for non-admin `member` users).

## 3. Verified Command & Test Results

All commands run with `CARGO_TARGET_DIR=/tmp/cargo-target-campk CARGO_PROFILE_DEV_DEBUG=0`:

- **Native Unit & Integration Tests**:
  `cargo test -q -p client-transport -p client-view-model -p client-ui-model -p client-core -p client-render-egui --manifest-path client/Cargo.toml`
  - **PASS** (201 passed, 0 failed across all 5 crates, including):
    - `client-transport`: `privacy_transport_tests` (5 passed: routes/traversal, DTO roundtrips, secret redaction, HTTP lifecycle, R16 async DSAR cancel/download + partial erasure retry + legal hold release + retention GC)
    - `client-view-model`: `privacy_viewmodel_tests` (3 passed: two-step erasure ack + `ERASE` phrase + partial retry, legal hold block, async DSAR cancel/download + role-aware admin gating + strict-CSP HTML)
    - `client-core`: `privacy_settings_tests` (1 passed: `SettingsSectionId::Privacy` navigation, `?tab=settings&section=privacy` / `?tab=privacy` / `?section=dsar` routing, fail-closed `purge()`)
    - `client-render-egui`: `privacy_settings_render_tests` (2 passed: headless egui role gating for `member` vs `admin`, two-step erasure confirm button enablement gate & partial retry rendering)
- **Native Clippy (`-D warnings`)**:
  `cargo clippy -p client-transport -p client-view-model -p client-ui-model -p client-core -p client-render-egui --all-targets --manifest-path client/Cargo.toml -- -D warnings`
  - **PASS** (0 warnings, exit code 0)
- **WASM Clippy (`-D warnings`)**:
  `cargo clippy --target wasm32-unknown-unknown -p client-app-web -p client-mobile-shell --manifest-path client/Cargo.toml -- -D warnings`
  - **PASS** (0 warnings, exit code 0)
- **Desktop Compatibility Check**:
  `cargo check -p client-app-desktop --manifest-path client/Cargo.toml`
  - **PASS** (0 errors, exit code 0)
