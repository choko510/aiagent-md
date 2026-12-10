DROP POLICY IF EXISTS ui_customization_ops_read ON agent.ui_customization_revocations;
DROP POLICY IF EXISTS ui_customization_tenant_isolation ON agent.ui_customization_revocations;
DROP POLICY IF EXISTS ui_customization_ops_read ON agent.ui_customization_installs;
DROP POLICY IF EXISTS ui_customization_tenant_isolation ON agent.ui_customization_installs;
DROP POLICY IF EXISTS ui_customization_ops_read ON agent.ui_customization_releases;
DROP POLICY IF EXISTS ui_customization_tenant_isolation ON agent.ui_customization_releases;
DROP POLICY IF EXISTS ui_customization_ops_read ON agent.ui_customization_drafts;
DROP POLICY IF EXISTS ui_customization_tenant_isolation ON agent.ui_customization_drafts;

DROP TABLE IF EXISTS agent.ui_customization_revocations;
DROP TABLE IF EXISTS agent.ui_customization_installs;
DROP TABLE IF EXISTS agent.ui_customization_releases;
DROP TABLE IF EXISTS agent.ui_customization_drafts;
