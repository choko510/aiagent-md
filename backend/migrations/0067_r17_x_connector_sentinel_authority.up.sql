-- 0067_r17_x_connector_sentinel_authority: Allow x_connector_runtime nonces in Sentinel,
-- grant Sentinel least-privilege metadata-only read access to credential_refs & event_subscriptions,
-- and provide SECURITY DEFINER browser handoff provisioning RPC for least-privilege aiagent_api.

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

-- Least-privilege column-limited SELECT on event_subscriptions for Sentinel
-- (strictly excludes encrypted webhook secret_nonce / secret_ciphertext columns).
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

GRANT SELECT (
  tenant_id,
  id,
  owner_user_id,
  workspace_id,
  provider,
  transport,
  status,
  eligibility_state,
  revoked_at,
  generation,
  filter_rules_json,
  purpose
) ON agent.event_subscriptions TO aiagent_sentinel;

-- Least-privilege SECURITY DEFINER RPC for provisioning a dedicated X browser handoff session
-- from aiagent_api without widening table-level INSERT/UPDATE privileges on agent.runs or agent.browser_sessions.
CREATE OR REPLACE FUNCTION agent.browser_session_provision_handoff(
  p_tenant uuid,
  p_owner uuid,
  p_workspace uuid,
  p_session uuid,
  p_task uuid,
  p_run uuid,
  p_provider text,
  p_login_url text DEFAULT 'https://x.com/i/flow/login'
) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE
  v_incarnation bigint;
  v_worker text;
  v_ctx_tenant text;
BEGIN
  v_ctx_tenant := nullif(current_setting('aiagent.tenant_id', true), '');
  IF v_ctx_tenant IS NULL OR v_ctx_tenant::uuid <> p_tenant THEN
    RAISE EXCEPTION 'TENANT_CONTEXT_MISMATCH' USING ERRCODE = 'insufficient_privilege';
  END IF;

  IF p_provider NOT IN ('twifork', 'twscrape') THEN
    RAISE EXCEPTION 'INVALID_HANDOFF_PROVIDER' USING ERRCODE = 'check_violation';
  END IF;

  IF p_login_url IS NULL OR p_login_url NOT LIKE 'https://x.com/%' THEN
    RAISE EXCEPTION 'INVALID_HANDOFF_LOGIN_URL' USING ERRCODE = 'check_violation';
  END IF;

  IF NOT agent.scope_active(p_tenant, p_owner, p_workspace) THEN
    RAISE EXCEPTION 'INACTIVE_SCOPE' USING ERRCODE = 'check_violation';
  END IF;

  SELECT restore_incarnation INTO v_incarnation FROM agent.schema_control WHERE singleton;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'CONTROL_MISSING' USING ERRCODE = 'check_violation';
  END IF;

  v_worker := 'x_handoff_provision:' || p_provider;

  INSERT INTO agent.tasks(tenant_id, id, owner_user_id, workspace_id, profile_code, status_code, goal_revision)
  VALUES (p_tenant, p_task, p_owner, p_workspace, 'default', 'RUNNING', 1);

  INSERT INTO agent.task_goal_revisions(
    tenant_id, task_id, revision, goal_text, goal_sha256, created_by_user_id
  ) VALUES (
    p_tenant, p_task, 1, 'x-handoff:' || p_provider, repeat('0', 64), p_owner
  );

  INSERT INTO agent.runs(
    tenant_id, id, task_id, attempt_no, input_goal_revision, status_code,
    lease_epoch, lease_owner_ref, lease_expires_at, restore_incarnation
  ) VALUES (
    p_tenant, p_run, p_task, 1, 1, 'RUNNING',
    1, v_worker, clock_timestamp() + interval '15 minutes', v_incarnation
  );

  UPDATE agent.tasks SET active_run_id = p_run WHERE tenant_id = p_tenant AND id = p_task;

  PERFORM agent.browser_session_register(p_tenant, p_session, p_owner, p_task, p_run, 1, 1, v_worker);

  UPDATE agent.browser_sessions
     SET current_url = p_login_url
   WHERE tenant_id = p_tenant AND id = p_session;
END $$;

REVOKE ALL ON FUNCTION agent.browser_session_provision_handoff(uuid, uuid, uuid, uuid, uuid, uuid, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.browser_session_provision_handoff(uuid, uuid, uuid, uuid, uuid, uuid, text, text)
  TO aiagent_api, aiagent_tool_gateway, aiagent_runtime, aiagent_ops;
