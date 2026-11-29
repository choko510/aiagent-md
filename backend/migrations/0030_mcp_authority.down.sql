-- Revert 0029_mcp_authority
DROP TABLE IF EXISTS
  agent.mcp_control_nonces,
  agent.mcp_pending_intents,
  agent.mcp_policy_records,
  agent.mcp_policy_state,
  agent.mcp_run_pins,
  agent.mcp_snapshot_history,
  agent.mcp_provider_state,
  agent.mcp_run_authority;
