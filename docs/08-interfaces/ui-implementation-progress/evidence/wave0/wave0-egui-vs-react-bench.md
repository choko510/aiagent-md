# Wave 0 実測ベンチマーク報告 — `spaces-v8-egui` vs `react-baseline` (Windows x64)

- **測定日時**: `2026-12-06`
- **対象ブランチ**: `feat/ui0-a-chat-poc`
- **比較対象**:
  - **egui PoC**: `ui-experiments/spaces-v8-egui` (`eframe` / `egui` `0.38.0`, release build `spaces-v8-egui.exe`, `15,312,896` bytes, renderer backend `glow` および `wgpu` の両方を測定)
  - **React Baseline**: `ui-experiments/react-baseline` (`react` `19.2.0` + `vite` `7.1.12` production build, dist JS `217.09 kB` / gzip `69.34 kB` + CSS `7.18 kB` / gzip `2.09 kB`, Playwright Chromium `156.0.8078.4` 1360×860 desktop window)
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
  - **Blank browser baseline (`about:blank`)**: GUI `104.504 MiB` + GPU `28.475 MiB`。アプリ増分（delta）を併記する。

## 3. 実測結果サマリー（各シナリオ 5 試行）

### P01: Idle 基本チャット（100件の可変長メッセージ、入力欄空）

| クライアント / Backend | GUI Private WS (USS) [MiB]<br>median (min–max) | GUI Private Commit [MiB]<br>median | GPU Process USS [MiB]<br>median | Idle CPU (System / 1-Core) [%]<br>median (max) |
|---|---|---|---|---|
| **egui (`glow`)** | **59.996** (59.898–60.176) | 122.207 | N/A (単一プロセス) | **0.000% / 0.000%** (0.000% / 0.000%) |
| **egui (`wgpu`)** | **142.082** (141.969–142.426) | 413.746 | N/A (単一プロセス) | **0.000% / 0.000%** (0.038% / 0.607%) |
| **React (Chromium GUI)** | **120.762** (119.715–121.512)<br>*(blank比増分: +16.258 MiB)* | 174.625 | **32.164** (31.840–32.516)<br>*(GUI+GPU計: 152.926 MiB)* | **0.075% / 1.200%** (0.225% / 3.597%) |

- **評価 (P01)**:
  - `egui (glow)` は **59.996 MiB** で Wave 0 暫定目標（`50–100 MiB`）を達成。Chromium GUI プロセス比で **-50.3% 削減**（GUI+GPU 合計比 **-60.8% 削減**）し、目標の「30%以上削減」を大きく上回る。Idle CPU も 5 試行すべて **0.000%**（目標 `<= 1%` 達成）。
  - 一方、`egui (wgpu)`（`eframe` デフォルト）は D3D12/Vulkan/GPU allocator 等の常駐により **142.082 MiB** となり、目標 `50–100 MiB` を超過し、Chromium GUI のみの値（`120.762 MiB`）より増加した。**Windows ネイティブ版で軽量メモリ目標を満たすには `glow` バックエンド選定（または `wgpu` 常駐削減検証）が重要である。**

### P02: 起動時間（First Interactive, N = 5 試行）

> **統計注記**: 各条件 `N = 5`（`< 100` 試行）のため、**起動時間 p95 は算出していない（NOT_COMPUTED）**。median / min / max およびビルド直後の初回（cold-ish）値を報告する。

| クライアント / Backend | 初回実行 (build直後) [ms] | 5試行 median (min–max) [ms] | Raw 5試行 [ms] |
|---|---|---|---|
| **egui (`glow`) — 外部プロセス起動〜終了** | 280.382 | **295.472** (280.191–308.959) | `[295.472, 282.382, 308.959, 298.801, 280.191]` |
| **egui (`glow`) — `main()`→初回フレーム完了** | 155.172 | **160.029** (152.164–183.995) | `[183.995, 162.419, 160.029, 158.947, 152.164]` |
| **egui (`wgpu`) — 外部プロセス起動〜終了** | 764.570 | **785.255** (754.171–816.678) | `[754.171, 785.255, 816.583, 768.946, 816.678]` |
| **egui (`wgpu`) — `main()`→初回フレーム完了** | 574.797 | **580.347** (574.421–592.015) | `[576.291, 574.421, 582.829, 592.015, 580.347]` |
| **React (Chromium cold browser + app)** | — | **545.255** (526.365–586.553) | `[562.223, 580.247, 545.255, 535.555, 526.365]` |
| **React (既存ブラウザ内 warm page 遷移)** | — | **54.422** (53.185–70.100) | `[57.075, 53.185, 70.100, 54.349, 54.422]` |

- **評価 (P02)**: `egui (glow)` はブラウザ本体起動込みの React/Chromium（`545.26 ms`）より約 1.85 倍高速（`295.47 ms`、アプリ内部初回描画 `160.03 ms`）。`egui (wgpu)` は DX12/Vulkan デバイス初期化のため `785.26 ms` を要した。すべて Wave 0 暫定目標（2秒以内）の範囲内（ただし `N=5` のため p95 判定は対象外）。

### P03: 10,000件可変長メッセージの仮想スクロール性能（150 frames/試行 × 5 試行）

