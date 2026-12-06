# UI Wave 1 進捗・証拠台帳 — 共通UI基盤 (Canonical IR v1 / React & egui Renderers)

- **統合ブランチ**: `integration/ui-wave1-ui-engine`
- **Base Branch / SHA**: `integration/ui-wave0-feasibility` (`7245bedacc332b10d01ba71902835e431fca0e89`, PR #160)
- **Seed SHA**: `a601711a896c84e267392b43952f69352dfc5bae`
- **DB Migration 変更**: 0件 (`0001`–`0052` 不変)
- **Wave 1 判定**: **`PASS`** (UI1-A / UI1-B / UI1-C すべて独立レビュー `ACCEPT` かつ統合テスト通過)

## ワークストリーム受入状況

| ID | Branch | 受入 SHA | 独立 Review | Repair Rounds | 状態 | 主な成果物 |
|---|---|---|---|---|---|---|
| UI1-A | `feat/ui1-a-ir-schema-validator` | `d314e5391215cb9a849da85a788ce43476b6768b` | `ACCEPT` (0 P0, 0 P1) | 0 | `PASS` | `contracts/ui/v1/*.json`, `ui-shared/fixtures/ir-v1/*.json`, `ui_ir.py`, `web/src/ui-engine/{types,validator,queue}` |
| UI1-B | `feat/ui1-b-react-v8-engine` | `8619a20a820f25c67b44d21610f0af2fc3cbd116` | `ACCEPT` (0 P0, 0 P1) | 0 | `PASS` | `web/src/ui-engine/{themes,safeStart,SurfaceRenderer,TrustedShell,V8ShellScaffold,v8.css}`, `App.tsx`, `test_ui_wave1_react_playwright.py` |
| UI1-C | `feat/ui1-c-egui-catalog` | `41646729ee2674c3f1a3a6f165bf7a7220908538` | `ACCEPT` (0 P0, 0 P1) | 0 | `PASS` | `client-ui-rs/` (`client-ui-model`, `client-theme`, `client-render-egui` 19種カタログ) |

## 統合検証結果 (Wave 1 統合 HEAD)
- `npm --prefix web ci && npm --prefix web run build`: `tsc --noEmit && vite build` PASS (67 modules, `V8ShellScaffold` 遅延チャンク分離、`?ui=classic` 維持)
- `node web/src/ui-engine/validator.parity.mjs`: `PASS Web validator parity: groups=9 adversarialAssertions=41` (raw stdout verified)
- `uv run --directory backend python tools/gen_contracts.py --check`: PASS (`contracts/domain/v1/` 0差分)
- `uv run --directory backend ruff check / format --check` & `mypy packages/domain/src`: PASS
- `uv run --directory backend pytest -q tests/test_ui_ir_v1.py tests/test_ui_wave1_react_playwright.py tests/test_wave4_ui_ux.py`: `12 passed, 1 skipped` (PG統合1件のみ `AIAGENT_TEST_PG_URL` 未設定でスキップ; `test_ui_ir_v1` 9件 + `test_ui_wave1_react_playwright` + `test_wave4_ui_ux` Chromium 実ブラウザ全通過)
- `cargo test --workspace --manifest-path client-ui-rs/Cargo.toml`: `18 passed, 0 failed` (`parity_tests` 8 + `theme_and_safe_start` 5 + `sha256` 1 + `render_tests` 4)
- `cargo clippy --workspace --all-targets --manifest-path client-ui-rs/Cargo.toml -- -D warnings`: PASS (0 warnings)
- `python audit/cross-contract/check_python_first.py`: PASS (`STATIC ONLY`)
