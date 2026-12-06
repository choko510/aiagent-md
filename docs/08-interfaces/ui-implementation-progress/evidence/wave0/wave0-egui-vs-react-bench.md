# Wave 0 実測ベンチマーク報告 — `spaces-v8-egui` vs `react-baseline` (Windows x64)

- **測定日時**: `2026-12-06`
- **対象ブランチ**: `feat/ui0-a-chat-poc`
- **比較対象**:
  - **egui PoC**: `ui-experiments/spaces-v8-egui` (`eframe` / `egui` `0.38.0`, release build `spaces-v8-egui.exe`, `15,320,576` bytes, renderer backend `glow` および `wgpu` の両方を測定)
  - **React Baseline**: `ui-experiments/react-baseline` (`react` `19.2.0` + `vite` `7.1.12` production build, dist JS `217.09 kB` + CSS `7.18 kB`, Playwright Chromium `156.0.8078.4` 1360×860 desktop window)
- **Raw JSON 証跡**:
  - `bench_egui_glow.json`
  - `bench_egui_wgpu.json`
  - `bench_react_chromium.json`
  - `bench_raw.json`

## 1. 測定環境（Hardware / OS / DPI / Font / Toolchain）

| 項目 | 実測環境値 |
|---|---|
| OS | Microsoft Windows 11 Pro Insider Preview (`10.0.26320 Build 26320`, `x64-based PC`) |
| CPU | AMD Ryzen 7 7700X (8 Cores / 16 Logical Processors) |
| Physical RAM | 31,831 MB |
| GPU | NVIDIA GeForce RTX 4060 Ti (Driver `32.0.16.2124`) + AMD Radeon(TM) Graphics (Driver `32.0.21042.62`) |
| Display / DPI | `3840x2160`, `168x168 DPI` (`175%` scaling) |
| Window Viewport | `1360x860` (両クライアント共通) |
| Rust Toolchain | `rustc 1.99.1 (58cf8f9c3 2026-10-13)`, `cargo 1.99.1 (5f94df478 2026-08-27)` |
| Node / Python | Node `v26.13.0`, npm `10.8.2`, Python `3.14.3` |
| CJK / Mono Fonts (egui) | `C:\Windows\Fonts\NotoSansJP-VF.ttf` + `C:\Windows\Fonts\consola.ttf` |
| WASM Toolchain Check | `rustup target list --installed` は `x86_64-pc-windows-msvc` のみ。`wasm32-unknown-unknown`、`trunk`、`wasm-pack`、`wasm-bindgen` は未導入（WASM ビルドは `PARKED_EXTERNAL` / `NOT_RUN`）。 |

## 2. プロセスツリー分離と計測方法

- Windows Private Working Set は `psutil.Process.memory_full_info().uss`（Unique Set Size = 非共有プライベート常駐ページ）を主指標とし、参考値として Private Commit (`private`) も採取した。
- **egui (`spaces-v8-egui.exe`)**: 単一プロセス。GPUドライバ共有メモリは OS プロセス USS に含まれない。
- **React + Chromium (`react-baseline`)**: Python 静的 HTTP サーバ（別プロセス、GUI合計に含めない）から `dist/` を配信し、Playwright Chromium (`headless=False`, `1360x860`) のプロセスツリーをコマンドライン引数で分離した：
  - **GUI tree**: browser + renderer + utility プロセス群
  - **GPU process**: `--type=gpu-process`（別列で報告し、GUI tree に混入しない）
  - **Blank browser baseline (`about:blank`)**: GUI `105.057 MiB` + GPU `28.539 MiB`。アプリ増分（delta）を併記する。

## 3. 実測結果サマリー（各シナリオ 5 試行）

### P01: Idle 基本チャット（100件の可変長メッセージ、入力欄空）

