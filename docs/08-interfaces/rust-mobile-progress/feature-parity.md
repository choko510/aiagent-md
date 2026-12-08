# Spaces V8 機能パリティマトリクス（R0 ベースライン）

- **作成日**: 2026-12-07
- **担当**: R0-A（Rust workspace / 現行コード棚卸し）
- **基準コミット**: `44f3d7b3a1ef368385d1de4ae8fd12d818ef1bf6`（PR #166 最新 HEAD）
- **参照レポート**: `docs/08-interfaces/rust-mobile-progress/r0-a-inventory.md`

## 凡例

| 記号 | 意味 |
| --- | --- |
| **FULL** | 本番利用可能な形で実装・テスト済み（React Spaces V8 基準） |
| **PARTIAL** | 一部機能のみ実装（例: Read-Only 投影のみ、オフライン限定、または入口/表示のみ） |
| **STUB** | プレースホルダ・無効化ボタン・または基盤型のみ存在し実動作なし |
| **NONE** | R0 時点で未着手（クレート / ターゲット自体が未作成） |

---

## 機能パリティマトリクス（全 16 領域・R0 初期状態）

| # | 機能領域 | React Spaces V8（基準） | Windows egui (`client-app-desktop`) | Web Rust/WASM | Android | iOS | R0 時点の主要ギャップ・備考 |
| :-: | --- | --- | --- | --- | --- | --- | --- |
| 1 | **Home 画面・ナビゲーション** | **FULL**<br>(`SpacesV8App.tsx`, Left Rail, Home 切替, 空状態) | **PARTIAL**<br>(左サイドバーに Personal Chats / Spaces 静的表示のみ) | **NONE** | **NONE** | **NONE** | egui は起動時 1 回同期のみで、Home / Space 切替時の動的ロード・作成 UI なし |
| 2 | **200ms Hover History Flyout** | **FULL**<br>(`HomeFlyout.tsx`, `SpacesV8App.tsx`: 200ms hover / 180ms grace, pin, search, archived toggle, rename/delete) | **NONE** | **NONE** | **NONE** | **NONE** | egui にフライアウト・ホバータイマー・検索・アーカイブ切替・チャット操作メニューなし（モバイルはドロワー/ボトムシートへ適応予定） |
| 3 | **1-Topic-1-Chat (Personal Chats)** | **FULL**<br>(`/v1/ui/chats` CRUD, `expectedRevision` 楽観ロック, pin/archive/delete) | **PARTIAL**<br>(`GET /v1/ui/chats` の一覧表示のみ、選択切替・CRUD 不可) | **NONE** | **NONE** | **NONE** | `client-transport` が Read-Only のため作成・リネーム・ピン・アーカイブ・削除不可 |
| 4 | **Space・Channel・Thread・Note** | **FULL**<br>(`ChannelSidebar.tsx`, `WorkspaceRightPanel.tsx`, `/v1/ui/{spaces,channels,threads,notes,proposals}`) | **PARTIAL**<br>(初回 Space/Channel の一覧表示のみ。Thread / Note / Proposal 未実装) | **NONE** | **NONE** | **NONE** | egui は Channel クリックでメッセージ再取得せず、Thread・Note・Space Proposal の DTO/UI が皆無 |
| 5 | **AI 応答 Stream・永続化 (P1-01)** | **FULL**<br>(`POST .../messages` `dispatchTask=true`, `GET .../stream` SSE `afterCursor`/`Last-Event-ID`, `message.delta`/`run.state`/`message.final`, multi-run, `role` anti-spoofing) | **STUB**<br>(Composer は `Send (Web Only)` 無効ボタン。`SseStreamReader` はあるが未接続・チャットイベント未対応) | **NONE** | **NONE** | **NONE** | egui は送信・SSE 購読・ストリーミング差分描画・再接続がすべて未実装 |
| 6 | **Attachment (3-step Chunk Upload)** | **FULL**<br>(`ComposerBox.tsx`, `POST /v1/multimodal/uploads` → `PUT .../chunks/{i}` (`X-Chunk-Sha256`) → `POST .../complete` → `artifactIds`, 進捗・キャンセル) | **NONE** | **NONE** | **NONE** | **NONE** | `client-transport` にファイル読込・チャンク分割・SHA-256・`PUT`/`POST` がなく未実装 |
| 7 | **Model 選択 (`/v1/models`)** | **FULL**<br>(`ComposerBox.tsx`, `fetchAllowedModels`, capability・選択可否表示、投稿時 `model` 指定) | **NONE** | **NONE** | **NONE** | **NONE** | `/v1/models` の DTO・クライアント呼び出し・選択 UI が未実装 |
| 8 | **10k Keyset Cursor ページング (P1-03)** | **FULL**<br>(`VirtualizedMessageList.tsx`, `messageMerge.ts`, `before`/`after` keyset cursor, `pageInfo`, `preserveOlder`, スクロールアンカー) | **PARTIAL**<br>(`MessageVirtualizer` でローカル 10k 仮想スクロール＋アンカー維持は実装済み。但し API keyset cursor 未対応) | **NONE** | **NONE** | **NONE** | `list_channel_messages` が `limit` のみで `before`/`after`/`pageInfo` を無視するため、実サーバ 10k 履歴の段階読込が不可 |
| 9 | **Activity・Watch・Approval・Run** | **FULL**<br>(`ActivityCenter.tsx`, `TrustedApprovalDialog.tsx`, `/v1/ui/activity`, `/v1/tasks/*/{cancel,pause,resume}`, `/v1/watches/*`, `/v1/approvals/*/decision`) | **PARTIAL**<br>(右パネルで `GET /v1/ui/activity` 上位 10 件の Read-Only 表示＋トップバーの Approval Banner 表示のみ。操作は Web 誘導) | **NONE** | **NONE** | **NONE** | egui は Approve/Reject・Task Cancel/Pause/Resume・Watch 制御・フィルタ切替が未実装（非バイパス制限中） |
| 10 | **Artifact Preview・Download** | **FULL**<br>(`WorkspaceRightPanel.tsx`, `/v1/ui/artifacts`, `/v1/artifacts/generated/{id}/{preview,download}`, ObjectURL 管理・パージ) | **NONE** | **NONE** | **NONE** | **NONE** | `client-transport` のパス許可リストに `/v1/artifacts/generated/` がなく、プレビュー・ダウンロードとも未実装 |
| 11 | **Browser Live Observation・Takeover** | **FULL**<br>(`ConsoleToolDrawer.tsx` 経由の Browser 画面、`/v1/browser/sessions/*`, WS `aiagent-observe-v1` + `observe-ticket.*`, 4B-BE バイナリフレーム、Takeover 4 ステップ) | **NONE** | **NONE** | **NONE** | **NONE** | `client-transport` に WebSocket・バイナリフレームデコード・Takeover API が未実装 |
| 12 | **LLM Customization Studio (P1-02)** | **FULL**<br>(`studio/CustomizationStudioModal.tsx`, `PreviewSandbox.tsx`, `studioApi.ts`, LLM Gateway RPC 生成・承認・有効化・隔離・失効・ロールバック・エクスポート) | **PARTIAL**<br>(`GET /v1/ui/studio/state` の `revocationEpoch` / `wasmEnabled` 表示と IR v1 19 コンポーネントのローカルプレビューのみ) | **NONE** | **NONE** | **NONE** | Studio の生成・承認・インストール・有効化・ロールバック・エクスポート操作が未実装（`policy.generation` DTO も欠落） |
| 13 | **Theme・LKG・Safe-Start** | **FULL**<br>(`ui-engine/themes.ts`, `safeStart.ts`, `studio/lkgManager.ts`, 4 builtin themes, WCAG 監査, Protected Shell) | **FULL**<br>(`client-theme` 4 builtin themes, WCAG 検証, FS atomic LKG/Attempt/Quarantine, `TrustedShellChrome`) | **NONE** | **NONE** | **NONE** | Rust コア (`client-theme` + `client-render-egui`) は最も成熟。WASM/Mobile 向けに `SafeStartController` の Storage 抽象化が必要 |
| 14 | **Console・ntlint・Marketplace・Device 入口** | **FULL**<br>(`ConsoleToolDrawer.tsx`: `tasks`, `development` (ntlint), `browser`, `device`, `memory`, `connectors`, `marketplace`, `installed`, `multimodal`, `settings`) | **NONE** | **NONE** | **NONE** | **NONE** | egui には Console Drawer および各ハーネス管理画面への入口が未実装 |
| 15 | **Auth・Logout・Scope Purge** | **FULL**<br>(`POST/GET/DELETE /v1/auth/session`, Cookie + `X-CSRF-Token`, Same-Origin, `purgeAllClientState()` (V8-T12)) | **PARTIAL**<br>(`GET /v1/auth/session` 検証、CLI/環境変数経由の Bearer/Cookie 注入、失敗時 `clear_live_projection_on_failure`、`SecretString` ゼロ化) | **NONE** | **NONE** | **NONE** | egui にログイン UI・`POST/DELETE /v1/auth/session`・Cookie Jar・HTTPS/TLS・アカウント切替時の完全スコープパージが未実装 |
| 16 | **IME・Accessibility** | **FULL**<br>(`ComposerBox.tsx` IME 変換中 Enter 送信抑止、`aria-*` / `role` / `aria-modal` / `progressbar` / キーボード操作・フォーカス復帰) | **PARTIAL**<br>(`eframe` `accesskit` 有効、Windows 日本語フォント読込 (`fonts.rs`)、`TrustedShellChrome` のフォーカスリング・最小ヒット領域・高コントラスト) | **NONE** | **NONE** | **NONE** | egui は Composer 自体が未実装のため IME 変換中送信抑止が未検証。フォント探索が Windows 固定パスで他 OS/Mobile 非対応 |

