-- 0065_ui_chat_runtime_and_cursor: Additive columns, cursor-pagination indexes,
-- and least-privilege runtime/tool-gateway access on agent.ui_messages.
-- Migrations 0001-0054 remain unmodified.

ALTER TABLE agent.ui_messages
  ADD COLUMN IF NOT EXISTS reply_to_message_id uuid REFERENCES agent.ui_messages(id) ON DELETE SET NULL,
  ADD COLUMN IF NOT EXISTS delivery_status text NOT NULL DEFAULT 'final'
    CHECK (delivery_status IN ('pending','streaming','final','failed')),
  ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now();

CREATE UNIQUE INDEX IF NOT EXISTS ui_messages_one_assistant_per_run_idx
  ON agent.ui_messages (tenant_id, owner_user_id, run_id)
  WHERE role = 'assistant' AND run_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS ui_messages_run_lookup_idx
  ON agent.ui_messages (tenant_id, run_id, role)
  WHERE run_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS ui_messages_channel_cursor_idx
  ON agent.ui_messages (tenant_id, owner_user_id, workspace_id, channel_id, created_at DESC, id DESC)
  WHERE thread_id IS NULL;

CREATE INDEX IF NOT EXISTS ui_messages_thread_cursor_idx
  ON agent.ui_messages (tenant_id, owner_user_id, workspace_id, thread_id, created_at DESC, id DESC)
  WHERE thread_id IS NOT NULL;

-- Runtime worker needs to read originating user rows and atomically upsert final
-- assistant replies keyed by (tenant_id, owner_user_id, run_id).
GRANT SELECT, INSERT, UPDATE ON agent.ui_messages TO aiagent_runtime;

CREATE POLICY ui_messages_runtime_select ON agent.ui_messages
  FOR SELECT TO aiagent_runtime
  USING (
    tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid
  );

CREATE POLICY ui_messages_runtime_insert ON agent.ui_messages
  FOR INSERT TO aiagent_runtime
  WITH CHECK (
    tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid
    AND nullif(current_setting('aiagent.owner_user_id', true), '')::uuid IS NOT NULL
    AND owner_user_id = nullif(current_setting('aiagent.owner_user_id', true), '')::uuid
    AND role = 'assistant'
    AND task_id IS NOT NULL
    AND run_id IS NOT NULL
  );

CREATE POLICY ui_messages_runtime_update ON agent.ui_messages
  FOR UPDATE TO aiagent_runtime
  USING (
    tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid
    AND nullif(current_setting('aiagent.owner_user_id', true), '')::uuid IS NOT NULL
    AND owner_user_id = nullif(current_setting('aiagent.owner_user_id', true), '')::uuid
    AND role = 'assistant'
    AND run_id IS NOT NULL
  )
  WITH CHECK (
    tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid
    AND nullif(current_setting('aiagent.owner_user_id', true), '')::uuid IS NOT NULL
    AND owner_user_id = nullif(current_setting('aiagent.owner_user_id', true), '')::uuid
    AND role = 'assistant'
    AND task_id IS NOT NULL
    AND run_id IS NOT NULL
  );

-- Tool Gateway needs read-only inspection of attached artifact_ids_json for a claimed run.
GRANT SELECT ON agent.ui_messages TO aiagent_tool_gateway;

CREATE POLICY ui_messages_tool_gateway_select ON agent.ui_messages
  FOR SELECT TO aiagent_tool_gateway
  USING (
    tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid
  );
