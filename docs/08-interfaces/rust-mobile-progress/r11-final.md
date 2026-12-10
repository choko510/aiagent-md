# R11-Final — Executable Feature Closure, Remaining Issues Closure & Last Safety Hotfix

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
| R11-Final Hotfix 完了時 HEAD | `07f88d9a32986d589752060e628a95b694826060` |
| Last Safety Hotfix レビュー基準 HEAD | `0ce5aa03b26d19ae953c745922ba6288863174be` |
| Last Safety Hotfix 製品コード確定 HEAD | `d3757ced865a92857d89c18fb35d223b60e90d5d` |
| 並行開発 PR `#169` (最新統合検証固定 HEAD) | `2cf93109a749af98617a3e654f336300b7f21670` (Schema 62、無断変更なし) |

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

## 3. R11-Final Remaining Issues Closure & Last Safety Hotfix

1. **P1 緊急停止の安全性修正 (`product_workspace.rs`, `browser_executor.rs`, `console.rs`, `web_app_tests.rs`)**
   - `spawn_device_emergency_stop()` を通常 Mutation の `IdempotencyTracker` / ストレージ障害 fail-closed 経路から独立させ、ストレージ破損や 256 件容量上限時でも緊急停止が常に送出可能となる独立安全経路 (`prepare_device_emergency_stop` / `build_device_emergency_stop_request` / `parse_device_emergency_stop_confirmed` / `apply_device_emergency_stop_results`) を実装（通常 Mutation の fail-closed 方針は維持）。
   - Backend 契約 (`POST /v1/devices/{id}/emergency-stop`、自然冪等・`Idempotency-Key` 不要) に沿いつつ、認証・認可・CSRF・全 `.await` 跨ぎの `session_epoch` フェンスを維持。
   - `EmergencyStopStatus` (`Idle` / `Requesting` / `Confirmed` / `Failed` / `Unknown`) と UI バッジ (`#v8-device-estop-status`) を導入し、Backend が `device.emergencyStopped == true` を確認するまで停止確認済み表示を行わないことを保証。ストレージ破損・容量上限・通信切断の回帰テスト (`hotfix1_emergency_stop_independent_under_storage_fault_and_256_cap_and_confirms_only_on_backend`) を追加。
2. **P2 `completedGen` 永続化容量管理 (`idempotency.rs`, `browser_executor.rs`, `web_app_tests.rs`)**
   - `PersistedIdempotencyState` v2 に `completed_gen_updated_at_ms` を追加し、Backend の冪等性保持契約に沿った保持期限（Chat `web-msg-*` は 30 日 = `2,592,000,000 ms`、その他は 24 時間 = `86,400,000 ms`）および上限 (`MAX_PERSISTED_COMPLETED_GEN_ENTRIES = 512`) による安全な期限切れ・容量刈り込みを実装。
   - 未解決操作および未解決操作が存在するプレフィックスの `completedGen` は絶対に削除せず、世代番号の巻き戻りおよび冪等性ロックの迂回を防止。Reload・Multi-tab・長時間利用の回帰テストを追加。
3. **P2 未解決操作の照合 & ログアウト/401/同一アカウント再ログイン安全性 (`idempotency.rs`, `browser_executor.rs`, `test_r11_idempotency_lock_e2e.py`)**
   - 既存 Backend API を用いた権威的状態照合 (`reconcile_unresolved_from_messages_page`: `GET /v1/ui/channels/{id}/messages` の `idempotencyKey`、`reconcile_unresolved_from_task_approvals`: `GET /v1/tasks/{id}` の terminal `approvals`) と安全なロック解除経路を配線。
   - ログアウトおよび 401 `NeedsReauth` でシークレットを含まない `scope_fingerprint` 付き未解決ロックを削除しない方針へ修正し、同一アカウントへの再ログインで結果不明操作のロックが維持され、別アカウントとは分離されることを Rust テストおよび実 PG15 + Chromium E2E (`test_r11_idempotency_lock_e2e.py`) で検証。
   - **統合キャンペーン残課題（汎用 Backend Receipt API 契約）**: Chat / Approval 以外の全 Mutation ファミリ横断で権威的照合を行うための汎用 Receipt 照合 API は大規模 Backend 変更を避け、統合キャンペーン残課題として以下契約を記録:
     - `GET /v1/idempotency/receipts/{operation_key}`（認証・テナント境界必須、`scope = (tenant_id, actor_user_id, operation_name, operation_key)`、返却: `{status: "COMMITTED" | "IN_PROGRESS" | "NOT_FOUND" | "EXPIRED", httpStatus, resourceId, completedAt, expiresAt}`、保持期限は `agent.api_idempotency` の 24h TTL に準拠）。
