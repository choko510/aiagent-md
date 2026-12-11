# Risk & Defect Register (R0 Baseline)

- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Date**: `2026-12-11 JST`

| ID | Severity | Source | Description | Remediation Phase | Status |
|---|---|---|---|---|---|
| RSK-01 | P0 | R0-B (`src-tauri/src/lib.rs:160`) | Legacy `ipc_token` falls back to predictable `fallback-locked-{pid}` on RNG failure. | R1/R2 (`device-ipc`) | OPEN |
| RSK-02 | P0 | R0-B (`src-tauri/src/lib.rs:1701,1908`) | `revoke_local` / `unpair_local` delete `enrollment.json` but leave DPAPI identity key file `device-identities-v1/<digest>.key` on disk. | R1 (`device-service`) | OPEN |
| RSK-03 | P1 | R0-B (`src-tauri/src/lib.rs:1819,1833`) | `configure_connection` (`ca_pin_sha256`) and `configure_local_policy` (`desktop_apps`, `browser_origins`) are stored only in memory and not persisted or synced to runtime/driver context. | R1 (`device-service`) | OPEN |
| RSK-04 | P1 | R0-B (`src-tauri/src/lib.rs:312`, `app.js:101-138`) | Legacy Tauri UI leaves `#pair`/`#perform` disabled, initializes `control_persisted: false` blocking Resume/Disconnect/Unpair/Revoke on restart, and permanently bricks all buttons on any error (`failClosed()`). | R1/R4 (`device-service` + `egui`) | OPEN |
| RSK-05 | P1 | R0-B (no single-instance lock) | Legacy `src-tauri` lacks single-instance enforcement, allowing concurrent Agent/SQLite journal contention. | R1/R6 (`device-service`) | OPEN |
| RSK-06 | P1 | R0-B (`device-drivers/src/chrome_driver.rs:318-323`) | `wait_bounded(timeout)` called before reading stdout pipe (pipe deadlock risk on large output). | R1/R6 (`device-drivers`) | OPEN |
| RSK-07 | P1 | R0-C (`backend/migrations/0033_device_gateway_authority.up.sql:63-67` vs `device_routes.py:29-43`) | `workspace_read_native` enabled in API/executor but absent from DB `CHECK` constraint (existing migrations must not be edited; track if new migration or contract alignment is needed). | R5/R8 | OPEN |
| RSK-08 | P1 | R0-C (`device-client/Cargo.lock` vs `client-ui-rs/Cargo.lock`) | 225 overlapping crates with 75 version diffs; 7 MPL-2.0 crates via Tauri (`src-tauri`). Consolidating into `client/Cargo.lock` and dropping Tauri in R7 eliminates MPL-2.0 and shrinks Windows deps by 127 crates. | R3/R7 | OPEN |
| RSK-09 | P1 | R0-A (`client-app-desktop/src/state.rs:1168-1178`) | Desktop top Trusted Shell Bar displays `READ-ONLY CLIENT` while Activity/Chat views dispatch writes via `ProductBridge`. Preserve existing read-only/experimental gates unless explicitly scoped; do not silently remove safety gates. | R4 | OPEN |
| RSK-10 | P2 | R0-A (`client-transport/src/secret_store.rs:168-245`) | `client-app-desktop` lacks live Win32 DPAPI/Credential Manager `PlatformSecretBridge` wiring; desktop UI tokens stay in memory/env. | R5/R6 | OPEN |
| RSK-11 | P2 | R0-C (`client-ui-rs/scripts/build-android-apk.sh:15`) | Stale hardcoded fallback `CARGO_TARGET_DIR` path in Android build script. | R3 | OPEN |
| RSK-12 | P2 | R0-C (Linux sandbox environment) | Physical Windows 10/11 GUI/Named Pipe/DPAPI execution, macOS/Xcode iOS Simulator & device signing, and signed installers cannot run directly on this Linux VM (Windows build/test runs on GitHub Actions `windows-latest`; physical device/signing remain external gates). | R8/R10 | BLOCKED_EXTERNAL |
