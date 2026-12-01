DROP INDEX IF EXISTS agent.event_ingress_body_dedupe_idx;
ALTER TABLE agent.watch_change_decisions DROP COLUMN IF EXISTS snapshot_digest;
DROP POLICY IF EXISTS web_extraction_artifacts_ops_all ON agent.web_extraction_artifacts;
DROP POLICY IF EXISTS web_extraction_artifacts_tenant ON agent.web_extraction_artifacts;
DROP TABLE IF EXISTS agent.web_extraction_artifacts;
ALTER TABLE agent.generated_artifact_jobs DROP COLUMN IF EXISTS request_digest;