4. **旧回帰テスト 9 件の完全回復 (`MISSING_COVERAGE = 0`) (`test_r11_legacy_regression_recovery_pg_e2e.py`, `r11-hf06-legacy-regression-ledger.md`)**
   - 全 20 件中 `COVERED_BY_RUST_E2E = 12`, `COVERED_BY_BACKEND_TEST = 5`, `COVERED_BY_RUST_UNIT_TEST = 2`, `RETIRED_REACT_INTERNAL_ONLY = 1`, **`MISSING_COVERAGE = 0`**。
5. **P2 Cursor なし Run イベントの安全性 (`client-core/src/chat.rs`, `client-transport/src/sse_client.rs`, `browser_executor.rs`)**
   - Layer-2 履歴 256 件上限 + `has_evicted_finalized_runs` + `NeedsAuthoritativeSnapshot` による権威的再同期を全経路で維持。
6. **最終 60 分 Soak Test (`SKIPPED_BY_USER_REQUEST`)**
   - ユーザー明示指示により最終 HEAD での 60 分連続 Soak 本番実行は **`SKIPPED_BY_USER_REQUEST`** を維持（再実行せず、既存履歴証跡 `r11-final-soak-60m.json` / `r11-hf07-soak-verify.json` を改変せず保全）。
7. **最新 PR `#169` (`2cf93109a749af98617a3e654f336300b7f21670`) との統合確認 (`scripts/verify_pr169_docker_integration.sh`, `.github/workflows/rust-mobile-client-ci.yml`, `evidence/r11-hf08-pr169-integration.json`)**
   - 参照先を旧 HEAD `731b594c` から最新 HEAD `2cf93109a749af98617a3e654f336300b7f21670` へ更新し、無料 `ubuntu-latest` CI 上の実 Docker 統合ジョブ (`docker-pr169-integration`, Run `48448331410` / Job `148817752964`) を再実行し **`REAL_DOCKER_PR168_PR169_INTEGRATION_PASS`**（Schema 65, Compose 7 profile, `sentinel`/`runtime`/`relay`/`cell` 再起動前後 healthy, `wasmBytes = 2,830,857`, 失効時 fail-closed 拒否）を確認。

## 4. 最終検証結果サマリ

- **Rust Clippy (`--workspace --all-targets --locked -- -D warnings` & `wasm32-unknown-unknown`)**: PASS (0 warnings)
- **Rust Workspace Tests (`cargo test --workspace --locked`)**: **283 passed, 0 failed, 0 ignored**
- **WASM 成果物 (`client_app_web_bg.wasm`)**: raw `2,830,857` B / gzip `677,246` B / SHA-256 `0b226ef62d57435361750fecd5e5f319485de35f23ede9116130fac5a9a2fa06`
- **Cross-Language API Contract + Idempotency Lock + Product Parity + 9 Legacy Regression PG15 Real Chromium E2E**: **21 passed, 0 failed, 0 skipped** (`RUST_WEB_PG_E2E_FAIL_CLOSED_PASS tests=21 skipped=0 flows=16/16`, CI Run `48448331410` / Job `148817752973`)
- **PR `#168` + PR `#169` (`2cf93109a749af98617a3e654f336300b7f21670`) 実 Docker 統合試験**: **PASS** (`REAL_DOCKER_PR168_PR169_INTEGRATION_PASS`, CI Run `48448331410` / Job `148817752964`, Artifact `16355489470`)
- **全必須 GitHub Actions CI**: **8/8 SUCCESS**（iOS / Windows 有料ランナーは `skipped`）
- **Zero-React 監査 (`audit/cross-contract/check_no_react_product.py`)**: PASS
- **60 分最終 Soak**: `SKIPPED_BY_USER_REQUEST`
- **独立レビュー区分**:
  - 既実施 Round 4: Reviewer A/B は独立レビュー PASS、Reviewer C 相当はメインセッション代替確認（独立レビューと明確に区別）。
  - 今回 Last Safety Hotfix (`d3757ced`): 独立読み取り専用レビュー **`PASS`**（P0: 0 / P1: 0 / P2: 0）。
- **Guardrails**: `Cargo.toml` / `Cargo.lock` / `backend/migrations/0001..0062` / React 不在 / PR `#169` 無変更 / `main` 無変更 / 有料 OS ランナー不発火すべて遵守。
