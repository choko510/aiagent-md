# R8-Final PR Consolidation Ledger

- **Updated At (UTC)**: `2026-12-09T01:10:00Z`
- **Cumulative UI PR**: [#168](https://github.com/choko510/aiagent-md/pull/168) (`Draft / OPEN`, `integration/rust-mobile-r5-final` -> `main`)
- **Backend PR**: [#162](https://github.com/choko510/aiagent-md/pull/162) (`MERGED` at `2026-12-08T15:12:48Z`, `d2c8627339c9c9faaf03afc3f953b6da55938b6a`)
- **Unrelated Open PR (Kept Open)**: [#169](https://github.com/choko510/aiagent-md/pull/169) (`Draft / OPEN`, `integration/docker-first-selfhosting` -> `main`)

## Open PR Summary
All UI-related PRs have been consolidated into PR #168. Only 2 PRs remain open repository-wide (`#168` and unrelated `#169`).

## Consolidated / Closed UI PRs (All Remote Branches Preserved)
| PR | Title | Classification | Head SHA | Disposition | Preservation / Recovery |
| --- | --- | --- | --- | --- | --- |
| [#149](https://github.com/choko510/aiagent-md/pull/149) | docs: research lightweight cross-platform UI, generative UI and AI-built extensions | `UNIQUE_CONTENT_RECOVERY_REQUIRED` | `a15492eeb071444b28be976ff65bf2360fa0c8ad` | `CLOSED` | Recovered byte-identically under `preserved-from-pr-149/` (`963d0702`); branch preserved |
| [#158](https://github.com/choko510/aiagent-md/pull/158) | docs(ui): preserve Spaces V8 reference and implementation handoff | `UNIQUE_CONTENT_RECOVERY_REQUIRED` | `0ae4f437fd6227cf64e02a0ff91a63fbc3bdb69c` | `CLOSED` | Recovered byte-identically under `preserved-from-pr-158/` (`963d0702`); branch preserved |
| [#160](https://github.com/choko510/aiagent-md/pull/160) | feat(ui-wave0): Spaces V8 feasibility PoC, benchmarks, and contract mapping | `SUPERSEDED_ANCESTOR_VERIFIED` | `7245bedacc332b10d01ba71902835e431fca0e89` | `CLOSED` | Verified ancestor of `#168`; branch preserved |
| [#161](https://github.com/choko510/aiagent-md/pull/161) | feat(ui-wave1): Canonical IR v1 engine, React V8 shell scaffold, and egui 19-component catalog | `SUPERSEDED_ANCESTOR_VERIFIED` | `8368d5f057f8a8e98dfdc55e5529c315de94f84c` | `CLOSED` | Verified ancestor of `#168`; branch preserved |
| [#164](https://github.com/choko510/aiagent-md/pull/164) | feat(ui-wave2): Spaces V8 real-backend product client & migration 0053 | `SUPERSEDED_ANCESTOR_VERIFIED` | `9a55647be257c3c0c1ec6e10e6138b51530bd7f4` | `CLOSED` | Verified ancestor of `#168`; branch preserved |
| [#165](https://github.com/choko510/aiagent-md/pull/165) | feat(ui-wave3): AI UI Customization Studio, Themes, LKG/Quarantine & Migration 0054 | `SUPERSEDED_ANCESTOR_VERIFIED` | `2bbb90ad6b5b85f95ad4977376c15274700602da` | `CLOSED` | Verified ancestor of `#168`; branch preserved |
| [#166](https://github.com/choko510/aiagent-md/pull/166) | feat(ui): Spaces V8 cross-platform UI (cumulative Wave 0 - Wave 4) | `SUPERSEDED_ANCESTOR_VERIFIED` | `44f3d7b3a1ef368385d1de4ae8fd12d818ef1bf6` | `CLOSED` (after `#168` retargeted to `main`) | Verified ancestor of `#168`; branch preserved |

## Base Migration to `main` & Conflict Status
- PR #168 was retargeted from `integration/ui-wave4-cross-platform` to `main` after closing `#149, #158, #160, #161, #164, #165`, and before closing `#166`.
- Because PR #162 (`integration/be-wave9-final`, Schema 65) was merged into `main` at `2026-12-08T15:12:48Z`, GitHub currently reports PR #168 as `mergeable: false` (`mergeable_state: dirty`) due to conflicts in 6 backend files (`backend/packages/core/src/aiagent_core/control.py`, `backend/packages/core/src/aiagent_core/migrate.py`, `backend/packages/gateways/src/aiagent_gateways/servers.py`, `backend/packages/runtime/src/aiagent_runtime/worker.py`, `backend/tests/test_combined_pg.py`, `backend/tests/test_combined_surface.py`).
- Per protection boundary ("do not modify PR #168 to Schema 65 without authorization"), `integration/rust-mobile-r5-final` remains at `APP_SCHEMA_VERSION=55`. Live Schema 65 (`0063`–`0065`) integration was separately verified in `evidence/r8-final-backend-integration.json` and `evidence/r8-final-migration-verification.json` (`67/67` PASS), ready for explicit merge-conflict resolution with `main` when authorized.
