-- 0062_r9_final_safety_hotfix:
-- 1. Extraction Data Protection: encrypt extracted facts via existing KeyRing (no plaintext facts_json),
--    enforce erasure on COMPLETED / consent revoke / retention expiry, preserve EXTRACTED recovery.
-- 2. Crash-Safe Extraction: distinguish IN_FLIGHT (unsent) vs DISPATCHED (sent to provider), park
--    expired DISPATCHED as UNKNOWN without resending, and enforce lease/fence on EXTRACTED recovery.
-- 3. Background Cost Enforcement: atomic pre-send cost reservation bound to persistent_goals budget
--    (with terminal-goal freeze) and explicit memory/daily budget via existing cost_usage_records.

-- 1 & 2. Extend agent.memory_extraction_executions with encrypted fact columns, expiry, and DISPATCHED state
ALTER TABLE agent.memory_extraction_executions
  ADD COLUMN IF NOT EXISTS dispatched_at timestamptz,
  ADD COLUMN IF NOT EXISTS facts_key_id text,
  ADD COLUMN IF NOT EXISTS facts_nonce bytea,
  ADD COLUMN IF NOT EXISTS facts_ciphertext bytea,
  ADD COLUMN IF NOT EXISTS facts_expires_at timestamptz;

-- Clear any legacy plaintext facts_json rows
UPDATE agent.memory_extraction_executions SET facts_json = NULL WHERE facts_json IS NOT NULL;

ALTER TABLE agent.memory_extraction_executions
  DROP CONSTRAINT IF EXISTS memory_extraction_executions_status_check;
ALTER TABLE agent.memory_extraction_executions
  ADD CONSTRAINT memory_extraction_executions_status_check
  CHECK (status IN ('IN_FLIGHT', 'DISPATCHED', 'EXTRACTED', 'UNKNOWN', 'COMPLETED'));

ALTER TABLE agent.memory_extraction_executions
  DROP CONSTRAINT IF EXISTS memory_extraction_executions_no_plaintext_facts_check;
ALTER TABLE agent.memory_extraction_executions
  ADD CONSTRAINT memory_extraction_executions_no_plaintext_facts_check
  CHECK (facts_json IS NULL);

-- Purge helper for consent revoke & retention expiry
CREATE OR REPLACE FUNCTION agent.memory_extract_purge_owner_facts(
  p_tenant uuid,
  p_owner uuid
) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE affected integer := 0;
BEGIN
  UPDATE agent.memory_extraction_executions e
     SET facts_json = NULL,
         facts_key_id = NULL,
         facts_nonce = NULL,
         facts_ciphertext = NULL,
         facts_expires_at = NULL,
         status = CASE WHEN e.status = 'EXTRACTED' THEN 'UNKNOWN' ELSE e.status END,
         lease_until = CASE WHEN e.status = 'EXTRACTED' THEN NULL ELSE e.lease_until END,
         updated_at = now()
    FROM agent.tasks t
   WHERE t.tenant_id = e.tenant_id
     AND t.id = e.task_id
     AND e.tenant_id = p_tenant
     AND t.owner_user_id = p_owner
     AND (e.facts_ciphertext IS NOT NULL OR e.facts_json IS NOT NULL OR e.status = 'EXTRACTED');
  GET DIAGNOSTICS affected = ROW_COUNT;
  RETURN affected;
