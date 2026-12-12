-- 0072 down: Roll back CAMP-G R7/R16 canonical observations, evidence, claim relation edges, and projections (dev/test only).

REVOKE ALL ON agent.canonical_evidence_projections FROM aiagent_api, aiagent_runtime, aiagent_ops, aiagent_tool_gateway, aiagent_model_gateway;
REVOKE ALL ON agent.canonical_evidence_claim_edges FROM aiagent_api, aiagent_runtime, aiagent_ops, aiagent_tool_gateway, aiagent_model_gateway;
REVOKE ALL ON agent.canonical_evidence FROM aiagent_api, aiagent_runtime, aiagent_ops, aiagent_tool_gateway, aiagent_model_gateway;
REVOKE ALL ON agent.canonical_observations FROM aiagent_api, aiagent_runtime, aiagent_ops, aiagent_tool_gateway, aiagent_model_gateway;

DROP POLICY IF EXISTS canonical_evidence_projections_tenant_iso ON agent.canonical_evidence_projections;
DROP POLICY IF EXISTS canonical_evidence_claim_edges_tenant_iso ON agent.canonical_evidence_claim_edges;
DROP POLICY IF EXISTS canonical_evidence_tenant_iso ON agent.canonical_evidence;
DROP POLICY IF EXISTS canonical_observations_tenant_iso ON agent.canonical_observations;

DROP TABLE IF EXISTS agent.canonical_evidence_projections;
DROP TABLE IF EXISTS agent.canonical_evidence_claim_edges;
DROP TABLE IF EXISTS agent.canonical_evidence;
DROP TABLE IF EXISTS agent.canonical_observations;
