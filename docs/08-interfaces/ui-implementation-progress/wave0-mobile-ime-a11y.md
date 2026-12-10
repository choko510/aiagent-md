# Wave 0 モバイル・日本語IME・アクセシビリティ実現性調査 (UI0-B)

- **作業ブランチ**: `feat/ui0-b-mobile-feasibility`
- **調査基準日時**: `2026-12-06`
- **承認済みUX基準 (`spaces-v8.html`)**:
  - Size: `75,146` bytes（無変更検証済み）
  - SHA-256: `5e90de33d7da4030f54fbedd08e4f3e0589060ecf12b2d9651707adc9fd4e5b1`
- **再現ハーネス**: `ui-experiments/v8-reference-probe/probe_v8_reference.py`
- **機械可読トレース**: `docs/08-interfaces/ui-implementation-progress/evidence/wave0/v8_reference_trace.json`
- **スクリーンショット**: `docs/08-interfaces/ui-implementation-progress/evidence/wave0/screenshots/`（9枚）

---

## 1. 証拠ステータス凡例（誠実性ルール）

本レポートでは以下のステータスを厳密に区別し、未実施・外部依存項目を `PASS` と誤記しない。

| ステータス | 意味 |
|---|---|
| `PLAYWRIGHT_CHROMIUM` | 実ヘッドレス Chromium (`156.0.8078.4`) 上で操作・DOM・AXTree・CDP IME・スクリーンショットを実測検証済み |
| `SOURCE_READ` | ローカル Cargo レジストリ実ソース (`egui 0.37.0` / `eframe 0.37.0` / `egui-winit 0.37.0` / `winit 0.30.13` / `accesskit_winit 0.34.0`) を直接精読して確認済み |
| `BUILD` | 対象プラットフォーム向けバイナリ／バンドルをビルド確認済み |
| `EMULATOR` | エミュレータ／シミュレータ上で実動作・UI確認済み |
| `REAL_DEVICE` | 実機上で確認済み |
| `NOT_RUN` | ローカルに一部ツール／SDKが存在する可能性があるが、Wave 0 では未実行・未ビルド |
| `PARKED_EXTERNAL` | macOS/Xcode 不在または実機未接続など外部環境制約によりローカル実行不可 |

---

## 2. `spaces-v8.html` ヘッドレス Chromium 検証結果 (`PLAYWRIGHT_CHROMIUM`)

`python ui-experiments/v8-reference-probe/probe_v8_reference.py` を実行し、JSエラー `0` 件・Consoleエラー `0` 件で全項目を通過した。

### 2.1 PC `1440x900` 検証項目と実測値

| シナリオ | 検証結果 | 実測値 / スクリーンショット |
|---|---|---|
| Home 空状態 | PASS | `#app` に `personal`, `new-chat`, `closed`、`.welcome` 表示、`#messages .msg` = `0`、`composer_box.y = 476.0625`、横溢れなし (`scrollWidth=1440`) → `v8_ref_pc_home_empty.png` |
| 初回送信で独立チャット生成＋下部移動 | PASS | 送信後 `new-chat` 解除、`msg_count = 2`、`header = "Wave 0 の設計確認をしたい"`、`composer_box.y = 757.5` (`+281.4px` 下部移動)、`home_channels_count = 4` → `v8_ref_pc_chat.png` |
| Home アイコン 200ms hover オーバーレイ | PASS | 280ms 待機後に `#homeFlyout.open` (`aria-hidden="false"`, `inert=false`)。`main.main` 幅は hover 前 `1364px` / hover 中 `1364px` (変化 `0px`)。`#flySearch` で `"プリウス"` 絞り込み成功、`Escape` で閉鎖し `[data-space="home"]` へフォーカス復帰 |
| Space 切替とチャンネル一覧 | PASS | `#rail [data-space="dev"]` 押下で即 `server` モード、`.channels` (`display: flex`)、選択チャンネル `main` (`aria-current="page"`)、一覧 `[メインチャット, UI・デザイン, 宣言型UI・拡張, 性能・ベンチマーク, 共有メモ]` → `v8_ref_pc_space.png` |
| 右パネル＋4タブ切替 | PASS | `#panelToggle` で `#app.closed` 解除 (`aria-expanded="true"`)。`threads` (`関連する話題`) / `notes` (`採用方針`) / `artifacts` (`UI設計メモ.md`) / `runs` (`GitHubへのPR作成`) の全4タブ切替・描画確認 → `v8_ref_pc_panel.png` |
| アクティビティ画面＋承認ダイアログ＋テーマ切替 | PASS | `#activityButton` で `#activityView` 表示、`approval` フィルタで1件抽出、`内容を確認` で `#extraDialog` (`操作内容を確認`) 表示 → `v8_ref_pc_activity.png`。デモ承認で `承認済み（モック）` へ遷移、`Escape` で閉じる。`#theme` で Dark (`rgb(37, 38, 44)`) ⇔ Light (`rgb(250, 250, 250)`) 切替 → `v8_ref_pc_light.png` |
| アクセシビリティ / ARIA / Tab 順 / Escape | PASS (ギャップ記録あり) | Chromium AXTree `327` ノード、ARIA snapshot `91` 行、可視ボタン `45` 件すべてにアクセシブル名あり（`unlabeled_buttons: []`）、`:focus-visible` 付きのキーボード Tab 移動確認、`dialog` の `Escape` 閉鎖確認 |

