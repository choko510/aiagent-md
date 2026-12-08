-- 0061_r9_extraction_idempotency_and_authority (down)

REVOKE SELECT ON agent.cost_usage_records FROM aiagent_model_gateway;
REVOKE EXECUTE ON FUNCTION agent.memory_consent_granted(uuid, uuid, text) FROM aiagent_model_gateway;

DROP FUNCTION IF EXISTS agent.memory_extract_record_execution_state(uuid, uuid, uuid, bigint, text, text, jsonb, uuid, bigint);
DROP FUNCTION IF EXISTS agent.memory_extract_acquire_execution(uuid, uuid, uuid, uuid, uuid, bigint, bigint, text, integer);
DROP TABLE IF EXISTS agent.memory_extraction_executions;

ALTER FUNCTION agent.memory_semantic_candidates_owner(uuid, uuid, uuid, text, jsonb, integer, uuid)
  SET search_path = pg_catalog, agent;
ALTER FUNCTION agent.memory_semantic_candidates(uuid, uuid, uuid, uuid, bigint, text, text, jsonb, integer)
  SET search_path = pg_catalog, agent;
ALTER FUNCTION agent.memory_index_commit_vector(uuid, uuid, text, character, integer, jsonb)
  SET search_path = pg_catalog, agent;
