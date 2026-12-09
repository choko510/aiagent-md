-- 0055_r4_goal_kinds_and_cost_fn: Goal kinds (preventing fixed-cycle completion of continuous goals),
-- durable pending settlements for crash reconciliation (R4-6), narrow SECURITY DEFINER verified spend
-- reader over agent.cost_usage_records, and canonical memory consent check (R4-2).

ALTER TABLE agent.persistent_goals
  ADD COLUMN IF NOT EXISTS goal_kind text NOT NULL DEFAULT 'until_stopped'
    CHECK (goal_kind IN ('one_shot', 'continuous_monitor', 'periodic', 'deadline_bound', 'until_stopped')),
  ADD COLUMN IF NOT EXISTS target_cycles integer CHECK (target_cycles IS NULL OR target_cycles >= 1);

CREATE TABLE agent.persistent_goal_pending_settlements (
  tenant_id uuid NOT NULL,
  goal_id uuid NOT NULL,
  run_id uuid NOT NULL,
  task_id text NOT NULL,
  terminal_status text NOT NULL,
  error_reason text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now(),
  settled_at timestamptz,
  PRIMARY KEY (tenant_id, goal_id, run_id),
  FOREIGN KEY (tenant_id, goal_id) REFERENCES agent.persistent_goals (tenant_id, id) ON DELETE CASCADE
);

GRANT SELECT, INSERT, UPDATE ON agent.persistent_goal_pending_settlements TO aiagent_api, aiagent_runtime, aiagent_relay;
GRANT SELECT ON agent.persistent_goal_pending_settlements TO aiagent_ops;

ALTER TABLE agent.persistent_goal_pending_settlements ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.persistent_goal_pending_settlements FORCE ROW LEVEL SECURITY;
CREATE POLICY api_tenant ON agent.persistent_goal_pending_settlements TO aiagent_api
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
CREATE POLICY service_all ON agent.persistent_goal_pending_settlements TO aiagent_runtime, aiagent_model_gateway,
  aiagent_tool_gateway, aiagent_relay, aiagent_sentinel, aiagent_ops USING (true) WITH CHECK (true);

-- Narrow SECURITY DEFINER function: returns verified spend from canonical agent.cost_usage_records
-- without widening table-level SELECT grants on cost_usage_records.
CREATE FUNCTION agent.verified_run_spend_micro_usd(p_tenant uuid, p_run uuid)
RETURNS bigint
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
  SELECT COALESCE(SUM(estimated_cost_micro_usd), 0)::bigint
    FROM agent.cost_usage_records
   WHERE tenant_id = p_tenant
     AND run_id = p_run
     AND usage_kind IN ('MEASURED', 'ESTIMATED')
     AND estimated_cost_micro_usd IS NOT NULL
$$;
REVOKE ALL ON FUNCTION agent.verified_run_spend_micro_usd(uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.verified_run_spend_micro_usd(uuid, uuid)
  TO aiagent_runtime, aiagent_relay, aiagent_ops;

-- Narrow SECURITY DEFINER function: checks canonical agent.memory_consents on server side (R4-2)
-- so API/Runtime never trust client-supplied consent_granted booleans.
CREATE FUNCTION agent.memory_consent_granted(p_tenant uuid, p_owner uuid, p_recipient text)
RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
  SELECT EXISTS (
    SELECT 1
      FROM agent.memory_consents
     WHERE tenant_id = p_tenant
       AND owner_user_id = p_owner
       AND recipient = p_recipient
       AND revoked_at IS NULL
  )
$$;
REVOKE ALL ON FUNCTION agent.memory_consent_granted(uuid, uuid, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_consent_granted(uuid, uuid, text)
  TO aiagent_api, aiagent_runtime, aiagent_relay, aiagent_ops;