**`spaces-v8.html` モック内で確認された既知の ARIA 改善余地（Wave 1 React 実装で解消対象）**:
1. `aside#side` に `aria-label` が未設定（`complementary` ランドマークの識別名不足）
2. `.tabs button` に `role="tablist"` / `role="tab"` / `aria-selected` が未設定
3. `#historyMenu` に `role="menu"` / `role="menuitem"` が未設定
4. `#activityView` に `role="dialog"` または `aria-label` が未設定（また開いている間 `#app` 側に `inert` が付かない）

### 2.2 モバイル `390x844` / `360x800` 検証結果 (`PLAYWRIGHT_CHROMIUM`)

| ビューポート | 検証項目 | 実測値 / スクリーンショット |
|---|---|---|
| `390x844` | 上部横並びサーバーバー非表示 | 閉鎖時 `#rail` computed `display = "none"` |
| `390x844` | 左ナビゲーションドロワー | `#channelToggle` で `#app.channel-open`、`.rail` (`x=0, y=0, w=72, h=844`) と `.channels` (`x=72, y=0, w=318, h=844`) が縦並びドロワーとして同時表示。Space 選択後もチャンネル選択まで開いたまま維持 → `v8_ref_mobile_390_drawer.png` |
| `390x844` | 戻るボタン・Escape・チャンネル選択 | `#closeNav` および `Escape` の両方でドロワー閉鎖。チャンネル選択後 `#rail` 非表示復帰 → `v8_ref_mobile_390.png` |
| `390x844` | 右パネルスライドオーバー | `#side` が `position: fixed`, `x=0, width=390, height=844` で全幅スライドオーバー |
| `390x844` | 横スクロール溢れ (`scrollWidth <= innerWidth`) | Home / Drawer / Space / Panel 全状態で `scrollWidth = 390 <= 390` (`overflowX: false`) |
| `360x800` | 全状態オーバーフロー・ドロワー・右パネル | Home / Drawer / Space / Panel 全状態で `scrollWidth = 360 <= 360` (`overflowX: false`)、戻るボタン & Escape 動作、右パネル `width=360` → `v8_ref_mobile_360.png` |

### 2.3 日本語 IME・複数行・コピー＆ペースト検証結果 (`PLAYWRIGHT_CHROMIUM`)

CDP `Input.imeSetComposition` / `Input.dispatchKeyEvent(rawKeyDown)` / `Input.insertText` を用いて実ヘッドレス Chromium の `#mainInput` で検証した実測シーケンス:
1. `Input.imeSetComposition("にほんご")` → `compositionstart` + `compositionupdate("にほんご")` 発火、入力値 `"にほんご"`
2. 変換中の `Enter` (`rawKeyDown` + `keyUp`, `isComposing: true, keyCode: 13`) → `#messages .msg` 件数は `0` のまま（**誤送信抑止を確認**）
3. `Input.insertText("日本語")` → `compositionupdate("日本語")` + `compositionend("日本語")` 発火、入力値 `"日本語"`
4. 確定後の `Enter` (`isComposing: false`) → メッセージ送信され、`#messages .msg` が `2` 件、送信本文 `"日本語"` を確認
5. `Shift+Enter` 複数行入力: `"1行目"` → `Shift+Enter` → `"2行目"` で未送信のまま `"1行目\n2行目"` を保持し、続く `Enter` で改行込み送信を確認
6. コピー＆ペースト: `"コピー対象テキスト"` → `Control+A` → `Control+C` → `"貼付: "` + `Control+V` で `"貼付: コピー対象テキスト"` を確認

