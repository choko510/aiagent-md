DROP FUNCTION IF EXISTS agent.memory_owner_fetch_authorized_ciphertexts(uuid, uuid, uuid, uuid, integer);
DROP FUNCTION IF EXISTS agent.memory_extract_commit_canonical(uuid, uuid, uuid, uuid, uuid, uuid, text, text, timestamptz, timestamptz, text, boolean);
DROP FUNCTION IF EXISTS agent.memory_extract_fetch_run_context(uuid, uuid, uuid, uuid);

REVOKE SELECT, INSERT, UPDATE ON queue.job_attempts, queue.dead_letters FROM aiagent_model_gateway;
REVOKE SELECT, UPDATE ON queue.jobs, queue.queues FROM aiagent_model_gateway;
REVOKE USAGE, SELECT ON ALL SEQUENCES IN SCHEMA queue FROM aiagent_model_gateway;
REVOKE USAGE ON SCHEMA queue FROM aiagent_model_gateway;
