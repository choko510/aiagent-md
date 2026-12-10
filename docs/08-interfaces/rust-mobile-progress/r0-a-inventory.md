# R0-A 技術棚卸しレポート: Rust Workspace & 現行 Spaces V8 / Backend 契約

- **作成日**: 2026-12-07
- **担当**: R0-A（Rust workspace / 現行コード棚卸し）
- **対象リポジトリ / ベースコミット**: `choko510/aiagent-md` @ `44f3d7b3a1ef368385d1de4ae8fd12d818ef1bf6`（PR #166 最新 HEAD）
- **ブランチ**: `feat/rust-mobile-r0-a-inventory`
- **検証済みベースライン**: `cargo test --workspace` 全 31 テスト PASS（0 failed / 0 ignored）

---

## 1. `client-ui-rs/` 既存 5 Crate の棚卸し

`client-ui-rs/Cargo.toml` は Rust Edition `2024`（resolver `2`）の 5 crate 構成で、共通外部依存は `serde = "1"`、`serde_json = "1"`、`egui = "0.38.0"` のみ（`eframe = "0.38.0"` は `client-app-desktop` のみ、renderer は Windows Wave 0 検証結果に基づき `glow` 固定で `wgpu` 除外）。全ソース・テスト合計 **12,828 行**。

### 1.1 Crate 別サマリ

| Crate | 主な責務 | 外部依存 | ソース / テスト行数 | テスト件数 (`cargo test`) | モジュール構成 |
| --- | --- | --- | ---: | ---: | --- |
| `client-ui-model` | Canonical UI IR v1 (`aiagent.basic.v1`) の型定義・厳格 JSON パーサ・バリデータ・境界キュー（React-classic `web/src/ui-engine/` と完全パリティ） | `serde`, `serde_json` | 4,132 / 695 | **8** (`tests/parity_tests.rs`) | `json_scanner`, `queue`, `types`, `validator` |
| `client-theme` | テーママニフェスト検証・4種ビルトインテーマ・WCAG コントラスト検査・SHA-256・LKG / Safe-Start クラッシュ隔離 | `client-ui-model`, `serde`, `serde_json` | 1,127 / 174 | **6** (unit 1: `sha256::tests::nist_sha256_vectors`, int 5: `tests/theme_and_safe_start_tests.rs`) | `builtins`, `safe_start`, `sha256`, `snapshot` |
| `client-render-egui` | IR v1 の 19 コンポーネント描画、データバインディング解決、テーマ→egui 反映、非改変 `TrustedShellChrome` | `client-ui-model`, `client-theme`, `egui`, `serde`, `serde_json` | 1,349 / 241 | **4** (`tests/render_tests.rs`) | `binding`, `catalog`, `theme_bridge`, `trusted_shell` |
| `client-transport` | Read-Only HTTP/1.1 (`GET` 専用) クライアント、SSE パーサ・`revocationEpoch` フェンス付き coalescing queue、認証シークレット赤字化 | `client-ui-model`, `serde`, `serde_json` | 1,935 / 653 | **8** (`tests/transport_tests.rs`) | `auth`, `dto`, `error`, `http`, `sse` |
| `client-app-desktop` | Windows Native Preview (Experimental / Read-Only) `eframe` アプリ、仮想スクロール、ベンチマーク計測、オフライン fixture | 上記 4 crate + `egui`, `eframe` (`accesskit`, `clipboard`, `default_fonts`, `links`, `glow`), `serde`, `serde_json` | 2,006 / 516 | **5** (`tests/desktop_tests.rs`) | `bench`, `cli`, `fonts`, `main`, `sample_data`, `shell`, `state`, `virtualizer` |
| **合計** | | | **10,549 / 2,279** | **31** | |

### 1.2 各 Crate の公開 API と実装状況

1. **`client-ui-model`** (`client-ui-rs/crates/client-ui-model/src/lib.rs`)
   - 公開 API: `parse_strict_json_object_{bytes,str}`, `StrictParseError`, `SurfaceUpdateQueue`, `CanonicalUiSurfaceV1`, `UiNodeV1`, `UiActionV1`, `ActionIntentV1`, `ComponentKind` (19種), `ActionKind` (5種), `RejectCode` (40種), `StreamEnvelopeV1`, `StreamPatchOp`, `SurfaceStreamState`, `ThemeManifestV1`, `validate_{surface,theme,action_intent}_{raw,str,value}`, `contrast_ratio`, `contains_external_url`, `is_safe_binding_path`, `is_valid_artifact_ref` 等。
   - 境界定数（`web/src/ui-engine/types.ts` と完全一致）: `SCHEMA_VERSION=1`, `CATALOG_ID="aiagent.basic.v1"`, `MAX_SNAPSHOT_BYTES_UTF8=262_144`, `MAX_NODES=256`, `MAX_DEPTH=16`, `MAX_CHILDREN_PER_NODE=64`, `MAX_STRING_BYTES_UTF8=8_192`, `MAX_DATA_MODEL_BYTES_UTF8=262_144`, `MAX_TABLE_ROWS=500`, `MAX_CHART_POINTS=1000`, `MAX_ACTIONS=64`, `MAX_ACTIVE_SURFACES=16`, `MAX_GLOBAL_QUEUED_UPDATES=32`, `MAX_AGGREGATE_UPDATES_PER_SEC=30`, `MIN_SURFACE_UPDATE_INTERVAL_MS=100`。
   - **再利用性**: 純粋 Rust・OS 非依存のため、Windows / WASM / Android / iOS の共通コアとしてそのまま再利用可能。

