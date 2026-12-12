# CAMP-K Phase K2 Acceptance & Independent Review Report

- **Branch**: `integration/privacy-lifecycle-k2`
- **Base (`integration/production-foundation-k1`)**: `35b457f96cc95a3e0f4ca107c7d4d3984f657842`
- **Reviewed `HEAD`**: `264d51fc99badf6867713efaedf0fc7dc6fafe72` (3 commits ahead of K1)
- **Reviewer**: `camp-k-independent-reviewer-k2`
- **Verdict**: **`CHANGES_REQUESTED`** (**0 P0**, **2 P1**, **3 P2**, **1 P3** — remediate `K2-REV-001`..`K2-REV-005` before opening the K2 Draft PR)

## 1. Reviewed Commits (`integration/production-foundation-k1..HEAD`)

| Commit SHA | Scope | Summary |
|---|---|---|
| `a33a697b` | `R10` / `0071` | Adds `0071_camp_k2_privacy_lifecycle.{up,down}.sql` (3 tables, FORCE RLS, least-privilege grants) and bumps `APP_SCHEMA_VERSION` `70 -> 71`. |
| `00a71063` | `R9–R13` | Implements `aiagent_core.privacy` (15-store inventory, DSAR streaming export + secret scrubbing, two-step SHA-256 erasure, legal holds, bounded retention GC) and `/v1/privacy/*` FastAPI router wired in `app.py`. |
| `264d51fc` | `R13` | Adds additive `client-transport` privacy DTOs/routes/`ProductClient` methods and `client-view-model` two-step erasure state machine (PR #173 compatible). |

## 2. Guardrail Verification Summary

| Guardrail | Status | Notes |
|---|---|---|
| Migration 0071 FORCE RLS, least-privilege grants, `0001..0070` untouched | **PASS** | All 3 tables have `ENABLE` + `FORCE ROW LEVEL SECURITY`, zero `DELETE` grants, `APP_SCHEMA_VERSION=71`, zero mutations to `0001..0070`. |
| DSAR export secret scrubbing & tenant isolation | **PASS** | 18 key substrings + 10 regex patterns scrubbed; 200-row cursor streaming; verified Tenant A/B isolation on live PG 15. |
| Erasure two-step SHA-256 + legal hold + multi-store PG/blob deletion | **PARTIAL_FAIL** | Core workflow passes, but `K2-REV-003` (user erasure misses workspace holds) and `K2-REV-004` (pre-commit blob unlink + silent `OSError`) must be fixed. |
| Retention GC bounded (`batch_limit`), legal holds, `ResourceGovernor` backpressure | **PARTIAL_FAIL** | Bounded `ctid` batching, hold skipping, and `ResourceGovernor` 429 deferral work cleanly; `K2-REV-005` (4 schema-allowed categories silently no-op) needs explicit reporting/handling. |
| `/v1/privacy/*` route authorization | **FAIL** | All routes require `auth_scope` and isolate tenants, but `K2-REV-002` (P1) allows any tenant member to act on other users/workspaces/tenant without self-scope or admin RBAC. |
| Rust client additive, PR #173 compatible, no React/legacy Tauri | **PARTIAL_FAIL** | Strictly additive, zero React/Tauri revival, two-step ViewModel enforced; however `K2-REV-001` (P1) causes JSON deserialization failures against live backend responses on 4 endpoints. |

## 3. Verified Test Execution

- **K2 Privacy Suite (Live PostgreSQL 15)**: `backend/tests/test_k2_privacy_lifecycle.py` — **6 passed, 0 failed, 0 skipped** (`0.95s`).
- **Combined K1 + K2 Backend Suite (Live PostgreSQL 15)**: `test_r1_fault_injection_isolation.py` .. `test_r7_backup_restore_outbox.py` + `test_k2_privacy_lifecycle.py` — **76 passed, 0 failed, 0 skipped** (`12.78s`).
- **Rust `client-transport` Privacy Tests**: `cargo test -p client-transport --test privacy_transport_tests` — **4 passed, 0 failed** (`0.04s`).
- **Rust `client-view-model` Privacy Tests**: `cargo test -p client-view-model --test privacy_viewmodel_tests` — **3 passed, 0 failed** (`0.00s`).

## 4. Independent Review Findings

- **P1 (`K2-REV-001`)** — `client/crates/client-transport/src/privacy.rs:198-292` / `product_http.rs:1547-1588`: Rust DTOs mismatch live FastAPI JSON responses for DSAR export, erasure preview, legal-hold creation, retention policy update, and inventory.
- **P1 (`K2-REV-002`)** — `backend/packages/api/src/aiagent_api/privacy_routes.py:65-73, 132-292`: Missing self-scope / tenant-admin authorization checks allow any tenant member to export/erase other users or mutate tenant-wide holds/policies/GC.
- **P2 (`K2-REV-003`)** — `backend/packages/core/src/aiagent_core/privacy.py:636-658`: User-scoped erasure does not check active `workspace`-level legal holds.
- **P2 (`K2-REV-004`)** — `backend/packages/core/src/aiagent_core/privacy.py:1460-1470`: Filesystem blobs are unlinked inside the open PostgreSQL transaction before commit, and `OSError` failures are silently ignored.
- **P2 (`K2-REV-005`)** — `backend/packages/core/src/aiagent_core/privacy.py:1842-2000`: Enabled retention policies for `runs`, `domain_events`, `audit_logs`, and `privacy_jobs` silently no-op with `0` deleted.
- **P3 (`K2-REV-006`)** — `client/crates/client-transport/src/product_http.rs:1472-1588`: `ProductClient` omits methods for `release_legal_hold` and `run_retention_gc`.

## 5. R15 Closure Reconciliation Summary

- **12 Frozen CAMP-K Findings (`spec-audit-delta-ledger.json`)**:
  - `6` `CLOSED_IN_CODE_AND_TESTS` (`SPEC-GAP-0103`, `0106`, `0107`, `0108`, `0109`, `0112`)
  - `4` `CLOSED_WITH_RESIDUAL_EXTERNAL_GATE` (`SPEC-GAP-0007`, `0104`, `0110`, `0111`)
  - `1` `PARTIALLY_CLOSED_PENDING_OWNING_CAMPAIGNS` (`SPEC-GAP-0115`)
  - `1` `IMPLEMENTED_PENDING_K2_REVIEW_REMEDIATION` (`SPEC-GAP-0105`)
- **991 `UNCONFIRMED` Audit Requirements (`unconfirmed-requirement-closure.json`)**:
  - `387` CAMP-K domain requirements reconciled (`273` `CLOSED_VERIFIED_K1`, `78` `RECONCILED_CONTRACT_BASELINE_K1`, `20` `CLOSED_VERIFIED_K2`, `16` `IMPLEMENTED_K2_PENDING_REVIEW_REMEDIATION`)
  - `604` out-of-scope requirements cleanly handed off to `CAMP-A`..`CAMP-J` (`387 + 604 == 991`, `0` unaccounted)
