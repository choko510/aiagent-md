-- 0057_r6_residual_closure:
-- R6-A (A-02): Durable bounded queue 'memory_extract' for post-task automatic Mem0 extraction.
-- R6-B (B-01/B-02/B-03): Per-run max_cost_micro_usd budget cap, atomic goal reservation & revision
-- binding, stuck-pending escalation metadata, periodic/criteria goal columns, and 5-state
-- SECURITY DEFINER cost settlement summary (VERIFIED/ESTIMATED/UNKNOWN/PENDING/ZERO_COST).

INSERT INTO queue.queues (
  name, visibility_ms, max_attempts, base_backoff_ms, max_backoff_ms,
  per_tenant_active_limit, global_active_limit
) VALUES (
  'memory_extract', 60000, 3, 2000, 30000, 2, 8
) ON CONFLICT (name) DO NOTHING;

ALTER TABLE agent.runs
  ADD COLUMN IF NOT EXISTS max_cost_micro_usd bigint
    CHECK (max_cost_micro_usd IS NULL OR max_cost_micro_usd >= 0);

ALTER TABLE agent.persistent_goals
  ADD COLUMN IF NOT EXISTS active_reservation_id uuid,
  ADD COLUMN IF NOT EXISTS active_reservation_micro_usd bigint NOT NULL DEFAULT 0
    CHECK (active_reservation_micro_usd >= 0),
  ADD COLUMN IF NOT EXISTS active_goal_revision integer
    CHECK (active_goal_revision IS NULL OR active_goal_revision >= 1),
  ADD COLUMN IF NOT EXISTS eval_interval_seconds integer
    CHECK (eval_interval_seconds IS NULL OR eval_interval_seconds >= 10),
  ADD COLUMN IF NOT EXISTS cron_expr text
    CHECK (cron_expr IS NULL OR length(cron_expr) BETWEEN 9 AND 128),
  ADD COLUMN IF NOT EXISTS achievement_criteria_json jsonb NOT NULL DEFAULT '[]'::jsonb
    CHECK (jsonb_typeof(achievement_criteria_json) = 'array');

ALTER TABLE agent.persistent_goal_settlements
  ADD COLUMN IF NOT EXISTS reservation_id uuid,
  ADD COLUMN IF NOT EXISTS settlement_status text NOT NULL DEFAULT 'VERIFIED'
    CHECK (settlement_status IN ('VERIFIED', 'ESTIMATED', 'UNKNOWN', 'PENDING', 'ZERO_COST'));

ALTER TABLE agent.persistent_goal_pending_settlements
  ADD COLUMN IF NOT EXISTS attempt_count integer NOT NULL DEFAULT 0
    CHECK (attempt_count >= 0),
  ADD COLUMN IF NOT EXISTS last_attempt_at timestamptz,
  ADD COLUMN IF NOT EXISTS next_retry_at timestamptz,
  ADD COLUMN IF NOT EXISTS escalated_at timestamptz;

CREATE INDEX IF NOT EXISTS persistent_goal_pending_due_idx
  ON agent.persistent_goal_pending_settlements (next_retry_at, created_at)
  WHERE settled_at IS NULL;

CREATE FUNCTION agent.run_cost_settlement_summary(p_tenant uuid, p_run uuid)
RETURNS TABLE (
  settlement_status text,
  spend_micro_usd bigint,
  attempt_count bigint,
  usage_count bigint
)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
  WITH attempts AS (
    SELECT id, status_code, provider_attempts
      FROM agent.model_attempts
     WHERE tenant_id = p_tenant
       AND run_id = p_run
       AND admitted = true
       AND cached = false
  ),
  usage_rows AS (
    SELECT usage_key, usage_kind, estimated_cost_micro_usd
      FROM agent.cost_usage_records
     WHERE tenant_id = p_tenant
       AND run_id = p_run
  ),
  agg AS (
    SELECT
      (SELECT COUNT(*) FROM attempts)::bigint AS a_cnt,
      (SELECT COUNT(*) FROM usage_rows)::bigint AS u_cnt,
      EXISTS (
        SELECT 1 FROM usage_rows
         WHERE usage_kind = 'UNKNOWN' OR estimated_cost_micro_usd IS NULL
      ) AS has_unknown,
      EXISTS (
        SELECT 1 FROM attempts a
         WHERE a.status_code IN ('RESERVED', 'STREAMING')
            OR (
              a.status_code IN ('COMPLETED', 'FAILED')
              AND a.provider_attempts > 0
              AND NOT EXISTS (
                SELECT 1 FROM usage_rows u
                 WHERE u.usage_key = 'model:' || a.id::text
              )
            )
      ) AS has_pending,
      EXISTS (
        SELECT 1 FROM usage_rows WHERE usage_kind = 'ESTIMATED'
      ) AS has_estimated,
      COALESCE((
        SELECT SUM(estimated_cost_micro_usd)
          FROM usage_rows
         WHERE usage_kind IN ('MEASURED', 'ESTIMATED')
           AND estimated_cost_micro_usd IS NOT NULL
      ), 0)::bigint AS total_spend
  )
  SELECT
    CASE
      WHEN has_unknown THEN 'UNKNOWN'
      WHEN has_pending THEN 'PENDING'
      WHEN u_cnt = 0 AND a_cnt = 0 THEN 'ZERO_COST'
      WHEN u_cnt = 0 THEN 'ZERO_COST'
      WHEN has_estimated THEN 'ESTIMATED'
      ELSE 'VERIFIED'
    END AS settlement_status,
    total_spend AS spend_micro_usd,
    a_cnt AS attempt_count,
    u_cnt AS usage_count
  FROM agg;
$$;

REVOKE ALL ON FUNCTION agent.run_cost_settlement_summary(uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.run_cost_settlement_summary(uuid, uuid)
  TO aiagent_runtime, aiagent_relay, aiagent_ops;

ALTER TABLE agent.outbox_messages DROP CONSTRAINT IF EXISTS outbox_messages_topic_check;
ALTER TABLE agent.outbox_messages
  ADD CONSTRAINT outbox_messages_topic_check
  CHECK (topic IN ('run', 'notification', 'sse', 'memory_extract'));
