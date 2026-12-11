# R11 Implementation Plan & File Ownership Matrix

## 1. Execution Waves (Max 3 Parallel Subagents, Disjoint File Ownership)

- **Wave 1A (Parallel: Builder A + Builder C)**
  - **Builder A** (`client/windows/{device-ipc,device-service,device-core,device-drivers,device-exec,device-transport}`):
    - R11-01: Single-source CLI module in `device-ipc::cli` (`--mode unified|headless` + `--unified`/`--headless` aliases, reject unknown/ui-only), bind Main + Estop Named Pipes before WSS autostart, hydrate `StartupPreferences`.
    - R11-02: Explicit `RuntimeLifecycleState`, `IpcCommand::UiClosing` & `ShutdownService`, ordered 10-step `UiOnly` shutdown signalling `shutdown_flag` + Win32 `shutdown_event`, wire `on_ui_window_closed()`.
    - R11-03: Dedicated Emergency Stop Named Pipe `\\.\pipe\aiagent-device-estop-v1-<sid_hash>` with lock-free critical path; `FILE_FLAG_OVERLAPPED` + `CancelIoEx` + shared `shutdown_event` + timeouts on Main & Estop pipes.
    - R11-04: Typed `IpcIdentityBinding`, kernel token SID (no `USERNAME`), verify scope on handshake, remove `"default"` / fake origin / `"未接続"` sentinels, fix `StartPairing` structured bootstrap + `verification_code` in `CommandAck::PairingStarted`.
    - R11-05/06/07: Add `desktop_input` to `DevicePermissions`; persist full `LocalPolicyConfig`, `NativeExecConfig`, `StartupPreferences`, `ca_pin_sha256`, `auto_reconnect` in `service-state.json`; propagate `max_concurrency`/`default_timeout_ms`/`max_output_bytes`/`cache_max_entries`/`watch_filesystem` to `device-exec` & `gateway_dispatch.rs`; unify `%LOCALAPPDATA%\aiagent\data` with fallback migration; remove silent `let _ =` on ACL/persistence.
  - **Builder C** (`backend/migrations/`, `backend/packages/core/`, `backend/tests/`, `client/windows/packaging/`, `.github/workflows/`):
    - R11-05: Add `0067_device_consents_workspace_read_native.{up,down}.sql`, bump `APP_SCHEMA_VERSION = 67`, update `test_combined_pg.py:64` & `test_combined_surface.py:40`, add real PG `workspace_read_native` consent + schema-vs-code parity + Python Gateway -> Rust Agent Native Exec E2E tests.
    - R11-01/06 Packaging: Update `install-user.ps1` (`--mode headless`, graceful IPC stop before force-kill fallback), `package-unified-windows.ps1` (`--target $Target`), `uninstall-user.ps1`.
    - R11-08 CI: Add real-binary Windows E2E step in `.github/workflows/ai06-device-windows.yml` (extract ZIP, install, spawn `aiagent-device.exe --mode unified|headless`, real Named Pipe handshake/snapshot/estop/UiOnly shutdown, upgrade preserving data, uninstall & purge) + structured size JSON upload in `rust-mobile-client-ci.yml`.
- **Wave 1B (Builder B — immediately after Builder A updates `device-ipc`)**
  - **Builder B** (`client/windows/client-device-bridge/`, `client/crates/client-app-desktop/`):
    - R11-01: Use `aiagent_device_ipc::cli::canonical_launch_args`, retain `Child` handle with bounded stderr capture, `Child::try_wait()` + pipe + handshake + lifecycle-mode + initial-snapshot readiness verification, distinct structured error variants, bounded retries.
    - R11-02: Wire explicit `RuntimeLifecycleState`, send `ConfigureLifecycle(UiOnly, autostart=false)` + confirm shutdown before `UiOnlyConfirmed`, never spawn agent from `UiOnly` for Emergency Stop, bounded `shutdown()` without UI-thread `join()`.
    - R11-03: Route `emergency_stop_blocking()` directly over dedicated Emergency Stop Named Pipe bypassing FIFO worker queue.
    - R11-04: Pass `payload.user_id` (not `auth_label`), verified `https://` <-> `wss://` origin mapping, fail-closed when unauthenticated, tear down worker & clear cached state on `purge_on_logout()`, dispatch `SwitchAccountScope` on account change, fix `StartPairing` & display `verification_code`.
    - R11-06/07: Win32 `Shell_NotifyIconW` tray (`#[cfg(target_os = "windows")]`), `eframe::App` close interception (`CancelClose` / `UiClosing`), wire all `LocalPolicyConfig` / `NativeExecConfig` / `StartupPreferences` / legacy telemetry fields & button guards.
- **Wave 2 (Orchestrator Verification, CI, iOS `workflow_dispatch`, Performance & 60-Min Soak)**
  - Local `cargo fmt --check`, `cargo clippy --workspace --all-targets --locked -- -D warnings`, `cargo test --workspace --locked`, Windows cross-clippy, `verify-platform-isolation.py` (8/8), `validate_spec_migration.py`, real PG backend tests.
  - Push to PR `#173`, trigger iOS `workflow_dispatch`, verify all CI jobs green (including new Windows real-binary E2E).
  - Run controlled 60-minute Soak Test (`soak-60m.json`) and Base vs R11 size/performance comparisons.
- **Wave 3 (R11-09 3-Party Independent Audit, Remediation, Final Evidence & Handover)**
  - Round 1 Independent Audit (Reviewers A, B, C read-only) -> remediate any P0/P1/P2 -> Final Re-Audit (`0 P0 / 0 P1 / 0 P2`, all 3 `APPROVED`).
  - Materialize all 27 files in `docs/08-interfaces/unified-client-progress/r11/`, update R8/R9/R10/campaign tracker preserving history, sync PR `#173` body, verify final CI green, deliver 25-point Japanese report.
