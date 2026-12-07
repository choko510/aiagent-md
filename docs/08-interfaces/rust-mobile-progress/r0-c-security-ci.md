# R0-C Security / Platform Integration / CI 計画

- **作成日**: 2026-12-07
- **担当**: R0-C (Security / Platform Integration / CI Planning & PR #162 Migration Conflict Analysis)
- **ベースライン**: PR #166 (`44f3d7b3a1ef368385d1de4ae8fd12d818ef1bf6`) / `client-ui-rs` ワークスペース (5 クレート)

---

## 1. 輸送層セキュリティ設計 (Native vs Web)

### 1.1 現状ギャップ (`client-transport` R0 時点)
現行の `client-ui-rs/crates/client-transport` (`src/http.rs`, `src/auth.rs`) は pure-Rust `std::net::TcpStream` による `http://` 専用・Read-Only GET クライアントであり、`OriginConfig::parse()` で `https://` を明示拒否している。プロダクト化（R1 以降）では、Native と Web で明確に分離された輸送層実装へ移行する。

### 1.2 Native 輸送層 (Windows / Android / iOS)
- **HTTP / SSE スタック**:
  - `reqwest`（`default-features = false`, `rustls-tls-native-roots` または `rustls-platform-verifier`, `http2`, `stream`, `json`, `charset`）を採用し、`tokio` ランタイム上で非同期実行する。
  - **OpenSSL (`native-tls` / `openssl-sys`) は全面禁止** とし、Windows / Android / iOS のクロスビルド整合性と CVE 露出面を最小化する。
- **TLS 証明書・Hostname 検証 (Fail-Closed)**:
  - TLS 1.2 以上（TLS 1.3 優先）、OS 信頼ルートストアによる証明書チェーン検証、SNI、および Hostname 一致検証を常時強制する。
  - `danger_accept_invalid_certs(true)` / `danger_accept_invalid_hostnames(true)` は本番コードパスで **禁止**。
  - テスト用 CA や自己署名証明書の許可は、既存 `device-client`（`.github/workflows/ai06-device-windows.yml`）の実績に倣い、Cargo feature (`test-ca` / `allow-loopback-http`) に閉じ込め、**Release ビルド (`#[cfg(all(not(debug_assertions), feature = "..."))] compile_error!(...)`) でコンパイルエラーとする**。
- **Loopback HTTP 限定ルール**:
  - 非暗号化 `http://` は `allow-loopback-http` feature が有効なデバッグ/テストビルドかつ接続先が厳密なループバック（`127.0.0.1`, `[::1]`, `localhost`）の場合のみ許可する。
  - それ以外のすべてのホスト（プライベート IP `192.168.*` / `10.*` を含む）に対する `http://` は `OriginConfig::parse()` 段階で fail-closed 拒否する。
- **プロトコル防御**:
  - リダイレクトはデフォルト無効または同一オリジン限定とし、クロスオリジンへの `Authorization` / `Cookie` / `X-CSRF-Token` 漏洩を防止する。
  - 既存の `validate_endpoint_path()`, CRLF/NUL 制御文字拒否、`max_response_bytes` 上限、SSE `Last-Event-ID` 検証、`revocationEpoch` 進行時の即時切断を引き継ぐ。

### 1.3 Web 輸送層 (Rust WASM / Browser)
- **HTTP / Fetch**:
  - ブラウザ標準 `fetch` API（`reqwest` WASM ターゲットまたは `web-sys`）を使用し、TLS・証明書検証・HTTP/2-3 はブラウザのセキュリティスタックに委譲する。
  - `credentials: "same-origin"` を既定とし、認証セッションはサーバ発行の `HttpOnly; Secure; SameSite=Lax`（または `Strict`）Cookie を利用する。
- **CSRF 防御**:
  - 状態変更リクエスト（`POST` / `PATCH` / `PUT` / `DELETE`）には `/v1/auth/session` から取得した CSRF トークンを `X-CSRF-Token` ヘッダで必須付与し、トークンはメモリ上のみに保持する（`localStorage` / `sessionStorage` / URL クエリへの保存禁止）。
- **SSE / WSS**:
  - 同一オリジン `fetch` ストリームまたは `EventSource`（Cookie 認証）で `/v1/ui/channels/{id}/stream`・`/v1/tasks/{id}/events` を購読する。
  - WebSocket 利用時（将来の `Browser Live Observation` 有効化時等）は `wss://` 必須とし、混合コンテンツ (`ws://`) を禁止する。既定では `observe_enabled=false`（`BLO-OFF-T01`–`03`）を維持する。

---

## 2. OS 安全ストレージ・セッション管理・秘密非漏洩規則

### 2.1 プラットフォーム別安全ストレージ抽象 (`SecretStore`)
`client-transport`（または独立 `client-platform-secrets` クレート）に共通トレイト `SecretStore`（`get`, `set`, `delete`, `purge_all`）を定義し、OS ごとに以下のバックエンドへ接続する。平文ファイル・平文設定 JSON・`SharedPreferences`・`UserDefaults`・`localStorage` への秘密保存は全面禁止とする。

| ターゲット | 安全ストレージ実装 | 保護属性 / 制約 |
|---|---|---|
| **Windows** | Windows Credential Manager (`CredWriteW` / `CredReadW` / `CredDeleteW`, `CRED_PERSIST_LOCAL_MACHINE` ではなく現行ログオンユーザー範囲 `CRED_PERSIST_ENTERPRISE` / `CRED_PERSIST_LOCAL_MACHINE` のうちユーザー分離可能な DPAPI `CryptProtectData` 併用) | 既存 `device-client` の DPAPI パターンに準拠。他ユーザーから復号不可。平文フォールバック禁止。 |
| **Android** | Android Keystore (Hardware-backed TEE / StrongBox 優先) + AES-256-GCM 暗号化ストレージ (`EncryptedSharedPreferences` 相当または Keystore 鍵による DataStore 暗号化) | `android:allowBackup="false"` および `dataExtractionRules` で Google Drive / ADB バックアップから完全除外。 |
| **iOS** | iOS Keychain Services (`SecItemAdd` / `SecItemCopyMatching` / `SecItemDelete`) | `kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly`（高機密トークンは `WhenUnlockedThisDeviceOnly`）、`kSecAttrSynchronizable = false`（iCloud 同期禁止）。 |
| **Web (WASM)** | 永続クライアント保存なし（ブラウザ `HttpOnly` Cookie + メモリ内一時 CSRF トークン） | `localStorage` / `sessionStorage` / IndexedDB へのトークン書込禁止。 |

### 2.2 Session Revoke / Logout / Account Switch Purge
以下のいずれかを検知した場合、クライアントは同期的に **完全パージシーケンス** を実行する（`V8-T12`, `CUI-T10`, `CUI-T19` 準拠）：
- ユーザー明示のログアウト / アカウント・テナント・ワークスペース切替
- API からの `401 Unauthorized` / `403 SCOPE_REVOKED`
- `/v1/auth/session` または SSE からの `revocationEpoch` 増加検知

**パージ手順（順序固定）**:
1. 実行中の全 HTTP / SSE / WSS 接続を `CancellationToken` で即時中断。
2. OS 安全ストレージから該当セッション資格情報を削除（`SecretStore::delete` / `purge_all`）。
3. メモリ上の全 `SecretString` をドロップ・ゼロ化（既存 `auth.rs` の `std::ptr::write_volatile` ゼロ化、または `zeroize::Zeroizing` 統一）。
4. 個人チャット・Space・Channel・Thread・Message・Draft・添付プレビュー・IR スナップショット・Studio プレビュー・Object URL 等のインメモリ／ディスクキャッシュを全消去し、認証ゲート画面へ強制遷移する。

### 2.3 秘密非漏洩・権限境界規則
- **Redaction 強制**: 全ての資格情報型は `SecretString` 経由で扱い、`Debug` / `Display` は必ず `<REDACTED>` を出力する。エラー文字列・ログ・クラッシュレポート・エクスポート JSON には `redact_secret_text()` を通す。
- **サーバ正本権限 (CUI-T05 / CUI-T06)**: Approval 承認/却下・Run Stop・Device Revoke は常に Protected Shell 上でサーバ API へ直接発行し、UI 側で擬似成功表示や権限バイパスを行わない。

---

## 3. CI ワークフロー設計と課金回避策

### 3.1 既存 CI ワークフロー棚卸し
| ワークフロー | 現在の Runner | 既存の強み・課題 |
|---|---|---|
| `.github/workflows/ui-spaces-v8.yml` | `ubuntu-24.04`, `windows-latest` | Web UI (tsc/vite/IR parity) と `client-ui-rs` (test/clippy/release/`package-windows.ps1`) を実行。**課題**: Cargo キャッシュ / `sccache` 未設定のため各約 7 分を要している。 |
| `.github/workflows/backend.yml` | `ubuntu-24.04` | `.github/ci/scope.py` による変更スコープ最適化、`postgres:16`、Playwright Chromium、`uv` 固定。R キャンペーンでも backend 変更がなければ発火しない構造を維持。 |
| `.github/workflows/ai06-device-windows.yml` | `windows-2022`, `ubuntu-24.04` | `mozilla-actions/sccache-action` + `actions/cache@v4`、Release ビルドの `test-ca` 拒否 compile guard 検証を実装済み。`client-ui-rs` CI の設計テンプレートとして流用する。 |

### 3.2 標準公開 Runner 構成とコスト最適化 (GitHub-hosted 標準 Runner のみ)

| ジョブ | Runner (コスト倍率) | トリガ条件（課金回避策） | 検証内容 |
|---|---|---|---|
| **1. Linux Core & Security Audit** | `ubuntu-24.04` (1x) | 全 PR (`client-ui-rs/**`, `contracts/ui/**`) + `push: [main]` | `cargo fmt --check`, `cargo clippy --locked -- -D warnings`, `cargo test --workspace`, Release compile guard (`allow-loopback-http` / `test-ca` 拒否検証), `cargo-deny` 監査 |
| **2. Rust WASM Build & CUI-T18 Audit** | `ubuntu-24.04` (1x) | 全 PR (`client-ui-rs/**`, `web/**`) + `push: [main]` | `rustup target add wasm32-unknown-unknown`, `client-app-web` ビルド、許可リスト照合による CUI-T18 監査（未署名/ゲスト WASM 0 件検証）、Playwright Chromium smoke |
| **3. Android Debug Build** | `ubuntu-24.04` (1x) | 全 PR (`client-ui-rs/**`, `android/**`) | `cargo-ndk` (`arm64-v8a` / `x86_64`) + Gradle `assembleDebug`、APK 内ゲスト WASM 不在・`allowBackup=false` マニフェスト静的検査 |
| **4. Android Emulator Smoke** | `ubuntu-24.04` (1x, KVM 利用) | `push: [main]`, `workflow_dispatch`, PR ラベル `ci:android-emu` 限定 | `reactivecircus/android-emulator-runner` (API 34/35 `x86_64`) 上で APK インストール・起動・Auth Gate 到達・クラッシュ 0 検証 |
| **5. Windows Release & Packaging** | `windows-2022` (2x) | `client-ui-rs/**` 変更 PR + `push: [main]` | `sccache` + `actions/cache@v4` でキャッシュ高速化。`cargo test` / `clippy` / `cargo build --release` / `package-windows.ps1` / Release compile guard |
| **6. macOS iOS Simulator** | `macos-15` (10x — **高単価**) | **PR 常時実行禁止**。`workflow_dispatch` / 夜間スケジュール / 統合ブランチ / PR ラベル `ci:ios` 限定 | `aarch64-apple-ios-sim` ビルド、`xcodebuild` Simulator ビルド、`xcrun simctl` 起動・Auth Gate smoke、IPA/App 内ゲスト WASM 不在検証 |

**共通課金回避策**:
- `concurrency: { group: ..., cancel-in-progress: true }` を全ワークフローで必須化。
- `paths` フィルタでドキュメント変更のみの PR では Windows / Android / macOS ビルドを完全スキップ。
- 全 Rust ジョブに `RUSTC_WRAPPER=sccache` (`SCCACHE_GHA_ENABLED=true`, `CARGO_INCREMENTAL=0`) + `~/.cargo/{registry/cache,registry/index,git/db}` キャッシュを導入し、Windows/macOS 実行時間を 50% 以上短縮する。
- 全ジョブに厳格な `timeout-minutes`（Linux 20m / Windows 25m / Emulator 30m / macOS 30m）を設定。

---

## 4. CUI-T18 設計: Trusted App 静的 WASM vs Untrusted 動的 WASM Guest

Wave 4（React DOM 単独）では `web/dist` 配下の全 `.wasm` 不在を CUI-T18 の合否としていた。Rust-first Web ターゲット（Rust クライアントの `wasm32-unknown-unknown` ビルド）を導入する R キャンペーンでは、以下の **2 区分を厳格に分離** する：

| 区分 | 定義 | 許可 / 禁止 | 強制メカニズム |
|---|---|---|---|
| **Trusted First-Party App Static WASM** | 本リポジトリ CI でソースからビルドされたファーストパーティ UI クライアント（`client-app-web` の静的 `.wasm` + JS glue） | **Web ターゲットのみ許可**（Native iOS/Android/Windows には同梱禁止） | ビルド時 SHA-256 マニフェスト固定、HTTP 配信時の厳格 CSP (`script-src 'self' 'wasm-unsafe-eval'`, 外部オリジン/inline/blob/data 禁止)、SRI 検証 |
| **Untrusted Runtime-Generated / Third-Party WASM Guest** | AI Customization Studio、ユーザー拡張、MCP `ui://`、外部 URL 等から動的生成・動的ロードされるゲスト WASM モジュール（Wave 5 領域） | **全ターゲットで厳格禁止 (Fail-Closed)** | (1) `Cargo.toml`/`Cargo.lock`/`package.json` に `wasmtime`, `wasmer`, `extism`, `wasmi`, `lunatic` 等のゲスト実行ランタイム不在を CI 検証、(2) Backend `GET /v1/ui/studio/state` で `wasmEnabled: false` / `tier2DisabledReason: "WASM_DISABLED_WAVE5"` 維持、(3) `POST /v1/ui/studio/generate` で `packageKind: "wasm" \| "mcp-html" \| "tier2-wasm"` を `403 WASM_DISABLED_WAVE5` で拒否、(4) iOS `.app` / Android `.apk` / Windows `.exe` 成果物内の `.wasm` ファイル数 `= 0` |

- **ストア審査適合性**: Apple App Store Review Guidelines 2.5.2 および Google Play の動的実行コード禁止ポリシーに対し、iOS / Android ネイティブアプリは静的コンパイル済みネイティブコードのみを含み、動的 WASM / JS ダウンロード実行機構を一切持たないことを自動検査で証跡化する。

---

## 5. `client-ui-rs/Cargo.lock` ライセンス・依存リスク棚卸し方針

### 5.1 現状ベースライン実測 (R0 時点: `44f3d7b3a1ef368385d1de4ae8fd12d818ef1bf6`)
- **総パッケージ数**: **368**（ワークスペース内 5 クレート: `client-app-desktop`, `client-render-egui`, `client-theme`, `client-transport`, `client-ui-model` + 外部 **363** クレート）
- **主要依存グループ**:
  - GUI / 描画 / A11y: `egui 0.38.0`, `eframe 0.38.0`, `epaint 0.38.0`, `glow 0.17.0`, `glutin 0.32.3`, `winit 0.30.13`, `accesskit 0.25.2`, `arboard 3.7.0`
  - OS / プラットフォーム FFI（推移的依存含む）: `windows 0.62.2`, `windows-sys 0.101.0`, `jni 0.22.4`, `objc2 0.6.5`, `core-foundation 0.9.4`, `android-activity 0.6.1`, `ndk 0.9.0`, `wasm-bindgen 0.2.130`, `web-sys 0.3.107`, `js-sys 0.3.107`
  - 非同期: `tokio 1.54.1`（現時点で `reqwest`, `rustls`, `openssl`, `ring`, `aws-lc-sys` は未導入）

### 5.2 ライセンス許可・禁止基準 (`cargo-deny` 導入計画)
R1 にて `client-ui-rs/deny.toml` を導入し、CI の Linux Core ジョブで `cargo deny check advisories licenses bans sources` を必須ゲート化する。

- **許可ライセンス**: `MIT`, `Apache-2.0`, `BSD-2-Clause`, `BSD-3-Clause`, `ISC`, `Zlib`, `Unicode-3.0`, `CC0-1.0`（および `MPL-2.0` は変更ファイルのソース開示要件を確認した上で個別例外許可）。
- **禁止ライセンス**: `GPL-*`, `AGPL-*`, 静的リンクとなる `LGPL-*`, `SSPL-*`, `BUSL-*`, `UNLICENSED` / ライセンス表記欠損クレート。
- **禁止クレート (`[bans.deny]`)**:
  - `openssl-sys` / `native-tls`（TLS バックエンドは `rustls` 系に統一）
  - `wasmtime` / `wasmer` / `wasmi` / `extism`（CUI-T18 ゲスト WASM 実行ランタイム混入防止）
- **新規依存追加時のレビュー基準**:
  - `reqwest` + `rustls` 導入時は暗号バックエンド（`ring` vs `aws-lc-rs`）のライセンス（ISC/OpenSSL 由来条項・Apache-2.0）・Android NDK/iOS クロスビルド適合性・バイナリサイズ増分を事前検証する。
  - `--locked` ビルドを全 CI で強制し、依存更新時は `SBOM.json`（CycloneDX 形式、既存 `package-windows.ps1` 出力を全 4 ターゲットへ横展開）とライセンス帰属一覧 (`THIRD_PARTY_NOTICES.txt`) を同時生成する。
