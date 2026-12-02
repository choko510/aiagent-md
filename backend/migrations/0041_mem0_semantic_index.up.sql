-- 0041_mem0_semantic_index: durable semantic index jobs/cursors/receipts and non-plaintext vector table.
--
-- Security & at-rest boundary:
--   * Plaintext Memory text remains AES-256-GCM encrypted in agent.context_artifacts.
--   * agent.memory_semantic_vectors stores ONLY scope/revision/epoch/incarnation/model_version,
--     content_digest (SHA-256) and vector payload — NEVER plaintext, PII, secrets, or keys.
--   * Searchable dense embeddings are derived representations; therefore semantic indexing is
--     default-OFF, hard-off in production, consent-gated, and purged on revocation/rebuild.
--   * Optional pgvector compatibility: standard postgres:16 ships without pgvector. The DO block
--     below enables pgvector only when available to the migration owner and NEVER executes DDL at
--     application startup. When vector is absent, runtime probes degrade cleanly to keyword search.

CREATE TABLE agent.memory_index_jobs (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  task_id uuid NOT NULL,
  memory_id uuid NOT NULL,
  job_kind text NOT NULL CHECK (job_kind IN ('upsert', 'delete', 'reindex')),
  target_revision bigint NOT NULL CHECK (target_revision >= 1),
  target_source_epoch bigint NOT NULL CHECK (target_source_epoch >= 1),
  restore_incarnation bigint NOT NULL CHECK (restore_incarnation >= 1),
  embedding_model_version text NOT NULL CHECK (length(embedding_model_version) BETWEEN 1 AND 128),
  status text NOT NULL DEFAULT 'pending' CHECK (
    status IN ('pending', 'processing', 'succeeded', 'rejected_stale', 'failed', 'dead_letter')
  ),
  attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  max_attempts integer NOT NULL DEFAULT 5 CHECK (max_attempts BETWEEN 1 AND 20),
  last_error_code text CHECK (last_error_code IS NULL OR length(last_error_code) BETWEEN 1 AND 128),
  lease_owner text CHECK (lease_owner IS NULL OR length(lease_owner) BETWEEN 1 AND 128),
  lease_expires_at timestamptz,
  next_retry_at timestamptz NOT NULL DEFAULT now(),
  dedupe_key text NOT NULL CHECK (length(dedupe_key) BETWEEN 1 AND 256),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  completed_at timestamptz,
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, dedupe_key),
  FOREIGN KEY (tenant_id, memory_id) REFERENCES agent.memory_records(tenant_id, id),
  FOREIGN KEY (tenant_id, owner_user_id, task_id) REFERENCES agent.memory_scope_epochs(tenant_id, owner_user_id, task_id),
  CHECK (status <> 'processing' OR (lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL))
);

CREATE INDEX memory_index_jobs_claim_idx
  ON agent.memory_index_jobs (next_retry_at, created_at, id)
  WHERE status IN ('pending', 'processing');

CREATE INDEX memory_index_jobs_memory_idx
  ON agent.memory_index_jobs (tenant_id, owner_user_id, task_id, memory_id, target_revision DESC);

CREATE TABLE agent.memory_index_cursors (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  task_id uuid NOT NULL,
  embedding_model_version text NOT NULL CHECK (length(embedding_model_version) BETWEEN 1 AND 128),
  last_indexed_source_epoch bigint NOT NULL DEFAULT 0 CHECK (last_indexed_source_epoch >= 0),
  restore_incarnation bigint NOT NULL DEFAULT 1 CHECK (restore_incarnation >= 1),
  rebuild_requested_at timestamptz,
  last_rebuilt_at timestamptz,
  status text NOT NULL DEFAULT 'idle' CHECK (status IN ('idle', 'rebuilding', 'ready', 'degraded')),
  last_error_code text CHECK (last_error_code IS NULL OR length(last_error_code) BETWEEN 1 AND 128),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, owner_user_id, task_id, embedding_model_version),
  FOREIGN KEY (tenant_id, owner_user_id, task_id) REFERENCES agent.memory_scope_epochs(tenant_id, owner_user_id, task_id)
);

