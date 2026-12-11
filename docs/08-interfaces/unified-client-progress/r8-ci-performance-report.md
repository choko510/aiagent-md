# R8 CI, Platform Isolation & Performance Verification Report

- **Campaign**: Unified Rust Client & Windows Local Device Agent (R0–R10)
- **Branch / PR**: `integration/unified-rust-client` / Draft PR `#173` (`https://github.com/choko510/aiagent-md/pull/173`)
- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Verified Code HEAD**: `0990ba9f6196400ec6a9ef2a2c9c5e80cf2d9fb6` (remediated from `6f7ffadf` -> `edf460bb` -> `0990ba9f`)
- **Verification Date**: 2026-12-11 (JST)

## 1. Automated Platform Dependency Isolation Gate (`client/scripts/verify-platform-isolation.py`)

Verified via both `cargo metadata --filter-platform <triple>` and `cargo tree --target <triple> -e normal` across **8 targets**:

| Package | Target Triple | Metadata Closure | Tree Crates | Leaked Forbidden Crates | Missing Required | Result |
|---|---|---:|---:|---|---|---|
| `client-app-web` | `wasm32-unknown-unknown` | 35 | 31 | `[]` | `[]` | **PASS** |
| `client-app-android` | `aarch64-linux-android` | 137 | 111 | `[]` | `[]` | **PASS** |
| `client-app-android` | `x86_64-linux-android` | 138 | 111 | `[]` | `[]` | **PASS** |
| `client-app-ios` | `aarch64-apple-ios` | 126 | 18 | `[]` | `[]` | **PASS** |
| `client-app-desktop` | `x86_64-unknown-linux-gnu` | 296 | 262 | `[]` | `[]` | **PASS** |
| `client-app-desktop` | `aarch64-apple-darwin` | 233 | 203 | `[]` | `[]` | **PASS** |
| `client-app-desktop` | `x86_64-pc-windows-msvc` | 238 | 204 | `[]` *(only `client-device-bridge` + `aiagent-device-ipc`)* | `[]` | **PASS** |
| `client-app-desktop` | `aarch64-pc-windows-msvc` | 238 | 204 | `[]` *(only `client-device-bridge` + `aiagent-device-ipc`)* | `[]` | **PASS** |

- **Non-Windows forbidden set**: `aiagent-device-core`, `aiagent-device-exec`, `aiagent-device-drivers`, `aiagent-device-transport`, `aiagent-device-service`, `aiagent-device-ipc`, `client-device-bridge`, `tauri`, `rusqlite`, `libsqlite3-sys`, `windows`, `windows-sys`, `winapi` -> **0 leakage**.
- **Windows Desktop GUI (`client-app-desktop`) forbidden set**: `aiagent-device-core`, `aiagent-device-exec`, `aiagent-device-drivers`, `aiagent-device-transport`, `aiagent-device-service`, `rusqlite`, `libsqlite3-sys`, `tauri` -> **0 leakage** (execution engine remains strictly isolated in `aiagent-device.exe`).

## 2. Local Workspace Verification (`client/Cargo.toml`, 19 Crates)

| Check | Command | Result |
|---|---|---|
| Rust formatting | `cargo fmt --manifest-path client/Cargo.toml --all -- --check` | **PASS** |
| Workspace Clippy (19 crates) | `cargo clippy --manifest-path client/Cargo.toml --workspace --all-targets --locked -- -D warnings` | **PASS (0 warnings)** |
| Workspace Tests (19 crates) | `cargo test --manifest-path client/Cargo.toml --workspace --locked` | **PASS (639 passed, 0 failed, 0 ignored)** |
| Windows Pure-Rust Clippy | `cargo clippy --target x86_64-pc-windows-msvc -p aiagent-device-ipc -p client-device-bridge --locked -- -D warnings` | **PASS (0 warnings)** |
| WASM Target Check | `cargo check --target wasm32-unknown-unknown -p client-app-web --locked` | **PASS** |
| Spec Provenance Audit | `python3 audit/muse/validate_spec_migration.py` | **PASS (88 modules + 3 companions + 31 scenarios)** |
| Python Formatting | `ruff format --check backend/device_gateway/tests/{test_pairing_pg.py,test_w4_device_cross_process.py}` | **PASS** |

