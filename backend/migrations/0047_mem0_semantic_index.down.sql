DROP FUNCTION IF EXISTS agent.memory_semantic_candidates(uuid, uuid, uuid, uuid, bigint, text, text, jsonb, integer);
DROP FUNCTION IF EXISTS agent.memory_index_fail_job(uuid, uuid, text, text, boolean);
DROP FUNCTION IF EXISTS agent.memory_index_complete_delete(uuid, uuid, text, text);
DROP FUNCTION IF EXISTS agent.memory_index_commit_vector(uuid, uuid, text, char(64), integer, jsonb);
DROP FUNCTION IF EXISTS agent.memory_index_fetch_ciphertext(uuid, uuid, uuid, uuid, uuid, text);
DROP FUNCTION IF EXISTS agent.memory_index_claim_jobs(text, integer, integer);
DROP FUNCTION IF EXISTS agent.pgvector_available();

DROP TABLE IF EXISTS agent.memory_semantic_vectors;
DROP TABLE IF EXISTS agent.memory_index_receipts;
DROP TABLE IF EXISTS agent.memory_index_cursors;
DROP TABLE IF EXISTS agent.memory_index_jobs;
