-- 0048_wave3_r1_remediation:
-- 1. MKT-02: Bind workspace_id into agent.marketplace_egress_nonces ledger.
-- 2. MEM-02: Tighten agent.memory_index_fetch_ciphertext and agent.memory_index_commit_vector
--    to enforce task source_epoch monotonicity (cur_epoch >= target_source_epoch), per-record
--    non-revocation/expiry, projection & source_artifact non-revocation/non-expiry,
--    per-memory newer job suppression, and commit-time recipient consent verification.
-- Keeps migrations 0001..0047 strictly immutable.

ALTER TABLE agent.marketplace_egress_nonces
  ADD COLUMN IF NOT EXISTS workspace_id uuid;

CREATE OR REPLACE FUNCTION agent.memory_index_fetch_ciphertext(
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
  IF m.source_artifact_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM agent.context_artifacts src
     WHERE src.tenant_id = p_tenant AND src.owner_user_id = p_owner AND src.task_id = p_task
       AND src.id = m.source_artifact_id
       AND src.revoked_at IS NULL AND src.expires_at > clock_timestamp()
  ) THEN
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

CREATE OR REPLACE FUNCTION agent.memory_index_commit_vector(
  p_tenant uuid, p_job uuid, p_worker text, p_content_digest char(64),
  p_vector_dims integer, p_embedding_json jsonb
) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE j record;
DECLARE m record;
DECLARE m_found boolean := false;
DECLARE m_revoked boolean := false;
DECLARE cur_epoch bigint;
DECLARE cur_inc bigint;
DECLARE newer_exists boolean;
DECLARE proj_ok boolean := false;
DECLARE src_ok boolean := false;
DECLARE consent_ok boolean := false;
DECLARE emb_recipient text;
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
  m_found := FOUND;
  IF m_found THEN
    m_revoked := (m.revoked_at IS NOT NULL);
    SELECT EXISTS (
      SELECT 1 FROM agent.context_artifacts pa
       WHERE pa.tenant_id = p_tenant AND pa.owner_user_id = j.owner_user_id AND pa.task_id = j.task_id
         AND pa.id = m.projection_artifact_id AND pa.kind = 'raw'
         AND pa.revoked_at IS NULL AND pa.expires_at > clock_timestamp()
    ) INTO proj_ok;
    IF m.source_artifact_id IS NULL THEN
      src_ok := true;
    ELSE
      SELECT EXISTS (
        SELECT 1 FROM agent.context_artifacts sa
         WHERE sa.tenant_id = p_tenant AND sa.owner_user_id = j.owner_user_id AND sa.task_id = j.task_id
           AND sa.id = m.source_artifact_id
           AND sa.revoked_at IS NULL AND sa.expires_at > clock_timestamp()
      ) INTO src_ok;
    END IF;
    emb_recipient := split_part(j.embedding_model_version, ':', 1);
    IF emb_recipient IN ('fake', 'local') THEN
      consent_ok := true;
    ELSE
      SELECT EXISTS (
        SELECT 1 FROM agent.memory_consents mc
         WHERE mc.tenant_id = p_tenant AND mc.owner_user_id = j.owner_user_id
           AND mc.recipient = emb_recipient
           AND mc.revoked_at IS NULL
      ) INTO consent_ok;
    END IF;
  END IF;
  SELECT EXISTS (
    SELECT 1 FROM agent.memory_index_jobs newer
     WHERE newer.tenant_id = p_tenant AND newer.memory_id = j.memory_id AND newer.id <> j.id
       AND (newer.target_revision > j.target_revision
            OR (newer.target_revision = j.target_revision AND newer.job_kind = 'delete')
            OR newer.target_source_epoch > j.target_source_epoch)
  ) INTO newer_exists;
  IF NOT m_found OR m_revoked OR m.expires_at <= clock_timestamp()
     OR m.revision <> j.target_revision
     OR cur_inc IS NULL OR cur_inc <> j.restore_incarnation
     OR cur_epoch IS NULL OR cur_epoch < j.target_source_epoch
     OR newer_exists
     OR NOT proj_ok OR NOT src_ok OR NOT consent_ok
     OR NOT agent.memory_restore_ready(p_tenant, j.owner_user_id, j.task_id)
     OR NOT agent.scope_active(p_tenant, j.owner_user_id, m.workspace_id) THEN
    DELETE FROM agent.memory_semantic_vectors v
     WHERE v.tenant_id = p_tenant AND v.memory_id = j.memory_id
       AND (m_revoked OR NOT m_found OR NOT consent_ok OR NOT src_ok OR NOT proj_ok OR v.revision <= j.target_revision);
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
