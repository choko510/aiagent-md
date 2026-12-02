-- 0033_change_intelligence (PROVISIONAL): versioned Change Intelligence baselines and immutable decision lineage.
-- Reuses agent.automation_watches and agent.notification_intents / agent.outbox_messages without duplicating Watch/Outbox.

CREATE TABLE agent.watch_change_baselines (
  tenant_id uuid NOT NULL,
  watch_id text NOT NULL,
  series_digest char(64) NOT NULL CHECK (series_digest ~ '^[0-9a-f]{64}$'),
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  watch_definition_revision bigint NOT NULL CHECK (watch_definition_revision >= 1),
  version bigint NOT NULL CHECK (version >= 1),
  series_scope_json jsonb NOT NULL,
  policy_json jsonb NOT NULL,
  snapshot_id text NOT NULL CHECK (length(snapshot_id) BETWEEN 1 AND 256),
  observation_id text NOT NULL CHECK (length(observation_id) BETWEEN 1 AND 256),
  source_at timestamptz,
  observed_at timestamptz NOT NULL,
  retrieved_at timestamptz NOT NULL,
  etag_hash text,
  evidence_ref text,
  fields_json jsonb NOT NULL,
  last_notified_at timestamptz,
  last_notified_fields_json jsonb NOT NULL DEFAULT '{}'::jsonb,
  pending_debounce_count integer NOT NULL DEFAULT 0 CHECK (pending_debounce_count >= 0),
  pending_debounce_digest text,
  rebaselined_from_version bigint,
  restore_incarnation bigint NOT NULL DEFAULT 1 CHECK (restore_incarnation >= 1),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, watch_id, series_digest),
  FOREIGN KEY (tenant_id, watch_id) REFERENCES agent.automation_watches(tenant_id, watch_id) ON DELETE CASCADE,
  FOREIGN KEY (tenant_id, workspace_id, owner_user_id) REFERENCES agent.workspaces(tenant_id, id, owner_user_id)
);

CREATE TABLE agent.watch_change_decisions (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  watch_id text NOT NULL,
  series_digest char(64) NOT NULL CHECK (series_digest ~ '^[0-9a-f]{64}$'),
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  watch_definition_revision bigint NOT NULL CHECK (watch_definition_revision >= 1),
  observation_id text NOT NULL CHECK (length(observation_id) BETWEEN 1 AND 256),
  previous_snapshot_id text,
  current_snapshot_id text NOT NULL CHECK (length(current_snapshot_id) BETWEEN 1 AND 256),
  outcome text NOT NULL CHECK (
    outcome IN (
      'seed','changed','unchanged','suppressed','unknown','stale',
      'unavailable','unauthorized','extraction_failed','scope_mismatch',
      'out_of_order','blocked','duplicate'
    )
  ),
  should_notify boolean NOT NULL DEFAULT false,
  baseline_updated boolean NOT NULL DEFAULT false,
  new_baseline_version bigint,
  semantic_event_key text,
  freshness_status text NOT NULL CHECK (freshness_status IN ('fresh','stale','unverified','not_modified','failed')),
  source_at timestamptz,
  retrieved_at timestamptz NOT NULL,
  observed_at timestamptz,
  evaluated_at timestamptz NOT NULL DEFAULT now(),
  changed_fields_json jsonb NOT NULL DEFAULT '[]'::jsonb,
  noise_fields_json jsonb NOT NULL DEFAULT '[]'::jsonb,
  reason_codes_json jsonb NOT NULL DEFAULT '[]'::jsonb,
  evidence_refs_json jsonb NOT NULL DEFAULT '[]'::jsonb,
  decision_json jsonb NOT NULL,
  error_code text,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, watch_id, observation_id, watch_definition_revision),
  FOREIGN KEY (tenant_id, watch_id) REFERENCES agent.automation_watches(tenant_id, watch_id) ON DELETE CASCADE,
  FOREIGN KEY (tenant_id, workspace_id, owner_user_id) REFERENCES agent.workspaces(tenant_id, id, owner_user_id)
);

CREATE INDEX watch_change_baselines_owner_idx
  ON agent.watch_change_baselines (tenant_id, owner_user_id, updated_at DESC);
CREATE INDEX watch_change_decisions_watch_idx
  ON agent.watch_change_decisions (tenant_id, watch_id, evaluated_at DESC, id DESC);

ALTER TABLE agent.watch_change_baselines ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.watch_change_decisions ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON agent.watch_change_baselines, agent.watch_change_decisions FROM PUBLIC;

CREATE POLICY watch_change_baselines_tenant ON agent.watch_change_baselines TO aiagent_api, aiagent_relay
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
CREATE POLICY watch_change_decisions_tenant ON agent.watch_change_decisions TO aiagent_api, aiagent_relay
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY watch_change_baselines_ops_all ON agent.watch_change_baselines TO aiagent_ops
  USING (true) WITH CHECK (true);
CREATE POLICY watch_change_decisions_ops_all ON agent.watch_change_decisions TO aiagent_ops
  USING (true) WITH CHECK (true);

CREATE POLICY watch_change_baselines_gateway_read ON agent.watch_change_baselines FOR SELECT TO aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
CREATE POLICY watch_change_decisions_gateway_read ON agent.watch_change_decisions FOR SELECT TO aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

GRANT SELECT, INSERT, UPDATE ON agent.watch_change_baselines TO aiagent_api, aiagent_relay;
GRANT SELECT, INSERT ON agent.watch_change_decisions TO aiagent_api, aiagent_relay;
GRANT SELECT, INSERT, UPDATE, DELETE ON agent.watch_change_baselines, agent.watch_change_decisions TO aiagent_ops;
GRANT SELECT ON agent.watch_change_baselines, agent.watch_change_decisions TO aiagent_tool_gateway;
