REVOKE SELECT ON agent.mcp_credential_refs FROM aiagent_ops;
REVOKE SELECT, UPDATE ON agent.mcp_credential_refs FROM aiagent_tool_gateway;
REVOKE SELECT, INSERT, UPDATE ON agent.mcp_credential_refs FROM aiagent_api;
DROP POLICY IF EXISTS mcp_credential_refs_ops_read ON agent.mcp_credential_refs;
DROP POLICY IF EXISTS mcp_credential_refs_scope ON agent.mcp_credential_refs;
DROP TABLE IF EXISTS agent.mcp_credential_refs;

REVOKE SELECT ON agent.connector_manifests, agent.connector_connections, agent.connector_oauth_states FROM aiagent_sentinel;
DROP POLICY IF EXISTS connector_sentinel_read ON agent.connector_oauth_states;
DROP POLICY IF EXISTS connector_sentinel_read ON agent.connector_connections;
DROP POLICY IF EXISTS connector_sentinel_read ON agent.connector_manifests;

REVOKE SELECT ON agent.connector_control_nonces FROM aiagent_ops;
REVOKE SELECT, INSERT, DELETE ON agent.connector_control_nonces FROM aiagent_sentinel;
DROP POLICY IF EXISTS connector_control_nonces_ops_read ON agent.connector_control_nonces;
DROP POLICY IF EXISTS connector_control_nonces_sentinel_all ON agent.connector_control_nonces;
DROP TABLE IF EXISTS agent.connector_control_nonces;
