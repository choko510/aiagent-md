# R0-B: Web / Mobile Renderer Feasibility & PoC（Provisional Renderer ADR）

- **担当**: R0-B（Web / Mobile Renderer Feasibility & PoC）
- **基準日時**: `2026-12-07`
- **作業ブランチ**: `feat/rust-mobile-r0-b-renderer-poc`（base: `44f3d7b3a1ef368385d1de4ae8fd12d818ef1bf6`）
- **PoC ワークスペース**: `ui-experiments/rust-mobile-r0-poc/`
- **実測証拠**: `docs/08-interfaces/rust-mobile-progress/evidence/r0/`
  - `r0_b_poc_metrics.json`（機械可読計測サマリ）
  - `poc_unit_tests.log` / `poc_wasm_build.log` / `poc_android_ndk_build.log` / `poc_clippy.log`

---

## 1. 証拠ステータス凡例（誠実性ルール）

| ステータス | 定義 |
|---|---|
| `SOURCE_READ` | ローカル Cargo レジストリ実ソース（`egui 0.38.0` / `eframe 0.38.0` / `egui-winit 0.38.0` / `winit 0.30.13` / `accesskit_winit 0.34.2`）を直接精読して確認済み |
| `BUILD` | 対象ターゲット向けバイナリ（`.wasm` / `.so`）を実ビルドし、ファイル形式・サイズ・エクスポートシンボルを確認済み |
| `UNIT_TEST` | ホスト環境上で V8 縦切りロジックおよび FFI ラウンドトリップを `cargo test` で検証済み |
| `NOT_RUN` | ツール／SDK はローカルに存在するが、本フェーズ（R0-B）ではエミュレータ UI 実行等までは未実施 |
| `PARKED_EXTERNAL` | Linux x86_64 サンドボックスのため macOS / Xcode 不在、および物理 Android/iOS 実機未接続により実行不可 |

---

## 2. ツールチェーン実確認結果（2026-12-07 実測）

| 項目 | 実測値 | 状態 |
|---|---|---|
| Rust / Cargo | `rustc 1.100.1 (20ddd0171 2026-11-25)` / `cargo 1.100.1 (3acc79c0c 2026-11-05)` | `BUILD` 確認済 |
| `wasm32-unknown-unknown` | `rustup target add wasm32-unknown-unknown` により導入成功 | `BUILD` 確認済 |
| 導入済み全ターゲット | `aarch64-linux-android`, `armv7-linux-androideabi`, `i686-linux-android`, `wasm32-unknown-unknown`, `x86_64-linux-android`, `x86_64-unknown-linux-gnu` | 確認済 |
| `ANDROID_HOME` | `/home/spark/Android/Sdk`（`build-tools`, `cmdline-tools`, `ndk`, `platform-tools`, `platforms` 存在） | 確認済 |
| `ANDROID_NDK_HOME` | `/home/spark/Android/Sdk/ndk/30.0.16248370` | `BUILD` 確認済 |
| `cargo-ndk` | `cargo-ndk 4.1.2`（`/usr/local/cargo/bin/cargo-ndk`） | `BUILD` 確認済 |
| iOS (`aarch64-apple-ios` / Xcode) | Linux ホストのため Xcode / Apple SDK 不在 | `PARKED_EXTERNAL` |

---

## 3. 候補レンダラ比較・実ソース精読

### 3.1 候補 1: `egui / eframe 0.38.0`（Windows 第一候補、Web/Mobile 適用性再検証）

Wave 0 調査（`docs/08-interfaces/ui-implementation-progress/wave0-mobile-ime-a11y.md`）は `0.37.0` 時点の精読だったため、`client-ui-rs/Cargo.lock` の現行 **`egui 0.38.0` / `eframe 0.38.0` / `egui-winit 0.38.0` / `winit 0.30.13` / `accesskit_winit 0.34.2`** を直接再精読（`SOURCE_READ`）した。