CREATE TABLE agent.memory_index_receipts (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  job_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  task_id uuid NOT NULL,
  memory_id uuid NOT NULL,
  revision bigint NOT NULL CHECK (revision >= 1),
  source_epoch bigint NOT NULL CHECK (source_epoch >= 1),
  restore_incarnation bigint NOT NULL CHECK (restore_incarnation >= 1),
  embedding_model_version text NOT NULL CHECK (length(embedding_model_version) BETWEEN 1 AND 128),
  outcome text NOT NULL CHECK (outcome IN ('indexed', 'deleted', 'rejected_stale', 'failed')),
  reason_code text CHECK (reason_code IS NULL OR length(reason_code) BETWEEN 1 AND 128),
  content_digest char(64) CHECK (content_digest IS NULL OR content_digest ~ '^[0-9a-f]{64}$'),
  recorded_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, job_id),
  FOREIGN KEY (tenant_id, job_id) REFERENCES agent.memory_index_jobs(tenant_id, id)
);

CREATE INDEX memory_index_receipts_owner_idx
  ON agent.memory_index_receipts (tenant_id, owner_user_id, task_id, recorded_at DESC);

CREATE TABLE agent.memory_semantic_vectors (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  task_id uuid NOT NULL,
  memory_id uuid NOT NULL,
  revision bigint NOT NULL CHECK (revision >= 1),
  source_epoch bigint NOT NULL CHECK (source_epoch >= 1),
  restore_incarnation bigint NOT NULL CHECK (restore_incarnation >= 1),
  embedding_model_version text NOT NULL CHECK (length(embedding_model_version) BETWEEN 1 AND 128),
  content_digest char(64) NOT NULL CHECK (content_digest ~ '^[0-9a-f]{64}$'),
  vector_dims integer NOT NULL CHECK (vector_dims BETWEEN 1 AND 4096),
  embedding_json jsonb NOT NULL CHECK (jsonb_typeof(embedding_json) = 'array'),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, memory_id, embedding_model_version),
  FOREIGN KEY (tenant_id, memory_id) REFERENCES agent.memory_records(tenant_id, id),
  FOREIGN KEY (tenant_id, owner_user_id, task_id) REFERENCES agent.memory_scope_epochs(tenant_id, owner_user_id, task_id)
);

CREATE INDEX memory_semantic_vectors_scope_idx
  ON agent.memory_semantic_vectors (tenant_id, owner_user_id, task_id, embedding_model_version, restore_incarnation);

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector') THEN
    BEGIN
      CREATE EXTENSION IF NOT EXISTS vector;
    EXCEPTION WHEN insufficient_privilege OR undefined_file OR feature_not_supported THEN
      NULL;
    END;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
    ALTER TABLE agent.memory_semantic_vectors ADD COLUMN IF NOT EXISTS embedding_vector vector;
  END IF;
END $$;

-- ---------------------------------------------------------------- FORCE RLS & least-privilege grants
ALTER TABLE agent.memory_index_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.memory_index_jobs FORCE ROW LEVEL SECURITY;
ALTER TABLE agent.memory_index_cursors ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.memory_index_cursors FORCE ROW LEVEL SECURITY;
ALTER TABLE agent.memory_index_receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.memory_index_receipts FORCE ROW LEVEL SECURITY;
ALTER TABLE agent.memory_semantic_vectors ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.memory_semantic_vectors FORCE ROW LEVEL SECURITY;

REVOKE ALL ON agent.memory_index_jobs, agent.memory_index_cursors,
  agent.memory_index_receipts, agent.memory_semantic_vectors FROM PUBLIC;

CREATE POLICY memory_index_jobs_api_scope ON agent.memory_index_jobs TO aiagent_api
  USING (
    tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid
    AND owner_user_id = coalesce(
      nullif(current_setting('aiagent.memory_owner', true), ''),
      nullif(current_setting('aiagent.owner_user_id', true), '')
    )::uuid
  )
  WITH CHECK (
    tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid
    AND owner_user_id = coalesce(
      nullif(current_setting('aiagent.memory_owner', true), ''),
      nullif(current_setting('aiagent.owner_user_id', true), '')
    )::uuid
  );

