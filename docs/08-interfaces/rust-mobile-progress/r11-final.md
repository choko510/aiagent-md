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
---

## 4. R12-Final — Unified Operation Safety & Receipt Closure (基準 HEAD `8650b5ea` 以降の是正)

PR `#171`（Customization Platform v2, Migration `0066`）統合後の `8650b5ea6578b3ef7062b7e25d76eb03bc245dc1` を基準とし、以下の P1-01〜P1-04 および残存 P2 をすべて PR `#168` へ集約是正した（検証済み製品コード HEAD: `33347901218256b3d12ed1569776279206d4287e`）。

1. **P1-01: SQL ワイルドカード問題の完全解消 (`ui_customization_v2.py` / `idempotency_receipt_routes.py`) — CLOSED**
   - `LIKE '__confirm_%%'` / `NOT LIKE '__confirm_%%'` を全件 `starts_with(guard_key, '__confirm_')` / `NOT starts_with(guard_key, '__confirm_')` へ置換し、InMemory (`startswith("__confirm_")`) と PostgreSQL の挙動を完全一致。
   - GC・未解決操作 64 件上限・Receipt 取得・通常レコード取得を一括修正し、未解決操作は GC で一切削除しない。`abconfirmx.example` を用いた実 PG15 回帰テストで検証済み。
2. **P1-02: Receipt 操作識別・名前空間統一と衝突防止 — CLOSED**
   - `GET /v1/idempotency/receipts/{operation_key}?operationName=ui.v2.capability` および `GET /v1/ui/v2/capabilities/receipts/{operation_key}` で `extensionId` を必須化（欠損・空白時は HTTP 400 `EXTENSION_ID_REQUIRED`）。
   - 複数候補を更新日時降順で解決する `ORDER BY updated_at DESC LIMIT 1` フォールバックを Postgres / InMemory / Route 全箇所で廃止。
   - Receipt に `extensionId`・`capabilityId`・`operationId`・`payloadSha256`・`artifactSha256`・認証済み `scope` (`tenantId`/`userId`/`workspaceId`)・`operationKey`・`operationName`・`authoritativeProof`・`outcomeClassification`・`sideEffects`（シークレット除外）を含め、クライアント側で厳密照合（不一致・欠損・`RECONCILED_NOT_EXECUTED` の `authoritativeProof=false`・V2 `COMMITTED` の `outcomeClassification` 欠損はすべて fail-closed でロック維持）。
   - `_build_v2_guard_key` / `_build_downstream_op_key` により `[:256]` 切り詰め衝突と拡張機能間・下流操作間の衝突を解消しつつ、既存未解決操作の後方互換フォールバックを維持。
3. **P1-03: Customization V2 と共通冪等性基盤の統合 — CLOSED**
   - 重複した冪等性基盤を新設せず、既存の `IdempotencyTracker`・永続化 v3・Receipt API・`reconcile_outcome()` を再利用。
   - 論理操作 ID を時刻・UI 世代から分離し、副作用送信前に未解決操作を永続化。通信切断・タイムアウト・不正応答は `UnknownNeedsReconciliation` としてロック維持し、新規キーによる盲目再実行を禁止。
   - `spawn_v2_capability_receipt_lookup()` を製品 UI 復旧導線（`#v8-reconcile-unresolved-btn` / `data-v2-reconcile-capability-receipt`）へ接続し、Reload / 再接続 / Multi-tab / Logout / 同一アカウント再ログイン / 別アカウント切替および緊急停止独立経路を維持。
   - **検証区分**: Web (WASM) は実 PG15 + 実 Chromium E2E（`test_r12_final_unified_safety_e2e.py`）で検証済み。Desktop (Windows egui) / Android (JNI) / iOS (FFI) は Rust ホスト契約テスト・Linux/Android CI ビルドで `extensionId` 検証付きの復旧導線を検証済み（実機ランタイム検証は別区分）。
4. **P1-04: 複合副作用 (`context.compact.run`) の成功・失敗判定厳密化 — CLOSED**
   - `completed_at` の存在のみによる成功判定を廃止し、`COMMITTED_SUCCESS` / `COMMITTED_FAILURE` / `IN_PROGRESS` / `OUTCOME_UNKNOWN` を HTTP Status・Response Schema (`taskId`/`id`)・Resource ID・Operation Identity から厳密分類。
   - 圧縮メッセージのみ成功し下流タスクが HTTP 4xx/5xx・破損 JSON・`IN_PROGRESS`・未確定となった部分成功ケースで全体を成功扱いせず、復旧時に既完了副作用を重複実行しないことを実 PG15 で検証済み。
5. **残存 P2 の同時是正 — CLOSED**
   - MCP 直接レジストリ操作の `marketplace.job` 誤マッピングを除去（未対応ファミリは推測せず `None`）。
   - 永続化 v2 → v3 移行時のアカウント間リーク防止を徹底。

### R12-Final 最終検証証跡 (`33347901218256b3d12ed1569776279206d4287e`)

- **Rust Clippy (`--workspace --all-targets --locked -- -D warnings` & `wasm32-unknown-unknown`)**: PASS (0 warnings)
- **Rust Workspace Tests (`cargo test --workspace --locked`)**: **425 passed, 0 failed, 0 ignored**
- **Ruff Lint & Format**: PASS
- **Backend PG15 契約・回帰テスト (`test_idempotency_receipt_api.py` + `test_r12_consent_receipt_and_unresolved_ops.py` + `test_r12_final_unified_safety_e2e.py`)**: ローカル PG15 非ブラウザ **27 passed, 0 failed** ＋ CI 実 PG15 + 実 Chromium E2E **PASS**（CI Run `48560877999` / Job `149215110328`）
- **PR `#168` + PR `#169` (`2cf93109a749af98617a3e654f336300b7f21670`) 実 Docker 統合試験**: **PASS**（CI Run `48560877999` / Job `149215114261`、Schema 66）
- **全必須 PR CI チェック**: **21/21 PASS**（有料 opt-in Windows/iOS 2 ジョブは `skipped` 維持）
- **独立コードレビュー**: Round 1 (`NEEDS_FIX`: 1 P1 + 1 P2 on `c1d78bc2` -> `33347901` で修正) -> Round 2 **PASS (0 P0, 0 P1, 0 relevant P2)**
- **60 分最終 Soak**: `SKIPPED_BY_USER_REQUEST`（未検証として維持）
- **Guardrails**: `Cargo.toml` / `Cargo.lock` / `backend/migrations/0001..0066` 無変更 / React 不在 / PR `#168` `Draft / OPEN` 維持 / 他 PR・`main` 無変更。
