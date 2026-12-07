DELETE FROM agent.outbox_messages WHERE topic = 'memory_extract';
ALTER TABLE agent.outbox_messages DROP CONSTRAINT IF EXISTS outbox_messages_topic_check;
ALTER TABLE agent.outbox_messages
  ADD CONSTRAINT outbox_messages_topic_check
  CHECK (topic IN ('run', 'notification', 'sse'));

DROP FUNCTION IF EXISTS agent.run_cost_settlement_summary(uuid, uuid);
DROP INDEX IF EXISTS agent.persistent_goal_pending_due_idx;

ALTER TABLE agent.persistent_goal_pending_settlements
  DROP COLUMN IF EXISTS escalated_at,
  DROP COLUMN IF EXISTS next_retry_at,
  DROP COLUMN IF EXISTS last_attempt_at,
  DROP COLUMN IF EXISTS attempt_count;

ALTER TABLE agent.persistent_goal_settlements
  DROP COLUMN IF EXISTS settlement_status,
  DROP COLUMN IF EXISTS reservation_id;

ALTER TABLE agent.persistent_goals
  DROP COLUMN IF EXISTS achievement_criteria_json,
  DROP COLUMN IF EXISTS cron_expr,
  DROP COLUMN IF EXISTS eval_interval_seconds,
  DROP COLUMN IF EXISTS active_goal_revision,
  DROP COLUMN IF EXISTS active_reservation_micro_usd,
  DROP COLUMN IF EXISTS active_reservation_id;

ALTER TABLE agent.runs
  DROP COLUMN IF EXISTS max_cost_micro_usd;

DELETE FROM queue.queues WHERE name = 'memory_extract';
