# R9 Independent 3-Party Audit & Remediation Report

- **Campaign**: Unified Rust Client & Windows Local Device Agent
- **Initial Audited HEAD**: `6f7ffadfce0098110dfa341de1520bee500f25a5`
- **Remediated Audited HEAD**: `edf460bbb90c9de6baf785cb82a97e8752d3dd3a` (followed by 2-file Windows CI export/isolation polish `0990ba9f6196400ec6a9ef2a2c9c5e80cf2d9fb6`)
- **Audit Mode**: 3 independent read-only reviewer passes + 3 independent read-only re-audit passes

## 1. Consolidated Verdict Summary

| Reviewer | Scope | Initial Audit (`6f7ffadf`) | Re-Audit (`edf460bb`) | Final Verdict |
|---|---|---|---|---|
| **Reviewer A** | Security, Named Pipe IPC, Authority, Secrets/DPAPI, Concurrency, Lifecycle, Migration | `CHANGES_REQUESTED` (`0 P0 \| 6 P1 \| 8 P2 \| 3 P3`) | **`0 P0 \| 0 P1 \| 0 P2 \| 2 P3`** | **`APPROVED`** |
| **Reviewer B** | Dependency Graph, Platform Isolation, Packaging, CI, UI/UX Parity | `CHANGES_REQUESTED` (`1 P0 \| 2 P1 \| 5 P2 \| 4 P3`) | **`0 P0 \| 0 P1 \| 0 P2 \| 3 P3`** | **`APPROVED`** |
| **Reviewer C** | Backend `/v1/devices/*` Contracts, Cloud/Local Authority Separation, Migration, E2E, Guardrails | `CHANGES_REQUESTED` (`1 P0 \| 3 P1 \| 3 P2 \| 1 P3`) | **`0 P0 \| 0 P1 \| 0 P2 \| 1 P3`** *(1 carried-over external DB `0033` constraint)* | **`APPROVED`** |

**Aggregate Final Finding Counts**: **`0 P0 | 0 P1 | 0 P2`** (all blocking, high, and in-scope medium defects resolved and independently verified).

## 2. Key Remediations Verified Across All 3 Reviewers

### P0 Blockers Resolved (2/2)
1. **Windows Desktop `DeviceBridge` + Named Pipe IPC Wiring (Reviewer B P0-1 / Reviewer A P1-1)**:
   - Implemented `WindowsDeviceBridgeWorker` (`client/windows/client-device-bridge/src/windows_worker.rs`) owning `DeviceBridge<WindowsPipeStream>` with strict `UiOnly` fail-closed enforcement (`ensure_ipc_allowed()`), lazy sibling `aiagent-device.exe` launch only when opted out of `UiOnly`, non-blocking `try_drain_events`, and bounded synchronous `emergency_stop_blocking`.
   - Wired `DevicePanelState` (`device_panel.rs`) to mint real `TrustedShellToken`s for Emergency Stop and dispatch all local `DevicePanelAction`s through the bridge without optimistic status mutation.
2. **Device WSS Handshake Anti-CSWSH Compatibility (Reviewer C P0-1)**:
   - Removed unconditional browser `Origin` header injection in `client/windows/device-transport/src/lib.rs`, restoring full compatibility with `backend/device_gateway/{server.py,wss.py}` (`origins=[None]`) while keeping TLS WebPKI + SHA-256 DER/SPKI pinning intact. Confirmed live in CI (`linux-core` + `windows-device-e2e` DPAPI-to-Python gateway E2E).

