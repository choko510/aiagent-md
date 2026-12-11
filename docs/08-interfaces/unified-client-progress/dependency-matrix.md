# Dependency Matrix & Cross-Contract Baseline (R0-C)

- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Date**: `2026-12-11 JST`

# R0-C: Cross-Contract, CI, Dependency, and Performance Baseline Audit

- **Role:** R0-C (Cross-Contract, CI, Dependency, and Performance Baseline Auditor)
- **Campaign:** Unified Rust Client & Windows Local Device Agent
- **Repository:** `/working_dir/c_9d3c4ee288ab0cf5/aiagent-md`
- **Base SHA:** `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Date:** `2026-12-11 JST`
- **Structured Outputs:**
  - `/working_dir/c_9d3c4ee288ab0cf5/artifacts/r0/r0_c_path_refs.json`
  - `/working_dir/c_9d3c4ee288ab0cf5/artifacts/r0/r0_c_baseline.json`

---

## Executive Summary & Top Unification Findings

1. **No Automatic WSS URL Derivation & Endpoint Path Drift (P1):**
   - `backend/device_gateway/wss.py:433-437` strictly accepts only `/v1/device/pair` and `/v1/device/connect` over TLS 1.2+ with WebSocket subprotocol `aiagent-device.v1`.
   - `backend/packages/api/src/aiagent_api/device_routes.py:233-269` (`POST /v1/devices/pair/start`) returns `pairingId`, `identityId`, `deviceId`, `pairingTokenHex`, and `expiresAt`, but **does not return a WSS endpoint URL** (`pairUrl` / `connectUrl`).
   - Meanwhile, `device-client/app/ui/index.html:54` shows placeholder `wss://gateway.local:8443/ws` and `device-client/crates/device-core/tests/guardrails.rs:816` uses `/ws`, which would be rejected with WebSocket close `1008` by `DeviceWss` (`backend/device_gateway/wss.py:436-437, 692`).
2. **DB Migration Schema Drift on `workspace_read_native` (P1):**
   - `backend/packages/api/src/aiagent_api/device_routes.py:29-43` and `backend/packages/gateways/src/aiagent_gateways/device_executor.py:49-60` support `workspace_read_native` (12 native read-only ops), **but `backend/migrations/0033_device_gateway_authority.up.sql:63-67` omits `workspace_read_native`** from the `agent.device_consents.capability_kind` `CHECK` constraint, and no subsequent migration alters it (`git grep workspace_read_native backend/migrations/` returns 0 matches).
3. **Pairing Protocol Split (REST vs Isolated WSS Pairing Core) (P1):**
   - `backend/device_gateway/pairing.py:25, 256, 364` (isolated test-schema WSS pairing core) uses 8-digit verification codes, 120 s TTL, and HMAC-SHA256 keyed code digests.
   - `backend/packages/api/src/aiagent_api/device_routes.py:242, 277-278` (production REST `/v1/devices/pair/*` over `agent.device_pairing_requests`) uses 6-digit codes, 300 s TTL, and plain SHA-256 code digests, and does not verify an Ed25519 pairing signature on `/pair/attach`.
4. **Workspace Consolidation Wins & Friction (P1/P2):**
   - `client-ui-rs` uses **Rust edition 2024**, `MIT OR Apache-2.0`, `[profile.release]` (`opt-level = "s"`, `lto = "thin"`, `codegen-units = 1`, `strip = "debuginfo"`), and has **424** `Cargo.lock` entries (**0 MPL-2.0** crates).
   - `device-client` uses **Rust edition 2021**, `MIT`, **no `[profile.release]`**, and **547** `Cargo.lock` entries (**7 MPL-2.0** crates pulled via `tauri` + GTK/WebKit/WebView2 `*-sys` crates).
   - Dropping `src-tauri` (`aiagent-device-desktop`) eliminates **127 Windows normal dependencies** (`323 -> 196`) and removes all Linux GTK/WebKit2GTK build blockers.
   - There are **225 overlapping crate names** across the two lockfiles with **75 version mismatches** (including `http 1.6.0 vs 1.5.0`, `hyper 1.13.0 vs 1.12.0`, `jni 0.22.4 vs 0.21.1`, `base64`, `getrandom`, `hashbrown`, `objc2`, `windows-sys`).
   - CI toolchains also diverge: `ai06-device-windows.yml:33,71,154` pins `rust-toolchain@1.99.1`, whereas `rust-mobile-client-ci.yml:79,116,199,457,471` uses `@stable` (local sandbox is `rustc 1.100.1`).
5. **Measured Baselines at Base SHA `64cc9948cdb4f5ebab8084e2358809a7da663ceb`:**
   - `client-ui-rs`: **426 passed / 0 failed / 0 ignored** (51 suites, `55.518s`); Linux release `client-app-desktop` = **22,948,944 bytes (21.89 MiB)**; raw release `client_app_web.wasm` = **5,091,051 bytes (4.86 MiB)**, gzipped **1,197,202 bytes (1.14 MiB)**.
   - `device-client`: Linux CI suite (`device-client/ci/verify.sh:9`) = **132 passed / 0 failed / 0 ignored** (10 suites, `133.608s`); `aiagent-device-exec` passes `x86_64-pc-windows-msvc` cross-check on Linux (`11.503s`), while `device-core` / `device-transport` / workspace fail on Linux without MSVC SDK because `cc-rs` (`ring`, `libsqlite3-sys`) requires `lib.exe`.

