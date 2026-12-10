-- 0066_ui_customization_platform_v2: AI Customization Platform 2.0 canonical 8-table schema
-- (single-row per-workspace CAS/revocation head mutex, multi-extension installations,
-- immutable config snapshots, normalized release dependencies, per-device sync state,
-- namespaced extension KV storage with 16 KiB per-key cap, and immutable marketplace packages).
-- Every table is strictly scoped by (tenant_id, owner_user_id, workspace_id) with
-- FORCED Row Level Security and least-privilege grants for aiagent_api / aiagent_ops.

CREATE TABLE agent.ui_workspace_config_head (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  config_revision bigint NOT NULL DEFAULT 1 CHECK (config_revision >= 1),
  revocation_epoch bigint NOT NULL DEFAULT 1 CHECK (revocation_epoch >= 1),
  active_snapshot_id uuid,
  lkg_snapshot_id uuid,
  host_policy_version text NOT NULL DEFAULT '2.0' CHECK (length(host_policy_version) BETWEEN 1 AND 64),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, owner_user_id, workspace_id),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);

CREATE TABLE agent.ui_extension_installations (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  extension_id text NOT NULL CHECK (length(extension_id) BETWEEN 1 AND 128),
  active_release_id uuid REFERENCES agent.ui_customization_releases(id) ON DELETE SET NULL,
  lkg_release_id uuid REFERENCES agent.ui_customization_releases(id) ON DELETE SET NULL,
  previous_release_id uuid REFERENCES agent.ui_customization_releases(id) ON DELETE SET NULL,
  package_kind text NOT NULL CHECK (package_kind IN ('client-theme','client-ui')),
  enabled boolean NOT NULL DEFAULT false,
  pinned_version text CHECK (pinned_version IS NULL OR length(pinned_version) BETWEEN 1 AND 64),
  auto_update_policy text NOT NULL DEFAULT 'manual' CHECK (auto_update_policy IN ('manual','patch_no_perm_increase')),
  install_source text NOT NULL DEFAULT 'studio' CHECK (install_source IN ('studio','marketplace','import','builtin')),
  source_provenance_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(source_provenance_json) = 'object'),
  user_settings_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(user_settings_json) = 'object'),
  quarantined boolean NOT NULL DEFAULT false,
  quarantine_reason text CHECK (quarantine_reason IS NULL OR length(quarantine_reason) <= 1000),
  crash_count integer NOT NULL DEFAULT 0 CHECK (crash_count >= 0),
  revision bigint NOT NULL DEFAULT 1 CHECK (revision >= 1),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, owner_user_id, workspace_id, extension_id),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);
CREATE INDEX ui_extension_installations_scope_enabled_idx
  ON agent.ui_extension_installations (tenant_id, owner_user_id, workspace_id, package_kind, enabled);

CREATE TABLE agent.ui_config_snapshots (
  id uuid PRIMARY KEY,
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  parent_revision bigint NOT NULL DEFAULT 0 CHECK (parent_revision >= 0),
  config_revision bigint NOT NULL CHECK (config_revision >= 1),
  snapshot_sha256 text NOT NULL CHECK (length(snapshot_sha256) = 64),
  theme_release_id uuid REFERENCES agent.ui_customization_releases(id) ON DELETE SET NULL,
  theme_sha256 text CHECK (theme_sha256 IS NULL OR length(theme_sha256) = 64),
  active_releases_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(active_releases_json) = 'array'),
  composition_plan_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(composition_plan_json) = 'object'),
  diagnostics_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(diagnostics_json) = 'array'),
  host_policy_version text NOT NULL DEFAULT '2.0' CHECK (length(host_policy_version) BETWEEN 1 AND 64),
  revocation_epoch bigint NOT NULL DEFAULT 1 CHECK (revocation_epoch >= 1),
  status text NOT NULL CHECK (status IN ('CANDIDATE','ACTIVE','LKG','ROLLED_BACK','REVOKED')),
  is_lkg boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now(),
  activated_at timestamptz,
  UNIQUE (tenant_id, owner_user_id, workspace_id, config_revision),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);
CREATE INDEX ui_config_snapshots_scope_idx
  ON agent.ui_config_snapshots (tenant_id, owner_user_id, workspace_id, config_revision DESC);

