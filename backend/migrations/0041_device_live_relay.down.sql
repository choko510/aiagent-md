REVOKE UPDATE (connection_generation, authority_incarnation) ON agent.device_identities FROM aiagent_tool_gateway;
REVOKE ALL ON agent.device_identities FROM aiagent_relay;
DROP POLICY IF EXISTS device_identities_relay_tenant ON agent.device_identities;
DROP POLICY IF EXISTS device_conn_sessions_ops_all ON agent.device_connection_sessions;
DROP POLICY IF EXISTS device_conn_challenges_ops_all ON agent.device_connection_challenges;
DROP POLICY IF EXISTS device_conn_sessions_tenant ON agent.device_connection_sessions;
DROP POLICY IF EXISTS device_conn_challenges_tenant ON agent.device_connection_challenges;
DROP TABLE IF EXISTS agent.device_connection_sessions;
DROP TABLE IF EXISTS agent.device_connection_challenges;
