# R11-08 Real-Binary Windows Product E2E Verification

- **CI Workflow**: `AI-06 Device Windows Rust and Tauri`
- **Run ID / URL**: `48729441126` (`https://github.com/choko510/aiagent-md/actions/runs/48729441126`)
- **Job ID**: `149794891479` (`windows-build`, duration `7m30s`, **PASS**)
- **Verified Commit**: `d7c8fb7c93ad24ade8edbe2b8e6579a3428c8e8b`
- **Real-Binary Steps Executed & Passed on `windows-latest`**:
  1. Unified portable package build (`aiagent.exe` `12,975,104` B + `aiagent-device.exe` `9,954,304` B + `aiagent-windows-x86_64.zip` `9,874,804` B + `manifest.json` + `sbom.cdx.json` + `SHA256SUMS.txt`).
  2. `install-user.ps1` checksum verification, per-user installation, Start Menu shortcut, and `HKCU\...\Run\AiAgentDeviceService = "...\aiagent-device.exe" --mode headless`.
  3. CLI contract negative checks: `--bogus-flag` and `--mode ui_only` rejected non-zero with usage errors.
  4. Live `aiagent-device.exe` spawns for `--mode unified`, `--mode headless`, and `--headless` verifying real user/session-scoped Main + Emergency Stop Named Pipes bind and clean teardown.
  5. In-place upgrade via `install-user.ps1` preserving `data\`.
  6. `uninstall-user.ps1` (non-purge) removing HKCU Run, Start Menu, and `bin\` while preserving `data\`.
  7. `uninstall-user.ps1 -PurgeData` invoked from inside `$InstallDir` (including 8.3 short-path alias `RUNNER~1` and Win32 `[System.Environment]::CurrentDirectory` release) completely removing `$InstallDir`.
- **Companion Windows E2E**: `windows-device-e2e` (job `149794891203`, `3m59s`, **PASS**) verified real Windows DPAPI Rust client <-> Python Device Gateway E2E.