---

## 1. Authoritative Sources of Truth

### 1.1 `backend/device_gateway/` & Backend REST/DB Authority

| Area | Authoritative Source (`path:line`) | Key Contract / Behavior |
|---|---|---|
| **Standalone WSS Server & Production Hard-Off** | `backend/device_gateway/server.py:305-376, 417-448` | `DeviceGatewayServer` coordinates WSS listener + HMAC RPC relay + optional `/healthz` & `/readyz` (`server.py:377-402`). Hard-off when `AIAGENT_PROFILE=production` (`server.py:324-325, 418-421`) or `AIAGENT_DEVICE_REAL_DRIVERS_ENABLED` is off (`server.py:422-424`). Refuses non-loopback `wss_host` unless `AIAGENT_DEVICE_ALLOW_NON_LOOPBACK=1` (`server.py:326-327`). |
| **WSS URL Routing & Configuration** | `backend/device_gateway/server.py:443-444`; `backend/device_gateway/wss.py:360-373, 427-437` | Configured via env vars `AIAGENT_DEVICE_WSS_HOST` (default `127.0.0.1`) and `AIAGENT_DEVICE_WSS_PORT` (default `8443`). Requires TLS 1.2+ (`server.py:298-302, 328-329`), WebSocket subprotocol `aiagent-device.v1` (`server.py:366`, `wss.py:429`), `origins=[None]`, `compression=None`, `max_size=69632` (`wss.py:25-26`). Routes **only** `/v1/device/pair` (`wss.py:433`) and `/v1/device/connect` (`wss.py:436`). **Not derived or advertised by REST API** (`device_routes.py:263-269`). |
| **HMAC RPC Relay (Process A <-> Process B)** | `backend/device_gateway/relay_rpc.py:272-387` | Authenticated HMAC-SHA256 `v=1` RPC over Unix socket or TCP (`AIAGENT_DEVICE_GATEWAY_ENDPOINT`, `AIAGENT_DEVICE_GATEWAY_RPC_KEYS`). Methods & caller ACLs (`relay_rpc.py:381-386`): `device.dispatch` (`tool_gateway`), `device.lookup_receipt` (`tool_gateway`), `device.is_online` (`tool_gateway`, `api`), `device.capabilities` (`tool_gateway`, `api`, `ops`), `device.control` (`api`, `ops`), `device.disconnect` (`api`, `ops`). |
| **REST Management API (`/v1/devices`)** | `backend/packages/api/src/aiagent_api/device_routes.py:186-620`; mounted at `backend/packages/api/src/aiagent_api/app.py:712-715` | Protected by `auth_scope` (session/bearer + CSRF) + PostgreSQL tenant RLS + `owner_user_id` + `workspace_id` fencing. Production returns `503 DEVICE_MANAGEMENT_DISABLED_IN_PRODUCTION` on management routes (`device_routes.py:194-196`). Endpoints: `GET /v1/devices/capabilities` (`:198`), `GET /v1/devices` (`:219`), `POST /v1/devices/pair/start` (`:233`), `POST /v1/devices/pair/attach` (`:271`), `POST /v1/devices/pair/approve` (`:300`), `GET /v1/devices/{device_id}` (`:377`), `POST /v1/devices/{device_id}/consents` (`:405`), `POST /v1/devices/{device_id}/pause` (`:460`), `POST /v1/devices/{device_id}/resume` (`:474`), `POST /v1/devices/{device_id}/emergency-stop` (`:587`), `POST /v1/devices/{device_id}/revoke` (`:594`), `GET /v1/devices/{device_id}/dispatches` (`:601`). |
| **Tenant / Owner Binding & RLS** | `backend/migrations/0033_device_gateway_authority.up.sql:118-160`; `backend/migrations/0041_device_live_relay.up.sql:47-86`; `backend/device_gateway/agent_store.py:61-82` | `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY` on `agent.device_identities`, `agent.device_pairing_requests`, `agent.device_consents`, `agent.device_dispatches`, `agent.device_connection_challenges`, `agent.device_connection_sessions`. `AgentPostgresDeviceStore._tx` sets `aiagent.tenant_id` and `aiagent.owner_id` per transaction (`agent_store.py:69-70, 80-81`) and verifies UUIDs (`agent_store.py:36-43`). |
| **Pairing Proof & Binding** | `backend/device_gateway/pairing.py:25-29, 85-160, 258-503`; `backend/device_gateway/wss.py:369-405` | WSS pairing wire `v3.0` (`ATTACH` -> `CODE` -> `CONSUME` -> `PAIRED`). Uses `pairing_proof_v2` (`b"aiagent-device-pairing-proof-candidate-v2"`, `pairing.py:135`) and `server_binding_digest` (`b"aiagent-device-server-binding-v1"`, `pairing.py:152`). Rejects mixed-order Ed25519 points for CVE-2025-69277 (`pairing.py:199-203`, `agent_store.py:54-56`). Max 5 failures -> `LOCKED` (`pairing.py:26, 298-303`). |
| **Auth, Restore Incarnation & Heartbeat** | `backend/device_gateway/connections.py:22-27, 117-147, 156-555`; `backend/device_gateway/agent_store.py:89-468`; `backend/device_gateway/wss.py:438-537` | Connection wire `v1.2` (`HELLO` -> `CHALLENGE` -> `PROOF` -> `ACCEPTED` -> `HEARTBEAT`/`HEARTBEAT_ACK`). Domain-separated Ed25519 proofs: `b"aiagent-device-connect-proof-candidate-v2"` (`connections.py:22`) and `b"aiagent-device-heartbeat-candidate-v1"` (`connections.py:23`). Enforces `authority_incarnation <= self._restore` on challenge/auth (`agent_store.py:136, 246`) and `authority_incarnation == self._restore` + `restore_incarnation == self._restore` on heartbeats (`agent_store.py:356, 360`), invalidating stale sessions (`agent_store.py:109-119, 397-407`). |
| **Capabilities & Control** | `backend/device_gateway/wss.py:117-150, 538-572`; `backend/device_gateway/server.py:73-155` | Wire `v1.2` `CAPABILITY_UPDATE` (monotonic decimal `revision`, up to 32 ASCII capability strings <= 64 chars) -> `CAPABILITY_ACK`; `CONTROL` actions `STOP`, `REVOKE`, `PAUSE`, `DISCONNECT` (`STOP`/`REVOKE`/`DISCONNECT`/`PAUSE` clear advertised capabilities in `GatewayDeviceRegistry`, `server.py:126-127`). |
| **Receipt & Ed25519 Signature Verification** | `backend/device_gateway/wss.py:27, 171-219, 573-682`; `backend/packages/gateways/src/aiagent_gateways/device_dispatch.py:23-24, 371-420`; `backend/packages/gateways/src/aiagent_gateways/device_executor.py:455-531, 567-640` | Receipts are signed with Ed25519 over `b"aiagent-device-receipt-v1\0" + receiptPayload` (`wss.py:27, 188`; `device_dispatch.py:24, 395`) and verified strictly against DB-persisted `public_key` from `agent.device_identities` (`agent_store.py:454-467`, `device_executor.py:401-402, 479-490`). Authority grants/permits are signed by `DeviceAuthoritySigner` over `b"aiagent-device-driver-authority-v1\0"` (`device_dispatch.py:23, 135`). Missing/invalid signature transitions dispatch to `UNKNOWN` (never auto-retried). |

