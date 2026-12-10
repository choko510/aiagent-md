# Spaces V8 UI 実装キャンペーン台帳 (Wave 0 – Wave 4)

- **Repository**: `choko510/aiagent-md`
- **固定 `origin/main` SHA**: `9665cdcc4337afbf6ab425970a7fbdc2769b0282` (PR #148 Wave4 + PR #112 ntlint マージ済み)
- **既存 DB Migration ベースライン**: `0001` – `0052` (既存不変; Wave 2 で `0053`, Wave 3 で `0054`, 是正で後方互換 `0055` を追加)
- **実装仕様書 Ref**: `origin/docs/ui-v8-reference` (`bcc632743465fc9565a16f36976dfaede9dab40e`)
- **UI研究資料 Ref (PR #149)**: `origin/docs/cross-platform-generative-ui-research` (`a15492eeb071444b28be976ff65bf2360fa0c8ad`)
- **承認済みUX基準 (`spaces-v8.html`)**:
  - Size: `75,146` bytes
  - Git blob: `1477d026e6f3f2b70421cb970c5f6e785033d606`
  - SHA-256: `5e90de33d7da4030f54fbedd08e4f3e0589060ecf12b2d9651707adc9fd4e5b1`
- **禁止事項確認**: Wave 5 不着手、main 直接 push/merge/force-push 禁止、既存 migration `0001–0052` 不変、PR #149/#158 無変更、本番解禁/実課金禁止。

## Wave 進捗サマリー

| Wave | 統合ブランチ | Base SHA | 受入統合 HEAD | Draft PR | 状態 | 備考 |
|---|---|---|---|---|---|---|
| Wave 0 | `integration/ui-wave0-feasibility` | `9665cdcc4337afbf6ab425970a7fbdc2769b0282` | `7245bedacc332b10d01ba71902835e431fca0e89` | [#160](https://github.com/choko510/aiagent-md/pull/160) | `POC_READY_WITH_EXTERNAL_GATES` | React DOM 主系 + Windows egui(glow) 実験候補; iOS/Android/WASM PARKED_EXTERNAL |
| Wave 1 | `integration/ui-wave1-ui-engine` | `7245bedacc332b10d01ba71902835e431fca0e89` | `8368d5f057f8a8e98dfdc55e5529c315de94f84c` | [#161](https://github.com/choko510/aiagent-md/pull/161) | `PASS` | Canonical IR v1 / React & egui 19種カタログ / Safe-Start / パリティ全通過 |
| Wave 2 | `integration/ui-wave2-product-client` | `8368d5f057f8a8e98dfdc55e5529c315de94f84c` | `9a55647be257c3c0c1ec6e10e6138b51530bd7f4` (code `62b88582`) | [#164](https://github.com/choko510/aiagent-md/pull/164) | `PASS_LOCAL_PENDING_PG_CI` | 実Backend接続 Spaces V8 Client (`0053` 追加、28 passed / 3 PG-skipped) |
| Wave 3 | `integration/ui-wave3-customization` | `9a55647be257c3c0c1ec6e10e6138b51530bd7f4` | `2bbb90ad6b5b85f95ad4977376c15274700602da` (code `21ed8f47`) | [#165](https://github.com/choko510/aiagent-md/pull/165) | `PASS` | AI Customization Studio (Tier 0/1, `0054` 追加, GH Actions 7/7 CI PASS incl. `postgres:16` + E2E) |
| Wave 4 | `integration/ui-wave4-cross-platform` | `2bbb90ad6b5b85f95ad4977376c15274700602da` | `caa87295d15de618ae65b9c4fcad2b74edb8ed62` (初期 `476b7696` / 初期CI `25ec0eaf`) | [#166](https://github.com/choko510/aiagent-md/pull/166) | `UI_WAVE4_WITH_EXTERNAL_GATES` | Windows egui `glow` 実験パッケージ (`EXPERIMENTAL`), Mobile Web / CUI-T18 WASM 排除, 10k 仮想スクロール + 55Hz 結合, P1-01 実チャット/SSE/添付, P1-02 AI Studio Gateway RPC, P1-03 10k Keyset カーソル (`0055`), P2 ベンチゲート・台帳整合 (`ACCEPT`) |

## キャンペーン完了状況
- **Wave 0 – Wave 4 完了 + レビュー是正完了**: 累積最終 Draft PR [#166](https://github.com/choko510/aiagent-md/pull/166) (`integration/ui-wave4-cross-platform` -> `main`) に P1-01 / P1-02 / P1-03 / P2 修正（`caa87295d15de618ae65b9c4fcad2b74edb8ed62`）を統合し、最終独立統合レビュー `ACCEPT` のうえ CI 検証 SHA `98004040cc7ad6a05fdaac29809a774a71fb37c9` で **GitHub Actions 13/13 PASS**（PostgreSQL 16 実E2E・10,050行カーソル・Studio Gateway RPC・Compose Isolation 含む）を確認済み。Wave 5 は未着手・明示除外。
- **残存外部ゲート (`PARKED_EXTERNAL`)**: iOS Native/Simulator（macOS/Xcode 不在）、Android 実機・署名鍵（実機未接続）、Windows Authenticode 署名証明書。
