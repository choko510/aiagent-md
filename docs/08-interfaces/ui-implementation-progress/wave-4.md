# UI Wave 4 進捗・証拠台帳 — Cross-Platform Packaging / Mobile Web / 10k Virtualization / Additive CI

- **統合ブランチ**: `integration/ui-wave4-cross-platform`
- **Base Branch / SHA**: `integration/ui-wave3-customization` (`2bbb90ad6b5b85f95ad4977376c15274700602da`, PR [#165](https://github.com/choko510/aiagent-md/pull/165) — 7/7 CI PASS)
- **コード確定 SHA**: `476b7696d15eeeebfc71fc0f546c5844c019f197` (最終統合独立レビュー `VERDICT: ACCEPT`, 0 P0 / 0 P1 / 2 P2 non-blocking)
- **DB Migration 状態**: `0001`–`0052` 不変、`0053_ui_spaces_v8` (Wave 2) + `0054_ui_customization_releases` (Wave 3) 追加のみ、`APP_SCHEMA_VERSION = 54`
- **Wave 4 判定**: **`UI_WAVE4_WITH_EXTERNAL_GATES`** (ローカル全検証 + 累積最終 Draft PR [#166](https://github.com/choko510/aiagent-md/pull/166) GitHub Actions CI **12/12 PASS**。外部依存プラットフォームおよび Wave 5 は `PARKED_EXTERNAL` / `EXCLUDED_BY_SCOPE` として誠実分離)

## 1. ワークストリーム受入状況

| ID | Branch | 受入 SHA | 独立 Review | Repair Rounds | 状態 | 主な成果物 |
|---|---|---|---|---|---|---|
| UI4-A | `feat/ui4-a-windows-packaging` | `9ef70c874e2e0c1bbd9ab65f27ab0a439abddb88` | `ACCEPT` (0 P0, 0 P1) | 1 | `EXPERIMENTAL` | `client-transport` (純 Rust std GET + bounded SSE + revocationEpoch), `client-app-desktop` (`eframe 0.38.0` `glow` 限定・Read-Only・Trusted Shell Bar), `package-windows.ps1`, 5試行 Windows ベンチ (`evidence/wave4/bench_windows_wave4.json`) |
| UI4-B | `feat/ui4-b-mobile-policy-audit` | `51ef384afba0197a7ac32d720afb6319508a4a28` | `ACCEPT` (0 P0, 0 P1) | 0 | `PASS` | `spaces-v8-mobile.css`, `SpacesV8App.tsx` safe-area/touch/ARIA, `test_ui_wave4_mobile_and_policy_e2e.py` (4 viewport 溢れゼロ, CDP 日本語 IME, CUI-T18 WASM 排除監査), `evidence/wave4/wave4-mobile-policy-audit.md` |
| UI4-C | `feat/ui4-c-web-perf-ci` | `ce1292410055c1eb2b52739a226ea9246576e654` | `ACCEPT` (0 P0, 0 P1) | 0 | `PASS` | `VirtualizedMessageList.tsx` (10k 可変長仮想化 + 55Hz Coalescing Queue), `MessageFeed.tsx`, `.github/workflows/ui-spaces-v8.yml`, 5試行 Web ベンチ (`evidence/wave4/bench_web_wave4.json`), UI 比較スクリーンショット 4枚 |
| Integration Hardening | `integration/ui-wave4-cross-platform` | `476b7696d15eeeebfc71fc0f546c5844c019f197` | `ACCEPT` (0 P0, 0 P1, 2 P2) | 1 (post-merge) | `PASS` | `Ctrl+Alt+Shift+R` 時の `studioThemeReconciled` 即時クリア、`.v8-app .safe-md` ダークテーマコントラスト修正、Web 5試行ベンチ・スクリーンショット再取得、`bench_windows_wave4.py` ruff 準拠 |

## 2. プラットフォーム別 準備状況・非詐称ステータス

| プラットフォーム / 機能 | ステータス | 根拠・制約 |
|---|---|---|
| **Web Desktop (React DOM + Vite)** | `PASS` | 実 headless Chromium + 実 FastAPI (`Spaces V8` + `Studio Tier 0/1`) + 10k 仮想スクロール + 55Hz 結合 + E2E 全通過 |
| **Mobile Web (`360x800` / `390x844` / `844x390` / `768x1024`)** | `PASS` | 4 viewport × 画面遷移で `scrollWidth <= clientWidth`、`>= 44px` タッチターゲット、safe-area、CDP 日本語 IME 誤送信防止、ARIA/`Escape` 検証済み |
| **Windows Native (`Rust egui + glow`)** | `EXPERIMENTAL` | Read-Only 実験プレビュー（`client-app-desktop.exe` `8,846,848` bytes + `SHA256SUMS.txt` + `SBOM.json`、`cargo test 31 passed`、5試行ベンチ済）。承認・書込は Trusted Web UI 経由のみ許可（Authenticode 署名は `PARKED_EXTERNAL`、Rust クライアントは任意・実験枠） |
| **Windows Native (`wgpu`)** | `FAIL_MEMORY_AND_SCROLL_WAVE0` | Wave 0 実測でメモリ・10k スクロール・描画要件未達のため除外継続 |
| **iOS Native / Simulator** | `PARKED_EXTERNAL` | Windows 11 ホストに macOS / `xcodebuild` / Apple 署名環境不在のため未ビルド・未検証 |
| **Android Native Physical Device** | `PARKED_EXTERNAL` | `adb devices` 接続実機 `0` 台・署名 keystore 不在のため実機未検証 |
| **Wave 5 (`wasm32` 動的拡張 / raw MCP `ui://` / 公開カタログ)** | `EXCLUDED_BY_SCOPE` / `NOT_RUN` | スコープ外・禁止。`rustup` `wasm32-unknown-unknown` / `trunk` / `wasm-pack` 未導入、`web/dist`・依存に WASM ランタイム不在、API は `403 WASM_DISABLED_WAVE5` で fail-closed（CUI-T18） |

## 3. 5試行実測ベンチマーク要約

### 3.1 Web UI (React DOM / Chromium `1440x900`, [`bench_web_wave4.json`](./evidence/wave4/bench_web_wave4.json))
- **P09 Vite ビルド (`assetCount=24`)**: JS `793,731 B` (`242,440 B` gzip)、CSS `94,651 B` (`16,967 B` gzip)、合計 `888,843 B` (`259,707 B` gzip)
- **P01 起動時間 (5試行 median)**: `coldLaunchToAuthGateMs = 524.118 ms`、`authGateReadyMs = 376.283 ms`、`domContentLoadedMs = 30.4 ms`、`firstPaintMs = 64.0 ms`、`fcpMs = 64.0 ms`
- **P02/P03 メモリ & 3s Idle CPU (5試行 median)**: `cdpJsHeapUsedMib = 4.918 MiB`、`cdpDomNodes = 274.0`、`osPrivateMib = 110.719 MiB`、`osWorkingSetMib = 277.355 MiB`、`idleCpuSystemPct = 0.0 %` (max `0.032 %`)
- **P11 10,000件可変長仮想スクロール (5試行 median)**: `frameP95Ms = 16.7 ms` (max `16.8 ms`)、`.v8-msg` DOM 上限 `18.0`、`prependSyntheticMessages(25)` 時 `anchorDriftPx = 0.28125 px` (5/5 試行)
- **P12 55Hz ストリーミング結合 (5試行 median)**: `frameP95Ms = 16.7 ms`、`droppedFramesOver33Ms = 0.0`、`commitsPerSec = 41.63`、`maxObservedLen = 1.0` (cap `32`)

### 3.2 Windows Native Preview (`client-app-desktop.exe` `egui` + `glow`, [`bench_windows_wave4.json`](./evidence/wave4/bench_windows_wave4.json))
> 注意: `N = 5` (`< 100`) のため p95 起動時間は未算出とし、median / min–max / raw 値を記録。

- **P11 バイナリサイズ**: `8,846,848` bytes (`8.847 MB` / `8.437 MiB`)
- **P01 Idle RAM / CPU (5試行 median)**: `idle_ram_uss_mib = 57.629 MiB` (min `57.512`–max `58.016`)、`private_commit_mib = 120.797 MiB`、`idle_cpu_pct = 0.0 %`
- **P02 Cold Start / First Paint (5試行 median)**: `cold_start_ms = 297.447 ms` (raw `[3289.705, 300.819, 284.616, 293.668, 297.447]`)、`first_paint_ms = 170.205 ms` (min `162.626`–max `175.103`)
- **P03/P05/P06 10,000件仮想スクロール (5試行 median)**: `scroll_10k_p95_ms = 17.076 ms` (min `16.903`–max `17.345`)、`update_cpu_p95_ms = 1.052 ms`、同時描画上限 `14` 件、アンカー保持 `5/5` 試行 `true`

## 4. UI 比較スクリーンショット (`476b7696` 再取得・実視確認済み)
- Desktop Home & Pinned Flyout (`1440x900`, `56,548` B): [`v8_desktop_home.png`](./evidence/wave4/screenshots/v8_desktop_home.png)
- Desktop Space, IR Surface & Right Panel (`1440x900`, `97,482` B): [`v8_desktop_space_panel.png`](./evidence/wave4/screenshots/v8_desktop_space_panel.png)
- Desktop Customization Studio & PreviewSandbox (`1440x900`, `166,637` B): [`v8_desktop_studio_preview.png`](./evidence/wave4/screenshots/v8_desktop_studio_preview.png)
- Mobile Space View (`390x844`, `36,597` B, `noHorizontalOverflow: true`): [`v8_mobile_390x844.png`](./evidence/wave4/screenshots/v8_mobile_390x844.png)

## 5. 統合ローカル検証結果 (`476b7696d15eeeebfc71fc0f546c5844c019f197`)
- `npm --prefix web run check && npm --prefix web run build`: **PASS** (`88 modules`, `953ms`)
- `node web/src/ui-engine/validator.parity.mjs`: **PASS** (`groups=9 adversarialAssertions=41`)
- `uv run --directory backend python tools/gen_contracts.py --check`: **PASS**
- `uv run --directory backend ruff format --check` & `ruff check`: **PASS** (`19 files already formatted`, `All checks passed!`)
- `uv run --directory backend mypy packages/domain/src packages/core/src packages/api/src`: **PASS** (`Success: no issues found in 54 source files`)
- `python audit/cross-contract/check_python_first.py`: **PASS** (`triggered=75 ledger=76 A=39 B=33 C=9`, `STATIC ONLY`)
- `cargo test --workspace --manifest-path client-ui-rs/Cargo.toml`: **PASS** (`31 passed, 0 failed`: `client_app_desktop` 5 + `client_render_egui` 4 + `client_theme` 6 + `client_transport` 8 + `client_ui_model` 8)
- `cargo clippy --workspace --all-targets --manifest-path client-ui-rs/Cargo.toml -- -D warnings`: **PASS** (0 warnings)
- `pwsh -File client-ui-rs/scripts/package-windows.ps1`: **PASS** (`8,846,848` B `.exe` + `SHA256SUMS.txt` + `SBOM.json`)
- `uv run --directory backend pytest -v -rs ...` (UI Backend + Wave 2/3/4 Playwright E2E 統合): **39 passed, 5 skipped (`AIAGENT_TEST_PG_URL not set`), 0 failed in 43.38s**（ローカル未設定のため PG 5件はスキップ。最終累積 Draft PR 上の GitHub Actions `postgres:16` で実行検証する）

## 6. 最終累積 Draft PR & GitHub Actions CI
- **Draft PR**: [#166](https://github.com/choko510/aiagent-md/pull/166) (`integration/ui-wave4-cross-platform` -> `main`, code SHA `476b7696d15eeeebfc71fc0f546c5844c019f197`, CI 検証 SHA `ee6326ae46e7ff99d26dcb8f44f34ee904fac932`)
- **GitHub Actions CI (`12 / 12 PASS`)**:
  - `backend.yml` / `Static checks and change scope`: **PASS** (`19s`)
  - `backend.yml` / `integration (py3.12, core)`: **PASS** (`4m13s`, PostgreSQL 16 `0001`–`0054`)
  - `backend.yml` / `integration (py3.12, e2e)`: **PASS** (`4m49s`)
  - `backend.yml` / `integration (py3.13, core)`: **PASS** (`3m49s`, PostgreSQL 16 `0001`–`0054`)
  - `backend.yml` / `integration (py3.13, e2e)`: **PASS** (`4m28s`)
  - `backend.yml` / `runtime-faults`: **PASS** (`3m24s`)
  - `backend.yml` / `cell-and-compose`: **PASS** (`3m3s`)
  - `backend.yml` / `compose-isolation`: **PASS** (`5m32s`)
  - `static-contracts`: **PASS** (`10s`)
  - `ui-spaces-v8.yml` / `Web UI typecheck, Vite build & IR validator parity`: **PASS** (`21s`)
  - `ui-spaces-v8.yml` / `Rust egui workspace test, clippy & Linux build check`: **PASS** (`4m36s`)
  - `ui-spaces-v8.yml` / `Rust egui Windows release & packaging smoke`: **PASS** (`4m37s`)
