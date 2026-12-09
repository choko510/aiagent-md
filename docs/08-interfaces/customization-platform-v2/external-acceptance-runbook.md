# External Acceptance Runbook — AI Customization Platform 2.0

This runbook lists every gate marked `BLOCKED_EXTERNAL` in `acceptance-ledger.json` for PR `#171` (Final Code HEAD `9c7c5c48dad4eb9d12e240dfb2fa696073ee43ed`).

## 1. Physical Windows 11 Desktop (`client-app-desktop`)
1. On Windows 11 (x86_64/ARM64), checkout `integration/customization-platform-v2` (`9c7c5c48dad4eb9d12e240dfb2fa696073ee43ed`).
2. Run `cargo build --release -p client-app-desktop --locked`.
3. Launch with a live backend URL (`--server https://<host>`), open Studio 2.0, verify:
   - All 6 reference extensions render simultaneously across slots with Theme Engine v2 (`Dark`, `Light`, `Warm Light`, `Auto`, High Contrast).
   - Japanese IME composition, DPI scaling (125%/150%/200%), and `Enter` vs `Shift+Enter` behave without premature submit.
   - Safe Mode button (`ProtectedShellTokens` styling), Extension Bisect, and LKG rollback work interactively.

## 2. Physical Android Device (`client-app-android`)
1. On an Android build host with Android SDK + NDK `30.0.16248370`, run `cargo ndk -t arm64-v8a build --release -p client-app-android --locked` and assemble the APK via Gradle.
2. Install on a physical Android device (API 33+), verify:
   - Touch targets `>= 48dp`, left vertical Space rail, Safe Area insets, and `mobile.bottom_navigation` / `workspace.panels` adaptive rendering.
   - Protected Trusted Shell bar (`--aiagent-protected-*`) remains non-hideable and above extensions.
   - Backgrounding wipes sensitive frames and Logout resets `customization_v2` state cleanly.

## 3. macOS / Xcode / iOS Simulator & Physical iOS Device (`client-app-ios`)
1. On macOS with Xcode 16+, build the XCFramework (`cargo build --target aarch64-apple-ios --release -p client-app-ios --locked` + `include/client_app_ios.h`).
2. Run on iOS Simulator and physical iPhone (iOS 17+), verify:
   - `WKWebView` mounts `#v8-customization-v2-host` with `applyInitialThemeV2Cssom()` and zero inline `<style id="rust-theme-v2-tokens">`.
   - Touch targets `>= 44pt`, Japanese IME grace window, Safe Area insets, and `LogoutAndPurge` wipe.

## 4. Docker Compose Full-Stack Integration (`#169` + `#171`)
1. On a Docker-enabled host, merge `#169` (`integration/docker-first-selfhosting`) + `#171` (`integration/customization-platform-v2`), resolving the 2-line `app.py` router mount.
2. Run `docker compose up --build`, execute migration `0066`, and run `pytest -m pg tests/test_ui_customization_v2_migration_pg.py` against the containerized PostgreSQL 15 instance.
3. Confirm `app.state.ui_v2_capability_services` and `app.state.ui_v2_studio_invoker` are wired to live production adapters when enabling LLM Studio generation and live capability execution.

## 5. 60-Minute Dedicated-Host Soak & Store Review
1. Run a 60-minute soak test on a dedicated host with 20 active extensions + 50/s event bursts + SSE streaming; verify bounded memory, frame p95 `< 16.6ms`, and watchdog global cap `<= 30 updates/sec`.
2. Submit signed builds for Apple App Store and Google Play Store review (external store approval gate).
