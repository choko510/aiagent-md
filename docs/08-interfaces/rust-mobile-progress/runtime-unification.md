# R7 Runtime & Mobile UI Unification Audit (`runtime-unification.md`)

- **対象フェーズ**: R7 (D-01 / D-02 / D-03)
- **基準コミット**: `575ad70e3c51b65affc9e74eee2453ef078202f7` → R7 統合 HEAD
- **目的**: Windows・Web・Android・iOS 間の通信実行・状態管理・DOM パッチ・Bridge セキュリティ契約の重複と差分を棚卸しし、安全に統一可能な境界と意図的なプラットフォームアダプタ境界を明文化する。

## 1. 4ターゲット実行層・通信層マトリクス

| レイヤー | Windows (`client-app-desktop`) | Web (`client-app-web`) | Android (`client-app-android`) | iOS (`client-app-ios`) | 統一状況 |
| --- | --- | --- | --- | --- | --- |
| 状態・Reducer・Effect | `client-core` | `client-core` | `client-core` | `client-core` | **完全統一** |
| DTO・SSE Parser・Observe Decoder | `client-transport` | `client-transport` | `client-transport` | `client-transport` | **完全統一** |
| テーマ・WCAG・Safe-Start・UI IR | `client-theme` / `client-ui-model` / `client-view-model` | 同左 | 同左 | 同左 | **完全統一** |
| Effect 網羅性 | `client-runtime::RuntimeExecutor`（全 15 `Effect` 網羅） | `browser_executor.rs`（R7 で `_ => {}` 撤去・全 15 `Effect` 網羅） | `worker.rs`（`ProductClient` + `client-core` 接続） | `AppleUrlSessionTransportQueue`（全コマンド・SSE・410・Upload・Approval 網羅） | **R7 で黙殺 0 件達成** |
| HTTP / TLS / SSE 実トランスポート | `client-transport::ProductClient` (`reqwest` + rustls) | ブラウザ `fetch` + `ReadableStream`（same-origin Cookie + CSRF + 自動再接続） | `client-transport::ProductClient` (`reqwest` + rustls, JNI バックグラウンドスレッド) | Swift `URLSession` Transport Adapter + C-FFI キュー（OS ATS/TLS 信頼ストア準拠、`adr-ios-transport.md` 案 2） | **意図的 OS Adapter 分離** |
| 認証情報保管 | OS Credential Store Adapter | Browser HttpOnly Cookie + `X-CSRF-Token` | Android Keystore AES-256-GCM（origin ハッシュ紐付け・WebView 非露出） | iOS Keychain `WhenUnlockedThisDeviceOnly`（origin 紐付け・WebView 非露出） | **意図的 OS Adapter 分離** |
| 差分 DOM パッチ / 描画 | egui ネイティブ GPU 描画 | `dom_patch.rs`（初回骨格 1 回 + 領域差分更新・`#v8-composer` 非破壊） | `render.rs` `MobileDomPatch`（R7 で `innerHTML` 全再生成を廃止・`#v8-composer` 非破壊） | `client-mobile-shell` + `WKURLSchemeHandler` ローカル配信 | **Web / Android 差分パッチ構造整合** |

## 2. R7 で発見・是正した実契約不整合

1. **実 Backend 3-step Attachment Upload DTO 不整合（D-04 ハーネスで検出・修正）**:
   - `backend/packages/multimodal/src/aiagent_multimodal/service.py` の `put_chunk` は `{"uploadId", "receivedBytes", "chunkCount", "state"}` を返し `index` を含まない。
   - `client-transport/src/dto.rs` の `AttachmentChunkAckDto::index` が必須フィールドとなっていたため、実 PostgreSQL Backend に対するネイティブ 3-step アップロードがパースエラーとなっていた。
   - `#[serde(default)]` と `chunk_count` / `state` フィールドを追加し、Desktop・Android・Native Harness すべてで実 Backend 3-step アップロードを疎通させた。
2. **Web SSE ストリームのアイドル EOF 後の再接続欠落（D-04 統合検証で検出・修正）**:
   - `client-app-web/src/browser_executor.rs` の `spawn_sse_stream` がサーバー側アイドル終了（EOF）時に 1 回リコンサイルして終了していたため、Runtime Worker 完了が遅延するとアシスタント応答の反映が途切れる競合が存在した。
   - 認証状態・`session_epoch`・`generation` でガードされた有界再接続ループ（500ms バックオフ、401/403・ログアウト・チャンネル切替時即時停止）へ修正し、全 10 UI E2E フローの決定的 PASS を確認した。
3. **Android WebView Bridge 三者契約の不一致（R7-B で解消）**:
   - `spaces_v8_mobile.html`・`MainActivity.kt` (`ALLOWED_WEB_ACTIONS`)・`client-app-android/src/bridge_contract.rs` (`BRIDGE_ACTION_CONTRACTS`) の 14 Action を単一契約へ統一し、機械的整合テストで回帰を防止した。
4. **iOS `apple_sdk_tls_transport_required` スタブの廃止（R7-A で解消）**:
   - `#[cfg(target_os = "ios")]` 専用スタブを撤去し、Swift `URLSession` Transport Adapter と Rust C-FFI キューの 2 層へ統一した。

## 3. 意図的に残したプラットフォーム境界と今後の整理方針

- `client-runtime` は同期 `reqwest` ベースのネイティブ実行エンジンであり、ブラウザ非同期 `fetch` (`wasm32`) および Apple `URLSession` (`target_os = "ios"`) とは実行モデルが異なるため、R7 では無理な単一抽象化による回帰を避け、**`client-core` + `client-transport` DTO/SSE/Observe パーサを単一の業務ロジック源泉とし、各ターゲットの薄い Transport Adapter を接続する方針**を維持した。
- 今後の R8 以降で `client-mobile-shell` 側へ `MobileDomPatch` を昇格させ、iOS `WKWebView` 側も Android と同一の差分パッチプロトコルへ段階統合することを推奨する。
