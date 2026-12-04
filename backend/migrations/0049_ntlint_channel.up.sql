-- This is a replay fence, not a disclosure approval or permission to send.
ALTER TABLE agent.execution_source_sessions
  ADD COLUMN ntlint_channel_consumed_at timestamptz;

CREATE FUNCTION agent.ntlint_consume_source_channel(
  p_tenant uuid, p_owner uuid, p_workspace uuid, p_task uuid, p_run uuid,
  p_goal bigint, p_lease bigint, p_worker text, p_restore bigint,
  p_execution uuid, p_binding text, p_session uuid
) RETURNS void LANGUAGE plpgsql STRICT SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
BEGIN
  -- Reuse the canonical lock order and current Run, attempt and snapshot checks.
  PERFORM agent.execution_check_running(p_tenant,p_owner,p_workspace,p_task,p_run,p_goal,p_lease,p_worker,
                                        p_restore,p_execution,p_binding);
  UPDATE agent.execution_source_sessions
     SET ntlint_channel_consumed_at=clock_timestamp()
   WHERE tenant_id=p_tenant AND execution_id=p_execution AND session_id=p_session
     AND expires_at > clock_timestamp() AND ntlint_channel_consumed_at IS NULL;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'NTLINT_CHANNEL_UNAVAILABLE' USING ERRCODE='insufficient_privilege';
  END IF;
END $$;
REVOKE ALL ON FUNCTION agent.ntlint_consume_source_channel(uuid,uuid,uuid,uuid,uuid,bigint,bigint,text,bigint,uuid,text,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.ntlint_consume_source_channel(uuid,uuid,uuid,uuid,uuid,bigint,bigint,text,bigint,uuid,text,uuid) TO aiagent_tool_gateway;
