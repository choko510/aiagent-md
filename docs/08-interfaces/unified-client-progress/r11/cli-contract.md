# R11-01 — Device Agent CLI & Startup Readiness Contract

## 1. Single Source of Truth (`aiagent_device_ipc::cli`)
Both `aiagent-device.exe` (`device-service`) and `WindowsDeviceBridgeWorker` (`client-device-bridge`) import the exact same CLI contract from `aiagent_device_ipc::cli`:

- **Canonical launch arguments**:
  - `LifecycleMode::Unified` → `["--mode", "unified"]`
  - `LifecycleMode::Headless` → `["--mode", "headless"]`
  - `LifecycleMode::UiOnly` → never spawned (`canonical_launch_args` returns `Err(CliError::UiOnlyNotSpawnable)`).
- **Accepted compatibility aliases in `parse_agent_cli_args`**:
  - `--mode unified`, `--mode=unified`, `--unified` → `LifecycleMode::Unified`
  - `--mode headless`, `--mode=headless`, `--headless` → `LifecycleMode::Headless`
  - Zero arguments → `LifecycleMode::Headless` (default)
- **Strict rejection (fail-closed, ExitCode 2)**:
  - Unknown arguments, missing value after `--mode`, `--mode ui_only`/`ui-only`, or conflicting mode flags (`--unified --headless`) MUST fail immediately with `ExitCode::from(2)` and a clear usage message on `stderr`.
- **HKCU Run Autostart Value (`AiAgentDeviceService`)**:
  - Canonical command string: `"<abs_exe_path>" --mode headless` (identical across `LifecycleManager::format_autostart_command` and `install-user.ps1`).

## 2. Boot Ordering in `aiagent-device.exe`
1. Parse CLI args via `aiagent_device_ipc::cli::parse_agent_cli_args`.
2. Acquire `SingleInstanceGuard` (prevent duplicate daemons for the same user).
3. Hydrate `DeviceService` + persisted `StartupPreferences` (`service-state.json`).
4. Bind **both** Named Pipes (`\\.\pipe\aiagent-device-v1-<sid_hash>` and `\\.\pipe\aiagent-device-estop-v1-<sid_hash>`) **before** starting WSS autostart so local IPC & Emergency Stop are reachable prior to any remote execution.

## 3. Startup Readiness Verification (`WindowsDeviceBridgeWorker`)
Spawning `aiagent-device.exe` is NOT readiness. Readiness requires all 7 checks within a bounded timeout (default `10_000 ms`, bounded retries, zero infinite restart loops):
1. `Child` handle retained with piped bounded `stderr` capture; `child.try_wait()` checked on every tick (fail fast with `ProcessExited { exit_code, stderr_tail }`).
2. Same-user / same-OS-session verification on Named Pipe connect.
3. IPC server reachable and accepting frames.
4. `IPC_PROTOCOL_VERSION` match.
5. Authenticated `HandshakeHello`/`HandshakeAck` challenge digest verified.
6. `HandshakeAck.snapshot.lifecycle_mode` matches requested mode (or cleanly identifies an already-running independent `Headless` daemon).
7. Initial `DeviceStatusSnapshot` delivered to UI before transitioning to `Unified` / `Headless`.

Distinct errors surfaced to UI: `BinaryNotFound`, `SpawnFailed`, `ProcessExited`, `IpcConnectFailed`, `StartupTimeout`, `ProtocolMismatch`, `IdentityScopeMismatch`.
