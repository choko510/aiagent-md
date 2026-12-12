-- 0069_device_gateway_pairing_rls: Unify API Pairing and Device Gateway WSS Pairing (R11-05).
-- Adds single-use `wss_consumed_at` replay fence on `agent.device_pairing_requests`
-- and grants least-privilege tenant-scoped RLS SELECT + column-scoped UPDATE to
-- `aiagent_relay` and `aiagent_tool_gateway` (no INSERT or DELETE).

ALTER TABLE agent.device_pairing_requests
    ADD COLUMN IF NOT EXISTS wss_consumed_at timestamptz;

CREATE POLICY device_pairing_relay_tenant ON agent.device_pairing_requests
    TO aiagent_relay, aiagent_tool_gateway
    USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

GRANT SELECT ON agent.device_pairing_requests TO aiagent_relay, aiagent_tool_gateway;
GRANT UPDATE (public_key, binding_digest, verification_code_digest, state, failures, consumed_at, wss_consumed_at)
    ON agent.device_pairing_requests TO aiagent_relay, aiagent_tool_gateway;