| クライアント / Backend | 試行別 Frame Interval p95 の median (min–max) [ms] | UI CPU `ui()` 処理時間 p95 median [ms] | Frame Max 間隔 median [ms] | 同時描画アイテム数 (10,000件中) | Scroll Anchor 保持 |
|---|---|---|---|---|---|
| **egui (`glow`)** | **5.951** (5.375–6.922) | **5.472** (5.058–6.264) | 71.015 (初回レイアウト/フォントウォームアップ時) | 10 | `true` (5/5) |
| **egui (`wgpu`)** | **16.615** (16.552–16.637) | **5.299** (4.783–5.530) | 34.972 | 10 | `true` (5/5) |
| **React (Chromium rAF)** | **18.100** (18.100–18.100) | N/A (`rAF`計測) | 18.300 (max 18.600) | 15 DOM nodes | — (React側維持) |

- **評価 (P03)**:
  - `egui` は `MessageVirtualizer`（高さキャッシュ + 累積オフセット二分探索）により、10,000件中 **最大 10 件のみ** を毎フレーム描画し、`ui()` CPU 時間は p95 **5.30–5.47 ms** に収まった。`glow` のフレーム間隔 p95 は **5.951 ms**（`<= 16.7 ms` 達成）、`wgpu` は vsync 同期で **16.615 ms**（`<= 16.7 ms` 境界上）。ただし両者とも初回ウォームアップフレームで `frame_interval_max_ms` が `34–74 ms`（`update_cpu_max_ms` ~`26 ms`）へスパイクする点を確認。
  - `react-baseline` も 10,000件中最大 **15 DOM ノード** のみの仮想化に成功したが、Windows 11 / 175% DPI 環境下の Chromium `requestAnimationFrame` 間隔 p95 は **18.100 ms**（`16.7 ms` をわずかに超過）であった。

### P04: 50 updates/sec ストリーミング + 結合キュー（上限 `<= 32`）

| クライアント / Backend | `queue_max_observed` (上限 32) | 5試行総 push / coalesced / evicted | Frame Interval p95 median [ms] | UI CPU `ui()` p95 median [ms] |
|---|---|---|---|---|
| **egui (`glow`)** | **1** (5/5試行) | 159 / 3–4 / 0 | 20.262 *(50Hz生産間隔に一致)* | **0.240** (0.235–0.246) |
| **egui (`wgpu`)** | **1** (5/5試行) | 158 / 1 / 0 | 16.811 | **0.265** (0.246–0.317) |
| **React (Chromium)** | **1** (5/5試行) | 154–161 / 3–18 / 0 | 18.000 *(trial 3 で max 268 ms)* | N/A (入力 `abcde12345` 全5試行欠損なし) |

- **評価 (P04)**:
  - 両実装とも 50 updates/sec のストリーミングで `CoalescedStreamQueue` の最大滞留数は **1**（上限 32 を厳守、単体テストでも 80 distinct IDs 投入時に 32 へ上限維持を検証済み）。
  - `egui` は `ctx.request_repaint()` によるイベント駆動更新のため、50Hz（20ms 周期）のイベント到着ごとに 1 回だけ起き上がり、`ui()` CPU 時間 p95 **0.24–0.27 ms** で処理を完了する。

## 4. Wave 0 暫定ゲート判定と次 Wave への知見

| Wave 0 基準項目 | `egui (glow)` | `egui (wgpu)` | `React (Chromium)` | 判定・注記 |
|---|---|---|---|---|
| Windows GUI 50–100 MiB | **PASS** (60.00 MiB) | **FAIL** (142.08 MiB) | Baseline (120.76 MiB GUI / 152.93 MiB +GPU) | `glow` なら要件達成、基準比 -50.3% |
| Baseline 比 30%以上削減 | **PASS** (-50.3%) | **FAIL** (+17.6% vs GUI単体) | — | `wgpu` のメモリ常駐は要注意 |
| Idle CPU <= 1% | **PASS** (0.000%) | **PASS** (0.000% median) | **PASS** (0.075% sys median) | イベント駆動 `request_repaint` が有効 |
| 起動 2秒以内 (p95はN<100未算出) | **PASS (N=5)** (295.5 ms) | **PASS (N=5)** (785.3 ms) | **PASS (N=5)** (545.3 ms cold) | 本格 p95 は Wave 4 で N>=100 計測要 |
| 10k スクロール frame p95 <= 16.7ms | **PASS** (5.95 ms) | **MARGINAL** (16.62 ms) | **MARGINAL** (18.10 ms) | `update_cpu` は ~5.4 ms だが初回スパイク要改善 |
| 50/s 結合キュー `<= 32` | **PASS** (max 1) | **PASS** (max 1) | **PASS** (max 1) | バックプレッシャー単体テストも合格 |
| 日本語フォント / IME / 選択コピー | **実装・フォントロード検証** | **実装・フォントロード検証** | **DOM標準** | `NotoSansJP-VF.ttf` ロード確認。Canvas IME/Screen Reader 実操作は UI0-B / Wave 1 で継続検証。 |
| WASM ビルド (`wasm32`) | **PARKED_EXTERNAL** | **PARKED_EXTERNAL** | **PASS** (`vite build`) | `wasm32-unknown-unknown` / `trunk` / `wasm-pack` 未導入のため未実施。 |

### Wave 1 への技術的推奨
1. **Desktop Renderer**: Windows 軽量性（~60 MiB / ~295 ms 起動）を重視する場合は `eframe::Renderer::Glow` をデフォルト候補とし、`wgpu` は互換フォールバックまたは GPU メモリ最適化後に再評価する。
2. **React Fallback 維持**: `react-baseline` は 217 kB (gzip 69 kB) で高速かつ DOM a11y/IME が堅牢であるため、Wave 1 以降も共通 IR (`Canonical IR`) の対等ターゲットとして維持する。
3. **初回スパイク対策**: 10k メッセージ初回ロード時の `26 ms` CPU スパイクは、初回グリフキャッシュ構築と一括推定の分割でさらに低減できる余地がある。
