-- 0071_camp_k2_privacy_lifecycle: CAMP-K Phase K2 Privacy Lifecycle Tables (SPEC-GAP-0105).
-- Adds tenant-isolated, RLS-enforced tables for Legal Holds, Retention Policies,
-- and durable DSAR Export / Multi-store Erasure / Global Retention GC jobs.

CREATE TABLE IF NOT EXISTS agent.privacy_legal_holds (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES agent.tenants(id) ON DELETE CASCADE,
    subject_type text NOT NULL CHECK (subject_type IN ('user', 'workspace', 'tenant')),
    subject_id uuid NOT NULL,
    reason text NOT NULL,
    placed_by uuid NOT NULL,
    placed_at timestamptz NOT NULL DEFAULT now(),
    released_at timestamptz,
    released_by uuid,
    metadata_json jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_privacy_legal_holds_active
    ON agent.privacy_legal_holds (tenant_id, subject_type, subject_id)
    WHERE released_at IS NULL;

CREATE TABLE IF NOT EXISTS agent.privacy_retention_policies (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES agent.tenants(id) ON DELETE CASCADE,
    data_category text NOT NULL CHECK (data_category IN (
        'messages', 'runs', 'domain_events', 'artifacts', 'memories', 'audit_logs', 'privacy_jobs'
    )),
    retention_days integer NOT NULL CHECK (retention_days >= 1 AND retention_days <= 3650),
    enabled boolean NOT NULL DEFAULT true,
    updated_by uuid NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, data_category)
);

CREATE TABLE IF NOT EXISTS agent.privacy_jobs (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES agent.tenants(id) ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('dsar_export', 'erasure', 'retention_gc')),
    subject_type text NOT NULL CHECK (subject_type IN ('user', 'workspace', 'tenant')),
    subject_id uuid NOT NULL,
    status text NOT NULL CHECK (status IN (
        'previewed', 'queued', 'running', 'completed', 'blocked_legal_hold', 'failed'
    )),
    confirm_token_sha256 text,
    preview_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    receipt_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    error_code text,
    created_by uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    completed_at timestamptz
);

CREATE INDEX IF NOT EXISTS idx_privacy_jobs_tenant_created
    ON agent.privacy_jobs (tenant_id, created_at DESC);

ALTER TABLE agent.privacy_legal_holds ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.privacy_legal_holds FORCE ROW LEVEL SECURITY;
ALTER TABLE agent.privacy_retention_policies ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.privacy_retention_policies FORCE ROW LEVEL SECURITY;
ALTER TABLE agent.privacy_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.privacy_jobs FORCE ROW LEVEL SECURITY;

CREATE POLICY privacy_legal_holds_tenant_iso ON agent.privacy_legal_holds
    TO aiagent_api, aiagent_runtime, aiagent_ops
    USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY privacy_retention_policies_tenant_iso ON agent.privacy_retention_policies
    TO aiagent_api, aiagent_runtime, aiagent_ops
    USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY privacy_jobs_tenant_iso ON agent.privacy_jobs
    TO aiagent_api, aiagent_runtime, aiagent_ops
    USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

GRANT SELECT, INSERT, UPDATE ON agent.privacy_legal_holds TO aiagent_api, aiagent_ops;
GRANT SELECT ON agent.privacy_legal_holds TO aiagent_runtime;

GRANT SELECT, INSERT, UPDATE ON agent.privacy_retention_policies TO aiagent_api, aiagent_ops;
GRANT SELECT ON agent.privacy_retention_policies TO aiagent_runtime;

GRANT SELECT, INSERT, UPDATE ON agent.privacy_jobs TO aiagent_api, aiagent_runtime, aiagent_ops;
