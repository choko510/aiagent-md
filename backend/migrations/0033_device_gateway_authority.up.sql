-- 0033_device_gateway_authority: PROVISIONAL production tables for local device pairing,
-- granular user consents, claim epochs, and single-use dispatch / StartPermit authority.
-- Distinct from `backend/device_gateway/tests/schema.sql` (`device_gateway` test fixture schema).

CREATE TABLE agent.device_identities (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  device_id uuid NOT NULL,
  display_name text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 128),
  origin text NOT NULL CHECK (length(origin) BETWEEN 1 AND 512),
  public_key bytea CHECK (public_key IS NULL OR octet_length(public_key) = 32),
  binding_digest bytea CHECK (binding_digest IS NULL OR octet_length(binding_digest) = 32),
  device_claim_epoch bigint NOT NULL DEFAULT 1 CHECK (device_claim_epoch >= 1),
  connection_generation bigint NOT NULL DEFAULT 0 CHECK (connection_generation >= 0),
  revocation_generation bigint NOT NULL DEFAULT 0 CHECK (revocation_generation >= 0),
  authority_incarnation bigint NOT NULL DEFAULT 0 CHECK (authority_incarnation >= 0),
  online boolean NOT NULL DEFAULT false,
  paused boolean NOT NULL DEFAULT false,
  emergency_stopped boolean NOT NULL DEFAULT false,
  revoked boolean NOT NULL DEFAULT false,
  last_seen_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, owner_user_id, device_id),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces(tenant_id, owner_user_id, id)
);

CREATE TABLE agent.device_pairing_requests (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  identity_id uuid NOT NULL,
  device_id uuid NOT NULL,
  display_name text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 128),
  origin text NOT NULL CHECK (length(origin) BETWEEN 1 AND 512),
  token_digest bytea NOT NULL CHECK (octet_length(token_digest) = 32),
  nonce bytea NOT NULL CHECK (octet_length(nonce) = 32),
  verification_code_digest bytea CHECK (verification_code_digest IS NULL OR octet_length(verification_code_digest) = 32),
  public_key bytea CHECK (public_key IS NULL OR octet_length(public_key) = 32),
  binding_digest bytea CHECK (binding_digest IS NULL OR octet_length(binding_digest) = 32),
  state text NOT NULL DEFAULT 'WAITING_DEVICE' CHECK (state IN ('WAITING_DEVICE','WAITING_APPROVAL','APPROVED','CONSUMED','LOCKED','EXPIRED')),
  failures integer NOT NULL DEFAULT 0 CHECK (failures BETWEEN 0 AND 5),
  issued_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL,
  consumed_at timestamptz,
  PRIMARY KEY (tenant_id, id),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces(tenant_id, owner_user_id, id),
  CHECK (expires_at > issued_at)
);

CREATE TABLE agent.device_consents (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  device_id uuid NOT NULL,
  capability_kind text NOT NULL CHECK (capability_kind IN (
    'desktop_enumerate','desktop_capture_roi','desktop_ocr','desktop_save',
    'desktop_cloud_send','desktop_input','cua_action','chrome_action',
    'build_recipe','android_adb'
  )),
  target_scope_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(target_scope_json) = 'object'),
  granted boolean NOT NULL DEFAULT false,
  consent_version bigint NOT NULL DEFAULT 1 CHECK (consent_version >= 1),
  expires_at timestamptz,
  revoked_at timestamptz,
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, owner_user_id, device_id, capability_kind),
  FOREIGN KEY (tenant_id, owner_user_id, device_id)
    REFERENCES agent.device_identities(tenant_id, owner_user_id, device_id)
);

