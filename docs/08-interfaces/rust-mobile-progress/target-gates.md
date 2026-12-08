# 受入試験・ターゲットゲート台帳 (初期版 / R0)

- **作成日**: 2026-12-07
- **担当**: R0-C (Security / Platform Integration / CI Planning & PR #162 Migration Conflict Analysis)
- **ベースライン**: PR #166 (`44f3d7b3a1ef368385d1de4ae8fd12d818ef1bf6`) / Wave 4 完了時点

---

## 1. ゲート状態定義と非詐称ルール

各ターゲットは **7 つの独立状態** を個別に記録する。下位状態の `PASS` から上位状態の `PASS` を推測・昇格してはならず、未検証・外部環境依存の項目は必ず `NOT_RUN` または `PARKED_EXTERNAL` と明記する。

### 7 独立状態
1. **`SOURCE_IMPLEMENTED`**: 対象ターゲット向け実装（輸送層・OS ストレージ・UI/ライフサイクル）がコードベースに存在し、仕様要件を満たす。
2. **`BUILD_PASS`**: 対象ターゲット向けのコンパイルおよび成果物生成（`.exe` / WASM bundle / `.apk` / `.app`）が再現性高く成功する。
3. **`APP_LAUNCH_PASS`**: 生成したアプリがクラッシュせず起動し、初回描画および Auth Gate / Safe-Start まで到達する。
4. **`BACKEND_E2E_PASS`**: 実 PostgreSQL + 実 FastAPI Backend に対し、認証・CRUD・実チャット/SSE・Approval・Studio・ログアウトの往復 E2E が通過する。
5. **`SIMULATOR_OR_EMULATOR_PASS`**: 公式エミュレータ / シミュレータ / Headless Browser（Mobile Viewport 含む）上で主要受入試験が通過する。
6. **`REAL_DEVICE_PASS`**: 実際の物理端末（Windows 実機 / Android 実機 / iOS 実機 / モバイル実ブラウザ）上で操作・IME・メモリ・中断復帰が通過する。
7. **`SIGNED_RELEASE_READY`**: コード署名（Authenticode / Android Keystore / Apple Distribution）、SBOM、ライセンス帰属、ストア/配布ポリシー監査（CUI-T18 含む）が完了している。

### ステータス語彙
- `PASS`: 証跡付きで基準を満たし通過済み
- `PARTIAL`: 一部機能のみ実装・通過（不足範囲を明記）
- `EXPERIMENTAL`: 実験的プレビュー範囲（例: Read-Only 限定）のみ確認済み
- `NOT_RUN`: 未着手または未実行
- `FAIL`: 実行して不合格（原因要記録）
- `PARKED_EXTERNAL`: 物理実機・署名証明書・macOS/Xcode 環境等の外部依存により保留
- `N/A`: ターゲット特性上該当なし

---

## 2. 4 ターゲット × 7 独立状態 初期マトリクス (R0 時点)

> **注記**: 既存の React DOM Web UI (`web/`) は Wave 4 で Desktop / Mobile Web ともに `PASS` 済みであり、独立フォールバックとして維持される。本表の **Web** 列は R キャンペーンで構築する **Rust-first Web (WASM) ターゲット** の状態を示す。

| ターゲット | `SOURCE_IMPLEMENTED` | `BUILD_PASS` | `APP_LAUNCH_PASS` | `BACKEND_E2E_PASS` | `SIMULATOR_OR_EMULATOR_PASS` | `REAL_DEVICE_PASS` | `SIGNED_RELEASE_READY` | R0 時点の根拠・制約 |
|---|---|---|---|---|---|---|---|---|
| **Windows** (Rust `egui` + `glow`) | `PARTIAL` | `PASS` | `EXPERIMENTAL` | `NOT_RUN` | `N/A` | `EXPERIMENTAL` | `PARKED_EXTERNAL` | Wave 4 で Read-Only `client-app-desktop.exe` (`8.847 MB`) のビルド・Windows 11 5試行ベンチ (`cold_start_ms=297.447ms`) 済。書込/HTTPS TLS/Credential Manager/実 Backend E2E/Authenticode 署名は未実装。 |
| **Web** (Rust-first WASM) | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` | R0 計画段階 (`client-app-web` 未作成)。Wave 4 既存 React DOM Web はフォールバックとして `PASS` 維持。 |
| **Android** (Rust + `egui` / JNI) | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` | `client-app-android` 未作成。物理実機未接続 (`adb devices` = 0)・リリース署名 keystore 不在。 |
| **iOS** (Rust + `egui` / Swift-ObjC) | `NOT_RUN` | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` | `client-app-ios` 未作成。macOS/Xcode ビルドは CI (`macos-15` 限定トリガ) 導入予定。実機/Apple Distribution 証明書は外部依存。 |

---

## 3. 受入試験項目 (`RF-T01`–`RF-T18`) × 4 ターゲット 初期状態テーブル (R0)

| テスト ID | 受入試験領域・合格基準 | Windows | Web (WASM) | Android | iOS |
|---|---|---|---|---|---|
| **RF-T01** | **HTTPS TLS 検証 & Loopback 隔離**: 本番ビルドで HTTPS 証明書/Hostname 検証強制、非ループバック `http://` 拒否、Release ビルドの `test-ca`/`allow-loopback-http` compile guard 発火 | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` |
| **RF-T02** | **OS 安全ストレージ & 認証ライフサイクル**: OS 安全ストレージ (DPAPI/CredMan, Android Keystore, iOS Keychain, Web HttpOnly Cookie+CSRF) 保存・復元、ログアウト/切替/`revocationEpoch` 時の即時接続中断・メモリゼロ化・キャッシュ全消去 | `PARTIAL` *(SecretString ゼロ化のみ)* | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` |
| **RF-T03** | **Home 個人チャット & 履歴管理**: 新規チャット独立作成（内容混入 0）、履歴検索、Pin/Rename/Archive/Delete 確認、再起動・再読込後の状態永続化 | `NOT_RUN` *(Read-Only 表示のみ)* | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` |
| **RF-T04** | **Space / Channel / Thread / 共有メモ**: Space 1-click 遷移、Channel 切替、Thread 分岐・復帰、Note スコープ分離、Space 提案 Accept/Dismiss/Replay（Run 再実行 0） | `NOT_RUN` *(Read-Only 表示のみ)* | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` |
| **RF-T05** | **実チャット送受信・SSE・カーソル復旧**: 実 Backend Task/Run 実行、冪等キー重複排除、SSE 再接続/`Last-Event-ID`/`410`/順不同・重複パッチ耐性、Keyset カーソル前方/後方ページング | `PARTIAL` *(GET/SSE パーサ単体のみ)* | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` |
| **RF-T06** | **Composer・モデル許可一覧・添付**: Chat/Channel/Thread 別ドラフト保持、許可モデル選択、添付アップロード・失敗/キャンセル処理、Multimodal 連携 | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` |
| **RF-T07** | **Activity / Watch / Artifact 右パネル**: Activity 実状態フィルタ・ディープリンク、Watch/Run 区別、通知バッジ、4 タブ切替、Artifact プレビュー/ダウンロード、認可拒否・未対応種別フォールバック | `NOT_RUN` *(Read-Only 表示のみ)* | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` |
| **RF-T08** | **Approval & Protected Shell 権威境界**: 期限切れ・二重クリック・失効・`UNKNOWN` レシート・reconciliation の厳格処理、サーバ拒否時の偽成功 0、悪意あるテーマ/IR による Approval/Stop 隠蔽・偽装の完全阻止 | `PARTIAL` *(Trusted Shell Bar 描画・IR 拒否のみ)* | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` |
| **RF-T09** | **Canonical IR v1 バリデーション & クロスプラットフォーム描画等価性**: 未知 kind/field・閉路・深さ/ノード上限・NaN・生 HTML/`javascript:` 拒否、同一フィクスチャの 4 ターゲット意味等価描画、A2UI/AG-UI/MCP HTML 安全フォールバック | `PASS` *(Wave 1/4 `client-ui-model`/`client-render-egui` 通過)* | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` |
| **RF-T10** | **AI Customization Studio (Tier 0/1) & ライフサイクル**: 生成（有界リトライ/トークン/時間上限）・ゼロ副作用プレビュー・明示承認・CAS 更新・無効化・検疫・ロールバック・破損 LKG からの Safe-Start 復旧 | `PARTIAL` *(built-in Safe-Start 復旧のみ)* | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` |
| **RF-T11** | **CUI-T18 WASM 境界 & ストアポリシー適合**: Web のみ Trusted App 静的 WASM を SRI/CSP 付きで許可し、全ターゲットで動的ゲスト WASM ランタイム不在・`403 WASM_DISABLED_WAVE5` 維持、iOS/Android/Windows 成果物内 `.wasm` = 0 | `PARTIAL` *(依存不在のみ確認)* | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` |
| **RF-T12** | **10k 仮想スクロール & 50Hz ストリーミング性能**: 10,000 件可変長履歴の p95 フレーム `<= 16.7ms`・アンカー保持、50+ updates/s 有界結合キュー、起動時間・Idle RAM/CPU・バイナリ/転送サイズ・Soak 実測 | `EXPERIMENTAL` *(Wave 4 Read-Only 5試行実測済)* | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` |
| **RF-T13** | **日本語 IME・モバイルレイアウト・アクセシビリティ**: CJK 変換中 Enter 誤送信防止、選択/コピー/ペースト、Safe-Area・`>=44px` タッチ・横溢れ 0、キーボード操作・スクリーンリーダー・高コントラスト・文字拡大・視差軽減 | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` |
| **RF-T14** | **モバイル/OS ライフサイクル & オフライン・クラッシュ復旧**: バックグラウンド中断/復帰 ×30 回の状態復元、ネットワーク断→自動再接続、プロセス異常終了時のサーバ側 Task/Device 独立 Stop 継続 | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` |
| **RF-T15** | **Browser Live Observation 境界 (`BLO-OFF` / 有効時 `BLO-T`)**: 既定 `observe_enabled=false` で全 Media ルート/ソケット閉鎖 (`BLO-OFF-T01`–`03`)。将来有効化時のみ `BLO-T01`–`16`（テナント/オーナー隔離・プライバシー全面遮断・Revoke バリア・PITR フェンス）を Hard Gate 化 | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` |
| **RF-T16** | **既存機能導線・Classic Fallback & PR #162 Capability Gate**: Console 11 タブ（Development/`ntlint`・Device・Marketplace 等）および `?ui=classic` 導線維持、PR #162 未マージ環境での Capability Gate による安全劣化表示 | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` | `NOT_RUN` |
| **RF-T17** | **サプライチェーン・ライセンス・SBOM・リリース署名**: `cargo-deny` / `cargo-audit` 通過、禁止ライセンス/クレート 0、全ターゲット SBOM・SHA256SUMS・コード署名検証 | `PARTIAL` *(SBOM/SHA256 済、署名 `PARKED_EXTERNAL`)* | `NOT_RUN` | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` |
| **RF-T18** | **エミュレータ・実機総合受入**: Android Emulator / iOS Simulator / 各物理実機での E2E シナリオ完走およびスクリーンショット・ログ証跡の台帳固定 | `EXPERIMENTAL` *(Read-Only のみ)* | `NOT_RUN` | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` |

---

## 4. 旧テスト体系とのトレーサビリティ対応表

### 4.1 `V8-T01`–`V8-T15` → `RF-T` 対応表

| 旧 ID | 元の試験概要 (`IMPLEMENTATION_ORCHESTRATOR.md`) | 対応 `RF-T` | 備考 |
|---|---|---|---|
| `V8-T01` | Home 新規→初回送信で独立 chat、別 chat 混入なし | `RF-T03`, `RF-T05` | 実 Backend E2E で検証 |
| `V8-T02` | Hover 200ms・grace・overlay で main 幅不変、入力種別対応 | `RF-T03`, `RF-T13` | Desktop/Web ポインタ + モバイル代替 |
| `V8-T03` | 履歴検索、pin/rename/archive/delete 確認、再起動後状態 | `RF-T03` | |
| `V8-T04` | Space 1-click で main、channel 切替、個人 chat 直接移動 | `RF-T04` | |
| `V8-T05` | Thread/channel 分岐起点、note scope、戻る/再読込 | `RF-T04` | |
| `V8-T06` | Space 提案 accept/dismiss/replay、許可済みコピーのみ、Run 再実行なし | `RF-T04`, `RF-T08` | |
| `V8-T07` | Mobile drawer・戻る・swipe・横 overflow なし、IME/keyboard/safe area | `RF-T13`, `RF-T14` | Android/iOS/Mobile Web |
| `V8-T08` | Chat/channel/thread 別 draft、model 許可 list、添付 upload failure/cancel | `RF-T06` | |
| `V8-T09` | Activity 実状態/filters/deep links、Watch/Run 区別、通知 badge | `RF-T07` | |
| `V8-T10` | Approval 期限/二重 click/失効/UNKNOWN/reconciliation、偽成功なし | `RF-T08` | |
| `V8-T11` | Panel 4 tabs、scope 切替、artifact preview/download、認可拒否 | `RF-T07` | |
| `V8-T12` | REST/SSE 再接続/410/duplicate/out-of-order、refresh、logout/切替 cache purge | `RF-T02`, `RF-T05` | |
| `V8-T13` | Theme 切替・破損 theme/IR からの built-in 復旧、trusted Stop/approval 保護 | `RF-T08`, `RF-T10` | |
| `V8-T14` | 100/10k 履歴、streaming 50/s、scroll anchor、選択/IME、実測 | `RF-T12`, `RF-T13` | |
| `V8-T15` | 既存 Console/Device/`ntlint`/Marketplace 入口と独立 fallback 維持 | `RF-T16` | |

### 4.2 `CUI-T01`–`CUI-T22` → `RF-T` 対応表

| 旧 ID | 元の試験概要 (`cross-platform-generative-ui-research.md`) | 対応 `RF-T` | 備考 |
|---|---|---|---|
| `CUI-T01` | Data-only IR: 未知 field/kind/catalog、cycle、重複 ID、overflow、NaN、深さ超過拒否 | `RF-T09` | |
| `CUI-T02` | Bounded resources: fuzz/過大圧縮入力、DAG 増幅、複数 surface 総量上限 | `RF-T09`, `RF-T12` | |
| `CUI-T03` | Streaming consistency: 部分/重複/順不同パッチ、base 不一致、再接続→直近有効 snapshot | `RF-T05` | |
| `CUI-T04` | Shared render semantics: 同一 fixture の React/egui native/wasm 等価描画 | `RF-T09` | |
| `CUI-T05` | Protected shell: 悪意ある theme/UI の approval/Stop 隠蔽・偽装阻止 | `RF-T08` | |
| `CUI-T06` | Server-side authority: 偽装 user/tenant/run/revision/approval・直接 HTTP/IPC バイパス拒否 | `RF-T01`, `RF-T08` | |
| `CUI-T07` | Effects: replay、double click、UNKNOWN receipt、revoked capability の二重発火防止 | `RF-T08` | |
| `CUI-T08` | Safe preview: プレビューからの通信・秘密読取・デバイス操作・外部副作用 0 | `RF-T10` | |
| `CUI-T09` | Lifecycle: install 非自動有効化、明示承認、update CAS、検証失敗時の旧版維持 | `RF-T10` | |
| `CUI-T10` | Rollback/revoke: 実行中 disable、アカウント切替、旧 grant 拒否、再起動後復元拒否 | `RF-T02`, `RF-T10` | |
| `CUI-T11` | Crash recovery: 有効化中クラッシュ、ディスク満杯、破損 LKG、crash loop→Safe Mode | `RF-T10`, `RF-T14` | |
| `CUI-T12` | Isolation: ゲスト trap・無限ループ・メモリ膨張・悪意ある host import・タイムアウト | `RF-T11` | R キャンペーンではゲスト WASM 自体を排除 (`403`) |
| `CUI-T13` | Total runtime limits: メモリ上限超過時も Backend/Device プロセス無影響 | `RF-T11`, `RF-T14` | |
| `CUI-T14` | Supply chain: digest 不一致、zip bomb、symlink/traversal、未署名、ライセンス検査 | `RF-T17` | |
| `CUI-T15` | Japanese UX: CJK preedit/commit、カーソル、選択、コピー/ペースト、モバイルキーボード | `RF-T13` | |
| `CUI-T16` | Accessibility: フォーカス順、ラベル、スクリーンリーダー、文字拡大、コントラスト、視差軽減 | `RF-T13` | |
| `CUI-T17` | Performance: `P01`–`P12` 生実測値とベースライン比較 | `RF-T12` | |
| `CUI-T18` | Platform policy: iOS/Android 動的ゲスト能力排除、Web 静的 WASM 区別とフォールバック | `RF-T11` | |
| `CUI-T19` | Privacy: クロステナントキャッシュ遮断、秘密投影防止、エクスポート/ログリダクション | `RF-T02` | |
| `CUI-T20` | Recovery authority: GUI プロセス死亡時の独立サーバ Task/Device Stop・復旧経路 | `RF-T14`, `RF-T16` | |
| `CUI-T21` | Protocol adapters: A2UI/AG-UI fixture、未知 MIME/version、MCP HTML 無効/テキストフォールバック | `RF-T09`, `RF-T11` | |
| `CUI-T22` | AI repair budget: 有界リトライ/トークン/時間、不正生成の非有効化、監査証跡 | `RF-T10` | |

### 4.3 `P01`–`P12` 性能指標 → `RF-T` 対応表

| 指標 ID | 測定項目 | 対応 `RF-T` | 備考 |
|---|---|---|---|
| `P01` | Idle 基本チャット (100 件メッセージ、RAM / Idle CPU) | `RF-T12` | Windows `N-P01` / Web `W-P02, W-P03` |
| `P02` | Cold / Warm 起動時間 (Time to First Interactive) | `RF-T12` | Windows `N-P02` / Web `W-P01` |
| `P03` | 10k 可変長履歴仮想スクロール (p95 `<=16.7ms`, anchor) | `RF-T12` | Windows `N-P03` / Web `W-P11` |
| `P04` | 50 updates/s ストリーミング結合キュー・入力遅延 | `RF-T12` | Web `W-P12` |
| `P05` | Rich UI (16 surfaces, chart/table/markdown) | `RF-T09`, `RF-T12` | |
| `P06` | Theme 切替 50 回反復（リソースリーク 0） | `RF-T10`, `RF-T12` | |
| `P07` | 拡張インストール/有効/無効 100 回反復・失効解放 | `RF-T10`, `RF-T12` | |
| `P08` | 長時間 Soak (2h 基準 / 24h リリース前) | `RF-T12`, `RF-T14` | |
| `P09` | Web 初期ロード・圧縮転送サイズ・フォント分離 | `RF-T12` | Web `W-P09` (WASM バンドル計測へ拡張) |
| `P10` | モバイル IME / キーボード開閉・suspend/resume ×30 | `RF-T13`, `RF-T14` | Android / iOS 必須 |
| `P11` | 敵対的上限入力時の Trusted Chat/Stop 生存 + バイナリサイズ | `RF-T08`, `RF-T09`, `RF-T12` | Windows `N-P11` (binary size) 含む |
| `P12` | アクセシビリティ・キーボード・スクリーンリーダー・CJK パリティ | `RF-T13` | |

### 4.4 `BLO-T01`–`16` / `BLO-OFF-T01`–`03` → `RF-T` 対応表

| 旧 ID | 元の試験概要 (`browser-live-observation.md`) | 対応 `RF-T` | 適用条件 |
|---|---|---|---|
| `BLO-OFF-T01`–`03` | `observe_enabled=false` 時に全 media route / socket / offer が閉鎖されていること | `RF-T15` | **通常リリース必須ゲート** |
| `BLO-T01`–`11` | テナント/オーナー隔離、Agent 継続、CDP/秘密非漏洩、無権限昇格 0、機密画面全面ブロック、Revoke/Cancel 停止、Relay 障害耐性、Raw frame 非永続化、有界資源、状態表示、Auth/Origin/CSRF 保護 | `RF-T15` | **Live Viewer 有効化リリースのみ Hard Gate** |
| `BLO-T12` | 目標 fps / 遅延 / 資源影響の実測と未達時開示 | `RF-T12`, `RF-T15` | Live Viewer 有効化時 SHOULD |
| `BLO-T13`–`16` | Handoff 競合遮断、Revoke 送信バリア後の新規 frame 0、SPA/iframe/canvas 不明時全面ブロック、PITR 旧 `restoreIncarnation` 遮断 | `RF-T15` | **Live Viewer 有効化リリースのみ Hard Gate** |

---

## 5. R7 最新 4 ターゲット × 7 独立状態マトリクス (`RUST_PRODUCT_CODE_ACCEPTED_WITH_EXTERNAL_GATES`)

| ターゲット | `SOURCE_IMPLEMENTED` | `BUILD_PASS` | `APP_LAUNCH_PASS` | `BACKEND_E2E_PASS` | `SIMULATOR_OR_EMULATOR_PASS` | `REAL_DEVICE_PASS` | `SIGNED_RELEASE_READY` | R7 時点の根拠・外部ゲート境界 |
|---|---|---|---|---|---|---|---|---|
| **Windows** (`egui` + `client-runtime`) | `PASS` | `PASS` *(Linux release check PASS; `windows-latest` opt-in)* | `PARKED_EXTERNAL` *(Windows GUI 環境依存)* | `PASS` *(Linux-hosted Native Runtime 実 PG15 ハーネス 10/10 PASS; GUI E2E とは明確区分)* | `N/A` | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` *(Authenticode 署名鍵なし)* | `r7-native-backend-e2e.json` |
| **Web** (`Rust/WASM`) | `PASS` | `PASS` *(`client_app_web_bg.wasm` 1.36 MiB / gzip 367 KiB)* | `PASS` *(Chromium 5 試行 Cold Boot p50 623.66 ms)* | `PASS` *(実 PG15 + Worker + Fake Model Provider + Chromium フル UI 10/10, 0 fetch shortcuts)* | `PASS` *(Headless Chromium E2E + 高負荷 Frame p95 16.9 ms; 60m Soak `NOT_RUN`)* | `PARKED_EXTERNAL` | `PASS` *(厳格 CSP + CUI-T18 構造化監査 + fail-closed CI)* | `r7-web-e2e.json`, `r7-web-performance.json` |
| **Android** (`JNI` + `Kotlin` + `APK`) | `PASS` | `PASS` *(`arm64-v8a` + `x86_64` + `app-debug.apk` 20.1 MB + `apksigner` Debug PASS)* | `PARKED_EXTERNAL` *(Emulator KVM 不在)* | `PARTIAL` *(実 HTTP loopback 結合 13/13 PASS; Emulator 実 PG 対向は `PARKED_EXTERNAL`)* | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` *(Play Release 署名鍵なし)* | `r7-mobile-build.json` |
| **iOS** (`C-FFI` + `Swift URLSession`) | `PASS` | `PARTIAL` *(`aarch64-apple-ios` check + C99 ヘッダ PASS; `xcodebuild` macOS 依存で `PARKED_EXTERNAL`)* | `PARKED_EXTERNAL` | `PARTIAL` *(URLSession Adapter 往復 + loopback 結合 10/10 PASS; Simulator 実 PG 対向は `PARKED_EXTERNAL`)* | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` *(Apple 署名鍵なし)* | `adr-ios-transport.md`, `r7-mobile-build.json` |