2. **`client-theme`** (`client-ui-rs/crates/client-theme/src/lib.rs`)
   - 公開 API: `builtin_{dark,light,oled,high_contrast,by_id,snapshots}`, `SafeStartController`, `SafeStartOutcome`, `SafeStartSource`, `LkgPointer`, `StartupAttemptMarker`, `QuarantineReason`, `QuarantineRecord`, `ThemeSnapshot`, `ProtectedShellInvariants`, `ProtectedPalette`, `parse_and_validate_theme`。
   - `SafeStartController` (`safe_start.rs`) は `std::fs` + PID ベースの一時ファイル `atomic_write` (`lkg.json`, `startup_attempt.json`, `quarantine.json`) を使用。
   - **R1〜R4 での注意点**: WASM では `std::fs` が使えないため、永続化層を Storage Trait（Native: FS / Mobile: Keystore+AppDir / Web: IndexedDB or localStorage）へ抽象化する必要がある。

3. **`client-render-egui`** (`client-ui-rs/crates/client-render-egui/src/lib.rs`)
   - 公開 API: `resolve_binding`, `value_to_display_string`, `SurfaceRenderer`, `SurfaceRenderState`, `RenderOutput`, `apply_theme_to_egui`, `to_color32`, `TrustedShellChrome`, `TrustedShellState`, `TrustedShellEvents`, `AuthStatus`, `PendingApprovalBanner`。
   - 19 コンポーネント全ての egui レンダリングと、不可視化・改変不能な `TrustedShellChrome`（Auth 状態・Emergency Stop・Pending Approval Banner）を実装済み。
   - **再利用性**: `egui` のみに依存し OS 依存がないため、Desktop (`eframe`) および Web Rust/WASM (`eframe` wasm32) で共有可能。Android/iOS はネイティブ UI 層または egui-mobile の方針決定に依存。

4. **`client-transport`** (`client-ui-rs/crates/client-transport/src/lib.rs`)
   - 公開 API: `AuthCredentials`, `ClientConfig`, `OriginConfig`, `SecretString`（`Drop` 時に `write_volatile` でゼロ化）, `TransportError`, `redact_secret_text`, `HttpResponse`, `ReadOnlyUiClient`, `SseStreamReader`, `SseParser`, `SseFrame`, `SseCoalescingQueue`, `OverflowPolicy`, `SseQueueMetrics`, および Read-Only DTO 群（`AuthSessionDto`, `PersonalChatDto`, `SpaceDto`, `ChannelDto`, `MessageDto`, `ActivityResponseDto`, `StudioStateDto` 等）。

5. **`client-app-desktop`** (`client-ui-rs/crates/client-app-desktop/src/lib.rs`)
   - 公開 API: `CliConfig`, `BenchMode`, `EXPERIMENTAL_BADGE_TEXT`, `READ_ONLY_APPROVAL_NOTICE`, `render_trusted_desktop_shell_bar`, `DesktopShellRenderTelemetry`, `DesktopAppState`, `CenterView`, `FrameTelemetry`。
   - `MessageVirtualizer` (`virtualizer.rs`): 可変長高さキャッシュ + `partition_point` による $O(\log N)$ 可視範囲計算 + `capture_anchor` / `resolve_anchor` によるスクロールアンカー維持を実装済み。

---

### 1.3 `client-transport/src/http.rs`・`sse.rs` の技術的限界

Product 化（R1〜R5）に向けて、現行 `client-transport` には以下の構造的限界が存在する：

