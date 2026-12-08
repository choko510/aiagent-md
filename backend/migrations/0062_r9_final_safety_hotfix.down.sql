-- 0062_r9_final_safety_hotfix (down)

DROP FUNCTION IF EXISTS agent.background_cost_settle(uuid, uuid, text, bigint);
DROP FUNCTION IF EXISTS agent.background_cost_reserve(uuid, uuid, uuid, uuid, uuid, uuid, text, bigint, bigint, bigint);
DROP TABLE IF EXISTS agent.background_cost_reservations;

DROP FUNCTION IF EXISTS agent.memory_extract_record_execution_state(uuid, uuid, uuid, bigint, text, text, text, bytea, bytea, timestamptz, uuid, bigint);
DROP FUNCTION IF EXISTS agent.memory_extract_acquire_execution(uuid, uuid, uuid, uuid, uuid, bigint, bigint, text, integer);
DROP FUNCTION IF EXISTS agent.memory_extract_purge_expired_facts(integer);
DROP FUNCTION IF EXISTS agent.memory_extract_purge_owner_facts(uuid, uuid);

ALTER TABLE agent.memory_extraction_executions
  DROP CONSTRAINT IF EXISTS memory_extraction_executions_no_plaintext_facts_check;
ALTER TABLE agent.memory_extraction_executions
  DROP CONSTRAINT IF EXISTS memory_extraction_executions_status_check;
UPDATE agent.memory_extraction_executions SET status = 'UNKNOWN' WHERE status = 'DISPATCHED';
ALTER TABLE agent.memory_extraction_executions
  ADD CONSTRAINT memory_extraction_executions_status_check
  CHECK (status IN ('IN_FLIGHT', 'EXTRACTED', 'UNKNOWN', 'COMPLETED'));

ALTER TABLE agent.memory_extraction_executions
  DROP COLUMN IF EXISTS facts_expires_at,
  DROP COLUMN IF EXISTS facts_ciphertext,
  DROP COLUMN IF EXISTS facts_nonce,
  DROP COLUMN IF EXISTS facts_key_id,
  DROP COLUMN IF EXISTS dispatched_at;