*(注記: `spaces-v8.html` は `keydown` で `!e.isComposing` のみを判定している。Android/古いWebKit 向けの `e.keyCode === 229` ガードや `compositionend` 直後の Safari 対策は Wave 1 React 実装側で補完すべき点である。)*

---

## 3. ローカル SDK / デバイス環境の実測監査

システム環境変数は変更せず、ローカルコマンドの実出力のみを記録した。

| 確認項目 | 確認コマンド / 手段 | 実測結果 | 影響するプラットフォームステータス |
|---|---|---|---|
| ホスト OS | `[System.Environment]::OSVersion.VersionString` | `Microsoft Windows NT 10.0.26320.0` | macOS / Xcode 不在のため iOS ネイティブは `PARKED_EXTERNAL` |
| Xcode | `Get-Command xcodebuild` | 不在（Windows ホスト） | iOS `BUILD` / `EMULATOR` / `REAL_DEVICE` = `PARKED_EXTERNAL` |
| Rust Toolchain | `cargo --version` / `rustup target list --installed` | `cargo 1.99.1 (5f94df478 2026-08-27)`、導入済みターゲットは `x86_64-pc-windows-msvc` のみ (`wasm32-unknown-unknown` / Android / iOS ターゲット未導入) | Android/iOS Rust ビルド = `NOT_RUN` / `PARKED_EXTERNAL` |
| Android 環境変数 | `ANDROID_HOME`, `ANDROID_SDK_ROOT`, `ANDROID_NDK_HOME` | いずれも未設定（空） | ツール側での自動検出未設定 |
| Android SDK 実ディレクトリ | `Test-Path "$env:LOCALAPPDATA\Android\Sdk"` / `emulator.exe -list-avds` | フォルダ自体は存在（`build-tools`, `cmake`, `emulator`, `ndk`, `platform-tools`, `platforms`, `system-images`）、AVD 2種 (`DiPlay_U74_Update`, `Medium_Phone_API_36.1`) 検出 | AVD 起動・アプリビルドは Wave 0 未実施のため Android `BUILD` / `EMULATOR` = `NOT_RUN` |
| Android 実機 | `adb devices` (`winget` 版 `platform-tools\adb.exe`) | `List of devices attached`（接続実機 `0` 台） | Android `REAL_DEVICE` = `PARKED_EXTERNAL` |

---

## 4. `egui/eframe` vs `React DOM` クロスプラットフォーム実現性比較

ローカル Cargo キャッシュの `egui 0.37.0`、`eframe 0.37.0`、`egui-winit 0.37.0`、`winit 0.30.13`、`accesskit_winit 0.34.0` を直接精読 (`SOURCE_READ`) した結果と、Web/Chromium 実測 (`PLAYWRIGHT_CHROMIUM`) に基づく比較を以下に示す。

### 4.1 プラットフォーム別・技術別 能力比較表