| クライアント / Backend | GUI Private WS (USS) [MiB]<br>median (min–max) | GUI Private Commit [MiB]<br>median (min–max) | GPU Process USS [MiB]<br>median (min–max) | Idle CPU (System / 1-Core) [%]<br>median (max) |
|---|---|---|---|---|
| **egui (`glow`)** | **55.086** (54.891–55.238) | 118.324 (116.027–118.770) | N/A (単一プロセス) | **0.000% / 0.000%** (0.000% / 0.000%) |
| **egui (`wgpu`)** | **142.160** (142.145–142.340) | 413.922 (413.273–414.402) | N/A (単一プロセス) | **0.000% / 0.000%** (0.038% / 0.605%) |
| **React (Chromium GUI)** | **120.379** (118.418–121.570)<br>*(blank比増分: +15.322 MiB)* | 175.512 *(median of 5)* | **32.918** (31.750–33.906)<br>*(GUI+GPU計: 153.297 MiB)* | **0.037% / 0.597%** (0.075% / 1.194%) |

- **Raw P01 値**:
  - `egui (glow)` GUI USS [MiB]: `[54.895, 54.891, 55.086, 55.238, 55.098]`, Commit [MiB]: `[118.504, 117.492, 118.770, 118.324, 116.027]`, System CPU%: `[0.000, 0.000, 0.000, 0.000, 0.000]`
  - `egui (wgpu)` GUI USS [MiB]: `[142.219, 142.340, 142.145, 142.145, 142.160]`, Commit [MiB]: `[414.402, 414.277, 413.801, 413.273, 413.922]`, System CPU%: `[0.038, 0.000, 0.000, 0.000, 0.000]`
  - `React (Chromium)` GUI USS [MiB]: `[121.570, 120.379, 121.133, 120.332, 118.418]`, GPU USS [MiB]: `[32.918, 33.906, 31.750, 32.125, 33.566]`, System CPU%: `[0.000, 0.000, 0.075, 0.074, 0.037]`
- **評価 (P01)**:
  - `egui (glow)` は **55.086 MiB** で Wave 0 暫定目標（`50–100 MiB`）を達成。Chromium GUI プロセス比で **-54.2%**（GUI+GPU 合計比 **-64.1%**）削減し、目標の「30%以上削減」を大きく上回る。Idle CPU も median **0.000%**（max 0.000%、目標 `<= 1%` 達成）。
  - 一方、`egui (wgpu)`（`eframe` デフォルト）は D3D12/Vulkan/GPU allocator 等の常駐により **142.160 MiB** となり、目標 `50–100 MiB` を超過し、Chromium GUI のみの値（`120.379 MiB`）より **+18.1%** 増加した。**Windows ネイティブ版で軽量メモリ目標を満たすには `glow` バックエンド選定（または `wgpu` 常駐削減検証）が重要である。**

### P02: 起動時間（First Interactive, N = 5 試行）

> **統計注記**: 各条件 `N = 5`（`< 100` 試行）のため、**起動時間 p95 は算出していない（NOT_COMPUTED）**。median / min / max およびビルド直後の初回実行値・全5試行 raw 値を報告する。

| クライアント / Backend | 初回実行 (build直後) [ms] | 5試行 median (min–max) [ms] | Raw 5試行 [ms] |
|---|---|---|---|
| **egui (`glow`) — 外部プロセス起動〜終了** | 306.249 | **280.916** (266.897–324.462) | `[266.897, 267.257, 294.224, 280.916, 324.462]` |
| **egui (`glow`) — `main()`→初回フレーム完了** | 181.608 | **156.142** (152.148–196.415) | `[152.419, 152.148, 160.674, 156.142, 196.415]` |
| **egui (`wgpu`) — 外部プロセス起動〜終了** | 2708.070 | **1027.631** (980.479–1901.930) | `[1901.930, 1027.631, 1096.215, 980.479, 1000.516]` |
| **egui (`wgpu`) — `main()`→初回フレーム完了** | 2264.135 | **817.073** (749.379–1653.622) | `[1653.622, 817.073, 873.627, 749.379, 788.736]` |
| **React (Chromium cold browser + app)** | — | **587.062** (578.854–649.582) | `[578.854, 580.765, 649.582, 648.403, 587.062]` |
| **React (既存ブラウザ内 warm page 遷移)** | — | **60.483** (50.013–87.786) | `[87.786, 60.483, 50.013, 66.585, 50.876]` |