| 領域 | 現行実装 (`http.rs` / `sse.rs` / `auth.rs` / `dto.rs`) | Product 化に向けた限界・ギャップ |
| --- | --- | --- |
| **HTTP 実装基盤** | `std::net::TcpStream` 上の手書き HTTP/1.1 パーサ（`Connection: close` 固定、同期ブロッキング I/O） | コネクションプール・Keep-Alive・HTTP/2・gzip/br 圧縮・リダイレクト・キャンセル・非同期 (`async/await`)・WASM (`fetch`) がすべて非対応 |
| **TLS / HTTPS** | `OriginConfig::parse` (`auth.rs:163-167`) が `https://` を明示エラーで拒否（`http://` のみ許可） | 本番 API・モバイル接続に必須の TLS (`rustls` / OS TLS / Web Fetch) が未対応 |
| **Write / Idempotency** | `ReadOnlyUiClient` は `GET` のみ。`validate_endpoint_path` (`http.rs:707-710`) も `/v1/ui/`, `/v1/auth/session`, `/v1/tasks/` に限定 | `POST`/`PATCH`/`PUT`/`DELETE`、JSON ボディ送信、`Idempotency-Key` 生成・送信・リトライ制御が一切ない |
| **Auth / Cookie / CSRF / Revoke** | 静的 `Bearer` または手動注入 `SessionCookie { cookie, csrf_token }` のみ。`POST/DELETE /v1/auth/session` 未実装 | ログイン (`POST /v1/auth/session`) による `Set-Cookie: aiagent_session` 受領・Cookie Jar 保持、`X-CSRF-Token` 自動付与、ログアウト (`DELETE /v1/auth/session`)、401/403 時のスコープ完全パージが未対応 |
| **Attachment Upload** | バイナリ送信・チャンク分割・SHA-256 計算未実装。`max_response_bytes = 4 MiB` 固定 | `POST /v1/multimodal/uploads` → `PUT .../chunks/{index}` (`X-Chunk-Sha256`) → `POST .../complete` の 3-step アップロードと進捗・キャンセルが未対応 |
| **Artifact Download** | `/v1/artifacts/generated/*` は `validate_endpoint_path` でブロック | プレビュー・ストリーミングダウンロード・大容量バイナリ保存が未対応 |
| **Keyset Cursor DTO** | `list_channel_messages` (`http.rs:70-82`) は `limit` のみ送信し `ItemsEnvelope<MessageDto>` として `items` しか読まない | `before` / `after` クエリ、`activeRuns`、`pageInfo` (`hasMoreOlder`, `hasMoreNewer`, `nextBeforeCursor`, `nextAfterCursor` 等)、`MessageDto.replyToMessageId` / `deliveryStatus` / `updatedAt` が欠落 |
| **SSE ストリーム (`sse.rs`, `http.rs`)** | `SseStreamReader` は同期ブロッキング読取。`SseCoalescingQueue` は `StreamEnvelopeV1` (UI IR snapshot) 向けで `revocationEpoch` フェンスあり | 自動再接続・指数バックオフ・`AbortSignal` 相当の中断がない。チャット SSE (`/v1/ui/channels/{id}/stream`) の `afterCursor` / `afterSeq` / `threadId` / `taskId` とイベント種別 (`message.delta`, `run.state`, `message.final`) の型付きデコードが未実装 |
| **WebSocket** | 未実装 | Browser Live Observation (`/v1/browser/sessions/{id}/observations/{sub}/frames`、`Sec-WebSocket-Protocol: aiagent-observe-v1, observe-ticket.<tok>`、4-byte BE length prefix バイナリフレーム) が未対応 |
| **Studio / Console DTO** | `StudioStateDto` のみ（`policy.generation` すら欠落） | Studio 生成・承認・有効化・ロールバック、Model Catalog (`/v1/models`)、Task/Approval/Watch 制御、Browser Takeover、Device、Marketplace、ntlint の DTO・メソッドがすべて未実装 |

---

### 1.4 `client-app-desktop/src/state.rs` における実験・Fixture 経路と Product 経路の分離点

現行 `client-app-desktop` は「Experimental Read-Only Windows Native Preview」として実装されており、以下が明確な分離点となる：

1. **起動モード分岐 (`state.rs:106-166`)**:
   - `is_live_mode = cli.server_url.is_some()` で二分岐。
   - **実験/Fixture 経路 (`!is_live_mode`)**: `build_offline_dataset(cli.fixture_count)` (`sample_data.rs`) でダミーデータまたは `--fixture 10k` ストレスメッセージを生成し、`AuthStatus::Authenticated { principal_label: "Offline Sample (Read-Only)" }` を強制表示。
   - **Live 経路 (`is_live_mode`)**: 起動直後は `AuthStatus::NeedsReauth` で空投影とし、バックグラウンド `thread::spawn` で `try_live_sync` (`state.rs:777-828`) を **1回だけ** 実行。失敗時は `clear_live_projection_on_failure()` で全投影をクリア（フェイルクローズ）。
2. **実験専用 Chrome / 制限 (`cli.rs`, `shell.rs`, `state.rs:343-379, 711-727`)**:
   - `EXPERIMENTAL_BADGE_TEXT` (`"EXPERIMENTAL (Windows Native Preview)"`) と `READ_ONLY_APPROVAL_NOTICE` がトップバーに常時固定表示。
   - 承認ボタン押下・再認証押下は `status_notice` 出力のみで Web UI 誘導 (`Open Trusted Web Approval ↗`) に限定。
   - Composer は `Send (Web Only)` の無効ボタンのみ。
3. **単発同期の限界 (`state.rs:441-461, 777-828`)**:
   - `try_live_sync` は最初の Space の最初の Channel の最新 100 件のみ取得。
   - サイドバーで別 Space / Channel / Personal Chat をクリックしても `selected_space_id` / `selected_channel_id` が変わるだけで、**バックエンドからの再取得も SSE 購読も行われない**。
4. **ベンチマーク・OS 依存の分離点 (`main.rs`, `bench.rs`, `fonts.rs`)**:
   - `main.rs` に `BenchMode::{Launch, Scroll10k, SmokeBench}` の自動駆動ロジックが `ExperimentalDesktopApp` へ直接混在。
   - `fonts.rs` は `C:\Windows\Fonts\...` の Windows 固定パスのみ探索（Linux / macOS / WASM / Mobile のフォント解決なし）。
   - `default_theme_state_dir()` (`state.rs:738-749`) は `LOCALAPPDATA` 優先・フォールバック `std::env::temp_dir()`。

**Product 化への分離方針**:
- 実験用 (`sample_data.rs`, `bench.rs`, `EXPERIMENTAL_BADGE_TEXT`, `--fixture`) は Cargo feature（例: `dev-fixtures` / `bench-harness`）または別バイナリへ隔離し、Product ビルドでは既定無効化する。
- UI 状態管理 (`AppStore` / Reducer) を `client-app-desktop` からプラットフォーム非依存のコア crate（例: `client-app-core`）へ抽出し、Windows egui / Web WASM / Android / iOS で共通の認証・スコープパージ・チャット・ストリーム・ページング状態機械を共有する。

---

## 2. 現行 React Spaces V8・UI Engine・Python Backend 契約の抽出

