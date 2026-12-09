# Open PR Conflict Ledger (R2 Verified)

- **Checked At**: `2026-12-09T15:00:00+09:00` (R2 Start & R2-09 Temporary Worktree Merge Verification)
- **Base `main` SHA**: `9bf0036d8b773752c3c511004e8341acfdc53393`
- **Pagination**: Full paginated query via `gh api --paginate "repos/choko510/aiagent-md/pulls?state=open&per_page=100"` and per-PR `/files?per_page=100`.

## 1. Active Open PR Inventory (2 Open PRs)

| PR | Status | Base | Head | Head SHA | Files | Summary |
| --- | --- | --- | --- | --- | ---: | --- |
| `#168` | Draft | `main` | `integration/rust-mobile-r5-final` | `08c8169ec002080392e91491052452cca2cb8005` | 388 | Rust-first / Mobile productization (R0–R8-Final cumulative; adds migrations `0063`–`0065` = Schema `65`) |
| `#169` | Draft | `main` | `integration/docker-first-selfhosting` | `3e66f841c0143cbff5320dafedf7e0849100f492` | — | Docker-first Lightweight Self-hosting (D0–D8 + R1 + R2; Schema `62`, 0 migrations) |

*Note*: Earlier draft PRs (`#149`, `#158`, `#160`, `#161`, `#164`, `#165`, `#166`) were consolidated/closed prior to R2.

## 2. Exact File Overlap & Real 4-Way Temporary Worktree Merge Results (R2-09)

Full temporary worktree merge verification (`main + #169`, `main + #168`, `main + #168 + #169`, `main + #169 + #168`) is recorded in `docs/10-infrastructure/docker-first/r2-integration-report.md`:

| Overlapping File | Merge Outcome | Conflict Type | Resolution Strategy |
| --- | --- | --- | --- |
| `.gitignore` | Git merge conflict | Additive ignore patterns | Keep union of both PRs' ignore entries |
| `backend/packages/core/src/aiagent_core/ops.py` | Git merge conflict | Both PRs extend `ops.py` (`AIAGENT_WEB_DIST_DIR` vs `AIAGENT_RUST_WEB_DIST_DIR`, deployment ops) | Keep R2 Docker-first ops intact and integrate `#168` Rust web-dist support cleanly |
| `deploy/compose/compose.dev.yaml` | Clean auto-merge | `FILE_OVERLAP_NO_MERGE_CONFLICT` | Verify combined dev overlay with `docker compose config` after merge |

## 3. Semantic & Contract Compatibility Checks

- **DB Schema Version**: PR `#169` preserves Schema `62` (0 new migrations); PR `#168` adds `0063`–`0065` (Schema `65`). No migration number collision exists.
- **API / RPC Contracts**: Preserved verbatim. Docker-first adds authenticated TCP hardening and two-phase Docker attestation without altering existing wire frame schemas, Grant/Receipt formats, or REST routes.
- **CI Workflows**: New standalone `.github/workflows/docker-first-ci.yml`; **0 edits** to `.github/workflows/backend.yml`.
- **Merged Worktree Verification**: Post-resolution pytest in the temporary merged worktree achieved `82 passed, 19 skipped, 3 failed` (only PG-unavailable assertions in `test_deployment_ops.py`; 0 merge regressions). Final post-merge integration (`INT-03` / `R2-INT-05`) remains `PARKED_INTEGRATION` until PR `#168` merges.

## R3-05 Final PR #168 Integration Audit (`61b53ecfdc52387872747facd51b7b557815a959`)

- **Re-verified PR #168 State**: Open Draft PR (`merged: false`), HEAD `61b53ecfdc52387872747facd51b7b557815a959`, `399` changed files (`+5` commits / `+24` files since R2's `08c8169`, `0` new overlapping files).
- **Overlapping Files (3)**: `.gitignore`, `backend/packages/core/src/aiagent_core/ops.py`, `deploy/compose/compose.dev.yaml`.
- **4-Way Temporary Worktree Merge Test**:
  - `main + #169`: CLEAN
  - `main + #168`: CLEAN
  - `main + #168 + #169` and `main + #169 + #168`: Exact **2 Git merge conflicts** (`.gitignore` lines 8–13, `ops.py` lines 738–759); `deploy/compose/compose.dev.yaml` auto-merged cleanly.
- **Semantic Compatibility Verified**:
  - `AIAGENT_RUST_WEB_DIST_DIR` (`client-ui-rs/dist/rust-web`) vs `AIAGENT_WEB_DIST_DIR` coexistence preserved.
  - Dynamic schema discovery in E2E harnesses supports both Schema `62` (`main`/`#169`) and Schema `65` (`#168`'s `0063`–`0065`).
  - Resolved temporary merge worktree passed `65 passed, 1 skipped, 0 merge regressions` in pytest.

## Final Hotfix PR #168 Integration Audit (`34eb18269e0cfc0c537a659349155d30eb917462`)

- **Checked At**: `2026-12-09` (Final Hotfix `731b594` vs PR `#168` `34eb182`)
- **PR `#168` State**: Open Draft PR (`MERGEABLE`), HEAD `34eb18269e0cfc0c537a659349155d30eb917462`.
- **Overlapping Files (8)**:
  - **Auto-merged (4)**: `deploy/compose/compose.dev.yaml`, `backend/packages/core/src/aiagent_core/commands.py`, `backend/packages/core/src/aiagent_core/control.py`, `backend/packages/gateways/src/aiagent_gateways/model_gateway.py`.
  - **Git Merge Conflicts (4)**: `.gitignore`, `backend/packages/api/src/aiagent_api/app.py`, `backend/packages/core/src/aiagent_core/ops.py`, `backend/packages/runtime/src/aiagent_runtime/worker.py`.
- **Temporary Worktree Verification (`/tmp/wt-hotfix-pr168-731b594`, cleaned up)**:
  - Merged `731b594` + `34eb182`, resolved all 4 conflicts preserving Rust Web (`client-ui-rs/dist/rust-web` + `_resolve_rust_web_dist_dir`), Schema 65, `on_delta` streaming inside `_exec_segment()`, and Docker-first attestation/admission enforcement.
  - Verified `88/88` docker-first pytest tests PASS + `py_compile` clean across all 6 overlapping Python modules.
