-- Rollback 0054_r2_authority_and_settlement
DROP TABLE IF EXISTS agent.telegram_seen_updates;
DROP TABLE IF EXISTS agent.telegram_pairings;
DROP TABLE IF EXISTS agent.telegram_pairing_challenges;
DROP TABLE IF EXISTS agent.persistent_goal_settlements;
