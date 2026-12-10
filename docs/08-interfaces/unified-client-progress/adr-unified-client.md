# ADR: Unified Rust Client & Windows Local Device Agent

- **Status**: Accepted (R0 Design Lock — 2026-12-11 JST)
- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Campaign Branch**: `integration/unified-rust-client`

## Context
The repository currently maintains two separate Rust workspaces:
1. `client-ui-rs/` (12 crates, edition 2024): Cross-platform Rust-first UI for Desktop (`egui/eframe 0.38.0`), Web (`wasm-bindgen`), Android (JNI/Kotlin), and iOS (C-FFI/Swift).
2. `device-client/` (4 core crates + `src-tauri`, edition 2021): Windows Local Device Agent with DPAPI identity, SQLite WAL journal, WSS v1.2 gateway transport, CUA/Chrome/ADB/Build drivers, and fastsh-derived Native Exec.

R0 empirical audits confirmed that `src-tauri` does not rely on Tauri plugins, tray, or updater, and carries 127 extra Windows dependencies (including 7 MPL-2.0 crates) plus unwired/broken UI controls. Meanwhile, `client-ui-rs` lacks both local Windows Device Agent integration and shared `/v1/devices/*` remote device management across Desktop/Android/iOS.

## Decision

### 1. Unified Workspace Layout (`client/`)
Consolidate both workspaces into a single Cargo workspace at `client/Cargo.toml` with a single `client/Cargo.lock` (Cargo resolver `3`):
- `client/crates/`: Existing 12 UI crates (preserving crate names and edition 2024).
- `client/windows/`:
  - Existing 4 device crates (`device-core`, `device-exec`, `device-drivers`, `device-transport`) preserving crate names and edition 2021.
  - `device-service`: Tauri-independent Windows Device Service library + `aiagent-device` binary.
  - `device-ipc`: Windows Named Pipe typed, versioned, bounded IPC library (`\\.\pipe\aiagent-device-v1-...`) with owner SID/DACL/anti-squatting/nonce/generation fencing.
  - `client-device-bridge`: Thin Windows-only IPC client + UI DTO crate consumed by `client-app-desktop` strictly via `[target.'cfg(target_os = "windows")'.dependencies]`.
  - `packaging/`: Unified Windows distribution packaging (`aiagent.exe` + `aiagent-device.exe` + SBOM).
- `client/android/`, `client/ios/`, `client/scripts/`, `client/contracts/`, `client/fixtures/`: Consolidated platform and contract assets.

### 2. Strict Windows-Only Build & Dependency Boundary
- Non-Windows targets (Web WASM, Android, iOS, Linux/macOS desktop) MUST have zero transitive dependency on `device-*` or `client-device-bridge`.
- `client-app-desktop` MUST NOT link `device-exec`, `device-drivers`, `device-service`, or SQLite journal crates on any platform (including Windows); all execution runs inside `aiagent-device.exe`.
- Production binary `aiagent-device` explicitly refuses non-Windows production execution while allowing Linux CI to run host-independent contract unit tests via explicit `-p` package selection.

### 3. Process Lifecycle & Binary Names
- Unified Windows product package bundles:
  - `aiagent.exe` (GUI, built from `client-app-desktop`)
  - `aiagent-device.exe` (Per-user Local Device Agent, built from `device-service`)
- Default state is `UiOnly` (`agent_enabled = false`): normal chat never spawns `aiagent-device.exe`, never opens Named Pipes, and never connects WSS.
- Opt-in modes: `Unified`, `Headless`, optional tray/background persistence after GUI close, optional per-user login startup (HKCU Run / Startup folder). Session 0 SYSTEM service is prohibited.

### 4. Transport, Account & Remote Management Separation
- UI HTTPS/SSE and Device WSS remain separate transports and credential domains.
- WSS URLs are never inferred via naive string substitution; explicit config or canonical server-advertised endpoint with origin/TLS validation is required.
- Add shared remote `/v1/devices/*` client support in `client-transport`, `client-core`, and `client-runtime` so Web, Android, iOS, and non-Windows/Windows desktop can observe and submit server-approved requests to registered Windows PCs through the backend Device Gateway + Sentinel/Approval without direct device-to-device IPC.

### 5. Tauri Deprecation & Removal Gate
- `device-client/src-tauri` remains intact as a regression reference during R1–R6.
- Once R1–R6 pass feature parity (`legacy-feature-ledger.json`), security/IPC tests, data migration tests, and Windows packaging, R7 removes `device-client/` (including `src-tauri`) and `client-ui-rs/`, preserving historical docs/evidence.

## Consequences
- Single Cargo lockfile and unified CI/packaging for all platforms.
- Zero Windows device bloat on Android/iOS/WASM; drops 127 Tauri-induced Windows deps and all 7 MPL-2.0 crates upon Tauri removal.
- Fixes all R0-B security/persistence defects (DPAPI key cleanup on revoke/unpair, CSPRNG IPC token, single-instance lock, persisted connection/policy settings, lock-free emergency Stop).
