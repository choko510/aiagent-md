# UI Wave 2 進捗・証拠台帳 — 実Backend接続 Spaces V8 クライアント

- **統合ブランチ**: `integration/ui-wave2-product-client`
- **Base Branch / SHA**: `integration/ui-wave1-ui-engine` (`8368d5f057f8a8e98dfdc55e5529c315de94f84c`, PR #161)
- **既存 DB Migration `0001`–`0052`**: 不変（Wave 2 では後方互換の追加 Migration `0053` のみ導入予定）

## ワークストリーム
| ID | Branch | 担当範囲 | 依存 | 状態 | Review SHA | P0/P1 |
|---|---|---|---|---|---|---|
| UI2-A | `feat/ui2-a-spaces-backend-sse` | `0053_ui_spaces_v8.{up,down}.sql`, `migrate.py` (`APP_SCHEMA_VERSION=53`), `ui_spaces_routes.py`, `app.py`, API/migration tests | Wave 1 | `IN_PROGRESS` | - | - |
| UI2-B | `feat/ui2-b-v8-shell-composer` | 実API接続 Spaces V8 Shell / Chat / Space / Channel / Thread / Mobile Drawer / Composer / Attachments / Settings (`web/src/spaces-v8/`) | UI2-A | `BLOCKED_DEPENDENCY` (UI2-A待ち) | - | - |
| UI2-C | `feat/ui2-c-activity-panel-console` | Activity Center / Trusted Approval Dialog / 4-tab Workspace Panel / Console & ntlint & Device & Marketplace 統合 / V8-T01..T15 Playwright E2E | UI2-A | `BLOCKED_DEPENDENCY` (UI2-A待ち) | - | - |
