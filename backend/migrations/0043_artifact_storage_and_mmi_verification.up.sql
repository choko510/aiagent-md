-- 0041_artifact_storage_and_mmi_verification: metadata encryption markers, key rotation versioning,
-- retention timestamps, parent/image hash lineage, request_digest enforcement/audit, and MMI independent verifier metadata.

ALTER TABLE agent.generated_artifacts
  ADD COLUMN IF NOT EXISTS metadata_encrypted boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS key_version text CHECK (key_version IS NULL OR length(key_version) BETWEEN 1 AND 64),
  ADD COLUMN IF NOT EXISTS retention_expires_at timestamptz,
  ADD COLUMN IF NOT EXISTS source_parent_sha256 char(64) CHECK (source_parent_sha256 IS NULL OR source_parent_sha256 ~ '^[0-9a-f]{64}$'),
  ADD COLUMN IF NOT EXISTS image_deps_sha256 jsonb NOT NULL DEFAULT '{}'::jsonb;

UPDATE agent.generated_artifacts
  SET retention_expires_at = expires_at
  WHERE retention_expires_at IS NULL;

ALTER TABLE agent.generated_artifacts
  DROP CONSTRAINT IF EXISTS generated_artifacts_retention_chk;
ALTER TABLE agent.generated_artifacts
  ADD CONSTRAINT generated_artifacts_retention_chk
  CHECK (retention_expires_at IS NULL OR retention_expires_at > created_at);

CREATE INDEX IF NOT EXISTS generated_artifacts_retention_idx
  ON agent.generated_artifacts (tenant_id, expires_at)
  WHERE status <> 'revoked';

ALTER TABLE agent.generated_artifact_jobs
  ADD COLUMN IF NOT EXISTS idempotency_conflict_count integer NOT NULL DEFAULT 0 CHECK (idempotency_conflict_count >= 0),
  ADD COLUMN IF NOT EXISTS last_conflict_at timestamptz;

ALTER TABLE agent.generated_artifact_jobs
  DROP CONSTRAINT IF EXISTS generated_artifact_jobs_request_digest_chk;
ALTER TABLE agent.generated_artifact_jobs
  ADD CONSTRAINT generated_artifact_jobs_request_digest_chk
  CHECK (idempotency_key IS NULL OR request_digest IS NOT NULL) NOT VALID;

ALTER TABLE agent.mmi_artifacts
  ADD COLUMN IF NOT EXISTS metadata_encrypted boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS key_version text CHECK (key_version IS NULL OR length(key_version) BETWEEN 1 AND 64),
  ADD COLUMN IF NOT EXISTS retention_expires_at timestamptz;

UPDATE agent.mmi_artifacts
  SET retention_expires_at = expires_at
  WHERE retention_expires_at IS NULL;

ALTER TABLE agent.mmi_artifacts
  DROP CONSTRAINT IF EXISTS mmi_artifacts_retention_chk;
ALTER TABLE agent.mmi_artifacts
  ADD CONSTRAINT mmi_artifacts_retention_chk
  CHECK (retention_expires_at IS NULL OR retention_expires_at > created_at);

CREATE INDEX IF NOT EXISTS mmi_artifacts_retention_idx
  ON agent.mmi_artifacts (tenant_id, expires_at)
  WHERE quarantine_state <> 'revoked';

ALTER TABLE agent.mmi_parse_jobs
  ADD COLUMN IF NOT EXISTS metadata_encrypted boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS key_version text CHECK (key_version IS NULL OR length(key_version) BETWEEN 1 AND 64),
  ADD COLUMN IF NOT EXISTS verification_version text CHECK (verification_version IS NULL OR length(verification_version) BETWEEN 1 AND 32),
  ADD COLUMN IF NOT EXISTS verification_summary_json jsonb;