### 1.2 Tool Gateway, Sentinel, and Approval Contracts

- **Tool Surface & Specs:** `backend/packages/domain/src/aiagent_domain/tools.py:316-390` defines `device_inspect_readonly` and `device_action`. Runtime stubs live at `backend/packages/runtime/src/aiagent_runtime/agent.py:593-665, 716-717`.
- **Tool Gateway Wiring:** `backend/packages/gateways/src/aiagent_gateways/tool_gateway.py:1522, 1611, 1760, 2436`, `backend/packages/gateways/src/aiagent_gateways/executors.py:391-404`, and `backend/packages/gateways/src/aiagent_gateways/model_gateway.py:561-565, 745-746`.
- **Admission, Consent, Permit Minting & Effect Ledger:** `backend/packages/gateways/src/aiagent_gateways/device_executor.py:145-416` binds `deviceId`, `operation`, `deviceClaimEpoch`, window/workspace/ADB/Chrome identity, and `nativePayloadSha256` before approval (`bind_request`), checks `control.check_current` and `control.scope_active` (`:295-307`), verifies `agent.device_identities` (not revoked/stopped/paused, `online=true`, matching `device_claim_epoch`) and `agent.device_consents` (`:309-340`), rejects `(tenant_id, tool_intent_id, attempt_id)` replays (`:342-348`), mints signed `CLOUD_GRANT` + `START_PERMIT` (`:350-370`), inserts `agent.device_dispatches` (`status='PERMITTED'`, 15 s TTL, `:372-399`), transitions to `DISPATCHED` -> `COMPLETED`/`FAILED`/`UNKNOWN`.
- **Sentinel Authority:** `backend/packages/sentinel/src/aiagent_sentinel/authority.py` and `docs/09-security/sentinel-authority.md:117` (verified by `audit/cross-contract/check_contract_consistency.py:37-38`). Note `DeviceExecutor.destination()` returns `None` (`device_executor.py:142-143`) because device dispatches traverse the authenticated WSS relay rather than HTTP egress proxy.

### 1.3 `audit/cross-contract/`, `device-client/contracts/`, `docs/16-app-development/local-device-rust-client.md`, and Native Exec ADRs/Evidence