| 検証項目 | 対象 | `0.38.0` 実ソース根拠 (`SOURCE_READ`) | 結論 |
|---|---|---|---|
| **Web AccessKit** | Web (WASM) | `eframe-0.38.0/src/web/app_runner.rs:451`: `accesskit_update: _, // not currently implemented`。`Cargo.toml:100-103` の `web_screen_reader` も `SpeechSynthesis` 簡易発話のみ。 | **0.38.0 でも未実装**（標準スクリーンリーダー・ARIA 走査不可） |
| **Web 日本語 IME** | Web (WASM) | `eframe-0.38.0/src/web/text_agent.rs:1-45`: 1x1px 透明隠し `<input type="text">` (`TextAgent`) をキャンバス左上に配置して入力を橋渡しする方式のまま。 | 長押し選択・OS コンテキストメニュー・モバイル IME 追従に構造的制約 |
| **iOS 日本語 IME** | iOS Native | `winit-0.30.13/src/platform_impl/ios/view.rs:335-341`: `UIKeyInput` のみ実装し **`UITextInput`（`markedText` 未確定文字列）未実装**。`window.rs:366-388`: `set_ime_cursor_area` / `set_ime_purpose` は警告ログを出して無視。 | 日本語インライン変換・候補窓追従がネイティブ水準未達 |
| **Android 日本語 IME** | Android Native | `winit-0.30.13/src/platform_impl/android/mod.rs:916-926`: `set_ime_cursor_area` / `set_ime_purpose` は空実装 `{}`。`android/mod.rs` 全体に `WindowEvent::Ime` が存在しない。 | Gboard 等の変換中 Preedit を `egui` へ渡す標準経路が欠落 |
| **OS クリップボード** | iOS / Android | `egui-winit-0.38.0/src/clipboard.rs:8-12, 40-44, 90-93`: `arboard` が `#[cfg(all(not(any(target_os = "android", target_os = "ios")), feature = "arboard"))]` で除外され、アプリ内メモリ文字列のみにフォールバック。 | OS システムクリップボード（`UIPasteboard` / `ClipboardManager`）未接続 |
| **Safe Area / Keyboard Inset** | Android | `egui-winit-0.38.0/src/safe_area.rs:1-45`: `#[cfg(target_os = "ios")]` のみ実装。Android の Safe Area・IME キーボード高さインセットは未実装。 | 画面回転・ソフトキーボード追従を自前ブリッジ実装する必要あり |
| **Android AccessKit** | Android | `egui-winit-0.38.0/Cargo.toml:55, 94-96` は `accesskit_winit` の `accesskit_android`（`accesskit_winit-0.34.2/Cargo.toml:94-97` で `optional = true`）をデフォルト有効化していない。 | デフォルトで TalkBack ツリーが空になる |
| **Windows Native (`glow`)** | Windows | Wave 4 実測済み（`client-app-desktop.exe` `8.85 MB`、Idle USS `57.63 MiB`、Cold Start `297.45 ms`、10k scroll p95 `17.08 ms`、`arboard` + `accesskit_windows 0.35.2` + `winit` Windows IME 完備）。 | **Windows 第一候補として継続採用が妥当** |

### 3.2 候補 2: Rust DOM レンダラ比較（Web WASM ＆ Mobile OS WebView 向け）

React への回帰を禁止した上で、Rust-first に DOM を直接構築・更新できる 3 候補を比較した。

| 評価軸 | `wasm-bindgen` + `web-sys`（純 Rust DOM / 最小リアクティブ層） | `Leptos` (`0.8.x`) | `Dioxus` (`0.7.x`) |
|---|---|---|---|
| **アーキテクチャ** | Rust 状態機械（`client-ui-model`/`client-theme`）が直接 DOM とイベントを制御 | 細粒度 Signal リアクティブ（仮想 DOM なし） | 仮想 DOM (`RSX`) + マルチプラットフォーム（Web / Wry WebView / 実験的 Native Blitz） |
| **依存の軽さ・監査性** | **最軽量**（PoC 全体で `Cargo.lock` 27 クレートのみ）。サプライチェーン監査が極めて容易 | 中〜重（`leptos`, `reactive_graph`, `tachys`, proc-macro 群） | 重（`dioxus`, `dioxus-web`, `dioxus-mobile`, `wry`, 独自 CLI `dx`） |
| **ビルド再現性・Rust 1.100.1 / Edition 2024 互換** | **極めて高い**（標準 `cargo build --target wasm32-unknown-unknown` のみ、実測 `21.13s` クリーンビルド） | 中（`trunk` または `cargo-leptos` 併用、初回ビルド数分級） | 中（`dx` CLI・独自アセットパイプライン依存が強く、CI の標準 Cargo 統制と乖離しやすい） |
| **WASM バイナリサイズ** | **最小**（PoC 実測: `client-ui-model` + `client-theme` + V8 縦切り込みで **`897,303 B` raw / `240,998 B` gzip**、`wasm-opt` 適用前） | 小〜中（Hello/Counter 級で ~165 KB raw / ~43 KB gzip、実アプリでは依存増で拡大） | 中（最小構成 ~70 KB 級〜実アプリで拡大。モバイル WebView 版は Rust ネイティブ IPC 方式のため WASM 不要だが Wry/Tao 依存が入る） |
| **日本語 IME（Preedit/Commit/変換候補窓）** | **OS/WebView 標準 `<textarea>` 完全対応**（`compositionstart/update/end` + `keyCode=229` + Safari 確定直後 Enter ガードを Rust 側で一元管理） | 同左（標準 DOM `<textarea>`） | Web/WebView 版は標準 DOM。ただし実験的 Dioxus Native (Blitz/WGPU) は `winit` 系と同根のモバイル IME/a11y 課題が残る |
| **テキスト選択・コピペ・ARIA a11y** | **完全対応**（ネイティブ選択ハンドル、`UIPasteboard`/`ClipboardManager`、VoiceOver/TalkBack/NVDA 標準 ARIA ランドマーク） | 同左 | Web/WebView 版は同左 |
| **Android/iOS ローカルバンドル WebView 統合** | **最もクリーン**（Android `WebViewAssetLoader` / iOS `WKURLSchemeHandler` からローカル同梱 `.wasm` + 最小 HTML をロードし、ネイティブ機能のみ薄い Kotlin/Swift + Rust `cdylib` JNI/FFI で橋渡し） | 同様にローカルバンドル可能だが、CSR 専用構成でもフレームワーク抽象が厚め | `dioxus-mobile` 独自ラッパーに乗るため、既存 `client-transport` や厳格な OS セキュアストレージ・認証ブリッジ設計の自由度が下がる |

