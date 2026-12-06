-- Rollback 0055_r4_goal_kinds_and_cost_fn
DROP FUNCTION IF EXISTS agent.memory_consent_granted(uuid, uuid, text);
DROP FUNCTION IF EXISTS agent.verified_run_spend_micro_usd(uuid, uuid);
DROP TABLE IF EXISTS agent.persistent_goal_pending_settlements;
ALTER TABLE agent.persistent_goals
  DROP COLUMN IF EXISTS target_cycles,
  DROP COLUMN IF EXISTS goal_kind;