## 3. Release Artifact Size Measurements vs R0 Baseline

| Artifact | R0 Baseline (`64cc9948`) | Unified Client | Delta | Budget | Status |
|---|---:|---:|---:|---|---|
| `client_app_web.wasm` (raw) | `5,091,051` B | `5,131,058` B | `+40,007` B (`+0.786%`) | `<= max(1%, 128 KiB)` (`+131,072` B) | **PASS** |
| `client_app_web.wasm` (gzip) | `1,197,202` B | `1,215,720` B | `+18,518` B (`+1.55%`, `+18.1 KiB`) | `<= 1,350,000` B CI gate | **PASS** |
| Linux `client-app-desktop` release | `22,948,944` B | `23,302,056` B | `+353,112` B (`+1.54%`) | Informational (includes Remote Devices `/v1/devices/*` UI) | **MEASURED** |
| Windows `UiOnly` Agent/sidecar processes | `0` | `0` (`WindowsDeviceBridgeWorker` strictly `None` in `UiOnly`) | `0` | `= 0` | **PASS (verified by unit/integration tests)** |
| Physical Windows UI startup / RSS / p95 frame latency | N/A in Linux sandbox | N/A | N/A | `<= +5%` | **NOT_RUN (physical Windows GPU host required)** |

## 4. GitHub Actions CI Verification on PR #173 (`0990ba9f` + workflow regex fix)

| CI Job | Status at `0990ba9f` | Run / Job URL |
|---|---|---|
| `windows-build` (fmt, isolation, Windows clippy/tests, ARM64 clippy, Unified Windows packaging + SBOM) | **PASS** (15m56s) | `https://github.com/choko510/aiagent-md/actions/runs/48707808765/job/149723288929` |
| `Rust egui Windows release & unified packaging smoke` | **PASS** (15m31s) | `https://github.com/choko510/aiagent-md/actions/runs/48707799507/job/149723359171` |
| `linux-core` (device-gateway + Rust WSS E2E) | **PASS** (2m41s) | `https://github.com/choko510/aiagent-md/actions/runs/48707808765/job/149723289166` |
| `Web Rust/WASM Build, Real PG15+Chromium Full-UI E2E & CUI-T18 Audit` | **PASS** (5m0s) | `https://github.com/choko510/aiagent-md/actions/runs/48707808744/job/149723394570` |
| `Android JNI (cargo-ndk) & Gradle Debug APK Build` | **PASS** (3m17s) | `https://github.com/choko510/aiagent-md/actions/runs/48707808744/job/149723394739` |
| `Rust Core & Desktop Linux Tests / Clippy / Release Check` | **PASS** (2m24s) | `https://github.com/choko510/aiagent-md/actions/runs/48707808744/job/149723394257` |
| `Rust egui 12 UI crates test, clippy & Linux build check` | **PASS** (4m44s) | `https://github.com/choko510/aiagent-md/actions/runs/48707799507/job/149723359467` |
| `React-free Guard & Rust WASM Clippy` | **PASS** (48s) | `https://github.com/choko510/aiagent-md/actions/runs/48707799507/job/149723359459` |
| `Docker WASM Builder Artifact Check (Dockerfile.rust-web)` | **PASS** (1m9s) | `https://github.com/choko510/aiagent-md/actions/runs/48707808744/job/149723394705` |
| `Clean Self-hosting Docker Smoke` | **PASS** (3m59s) | `https://github.com/choko510/aiagent-md/actions/runs/48707808744/job/149723394594` |
| `Isolated PR #168 + PR #169 Real-Docker Integration` | **PASS** (6m37s) | `https://github.com/choko510/aiagent-md/actions/runs/48707808744/job/149723394765` |
| `Docker-first Lint, Unit, Security & PG16 Integration` | **PASS** (1m4s) | `https://github.com/choko510/aiagent-md/actions/runs/48707808867/job/149723405843` |
| `Docker Cross-Build Verification (linux/arm64, no-push)` | **PASS** (2m14s) | `https://github.com/choko510/aiagent-md/actions/runs/48707808867/job/149723405875` |
| `Docker Compose, Seccomp & Installer Validation` | **PASS** (8s) | `https://github.com/choko510/aiagent-md/actions/runs/48707808867/job/149723405524` |
| `static-contracts` (`audit/muse/validate_spec_migration.py`) | **PASS** (9s) | `https://github.com/choko510/aiagent-md/actions/runs/48707808741/job/149723287679` |
| `Static checks and change scope` | **PASS** (22s) | `https://github.com/choko510/aiagent-md/actions/runs/48707808844/job/149723401135` |
| `integration (py3.12/3.13, core/e2e)`, `cell-and-compose`, `compose-isolation`, `runtime-faults`, `offline` | **ALL PASS** | PR #173 run `48707808844` / `48707808813` |
| `windows-device-e2e` (`test_windows_rust_dpapi_client_to_python_gateway` passed in 6.56s; release guard regex updated in R10 commit) | **RE-VERIFIED ON FINAL SHA** | `https://github.com/choko510/aiagent-md/actions/runs/48707808765/job/149723289157` |

