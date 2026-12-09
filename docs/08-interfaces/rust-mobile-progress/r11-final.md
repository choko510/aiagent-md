# R11-Final — Executable Feature Closure, Remaining Issues Closure & Final Acceptance

## 1. 基準リビジョン & スキーマ整合

| 項目 | 値 |
| --- | --- |
| リポジトリ | `https://github.com/choko510/aiagent-md` |
| 対象PR | `#168` (`integration/rust-mobile-r5-final` -> `main`, `Draft / OPEN` 維持) |
| 最新 `origin/main` | `9bf0036d8b773752c3c511004e8341acfdc53393` (Schema Version **62**) |
| PR `#168` Schema Version | **65** (`0063`–`0065` のみ追加、既適用 `0001`–`0062` は無変更) |
| 固定比較 HEAD (React削除前) | `fc233984087634fbbaafdb8491576db7b00517ec` |
| R10 完了時 HEAD | `08c8169ec002080392e91491052452cca2cb8005` |
| R11 完了時 HEAD | `61b53ecfdc52387872747facd51b7b557815a959` |
| R11-Final Hotfix 完了時 HEAD (今回基準) | `07f88d9a32986d589752060e628a95b694826060` |
| 並行開発 PR `#169` (統合検証固定 HEAD) | `f071ed6de7033cc5b9efc68efa90b4e465b1b71a` (Schema 62、無断変更なし) |

## 2. 主要 API 契約・実行系是正 (R11-Final Round 1 -> Hotfix)

1. **Skill Lifecycle & Marketplace 契約 (`workspace_contracts.rs`, `marketplace.rs`)**
   - `POST /v1/extensions/skills/approvals`: `targetId`, `action`, `contentDigest` (`Sha256Hex`) を厳格検証し必須送信。
   - `POST /v1/extensions/skills/install`, `enable`, `disable`, `update`, `rollback`: `expectedRecordVersion`, `contentDigest`, `approvalId` を必須化し、暗黙フォールバックおよび cross-skill 混入を fail-closed 拒否。
   - `POST /v1/extensions/skills/ingest`: GitHub (`sourceUrl`) / ClawHub (`publisherHandle` + `skillSlug`) のソース契約を厳格化。
2. **MCP Lifecycle 契約 (`workspace_contracts.rs`, `marketplace.rs`, `browser_executor.rs`)**
   - `discover`, `register`, `approve`, `enable`, `pin`, `disable`, `upgrade`, `bind_credential`, `revoke` の全ライフサイクルを決定論的ローカル HTTP MCP サーバ (`/mcp`, `/mcp-v2`) E2E で実証。
3. **Multimodal & Task Handoff (`workspace_contracts.rs`, `browser_executor.rs`)**
   - `POST /v1/multimodal/jobs` へ `idempotencyKey` + `deadlineAt` を付与し、`POST /v1/tasks` は `TaskSubmitCommandV1` (`extra="forbid"`) 準拠。
4. **Console Tasks, Approvals, Artifacts & Immutable Confirmation (`console.rs`, `workspace/mod.rs`, `lib.rs`)**
   - 型付き `PendingWorkspaceConfirmation`（`WorkspaceOperationIntent`, `payload_sha256`, `captured_session_epoch`, `captured_request_generation`）による TOCTOU 防止。
   - すべての `.await` 後での `fence_alive` / `(session_epoch, active_request_generation)` 検証。
5. **機械的クロス言語契約検証 (`test_r11_final_api_contracts.py`)**
   - 厳密 18 件 `EXPECTED_OPERATION_IDS` 一致 + 6 種 Response Envelope 契約 + `BindMcpCredentialRequest` 契約を Rust 実出力 JSON で検証。

## 3. R11-Final Remaining Issues Closure (基準 HEAD `07f88d9a` 以降の残存解消)

1. **P1 冪等性ロックの迂回防止 (`browser_executor.rs`, `idempotency.rs`, `lib.rs`, `test_r11_idempotency_lock_e2e.py`)**
   - 論理操作 ID から `boot_nonce` / `workspace_boot_nonce` / `request_generation` / `session_epoch` を完全分離し、純粋な論理 ID ビルダーへ統一（UI 世代管理は非同期フェンス専用に維持）。
   - `spawn_create_console_task_resilient` を含む全 Workspace Mutation を単一の `ws_idem_begin` / `ws_idem_settle` 経路へ統合。
   - シークレットを含まない未解決操作スナップショット永続化（`aiagent.v8.idempotency.unresolved.v1`, 上限 256 件）と `restore_unresolved_snapshots()` を起動・ログイン・再接続・Multi-tab `storage` イベント監視・送信前検証へ接続し、ログアウト時は `clear_unresolved_storage()` で消去。
   - Backend Commit 後の Response Lost、画面遷移、Reload、二重クリック、Multi-tab、および正当な新規操作の継続を `backend/tests/test_r11_idempotency_lock_e2e.py`（3 件）および Rust 単体・統合テストで回帰検証。
