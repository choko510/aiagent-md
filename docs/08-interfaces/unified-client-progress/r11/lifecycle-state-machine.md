# R11-02 — Lifecycle State Machine & Ordered Shutdown Contract

## 1. Explicit `RuntimeLifecycleState`
Exposed in `aiagent_device_ipc::protocol::RuntimeLifecycleState` and rendered verbatim in UI:
- `ui_only_confirmed` — No Agent running (verified pipe closed / process exited) and HKCU Run cleared.
- `starting` — Spawning sibling `aiagent-device.exe` and verifying child liveness.
- `connecting` — Connecting Named Pipe and executing IPC handshake.
- `unified` — Agent running in Unified mode under active UI session.
- `headless` — Agent running in Headless mode (resident / login-autostart).
- `disable_requested` — User requested transition to `UiOnly` or service shutdown.
- `draining` — Blocking new remote actions, cancelling in-flight ops, recording `UNKNOWN` in journal.
- `stopping` — Revoking live grants/permits/leases, stopping WSS & sidecars, clearing HKCU Run, persisting `UiOnly`.
- `stopped_confirmed` — Agent acknowledged shutdown and OS process/pipe exit confirmed.
- `unreachable` — IPC/Estop pipe timed out or could not verify shutdown (NEVER conflated with `stopped_confirmed`).
- `unknown` — Ambiguous state after crash/interruption requiring reconciliation or manual check.
- `failed` — Terminal startup or persistence failure with structured error detail.

## 2. Ordered 10-Step `UiOnly` Shutdown Sequence
1. Transition to `DisableRequested` → `Draining`; block new remote actions.
2. Cancel in-flight executions (`CancelToken` / `driver_ctx.trigger_disconnect()`).
3. Persist any interrupted/ambiguous operations as `UNKNOWN` in SQLite journal.
4. Invalidate active Cloud Grants, Start Permits, and controller leases.
5. Transition to `Stopping`; disconnect WSS gateway and stop supervisor tasks.
6. Stop sidecars, filesystem watchers, and child processes cleanly.
7. Remove `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\AiAgentDeviceService` (`autostart_on_login = false`).
8. Persist `LifecycleMode::UiOnly` & `StartupPreferences` to `service-state.json` (fail-closed on I/O or ACL error).
9. Send IPC `CommandAck::Accepted` + final snapshot, then signal `shutdown_flag` and Win32 `shutdown_event` so Main & Estop pipe listeners terminate cleanly.
10. Caller confirms pipe closure & child/daemon exit within bounded wait before entering `UiOnlyConfirmed`.

## 3. Critical Invariants
- Never conflate missing local worker handle or disconnected IPC with `StoppedConfirmed` / `UiOnlyConfirmed`.
- Never spawn `aiagent-device.exe` from `UiOnly` to execute Emergency Stop; probe direct Estop pipe only and report `NoRunningAgent` if absent.
- Window close (`eframe::App`): when `keep_in_tray_on_close && tray_enabled` on Windows, intercept close (`ViewportCommand::CancelClose` + hide to tray). Otherwise send `IpcCommand::UiClosing { ui_instance_id, keep_in_tray: false }`; in `Unified` with `!persist_in_background_on_ui_close`, daemon executes ordered shutdown via `LifecycleManager::on_ui_window_closed()`.
- Never call unbounded `JoinHandle::join()` on the egui UI thread.
