# R11-Final — Executable Feature Closure, API Contract Verification & Final Acceptance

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
| R11-Final Hotfix 基準 HEAD (開始前) | `8ae5c2873ab785012c34ed0002bfd59a8bcd8efe` |
| R11-Final Hotfix 実装コミット列 | `01975edd` (HF-01..HF-05) -> `79f5e646` (HF-06..HF-08) -> `b6a7d4b5` (HF-10 Round 1 是正) -> `de465d9f` (CI 整合修正) |
| 並行開発 PR `#169` | `f286d37bb1d02598922a075e0c95b0dcb2b42ed8` (Schema 62、無断変更なし) |

## 2. 主要 API 契約・実行系是正 (Round 1 -> Round 3)

1. **Skill Lifecycle & Marketplace 契約 (`workspace_contracts.rs`, `marketplace.rs`)**
   - `POST /v1/extensions/skills/approvals`: `targetId`, `action`, `contentDigest` (`Sha256Hex`) を厳格検証し必須送信。
   - `POST /v1/extensions/skills/install`, `enable`, `disable`, `update`, `rollback`: `expectedRecordVersion`, `contentDigest`, `approvalId` を必須化し、`parse_skill_installations_response` / `parse_skill_history_response` は必須フィールド欠落時に fail-closed 拒否。
   - `POST /v1/extensions/skills/ingest`: GitHub (`sourceUrl`) / ClawHub (`publisherHandle` + `skillSlug`) のソース契約を厳格化。
2. **MCP Lifecycle 契約 (`workspace_contracts.rs`, `marketplace.rs`)**
   - `discover`, `register`, `approve`, `enable`, `pin`, `disable`, `upgrade` すべての Mutation から空 `{}` 送信を撤廃し、`endpointUrl`, `pinnedVersion`, `allowedTools`/`toolSchemas`, `expectedRecordVersion`, `manifestSha256`, `toolSchemaSha256` を必須化。
3. **Multimodal & Task Handoff (`workspace_contracts.rs`, `browser_executor.rs`)**
   - `POST /v1/multimodal/jobs` へ `idempotencyKey` + `deadlineAt` を付与し、Response `jobId` (camelCase) を厳格解析。
   - Task Handoff (`POST /v1/tasks`) は `TaskSubmitCommandV1` (`extra="forbid"`) に準拠し禁止フィールド `artifact_ids` を送信しない。
   - `GET /v1/multimodal/capabilities` の `localOcr` を文字列 (`"optional"` / `"unavailable"`) として解析。
4. **Console Tasks, Approvals & Artifacts (`console.rs`, `workspace_contracts.rs`, `lib.rs`, `browser_executor.rs`)**
   - `parse_task_detail_json` を `GET /v1/tasks/{id}` の camelCase + string-int64 (`goalText`, `goalRevision`, `recordVersion`, `requestSha256`, `decision`, `deadlineAt`, `run.result`, `run.errorCode`) に完全整合。
   - `build_approval_decision_request` で 64-hex `requestSha256` を必須化、`build_task_steer_request` で `expectedGoalRevision` を文字列 int64 化。
   - `build_artifact_generate_request` が形式別 `GenerationRequestV1` プラン (`html`/`pdf`/`docx`/`xlsx`/`pptx`/`svg`/`png`) を生成し、`build_artifact_revise_request` が `RevisionRequestV1` (`title`, `instruction`, `editMode`) を生成。
   - `artifact_preview` が `{"artifact": {...}, "inspection": {...}, "preview": {...}}` ネスト構造を解析、`console.rs` Artifacts 一覧が `artifactId` / `fileName` / `createdAt` を解析。
5. **機械的クロス言語契約検証 (`test_r11_final_api_contracts.py`)**
   - `cargo test -p client-app-web r11_emit_contract_samples_for_cross_lang_parity --locked -- --nocapture` が生成する Rust 実出力 JSON を Backend Pydantic モデルで直接検証。
6. **Runtime Fencing, Idempotency & iOS Sync (`browser_executor.rs`, `lib.rs`, `SpacesWebView.swift`)**
   - `spawn_sse_stream` が接続時の `expected_stream_epoch` を捕捉してフレームループ内の同値読み取りを解消。
   - `spawn_create_console_task`, `spawn_console_task_action`, `spawn_device_emergency_stop` が `ws_idem_begin` 失敗時に fail-closed 中断。
   - Chat attachment upload に `boot_nonce()` 統合と `.await` 後の `session_epoch` 検証を追加。
   - `SpacesWebView.swift` の `AiAgentRevokeObjectUrls` 監視を `queue: nil` に変更しメインスレッド同期実行を保証。