- **評価 (P02)**: `egui (glow)` はブラウザ本体起動込みの React/Chromium（`587.062 ms`）より高速（`280.916 ms`、アプリ内部初回描画 `156.142 ms`）。`egui (wgpu)` は DX12/Vulkan デバイス初期化のため 5 試行 median `1027.631 ms`（build 直後初回は `2708.070 ms` と 2 秒超）を要した。すべて `N=5` のため p95 判定は対象外。

### P03: 10,000件可変長メッセージの仮想スクロール性能（150 frames/試行 × 5 試行）

| クライアント / Backend | 試行別 Frame Interval p95 の median (min–max) [ms] | UI CPU `ui()` 処理時間 p95 median (min–max) [ms] | Frame Max 間隔 median (max) [ms] | 同時描画アイテム数 (10,000件中) | Scroll Anchor 保持 |
|---|---|---|---|---|---|
| **egui (`glow`)** | **16.572** (16.473–16.679) | **5.606** (5.570–5.786) | 73.866 (74.518) | 10 | `True` (5/5) |
| **egui (`wgpu`)** | **30.038** (22.824–30.870) | **6.745** (6.538–7.892) | 42.935 (106.951) | 10 | `True` (5/5) |
| **React (Chromium rAF)** | **16.800** (16.800–16.800) | N/A (`rAF`計測) | 17.000 (17.100) | 15 DOM nodes | — (React側維持) |

- **Raw P03 値**:
  - `egui (glow)` frame interval p95 [ms]: `[16.617, 16.565, 16.473, 16.679, 16.572]`, `ui()` CPU p95 [ms]: `[5.606, 5.786, 5.570, 5.593, 5.761]`
  - `egui (wgpu)` frame interval p95 [ms]: `[22.824, 30.057, 30.870, 30.038, 29.643]`, `ui()` CPU p95 [ms]: `[7.713, 6.538, 6.745, 6.567, 7.892]`
  - `React (Chromium)` frame interval p95 [ms]: `[16.800, 16.800, 16.800, 16.800, 16.800]`
- **評価 (P03)**:
  - `egui` は `MessageVirtualizer`（高さキャッシュ + 累積オフセット二分探索）により、10,000件中 **最大 10 件のみ** を毎フレーム描画し、`ui()` CPU 時間は p95 **5.606–6.745 ms** に収まった。`glow` のフレーム間隔 p95 は **16.572 ms**（`<= 16.7 ms` 達成）、`wgpu` は vsync 同期で **30.038 ms**（目標 `16.7 ms` 超過のため FAIL）。ただし初回ウォームアップフレームで `frame_interval_max_ms` が `34–74 ms` 帯へスパイクする点を確認。
  - `react-baseline` も 10,000件中最大 **15 DOM ノード** のみの仮想化に成功したが、Windows 11 / 175% DPI 環境下の Chromium `requestAnimationFrame` 間隔 p95 は **16.800 ms**（`16.7 ms` をわずかに超過）であった。

### P04: 50 updates/sec ストリーミング + 結合キュー（上限 `<= 32`）

| クライアント / Backend | `queue_max_observed` (上限 32) | 5試行総 push / coalesced / evicted | Frame Interval p95 median (min–max) [ms] | UI CPU `ui()` p95 median (min–max) [ms] |
|---|---|---|---|---|
| **egui (`glow`)** | **1** (5/5試行) | `[158, 159, 159, 158, 159]` / `[4, 6, 4, 4, 4]` / `0` | 17.198 (17.016–17.225) *(50Hz生産間隔)* | **0.386** (0.367–0.511) |
| **egui (`wgpu`)** | **1** (5/5試行) | `[158, 158, 158, 158, 158]` / `[25, 22, 27, 22, 22]` / `0` | 33.706 (33.688–33.815) | **0.359** (0.342–0.389) |
| **React (Chromium)** | **1** (5/5試行) | `[161, 161, 161, 161, 161]` / `[4, 1, 2, 3, 3]` / `0` | 16.800 (16.800–16.900) *(max raw: `[16.800, 16.900, 17, 17, 16.900]`)* | N/A (入力 `abcde12345` 保持: `True` 5/5) |

