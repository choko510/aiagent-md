# UI Wave 2 進捗・証拠台帳 — 実 Backend 接続 Spaces V8 Client

- **統合ブランチ**: `integration/ui-wave2-product-client`
- **Base Branch / SHA**: `integration/ui-wave1-ui-engine` (`8368d5f057f8a8e98dfdc55e5529c315de94f84c`, PR #161)
- **実装・コード確定 SHA**: `62b88582f1a924729a9c42e79ce8674b8ff48c2a` (独立統合レビュー `VERDICT: ACCEPT`, 0 P0 / 0 P1)
- **DB Migration 追加**: `0053_ui_spaces_v8.{up,down}.sql` (既存 `0001`–`0052` 不変、`APP_SCHEMA_VERSION = 53`、全6テーブルで FORCED RLS `aiagent.owner_user_id` + `aiagent_api`/`aiagent_ops` GRANT)
- **Wave 2 判定**: **`PASS_LOCAL_PENDING_PG_CI`** (ローカル API / Playwright E2E / Static / Rust 全通過; PG実機結合 `@pytest.mark.pg` はローカル PG 不在のため GitHub Actions `postgres:16` CI で検証待ち)

## ワークストリーム受入状況

| ID | Branch | 受入 SHA | 独立 Review | Repair Rounds | 状態 | 主な成果物 |
|---|---|---|---|---|---|---|
| UI2-A | `feat/ui2-a-spaces-backend-sse` | `ecf4eb44b50797708bcb652f4d839cc5d0a5513c` | `ACCEPT` (0 P0, 0 P1, 0 P2) | 1 | `PASS` | `0053_ui_spaces_v8.{up,down}.sql`, `migrate.py` (v53), `ui_spaces_routes.py`, `app.py`, `test_ui_spaces_v8_api.py`, `test_ui_spaces_v8_pg.py` |
| UI2-B | `feat/ui2-b-v8-shell-composer` | `6db4c1ecec31a02e3e50512763141bdbd195e928` | `ACCEPT` (0 P0, 0 P1, 0 P2) | 1 | `PASS` | `HomeFlyout.tsx`, `ChannelSidebar.tsx`, `MessageFeed.tsx`, `ComposerBox.tsx`, `SettingsModal.tsx`, `spaces-v8.css` |
| UI2-C | `feat/ui2-c-activity-panel-console` | `1035cd842e5171cc37f0459a80ae6ecf6bcde5e6` | `ACCEPT` (0 P0, 0 P1, 0 P2) | 1 | `PASS` | `ActivityCenter.tsx`, `TrustedApprovalDialog.tsx`, `WorkspaceRightPanel.tsx`, `ConsoleToolDrawer.tsx`, `SpacesV8App.tsx`, `App.tsx`, `test_ui_v8_acceptance_e2e.py` |
| Integration Hardening | `integration/ui-wave2-product-client` | `62b88582f1a924729a9c42e79ce8674b8ff48c2a` | `ACCEPT` (0 P0, 0 P1) | 1 (post-merge) | `PASS` | `refreshChats`/`refreshMessages` 単調シーケンスガード、`acceptSpaceProposal` チャンネル遷移、`v8-channels-home-mobile` 修正、`test_ui_v8_acceptance_e2e.py` 拡張 |

## 統合検証結果 (`62b88582f1a924729a9c42e79ce8674b8ff48c2a`)
- `npm --prefix web run check && npm --prefix web run build`: PASS (`tsc --noEmit` + Vite build 80 modules, `SpacesV8App` 遅延チャンク分離、`?ui=classic` 維持)
- `node web/src/ui-engine/validator.parity.mjs`: `PASS` (`groups=9 adversarialAssertions=41`)
- `uv run --directory backend python tools/gen_contracts.py --check`: PASS
- `uv run --directory backend ruff format --check` & `ruff check` & `mypy packages/domain/src packages/core/src packages/api/src`: PASS (`Success: no issues found in 52 source files`)
- `uv run --directory backend pytest -v -rs tests/test_ui_ir_v1.py tests/test_ui_spaces_v8_api.py tests/test_ui_spaces_v8_pg.py tests/test_combined_surface.py tests/test_ui_wave1_react_playwright.py tests/test_ui_v8_acceptance_e2e.py tests/test_wave4_ui_ux.py`: **`28 passed, 3 skipped in 29.86s`** (`AIAGENT_TEST_PG_URL not set` により `test_ui_spaces_v8_pg.py` 2件 + `test_wave4_ui_ux.py` PG 1件のみスキップ; E2E は Home hover/flyout・CRUD・検索/pin/rename/archive/delete・target別draft保持・Space/Channel作成・Thread分岐・Space提案承認(Run非複製)・CDP 日本語IME・Multimodal添付・Trusted Bar 緊急停止・承認ダイアログ・詳細パネル SSE・Classic Console 導線・390x844 モバイルゼロ横溢れまで実 Chromium で検証済み)
- `cargo test --workspace --manifest-path client-ui-rs/Cargo.toml`: `18 passed, 0 failed`
- `python audit/cross-contract/check_python_first.py`: PASS (`STATIC ONLY`)
