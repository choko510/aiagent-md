# R11-Final — Executable Feature Closure, Last Safety Hotfix & Idempotency / Receipt Contract Closure

## 1. 基準リビジョン & スキーマ・並行 PR 整合

| 項目 | 値 |
| --- | --- |
| リポジトリ | `https://github.com/choko510/aiagent-md` |
| 対象PR | `#168` (`integration/rust-mobile-r5-final` -> `main`, `Draft / OPEN` 維持) |
| 最新 `origin/main` | `9bf0036d8b773752c3c511004e8341acfdc53393` (Schema Version **62**) |
| PR `#168` Schema Version | **65** (`0063`–`0065` のみ追加、既適用 `0001`–`0062` および `0063`–`0065` は無変更、新規 Migration 追加なし) |
| 固定比較 HEAD (React削除前) | `fc233984087634fbbaafdb8491576db7b00517ec` |
| R11-Final Last Safety Hotfix 完了 HEAD (今回基準) | `1b2783320352d9fad29364146d01eb6d0722b147` |
| R11-Final Idempotency & Receipt Closure 検証済み製品コード HEAD | `8c12ad17024ef1c34420b1f7716d5b75a575f4c8` |
| 並行 PR `#169` (`integration/docker-first-selfhosting`) | `2cf93109a749af98617a3e654f336300b7f21670` (Schema 62、無断変更なし、`app.py` 競合は `GET /v1/system/status` に限定) |
| 並行 PR `#170` (`integration/device-native-exec-fastsh`) | `1583968c0193c567c9a6b584bd5245f4350ca3c7` (`device_routes.py` 等、今回変更と非重複・無断変更なし) |
| 並行 PR `#171` (`integration/customization-platform-v2`) | `45c63b4a23c9a6f123d7e28e68719fc9cbbb5ad3` (Migration `0066` 使用、今回新規 Migration ゼロにより番号競合ゼロ、Customization UI/機能無変更) |

## 2. R11-Final Idempotency & Receipt Contract Closure (基準 HEAD `1b278332` 以降の是正)

1. **アカウント間の未解決操作上書き防止 (P1 — CLOSED)**
   - `PersistedIdempotencyState` を `version: 3` へ拡張し、未解決スナップショットの永続化・復元・マージ・削除・照合キーを複合キー `(scope_fingerprint, logical_op_id)` へ統一（`browser_executor.rs::merge_and_encode_unresolved_snapshots_at`）。
   - `completed_gen`・`completed_gen_updated_at_ms`・`generation_floor` を `scoped_completed_gen: BTreeMap<String, ScopedGenerationState>` でアカウント単位に完全分離。
   - 既存 v1（bare array）および v2（unscoped `completed_gen`）からの安全な後方互換移行を実装。同一アカウント再ログイン時は未解決ロックを維持し、別アカウントの操作記録を上書き・削除しないことを 2 アカウント交互ログイン / Multi-tab / Reload / 片方決済の回帰テストで検証。
2. **`completedGen` の世代番号巻き戻り防止 (P2 — CLOSED)**
   - 単純な上限引き上げを行わず、スコープ単位の単調増加ウォーターマーク `generation_floor: u64`（+ `generation_floor_updated_at_ms`）を `client-core/src/idempotency.rs` および `PersistedIdempotencyState` v3 に導入。
   - 512 件上限で保持期限内のエントリが退避される際、`generation_floor = max(generation_floor, evicted.generation)` を更新し、`current_generation(base_id)` が `max(map[base_id], generation_floor)` を返すことで、512 件超・2048 件超の長時間利用・Reload・Multi-tab でも O(1) 空間計算量のまま世代番号巻き戻りおよびキー再利用をゼロ化（期限切れエントリは `generation_floor` を進めず安全に刈り込み、未解決操作は一切削除しない）。
3. **汎用 Backend Receipt API 実装 (`GET /v1/idempotency/receipts/{operation_key}` — CLOSED)**
   - 新規読み取り専用ルータ `backend/packages/api/src/aiagent_api/idempotency_receipt_routes.py` を追加（新規 Migration なし、`app.py` への最小マウントのみ）。
   - 権威的スコープ `(tenant_id, actor_user_id, operation_name, operation_key)` を認証済みセッションと PostgreSQL RLS (`db.tx(tenant=s.tenant_id)` + `set_config('aiagent.owner_user_id', ...)`) で強制し、Cross-tenant / Cross-user 照会は常に `NOT_FOUND` を返却。シークレット・生ペイロードは一切返却しない。
   - 既存権威テーブルを再利用して 9 ファミリ（`task.submit` / `api.idempotency`, `chat.send_message`, `space.proposal`, `skill.lifecycle`, `marketplace.job`, `multimodal.upload`, `multimodal.job`, `artifact.job`, `approval.decision`）の `COMMITTED` / `IN_PROGRESS` / `NOT_FOUND` / `EXPIRED` を返却。
   - 期限切れ行が残存する場合のみ `EXPIRED` を返し、削除済み行は推測せず `NOT_FOUND` を返却。レスポンスに `"absenceProvesNotExecuted": false` を明示し、`NOT_FOUND` / `EXPIRED` を「未実行の証明」として扱わない契約を強制。
