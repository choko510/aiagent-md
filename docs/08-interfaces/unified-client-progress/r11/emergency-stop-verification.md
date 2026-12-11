# R11-03 Dedicated Out-of-Band Emergency Stop Verification

- **Verified Code HEAD**: `d7c8fb7c93ad24ade8edbe2b8e6579a3428c8e8b`
- **Dedicated Pipe**: `\.\pipeiagent-device-estop-v1-<sid_hash>` (`MAX_ESTOP_PIPE_INSTANCES = 4`, `FILE_FLAG_OVERLAPPED`, `CancelIoEx`, 500ms bounded I/O, zero synchronous `FlushFileBuffers`).
- **Concurrency & Non-Blocking Dispatch**:
  - `aiagent-device.rs` accepts Estop connections on a dedicated thread and dispatches each accepted stream onto a short-lived worker thread (`aiagent-device-estop-conn`) so a slow client cannot stall concurrent Estop requests.
  - Enrolled WSS autostart is gated on `main_listener.is_some() && estop_listener.is_some()`.
  - `validate_estop_request` and `validate_estop_ack` enforce `protocol_version == IPC_PROTOCOL_VERSION`, `request_id` match, and verified peer/server PID.
- **UI Bypass**: `emergency_stop_blocking()` connects directly via `WindowsEstopPipeClient`, bypassing the main FIFO worker command queue; from `UiOnly`, Emergency Stop never spawns `aiagent-device.exe`.
- **Verification**: `estop_request_and_ack_validation_enforces_version_request_id_and_pid`, `r11_03_dedicated_estop_lock_free_preemption_under_contention`, `lock_free_emergency_stop_works_under_contended_mutex_and_offline`, and real Windows Named Pipe verification in CI `48729441126` — **PASS**.
