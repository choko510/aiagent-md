# R11-01 Launch Contract & Readiness Verification

- **Verified Code HEAD**: `d7c8fb7c93ad24ade8edbe2b8e6579a3428c8e8b`
- **Single Source of Truth**: `client/windows/device-ipc/src/cli.rs` (`canonical_launch_args`, `parse_cli_args`, `autostart_command_line`).
- **Contract**:
  - Canonical form: `aiagent-device.exe --mode unified` and `aiagent-device.exe --mode headless`.
  - Backward-compatible aliases: `--unified`, `--headless`.
  - Fail-closed rejection: unknown flags (`--bogus-flag`), conflicting modes, and `--mode ui_only` exit non-zero with explicit usage error.
- **Readiness Loop (`client/windows/client-device-bridge/src/windows_worker.rs`)**:
  - Retains `Child` handle with bounded stderr capture.
  - Verifies process liveness (`Child::try_wait()`), Named Pipe bind, IPC handshake (`protocol_version`, `peer_pid`, interactive session, owner SID), `is_lifecycle_mode_compatible(expected, snapshot.lifecycle_mode)` (`StartupErrorKind::LifecycleMismatch`), and initial snapshot hydration before reporting ready.
- **Verification**:
  - Unit & contract tests: `aiagent-device-ipc::cli::tests`, `r11_01_cli_contract_and_autostart_command_format`, `lifecycle_mode_compatibility_allows_headless_attach_and_rejects_mismatches` — **PASS**.
  - Real Windows Binary CI (`AI-06 Device Windows`, run `48729441126`, job `149794891479`): verified `--bogus-flag` rejection, `--mode ui_only` rejection, and live Named Pipe binding for `--mode unified`, `--mode headless`, and `--headless` — **PASS**.