## 3. R11-Final Hotfix — Final Safety Closure & Integration Readiness (`HF-01`–`HF-10`)

1. **HF-01 (Run Lifecycle & Replay Boundary — `chat.rs`, `dto.rs`, `reducer.rs`, `browser_adapter.rs`, `browser_executor.rs`)**
   - `evicted_finalized_watermark_run_id` および全辞書順 `run_id` 比較を完全撤廃。
   - Backend cursor `[created_at_utc_iso, model_attempt_id, seq]` に整合する `StreamCursor::decode_base64url` と 4 層フェンス（`finalized_runs_in_timeline`、上限 256 件 FIFO `finalized_run_order`、`evicted_finalized_cursor_floor`、`stream_epoch` + `begin_full_snapshot_resync` + `hydrate_page` `active_runs`）を実装。
   - `run.state` 空プレースホルダ経由の Layer-3 回避防止および `hydrate_page` 後の `stream-{run_id}` 行ミラーリングを完了。
2. **HF-02 (Explicit Skill Update & Rollback — `product_workspace.rs`, `workspace_contracts.rs`, `marketplace.rs`, `browser_executor.rs`, `lib.rs`)**
   - `active_ingest.stage_id` / `skill_versions.first()` / `sk.content_digest` の暗黙フォールバックおよび `ws.skill_versions` グローバルフォールバックを完全撤廃。
   - `#v8-skill-update-picker` と installation 単位のフィルタ済み Rollback、空スキル名を含む cross-skill 混入の fail-closed 拒否（`verify_skill_target_belongs_to_installation`）、2 スキル複数リリース E2E を実証。
3. **HF-03 (Immutable Confirmation & Async Fencing — `product_workspace.rs`, `workspace_contracts.rs`, `workspace/mod.rs`, `browser_executor.rs`, `lib.rs`)**
   - 型付き `WorkspaceOperationIntent`（`SkillEnable.release_id`・`McpEnable.manifest_digest` を含む）・`payload_sha256`・`captured_session_epoch`・`captured_request_generation` を凍結する `PendingWorkspaceConfirmation` を導入し、`lookup_summary` を完全廃止。
   - すべての `.await`（Skill Approval -> follow-up、`file.array_buffer().await` 3 箇所、Multimodal 3-step upload）後で `fence_alive` / `(session_epoch, active_request_generation)` を検証し、確認モーダル TOCTOU 負例 E2E を実証。
4. **HF-04 (7-State Idempotency, Real SHA-256 & Bounded Retention — `idempotency.rs`, `browser_executor.rs`)**
   - `fnv1a_hex` および `thread_local! TRACKER` / `COMPLETED_GEN` を完全削除し、`AppState::idempotency`（7 状態 `OperationOutcome`・実 SHA-256・`SessionScopeKey`・`WsIdemSettlement::Cancelled`・タブ切替横断の 2xx 契約検証）へ統一。
   - 解決済みエントリ上限（`MAX_SETTLED_ENTRIES = 2_048`, `MAX_COMPLETED_GEN_ENTRIES = 2_048`）により未解決操作を一切 eviction しない有界保持を実装。
5. **HF-05 (Complete MCP Lifecycle — `product_workspace.rs`, `workspace_contracts.rs`, `marketplace.rs`, `browser_executor.rs`, `lib.rs`)**
   - Provider 単位の `mcp_discovery_by_provider` 分離、Pin、Enable/Disable、実 Upgrade（新 endpoint + 新バージョン + 再 Discovery + スキーマ差分 + 再 Approve/Re-pin）、`#v8-mcp-auth-mode` + `build_mcp_credential_bind_request` によるシークレット非漏洩バインド、Verification (`POST .../discover`)、Revoke を決定論的ローカル HTTP MCP サーバ (`/mcp`, `/mcp-v2`) E2E で完走。
