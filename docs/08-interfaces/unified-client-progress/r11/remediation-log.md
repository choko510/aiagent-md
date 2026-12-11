# R11 Remediation & CI Hardening Commit Log

| Commit SHA | Scope | Summary |
|---|---|---|
| `bd07487d0cca293915596fc0576e5cd1bd1df03a` | Wave 1A + 1B | Core R11-01 through R11-08 implementation across Device Service/IPC/Core, Desktop UI/Bridge/Tray, PG migration `0067`, packaging, and CI E2E. |
| `62c64ed130cdd518fe6eadda2d4089cd3cf9033c` | Round 1 Audit Remediation | Resolved all 18 Round 1 findings (Reviewer A: 8, Reviewer B: 8, Reviewer C: 2) including `pub fn current_user_sid()`, Estop worker threads & validation, `execute_ordered_shutdown`, tray `request_repaint()` + KB135788, `confirm_daemon_shutdown` fail-closed, `UiOnly` pipe probe, `LifecycleMismatch`, `"default"` removal, 9/9 + 13/13 UI fields. |
| `cbd825e1ab8b6f4ec2f9120bcb2c325fd0934cdd` | Windows CI Compile Fix | Passed `WindowsShutdownEvent` by value (`.clone()`) to `NamedPipeServer` / `WindowsEstopPipeListener` in `aiagent-device.rs`. |
| `ca2822265a85767b24fcab812dc084ed43cc1976` | Windows Clippy + iOS Build Fix | Converted `windows_tray.rs` drain loop to `while let`, removed duplicate `client-app-ios/include` from `project.pbxproj`, pinned `ARCHS=arm64` in `build-ios-xcframework.sh`, and added `ios/Frameworks/ClientAppIosFFI.xcframework` to iOS size emitter. |
| `a8cc8617ae5ac3924979f39b30ee309ee383bd78` | Windows Test + iOS Xcode Fix | Drained prior Windows worker events in `device_panel_tests.rs` and registered `AttachmentStagingStore.swift` in `project.pbxproj` (iOS XCFramework + Simulator build turned GREEN). |
| `e6b1c1afc4705c025df7454f81bc1bc43efd835b` | Windows Test Determinism | Drained prior Windows worker events before remaining two isolated drain assertions in `device_panel_tests.rs` (all Windows unit/integration tests + `Rust-first / Mobile Client CI` 8/8 jobs turned GREEN). |
| `d7c8fb7c93ad24ade8edbe2b8e6579a3428c8e8b` | Real-Binary Windows E2E Fix | Released both PowerShell location and Win32 `[System.Environment]::CurrentDirectory` (handling 8.3 short-path aliases like `RUNNER~1`) before `-PurgeData` removal in `uninstall-user.ps1` (`AI-06 Device Windows` 3/3 jobs including Real-Binary Windows Product E2E turned GREEN). |
