-- Rollback 0041_artifact_storage_and_mmi_verification
ALTER TABLE agent.mmi_parse_jobs
  DROP COLUMN IF EXISTS verification_summary_json,
  DROP COLUMN IF EXISTS verification_version,
  DROP COLUMN IF EXISTS key_version,
  DROP COLUMN IF EXISTS metadata_encrypted;

DROP INDEX IF EXISTS agent.mmi_artifacts_retention_idx;
ALTER TABLE agent.mmi_artifacts
  DROP CONSTRAINT IF EXISTS mmi_artifacts_retention_chk,
  DROP COLUMN IF EXISTS retention_expires_at,
  DROP COLUMN IF EXISTS key_version,
  DROP COLUMN IF EXISTS metadata_encrypted;

ALTER TABLE agent.generated_artifact_jobs
  DROP CONSTRAINT IF EXISTS generated_artifact_jobs_request_digest_chk,
  DROP COLUMN IF EXISTS last_conflict_at,
  DROP COLUMN IF EXISTS idempotency_conflict_count;

DROP INDEX IF EXISTS agent.generated_artifacts_retention_idx;
ALTER TABLE agent.generated_artifacts
  DROP CONSTRAINT IF EXISTS generated_artifacts_retention_chk,
  DROP COLUMN IF EXISTS image_deps_sha256,
  DROP COLUMN IF EXISTS source_parent_sha256,
  DROP COLUMN IF EXISTS retention_expires_at,
  DROP COLUMN IF EXISTS key_version,
  DROP COLUMN IF EXISTS metadata_encrypted;