### P1 High Findings Resolved (11/11)
- **Named Pipe Multi-Instance Accept Loop & Resilience (A P1-2)**: Upgraded `WindowsPipeServer` to `MAX_PIPE_INSTANCES = 8` with zero-TOCTOU pre-created next listener, per-connection worker threads, retry backoff, and fail-closed emergency stop on persistent bind failure.
- **`InteractiveSessionGuard` Enforcement & Win32 `WTSQuerySessionInformationW` (A P1-3)**: Fixed `OsInteractiveSessionProbe` to query `WTSConnectState` (`WTSFreeMemory`) for accurate `RdpDisconnected` detection, and enforced `ensure_gui_automation_allowed()` fail-closed on GUI automation dispatch paths.
- **Remote `REVOKE` Key & Enrollment Purge (A P1-4)**: Routed WSS `RemoteControl("REVOKE")` through `revoke_local_device()` + `purge_enrollment_and_identity_keys_for_target()`.
- **Real Pairing Delegation over IPC (A P1-5)**: Replaced 4-char stub in `ipc_server.rs` with real `DeviceService::start_device_pairing` / `complete_device_pairing` delegation and constant-time verification code check.
- **`LocalPolicyConfig` Allowlist Preservation (A P1-6)**: Added `allowed_desktop_apps` and `allowed_browser_origins` to `LocalPolicyConfig` (`protocol.rs`) and mapped faithfully into `LocalPolicyInput`.
- **Persisted `LifecycleDraft` Across egui Frames (B P1-1)**: Added `LifecycleDraft` on `DevicePanelState` so `UiOnly`/`Unified`/`Headless` and tray/autostart checkboxes persist across frames.
- **Target-Accurate Windows Packaging (B P1-2)**: Passed `--target $Target` to `cargo build` in `package-unified-windows.ps1` and removed untargeted `target/release/` fallback.
- **Backend Contract Alignment (C P1-1, C P1-2)**: Fixed `SubmitRemoteDeviceTask` `schemaVersion` (`"v1"` -> `"1.0"`) and `window_generation` (`Option<u64>` -> `Option<String>` with string/int compatible serde deserializer).
- **Spec Provenance Gate (C P1-3)**: Refreshed `audit/muse/spec-provenance.json` (`validate_spec_migration.py` PASS).

### P2 Medium Findings Resolved (15/15 in-scope; 1 carried-over external DB constraint)
- Lock-free `EmergencyStop` fast-path under `core.lock()` contention (A P2-1), Named Pipe client server owner SID verification (A P2-2), fail-closed corrupted `service-state.json` security fields (A P2-3), `SwitchAccountScope` cache reset & monotonic `emergency_stopped` (A P2-4), `purge_on_logout()` on all auth failure/session expiry paths (A P2-5), scoped DPAPI `.key` deletion + atomic `enrollment.json` write (A P2-6), continuous `SingleInstanceGuard` hand-off + dual-scope migration propagation (A P2-7), rotated CA pin precedence (A P2-8).
- `install-user.ps1` fail-closed on missing `SHA256SUMS.txt` (B P2-1), `.gitignore` & `scripts/verify_pr169_docker_integration.sh` stale path cleanup (B P2-2), CI WASM size budget & negative release feature gates & expanded ARM64 clippy (B P2-3), `verify-platform-isolation.py` 8-target coverage + `rusqlite`/`windows*` checks (B P2-4), `StartPairing` `wss://` validation & disabled `Resume` on `Stopped`/`Revoked` (B P2-5).
- `FetchRemoteDevices` short-circuit when `managementAvailable: false` in `production` (C P2-1) and updated transport contract tests (C P2-3).
- **Carried-Over Out-of-Scope Item (C P2-2)**: Existing SQL migration `0033_device_gateway_authority.up.sql` omits `'workspace_read_native'` from its `CHECK` constraint; per strict guardrail (`0001`–`0066` untouched), this is tracked for a future additive DB migration (`0067+`).

## 3. Non-Blocking P3 Polish Items Retained (Informational)
- `chrome_driver.rs` `FORBIDDEN_MARKERS` denylist remains defense-in-depth alongside parameterized native-host DOM APIs (A P3-2).
- `PinnedWebPkiVerifier` pins presented leaf/intermediate SPKI/DER fail-closed (A P3-B).
- Remaining English-only inline status strings in `device_panel.rs` `apply_local_action`, `--locked` on `ui-spaces-v8.yml:59` WASM clippy, and future IPC schema fields for optional host-driver opt-ins (B P3-A/B/C).
- Production default data directory `%LOCALAPPDATA%\aiagent-device-mock` intentionally retained for seamless R7 in-place migration compatibility (C P3-1).
## R11 Addendum — 3-Party Independent Re-Audit (`62c64ed1` / `d7c8fb7c`)

- **Round 1 (`bd07487d`)**: Reviewer A `CHANGES_REQUESTED` (`P0: 1, P1: 3, P2: 3`), Reviewer B `CHANGES_REQUESTED` (`P0: 0, P1: 3, P2: 4, P3: 1`), Reviewer C `APPROVED` (`P0: 0, P1: 0, P2: 0, P3: 2`).
- **Final Re-Audit (`62c64ed1`)**: Reviewer A `APPROVED` (`P0: 0, P1: 0, P2: 0, P3: 1`), Reviewer B `APPROVED` (`P0: 0, P1: 0, P2: 0, P3: 0`), Reviewer C `APPROVED` (`P0: 0, P1: 0, P2: 0, P3: 0`).
- Full details recorded in `docs/08-interfaces/unified-client-progress/r11/{independent-review-round1.md,remediation-log.md,independent-review-final.md}`.
