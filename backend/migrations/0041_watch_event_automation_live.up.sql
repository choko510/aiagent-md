-- 0041_watch_event_automation_live: Live Watch->Task->Observation->Change->Outbox schema,
-- EventWorkerSupervisor health table, and least-privilege grants/RLS for aiagent_relay.
--
-- NOTE on upgrading pre-v40 databases before 0040 (event_ingress_github_body_uniq_idx):
-- 0040 is immutable and left completely unchanged. Operators upgrading pre-v40 DBs should first run:
--   SELECT * FROM agent.find_pre_v40_github_body_duplicates();
-- (or run the underlying GROUP BY tenant_id, subscription_id, body_sha256 WHERE provider='github' HAVING count(*) > 1)
-- and archive/dedupe any legacy colliding rows before applying 0040.

CREATE FUNCTION agent.find_pre_v40_github_body_duplicates()
RETURNS TABLE(tenant_id uuid, subscription_id uuid, body_sha256 char(64), row_count bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
  SELECT r.tenant_id, r.subscription_id, r.body_sha256, count(*)::bigint AS row_count
    FROM agent.event_ingress_receipts r
   WHERE r.provider = 'github'
   GROUP BY r.tenant_id, r.subscription_id, r.body_sha256
  HAVING count(*) > 1
$$;
REVOKE ALL ON FUNCTION agent.find_pre_v40_github_body_duplicates() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.find_pre_v40_github_body_duplicates() TO aiagent_ops;

ALTER TABLE agent.automation_watches
  ADD COLUMN IF NOT EXISTS target_url text
    CHECK (target_url IS NULL OR (length(target_url) BETWEEN 1 AND 2048 AND target_url ~ '^https?://')),
  ADD COLUMN IF NOT EXISTS source_config_json jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (jsonb_typeof(source_config_json) = 'object'),
  ADD COLUMN IF NOT EXISTS extraction_spec_json jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (jsonb_typeof(extraction_spec_json) = 'object'),
  ADD COLUMN IF NOT EXISTS change_policy_json jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (jsonb_typeof(change_policy_json) = 'object'),
  ADD COLUMN IF NOT EXISTS notification_binding_ids_json jsonb NOT NULL DEFAULT '[]'::jsonb
    CHECK (jsonb_typeof(notification_binding_ids_json) = 'array'),
  ADD COLUMN IF NOT EXISTS profile_code text NOT NULL DEFAULT 'default'
    CHECK (profile_code ~ '^[a-z][a-z0-9_-]{0,63}$'),
  ADD COLUMN IF NOT EXISTS auto_dispatch_enabled boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now();

ALTER TABLE agent.automation_watch_slots
  ADD COLUMN IF NOT EXISTS task_id uuid,
  ADD COLUMN IF NOT EXISTS run_id uuid,
  ADD COLUMN IF NOT EXISTS decision_id uuid;

ALTER TABLE agent.automation_watch_slots
  ADD CONSTRAINT automation_watch_slots_task_fk
    FOREIGN KEY (tenant_id, task_id) REFERENCES agent.tasks(tenant_id, id),
  ADD CONSTRAINT automation_watch_slots_decision_fk
    FOREIGN KEY (tenant_id, decision_id) REFERENCES agent.watch_change_decisions(tenant_id, id);

CREATE TABLE agent.event_worker_health (
  worker_id text PRIMARY KEY CHECK (length(worker_id) BETWEEN 1 AND 128),
  process_role text NOT NULL CHECK (process_role IN ('api', 'relay', 'worker', 'test')),
  mode text NOT NULL CHECK (mode IN ('running', 'manual_only', 'stopped', 'degraded')),
  started_at timestamptz NOT NULL DEFAULT now(),
  last_poll_at timestamptz,
  last_heartbeat_at timestamptz NOT NULL DEFAULT now(),
  stopped_at timestamptz,
  lag_seconds double precision NOT NULL DEFAULT 0.0 CHECK (lag_seconds >= 0.0),
  pending_count integer NOT NULL DEFAULT 0 CHECK (pending_count >= 0),
  dead_letter_count integer NOT NULL DEFAULT 0 CHECK (dead_letter_count >= 0),
  processed_count bigint NOT NULL DEFAULT 0 CHECK (processed_count >= 0),
  error_count bigint NOT NULL DEFAULT 0 CHECK (error_count >= 0),
  last_error text CHECK (last_error IS NULL OR length(last_error) <= 512),
  updated_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE agent.event_worker_health ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON agent.event_worker_health FROM PUBLIC;

CREATE POLICY event_worker_health_service ON agent.event_worker_health
  TO aiagent_api, aiagent_relay, aiagent_ops
  USING (true) WITH CHECK (true);
CREATE POLICY event_worker_health_runtime_read ON agent.event_worker_health
  FOR SELECT TO aiagent_runtime USING (true);

GRANT SELECT, INSERT, UPDATE ON agent.event_worker_health TO aiagent_api, aiagent_relay;
GRANT SELECT ON agent.event_worker_health TO aiagent_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON agent.event_worker_health TO aiagent_ops;

-- Least-privilege grants for aiagent_relay on event ingestion tables (never exposing webhook signing secrets).
GRANT SELECT (
  tenant_id, id, owner_user_id, workspace_id, subscription_ref, provider, transport,
  provider_stable_identity, display_hint, event_types_json, filter_rules_json,
  goal_template, profile_code, budget_cap_json, purpose, consent_ref,
  status, eligibility_state, revision, generation, secret_version, prev_secret_expires_at,
  cursor_json, last_delivery_at, last_dispatch_at, last_error_code,
  created_at, updated_at, revoked_at
) ON agent.event_subscriptions TO aiagent_relay;
GRANT UPDATE (
  cursor_json, eligibility_state, last_delivery_at, last_dispatch_at, last_error_code, updated_at
) ON agent.event_subscriptions TO aiagent_relay;
GRANT SELECT, UPDATE ON agent.event_ingress_receipts TO aiagent_relay;
GRANT SELECT, INSERT ON agent.event_dispatch_receipts TO aiagent_relay;

CREATE POLICY event_sub_relay_tenant ON agent.event_subscriptions TO aiagent_relay
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
CREATE POLICY event_ingress_relay_tenant ON agent.event_ingress_receipts TO aiagent_relay
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
CREATE POLICY event_dispatch_relay_tenant ON agent.event_dispatch_receipts TO aiagent_relay
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

-- Narrow SECURITY DEFINER helpers so aiagent_relay can re-verify consented bindings and enqueue
-- notification intents inside the same Watch evaluation TX without direct SELECT on binding secrets.
CREATE FUNCTION agent.list_consented_notification_binding_ids(
  p_tenant_id uuid,
  p_owner_user_id uuid,
  p_workspace_id uuid
) RETURNS TABLE(id uuid)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
BEGIN
  IF nullif(current_setting('aiagent.tenant_id', true), '')::uuid IS DISTINCT FROM p_tenant_id THEN
    RAISE EXCEPTION 'tenant scope mismatch' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN QUERY
  SELECT b.id
    FROM agent.notification_bindings b
   WHERE b.tenant_id = p_tenant_id
     AND b.owner_user_id = p_owner_user_id
     AND b.workspace_id = p_workspace_id
     AND b.consent_granted = true
     AND b.opted_out_at IS NULL
     AND b.revoked_at IS NULL;
END $$;

CREATE FUNCTION agent.verify_notification_binding_for_enqueue(
  p_tenant_id uuid,
  p_binding_id uuid,
  p_owner_user_id uuid,
  p_workspace_id uuid
) RETURNS TABLE(
  id uuid,
  binding_version bigint,
  consent_granted boolean,
  consent_version bigint,
  opted_out_at timestamptz,
  revoked_at timestamptz,
  quiet_start_hour smallint,
  quiet_end_hour smallint,
  timezone_id text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
BEGIN
  IF nullif(current_setting('aiagent.tenant_id', true), '')::uuid IS DISTINCT FROM p_tenant_id THEN
    RAISE EXCEPTION 'tenant scope mismatch' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN QUERY
  SELECT b.id, b.binding_version, b.consent_granted, b.consent_version,
         b.opted_out_at, b.revoked_at, b.quiet_start_hour, b.quiet_end_hour, b.timezone_id
    FROM agent.notification_bindings b
   WHERE b.tenant_id = p_tenant_id
     AND b.id = p_binding_id
     AND b.owner_user_id = p_owner_user_id
     AND b.workspace_id = p_workspace_id
   FOR SHARE;
END $$;

CREATE FUNCTION agent.insert_notification_intent_tx(
  p_tenant_id uuid,
  p_intent_id uuid,
  p_owner_user_id uuid,
  p_workspace_id uuid,
  p_binding_id uuid,
  p_binding_version bigint,
  p_consent_version bigint,
  p_semantic_event_key text,
  p_delivery_purpose text,
  p_source_kind text,
  p_source_ref text,
  p_evidence_urls_json jsonb,
  p_observed_at timestamptz,
  p_priority text,
  p_title text,
  p_summary_text text,
  p_status text,
  p_not_before_at timestamptz,
  p_next_attempt_at timestamptz,
  p_restore_incarnation bigint
) RETURNS SETOF agent.notification_intents
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE
  v_ok boolean;
  v_row agent.notification_intents%ROWTYPE;
BEGIN
  IF nullif(current_setting('aiagent.tenant_id', true), '')::uuid IS DISTINCT FROM p_tenant_id THEN
    RAISE EXCEPTION 'tenant scope mismatch' USING ERRCODE = 'insufficient_privilege';
  END IF;
  SELECT EXISTS(
    SELECT 1 FROM agent.notification_bindings b
     WHERE b.tenant_id = p_tenant_id
       AND b.id = p_binding_id
       AND b.owner_user_id = p_owner_user_id
       AND b.workspace_id = p_workspace_id
       AND b.consent_granted = true
       AND b.opted_out_at IS NULL
       AND b.revoked_at IS NULL
  ) INTO v_ok;
  IF NOT v_ok THEN
    RAISE EXCEPTION 'notification consent required' USING ERRCODE = 'insufficient_privilege';
  END IF;

  INSERT INTO agent.notification_intents(
    tenant_id, id, owner_user_id, workspace_id, binding_id, binding_version, consent_version,
    semantic_event_key, delivery_purpose, source_kind, source_ref, evidence_urls_json, observed_at,
    priority, title, summary_text, status, not_before_at, next_attempt_at, restore_incarnation
  ) VALUES (
    p_tenant_id, p_intent_id, p_owner_user_id, p_workspace_id, p_binding_id, p_binding_version, p_consent_version,
    p_semantic_event_key, p_delivery_purpose, p_source_kind, p_source_ref, p_evidence_urls_json, p_observed_at,
    p_priority, p_title, p_summary_text, p_status, p_not_before_at, p_next_attempt_at, p_restore_incarnation
  )
  ON CONFLICT (tenant_id, owner_user_id, binding_id, semantic_event_key, delivery_purpose) DO NOTHING
  RETURNING * INTO v_row;

  IF v_row.id IS NOT NULL THEN
    RETURN NEXT v_row;
    RETURN;
  END IF;

  RETURN QUERY
  SELECT * FROM agent.notification_intents i
   WHERE i.tenant_id = p_tenant_id
     AND i.owner_user_id = p_owner_user_id
     AND i.binding_id = p_binding_id
     AND i.semantic_event_key = p_semantic_event_key
     AND i.delivery_purpose = p_delivery_purpose;
END $$;

REVOKE ALL ON FUNCTION agent.list_consented_notification_binding_ids(uuid, uuid, uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION agent.verify_notification_binding_for_enqueue(uuid, uuid, uuid, uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION agent.insert_notification_intent_tx(
  uuid, uuid, uuid, uuid, uuid, bigint, bigint, text, text, text, text, jsonb,
  timestamptz, text, text, text, text, timestamptz, timestamptz, bigint
) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION agent.list_consented_notification_binding_ids(uuid, uuid, uuid)
  TO aiagent_api, aiagent_relay, aiagent_ops;
GRANT EXECUTE ON FUNCTION agent.verify_notification_binding_for_enqueue(uuid, uuid, uuid, uuid)
  TO aiagent_api, aiagent_relay, aiagent_ops;
GRANT EXECUTE ON FUNCTION agent.insert_notification_intent_tx(
  uuid, uuid, uuid, uuid, uuid, bigint, bigint, text, text, text, text, jsonb,
  timestamptz, text, text, text, text, timestamptz, timestamptz, bigint
) TO aiagent_api, aiagent_relay, aiagent_ops;
