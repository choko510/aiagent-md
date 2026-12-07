# Wave 4 モバイル対応・IME/アクセシビリティ・動的 WASM 排除ポリシー監査レポート (UI4-B)

- **作業ブランチ**: `feat/ui4-b-mobile-policy-audit`
- **監査実施日**: `2026-12-06`
- **対象範囲**:
  - `web/src/spaces-v8/spaces-v8-mobile.css`
  - `web/src/spaces-v8/SpacesV8App.tsx`（モバイル safe-area / タッチターゲット / ARIA ランドマーククラス適用）
  - `backend/tests/test_ui_wave4_mobile_and_policy_e2e.py`
- **基準データ**:
  - Wave 0 モバイル・IME・a11y 調査: `docs/08-interfaces/ui-implementation-progress/wave0-mobile-ime-a11y.md`
  - Wave 0 ベンチマーク比較: `docs/08-interfaces/ui-implementation-progress/evidence/wave0/wave0-egui-vs-react-bench.md`

---

## 1. プラットフォーム別 準備状況・ポリシー判定一覧

未検証・外部環境依存・スコープ外対象を `PASS` と誤記せず、ローカル実測事実のみに基づいて区別する。

| プラットフォーム / 対象 | ステータス | 根拠 / 実測環境・制約 |
|---|---|---|
| **Web Desktop (React DOM)** | `PASS` | 実ヘッドレス Chromium 上の Vite ビルド済み `web/dist/?ui=v8` + 実 FastAPI (`InMemoryUiSpacesStore` + `InMemoryUiCustomizationStore`) にて検証済み。`tsc --noEmit` + `vite build` (Wave 4 UI4-B 時点 `87 modules` -> 是正後 `caa8729` で `89 modules`) 通過。 |
| **Mobile Web (`360x800` / `390x844` / `844x390` / `768x1024`, Chromium Mobile Viewport)** | `PASS` | `backend/tests/test_ui_wave4_mobile_and_policy_e2e.py` により実ヘッドレス Chromium (`has_touch=True`, `locale="ja-JP"`) 上で全 4 ビューポート × 4 画面状態 (Home / Nav Drawer or Left Rail / Space Channel / Right Panel 5タブ) の `scrollWidth <= clientWidth`、safe-area CSS (`env(safe-area-inset-*)`)、`>= 44px` タッチターゲット、日本語 IME CDP ガード、ARIA ランドマーク、`:focus-visible` を実測検証済み。 |
| **Windows Native (`Rust egui glow`)** | `EXPERIMENTAL` | `UI4-A` にてパッケージング・実験的提供として扱う（UI4-B の変更対象外）。 |
| **Windows Native (`wgpu`)** | `FAIL_MEMORY_AND_SCROLL_WAVE0` | Wave 0 ベンチマークにてメモリ使用量およびスクロール／描画要件で不合格と記録済み。 |
| **iOS Native / Simulator** | `PARKED_EXTERNAL` | Windows 11 ホスト (`cargo 1.99.1`, `x86_64-pc-windows-msvc`) 上に macOS / `xcodebuild` / Apple 署名環境が存在しないためビルド・シミュレータ実行不可。 |
| **Android Native Physical Device** | `PARKED_EXTERNAL` | `adb devices` の出力が `List of devices attached`（接続実機 `0` 台）かつリリース用 keystore 不在のため実機検証不可。 |
| **Rust `wasm32` / Dynamic WASM Guest / Raw MCP `ui://` / Public Catalog** | `EXCLUDED_BY_SCOPE (Wave 5)` + `NOT_RUN` | Wave 4 ではスコープ外・禁止。ローカル環境に `wasm32-unknown-unknown` ターゲット、`trunk`、`wasm-pack` いずれも未導入。`web/dist`・`web/package.json`・`client-ui-rs/Cargo.toml`・`Cargo.lock` の静的検査でゲスト WASM ランタイム不在を確認し、API 側も `403 WASM_DISABLED_WAVE5` で fail-closed となることを実測確認済み。 |

---

## 2. モバイルレスポンシブ・Safe-Area・タッチターゲット実装詳細

### 2.1 `web/src/spaces-v8/spaces-v8-mobile.css` + `SpacesV8App.tsx`
- **Safe-Area Insets (`env(safe-area-inset-*)`)**:
  - ルートシェル `.v8-app.v8-mobile-safe-root` に `top / right / bottom / left` の `env(safe-area-inset-*, 0px)` を適用。
  - Composer 下部 (`.v8-composer-wrap`, `.v8-composer-wrap.is-centered`)、モバイル Nav ドロワー時の `.v8-rail` と `.v8-channels`、右パネル `.v8-side.open`、および各モーダル背景に safe-area 余白を適用。
- **タッチターゲット (`>= 44px`, `@media (max-width: 768px), (pointer: coarse)`)**:
  - レールアイコン (`.v8-space-btn` `>= 48px`, `.v8-rail-util` `>= 44px` + `flex-shrink: 0`)
  - ヘッダートグル (`#v8-mobile-nav-toggle`, `[data-testid="v8-toggle-right-panel"]`)
  - Composer 送信・添付・モデル選択 (`[data-testid="v8-composer-send"]`, `.v8-attach-btn`, `.v8-model-select`)
  - チャンネル行・ホーム会話行・戻るボタン (`.v8-chan-row`, `.v8-flyout-row`, `#v8-close-nav`, `#v8-close-drawer`)
  - 保護済みコントロール (`.v8-protected-control`, 承認キュー / 緊急停止ボタン)
