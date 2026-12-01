DROP POLICY IF EXISTS watch_change_decisions_gateway_read ON agent.watch_change_decisions;
DROP POLICY IF EXISTS watch_change_baselines_gateway_read ON agent.watch_change_baselines;
DROP POLICY IF EXISTS watch_change_decisions_ops_all ON agent.watch_change_decisions;
DROP POLICY IF EXISTS watch_change_baselines_ops_all ON agent.watch_change_baselines;
DROP POLICY IF EXISTS watch_change_decisions_tenant ON agent.watch_change_decisions;
DROP POLICY IF EXISTS watch_change_baselines_tenant ON agent.watch_change_baselines;
DROP TABLE IF EXISTS agent.watch_change_decisions;
DROP TABLE IF EXISTS agent.watch_change_baselines;
