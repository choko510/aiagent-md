# R11-06 Settings Persistence, Execution Propagation & UI Parity Verification

- **Verified Code HEAD**: `d7c8fb7c93ad24ade8edbe2b8e6579a3428c8e8b`
- **Persistence & Propagation**:
  - Full `LocalPolicyConfig` (9/9 fields, including `allow_browser_relay`), `NativeExecConfig` (13/13 fields, including `allowlisted_profiles_csv`), `StartupPreferences`, `ca_pin_sha256`, and `auto_reconnect` persist in `service-state.json` under `%LOCALAPPDATA%\aiagent\data` (with legacy fallback migration).
  - `max_concurrency`, `default_timeout_ms`, `max_output_bytes`, `cache_max_entries`, and `watch_filesystem` propagate directly to `device-exec` and `gateway_dispatch.rs`.
  - `ConfigureNativeExec` derives deterministic `ws-<16hex>` `workspace_id` when falling back to `allowed_workspace_roots.first()`.
  - WSS observer callbacks record `control_persisted = false` + `CONTROL_PERSIST_FAILED` audit entry on persistence failure (zero silent `let _ =`).
- **UI Parity**:
  - All 9/9 `LocalPolicyConfig` controls and 13/13 `NativeExecConfig` controls wired and hydrated from IPC snapshots.
  - Legacy button enablement guards, real `control_persisted` telemetry, and non-optimistic `ReconcileUnknown` enforced.
- **Verification**: `r11_06_07_policy_and_native_exec_persist_across_restart_and_scope_switch`, `r11_08_configure_native_exec_derives_deterministic_workspace_id_from_policy_root`, `r11_legacy_button_enablement_guards`, `full_18_legacy_control_parity_and_non_blocking_event_queue_coalescing` — **PASS** on Linux and Windows CI.
