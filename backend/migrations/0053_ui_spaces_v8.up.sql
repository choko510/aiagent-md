-- 0053_ui_spaces_v8: Additive UI Spaces V8 tables (personal chats, spaces, channels,
-- threads, messages, notes, and space promotion proposals).
-- Every table is strictly scoped by (tenant_id, owner_user_id, workspace_id) with
-- FORCED Row Level Security and least-privilege grants for aiagent_api / aiagent_ops.

CREATE TABLE agent.ui_spaces (
  id uuid PRIMARY KEY,
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  kind text NOT NULL CHECK (kind IN ('personal','space')),
  name text NOT NULL CHECK (length(name) BETWEEN 1 AND 128),
  icon text CHECK (icon IS NULL OR length(icon) <= 32),
  accent text CHECK (accent IS NULL OR length(accent) <= 64),
  description text NOT NULL DEFAULT '' CHECK (length(description) <= 2000),
  pinned boolean NOT NULL DEFAULT false,
  archived boolean NOT NULL DEFAULT false,
  revision bigint NOT NULL DEFAULT 1 CHECK (revision >= 1),
  deleted_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);
CREATE INDEX ui_spaces_scope_idx
  ON agent.ui_spaces (tenant_id, owner_user_id, workspace_id, kind, updated_at DESC)
  WHERE deleted_at IS NULL;

CREATE TABLE agent.ui_channels (
  id uuid PRIMARY KEY,
  space_id uuid NOT NULL REFERENCES agent.ui_spaces(id) ON DELETE CASCADE,
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  kind text NOT NULL CHECK (kind IN ('main','channel')),
  name text NOT NULL CHECK (length(name) BETWEEN 1 AND 128),
  description text NOT NULL DEFAULT '' CHECK (length(description) <= 2000),
  origin_channel_id uuid REFERENCES agent.ui_channels(id) ON DELETE SET NULL,
  origin_message_id uuid,
  is_default boolean NOT NULL DEFAULT false,
  pinned boolean NOT NULL DEFAULT false,
  archived boolean NOT NULL DEFAULT false,
  revision bigint NOT NULL DEFAULT 1 CHECK (revision >= 1),
  deleted_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);
CREATE INDEX ui_channels_space_idx
  ON agent.ui_channels (tenant_id, owner_user_id, space_id, updated_at DESC)
  WHERE deleted_at IS NULL;
CREATE UNIQUE INDEX ui_channels_one_default_idx
  ON agent.ui_channels (space_id)
  WHERE is_default AND deleted_at IS NULL;

CREATE TABLE agent.ui_threads (
  id uuid PRIMARY KEY,
  space_id uuid NOT NULL REFERENCES agent.ui_spaces(id) ON DELETE CASCADE,
  channel_id uuid NOT NULL REFERENCES agent.ui_channels(id) ON DELETE CASCADE,
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  origin_message_id uuid,
  title text NOT NULL CHECK (length(title) BETWEEN 1 AND 256),
  revision bigint NOT NULL DEFAULT 1 CHECK (revision >= 1),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);
CREATE INDEX ui_threads_channel_idx
  ON agent.ui_threads (tenant_id, owner_user_id, channel_id, updated_at DESC);

CREATE TABLE agent.ui_messages (
  id uuid PRIMARY KEY,
  space_id uuid NOT NULL REFERENCES agent.ui_spaces(id) ON DELETE CASCADE,
  channel_id uuid NOT NULL REFERENCES agent.ui_channels(id) ON DELETE CASCADE,
  thread_id uuid REFERENCES agent.ui_threads(id) ON DELETE CASCADE,
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  role text NOT NULL CHECK (role IN ('user','assistant','system')),
  content text NOT NULL CHECK (length(content) <= 40000),
  task_id uuid,
  run_id uuid,
  artifact_ids_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(artifact_ids_json) = 'array'),
  ui_surface_json jsonb CHECK (ui_surface_json IS NULL OR jsonb_typeof(ui_surface_json) = 'object'),
  proposal_id uuid,
  idempotency_key text CHECK (idempotency_key IS NULL OR length(idempotency_key) BETWEEN 1 AND 128),
  created_at timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);
