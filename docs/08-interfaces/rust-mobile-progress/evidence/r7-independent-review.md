# R7 独立レビュー・是正記録 (`r7-independent-review.md`)

## Round 1 (固定 HEAD: `94fa8f7a38b7ca606ae80e198da72b1c940a17b6`)

- **判定**: `NEEDS_FIX`
- **指摘件数**: P0: 0 件 / P1: 1 件 / P2: 4 件

### 指摘および是正内容

| 重要度 | 対象 | 指摘内容 | 是正内容 |
| --- | --- | --- | --- |
| **P1** | `RustBridge.swift`, `NativeAuthView.swift` | 新規インストールまたは Origin 変更直後に `switchBackendOrigin` が非同期で `sessionHandle` を再生成するため、直後の `loginWithToken` / `verifySessionWithServer` が `sessionHandle == nil` で黙殺され、`isVerifyingSession` が `true` のまま永久に解除されない。 | `switchBackendOrigin(to:completion:)` に完了コールバックを追加し、新 `sessionHandle` 確立後にのみ `loginWithToken` / `verifySessionWithServer` を実行する直列フローへ修正。万一 `dispatchJSONAsync` が `nil` を返した場合も `isVerifyingSession = false` + エラー表示 + コールバック通知する fail-closed ガードを追加。 |
| **P2** | `NativeAuthView.swift`, `AiAgentSpacesApp.swift` | Origin 切替シート内で認証完了前に `onOriginChanged` が呼ばれシートが閉じてしまう。 | `onOriginChanged(origin)` の呼出しを `loginWithToken` / `verifySessionWithServer` 成功後に移動。 |
| **P2** | `IosTransportAdapter.swift` | 4 MiB を超える HTTP レスポンス受信時に黙殺切り詰めとなり、不完全な JSON が Rust 側へ渡る。 | 4 MiB 超過時点でタスクをマップから除去し `dataTask.cancel()` + 明示的エラー `http_response_exceeds_4mib_cap` を返却するよう fail-closed 化。 |
| **P2** | `feature-parity.md`, `r7-final-acceptance.json` | 未 push コミットに対するリモート CI ゲートを `PASS` と表記していた。 | 定義済・ローカル実測 PASS・リモート CI 実行待ち（`CONFIGURED_AND_LOCAL_VERIFIED_AWAITING_REMOTE_CI`）として正確に表記。 |
| **P2** | `backend/tests/test_ui_wave4_mobile_and_policy_e2e.py` | CI で実行する `test_cui_t18_structured_dependency_audit_regressions` 内で実 `client-ui-rs/**/Cargo.toml` に対する `_audit_cargo_toml_data`（非 Web クレートの `wasm-bindgen` 排除含む）が呼ばれていなかった。 | 同回帰テスト内に `RUST_DIR.rglob("Cargo.toml")` 全件に対する構造化監査（`client-app-web/Cargo.toml` のみ `allow_wasm_bindgen=True`）を追加。 |

## Round 2 (固定 HEAD: `7f6146183903275d2b93d04d1ae4be0e810ffc4e`)

- **判定**: **`ACCEPT`**
- **指摘件数**: P0: 0 件 / P1: 0 件 / P2: 0 件
- **確認結果**: Round 1 の P1 (1 件) および P2 (4 件) の全是正、`web/`・`backend/migrations/` 無改変（0 ファイル）、新たな退行なしを独立監査で確認。