6. **HF-06 (Executable Acceptance & Legacy Regression Ledger)**
   - `test_r11_final_api_contracts.py`: 厳密 18 件 `EXPECTED_OPERATION_IDS` 一致 + 6 種 Response Envelope 契約 + `BindMcpCredentialRequest` 契約 + Rust テスト `>= 1 passed` 検証。
   - `r11_required_flows.json` (19 フロー) & `test_r11_product_parity_pg_e2e.py`: 無条件 Skill Enable・HF-02 2-Skill Update/Rollback・HF-03 TOCTOU 負例・HF-05 MCP 全ライフサイクル・Multimodal Grounded Q&A DOM 引用検証を実 PG15 + Chromium で全 PASS。
   - Legacy Regression Recovery Ledger: [`docs/08-interfaces/rust-mobile-progress/evidence/r11-hf06-legacy-regression-ledger.md`](evidence/r11-hf06-legacy-regression-ledger.md)（`fc233984..HEAD` で削除された全 20 件の `def test_*` を棚卸し: 10 件カバー済 / 1 件 React 専用退役 / 9 件 `MISSING_COVERAGE` を正直に記録）。
7. **HF-07 (Startup Console Error Root-Cause & Reproducible Soak Runner)**
   - 旧 `r11-final-soak-60m.json`（`passed: false`）は改変せず保全。起動直後 `t=1.8s` の 1 件の console error はログイン前セッション確認 `GET /v1/auth/session` の想定 `HTTP 401` であり、ログイン後 1457 サイクル・3600 秒間は 0 件であることを特定。
   - 再現可能な Soak ランナー `client-ui-rs/scripts/run_r11_soak.py` をコミット（`pre_login_console_errors` と `post_login_console_errors` を分離計測）。最終 WASM (`cbb655aa...`) 上での 20 秒再現検証 ([`evidence/r11-hf07-soak-verify.json`](evidence/r11-hf07-soak-verify.json)) は `verdict=PASS`（`post_login_console_errors=0`, `page_errors=0`, `http_5xx=0`, `reloads_verified=3`）。最終 HEAD 上での 60 分連続 Soak 本番再実行は `NOT_RUN_ON_FINAL_HEAD` として正直に記録。
8. **HF-08 (Clean Self-hosting Docker Smoke & PR #169 Integration Verification)**
   - `.github/workflows/rust-mobile-client-ci.yml` に無料 `ubuntu-latest` 上での実 `docker-selfhosting-smoke` ジョブを追加（WASM ビルド + Backend イメージ + PG15 + migrations `1..65` + `aiagent_login_api` + `/` Rust WASM 配信 + 厳格 CSP + Auth/Chat + コンテナ再起動永続化）。Windows / macOS 有料ランナーは `workflow_dispatch` opt-in を厳守。
   - 隔離ワークツリーでの PR `#169` (`f286d37b`) 統合検証結果を [`evidence/r11-hf08-pr169-integration.json`](evidence/r11-hf08-pr169-integration.json) に記録（PR `#169` ブランチ自体は一切無変更、64/65 PASS、残 1 件は PR `#169` 側のハードコード `== 62` に対するリベース後フォローアップとして明記）。
9. **HF-10 (Independent 3-Reviewer Adversarial Audit — Round 1 -> Round 2)**
   - Round 1 (`79f5e646`): Reviewer A (`NEEDS_FIX`: 2 P1, 5 P2) / Reviewer B (`NEEDS_FIX`: 2 P1, 2 P2) / Reviewer C (`NEEDS_FIX`: 3 P0, 4 P2) -> `b6a7d4b5` で全 P0/P1/Hotfix P2 を是正。
   - Round 2 (`b6a7d4b5`): Reviewer A **`ACCEPT` (0 P0/P1/P2)** / Reviewer B **`ACCEPT` (0 P0/P1/P2)** / Reviewer C **`ACCEPT` (0 P0/P1/P2)** — 全 3 名一致で **`ACCEPT`**。

## 4. 最終検証結果サマリ

- **Rust Clippy (`--workspace --all-targets --locked -- -D warnings` & `wasm32-unknown-unknown`)**: PASS (0 warnings)
- **Rust Workspace Tests (`cargo test --workspace --locked`)**: **259 passed, 0 failed, 0 ignored**（+ `client-app-ios` 53 passed + `aarch64-apple-ios` クロスチェック PASS）
- **WASM 成果物 (`client_app_web_bg.wasm`)**: raw `2,389,694` B / gzip `575,853` B / SHA-256 `cbb655aae6381dd5e0d37c395bcf2f114979c10fe573c11855e077228ce7d7af`
- **Cross-Language API Contract + PG15 Real Chromium E2E**: **8 passed, 0 failed, 0 skipped**（+ `test_rust_web_pg_e2e.py` PASS）
- **Guardrails**: `Cargo.toml` / `Cargo.lock` / `backend/migrations/0001..0062` / React 不在 / PR `#169` 無変更 / `main` 無変更すべて遵守。
