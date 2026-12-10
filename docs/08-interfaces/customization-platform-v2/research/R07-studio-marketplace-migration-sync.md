# R07 — Studio Reachability, Marketplace, Migration 0064 -> 0066, Sync & Profiles Audit

## 1. Existing Implementation Audit (`#168` HEAD `1bf7e4a6`)

### 1.1 Studio Backend (`backend/packages/core/src/aiagent_core/ui_customization.py` & `ui_customization_routes.py`)
- **Length**: 3,039 lines in `ui_customization.py`, 430+ lines in `ui_customization_routes.py`.
- **Existing Endpoints** (`/v1/ui/studio/...`):
  - `GET /state`: returns single active `client-theme` and single active `client-ui` install slot + revocation epoch.
  - `GET /releases`: lists releases in `(tenant_id, owner_user_id, workspace_id)`.
  - `POST /generate`: invokes `RpcStudioModelInvoker` (or bounded fallback) to produce a `client-theme`, `client-ui`, or `ephemeral-reply` draft + candidate release with up to 3 repair attempts.
  - `POST /space-proposal`: generates space proposals.
  - `POST /releases/{release_id}/approve`, `install`, `activate`, `disable`, `quarantine`, `revoke`, `GET /export`, `POST /rollback`.
- **Strengths to Preserve**:
  - Canonical SHA-256 artifact hashing (`canonical_artifact_sha256`, `verify_artifact_sha256`).
  - `assert_wave5_allowed` / `assert_safe_customization_text` fail-closed text & capability guards.
  - Both `InMemoryUiCustomizationStore` (unit tests) and `PostgresUiCustomizationStore` (production/PG15) implementing `UiCustomizationStore` Protocol.
  - Sensitive field stripping on export (`sanitize_release_export`).
- **Gaps Identified for Platform 2.0**:
  1. **Single-Slot Install Bottleneck (`0064`)**: `agent.ui_customization_installs` has `PRIMARY KEY (tenant_id, owner_user_id, workspace_id, package_kind)`. Only ONE `client-ui` release can be active per workspace, preventing concurrent multi-extension usage (e.g., Context Usage + Cost Badge + Message Translator + Quick Actions + Agent Progress + Custom Home).
  2. **No Whole-Configuration Snapshot / CAS**: `activate` swaps a single `active_release_id` without computing or persisting a full composition plan, snapshot digest, or optimistic concurrency check across theme + all active extensions + host policy version + revocation epoch.
  3. **No Partial Edit / Patch Endpoint**: `POST /generate` only creates brand-new candidates; it lacks `POST /patch` (preserve stable `extension_id`, user settings, existing permissions, and non-edited regions) and duplicate/conflict detection against currently enabled extensions.
  4. **No Device Overrides / Sync State**: No separation between authoritative `desired_config` (server) and `applied_config` (per device), no device-specific layout/theme overrides, and no logout/revocation sync fence.
  5. **No Extension-Scoped State Storage**: Tier 1 extensions need bounded, namespaced per-extension persistent key-value storage (`storage.*` capability) isolated by `(tenant_id, owner_user_id, workspace_id, extension_id)`.
  6. **Marketplace Separation**: `backend/packages/api/src/aiagent_api/marketplace_routes.py` handles MCP and Skill catalogs (`0046_marketplace_catalog_and_mcp_registry.up.sql`). UI extensions must NOT replace MCP/Skill independent installs, but should reuse provenance/digest/approval/receipt discipline with UI-specific `manifest_v2`, `slots`, `theme_requirements`, and `compatibility` metadata.

## 2. Migration 0066 Design (`0066_ui_customization_platform_v2.up.sql`)

**Hard Rule**: Migrations `0001`–`0065` remain 100% immutable. `APP_SCHEMA_VERSION` advances from `65` to `66`.