`web/src/spaces-v8/`、`web/src/ui-engine/`、`web/src/api/client.ts`、および `backend/packages/` を実読して抽出した現行プロトコル契約を以下に整理する。

### 2.1 Auth・CSRF・Session・Scope 契約

- **根拠**: `backend/packages/api/src/aiagent_api/app.py:369-400, 610-635, 797-915`, `web/src/spaces-v8/SpacesV8App.tsx:308-424`
- **認証方式（2系統）**:
  1. **Web Session Cookie**: `POST /v1/auth/session`（Body `{ "token": "<api_token>", "ttlSeconds"?: 60..604800 }` または `Authorization: Bearer <token>`）。成功時 `201` で `Set-Cookie: aiagent_session=<secret>; HttpOnly; SameSite=Lax; Path=/; Max-Age=<ttl>`（`https` または `production` では `Secure`）と JSON `{ schemaVersion: "1.0", authenticated: true, authMode: "session", tenantId, userId, workspaceId, csrfToken, expiresAt }` を返却。DB には `sha256(secret)` のみ保存（`agent.create_web_session`）。
  2. **Bearer API Token**: `Authorization: Bearer <token>`（最大 400 文字、`agent.resolve_api_token(sha256)`）。`GET /v1/auth/session` は `authMode: "bearer", csrfToken: null` を返却。
- **CSRF & Same-Origin 強制（Cookie 認証の Mutation すべてに適用）**:
  - `POST`, `PUT`, `PATCH`, `DELETE` において：
    1. `_same_origin_request(request)`: `Origin` または `Referer` の `(host, port)` が `Host` と一致しない場合は `403 { error: "CSRF_ORIGIN_MISMATCH" }`。
    2. `X-CSRF-Token` ヘッダを `hmac.compare_digest` で検証。不一致または欠落時は `403 { error: "CSRF_INVALID" }`。
- **ログアウト & スコープパージ**:
  - `DELETE /v1/auth/session` で `agent.revoke_web_session(sha256(cookie))` 実行＋Cookie 削除。
  - クライアント側契約（`SpacesV8App.tsx:309` `purgeAllClientState()`）: ログアウトまたは `(tenantId, userId, workspaceId)` 切替時に、全ドラフト・添付・キャッシュ・メッセージ配列・アクティブ SSE・ObjectURL を即時完全破棄すること（V8-T12）。
- **マルチテナント RLS**: 全 UI テーブル（`0053`, `0054`, `0055`）で `FORCE ROW LEVEL SECURITY` により `(tenant_id, owner_user_id, workspace_id)` を DB 層で強制分離。

### 2.2 REST API 契約マップ

#### (A) Spaces V8 コア (`/v1/ui/*`, `ui_spaces_routes.py`)
- **Personal Chats (1-topic-1-chat)**:
  - `GET /v1/ui/chats?q=&includeArchived=` → `{ schemaVersion, items: UiChatDto[] }`
  - `POST /v1/ui/chats` (`201`) → `{ chat: UiChatDto }`
  - `PATCH /v1/ui/chats/{chat_id}` (optimistic lock `expectedRevision`) → `{ chat: UiChatDto }`
  - `DELETE /v1/ui/chats/{chat_id}`
- **Spaces & Channels**:
  - `GET /v1/ui/spaces?q=&includeArchived=` / `POST /v1/ui/spaces` (`201`, returns `{ space, defaultChannel }`) / `PATCH /v1/ui/spaces/{space_id}` / `DELETE /v1/ui/spaces/{space_id}`
  - `GET /v1/ui/spaces/{space_id}/channels?includeArchived=` / `POST /v1/ui/spaces/{space_id}/channels` (`201`) / `PATCH /v1/ui/channels/{channel_id}` / `DELETE /v1/ui/channels/{channel_id}`
- **Messages & Threads**:
  - `GET /v1/ui/channels/{channel_id}/messages?limit=50&before=&after=` → `{ schemaVersion, items, activeRuns, pageInfo }`
  - `POST /v1/ui/channels/{channel_id}/messages` (`201`, `Idempotency-Key` ヘッダ or body `idempotencyKey`) → `{ schemaVersion, message, replayed, taskDispatchError }`
  - `POST /v1/ui/channels/{channel_id}/studio-reply` (`201`) → Canonical UI IR v1 検証済み `uiSurface` を assistant メッセージとして永続化
  - `GET /v1/ui/channels/{channel_id}/stream` (SSE、詳細は 2.3)
  - `GET /v1/ui/channels/{channel_id}/threads` / `POST /v1/ui/channels/{channel_id}/threads` (`201`)
  - `GET /v1/ui/threads/{thread_id}/messages?limit=50&before=&after=` → `{ schemaVersion, items, activeRuns, pageInfo }`
  - `POST /v1/ui/threads/{thread_id}/messages` (`201`)
- **Notes / Proposals / Activity / Artifacts 投影**:
  - `GET /v1/ui/notes?scopeKind=&scopeId=` / `POST /v1/ui/notes` (`201`) / `PATCH /v1/ui/notes/{note_id}` / `DELETE /v1/ui/notes/{note_id}`
  - `POST /v1/ui/channels/{channel_id}/proposals` (`201`) / `POST /v1/ui/proposals/{proposal_id}/accept` / `POST /v1/ui/proposals/{proposal_id}/dismiss`
  - `GET /v1/ui/activity?filter=all|running|watch|approval|completed&limit=100` → `{ schemaVersion, filter, badgeCounts: { pendingApprovals, runningRuns, activeWatches }, items }`
  - `GET /v1/ui/artifacts?scopeKind=&scopeId=` → `{ items: UiArtifactProjection[] }`

