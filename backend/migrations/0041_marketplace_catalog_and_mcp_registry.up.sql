-- 0041_marketplace_catalog_and_mcp_registry: MCP registered provider catalog,
-- marketplace async job receipts, audit events, and Sentinel marketplace egress nonces.
-- Tenant/owner/workspace RLS is FORCED on every user-scoped table.

CREATE TABLE agent.mcp_registered_providers (
  id uuid NOT NULL,
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  provider_id text NOT NULL CHECK (provider_id ~ '^[a-z][a-z0-9_-]{2,63}$'),
  display_name text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 128),
  source_kind text NOT NULL CHECK (source_kind IN ('official_mcp_registry','manual','connector_linked')),
  catalog_identity text CHECK (catalog_identity IS NULL OR length(catalog_identity) BETWEEN 1 AND 256),
  source_url text CHECK (source_url IS NULL OR length(source_url) BETWEEN 8 AND 2048),
  endpoint_url text NOT NULL CHECK (length(endpoint_url) BETWEEN 8 AND 2048),
  endpoint_fingerprint char(32) NOT NULL CHECK (endpoint_fingerprint ~ '^[0-9a-f]{32}$'),
  transport text NOT NULL DEFAULT 'streamable_http' CHECK (transport = 'streamable_http'),
  pinned_version text NOT NULL CHECK (length(pinned_version) BETWEEN 1 AND 128 AND lower(pinned_version) <> 'latest'),
  manifest_digest char(64) NOT NULL CHECK (manifest_digest ~ '^[0-9a-f]{64}$'),
  schema_digest char(64) NOT NULL CHECK (schema_digest ~ '^[0-9a-f]{64}$'),
  manifest_json jsonb NOT NULL CHECK (jsonb_typeof(manifest_json) = 'object'),
  allowed_tools text[] NOT NULL DEFAULT '{}'::text[],
  vetting_status text NOT NULL DEFAULT 'pending' CHECK (vetting_status IN ('pending','vetted','rejected','quarantined')),
  approval_status text NOT NULL DEFAULT 'pending' CHECK (approval_status IN ('pending','approved','rejected','revoked')),
  approved_by_user_id uuid,
  approved_by_role text CHECK (approved_by_role IS NULL OR approved_by_role IN ('human_admin','owner')),
  approved_at timestamptz,
  approval_digest char(64) CHECK (approval_digest IS NULL OR approval_digest ~ '^[0-9a-f]{64}$'),
  desired_state text NOT NULL DEFAULT 'disabled' CHECK (desired_state IN ('disabled','enabled')),
  effective_state text NOT NULL DEFAULT 'registered_disabled' CHECK (
    effective_state IN ('registered_disabled','enabled','disabled','revoked','quarantined','auth_required')
  ),
  auth_mode text NOT NULL DEFAULT 'none' CHECK (auth_mode IN ('none','bearer','api_key_header','oauth2')),
  connector_provider_id text CHECK (
    connector_provider_id IS NULL OR connector_provider_id ~ '^[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*$'
  ),
  credential_binding_ref text CHECK (credential_binding_ref IS NULL OR length(credential_binding_ref) BETWEEN 1 AND 256),
  credential_version integer NOT NULL DEFAULT 1 CHECK (credential_version >= 1),
  policy_revision integer NOT NULL DEFAULT 1 CHECK (policy_revision >= 1),
  record_version integer NOT NULL DEFAULT 1 CHECK (record_version >= 1),
  revocation_epoch integer NOT NULL DEFAULT 0 CHECK (revocation_epoch >= 0),
  generation bigint NOT NULL DEFAULT 0 CHECK (generation >= 0),
  revoked_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, owner_user_id, provider_id),
  UNIQUE (tenant_id, id),
  CHECK ((effective_state = 'revoked') = (revoked_at IS NOT NULL)),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);
CREATE INDEX mcp_registered_providers_ws_idx
  ON agent.mcp_registered_providers (tenant_id, owner_user_id, workspace_id, effective_state);