ALTER TABLE agent.ui_workspace_config_head
  ADD CONSTRAINT ui_workspace_config_head_active_snapshot_fk
    FOREIGN KEY (active_snapshot_id) REFERENCES agent.ui_config_snapshots(id) ON DELETE SET NULL,
  ADD CONSTRAINT ui_workspace_config_head_lkg_snapshot_fk
    FOREIGN KEY (lkg_snapshot_id) REFERENCES agent.ui_config_snapshots(id) ON DELETE SET NULL;

CREATE TABLE agent.ui_release_dependencies (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  release_id uuid NOT NULL REFERENCES agent.ui_customization_releases(id) ON DELETE CASCADE,
  depends_on_extension_id text NOT NULL CHECK (length(depends_on_extension_id) BETWEEN 1 AND 128),
  version_range text NOT NULL CHECK (length(version_range) BETWEEN 1 AND 128),
  optional boolean NOT NULL DEFAULT false,
  PRIMARY KEY (tenant_id, owner_user_id, workspace_id, release_id, depends_on_extension_id),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);
CREATE INDEX ui_release_dependencies_reverse_idx
  ON agent.ui_release_dependencies (tenant_id, owner_user_id, workspace_id, depends_on_extension_id);

CREATE TABLE agent.ui_device_sync_state (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  device_id text NOT NULL CHECK (length(device_id) BETWEEN 1 AND 128),
  platform text NOT NULL CHECK (platform IN ('windows','web','android','ios')),
  applied_snapshot_id uuid REFERENCES agent.ui_config_snapshots(id) ON DELETE SET NULL,
  applied_config_revision bigint NOT NULL DEFAULT 0 CHECK (applied_config_revision >= 0),
  applied_revocation_epoch bigint NOT NULL DEFAULT 0 CHECK (applied_revocation_epoch >= 0),
  safe_mode_active boolean NOT NULL DEFAULT false,
  device_overrides_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(device_overrides_json) = 'object'),
  last_synced_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, owner_user_id, workspace_id, device_id),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);

CREATE TABLE agent.ui_extension_storage (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  extension_id text NOT NULL CHECK (length(extension_id) BETWEEN 1 AND 128),
  storage_key text NOT NULL CHECK (length(storage_key) BETWEEN 1 AND 128),
  value_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (octet_length(value_json::text) <= 16384),
  revision bigint NOT NULL DEFAULT 1 CHECK (revision >= 1),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, owner_user_id, workspace_id, extension_id, storage_key),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);

CREATE TABLE agent.ui_extension_marketplace_packages (
  id uuid PRIMARY KEY,
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  extension_id text NOT NULL CHECK (length(extension_id) BETWEEN 1 AND 128),
  version text NOT NULL CHECK (length(version) BETWEEN 1 AND 64),
  package_kind text NOT NULL CHECK (package_kind IN ('client-theme','client-ui')),
  visibility text NOT NULL DEFAULT 'private' CHECK (visibility IN ('private','workspace','curated')),
  publisher text NOT NULL CHECK (length(publisher) BETWEEN 1 AND 256),
  license text NOT NULL DEFAULT 'UNLICENSED' CHECK (length(license) BETWEEN 1 AND 128),
  provenance_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(provenance_json) = 'object'),
  manifest_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(manifest_json) = 'object'),
  artifact_sha256 text NOT NULL CHECK (length(artifact_sha256) = 64),
  published_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, owner_user_id, workspace_id, extension_id, version),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);
CREATE INDEX ui_extension_marketplace_packages_scope_idx
  ON agent.ui_extension_marketplace_packages (tenant_id, owner_user_id, workspace_id, package_kind, published_at DESC);

CREATE TABLE agent.ui_capability_runtime_guard (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  guard_kind text NOT NULL CHECK (guard_kind IN ('rate_limit','idempotency')),
  guard_key text NOT NULL CHECK (length(guard_key) BETWEEN 1 AND 256),
  payload_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(payload_json) = 'object' AND octet_length(payload_json::text) <= 65536),
  expires_at timestamptz NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, owner_user_id, workspace_id, guard_kind, guard_key),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);
CREATE INDEX ui_capability_runtime_guard_expires_idx
  ON agent.ui_capability_runtime_guard (tenant_id, owner_user_id, workspace_id, guard_kind, expires_at);

