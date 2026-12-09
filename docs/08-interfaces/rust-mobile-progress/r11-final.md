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
| 並行開発 PR `#169` | `da6b595b24c7d0415231ab4b07ed17243fe74621` (Schema 62、無断変更なし) |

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
   - `cargo test -p client-app-web r11_emit_contract_samples_for_cross_lang_parity --locked -- --nocapture` が生成する Rust 実出力 JSON を Backend Pydantic モデル (`IngestSourceRequest`, `CreateApprovalRequest`, `InstallRequest`, `EnableRequest`, `RevisionRequest`, `UpdateRequest`, `RollbackRequest`, `DiscoverMcpProviderRequest`/`RegisterMcpProviderRequest`/`ApproveMcpProviderRequest`/`PinMcpProviderRequest`/`DisableMcpProviderRequest`/`UpgradeMcpProviderRequest`, `TaskSubmitCommandV1`, `ApprovalDecisionCommandV1`, `TaskSteerCommandV1`, `GenerationRequestV1`, `RevisionRequestV1`) で直接検証。
6. **Runtime Fencing, Idempotency & iOS Sync (`browser_executor.rs`, `lib.rs`, `SpacesWebView.swift`)**
   - `spawn_sse_stream` が接続時の `expected_stream_epoch` を捕捉してフレームループ内の同値読み取りを解消。
   - `spawn_create_console_task`, `spawn_console_task_action`, `spawn_device_emergency_stop` が `ws_idem_begin` 失敗時に fail-closed 中断。
   - Chat attachment upload に `boot_nonce()` 統合と `.await` 後の `session_epoch` 検証を追加。
   - `SpacesWebView.swift` の `AiAgentRevokeObjectUrls` 監視を `queue: nil` に変更しメインスレッド同期実行を保証。

## 3. 検証結果サマリ

- **Rust Clippy (wasm32 + workspace `--all-targets -- -D warnings`)**: PASS (0 warnings)
- **Rust Workspace Tests (`cargo test --workspace --locked`)**: PASS (全テスト合格、0 skipped)
- **Cross-Language API Contract + PG15 Real Chromium E2E (`pytest -v --junitxml=/tmp/r11-e2e-local.xml tests/test_r11_final_api_contracts.py tests/test_r11_product_parity_pg_e2e.py tests/test_rust_web_route.py tests/test_rust_web_pg_e2e.py`)**: **10 passed, 0 failed, 0 skipped**
- **60-Minute Soak Test (`docs/08-interfaces/rust-mobile-progress/evidence/r11-final-soak-60m.json`)**:
  - 実測継続時間: **3601.8 秒** (1458 サイクル、61 サンプル)
  - Latency: p50 = **463.67 ms**, p95 = **532.19 ms**, mean = **468.9 ms**
  - メモリ・DOM 安定性: DOM nodes `170 -> 159` (`-11`), JS Heap `3,458,040 -> 3,335,630` bytes, Chromium RSS `442,684 -> 405,680` KB
  - エラー記録: `pageErrorsCount = 0`, `consoleErrorsCount = 1` (起動直後 `t=1.8s` に 1 件記録、その後 60 分・1457 サイクルを通じて新規エラー 0 件; サマリ `passed` フラグは厳格判定により `false` のまま事実どおり記録)
- **独立 3 名レビュー (Round 1 -> Round 2 -> Round 3)**:
  - Round 1: Reviewer A/B/C 指摘を `05ed030d` で是正
  - Round 2: Reviewer C **PASS** (0 P0/P1/P2); Reviewer A (2 P0, 3 P1, 1 P2)・Reviewer B (2 P1, 2 P2) の残課題を `4f7b3d27` で是正
  - Round 3 (`4f7b3d27`): Reviewer A **PASS** (0 P0, 0 P1, 0 P2) / Reviewer B **PASS** (0 P0, 0 P1, 0 P2) — 全 3 名 **PASS**
