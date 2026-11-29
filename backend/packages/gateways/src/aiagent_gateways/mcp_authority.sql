-- Standalone authority schema for the MCP adapter slice.
-- This file is applied by tests and by an explicit bootstrap while migration numbering
-- is owned by the integration PR. It is NOT a numbered migration and creates no tables
-- used by a production process until the Tool Gateway wiring is enabled.
CREATE TABLE IF NOT EXISTS agent.mcp_run_authority (
  run_id uuid PRIMARY KEY,
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  task_id uuid NOT NULL,
  lease_epoch bigint NOT NULL CHECK (lease_epoch >= 0),
  goal_revision bigint NOT NULL CHECK (goal_revision >= 0),
  restore_incarnation bigint NOT NULL DEFAULT 0 CHECK (restore_incarnation >= 0),
  state text NOT NULL CHECK (state IN ('ACTIVE','REVOKED','TERMINAL')),
  revision bigint NOT NULL DEFAULT 1,
  revoked_reason text,
  admitted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
ALTER TABLE agent.mcp_run_authority ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS mcp_run_authority_scope ON agent.mcp_run_authority;
CREATE POLICY mcp_run_authority_scope ON agent.mcp_run_authority TO aiagent_api, aiagent_runtime, aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
DROP POLICY IF EXISTS mcp_run_authority_ops ON agent.mcp_run_authority;
CREATE POLICY mcp_run_authority_ops ON agent.mcp_run_authority FOR SELECT TO aiagent_ops, aiagent_sentinel, aiagent_model_gateway USING (true);
GRANT SELECT ON agent.mcp_run_authority TO aiagent_api, aiagent_runtime, aiagent_ops, aiagent_sentinel, aiagent_model_gateway;
GRANT SELECT, INSERT, UPDATE ON agent.mcp_run_authority TO aiagent_tool_gateway;

CREATE TABLE IF NOT EXISTS agent.mcp_provider_state (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  provider_id text NOT NULL,
  generation bigint NOT NULL CHECK (generation >= 1),
  config_epoch bigint NOT NULL CHECK (config_epoch >= 0),
  invalidation_epoch bigint NOT NULL CHECK (invalidation_epoch >= 0),
  surface_digest text NOT NULL,
  endpoint_fingerprint text NOT NULL,
  credential_version integer NOT NULL CHECK (credential_version >= 1),
  policy_revision integer NOT NULL CHECK (policy_revision >= 1),
  protocol_revision text NOT NULL,
  snapshot jsonb NOT NULL CHECK (jsonb_typeof(snapshot) = 'object'),
  expires_at timestamptz NOT NULL,
  revoked boolean NOT NULL DEFAULT false,
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, owner_user_id, provider_id)
);
ALTER TABLE agent.mcp_provider_state ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS mcp_provider_state_scope ON agent.mcp_provider_state;
CREATE POLICY mcp_provider_state_scope ON agent.mcp_provider_state TO aiagent_api, aiagent_runtime, aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
DROP POLICY IF EXISTS mcp_provider_state_ops ON agent.mcp_provider_state;
CREATE POLICY mcp_provider_state_ops ON agent.mcp_provider_state FOR SELECT TO aiagent_ops, aiagent_sentinel, aiagent_model_gateway USING (true);
GRANT SELECT ON agent.mcp_provider_state TO aiagent_api, aiagent_runtime, aiagent_ops, aiagent_sentinel, aiagent_model_gateway;
GRANT SELECT, INSERT, UPDATE ON agent.mcp_provider_state TO aiagent_tool_gateway;

