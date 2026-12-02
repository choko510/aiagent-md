-- 0041_intelligence_wex_canonical:
-- 1. Fix 0036 workspace collision bug by scoping UNIQUE constraints to workspace_id.
-- 2. Extend agent.web_extraction_artifacts (0039) with TTL/revocation/encryption metadata
--    while keeping backwards compatibility with existing plaintext rows.
-- 3. Add durable agent.web_extraction_jobs table with FORCE RLS and least-privilege grants.

DO $$
DECLARE
  r record;
BEGIN
  FOR r IN
    SELECT
      c.conrelid::regclass AS tbl,
      c.conname AS con_name
    FROM pg_constraint c
    JOIN pg_class cl ON cl.oid = c.conrelid
    JOIN pg_namespace ns ON ns.oid = cl.relnamespace
    WHERE ns.nspname = 'agent'
      AND cl.relname IN (
        'intel_source_records',
        'intel_entity_mappings',
        'intel_reliability_receipts',
        'intel_assessments'
      )
      AND c.contype = 'u'
      AND NOT EXISTS (
        SELECT 1
        FROM unnest(c.conkey) AS k(attnum)
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
        WHERE a.attname = 'workspace_id'
      )
  LOOP
    EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', r.tbl, r.con_name);
  END LOOP;
END
$$;

ALTER TABLE agent.intel_source_records
  ADD CONSTRAINT intel_source_records_ws_uniq
  UNIQUE (tenant_id, owner_user_id, workspace_id, source_id, listing_id, extractor_revision);

ALTER TABLE agent.intel_entity_mappings
  ADD CONSTRAINT intel_entity_mappings_ws_uniq
  UNIQUE (tenant_id, owner_user_id, workspace_id, pair_key, revision);

ALTER TABLE agent.intel_reliability_receipts
  ADD CONSTRAINT intel_reliability_receipts_ws_uniq
  UNIQUE (tenant_id, owner_user_id, workspace_id, source_key_digest, attempt_id);

ALTER TABLE agent.intel_assessments
  ADD CONSTRAINT intel_assessments_ws_uniq
  UNIQUE (tenant_id, owner_user_id, workspace_id, kind, input_digest);

ALTER TABLE agent.web_extraction_artifacts
  ADD COLUMN IF NOT EXISTS expires_at timestamptz,
  ADD COLUMN IF NOT EXISTS revoked_at timestamptz,
  ADD COLUMN IF NOT EXISTS key_id text,
  ADD COLUMN IF NOT EXISTS nonce bytea,
  ADD COLUMN IF NOT EXISTS encrypted_content bytea;

ALTER TABLE agent.web_extraction_artifacts
  ADD CONSTRAINT web_extraction_artifacts_key_id_chk
    CHECK (key_id IS NULL OR length(key_id) BETWEEN 1 AND 64),
  ADD CONSTRAINT web_extraction_artifacts_nonce_chk
    CHECK (nonce IS NULL OR octet_length(nonce) = 12),
  ADD CONSTRAINT web_extraction_artifacts_enc_chk
    CHECK (
      (encrypted_content IS NULL AND key_id IS NULL AND nonce IS NULL)
      OR (encrypted_content IS NOT NULL AND key_id IS NOT NULL AND nonce IS NOT NULL)
    );

CREATE INDEX IF NOT EXISTS web_extraction_artifacts_expires_idx
  ON agent.web_extraction_artifacts (expires_at)
  WHERE expires_at IS NOT NULL;

CREATE TABLE agent.web_extraction_jobs (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  artifact_id uuid NOT NULL,
  status text NOT NULL CHECK (status IN ('PENDING', 'RUNNING', 'SUCCEEDED', 'CANCELLED', 'FAILED')),
  error_code text CHECK (error_code IS NULL OR length(error_code) BETWEEN 1 AND 128),
  cancel_requested boolean NOT NULL DEFAULT false,
  result_json jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id),
  FOREIGN KEY (tenant_id, artifact_id) REFERENCES agent.web_extraction_artifacts(tenant_id, id)
);

CREATE INDEX web_extraction_jobs_owner_idx
  ON agent.web_extraction_jobs (tenant_id, owner_user_id, workspace_id, created_at DESC);

ALTER TABLE agent.web_extraction_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.web_extraction_jobs FORCE ROW LEVEL SECURITY;
REVOKE ALL ON agent.web_extraction_jobs FROM PUBLIC;

CREATE POLICY web_extraction_jobs_tenant ON agent.web_extraction_jobs
  TO aiagent_api, aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY web_extraction_jobs_ops_all ON agent.web_extraction_jobs
  TO aiagent_ops
  USING (true) WITH CHECK (true);

GRANT SELECT, INSERT, UPDATE ON agent.web_extraction_jobs TO aiagent_api, aiagent_tool_gateway;
GRANT SELECT, INSERT, UPDATE, DELETE ON agent.web_extraction_jobs TO aiagent_ops;