#### (B) AI Customization Studio (`/v1/ui/studio/*`, `ui_customization_routes.py`, migration `0054`)
- `GET /v1/ui/studio/state` → `{ schemaVersion, activeThemeRelease, activeWidgetReleases, lkgThemeRelease, revocationEpoch, quarantineEvents, policy: { wasmEnabled: false, tier2DisabledReason: "WASM_DISABLED_WAVE5", generation: StudioGenerationPolicyDto } }`
- `GET /v1/ui/studio/releases?packageKind=&status=&extensionId=`
- `POST /v1/ui/studio/generate` (`201`): `packageKind` (`client-theme` | `client-ui` | `ephemeral-reply`), `prompt`, `generationMode` (`auto` | `llm` | `template`), `model?`, `requestedCapabilities?`
- `POST /v1/ui/studio/space-proposal`: Read-only 構造提案 (`readOnly: true, mutated: false`)
- ライフサイクル操作（SHA-256 照合 `expectedArtifactSha256`、不一致時 `409`）:
  - `POST /v1/ui/studio/releases/{id}/approve`（権限昇格時 `409 CAPABILITY_REAPPROVAL_REQUIRED`）
  - `POST /v1/ui/studio/releases/{id}/install`
  - `POST /v1/ui/studio/releases/{id}/activate`
  - `POST /v1/ui/studio/releases/{id}/disable`
  - `POST /v1/ui/studio/releases/{id}/quarantine`（LKG または builtin へ自動復旧）
  - `POST /v1/ui/studio/releases/{id}/revoke`（`revocationEpoch` インクリメント、以降の操作は `410 RELEASE_REVOKED`）
  - `POST /v1/ui/studio/rollback`（`confirmReauth: true` 必須、未指定時 `403 REAUTH_REQUIRED`）
  - `GET /v1/ui/studio/releases/{id}/export`

#### (C) Attachment / Multimodal (`/v1/multimodal/*`, `multimodal_api.py`) & Generated Artifacts (`/v1/artifacts/generated/*`, `artifact_gen_routes.py`)
- **3-Step 添付アップロード**:
  1. `POST /v1/multimodal/uploads` (`201`): `{ fileName, declaredMediaType, byteLength, sha256, idempotencyKey }` → `{ uploadId, ... }`
  2. `PUT /v1/multimodal/uploads/{upload_id}/chunks/{index}`: 生バイト列（1 チャンク最大 **1 MiB** = `1 << 20`, `index: 0..65535`）、ヘッダ `X-Chunk-Sha256` で整合性検証
  3. `POST /v1/multimodal/uploads/{upload_id}/complete` → `{ artifactId, ... }`
  4. 完了後の `artifactId` を `POST /v1/ui/channels/{id}/messages`（または thread）の `artifactIds` に渡す。サーバは `verify_artifacts_owned(s, artifact_ids)` で所有権・スコープを検証。
- その他: `GET /v1/multimodal/capabilities`, `GET/DELETE /v1/multimodal/artifacts/{id}`, `POST /v1/multimodal/artifacts/{id}/jobs`, `GET /v1/multimodal/jobs/{id}` 等。
- **生成 Artifact**: `GET /v1/artifacts/generated`, `GET /v1/artifacts/generated/{id}`, `GET /v1/artifacts/generated/{id}/preview`, `GET /v1/artifacts/generated/{id}/download`, `POST /v1/artifacts/generated/{id}/revise`, `DELETE /v1/artifacts/generated/{id}`。

#### (D) Model Catalog・Tasks・Approvals・Watches・Console 入口
- **Models** (`model_routes.py`): `GET /v1/models`, `GET /v1/models/health`, `GET /v1/tasks/{task_id}/usage`
- **Tasks / Approvals / Watches** (`app.py`):
  - `GET /v1/tasks`, `POST /v1/tasks`, `GET /v1/tasks/{id}`, `GET /v1/tasks/{id}/stream`, `GET /v1/tasks/{id}/events/stream`
  - `POST /v1/tasks/{id}/{steer|cancel|pause|resume}`（`idempotencyKey` 必須）
  - `POST /v1/approvals/{approval_id}/decision`（`schemaVersion: "1.0"`, `decision: "APPROVED"|"REJECTED"`, `requestSha256`, `recordVersion`, `goalRevision`, `idempotencyKey`）
  - `GET /v1/watches`, `POST /v1/watches`, `POST /v1/watches/{id}/{pause|resume|retire|trigger}`, `DELETE /v1/watches/{id}`
- **Browser Takeover** (`app.py:1504-2060`): `GET /v1/browser/sessions`, `GET /v1/browser/sessions/{id}/observation`, `POST /v1/browser/sessions/{id}/takeover/{start|authenticate|complete|abort}`
- **Device** (`device_routes.py`, `/v1/devices/*`): `capabilities`, `""`, `pair/{start|attach|approve}`, `{id}`, `{id}/{consents|pause|resume|emergency-stop|revoke|dispatches}`
- **Marketplace & MCP** (`marketplace_routes.py`): `/v1/marketplace/{status|items|items/{id}|skills/stage|jobs/{id}|jobs/{id}/cancel}`, `/v1/mcp/providers/*`
- **Development / ntlint** (`development_routes.py`): `/v1/development/projects/*`, `/v1/development/cycles/*`, `/v1/development/projects/{pid}/cycles/{cid}/ntlint/{candidates|history|dry-run|dry-run/user-request}`