CREATE TABLE IF NOT EXISTS agent.mcp_snapshot_history (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  provider_id text NOT NULL,
  generation bigint NOT NULL CHECK (generation >= 1),
  snapshot jsonb NOT NULL CHECK (jsonb_typeof(snapshot) = 'object'),
  published_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, owner_user_id, provider_id, generation)
);
ALTER TABLE agent.mcp_snapshot_history ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS mcp_snapshot_history_scope ON agent.mcp_snapshot_history;
CREATE POLICY mcp_snapshot_history_scope ON agent.mcp_snapshot_history TO aiagent_api, aiagent_runtime, aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
DROP POLICY IF EXISTS mcp_snapshot_history_ops ON agent.mcp_snapshot_history;
CREATE POLICY mcp_snapshot_history_ops ON agent.mcp_snapshot_history FOR SELECT TO aiagent_ops, aiagent_sentinel, aiagent_model_gateway USING (true);
GRANT SELECT ON agent.mcp_snapshot_history TO aiagent_api, aiagent_runtime, aiagent_ops, aiagent_sentinel, aiagent_model_gateway;
GRANT SELECT, INSERT ON agent.mcp_snapshot_history TO aiagent_tool_gateway;

CREATE TABLE IF NOT EXISTS agent.mcp_run_pins (
  run_id uuid NOT NULL REFERENCES agent.mcp_run_authority(run_id) ON DELETE RESTRICT,
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  provider_id text NOT NULL,
  generation bigint NOT NULL CHECK (generation >= 1),
  surface_digest text NOT NULL,
  policy_revision integer NOT NULL CHECK (policy_revision >= 1),
  credential_version integer NOT NULL CHECK (credential_version >= 1),
  endpoint_fingerprint text NOT NULL,
  config_epoch bigint NOT NULL CHECK (config_epoch >= 0),
  invalidation_epoch bigint NOT NULL CHECK (invalidation_epoch >= 0),
  pinned_at timestamptz NOT NULL,
  expires_at timestamptz NOT NULL,
  revoked boolean NOT NULL DEFAULT false,
  PRIMARY KEY (run_id, tenant_id, owner_user_id, provider_id)
);
ALTER TABLE agent.mcp_run_pins ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS mcp_run_pins_scope ON agent.mcp_run_pins;
CREATE POLICY mcp_run_pins_scope ON agent.mcp_run_pins TO aiagent_api, aiagent_runtime, aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
DROP POLICY IF EXISTS mcp_run_pins_ops ON agent.mcp_run_pins;
CREATE POLICY mcp_run_pins_ops ON agent.mcp_run_pins FOR SELECT TO aiagent_ops, aiagent_sentinel, aiagent_model_gateway USING (true);
GRANT SELECT ON agent.mcp_run_pins TO aiagent_api, aiagent_runtime, aiagent_ops, aiagent_sentinel, aiagent_model_gateway;
GRANT SELECT, INSERT, UPDATE ON agent.mcp_run_pins TO aiagent_tool_gateway;

CREATE TABLE IF NOT EXISTS agent.mcp_policy_state (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  provider_id text NOT NULL,
  revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
  digest text NOT NULL DEFAULT '',
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, owner_user_id, provider_id)
);
ALTER TABLE agent.mcp_policy_state ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS mcp_policy_state_scope ON agent.mcp_policy_state;
CREATE POLICY mcp_policy_state_scope ON agent.mcp_policy_state TO aiagent_api, aiagent_runtime, aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
DROP POLICY IF EXISTS mcp_policy_state_ops ON agent.mcp_policy_state;
CREATE POLICY mcp_policy_state_ops ON agent.mcp_policy_state FOR SELECT TO aiagent_ops USING (true);
GRANT SELECT ON agent.mcp_policy_state TO aiagent_api, aiagent_runtime, aiagent_ops;
GRANT SELECT, INSERT, UPDATE ON agent.mcp_policy_state TO aiagent_tool_gateway;

CREATE TABLE IF NOT EXISTS agent.mcp_policy_records (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  provider_id text NOT NULL,
  tool_name text NOT NULL,
  revision bigint NOT NULL CHECK (revision >= 1),
  digest text NOT NULL,
  record jsonb NOT NULL CHECK (jsonb_typeof(record) = 'object'),
  installed_by_actor_id text NOT NULL DEFAULT 'system',
  actor_type text NOT NULL DEFAULT 'human_admin',
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, owner_user_id, provider_id, tool_name, revision)
);
ALTER TABLE agent.mcp_policy_records
  ADD COLUMN IF NOT EXISTS installed_by_actor_id text NOT NULL DEFAULT 'system';
