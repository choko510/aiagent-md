# R11-09 Independent 3-Party Audit — Round 1

- **Reviewed Commit**: `bd07487d0cca293915596fc0576e5cd1bd1df03a`
- **Protocol**: 3 independent read-only reviewers (distinct from Builders A/B/C), zero file edits permitted.
- **Results**:
  - **Reviewer A (Device Core / IPC / Service / Security)**: **`CHANGES_REQUESTED`** (`P0: 1, P1: 3, P2: 3, P3: 0`)
    - P0: `aiagent-device.rs:187` Estop `accept_and_handle` closure arity mismatch (plus Windows CI P0 `E0603` on `pub(crate) fn current_user_sid()` in `device-core/src/security.rs:95`).
    - P1: synchronous `FlushFileBuffers` in overlapped pipe writer + single-threaded Estop accept dispatch; WSS autostart not gated on both pipes binding; `execute_ordered_shutdown` missing lease preemption / `disconnect_local()?` / fail-closed `persist_control()`.
    - P2: Estop `protocol_version` / `request_id` validation; `persist_control()` error propagation in pairing & WSS observer callbacks; `ConfigureNativeExec` fallback missing `workspace_id`.
  - **Reviewer B (Desktop UI / Bridge / Tray / Identity)**: **`CHANGES_REQUESTED`** (`P0: 0, P1: 3, P2: 4, P3: 1`)
    - P1: `WindowsTrayController` missing `egui::Context::request_repaint()`; `confirm_daemon_shutdown` treating any error as `pipe_gone = true`; `"default"` sentinel fallback in `device_panel.rs`.
    - P2: `ConfigureLifecycle(UiOnly)` without pipe probe when `windows_worker == None`; missing `snapshot.lifecycle_mode` verification; missing `allow_browser_relay` (9/9) and `allowlisted_profiles_csv` (13/13) UI wiring; Win32 KB135788 `WM_NULL` + `TRAY_ACTION_TX` cleanup.
    - P3: premature `"Lifecycle updated"` text during `DisableRequested`.
  - **Reviewer C (Backend / PG15 Migrations / Packaging / CI)**: **`APPROVED`** (`P0: 0, P1: 0, P2: 0, P3: 2`)
    - P3: purge legacy `%LOCALAPPDATA%\aiagent-device-mock` under `-PurgeData`; scope `AIAGENT_DEVICE_JOURNAL_PATH` inside `try`/`finally` in `ai06-device-windows.yml`.
