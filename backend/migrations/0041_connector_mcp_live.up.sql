-- 0041_connector_mcp_live: Sentinel connector control nonces & authoritative read grants,
-- plus AEAD-encrypted MCP credential refs (AI-03).

CREATE TABLE agent.connector_control_nonces (
  nonce text PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES agent.tenants(id) ON DELETE CASCADE,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  provider_id text NOT NULL,
  operation text NOT NULL CHECK (operation IN ('oauth_exchange', 'oauth_refresh', 'connection_test')),
  expires_at timestamptz NOT NULL,
  consumed_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX connector_control_nonces_expires_idx ON agent.connector_control_nonces (expires_at);
ALTER TABLE agent.connector_control_nonces ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.connector_control_nonces FORCE ROW LEVEL SECURITY;
REVOKE ALL ON agent.connector_control_nonces FROM PUBLIC;
CREATE POLICY connector_control_nonces_sentinel_all ON agent.connector_control_nonces
  FOR ALL TO aiagent_sentinel USING (true) WITH CHECK (true);
CREATE POLICY connector_control_nonces_ops_read ON agent.connector_control_nonces
  FOR SELECT TO aiagent_ops USING (true);
GRANT SELECT, INSERT, DELETE ON agent.connector_control_nonces TO aiagent_sentinel;
GRANT SELECT ON agent.connector_control_nonces TO aiagent_ops;

-- Authoritative Sentinel read access on connector manifests, connections, and OAuth states (never credential_refs).
CREATE POLICY connector_sentinel_read ON agent.connector_manifests
  FOR SELECT TO aiagent_sentinel USING (true);
CREATE POLICY connector_sentinel_read ON agent.connector_connections
  FOR SELECT TO aiagent_sentinel USING (true);
CREATE POLICY connector_sentinel_read ON agent.connector_oauth_states
  FOR SELECT TO aiagent_sentinel USING (true);
GRANT SELECT ON agent.connector_manifests, agent.connector_connections, agent.connector_oauth_states
  TO aiagent_sentinel;

-- AEAD-encrypted MCP provider credential refs (NEVER plaintext tokens/secrets).
CREATE TABLE agent.mcp_credential_refs (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  credential_binding_ref text NOT NULL CHECK (length(credential_binding_ref) BETWEEN 1 AND 256),
  provider_id text NOT NULL CHECK (provider_id ~ '^[a-z][a-z0-9_-]{2,63}$'),
  auth_mode text NOT NULL CHECK (auth_mode IN ('bearer', 'api_key_header')),
  header_name text NOT NULL CHECK (length(header_name) BETWEEN 1 AND 64),
  bound_origin text NOT NULL CHECK (length(bound_origin) BETWEEN 8 AND 512),
  credential_version integer NOT NULL DEFAULT 1 CHECK (credential_version >= 1),
  key_version text NOT NULL CHECK (length(key_version) BETWEEN 1 AND 64),
  sealed_nonce bytea,
  sealed_ciphertext bytea,
  state text NOT NULL DEFAULT 'ACTIVE' CHECK (state IN ('ACTIVE', 'REVOKED')),
  expires_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  revoked_at timestamptz,
  PRIMARY KEY (tenant_id, owner_user_id, credential_binding_ref),
  UNIQUE (tenant_id, owner_user_id, provider_id, credential_binding_ref),
  CHECK ((state = 'REVOKED') = (revoked_at IS NOT NULL)),
  CHECK (state = 'REVOKED' OR (sealed_nonce IS NOT NULL AND sealed_ciphertext IS NOT NULL)),
  FOREIGN KEY (tenant_id, owner_user_id) REFERENCES agent.tenant_memberships(tenant_id, user_id) ON DELETE RESTRICT
);
CREATE INDEX mcp_credential_refs_provider_idx
  ON agent.mcp_credential_refs (tenant_id, owner_user_id, provider_id);

REVOKE ALL ON agent.mcp_credential_refs FROM PUBLIC;
ALTER TABLE agent.mcp_credential_refs ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.mcp_credential_refs FORCE ROW LEVEL SECURITY;

CREATE POLICY mcp_credential_refs_scope ON agent.mcp_credential_refs
  TO aiagent_api, aiagent_tool_gateway
  USING (
    tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid
    AND (
      nullif(current_setting('aiagent.owner_user_id', true), '') IS NULL
      OR owner_user_id = nullif(current_setting('aiagent.owner_user_id', true), '')::uuid
    )
  )
  WITH CHECK (
    tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid
    AND (
      nullif(current_setting('aiagent.owner_user_id', true), '') IS NULL
      OR owner_user_id = nullif(current_setting('aiagent.owner_user_id', true), '')::uuid
    )
  );
CREATE POLICY mcp_credential_refs_ops_read ON agent.mcp_credential_refs
  FOR SELECT TO aiagent_ops USING (true);

GRANT SELECT, INSERT, UPDATE ON agent.mcp_credential_refs TO aiagent_api;
GRANT SELECT, UPDATE ON agent.mcp_credential_refs TO aiagent_tool_gateway;
GRANT SELECT ON agent.mcp_credential_refs TO aiagent_ops;
