# Baseline Ledger — AI Customization Platform 2.0

## 1. Repository & Branch Baseline (Anchored at Campaign Start: 2026-12-10)

| Item | Value |
| --- | --- |
| Repository | `https://github.com/choko510/aiagent-md` |
| Campaign Integration Branch | `integration/customization-platform-v2` (new, created from `#168`) |
| Stacked Draft PR Base | `integration/rust-mobile-r5-final` (PR `#168`) |
| `origin/main` HEAD | `9bf0036d8b773752c3c511004e8341acfdc53393` (Schema **62**) |
| Parent PR `#168` (`integration/rust-mobile-r5-final`) | `OPEN / Draft`, HEAD `1bf7e4a6d750230467c01ba49348218b3cf7d34b` (Schema **65**, migrations `0063`–`0065`) |
| Parallel PR `#169` (`integration/docker-first-selfhosting`) | `OPEN / Draft`, HEAD `2cf93109a749af98617a3e654f336300b7f21670` (Schema **62**, 83 files changed vs `main`) |
| Parallel PR `#170` (`integration/device-native-exec-fastsh`) | `OPEN / Draft`, HEAD `c750c8637360655944b36451fccd3c64c8000ab1` (Schema **62**) |
| Reserved New Migration Numbers | `0066`+ (existing `0001`–`0065` are strictly immutable) |

## 2. Existing Implementation Inventory (`#168` HEAD `1bf7e4a6`)

### 2.1 Rust Client Workspace (`client-ui-rs/`)
12 crates in workspace (`rustc 1.100.1`, Rust 2024 edition):
- `client-ui-model`: Canonical UI IR v1 types (19 components, 5 action types), validator, JSON scanner, bounded queue, SHA-256.
- `client-theme`: Tier 0 theme tokens, built-ins, `safe_start.rs`, content-addressed `snapshot.rs`, `storage.rs`.
- `client-core`: Pure state/reducer, chat, activity, browser observe, navigation, idempotency, session, SSE, `studio.rs`, `product_workspace.rs`.
- `client-view-model`: Shell, surface, markdown, tokens, `trusted_shell.rs` (Protected Shell invariants).
- `client-transport`: `reqwest` + `rustls` fail-closed TLS, `SecretStore`, routes, DTOs, SSE client, Observe WS.
- `client-runtime`: Executor, mapping, artifact, observe, scope, `studio.rs`, `sync.rs`.
- `client-render-egui`: `egui` catalog, binding, `theme_bridge.rs`, `trusted_shell.rs`.
- `client-mobile-shell`: Shared mobile HTML/DOM patch, navigation, lifecycle, parity.
- `client-app-desktop`: Windows/Linux `eframe 0.38.0` desktop app (`shell.rs`, `studio_panel.rs`, `product_bridge.rs`, `chat_view.rs`, `bench.rs`).
- `client-app-web`: Rust/WASM (`wasm32-unknown-unknown`) web app (`lib.rs`, `dom_patch.rs`, `cui_t18_guard.rs`, `browser_executor.rs`, `workspace/`).
- `client-app-android`: JNI cdylib + Kotlin WebViewAssetLoader (`bridge_contract.rs`, `jni_bridge.rs`, `render.rs`, `worker.rs`).
- `client-app-ios`: C-FFI staticlib + Swift WKURLSchemeHandler (`ffi.rs`, `dom_patch.rs`, `session.rs`, `shell_html.rs`, `worker.rs`).

### 2.2 Backend (`backend/`)
- `backend/migrations/0064_ui_customization_releases.up.sql`: `ui_customization_drafts`, `ui_customization_releases`, `ui_customization_installs` (single-slot PK `(tenant_id, owner_user_id, workspace_id, package_kind)` — must be extended via `0066` for multi-extension concurrent activation), `ui_customization_revocations` — all with FORCED RLS.
- `backend/packages/api/src/aiagent_api/ui_customization_routes.py`: Studio endpoints (`/state`, `/releases`, `/generate`, `/space-proposal`, `/releases/{id}/approve|install|activate|disable|quarantine|revoke|export`, `/rollback`).
- `backend/packages/api/src/aiagent_api/marketplace_routes.py`: MCP/Skill catalog & install lifecycle.
- `backend/packages/api/src/aiagent_api/ui_spaces_routes.py`: Spaces V8 chat/threads/runs/approvals/artifacts.

## 3. Baseline Test & Environment Verification

- **Host environment**: Debian 12 x86_64, `rustc 1.100.1`, `cargo 1.100.1`, `python 3.11.2`, `uv`, `PostgreSQL 15.20`, `Chromium 156`, `cargo-ndk`, installed Rust targets: `x86_64-unknown-linux-gnu`, `wasm32-unknown-unknown`, `x86_64-pc-windows-msvc`, `aarch64-linux-android`, `armv7-linux-androideabi`, `x86_64-linux-android`, `i686-linux-android`, `aarch64-apple-ios`.
- **External / Unavailable in sandbox**: `docker` daemon (not installed in sandbox), macOS/Xcode iOS Simulator & physical devices, physical Windows GUI, physical Android device, App Store / Play Store signing & review.
- **Baseline Rust Tests**: `CARGO_TARGET_DIR=/tmp/cargo-target CARGO_PROFILE_DEV_DEBUG=0 CARGO_INCREMENTAL=0 cargo test --workspace --locked` -> **PASS** (0 failed).
- **Baseline Python UI Tests**: `uv run pytest tests/test_ui_ir_v1.py tests/test_ui_customization_api.py -q` -> **20 passed in 11.04s**.

## 4. Inherited R11/HF Security Fixes & Coverage Ledger

From `docs/08-interfaces/rust-mobile-progress/r11-final.md` (inherited from `#168`):
1. **CUI-T18 Isolation**: Static trusted app WASM allowed; runtime-generated guest WASM, arbitrary JS/CSS/HTML injection, `eval`, and JIT strictly forbidden. Never relax.
2. **Idempotency Lock & Unresolved Snapshot Fence**: Pure logical operation IDs separated from `session_epoch`/`request_generation`; `clear_unresolved_storage()` on logout/401.
3. **Immutable Confirmation Intent & Post-`.await` Epoch Fence**: All approvals/mutations bind to `payload_sha256` + `(session_epoch, request_generation)`.
4. **Cursor-less Run Zombie Prevention**: `has_evicted_finalized_runs` guard in `client-core/src/chat.rs`.
5. **Legacy Regression Ledger (`r11-hf06-legacy-regression-ledger.md`)**: `MISSING_COVERAGE = 0` across all 20 legacy cases (12 Rust E2E, 5 Backend, 2 Rust Unit, 1 retired React-internal-only). Must remain `0` after all Platform 2.0 changes.
6. **Zero-React Policy**: `audit/cross-contract/check_no_react_product.py` must continue to PASS.
7. **PR `#169` Isolation**: `#169` touches 83 files (primarily `backend/packages/core`, `gateways`, `sandbox`, `deploy`, `app.py`). We will keep `#169` independent and run an isolated worktree integration check in Phase 9.
