-- 0069 down: Roll back Device Gateway WSS pairing RLS grants and wss_consumed_at column.

REVOKE SELECT, UPDATE ON agent.device_pairing_requests FROM aiagent_relay, aiagent_tool_gateway;
DROP POLICY IF EXISTS device_pairing_relay_tenant ON agent.device_pairing_requests;

ALTER TABLE agent.device_pairing_requests
    DROP COLUMN IF EXISTS wss_consumed_at;
