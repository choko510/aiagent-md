# R09 Independent Design Review — Phase 0-D Remediation Closure

- **Date**: 2026-12-10
- **Status**: **CLOSED — ALL 4 P0, 11 P1, AND 3 P2 FINDINGS REMEDIATED (0 P0 / 0 P1 REMAINING)**

| Finding | Severity | Resolution Applied | Updated File(s) |
| --- | --- | --- | --- |
| `P0-01` | P0 | Unified `schemaVersion` to integer `1` (v1) / `2` (v2); strings & unknown ints fail closed (`INVALID_SCHEMA_VERSION`) | `ADR-044`, `architecture.md`, `compatibility-matrix.md` |
| `P0-02` | P0 | Unified `0066` onto canonical 7-table schema including `ui_workspace_config_head` single-row CAS mutex & `ui_release_dependencies`; `0001`–`0065` strictly immutable | `ADR-044`, `migration-plan.md`, `architecture.md` |
| `P0-03` | P0 | Added single Authoritative Budget & Invariant Ledger in `ADR-044` (`MAX_NODES=256`, `MAX_GLOBAL_EXPANDED_NODES=2048`, `MAX_EXPR_DEPTH=4`, `MAX_EVENT_HOPS=3`, `64 KiB` KV/ext, `MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE=3`, etc.) | `ADR-044`, `compatibility-matrix.md`, `threat-model.md`, `migration-plan.md` |
| `P0-04` | P0 | Standardized all capabilities on 3-segment `CapabilityContractV2` IDs; banned direct `invoke_tool` (`ProposeToolIntent` -> `approval_records` only); pinned approval tiers for all 6 reference extensions | `ADR-044`, `architecture.md`, `threat-model.md` |
| `P1-01` | P1 | Backfill via `COALESCE(active_release_id, lkg_release_id, previous_release_id)`; legacy `/v1/ui/studio/*` routes lock `ui_workspace_config_head`; legacy non-SemVer handled as `legacy_v1_compat` | `migration-plan.md`, `architecture.md`, `threat-model.md` |
| `P1-02` | P1 | Reserved both `protected.*` and `trusted_shell.*` (+ `builtin.*`, `core.*`, `host.*`, `system.*`, `aiagent.*`); pinned Android `.trusted-shell-bar` fix; mandated `[Extension: <displayName>]` provenance chrome | `architecture.md`, `threat-model.md`, `compatibility-matrix.md` |
| `P1-03` | P1 | Replaced string `when` with structured JSON `ExprAst` predicate; banned `$expr`/`$ref` on `artifactRef`/link targets; plain-text escaping invariant; finite-only IEEE-754 arithmetic | `ADR-044`, `architecture.md`, `threat-model.md` |
| `P1-04` | P1 | Added explicit Logout / Account-Switch / 401 Purge Matrix retaining only PII-free `revocation_tombstones.json` scoped by `(canonical_origin, principal_hash)` | `threat-model.md` |
| `P1-05` | P1 | Mandated CSP-safe CSSOM (`setProperty`/`adoptedStyleSheets`), positive font allowlist regex, and `cui_t18_guard.rs` update without relaxing CSP or `wasm_guest_enabled = false` | `ADR-044`, `architecture.md`, `threat-model.md` |
| `P1-06` | P1 | Added Threat `T-11` for `model.utility_transform` (non-agentic, zero tools/memory, 16 KiB/2048 tokens cap, rate-limited) and `context/compact` (FORCED RLS ownership + `Idempotency-Key` + `user_confirm`) | `threat-model.md` |
| `P1-07` | P1 | Added shared pure-Rust CUI-T18 declarative HTML/DOM UI IR v2 renderer (`client-view-model::html_surface`) for Web, Android, and iOS | `ADR-044`, `architecture.md` |
| `P1-08` | P1 | Upgraded slot catalog contract to `aiagent.rich.v2` (29 components) with `aiagent.basic.v1` (19) compatibility | `architecture.md`, `compatibility-matrix.md` |
| `P1-09` | P1 | Committed to pure-Rust SemVer 2.0.0 (`client-ui-model/src/semver.rs`) + existing `client-ui-model::sha256` (zero new crates) | `ADR-044`, `architecture.md` |
| `P1-10` | P1 | Added Desktop `"client_theme"` bugfix, Android CSS bugfix, 4 missing backend endpoints, `routes.rs` parity test, and live `Capabilities` hydration to Phase 2/3/5 implementation scope | `architecture.md`, `campaign.md` |
| `P1-11` | P1 | Constrained `app.py` to 2-line `include_router` mount; mandated inheritance of `#169` `UntrustedAdmissionError` & Gateway admission middleware | `architecture.md`, `threat-model.md` |
| `P2-01..03` | P2 | Documented R08 synthesis mapping, added WASM gzip cap (`<= 750 KB`), harmonized active extension caps (soft `24` / hard `50` / mobile `12`), and pinned `POST /patch` CAS (`baseReleaseId` + `expectedBaseArtifactSha256`) | `ADR-044`, `architecture.md`, `compatibility-matrix.md` |

**Phase 0 Exit Gate Verdict**: **PASS — PROCEED TO PHASE 1**