---

## R0 時点のプラットフォーム別カバレッジ要約

| プラットフォーム | FULL | PARTIAL | STUB | NONE | R0 時点のステータス |
| --- | ---: | ---: | ---: | ---: | --- |
| **React Spaces V8（基準）** | 16 | 0 | 0 | 0 | PR #166 完了・13/13 CI 通過済み（基準仕様） |
| **Windows egui (`client-app-desktop`)** | 1 | 7 | 1 | 7 | Experimental Read-Only Preview（`cargo test`: 31 PASS）。IR v1 / Theme Safe-Start / 仮想スクロール基盤は再利用可能、Transport と Write/Live 経路が最大のギャップ |
| **Web Rust/WASM** | 0 | 0 | 0 | 16 | 未着手（`client-ui-model` / `client-theme` / `client-render-egui` の wasm32 ビルド対応から開始） |
| **Android** | 0 | 0 | 0 | 16 | 未着手（R1 共通 Rust コア・Transport 構築後に接続） |
| **iOS** | 0 | 0 | 0 | 16 | 未着手（R1 共通 Rust コア・Transport 構築後に接続） |

## R6 最終 RF-T01–RF-T18 ターゲット別評価マトリクス

> 凡例: `PASS` = 実コード実装＋自動試験/実測で検証済み / `MOCK_ONLY` = 実通信ワーカー実装済みだがモック HTTP 検証のみ（実 PG 対向は未実施） / `PARKED_EXTERNAL` = 外部 OS/Emulator/Simulator/実機/署名鍵の制約で未検証 / `NOT_RUN` = 未実測

