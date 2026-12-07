-- 0059_r7_execution_closure:
-- R7-01: Least-privilege queue & canonical commit authority for MemoryExtractionWorker under aiagent_model_gateway,
--        plus full conversation transcript fetch (goal_text + run_checkpoints + result_text).
-- R7-03: Enforce workspace_id isolation in agent.memory_semantic_candidates_owner and add authorized
--        owner ciphertext reader for real decrypted keyword fallback on embedding/pgvector failure.

GRANT USAGE ON SCHEMA queue TO aiagent_model_gateway;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA queue TO aiagent_model_gateway;
GRANT SELECT, UPDATE ON queue.jobs, queue.queues TO aiagent_model_gateway;
GRANT SELECT, INSERT, UPDATE ON queue.job_attempts, queue.dead_letters TO aiagent_model_gateway;

CREATE FUNCTION agent.memory_extract_fetch_run_context(
  p_tenant uuid,
  p_owner uuid,
  p_task uuid,
  p_run uuid
) RETURNS TABLE (
  workspace_id uuid,
  goal_revision bigint,
  goal_text text,
  transcript_json jsonb,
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
           COALESCE(
             (SELECT g.goal_text FROM agent.task_goal_revisions g
               WHERE g.tenant_id = t.tenant_id AND g.task_id = t.id
               ORDER BY g.revision DESC LIMIT 1),
             ''
           ) AS goal_text,
           COALESCE(
             (SELECT jsonb_agg(cp.checkpoint_json ORDER BY cp.checkpoint_revision ASC)
                FROM agent.run_checkpoints cp
               WHERE cp.tenant_id = t.tenant_id AND cp.run_id = r.id AND cp.stream = 'main'),
             '[]'::jsonb
           ) AS transcript_json,
           COALESCE(r.result_text, '') AS result_text,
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
REVOKE ALL ON FUNCTION agent.memory_extract_fetch_run_context(uuid, uuid, uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_extract_fetch_run_context(uuid, uuid, uuid, uuid)
  TO aiagent_model_gateway, aiagent_runtime, aiagent_relay;

CREATE FUNCTION agent.memory_extract_commit_canonical(
  p_tenant uuid,
  p_owner uuid,
  p_workspace uuid,
  p_task uuid,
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
  cur_inc bigint;
  cur_epoch bigint;
  job_id uuid;
BEGIN
  IF NOT agent.scope_active(p_tenant, p_owner, p_workspace) THEN
    RAISE EXCEPTION 'scope denied' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT agent.memory_consent_granted(p_tenant, p_owner, p_recipient) THEN
    RAISE EXCEPTION 'memory consent denied' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM agent.tasks
     WHERE tenant_id = p_tenant AND id = p_task AND owner_user_id = p_owner AND workspace_id = p_workspace
  ) THEN
    RAISE EXCEPTION 'task scope denied' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT agent.memory_artifact_usable(p_tenant, p_owner, p_task, p_artifact_id) THEN
    RAISE EXCEPTION 'memory artifact unavailable' USING ERRCODE = 'no_data_found';
  END IF;

  INSERT INTO agent.memory_scope_epochs (tenant_id, owner_user_id, task_id)
  VALUES (p_tenant, p_owner, p_task)
  ON CONFLICT DO NOTHING;

  SELECT mse.source_epoch INTO cur_epoch
    FROM agent.memory_scope_epochs mse
   WHERE mse.tenant_id = p_tenant AND mse.owner_user_id = p_owner AND mse.task_id = p_task
     FOR UPDATE;

  INSERT INTO agent.memory_records (
    tenant_id, owner_user_id, task_id, id, source_artifact_id, projection_artifact_id,
    recipient, consent_basis, observed_at, expires_at
  ) VALUES (
    p_tenant, p_owner, p_task, p_memory_id, p_artifact_id, p_artifact_id,
    p_recipient, p_consent_basis, p_observed_at, p_expires_at
  );

  INSERT INTO agent.memory_record_revisions (
    tenant_id, owner_user_id, task_id, memory_id, revision, change_kind,
    recipient, consent_basis, expires_at, actor_user_id
  ) VALUES (
    p_tenant, p_owner, p_task, p_memory_id, 1, 'created',
    p_recipient, p_consent_basis, p_expires_at, p_owner
  );

  IF p_enqueue_index THEN
    SELECT s.restore_incarnation INTO cur_inc FROM agent.schema_control s WHERE s.singleton;
    job_id := gen_random_uuid();
    INSERT INTO agent.memory_index_jobs (
      tenant_id, id, owner_user_id, task_id, memory_id, job_kind,
      target_revision, target_source_epoch, restore_incarnation, embedding_model_version, dedupe_key
    ) VALUES (
      p_tenant, job_id, p_owner, p_task, p_memory_id, 'upsert',
      1, cur_epoch, cur_inc, p_model_version,
      left('upsert:' || p_memory_id::text || ':1:' || cur_epoch::text || ':' || cur_inc::text || ':' || p_model_version, 256)
    ) ON CONFLICT (tenant_id, dedupe_key) DO NOTHING;
  END IF;

  RETURN QUERY SELECT p_memory_id, cur_epoch, true;
END $$;
REVOKE ALL ON FUNCTION agent.memory_extract_commit_canonical(uuid, uuid, uuid, uuid, uuid, uuid, text, text, timestamptz, timestamptz, text, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_extract_commit_canonical(uuid, uuid, uuid, uuid, uuid, uuid, text, text, timestamptz, timestamptz, text, boolean)
  TO aiagent_model_gateway;

-- R7-03: Enforce workspace_id isolation in owner-scoped semantic search
CREATE OR REPLACE FUNCTION agent.memory_semantic_candidates_owner(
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
    || ' JOIN agent.tasks t ON t.tenant_id = m.tenant_id AND t.id = m.task_id'
    || ' WHERE v.tenant_id = $2 AND v.owner_user_id = $3 AND t.workspace_id = $4'
    || '   AND ($5::uuid IS NULL OR v.task_id = $5::uuid)'
    || '   AND v.embedding_model_version = $6 AND v.restore_incarnation = $7'
    || '   AND v.embedding_vector IS NOT NULL'
    || '   AND m.revoked_at IS NULL AND m.expires_at > clock_timestamp()'
    || '   AND m.revision = v.revision'
    || '   AND agent.memory_consent_granted($2, $3, m.recipient)'
    || ' ORDER BY v.embedding_vector <=> ($1)::vector ASC, v.memory_id ASC'
    || ' LIMIT $8'
    USING p_query_vector::text, p_tenant, p_owner, p_workspace, p_task, p_model_version, cur_inc, bounded_limit;
END $$;

-- R7-03: Authorized owner ciphertext reader for real keyword fallback when embedding/pgvector is unavailable
CREATE FUNCTION agent.memory_owner_fetch_authorized_ciphertexts(
  p_tenant uuid,
  p_owner uuid,
  p_workspace uuid,
  p_task uuid DEFAULT NULL,
  p_limit integer DEFAULT 40
) RETURNS TABLE (
  memory_id uuid,
  task_id uuid,
  run_id uuid,
  revision bigint,
  projection_artifact_id uuid,
  key_id text,
  nonce bytea,
  ciphertext bytea,
  content_sha256 char(64),
  byte_length integer
)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE bounded_limit integer := greatest(1, least(coalesce(p_limit, 40), 100));
BEGIN
  IF NOT agent.scope_active(p_tenant, p_owner, p_workspace) THEN
    RAISE EXCEPTION 'owner scope denied' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN QUERY
    SELECT m.id AS memory_id,
           m.task_id,
           a.run_id,
           m.revision,
           m.projection_artifact_id,
           a.key_id,
           a.nonce,
           a.ciphertext,
           a.content_sha256,
           a.byte_length
      FROM agent.memory_records m
      JOIN agent.tasks t ON t.tenant_id = m.tenant_id AND t.id = m.task_id
      JOIN agent.context_artifacts a
        ON a.tenant_id = m.tenant_id AND a.id = m.projection_artifact_id
     WHERE m.tenant_id = p_tenant
       AND m.owner_user_id = p_owner
       AND t.workspace_id = p_workspace
       AND (p_task IS NULL OR m.task_id = p_task)
       AND m.revoked_at IS NULL
       AND m.expires_at > clock_timestamp()
       AND a.revoked_at IS NULL
       AND agent.memory_consent_granted(p_tenant, p_owner, m.recipient)
     ORDER BY m.observed_at DESC, m.id DESC
     LIMIT bounded_limit;
END $$;
REVOKE ALL ON FUNCTION agent.memory_owner_fetch_authorized_ciphertexts(uuid, uuid, uuid, uuid, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_owner_fetch_authorized_ciphertexts(uuid, uuid, uuid, uuid, integer)
  TO aiagent_model_gateway;