- **`audit/cross-contract/`:**
  - `audit/cross-contract/check_contract_consistency.py:1-50` — static marker checks across `contracts/muse/*.schema.json` and `docs/{02,03,04,09,10,11}-*` (does **not** currently check `device-client/contracts/` or `backend/device_gateway/schemas/`).
  - `audit/cross-contract/check_no_react_product.py:1-120` — R10 CI guard invoked by `rust-mobile-client-ci.yml:87`. Forbids `web/`, React/Vite/Vue/Svelte/Angular in `package.json`, `.tsx`/`.jsx` in `client-ui-rs/`, `backend/packages/`, `deploy/`, React fallback markers in `client-ui-rs/crates/`, and `npm run build` in `.github/workflows/`. **Does not currently forbid Tauri/WebView UI**; removing `device-client/src-tauri` + `device-client/app/ui` aligns cleanly with the Rust-native UI direction.
  - `audit/cross-contract/check_python_first.py` — static check for ADR-036 Python-first backend.
- **`device-client/contracts/` vs `backend/device_gateway/schemas/`:**
  - `device-client/contracts/device-connection-v1.schema.json` == `backend/device_gateway/schemas/device-connection-v1.schema.json` (**byte-for-byte identical**).
  - `device-client/contracts/device-pairing-v3.schema.json` == `backend/device_gateway/schemas/device-pairing-v3.schema.json` (**byte-for-byte identical**).
  - `device-client/contracts/device-authority-v1.schema.json:1-179` (`CLOUD_GRANT` / `START_PERMIT` JSON Schema) exists **only** in `device-client/contracts/` (no mirrored copy in `backend/device_gateway/schemas/`).
- **`docs/16-app-development/local-device-rust-client.md` (COMP-02, Draft / PROVISIONAL):**
  - Marked `Draft / PROVISIONAL / DESIGN ONLY` (`local-device-rust-client.md:3`). Proposed directory layout `desktop/crates/...` (`:53-68`) was superseded in implementation by `device-client/crates/...`. Core security invariants (two-stage Cloud+Local authorization `:96-108`, account-switch isolation `:88-94`, Desktop Cua vs Browser separation `:121-127`, local SQLite journal + `UNKNOWN` reconciliation `:156-174`) remain authoritative design targets.