END $$;
REVOKE ALL ON FUNCTION agent.memory_extract_purge_owner_facts(uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_extract_purge_owner_facts(uuid, uuid)
  TO aiagent_api, aiagent_model_gateway, aiagent_ops;

CREATE OR REPLACE FUNCTION agent.memory_extract_purge_expired_facts(
  p_limit integer DEFAULT 200
) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE
  affected integer := 0;
  bounded_limit integer := greatest(1, least(coalesce(p_limit, 200), 1000));
BEGIN
  WITH expired AS (
    SELECT tenant_id, task_id, run_id, source_revision
      FROM agent.memory_extraction_executions
     WHERE facts_expires_at IS NOT NULL
       AND facts_expires_at <= now()
       AND (facts_ciphertext IS NOT NULL OR facts_json IS NOT NULL OR status = 'EXTRACTED')
     ORDER BY facts_expires_at ASC
     LIMIT bounded_limit
     FOR UPDATE SKIP LOCKED
  )
  UPDATE agent.memory_extraction_executions e
     SET facts_json = NULL,
         facts_key_id = NULL,
         facts_nonce = NULL,
         facts_ciphertext = NULL,
         facts_expires_at = NULL,
         status = CASE WHEN e.status = 'EXTRACTED' THEN 'UNKNOWN' ELSE e.status END,
         lease_until = CASE WHEN e.status = 'EXTRACTED' THEN NULL ELSE e.lease_until END,
         updated_at = now()
    FROM expired x
   WHERE e.tenant_id = x.tenant_id
     AND e.task_id = x.task_id
     AND e.run_id = x.run_id
     AND e.source_revision = x.source_revision;
  GET DIAGNOSTICS affected = ROW_COUNT;
  RETURN affected;
END $$;
REVOKE ALL ON FUNCTION agent.memory_extract_purge_expired_facts(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_extract_purge_expired_facts(integer)
  TO aiagent_model_gateway, aiagent_ops;

-- Replace acquire & state transition routines with encrypted ciphertext + DISPATCHED + EXTRACTED lease/fence
DROP FUNCTION IF EXISTS agent.memory_extract_acquire_execution(uuid, uuid, uuid, uuid, uuid, bigint, bigint, text, integer);
CREATE FUNCTION agent.memory_extract_acquire_execution(
  p_tenant uuid,
  p_owner uuid,
  p_workspace uuid,
  p_task uuid,
  p_run uuid,
  p_source_revision bigint,
  p_expected_incarnation bigint,
  p_worker_id text,
  p_lease_seconds integer DEFAULT 120
) RETURNS TABLE (
  decision text,
  facts_key_id text,
  facts_nonce bytea,
  facts_ciphertext bytea,
  restore_incarnation bigint
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE
  cur_inc bigint;
  cur_goal_rev bigint;
  existing_rec agent.memory_extraction_executions%ROWTYPE;
  bounded_lease integer := greatest(10, least(coalesce(p_lease_seconds, 120), 600));
BEGIN
  SELECT s.restore_incarnation INTO cur_inc FROM agent.schema_control s WHERE s.singleton;

  PERFORM pg_advisory_xact_lock(
    hashtextextended(
      'mem_extract_exec:' || p_tenant::text || ':' || p_task::text || ':' || p_run::text || ':' || p_source_revision::text,
      0
    )
  );

  IF NOT agent.scope_active(p_tenant, p_owner, p_workspace) THEN
    PERFORM agent.memory_extract_purge_owner_facts(p_tenant, p_owner);
    RETURN QUERY SELECT 'DENIED_SCOPE'::text, NULL::text, NULL::bytea, NULL::bytea, cur_inc;
    RETURN;
  END IF;

  IF NOT agent.memory_consent_granted(p_tenant, p_owner, 'managed_mem0') THEN
    PERFORM agent.memory_extract_purge_owner_facts(p_tenant, p_owner);
    RETURN QUERY SELECT 'DENIED_CONSENT'::text, NULL::text, NULL::bytea, NULL::bytea, cur_inc;
    RETURN;
  END IF;

  SELECT t.goal_revision INTO cur_goal_rev
    FROM agent.tasks t
    JOIN agent.runs r ON r.tenant_id = t.tenant_id AND r.task_id = t.id AND r.id = p_run
   WHERE t.tenant_id = p_tenant
     AND t.id = p_task
     AND t.owner_user_id = p_owner
     AND t.workspace_id = p_workspace
     AND r.status_code = 'SUCCEEDED';

  IF cur_goal_rev IS NULL THEN
    RETURN QUERY SELECT 'DENIED_SCOPE'::text, NULL::text, NULL::bytea, NULL::bytea, cur_inc;
    RETURN;
  END IF;

  IF cur_goal_rev <> p_source_revision THEN
    RETURN QUERY SELECT 'STALE_REVISION'::text, NULL::text, NULL::bytea, NULL::bytea, cur_inc;
    RETURN;
  END IF;

  IF p_expected_incarnation > 0 AND cur_inc <> p_expected_incarnation THEN
    RETURN QUERY SELECT 'STALE_INCARNATION'::text, NULL::text, NULL::bytea, NULL::bytea, cur_inc;
    RETURN;
  END IF;

  SELECT * INTO existing_rec
    FROM agent.memory_extraction_executions e
   WHERE e.tenant_id = p_tenant
     AND e.task_id = p_task
     AND e.run_id = p_run
     AND e.source_revision = p_source_revision
     FOR UPDATE;

  IF FOUND THEN
    IF existing_rec.status = 'COMPLETED' THEN
      RETURN QUERY SELECT 'SKIP_COMPLETED'::text, NULL::text, NULL::bytea, NULL::bytea, cur_inc;
      RETURN;
    END IF;
    IF existing_rec.status = 'UNKNOWN' THEN
      RETURN QUERY SELECT 'PARK_UNKNOWN'::text, NULL::text, NULL::bytea, NULL::bytea, cur_inc;
      RETURN;
    END IF;
    IF existing_rec.status = 'DISPATCHED' THEN
      -- Crash-Safe Extraction: never resend after provider dispatch!
      IF existing_rec.lease_until IS NOT NULL
         AND existing_rec.lease_until > now()
         AND existing_rec.worker_id IS DISTINCT FROM p_worker_id THEN
        RETURN QUERY SELECT 'BUSY_IN_FLIGHT'::text, NULL::text, NULL::bytea, NULL::bytea, cur_inc;
        RETURN;
      END IF;
      -- Lease expired or worker crashed after provider dispatch -> park UNKNOWN
      UPDATE agent.memory_extraction_executions
         SET status = 'UNKNOWN',
             lease_until = NULL,
             facts_json = NULL,
             facts_key_id = NULL,
             facts_nonce = NULL,
             facts_ciphertext = NULL,
             facts_expires_at = NULL,
             updated_at = now()
       WHERE tenant_id = p_tenant
         AND task_id = p_task
         AND run_id = p_run
         AND source_revision = p_source_revision;
      IF existing_rec.attempt_id IS NOT NULL THEN
        UPDATE agent.model_attempts
           SET status_code = 'FAILED',
               usage_quality = 'UNKNOWN',
               reason_code = 'BACKGROUND_EXTRACTION_CRASH_UNKNOWN',
               finished_at = COALESCE(finished_at, now())
         WHERE tenant_id = p_tenant
           AND id = existing_rec.attempt_id
           AND status_code IN ('RESERVED', 'STREAMING');
        INSERT INTO agent.cost_usage_records(
          tenant_id, id, task_id, run_id, usage_key, metering_kind_code, usage_kind,
          provider_key, logical_call_id, input_units, output_units, estimated_cost_micro_usd
        ) VALUES (
          p_tenant, gen_random_uuid(), p_task, p_run,
          'bg_extract:' || existing_rec.attempt_id::text,
          'model_memory_extract_tokens', 'UNKNOWN', NULL, existing_rec.attempt_id::text, NULL, NULL, NULL
        ) ON CONFLICT DO NOTHING;
        PERFORM agent.background_cost_settle(p_tenant, existing_rec.attempt_id, 'UNKNOWN', NULL);
      END IF;
      RETURN QUERY SELECT 'PARK_UNKNOWN'::text, NULL::text, NULL::bytea, NULL::bytea, cur_inc;
      RETURN;
    END IF;
    IF existing_rec.status = 'EXTRACTED' THEN
      -- Enforce retention expiry before reuse
      IF existing_rec.facts_expires_at IS NOT NULL AND existing_rec.facts_expires_at <= now() THEN
        UPDATE agent.memory_extraction_executions
           SET status = 'UNKNOWN',
               lease_until = NULL,
               facts_json = NULL,
               facts_key_id = NULL,
               facts_nonce = NULL,
               facts_ciphertext = NULL,
               facts_expires_at = NULL,
               updated_at = now()
         WHERE tenant_id = p_tenant
           AND task_id = p_task
           AND run_id = p_run
           AND source_revision = p_source_revision;
        RETURN QUERY SELECT 'PARK_UNKNOWN'::text, NULL::text, NULL::bytea, NULL::bytea, cur_inc;
        RETURN;
      END IF;
      -- Enforce lease & fence on EXTRACTED recovery
      IF existing_rec.lease_until IS NOT NULL
         AND existing_rec.lease_until > now()
         AND existing_rec.worker_id IS DISTINCT FROM p_worker_id THEN
        RETURN QUERY SELECT 'BUSY_IN_FLIGHT'::text, NULL::text, NULL::bytea, NULL::bytea, cur_inc;
        RETURN;
      END IF;
      UPDATE agent.memory_extraction_executions
         SET worker_id = p_worker_id,
             lease_until = now() + make_interval(secs => bounded_lease),
             restore_incarnation = cur_inc,
             updated_at = now()
       WHERE tenant_id = p_tenant
         AND task_id = p_task
         AND run_id = p_run
         AND source_revision = p_source_revision;
      RETURN QUERY SELECT 'REUSE_EXTRACTED'::text, existing_rec.facts_key_id, existing_rec.facts_nonce, existing_rec.facts_ciphertext, cur_inc;
      RETURN;
    END IF;
    -- status = 'IN_FLIGHT' (unsent to provider)
    IF existing_rec.lease_until IS NOT NULL
       AND existing_rec.lease_until > now()
       AND existing_rec.worker_id IS DISTINCT FROM p_worker_id THEN
      RETURN QUERY SELECT 'BUSY_IN_FLIGHT'::text, NULL::text, NULL::bytea, NULL::bytea, cur_inc;
      RETURN;
    END IF;
    UPDATE agent.memory_extraction_executions
       SET status = 'IN_FLIGHT',
           worker_id = p_worker_id,
           lease_until = now() + make_interval(secs => bounded_lease),
           restore_incarnation = cur_inc,
           updated_at = now()
     WHERE tenant_id = p_tenant
       AND task_id = p_task
       AND run_id = p_run
       AND source_revision = p_source_revision;
    RETURN QUERY SELECT 'PROCEED'::text, NULL::text, NULL::bytea, NULL::bytea, cur_inc;
    RETURN;
  END IF;

  INSERT INTO agent.memory_extraction_executions (
    tenant_id, task_id, run_id, source_revision, status, worker_id,
    lease_until, restore_incarnation, facts_json, attempt_id, cost_micro_usd, updated_at
  ) VALUES (
    p_tenant, p_task, p_run, p_source_revision, 'IN_FLIGHT', p_worker_id,
    now() + make_interval(secs => bounded_lease), cur_inc, NULL, NULL, NULL, now()
  );

  RETURN QUERY SELECT 'PROCEED'::text, NULL::text, NULL::bytea, NULL::bytea, cur_inc;
END $$;
REVOKE ALL ON FUNCTION agent.memory_extract_acquire_execution(uuid, uuid, uuid, uuid, uuid, bigint, bigint, text, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_extract_acquire_execution(uuid, uuid, uuid, uuid, uuid, bigint, bigint, text, integer)
  TO aiagent_model_gateway;

DROP FUNCTION IF EXISTS agent.memory_extract_record_execution_state(uuid, uuid, uuid, bigint, text, text, jsonb, uuid, bigint);
CREATE FUNCTION agent.memory_extract_record_execution_state(
  p_tenant uuid,
  p_task uuid,
  p_run uuid,
  p_source_revision bigint,
  p_worker_id text,
  p_action text,
  p_facts_key_id text DEFAULT NULL,
  p_facts_nonce bytea DEFAULT NULL,
  p_facts_ciphertext bytea DEFAULT NULL,
  p_facts_expires_at timestamptz DEFAULT NULL,
  p_attempt_id uuid DEFAULT NULL,
  p_cost_micro_usd bigint DEFAULT NULL
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE
  affected integer := 0;
BEGIN
  IF p_action NOT IN ('RELEASE', 'DISPATCHED', 'EXTRACTED', 'UNKNOWN', 'COMPLETED') THEN
    RAISE EXCEPTION 'invalid execution state action: %', p_action USING ERRCODE = 'invalid_parameter_value';
  END IF;

  PERFORM pg_advisory_xact_lock(
    hashtextextended(
      'mem_extract_exec:' || p_tenant::text || ':' || p_task::text || ':' || p_run::text || ':' || p_source_revision::text,
      0
    )
  );

  IF p_action = 'RELEASE' THEN
    DELETE FROM agent.memory_extraction_executions
     WHERE tenant_id = p_tenant
       AND task_id = p_task
       AND run_id = p_run
       AND source_revision = p_source_revision
       AND worker_id = p_worker_id
       AND status = 'IN_FLIGHT';
    GET DIAGNOSTICS affected = ROW_COUNT;
    RETURN affected > 0;
  END IF;

  IF p_action = 'DISPATCHED' THEN
    UPDATE agent.memory_extraction_executions
       SET status = 'DISPATCHED',
           dispatched_at = now(),
           attempt_id = COALESCE(p_attempt_id, attempt_id),
           updated_at = now()
     WHERE tenant_id = p_tenant
       AND task_id = p_task
       AND run_id = p_run
       AND source_revision = p_source_revision
       AND worker_id = p_worker_id
       AND status = 'IN_FLIGHT';
    GET DIAGNOSTICS affected = ROW_COUNT;
    RETURN affected > 0;
  END IF;

  IF p_action = 'EXTRACTED' THEN
    UPDATE agent.memory_extraction_executions
       SET status = 'EXTRACTED',
           facts_json = NULL,
           facts_key_id = p_facts_key_id,
           facts_nonce = p_facts_nonce,
           facts_ciphertext = p_facts_ciphertext,
           facts_expires_at = COALESCE(p_facts_expires_at, now() + interval '24 hours'),
           attempt_id = COALESCE(p_attempt_id, attempt_id),
           cost_micro_usd = COALESCE(p_cost_micro_usd, cost_micro_usd),
           updated_at = now()
     WHERE tenant_id = p_tenant
       AND task_id = p_task
       AND run_id = p_run
       AND source_revision = p_source_revision
       AND worker_id = p_worker_id
       AND status IN ('IN_FLIGHT', 'DISPATCHED');
    GET DIAGNOSTICS affected = ROW_COUNT;
    RETURN affected > 0;
  END IF;

  -- COMPLETED or UNKNOWN: unconditionally erase stored encrypted facts & clear lease
  UPDATE agent.memory_extraction_executions
     SET status = p_action,
         facts_json = NULL,
         facts_key_id = NULL,
         facts_nonce = NULL,
         facts_ciphertext = NULL,
         facts_expires_at = NULL,
         attempt_id = COALESCE(p_attempt_id, attempt_id),
         cost_micro_usd = COALESCE(p_cost_micro_usd, cost_micro_usd),
         lease_until = NULL,
         updated_at = now()
   WHERE tenant_id = p_tenant
     AND task_id = p_task
     AND run_id = p_run
     AND source_revision = p_source_revision
     AND worker_id = p_worker_id;
  GET DIAGNOSTICS affected = ROW_COUNT;
  RETURN affected > 0;
END $$;
REVOKE ALL ON FUNCTION agent.memory_extract_record_execution_state(uuid, uuid, uuid, bigint, text, text, text, bytea, bytea, timestamptz, uuid, bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.memory_extract_record_execution_state(uuid, uuid, uuid, bigint, text, text, text, bytea, bytea, timestamptz, uuid, bigint)
  TO aiagent_model_gateway;

-- 3. Background Cost Enforcement (bound to existing agent.cost_usage_records & agent.persistent_goals)
CREATE TABLE agent.background_cost_reservations (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  task_id uuid,
  run_id uuid,
  goal_id uuid,
  purpose text NOT NULL CHECK (purpose IN ('memory_extract', 'memory_search')),
  reserved_micro_usd bigint NOT NULL CHECK (reserved_micro_usd >= 0),
  settled_micro_usd bigint CHECK (settled_micro_usd IS NULL OR settled_micro_usd >= 0),
  status text NOT NULL CHECK (status IN ('RESERVED', 'SETTLED', 'RELEASED', 'UNKNOWN')),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id)
);

CREATE INDEX background_cost_reservations_active_idx
  ON agent.background_cost_reservations (tenant_id, created_at)
  WHERE status IN ('RESERVED', 'UNKNOWN');

GRANT SELECT, INSERT, UPDATE ON agent.background_cost_reservations TO aiagent_model_gateway;
GRANT SELECT ON agent.background_cost_reservations TO aiagent_api, aiagent_runtime, aiagent_ops;

ALTER TABLE agent.background_cost_reservations ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.background_cost_reservations FORCE ROW LEVEL SECURITY;
CREATE POLICY api_tenant ON agent.background_cost_reservations TO aiagent_api
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
CREATE POLICY service_all ON agent.background_cost_reservations TO aiagent_runtime, aiagent_model_gateway,
  aiagent_tool_gateway, aiagent_relay, aiagent_sentinel, aiagent_ops USING (true) WITH CHECK (true);

CREATE FUNCTION agent.background_cost_reserve(
  p_tenant uuid,
  p_reservation_id uuid,
  p_owner uuid,
  p_workspace uuid,
  p_task uuid,
  p_run uuid,
  p_purpose text,
  p_reserve_micro_usd bigint,
  p_memory_daily_limit_micro_usd bigint DEFAULT NULL,
  p_tenant_daily_limit_micro_usd bigint DEFAULT NULL
) RETURNS TABLE (
  decision text,
  goal_id uuid,
  reason_code text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE
  v_goal agent.persistent_goals%ROWTYPE;
  v_goal_id uuid := NULL;
  v_mem_spent bigint := 0;
  v_tenant_spent bigint := 0;
  v_open_reserved bigint := 0;
  v_settled_unanchored bigint := 0;
  v_req bigint := greatest(0, coalesce(p_reserve_micro_usd, 0));
BEGIN
  IF p_purpose NOT IN ('memory_extract', 'memory_search') THEN
    RAISE EXCEPTION 'invalid background cost purpose: %', p_purpose USING ERRCODE = 'invalid_parameter_value';
  END IF;

  PERFORM pg_advisory_xact_lock(hashtextextended('bg_cost_budget:' || p_tenant::text, 0));

  IF NOT agent.scope_active(p_tenant, p_owner, p_workspace) THEN
    RETURN QUERY SELECT 'DENIED'::text, NULL::uuid, 'SCOPE_DENIED'::text;
    RETURN;
  END IF;

  -- Bind to persistent_goals if task belongs to a goal (enforce terminal-goal freeze & goal budget)
  IF p_task IS NOT NULL THEN
    SELECT g.* INTO v_goal
      FROM agent.persistent_goals g
     WHERE g.tenant_id = p_tenant
       AND (
         g.active_task_id = p_task::text
         OR EXISTS (
           SELECT 1 FROM agent.persistent_goal_settlements s
            WHERE s.tenant_id = p_tenant AND s.goal_id = g.id AND s.task_id = p_task::text
         )
         OR EXISTS (
           SELECT 1 FROM agent.persistent_goal_pending_settlements ps
            WHERE ps.tenant_id = p_tenant AND ps.goal_id = g.id AND ps.task_id = p_task::text
         )
       )
     ORDER BY g.updated_at DESC
     LIMIT 1
     FOR UPDATE;

    IF FOUND THEN
      v_goal_id := v_goal.id;
      IF v_goal.state <> 'active' THEN
        RETURN QUERY SELECT 'DENIED'::text, v_goal_id, 'TERMINAL_GOAL_BUDGET_FROZEN'::text;
        RETURN;
      END IF;
      IF v_goal.spent_micro_usd + v_goal.reserved_micro_usd + v_req > v_goal.budget_micro_usd THEN
        RETURN QUERY SELECT 'DENIED'::text, v_goal_id, 'GOAL_BUDGET_EXHAUSTED'::text;
        RETURN;
      END IF;
    END IF;
  END IF;

  -- Sum open RESERVED + parked UNKNOWN background reservations for today
  SELECT COALESCE(SUM(r.reserved_micro_usd), 0) INTO v_open_reserved
    FROM agent.background_cost_reservations r
   WHERE r.tenant_id = p_tenant
     AND r.status IN ('RESERVED', 'UNKNOWN')
     AND r.created_at >= date_trunc('day', now());

  -- Also include SETTLED owner-level (task_id IS NULL) background reservations not written to cost_usage_records
  SELECT COALESCE(SUM(COALESCE(r.settled_micro_usd, r.reserved_micro_usd)), 0) INTO v_settled_unanchored
    FROM agent.background_cost_reservations r
   WHERE r.tenant_id = p_tenant
     AND r.status = 'SETTLED'
     AND r.task_id IS NULL
     AND r.created_at >= date_trunc('day', now());

  IF p_memory_daily_limit_micro_usd IS NOT NULL THEN
    SELECT COALESCE(SUM(c.estimated_cost_micro_usd), 0) INTO v_mem_spent
      FROM agent.cost_usage_records c
     WHERE c.tenant_id = p_tenant
       AND c.metering_kind_code IN ('model_memory_extract_tokens', 'model_embed_tokens', 'model_memory_search_tokens')
       AND c.measured_at >= date_trunc('day', now());
    IF v_mem_spent + v_settled_unanchored + v_open_reserved + v_req > p_memory_daily_limit_micro_usd THEN
      RETURN QUERY SELECT 'DENIED'::text, v_goal_id, 'MEMORY_BUDGET_EXHAUSTED'::text;
      RETURN;
    END IF;
  END IF;

  IF p_tenant_daily_limit_micro_usd IS NOT NULL THEN
    SELECT COALESCE(SUM(c.estimated_cost_micro_usd), 0) INTO v_tenant_spent
      FROM agent.cost_usage_records c
     WHERE c.tenant_id = p_tenant
       AND c.measured_at >= date_trunc('day', now());
    IF v_tenant_spent + v_settled_unanchored + v_open_reserved + v_req > p_tenant_daily_limit_micro_usd THEN
      RETURN QUERY SELECT 'DENIED'::text, v_goal_id, 'DAILY_COST_LIMIT_EXCEEDED'::text;
      RETURN;
    END IF;
  END IF;

  IF v_goal_id IS NOT NULL AND v_req > 0 THEN
    UPDATE agent.persistent_goals
       SET reserved_micro_usd = reserved_micro_usd + v_req,
           updated_at = now()
     WHERE tenant_id = p_tenant AND id = v_goal_id;
  END IF;

  INSERT INTO agent.background_cost_reservations (
    tenant_id, id, owner_user_id, workspace_id, task_id, run_id, goal_id,
    purpose, reserved_micro_usd, settled_micro_usd, status, created_at, updated_at
  ) VALUES (
    p_tenant, p_reservation_id, p_owner, p_workspace, p_task, p_run, v_goal_id,
    p_purpose, v_req, NULL, 'RESERVED', now(), now()
  );

  RETURN QUERY SELECT 'ADMITTED'::text, v_goal_id, NULL::text;
END $$;
REVOKE ALL ON FUNCTION agent.background_cost_reserve(uuid, uuid, uuid, uuid, uuid, uuid, text, bigint, bigint, bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.background_cost_reserve(uuid, uuid, uuid, uuid, uuid, uuid, text, bigint, bigint, bigint)
  TO aiagent_model_gateway;

CREATE FUNCTION agent.background_cost_settle(
  p_tenant uuid,
  p_reservation_id uuid,
  p_action text,
  p_actual_micro_usd bigint DEFAULT NULL
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE
  rec agent.background_cost_reservations%ROWTYPE;
  v_actual bigint;
BEGIN
  IF p_action NOT IN ('SETTLE', 'RELEASE', 'UNKNOWN') THEN
    RAISE EXCEPTION 'invalid background cost settle action: %', p_action USING ERRCODE = 'invalid_parameter_value';
  END IF;

  PERFORM pg_advisory_xact_lock(hashtextextended('bg_cost_budget:' || p_tenant::text, 0));

  SELECT * INTO rec
    FROM agent.background_cost_reservations
   WHERE tenant_id = p_tenant AND id = p_reservation_id
     FOR UPDATE;

  IF NOT FOUND OR rec.status <> 'RESERVED' THEN
    RETURN false;
  END IF;

  IF p_action = 'RELEASE' THEN
    UPDATE agent.background_cost_reservations
       SET status = 'RELEASED', updated_at = now()
     WHERE tenant_id = p_tenant AND id = p_reservation_id;
    IF rec.goal_id IS NOT NULL AND rec.reserved_micro_usd > 0 THEN
      UPDATE agent.persistent_goals
         SET reserved_micro_usd = GREATEST(0, reserved_micro_usd - rec.reserved_micro_usd),
             updated_at = now()
       WHERE tenant_id = p_tenant AND id = rec.goal_id;
    END IF;
    RETURN true;
  END IF;

  IF p_action = 'UNKNOWN' THEN
    -- Keep reserved_micro_usd parked on both background_cost_reservations and persistent_goals
    UPDATE agent.background_cost_reservations
       SET status = 'UNKNOWN', settled_micro_usd = NULL, updated_at = now()
     WHERE tenant_id = p_tenant AND id = p_reservation_id;
    RETURN true;
  END IF;

  -- SETTLE
  v_actual := greatest(0, coalesce(p_actual_micro_usd, rec.reserved_micro_usd));
  UPDATE agent.background_cost_reservations
     SET status = 'SETTLED', settled_micro_usd = v_actual, updated_at = now()
   WHERE tenant_id = p_tenant AND id = p_reservation_id;

  IF rec.goal_id IS NOT NULL THEN
    UPDATE agent.persistent_goals
       SET reserved_micro_usd = GREATEST(0, reserved_micro_usd - rec.reserved_micro_usd),
           spent_micro_usd = spent_micro_usd + v_actual,
           updated_at = now()
     WHERE tenant_id = p_tenant AND id = rec.goal_id;
  END IF;
  RETURN true;
END $$;
REVOKE ALL ON FUNCTION agent.background_cost_settle(uuid, uuid, text, bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.background_cost_settle(uuid, uuid, text, bigint)
  TO aiagent_model_gateway;
