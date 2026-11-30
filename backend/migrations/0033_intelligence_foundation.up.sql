-- 0033_intelligence_foundation (PROVISIONAL): owner-scoped Intelligence Foundation tables
-- (Entity Resolution mappings, Source Reliability receipts, Assessments, Discovery Plans).
-- Does not redefine canonical CHAT_01 Artifact/Observation/Evidence tables.

CREATE TABLE agent.intel_source_records (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  source_id text NOT NULL CHECK (length(source_id) BETWEEN 1 AND 128),
  listing_id text NOT NULL CHECK (length(listing_id) BETWEEN 1 AND 256),
  extractor_revision text NOT NULL CHECK (length(extractor_revision) BETWEEN 1 AND 128),
  entity_kind text NOT NULL CHECK (entity_kind IN ('product','hotel_property','hotel_rate','organization','retailer_storefront','public_person','service','topic')),
  record_json jsonb NOT NULL,
  evidence_ref_json jsonb NOT NULL,
  fetched_at timestamptz NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, owner_user_id, source_id, listing_id, extractor_revision)
);

CREATE TABLE agent.intel_entity_mappings (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  canonical_entity_id text NOT NULL CHECK (length(canonical_entity_id) BETWEEN 1 AND 128),
  entity_kind text NOT NULL CHECK (entity_kind IN ('product','hotel_property','hotel_rate','organization','retailer_storefront','public_person','service','topic')),
  pair_key char(64) NOT NULL CHECK (pair_key ~ '^[0-9a-f]{64}$'),
  revision integer NOT NULL DEFAULT 1 CHECK (revision >= 1),
  status text NOT NULL CHECK (status IN ('ACTIVE','SPLIT','UNDONE','STALE')),
  decision text NOT NULL CHECK (decision IN ('MATCH','REVIEW','UNRESOLVED','REJECT')),
  mapping_json jsonb NOT NULL,
  supersedes_mapping_id uuid,
  created_by text NOT NULL CHECK (length(created_by) BETWEEN 1 AND 128),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, owner_user_id, pair_key, revision)
);

CREATE TABLE agent.intel_reliability_receipts (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  source_key_digest char(64) NOT NULL CHECK (source_key_digest ~ '^[0-9a-f]{64}$'),
  attempt_id text NOT NULL CHECK (length(attempt_id) BETWEEN 1 AND 256),
  outcome text NOT NULL CHECK (outcome IN ('SUCCESS','NO_DATA','HTTP_429','HTTP_403','TIMEOUT','PARSER_ERROR','REVOKED','UNKNOWN')),
  receipt_json jsonb NOT NULL,
  fetched_at timestamptz NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, owner_user_id, source_key_digest, attempt_id)
);

CREATE TABLE agent.intel_assessments (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  kind text NOT NULL CHECK (kind IN ('trend','decision_risk','analysis')),
  entity_id text NOT NULL CHECK (length(entity_id) BETWEEN 1 AND 128),
  mapping_revision integer NOT NULL CHECK (mapping_revision >= 1),
  input_digest char(64) NOT NULL CHECK (input_digest ~ '^[0-9a-f]{64}$'),
  status text NOT NULL CHECK (length(status) BETWEEN 1 AND 64),
  payload_json jsonb NOT NULL,
  stale_reason text,
  invalidated_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, owner_user_id, kind, input_digest)
);

CREATE TABLE agent.intel_radar_plans (
  tenant_id uuid NOT NULL,
  id text NOT NULL CHECK (length(id) BETWEEN 1 AND 128),
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  goal_revision integer NOT NULL CHECK (goal_revision >= 1),
  plan_revision integer NOT NULL DEFAULT 1 CHECK (plan_revision >= 1),
  status text NOT NULL CHECK (status IN ('QUEUED','PLANNED','RUNNING','VERIFYING','PARTIAL','COMPLETED','COMPLETED_EMPTY','EXHAUSTED','CANCELLED','FAILED')),
  plan_json jsonb NOT NULL,
  outcome_json jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id)
);

CREATE INDEX intel_source_records_owner_idx ON agent.intel_source_records (tenant_id, owner_user_id, workspace_id, created_at DESC);
CREATE INDEX intel_entity_mappings_owner_idx ON agent.intel_entity_mappings (tenant_id, owner_user_id, workspace_id, status, created_at DESC);
CREATE INDEX intel_assessments_entity_idx ON agent.intel_assessments (tenant_id, owner_user_id, workspace_id, entity_id);

ALTER TABLE agent.intel_source_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.intel_entity_mappings ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.intel_reliability_receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.intel_assessments ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.intel_radar_plans ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON
  agent.intel_source_records,
  agent.intel_entity_mappings,
  agent.intel_reliability_receipts,
  agent.intel_assessments,
  agent.intel_radar_plans
FROM PUBLIC;

CREATE POLICY intel_source_records_tenant ON agent.intel_source_records
  TO aiagent_api, aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY intel_entity_mappings_tenant ON agent.intel_entity_mappings
  TO aiagent_api, aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY intel_reliability_receipts_tenant ON agent.intel_reliability_receipts
  TO aiagent_api, aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY intel_assessments_tenant ON agent.intel_assessments
  TO aiagent_api, aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY intel_radar_plans_tenant ON agent.intel_radar_plans
  TO aiagent_api, aiagent_tool_gateway
  USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY intel_source_records_ops ON agent.intel_source_records TO aiagent_ops USING (true) WITH CHECK (true);
CREATE POLICY intel_entity_mappings_ops ON agent.intel_entity_mappings TO aiagent_ops USING (true) WITH CHECK (true);
CREATE POLICY intel_reliability_receipts_ops ON agent.intel_reliability_receipts TO aiagent_ops USING (true) WITH CHECK (true);
CREATE POLICY intel_assessments_ops ON agent.intel_assessments TO aiagent_ops USING (true) WITH CHECK (true);
CREATE POLICY intel_radar_plans_ops ON agent.intel_radar_plans TO aiagent_ops USING (true) WITH CHECK (true);

GRANT SELECT, INSERT, UPDATE ON
  agent.intel_source_records,
  agent.intel_entity_mappings,
  agent.intel_reliability_receipts,
  agent.intel_assessments,
  agent.intel_radar_plans
TO aiagent_api, aiagent_tool_gateway;

GRANT SELECT, INSERT, UPDATE, DELETE ON
  agent.intel_source_records,
  agent.intel_entity_mappings,
  agent.intel_reliability_receipts,
  agent.intel_assessments,
  agent.intel_radar_plans
TO aiagent_ops;