---

## 4. V8 Vertical Slice PoC 実ビルド・検証結果 (`ui-experiments/rust-mobile-r0-poc/`)

### 4.1 実装した構成と共有クレート検証

既存 `client-ui-rs/` を一切変更せず、ワークスペース外から **`client-ui-model`** と **`client-theme`** を直接パス依存して以下 3 クレートを構築した：

1. `crates/poc-core`:
   - `client-ui-model::SurfaceUpdateQueue`（`MAX_AGGREGATE_UPDATES_PER_SEC = 50` 結合キュー）を直接統合。
   - `client-theme::builtin_dark()` / `builtin_light()` の `ThemeSnapshot` から CSS 変数へ変換。
   - V8 縦切り全 8 要件を純 Rust 状態機械として実装：
     1. Home アイコン 200ms hover / モバイル tap 履歴フライアウト ＋ 絞り込み検索 ＋ `Escape` 閉鎖
     2. Home 空状態からの初回送信による独立チャット生成
     3. Space / Channel 切替
     4. 日本語 IME Preedit / Commit / Android `keyCode=229` / Safari `compositionend` 直後 50ms 誤送信抑止 / `Shift+Enter` 複数行ガード
     5. XSS エスケープ付き純 Rust Markdown → 選択可能 DOM HTML 変換
     6. 右パネル開閉 ＋ 4 タブ（`threads` / `notes` / `artifacts` / `runs`）＋ ARIA `tablist`/`tab`/`aria-selected`
     7. 10,000 件可変長メッセージ仮想スクロール（`O(log N)` prefix-sum 二分探索、同時描画上限 <= 25 件、`prepend` 時アンカーズレ `0.0 px`）
     8. 50 updates/s バウンデッド・コアレッシングキュー（60 フレーム投入 → `surfaceId` 単位結合で保留 `<= 2` 件・正常 drain）
2. `crates/poc-web-dom` (`wasm32-unknown-unknown`):
   - `wasm-bindgen 0.2.130` + `web-sys 0.3.107` のみで DOM 生成・ARIA 属性・IME イベント・10k 仮想スクロール・テーマ切替を実装（React ゼロ）。
   - ローカル同梱シェル `index.html`（`100dvh`, `viewport-fit=cover`, `interactive-widget=resizes-content`, `env(safe-area-inset-*)`）を添付。
3. `crates/poc-android-jni` (`aarch64-linux-android` / `x86_64-linux-android`):
   - `cdylib` としてビルドし、標準 JNI シンボル `Java_com_aiagent_r0poc_RustCoreBridge_nativeReady` および C-FFI（`r0_poc_status_json`, `r0_poc_seed_10k_and_query`, `r0_poc_should_submit_on_enter`, `r0_poc_render_markdown_html`, `r0_poc_free_string`）をエクスポート。

### 4.2 実測値サマリ（`evidence/r0/r0_b_poc_metrics.json`）

