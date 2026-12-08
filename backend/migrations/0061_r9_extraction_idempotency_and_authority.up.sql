-- 0061_r9_extraction_idempotency_and_authority:
-- R9-02/R9-04: Durable execution state machine for background memory extraction (preventing duplicate
-- LLM calls, handling UNKNOWN after provider dispatch, and fencing concurrent workers), advisory-locked
-- idempotent canonical commit, and least-privilege grants for aiagent_model_gateway.

CREATE TABLE agent.memory_extraction_executions (
  tenant_id uuid NOT NULL,
  task_id uuid NOT NULL,
  run_id uuid NOT NULL,
  source_revision bigint NOT NULL CHECK (source_revision >= 1),
  status text NOT NULL CHECK (status IN ('IN_FLIGHT', 'EXTRACTED', 'UNKNOWN', 'COMPLETED')),
  worker_id text,
  lease_until timestamptz,
  restore_incarnation bigint NOT NULL CHECK (restore_incarnation >= 1),
  facts_json jsonb,
  attempt_id uuid,
  cost_micro_usd bigint CHECK (cost_micro_usd IS NULL OR cost_micro_usd >= 0),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, task_id, run_id, source_revision),
  FOREIGN KEY (tenant_id, task_id, run_id) REFERENCES agent.runs (tenant_id, task_id, id) ON DELETE CASCADE
);

GRANT SELECT, INSERT, UPDATE ON agent.memory_extraction_executions TO aiagent_model_gateway;
GRANT SELECT ON agent.memory_extraction_executions TO aiagent_api, aiagent_runtime, aiagent_ops;

ALTER TABLE agent.memory_extraction_executions ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.memory_extraction_executions FORCE ROW LEVEL SECURITY;
CREATE POLICY api_tenant ON agent.memory_extraction_executions TO aiagent_api
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
CREATE POLICY service_all ON agent.memory_extraction_executions TO aiagent_runtime, aiagent_model_gateway,
  aiagent_tool_gateway, aiagent_relay, aiagent_sentinel, aiagent_ops USING (true) WITH CHECK (true);

