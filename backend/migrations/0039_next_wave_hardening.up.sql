-- 0039_next_wave_hardening: atomic request binding, shared web extraction artifact store,
-- change observation digest verification, and webhook body replay index.

ALTER TABLE agent.generated_artifact_jobs
  ADD COLUMN IF NOT EXISTS request_digest char(64)
  CHECK (request_digest IS NULL OR request_digest ~ '^[0-9a-f]{64}$');

CREATE TABLE agent.web_extraction_artifacts (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  provenance_kind text NOT NULL CHECK (provenance_kind IN ('SERVER_FETCH', 'SERVER_BROWSER', 'USER_PROVIDED')),
  source_kind text NOT NULL CHECK (source_kind IN ('http_fetch', 'browser_snapshot', 'stored_artifact', 'user_upload')),
  base_url text NOT NULL CHECK (length(base_url) BETWEEN 1 AND 2048),
  status_code integer NOT NULL CHECK (status_code BETWEEN 100 AND 599),
  content_type text NOT NULL CHECK (length(content_type) BETWEEN 1 AND 256),
  encoding text CHECK (encoding IS NULL OR length(encoding) BETWEEN 1 AND 64),
  truncated boolean NOT NULL DEFAULT false,
  fetched_at timestamptz NOT NULL,
  source_digest char(64) NOT NULL CHECK (source_digest ~ '^[0-9a-f]{64}$'),
  byte_length bigint NOT NULL CHECK (byte_length >= 0),
  content_bytes bytea NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id)
);

CREATE INDEX web_extraction_artifacts_owner_idx
  ON agent.web_extraction_artifacts (tenant_id, owner_user_id, workspace_id, created_at DESC);

ALTER TABLE agent.web_extraction_artifacts ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON agent.web_extraction_artifacts FROM PUBLIC;

CREATE POLICY web_extraction_artifacts_tenant ON agent.web_extraction_artifacts TO aiagent_api, aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY web_extraction_artifacts_ops_all ON agent.web_extraction_artifacts TO aiagent_ops
  USING (true) WITH CHECK (true);

GRANT SELECT, INSERT, UPDATE, DELETE ON agent.web_extraction_artifacts TO aiagent_api, aiagent_tool_gateway, aiagent_ops;

ALTER TABLE agent.watch_change_decisions
  ADD COLUMN IF NOT EXISTS snapshot_digest char(64)
  CHECK (snapshot_digest IS NULL OR snapshot_digest ~ '^[0-9a-f]{64}$');

CREATE INDEX IF NOT EXISTS event_ingress_body_dedupe_idx
  ON agent.event_ingress_receipts (tenant_id, subscription_id, body_sha256, received_at DESC);
