# UI Wave 4 進捗・証拠台帳 — Cross-Platform Packaging / Mobile Web / 10k Virtualization / Additive CI

- **統合ブランチ**: `integration/ui-wave4-cross-platform`
- **Base Branch / SHA**: `integration/ui-wave3-customization` (`2bbb90ad6b5b85f95ad4977376c15274700602da`, PR [#165](https://github.com/choko510/aiagent-md/pull/165) — 7/7 CI PASS)
- **初期 Wave 4 コード SHA**: `476b7696d15eeeebfc71fc0f546c5844c019f197` (初期統合 `ACCEPT`, PR #166 初期 CI `25ec0eafacc64bee6e4375ac3fb0caac01340482`)
- **レビュー是正後コード確定 SHA**: `caa87295d15de618ae65b9c4fcad2b74edb8ed62` (最終統合独立レビュー `VERDICT: ACCEPT`, 0 P0 / 0 P1 / 3 P2 non-blocking)
- **DB Migration 状態**: `0001`–`0054` 不変、`0055_ui_chat_runtime_and_cursor` 追加のみ（後方互換の加法変更、`APP_SCHEMA_VERSION = 55`）
- **Wave 4 判定**: **`UI_WAVE4_WITH_EXTERNAL_GATES`** (ローカル全検証 + 最終累積 Draft PR [#166](https://github.com/choko510/aiagent-md/pull/166) 是正済みコミット `98004040cc7ad6a05fdaac29809a774a71fb37c9` 上で GitHub Actions CI **13/13 PASS**（PostgreSQL 16 + Playwright E2E + Conformance + Compose Isolation 含む）。外部依存プラットフォームおよび Wave 5 は `PARKED_EXTERNAL` / `EXCLUDED_BY_SCOPE` として誠実分離)

## 1. ワークストリーム受入状況

| ID | Branch | 受入 SHA | 独立 Review | Repair Rounds | 状態 | 主な成果物 |
|---|---|---|---|---|---|---|
| UI4-A | `feat/ui4-a-windows-packaging` | `9ef70c874e2e0c1bbd9ab65f27ab0a439abddb88` | `ACCEPT` (0 P0, 0 P1) | 1 | `EXPERIMENTAL` | `client-transport` (純 Rust std GET + bounded SSE + revocationEpoch), `client-app-desktop` (`eframe 0.38.0` `glow` 限定・Read-Only・Trusted Shell Bar), `package-windows.ps1`, 5試行 Windows ベンチ (`evidence/wave4/bench_windows_wave4.json`) |
| UI4-B | `feat/ui4-b-mobile-policy-audit` | `51ef384afba0197a7ac32d720afb6319508a4a28` | `ACCEPT` (0 P0, 0 P1) | 0 | `PASS` | `spaces-v8-mobile.css`, `SpacesV8App.tsx` safe-area/touch/ARIA, `test_ui_wave4_mobile_and_policy_e2e.py` (4 viewport 溢れゼロ, CDP 日本語 IME, CUI-T18 WASM 排除監査), `evidence/wave4/wave4-mobile-policy-audit.md` |
| UI4-C | `feat/ui4-c-web-perf-ci` | `ce1292410055c1eb2b52739a226ea9246576e654` | `ACCEPT` (0 P0, 0 P1) | 0 | `PASS` | `VirtualizedMessageList.tsx` (10k 可変長仮想化 + 55Hz Coalescing Queue), `MessageFeed.tsx`, `.github/workflows/ui-spaces-v8.yml`, 5試行 Web ベンチ (`evidence/wave4/bench_web_wave4.json`), UI 比較スクリーンショット 4枚 |
| Integration Hardening | `integration/ui-wave4-cross-platform` | `476b7696d15eeeebfc71fc0f546c5844c019f197` | `ACCEPT` (0 P0, 0 P1, 2 P2) | 1 (post-merge) | `PASS` | `Ctrl+Alt+Shift+R` 時の `studioThemeReconciled` 即時クリア、`.v8-app .safe-md` ダークテーマコントラスト修正、Web 5試行ベンチ・スクリーンショット再取得、`bench_windows_wave4.py` ruff 準拠 |
| P1/P2 Migration `0055` | `integration/ui-wave4-cross-platform` | `d8dad0fb6c453fddf8a3139c17882ecb81edfcdf` | Integration Reviewed (`ACCEPT`) | 0 | `PASS` | `0055_ui_chat_runtime_and_cursor.{up,down}.sql`（`reply_to_message_id`, `delivery_status`, `updated_at`, 一意/カーソル Index, RLS/GRANT、`APP_SCHEMA_VERSION = 55`、`0001`–`0054` 不変） |
| FIX-B (P1-02) | `fix/p1-02-studio-llm` (統合済 `50ff868`) | `7b1ac16ca557956f139cedd39bbfb016d09a7023` | `ACCEPT` (0 P0, 0 P1) | 1 | `PASS` | AI Studio `model.studio_complete` Gateway RPC 接続、実バリデータ最大3回有界修復、厳格JSON検証、コスト/サイズ/時間上限、WASM/不正JSON fail-closed、誠実 `template` バッジ、PG RPC 試験 |
| FIX-A (P1-01) | `fix/p1-01-chat-runtime` (統合済 `eebaf6e`) | `54c5e9ba0a9d0c131bba17dce12b84fea3fce7eb` | `ACCEPT` (0 P0, 0 P1) | 1 | `PASS` | 個人/チャンネル/スレッド実 Task/Run 実行、単一TX保存、有界履歴・秘密リダクション、添付所有権・Multimodal接続、SSE不透明カーソル/複数Run重複排除、リロード復旧、`role != user` 403防壁 & `studio-reply` |
| FIX-C (P1-03 / P2-1) | `fix/p1-03-cursor-pagination` (統合済 `aa160f7`) | `1db8a1ec5d2435670754864541f088c3253f6015` | `ACCEPT` (0 P0, 0 P1, 2 P2) | 0 | `PASS` | Keyset 不透明カーソル (`before`/`after`, 同一時刻タイブレーク, 10,050行PG検証)、`mergeMessagesById` & 仮想スクロールアンカー保持、`window.__v8FeedBench` の DEV / `?v8Bench=1` 限定化 |
| Post-Remediation Hardening | `integration/ui-wave4-cross-platform` | `caa87295d15de618ae65b9c4fcad2b74edb8ed62` | `ACCEPT` (0 P0, 0 P1, 3 P2 non-blocking) | 0 | `PASS` | `VirtualizedMessageList` `onProgrammaticScroll` 呼出順序修正、`WorkspaceRightPanel` スレッドリフレッシュ時 `{ preserveOlder: true }` 維持、最終統合レビュー通過 |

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

## 3. 5試行実測ベンチマーク要約（指標ID体系: Web = `W-P*` / Native = `N-P*`）

> 指標番号の重複を防ぐため、統合台帳上では Web UI 指標を `W-P*`（生 JSON [`bench_web_wave4.json`](./evidence/wave4/bench_web_wave4.json) 内の `P01`–`P12`）、Windows Native 指標を `N-P*`（生 JSON [`bench_windows_wave4.json`](./evidence/wave4/bench_windows_wave4.json) 内の `P01`–`P11`）として対応付けて記録する。

### 3.1 Web UI (React DOM / Chromium `1440x900`, [`bench_web_wave4.json`](./evidence/wave4/bench_web_wave4.json))
- **W-P09 (raw `P09`) Vite ビルド (`assetCount=24`, Wave 4実測時点)**: JS `793,731 B` (`242,440 B` gzip)、CSS `94,651 B` (`16,967 B` gzip)、合計 `888,843 B` (`259,707 B` gzip)（是正後 `caa8729` ではモジュール数は初期 `88` -> `89 modules`、`index-D59TXgCX.js` `288.28 kB` / `SpacesV8App-Dsx5kELZ.js` `207.39 kB`）
- **W-P01 (raw `P01`) 起動時間 (5試行 median)**: `coldLaunchToAuthGateMs = 524.118 ms`、`authGateReadyMs = 376.283 ms`、`domContentLoadedMs = 30.4 ms`、`firstPaintMs = 64.0 ms`、`fcpMs = 64.0 ms`
- **W-P02/W-P03 (raw `P02`/`P03`) メモリ & 3s Idle CPU (5試行 median)**: `cdpJsHeapUsedMib = 4.918 MiB`、`cdpDomNodes = 274.0`、`osPrivateMib = 110.719 MiB`、`osWorkingSetMib = 277.355 MiB`、`idleCpuSystemPct = 0.0 %` (max `0.032 %`)
- **W-P11 (raw `P11`) 10,000件可変長仮想スクロール (5試行 median)**: `frameP95Ms = 16.7 ms` (max `16.8 ms`)、`.v8-msg` DOM 上限 `18.0`、`prependSyntheticMessages(25)` 時 `anchorDriftPx = 0.28125 px` (5/5 試行)
- **W-P12 (raw `P12`) 55Hz ストリーミング結合 (5試行 median)**: `frameP95Ms = 16.7 ms`、`droppedFramesOver33Ms = 0.0`、`commitsPerSec = 41.63`、`maxObservedLen = 1.0` (cap `32`)

### 3.2 Windows Native Preview (`client-app-desktop.exe` `egui` + `glow`, [`bench_windows_wave4.json`](./evidence/wave4/bench_windows_wave4.json))
> 注意: `N = 5` (`< 100`) のため p95 起動時間は未算出とし、median / min–max / raw 値を記録。

- **N-P11 (raw `P11`) バイナリサイズ**: `8,846,848` bytes (`8.847 MB` / `8.437 MiB`)
- **N-P01 (raw `P01`) Idle RAM / CPU (5試行 median)**: `idle_ram_uss_mib = 57.629 MiB` (min `57.512`–max `58.016`)、`private_commit_mib = 120.797 MiB`、`idle_cpu_pct = 0.0 %`
- **N-P02 (raw `P02`) Cold Start / First Paint (5試行 median)**: `cold_start_ms = 297.447 ms` (raw `[3289.705, 300.819, 284.616, 293.668, 297.447]`)、`first_paint_ms = 170.205 ms` (min `162.626`–max `175.103`)
- **N-P03/N-P05/N-P06 (raw `P03`/`P05`/`P06`) 10,000件仮想スクロール (5試行 median)**: `scroll_10k_p95_ms = 17.076 ms` (min `16.903`–max `17.345`)、`update_cpu_p95_ms = 1.052 ms`、同時描画上限 `14` 件、アンカー保持 `5/5` 試行 `true`

## 4. UI 比較スクリーンショット (`476b7696` 再取得・実視確認済み)
- Desktop Home & Pinned Flyout (`1440x900`, `56,548` B): [`v8_desktop_home.png`](./evidence/wave4/screenshots/v8_desktop_home.png)
- Desktop Space, IR Surface & Right Panel (`1440x900`, `97,482` B): [`v8_desktop_space_panel.png`](./evidence/wave4/screenshots/v8_desktop_space_panel.png)
- Desktop Customization Studio & PreviewSandbox (`1440x900`, `166,637` B): [`v8_desktop_studio_preview.png`](./evidence/wave4/screenshots/v8_desktop_studio_preview.png)
- Mobile Space View (`390x844`, `36,597` B, `noHorizontalOverflow: true`): [`v8_mobile_390x844.png`](./evidence/wave4/screenshots/v8_mobile_390x844.png)

## 5. 統合ローカル検証結果 (`caa87295d15de618ae65b9c4fcad2b74edb8ed62`)
- `npm --prefix web run check && npm --prefix web run build`: **PASS** (`89 modules`, `873ms`)
- `node web/src/ui-engine/validator.parity.mjs`: **PASS** (`groups=9 adversarialAssertions=41`)
- `uv run --directory backend python tools/gen_contracts.py --check`: **PASS**
- `uv run --directory backend ruff format --check . ../deploy/kvm` & `ruff check . ../deploy/kvm`: **PASS** (`596 files already formatted`, `All checks passed!`)
- `uv run --directory backend mypy packages/domain/src packages/core/src packages/api/src packages/gateways/src packages/runtime/src`: **PASS** (`Success: no issues found in 122 source files`)
- `python audit/cross-contract/check_python_first.py`: **PASS** (台帳コミット前にも再確認)
- `cargo test --workspace --manifest-path client-ui-rs/Cargo.toml`: **PASS** (`31 passed, 0 failed`: `client_app_desktop` 5 + `client_render_egui` 4 + `client_theme` 6 + `client_transport` 8 + `client_ui_model` 8)
- `cargo clippy --workspace --all-targets --manifest-path client-ui-rs/Cargo.toml -- -D warnings`: **PASS** (0 warnings)
- `pwsh -File client-ui-rs/scripts/package-windows.ps1`: **PASS** (`476b7696` 時点検証済み、`8,846,848` B `.exe` + `SHA256SUMS.txt` + `SBOM.json`)
- `uv run --directory backend pytest -v -rs ...` (16ファイル対象統合・Playwright E2E・回帰スイート): **95 passed, 31 skipped (`AIAGENT_TEST_PG_URL not set`), 0 failed in 68.90s**（ローカル未設定のため PG 31件はスキップ。最終累積 Draft PR #166 上の GitHub Actions `postgres:16` で `test_ui_chat_runtime_pg_e2e.py` / `test_ui_customization_pg.py` / `test_ui_spaces_v8_pg.py` を含む全PG検証を実行する）

## 6. 最終累積 Draft PR & GitHub Actions CI
- **Draft PR**: [#166](https://github.com/choko510/aiagent-md/pull/166) (`integration/ui-wave4-cross-platform` -> `main`, 是正コード確定 SHA `caa87295d15de618ae65b9c4fcad2b74edb8ed62`, CI 検証 SHA `98004040cc7ad6a05fdaac29809a774a71fb37c9`)
- **GitHub Actions CI (`13 / 13 PASS`)**:
  - `backend.yml` / `Static checks and change scope`: **PASS** (`32s`)
  - `backend.yml` / `integration (py3.12, core)`: **PASS** (`4m11s`, PostgreSQL 16 `0001`–`0055`, `800 passed, 74 skipped`; `test_ui_messages_pg_cursor_pagination_10050_rows`, `test_ui_customization_llm_gateway_rpc_on_pg` 等すべて `PASSED`)
  - `backend.yml` / `integration (py3.12, e2e)`: **PASS** (`5m31s`, `214 passed` + `19 passed`; `test_pg_chat_runtime_multi_turn_thread_isolation_spoof_idempotency_and_multimodal`, `test_pg_playwright_chat_reload_recovery_and_multi_turn`, `test_v8_history_cursor_pagination_and_bench_gate_e2e` すべて `PASSED`)
  - `backend.yml` / `integration (py3.13, core)`: **PASS** (`4m24s`, PostgreSQL 16 `0001`–`0055`)
  - `backend.yml` / `integration (py3.13, e2e)`: **PASS** (`5m21s`)
  - `backend.yml` / `runtime-faults`: **PASS** (`3m25s`)
  - `backend.yml` / `cell-and-compose`: **PASS** (`3m20s`)
  - `backend.yml` / `compose-isolation`: **PASS** (`5m23s`)
  - `conformance (b)`: **PASS** (`2m52s`)
  - `static-contracts`: **PASS** (`14s`)
  - `ui-spaces-v8.yml` / `Web UI typecheck, Vite build & IR validator parity`: **PASS** (`27s`)
  - `ui-spaces-v8.yml` / `Rust egui workspace test, clippy & Linux build check`: **PASS** (`7m1s`)
  - `ui-spaces-v8.yml` / `Rust egui Windows release & packaging smoke`: **PASS** (`6m56s`)