CREATE FUNCTION agent.memory_extract_acquire_execution(
  p_tenant uuid,
  p_owner uuid,
  p_workspace uuid,
  p_task uuid,
  p_run uuid,
  p_source_revision bigint,
  p_expected_incarnation bigint,
  p_worker_id text,
  p_lease_seconds integer DEFAULT 120
) RETURNS TABLE (
  decision text,
  facts_json jsonb,
  restore_incarnation bigint
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE
  cur_inc bigint;
  cur_goal_rev bigint;
  existing_rec agent.memory_extraction_executions%ROWTYPE;
  bounded_lease integer := greatest(10, least(coalesce(p_lease_seconds, 120), 600));
BEGIN
  SELECT s.restore_incarnation INTO cur_inc FROM agent.schema_control s WHERE s.singleton;

  IF NOT agent.scope_active(p_tenant, p_owner, p_workspace) THEN
    RETURN QUERY SELECT 'DENIED_SCOPE'::text, NULL::jsonb, cur_inc;
    RETURN;
  END IF;

  IF NOT agent.memory_consent_granted(p_tenant, p_owner, 'managed_mem0') THEN
    RETURN QUERY SELECT 'DENIED_CONSENT'::text, NULL::jsonb, cur_inc;
    RETURN;
  END IF;

  SELECT t.goal_revision INTO cur_goal_rev
    FROM agent.tasks t
    JOIN agent.runs r ON r.tenant_id = t.tenant_id AND r.task_id = t.id AND r.id = p_run
   WHERE t.tenant_id = p_tenant
     AND t.id = p_task
     AND t.owner_user_id = p_owner
     AND t.workspace_id = p_workspace
     AND r.status_code = 'SUCCEEDED';

  IF cur_goal_rev IS NULL THEN
    RETURN QUERY SELECT 'DENIED_SCOPE'::text, NULL::jsonb, cur_inc;
    RETURN;
  END IF;

  IF cur_goal_rev <> p_source_revision THEN
    RETURN QUERY SELECT 'STALE_REVISION'::text, NULL::jsonb, cur_inc;
    RETURN;
  END IF;

  IF p_expected_incarnation > 0 AND cur_inc <> p_expected_incarnation THEN
    RETURN QUERY SELECT 'STALE_INCARNATION'::text, NULL::jsonb, cur_inc;
    RETURN;
  END IF;

  PERFORM pg_advisory_xact_lock(
    hashtextextended(
      'mem_extract_exec:' || p_tenant::text || ':' || p_task::text || ':' || p_run::text || ':' || p_source_revision::text,
      0
    )
  );

  SELECT * INTO existing_rec
    FROM agent.memory_extraction_executions e
   WHERE e.tenant_id = p_tenant
     AND e.task_id = p_task
     AND e.run_id = p_run
     AND e.source_revision = p_source_revision
     FOR UPDATE;

  IF FOUND THEN
    IF existing_rec.status = 'COMPLETED' THEN
      RETURN QUERY SELECT 'SKIP_COMPLETED'::text, NULL::jsonb, cur_inc;
      RETURN;
    END IF;
    IF existing_rec.status = 'UNKNOWN' THEN
      RETURN QUERY SELECT 'PARK_UNKNOWN'::text, NULL::jsonb, cur_inc;
      RETURN;
    END IF;
    IF existing_rec.status = 'EXTRACTED' THEN
      UPDATE agent.memory_extraction_executions
         SET worker_id = p_worker_id,
             lease_until = now() + make_interval(secs => bounded_lease),
             restore_incarnation = cur_inc,
             updated_at = now()
       WHERE tenant_id = p_tenant
         AND task_id = p_task
         AND run_id = p_run
         AND source_revision = p_source_revision;
      RETURN QUERY SELECT 'REUSE_EXTRACTED'::text, existing_rec.facts_json, cur_inc;
      RETURN;
    END IF;
    IF existing_rec.status = 'IN_FLIGHT'
       AND existing_rec.lease_until IS NOT NULL
       AND existing_rec.lease_until > now()
       AND existing_rec.worker_id IS DISTINCT FROM p_worker_id THEN
      RETURN QUERY SELECT 'BUSY_IN_FLIGHT'::text, NULL::jsonb, cur_inc;
      RETURN;
    END IF;
    UPDATE agent.memory_extraction_executions
       SET status = 'IN_FLIGHT',
           worker_id = p_worker_id,
           lease_until = now() + make_interval(secs => bounded_lease),
           restore_incarnation = cur_inc,
           updated_at = now()
     WHERE tenant_id = p_tenant
       AND task_id = p_task
       AND run_id = p_run
       AND source_revision = p_source_revision;
    RETURN QUERY SELECT 'PROCEED'::text, NULL::jsonb, cur_inc;
    RETURN;
  END IF;

  INSERT INTO agent.memory_extraction_executions (
    tenant_id, task_id, run_id, source_revision, status, worker_id,
    lease_until, restore_incarnation, facts_json, attempt_id, cost_micro_usd, updated_at
  ) VALUES (
    p_tenant, p_task, p_run, p_source_revision, 'IN_FLIGHT', p_worker_id,
    now() + make_interval(secs => bounded_lease), cur_inc, NULL, NULL, NULL, now()
  );

  RETURN QUERY SELECT 'PROCEED'::text, NULL::jsonb, cur_inc;
END $$;
REVOKE ALL ON FUNCTION agent.memory_extract_acquire_execution(uuid, uuid, uuid, uuid, uuid, bigint, bigint, text, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_extract_acquire_execution(uuid, uuid, uuid, uuid, uuid, bigint, bigint, text, integer)
  TO aiagent_model_gateway;

CREATE FUNCTION agent.memory_extract_record_execution_state(
  p_tenant uuid,
  p_task uuid,
  p_run uuid,
  p_source_revision bigint,
  p_worker_id text,
  p_action text,
  p_facts_json jsonb DEFAULT NULL,
  p_attempt_id uuid DEFAULT NULL,
  p_cost_micro_usd bigint DEFAULT NULL
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE
  affected integer := 0;
BEGIN
  IF p_action NOT IN ('RELEASE', 'EXTRACTED', 'UNKNOWN', 'COMPLETED') THEN
    RAISE EXCEPTION 'invalid execution state action: %', p_action USING ERRCODE = 'invalid_parameter_value';
  END IF;

  PERFORM pg_advisory_xact_lock(
    hashtextextended(
      'mem_extract_exec:' || p_tenant::text || ':' || p_task::text || ':' || p_run::text || ':' || p_source_revision::text,
      0
    )
  );

  IF p_action = 'RELEASE' THEN
    DELETE FROM agent.memory_extraction_executions
     WHERE tenant_id = p_tenant
       AND task_id = p_task
       AND run_id = p_run
       AND source_revision = p_source_revision
       AND worker_id = p_worker_id
       AND status = 'IN_FLIGHT';
    GET DIAGNOSTICS affected = ROW_COUNT;
    RETURN affected > 0;
  END IF;

  UPDATE agent.memory_extraction_executions
     SET status = p_action,
         facts_json = COALESCE(p_facts_json, facts_json),
         attempt_id = COALESCE(p_attempt_id, attempt_id),
         cost_micro_usd = COALESCE(p_cost_micro_usd, cost_micro_usd),
         lease_until = CASE WHEN p_action IN ('COMPLETED', 'UNKNOWN') THEN NULL ELSE lease_until END,
         updated_at = now()
   WHERE tenant_id = p_tenant
     AND task_id = p_task
     AND run_id = p_run
     AND source_revision = p_source_revision
     AND worker_id = p_worker_id;
  GET DIAGNOSTICS affected = ROW_COUNT;
  RETURN affected > 0;
END $$;
REVOKE ALL ON FUNCTION agent.memory_extract_record_execution_state(uuid, uuid, uuid, bigint, text, text, jsonb, uuid, bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_extract_record_execution_state(uuid, uuid, uuid, bigint, text, text, jsonb, uuid, bigint)
  TO aiagent_model_gateway;

CREATE OR REPLACE FUNCTION agent.memory_extract_commit_canonical_idempotent(
  p_tenant uuid,
  p_owner uuid,
  p_workspace uuid,
  p_task uuid,
  p_run uuid,
  p_source_revision bigint,
  p_content_digest text,
  p_memory_id uuid,
  p_artifact_id uuid,
  p_recipient text,
  p_consent_basis text,
  p_observed_at timestamptz,
  p_expires_at timestamptz,
  p_model_version text,
  p_enqueue_index boolean DEFAULT true
) RETURNS TABLE (
  memory_id uuid,
  source_epoch bigint,
  created boolean
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE
  existing_mem uuid;
  cur_epoch bigint;
BEGIN
  IF NOT agent.scope_active(p_tenant, p_owner, p_workspace) THEN
    RAISE EXCEPTION 'scope denied' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT agent.memory_consent_granted(p_tenant, p_owner, p_recipient) THEN
    RAISE EXCEPTION 'memory consent denied' USING ERRCODE = 'insufficient_privilege';
  END IF;

  PERFORM pg_advisory_xact_lock(
    hashtextextended(
      'mem_extract_commit:' || p_tenant::text || ':' || p_task::text || ':' || p_run::text || ':'
      || p_source_revision::text || ':' || p_content_digest,
      0
    )
  );

  SELECT e.memory_id INTO existing_mem
    FROM agent.memory_extraction_idempotency e
   WHERE e.tenant_id = p_tenant
     AND e.task_id = p_task
     AND e.run_id = p_run
     AND e.source_revision = p_source_revision
     AND e.content_digest = p_content_digest;

  IF existing_mem IS NOT NULL THEN
    SELECT COALESCE(mse.source_epoch, 1) INTO cur_epoch
      FROM agent.memory_scope_epochs mse
     WHERE mse.tenant_id = p_tenant AND mse.owner_user_id = p_owner AND mse.task_id = p_task;
    RETURN QUERY SELECT existing_mem, COALESCE(cur_epoch, 1::bigint), false;
    RETURN;
  END IF;

  SELECT c.memory_id, c.source_epoch INTO existing_mem, cur_epoch
    FROM agent.memory_extract_commit_canonical(
      p_tenant, p_owner, p_workspace, p_task, p_memory_id, p_artifact_id,
      p_recipient, p_consent_basis, p_observed_at, p_expires_at, p_model_version, p_enqueue_index
    ) c;

  INSERT INTO agent.memory_extraction_idempotency (
    tenant_id, task_id, run_id, source_revision, content_digest, memory_id
  ) VALUES (
    p_tenant, p_task, p_run, p_source_revision, p_content_digest, existing_mem
  ) ON CONFLICT DO NOTHING;

  RETURN QUERY SELECT existing_mem, cur_epoch, true;
END $$;
REVOKE ALL ON FUNCTION agent.memory_extract_commit_canonical_idempotent(uuid, uuid, uuid, uuid, uuid, bigint, text, uuid, uuid, text, text, timestamptz, timestamptz, text, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_extract_commit_canonical_idempotent(uuid, uuid, uuid, uuid, uuid, bigint, text, uuid, uuid, text, text, timestamptz, timestamptz, text, boolean)
  TO aiagent_model_gateway;

GRANT EXECUTE ON FUNCTION agent.memory_consent_granted(uuid, uuid, text) TO aiagent_model_gateway;
GRANT SELECT ON agent.cost_usage_records TO aiagent_model_gateway;

-- R9-05: pgvector installs the vector type and <=> operator in public schema; include public in search_path
-- for the three SECURITY DEFINER routines that cast/compare ::vector so real pgvector indexing & search work.
ALTER FUNCTION agent.memory_index_commit_vector(uuid, uuid, text, character, integer, jsonb)
  SET search_path = pg_catalog, agent, public;
ALTER FUNCTION agent.memory_semantic_candidates(uuid, uuid, uuid, uuid, bigint, text, text, jsonb, integer)
  SET search_path = pg_catalog, agent, public;
ALTER FUNCTION agent.memory_semantic_candidates_owner(uuid, uuid, uuid, text, jsonb, integer, uuid)
  SET search_path = pg_catalog, agent, public;
