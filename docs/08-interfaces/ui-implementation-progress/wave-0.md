# UI Wave 0 進捗・証拠台帳 — V8 PoC・採用判断・契約棚卸し

- **統合ブランチ**: `integration/ui-wave0-feasibility`
- **Base SHA**: `9665cdcc4337afbf6ab425970a7fbdc2769b0282` (`origin/main`)
- **Seed SHA**: `4c15c97017101c425d65d97942d4dfb37e21111e`
- **DB Migration 変更**: 0件 (`0001`–`0052` 不変)
- **Wave 0 判定**: **`POC_READY_WITH_EXTERNAL_GATES`**

## ワークストリーム受入状況

| ID | Branch | 受入 SHA | 独立 Review | Repair Rounds | 状態 | 成果物 |
|---|---|---|---|---|---|---|
| UI0-C | `feat/ui0-c-contract-mapping` | `b5410f35100838dbd520f2e09145b1ab87d1a02c` | `ACCEPT` (0 P0, 0 P1) | 0 | `PASS` | `wave0-contract-mapping.md`, `ui-shared/fixtures/v8/*.json` |
| UI0-B | `feat/ui0-b-mobile-feasibility` | `035b333cd661b1e1136a641250c404ead7bff6c3` | `ACCEPT` (0 P0, 0 P1) | 0 | `PASS` (iOS/Android実機は `PARKED_EXTERNAL`) | `wave0-mobile-ime-a11y.md`, `v8-reference-probe/`, 9 screenshots |
| UI0-A | `feat/ui0-a-chat-poc` | `0ff6537eada48e32263f38896cab055a2d62b1c1` | `ACCEPT` (0 P0, 0 P1) | 1 | `PASS` (WASM は `PARKED_EXTERNAL`) | `ui-experiments/spaces-v8-egui/`, `ui-experiments/react-baseline/`, `wave0-egui-vs-react-bench.md` + `bench_*.json` |

## 暫定技術選定判断（Wave 1 開始の根拠 — 正式 ADR / Contract LOCK は Owner 承認待ち）

1. **Primary Renderer（既定共通実装）= React DOM (`React 19.2 + TypeScript + Vite`)**:
   - Web (PC 1440px / Mobile 390px, 360px) および既定フォールバックとして採用する。
   - 根拠: DOM ARIA / Screen Reader / 日本語 IME preedit・Enter抑止・候補ウィンドウ・テキスト選択コピーがブラウザ標準で成立し、既存 Console / `ntlint` (#112) / Device / Marketplace / Approval UI と同一基盤で即座に共存できる（`ui0-b` 実測、JS `217.09 kB`）。
2. **Experimental Native Desktop Renderer = Rust `egui/eframe` (`glow` バックエンド優先)**:
   - Windows x64 Release 実測で `glow` は Idle 100件 USS **55.086 MiB**（Chromium GUI 比 **-54.2%**）、Idle CPU **0.000%**、起動 median **280.916 ms**（N=5）、10k 仮想スクロール frame p95 **16.572 ms**、50 updates/s キュー最大 **1** を達成し、Wave 0 Windows 基準を満たした。
   - 一方、`wgpu` は USS **142.160 MiB** / 起動 **1027.631 ms** / 10k スクロール **30.038 ms** で基準未達。また `eframe`/`winit` の `SOURCE_READ` で Web AccessKit 未実装・iOS `UITextInput` preedit 未対応・Android `WindowEvent::Ime` 未対応が確認された。
   - よって `egui` (`glow`) は **Windows 向け実験的ネイティブ候補** として Wave 1 以降の Canonical IR v1 / パリティ検証対象として維持し、他ターゲットの主系には据えない（`device-client/` へは混入させない）。
3. **外部ゲート (`PARKED_EXTERNAL`)**:
   - **iOS Native (`BUILD`/`EMULATOR`/`REAL_DEVICE`)**: Windows 環境のため Xcode / iOS SDK / 実機 / 署名鍵不在 → `PARKED_EXTERNAL`
   - **Android Native (`REAL_DEVICE`)**: `adb devices` 空・署名鍵不在 → `PARKED_EXTERNAL`（`BUILD`/`EMULATOR` は `NOT_RUN`）
   - **Rust WASM (`wasm32-unknown-unknown`)**: `wasm32` target / `trunk` / `wasm-pack` 未導入 → `PARKED_EXTERNAL` / `NOT_RUN`

## ローカル統合検証結果
- `cargo test --manifest-path ui-experiments/spaces-v8-egui/Cargo.toml`: `6 passed, 0 failed`
- `npm --prefix ui-experiments/react-baseline run check && build`: `tsc --noEmit && vite build` PASS
- `python ui-experiments/v8-reference-probe/probe_v8_reference.py`: PASS (SHA-256 `5e90de33...` 検証 + 9 screenshots + IME/Mobile/AXTree)
- Strict JSON check (`ui-shared/fixtures/v8/*.json`): 4/4 PASS
- 既存 `web/dist` / `backend/migrations/0001..0052` / `device-client/` 無変更確認済み。