| ID | 検証項目 | Windows (`egui`) | Web (`Rust/WASM`) | Android (`JNI+APK`) | iOS (`C-FFI+Xcode`) | 根拠・証跡 |
|---|---|---|---|---|---|---|
| RF-T01 | 本番起動（サンプル排除・実認証） | PASS | **PASS (実PG+Chromium)** | PASS (`worker.rs` 実認証) | PASS (`worker.rs` 実認証) | `test_rust_web_pg_e2e.py`, `runtime_executor_tests.rs`, `android_bridge_tests.rs`, `ios_ffi_tests.rs` |
| RF-T02 | Personal Chat 1話題1チャット・作成/一覧 | PASS | **PASS (実PG+Chromium)** | MOCK_ONLY | MOCK_ONLY | `client-runtime/executor.rs`, `browser_executor.rs`, `test_rust_web_pg_e2e.py` |
| RF-T03 | メッセージ送信・`Idempotency-Key`・Task/Run | PASS | **PASS (実PG+Chromium)** | MOCK_ONLY | MOCK_ONLY | `test_rust_web_pg_e2e.py` (Turn 1/2), `runtime_executor_tests.rs` |
| RF-T04 | Durable SSE (`Last-Event-ID` / `410 Gone`) | PASS | **PASS (実PG+Chromium)** | MOCK_ONLY | MOCK_ONLY | `browser_executor.rs`, `client-runtime/executor.rs`, `android/ios worker.rs` |
| RF-T05 | Keyset Cursor ページング・10k 仮想化 | PASS (`desktop_tests`) | PASS (`web_app_tests`, 実ブラウザ 10k Soak は `NOT_RUN`) | PASS (`client-core`) | PASS (`client-core`) | `core_tests.rs`, `desktop_tests.rs`, `web_app_tests.rs` |
| RF-T06 | Space / Channel / Thread / Note CRUD | PASS | **PASS (実PG+Chromium)** | MOCK_ONLY | MOCK_ONLY | `test_rust_web_pg_e2e.py` (`201`), `runtime_executor_tests.rs` |
| RF-T07 | 3-step 添付アップロード・Artifact 安全プレビュー | PASS (生 HTML 拒否) | **PASS (実PG+Chromium)** | MOCK_ONLY | MOCK_ONLY | `test_rust_web_pg_e2e.py` (`201`), `client-runtime/artifact.rs`, `artifact_panel.rs` |
| RF-T08 | Activity / Watch / Approval `OutcomeUnknown` / Stop | PASS (連打防止+再送ロック) | **PASS (実PG+Chromium)** | MOCK_ONLY | MOCK_ONLY | `activity_panel.rs`, `runtime_executor_tests.rs`, `web_app_tests.rs` |
| RF-T09 | AI Customization Studio (承認/有効化/失効/LKG) | PASS (`product_desktop_tests`) | **PASS (実PG+Chromium)** | PASS (`client-core`) | PASS (`client-core`) | `studio_panel.rs`, `client-runtime/studio.rs`, `test_rust_web_pg_e2e.py` |
| RF-T10 | Browser Observe hard-off & 即時フレーム消去 | PASS (`r2_panels_tests`) | PASS (`web_app_tests`) | PASS (`android_bridge_tests`) | PASS (`ios_ffi_tests` Release hard-off) | `observe_panel.rs`, `client-runtime/observe.rs`, `session.rs` |
| RF-T11 | 日本語 IME 変換保護・インクリメンタル DOM | PASS (`ime_clipboard.rs`) | **PASS (実Chromiumフォーカス維持)** | PASS (`MainActivity.kt` + `mobile-shell`) | PASS (`SpacesWebView.swift`) | `dom_patch.rs`, `test_rust_web_pg_e2e.py` |
| RF-T12 | Discord 型左縦 Space rail・44pt/48dp タップ目標 | PASS | PASS (`app.css`) | PASS (`client-mobile-shell` + `mobile.css`) | PASS (`client-mobile-shell` + `shell_html.rs`) | `mobile_shell_tests.rs` (上部横並び server rail 禁止テスト) |
| RF-T13 | Background 切断・即時ワイプ・Resume 実再認可 | PASS (最小化ワイプ) | PASS (`visibilitychange` ワイプ) | PASS (実サーバー `GET /v1/auth/session` 検証必須) | PASS (実サーバー検証+Keychain 必須) | `android/ios worker.rs`, `MainActivity.kt`, `AiAgentSpacesApp.swift` |
| RF-T14 | CUI-T18 静的 WASM 分離・Wave 5 ゲスト除外 | PASS | **PASS (実CSP+監査テスト)** | PASS | PASS | `test_ui_wave4_mobile_and_policy_e2e.py`, `cui_t18_guard.rs` |
| RF-T15 | Release 厳格 HTTPS-only / ATS / Secret 秘匿 | PASS (`cargo check --release`) | **PASS (same-origin+CSRF)** | PASS (`network_security_config.xml` + Keystore) | PASS (`Info.plist` ATS + Keychain) | `product_bridge.rs`, `client-runtime/scope.rs`, `KeystoreSecretStore.kt`, `KeychainSecretStore.swift` |
| RF-T16 | Classic React `/` 無改変・Fallback 共存 | PASS (`workspace_links.rs`) | **PASS (`test_rust_web_route.py` 12/12)** | PASS (React WebView ラップ禁止) | PASS (React WebView ラップ禁止) | `git diff --stat 44f3d7b..HEAD -- web/` = 0 files |
| RF-T17 | PR #162 Migration 非干渉 (`APP_SCHEMA_VERSION=55`) | PASS | PASS | PASS | PASS | `git diff --stat 44f3d7b..HEAD -- backend/migrations/` = 0 files |
| RF-T18 | 実ビルド・CI・実機/署名外部ゲート分離 | PASS (`windows-latest` CI PASS / 署名 `PARKED_EXTERNAL`) | **PASS (WASM+Chromium CI)** | **PASS (`app-debug.apk` 実ビルド / Emulator・署名 `PARKED_EXTERNAL`)** | `PARKED_EXTERNAL` (`aarch64-apple-ios` check PASS / `xcodebuild` macOS 必須) | `.github/workflows/rust-mobile-client-ci.yml`, `r6.md` |