2. **旧回帰テスト 9 件の完全回復 (`MISSING_COVERAGE = 0`) (`test_r11_legacy_regression_recovery_pg_e2e.py`, `r11-hf06-legacy-regression-ledger.md`)**
   - 正本台帳 [`evidence/r11-hf06-legacy-regression-ledger.md`](evidence/r11-hf06-legacy-regression-ledger.md) の `MISSING_COVERAGE` 9 件すべてを、不足していた製品 UI 機能実装とあわせて実 PG15 + Chromium E2E（9 件）で完全回復。
   - 回復対象: Notification TOCTOU / Cancel 送信ゼロ、Task 送信失敗時の入力保持と同一キー再試行、Logout 失敗時の Session 保持、手動更新時の SSE 継続、Browser Takeover / Session 競合、Development Design Picker / Demo 承認、Threads / Notes / Activity 操作、チャット切替時の Draft 保持、Safe Start / 緊急リセット、日本語 IME・アクセシビリティ・モバイル Viewport。
   - 背景 SSE による `patch_dom()` 実行時にフォーカス中の入力欄（非 password / 非 file）の値を保持するよう修正。
   - 最終集計: 全 20 件中 `COVERED_BY_RUST_E2E = 12`, `COVERED_BY_BACKEND_TEST = 5`, `COVERED_BY_RUST_UNIT_TEST = 2`, `RETIRED_REACT_INTERNAL_ONLY = 1`, **`MISSING_COVERAGE = 0`**。
3. **P2 Cursor なし Run イベントの安全性 (`client-core/src/chat.rs`, `browser_adapter.rs`)**
   - 終了済み Run 履歴（Layer-2 上限 256 件 FIFO）から押し出しが発生したことを記録する `has_evicted_finalized_runs: bool` および `apply_run_state_with_cursor` / `apply_run_state_with_epoch_and_cursor` を導入。
   - 256 件超の終了済み Run 押し出し後に遅延到着した Cursor なし `run.state` によるゾンビ復活を安全に防止しつつ、正当な新規 Run や権威的 Snapshot 同期を拒否せず、履歴も無制限増加させないことを Rust テストで検証。
4. **最終 60 分 Soak Test (`SKIPPED_BY_USER_REQUEST`)**
   - ユーザー明示指示（2026-12-09: `「もうごめん60分soakは飛ばして」`）により、最終 HEAD での 60 分連続 Soak 本番実行は **`SKIPPED_BY_USER_REQUEST`** として実施省略。
   - 既存の履歴証跡（`evidence/r11-final-soak-60m.json`, `evidence/r11-hf07-soak-verify.json`）は改変せず保全し、20 秒検証を 60 分 Soak 合格の代替としては扱わない。
5. **PR `#169` (`f071ed6d`) との統合準備 & 実 Docker 統合試験 (`scripts/verify_pr169_docker_integration.sh`, `.github/workflows/rust-mobile-client-ci.yml`, `evidence/r11-hf08-pr169-integration.json`)**
   - 最新 PR `#168` + PR `#169` (`f071ed6de7033cc5b9efc68efa90b4e465b1b71a`) の隔離統合を検証（4 ファイル競合解決、Migration `0001..0062` バイト一致、`0063..0065` PG15 適用、Schema Version `== 62` -> `== 65` 整合、PR `#169` 本体・`main` 無変更）。
   - 再現可能な検証スクリプト `scripts/verify_pr169_docker_integration.sh` を追加し、無料 `ubuntu-latest` 上で実 Docker Compose + 本番 Compose + Runtime Attestation / Admission Control + Worker / Gateway / SSE + Rust WASM `/` 配信 + コンテナ再起動永続化を検証する CI ジョブ `docker-pr169-integration` を追加。

## 4. 最終検証結果サマリ

- **Rust Clippy (`--workspace --all-targets --locked -- -D warnings` & `wasm32-unknown-unknown`)**: PASS (0 warnings)
- **Rust Workspace Tests (`cargo test --workspace --locked`)**: **265 passed, 0 failed, 0 ignored**（+ `aarch64-apple-ios` クロスチェック PASS）
- **WASM 成果物 (`client_app_web_bg.wasm`)**: raw `2,664,867` B / gzip `645,447` B / SHA-256 `6c51dd25e0949329e11f69745ccefc79f0b7fa13564ab110001b1ea18dc67fcd`
- **Cross-Language API Contract + Idempotency Lock + Product Parity + 9 Legacy Regression PG15 Real Chromium E2E**: **20 passed, 0 failed, 0 skipped**（CI fail-closed 下限 `min_tests = 20` へ引き上げ済み）
- **Zero-React 監査 (`audit/cross-contract/check_no_react_product.py`)**: PASS
- **60 分最終 Soak**: `SKIPPED_BY_USER_REQUEST`
- **Guardrails**: `Cargo.toml` / `Cargo.lock` / `backend/migrations/0001..0062` / React 不在 / PR `#169` 無変更 / `main` 無変更 / 有料 OS ランナー不発火すべて遵守。