CREATE TABLE agent.mcp_provider_audit_events (
  id bigserial PRIMARY KEY,
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  actor_user_id uuid NOT NULL,
  provider_id text NOT NULL,
  action text NOT NULL,
  record_version integer NOT NULL CHECK (record_version >= 0),
  revocation_epoch integer NOT NULL CHECK (revocation_epoch >= 0),
  detail jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(detail) = 'object'),
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX mcp_provider_audit_lookup_idx
  ON agent.mcp_provider_audit_events (tenant_id, owner_user_id, provider_id, created_at DESC);

CREATE TABLE agent.marketplace_jobs (
  id uuid PRIMARY KEY,
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  kind text NOT NULL CHECK (kind IN ('skill_ingest','skill_install','skill_update','mcp_register','mcp_discover')),
  status text NOT NULL CHECK (status IN ('queued','running','succeeded','failed','cancelled')),
  idempotency_key text NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 128),
  request_sha256 char(64) NOT NULL CHECK (request_sha256 ~ '^[0-9a-f]{64}$'),
  target_ref text NOT NULL CHECK (length(target_ref) BETWEEN 1 AND 512),
  progress_pct integer NOT NULL DEFAULT 0 CHECK (progress_pct BETWEEN 0 AND 100),
  result_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(result_json) = 'object'),
  error_code text,
  error_detail text,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, owner_user_id, idempotency_key),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);
CREATE INDEX marketplace_jobs_owner_idx
  ON agent.marketplace_jobs (tenant_id, owner_user_id, created_at DESC);

CREATE TABLE agent.marketplace_egress_nonces (
  nonce text PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES agent.tenants(id) ON DELETE CASCADE,
  user_id uuid NOT NULL,
  expires_at timestamptz NOT NULL,
  consumed_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX marketplace_egress_nonces_expires_idx ON agent.marketplace_egress_nonces (expires_at);

REVOKE ALL ON agent.mcp_registered_providers, agent.mcp_provider_audit_events,
  agent.marketplace_jobs, agent.marketplace_egress_nonces FROM PUBLIC;

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['mcp_registered_providers','mcp_provider_audit_events','marketplace_jobs'] LOOP
    EXECUTE format('ALTER TABLE agent.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE agent.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format(
      'CREATE POLICY marketplace_tenant_isolation ON agent.%I TO aiagent_api, aiagent_tool_gateway, aiagent_model_gateway, aiagent_runtime '
      'USING (tenant_id = nullif(current_setting(''aiagent.tenant_id'', true), '''')::uuid '
      'AND (nullif(current_setting(''aiagent.owner_user_id'', true), '''') IS NULL '
      'OR owner_user_id = nullif(current_setting(''aiagent.owner_user_id'', true), '''')::uuid)) '
      'WITH CHECK (tenant_id = nullif(current_setting(''aiagent.tenant_id'', true), '''')::uuid '
      'AND (nullif(current_setting(''aiagent.owner_user_id'', true), '''') IS NULL '
      'OR owner_user_id = nullif(current_setting(''aiagent.owner_user_id'', true), '''')::uuid))',
      t
    );
    EXECUTE format(
      'CREATE POLICY marketplace_ops_read ON agent.%I FOR SELECT TO aiagent_ops, aiagent_sentinel USING (true)',
      t
    );
  END LOOP;
END $$;

ALTER TABLE agent.marketplace_egress_nonces ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.marketplace_egress_nonces FORCE ROW LEVEL SECURITY;
CREATE POLICY marketplace_egress_nonces_sentinel_all ON agent.marketplace_egress_nonces
  FOR ALL TO aiagent_sentinel USING (true) WITH CHECK (true);

GRANT SELECT, INSERT, UPDATE ON agent.mcp_registered_providers, agent.marketplace_jobs TO aiagent_api;
GRANT SELECT, INSERT ON agent.mcp_provider_audit_events TO aiagent_api;
GRANT SELECT ON agent.mcp_registered_providers TO aiagent_tool_gateway, aiagent_model_gateway, aiagent_runtime, aiagent_sentinel, aiagent_ops;
GRANT SELECT ON agent.mcp_provider_audit_events, agent.marketplace_jobs TO aiagent_ops;
GRANT USAGE, SELECT ON SEQUENCE agent.mcp_provider_audit_events_id_seq TO aiagent_api;
GRANT SELECT, INSERT, DELETE ON agent.marketplace_egress_nonces TO aiagent_sentinel;
