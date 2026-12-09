-- 0054_r2_authority_and_settlement: Idempotent goal settlements (R2-04), durable Telegram
-- pairing/challenges/replay defense (R2-3), and strict tenant/owner/workspace constraints (R2-03).

CREATE TABLE agent.persistent_goal_settlements (
  tenant_id uuid NOT NULL,
  goal_id uuid NOT NULL,
  settlement_key text NOT NULL CHECK (length(settlement_key) BETWEEN 1 AND 256),
  task_id text NOT NULL,
  lease_token bigint NOT NULL CHECK (lease_token >= 1),
  released_reservation_micro_usd bigint NOT NULL DEFAULT 0 CHECK (released_reservation_micro_usd >= 0),
  actual_spend_micro_usd bigint NOT NULL DEFAULT 0 CHECK (actual_spend_micro_usd >= 0),
  settled_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, goal_id, settlement_key),
  FOREIGN KEY (tenant_id, goal_id) REFERENCES agent.persistent_goals (tenant_id, id) ON DELETE CASCADE
);

CREATE TABLE agent.telegram_pairing_challenges (
  tenant_id uuid NOT NULL,
  nonce text NOT NULL CHECK (length(nonce) BETWEEN 8 AND 128),
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  expires_at timestamptz NOT NULL,
  consumed_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, nonce)
);

CREATE TABLE agent.telegram_pairings (
  tenant_id uuid NOT NULL,
  chat_id bigint NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  active boolean NOT NULL DEFAULT true,
  paired_at timestamptz NOT NULL DEFAULT now(),
  revoked_at timestamptz,
  PRIMARY KEY (tenant_id, chat_id)
);

CREATE TABLE agent.telegram_seen_updates (
  tenant_id uuid NOT NULL,
  chat_id bigint NOT NULL,
  update_id bigint NOT NULL,
  processed_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, chat_id, update_id)
);

GRANT SELECT, INSERT ON agent.persistent_goal_settlements TO aiagent_api, aiagent_runtime, aiagent_relay;
GRANT SELECT, INSERT, UPDATE ON agent.telegram_pairing_challenges, agent.telegram_pairings TO aiagent_api, aiagent_runtime;
GRANT SELECT, INSERT ON agent.telegram_seen_updates TO aiagent_api, aiagent_runtime;
GRANT SELECT ON agent.persistent_goal_settlements, agent.telegram_pairing_challenges,
  agent.telegram_pairings, agent.telegram_seen_updates TO aiagent_ops;

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'persistent_goal_settlements',
    'telegram_pairing_challenges',
    'telegram_pairings',
    'telegram_seen_updates'
  ] LOOP
    EXECUTE format('ALTER TABLE agent.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE agent.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format($p$CREATE POLICY api_tenant ON agent.%I TO aiagent_api
      USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
      WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)$p$, t);
    EXECUTE format($p$CREATE POLICY service_all ON agent.%I TO aiagent_runtime, aiagent_model_gateway,
      aiagent_tool_gateway, aiagent_relay, aiagent_sentinel, aiagent_ops USING (true) WITH CHECK (true)$p$, t);
  END LOOP;
END $$;
