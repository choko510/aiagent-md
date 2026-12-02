DROP POLICY IF EXISTS marketplace_egress_nonces_sentinel_all ON agent.marketplace_egress_nonces;
DROP POLICY IF EXISTS marketplace_ops_read ON agent.marketplace_jobs;
DROP POLICY IF EXISTS marketplace_tenant_isolation ON agent.marketplace_jobs;
DROP POLICY IF EXISTS marketplace_ops_read ON agent.mcp_provider_audit_events;
DROP POLICY IF EXISTS marketplace_tenant_isolation ON agent.mcp_provider_audit_events;
DROP POLICY IF EXISTS marketplace_ops_read ON agent.mcp_registered_providers;
DROP POLICY IF EXISTS marketplace_tenant_isolation ON agent.mcp_registered_providers;

DROP TABLE IF EXISTS agent.marketplace_egress_nonces;
DROP TABLE IF EXISTS agent.marketplace_jobs;
DROP TABLE IF EXISTS agent.mcp_provider_audit_events;
DROP TABLE IF EXISTS agent.mcp_registered_providers;
