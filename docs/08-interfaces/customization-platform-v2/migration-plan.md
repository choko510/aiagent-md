# Migration Plan — Schema 65 -> 66 (`0066_ui_customization_platform_v2`, R09-Reconciled)

## 1. Immutability & Numbering (R09 `P0-02`)
- Existing migrations `0001` through `0065` (including `#168`'s `0063`–`0065` and `main`/`#169`'s `0001`–`0062`) are **strictly untouched**.
- New migration: `backend/migrations/0066_ui_customization_platform_v2.up.sql` and `0066_ui_customization_platform_v2.down.sql`.
- `APP_SCHEMA_VERSION` in `backend/packages/core/src/aiagent_core/migrate.py` advances from `65` to `66`.

## 2. Canonical 7-Table Schema in `0066` (All with FORCED RLS + `aiagent_api` / `aiagent_ops` Grants)
1. **`agent.ui_workspace_config_head`** (Single-Row Per-Workspace CAS/Revocation Mutex):
   - `PRIMARY KEY (tenant_id, owner_user_id, workspace_id)`
   - Columns: `config_revision` (bigint, starts at `1`), `revocation_epoch` (bigint, starts at `1`), `active_snapshot_id` (uuid nullable), `lkg_snapshot_id` (uuid nullable), `host_policy_version` (text), `updated_at`.
   - **Locking Rule**: EVERY mutating v1 (`/v1/ui/studio/*`) and v2 (`/v1/ui/v2/*`) transaction MUST lock this row first via `SELECT ... FOR UPDATE` (inserting on demand with `ON CONFLICT DO NOTHING`) to prevent cold-start phantom races, TOCTOU, and `40P01` deadlocks.
2. **`agent.ui_extension_installations`**:
   - `PRIMARY KEY (tenant_id, owner_user_id, workspace_id, extension_id)`
   - Enables concurrent multi-extension activation while preserving `client-theme` exclusivity, LKG/previous releases, pinned version, auto-update policy, source provenance, user settings JSON, quarantine state, crash count, and CAS `revision`.
3. **`agent.ui_config_snapshots`**:
   - Immutable whole-configuration snapshots keyed by `id` with `UNIQUE (tenant_id, owner_user_id, workspace_id, config_revision)`.
   - Stores `parent_revision`, `snapshot_sha256` (char 64), `theme_release_id`, `theme_sha256`, `active_releases_json`, `composition_plan_json`, `diagnostics_json`, `host_policy_version`, `revocation_epoch`, `status`, `is_lkg`.
4. **`agent.ui_release_dependencies`**:
   - Normalized dependency edges `(tenant_id, owner_user_id, workspace_id, release_id, depends_on_extension_id)` with `version_range` and `optional` (bool), plus reverse lookup index on `(tenant_id, owner_user_id, workspace_id, depends_on_extension_id)` for fast cascade-disable on `revoke`/`quarantine`.
5. **`agent.ui_device_sync_state`**:
   - Per-device `(tenant_id, owner_user_id, workspace_id, device_id)` applied snapshot revision, revocation epoch, safe mode status, and allowed visual/layout `device_overrides_json`.
6. **`agent.ui_extension_storage`**:
   - Namespaced extension persistent KV state `(tenant_id, owner_user_id, workspace_id, extension_id, storage_key)` with `octet_length(value_json::text) <= 16384` (per-key 16 KiB cap, API+SQL enforced 32 keys / 64 KiB total per extension per `ADR-044`) and CAS `revision`.
7. **`agent.ui_extension_marketplace_packages`**:
   - Immutable UI extension/theme package catalog entries separate from MCP/Skill tables (`0046`), never auto-published.

## 3. Data Preservation & Backfill (R09 `P1-01`)
- On `0066.up.sql`:
  1. Seed `agent.ui_workspace_config_head` for all workspaces present in `agent.ui_customization_installs` using `MAX(revision)` and `MAX(revocation_epoch)`.
  2. Backfill `agent.ui_extension_installations` from `agent.ui_customization_installs` joined with `agent.ui_customization_releases` on `COALESCE(active_release_id, lkg_release_id, previous_release_id)` (`ON CONFLICT DO NOTHING`) so disabled/quarantined rows with `active_release_id IS NULL` are never dropped.
  3. Legacy non-SemVer `0064` release versions are marked `legacy_v1_compat` on read while strict SemVer 2.0.0 is enforced on all newly ingested v2 releases.
- Legacy `/v1/ui/studio/*` mutating routes lock `ui_workspace_config_head` and keep `0064` + `0066` snapshots synchronized.

## 4. Verification Plan (Real PostgreSQL 15.20)
1. Apply `0001`–`0065`, insert legacy `0064` rows (including active + disabled-with-LKG), apply `0066`, verify backfill preserves all rows and `0064` APIs pass.
2. Verify FORCED RLS blocks cross-tenant and cross-user access on all 7 new tables.
3. Verify CAS concurrency (`expected_config_revision` mismatch fails cleanly with `409 Conflict`).
4. Verify `0066.down.sql` cleanly reverts `0066` without damaging `0064`.
