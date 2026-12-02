-- 0041_device_live_relay: production WSS connection challenges, active sessions,
-- and relay grants/RLS binding `backend/device_gateway/` to `agent.device_*` (`0033`).

CREATE TABLE agent.device_connection_challenges (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  identity_id uuid NOT NULL,
  nonce bytea NOT NULL CHECK (octet_length(nonce) = 32),
  channel_digest bytea NOT NULL CHECK (octet_length(channel_digest) = 32),
  generation bigint NOT NULL CHECK (generation > 0),
  issued_ms bigint NOT NULL,
  expires_ms bigint NOT NULL,
  restore_incarnation bigint NOT NULL CHECK (restore_incarnation >= 0),
  revocation_generation bigint NOT NULL CHECK (revocation_generation >= 0),
  used boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, identity_id, channel_digest),
  FOREIGN KEY (tenant_id, identity_id)
    REFERENCES agent.device_identities(tenant_id, id) ON DELETE CASCADE,
  CHECK (expires_ms > issued_ms)
);

CREATE TABLE agent.device_connection_sessions (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  identity_id uuid NOT NULL,
  generation bigint NOT NULL CHECK (generation > 0),
  token_digest bytea NOT NULL CHECK (octet_length(token_digest) = 32),
  channel_digest bytea NOT NULL CHECK (octet_length(channel_digest) = 32),
  expires_ms bigint NOT NULL,
  last_heartbeat_ms bigint NOT NULL,
  heartbeat_sequence bigint NOT NULL DEFAULT 0 CHECK (heartbeat_sequence >= 0),
  restore_incarnation bigint NOT NULL CHECK (restore_incarnation >= 0),
  revocation_generation bigint NOT NULL CHECK (revocation_generation >= 0),
  valid boolean NOT NULL DEFAULT true,
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, identity_id),
  FOREIGN KEY (tenant_id, identity_id)
    REFERENCES agent.device_identities(tenant_id, id) ON DELETE CASCADE
);

CREATE INDEX device_conn_challenges_expiry_idx
  ON agent.device_connection_challenges (tenant_id, owner_user_id, expires_ms, identity_id);
CREATE INDEX device_conn_sessions_valid_idx
  ON agent.device_connection_sessions (tenant_id, owner_user_id, valid, expires_ms);

ALTER TABLE agent.device_connection_challenges ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.device_connection_sessions ENABLE ROW LEVEL SECURITY;

ALTER TABLE agent.device_connection_challenges FORCE ROW LEVEL SECURITY;
ALTER TABLE agent.device_connection_sessions FORCE ROW LEVEL SECURITY;

REVOKE ALL ON agent.device_connection_challenges, agent.device_connection_sessions FROM PUBLIC;

CREATE POLICY device_conn_challenges_tenant ON agent.device_connection_challenges
  TO aiagent_api, aiagent_tool_gateway, aiagent_relay, aiagent_sentinel
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY device_conn_sessions_tenant ON agent.device_connection_sessions
  TO aiagent_api, aiagent_tool_gateway, aiagent_relay, aiagent_sentinel
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY device_conn_challenges_ops_all ON agent.device_connection_challenges
  TO aiagent_ops USING (true) WITH CHECK (true);

CREATE POLICY device_conn_sessions_ops_all ON agent.device_connection_sessions
  TO aiagent_ops USING (true) WITH CHECK (true);

CREATE POLICY device_identities_relay_tenant ON agent.device_identities
  TO aiagent_relay
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

GRANT SELECT, INSERT, UPDATE, DELETE
  ON agent.device_connection_challenges, agent.device_connection_sessions
  TO aiagent_tool_gateway, aiagent_relay, aiagent_ops;

GRANT SELECT ON agent.device_connection_challenges, agent.device_connection_sessions TO aiagent_api, aiagent_sentinel;
GRANT UPDATE (used) ON agent.device_connection_challenges TO aiagent_api;
GRANT UPDATE (valid, updated_at) ON agent.device_connection_sessions TO aiagent_api;

GRANT SELECT ON agent.device_identities TO aiagent_relay;
GRANT UPDATE (connection_generation, authority_incarnation, online, last_seen_at, updated_at)
  ON agent.device_identities TO aiagent_tool_gateway, aiagent_relay;