| 評価軸 | 対象OS | `egui / eframe` (`0.37.0`, `SOURCE_READ`) | `React DOM` (Browser / Tauri WebView / PWA) |
|---|---|---|---|
| **日本語 IME**<br>(Preedit / Commit / Enter抑止 / 変換候補窓) | **Windows** | `egui-winit 0.37.0` (`src/lib.rs:764-829, 1258-1308`) が `winit::event::Ime::Preedit/Commit` を `egui::ImeEvent` に変換し、`set_ime_allowed` と `set_ime_cursor_area` で変換候補窓位置をOSへ通知する。ただし `egui-winit` コメント（`src/lib.rs:738-803`）にもある通り OS/IME ごとのイベント順序差・Windows 固有ワークアラウンドが残る。 | OS ネイティブ IME + ブラウザ `<textarea>` 実装に委譲。`compositionstart/update/end` と `KeyboardEvent.isComposing` により変換中 Enter 抑止・候補窓追従が標準動作（Chromium `156` で `PLAYWRIGHT_CHROMIUM` 実測済み）。 |
| | **Web** | `eframe 0.37.0` (`src/web/text_agent.rs:11-50, 231-447`) は Canvas 上に直接文字入力できないため、**1x1px の透明な隠し `<input type="text">` (`TextAgent`)** をカーソル座標へ追従配置し、`compositionstart`/`input`/`compositionend`/`keydown(229/0)` を自前差分で `egui::ImeEvent` へ橋渡しする方式。Android Gboard `keyCode=229` や iOS Korean `keyCode=0` 向け個別ワークアラウンドを抱える。 | ブラウザ標準の可視 `<textarea>` / `<input>` が直接フォーカスを持つため、隠し要素ハックや座標計算ズレが不要。ブラウザ標準の変換候補表示・予測変換・音声入力がそのまま機能する。 |
| | **iOS** | `winit 0.30.13` (`src/platform_impl/ios/view.rs:335-346, 543-566` および `window.rs:366-388`) は `UIKeyInput` のみを実装し **`UITextInput`（`markedText` 未確定文字列プロトコル）を実装していない**。`WindowEvent::Ime` は発火せず、`insertText:` で確定文字が1文字ずつ `KeyEvent` 化され、`set_ime_cursor_area` / `set_ime_purpose` は警告を出して無視される。日本語インライン変換 UX がネイティブ水準に達しない。 | `WKWebView` / Mobile Safari の `<textarea>` は UIKit の `UITextInput` を完全実装しており、日本語フリック・予測変換・ライブ変換・インライン下線・候補表示が標準動作する。 |
| | **Android** | `winit 0.30.13` (`src/platform_impl/android/mod.rs:450-466, 916-926`) では `WindowEvent::Ime` が実装されておらず、`set_ime_cursor_area` / `set_ime_purpose` は空実装 `{}`、`set_ime_allowed` は `show_soft_input`/`hide_soft_input` 呼び出しのみ。Gboard 等の変換中 Preedit を `egui` に渡す経路が `winit 0.30.13` 単体では欠落している。 | Android WebView / Chrome の `<textarea>` は `InputConnection` をネイティブ実装しており、Gboard 等の日本語フリック・変換候補・確定抑止が標準動作する。 |
| **テキスト選択・コピー＆ペースト** | **Windows** | `egui-winit/src/clipboard.rs:44, 94, 133` で `arboard` クレート経由の OS クリップボード連携あり。`TextEdit` や `LabelSelectionState` で文字列選択は可能だが、OS標準の右クリックコンテキストメニューやブラウザ同等の一部選択操作は自前実装依存。 | ブラウザ／WebView 標準の選択範囲ハンドル、ダブル/トリプルクリック選択、右クリックメニュー、`Ctrl+C/V/X`、システムクリップボード連携が追加実装なしで動作（`PLAYWRIGHT_CHROMIUM` 実測済み）。 |
| | **Web** | `eframe` Web ではキャンバス描画テキストに OS/ブラウザ標準の長押し選択・ブラウザコンテキストメニューが出ない。`TextAgent` は 1x1px 隠し `<input type="text">` のため、複数行選択ハンドルや iOS/Android ブラウザのネイティブ「コピー/ペースト」ポップアップと乖離する。 | ブラウザ標準の DOM テキスト選択、タッチ長押しハンドル、システムコピー/ペーストポップアップがそのまま使える。 |
| | **iOS / Android** | `egui-winit/src/clipboard.rs:8-12, 91, 130, 146` において `arboard` が `#[cfg(not(any(target_os = "android", target_os = "ios")))]` で除外されており、**モバイルネイティブではデフォルトでアプリ内メモリ (`self.clipboard: String`) のみにフォールバックし、OS システムクリップボード (`UIPasteboard` / `ClipboardManager`) に繋がらない**。タッチのドラッグ選択ルーペ・OSメニューも自前実装が必要。 | `WKWebView` / Android WebView / モバイルブラウザが OS クリップボードと長押し選択ルーペ・アクションバーを標準提供する。 |
| **アクセシビリティ**<br>(Screen Reader / AccessKit vs ARIA / キーボード) | **Windows** | `egui` + `egui-winit` (`accesskit` feature) + `accesskit_winit 0.34.0` + `accesskit_windows 0.35.0` により UI Automation ツリー出力と `ActionRequest` が利用可能。ただしアプリ側で全ウィジェットの Role/Label/Focus 順を丁寧に設計する必要がある。 | DOM + ARIA ランドマーク + `<dialog>` / `aria-label` / `:focus-visible` で NVDA / Narrator / Chrome AXTree に標準対応（`spaces-v8.html` で AXTree `327` ノード検証済み）。 |
| | **Web** | **`eframe 0.37.0` (`src/web/app_runner.rs:403`) に `accesskit_update: _, // not currently implemented` と明記されており、Web (WASM) では AccessKit DOM ツリーが未実装**。`web_screen_reader` feature (`Cargo.toml:100-102`) も `SpeechSynthesis` による簡易発話のみで、標準スクリーンリーダーの要素走査・ARIA ランドマーク・Tab ナビゲーションを代替できない。 | HTML セマンティクス + WAI-ARIA (`navigation`, `main`, `tablist`, `dialog`, `inert`, `Escape` フォーカス復帰) によりスクリーンリーダーとキーボード操作を完全制御可能。 |
| | **iOS** | `accesskit_winit 0.34.0` に `accesskit_ios 0.2.0` バックエンドは存在するが、iOS ネイティブビルド自体が Windows 環境では `PARKED_EXTERNAL` であり、VoiceOver 実機動作確認は未取得。 | `WKWebView` / Safari は DOM + WAI-ARIA をそのまま VoiceOver のローター・スワイプ移動へ変換する。 |
| | **Android** | `egui-winit 0.37.0/Cargo.toml:55,94-96` は `accesskit_winit` の `accesskit_android` feature を有効化しておらず（`accesskit_winit/Cargo.toml:111-114` では `optional = true`）、未設定のままでは `null.rs` に落ちて TalkBack が空になる。有効化する場合も `embedded-dex` / JNI 連携と Android 実機検証が必要。 | Chrome / Android WebView は DOM + WAI-ARIA をそのまま TalkBack フォーカス移動へ変換する。 |
| **モバイル操作性**<br>(Drawer / Back / Swipe / Safe Area / Keyboard Inset / 回転) | **Windows** | 該当なし（デスクトップ向け、`winit` ウィンドウリサイズで対応）。 | レスポンシブ CSS メディアクエリでデスクトップ・狭幅ウィンドウの両対応可能。 |
| | **Web** | 全画面 `<canvas>` 描画のため、スワイプジェスチャ・物理戻る（History API連携）・ソフトウェアキーボード出現時の `visualViewport` リサイズ追従・`env(safe-area-inset-*)` をすべて自前でアプリ座標系へ変換・再レイアウトする必要がある。 | CSS `100dvh`, `env(safe-area-inset-*)`, `@media(max-width:600px)`, `touchstart/touchend` による左端スワイプ、History API (`popstate`) による戻る操作が標準仕様で構築できる（`390x844` / `360x800` 横溢れゼロ検証済み）。 |
| | **iOS** | `egui-winit/src/safe_area.rs:1-56` は iOS の `window.safeAreaInsets()` 取得のみ実装済み。一方、ソフトウェアキーボード高さ取得（`UIKeyboardWillChangeFrameNotification` 相当の自動インセット）、ネイティブエッジスワイプ戻る、`UIViewController` 回転アニメーション協調はアプリ／ブリッジ側の追加実装が必要。 | `WKWebView` / Capacitor / Safari では CSS `env(safe-area-inset-*)`、`interactive-widget=resizes-content` または `visualViewport`、`100dvh` によりレイアウト協調が容易（ただし実機キーボード高さ挙動は実機確認が必要）。 |
| | **Android** | `egui-winit/src/safe_area.rs` は `#[cfg(target_os = "ios")]` のみで **Android の Safe Area / ステータスバー / ナビゲーションバー / IME キーボード高さインセットは未実装**。またシステム「戻る」ジェスチャ（`OnBackPressedCallback`）や回転時のライフサイクル再生成も `winit`/`GameActivity` 側の個別実装が要る。 | WebView / TWA / Capacitor では CSS `env(safe-area-inset-*)`・`WindowInsetsCompat` 連携・Android Back Dispatcher から JS ルータへのイベント橋渡しが確立している。 |

