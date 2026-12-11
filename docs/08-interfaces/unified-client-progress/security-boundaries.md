# Security Boundaries — Unified Rust Client & Windows Local Device Agent

- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Date**: `2026-12-11 JST`

## 1. Platform & Build Boundary (Windows-Only Device Agent)
- Local Device Agent execution (`device-core`, `device-exec`, `device-drivers`, `device-transport`, `device-service`, `device-ipc`, `client-device-bridge`) is **Windows-only**.
- Non-Windows product builds (`client-app-web`, `client-app-android`, `client-app-ios`, Linux/macOS `client-app-desktop`) MUST NOT link, bundle, or depend on any `device-*` crate, `client-device-bridge`, Windows Named Pipe IPC, CUA/Chrome sidecars, or `aiagent-device.exe`.
- `client-app-desktop` links `client-device-bridge` strictly behind `[target.'cfg(target_os = "windows")'.dependencies]`. `client-device-bridge` contains only thin typed DTOs and Named Pipe client logic; it NEVER depends on `device-exec`, `device-drivers`, `device-service`, or SQLite journal crates.
- Automated build-graph verification gates (`cargo metadata --filter-platform`, `cargo tree -e normal,build,features`, and artifact inspection) enforce zero leakage into non-Windows builds.

## 2. Process & Privilege Separation (Windows)
- **GUI (`aiagent.exe`)** and **Device Agent (`aiagent-device.exe`)** are separate per-user processes running in the user's interactive Windows session.
- **No Session 0 SYSTEM Service**: Running GUI automation or per-user device operations from Windows Session 0 is strictly forbidden.
- **Default-Off**: Local Device Agent starts disabled (`enabled = false`). Normal chat, Spaces, and autonomous cloud Agent usage MUST NOT launch `aiagent-device.exe`, create a Named Pipe listener, open WSS connections, or spawn sidecars.
- **Single-Instance & Exclusive Journal**: `device-service` enforces an exclusive per-user single-instance lock and exclusive SQLite WAL journal open; duplicate launches fail-closed.

## 3. Authority, Credential, and Transport Separation
- **Transport Separation**:
  - UI uses HTTPS/SSE (`/v1/*`) with UI user session credentials.
  - Device Agent uses authenticated WSS (`/v1/device/pair`, `/v1/device/connect`, subprotocol `aiagent-device.v1`, TLS 1.2+) with its own DPAPI-protected Ed25519 device identity key.
  - UI session tokens/cookies are NEVER reused as Device private keys or execution authority.
  - WSS endpoint URLs are NEVER guessed by naive string replacement; explicit endpoint configuration or canonical server-advertised endpoint with origin/TLS/hostname verification is enforced (compatible with direct HTTPS, reverse proxies, and Cloudflare Tunnel).
- **Identity & Scope Binding**:
  - Device identity is bound to `(canonical_server_origin, os_user, tenant_id, owner_id, device_id)`.
  - Mismatch between logged-in UI account/origin and registered Agent owner/origin blocks local operations.
  - Account/origin switching (`A -> B -> A`) stops new operations, reconciles in-flight/UNKNOWN operations, revokes old session handles, releases secrets, and isolates journals/caches/receipts per scope.
- **Cloud Authority Precedence**:
  - Local policy toggles NEVER bypass CloudGrant, StartPermit, Sentinel, or server-side approval.
  - Remote management from Android/iOS/Web/non-Windows desktop routes strictly through backend `/v1/devices/*` APIs and server-side approval/Sentinel/Device Gateway — zero direct phone-to-PC IPC or inbound listeners.

## 4. Windows Named Pipe IPC Security (`device-ipc`)
- Transport: Windows Named Pipe only (`\\.\pipe\aiagent-device-v1-<scope_hash>`). Zero loopback HTTP/WS or listening TCP sockets.
- OS Hardening: `FILE_FLAG_FIRST_PIPE_INSTANCE` (anti-pipe-squatting), `PIPE_REJECT_REMOTE_CLIENTS`, explicit owner-SID DACL, interactive session check, peer PID/identity check.
- Protocol Hardening: CSPRNG handshake nonce (fail-closed on RNG failure; legacy `fallback-locked-{pid}` removed), session/generation fencing, single controller lease, protocol version handshake, bounded framing (max 256 KiB), strict separation of read-only snapshot/event stream from privileged control commands.
- UI Isolation: Extension/Customization V2 and LLM outputs cannot invoke IPC commands directly; only Trusted Shell actions can dispatch privileged commands. `device-service` validates every command independently.
- **Threat Model Honesty**: OS ACLs do not claim complete isolation against a malicious process running as the exact same Windows user SID; defense-in-depth relies on CloudGrant/StartPermit, workspace/origin fencing, explicit local Stop, and single-controller lease.

## 5. Emergency Stop, Revocation & Release Hardening
- **Lock-Free Stop**: Emergency Stop signals an atomic cancellation handle immediately without waiting for execution mutexes or online server connectivity.
- **Fail-Closed UI**: If IPC is unreachable, UI MUST NOT display "Stopped"; it shows an explicit unreachable/unconfirmed state and blocks new local execution.
- **Complete Key Erasure**: `revoke_local` and `unpair_local` securely zeroize and delete `device-identities-v1/<digest>.key` alongside `enrollment.json` (fixing R0-B defect).
- **Release Mode Restrictions**: Test CA, simulator recovery, and debug-only features fail at compile time or fail-closed in release builds.