| 検証コマンド / 成果物 | ステータス | クリーンビルド / 実行時間 | 出力サイズ (raw) | 出力サイズ (gzip) | 備考 |
|---|---|---|---|---|---|
| `cargo test -p poc-core -p poc-android-jni` | `UNIT_TEST` **PASS** | `7,594 ms` (`7.50s` compile) | — | — | **7 passed, 0 failed**（`poc-core` 6 + `poc-android-jni` 1） |
| `cargo clippy --workspace --all-targets -- -D warnings` | **PASS** | `16.98s` | — | — | 0 warnings |
| `cargo build -p poc-web-dom --target wasm32-unknown-unknown --release` | `BUILD` **PASS** | `21,134 ms` (`21.10s`) | **`897,303 B`** (`876.3 KiB`) | **`240,998 B`** (`235.3 KiB`) | WebAssembly MVP バイナリ（`wasm-opt` 適用前。Wave 4 React バンドル `259.7 KiB` gzip より小） |
| `cargo ndk -t arm64-v8a -t x86_64 -o target/jniLibs build -p poc-android-jni --release` | `BUILD` **PASS** | `12,240 ms` (`arm64`: `7.26s`, `x86_64`: `4.86s`) | `arm64-v8a`: **`480,288 B`** (`469.0 KiB`)<br>`x86_64`: **`519,392 B`** (`507.2 KiB`) | `arm64-v8a`: **`244,924 B`** (`239.2 KiB`)<br>`x86_64`: **`252,234 B`** (`246.3 KiB`) | ELF 64-bit ARM aarch64 / x86-64 stripped shared object、`nm -D` で JNI/FFI 全6シンボル確認済み |

> **重要確認**: 既存 `client-ui-rs` の **`client-ui-model` と `client-theme` はコード修正ゼロのまま `x86_64-unknown-linux-gnu` / `wasm32-unknown-unknown` / `aarch64-linux-android` / `x86_64-linux-android` の全 4 ターゲットでコンパイル成功**した。

---

## 5. Provisional Renderer ADR（4 ターゲット推奨アーキテクチャ）

### 5.1 決定事項（Provisional ADR-R0-B）

**「Rust-first 共有コア（`client-ui-model` / `client-theme` / `client-ui-core` / `client-transport`）を唯一の真実の源（SSOT）とし、レンダラ層のみターゲット OS の IME・a11y・入力品質要件に最適化した 2 系統（Native GPU + Rust-authored DOM）を採用する。」**

| ターゲット | 推奨レンダラ構成 | 状態・ロジック主体 | 採用理由 |
|---|---|---|---|
| **Windows (Desktop)** | **`egui / eframe 0.38.0 + glow` (Native GPU)** | 共有 Rust クレート（ネイティブ実行） | Wave 4 で Idle USS `57.6 MiB`・Cold Start `297 ms`・10k scroll `17.1 ms` を実証済み。`arboard`・`accesskit_windows`・Windows IME が完備され、既存 `client-ui-rs` 資産をそのまま製品化できる。 |
| **Web (Desktop / Mobile Browser)** | **Rust → WASM 純 Rust DOM レンダラ**（`wasm-bindgen` + `web-sys` ベース、必要に応じ薄い Rust 細粒度更新層を自前/厳選追加） | 共有 Rust クレート（WASM 実行） | React 完全廃止。`egui` Web の AccessKit 未実装・隠し `TextAgent` 問題を回避しつつ、標準 `<textarea>` IME・ネイティブ選択・WAI-ARIA・`241 KiB` gzip の軽量配信を実現。 |
| **Android (App)** | **共有 Rust core（`cdylib` JNI）＋ ローカルバンドル Rust-authored DOM / OS `WebView`（`WebViewAssetLoader`）＋ 薄い Kotlin OS ブリッジ** | **100% Rust**（UI 状態・検証・テーマ・仮想スクロールは Rust WASM/Native、Kotlin は OS API 橋渡しのみ） | Gboard 日本語フリック/インライン変換・システムクリップボード・TalkBack・`WindowInsetsCompat`・予測戻るジェスチャを初日から製品品質で担保。`cargo-ndk` による `arm64-v8a`/`x86_64` ビルドを実証済み（`~480 KiB` `.so`）。 |
| **iOS (App)** | **共有 Rust core（C-FFI / XCFramework）＋ ローカルバンドル Rust-authored DOM / `WKWebView`（`WKURLSchemeHandler`）＋ 薄い Swift OS ブリッジ** | **100% Rust**（同上。Swift は Keychain / 生体認証 / Push / Safe Area 橋渡しのみ） | `winit` の `UITextInput` 未実装による日本語ライブ変換欠落・クリップボード未接続を回避し、UIKit 標準 IME・VoiceOver・長押し選択ルーペを確実化。（実ビルド・Simulator 検証は macOS Runner / 実機環境で `PARKED_EXTERNAL` 解除後に実施） |

### 5.2 「React WebView ラップ」との決定的な違い（原則の明文化）