- **ADRs & Native Exec Evidence:**
  - `docs/00-foundation/architecture-decisions.md:320-325` (**ADR-041**): originally designated Rust Device Agent + Tauri 2 UI shell; unifying onto `client-ui-rs` (`egui` desktop shell) will require an ADR-041 amendment / superseding ADR.
  - `device-client/docs/fastsh-integration/PHASE0-AUDIT-AND-ARCHITECTURE.md:1-342` (PR #170, pinned upstream `fastsh` commit `ed05f34362725afe932bfbaa76f1fa270ec9512e`, MIT license preserved in `device-client/crates/device-exec/THIRD_PARTY.md`): authoritative Native Exec architecture, threat model, R1–R7 remediation record (`:124-200`), and preliminary Linux release benchmark (`:171-178`).

---

## 2. Repo-Wide Path & Crate Reference Inventory (`ACTIVE` vs `HISTORICAL`)

Full structured inventory is written to `/working_dir/c_9d3c4ee288ab0cf5/artifacts/r0/r0_c_path_refs.json` (**245 unique files**: **179 `ACTIVE`**, **66 `HISTORICAL`**).

| Pattern | Total Matches | `ACTIVE` | `HISTORICAL` | Key `ACTIVE` Locations (`path:line`) |
|---|---:|---:|---:|---|
| `device-client` | 59 | 52 | 7 | `.github/workflows/ai06-device-windows.yml:5,11,30,48,68,85,107,151,168`, `backend/device_gateway/README.md:9,25`, `backend/device_gateway/tests/test_r8_rust_gateway_e2e.py`, `device-client/ci/*`, `device-client/README.md` |
| `client-ui-rs` | 364 | 201 | 163 | `.github/workflows/rust-mobile-client-ci.yml:6,31,76,84,122,131,143,204,208,460,463,476,478`, `deploy/docker/Dockerfile.rust-web:30,32`, `audit/cross-contract/check_no_react_product.py:3,9,71,82`, `backend/tests/test_rust_web_*.py` |
| `aiagent-device-core` | 21 | 21 | 0 | `.github/workflows/ai06-device-windows.yml:88,90,121,124`, `device-client/ci/verify.sh:8-9`, `device-client/crates/*/Cargo.toml`, `device-client/src-tauri/Cargo.toml` |
| `aiagent-device-exec` | 27 | 27 | 0 | `.github/workflows/ai06-device-windows.yml:56`, `device-client/ci/verify.sh:8-9`, `device-client/crates/device-exec/Cargo.toml`, `device-client/crates/device-drivers/Cargo.toml` |
| `aiagent-device-drivers` | 14 | 14 | 0 | `device-client/ci/verify.sh:8-9,13`, `device-client/crates/device-drivers/Cargo.toml`, `device-client/src-tauri/Cargo.toml` |
| `aiagent-device-transport` | 14 | 14 | 0 | `device-client/ci/verify.sh:8-9`, `device-client/crates/device-transport/Cargo.toml`, `device-client/crates/device-core/Cargo.toml` |
| `aiagent-device-desktop` | 11 | 11 | 0 | `.github/workflows/ai06-device-windows.yml:58`, `device-client/ci/package-dev.ps1:22,31,41`, `device-client/src-tauri/Cargo.toml` |
| `client-app-desktop` | 114 | 53 | 61 | `.github/workflows/rust-mobile-client-ci.yml:91,95`, `client-ui-rs/Cargo.toml:11`, `client-ui-rs/scripts/package-windows.ps1` |
| `client-app-web` | 138 | 77 | 61 | `.github/workflows/rust-mobile-client-ci.yml:133`, `client-ui-rs/Cargo.toml:12`, `client-ui-rs/scripts/build-web-wasm.sh` |
| `client-app-android` / `client-app-ios` | 62 / 98 | 32 / 42 | 30 / 56 | `.github/workflows/rust-mobile-client-ci.yml:91,95,211`, `client-ui-rs/scripts/build-android-apk.sh`, `client-ui-rs/scripts/build-ios-xcframework.sh` |
| `tauri` | 112 | 111 | 1 | `.github/workflows/ai06-device-windows.yml:1,57`, `device-client/Cargo.toml:2`, `device-client/src-tauri/*`, `docs/00-foundation/architecture-decisions.md:323`, `docs/16-app-development/local-device-rust-client.md:9,41,66,73,75,217` |
| `cross_gateway_fixture` | 5 | 5 | 0 | `.github/workflows/ai06-device-windows.yml:88,90,107`, `backend/device_gateway/README.md:25` |
| `device_wss_client` | 16 | 16 | 0 | `device-client/ci/verify.sh:13`, `device-client/crates/device-drivers/Cargo.toml:20`, `backend/device_gateway/tests/test_r8_rust_gateway_e2e.py:45,54,139-140,239` |
| `Cargo.lock` | 63 | 41 | 22 | `.github/workflows/ai06-device-windows.yml:48,85,168`, `.github/workflows/rust-mobile-client-ci.yml:123`, `client-ui-rs/Cargo.lock`, `device-client/Cargo.lock` |
| `NativeMessagingHosts` / `com.aiagent` | 0 / 14 | 0 / 14 | 0 / 0 | **No Chrome NativeMessagingHosts manifest exists yet** (only `chrome_native_host_connected` field at `device-client/crates/device-core/src/pairing.rs:83`). All 14 `com.aiagent` matches are Android/iOS bundle IDs (`com.aiagent.spaces` / `com.aiagent.spaces.ios` in `client-ui-rs/android/` and `client-ui-rs/ios/`). |
| `target/debug` / `target/release` | 2 / 1 | 0 / 0 | 2 / 1 | Only historical docs; note `ai06-device-windows.yml:107` uses Windows backslash path `${{ github.workspace }}\device-client\target\debug\examples\cross_gateway_fixture.exe` (`ACTIVE`). |

---

## 3. CI Workflows, Dockerfiles, and `device-client/ci/` Audit

| File | Triggers / Scope | Toolchain & Key Gates | Unification Impact |
|---|---|---|---|
| `.github/workflows/ai06-device-windows.yml:1-204` | PR/push on `device-client/**`, `backend/device_gateway/**` (`:4-13`). | Pins `dtolnay/rust-toolchain@1.99.1` (`:33,71,154`) + `sccache v0.21.0`. Jobs: `windows-build` (fmt, clippy, `cargo test --workspace --locked`, ARM64 `aiagent-device-exec` clippy, `aiagent-device-desktop` build `:21-58`), `windows-device-e2e` (builds `cross_gateway_fixture.exe` at hardcoded `device-client\target\debug\examples\cross_gateway_fixture.exe` `:107`, runs Windows PG14 + DPAPI E2E `:94-118`, release compile guards for `integration-fixture` & `simulator-recovery` `:119-126`), `linux-core` (runs `bash ci/verify.sh`, PG16 + Rust WSS E2E `test_r8_rust_gateway_e2e.py`, `ruff`, `mypy --strict` `:134-204`). | Must update `working-directory`, `Cargo.lock` cache key, `cross_gateway_fixture.exe` path, and `aiagent-device-desktop` build step if workspaces merge; align Rust toolchain with `rust-mobile-client-ci.yml`. |
| `.github/workflows/rust-mobile-client-ci.yml:1-482` | PR & `integration/rust-mobile-*` push on `client-ui-rs/**`, backend UI/R11/R12 tests, `Dockerfile.rust-web` (`:5-51`). | Uses `dtolnay/rust-toolchain@stable` (`:79,116,199,457,471`), `Swatinem/rust-cache@v2` (`workspaces: client-ui-rs`), `wasm-bindgen 0.2.130` (`:123-129`). Jobs: `rust-core-linux` (`check_no_react_product.py`, default & `allow-loopback-http` workspace tests, clippy, release check `:71-96`), `rust-web-wasm` (WASM clippy, `build-web-wasm.sh`, PG15+Chromium E2E `:97-189`), `rust-android-debug` (`cargo-ndk` + Gradle APK `:190-218`), `docker-rust-web-smoke` (`:220-243`), `docker-selfhosting-smoke` (`:244-429`), `docker-pr169-integration` (`:430-450`), opt-in `rust-windows-release` (`package-windows.ps1` `:451-464`) & `rust-ios-sim` (`build-ios-xcframework.sh` `:465-482`). | Adding device crates to `client-ui-rs` will affect `cargo test --workspace --locked`, `cargo clippy --workspace --all-targets`, and `rust-windows-release`. Must ensure `wasm32` / Android / iOS targets never pull `device-*` native crates (`rusqlite`, `windows-sys`, `tokio-tungstenite`). |
| `.github/workflows/backend.yml:1-425` | PR/push on `backend/**`, `contracts/**`, `deploy/**` (`:6-10`). | Python 3.12/3.13 via `uv 0.12.3`, `gen_contracts.py --check` (`:50`), `ruff`, `mypy`, PG16 integration shards, runtime faults, Docker Cell, Compose isolation (`:24-425`). Does **not** build Rust workspaces or run `backend/device_gateway/tests`. | No direct Rust path coupling; keep `device_routes.py` / `device_executor.py` / migrations consistent with `backend.yml` `integration` job. |
| `.github/workflows/docker-first-ci.yml:1-207` | PR on `deploy/**`, backend core/sandbox/sentinel/browser/memory (`:5-17`). | Lint/unit/PG16 (`:28-99`), Compose profile validation (`:100-128`), 7-image build + prod E2E + installer E2E + Compose bench (`:129-192`), `linux/arm64` cross-build (`:193-207`). | Independent of `device-client/`; `Dockerfile.rust-web` is validated by `rust-mobile-client-ci.yml`, not `docker-first-ci.yml`. |
| `deploy/docker/Dockerfile*` & `build.sh` | `Dockerfile` (`:1-59`), `Dockerfile.cell` (`:1-38`), `Dockerfile.rust-web` (`:1-36`), `build.sh` (`:1-129`). | `Dockerfile.rust-web:4,6,30-35` uses `rust:1-slim-bookworm`, `WASM_BINDGEN_VERSION=0.2.130`, copies `client-ui-rs` into `/src/client-ui-rs`, and runs `client-ui-rs/scripts/build-web-wasm.sh`. `Dockerfile` & `Dockerfile.cell` are Python-only (`python:3.13-slim`). | If workspace layout moves or adds root `Cargo.toml` above `client-ui-rs`, `COPY client-ui-rs /src/client-ui-rs` in `Dockerfile.rust-web:30` will break unless updated. |
| `device-client/ci/` | `verify.sh` (`:1-14`), `verify.ps1` (`:1-14`), `package-dev.ps1` (`:1-65`). | `verify.sh:8-13` runs fmt, clippy, and test on the 4 non-Tauri crates + builds `device_wss_client` example (`integration-fixture`). `verify.ps1:6-13` runs full workspace on Windows. `package-dev.ps1:22-65` builds `aiagent-device-desktop.exe` and zips it with `app\ui` as `DEVELOPMENT_UNSIGNED`. | `package-dev.ps1` is Tauri-specific and superseded by `client-ui-rs/scripts/package-windows.ps1` once unified. |

---

## 4. Workspace & Dependency Comparison (`client-ui-rs` vs `device-client`)

| Dimension | `client-ui-rs` | `device-client` | Unification Risk / Action |
|---|---|---|---|
| **Resolver** | `resolver = "2"` (`client-ui-rs/Cargo.toml:2`) | `resolver = "2"` (`device-client/Cargo.toml:3`) | Compatible (or upgrade to `resolver = "3"` if adopting edition 2024 uniformly). |
| **Rust Edition** | `edition = "2024"` via `[workspace.package]` (`client-ui-rs/Cargo.toml:18-20`) | `edition = "2021"` per crate (`device-client/crates/*/Cargo.toml`, `src-tauri/Cargo.toml`) | Mixed editions work in one Cargo workspace, or migrate device crates to 2024 in a dedicated PR. |
| **MSRV (`rust-version`)** | Unspecified in `Cargo.toml`; CI uses `@stable` (`rust-mobile-client-ci.yml:79`); edition 2024 implies `>= 1.85` | Unspecified in `Cargo.toml`; CI pins `@1.99.1` (`ai06-device-windows.yml:33`) | Pin an explicit workspace `rust-version` and align both workflows on one toolchain version. |
| **Workspace Members** | 12 crates (`client-ui-rs/Cargo.toml:3-16`) | 5 crates (`device-client/Cargo.toml:2`) | 16 crates if merged without `src-tauri` (dropping `aiagent-device-desktop`). |
| **`Cargo.lock` Size** | 424 package entries (398 unique crate names) | 547 package entries (477 unique crate names) | **225 overlapping crate names**, **75 version diffs** (full list in `r0_c_baseline.json`). |
| **Key Version Diffs** | `http 1.6.0`, `hyper 1.13.0`, `bytes 1.12.2`, `cc 1.13.0`, `jni 0.22.4`, `ahash 0.8.16`, `memchr 2.8.4`, `mio 1.2.5`, `windows-sys [0.52, 0.59, 0.61.2, 0.101.0]` | `http 1.5.0`, `hyper 1.12.0`, `bytes 1.12.1`, `cc 1.11.1`, `jni 0.21.1`, `ahash 0.8.12`, `memchr 2.8.3`, `mio 1.2.4`, `windows-sys [0.45.0, 0.52.0, 0.61.2]` | Re-resolving into one `Cargo.lock` will unify minor versions (e.g., `http`, `hyper`, `bytes`, `memchr`, `mio`) and eliminate duplicate `base64 0.21.7`, `getrandom 0.3.4`, `hashbrown 0.12/0.14`, `indexmap 1.9.3`, `jni 0.21.1` once `src-tauri` is removed. |
| **Native / `*-sys` Deps** | 19 crates: `eframe`/`egui`/`glow`/`glutin`, `ring`, `jni`/`ndk-sys`, `objc2`, `wayland-sys`, `web-sys`/`js-sys`, `windows`/`windows-sys` | 36 crates: `tauri`/`tao`/`wry`, `webkit2gtk-sys`/`gtk-sys`/`gdk*-sys`/`glib-sys`/`gio-sys`/`soup3-sys`/`pango-sys`/`atk-sys`/`libappindicator-sys`/`libdbus-sys`, `webview2-com-sys`, `libsqlite3-sys` (`rusqlite` bundled), `ring`, `windows`/`windows-sys`/`winapi` | **Critical cross-compile finding:** `ring` and `libsqlite3-sys` invoke `cc-rs` (`lib.exe`) on `x86_64-pc-windows-msvc`, blocking Linux-hosted MSVC `cargo check` for `device-core` and `device-transport`. Only `device-exec` (pure Rust + `windows-sys`) cross-checks cleanly on Linux. |
| **Feature Unification Risks** | `allow-loopback-http` (`client-transport`, `client-runtime`, `client-app-desktop/android/ios`) is debug/test-only; release builds enforce strict HTTPS fail-closed (`rust-mobile-client-ci.yml:95`). | `integration-fixture`, `simulator-recovery` (`device-core`), `test-ca` (`device-transport`) have compile-time release guards (`ai06-device-windows.yml:119-126`). | **High risk if merged carelessly:** Cargo feature unification across workspace members must NEVER enable `test-ca`, `integration-fixture`, `simulator-recovery`, or `allow-loopback-http` in default/release builds, and `client-app-web` (`wasm32`) must never depend on `device-*` crates (which pull `tokio` full/net, `rusqlite`, `ring`). |
| **Release Profile** | `opt-level = "s"`, `lto = "thin"`, `codegen-units = 1`, `strip = "debuginfo"` (`client-ui-rs/Cargo.toml:31-35`); preserves `panic = "unwind"` for JNI/C-FFI `catch_unwind` (`:29-30`). | None (Cargo defaults: `opt-level = 3`, `lto = false`, `codegen-units = 16`, `strip = false`). | Adopting `client-ui-rs`'s `[profile.release]` workspace-wide will shrink the Windows desktop+agent binary while keeping `catch_unwind` safe; benchmark `device-exec` under `opt-level = "s"` vs per-package `[profile.release.package.aiagent-device-exec] opt-level = 3` if throughput regresses. |
| **Licenses** | Workspace: `MIT OR Apache-2.0` (`client-ui-rs/Cargo.toml:21`). Notable transitive: `BSL-1.0` (`clipboard-win`, `error-code`), `CDLA-Permissive-2.0` (`webpki-roots`), dual `Apache-2.0 OR GPL-2.0-only` (`self_cell`), `MIT OR Apache-2.0 OR LGPL-2.1-or-later` (`r-efi`). **0 MPL-2.0 / GPL-only.** | Workspace: `MIT` (plus `device-exec/THIRD_PARTY.md` for `fastsh` MIT). Notable transitive: **7 `MPL-2.0` crates** (`cssparser` x2, `cssparser-macros`, `dtoa-short`, `option-ext`, `selectors` x2), `CDLA-Permissive-2.0` (`webpki-roots` x2). | Removing `src-tauri` eliminates the 6 HTML/CSS `MPL-2.0` crates (`cssparser*`, `selectors`, `dtoa-short`), leaving a clean permissive license posture (`option-ext` only if `dirs-sys` remains). |

---

## 5. Measured Baseline at Base SHA `64cc9948cdb4f5ebab8084e2358809a7da663ceb`

All measurements were executed on Linux `x86_64` with `rustc 1.100.1 (20ddd0171 2026-11-25)`, `cargo 1.100.1 (3acc79c0c 2026-11-05)`, and `CARGO_TARGET_DIR=/working_dir/c_9d3c4ee288ab0cf5/shared-target`. Full JSON is in `/working_dir/c_9d3c4ee288ab0cf5/artifacts/r0/r0_c_baseline.json`.

### 5.1 Build & Test Results

| Workspace | Check / Build | Exact Command (`cwd`) | Result | Counts / Size | Elapsed |
|---|---|---|---|---|---:|
| `client-ui-rs` | Workspace unit/integration tests (default features) | `CARGO_TARGET_DIR=/working_dir/c_9d3c4ee288ab0cf5/shared-target CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0 cargo test --workspace --locked` (`client-ui-rs`) | **PASS** (exit 0) | **426 passed**, 0 failed, 0 ignored (51 suites) | 55.518 s |
| `client-ui-rs` | Desktop Linux release binary | `CARGO_TARGET_DIR=/working_dir/c_9d3c4ee288ab0cf5/shared-target cargo build --release --locked -p client-app-desktop` (`client-ui-rs`) | **PASS** (exit 0) | `client-app-desktop`: **22,948,944 bytes (21.89 MiB)** | — (cached prior pass) |
| `client-ui-rs` | Web WASM release binary (raw `.wasm`) | `CARGO_TARGET_DIR=/working_dir/c_9d3c4ee288ab0cf5/shared-target CARGO_INCREMENTAL=0 cargo build --release --locked --target wasm32-unknown-unknown -p client-app-web` (`client-ui-rs`) | **PASS** (exit 0) | `client_app_web.wasm`: **5,091,051 bytes (4.86 MiB)**; gzip: **1,197,202 bytes (1.14 MiB)** | 109.009 s |
| `device-client` | Linux CI non-Tauri crate tests (`device-client/ci/verify.sh:9`) | `CARGO_TARGET_DIR=/working_dir/c_9d3c4ee288ab0cf5/shared-target CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0 cargo test -p aiagent-device-core -p aiagent-device-exec -p aiagent-device-drivers -p aiagent-device-transport --locked` (`device-client`) | **PASS** (exit 0) | **132 passed**, 0 failed, 0 ignored (10 suites) | 133.608 s |
| `device-client` | Windows MSVC cross-check (`aiagent-device-exec`) | `CARGO_TARGET_DIR=/working_dir/c_9d3c4ee288ab0cf5/shared-target CARGO_INCREMENTAL=0 cargo check -p aiagent-device-exec --locked --target x86_64-pc-windows-msvc` (`device-client`) | **PASS** (exit 0) | Compiles & checks cleanly on Linux | 11.503 s |
| `device-client` | Windows MSVC cross-check (4 non-Tauri crates) | `CARGO_TARGET_DIR=/working_dir/c_9d3c4ee288ab0cf5/shared-target CARGO_INCREMENTAL=0 cargo check -p aiagent-device-core -p aiagent-device-exec -p aiagent-device-drivers -p aiagent-device-transport --locked --target x86_64-pc-windows-msvc` (`device-client`) | **FAIL (ENV)** (exit 101) | `cc-rs: failed to find tool "lib.exe": No such file or directory (os error 2)` (`ring` / `libsqlite3-sys`) | 35.125 s |
| `device-client` | Windows MSVC cross-check (`--workspace`) | `CARGO_TARGET_DIR=/working_dir/c_9d3c4ee288ab0cf5/shared-target CARGO_INCREMENTAL=0 cargo check --workspace --locked --target x86_64-pc-windows-msvc` (`device-client`) | **FAIL (ENV)** (exit 101) | `cc-rs: failed to find tool "lib.exe": No such file or directory (os error 2)` | 97.972 s |

### 5.2 Target Dependency Counts (`cargo tree --locked ... -e normal`)

| Workspace | Target Profile | Unique Normal Packages | Elapsed |
|---|---|---:|---:|
| `client-ui-rs` | `client-app-desktop` (`x86_64-unknown-linux-gnu`) | **273** | 0.277 s |
| `client-ui-rs` | `client-app-desktop` (`x86_64-pc-windows-msvc`) | **199** | 0.292 s |
| `client-ui-rs` | `client-app-web` (`wasm32-unknown-unknown`) | **31** | 0.195 s |
| `client-ui-rs` | `client-app-android` (`aarch64-linux-android`) | **113** | 0.172 s |
| `client-ui-rs` | `client-app-ios` (`aarch64-apple-ios`) | **18** | 0.150 s |
| `client-ui-rs` | `--workspace` (`x86_64-unknown-linux-gnu`) | **285** | 0.178 s |
| `device-client` | `--workspace` / `aiagent-device-desktop` (`x86_64-pc-windows-msvc`) | **323** | 0.479 s |
| `device-client` | 4 non-Tauri crates (`x86_64-pc-windows-msvc`) | **196** | 0.233 s |
| `device-client` | 4 non-Tauri crates (`x86_64-unknown-linux-gnu`) | **193** | 0.175 s |

### 5.3 Explicitly `NOT_RUN` Items (Never Estimated)

- **`device-client/src-tauri` (`aiagent-device-desktop`) Linux tests:** `NOT_RUN` — requires GTK/WebKit2GTK system libraries on Linux and is intentionally excluded in `device-client/ci/verify.sh:6-9`.
- **Windows physical EXE runtime, DPAPI, Win32 Job Object / NTFS junction, WebView2 E2E:** `NOT_RUN` — Linux `x86_64` sandbox cannot execute Windows PE binaries or Win32 APIs.
- **`client-ui-rs` `wasm-bindgen` JS/WASM bundle (`build-web-wasm.sh`) & Chromium PG15 E2E:** `NOT_RUN` — `wasm-bindgen` CLI `0.2.130` and `wasm-opt` are not installed in this sandbox; raw release `client_app_web.wasm` was built and measured directly.
- **Android APK (`cargo-ndk` + Gradle) and iOS XCFramework / Simulator build:** `NOT_RUN` — iOS requires macOS + Xcode; Android Gradle build was not invoked in R0-C (normal dependency counts were measured via `cargo tree`).
- **`backend/device_gateway` PostgreSQL + Rust cross-process WSS E2E:** `NOT_RUN` — no local PostgreSQL instance is running in this sandbox (covered by `.github/workflows/ai06-device-windows.yml:134-193`).
