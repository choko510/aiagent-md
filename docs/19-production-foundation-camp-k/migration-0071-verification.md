# Migration `0071_camp_k2_privacy_lifecycle` Verification (`SPEC-GAP-0105`, R10)

- **Branch**: `integration/privacy-lifecycle-k2`
- **Commit**: `a33a697b1e195dcdce36c828dd9b724548ebf413`
- **Migration Files**:
  - `backend/migrations/0071_camp_k2_privacy_lifecycle.up.sql` (85 lines)
  - `backend/migrations/0071_camp_k2_privacy_lifecycle.down.sql` (13 lines)
- **Schema Constant**: `APP_SCHEMA_VERSION = 71` (`backend/packages/core/src/aiagent_core/migrate.py:27`, bumped from `70`)
- **Live PG Verification**: `backend/tests/test_k2_privacy_lifecycle.py::test_migration_0071_schema_and_rls_cross_tenant_isolation` (**PASS**)

## 1. Contiguous Schema Train & Immutability Check

Verified via `git diff --stat main..HEAD -- backend/migrations/`:
- **Only** `0071_camp_k2_privacy_lifecycle.up.sql` and `0071_camp_k2_privacy_lifecycle.down.sql` were added.
- **Zero mutations** to historical migrations `0001..0070` (preserving PR #172 `0067`, PR #173 `0068`, PR #175 `0069`, and PR #177 `0070`).
- `APP_MIN_READER = 5` and `APP_MIN_WRITER = 5` remain unchanged.

## 2. Tables, Constraints & Indexes

| Table | Primary / Unique Keys | CHECK Constraints | Indexes |
|---|---|---|---|
| `agent.privacy_legal_holds` | `id uuid PRIMARY KEY` | `subject_type IN ('user', 'workspace', 'tenant')` | `idx_privacy_legal_holds_active` partial index on `(tenant_id, subject_type, subject_id) WHERE released_at IS NULL` |
| `agent.privacy_retention_policies` | `id uuid PRIMARY KEY`, `UNIQUE (tenant_id, data_category)` | `data_category IN ('messages', 'runs', 'domain_events', 'artifacts', 'memories', 'audit_logs', 'privacy_jobs')`; `retention_days BETWEEN 1 AND 3650` | Unique `(tenant_id, data_category)` |
| `agent.privacy_jobs` | `id uuid PRIMARY KEY` | `kind IN ('dsar_export', 'erasure', 'retention_gc')`; `subject_type IN ('user', 'workspace', 'tenant')`; `status IN ('previewed', 'queued', 'running', 'completed', 'blocked_legal_hold', 'failed')` | `idx_privacy_jobs_tenant_created` on `(tenant_id, created_at DESC)` |

All three tables enforce `tenant_id uuid NOT NULL REFERENCES agent.tenants(id) ON DELETE CASCADE`.

## 3. Strict PostgreSQL FORCE RLS & Least-Privilege Grants

Every table created in `0071` has both `ENABLE ROW LEVEL SECURITY` and `FORCE ROW LEVEL SECURITY`:

- **Policies (`USING` and `WITH CHECK`)**:
  - `privacy_legal_holds_tenant_iso`
  - `privacy_retention_policies_tenant_iso`
  - `privacy_jobs_tenant_iso`
  - Predicate: `tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid`
  - Target roles: `aiagent_api, aiagent_runtime, aiagent_ops`
- **Least-Privilege Grants** (verified: **no `DELETE` grant** on any privacy compliance table):
  - `agent.privacy_legal_holds`: `SELECT, INSERT, UPDATE` to `aiagent_api, aiagent_ops`; `SELECT` only to `aiagent_runtime`.
  - `agent.privacy_retention_policies`: `SELECT, INSERT, UPDATE` to `aiagent_api, aiagent_ops`; `SELECT` only to `aiagent_runtime`.
  - `agent.privacy_jobs`: `SELECT, INSERT, UPDATE` to `aiagent_api, aiagent_runtime, aiagent_ops`.
- **Rollback Script (`0071_camp_k2_privacy_lifecycle.down.sql`)**: cleanly revokes all grants, drops all three RLS policies, and drops all three tables in reverse dependency order.

## 4. Live PostgreSQL 15 Verification Result

`test_migration_0071_schema_and_rls_cross_tenant_isolation` confirmed against live PostgreSQL 15 (`AIAGENT_TEST_PG_URL="postgresql://postgres@127.0.0.1:55432/aiagent_test"`):
- `pg_class.relrowsecurity = true` and `pg_class.relforcerowsecurity = true` on all 3 tables.
- Under `aiagent_api` scoped to Tenant B, both `PrivacyService` calls and raw SQL `SELECT` queries return `0` rows for Tenant A's legal holds, retention policies, and privacy jobs, and cross-tenant `get_job()` / `release_legal_hold()` raise `PrivacyNotFoundError` (`404`).
