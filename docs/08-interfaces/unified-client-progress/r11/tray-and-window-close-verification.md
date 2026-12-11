# R11-07 Windows System Tray & Window Close Interception Verification

- **Verified Code HEAD**: `d7c8fb7c93ad24ade8edbe2b8e6579a3428c8e8b`
- **Implementation (`client/crates/client-app-desktop/src/windows_tray.rs`, `state.rs`)**:
  - Raw Win32 `Shell_NotifyIconW` controller under `#[cfg(target_os = "windows")]` (zero `Cargo.toml`/`Cargo.lock` changes, zero non-Windows leakage).
  - `WindowsTrayController::start(repaint_ctx: egui::Context)` calls `repaint_ctx.request_repaint()` immediately after sending any `TrayMenuAction` so a hidden `eframe` window wakes reliably.
  - Applies Win32 KB135788 (`PostMessageW(hwnd, WM_NULL, 0, 0)` after `TrackPopupMenu`) and clears `TRAY_ACTION_TX` on `shutdown()`, thread exit, and startup failure.
  - `eframe::App` close interception enforces `CancelClose` (hide to tray when `background_resident` is enabled) vs `UiClosing` ordered daemon shutdown.
- **Verification**:
  - Windows clippy (`-D warnings`) & release build (`48729441126`, `48727757719`): **PASS**.
  - Live interactive Windows 11 desktop tray click / UAC / RDP / lock-screen UX: **NOT_RUN (`BLOCKED_EXTERNAL` — physical Windows 11 desktop host required)**.
