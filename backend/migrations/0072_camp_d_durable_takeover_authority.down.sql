-- Down migration for 0072_camp_d_durable_takeover_authority.
DROP TABLE IF EXISTS agent.browser_takeover_input_receipts;
DROP TABLE IF EXISTS agent.browser_takeover_leases;
DROP TABLE IF EXISTS agent.browser_takeover_tickets;
