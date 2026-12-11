# R11-00 — Legacy Tauri Parity Delta (`64cc9948` vs `d4beac2e`)

- **Legacy Baseline**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb` (`device-client/src-tauri/src/lib.rs`, `device-client/app/ui/{index.html,app.js}`, `device-client/crates/device-exec/src/config.rs`)
- **Current HEAD**: `d4beac2e74a70a7084413a3bb20fd822f05ed14a`

## 1. Legacy 18 Tauri Commands Delta

| Legacy Command | Unified Client Mapping | Gap Found in R11-00 | R11 Target |
|---|---|---|---|
| `init_ui_session` | `IpcCommand` handshake | Blocked by `--mode` CLI mismatch (R11-F01) and `auth_label` scope bug (R11-F08) | Fixed in R11-01 / R11-04 |
| `snapshot` | `IpcCommand::GetSnapshot` | Hardcodes `control_persisted: true`; omits `cloud_authorized`, `real_device_io_enabled`, `capability_revision`, `grant_expires_at_ms`, `target_windows` (R11-F21) | Fixed in R11-06 |
| `pause_local` / `resume_local` | `IpcCommand::{Pause,Resume}` | Button enablement guards diverge from `app.js:103-110` (R11-F24) | Fixed in R11-06 |
| `stop_local` | `IpcCommand::EmergencyStop` | Starved by FIFO worker queue + sync pipe + `lease_manager.lock()` (R11-F05/06/07) | Fixed in R11-03 |
| `revoke_local` / `unpair_local` | `IpcCommand::{Revoke,Unpair}` | Audit persistence errors swallowed via `let _ =` (R11-F15) | Fixed in R11-06 |
| `confirm_unknown_intent` | `IpcCommand::ReconcileUnknown` | Optimistic UI mutation before IPC ACK; quarantine pause error swallowed (R11-F15/F24) | Fixed in R11-06 |
| `configure_connection` | `IpcCommand::ConfigureConnection` | `auto_reconnect` unread; `ca_pin_sha256` unpersisted (R11-F20) | Fixed in R11-06 |
| `configure_local_policy` | `IpcCommand::ConfigureLocalPolicy` | Drops `allow_screen_capture_opt_in`, `allow_desktop_input_opt_in`, `allowed_workspace_roots`; unpersisted (R11-F17) | Fixed in R11-07 |
| `configure_native_exec` | `IpcCommand::ConfigureNativeExec` | Drops `workspace_id`, `workspace_root`, `cache_enabled`, `cache_max_bytes`, `cache_max_entries`, `watch_filesystem`, `timeout_secs`, `max_concurrent_jobs`, `max_output_bytes`; unpersisted (R11-F17/F18) | Fixed in R11-07 |
| `start_device_pairing` / `complete_device_pairing` | `IpcCommand::{StartPairing,CompletePairing}` | Wire mismatch (`PAIRING_BOOTSTRAP_REQUIRED`) + missing `verification_code` in `CommandAck::PairingStarted` (R11-F19) | Fixed in R11-04 |
| `connect_gateway` / `disconnect_local` | `IpcCommand::{ConnectGateway,DisconnectGateway}` | WSS autostart runs before IPC bind; `UiOnly` disconnect leaves daemon alive (R11-F02/F03) | Fixed in R11-01 / R11-02 |
| `recover_legacy_stop` / `pair_cloud` / `perform_local_action` | Intentionally retired (legacy mock-only) | Documented retired by design | Retained |

## 2. Window Close & Tray Parity

- Legacy Tauri hooked window-close events directly to `shutdown_wss_runtime()`.
- Unified egui split-process architecture lacked `eframe::App` close interception (`CancelClose` / `UiClosing`), Windows system tray (`Shell_NotifyIconW`), and `persist_in_background_on_ui_close` propagation (R11-F04, R11-F14). All restored in R11-02 & R11-06 behind `#[cfg(target_os = "windows")]` with zero non-Windows dependency leakage.