1. **React への回帰は行わない**: Android / iOS アプリは「既存の React Web サイト（`web/`）をリモート URL で WebView ラップする」構成ではない。
2. **Rust-first ローカルバンドル設計**: アプリケーションの状態機械・メッセージ仮想化・IR 検証（`client-ui-model`）・テーマ検証（`client-theme`）・安全 Markdown レンダリング・通信プロトコル（`client-transport`）はすべて Rust で実装し、アプリ内にローカル同梱した Rust-authored DOM/WASM バンドルおよびネイティブ `cdylib`/静的ライブラリから描画・駆動する。外部 CDN や React ランタイムに依存しない。
3. **薄い Kotlin / Swift OS ブリッジの責務限定**: Kotlin / Swift は「OS がネイティブ API でしか提供しない機能」（Android Keystore / iOS Keychain、生体認証、Push 通知、ファイルピッカー、OS 戻るジェスチャ、WebView ローカルアセット配信）のみに厳格限定し、ビジネスロジックや画面状態を持たない。

### 5.3 トレードオフの誠実な記録（Native GPU vs Rust-authored DOM / OS WebView）

| 比較項目 | Native GPU (`egui/eframe` on Mobile) | Rust-authored DOM / OS WebView（推奨） |
|---|---|---|
| **アイドルメモリ（RAM）** | 優位（目安 50–80 MiB 帯。WebView エンジン不要） | **劣後**（OS 共有 WebView プロセスを含め +40〜90 MiB 程度のベースライン増分が発生する） |
| **起動時間** | 優位（GL コンテキスト初期化のみ） | 同等〜微増（ローカル同梱 WASM のストリーミングコンパイル＋OS WebView 初期化が必要。実機計測で予算管理必須） |
| **日本語 IME（Preedit / 候補窓 / フリック / 予測変換）** | **重大ギャップ**（`winit 0.30.13` で iOS `UITextInput` / Android `InputConnection` 未実装） | **製品品質**（OS 標準 IME エンジンを無欠損で利用可能） |
| **テキスト選択・コピペ・右クリック/長押しメニュー** | **重大ギャップ**（`egui-winit 0.38.0` でモバイル OS クリップボード未接続、選択ルーペ自前実装必要） | **製品品質**（OS 標準選択ハンドル・システムクリップボード標準動作） |
| **アクセシビリティ（VoiceOver / TalkBack / Web SR）** | **重大ギャップ**（Web AccessKit 未実装、Android AccessKit デフォルト無効） | **製品品質**（DOM + WAI-ARIA が直接 OS スクリーンリーダーへ露出） |
| **60fps 仮想スクロール・50 updates/s** | 優位（即値 GPU 描画） | **十分達成可能**（DOM ノード数を `<= 25` 件に制限する Rust 側仮想化 + コアレッシングで Wave 4 Web 実測 p95 `16.7 ms` 実績あり） |

### 5.4 将来の再評価トリガ（Android/iOS Native GPU への移行条件）

以下の 4 条件がすべてアップストリーム（`winit` / `egui` / `accesskit` 等）で安定版リリースされ、実機検証を通過した場合のみ、モバイルの Native GPU レンダラ移行を再評価する：
1. `winit` で iOS `UITextInput`（`markedText` / 候補窓座標）および Android `InputConnection` 経由の `WindowEvent::Ime` が正式実装されること。
2. `egui-winit` で iOS `UIPasteboard` / Android `ClipboardManager` 連携および Android Safe Area / IME キーボード高さインセットが標準実装されること。
3. `accesskit_android` / `accesskit_ios` が実機 TalkBack / VoiceOver で全主要ウィジェットのフォーカス走査を通過すること。
4. タッチ長押し選択ハンドル・システムコピー/ペーストメニューがチャットメッセージ Markdown 表示で実用レベルに達すること。

---

## 6. 次フェーズ（R1）への申し送り

1. `client-ui-rs/crates/` に `client-ui-core`（本 PoC の `poc-core` をベースとした V8 状態機械・IME ガード・可変長仮想スクロール・安全 Markdown）を正式昇格させる。
2. Web 向け `client-render-dom`（`wasm-bindgen` + `web-sys`、`wasm-opt -Oz` 適用で ~150 KiB gzip 目標）と、Android/iOS 向けローカルバンドル WebView シェル + 薄い Kotlin/Swift ブリッジの最小 E2E 疎通を構築する。
3. Android エミュレータ（および外部 macOS 環境での iOS Simulator）にて、WebView + WASM 起動時間・メモリ・Gboard/フリック日本語 IME・TalkBack/VoiceOver の実機ベンチマークを取得する。