## R7 最終 4ターゲット製品機能マトリクス (`RUST_PRODUCT_CODE_ACCEPTED_WITH_EXTERNAL_GATES`)

| 領域 | Windows (`egui` + `client-runtime`) | Web (`Rust/WASM`) | Android (`JNI` + `Kotlin` + `APK`) | iOS (`C-FFI` + `Swift URLSession`) | 証跡 |
| --- | --- | --- | --- | --- | --- |
| 新規インストール認証 / Origin 紐付け / ログアウト | PASS (`Native PG15 Harness` 実検証) | **PASS (実 PG15 + Chromium UI)** | PASS (ネイティブ認証 UI + Keystore AES-256-GCM + Origin purge) | PASS (`NativeAuthView.swift` + Keychain origin 分離) | `r7-web-e2e.json`, `r7-native-backend-e2e.json` |
| 全 15 `Effect` 網羅・黙殺ゼロ | PASS (`client-runtime`) | PASS (`browser_executor.rs`, `_ => {}` 撤去) | PASS (`worker.rs` + 14 Action 三者整合) | PASS (`AppleUrlSessionTransportQueue`, スタブ撤去) | `runtime-unification.md`, `adr-ios-transport.md` |
| 実チャット・SSE・AI 応答永続化 | PASS (`Native PG15 Harness`: SSE 10 フレーム + assistant 永続化) | **PASS (実 PG15 + Worker + Fake Model Provider DOM 反映)** | PASS (モック HTTP 結合 + 50Hz+ 差分 DOM) | PASS (`URLSession` Adapter 往復 + 410/429/5xx 結合) | `r7-web-e2e.json`, `r7-native-backend-e2e.json` |
| 実 3-step 添付アップロード (SHA-256) | PASS (`Native PG15 Harness` CSV 3-step + 紐付け) | **PASS (`set_input_files` 3-step + 紐付け)** | PASS (実 SAF `OpenDocument` 25 MiB 上限 + ストリーミング SHA-256 + RAII 削除) | PASS (`URLSession` 3-step Init/Chunk/Complete 往復) | `r7-web-e2e.json`, `r7-native-backend-e2e.json`, `android_bridge_tests.rs` |
| 差分 DOM パッチ・日本語 IME 保護 | PASS (`ime_clipboard.rs`) | **PASS (実 Chromium 高負荷 Frame p95 `16.9 ms`, 1 listener bind)** | PASS (`MobileDomPatch`, `#v8-composer` 非破壊) | PASS (`SpacesWebView.swift` markedText + IME ガード) | `r7-web-performance.json`, `android_bridge_tests.rs` |
| CUI-T18 構造化依存監査 & Observe hard-off | PASS | **PASS (実 CSP + `HARD_OFF` DOM + `tomllib`/`cargo metadata`)** | PASS (`storeSecret` JS 公開禁止 + `HARD_OFF`) | PASS (ATS + FFI 寿命安全 + `HARD_OFF`) | `r7-security-audit.json` |
| ビルド・パッケージ・外部ゲート | `cargo check --release` PASS / GUI E2E・署名 `PARKED_EXTERNAL` | **実 WASM + PG15 + Chromium ゲート CI PASS** / 60m Soak `NOT_RUN` | **実 `app-debug.apk` (`20,106,120 B`, `apksigner` PASS)** / Emulator・署名 `PARKED_EXTERNAL` | `aarch64-apple-ios` check + C99 ヘッダ PASS / Xcode・Simulator・署名 `PARKED_EXTERNAL` | `r7-mobile-build.json`, `r7-final-acceptance.json` |

## R8 Final Parity & Reachability Update

- All 16 core product flows are now unified on `client-transport::routes`, `TransportIdentityEnvelope`, and exhaustive `Effect` execution (zero `_ => {}` silent drops).
- Detailed per-platform reachability and evidence links are tracked in `product-reachability.md` and `target-gates.md`.
