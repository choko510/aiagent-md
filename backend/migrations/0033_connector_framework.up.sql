-- 0033_connector_framework (PROVISIONAL): AI-05 Connector Framework lifecycle, connection state,
-- AEAD-sealed credential refs (NEVER plaintext tokens/cookies!), and single-use OAuth PKCE state.
-- Renumber if merged behind another branch claiming 0033.

CREATE TABLE agent.connector_manifests (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  provider_id text NOT NULL CHECK (provider_id ~ '^[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*$'),
  version text NOT NULL CHECK (version ~ '^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)$'),
  manifest_digest char(64) NOT NULL CHECK (manifest_digest ~ '^[0-9a-f]{64}$'),
  manifest_json jsonb NOT NULL CHECK (jsonb_typeof(manifest_json) = 'object'),
  stage text NOT NULL DEFAULT 'staged' CHECK (
    stage IN ('staged','reviewed','activated','published','disabled','revoked','quarantined')
  ),
  activation_revision integer NOT NULL DEFAULT 0 CHECK (activation_revision >= 0),
  revocation_epoch integer NOT NULL DEFAULT 0 CHECK (revocation_epoch >= 0),
  tos_approved boolean NOT NULL DEFAULT true,
  compliance_expires_at timestamptz NOT NULL,
  reviewed_by text CHECK (reviewed_by IS NULL OR length(reviewed_by) BETWEEN 1 AND 128),
  reviewed_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, owner_user_id, workspace_id, provider_id, version),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE CASCADE
);
CREATE INDEX connector_manifests_lookup_idx
  ON agent.connector_manifests (tenant_id, owner_user_id, workspace_id, provider_id, stage);

CREATE TABLE agent.connector_credential_refs (
  tenant_id uuid NOT NULL,
  credential_ref text NOT NULL CHECK (length(credential_ref) BETWEEN 1 AND 128),
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  provider_id text NOT NULL CHECK (provider_id ~ '^[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*$'),
  credential_type text NOT NULL CHECK (credential_type IN ('api_key','oauth2','session_ref')),
  bound_origin text NOT NULL CHECK (length(bound_origin) BETWEEN 8 AND 512),
  granted_scopes text[] NOT NULL CHECK (cardinality(granted_scopes) >= 1),
  secret_version integer NOT NULL DEFAULT 1 CHECK (secret_version >= 1),
  key_version text NOT NULL CHECK (length(key_version) BETWEEN 1 AND 64),
  sealed_nonce bytea,
  sealed_ciphertext bytea,
  state text NOT NULL DEFAULT 'ACTIVE' CHECK (state IN ('ACTIVE','ROTATING','AUTH_REQUIRED','REVOKED')),
  expires_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  revoked_at timestamptz,
  PRIMARY KEY (tenant_id, credential_ref),
  CHECK ((state = 'REVOKED') = (revoked_at IS NOT NULL)),
  CHECK (state = 'REVOKED' OR (sealed_nonce IS NOT NULL AND sealed_ciphertext IS NOT NULL)),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE CASCADE
);
CREATE INDEX connector_cred_refs_owner_idx
  ON agent.connector_credential_refs (tenant_id, owner_user_id, workspace_id, provider_id);

CREATE TABLE agent.connector_connections (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  provider_id text NOT NULL CHECK (provider_id ~ '^[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*$'),
  credential_ref text,
  credential_type text NOT NULL CHECK (credential_type IN ('none','api_key','oauth2','session_ref')),
  bound_origin text NOT NULL CHECK (length(bound_origin) BETWEEN 8 AND 512),
  granted_scopes text[] NOT NULL DEFAULT '{}'::text[],
  status text NOT NULL DEFAULT 'disconnected' CHECK (
    status IN ('disconnected','active','auth_required','revoked','unavailable','unhealthy')
  ),
  enabled boolean NOT NULL DEFAULT true,
  last_error_code text CHECK (last_error_code IS NULL OR length(last_error_code) BETWEEN 1 AND 128),
  last_health_at timestamptz,
  last_observed_at timestamptz,
  version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  revoked_at timestamptz,
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, owner_user_id, workspace_id, provider_id),
  FOREIGN KEY (tenant_id, credential_ref)
    REFERENCES agent.connector_credential_refs (tenant_id, credential_ref),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE CASCADE
);
CREATE INDEX connector_connections_owner_idx
  ON agent.connector_connections (tenant_id, owner_user_id, workspace_id, status);

CREATE TABLE agent.connector_oauth_states (
  tenant_id uuid NOT NULL,
  state_token_sha256 char(64) NOT NULL CHECK (state_token_sha256 ~ '^[0-9a-f]{64}$'),
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  provider_id text NOT NULL CHECK (provider_id ~ '^[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*$'),
  redirect_uri text NOT NULL CHECK (length(redirect_uri) BETWEEN 8 AND 512),
  requested_scopes text[] NOT NULL CHECK (cardinality(requested_scopes) >= 1),
  code_challenge text NOT NULL CHECK (length(code_challenge) BETWEEN 43 AND 128),
  code_challenge_method text NOT NULL CHECK (code_challenge_method = 'S256'),
  sealed_verifier_nonce bytea NOT NULL,
  sealed_verifier_ciphertext bytea NOT NULL,
  key_version text NOT NULL CHECK (length(key_version) BETWEEN 1 AND 64),
  expires_at timestamptz NOT NULL,
  consumed_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, state_token_sha256),
  CHECK (expires_at > created_at),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE CASCADE
);

REVOKE ALL ON agent.connector_manifests, agent.connector_credential_refs,
  agent.connector_connections, agent.connector_oauth_states FROM PUBLIC;

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'connector_manifests',
    'connector_credential_refs',
    'connector_connections',
    'connector_oauth_states'
  ] LOOP
    EXECUTE format('ALTER TABLE agent.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE agent.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format(
      'CREATE POLICY connector_tenant_isolation ON agent.%I TO aiagent_api, aiagent_tool_gateway, aiagent_model_gateway '
      'USING (tenant_id = nullif(current_setting(''aiagent.tenant_id'', true), '''')::uuid '
      'AND (nullif(current_setting(''aiagent.owner_user_id'', true), '''') IS NULL '
      'OR owner_user_id = nullif(current_setting(''aiagent.owner_user_id'', true), '''')::uuid)) '
      'WITH CHECK (tenant_id = nullif(current_setting(''aiagent.tenant_id'', true), '''')::uuid '
      'AND (nullif(current_setting(''aiagent.owner_user_id'', true), '''') IS NULL '
      'OR owner_user_id = nullif(current_setting(''aiagent.owner_user_id'', true), '''')::uuid))',
      t
    );
    EXECUTE format('CREATE POLICY connector_ops_read ON agent.%I FOR SELECT TO aiagent_ops USING (true)', t);
  END LOOP;
END $$;

GRANT SELECT, INSERT, UPDATE ON agent.connector_manifests, agent.connector_credential_refs,
  agent.connector_connections, agent.connector_oauth_states TO aiagent_api;
GRANT SELECT ON agent.connector_manifests TO aiagent_tool_gateway, aiagent_model_gateway;
GRANT SELECT, UPDATE ON agent.connector_connections, agent.connector_credential_refs TO aiagent_tool_gateway;
GRANT SELECT ON agent.connector_connections TO aiagent_model_gateway;
GRANT SELECT ON agent.connector_manifests, agent.connector_credential_refs,
  agent.connector_connections, agent.connector_oauth_states TO aiagent_ops;
