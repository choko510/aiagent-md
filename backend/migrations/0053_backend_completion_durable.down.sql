-- Rollback 0053_backend_completion_durable
DROP TABLE IF EXISTS agent.notification_digest_queue;
DROP TABLE IF EXISTS agent.persistent_goal_events;
DROP TABLE IF EXISTS agent.persistent_goals;
DROP TABLE IF EXISTS agent.feedback_learning_entries;
