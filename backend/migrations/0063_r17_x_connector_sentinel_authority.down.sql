-- Revert 0063_r17_x_connector_sentinel_authority

DROP FUNCTION IF EXISTS agent.browser_session_provision_handoff(uuid, uuid, uuid, uuid, uuid, uuid, text, text);

REVOKE SELECT ON agent.event_subscriptions FROM aiagent_sentinel;
DROP POLICY IF EXISTS event_subscriptions_sentinel_read ON agent.event_subscriptions;

REVOKE SELECT ON agent.connector_credential_refs FROM aiagent_sentinel;
DROP POLICY IF EXISTS connector_credential_refs_sentinel_meta_read ON agent.connector_credential_refs;

DELETE FROM agent.connector_control_nonces WHERE operation = 'x_connector_runtime';
ALTER TABLE agent.connector_control_nonces
  DROP CONSTRAINT IF EXISTS connector_control_nonces_operation_check;
ALTER TABLE agent.connector_control_nonces
  ADD CONSTRAINT connector_control_nonces_operation_check
  CHECK (operation IN ('oauth_exchange', 'oauth_refresh', 'connection_test'));