4. **Rust クライアント Receipt 照合接続 (`IdempotencyTracker::reconcile_outcome` — CLOSED)**
   - `client-transport/src/routes.rs` に `idempotency_receipt(operation_key, operation_name)` を追加。
   - `ReconciliationUiStatus`（`Idle` / `Reconciling` / `ConfirmedCommitted` / `InProgress` / `UnknownLocked` / `Unreconcilable`）と UI コントロール（`#v8-reconcile-unresolved-btn`, `#v8-reconciliation-status`）を導入し、照合中・完了・処理中・結果不明・照合不能を明確に区別。
   - 全 Mutation ファミリを対応する Backend Receipt `operationName` へマッピングし、専用 Receipt テーブルを持たないファミリは推測せず `Unreconcilable` としてロック維持。`IN_PROGRESS` / `NOT_FOUND` / `EXPIRED` では絶対に自動アンロックや新規キー再実行を行わない。緊急停止の独立安全経路（`spawn_device_emergency_stop`）は完全維持。
5. **Approval 照合の厳密化 (P2 — CLOSED)**
   - `GET /v1/tasks/{task_id}` の approval DTO および `approval.decision` Receipt に `decidedBy`（`decided_by_json->>'id'`）を追加（後方互換）。
   - `ApprovalDecisionExpectation`（`approval_id`, `requested_decision`, `expected_record_version`, `request_sha256`, `actor_user_id`）を未解決 Approval 操作に保持し、`reconcile_unresolved_from_task_approvals` および `apply_receipt_reconciliation` 双方で Decision 一致・Actor 一致・Digest 一致・`record_version == expected + 1` を厳密検証。
   - 不一致・別ユーザー決済は `APPROVAL_DECISION_CONFLICT`（`ConfirmedFailedDefinitive`）、期限切れは `APPROVAL_EXPIRED`、失効は `APPROVAL_REVOKED`、`PENDING` および期待情報のない旧スナップショットは結果不明ロック維持とし、自身の操作成功との誤認を完全防止。

## 3. 最終検証結果サマリ

- **Rust Clippy (`--workspace --all-targets --locked -- -D warnings` & `wasm32-unknown-unknown`)**: PASS (0 warnings)
- **Rust Workspace Tests (`cargo test --workspace --locked`)**: **291 passed, 0 failed, 0 ignored**
- **WASM 成果物 (`client_app_web_bg.wasm`)**: raw `2,950,436` B / gzip `709,364` B / SHA-256 `a2845e8fc4351f8702fd689c8db635fc6f369490909f038a087f87c0367ce4a4`
- **Backend Receipt API PG15 契約テスト (`backend/tests/test_idempotency_receipt_api.py`)**: **7 passed, 0 failed, 0 skipped**
- **Cross-Language API Contract + Idempotency Lock + Product Parity + 9 Legacy Regression PG15 Real Chromium E2E**: **PASS**（CI Run `48458415878` / Job `148852333485`、全 28 件 PASS）
- **PR `#168` + PR `#169` (`2cf93109a749af98617a3e654f336300b7f21670`) 実 Docker 統合試験**: **PASS**（CI Run `48458415878` / Job `148852333451`）
- **全必須 PR CI チェック (`8c12ad17024ef1c34420b1f7716d5b75a575f4c8`)**: **21/21 PASS**（全 8 ワークフロー成功、有料 opt-in Windows/iOS 2 ジョブは `skipped` 維持）
- **独立コードレビュー**: Round 1 (`NEEDS_FIX`: 2 P1 + 2 P2) -> Round 2 (`NEEDS_FIX`: 1 P2) -> Round 3 **PASS (0 P0, 0 P1, 0 P2)** on `8c12ad17024ef1c34420b1f7716d5b75a575f4c8`
- **Zero-React 監査 (`audit/cross-contract/check_no_react_product.py`)**: PASS
- **60 分最終 Soak**: `SKIPPED_BY_USER_REQUEST`（未検証として記録維持、再実行なし）
- **Guardrails**: `Cargo.toml` / `Cargo.lock` / `backend/migrations/0001..0065` 無変更 / React 不在 / PR `#169`・`#170`・`#171`・`main` 無変更 / 有料 OS ランナー不発火すべて遵守。
