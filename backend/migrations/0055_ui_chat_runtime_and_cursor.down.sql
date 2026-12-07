DROP POLICY IF EXISTS ui_messages_tool_gateway_select ON agent.ui_messages;
REVOKE SELECT ON agent.ui_messages FROM aiagent_tool_gateway;

DROP POLICY IF EXISTS ui_messages_runtime_update ON agent.ui_messages;
DROP POLICY IF EXISTS ui_messages_runtime_insert ON agent.ui_messages;
DROP POLICY IF EXISTS ui_messages_runtime_select ON agent.ui_messages;
REVOKE SELECT, INSERT, UPDATE ON agent.ui_messages FROM aiagent_runtime;

DROP INDEX IF EXISTS agent.ui_messages_thread_cursor_idx;
DROP INDEX IF EXISTS agent.ui_messages_channel_cursor_idx;
DROP INDEX IF EXISTS agent.ui_messages_run_lookup_idx;
DROP INDEX IF EXISTS agent.ui_messages_one_assistant_per_run_idx;

ALTER TABLE agent.ui_messages
  DROP COLUMN IF EXISTS updated_at,
  DROP COLUMN IF EXISTS delivery_status,
  DROP COLUMN IF EXISTS reply_to_message_id;
