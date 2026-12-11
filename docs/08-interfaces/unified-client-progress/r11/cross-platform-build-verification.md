# R11-08 Cross-Platform Build & Isolation Verification

- **Platform Isolation (`verify-platform-isolation.py`)**: **8 / 8 targets PASS** (`leaked=[]`, `missing=[]`).
- **Verified CI Runs**:
  - `Rust-first / Mobile Client CI` (`workflow_dispatch`, `run_windows_and_ios=true`), Run `48727757719` (`https://github.com/choko510/aiagent-md/actions/runs/48727757719`, **8 / 8 jobs PASS**):
    - **Web WASM**: `Web Rust/WASM Build, Real PG15+Chromium Full-UI E2E & CUI-T18 Audit` (`4m47s`, **PASS**), `Docker WASM Builder Artifact Check` (`57s`, **PASS**).
    - **Android**: `Android JNI (cargo-ndk) & Gradle Debug APK Build` (`2m44s`, **PASS**).
    - **iOS**: `iOS C-FFI Check & Unsigned XCFramework / Simulator Build` (`2m0s`, **PASS**; fixed duplicate `module.modulemap` in `project.pbxproj`, pinned `ARCHS=arm64` in `build-ios-xcframework.sh`, and registered `AttachmentStagingStore.swift`).
    - **Linux Desktop**: `Rust Core & Desktop Linux Tests / Clippy / Release Check` (`2m39s`, **PASS**).
    - **Windows Release**: `Windows Release Build & Unified Unsigned Packaging` (`3m43s`, **PASS**).
    - **Docker Self-Hosting**: `Clean Self-hosting Docker Smoke` (`3m48s`, **PASS**) and `Isolated PR #168 + PR #169 Real-Docker Integration` (`8m9s`, **PASS**).
  - `AI-06 Device Windows Rust and Tauri`, Run `48729441126` (**3 / 3 jobs PASS**): includes Windows x86_64 release + Windows ARM64 (`aarch64-pc-windows-msvc`) clippy + Real-Binary Windows Product E2E.
