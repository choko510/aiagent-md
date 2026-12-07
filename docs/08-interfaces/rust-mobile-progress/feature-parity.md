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
