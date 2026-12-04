DROP POLICY IF EXISTS web_extraction_jobs_ops_all ON agent.web_extraction_jobs;
DROP POLICY IF EXISTS web_extraction_jobs_tenant ON agent.web_extraction_jobs;
DROP TABLE IF EXISTS agent.web_extraction_jobs;

DROP INDEX IF EXISTS agent.web_extraction_artifacts_expires_idx;
ALTER TABLE agent.web_extraction_artifacts DROP CONSTRAINT IF EXISTS web_extraction_artifacts_enc_chk;
ALTER TABLE agent.web_extraction_artifacts DROP CONSTRAINT IF EXISTS web_extraction_artifacts_nonce_chk;
ALTER TABLE agent.web_extraction_artifacts DROP CONSTRAINT IF EXISTS web_extraction_artifacts_key_id_chk;
ALTER TABLE agent.web_extraction_artifacts
  DROP COLUMN IF EXISTS encrypted_content,
  DROP COLUMN IF EXISTS nonce,
  DROP COLUMN IF EXISTS key_id,
  DROP COLUMN IF EXISTS revoked_at,
  DROP COLUMN IF EXISTS expires_at;

ALTER TABLE agent.intel_assessments DROP CONSTRAINT IF EXISTS intel_assessments_ws_uniq;
ALTER TABLE agent.intel_reliability_receipts DROP CONSTRAINT IF EXISTS intel_reliability_receipts_ws_uniq;
ALTER TABLE agent.intel_entity_mappings DROP CONSTRAINT IF EXISTS intel_entity_mappings_ws_uniq;
ALTER TABLE agent.intel_source_records DROP CONSTRAINT IF EXISTS intel_source_records_ws_uniq;

ALTER TABLE agent.intel_source_records
  ADD UNIQUE (tenant_id, owner_user_id, source_id, listing_id, extractor_revision);

ALTER TABLE agent.intel_entity_mappings
  ADD UNIQUE (tenant_id, owner_user_id, pair_key, revision);

ALTER TABLE agent.intel_reliability_receipts
  ADD UNIQUE (tenant_id, owner_user_id, source_key_digest, attempt_id);

ALTER TABLE agent.intel_assessments
  ADD UNIQUE (tenant_id, owner_user_id, kind, input_digest);