---

### 2.3 SSE ストリーム契約

1. **チャット応答ストリーム (`GET /v1/ui/channels/{channel_id}/stream`)** (`ui_spaces_routes.py:314-345, 4594-4688`, `web/src/spaces-v8/api.ts:223-365`)
   - クエリパラメータ: `threadId?`, `taskId?`, `afterSeq=0`, `afterCursor?`, `follow=true`, `maxPolls=40`（上限 120、200ms ポーリング間隔）
   - 再開ヘッダ: `Last-Event-ID`（数値文字列なら `afterSeq`、それ以外は `afterCursor` として解釈）
   - `streamCursor` エンコード: `urlsafe_b64encode(json([created_at_iso_utc, model_attempt_id, seq]))`（末尾 `=` 省略、最大 256 文字、不正時は `422 INVALID_STREAM_CURSOR`）
   - 送信イベント種別:
     - `event: message.delta` (`id: <cursor>`): `{ runId, taskId, replyToMessageId, chunkId, cursor, seq, delta }`
     - `event: run.state`: `{ runId, taskId, state }`
     - `event: message.final`: `{ message: UiMessageDto }`
   - レスポンスヘッダ: `Content-Type: text/event-stream`, `Cache-Control: no-cache`, `X-Accel-Buffering: no`。
   - 複数並行 Run（multi-run）対応: 同一チャネルで複数 Run が並行する場合も `runId` / `chunkId` 単位で重複排除・分離表示される。
2. **Task 実行イベントストリーム (`GET /v1/tasks/{task_id}/events/stream`)** (`app.py:1371`)
   - `TaskExecutionEventItem` (`id`, `kind`, `offset`, `occurredAt`, `payload`) を配信。

---

### 2.4 WebSocket 契約（Browser Live Observation）

- **根拠**: `backend/packages/api/src/aiagent_api/browser_observe_routes.py:44-250, 1041-1450`
- **機能ゲート**: `AIAGENT_BROWSER_LIVE_OBSERVE_ENABLED`（デフォルト OFF → `503`）
- **HTTP 制御エンドポイント**:
  - `GET /v1/browser/sessions/{session_id}/live-observation`（利用可否・状態照会）
  - `POST /v1/browser/sessions/{session_id}/observations` (`201`) → 短命不透明 `observeTicket` と `subscriptionId` を発行（サーバ側は `SHA-256(ticket)` のみ保存）
  - `GET /v1/browser/sessions/{session_id}/observations/{subscription_id}`
  - `POST /v1/browser/sessions/{session_id}/observations/{subscription_id}/tab`
  - `POST /v1/browser/sessions/{session_id}/observations/{subscription_id}/close`
- **WebSocket 接続 (`WS /v1/browser/sessions/{session_id}/observations/{subscription_id}/frames`)**:
  - **チケット受渡**: `Sec-WebSocket-Protocol: aiagent-observe-v1, observe-ticket.<opaque>` または `X-Observe-Ticket` ヘッダのみ。URL クエリ文字列（`ticket`, `token`, `auth`, `authorization`, `key`, `secret`）は厳禁。
  - **Same-Origin 検証**: `_same_origin_ws` で `Origin` と `Host` の `(host, port)` を検証。
  - **Admission 検証 (`ObserveAdmissionSnapshot`)**: `scope_active`, `restore_incarnation == current_incarnation`, `mode == "AGENT"`（`HUMAN_TAKEOVER_ACTIVE` で遮断）, `state == "ACTIVE"`, `task_active`, `lease_alive` を PG から確認。
  - **フレームフォーマット**:
    - バイナリフレーム: `[4-byte big-endian uint32 meta_len][UTF-8 JSON meta][raw image bytes]`（`meta` に `type: "frame"`, `sessionId`, `subscriptionId`, `tabId`, `frameSeq`, `capturedAt`, `width`, `height`, `mimeType`, `sessionGeneration`, `pageGeneration`, `privacyState`, `safeOrigin`）
    - テキストフレーム (Server → Client): `{ type: "status", sessionId, subscriptionId, state, reason, tabId, safeOrigin, sessionGeneration, pageGeneration, wipeFrame, timestamp }`
    - テキストフレーム (Client → Server): 許可コマンドは `pause` / `resume` / `ping` / `close` のみ（Read-Only、CDP 操作不可）。

---

### 2.5 Keyset Cursor 契約（Migration `0055` + `ui_spaces_routes.py`）

- **DB インデックス (`backend/migrations/0055_ui_chat_runtime_and_cursor.up.sql`)**:
  - `ui_messages_channel_cursor_idx ON agent.ui_messages (tenant_id, owner_user_id, workspace_id, channel_id, created_at DESC, id DESC) WHERE thread_id IS NULL`
  - `ui_messages_thread_cursor_idx ON agent.ui_messages (tenant_id, owner_user_id, workspace_id, thread_id, created_at DESC, id DESC) WHERE thread_id IS NOT NULL`
