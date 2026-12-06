DROP POLICY IF EXISTS ui_spaces_ops_read ON agent.ui_space_proposals;
DROP POLICY IF EXISTS ui_spaces_tenant_isolation ON agent.ui_space_proposals;
DROP POLICY IF EXISTS ui_spaces_ops_read ON agent.ui_notes;
DROP POLICY IF EXISTS ui_spaces_tenant_isolation ON agent.ui_notes;
DROP POLICY IF EXISTS ui_spaces_ops_read ON agent.ui_messages;
DROP POLICY IF EXISTS ui_spaces_tenant_isolation ON agent.ui_messages;
DROP POLICY IF EXISTS ui_spaces_ops_read ON agent.ui_threads;
DROP POLICY IF EXISTS ui_spaces_tenant_isolation ON agent.ui_threads;
DROP POLICY IF EXISTS ui_spaces_ops_read ON agent.ui_channels;
DROP POLICY IF EXISTS ui_spaces_tenant_isolation ON agent.ui_channels;
DROP POLICY IF EXISTS ui_spaces_ops_read ON agent.ui_spaces;
DROP POLICY IF EXISTS ui_spaces_tenant_isolation ON agent.ui_spaces;

DROP TABLE IF EXISTS agent.ui_space_proposals;
DROP TABLE IF EXISTS agent.ui_notes;
DROP TABLE IF EXISTS agent.ui_messages;
DROP TABLE IF EXISTS agent.ui_threads;
DROP TABLE IF EXISTS agent.ui_channels;
DROP TABLE IF EXISTS agent.ui_spaces;
