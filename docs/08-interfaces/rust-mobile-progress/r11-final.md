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
| 並行開発 PR `#169` (統合検証固定 HEAD) | `731b594cc84a167b69b36a5682377fff854aa37a` (Schema 62、無断変更なし) |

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

## 3. R11-Final Remaining Issues Closure (基準 HEAD `07f88d9a` 以降の残存解消 & Round 1 是正)

1. **P1 冪等性ロックの迂回防止 (`browser_executor.rs`, `idempotency.rs`, `reducer.rs`, `lib.rs`, `test_r11_idempotency_lock_e2e.py`)**
   - 論理操作 ID から `boot_nonce` / `workspace_boot_nonce` / `request_generation` / `session_epoch` / `now_ms()` を完全分離し、純粋な論理 ID ビルダーへ統一（UI 世代管理は非同期フェンス専用に維持）。
   - `spawn_create_console_task_resilient` や Approval / Thread / Note / Watch / Notification / Development / Browser Takeover を含む全 Mutation を単一の `ws_idem_begin` / `ws_idem_settle` 経路へ統合し、送信前永続化を徹底。
   - シークレットを含まない未解決操作スナップショットおよび `completed_gen` 世代番号（`PersistedIdempotencyState` v2）を永続化・復元し、起動・ログイン・SSE 再接続・Multi-tab `storage` イベント監視・送信前検証へ接続（ログアウトおよび 401 失効時は `clear_unresolved_storage()` で消去）。
   - Round 2 および外部レビュー指摘（P1-01 / P1-02）を受け、① Reload 後の `completed_gen` 復元＋プレフィックス単位の未解決ガード、② 未解決 256 件上限到達時の切り捨て廃止（fail-closed で新規変更を拒否）、③ ストレージ読み書き失敗・破損 JSON の fail-closed 遮断、④ ストレージ消失による未解決ロック解除の廃止、⑤ Chat `SubmitDraft`/`PostMessage` および残り 11 件の Mutation ハンドラと `spawn_create_console_task_resilient` のエポックフェンスを完全是正（なお、全 Mutation 横断の汎用 Backend Receipt 照合 API は別バックエンド契約タスクとして切り出し、クライアント側は明示的 `reconcile_outcome` 照合に対応）。
   - Backend Commit 後の Response Lost、画面遷移、Reload、二重クリック、Multi-tab、および正当な新規操作の継続を実 PG15 + Chromium ブラウザ E2E を含む `backend/tests/test_r11_idempotency_lock_e2e.py`（4 件）および Rust 単体・統合テストで回帰検証。
2. **旧回帰テスト 9 件の完全回復 (`MISSING_COVERAGE = 0`) (`test_r11_legacy_regression_recovery_pg_e2e.py`, `r11-hf06-legacy-regression-ledger.md`)**
   - 正本台帳 [`evidence/r11-hf06-legacy-regression-ledger.md`](evidence/r11-hf06-legacy-regression-ledger.md) の `MISSING_COVERAGE` 9 件すべてを、不足していた製品 UI 機能実装とあわせて実 PG15 + Chromium E2E（9 件）で完全回復。
   - Round 1 レビュー指摘を受け、Campaign SSE の `ReadableStreamDefaultReader` 増分ストリーミング化、Notification/Watch DOM ID 整合、`ACTIVE_TASK_SSE` リーダ解放、`patch_dom()` フォーカス中入力保持、`validate_segment` / `.await` 後エポックフェンス、および `gatewayConnected=false` 時の不要な `selected_model` 送信による 503 防止を修正。
   - 最終集計: 全 20 件中 `COVERED_BY_RUST_E2E = 12`, `COVERED_BY_BACKEND_TEST = 5`, `COVERED_BY_RUST_UNIT_TEST = 2`, `RETIRED_REACT_INTERNAL_ONLY = 1`, **`MISSING_COVERAGE = 0`**。
