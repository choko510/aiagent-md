-- 0033_artifact_generation: PROVISIONAL AI-02 generated artifact metadata, versions, and bounded jobs.
-- Raw artifact bytes live in an encrypted owner-scoped blob root; only server-generated opaque storage keys are stored.
CREATE TABLE agent.generated_artifacts (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  task_id uuid,
  run_id uuid,
  version_group_id uuid NOT NULL,
  version_number integer NOT NULL CHECK (version_number >= 1),
  parent_artifact_id uuid,
  format text NOT NULL CHECK (format IN ('docx','xlsx','pptx','pdf','png','svg','html')),
  mime_type text NOT NULL CHECK (length(mime_type) BETWEEN 1 AND 128),
  file_name text NOT NULL CHECK (length(file_name) BETWEEN 1 AND 255),
  byte_length bigint NOT NULL CHECK (byte_length >= 1),
  content_sha256 char(64) NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
  storage_key text NOT NULL CHECK (storage_key ~ '^[0-9a-f-]{36}/[0-9a-f-]{36}\.bin$'),
  renderer text NOT NULL CHECK (length(renderer) BETWEEN 1 AND 64),
  renderer_version text NOT NULL CHECK (length(renderer_version) BETWEEN 1 AND 64),
  font_status text NOT NULL CHECK (length(font_status) BETWEEN 1 AND 128),
  status text NOT NULL DEFAULT 'verified' CHECK (status IN ('verified','revoked')),
  manifest_json jsonb NOT NULL,
  inspection_json jsonb NOT NULL,
  plan_json jsonb NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL,
  revoked_at timestamptz,
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, storage_key),
  UNIQUE (tenant_id, version_group_id, version_number),
  FOREIGN KEY (tenant_id, parent_artifact_id) REFERENCES agent.generated_artifacts(tenant_id, id),
  CHECK (expires_at > created_at),
  CHECK ((status = 'revoked') = (revoked_at IS NOT NULL))
);

CREATE TABLE agent.generated_artifact_jobs (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  task_id uuid,
  run_id uuid,
  idempotency_key text CHECK (idempotency_key IS NULL OR length(idempotency_key) BETWEEN 1 AND 256),
  format text NOT NULL CHECK (format IN ('docx','xlsx','pptx','pdf','png','svg','html')),
  parent_artifact_id uuid,
  status text NOT NULL DEFAULT 'running' CHECK (status IN ('running','done','failed','cancelled','timed_out')),
  artifact_id uuid,
  error_code text,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, owner_user_id, idempotency_key),
  FOREIGN KEY (tenant_id, artifact_id) REFERENCES agent.generated_artifacts(tenant_id, id),
  CHECK ((status = 'done') = (artifact_id IS NOT NULL))
);

CREATE INDEX generated_artifacts_owner ON agent.generated_artifacts (tenant_id, owner_user_id, workspace_id, created_at DESC);
CREATE INDEX generated_artifacts_group ON agent.generated_artifacts (tenant_id, version_group_id, version_number ASC);
CREATE INDEX generated_artifact_jobs_owner ON agent.generated_artifact_jobs (tenant_id, owner_user_id, created_at DESC);

ALTER TABLE agent.generated_artifacts ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.generated_artifact_jobs ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON agent.generated_artifacts, agent.generated_artifact_jobs FROM PUBLIC;

CREATE POLICY artgen_artifact_tenant ON agent.generated_artifacts TO aiagent_api, aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
CREATE POLICY artgen_job_tenant ON agent.generated_artifact_jobs TO aiagent_api, aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

GRANT SELECT, INSERT, UPDATE ON agent.generated_artifacts, agent.generated_artifact_jobs TO aiagent_api, aiagent_tool_gateway;
GRANT SELECT, INSERT, UPDATE, DELETE ON agent.generated_artifacts, agent.generated_artifact_jobs TO aiagent_ops;
CREATE POLICY artgen_artifact_ops_all ON agent.generated_artifacts TO aiagent_ops USING (true) WITH CHECK (true);
CREATE POLICY artgen_job_ops_all ON agent.generated_artifact_jobs TO aiagent_ops USING (true) WITH CHECK (true);

GRANT SELECT ON agent.generated_artifacts, agent.generated_artifact_jobs TO aiagent_model_gateway;
CREATE POLICY artgen_artifact_model_read ON agent.generated_artifacts FOR SELECT TO aiagent_model_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
CREATE POLICY artgen_job_model_read ON agent.generated_artifact_jobs FOR SELECT TO aiagent_model_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);
