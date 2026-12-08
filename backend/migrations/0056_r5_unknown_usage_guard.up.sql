-- 0056_r5_unknown_usage_guard: Narrow SECURITY DEFINER function to detect UNKNOWN cost usage
-- for a run so persistent goal settlement never finalizes UNKNOWN usage as 0 spend (R5-4).

CREATE FUNCTION agent.run_has_unknown_usage(p_tenant uuid, p_run uuid)
RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
  SELECT EXISTS (
    SELECT 1
      FROM agent.cost_usage_records
     WHERE tenant_id = p_tenant
       AND run_id = p_run
       AND (usage_kind = 'UNKNOWN' OR estimated_cost_micro_usd IS NULL)
  )
$$;
REVOKE ALL ON FUNCTION agent.run_has_unknown_usage(uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.run_has_unknown_usage(uuid, uuid)
  TO aiagent_runtime, aiagent_relay, aiagent_ops;