3. **P2 Cursor なし Run イベントの安全性 (`client-core/src/chat.rs`, `client-transport/src/sse_client.rs`, `browser_executor.rs`)**
   - 終了済み Run 履歴（Layer-2 上限 256 件 FIFO）から押し出しが発生したことを記録する `has_evicted_finalized_runs: bool` および `apply_run_state_with_cursor` / `apply_run_state_with_epoch_and_cursor` を導入し、`ChatSseEvent::RunState` から `cursor` を実際にパース・配線。
   - Round 2 および外部レビュー指摘（P2-01）を受け、`SseEventKind::RunState` の `cursor` を `client-core`/`client-runtime`/Android/iOS 全経路へ配線し、Layer-2 退避後に未知の Cursor なし `run.state` が到着した場合は `active_streams` へ無条件投入せず（ゾンビ復活を防止したまま）`NeedsAuthoritativeSnapshot` を返して権威的スナップショット再同期を発火させ、新規 `RUNNING` Run の正常表示と履歴 256 件上限を両立することを Rust テストで検証。
4. **最終 60 分 Soak Test (`SKIPPED_BY_USER_REQUEST`)**
   - ユーザー明示指示（2026-12-09: `「もうごめん60分soakは飛ばして」`）により、最終 HEAD での 60 分連続 Soak 本番実行は **`SKIPPED_BY_USER_REQUEST`** として実施省略。
   - 既存の履歴証跡（`evidence/r11-final-soak-60m.json`, `evidence/r11-hf07-soak-verify.json`）は改変せず保全し、20 秒検証を 60 分 Soak 合格の代替としては扱わない。
5. **PR `#169` (`731b594c`) との統合準備 & 実 Docker 統合試験 (`scripts/verify_pr169_docker_integration.sh`, `.github/workflows/rust-mobile-client-ci.yml`, `evidence/r11-hf08-pr169-integration.json`)**
   - 最新 PR `#168` + PR `#169` (`731b594cc84a167b69b36a5682377fff854aa37a`) の隔離統合を検証（競合解決、Migration `0001..0062` バイト一致、`0063..0065` PG15 適用、Schema Version `== 62` -> `== 65` 整合、PR `#169` 本体・`main` 無変更）。
   - Round 1 レビューおよび CI ログに基づき、`aiagent_meta.schema_migrations` 参照修正、`AttestationPhase.FULL_RUNTIME_VERIFIED` 整合、署名鍵パーミッション・Secrets クリーンアップ修正、有効な `POST /v1/tasks` ペイロード + `Idempotency-Key`、NDJSON/配列両対応の `dc ps` 検証、`sentinel/runtime/relay/cell` 稼働確認、および失効時 fail-closed 403/503 プローブを実装。
   - 無料 `ubuntu-latest` 上で実 Docker Compose + 本番 Compose + Runtime Attestation / Admission Control + Worker / Gateway / SSE + Rust WASM `/` 配信 + コンテナ再起動永続化を検証する CI ジョブ `docker-pr169-integration` を実行。

## 4. 最終検証結果サマリ

- **Rust Clippy (`--workspace --all-targets --locked -- -D warnings` & `wasm32-unknown-unknown`)**: PASS (0 warnings)
- **Rust Workspace Tests (`cargo test --workspace --locked`)**: **277 passed, 0 failed, 0 ignored**
- **WASM 成果物 (`client_app_web_bg.wasm`)**: raw `2,752,585` B / gzip `662,113` B / SHA-256 `01fd576faac5ba41fa9a203dbe38a54c71c55f406a4aa408c4cb2c7c75069e0f`
- **Cross-Language API Contract + Idempotency Lock + Product Parity + 9 Legacy Regression PG15 Real Chromium E2E**: **21 passed, 0 failed, 0 skipped**（CI fail-closed 下限 `min_tests = 20`）
- **Zero-React 監査 (`audit/cross-contract/check_no_react_product.py`)**: PASS
- **60 分最終 Soak**: `SKIPPED_BY_USER_REQUEST`
- **Guardrails**: `Cargo.toml` / `Cargo.lock` / `backend/migrations/0001..0062` / React 不在 / PR `#169` 無変更 / `main` 無変更 / 有料 OS ランナー不発火すべて遵守。
