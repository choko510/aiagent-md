-- 0071 down: Roll back CAMP-K Phase K2 privacy lifecycle tables, policies, grants, and functions (dev/test only).

REVOKE ALL ON agent.privacy_restore_state FROM aiagent_api, aiagent_runtime, aiagent_ops;
DROP TABLE IF EXISTS agent.privacy_restore_state;

REVOKE ALL ON FUNCTION agent.privacy_list_pending_work(integer) FROM aiagent_runtime, aiagent_ops;
DROP FUNCTION IF EXISTS agent.privacy_list_pending_work(integer);

REVOKE DELETE ON agent.ui_messages FROM aiagent_runtime;
REVOKE SELECT, DELETE ON agent.ui_notes FROM aiagent_runtime;
REVOKE SELECT, DELETE ON agent.web_extraction_artifacts FROM aiagent_runtime;
REVOKE SELECT, UPDATE ON agent.generated_artifacts FROM aiagent_runtime;
REVOKE SELECT, UPDATE ON agent.mmi_artifacts FROM aiagent_runtime;
REVOKE SELECT, UPDATE ON agent.memory_records FROM aiagent_runtime;
REVOKE SELECT, INSERT ON agent.audit_records FROM aiagent_runtime;

DROP POLICY IF EXISTS privacy_runtime_memory_records_scope ON agent.memory_records;
DROP POLICY IF EXISTS privacy_runtime_mmi_artifacts_scope ON agent.mmi_artifacts;
DROP POLICY IF EXISTS privacy_runtime_generated_artifacts_scope ON agent.generated_artifacts;
DROP POLICY IF EXISTS privacy_runtime_web_extraction_scope ON agent.web_extraction_artifacts;
DROP POLICY IF EXISTS privacy_runtime_ui_notes_scope ON agent.ui_notes;
DROP POLICY IF EXISTS privacy_runtime_ui_messages_delete ON agent.ui_messages;

REVOKE ALL ON agent.privacy_retention_cursors FROM aiagent_api, aiagent_runtime, aiagent_ops;
REVOKE ALL ON agent.privacy_erasure_tombstones FROM aiagent_api, aiagent_runtime, aiagent_ops;
REVOKE ALL ON agent.privacy_erasure_steps FROM aiagent_api, aiagent_runtime, aiagent_ops;
REVOKE ALL ON agent.privacy_jobs FROM aiagent_api, aiagent_runtime, aiagent_ops;
REVOKE ALL ON agent.privacy_retention_policies FROM aiagent_api, aiagent_runtime, aiagent_ops;
REVOKE ALL ON agent.privacy_legal_holds FROM aiagent_api, aiagent_runtime, aiagent_ops;

DROP POLICY IF EXISTS privacy_retention_cursors_tenant_iso ON agent.privacy_retention_cursors;
DROP POLICY IF EXISTS privacy_erasure_tombstones_tenant_iso ON agent.privacy_erasure_tombstones;
DROP POLICY IF EXISTS privacy_erasure_steps_tenant_iso ON agent.privacy_erasure_steps;
DROP POLICY IF EXISTS privacy_jobs_tenant_iso ON agent.privacy_jobs;
DROP POLICY IF EXISTS privacy_retention_policies_tenant_iso ON agent.privacy_retention_policies;
DROP POLICY IF EXISTS privacy_legal_holds_tenant_iso ON agent.privacy_legal_holds;

DROP TABLE IF EXISTS agent.privacy_retention_cursors;
DROP TABLE IF EXISTS agent.privacy_erasure_tombstones;
DROP TABLE IF EXISTS agent.privacy_erasure_steps;
DROP TABLE IF EXISTS agent.privacy_jobs;
DROP TABLE IF EXISTS agent.privacy_retention_policies;
DROP TABLE IF EXISTS agent.privacy_legal_holds;
