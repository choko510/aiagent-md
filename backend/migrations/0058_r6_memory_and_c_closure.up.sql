-- 0058_r6_memory_and_c_closure:
-- R6-A (A-02): agent.memory_extract_fetch_run_source (finished-run extraction without claim forgery)
-- R6-A (A-04): agent.memory_semantic_candidates_owner (owner-scoped pgvector search with canonical re-authorization)
-- R6-C (C-02): agent.learned_browser_actions (durable PostgreSQL store for learned browser action macros)

CREATE FUNCTION agent.memory_extract_fetch_run_source(
  p_tenant uuid,
  p_owner uuid,
  p_task uuid,
  p_run uuid
) RETURNS TABLE (
  workspace_id uuid,
  goal_revision bigint,
  result_text text,
  consent_ok boolean,
  restore_incarnation bigint
)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE cur_inc bigint;
BEGIN
  SELECT s.restore_incarnation INTO cur_inc FROM agent.schema_control s WHERE s.singleton;
  RETURN QUERY
    SELECT t.workspace_id,
           t.goal_revision,
           r.result_text,
           agent.memory_consent_granted(p_tenant, p_owner, 'managed_mem0') AS consent_ok,
           cur_inc AS restore_incarnation
      FROM agent.tasks t
      JOIN agent.runs r
        ON r.tenant_id = t.tenant_id AND r.task_id = t.id AND r.id = p_run
     WHERE t.tenant_id = p_tenant
       AND t.id = p_task
       AND t.owner_user_id = p_owner
       AND r.status_code = 'SUCCEEDED'
       AND agent.scope_active(p_tenant, p_owner, t.workspace_id);
END $$;
REVOKE ALL ON FUNCTION agent.memory_extract_fetch_run_source(uuid, uuid, uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_extract_fetch_run_source(uuid, uuid, uuid, uuid)
  TO aiagent_model_gateway, aiagent_runtime, aiagent_relay;

CREATE FUNCTION agent.memory_semantic_candidates_owner(
  p_tenant uuid,
  p_owner uuid,
  p_workspace uuid,
  p_model_version text,
  p_query_vector jsonb,
  p_limit integer DEFAULT 20,
  p_task uuid DEFAULT NULL
) RETURNS TABLE (
  memory_id uuid,
  task_id uuid,
  revision bigint,
  source_epoch bigint,
  embedding_model_version text,
  content_digest char(64),
  score double precision
)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE bounded_limit integer := greatest(1, least(coalesce(p_limit, 20), 80));
DECLARE cur_inc bigint;
BEGIN
  IF NOT agent.scope_active(p_tenant, p_owner, p_workspace) THEN
    RAISE EXCEPTION 'owner scope denied' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT agent.pgvector_available() THEN
    RAISE EXCEPTION 'PGVECTOR_UNAVAILABLE' USING ERRCODE = 'feature_not_supported';
  END IF;
  SELECT s.restore_incarnation INTO cur_inc FROM agent.schema_control s WHERE s.singleton;
  RETURN QUERY EXECUTE
    'SELECT v.memory_id, v.task_id, v.revision, v.source_epoch, v.embedding_model_version, v.content_digest,'
    || ' greatest(0.0::double precision, 1.0::double precision - (v.embedding_vector <=> ($1)::vector)::double precision) AS score'
    || ' FROM agent.memory_semantic_vectors v'
    || ' JOIN agent.memory_records m ON m.tenant_id = v.tenant_id AND m.id = v.memory_id'
    || ' WHERE v.tenant_id = $2 AND v.owner_user_id = $3'
    || '   AND ($4::uuid IS NULL OR v.task_id = $4::uuid)'
    || '   AND v.embedding_model_version = $5 AND v.restore_incarnation = $6'
    || '   AND v.embedding_vector IS NOT NULL'
    || '   AND m.revoked_at IS NULL AND m.expires_at > clock_timestamp()'
    || '   AND m.revision = v.revision'
    || '   AND agent.memory_consent_granted($2, $3, m.recipient)'
    || ' ORDER BY v.embedding_vector <=> ($1)::vector ASC, v.memory_id ASC'
    || ' LIMIT $7'
    USING p_query_vector::text, p_tenant, p_owner, p_task, p_model_version, cur_inc, bounded_limit;
END $$;
REVOKE ALL ON FUNCTION agent.memory_semantic_candidates_owner(uuid, uuid, uuid, text, jsonb, integer, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_semantic_candidates_owner(uuid, uuid, uuid, text, jsonb, integer, uuid)
  TO aiagent_model_gateway, aiagent_api;

CREATE TABLE agent.learned_browser_actions (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  origin text NOT NULL CHECK (length(origin) BETWEEN 1 AND 512),
  action_name text NOT NULL CHECK (length(action_name) BETWEEN 1 AND 128),
  dom_fingerprint text NOT NULL CHECK (length(dom_fingerprint) BETWEEN 1 AND 128),
  steps_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(steps_json) = 'array'),
  active boolean NOT NULL DEFAULT true,
  expires_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id)
);

GRANT SELECT, INSERT, UPDATE ON agent.learned_browser_actions TO aiagent_api, aiagent_tool_gateway, aiagent_runtime;
GRANT SELECT ON agent.learned_browser_actions TO aiagent_ops;

ALTER TABLE agent.learned_browser_actions ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.learned_browser_actions FORCE ROW LEVEL SECURITY;
CREATE POLICY api_tenant ON agent.learned_browser_actions TO aiagent_api
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
CREATE POLICY service_all ON agent.learned_browser_actions TO aiagent_runtime, aiagent_model_gateway,
  aiagent_tool_gateway, aiagent_relay, aiagent_sentinel, aiagent_ops USING (true) WITH CHECK (true);
