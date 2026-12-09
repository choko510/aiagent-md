-- 0060_r8_idempotent_memory_commit:
-- P1-04: Durable idempotency ledger for canonical memory extraction commits so a worker crash
-- after DB commit and before queue ACK never inserts duplicate agent.memory_records rows.

CREATE TABLE agent.memory_extraction_idempotency (
  tenant_id uuid NOT NULL,
  task_id uuid NOT NULL,
  run_id uuid NOT NULL,
  source_revision bigint NOT NULL CHECK (source_revision >= 1),
  content_digest text NOT NULL CHECK (length(content_digest) BETWEEN 8 AND 128),
  memory_id uuid NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, task_id, run_id, source_revision, content_digest),
  FOREIGN KEY (tenant_id, memory_id) REFERENCES agent.memory_records (tenant_id, id) ON DELETE CASCADE
);

GRANT SELECT, INSERT ON agent.memory_extraction_idempotency TO aiagent_model_gateway, aiagent_api, aiagent_runtime;
GRANT SELECT ON agent.memory_extraction_idempotency TO aiagent_ops;

ALTER TABLE agent.memory_extraction_idempotency ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.memory_extraction_idempotency FORCE ROW LEVEL SECURITY;
CREATE POLICY api_tenant ON agent.memory_extraction_idempotency TO aiagent_api
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
CREATE POLICY service_all ON agent.memory_extraction_idempotency TO aiagent_runtime, aiagent_model_gateway,
  aiagent_tool_gateway, aiagent_relay, aiagent_sentinel, aiagent_ops USING (true) WITH CHECK (true);

CREATE FUNCTION agent.memory_extract_commit_canonical_idempotent(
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