### 2.1 New Tables (All strictly scoped by `(tenant_id, owner_user_id, workspace_id)` with FORCED RLS + `aiagent_api` / `aiagent_ops` grants)
1. **`agent.ui_extension_installations`**:
   - Keyed by `PRIMARY KEY (tenant_id, owner_user_id, workspace_id, extension_id)`.
   - Columns: `active_release_id`, `lkg_release_id`, `previous_release_id`, `package_kind` (`client-ui` | `client-theme`), `enabled` (bool), `pinned_version` (text nullable), `auto_update_policy` (`manual` | `patch_no_perm_increase`), `install_source` (`studio` | `marketplace` | `import` | `builtin`), `source_provenance_json`, `user_settings_json`, `quarantined` (bool), `quarantine_reason`, `crash_count`, `revision` (bigint CAS), `updated_at`.
   - Backfills existing active/lkg rows from `agent.ui_customization_installs` + `agent.ui_customization_releases` on migration up, preserving all existing data!
   - `agent.ui_customization_installs` continues to be updated for `client-theme` (single active theme exclusivity) and legacy v1 compatibility readers.
2. **`agent.ui_config_snapshots`**:
   - Whole-configuration immutable snapshots: `id` (uuid PK), `(tenant_id, owner_user_id, workspace_id)`, `parent_revision` (bigint), `config_revision` (bigint, unique per workspace), `snapshot_sha256` (char 64), `theme_release_id` (uuid nullable), `theme_sha256`, `active_releases_json` (ordered array of `{extension_id, release_id, version, artifact_sha256}`), `composition_plan_json`, `diagnostics_json`, `host_policy_version`, `revocation_epoch` (bigint), `status` (`CANDIDATE` | `ACTIVE` | `LKG` | `ROLLED_BACK` | `REVOKED`), `is_lkg` (bool), `created_at`, `activated_at`.
   - CAS activation uses `config_revision = expected_revision` inside a serializable/row-locked transaction (`SELECT ... FOR UPDATE` on workspace config head) to eliminate TOCTOU races between concurrent install/activate/update/theme-switch/sync operations.
3. **`agent.ui_device_sync_state`**:
   - Tracks per-device applied config and allowed visual/layout overrides: `PRIMARY KEY (tenant_id, owner_user_id, workspace_id, device_id)`.
   - Columns: `platform` (`windows` | `web` | `android` | `ios`), `applied_snapshot_id`, `applied_config_revision`, `applied_revocation_epoch`, `safe_mode_active` (bool), `device_overrides_json` (visual/density/layout overrides only — never permissions or security policy), `last_synced_at`, `updated_at`.
4. **`agent.ui_extension_storage`**:
   - Namespaced per-extension persistent state: `PRIMARY KEY (tenant_id, owner_user_id, workspace_id, extension_id, storage_key)`.
   - Columns: `value_json` (jsonb, size-capped <= 64KB per key, max 64 keys per extension), `revision` (bigint CAS), `updated_at`.
   - Strict isolation: extension A can NEVER read or write extension B's keys unless an explicit typed shared contract + host authorization exists.
5. **`agent.ui_extension_marketplace_packages`**:
   - Immutable UI extension/theme catalog entries (separate from MCP/Skill tables and never auto-published): `id`, `tenant_id`, `owner_user_id`, `workspace_id`, `extension_id`, `version`, `package_kind`, `visibility` (`private` | `workspace` | `curated`), `publisher`, `license`, `provenance_json`, `manifest_json`, `artifact_sha256`, `published_at`.

## 3. Sync, Profiles & Precedence Rules
- **Precedence Order**: Built-in Defaults -> Workspace/Profile Desired Config (Authoritative Server) -> Personal User Preferences -> Allowed Device Overrides (appearance/density/layout only).
- **Non-Overridable**: Permissions, capability approvals, revocation epochs, Protected Shell invariants, and accessibility floors can NEVER be overridden by device overrides or older cached configs.
- **Offline / Reconnect / Logout**:
  - Offline clients render the verified local LKG snapshot (`applied_config`), mark write capabilities according to `offline_policy`, and never silently downgrade permissions.
  - On reconnect, if `server.revocation_epoch > client.applied_revocation_epoch`, client immediately fences and purges revoked releases before applying the new desired snapshot.
  - On logout / account switch / workspace switch, all cached snapshots, extension storage caches, and pending approval intents are purged immediately.