- **Cursor 形式 (`ui_spaces_routes.py:365-431`)**:
  - エンコード: `base64.urlsafe_b64encode(json.dumps([created_at_iso_utc, canonical_uuid_lower], separators=(",", ":")))`（パディング維持、`len % 4 == 0`、`<= 256` 文字、正規表現 `^[A-Za-z0-9_-]+={0,2}$`）
  - デコード検証: タイムゾーン必須、UUID canonical 形式必須。不正時は `422 INVALID_CURSOR`。
  - クエリ制約: `before` と `after` の同時指定は `422 INVALID_CURSOR_COMBINATION`、`limit` は `1..500` にクランプ。
- **レスポンス `pageInfo` (`UiMessagePageInfoDto`)**:
  - `limit`, `hasMoreOlder`, `hasMoreNewer`, `oldestCursor`, `newestCursor`, `nextBeforeCursor`, `nextAfterCursor`
- **クライアント側マージ (`web/src/spaces-v8/messageMerge.ts`)**:
  - 古いページ（`before`）追加時に既存メッセージと ID ベースで重複排除し、`(createdAt, id)` 昇順を維持、かつ `preserveOlder` で最新リフレッシュ時にロード済み過去履歴を落とさない契約（`caa8729`）。

---

### 2.6 LLM Studio Gateway RPC 契約（Migration `0054` + Model Gateway）

- **RPC メソッド**: `model.studio_complete`（`backend/packages/gateways/src/aiagent_gateways/servers.py:172-204`、許可 caller: `{"api"}`）
- **実装**: `ModelGateway.studio_complete()` (`backend/packages/gateways/src/aiagent_gateways/model_gateway.py:2017-2260`)
- **入力**: `tenantId`, `ownerUserId`, `workspaceId`, `model?`, `system`, `messages`, `maxOutputTokens` (default `2048`), `timeoutMs` (default `15_000`), `maxCostMicroUsd` (default `50_000`)
- **安全境界**:
  - 出力サイズ上限 **32,768 bytes**（超過時 `OUTPUT_TOO_LARGE`）
  - `forbid_secrets` + `redact_secrets` 適用、サーキットブレーカー連動、`stream="studio"`
  - `ui_customization.py` 側で最大 3 回までの bounded repair loop（`generate_bounded_artifact_via_gateway` / `generate_space_proposal_via_gateway`）＋決定論的 IR v1 / Theme バリデーション
  - 本番プロファイルでゲートウェイ未接続時の fail-closed 制御（`studio_generation_policy`: `mode: "llm_gateway" | "template_fallback" | "unavailable"`）
  - Tier 2 WASM / `mcp-html` / 動的 JS は `403` fail-closed（`WASM_DISABLED_WAVE5`）

---

## 3. PR #166 P1 是正の実コード位置・テスト・非回帰契約（R1〜R5 必守事項）

PR #166 で完了した 3 つの P1 是正（FIX-A / FIX-B / FIX-C）および最終修正（`caa8729`）の実コード位置とテストを以下に固定する。R1〜R5 の全 Rust / Mobile 実装はこれらを一切 regress させてはならない。