---

## 5. プラットフォーム別 検証ステータス一覧

| プラットフォーム | 技術 | `BUILD` | `EMULATOR` | `REAL_DEVICE` | 補記 (`SOURCE_READ` / `PLAYWRIGHT_CHROMIUM`) |
|---|---|---|---|---|---|
| **Windows (x86_64)** | `React DOM` (Chromium) | `NOT_RUN` (独立WebアプリビルドはUI0-A/Wave1担当) | `NOT_RUN` | `PLAYWRIGHT_CHROMIUM` (`spaces-v8.html` `1440x900` 全項目 PASS) | 日本語IME CDP検証・AXTree・フォーカス順・Light/Dark検証済み |
| **Windows (x86_64)** | `egui / eframe` | `NOT_RUN` (UI0-A担当) | N/A | `NOT_RUN` (UI0-A担当) | `SOURCE_READ`: `winit` IME・`arboard`・`accesskit_windows` 実装確認済み |
| **Web (WASM / Browser)** | `React DOM` | `NOT_RUN` (Wave 1担当) | `PLAYWRIGHT_CHROMIUM` (`1440x900`, `390x844`, `360x800`) | `NOT_RUN` | `spaces-v8.html` 基準トレース・横溢れゼロ・IME・ARIA検証済み |
| **Web (WASM)** | `eframe` (`wasm32`) | `NOT_RUN` (`wasm32-unknown-unknown` ターゲット未導入) | `NOT_RUN` | `NOT_RUN` | `SOURCE_READ`: 1x1px `TextAgent` IME方式、**AccessKit Web 未実装** |
| **iOS** | `React DOM` (WebView/Safari) | `PARKED_EXTERNAL` (macOS/Xcode不在) | `PARKED_EXTERNAL` (iOS Simulator不可) | `PARKED_EXTERNAL` | `PLAYWRIGHT_CHROMIUM` で `390x844` モバイルレイアウト・ドロワー・スワイプ前提CSSのみ事前検証 |
| **iOS** | `egui / eframe` (native) | `PARKED_EXTERNAL` (macOS/Xcode不在) | `PARKED_EXTERNAL` | `PARKED_EXTERNAL` | `SOURCE_READ`: `winit` `UITextInput` 未実装（IME Preedit不可）、クリップボードOS未接続、Safe Areaのみ実装あり |
| **Android** | `React DOM` (WebView/PWA) | `NOT_RUN` | `NOT_RUN` (AVD存在のみ確認) | `PARKED_EXTERNAL` (`adb devices` 0台) | `PLAYWRIGHT_CHROMIUM` で `360x800` / `390x844` レスポンシブ確認済み |
| **Android** | `egui / eframe` (native) | `NOT_RUN` (Android Rustターゲット未導入) | `NOT_RUN` (AVD存在のみ確認) | `PARKED_EXTERNAL` (`adb devices` 0台) | `SOURCE_READ`: `winit` IME未実装、クリップボードOS未接続、Safe Area/Keyboard Inset未実装、`accesskit_android` デフォルト無効 |

