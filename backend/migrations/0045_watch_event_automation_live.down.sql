DROP FUNCTION IF EXISTS agent.insert_notification_intent_tx(
  uuid, uuid, uuid, uuid, uuid, bigint, bigint, text, text, text, text, jsonb,
  timestamptz, text, text, text, text, timestamptz, timestamptz, bigint
);
DROP FUNCTION IF EXISTS agent.verify_notification_binding_for_enqueue(uuid, uuid, uuid, uuid);
DROP FUNCTION IF EXISTS agent.list_consented_notification_binding_ids(uuid, uuid, uuid);

DROP POLICY IF EXISTS event_dispatch_relay_tenant ON agent.event_dispatch_receipts;
DROP POLICY IF EXISTS event_ingress_relay_tenant ON agent.event_ingress_receipts;
DROP POLICY IF EXISTS event_sub_relay_tenant ON agent.event_subscriptions;

REVOKE ALL ON agent.event_dispatch_receipts FROM aiagent_relay;
REVOKE ALL ON agent.event_ingress_receipts FROM aiagent_relay;
REVOKE ALL ON agent.event_subscriptions FROM aiagent_relay;

DROP TABLE IF EXISTS agent.event_worker_health;

ALTER TABLE agent.automation_watch_slots
  DROP CONSTRAINT IF EXISTS automation_watch_slots_decision_fk,
  DROP CONSTRAINT IF EXISTS automation_watch_slots_task_fk,
  DROP COLUMN IF EXISTS decision_id,
  DROP COLUMN IF EXISTS run_id,
  DROP COLUMN IF EXISTS task_id;

ALTER TABLE agent.automation_watches
  DROP COLUMN IF EXISTS updated_at,
  DROP COLUMN IF EXISTS auto_dispatch_enabled,
  DROP COLUMN IF EXISTS profile_code,
  DROP COLUMN IF EXISTS notification_binding_ids_json,
  DROP COLUMN IF EXISTS change_policy_json,
  DROP COLUMN IF EXISTS extraction_spec_json,
  DROP COLUMN IF EXISTS source_config_json,
  DROP COLUMN IF EXISTS target_url;

DROP FUNCTION IF EXISTS agent.find_pre_v40_github_body_duplicates();