| 是正 ID / コミット | 契約内容（R1〜R5 非回帰項目） | 実コード位置 | 関連テスト（計 36+ 本） |
| --- | --- | --- | --- |
| **P1-01 (FIX-A)** `eebaf6e` (`4aa0524`, `54c5e9b`) | ① **Real Chat Runtime & 永続化**: `POST /v1/ui/channels/{id}/messages` (`dispatchTask=true`) がタスク投入し、Runtime 完了時に `_persist_ui_chat_terminal_reply` で `ui_messages` へ `role='assistant'` を 1 Run 1 件（`ui_messages_one_assistant_per_run_idx`）アトミック upsert。<br>② **SSE Streaming**: `GET /v1/ui/channels/{id}/stream` の `afterCursor` / `Last-Event-ID` による重複なし再開、thread 隔離、multi-run 並行対応。<br>③ **Role Anti-Spoofing**: クライアントからの `role != "user"` 投稿を `403 ROLE_FORBIDDEN` で拒否（Studio UI 返答は専用 `studio-reply` 経由で IR 検証必須）。<br>④ **Idempotency ハッシュ検証**: 同一 `idempotencyKey` でペイロード不一致時は `409 IDEMPOTENCY_KEY_REUSED`。<br>⑤ **添付所有権検証 & ツール接続**: `verify_artifacts_owned` で他スコープ添付を拒否し、`MultimodalToolExecutor` が `ui_messages.artifact_ids_json` を参照可能（`0055` の `aiagent_tool_gateway` RLS）。 | `backend/migrations/0055_ui_chat_runtime_and_cursor.up.sql`<br>`backend/packages/api/src/aiagent_api/ui_spaces_routes.py` (`_handle_post_message`, `stream_channel_messages`, `_encode_stream_cursor`)<br>`backend/packages/core/src/aiagent_core/commands.py` (`create_task_tx`)<br>`backend/packages/core/src/aiagent_core/control.py` (`_persist_ui_chat_terminal_reply`, `settle_stopped`, `finish_segment`)<br>`backend/packages/runtime/src/aiagent_runtime/worker.py`<br>`backend/packages/gateways/src/aiagent_gateways/multimodal_executor.py`<br>`web/src/spaces-v8/{api.ts,SpacesV8App.tsx,WorkspaceRightPanel.tsx}` | `backend/tests/test_ui_chat_runtime_pg_e2e.py` (2)<br>`backend/tests/test_ui_spaces_v8_api.py` (13)<br>`backend/tests/test_ui_v8_acceptance_e2e.py` (4) |
| **P1-02 (FIX-B)** `50ff868` (`7b1ac16`) | ① **Model Gateway RPC 接続**: Studio 生成 (`/v1/ui/studio/generate`, `/v1/ui/studio/space-proposal`) が `model.studio_complete` RPC 経由で実 LLM を呼び出し、`generationMode`, `aiGenerated`, `modelUsed`, `provider`, `usage`, `fallbackReason` を返却。<br>② **Fail-Closed & 厳格 JSON**: 本番環境でゲートウェイ不可時に暗黙フォールバックせず fail-closed、strict JSON パース、32 KiB / 3 リトライ上限。<br>③ **ライフサイクル保全**: SHA-256 照合、権限再承認、LKG / Quarantine / Revocation Epoch フェンス、WASM 禁止 (`403`)。 | `backend/migrations/0054_ui_customization_releases.up.sql`<br>`backend/packages/api/src/aiagent_api/ui_customization_routes.py`<br>`backend/packages/core/src/aiagent_core/ui_customization.py` (`resolve_studio_invoker`, `studio_generation_policy`, `generate_bounded_artifact_via_gateway`, `generate_space_proposal_via_gateway`)<br>`backend/packages/gateways/src/aiagent_gateways/{servers.py,model_gateway.py,providers.py}`<br>`web/src/spaces-v8/studio/{CustomizationStudioModal.tsx,studioApi.ts,contracts.ts}` | `backend/tests/test_ui_customization_api.py` (11)<br>`backend/tests/test_ui_customization_pg.py` (3)<br>`backend/tests/test_ui_wave3_customization_e2e.py` (2) |
| **P1-03 (FIX-C) & Scroll Fix** `aa160f7`, `caa8729` | ① **10k Keyset Cursor ページング**: Channel / Thread 双方で `before`/`after` keyset cursor + `pageInfo` を返却（`before`+`after` 同時指定は `422`、不正 cursor は `422`）。<br>② **過去履歴保持 (`preserveOlder`) & 仮想スクロールアンカー**: 上端到達での過去ページ読込時にスクロール位置が跳ねず、リフレッシュ時も取得済み過去メッセージが消失しない。<br>③ **P2 Bench Gate**: 10k メッセージ仮想リストのフレーム時間・可視要素数ゲート維持。 | `backend/migrations/0055_ui_chat_runtime_and_cursor.up.sql`<br>`backend/packages/api/src/aiagent_api/ui_spaces_routes.py` (`_encode_message_cursor`, `_decode_message_cursor`, `_resolve_message_page_params`, `_build_page_info`)<br>`web/src/spaces-v8/{api.ts,messageMerge.ts,MessageFeed.tsx,VirtualizedMessageList.tsx,SpacesV8App.tsx,WorkspaceRightPanel.tsx}`<br>`ui-experiments/wave4-web-bench/bench_web_v8.py` | `backend/tests/test_ui_spaces_v8_api.py` (13)<br>`backend/tests/test_ui_spaces_v8_pg.py` (3)<br>`backend/tests/test_ui_v8_acceptance_e2e.py` (4)<br>`client-ui-rs/crates/client-app-desktop/tests/desktop_tests.rs` (5) |

---

## 4. R1〜R5 に向けたギャップ分析（優先課題）

1. **P0（R1 ブロッカー）: `client-transport` の Product 刷新**
   - 手書き `TcpStream` HTTP/1.1 を廃止し、Native (`reqwest` + `rustls` + Cookie Jar + `tokio-tungstenite`) / WASM (`web-sys` / `reqwest` wasm `fetch` + `WebSocket`) の両ターゲットを抽象化する非同期 Transport 層へ移行する。
   - Write 操作（`POST`/`PATCH`/`PUT`/`DELETE`）、`X-CSRF-Token` 自動付与、`Idempotency-Key`、3-step 添付アップロード、Keyset Cursor DTO、チャット SSE (`message.delta`/`run.state`/`message.final`)、Browser Live Observation WS バイナリフレームを実装する。
2. **P0（R1/R2 ブロッカー）: 共通アプリケーション状態層 (`client-app-core`) の抽出**
   - `client-app-desktop/src/state.rs` からビジネスロジック（Auth / Scope Purge / 1-topic-1-chat / Space-Channel-Thread-Note / Keyset Merge / SSE 統合 / Activity・Approval・Watch 制御 / Studio 状態）を分離し、全ターゲット（Desktop / Web WASM / Android / iOS）で単一ソース化する。
3. **P1（R2/R3）: プラットフォーム抽象化（Storage / Fonts / IME / Accessibility / Deep Links）**
   - `client-theme` の `SafeStartController` に Storage Trait を導入し、WASM / Android / iOS でも LKG・Quarantine を動作させる。
   - `fonts.rs` の Windows 固定パスを OS 別フォント検出＋埋め込みフォールバックへ拡張。
   - モバイル（Android / iOS）の IME 変換中 Enter 抑止・キーボード退避・VoiceOver / TalkBack 対応と、Web/Desktop の AccessKit / ARIA パリティを担保する。
4. **P1（R2〜R5）: 実験経路の完全隔離**
   - `EXPERIMENTAL_BADGE_TEXT`、`READ_ONLY_APPROVAL_NOTICE`、`sample_data.rs`、`BenchMode` を Product ビルドから分離し、正式な Write・Approval・Takeover・Studio 経路へ置き換える（Trusted Shell の不可視化防止・承認非バイパス不変条件は維持）。
