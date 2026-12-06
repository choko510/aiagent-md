# UI Wave 1 進捗・証拠台帳 — 共通UI基盤 (Canonical IR v1 / React & egui Renderers)

- **統合ブランチ**: `integration/ui-wave1-ui-engine`
- **Base Branch / SHA**: `integration/ui-wave0-feasibility` (`7245bedacc332b10d01ba71902835e431fca0e89`, PR #160)
- **DB Migration 変更**: 禁止 (0件、`0001`–`0052` 不変)

## ワークストリーム
| ID | Branch | 担当範囲 | 依存 | 状態 | Review SHA | P0/P1 |
|---|---|---|---|---|---|---|
| UI1-A | `feat/ui1-a-ir-schema-validator` | `contracts/ui/v1/`, `ui-shared/fixtures/ir-v1/`, Python/Web Validator & Queue | Wave 0 | `IN_PROGRESS` | - | - |
| UI1-B | `feat/ui1-b-react-v8-engine` | `web/src/ui-engine/`, Tokens/Themes/Safe-Start, `?ui=v8` shell scaffold, React Catalog | UI1-A | `BLOCKED_DEPENDENCY` (UI1-A待ち) | - | - |
| UI1-C | `feat/ui1-c-egui-catalog` | `client-ui-rs/` (IR Validator, Theme Snapshot, Protected Chrome, egui 19-component Catalog, Parity tests) | UI1-A | `BLOCKED_DEPENDENCY` (UI1-A待ち) | - | - |
