# aiagent-md — Rust-first / Mobile Productization Campaign 台帳 (R0 – R7)

- **Repository**: `choko510/aiagent-md`
- **基準 `origin/main` SHA**: `9665cdcc4337afbf6ab425970a7fbdc2769b0282` (`APP_SCHEMA_VERSION=52`)
- **基準 PR #166 (`integration/ui-wave4-cross-platform`)**: `44f3d7b3a1ef368385d1de4ae8fd12d818ef1bf6` (Draft OPEN, `APP_SCHEMA_VERSION=55`, CI 13/13 PASS)
- **並行 PR #162 (`integration/be-wave9-final`)**: `d2c8627339c9c9faaf03afc3f953b6da55938b6a` (Draft OPEN, `APP_SCHEMA_VERSION=62`, `0053`–`0055` 番号衝突あり、無断取込禁止)
- **承認済み UX 基準 (`spaces-v8.html`)**: SHA-256 `5e90de33d7da4030f54fbedd08e4f3e0589060ecf12b2d9651707adc9fd4e5b1`, blob `1477d026e6f3f2b70421cb970c5f6e785033d606`
- **方針**: R0 → R7 を自律実行。React は互換・緊急復旧用として維持しつつ、Rust-first 共通クライアントを Windows / Web / Android / iOS 向けに製品実装する。既存 UI Wave 5（動的 WASM 拡張）とは別キャンペーン。

## フェーズ進捗

| R | 累積統合ブランチ | 親 SHA | 受入 HEAD | 状態 | 概要 |
|---|---|---|---|---|---|
| R0 | `integration/rust-mobile-r0-feasibility` | `44f3d7b3a1ef368385d1de4ae8fd12d818ef1bf6` | `1693a04` | `PASS` | 現行棚卸し、egui 0.38.0 ソース精読、WASM/Android PoC 実ビルド、Provisional Renderer ADR、PR #162 衝突計画 |
| R1 | `integration/rust-mobile-r1-core` | `1693a04` | `93558b2` | `PASS` | 共有 `client-core` / 製品 `client-transport` (TLS/Auth/SSE/WS/Idempotency) / `client-view-model` |
| R2 | `integration/rust-mobile-r2-windows` | `93558b2` | `29e7029` | `PASS` | Windows `egui/glow` 製品クライアント（read-only 脱却、実チャット/Studio/Observe/パッケージ） |
| R3 | `integration/rust-mobile-r3-web` | `b19f4b4` | `594e250` | `PASS` | Web Rust/WASM DOM 主系実装（独立ルート・feature flag、CUI-T18 分離、classic fallback） |
| R4 | `integration/rust-mobile-r4-mobile` | `d86abee` | `808f6e6` | `PASS` | Android (Gradle/JNI/ローカルバンドル WebView/debug APK) & iOS (Xcode/Swift/C-FFI/ローカルバンドル WebView) |
| R5 | `integration/rust-mobile-r5-final` | `025f44a` | `ac3be36` | `PASS` | 共通化監査、性能実測、CI/セキュリティ監査、最終累積 Draft PR #168 |
| R6 | `integration/rust-mobile-r5-final` (PR #168) | `ac3be36` | `575ad70` | `PASS` | 共有 `client-runtime`、Web 実通信+実 PG/Chromium E2E、Android 実 Gradle APK、iOS 実通信ワーカー、CI 15/15 PASS |
| R7 | `integration/rust-mobile-r5-final` (PR #168) | `575ad70` | *(finalizing)* | `PASS` | iOS `URLSession` Adapter + ネイティブ認証 + FFI 寿命安全、Android ネイティブ認証 + 14 Action 三者整合 + 差分 DOM/IME + 実 SAF 3-step Upload + APK 実ビルド、Web フル UI 10 フロー実 PG15+Chromium E2E + 実性能 + CUI-T18 構造化監査 + CI ゲート化、Native Runtime 実 PG15 ハーネス |

## R8 — Final Product Hardening & Executable Acceptance

- **Status**: `PASS_WITH_EXTERNAL_GATES` (14/14 implementation & Linux-executable gates `PASS`; 6/6 target-OS/device/signing/60-min soak gates `PARKED_EXTERNAL`)
- **Summary**: See `r8.md`, `target-gates.md`, `product-reachability.md`, `runtime-unification.md`, `backend-162-compatibility.md`, and `external-acceptance-runbook.md`.
- **Key Metrics**: 166/166 workspace tests PASS, 0 clippy warnings, 16/16 Web PG15+Chromium E2E flows PASS, 10,000-message PG15 history PASS, 50Hz/100Hz SSE stress PASS, 91.46s local soak (`PARTIAL_LOCAL_SOAK`), iOS 30/30 isolation + 6/6 PG15 contract PASS, Android 14/14 PG15 contract + APK `21,312,320 B` PASS, Desktop `ProductBridge` 12/12 PG15 PASS.
