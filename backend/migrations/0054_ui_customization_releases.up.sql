-- 0054_ui_customization_releases: Additive AI Customization Studio drafts, releases,
-- workspace install slots, and revocation epoch fence (Tier 0 / Tier 1 only; WASM disabled).
-- Every table is strictly scoped by (tenant_id, owner_user_id, workspace_id) with
-- FORCED Row Level Security and least-privilege grants for aiagent_api / aiagent_ops.

CREATE TABLE agent.ui_customization_drafts (
  id uuid PRIMARY KEY,
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  package_kind text NOT NULL CHECK (package_kind IN ('client-theme','client-ui','ephemeral-reply')),
  target_scope text NOT NULL DEFAULT 'workspace' CHECK (length(target_scope) BETWEEN 1 AND 128),
  prompt_text text NOT NULL CHECK (length(prompt_text) BETWEEN 1 AND 8000),
  status text NOT NULL DEFAULT 'DRAFT' CHECK (status IN ('DRAFT','VALIDATING','REJECTED','PREVIEW_READY')),
  repair_attempts integer NOT NULL DEFAULT 0 CHECK (repair_attempts >= 0 AND repair_attempts <= 3),
  error_log_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(error_log_json) = 'array'),
  candidate_artifact_json jsonb CHECK (candidate_artifact_json IS NULL OR jsonb_typeof(candidate_artifact_json) = 'object'),
  capability_requests_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(capability_requests_json) = 'array'),
  artifact_sha256 text CHECK (artifact_sha256 IS NULL OR length(artifact_sha256) = 64),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);
CREATE INDEX ui_customization_drafts_scope_idx
  ON agent.ui_customization_drafts (tenant_id, owner_user_id, workspace_id, created_at DESC);

CREATE TABLE agent.ui_customization_releases (
  id uuid PRIMARY KEY,
  draft_id uuid REFERENCES agent.ui_customization_drafts(id) ON DELETE SET NULL,
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  package_kind text NOT NULL CHECK (package_kind IN ('client-theme','client-ui')),
  extension_id text NOT NULL CHECK (length(extension_id) BETWEEN 1 AND 128),
  version text NOT NULL CHECK (length(version) BETWEEN 1 AND 64),
  title text NOT NULL CHECK (length(title) BETWEEN 1 AND 256),
  status text NOT NULL CHECK (
    status IN (
      'DRAFT',
      'VALIDATING',
      'REJECTED',
      'PREVIEW_READY',
      'USER_APPROVED',
      'INSTALLED_DISABLED',
      'ACTIVE',
      'DISABLED',
      'QUARANTINED',
      'REVOKED'
    )
  ),
  artifact_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(artifact_json) = 'object'),
  artifact_sha256 text CHECK (artifact_sha256 IS NULL OR length(artifact_sha256) = 64),
  requested_capabilities_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(requested_capabilities_json) = 'array'),
  approved_capabilities_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(approved_capabilities_json) = 'array'),
  is_lkg boolean NOT NULL DEFAULT false,
  crash_count integer NOT NULL DEFAULT 0 CHECK (crash_count >= 0),
  quarantine_reason text CHECK (quarantine_reason IS NULL OR length(quarantine_reason) <= 1000),
  revocation_epoch bigint NOT NULL DEFAULT 0 CHECK (revocation_epoch >= 0),
  approved_at timestamptz,
  activated_at timestamptz,
  revoked_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);
CREATE INDEX ui_customization_releases_scope_idx
  ON agent.ui_customization_releases (tenant_id, owner_user_id, workspace_id, package_kind, updated_at DESC);
CREATE INDEX ui_customization_releases_ext_idx
  ON agent.ui_customization_releases (tenant_id, owner_user_id, workspace_id, extension_id, version);

CREATE TABLE agent.ui_customization_installs (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  package_kind text NOT NULL CHECK (package_kind IN ('client-theme','client-ui')),
  active_release_id uuid REFERENCES agent.ui_customization_releases(id) ON DELETE SET NULL,
  lkg_release_id uuid REFERENCES agent.ui_customization_releases(id) ON DELETE SET NULL,
  previous_release_id uuid REFERENCES agent.ui_customization_releases(id) ON DELETE SET NULL,
  revocation_epoch bigint NOT NULL DEFAULT 1 CHECK (revocation_epoch >= 1),
  revision bigint NOT NULL DEFAULT 1 CHECK (revision >= 1),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, owner_user_id, workspace_id, package_kind),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);

CREATE TABLE agent.ui_customization_revocations (
  id uuid PRIMARY KEY,
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  release_id uuid NOT NULL REFERENCES agent.ui_customization_releases(id) ON DELETE CASCADE,
  revocation_epoch bigint NOT NULL CHECK (revocation_epoch >= 1),
  reason text NOT NULL DEFAULT '' CHECK (length(reason) <= 1000),
  created_at timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);
CREATE INDEX ui_customization_revocations_scope_idx
  ON agent.ui_customization_revocations (tenant_id, owner_user_id, workspace_id, revocation_epoch DESC);

REVOKE ALL ON agent.ui_customization_drafts, agent.ui_customization_releases,
  agent.ui_customization_installs, agent.ui_customization_revocations FROM PUBLIC;

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'ui_customization_drafts',
    'ui_customization_releases',
    'ui_customization_installs',
    'ui_customization_revocations'
  ] LOOP
    EXECUTE format('ALTER TABLE agent.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE agent.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format(
      'CREATE POLICY ui_customization_tenant_isolation ON agent.%I TO aiagent_api '
      'USING (tenant_id = nullif(current_setting(''aiagent.tenant_id'', true), '''')::uuid '
      'AND nullif(current_setting(''aiagent.owner_user_id'', true), '''')::uuid IS NOT NULL '
      'AND owner_user_id = nullif(current_setting(''aiagent.owner_user_id'', true), '''')::uuid) '
      'WITH CHECK (tenant_id = nullif(current_setting(''aiagent.tenant_id'', true), '''')::uuid '
      'AND nullif(current_setting(''aiagent.owner_user_id'', true), '''')::uuid IS NOT NULL '
      'AND owner_user_id = nullif(current_setting(''aiagent.owner_user_id'', true), '''')::uuid)',
      t
    );
    EXECUTE format(
      'CREATE POLICY ui_customization_ops_read ON agent.%I FOR SELECT TO aiagent_ops USING (true)',
      t
    );
  END LOOP;
END $$;

GRANT SELECT, INSERT, UPDATE, DELETE ON agent.ui_customization_drafts, agent.ui_customization_releases,
  agent.ui_customization_installs, agent.ui_customization_revocations TO aiagent_api;
GRANT SELECT ON agent.ui_customization_drafts, agent.ui_customization_releases,
  agent.ui_customization_installs, agent.ui_customization_revocations TO aiagent_ops;
