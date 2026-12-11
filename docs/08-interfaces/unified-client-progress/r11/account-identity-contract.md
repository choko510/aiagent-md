# R11-04 — Typed Identity Binding, Origin Verification & Account Switch Contract

## 1. Typed `IpcIdentityBinding`
Defined in `aiagent_device_ipc::protocol::IpcIdentityBinding` and carried in `DeviceStatusSnapshot.identity_binding`:
- `canonical_server_origin: Option<String>` (canonical `https://host[:port]` origin)
- `tenant_id: Option<String>`
- `owner_user_id: Option<String>`
- `device_id: Option<String>`
- `device_identity_id: Option<String>`
- `os_user_sid: Option<String>` (sourced strictly from OS kernel token SID, NEVER `USERNAME`/`USER` env var)
- `os_session_id: Option<u32>`
- `ui_session_instance_id: Option<String>`
- `transport_instance_id: Option<String>`
- `device_connection_generation: u64`
- `ipc_session_generation: u64`
- `controller_lease_id: Option<String>`

Forbidden sentinels removed from protocol & state logic: `"default"`, `"https://local.aiagent.invalid"`, `"local-mock-tenant"`, `"local-mock-owner"`, `"未接続"`. Unpaired/unset fields use `Option::None`.

## 2. UI Auth ↔ Device Identity Boundary
- `client-app-desktop/src/state.rs` passes authoritative `LiveSyncPayload.user_id` into `device_panel.sync_ui_identity(...)` — NEVER `payload.auth_label`.
- **Verified Server ↔ Gateway Origin Mapping**:
  - `https://host[:port]` matches `wss://host[:port]` on the exact same normalized host and explicit/default port (`443`).
  - Loopback-only `http://127.0.0.1[:port]` / `http://localhost[:port]` matches `ws://` on the exact same loopback host/port.
  - Rejects scheme downgrades (`https://` vs `ws://`, `http://` vs `wss://`), host/port/userinfo mismatches, and malformed URLs.
- **Fail-Closed When Unauthenticated**:
  - Whenever the agent reports a registered `owner_user_id` or `canonical_server_origin` and the UI has `ui_account_id: None` or `ui_server_origin: None`, `check_mismatch()` returns `UnauthenticatedUi` and blocks all local actions except Emergency Stop.

## 3. Logout & Account Switch State Machine
- **Logout (`purge_on_logout`)**: Tears down `windows_worker`, clears `agent_registered_owner`, `agent_registered_origin`, `local_device_id`, `advertised_capabilities`, `audit_log`, `in_flight_ops`, pairing drafts, and cached snapshots.
- **Account Switch**: `ACCOUNT_SWITCH_PREPARE` → invalidate prior controller lease / UI cached state → dispatch `IpcCommand::SwitchAccountScope` (or verify/rebind scope) → await fresh `DeviceStatusSnapshot` matching new `owner_user_id` & `canonical_server_origin` → `READY`.
- **Handshake Scope Verification**: `DeviceIpcServer` verifies `HandshakeHello.account_scope` against the active registered scope when enrolled; mismatched scope cannot silently receive a controller lease or another user's snapshot.
- **Pairing Wire Contract**: `CommandAck::PairingStarted` returns `verification_code: Option<String>` so UI renders the real challenge code; `IpcCommand::StartPairing` supports explicit structured bootstrap fields (`bootstrap_token`, `tenant_id`, `owner_user_id`, `server_origin`) alongside backwards-compatible JSON `account_scope`.
