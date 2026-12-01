-- 0033_event_ingestion (PROVISIONAL AI-08): Event subscriptions, durable ingress inbox, and fenced task dispatch ledger.
-- External events remain UNTRUSTED DATA; they never redefine canonical DomainEvent envelopes or bypass Tool/Approval/Sentinel.
CREATE TABLE agent.event_subscriptions (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  subscription_ref text NOT NULL UNIQUE CHECK (length(subscription_ref) BETWEEN 16 AND 128),
  provider text NOT NULL CHECK (provider IN ('github', 'x', 'gmail', 'webhook')),
  transport text NOT NULL CHECK (transport IN ('signed_webhook', 'connector_poll', 'connector_stream')),
  provider_stable_identity text NOT NULL CHECK (length(provider_stable_identity) BETWEEN 1 AND 256),
  display_hint text CHECK (display_hint IS NULL OR length(display_hint) BETWEEN 1 AND 256),
  event_types_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(event_types_json) = 'array'),
  filter_rules_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(filter_rules_json) = 'object'),
  goal_template text NOT NULL CHECK (length(goal_template) BETWEEN 1 AND 2000),
  profile_code text NOT NULL DEFAULT 'default' CHECK (profile_code ~ '^[a-z][a-z0-9_-]{0,63}$'),
  budget_cap_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(budget_cap_json) = 'object'),
  purpose text NOT NULL DEFAULT '' CHECK (length(purpose) <= 512),
  consent_ref text CHECK (consent_ref IS NULL OR length(consent_ref) <= 128),
  status text NOT NULL DEFAULT 'disabled' CHECK (status IN ('disabled', 'enabled', 'paused', 'revoked')),
  eligibility_state text NOT NULL DEFAULT 'ok' CHECK (eligibility_state IN ('ok', 'auth_required', 'blocked_eligibility')),
  revision bigint NOT NULL DEFAULT 1 CHECK (revision >= 1),
  generation bigint NOT NULL DEFAULT 1 CHECK (generation >= 1),
  secret_version bigint NOT NULL DEFAULT 1 CHECK (secret_version >= 1),
  secret_nonce bytea,
  secret_ciphertext bytea,
  secret_key_id text,
  secret_sha256 char(64) CHECK (secret_sha256 IS NULL OR secret_sha256 ~ '^[0-9a-f]{64}$'),
  prev_secret_version bigint CHECK (prev_secret_version IS NULL OR prev_secret_version >= 1),
  prev_secret_nonce bytea,
  prev_secret_ciphertext bytea,
  prev_secret_key_id text,
  prev_secret_sha256 char(64) CHECK (prev_secret_sha256 IS NULL OR prev_secret_sha256 ~ '^[0-9a-f]{64}$'),
  prev_secret_expires_at timestamptz,
  cursor_json jsonb,
  last_delivery_at timestamptz,
  last_dispatch_at timestamptz,
  last_error_code text,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  revoked_at timestamptz,
  PRIMARY KEY (tenant_id, id),
  FOREIGN KEY (tenant_id, workspace_id, owner_user_id) REFERENCES agent.workspaces(tenant_id, id, owner_user_id),
  CHECK ((status = 'revoked') = (revoked_at IS NOT NULL))
);
CREATE INDEX event_subscriptions_owner_idx ON agent.event_subscriptions (tenant_id, owner_user_id, created_at DESC);

CREATE TABLE agent.event_ingress_receipts (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  subscription_id uuid NOT NULL,
  subscription_generation bigint NOT NULL CHECK (subscription_generation >= 1),
  subscription_revision bigint NOT NULL CHECK (subscription_revision >= 1),
  restore_incarnation bigint NOT NULL DEFAULT 1 CHECK (restore_incarnation >= 1),
  provider text NOT NULL CHECK (provider IN ('github', 'x', 'gmail', 'webhook')),
  transport text NOT NULL CHECK (transport IN ('signed_webhook', 'connector_poll', 'connector_stream')),
  delivery_id text NOT NULL CHECK (length(delivery_id) BETWEEN 1 AND 256),
  body_sha256 char(64) NOT NULL CHECK (body_sha256 ~ '^[0-9a-f]{64}$'),
  signature_key_version bigint,
  content_type text NOT NULL CHECK (length(content_type) BETWEEN 1 AND 128),
  payload_bytes integer NOT NULL CHECK (payload_bytes BETWEEN 0 AND 65536),
  minimized_payload_json jsonb NOT NULL DEFAULT '{}'::jsonb,
  state text NOT NULL DEFAULT 'pending' CHECK (
    state IN ('pending', 'leased', 'dispatched', 'filtered_out', 'blocked', 'quarantined', 'dead_letter')
  ),
  claim_owner text CHECK (claim_owner IS NULL OR length(claim_owner) BETWEEN 1 AND 128),
  lease_epoch bigint NOT NULL DEFAULT 0 CHECK (lease_epoch >= 0),
  lease_expires_at timestamptz,
  attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  max_attempts integer NOT NULL DEFAULT 5 CHECK (max_attempts BETWEEN 1 AND 20),
  next_retry_at timestamptz NOT NULL DEFAULT now(),
  dead_lettered_at timestamptz,
  last_error_code text,
  source_created_at timestamptz,
  fetched_at timestamptz,
  received_at timestamptz NOT NULL DEFAULT now(),
  committed_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, subscription_id, provider, delivery_id),
  FOREIGN KEY (tenant_id, subscription_id) REFERENCES agent.event_subscriptions(tenant_id, id),
  CHECK (state <> 'leased' OR (claim_owner IS NOT NULL AND lease_expires_at IS NOT NULL)),
  CHECK ((state = 'dead_letter') = (dead_lettered_at IS NOT NULL))
);
CREATE INDEX event_ingress_inbox_idx
  ON agent.event_ingress_receipts (next_retry_at, lease_expires_at, received_at, id)
  WHERE state IN ('pending', 'leased');
