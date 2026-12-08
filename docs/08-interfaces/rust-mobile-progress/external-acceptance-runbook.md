# External Acceptance & Release Runbook (Post-R8)

This runbook lists the **strictly external** verification, signing, and distribution gates that cannot be executed inside an unprivileged Linux x86_64 sandbox (no macOS Xcode, no iOS Simulator/device, no Android Emulator/KVM, no Windows GUI host, no release signing certificates, and no 60-minute continuous sandbox execution window).

Every item below has its implementation code, unit/contract harnesses, and Linux-verifiable checks completed in R0–R8. Only execution on the target OS/device or signing infrastructure remains.

## 1. Windows Native GUI & Packaging Acceptance (Windows 11 x64 Host)

- **Prerequisites**: Windows 11 x64, MSVC toolchain, GitHub Actions `workflow_dispatch` with `run_windows_release: true` (or local Windows host).
- **Commands**:
  ```powershell
  cd client-ui-rs
  cargo test --workspace --locked
  cargo build -p client-app-desktop --release --locked
  .\scripts\package-windows.ps1
  ```
- **Manual / GUI Checks**:
  1. Launch packaged `client-app-desktop.exe` against a real PG15 Backend (HTTPS or explicit loopback dev).
  2. Verify Japanese IME composition (MS-IME: `にほんご` -> conversion -> commit) in composer and thread reply input without caret jump or dropped characters.
  3. Verify clipboard paste/copy, drag-and-drop file attachment upload (3-step multimodal), SSE streaming updates during typing, and Windows Credential Manager (`SecretStore`) persistence + logout wipe.
  4. Verify Dark / Light / Warm Light theme switching and window resize/DPI scaling (100%, 150%, 200%).
  5. Code-sign MSI/EXE with production Authenticode certificate before distribution.

## 2. macOS / iOS Xcode Build, Simulator & Real Device Acceptance (macOS 15 + Xcode 16)

- **Prerequisites**: macOS 15 Apple Silicon host, Xcode 16+, iOS Simulator runtime, Apple Developer signing identity (for device/TestFlight).
- **Commands**:
  ```bash
  cd client-ui-rs
  ./scripts/build-ios-xcframework.sh
  # Open / build client-ui-rs/ios/ Xcode project targeting iOS Simulator and iOS Device
  xcodebuild test -project ios/AiAgentMobile.xcodeproj -scheme AiAgentMobile -destination 'platform=iOS Simulator,name=iPhone 16'
  ```
- **Manual / Simulator / Device Checks**:
  1. Verify XCFramework links cleanly (`aarch64-apple-ios` + `aarch64-apple-ios-sim`) with zero undefined symbols against `include/client_app_ios.h`.
  2. Verify real `URLSession` HTTPS/TLS connection, Keychain (`kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly`) token storage, and `invalidateAndCancel()` + Keychain wipe on logout / 401.
  3. Verify origin switch `A -> B -> A` while SSE is active (zero stale message/session bleed).
  4. Verify incremental WKWebView DOM patching preserves Japanese IME composition, caret, selection, and scroll position during live SSE streaming.
  5. Verify UIDocumentPicker / PHPicker file attachment (including 10–25 MiB file) streams via chunked upload without >4 MiB Base64 JSON blowup or memory spike.
  6. Verify app backgrounding immediately tears down SSE/Observe WS and wipes in-memory Observe frames; foreground resume enforces re-auth/snapshot resync.
  7. Archive, sign with App Store / TestFlight provisioning profile, and upload via `xcodebuild -exportArchive`.

## 3. Android Emulator / Real Device E2E & Release Signing (Linux/macOS with KVM or Physical Device)

- **Prerequisites**: Android Emulator (API 34+) or physical Android device (`adb devices`), release keystore (`.jks`) for signed AAB/APK.
- **Commands**:
  ```bash
  cd client-ui-rs
  ./scripts/build-android-apk.sh
  adb install -r android/app/build/outputs/apk/debug/app-debug.apk
  ```
- **Manual / Device Checks**:
  1. Launch app on Android API 34+ device/emulator against real PG15 Backend.
  2. Verify Gboard Japanese IME composition (`へんかん` -> commit) while live SSE streaming patches `#v8-message-list` (composer `#v8-input` untouched).
  3. Verify SAF document picker (`ContentResolver.openInputStream`) uploads 10–25 MiB file in chunks with flat JVM heap (no full-file byte array allocation).
  4. Verify Android Keystore / EncryptedSharedPreferences token persistence and immediate purge on logout / 401.
  5. Verify background lifecycle (`onStop`) disconnects SSE/Observe and wipes frames; foreground (`onStart`) resyncs cleanly.
  6. Build signed release AAB (`./gradlew bundleRelease`) with production keystore and verify with `apksigner verify`.

## 4. Formal 60-Minute Continuous Web Soak Gate

- **Prerequisites**: Dedicated CI runner or staging host with >= 65 min wall-clock budget, PG15 + Chromium Headless Shell.
- **Command**:
  ```bash
  AIAGENT_RUST_WEB_DIST_DIR=client-ui-rs/crates/client-app-web/dist \
  AIAGENT_SOAK_DURATION_SECONDS=3600 \
  backend/.venv/bin/pytest backend/tests/test_rust_web_scale_and_soak_pg.py -k soak -s
  ```
- **Acceptance Criteria**:
  - `actual_duration_seconds >= 3600`
  - Zero uncaught JS/WASM exceptions or browser disconnects
  - Flat DOM node count, flat listener count (1 root bind), bounded JS heap and WASM linear memory slope over 60 minutes.

## 5. Post-PR #162 Merge Rebase Checklist

1. After PR #162 (`integration/be-wave9-final`) merges into `main`, rebase PR #166 and PR #168 onto `main`.
2. Renumber PR #166's 3 UI migrations (`0053`–`0055`) to `0063`–`0065` and set `APP_SCHEMA_VERSION=65`.
3. Keep `build_completion_router`, `build_ui_spaces_router`, and `build_ui_customization_router` registered together in `backend/packages/api/src/aiagent_api/app.py`.
4. Re-run full Backend + Rust/WASM + Native + Android + iOS contract test suites before marking PR #168 ready for review.
