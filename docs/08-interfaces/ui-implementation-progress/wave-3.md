# UI Wave 3 進捗・証拠台帳 — Controlled AI UI Customization / Themes / Marketplace Lifecycle

- **統合ブランチ**: `integration/ui-wave3-customization`
- **Base Branch / SHA**: `integration/ui-wave2-product-client` (`9a55647be257c3c0c1ec6e10e6138b51530bd7f4`, PR #164)
- **コード確定 SHA**: `21ed8f47a0fb3fac91adfdabb5c27c130f2475f6` (統合後独立レビュー `VERDICT: ACCEPT`, 0 P0 / 0 P1)
- **DB Migration 追加**: `0054_ui_customization_releases.{up,down}.sql` (既存 `0001`–`0053` 不変、`APP_SCHEMA_VERSION = 54`、4テーブルで FORCED RLS `aiagent.tenant_id` / `aiagent.owner_user_id` + `aiagent_api`/`aiagent_ops` GRANT)
- **Wave 3 判定**: **`PASS_LOCAL_PENDING_PG_CI`** (ローカル API / Playwright E2E / Static / Rust 全通過; PG実機結合 `@pytest.mark.pg` は GitHub Actions `postgres:16` CI で検証)

## ワークストリーム受入状況

| ID | Branch | 受入 SHA | 独立 Review | Repair Rounds | 状態 | 主な成果物 |
|---|---|---|---|---|---|---|
| UI3-A | `feat/ui3-a-ai-studio-generator` | `e3d313e9233c9093d0cb03010ce4eda1f63742f9` | `ACCEPT` (0 P0, 0 P1, 2 P2) | 0 | `PASS` | `0054_ui_customization_releases.{up,down}.sql`, `migrate.py` (v54), `ui_customization.py`, `ui_customization_routes.py`, `app.py`, `test_ui_customization_{api,pg}.py` |
| UI3-B | `feat/ui3-b-preview-theme-lkg` | `b2c4da03a49bfdefc8cffb72098d5b49341cac03` | `ACCEPT` (0 P0, 0 P1, 1 P2) | 1 | `PASS` | `studio/PreviewSandbox.tsx`, `studio/lkgManager.ts`, `studio/studio-preview.css` (CUI-T08 zero-effects, WCAG AA, atomic LKG, epoch fence) |
| UI3-C | `feat/ui3-c-widget-marketplace-lifecycle` | `c01adc150e3e0d94fc6e3ab9ebe727eaa82adad3` | `ACCEPT` (0 P0, 0 P1, 1 P2) | 1 | `PASS` | `studio/CustomizationStudioModal.tsx`, `SpacesV8App.tsx`, `SettingsModal.tsx`, `WorkspaceRightPanel.tsx`, `test_ui_wave3_customization_e2e.py` |
| Integration Hardening | `integration/ui-wave3-customization` | `21ed8f47a0fb3fac91adfdabb5c27c130f2475f6` | `ACCEPT` (0 P0, 0 P1) | 1 (post-merge) | `PASS` | Sticky Safe-Start 復旧バナー、render 副作用除去（StrictMode 安全 `useEffect` 移行）、契約型整合、`test_ui_spaces_v8_pg.py` `/v1/watches` URL & v54 対応 |

## 統合検証結果 (`21ed8f47a0fb3fac91adfdabb5c27c130f2475f6`)
- `npm --prefix web run check && npm --prefix web run build`: PASS (`tsc --noEmit` + Vite build 86 modules)
- `node web/src/ui-engine/validator.parity.mjs`: PASS (`groups=9 adversarialAssertions=41`)
- `uv run --directory backend python tools/gen_contracts.py --check`: PASS
- `uv run --directory backend ruff format --check` (16 files) & `ruff check` & `mypy packages/domain/src packages/core/src packages/api/src`: PASS (`Success: no issues found in 54 source files`)
- `uv run --directory backend pytest -v -rs ...` (Wave 1–3 統合実行、`ALLOW_UI3B_STUB` なし): **`37 passed, 5 skipped in 35.07s`** (`AIAGENT_TEST_PG_URL not set` による PG 5件のみスキップ; CUI-T07..T10, CUI-T14 subset, CUI-T19, CUI-T22, V8-T06, V8-T12, V8-T13 を実 Chromium + 実 FastAPI で通過。Tier 2 WASM は `403 WASM_DISABLED_WAVE5` で明示無効)
- `cargo test --workspace --manifest-path client-ui-rs/Cargo.toml`: `18 passed, 0 failed`
- `python audit/cross-contract/check_python_first.py`: PASS (`STATIC ONLY`)
