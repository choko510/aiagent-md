-- 0063_r17_x_connector_sentinel_authority: Allow x_connector_runtime nonces in Sentinel
-- and grant Sentinel least-privilege metadata-only read access to credential_refs & event_subscriptions.

ALTER TABLE agent.connector_control_nonces
  DROP CONSTRAINT IF EXISTS connector_control_nonces_operation_check;

ALTER TABLE agent.connector_control_nonces
  ADD CONSTRAINT connector_control_nonces_operation_check
  CHECK (operation IN ('oauth_exchange', 'oauth_refresh', 'connection_test', 'x_connector_runtime'));

-- Least-privilege metadata-only SELECT on connector_credential_refs for Sentinel
-- (strictly excludes sealed_nonce and sealed_ciphertext).
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_policies
    WHERE schemaname = 'agent'
      AND tablename = 'connector_credential_refs'
      AND policyname = 'connector_credential_refs_sentinel_meta_read'
  ) THEN
    CREATE POLICY connector_credential_refs_sentinel_meta_read
      ON agent.connector_credential_refs
      FOR SELECT TO aiagent_sentinel
      USING (true);
  END IF;
END $$;

GRANT SELECT (
  tenant_id,
  owner_user_id,
  workspace_id,
  credential_ref,
  provider_id,
  credential_type,
  bound_origin,
  granted_scopes,
  secret_version,
  state,
  expires_at,
  revoked_at
) ON agent.connector_credential_refs TO aiagent_sentinel;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_policies
    WHERE schemaname = 'agent'
      AND tablename = 'event_subscriptions'
      AND policyname = 'event_subscriptions_sentinel_read'
  ) THEN
    CREATE POLICY event_subscriptions_sentinel_read
      ON agent.event_subscriptions
      FOR SELECT TO aiagent_sentinel
      USING (true);
  END IF;
END $$;

GRANT SELECT ON agent.event_subscriptions TO aiagent_sentinel;
