# PR #162 Migration・契約衝突分析 & 統合計画 (R0-C)

- **作成日**: 2026-12-07
- **担当**: R0-C (Security / Platform Integration / CI Planning & PR #162 Migration Conflict Analysis)
- **対象リポジトリ**: `choko510/aiagent-md`
- **作業ブランチ**: `feat/rust-mobile-r0-c-security-ci-migration`

---

## 1. 基準リビジョンおよび差分サマリー

| ブランチ / Ref | PR | 確認済み HEAD SHA | `origin/main` からのコミット数 | `APP_SCHEMA_VERSION` | 備考 |
|---|---|---|---|---|---|
| `origin/main` | — | `9665cdcc4337afbf6ab425970a7fbdc2769b0282` | 0 (共通 merge-base) | `52` | 既存不変ベースライン (`0001`–`0052`) |
| `origin/integration/ui-wave4-cross-platform` | PR #166 | `44f3d7b3a1ef368385d1de4ae8fd12d818ef1bf6` | +77 | `55` | Spaces V8 / AI Studio / Chat Runtime & Cursor (`0053`–`0055`) |
| `origin/integration/be-wave9-final` | PR #162 | `46c4d76878843498927626179eec354944672c7b` | +32 | `60` | Backend Completion Campaign R1–R8 (`0053`–`0060`) |

- 両ブランチの共通祖先 (`git merge-base`) はいずれも `origin/main` (`9665cdcc4337afbf6ab425970a7fbdc2769b0282`)。
- `backend/` 配下の変更ファイル数: PR #166 = **31 ファイル**、PR #162 = **82 ファイル**、共通変更（交差） = **9 ファイル**。

---

## 2. DB Migration 番号衝突およびスキーマ差分分析

### 2.1 不変ベースライン (`0001`–`0052`)

`origin/main` にマージ済みの `0001_core.{up,down}.sql` 〜 `0052_ntlint_dry_run_history_get.{up,down}.sql` は **絶対不変** とする。
`backend/packages/core/src/aiagent_core/migrate.py` は以下の不変条件を強制している：

1. `discover()` は `0001` から連番（欠番・重複不可）であることを要求する（違反時は `MigrationError`）。
2. `up()` は `aiagent_meta.schema_migrations` に記録済みの各バージョンについて `checksum_sha256` を再計算・照合し、1 バイトでも異なれば **fail-closed** (`checksum mismatch for applied migration`) で停止する。
3. `check_compatible()` は `agent.schema_control.schema_version >= APP_SCHEMA_VERSION` かつ `min_compatible_{reader,writer} <= APP_SCHEMA_VERSION` を満たさない限り API / Runtime / Gateway の起動を拒否する。

### 2.2 `0053` 以降の番号衝突マトリクス

| 番号 | PR #166 (`ui-wave4-cross-platform`) | PR #162 (`be-wave9-final`) | 衝突種別 |
|---|---|---|---|
| `0053` | `0053_ui_spaces_v8.{up,down}.sql` | `0053_backend_completion_durable.{up,down}.sql` | **番号衝突 (HARD)** |
| `0054` | `0054_ui_customization_releases.{up,down}.sql` | `0054_r2_authority_and_settlement.{up,down}.sql` | **番号衝突 (HARD)** |
| `0055` | `0055_ui_chat_runtime_and_cursor.{up,down}.sql` | `0055_r4_goal_kinds_and_cost_fn.{up,down}.sql` | **番号衝突 (HARD)** |
| `0056` | *(なし)* | `0056_r5_unknown_usage_guard.{up,down}.sql` | PR #162 専有 |
| `0057` | *(なし)* | `0057_r6_residual_closure.{up,down}.sql` | PR #162 専有 |
| `0058` | *(なし)* | `0058_r6_memory_and_c_closure.{up,down}.sql` | PR #162 専有 |
| `0059` | *(なし)* | `0059_r7_execution_closure.{up,down}.sql` | PR #162 専有 |
| `0060` | *(なし)* | `0060_r8_idempotent_memory_commit.{up,down}.sql` | PR #162 専有 |

- **統合後の最終スキーマ版数**: `52 (main) + 8 (PR #162) + 3 (PR #166) = 63` (`APP_SCHEMA_VERSION = 63`)。

### 2.3 DDL オブジェクト・テーブル・関数・制約の差分と衝突有無

#### PR #166 追加・変更オブジェクト (`0053`–`0055`)
- **`0053_ui_spaces_v8`**:
  - 新規テーブル (6): `agent.ui_spaces`, `agent.ui_channels`, `agent.ui_threads`, `agent.ui_messages`, `agent.ui_notes`, `agent.ui_space_proposals`
  - インデックス: `ui_spaces_scope_idx`, `ui_channels_space_idx`, `ui_channels_one_default_idx`, `ui_threads_channel_idx`, `ui_messages_idem_uniq_idx`, `ui_messages_channel_idx`, `ui_messages_task_idx`, `ui_notes_scope_idx`, `ui_space_proposals_channel_idx`
- **`0054_ui_customization_releases`**:
  - 新規テーブル (4): `agent.ui_customization_drafts`, `agent.ui_customization_releases`, `agent.ui_customization_installs`, `agent.ui_customization_revocations`
  - インデックス: `ui_customization_drafts_scope_idx`, `ui_customization_releases_scope_idx`, `ui_customization_releases_ext_idx`, `ui_customization_revocations_scope_idx`
- **`0055_ui_chat_runtime_and_cursor`**:
  - `ALTER TABLE agent.ui_messages` (`reply_to_message_id`, `delivery_status`, `updated_at` 等の後方互換列追加)
  - インデックス: `ui_messages_one_assistant_per_run_idx`, `ui_messages_run_lookup_idx`, `ui_messages_channel_cursor_idx`, `ui_messages_thread_cursor_idx`
  - RLS ポリシー: `ui_messages_runtime_select`, `ui_messages_runtime_insert`, `ui_messages_runtime_update`, `ui_messages_tool_gateway_select`

#### PR #162 追加・変更オブジェクト (`0053`–`0060`)
- **`0053_backend_completion_durable`**:
  - 新規テーブル (4): `agent.feedback_learning_entries`, `agent.persistent_goals`, `agent.persistent_goal_events`, `agent.notification_digest_queue`
- **`0054_r2_authority_and_settlement`**:
  - 新規テーブル (4): `agent.persistent_goal_settlements`, `agent.telegram_pairing_challenges`, `agent.telegram_pairings`, `agent.telegram_seen_updates`
- **`0055_r4_goal_kinds_and_cost_fn`**:
  - `ALTER TABLE agent.persistent_goals`
  - 新規テーブル (1): `agent.persistent_goal_pending_settlements` (RLS 強制)
  - 新規関数 (2): `agent.verified_run_spend_micro_usd(uuid, uuid)`, `agent.memory_consent_granted(uuid, uuid, text)`
- **`0056_r5_unknown_usage_guard`**:
  - 新規関数 (1): `agent.run_has_unknown_usage(uuid, uuid)`
- **`0057_r6_residual_closure`**:
  - `INSERT INTO queue.queues` (新規キュー登録)
  - `ALTER TABLE agent.runs` (`max_cost_micro_usd` 等)、`ALTER TABLE agent.persistent_goals` / `persistent_goal_settlements` / `persistent_goal_pending_settlements`
  - `ALTER TABLE agent.outbox_messages`: `outbox_messages_topic_check` 制約を `CHECK (topic IN ('run', 'notification', 'sse', 'memory_extract'))` に拡張
  - 新規関数 (1): `agent.run_cost_settlement_summary(uuid, uuid)`
- **`0058_r6_memory_and_c_closure`**:
  - 新規テーブル (1): `agent.learned_browser_actions` (RLS 強制)
  - 新規関数 (2): `agent.memory_extract_fetch_run_source(...)`, `agent.memory_semantic_candidates_owner(...)`
- **`0059_r7_execution_closure`**:
  - 新規・更新関数 (4): `agent.memory_extract_fetch_run_context(...)`, `agent.memory_extract_commit_canonical(...)`, `agent.memory_semantic_candidates_owner(...)`, `agent.memory_owner_fetch_authorized_ciphertexts(...)`
- **`0060_r8_idempotent_memory_commit`**:
  - 新規テーブル (1): `agent.memory_extraction_idempotency` (RLS 強制)
  - 新規関数 (1): `agent.memory_extract_commit_canonical_idempotent(...)`

#### スキーマ・API 契約レベルの衝突判定
- **テーブル / 関数 / インデックス / ポリシー名衝突**: **0 件（完全直交）**。PR #166 は `agent.ui_*` 名前空間のみを操作し、PR #162 は `persistent_goals` / `feedback_learning` / `telegram_*` / `memory_*` / `learned_browser_actions` / `agent.runs` / `agent.outbox_messages` を操作する。
- **既存テーブル制約衝突**: **0 件**。PR #162 `0057` の `outbox_messages_topic_check` 拡張（`'memory_extract'` 追加）は既存トピック (`'run'`, `'notification'`, `'sse'`) をすべて包含しており、PR #166 の SSE 配信と完全互換。
- **REST API ルート衝突**: **0 件**。
  - PR #166: `/v1/ui/*` (`ui_spaces_routes.py`), `/v1/ui/studio/*` (`ui_customization_routes.py`)
  - PR #162: `/v1/feedback-learning/*`, `/v1/goals/*`, `/v1/notifications/evaluate`, `/v1/channels/telegram/*`, `/v1/memory/managed/*` (`completion_routes.py`)

---

## 3. 共通変更 Backend ファイル一覧とマージ衝突分析

`git diff --name-only` の交差および `git merge-tree --write-tree` による実シミュレーションの結果、共通変更ファイルは **9 ファイル**（うちコンテンツ衝突 **6 ファイル**、自動マージ可能 **3 ファイル**）である。

| # | ファイルパス | マージ判定 | PR #166 変更概要 | PR #162 変更概要 | 統合時解決方針 |
|---|---|---|---|---|---|
| 1 | `backend/packages/core/src/aiagent_core/migrate.py` | **CONFLICT** | `APP_SCHEMA_VERSION = 55` | `APP_SCHEMA_VERSION = 60` | 統合後 `APP_SCHEMA_VERSION = 63` に設定 |
| 2 | `backend/packages/core/src/aiagent_core/control.py` | **CONFLICT** | `settle_stopped()` / `finish_segment()` に `_persist_ui_chat_terminal_reply()` 追加、`redact_secrets` import (+88/-0) | `check_current()` に `r.max_cost_micro_usd` 追加、`finish_segment()` 成功時に `memory_extract` outbox 挿入 (+38/-2) | 両方のフックを `finish_segment()` / `settle_stopped()` に共存させる（`ui_messages` 永続化と `memory_extract` outbox 挿入は独立トランザクション内操作で順序非依存） |
| 3 | `backend/packages/gateways/src/aiagent_gateways/servers.py` | **CONFLICT** | `build_model_server()` に `model.studio_complete` RPC 登録 (+34/-0) | `build_model_server()` に `memory.semantic.retrieve` RPC 登録、`main_model()` に `extract_worker` 追加 (+53/-2) | 隣接行への RPC 登録のため両方を併記 (`model.studio_complete` + `memory.semantic.retrieve`)、`bg_tasks` は PR #162 側を採用 |
| 4 | `backend/packages/runtime/src/aiagent_runtime/worker.py` | **CONFLICT** | `run_segment()` 呼び出し時の `on_delta` シグネチャ検査・ストリーミングフック (+16/-1) | コストトレーサ、Incarnation フェンス、ResultVerifier、MiddlewareChain、LoopGuard、SubagentCoordinator、定期 Goal Reconciliation (+485/-10) | PR #162 の `RuntimeWorker` 拡張をベースに、PR #166 の `on_delta` ストリーミングフックを `run_segment()` 呼び出し箇所へ合流 |
| 5 | `backend/tests/test_combined_pg.py` | **CONFLICT** | `APP_SCHEMA_VERSION == 55`、`0053`–`0055` スラグ検証 | `APP_SCHEMA_VERSION == 60`、`0053`–`0060` スラグ検証 | `APP_SCHEMA_VERSION == 63`、確定した統合順序（Case A または B）の `0053`–`0063` スラグ一覧へ更新 |
| 6 | `backend/tests/test_combined_surface.py` | **CONFLICT** | `APP_SCHEMA_VERSION == 55`、`range(1, 56)`、`ups[53..55]` | `APP_SCHEMA_VERSION == 60`、`range(1, 61)`、`ups[53..55]` | `APP_SCHEMA_VERSION == 63`、`range(1, 64)`、確定順序の全スラグ検証へ更新 |
| 7 | `backend/packages/api/src/aiagent_api/app.py` | Auto-merge 可 | `ui_spaces_router` / `ui_customization_router` 登録、DI 引数 4 件追加 (+24/-0) | `completion_router` 登録 (+2/-0) | 自動マージ後、全ルーターが登録され OpenAPI 衝突がないことを検証 |
| 8 | `backend/packages/core/src/aiagent_core/commands.py` | Auto-merge 可 | `create_task_tx()` に `initial_history` 引数と履歴サニタイズ追加 (+54/-10) | `create_task_tx()` に `max_cost_micro_usd` 引数と INSERT 列追加 (+7/-0) | 自動マージ後、両引数を同時指定した単体テストを追加確認 |
| 9 | `backend/packages/gateways/src/aiagent_gateways/model_gateway.py` | Auto-merge 可 | `studio_complete()` メソッド追加 (+255/-0) | `_cost_budget_exceeded()`, `complete_background_extraction_sync()`, `retrieve_owner_memory()` 追加 (+230/-5) | 自動マージ後、`studio_complete()` のコスト上限が `_cost_budget_exceeded()` と整合することを確認 |

---

## 4. 将来の統合順序別 Migration 再割当計画

### 絶対不変ルール
1. **`0001`–`0052`（および先に `main` へマージされた PR の連番）は絶対に改変・削除・リネームしない。**
2. リネーム対象となった後発 PR の Migration ファイルは、SQL 本文を変更せずファイル番号のみを後ろにシフトする（これにより既存の `.up.sql` / `.down.sql` 対称性と冪等性を維持する）。
3. 統合 PR マージ前に必ず `postgres:16` 上で `migrate.up` → `migrate.down --to 52` → `migrate.up` および `test_combined_pg.py` / `test_combined_surface.py` / `test_ui_spaces_v8_pg.py` の全通過を確認する。

### Case A: PR #162 先マージ → PR #166 / R キャンペーン側を再割当（**推奨**）

PR #162 は 8 本の Migration と 82 ファイルを抱えるのに対し、PR #166 は 3 本の独立 UI Migration のみであり、再割当コストと回帰リスクが最小である。

| 新番号 | 移動元 (PR #166) | 変更内容 |
|---|---|---|
| `0053`–`0060` | PR #162 のまま維持 | **無変更** (`0053_backend_completion_durable` 〜 `0060_r8_idempotent_memory_commit`) |
| `0061` | `0053_ui_spaces_v8` | `0061_ui_spaces_v8.{up,down}.sql` へリネーム |
| `0062` | `0054_ui_customization_releases` | `0062_ui_customization_releases.{up,down}.sql` へリネーム |
| `0063` | `0055_ui_chat_runtime_and_cursor` | `0063_ui_chat_runtime_and_cursor.{up,down}.sql` へリネーム |

- `migrate.py`: `APP_SCHEMA_VERSION = 63`
- テスト修正箇所:
  - `backend/tests/test_combined_pg.py` (`0053`–`0063` の連番・スラグ一覧)
  - `backend/tests/test_combined_surface.py` (`APP_SCHEMA_VERSION == 63`、`ups[53..63]`)
  - `backend/tests/test_ui_spaces_v8_pg.py` (line 413–416 の `down(env.owner, 52)` / `range(53, ...)` を `down(env.owner, 60)` / `range(61, ...)` に更新し、UI 3 Migration 単体のロールバック往復を検証)

### Case B: PR #166 先マージ → PR #162 側を再割当

UI 基盤（PR #166）を先に `main` へ投入する場合の対応手順。

| 新番号 | 移動元 (PR #162) | 変更内容 |
|---|---|---|
| `0053`–`0055` | PR #166 のまま維持 | **無変更** (`0053_ui_spaces_v8` 〜 `0055_ui_chat_runtime_and_cursor`) |
| `0056` | `0053_backend_completion_durable` | `0056_backend_completion_durable.{up,down}.sql` へリネーム |
| `0057` | `0054_r2_authority_and_settlement` | `0057_r2_authority_and_settlement.{up,down}.sql` へリネーム |
| `0058` | `0055_r4_goal_kinds_and_cost_fn` | `0058_r4_goal_kinds_and_cost_fn.{up,down}.sql` へリネーム |
| `0059` | `0056_r5_unknown_usage_guard` | `0059_r5_unknown_usage_guard.{up,down}.sql` へリネーム |
| `0060` | `0057_r6_residual_closure` | `0060_r6_residual_closure.{up,down}.sql` へリネーム |
| `0061` | `0058_r6_memory_and_c_closure` | `0061_r6_memory_and_c_closure.{up,down}.sql` へリネーム |
| `0062` | `0059_r7_execution_closure` | `0062_r7_execution_closure.{up,down}.sql` へリネーム |
| `0063` | `0060_r8_idempotent_memory_commit` | `0063_r8_idempotent_memory_commit.{up,down}.sql` へリネーム |

- `migrate.py`: `APP_SCHEMA_VERSION = 63`
- テスト修正箇所: `test_combined_pg.py`, `test_combined_surface.py` および PR #162 側の個別 PG テストで `0053`–`0060` のバージョン番号を直接参照している箇所を `+3` シフト。

---

## 5. DB 互換性およびロールバック計画

1. **本番環境は Forward-Only (Expand/Contract)**:
   - `migrate.down()` は `AIAGENT_ALLOW_DOWN=1` がない限り例外を送出する設計であり、本番環境では使用禁止とする。
   - PR #166 / PR #162 の全 Migration は加法変更（新規テーブル・NULL 許容/既定値付き列追加・CHECK 制約緩和・新規関数）であり、`APP_MIN_READER = 5` / `APP_MIN_WRITER = 5` を維持するため、ローリング更新中の互換性が保たれる。
2. **未マージブランチ適用済みの一時 DB の扱い**:
   - PR #166 単独または PR #162 単独の `0053`〜 を適用した開発/検証 DB に別系統のコードを直接適用すると、`checksum_sha256` 不一致で `migrate.up()` が fail-closed する。
   - **禁止事項**: 本番 DB へ未マージ PR の Migration を先行適用してはならない。検証 DB は統合ブランチ切り替え時にスナップショット復元または再作成 (`dropdb`/`createdb` + `migrate.up`) を行う。
3. **障害時ロールバック手順**:
   - **アプリ層障害（スキーマ問題なし）**: 新規テーブル/列は旧アプリから参照されないため、旧アプリバイナリへ切り戻すだけで復旧可能（ただし `check_compatible()` のため旧アプリが要求する `APP_SCHEMA_VERSION <= schema_version` は成立する）。
   - **データ/スキーマ異常時**: 事前取得した PostgreSQL 物理バックアップ / PITR へ復元し、`admin.restore_bump` で `restore_incarnation` をインクリメントして旧世代 Worker/Lease の再接続を遮断する。

---

## 6. R キャンペーンのノーマイグレーション原則 & Capability Gate 方針

Rust-first / Mobile Productization Campaign（R キャンペーン）では、Backend スキーマ競合の拡大を防ぐため以下を厳守する：

1. **原則ノーマイグレーション**:
   - R0〜R5 を通じ、**原則として新規 DB Migration (`0056+` 等) を追加しない**。
   - PR #166 で整備済みの既存契約（`/v1/auth/session`, `/v1/ui/*`, `/v1/ui/studio/*`, `/v1/tasks/*`, `/v1/approvals/*`, `/v1/browser-sessions/*`, `/v1/system/status`）を再利用する。
   - やむを得ず新規 Migration が必要になった場合は、ADR を起票し、PR #162 / #166 の統合順序確定後にのみ追加する。
2. **PR #162 依存機能の Capability Gate 分離**:
   - PR #162 で追加される機能群（`persistent_goals` `/v1/goals/*`, `feedback_learning` `/v1/feedback-learning/*`, `managed_memory` `/v1/memory/managed/*`, `telegram_pairing` `/v1/channels/telegram/*`, `notification_digest` `/v1/notifications/evaluate`）は、Rust クライアントの必須前提にしない。
   - クライアントは起動時の `/v1/system/status`（`appSchemaVersion` / `capabilities`）または該当エンドポイントの `404 Not Found` / `501 Not Implemented` に基づき `BackendCapabilities` フラグを保持する。
   - 未提供 Capability に対応する UI パネル・操作は **非表示または明示的な無効表示（fail-closed）** とし、クラッシュ・無限リトライ・偽成功表示を一切行わない。