## 5. External Gates Not Run in Sandbox / CI (`NOT_RUN` / `BLOCKED_EXTERNAL`)

- **Physical Windows 11 Desktop Interactive E2E**: Real Named Pipe UI↔Agent session, tray/background UX, HKCU login autostart, UAC/Lock-screen/RDP disconnect live verification, UI startup/RSS/p95 frame latency benchmark (`BLOCKED_EXTERNAL` — no physical Windows 11 desktop host in sandbox).
- **Authenticode / EV Code Signing & SmartScreen**: Unified Windows package is explicitly tagged `UNSIGNED_LOCAL_TEST_ONLY` (`BLOCKED_EXTERNAL` — no signing certificate/HSM in sandbox).
- **Physical Android / iOS Device Testing & App Store / Play Store Signing**: Android APK builds in CI; iOS Xcode/macOS physical signing & device E2E are `NOT_RUN` / `BLOCKED_EXTERNAL`.
- **60-Minute Production Soak & Real Cloudflare Tunnel Live Test**: `NOT_RUN` / `BLOCKED_EXTERNAL`.
## R11 Addendum — Real-Binary Windows E2E, iOS XCFramework & Updated Artifact Sizes (`d7c8fb7c`)

- **Platform Isolation (`verify-platform-isolation.py`)**: **8/8 PASS** (`leaked=[]`, `missing=[]`).
- **Web WASM (`client_app_web.wasm` pre-bindgen vs R0)**: `5,131,070` B raw (`+40,019` B, `+0.786%` — **PASS**) / `1,204,352` B gzip (`+7,150` B, `+0.597%` — **PASS**); post-bindgen `client_app_web_bg.wasm`: `4,300,394` B raw / `1,011,008` B gzip.
- **Linux Desktop (`client-app-desktop` release)**: `23,343,328` B (`+394,384` B, `+1.72%`).
- **Windows Unified Package (CI `48729441126`)**: `aiagent.exe` `12,975,104` B, `aiagent-device.exe` `9,954,304` B, `aiagent-windows-x86_64.zip` `9,874,804` B; **Real-Binary Windows Product E2E PASS**.
- **iOS XCFramework & Unsigned Simulator (CI `48727757719`)**: `ClientAppIosFFI.xcframework` `112,072,755` B (`aarch64-apple-ios` `56,008,144` B + `aarch64-apple-ios-sim` `56,040,232` B) — **PASS**.
- **60-Minute Chromium Soak (`r11/soak-60m.json`)**: `NOT_RUN` (`BLOCKED_EXTERNAL` due to sandbox Chromium `URLBlocklist` on `127.0.0.1`/`localhost`).
