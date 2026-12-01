DROP POLICY IF EXISTS artgen_job_model_read ON agent.generated_artifact_jobs;
DROP POLICY IF EXISTS artgen_artifact_model_read ON agent.generated_artifacts;
DROP POLICY IF EXISTS artgen_job_ops_all ON agent.generated_artifact_jobs;
DROP POLICY IF EXISTS artgen_artifact_ops_all ON agent.generated_artifacts;
DROP POLICY IF EXISTS artgen_job_tenant ON agent.generated_artifact_jobs;
DROP POLICY IF EXISTS artgen_artifact_tenant ON agent.generated_artifacts;
DROP TABLE IF EXISTS agent.generated_artifact_jobs;
DROP TABLE IF EXISTS agent.generated_artifacts;
