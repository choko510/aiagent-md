-- 0053_backend_completion_durable: Durable PostgreSQL storage for Feedback Learning (BE-08),
-- Persistent Goals + Atomic Leases/Fencing (BE-16/17), Event Deduplication (BE-20), and
-- Notification Intelligence Digest Queue (BE-21) with tenant RLS and least-privilege grants.

CREATE TABLE agent.feedback_learning_entries (
  tenant_id uuid NOT NULL,
  entry_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  scope text NOT NULL CHECK (scope IN ('task', 'watch', 'project', 'workspace', 'user')),
  scope_id text NOT NULL CHECK (length(scope_id) BETWEEN 1 AND 256),
  entry_key text NOT NULL CHECK (length(entry_key) BETWEEN 1 AND 128),
  version integer NOT NULL CHECK (version >= 1),
  intent text NOT NULL CHECK (intent IN ('preference', 'correction', 'rating', 'exclusion')),
  value_json jsonb,
  content_hash text NOT NULL DEFAULT '',
  active boolean NOT NULL DEFAULT true,
  prior_version integer,
  source_task_id text,
  evidence_id text,
  reason text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, scope, scope_id, entry_key, version)
);

CREATE INDEX feedback_learning_latest_idx
  ON agent.feedback_learning_entries (tenant_id, scope, scope_id, entry_key, version DESC);

CREATE TABLE agent.persistent_goals (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  objective text NOT NULL CHECK (length(objective) BETWEEN 1 AND 4000),
  constraints_json jsonb NOT NULL DEFAULT '[]'::jsonb,
  budget_micro_usd bigint NOT NULL CHECK (budget_micro_usd >= 0),
  reserved_micro_usd bigint NOT NULL DEFAULT 0 CHECK (reserved_micro_usd >= 0),
  spent_micro_usd bigint NOT NULL DEFAULT 0 CHECK (spent_micro_usd >= 0),
  progress double precision NOT NULL DEFAULT 0.0 CHECK (progress >= 0.0 AND progress <= 1.0),
  revision integer NOT NULL DEFAULT 1 CHECK (revision >= 1),
  state text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'paused', 'sleeping_budget', 'completed', 'cancelled')),
  active_task_id text,
  last_state_fingerprint text NOT NULL DEFAULT '',
  lease_owner text,
  lease_token bigint NOT NULL DEFAULT 0 CHECK (lease_token >= 0),
  lease_expires_at timestamptz,
  next_eval_at timestamptz NOT NULL DEFAULT now(),
  deadline_at timestamptz,
  priority integer NOT NULL DEFAULT 50,
  completed_cycles integer NOT NULL DEFAULT 0 CHECK (completed_cycles >= 0),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id)
);

CREATE INDEX persistent_goals_due_idx
  ON agent.persistent_goals (state, next_eval_at, priority DESC);

CREATE TABLE agent.persistent_goal_events (
  tenant_id uuid NOT NULL,
  goal_id uuid NOT NULL,
  logical_event_key text NOT NULL CHECK (length(logical_event_key) BETWEEN 1 AND 256),
  task_id text NOT NULL,
  dispatched_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, goal_id, logical_event_key),
  FOREIGN KEY (tenant_id, goal_id) REFERENCES agent.persistent_goals (tenant_id, id) ON DELETE CASCADE
);

CREATE TABLE agent.notification_digest_queue (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  destination_id text NOT NULL CHECK (length(destination_id) BETWEEN 1 AND 256),
  dedup_key text NOT NULL CHECK (length(dedup_key) BETWEEN 1 AND 256),
  intent text NOT NULL CHECK (intent IN ('required_alert', 'action_approval', 'opportunity', 'digest_update', 'low_priority')),
  title text NOT NULL,
  body text NOT NULL,
  user_required boolean NOT NULL DEFAULT false,
  action text NOT NULL CHECK (action IN ('deliver_now', 'defer_digest', 'suppress')),
  priority integer NOT NULL DEFAULT 50,
  suppression_reason text,
  expires_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  flushed_at timestamptz,
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, destination_id, dedup_key)
);

GRANT SELECT, INSERT ON agent.feedback_learning_entries TO aiagent_api, aiagent_runtime, aiagent_relay;
GRANT SELECT, INSERT, UPDATE ON agent.persistent_goals TO aiagent_api, aiagent_runtime, aiagent_relay;
GRANT SELECT, INSERT ON agent.persistent_goal_events TO aiagent_api, aiagent_runtime, aiagent_relay;
GRANT SELECT, INSERT, UPDATE ON agent.notification_digest_queue TO aiagent_api, aiagent_runtime, aiagent_relay;
GRANT SELECT ON agent.feedback_learning_entries, agent.persistent_goals, agent.persistent_goal_events,
  agent.notification_digest_queue TO aiagent_ops;

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'feedback_learning_entries',
    'persistent_goals',
    'persistent_goal_events',
    'notification_digest_queue'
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