- **横スクロール溢れ防止 (`scrollWidth <= clientWidth`)**:
  - 全レイアウトコンテナ・メッセージ本文・コードブロック・モデル `<select>`・Studio WASM 無効化バッジに `min-width: 0; max-width: 100%; overflow-wrap: anywhere;` を適用。
  - ランドスケープ (`844x390`, `@media (max-height: 500px) and (max-width: 920px)`) ではダイアログ本体を縦スクロール可能にし、短い高さでも操作不能にならないよう調整。
- **`SpacesV8App.tsx` 最小差分**:
  - `./spaces-v8-mobile.css` の import、`v8-mobile-safe-root` / `v8-touch-target` クラス付与、Home モバイルドロワーへの `mobile-open` クラス統一、`#v8-main` の `aria-label` およびトグルボタンの `aria-controls` / `aria-expanded` 整合のみ実施（Studio / Wave 3 ロジック無変更）。

---

## 3. モバイル日本語 IME・キーボード操作・ARIA 検証結果

`backend/tests/test_ui_wave4_mobile_and_policy_e2e.py` にて `390x844` モバイル Chromium コンテキスト (`has_touch=True`, `locale="ja-JP"`) 上で実測検証:

1. **日本語 IME Enter 誤送信ガード (CDP `Input.imeSetComposition`)**:
   - `#v8-composer-input` フォーカス状態で `Input.imeSetComposition({"text": "かな変換", "selectionStart": 4, "selectionEnd": 4})` 実行後、`Enter` キー (`rawKeyDown` + `keyUp`) を送信してもメッセージ送信されないことを検証。
   - 続いて `Input.insertText({"text": "確定テキスト"})` 実行後に `Enter` を押下し、メッセージがフィードへ正常送信されることを検証。
2. **ARIA ランドマークとフォーカス可視性**:
   - `#v8-rail` (`navigation`), `#v8-main` (`main` + `aria-label`), `.v8-trusted-bar` (`role="region"` + `aria-label`), `#v8-side` (`complementary` + `aria-label`) のランドマーク属性を確認。
   - キーボード `Tab` 移動時に `:focus-visible` が一致し、`outlineStyle !== "none"` かつ `outlineWidth >= 2px` であることを確認。
   - モバイル Nav ドロワー表示中に `Escape` キーで `nav-open` が解除されることを確認。

---

## 4. CUI-T18 動的 WASM / ゲスト実行排除ポリシー検証結果

1. **静的バンドル・依存監査 (`test_cui_t18_static_wasm_guest_exclusion_audit`)**:
   - `web/dist` 配下に `.wasm` アセットが存在しないこと（`0` 件）を確認。
   - `web/dist` 内の `.js` / `.mjs` / `.html` / `.css` / `.json` に `wasmtime`, `wasmer`, `wasm-bindgen`, `extism`, `WebAssembly.instantiate` / `instantiateStreaming` / `compile` 等のゲスト WASM ランタイムが含まれないことを確認。
   - `web/package.json` および `client-ui-rs/Cargo.toml` / `crates/*/Cargo.toml` / `Cargo.lock` にゲスト WASM 実行クレート／パッケージが含まれないことを確認。
2. **Backend API ポリシー応答 & Fail-Closed 検証**:
   - `GET /v1/ui/studio/state` が `policy.wasmEnabled === false` および `policy.tier2DisabledReason === "WASM_DISABLED_WAVE5"` を返すことを確認。
   - `POST /v1/ui/studio/generate` に対して `packageKind: "wasm"`, `"mcp-html"`, `"tier2-wasm"` を送信し、いずれも `HTTP 403` (`WASM_DISABLED_WAVE5`) で拒否されることを確認。
3. **モバイル UI フォールバックとバッジ表示 (`390x844`)**:
   - `390x844` 上で AI Studio モーダル (`v8-studio-modal`) を開き、`v8-studio-wasm-disabled-badge`（「WASM / HTML実行 (Tier 2): Wave 5 対象外のため無効」）が表示され、横溢れ (`scrollWidth <= clientWidth`) が起きないことを確認。
   - 403 拒否後も通常の `client-theme` 生成および Spaces V8 メッセージ送信が正常動作することを確認。

---

## 5. ローカル環境・検証コマンド実測値

- **ホスト環境監査**:
  - `cargo --version`: `cargo 1.99.1 (5f94df478 2026-08-27)`
  - `rustup target list --installed`: `x86_64-pc-windows-msvc`（`wasm32-unknown-unknown` 未導入）
  - `xcodebuild` / `trunk` / `wasm-pack`: いずれも未導入（Windows ホスト）
  - `adb devices`: `List of devices attached`（接続デバイス `0` 台）
- **静的型検査・ビルド**:
  - `npm --prefix web run check && npm --prefix web run build`: `PASS` (`tsc --noEmit` + `vite build`, UI4-B 時点 87 modules / 最終統合 `caa8729` 時点 89 modules)
- **Lint / Format**:
  - `uv run --directory backend ruff format tests/test_ui_wave4_mobile_and_policy_e2e.py`: `PASS`
  - `uv run --directory backend ruff check tests/test_ui_wave4_mobile_and_policy_e2e.py`: `PASS` (`All checks passed!`)
- **Playwright E2E テスト**:
  - `uv run --directory backend pytest -v tests/test_ui_wave4_mobile_and_policy_e2e.py`: `2 passed in 23.80s`
- **Python-first 静的監査**:
  - `python audit/cross-contract/check_python_first.py`: `PASS python-first static audit: triggered=75 ledger=76 A=39 B=33 C=9` (`STATIC ONLY`)
