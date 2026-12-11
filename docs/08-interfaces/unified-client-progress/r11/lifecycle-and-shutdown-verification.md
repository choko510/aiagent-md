# R11-02 Lifecycle State Machine & Ordered Shutdown Verification

- **Verified Code HEAD**: `d7c8fb7c93ad24ade8edbe2b8e6579a3428c8e8b`
- **Explicit States**: `RuntimeLifecycleState` (`UiOnlyConfirmed`, `Starting`, `Ready`, `DisableRequested`, `Stopped`, `Unreachable`, `Error`).
- **Ordered Shutdown (`client/windows/device-service/src/ipc_server.rs::execute_ordered_shutdown`)**:
  1. Preempt active controller leases (`lease_manager.preempt_all()`).
  2. Transition to `Draining` and invoke `service.disconnect_local()?` (cancels `driver_ctx`, tears down watchers/caches, clears grants/permits, persists control fail-closed).
  3. Stop WSS runtime (`service.shutdown_wss_runtime()`).
  4. Record `ORDERED_SHUTDOWN` audit entry and propagate `persist_control()` fail-closed.
  5. Signal `shutdown_flag` + Win32 `WindowsShutdownEvent` so overlapped Named Pipe `accept()`/`read()`/`write()` wake immediately via `CancelIoEx`.
- **UI-Side Confirmation (`client/windows/client-device-bridge/src/windows_worker.rs`)**:
  - `confirm_daemon_shutdown` treats ONLY Win32 `ERROR_FILE_NOT_FOUND` (2) as `pipe_gone = true` (fail-closed on `ERROR_PIPE_BUSY`/`ERROR_ACCESS_DENIED`).
  - `probe_and_request_ui_only_shutdown` probes the Named Pipe without spawning `aiagent-device.exe` when `windows_worker` is `None`.
  - `DisableRequested` displays pending confirmation status instead of premature `"Lifecycle updated"`.
  - Bounded `shutdown()` avoids blocking the egui UI thread.
- **Verification**: `r11_02_ordered_ui_only_and_ui_closing_shutdown`, `r11_ui_only_disallows_autostart_and_tracks_disable_requested_when_connected`, and Windows CI `48729441126` — **PASS**.
