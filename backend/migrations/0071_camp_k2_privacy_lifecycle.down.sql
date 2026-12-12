-- 0071 down: Roll back CAMP-K Phase K2 privacy lifecycle tables (dev/test only).

REVOKE ALL ON agent.privacy_jobs FROM aiagent_api, aiagent_runtime, aiagent_ops;
REVOKE ALL ON agent.privacy_retention_policies FROM aiagent_api, aiagent_runtime, aiagent_ops;
REVOKE ALL ON agent.privacy_legal_holds FROM aiagent_api, aiagent_runtime, aiagent_ops;

DROP POLICY IF EXISTS privacy_jobs_tenant_iso ON agent.privacy_jobs;
DROP POLICY IF EXISTS privacy_retention_policies_tenant_iso ON agent.privacy_retention_policies;
DROP POLICY IF EXISTS privacy_legal_holds_tenant_iso ON agent.privacy_legal_holds;

DROP TABLE IF EXISTS agent.privacy_jobs;
DROP TABLE IF EXISTS agent.privacy_retention_policies;
DROP TABLE IF EXISTS agent.privacy_legal_holds;