ALTER TABLE agent.mcp_policy_records
  ADD COLUMN IF NOT EXISTS actor_type text NOT NULL DEFAULT 'human_admin';
ALTER TABLE agent.mcp_policy_records ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS mcp_policy_records_scope ON agent.mcp_policy_records;
CREATE POLICY mcp_policy_records_scope ON agent.mcp_policy_records TO aiagent_api, aiagent_runtime, aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
DROP POLICY IF EXISTS mcp_policy_records_ops ON agent.mcp_policy_records;
CREATE POLICY mcp_policy_records_ops ON agent.mcp_policy_records FOR SELECT TO aiagent_ops, aiagent_sentinel USING (true);
GRANT SELECT ON agent.mcp_policy_records TO aiagent_api, aiagent_runtime, aiagent_ops, aiagent_sentinel;
GRANT SELECT, INSERT ON agent.mcp_policy_records TO aiagent_tool_gateway;

CREATE TABLE IF NOT EXISTS agent.mcp_pending_intents (
  tenant_id uuid NOT NULL,
  run_id uuid NOT NULL,
  tool_call_id text NOT NULL,
  tool_intent_id uuid,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  task_id uuid NOT NULL,
  lease_epoch bigint NOT NULL CHECK (lease_epoch >= 0),
  goal_revision bigint NOT NULL CHECK (goal_revision >= 0),
  provider_id text NOT NULL,
  alias text NOT NULL,
  endpoint_scheme text NOT NULL,
  endpoint_host text NOT NULL,
  endpoint_port integer NOT NULL CHECK (endpoint_port BETWEEN 1 AND 65535),
  risk_class text NOT NULL,
  approval_required boolean NOT NULL,
  arguments_digest text NOT NULL,
  spec_json jsonb NOT NULL CHECK (jsonb_typeof(spec_json) = 'object'),
  tool_ref_json jsonb NOT NULL CHECK (jsonb_typeof(tool_ref_json) = 'object'),
  entry_json jsonb NOT NULL CHECK (jsonb_typeof(entry_json) = 'object'),
  deadline_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, run_id, tool_call_id)
);
CREATE INDEX IF NOT EXISTS mcp_pending_intents_by_intent
  ON agent.mcp_pending_intents (tenant_id, tool_intent_id)
  WHERE tool_intent_id IS NOT NULL;
ALTER TABLE agent.mcp_pending_intents ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS mcp_pending_intents_scope ON agent.mcp_pending_intents;
CREATE POLICY mcp_pending_intents_scope ON agent.mcp_pending_intents TO aiagent_api, aiagent_runtime, aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
DROP POLICY IF EXISTS mcp_pending_intents_ops ON agent.mcp_pending_intents;
CREATE POLICY mcp_pending_intents_ops ON agent.mcp_pending_intents FOR SELECT TO aiagent_ops, aiagent_sentinel, aiagent_model_gateway USING (true);
GRANT SELECT ON agent.mcp_pending_intents TO aiagent_api, aiagent_runtime, aiagent_ops, aiagent_sentinel, aiagent_model_gateway;
GRANT SELECT, INSERT, UPDATE, DELETE ON agent.mcp_pending_intents TO aiagent_tool_gateway;

CREATE TABLE IF NOT EXISTS agent.mcp_control_nonces (
  nonce text PRIMARY KEY,
  tenant_id uuid NOT NULL,
  provider_id text NOT NULL,
  purpose text NOT NULL,
  expires_at timestamptz NOT NULL,
  consumed_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS mcp_control_nonces_expires_idx ON agent.mcp_control_nonces (expires_at);
ALTER TABLE agent.mcp_control_nonces ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS mcp_control_nonces_sentinel_all ON agent.mcp_control_nonces;
CREATE POLICY mcp_control_nonces_sentinel_all ON agent.mcp_control_nonces
  FOR ALL TO aiagent_sentinel USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, DELETE ON agent.mcp_control_nonces TO aiagent_sentinel;