---

## 6. Wave 1 に向けた技術選定上の事実ベース結論

1. **Web・モバイル（iOS / Android）および日本語IME・アクセシビリティの確実性では `React DOM` が圧倒的に有利**:
   - 実ソース精読 (`SOURCE_READ`) により、`egui/eframe 0.37.0` + `winit 0.30.13` では **(a) Web版で AccessKit が未実装 (`app_runner.rs:403`)**、**(b) iOS/Android ネイティブで `UITextInput` / `WindowEvent::Ime` によるインライン変換・候補位置通知が未実装**、**(c) iOS/Android で OS クリップボード連携 (`arboard`) が無効化されアプリ内文字列にフォールバック**、**(d) Android の Safe Area / キーボードインセットが未実装** という構造的ギャップが確認された。
   - 一方、`React DOM` は `spaces-v8.html` の Playwright 実測 (`PLAYWRIGHT_CHROMIUM`) で PC `1440x900`・モバイル `390x844`/`360x800`・日本語 IME 変換中 Enter 抑止・複数行・コピペ・ARIA/Escape の基準挙動を単一コードベースで満たすことを確認できた。
2. **`egui` を採用検討する場合の適用境界**:
   - `egui` はデスクトップ（Windows / macOS / Linux）の軽量クライアント評価（UI0-A のベンチ対象）に限定すべきであり、Web / iOS / Android のプライマリ UI 基盤に据えると日本語 IME・システムクリップボード・スクリーンリーダー・モバイルソフトキーボード追従の大部分をネイティブブリッジで自前実装する負債が発生する。
3. **Wave 1 実装で補完すべき `spaces-v8.html` 側のギャップ**:
   - `aside#side` への `aria-label` 付与、`.tabs` への `role="tablist"` / `role="tab"` / `aria-selected`、コンテキストメニューの `role="menu"`、オーバーレイ表示中の背景 `inert` 制御、`keydown` における `e.keyCode === 229` ガード（Android/旧WebKit 向け）の追加。
