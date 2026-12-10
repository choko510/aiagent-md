# Wave 0 契約棚卸し・マッピング・共有フィクスチャ設計 (`UI0-C`)

- **作業ブランチ**: `feat/ui0-c-contract-mapping`
- **固定 `origin/main` SHA**: `9665cdcc4337afbf6ab425970a7fbdc2769b0282`（PR #148 Wave 4 + PR #112 `ntlint` マージ済み）
- **既存 DB Migration 範囲**: `0001` – `0052`（不変・Wave 0/1 で追加変更なし）
- **UI研究資料 (PR #149)**: `origin/docs/cross-platform-generative-ui-research` (`a15492eeb071444b28be976ff65bf2360fa0c8ad`, 記述基準 `main` = `b95297613f5d8c107af6285863bcea1ae99b50b1`)
- **実装仕様基準**: `origin/docs/ui-v8-reference` (`bcc632743465fc9565a16f36976dfaede9dab40e`)
- **承認済み UX 基準**: `spaces-v8.html` (`75,146` bytes, SHA-256 `5e90de33d7da4030f54fbedd08e4f3e0589060ecf12b2d9651707adc9fd4e5b1`, Git blob `1477d026e6f3f2b70421cb970c5f6e785033d606`)
- **ステータス**: `PROVISIONAL / DESIGN_INVENTORY`（正式 Contract Lock や本番解放の承認ではない）

---

## 1. 現行コード実査インベントリサマリー

### 1.1 Web UI (`web/src/`)
- **エントリ & ナビ (`web/src/App.tsx`, `web/src/main.tsx`, `web/src/styles.css`)**:
  - 5トップタブ: `console` (`Control Console`), `settings` (`SettingsView`), `marketplace` (`MarketplacePanel`), `installed` (`InstalledExtensionsPanel`), `multimodal` (`MultimodalView`)。URL `?tab=` / `?sub=` / `?task=` と同期。
  - セッション管理: `/v1/auth/session` (`POST`/`GET`/`DELETE`)、HttpOnly cookie + `X-CSRF-Token` ref + アカウント/テナント/ワークスペース切替時の `revokeAllObjectUrls()`。
- **ConsoleView (`web/src/ConsoleView.tsx`) 11サブタブ**:
  1. `tasks` (`TaskWorkspace.tsx`, `ApprovalPanel.tsx`, `SafeMarkdown.tsx`, `BrowserLiveObservationPanel.tsx`)
  2. `memory` (`MemoryAndPolicyPanel.tsx`)
  3. `browser` (`BrowserTakeoverPanel.tsx` + `BrowserLiveObservationPanel.tsx`)
  4. `automation` (`AutomationAndNotifyPanel.tsx`, `ChangeIntelligencePanel.tsx`)
  5. `device` (`DeviceControlPanel.tsx`)
  6. `extraction` (`ExtractionPreviewPanel.tsx`)
  7. `artifacts` (`ArtifactGeneratorPanel.tsx`)
  8. `connectors` (`ConnectorPanel.tsx`)
  9. `intelligence` (`IntelligencePanel.tsx`)
  10. `events` (`EventSubscriptionsPanel.tsx`)
  11. `development` (`DevelopmentPanel.tsx`: プロジェクト/サイクル/Design/Demo/PR + **PR #112 `ntlint` dry-run/candidates/history/user-request**)
- **API Client (`web/src/api/client.ts`, `web/src/api/generated/domain.ts`)**:
  - `createClientRequestWithStatus` が `credentials: "include"`、書き込み系メソッド (`POST/PUT/PATCH/DELETE`) への `X-CSRF-Token` 自動付与、401 時の session purge、429/503 `Retry-After` 解析を実装。

### 1.2 Backend API (`backend/packages/api/src/aiagent_api/`)
| モジュール | 公開プレフィックス / 主経路 | 役割 |
|---|---|---|
| `app.py` | `/v1/auth/session`, `/healthz`, `/readyz`, `/v1/step4/capabilities`, `/v1/resources`, `/v1/system/status`, `/v1/tasks*`, `/v1/approvals/*`, `/v1/memory/*`, `/v1/browser/sessions*`, `/v1/campaigns*`, `/v1/watches*`, `/v1/notifications*` | コア Control Plane・認証/CSRF・Task/Run/SSE・Approval・Takeover・Watch/Campaign・通知 |
| `model_routes.py` | `/v1/models`, `/v1/models/health`, `/v1/tasks/{task_id}/usage` | Model Gateway カタログ・ヘルス・ModelAttempt トークン/コスト投影 |
| `system_status.py` | `/v1/system/status` (集約ビルダ) | secret-free 診断（DB schema互換性, ResourceGovernor, ModelHealth, Feature Flags, EventWorkerHealth, 復旧ヒント） |
| `development_routes.py` | `/v1/development/projects*`, `/v1/development/cycles*`, `/v1/development/previews*`, `/v1/development/prs*`, `.../ntlint/*` | 自律開発サイクル・Design/Demo承認・Preview Lease・PR Guardian + **PR #112 ntlint dry-run/candidates/history** |
| `device_routes.py` | `/v1/devices/*` | デバイスペアリング・同意・pause/resume/emergency-stop/revoke・dispatch履歴 |
| `browser_observe_routes.py` | `/v1/browser/sessions/{id}/live-observation`, `.../observations*`, `WS .../frames` | Observe-only の WebSocket バイナリフレーム中継（Takeover と分離） |
| `multimodal_api.py` | `/v1/multimodal/*` | チャンクアップロード・検疫・独立パーサー・引用付き応答 |
| `artifact_gen_routes.py` | `/v1/artifacts/generated/*` | 分離サブプロセスでの文書/表/スライド/図表生成・プレビュー・ダウンロード・失効 |
| `extraction_routes.py` | `/v1/web-extraction/*` | 非信頼 Web 抽出・矛盾検知・Locator 付き Evidence |
| `change_routes.py` | `/v1/watches/{watch_id}/changes*` | Change Intelligence ベースライン比較・プレビュー・評価・再ベースライン |
| `event_routes.py` | `/v1/events/*` | Event-driven Agent 購読管理・HMAC Webhook Ingress・配信履歴 |
| `connector_routes.py` | `/v1/connectors/*` | Connector manifest stage/review/activate/OAuth2/Vault資格情報管理 |
| `marketplace_routes.py` | `/v1/marketplace/*`, `/v1/mcp/providers*` | Marketplace 検索/ジョブ管理・MCP Registry 動的発見/承認/ピン留め/認証 |
| `skills.py` | `/v1/skills*`, `/v1/extensions/skills/*` | Skill リリース取込・静的スキャン・インストール/有効化/ロールバック/失効 |
| `intelligence_routes.py` | `/v1/intelligence/*` | Entity Resolution・Decision Risk・Opportunity Radar・Source Reliability |

### 1.3 Device Client IPC (`device-client/src-tauri/src/lib.rs`)
- **Tauri IPC コマンド**: `init_ui_session`, `snapshot`, `pause_local`, `resume_local`, `stop_local`, `revoke_local`, `confirm_unknown_intent`, `recover_legacy_stop`, `pair_cloud`, `perform_local_action`, `configure_connection`, `configure_local_policy`, `disconnect_local`, `unpair_local`。
- **セキュリティ不変条件**: 単一クレームの `ipc_token` 認証、`LocalJournal` のファイル永続化、クラウド切断時でもローカルで即時有効な `stop_local` / `pause_local` / `revoke_local`、`UNKNOWN` インテントの自動再試行禁止。

---

## 2. UX-01..UX-06 ↔ Backend API / SSE / Domain Type / Owner / Gap / Security Gate マッピング

| UX領域 | 必要なUI体験 (V8) | 現行 Backend Endpoint / IPC / SSE | 現行 Domain Schema / 型 / Table | 現行 UI Component | 責務 Owner | 現行 Gap (Wave 2 課題) | 必須 Security Gate |
|---|---|---|---|---|---|---|---|
| **UX-01 個人チャット** | 1話題=1チャット。新規中央composer→初回送信で独立チャット作成。Home hover 200ms / grace 180ms overlay履歴、検索/pin/rename/archive/削除確認。本文800px幅、長文Markdown/code/table/選択/IME維持 | `POST /v1/tasks`, `GET /v1/tasks`, `GET /v1/tasks/{id}`, `POST /v1/tasks/{id}/steer`, `GET /v1/tasks/{id}/stream`, `GET /v1/tasks/{id}/events/stream` (`Last-Event-ID`, `after_offset`) | `TaskSubmitCommandV1`, `TaskSteerCommandV1`, `TaskV1`, `RunV1`, `CheckpointEntryV1`, `DomainEventEnvelopeV1` / `agent.tasks`, `agent.task_goal_revisions`, `agent.runs`, `agent.run_checkpoints`, `agent.run_stream_chunks`, `agent.domain_events` | `TaskWorkspace.tsx`, `SafeMarkdown.tsx`, `ConsoleView.tsx` | CHAT_01 (Domain), CHAT_02 (Runtime), CHAT_08 (Web/API) | **Conversation/Chat エンティティ未実装** (`0001_core.up.sql` L3 に明示的に未実装と記載)。`title`, `pinned`, `archived`, `soft-delete/retain`, chat単位履歴APIが存在せず、現在は `Task` 一覧を代用している | `owner_user_id` + `tenant_id` RLS、削除時にRun/Audit/Evidenceを無断削除しない、`SafeMarkdown` による生HTML/任意URI遮断、SSE 再接続/410時GET正本再照合 |
| **UX-02 スペース・チャンネル・スレッド・メモ・提案** | 左rail（Home, Activity, Space群, 作成, テーマ, 設定）。Space押下で即メインチャット、PCのみチャンネル列。スレッド分岐起点、共有メモ(scope分離)、Space提案カード(accept/dismiss/idempotent) | 該当なし（汎用Space/Channel/Thread/Note API未存在。類似の分離概念として `GET/POST /v1/development/projects*` のみ存在） | `agent.workspaces` (物理境界), `agent.memory_records` (暗号化Memory, 汎用Noteではない), `agent.tasks.parent_task_id` | 現行UIに未実装（`spaces-v8.html` のみ） | CHAT_01 / CHAT_06 / CHAT_08 (Wave 2 協議対象) | `spaces`, `channels`, `threads`, `messages`, `notes`, `space_proposals` のAPI/永続テーブルが欠落。Space提案の冪等作成・許可済みメッセージのみコピーの契約が必要 | **UX Space と security `workspace_id` の厳密分離**。Space作成・提案承諾で過去のRun/Approval/Secret/外部副作用を再実行・複製しない |
| **UX-03 モバイル・レスポンシブ・IME/a11y** | 390px/360pxで縦Space rail + Channel listの一体型navigation drawerと全画面chat切替、左端スワイプ+button fallback、全画面右panel、safe area、CJK IME変換中Enter誤送信防止 | 既存 REST/SSE を共用（モバイル固有端末トークンは未整備。現行は Web Cookie/Bearer） | `agent.web_sessions`, `agent.api_credentials` | `styles.css` (最小レスポンシブのみ) | CHAT_08 (UI), CHAT_09 (Mobile Auth) | モバイル向けdrawer/swipe・keyboard inset・native/WebView間のIME/a11y検証が未実施。`isComposing` ガード強化が必要 | モバイル認証トークンのOS Keychain/Keystore保存、キャッシュのアカウント切替時完全破棄、a11yフォーカス罠防止 |
| **UX-04 Agent Activity・Approval・Watch・ntlint** | 全Space/Chat横断Activity（すべて/実行中/定期監視/承認待ち/完了フィルタ、origin deep link）。Trusted Approvalダイアログ（期限/SHA/goalRev/ntlint開示/UNKNOWN再照合）、Watch監視制御 | `GET /v1/tasks`, `POST /v1/tasks/{id}/{cancel\|pause\|resume}`, `POST /v1/approvals/{id}/decision`, `GET/POST /v1/watches*`, `POST /v1/watches/{id}/{pause\|resume\|retire\|trigger}`, `GET /v1/watches/{id}/changes*`, `GET/POST /v1/campaigns*`, `GET /v1/campaigns/{id}/events/stream`, `GET/POST /v1/notifications*`, `GET /v1/development/.../ntlint/*` | `ApprovalV1`, `ApprovalDecisionCommandV1`, `EffectRecordV1`, `DomainEventEnvelopeV1` / `agent.approval_records`, `agent.side_effect_records`, `agent.automation_watches`, `agent.automation_campaigns`, `agent.notification_intents`, `agent.ntlint_dry_run_history` (`0050`), `agent.execution_recipe_approvals` (`0051`) | `ApprovalPanel.tsx`, `AutomationAndNotifyPanel.tsx`, `ChangeIntelligencePanel.tsx`, `DevelopmentPanel.tsx` | CHAT_03 (Approval/Effect), CHAT_07 (Watch), DEV-09 (ntlint) | Activity横断一覧用の統合投影エンドポイント（Task + Watch + Pending Approval + Origin link）が未整備。現行は画面ごとに別APIを叩いている | **Trusted Chrome 強制**。`requestSha256`・`recordVersion`・`expiresAt` をサーバ正本で検証。`WAITING_RECONCILIATION` / `UNKNOWN` を成功表示・自動再試行しない。`ntlint.scan` は `validNtlintDisclosure` 全項目一致必須。Cancel/Stopは偽成功させない |
| **UX-05 Workspace Panel・成果物・Browser・Device・診断** | 右開閉panel 4タブ（スレッド/メモ/成果物/実行）。実Artifactプレビュー/DL、Browser Live Observe vs Takeover分離表示、Device制御/緊急停止、Console各機能への入口維持、将来のGenerative UI mount先 | **生成Artifact**: `GET/POST/DELETE /v1/artifacts/generated*`, `.../preview`, `.../download`, `.../revise`<br>**Browser**: `GET /v1/browser/sessions`, `.../observation`, `.../live-observation`, `POST .../observations`, `WS .../frames`, `POST .../takeover/{start\|authenticate\|complete\|abort}`<br>**Device**: `/v1/devices/*` (`pair/*`, `consents`, `pause`, `resume`, `emergency-stop`, `revoke`, `dispatches`) + Tauri IPC (`stop_local`, `pause_local`, `revoke_local`, `confirm_unknown_intent`)<br>**開発/抽出/分析/Event/拡張**: `/v1/development/*`, `/v1/web-extraction/*`, `/v1/intelligence/*`, `/v1/events/*`, `/v1/connectors/*`, `/v1/marketplace/*`, `/v1/mcp/providers*`, `/v1/extensions/skills/*` | `agent.generated_artifacts`, `agent.browser_sessions`, `agent.human_takeover_nonces`, `agent.device_identities`, `agent.device_consents`, `agent.device_dispatches`, `agent.web_extraction_artifacts`, `agent.dev_projects`, `agent.dev_cycles`, `agent.skill_installations`, `agent.mcp_registered_providers`, `agent.event_subscriptions` | `ArtifactGeneratorPanel.tsx`, `BrowserLiveObservationPanel.tsx`, `BrowserTakeoverPanel.tsx`, `DeviceControlPanel.tsx`, `DevelopmentPanel.tsx`, `ExtractionPreviewPanel.tsx`, `IntelligencePanel.tsx`, `EventSubscriptionsPanel.tsx`, `ConnectorPanel.tsx`, `MarketplacePanel.tsx`, `InstalledExtensionsPanel.tsx` | AI-02 (ArtGen), AI-04/05 (Browser/Device), AI-06 (Connector/MCP/Skill), AI-09/10 (Intel/Dev) | Chat/Channel/Thread スコープと `generated_artifacts` / `mmi_artifacts` / `browser_sessions` の関連付けフィルタが未接続。`threads` / `notes` 永続化が未実装 | **Observe vs Takeover 完全分離** (`observeOnly: true`, WS ticket は `Sec-WebSocket-Protocol` のみでURL query禁止, STALE/PRIVACY_BLOCKED時は直前フレーム即時消去)。生成Artifactは `CSP: sandbox; default-src 'none'`。Deviceは production で管理UI 503無効だが `emergency-stop`/`revoke` とローカル `stop_local` は維持 |
| **UX-06 Composer・添付・Model・設定・拡張** | chat/channel/thread単位の下書き、許可model選択、添付D&D/進捗/失敗/cancel、Profile入口の設定（テーマ/診断/予算/既存Console・ntlint・Marketplace等へのアクセス） | **Model/予算**: `GET /v1/models`, `GET /v1/models/health`, `GET /v1/tasks/{id}/usage`<br>**添付(MMI)**: `GET /v1/multimodal/capabilities`, `POST /v1/multimodal/uploads`, `PUT .../chunks/{i}`, `POST .../complete`, `GET/DELETE /v1/multimodal/artifacts/{id}`, `POST .../jobs`, `.../answer`<br>**設定/診断**: `GET /v1/system/status`, `GET /v1/resources`, `GET /v1/step4/capabilities`, `GET/POST /v1/memory/*` | `TaskSubmitCommandV1` (`model`, `deadlineAt`), `agent.model_attempts`, `agent.mmi_upload_sessions`, `agent.mmi_artifacts`, `agent.memory_records`, `agent.task_context_policies` | `TaskWorkspace.tsx`, `MultimodalView.tsx`, `SettingsView.tsx`, `MemoryAndPolicyPanel.tsx`, `AuthSessionBar.tsx` | AI-03 (Models), AI-04 (MMI/Settings), AI-01 (SystemStatus) | V8 `composer` は名前だけ保持して中身を送らないモックだったが、製品では `/v1/multimodal/uploads` (チャンク送信・SHA-256検証) と `POST /v1/tasks` へ統合要。Draft のサーバ同期または安全なローカル名前空間分離（account/tenant別purge）が必要 | 許可リスト (`selectable: true` かつ `gatewayConnected: true`) 以外のModel指定はAPIが422/503拒否。MMIは本番環境 `production_gate` で拒否（503）。テーマ/拡張へAPIキー・CSRF・Session Cookieを渡さない |

### 2.1 SSE / WebSocket イベント詳細マッピング
1. **Task Domain Event SSE**: `GET /v1/tasks/{task_id}/events/stream` (`app.py` L1347)
   - カーソル: `Last-Event-ID` ヘッダおよび `after_offset` クエリ（`max(after_offset, int(Last-Event-ID))`）。heartbeat コメント行 (`: ...`) ではカーソルを進めない。
   - Envelope: `id: {delivery_offset}`, `event: {event_kind}`, `data: {"id", "kind", "offset", "payload", "occurredAt"}`。
   - Canonical `eventKind` (`domain-event.schema.json`): `task.accepted`, `task.state_changed`, `task.goal_revised`, `run.created`, `run.claimed`, `run.state_changed`, `run.checkpointed`, `approval.requested`, `approval.decided`, `approval.revoked`, `tool.intent_recorded`, `tool.effect_recorded`, `tool.effect_unknown`, `result.published` + Dev拡張 (`dev.pr_reconciled`, `dev.guardian_escalated`)。
   - クライアント防御 (`ConsoleView.tsx` L113–236): `REDACTED_KEYS` (`thinking`, `internalreasoning`, `chainofthought`, `rawarguments`, `cookies`, `password`, `secret`, `token`, `accesstoken`) の除去、`MAX_SEEN_OFFSETS = 1000` による重複排除、`MAX_SSE_EVENTS = 200` による bounded buffer。
2. **Task Provisional Text Stream**: `GET /v1/tasks/{task_id}/stream` (`app.py` L1084)
   - `agent.run_stream_chunks` から Stream Privacy Gate 済みの暫定テキストデルタを返却 (`{"provisional": true, "deltas": [...]}`)。確定済み `Run.resultText` / `CheckpointEntryV1` の代替にしない。
3. **Campaign SSE**: `GET /v1/campaigns/{campaign_id}/events/stream` (`app.py` L2153, `after_seq`)。
4. **Browser Live Observation WebSocket**: `WS /v1/browser/sessions/{session_id}/observations/{subscription_id}/frames` (`browser_observe_routes.py`)
   - Subprotocol: `aiagent-observe-v1` + `observe-ticket.<opaque_ticket>`（URL クエリに ticket を載せることは禁止）。
   - フレーム形式: 4-byte Big-Endian metadata length + UTF-8 JSON meta + binary image bytes、または JSON `status` メッセージ。`STALE` (5.5s タイムアウト) / `PRIVACY_BLOCKED` 時は `ObjectURL` を即座に `revoke` し画面をクリア。

---

## 3. データ所有権とモデル比較表（UX Space vs Security Workspace 分離）

### 3.1 重要原則: UX `Space` ≠ Security `workspace_id`
- 現行DBにおける **`agent.workspaces(tenant_id, id, owner_user_id)` (`0001_core.up.sql` L41)** は、`api_credentials`・`web_sessions`・`tasks`・`dev_projects`・`device_identities` を束縛する**物理的テナント/オーナー認可スコープ（セキュリティ境界）**である。
- V8 の **`Space`**（例: 「北陸・雪道ドライブ」「aiagent-md 開発」）は、ユーザーが会話・チャンネル・メモを整理するための **UX 上のグルーピング単位** に過ぎない。
- したがって、1つの認証済み `(tenant_id, user_id, workspace_id)` の内側に複数の `Personal Chat` と複数の `Space` が存在する。**UX Space を作成・削除・切替しても、security `workspace_id` や権限境界を新設・変更・昇格してはならない。**

### 3.2 エンティティ比較表
| V8 概念 | 現行 Backend/DB 所有者・テーブル | Canonical Schema (`contracts/domain/v1`) | Wave 2 採用方針 | Security / RLS / 削除・保持境界 | 不足ギャップ |
|---|---|---|---|---|---|
| **Security Workspace** | `agent.workspaces` (`0001_core.up.sql`), `agent.web_sessions`, `agent.api_credentials` | `TenantScopeV1` (`tenantId`, `ownerUserId`, `workspaceId`) | **REUSE（不変）** | HTTPセッション/Bearer解決時にサーバ側でのみ確定。リクエストボディからの指定不可 | なし（正本として維持） |
| **Personal Chat** | なし（現状は `agent.tasks` を直接一覧表示） | なし（Wave 2 で Draft Schema 追加候補） | **NEW_ADDITIVE_DRAFT** (`agent.ui_conversations` 等, kind=`personal`) | `(tenant_id, owner_user_id, workspace_id)` RLS必須。チャット削除(archive/delete)時も紐づく `agent.tasks` / `audit_records` / `side_effect_records` は無断削除せず参照分離または保持ポリシーに従う | `id`, `title`, `pinned`, `archived`, `revision`, `deleted_at`, `created_at` と作成/検索/pin/rename/archive API |
| **Space** | なし（`agent.dev_projects` は開発専用の別概念） | なし（Wave 2 で Draft Schema 追加候補） | **NEW_ADDITIVE_DRAFT** (`agent.ui_spaces`) | 同一 `workspace_id` 内の整理単位。`dev_projects` と混同しない（必要時は明示 `linked_project_id` 参照のみ） | `id`, `name`, `icon`, `theme_variant`, `desc`, `revision`, `origin_conversation_id` と CRUD API |
| **Channel** | なし | なし（Wave 2 で Draft Schema 追加候補） | **NEW_ADDITIVE_DRAFT** (`agent.ui_channels`) | `space_id` 従属 + 同一 `(tenant_id, owner_user_id, workspace_id)` RLS。既定チャンネル `is_default=true`（「メイン」）の削除ガード | `id`, `space_id`, `name`, `desc`, `is_default`, `revision` と作成/切替/改名API |
| **Thread** | なし（`tasks.parent_task_id` はTask親子関係であり会話分岐と別） | なし（Wave 2 で Draft Schema 追加候補） | **NEW_ADDITIVE_DRAFT** (`agent.ui_threads`) | `origin_message_id` へ immutable 参照。分岐元メッセージ削除時も孤立不整合を起こさない設計 | `id`, `space_id`, `channel_id`, `origin_message_id`, `name`, `revision` |
| **Message** | 部分的類似: `agent.run_checkpoints` (`entry_kind`: user/assistant/tool/summary/system), `agent.task_goal_revisions` | `CheckpointEntryV1`, `GoalRevisionV1` | **MAP + NEW_ADDITIVE_DRAFT** (`agent.ui_messages`) | UI会話履歴としてのメッセージ表は `task_id` / `run_id` / `checkpoint_id` を任意参照（`nullable FK`）し、Agentの実行・承認状態は常に `tasks`/`runs` 正本から結合投影する | 会話メッセージの順序・添付参照・Space提案カード (`space_proposal_json`)・Thread/Channelリンクメタデータ |
| **Note (共有メモ)** | なし（`agent.memory_records` は暗号化・同意・期限付き長期メモリであり役割が異なる） | `MemoryCreateCommandV1` (長期記憶用) | **NEW_ADDITIVE_DRAFT** (`agent.ui_notes`) | `scope_kind` (`personal_chat` vs `space`) によりスコープ混線を防止。APIキーや生Secretを保存しない設計指針＋サイズ上限 | Pin保存元 (`source_message_id`)・手動メモ・編集/削除 CAS (`revision`) |
| **Artifact** | `agent.mmi_artifacts` (`0032`), `agent.generated_artifacts` (`0034`), `agent.web_extraction_artifacts` (`0039`), `agent.execution_artifacts` (`0013`) | 各サブシステム固有契約 | **REUSE + MAP** | 既存の検疫・暗号化・CSP sandbox・TTL/失効・RLSをそのまま利用。UI側は `conversation_id`/`space_id` との任意関連リンク（または Task 経由投影）のみ保持 | Chat/Channel スコープ別の Artifact フィルタ投影 |
| **Task / Run / Watch / Approval / Effect** | `agent.tasks`, `agent.runs`, `agent.approval_records`, `agent.side_effect_records`, `agent.automation_watches`, `agent.automation_campaigns`, `agent.ntlint_dry_run_history` | `TaskV1`, `RunV1`, `ApprovalV1`, `EffectRecordV1`, `ToolIntentV1`, `DomainEventEnvelopeV1` | **REUSE（唯一の正本）** | 既存の State Machine、Lease/Fence、Approval SHA-256拘束、Outbox/Ledger が絶対的正本。UI側で擬似状態・偽承認を作らない | Cross-space Activity 用の読み取り専用投影ビュー/エンドポイント |

---

## 4. A2UI v1.0 Constrained Subset → Canonical IR v1 マッピング & 3軸分離

### 4.1 3プロトコル軸の分離原則（PR #149 §2.3 準拠）
1. **UI 構造軸 (`A2UI v1.0` constrained subset → `Canonical IR v1`)**:
   - エージェントが生成する宣言型カード・フォーム・ダッシュボードの**データ表現のみ**を扱う。実行可能コード（JS/HTML/CSS/Shader）を含まない。
2. **Agent 接続・イベントストリーム軸 (`AG-UI` は Wave 5 optional adapter)**:
   - 現行製品の本番ストリーム正本は `/v1/tasks/{task_id}/events/stream` (`DomainEventEnvelopeV1` + `Last-Event-ID`) と `GET /v1/tasks/{task_id}` の再照合である。
   - AG-UI の `STATE_SNAPSHOT` / `STATE_DELTA` は将来の外部接続アダプタ候補（Wave 5）として分離し、Task/Run/Approval 正本や内部思考 (`thinking`/`rawArguments`) の代替・露出にしない。
3. **Tool UI 配布軸 (`MCP Apps` `ui://` は Wave 5 optional sandboxed viewer)**:
   - MCP Apps が返す `ui://` HTML リソースは、Wave 1–4 では **native IR やメイン DOM へ変換・挿入しない**（text / structured data + `fallbackText` へ縮退）。
   - 将来 Web 専用の隔離 iframe (`opaque origin` + 厳格 CSP + 明示 bridge) を導入する場合は Wave 5 で独立 ADR を立てる。

### 4.2 A2UI v1.0 Constrained Subset ↔ Canonical IR v1 対応表
| A2UI v1.0 概念 | A2UI v1.0 側構造 | Canonical IR v1 (`aiagent.basic.v1`) | 制約・検証ルール / 乖離点 |
|---|---|---|---|
| **Surface** | `surfaceId`, `surfaceUpdate` / `beginRendering` | `schemaVersion: 1`, `catalog: "aiagent.basic.v1"`, `surfaceId`, `revision`, `root`, `fallbackText` | **Snapshot 優先**: 部分 JSON の逐次描画禁止。`256 KiB UTF-8` 上限、1ファイル完結・原子検証後に commit |
| **Catalog** | `catalogId` / `standardCatalog` + リモートスキーマURL | **固定内蔵 Catalog Allowlist のみ** (`"aiagent.basic.v1"`) | リモートからの動的 Catalog/Schema 取得は**禁止**。未知 Catalog/Version は即拒否し `fallbackText` 表示 |
| **Flat Component List (Adjacency List)** | `components: [{ id, component: { Text: {...} } }]` | `nodes: [{ id, kind, children?, props? }]` (ID 参照のフラット配列) | `maxNodes = 256`, `maxDepth = 16`, `maxChildrenPerNode = 64`。ID 一意性・`root` 実在・閉路禁止・**厳密木制約（1親のみ、DAG増幅禁止）**を Semantic Validator で強制 |
| **初期 Catalog Component** | `Text`, `Column`, `Row`, `Card`, `Divider`, `Image`, `Button`, `CheckBox`/`TextField`/`MultipleChoice`, `Tabs`, `List` | `Text`, `RichText`(SafeMarkdown), `Column`, `Row`, `Grid`, `Divider`, `Card`, `Image`(opaque `artifactId`), `Badge`, `Progress`, `Table`(paged), `Chart`(line/bar), `Button`, `Toggle`, `Select`, `TextInput`(非秘密), `Form`, `Tabs`, `Error`/`Fallback` | **禁止要素**: 任意 `Html`/`WebView`/`Script`/`CustomWidget`、外部直接画像URL自動フェッチ、`opacity: 0` や極小フォントによるUI隠し |
| **Data Binding** | `dataModelUpdate` / JSON Pointer (`path`) | `props.binding` (事前登録 Projection フィールド ID または限定パスのみ) | 任意式、`eval`、テンプレート実行、正規表現、再帰、`__proto__` / `constructor` 走査、Secret フィールド参照をすべて拒否。`dataModel <= 256 KiB`、`string <= 8 KiB` |
| **Action / UserAction** | `userAction` (`name`, `surfaceId`, `context`) | `actions: [{ id, kind, ... }]` (`LocalSelect`, `SwitchTab`, `ReadProjection`, `SubmitForm`, `ProposeToolIntent`) | **Button click ≠ 承認・外部副作用**。Host が `tenantId`/`userId`/`workspaceId`/`runId`/`revision`/`policyEpoch`/`idempotencyKey` を付与して既存 API へルーティング。`ApproveToolIntent` 等の保護操作偽装は禁止 |

---

## 5. Protected Shell 不変条件（Trusted Chrome vs Untrusted Surfaces）

生成 UI・テーマ・Marketplace 拡張（Tier 0/1/2）がいかなる異常・悪意ある入力を受けても、以下の 4 領域は **Trusted Shell（ホスト固定クローム）** が排他的に所有し、拡張側から変更・隠蔽・透明化・上書きできない。

1. **Auth（認証・セッション境界）**:
   - `/v1/auth/session` ログイン/ログアウト、CSRF トークン保持、アカウント/テナント/ワークスペース切替時のキャッシュ・`ObjectURL`・インフライト状態・ドラフトの完全パージ。
2. **Approval（明示承認ダイアログ）**:
   - `ApprovalPanel` / Trusted Modal が常に発行主体・ツール名・危険度 (`external_irreversible` 等)・固定ダイジェスト (`requestSha256`)・`goalRevision`・`recordVersion`・有効期限 (`expiresAt`)・`ntlint` 外部送信開示 (`validNtlintDisclosure`) を表示。拡張や AI 提案カードからの自動承認・確認スキップ・UI 偽装は不可。
3. **Stop / Cancel / Emergency Stop（独立停止経路）**:
   - Task Cancel (`POST /v1/tasks/{id}/cancel`), Development Cycle Stop (`POST /v1/development/cycles/{id}/stop`), Device Emergency Stop (`POST /v1/devices/{id}/emergency-stop`), およびローカル Device Agent Tauri IPC (`stop_local` / `pause_local` / `revoke_local`)。
   - 生成 UI の描画負荷・エラー・クラッシュ中も停止ボタンのヒットターゲット・コントラスト・操作経路をブロックしない。GUI 完全停止時は独立 Web Fallback または `device-client` 単体経路で停止可能。
4. **Safe-Start & LKG Recovery（安全起動・自動復旧）**:
   - 起動時にまず内蔵テーマ（`builtin.dark` / `builtin.light` / `builtin.oled` / `builtin.high_contrast`）と基本 Auth/Chat/Stop シェルを描画し、ユーザーテーマ・動的 Surface の検証・マウントはその後に有界実行する。
   - 候補テーマ/UI 有効化前に `attempt_marker` と `candidate_digest` を原子記録し、初回正常描画前に起動失敗・クラッシュ・バリデーションエラーが発生した場合は問題の候補を隔離 (Quarantine) して LKG または内蔵デフォルトへ即時復帰する。

---

## 6. Feature Flag 戦略 (`?ui=v8` vs `?ui=classic`)

| 項目 | 仕様・動作 |
|---|---|
| **クエリオーバーライド** | `?ui=v8` で Spaces V8 シェルを強制表示、`?ui=classic` で現行 Control Console (`App.tsx` / `ConsoleView.tsx`) を強制表示（セッション内確認用） |
| **永続設定・Safe-Start** | ユーザー設定または Safe-Start 復旧トリガ（クラッシュループ / `?safe_mode=1`）で `?ui=classic` または `builtin.dark` へ無条件フォールバック可能 |
| **Wave 別展開計画** | - **Wave 0**: PoC / 比較ベンチのみ。既存 `web/` 本番ルート既定値は Classic のまま維持<br>- **Wave 1**: Canonical IR Validator & React Adapter を `?ui=v8` 開発フラグ配下に配置（実副作用無効）<br>- **Wave 2**: 実 Backend 接続済みの V8 シェルを dev/staging で `?ui=v8` 有効化。設定/Rail 入口から `?ui=classic` および既存 Console 11タブ（Development/`ntlint`・Device・Marketplace 等）へ即到達可能（V8-T15）<br>- **Wave 3**: AI Customization Studio は明示承認＋機能フラグ（既定OFF）で段階有効化<br>- **Wave 4**: 適用ゲート通過済みプラットフォームのみ V8 を既定化し、Classic Fallback を独立維持 |
| **環境変数（API側）** | 既存の機能別環境変数（`AIAGENT_DEVICE_REAL_DRIVERS_ENABLED`, `AIAGENT_BROWSER_LIVE_OBSERVE_ENABLED`, `AIAGENT_EVENT_INGESTION_ENABLED`, `AIAGENT_MCP_ENABLED` 等）は API 側のまま維持し、UI フラグで権限を迂回・昇格させない |

---

## 7. PR #149 旧ベースライン (`b952976`) からの差分記録 (`b952976` → `9665cdc`)

PR #149 (`cross-platform-generative-ui-research.md`, `a15492ee`) は Wave 3 マージ時点 (`b952976`) を基準として書かれており、現在の固定 `main` (`9665cdc`) には **Wave 4 (#148)** と **`ntlint` (#112)** がマージ済みである。両者の主要差分は以下の通り（`git diff --stat b952976..9665cdc` で実査確認済み、44ファイル / +7,695行 / -1,689行）。

| 領域 | `b952976` (PR #149 時点) | `9665cdc` (現行 `main`) | Wave 1–4 設計への影響 |
|---|---|---|---|
| **DB Migrations** | `0001` – `0048` | **`0001` – `0052` 確定** (`0049_ntlint_channel`, `0050_ntlint_dry_run_history`, `0051_ntlint_recipe_scope_metadata`, `0052_ntlint_dry_run_history_get`) | Wave 2 の追加 UI テーブルは **`0053` 以降** として採番が必要（`0001..0052` 変更禁止） |
| **`ntlint` (PR #112)** | 未マージ | `development_routes.py` に `/ntlint/{candidates,history,dry-run,dry-run/user-request}`、`DevelopmentPanel.tsx` UI、`ApprovalPanel.tsx` に `ntlint.scan` 厳格開示検証 (`validNtlintDisclosure`) 追加 | UX-04 / UX-05 / V8-T15 の必須統合対象。V8 Approval / Console 導線から欠落させない |
| **Model Routes & Usage** | `model_routes.py` なし、`TaskSubmitCommandV1` に `model`/`deadlineAt` なし | `model_routes.py` (`/v1/models`, `/v1/models/health`, `/v1/tasks/{id}/usage`), `task-submit.schema.json` に `model`/`deadlineAt` 追加、`TaskWorkspace.tsx` に許可モデル選択統合 | UX-06 の「サーバー許可モデル一覧・使用量/コスト投影」は新規設計不要で既存 API をそのまま利用可能 |
| **System Status & Settings** | `system_status.py` / `SettingsView.tsx` なし | `/v1/system/status` (`system_status.py`) + `SettingsView.tsx` (secret-free 診断、DB/Resource/Worker/復旧ヒント表示) 追加 | UX-06 の「設定・診断ビュー」の既存受け皿が存在 |
| **Web Auth / Hardening** | 初期コンソール構成 | `App.tsx` に `/v1/auth/session` 共有セッション + CSRF + tenant/workspace 切替時 `revokeAllObjectUrls()`、`SafeMarkdown.tsx` 新設、`TaskWorkspace.tsx` 冪等キー/SSEギャップ・再接続/検索ページング強化 | UX-01 / Protected Shell / V8-T12 の設計前提がすでに `ConsoleView.tsx` / `SafeMarkdown.tsx` に実装済み |
| **Artifact / Browser / Marketplace** | Wave 3 初期状態 | `artifact_gen_routes.py` 暗号化・メタデータ保護強化、`browser_observe_routes.py` slow-consumer/takeover resume 改善、`marketplace_routes.py` ライブ HTTPS MCP 発見 & Vault 準備投影拡張 | 現行 API 契約は `b952976` より厳格化されており、Wave 2 接続時は `9665cdc` の型定義 (`web/src/api/client.ts`) を正とする |

---

## 8. 暫定実装 ADR 候補（Wave 1 以降で起票・検証）

1. **ADR-P01: Dual-Renderer Strategy（Canonical IR v1 共通 + React Primary/Fallback + Optional Native egui）**
   - 要旨: React 19 DOM クライアントを Web/フォールバック正本として維持しつつ、Wave 0 PoC（`UI0-A`/`UI0-B`）の実測ベンチ・CJK IME・a11y 結果に基づき、ネイティブ `egui` を採用または保留（optional）とする。両者で同一 `Canonical IR v1` と共有フィクスチャを共有する。
2. **ADR-P02: Additive Conversation / Space / Channel / Thread / Note Persistence（Wave 2, Migration `>= 0053`）**
   - 要旨: 既存 `0001..0052` および `agent.workspaces` (物理セキュリティ境界) を一切変更せず、後方互換な追加テーブル（`ui_conversations`, `ui_spaces`, `ui_channels`, `ui_threads`, `ui_messages`, `ui_notes`）と RLS/CAS/冪等性契約を Draft PR として追加し、UX Space と Security Workspace の混同を禁止する。
3. **ADR-P03: Protected Shell Invariants & Safe-Start Recovery**
   - 要旨: Auth / Approval / Stop / Safe-Start をホスト固定クローム（Protected Shell）に隔離し、テーマ/IR 適用の原子的 `candidate_digest` + `attempt_marker` + 自動 LKG 復旧を強制する。
4. **ADR-P04: Constrained A2UI v1.0 Subset & Wave 5 Deferral of AG-UI / MCP Apps**
   - 要旨: Wave 1–4 の宣言型 UI は `A2UI v1.0` のデータ限定サブセットを `Canonical IR v1` (`aiagent.basic.v1`) へ正規化して扱い、AG-UI ストリームアダプタ・MCP Apps 隔離 HTML iframe・WASM プラグインは Wave 5 へ分離・既定無効とする。

---

## 9. 公開済み共有フィクスチャ (`ui-shared/fixtures/v8/`)

| ファイルパス | 用途 | 検証対象 |
|---|---|---|
| `ui-shared/fixtures/v8/tokens_v8.json` | `spaces-v8.html` から抽出した Dark/Light の正確な CSS 変数・レイアウト寸法・余白・角丸・タイポグラフィ + OLED / High-Contrast テーマ + Protected Shell 不変条件 | UI0-A / UI0-B / Wave 1 Theme Engine / V8-T13 |
| `ui-shared/fixtures/v8/spaces_v8_travel.json` | Home 個人チャット群 + Space「北陸・雪道ドライブ」（4チャンネル: `メイン`, `ルート・旅程`, `雪・道路状況`, `宿泊先・予算`）+ スレッド + 共有メモ + Space提案カード + モック Run/Watch/Approval(UNKNOWN含む)/Artifact 投影 | UI0-A / UI0-B / V8-T01..V8-T11 |
| `ui-shared/fixtures/v8/history_stress_spec.json` | 決定論的 PRNG (`splitmix64`, seed `20261206`) による 100件 / 10,000件 可変高さメッセージ（日英混在・Markdown・コード・表）生成仕様と 50 updates/s ストリーミング負荷プロファイル | UI0-A ベンチマーク / P05 / P06 / V8-T14 |
| `ui-shared/fixtures/v8/adversarial_ir_cases.json` | 15種類の負例・敵対的テストベクター（未知kind、未知catalog/version、重複ID、閉路、DAG多重親増幅、depth>16、nodes>256、NaN/Inf/数値溢れ、>256KiB/>8KiB、生HTML/`javascript:` URI、Approval/Stop偽装、権限偽装/prototype走査、破損/透明化テーマ、Bidi/NUL制御文字） | Wave 1 Semantic Validator / CUI-T01, T02, T05, T06 / V8-T13 |