CREATE TABLE agent.device_dispatches (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  device_id uuid NOT NULL,
  tool_intent_id uuid NOT NULL,
  run_id uuid NOT NULL,
  attempt_id uuid NOT NULL,
  device_claim_epoch bigint NOT NULL CHECK (device_claim_epoch >= 1),
  lease_epoch bigint NOT NULL CHECK (lease_epoch >= 0),
  operation text NOT NULL CHECK (length(operation) BETWEEN 1 AND 128),
  target_fingerprint char(64) NOT NULL CHECK (target_fingerprint ~ '^[0-9a-f]{64}$'),
  args_sha256 char(64) NOT NULL CHECK (args_sha256 ~ '^[0-9a-f]{64}$'),
  permit_nonce char(64) NOT NULL CHECK (permit_nonce ~ '^[0-9a-f]{64}$'),
  window_identity text,
  window_generation text,
  status text NOT NULL DEFAULT 'PERMITTED' CHECK (status IN ('PERMITTED','DISPATCHED','COMPLETED','FAILED','UNKNOWN','EXPIRED','REVOKED')),
  receipt_ref text,
  result_json jsonb,
  expires_at timestamptz NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, permit_nonce),
  UNIQUE (tenant_id, tool_intent_id, attempt_id),
  FOREIGN KEY (tenant_id, owner_user_id, device_id)
    REFERENCES agent.device_identities(tenant_id, owner_user_id, device_id),
  FOREIGN KEY (tenant_id, tool_intent_id)
    REFERENCES agent.tool_intents(tenant_id, id),
  CHECK (expires_at > created_at)
);

CREATE INDEX device_identities_owner_idx ON agent.device_identities (tenant_id, owner_user_id, created_at DESC);
CREATE INDEX device_pairing_expiry_idx ON agent.device_pairing_requests (tenant_id, owner_user_id, expires_at);
CREATE INDEX device_consents_device_idx ON agent.device_consents (tenant_id, owner_user_id, device_id);
CREATE INDEX device_dispatches_intent_idx ON agent.device_dispatches (tenant_id, tool_intent_id, status);

ALTER TABLE agent.device_identities ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.device_pairing_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.device_consents ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.device_dispatches ENABLE ROW LEVEL SECURITY;

ALTER TABLE agent.device_identities FORCE ROW LEVEL SECURITY;
ALTER TABLE agent.device_pairing_requests FORCE ROW LEVEL SECURITY;
ALTER TABLE agent.device_consents FORCE ROW LEVEL SECURITY;
ALTER TABLE agent.device_dispatches FORCE ROW LEVEL SECURITY;

REVOKE ALL ON agent.device_identities, agent.device_pairing_requests, agent.device_consents, agent.device_dispatches FROM PUBLIC;

CREATE POLICY device_identities_api_tenant ON agent.device_identities TO aiagent_api, aiagent_tool_gateway, aiagent_sentinel
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY device_pairing_api_tenant ON agent.device_pairing_requests TO aiagent_api
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY device_consents_api_tenant ON agent.device_consents TO aiagent_api, aiagent_tool_gateway, aiagent_sentinel
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY device_dispatches_tenant ON agent.device_dispatches TO aiagent_api, aiagent_tool_gateway, aiagent_sentinel
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY device_identities_ops_all ON agent.device_identities TO aiagent_ops USING (true) WITH CHECK (true);
CREATE POLICY device_pairing_ops_all ON agent.device_pairing_requests TO aiagent_ops USING (true) WITH CHECK (true);
CREATE POLICY device_consents_ops_all ON agent.device_consents TO aiagent_ops USING (true) WITH CHECK (true);
CREATE POLICY device_dispatches_ops_all ON agent.device_dispatches TO aiagent_ops USING (true) WITH CHECK (true);

GRANT SELECT, INSERT, UPDATE ON agent.device_identities, agent.device_pairing_requests, agent.device_consents TO aiagent_api;
GRANT SELECT ON agent.device_dispatches TO aiagent_api;
GRANT UPDATE (status, updated_at) ON agent.device_dispatches TO aiagent_api;

GRANT SELECT ON agent.device_identities, agent.device_consents TO aiagent_tool_gateway;
GRANT UPDATE (device_claim_epoch, online, last_seen_at, updated_at) ON agent.device_identities TO aiagent_tool_gateway;
GRANT SELECT, INSERT, UPDATE ON agent.device_dispatches TO aiagent_tool_gateway;

GRANT SELECT ON agent.device_identities, agent.device_consents, agent.device_dispatches TO aiagent_sentinel;
GRANT SELECT, INSERT, UPDATE, DELETE ON agent.device_identities, agent.device_pairing_requests, agent.device_consents, agent.device_dispatches TO aiagent_ops;