- **評価 (P04)**:
  - 両実装とも 50 updates/sec のストリーミングで `CoalescedStreamQueue` の最大滞留数は **1**（上限 32 を厳守、単体テストでも 80 distinct IDs 投入時に 32 へ上限維持を検証済み）。
  - `egui` は `ctx.request_repaint()` によるイベント駆動更新のため、50Hz（20ms 周期）のイベント到着ごとに 1 回だけ起き上がり、`ui()` CPU 時間 p95 **0.386–0.359 ms** で処理を完了する。

## 4. Wave 0 暫定ゲート判定と次 Wave への知見

| Wave 0 基準項目 | `egui (glow)` | `egui (wgpu)` | `React (Chromium)` | 判定・注記 |
|---|---|---|---|---|
| Windows GUI 50–100 MiB | **PASS** (55.086 MiB) | **FAIL** (142.160 MiB) | Baseline (120.379 MiB GUI / 153.297 MiB +GPU) | `glow` なら要件達成、基準比 -54.2% |
| Baseline 比 30%以上削減 | **PASS** (-54.2%) | **FAIL** (+18.1% vs GUI単体) | — | `wgpu` のメモリ常駐は要注意 |
| Idle CPU <= 1% | **PASS** (0.000% med, 0.000% max) | **PASS** (0.000% med, 0.038% max) | **PASS** (0.037% med) | イベント駆動 `request_repaint` が有効 |
| 起動 2秒以内 (p95はN<100未算出) | **PASS (N=5)** (280.916 ms) | **WARN (N=5)** (1027.631 ms, 初回 2708.070 ms) | **PASS (N=5)** (587.062 ms cold) | 本格 p95 は Wave 4 で N>=100 計測要 |
| 10k スクロール frame p95 <= 16.7ms | **PASS** (16.572 ms) | **FAIL** (30.038 ms) | **MARGINAL** (16.800 ms) | `ui()` CPU は 5.606–6.745 ms だが `wgpu` present 間隔と初回スパイク要改善 |
| 50/s 結合キュー `<= 32` | **PASS** (max 1) | **PASS** (max 1) | **PASS** (max 1) | バックプレッシャー単体テストも合格 |
| 日本語フォント / IME / 選択コピー | **実装・フォントロード検証** | **実装・フォントロード検証** | **DOM標準** | `NotoSansJP-VF.ttf` ロード確認。Canvas IME/Screen Reader 実操作は UI0-B / Wave 1 で継続検証。 |
| WASM ビルド (`wasm32`) | **PARKED_EXTERNAL** | **PARKED_EXTERNAL** | **PASS** (`vite build`) | `wasm32-unknown-unknown` / `trunk` / `wasm-pack` 未導入のため未実施。 |

### Wave 1 への技術的推奨
1. **Desktop Renderer**: Windows 軽量性（~55 MiB / ~281 ms 起動）を重視する場合は `eframe::Renderer::Glow` をデフォルト候補とし、`wgpu` は互換フォールバックまたは GPU メモリ最適化後に再評価する。
2. **React Fallback 維持**: `react-baseline` は 217 kB JS で高速かつ DOM a11y/IME が堅牢であるため、Wave 1 以降も共通 IR (`Canonical IR`) の対等ターゲットとして維持する。
3. **初回スパイク対策**: 10k メッセージ初回ロード時の CPU スパイクは、初回グリフキャッシュ構築と一括推定の分割でさらに低減できる余地がある。