CREATE INDEX event_ingress_sub_idx
  ON agent.event_ingress_receipts (tenant_id, subscription_id, committed_at DESC);

CREATE TABLE agent.event_dispatch_receipts (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  subscription_id uuid NOT NULL,
  subscription_generation bigint NOT NULL CHECK (subscription_generation >= 1),
  subscription_revision bigint NOT NULL CHECK (subscription_revision >= 1),
  receipt_id uuid NOT NULL,
  provider text NOT NULL CHECK (provider IN ('github', 'x', 'gmail', 'webhook')),
  delivery_id text NOT NULL CHECK (length(delivery_id) BETWEEN 1 AND 256),
  idempotency_key char(64) NOT NULL CHECK (idempotency_key ~ '^[0-9a-f]{64}$'),
  decision text NOT NULL CHECK (decision IN ('dispatch', 'filtered_out', 'blocked', 'quarantined')),
  reason_code text NOT NULL CHECK (length(reason_code) BETWEEN 1 AND 128),
  task_id uuid,
  run_id uuid,
  restore_incarnation bigint NOT NULL CHECK (restore_incarnation >= 1),
  dispatched_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, subscription_id, subscription_generation, provider, delivery_id),
  UNIQUE (tenant_id, idempotency_key),
  UNIQUE (tenant_id, receipt_id),
  FOREIGN KEY (tenant_id, subscription_id) REFERENCES agent.event_subscriptions(tenant_id, id),
  FOREIGN KEY (tenant_id, receipt_id) REFERENCES agent.event_ingress_receipts(tenant_id, id),
  FOREIGN KEY (tenant_id, task_id) REFERENCES agent.tasks(tenant_id, id),
  CHECK (decision <> 'dispatch' OR (task_id IS NOT NULL AND run_id IS NOT NULL))
);
CREATE INDEX event_dispatch_sub_idx
  ON agent.event_dispatch_receipts (tenant_id, subscription_id, dispatched_at DESC);

-- Narrow SECURITY DEFINER resolver for unauthenticated signature-verified webhook ingress.
-- Maps an opaque subscription_ref to its server-owned scope only when tenant/member/user/workspace remain active.
CREATE FUNCTION agent.resolve_event_subscription_ref(p_subscription_ref text)
RETURNS TABLE(
  tenant_id uuid,
  subscription_id uuid,
  owner_user_id uuid,
  workspace_id uuid,
  provider text,
  transport text,
  status text,
  eligibility_state text,
  generation bigint,
  revision bigint
)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
  SELECT s.tenant_id, s.id, s.owner_user_id, s.workspace_id, s.provider, s.transport,
         s.status, s.eligibility_state, s.generation, s.revision
    FROM agent.event_subscriptions s
    JOIN agent.tenants t ON t.id = s.tenant_id
    JOIN agent.tenant_memberships m ON m.tenant_id = s.tenant_id AND m.user_id = s.owner_user_id
    JOIN agent.users u ON u.id = s.owner_user_id
    JOIN agent.workspaces w ON w.tenant_id = s.tenant_id AND w.id = s.workspace_id AND w.owner_user_id = s.owner_user_id
   WHERE s.subscription_ref = p_subscription_ref
     AND t.disabled_at IS NULL
     AND m.disabled_at IS NULL
     AND u.disabled_at IS NULL
     AND w.disabled_at IS NULL
   LIMIT 1
$$;
REVOKE ALL ON FUNCTION agent.resolve_event_subscription_ref(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.resolve_event_subscription_ref(text) TO aiagent_api, aiagent_runtime, aiagent_ops;

ALTER TABLE agent.event_subscriptions ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.event_ingress_receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.event_dispatch_receipts ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON agent.event_subscriptions, agent.event_ingress_receipts, agent.event_dispatch_receipts FROM PUBLIC;

CREATE POLICY event_sub_api_tenant ON agent.event_subscriptions TO aiagent_api
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
CREATE POLICY event_ingress_api_tenant ON agent.event_ingress_receipts TO aiagent_api
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
CREATE POLICY event_dispatch_api_tenant ON agent.event_dispatch_receipts TO aiagent_api
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY event_sub_service_all ON agent.event_subscriptions TO aiagent_runtime, aiagent_ops
  USING (true) WITH CHECK (true);
CREATE POLICY event_ingress_service_all ON agent.event_ingress_receipts TO aiagent_runtime, aiagent_ops
  USING (true) WITH CHECK (true);
CREATE POLICY event_dispatch_service_all ON agent.event_dispatch_receipts TO aiagent_runtime, aiagent_ops
  USING (true) WITH CHECK (true);

GRANT SELECT, INSERT, UPDATE ON agent.event_subscriptions, agent.event_ingress_receipts, agent.event_dispatch_receipts
  TO aiagent_api, aiagent_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON agent.event_subscriptions, agent.event_ingress_receipts, agent.event_dispatch_receipts
  TO aiagent_ops;
