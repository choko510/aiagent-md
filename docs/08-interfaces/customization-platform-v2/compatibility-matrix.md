# Compatibility Matrix — AI Customization Platform 2.0 (R09-Reconciled)

## 1. Diagnostic Severity Classification (Machine-Readable)

| Severity | Meaning | Auto-Activation Allowed? |
| --- | --- | --- |
| `INFO` | Informational composition note (e.g., deterministic tie-break applied) | Yes |
| `AUTO_RESOLVED` | Safe deterministic resolution applied (e.g., shared slot overflow menu, responsive mobile wrap) | Yes |
| `WARNING` | Non-fatal degradation (e.g., optional capability unavailable on current platform -> explicit degraded fallback, or soft active extension cap `24` exceeded) | Yes (with visible badge) |
| `USER_DECISION` | Ambiguous or intent-altering conflict (e.g., 2+ extensions claiming Exclusive `home.layout`, shortcut collision, new permission grant) | No — requires explicit user choice |
| `BLOCKED` | Hard safety, dependency, cycle, protected-slot, contrast floor, or resource-budget violation | No — cannot be bypassed by AI or settings |

## 2. 11-Category Conflict Detection Matrix (Budgets Aligned to `ADR-044`)

| # | Conflict Category | Detection Rule | Resolution / Severity |
| --- | --- | --- | --- |
| 1 | ID / Route / Command Collision | Duplicate `extension_id`, reserved prefix (`protected.*`, `trusted_shell.*`, `builtin.*`, `core.*`, `host.*`, `system.*`, `aiagent.*`), duplicate route path or command ID | `BLOCKED` |
| 2 | Slot Placement / Exclusive Conflict | Shared slot exceeds item cap -> overflow; 2+ extensions claim Exclusive slot (`home.layout`, `workspace.dashboard`) | Shared: `AUTO_RESOLVED` (overflow); Exclusive: `USER_DECISION` (explicit owner + revert to standard UI) |
| 3 | Theme + Extension Contrast / Visibility | Resolved fg/bg WCAG contrast `< 4.5:1` (text) or `< 3.0:1` (large/UI), transparent overlay obscuring host chrome | `BLOCKED` |
| 4 | Shortcut / Keybinding Conflict | Collides with Host reserved shortcut (`Ctrl+K`, `Esc`, `Cmd+Q`, etc.) or another extension's shortcut | Host reserved: `BLOCKED`; Extension-vs-Extension: `USER_DECISION` |
| 5 | State / Storage Write Conflict | Cross-namespace `storage.kv.*` write without declared shared contract & grant, or exceeds `64 KiB` / `32` keys per ext | `BLOCKED` |
| 6 | Dependency / SemVer / Cycle | Missing dependency, unsatisfied SemVer 2.0.0 range, circular dependency graph, explicit `conflicts` match | `BLOCKED` (missing optional dep: `WARNING`) |
| 7 | Event Cycle / Amplification | Static directed cycle in `publishes -> subscribes` topic graph, or exceeds `16` subs/ext / `128` global / `10 events/sec` / `MAX_EVENT_HOPS = 3` | `BLOCKED` |
| 8 | Permission / Protected UI / Scope | Targeting any `protected.*` or `trusted_shell.*` slot, direct `invoke_tool`, forbidden capability, cross-tenant/workspace scope | `BLOCKED` |
| 9 | Narrow Mobile / IME / Font Scaling | Unresponsive fixed-width layout on `< 390px` viewport, missing touch alternative for hover/shortcut, touch target `< 44px` | `AUTO_RESOLVED` (adaptive wrap/sheet) or `WARNING`/`BLOCKED` |
| 10 | CPU / RAM / Render / Net Budget | Per-surface template nodes `> 256`, expanded nodes `> 512`, global active nodes `> 2048`, active extensions `> 24` (`WARNING`) / `> 50` (`BLOCKED`), AST/asset cap exceeded | `WARNING` (`25..50` ext) / `BLOCKED` (hard cap exceeded) |
| 11 | Platform / API Incompatibility | Extension declares `platforms: ["windows"]` on `ios`, or requires capability unsupported on platform | `WARNING` (explicit degraded/skipped) or `BLOCKED` if mandatory |

## 3. UI IR Version Compatibility (R09 `P0-01`)
- `schemaVersion: 1` (integer, `catalogId: "aiagent.basic.v1"`): Supported via v1 validator & lossless projection to v2 runtime.
- `schemaVersion: 2` (integer, `catalogId: "aiagent.rich.v2"` or `"aiagent.basic.v1"`): Full Platform 2.0 feature set (29 components).
- String values (`"1.0"`, `"2.0"`) or unknown integers (`0`, `3`, etc.): Fail-closed `BLOCKED` (`INVALID_SCHEMA_VERSION`).
