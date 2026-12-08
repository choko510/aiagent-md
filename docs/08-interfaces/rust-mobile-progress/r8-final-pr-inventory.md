# R8-Final — Open PR Inventory & Ancestry Audit

- **Audited At (UTC)**: `2026-12-08T15:12:57Z`
- **`main` HEAD**: `9665cdcc4337afbf6ab425970a7fbdc2769b0282`
- **PR #168 Start HEAD**: `c7faa7a13d95dbb7a95afcb6c738dd487b47dba0`
- **Total Open PRs**: `9` (`8` UI PRs + `1` independent Backend PR `#162`)

| PR | Head Branch | Head SHA | Base Branch | Draft | Files | Commits | Ancestor of #168 | Left/Right vs #168 | Classification |
| --- | --- | --- | --- | --- | ---: | ---: | --- | --- | --- |
| [#149](https://github.com/choko510/aiagent-md/pull/149) | `docs/cross-platform-generative-ui-research` | `a15492eeb071` | `main` | `True` | 4 | 4 | `False` | `4 / 295` | `UNIQUE_CONTENT_RECOVERY_REQUIRED` |
| [#158](https://github.com/choko510/aiagent-md/pull/158) | `docs/ui-v8-reference` | `0ae4f437fd62` | `main` | `True` | 2 | 4 | `False` | `4 / 157` | `UNIQUE_CONTENT_RECOVERY_REQUIRED` |
| [#160](https://github.com/choko510/aiagent-md/pull/160) | `integration/ui-wave0-feasibility` | `7245bedacc33` | `main` | `True` | 56 | 11 | `True` | `0 / 146` | `SUPERSEDED_ANCESTOR_VERIFIED` |
| [#161](https://github.com/choko510/aiagent-md/pull/161) | `integration/ui-wave1-ui-engine` | `8368d5f057f8` | `integration/ui-wave0-feasibility` | `True` | 51 | 12 | `True` | `0 / 134` | `SUPERSEDED_ANCESTOR_VERIFIED` |
| [#162](https://github.com/choko510/aiagent-md/pull/162) | `integration/be-wave9-final` | `d2c8627339c9` | `main` | `False` | 118 | 37 | `False` | `37 / 157` | `INDEPENDENT_BACKEND_PR` |
| [#164](https://github.com/choko510/aiagent-md/pull/164) | `integration/ui-wave2-product-client` | `9a55647be257` | `integration/ui-wave1-ui-engine` | `True` | 30 | 16 | `True` | `0 / 118` | `SUPERSEDED_ANCESTOR_VERIFIED` |
| [#165](https://github.com/choko510/aiagent-md/pull/165) | `integration/ui-wave3-customization` | `2bbb90ad6b5b` | `integration/ui-wave2-product-client` | `True` | 26 | 15 | `True` | `0 / 103` | `SUPERSEDED_ANCESTOR_VERIFIED` |
| [#166](https://github.com/choko510/aiagent-md/pull/166) | `integration/ui-wave4-cross-platform` | `44f3d7b3a1ef` | `main` | `True` | 194 | 77 | `True` | `0 / 80` | `ACTIVE_INTEGRATION_BASE` |
| [#168](https://github.com/choko510/aiagent-md/pull/168) | `integration/rust-mobile-r5-final` | `c7faa7a13d95` | `integration/ui-wave4-cross-platform` | `True` | 208 | 80 | `True` | `0 / 0` | `ACTIVE_FINAL_UI_PR` |

## Preservation & Recovery Guarantee
- Original remote branches are NEVER deleted.
- Every PR can be restored identically at its exact commit via `git checkout -b restore/pr-<N> <headSha>`.
- PR `#149` and PR `#158` unique artifacts are recovered byte-identically into PR `#168` prior to closure (see `evidence/r8-final-document-preservation.json`).
- PR `#166` remains OPEN as `ACTIVE_INTEGRATION_BASE` until PR `#168` Base is migrated to `main` and post-migration diff/CI are verified.
- PR `#162` remains untouched as `INDEPENDENT_BACKEND_PR`.
