# R11-03 — Dedicated Emergency Stop Channel & Overlapped IPC Cancellation Contract

## 1. Dedicated Emergency Stop Named Pipe
- **Pipe Name**: `\\.\pipe\aiagent-device-estop-v1-<sid_hash>` (derived by `aiagent_device_ipc::windows_pipe::estop_pipe_name_for_sid`).
- **Isolation**: Completely separate from the Main IPC pipe (`\\.\pipe\aiagent-device-v1-<sid_hash>`, `MAX_PIPE_INSTANCES = 8`), with its own dedicated instance pool (`MAX_ESTOP_PIPE_INSTANCES = 4`) and dedicated listener thread.
- **Security**: Identical owner-SID DACL (`D:P(A;;GA;;;<SID>)`), `PIPE_REJECT_REMOTE_CLIENTS`, peer PID + interactive session + owner SID verification, stop-only privilege (no other command accepted).
- **Wire Protocol** (max 4096 bytes):
  - `EmergencyStopRequest { protocol_version: u32, client_pid: u32, request_id: String, reason: String }`
  - `EmergencyStopAck { protocol_version: u32, request_id: String, stopped_at_epoch_ms: u64, control_persisted: bool, server_pid: u32 }`
- **Lock-Free Critical Path**:
  1. Never acquires `lease_manager.lock()` and never blocks on `core.lock()`.
  2. Immediately invokes `emergency_stop.trigger()` (atomic) and `supervisor.signal_control_and_shutdown("STOP")` (lock-free channel signal).
  3. Attempts `core.try_lock()` for synchronous `persist_control()`; if contended, enqueues guaranteed async durability persistence and returns accurate `control_persisted: bool` (never lies `true`, never resets snapshot to `DeviceStatusSnapshot::default()`).
- **Client Preemption**: `WindowsDeviceBridgeWorker::emergency_stop_blocking()` connects directly to the dedicated Emergency Stop pipe, bypassing the FIFO `cmd_tx` worker queue completely. Target latency: `p95 <= 100ms`.

## 2. Win32 Overlapped I/O & `CancelIoEx` on Main & Estop Pipes
- Both `CreateNamedPipeW` and `CreateFileW` open handles with `FILE_FLAG_OVERLAPPED`.
- Shared manual-reset Win32 `shutdown_event` (`CreateEventW`) is passed to every `ConnectNamedPipe`, `ReadFile`, and `WriteFile` wait via `WaitForMultipleObjects(&[io_event, shutdown_event], FALSE, timeout_ms)`.
- On timeout or `shutdown_event`, call `CancelIoEx(handle, &ov)` and drain `GetOverlappedResult(..., TRUE)` before freeing buffers.
- Bounded timeouts: connect `2000 ms`, main frame read/write `5000 ms`, estop read/write `500 ms`. Partial 4-byte headers time out cleanly instead of deadlocking.