-- Data preservation & backfill from 0064 legacy installs
INSERT INTO agent.ui_workspace_config_head (
  tenant_id,
  owner_user_id,
  workspace_id,
  config_revision,
  revocation_epoch,
  updated_at
)
SELECT
  tenant_id,
  owner_user_id,
  workspace_id,
  GREATEST(MAX(revision), 1),
  GREATEST(MAX(revocation_epoch), 1),
  MAX(updated_at)
FROM agent.ui_customization_installs
GROUP BY tenant_id, owner_user_id, workspace_id
ON CONFLICT (tenant_id, owner_user_id, workspace_id) DO NOTHING;

INSERT INTO agent.ui_extension_installations (
  tenant_id,
  owner_user_id,
  workspace_id,
  extension_id,
  active_release_id,
  lkg_release_id,
  previous_release_id,
  package_kind,
  enabled,
  quarantined,
  quarantine_reason,
  crash_count,
  revision,
  updated_at
)
SELECT
  i.tenant_id,
  i.owner_user_id,
  i.workspace_id,
  r.extension_id,
  i.active_release_id,
  i.lkg_release_id,
  i.previous_release_id,
  i.package_kind,
  (i.active_release_id IS NOT NULL),
  (r.status = 'QUARANTINED'),
  r.quarantine_reason,
  r.crash_count,
  i.revision,
  i.updated_at
FROM agent.ui_customization_installs i
JOIN agent.ui_customization_releases r
  ON r.id = COALESCE(i.active_release_id, i.lkg_release_id, i.previous_release_id)
 AND r.tenant_id = i.tenant_id
 AND r.owner_user_id = i.owner_user_id
 AND r.workspace_id = i.workspace_id
ON CONFLICT (tenant_id, owner_user_id, workspace_id, extension_id) DO NOTHING;

REVOKE ALL ON
  agent.ui_workspace_config_head,
  agent.ui_extension_installations,
  agent.ui_config_snapshots,
  agent.ui_release_dependencies,
  agent.ui_device_sync_state,
  agent.ui_extension_storage,
  agent.ui_extension_marketplace_packages,
  agent.ui_capability_runtime_guard
FROM PUBLIC;

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'ui_workspace_config_head',
    'ui_extension_installations',
    'ui_config_snapshots',
    'ui_release_dependencies',
    'ui_device_sync_state',
    'ui_extension_storage',
    'ui_extension_marketplace_packages',
    'ui_capability_runtime_guard'
  ] LOOP
    EXECUTE format('ALTER TABLE agent.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE agent.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format(
      'CREATE POLICY ui_customization_v2_tenant_isolation ON agent.%I TO aiagent_api '
      'USING (tenant_id = nullif(current_setting(''aiagent.tenant_id'', true), '''')::uuid '
      'AND nullif(current_setting(''aiagent.owner_user_id'', true), '''')::uuid IS NOT NULL '
      'AND owner_user_id = nullif(current_setting(''aiagent.owner_user_id'', true), '''')::uuid) '
      'WITH CHECK (tenant_id = nullif(current_setting(''aiagent.tenant_id'', true), '''')::uuid '
      'AND nullif(current_setting(''aiagent.owner_user_id'', true), '''')::uuid IS NOT NULL '
      'AND owner_user_id = nullif(current_setting(''aiagent.owner_user_id'', true), '''')::uuid)',
      t
    );
    EXECUTE format(
      'CREATE POLICY ui_customization_v2_ops_read ON agent.%I FOR SELECT TO aiagent_ops USING (true)',
      t
    );
  END LOOP;
END $$;

GRANT SELECT, INSERT, UPDATE, DELETE ON
  agent.ui_workspace_config_head,
  agent.ui_extension_installations,
  agent.ui_config_snapshots,
  agent.ui_release_dependencies,
  agent.ui_device_sync_state,
  agent.ui_extension_storage,
  agent.ui_extension_marketplace_packages,
  agent.ui_capability_runtime_guard
TO aiagent_api;

GRANT SELECT ON
  agent.ui_workspace_config_head,
  agent.ui_extension_installations,
  agent.ui_config_snapshots,
  agent.ui_release_dependencies,
  agent.ui_device_sync_state,
  agent.ui_extension_storage,
  agent.ui_extension_marketplace_packages,
  agent.ui_capability_runtime_guard
TO aiagent_ops;