CREATE POLICY memory_index_cursors_api_scope ON agent.memory_index_cursors TO aiagent_api
  USING (
    tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid
    AND owner_user_id = coalesce(
      nullif(current_setting('aiagent.memory_owner', true), ''),
      nullif(current_setting('aiagent.owner_user_id', true), '')
    )::uuid
  )
  WITH CHECK (
    tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid
    AND owner_user_id = coalesce(
      nullif(current_setting('aiagent.memory_owner', true), ''),
      nullif(current_setting('aiagent.owner_user_id', true), '')
    )::uuid
  );

CREATE POLICY memory_index_receipts_api_scope ON agent.memory_index_receipts TO aiagent_api
  USING (
    tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid
    AND owner_user_id = coalesce(
      nullif(current_setting('aiagent.memory_owner', true), ''),
      nullif(current_setting('aiagent.owner_user_id', true), '')
    )::uuid
  );

CREATE POLICY memory_semantic_vectors_api_deny ON agent.memory_semantic_vectors TO aiagent_api
  USING (false) WITH CHECK (false);

CREATE POLICY memory_index_jobs_ops_all ON agent.memory_index_jobs TO aiagent_ops USING (true) WITH CHECK (true);
CREATE POLICY memory_index_cursors_ops_all ON agent.memory_index_cursors TO aiagent_ops USING (true) WITH CHECK (true);
CREATE POLICY memory_index_receipts_ops_all ON agent.memory_index_receipts TO aiagent_ops USING (true) WITH CHECK (true);
CREATE POLICY memory_semantic_vectors_ops_all ON agent.memory_semantic_vectors TO aiagent_ops USING (true) WITH CHECK (true);

GRANT SELECT, INSERT, UPDATE ON agent.memory_index_jobs, agent.memory_index_cursors TO aiagent_api;
GRANT SELECT ON agent.memory_index_receipts TO aiagent_api;
GRANT SELECT, DELETE ON agent.memory_index_jobs, agent.memory_index_cursors,
  agent.memory_index_receipts, agent.memory_semantic_vectors TO aiagent_ops;

-- ---------------------------------------------------------------- SECURITY DEFINER routines (Model Gateway)
CREATE FUNCTION agent.pgvector_available() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
  SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')
     AND EXISTS (
       SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'agent' AND table_name = 'memory_semantic_vectors' AND column_name = 'embedding_vector'
     )
$$;
REVOKE ALL ON FUNCTION agent.pgvector_available() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.pgvector_available() TO
  aiagent_api, aiagent_runtime, aiagent_model_gateway, aiagent_ops;

