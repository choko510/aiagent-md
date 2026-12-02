DROP POLICY IF EXISTS connector_ops_read ON agent.connector_oauth_states;
DROP POLICY IF EXISTS connector_tenant_isolation ON agent.connector_oauth_states;
DROP POLICY IF EXISTS connector_ops_read ON agent.connector_connections;
DROP POLICY IF EXISTS connector_tenant_isolation ON agent.connector_connections;
DROP POLICY IF EXISTS connector_ops_read ON agent.connector_credential_refs;
DROP POLICY IF EXISTS connector_tenant_isolation ON agent.connector_credential_refs;
DROP POLICY IF EXISTS connector_ops_read ON agent.connector_manifests;
DROP POLICY IF EXISTS connector_tenant_isolation ON agent.connector_manifests;

DROP TABLE IF EXISTS agent.connector_oauth_states;
DROP TABLE IF EXISTS agent.connector_connections;
DROP TABLE IF EXISTS agent.connector_credential_refs;
DROP TABLE IF EXISTS agent.connector_manifests;