CREATE UNIQUE INDEX ui_messages_idem_uniq_idx
  ON agent.ui_messages (tenant_id, owner_user_id, channel_id, idempotency_key)
  WHERE idempotency_key IS NOT NULL;
CREATE INDEX ui_messages_channel_idx
  ON agent.ui_messages (tenant_id, owner_user_id, channel_id, thread_id, created_at ASC);
CREATE INDEX ui_messages_task_idx
  ON agent.ui_messages (tenant_id, owner_user_id, task_id)
  WHERE task_id IS NOT NULL;

CREATE TABLE agent.ui_notes (
  id uuid PRIMARY KEY,
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  scope_kind text NOT NULL CHECK (scope_kind IN ('personal_chat','space','channel','thread')),
  scope_id uuid NOT NULL,
  source_message_id uuid,
  title text NOT NULL CHECK (length(title) BETWEEN 1 AND 256),
  body text NOT NULL CHECK (length(body) <= 20000),
  share_scope text NOT NULL DEFAULT 'private' CHECK (share_scope IN ('private','space','channel')),
  revision bigint NOT NULL DEFAULT 1 CHECK (revision >= 1),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);
CREATE INDEX ui_notes_scope_idx
  ON agent.ui_notes (tenant_id, owner_user_id, scope_kind, scope_id, updated_at DESC);

CREATE TABLE agent.ui_space_proposals (
  id uuid PRIMARY KEY,
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  source_channel_id uuid NOT NULL REFERENCES agent.ui_channels(id) ON DELETE CASCADE,
  idempotency_key text NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 128),
  title text NOT NULL CHECK (length(title) BETWEEN 1 AND 256),
  payload_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(payload_json) = 'object'),
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','accepted','dismissed')),
  created_space_id uuid REFERENCES agent.ui_spaces(id) ON DELETE SET NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  resolved_at timestamptz,
  UNIQUE (tenant_id, owner_user_id, idempotency_key),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);
CREATE INDEX ui_space_proposals_channel_idx
  ON agent.ui_space_proposals (tenant_id, owner_user_id, source_channel_id, created_at DESC);

REVOKE ALL ON agent.ui_spaces, agent.ui_channels, agent.ui_threads,
  agent.ui_messages, agent.ui_notes, agent.ui_space_proposals FROM PUBLIC;

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['ui_spaces','ui_channels','ui_threads','ui_messages','ui_notes','ui_space_proposals'] LOOP
    EXECUTE format('ALTER TABLE agent.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE agent.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format(
      'CREATE POLICY ui_spaces_tenant_isolation ON agent.%I TO aiagent_api '
      'USING (tenant_id = nullif(current_setting(''aiagent.tenant_id'', true), '''')::uuid '
      'AND nullif(current_setting(''aiagent.owner_user_id'', true), '''')::uuid IS NOT NULL '
      'AND owner_user_id = nullif(current_setting(''aiagent.owner_user_id'', true), '''')::uuid) '
      'WITH CHECK (tenant_id = nullif(current_setting(''aiagent.tenant_id'', true), '''')::uuid '
      'AND nullif(current_setting(''aiagent.owner_user_id'', true), '''')::uuid IS NOT NULL '
      'AND owner_user_id = nullif(current_setting(''aiagent.owner_user_id'', true), '''')::uuid)',
      t
    );
    EXECUTE format(
      'CREATE POLICY ui_spaces_ops_read ON agent.%I FOR SELECT TO aiagent_ops USING (true)',
      t
    );
  END LOOP;
END $$;

GRANT SELECT, INSERT, UPDATE, DELETE ON agent.ui_spaces, agent.ui_channels, agent.ui_threads,
  agent.ui_messages, agent.ui_notes, agent.ui_space_proposals TO aiagent_api;
GRANT SELECT ON agent.ui_spaces, agent.ui_channels, agent.ui_threads,
  agent.ui_messages, agent.ui_notes, agent.ui_space_proposals TO aiagent_ops;