CREATE FUNCTION agent.memory_index_claim_jobs(
  p_worker text, p_limit integer DEFAULT 20, p_lease_seconds integer DEFAULT 60
) RETURNS TABLE(
  tenant_id uuid,
  job_id uuid,
  owner_user_id uuid,
  task_id uuid,
  memory_id uuid,
  job_kind text,
  target_revision bigint,
  target_source_epoch bigint,
  restore_incarnation bigint,
  embedding_model_version text,
  attempts integer,
  max_attempts integer
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE bounded_limit integer := greatest(1, least(coalesce(p_limit, 20), 100));
DECLARE bounded_lease integer := greatest(5, least(coalesce(p_lease_seconds, 60), 600));
BEGIN
  IF p_worker IS NULL OR length(trim(p_worker)) = 0 OR length(p_worker) > 128 THEN
    RAISE EXCEPTION 'invalid worker id' USING ERRCODE = 'check_violation';
  END IF;
  RETURN QUERY
    WITH picked AS (
      SELECT j.tenant_id, j.id
        FROM agent.memory_index_jobs j
       WHERE (j.status = 'pending' AND j.next_retry_at <= clock_timestamp())
          OR (j.status = 'processing' AND j.lease_expires_at <= clock_timestamp())
       ORDER BY j.next_retry_at ASC, j.created_at ASC, j.id ASC
       LIMIT bounded_limit
       FOR UPDATE OF j SKIP LOCKED
    ),
    updated AS (
      UPDATE agent.memory_index_jobs j
         SET status = 'processing',
             lease_owner = p_worker,
             lease_expires_at = clock_timestamp() + make_interval(secs => bounded_lease),
             attempts = j.attempts + 1,
             updated_at = now()
        FROM picked p
       WHERE j.tenant_id = p.tenant_id AND j.id = p.id
       RETURNING j.tenant_id, j.id AS job_id, j.owner_user_id, j.task_id, j.memory_id,
                 j.job_kind, j.target_revision, j.target_source_epoch, j.restore_incarnation,
                 j.embedding_model_version, j.attempts, j.max_attempts
    )
    SELECT * FROM updated;
END $$;
REVOKE ALL ON FUNCTION agent.memory_index_claim_jobs(text, integer, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_index_claim_jobs(text, integer, integer) TO aiagent_model_gateway, aiagent_ops;

CREATE FUNCTION agent.memory_index_fetch_ciphertext(
  p_tenant uuid, p_owner uuid, p_task uuid, p_memory uuid, p_job uuid, p_worker text
) RETURNS TABLE(
  run_id uuid,
  projection_artifact_id uuid,
  source_artifact_id uuid,
  observed_at timestamptz,
  expires_at timestamptz,
  consent_basis text,
  consent_ok boolean,
  content_sha256 char(64),
  byte_length integer,
  nonce bytea,
  ciphertext bytea,
  key_id text,
  recipient text,
  current_revision bigint,
  current_source_epoch bigint,
  current_restore_incarnation bigint
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE j record;
DECLARE m record;
DECLARE cur_epoch bigint;
DECLARE cur_inc bigint;
DECLARE has_consent boolean;
BEGIN
  IF NOT agent.memory_restore_ready(p_tenant, p_owner, p_task) THEN
    RAISE EXCEPTION 'memory restore reconciliation required' USING ERRCODE = 'insufficient_privilege';
  END IF;
  SELECT * INTO j FROM agent.memory_index_jobs jb
   WHERE jb.tenant_id = p_tenant AND jb.id = p_job AND jb.owner_user_id = p_owner
     AND jb.task_id = p_task AND jb.memory_id = p_memory
     AND jb.status = 'processing' AND jb.lease_owner = p_worker AND jb.lease_expires_at > clock_timestamp();
  IF NOT FOUND THEN
    RAISE EXCEPTION 'index job lease invalid' USING ERRCODE = 'insufficient_privilege';
  END IF;
  SELECT s.restore_incarnation INTO cur_inc FROM agent.schema_control s WHERE s.singleton;
  IF cur_inc IS NULL OR cur_inc <> j.restore_incarnation THEN
    RETURN;
  END IF;
  SELECT e.source_epoch INTO cur_epoch FROM agent.memory_scope_epochs e
   WHERE e.tenant_id = p_tenant AND e.owner_user_id = p_owner AND e.task_id = p_task;
  IF cur_epoch IS NULL OR cur_epoch < j.target_source_epoch THEN
    RETURN;
  END IF;
  SELECT mr.*, t.workspace_id INTO m
    FROM agent.memory_records mr
    JOIN agent.tasks t ON t.tenant_id = mr.tenant_id AND t.id = mr.task_id
   WHERE mr.tenant_id = p_tenant AND mr.owner_user_id = p_owner AND mr.task_id = p_task AND mr.id = p_memory;
  IF NOT FOUND OR m.revoked_at IS NOT NULL OR m.expires_at <= clock_timestamp()
     OR m.revision <> j.target_revision
     OR NOT agent.scope_active(p_tenant, p_owner, m.workspace_id) THEN
    RETURN;
  END IF;
  IF EXISTS (
    SELECT 1 FROM agent.memory_index_jobs newer
     WHERE newer.tenant_id = p_tenant AND newer.memory_id = p_memory AND newer.id <> p_job
       AND (newer.target_revision > j.target_revision
            OR (newer.target_revision = j.target_revision AND newer.job_kind = 'delete')
            OR newer.target_source_epoch > j.target_source_epoch)
  ) THEN
    RETURN;
  END IF;
  SELECT EXISTS (
    SELECT 1 FROM agent.memory_consents mc
     WHERE mc.tenant_id = p_tenant AND mc.owner_user_id = p_owner
       AND mc.recipient = split_part(j.embedding_model_version, ':', 1)
       AND mc.revoked_at IS NULL
  ) INTO has_consent;
  RETURN QUERY
    SELECT a.run_id, m.projection_artifact_id, m.source_artifact_id, m.observed_at, m.expires_at,
           m.consent_basis, has_consent, a.content_sha256, a.byte_length, a.nonce, a.ciphertext, a.key_id,
           m.recipient, m.revision, cur_epoch, cur_inc
      FROM agent.context_artifacts a
     WHERE a.tenant_id = p_tenant AND a.owner_user_id = p_owner AND a.task_id = p_task
       AND a.id = m.projection_artifact_id AND a.kind = 'raw'
       AND a.revoked_at IS NULL AND a.expires_at > clock_timestamp();
END $$;
REVOKE ALL ON FUNCTION agent.memory_index_fetch_ciphertext(uuid, uuid, uuid, uuid, uuid, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_index_fetch_ciphertext(uuid, uuid, uuid, uuid, uuid, text)
  TO aiagent_model_gateway;

CREATE FUNCTION agent.memory_index_commit_vector(
  p_tenant uuid, p_job uuid, p_worker text, p_content_digest char(64),
  p_vector_dims integer, p_embedding_json jsonb
) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE j record;
DECLARE m record;
DECLARE cur_epoch bigint;
DECLARE cur_inc bigint;
DECLARE newer_exists boolean;
DECLARE rec_id uuid;
BEGIN
  SELECT * INTO j FROM agent.memory_index_jobs jb
   WHERE jb.tenant_id = p_tenant AND jb.id = p_job
     AND jb.status = 'processing' AND jb.lease_owner = p_worker AND jb.lease_expires_at > clock_timestamp()
   FOR UPDATE;
  IF NOT FOUND THEN
    RETURN 'invalid_lease';
  END IF;
  SELECT s.restore_incarnation INTO cur_inc FROM agent.schema_control s WHERE s.singleton;
  SELECT e.source_epoch INTO cur_epoch FROM agent.memory_scope_epochs e
   WHERE e.tenant_id = p_tenant AND e.owner_user_id = j.owner_user_id AND e.task_id = j.task_id
   FOR SHARE;
  SELECT mr.*, t.workspace_id INTO m
    FROM agent.memory_records mr
    JOIN agent.tasks t ON t.tenant_id = mr.tenant_id AND t.id = mr.task_id
   WHERE mr.tenant_id = p_tenant AND mr.owner_user_id = j.owner_user_id
     AND mr.task_id = j.task_id AND mr.id = j.memory_id
   FOR SHARE OF mr;
  SELECT EXISTS (
    SELECT 1 FROM agent.memory_index_jobs newer
     WHERE newer.tenant_id = p_tenant AND newer.memory_id = j.memory_id AND newer.id <> j.id
       AND (newer.target_revision > j.target_revision
            OR (newer.target_revision = j.target_revision AND newer.job_kind = 'delete')
            OR newer.target_source_epoch > j.target_source_epoch)
  ) INTO newer_exists;
  IF NOT FOUND OR m.revoked_at IS NOT NULL OR m.expires_at <= clock_timestamp()
     OR m.revision <> j.target_revision
     OR cur_inc IS NULL OR cur_inc <> j.restore_incarnation
     OR cur_epoch IS NULL OR cur_epoch < j.target_source_epoch
     OR newer_exists
     OR NOT agent.memory_restore_ready(p_tenant, j.owner_user_id, j.task_id)
     OR NOT agent.scope_active(p_tenant, j.owner_user_id, m.workspace_id) THEN
    DELETE FROM agent.memory_semantic_vectors v
     WHERE v.tenant_id = p_tenant AND v.memory_id = j.memory_id
       AND (m.revoked_at IS NOT NULL OR v.revision <= j.target_revision);
    UPDATE agent.memory_index_jobs
       SET status = 'rejected_stale', last_error_code = 'STALE_INDEX_JOB',
           lease_owner = NULL, lease_expires_at = NULL, completed_at = now(), updated_at = now()
     WHERE tenant_id = p_tenant AND id = j.id;
    rec_id := (md5(j.id::text || ':receipt'))::uuid;
    INSERT INTO agent.memory_index_receipts(
      tenant_id, id, job_id, owner_user_id, task_id, memory_id, revision, source_epoch,
      restore_incarnation, embedding_model_version, outcome, reason_code, content_digest
    ) VALUES (
      p_tenant, rec_id, j.id, j.owner_user_id, j.task_id, j.memory_id, j.target_revision,
      coalesce(cur_epoch, j.target_source_epoch), coalesce(cur_inc, j.restore_incarnation),
      j.embedding_model_version, 'rejected_stale', 'STALE_INDEX_JOB', p_content_digest
    ) ON CONFLICT DO NOTHING;
    RETURN 'rejected_stale';
  END IF;

  INSERT INTO agent.memory_semantic_vectors(
    tenant_id, owner_user_id, task_id, memory_id, revision, source_epoch,
    restore_incarnation, embedding_model_version, content_digest, vector_dims, embedding_json, updated_at
  ) VALUES (
    p_tenant, j.owner_user_id, j.task_id, j.memory_id, m.revision, cur_epoch,
    cur_inc, j.embedding_model_version, p_content_digest, p_vector_dims, p_embedding_json, now()
  )
  ON CONFLICT (tenant_id, memory_id, embedding_model_version) DO UPDATE
    SET revision = excluded.revision,
        source_epoch = excluded.source_epoch,
        restore_incarnation = excluded.restore_incarnation,
        content_digest = excluded.content_digest,
        vector_dims = excluded.vector_dims,
        embedding_json = excluded.embedding_json,
        updated_at = now()
   WHERE agent.memory_semantic_vectors.revision < excluded.revision
      OR (agent.memory_semantic_vectors.revision = excluded.revision
          AND agent.memory_semantic_vectors.restore_incarnation <= excluded.restore_incarnation);

  IF agent.pgvector_available() THEN
    EXECUTE 'UPDATE agent.memory_semantic_vectors SET embedding_vector = ($1)::vector'
         || ' WHERE tenant_id = $2 AND memory_id = $3 AND embedding_model_version = $4'
      USING p_embedding_json::text, p_tenant, j.memory_id, j.embedding_model_version;
  END IF;

  UPDATE agent.memory_index_jobs
     SET status = 'succeeded', last_error_code = NULL,
         lease_owner = NULL, lease_expires_at = NULL, completed_at = now(), updated_at = now()
   WHERE tenant_id = p_tenant AND id = j.id;

  INSERT INTO agent.memory_index_cursors(
    tenant_id, owner_user_id, task_id, embedding_model_version,
    last_indexed_source_epoch, restore_incarnation, last_rebuilt_at, status, last_error_code, updated_at
  ) VALUES (
    p_tenant, j.owner_user_id, j.task_id, j.embedding_model_version,
    cur_epoch, cur_inc, now(), 'ready', NULL, now()
  )
  ON CONFLICT (tenant_id, owner_user_id, task_id, embedding_model_version) DO UPDATE
    SET last_indexed_source_epoch = greatest(agent.memory_index_cursors.last_indexed_source_epoch, excluded.last_indexed_source_epoch),
        restore_incarnation = excluded.restore_incarnation,
        last_rebuilt_at = CASE WHEN j.job_kind = 'reindex' THEN now() ELSE agent.memory_index_cursors.last_rebuilt_at END,
        status = 'ready',
        last_error_code = NULL,
        updated_at = now();

  rec_id := (md5(j.id::text || ':receipt'))::uuid;
  INSERT INTO agent.memory_index_receipts(
    tenant_id, id, job_id, owner_user_id, task_id, memory_id, revision, source_epoch,
    restore_incarnation, embedding_model_version, outcome, reason_code, content_digest
  ) VALUES (
    p_tenant, rec_id, j.id, j.owner_user_id, j.task_id, j.memory_id, m.revision, cur_epoch,
    cur_inc, j.embedding_model_version, 'indexed', NULL, p_content_digest
  ) ON CONFLICT DO NOTHING;

  RETURN 'indexed';
END $$;
REVOKE ALL ON FUNCTION agent.memory_index_commit_vector(uuid, uuid, text, char(64), integer, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_index_commit_vector(uuid, uuid, text, char(64), integer, jsonb)
  TO aiagent_model_gateway;

CREATE FUNCTION agent.memory_index_complete_delete(
  p_tenant uuid, p_job uuid, p_worker text, p_reason text DEFAULT NULL
) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE j record;
DECLARE rec_id uuid;
BEGIN
  SELECT * INTO j FROM agent.memory_index_jobs jb
   WHERE jb.tenant_id = p_tenant AND jb.id = p_job
     AND jb.status = 'processing' AND jb.lease_owner = p_worker AND jb.lease_expires_at > clock_timestamp()
   FOR UPDATE;
  IF NOT FOUND THEN
    RETURN 'invalid_lease';
  END IF;
  DELETE FROM agent.memory_semantic_vectors v
   WHERE v.tenant_id = p_tenant AND v.memory_id = j.memory_id;
  UPDATE agent.memory_index_jobs
     SET status = 'succeeded', last_error_code = p_reason,
         lease_owner = NULL, lease_expires_at = NULL, completed_at = now(), updated_at = now()
   WHERE tenant_id = p_tenant AND id = j.id;
  rec_id := (md5(j.id::text || ':receipt'))::uuid;
  INSERT INTO agent.memory_index_receipts(
    tenant_id, id, job_id, owner_user_id, task_id, memory_id, revision, source_epoch,
    restore_incarnation, embedding_model_version, outcome, reason_code, content_digest
  ) VALUES (
    p_tenant, rec_id, j.id, j.owner_user_id, j.task_id, j.memory_id, j.target_revision,
    j.target_source_epoch, j.restore_incarnation, j.embedding_model_version, 'deleted', p_reason, NULL
  ) ON CONFLICT DO NOTHING;
  RETURN 'deleted';
END $$;
REVOKE ALL ON FUNCTION agent.memory_index_complete_delete(uuid, uuid, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_index_complete_delete(uuid, uuid, text, text) TO aiagent_model_gateway;

CREATE FUNCTION agent.memory_index_fail_job(
  p_tenant uuid, p_job uuid, p_worker text, p_error_code text, p_stale boolean DEFAULT false
) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE j record;
DECLARE next_status text;
DECLARE rec_id uuid;
BEGIN
  SELECT * INTO j FROM agent.memory_index_jobs jb
   WHERE jb.tenant_id = p_tenant AND jb.id = p_job
     AND jb.status = 'processing' AND jb.lease_owner = p_worker
   FOR UPDATE;
  IF NOT FOUND THEN
    RETURN 'invalid_lease';
  END IF;
  IF p_stale THEN
    next_status := 'rejected_stale';
  ELSIF j.attempts >= j.max_attempts THEN
    next_status := 'dead_letter';
  ELSE
    next_status := 'pending';
  END IF;
  UPDATE agent.memory_index_jobs
     SET status = next_status,
         last_error_code = left(coalesce(p_error_code, 'INDEX_ERROR'), 128),
         lease_owner = NULL,
         lease_expires_at = NULL,
         next_retry_at = CASE WHEN next_status = 'pending'
                              THEN clock_timestamp() + make_interval(secs => least(60, 2 * greatest(1, j.attempts)))
                              ELSE next_retry_at END,
         completed_at = CASE WHEN next_status IN ('rejected_stale', 'dead_letter') THEN now() ELSE NULL END,
         updated_at = now()
   WHERE tenant_id = p_tenant AND id = j.id;
  IF next_status IN ('rejected_stale', 'dead_letter') THEN
    rec_id := (md5(j.id::text || ':receipt'))::uuid;
    INSERT INTO agent.memory_index_receipts(
      tenant_id, id, job_id, owner_user_id, task_id, memory_id, revision, source_epoch,
      restore_incarnation, embedding_model_version, outcome, reason_code, content_digest
    ) VALUES (
      p_tenant, rec_id, j.id, j.owner_user_id, j.task_id, j.memory_id, j.target_revision,
      j.target_source_epoch, j.restore_incarnation, j.embedding_model_version,
      CASE WHEN next_status = 'rejected_stale' THEN 'rejected_stale' ELSE 'failed' END,
      left(coalesce(p_error_code, 'INDEX_ERROR'), 128),
      NULL
    ) ON CONFLICT DO NOTHING;
  END IF;
  RETURN next_status;
END $$;
REVOKE ALL ON FUNCTION agent.memory_index_fail_job(uuid, uuid, text, text, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_index_fail_job(uuid, uuid, text, text, boolean) TO aiagent_model_gateway;

CREATE FUNCTION agent.memory_semantic_candidates(
  p_tenant uuid, p_owner uuid, p_task uuid, p_run uuid, p_lease bigint, p_worker text,
  p_model_version text, p_query_vector jsonb, p_limit integer DEFAULT 40
) RETURNS TABLE(
  memory_id uuid,
  revision bigint,
  source_epoch bigint,
  embedding_model_version text,
  content_digest char(64),
  score double precision
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE bounded_limit integer := greatest(1, least(coalesce(p_limit, 40), 80));
DECLARE cur_inc bigint;
BEGIN
  IF NOT agent.context_claim_valid(p_tenant, p_owner, p_task, p_run, p_lease, p_worker)
     OR NOT agent.memory_restore_ready(p_tenant, p_owner, p_task) THEN
    RAISE EXCEPTION 'context claim denied' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT agent.pgvector_available() THEN
    RAISE EXCEPTION 'PGVECTOR_UNAVAILABLE' USING ERRCODE = 'feature_not_supported';
  END IF;
  SELECT s.restore_incarnation INTO cur_inc FROM agent.schema_control s WHERE s.singleton;
  RETURN QUERY EXECUTE
    'SELECT v.memory_id, v.revision, v.source_epoch, v.embedding_model_version, v.content_digest,'
    || ' greatest(0.0::double precision, 1.0::double precision - (v.embedding_vector <=> ($1)::vector)::double precision) AS score'
    || ' FROM agent.memory_semantic_vectors v'
    || ' JOIN agent.memory_records m ON m.tenant_id = v.tenant_id AND m.id = v.memory_id'
    || ' WHERE v.tenant_id = $2 AND v.owner_user_id = $3 AND v.task_id = $4'
    || '   AND v.embedding_model_version = $5 AND v.restore_incarnation = $6'
    || '   AND v.embedding_vector IS NOT NULL'
    || '   AND m.revoked_at IS NULL AND m.expires_at > clock_timestamp()'
    || '   AND m.revision = v.revision'
    || ' ORDER BY v.embedding_vector <=> ($1)::vector ASC, v.memory_id ASC'
    || ' LIMIT $7'
    USING p_query_vector::text, p_tenant, p_owner, p_task, p_model_version, cur_inc, bounded_limit;
END $$;
REVOKE ALL ON FUNCTION agent.memory_semantic_candidates(uuid, uuid, uuid, uuid, bigint, text, text, jsonb, integer)
  FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_semantic_candidates(uuid, uuid, uuid, uuid, bigint, text, text, jsonb, integer)
  TO aiagent_model_gateway;
