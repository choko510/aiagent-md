-- 0071_camp_k2_privacy_lifecycle: CAMP-K Phase K2 Privacy Lifecycle Tables (SPEC-GAP-0105, R16-01..R16-05).
-- Adds tenant-isolated, FORCE-RLS-enforced tables for Legal Holds (with expiry & scope propagation),
-- opt-in Retention Policies, durable DSAR Export / Multi-store Erasure / Retention GC jobs,
-- per-store erasure step plans, durable restore-reappearance prevention tombstones,
-- and durable retention scheduler cursors.

CREATE TABLE IF NOT EXISTS agent.privacy_legal_holds (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES agent.tenants(id) ON DELETE CASCADE,
    subject_type text NOT NULL CHECK (subject_type IN ('user', 'workspace', 'tenant')),
    subject_id uuid NOT NULL,
    reason text NOT NULL,
    placed_by uuid NOT NULL,
    placed_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz,
    scope_propagation text NOT NULL DEFAULT 'cascade' CHECK (scope_propagation IN ('cascade', 'strict')),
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
    enabled boolean NOT NULL DEFAULT false,
    updated_by uuid NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, data_category)
);

CREATE TABLE IF NOT EXISTS agent.privacy_jobs (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES agent.tenants(id) ON DELETE CASCADE,
    workspace_id uuid,
    kind text NOT NULL CHECK (kind IN ('dsar_export', 'erasure', 'retention_gc')),
    subject_type text NOT NULL CHECK (subject_type IN ('user', 'workspace', 'tenant')),
    subject_id uuid NOT NULL,
    status text NOT NULL CHECK (status IN (
        'previewed', 'queued', 'running', 'partial', 'retryable',
        'completed', 'blocked_legal_hold', 'cancelled', 'failed'
    )),
    confirm_token_sha256 text,
    confirm_token_expires_at timestamptz,
    preview_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    receipt_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    progress_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    artifact_path text,
    artifact_sha256 text,
    artifact_bytes bigint,
    artifact_expires_at timestamptz,
    lease_owner text,
    lease_expires_at timestamptz,
    cancel_requested_at timestamptz,
    error_code text,
    created_by uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    completed_at timestamptz
);

CREATE INDEX IF NOT EXISTS idx_privacy_jobs_tenant_created
    ON agent.privacy_jobs (tenant_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_privacy_jobs_pending
    ON agent.privacy_jobs (status, lease_expires_at)
    WHERE status IN ('queued', 'running', 'partial', 'retryable');

CREATE TABLE IF NOT EXISTS agent.privacy_erasure_steps (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES agent.tenants(id) ON DELETE CASCADE,
    job_id uuid NOT NULL REFERENCES agent.privacy_jobs(id) ON DELETE CASCADE,
    store_id text NOT NULL,
    store_kind text NOT NULL CHECK (store_kind IN ('postgres', 'blob_store', 'tombstone_log', 'audit_log')),
    status text NOT NULL CHECK (status IN ('pending', 'running', 'completed', 'failed', 'retryable')),
    attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    max_attempts integer NOT NULL DEFAULT 5 CHECK (max_attempts >= 1),
    lease_owner text,
    lease_expires_at timestamptz,
    deleted_count integer NOT NULL DEFAULT 0 CHECK (deleted_count >= 0),
    verified_count integer NOT NULL DEFAULT 0 CHECK (verified_count >= 0),
    last_error text,
    metadata_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (job_id, store_id)
);

CREATE INDEX IF NOT EXISTS idx_privacy_erasure_steps_job
    ON agent.privacy_erasure_steps (tenant_id, job_id, status);

CREATE TABLE IF NOT EXISTS agent.privacy_erasure_tombstones (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES agent.tenants(id) ON DELETE CASCADE,
    subject_type text NOT NULL CHECK (subject_type IN ('user', 'workspace', 'tenant')),
    subject_id uuid NOT NULL,
    store_id text NOT NULL,
    erased_at timestamptz NOT NULL DEFAULT now(),
    job_id uuid NOT NULL REFERENCES agent.privacy_jobs(id) ON DELETE CASCADE,
    receipt_sha256 text NOT NULL,
    UNIQUE (tenant_id, subject_type, subject_id, store_id, job_id)
);

CREATE INDEX IF NOT EXISTS idx_privacy_erasure_tombstones_subject
    ON agent.privacy_erasure_tombstones (tenant_id, subject_type, subject_id, store_id);

CREATE TABLE IF NOT EXISTS agent.privacy_retention_cursors (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES agent.tenants(id) ON DELETE CASCADE,
    data_category text NOT NULL CHECK (data_category IN (
        'messages', 'runs', 'domain_events', 'artifacts', 'memories', 'audit_logs', 'privacy_jobs'
    )),
    cursor_ts timestamptz,
    cursor_id uuid,
    lease_owner text,
    lease_expires_at timestamptz,
    retry_count integer NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    last_run_at timestamptz,
    last_error text,
    status text NOT NULL DEFAULT 'idle' CHECK (status IN (
        'idle', 'running', 'completed', 'blocked_legal_hold', 'retryable', 'failed'
    )),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, data_category)
);

CREATE INDEX IF NOT EXISTS idx_privacy_retention_cursors_tenant
    ON agent.privacy_retention_cursors (tenant_id, status, updated_at);

-- Strict tenant isolation with FORCE ROW LEVEL SECURITY on all privacy tables.
ALTER TABLE agent.privacy_legal_holds ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.privacy_legal_holds FORCE ROW LEVEL SECURITY;
ALTER TABLE agent.privacy_retention_policies ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.privacy_retention_policies FORCE ROW LEVEL SECURITY;
ALTER TABLE agent.privacy_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.privacy_jobs FORCE ROW LEVEL SECURITY;
ALTER TABLE agent.privacy_erasure_steps ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.privacy_erasure_steps FORCE ROW LEVEL SECURITY;
ALTER TABLE agent.privacy_erasure_tombstones ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.privacy_erasure_tombstones FORCE ROW LEVEL SECURITY;
ALTER TABLE agent.privacy_retention_cursors ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.privacy_retention_cursors FORCE ROW LEVEL SECURITY;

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

CREATE POLICY privacy_erasure_steps_tenant_iso ON agent.privacy_erasure_steps
    TO aiagent_api, aiagent_runtime, aiagent_ops
    USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY privacy_erasure_tombstones_tenant_iso ON agent.privacy_erasure_tombstones
    TO aiagent_api, aiagent_runtime, aiagent_ops
    USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY privacy_retention_cursors_tenant_iso ON agent.privacy_retention_cursors
    TO aiagent_api, aiagent_runtime, aiagent_ops
    USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

GRANT SELECT, INSERT, UPDATE ON agent.privacy_legal_holds TO aiagent_api, aiagent_ops;
GRANT SELECT ON agent.privacy_legal_holds TO aiagent_runtime;

GRANT SELECT, INSERT, UPDATE ON agent.privacy_retention_policies TO aiagent_api, aiagent_ops;
GRANT SELECT ON agent.privacy_retention_policies TO aiagent_runtime;

GRANT SELECT, INSERT, UPDATE ON agent.privacy_jobs TO aiagent_api, aiagent_runtime, aiagent_ops;
GRANT SELECT, INSERT, UPDATE ON agent.privacy_erasure_steps TO aiagent_api, aiagent_runtime, aiagent_ops;
GRANT SELECT, INSERT ON agent.privacy_erasure_tombstones TO aiagent_api, aiagent_runtime, aiagent_ops;
GRANT SELECT, INSERT, UPDATE ON agent.privacy_retention_cursors TO aiagent_api, aiagent_runtime, aiagent_ops;

-- Narrow tenant-scoped policies & grants so aiagent_runtime worker can execute
-- queued DSAR exports, erasure resume, and opt-in retention GC strictly inside tenant context.
CREATE POLICY privacy_runtime_ui_messages_delete ON agent.ui_messages
    FOR DELETE TO aiagent_runtime
    USING (
        tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid
        AND owner_user_id = nullif(current_setting('aiagent.owner_user_id', true), '')::uuid
    );

CREATE POLICY privacy_runtime_ui_notes_scope ON agent.ui_notes
    FOR ALL TO aiagent_runtime
    USING (
        tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid
        AND owner_user_id = nullif(current_setting('aiagent.owner_user_id', true), '')::uuid
    )
    WITH CHECK (
        tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid
        AND owner_user_id = nullif(current_setting('aiagent.owner_user_id', true), '')::uuid
    );

CREATE POLICY privacy_runtime_web_extraction_scope ON agent.web_extraction_artifacts
    FOR ALL TO aiagent_runtime
    USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY privacy_runtime_generated_artifacts_scope ON agent.generated_artifacts
    FOR ALL TO aiagent_runtime
    USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY privacy_runtime_mmi_artifacts_scope ON agent.mmi_artifacts
    FOR ALL TO aiagent_runtime
    USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY privacy_runtime_memory_records_scope ON agent.memory_records
    FOR ALL TO aiagent_runtime
    USING (
        tenant_id::text = current_setting('aiagent.memory_tenant', true)
        AND owner_user_id::text = current_setting('aiagent.memory_owner', true)
        AND task_id::text = current_setting('aiagent.memory_task', true)
    )
    WITH CHECK (
        tenant_id::text = current_setting('aiagent.memory_tenant', true)
        AND owner_user_id::text = current_setting('aiagent.memory_owner', true)
        AND task_id::text = current_setting('aiagent.memory_task', true)
    );

GRANT DELETE ON agent.ui_messages TO aiagent_runtime;
GRANT SELECT, DELETE ON agent.ui_notes TO aiagent_runtime;
GRANT SELECT, DELETE ON agent.web_extraction_artifacts TO aiagent_runtime;
GRANT SELECT, UPDATE ON agent.generated_artifacts TO aiagent_runtime;
GRANT SELECT, UPDATE ON agent.mmi_artifacts TO aiagent_runtime;
GRANT SELECT, UPDATE ON agent.memory_records TO aiagent_runtime;
GRANT SELECT, INSERT ON agent.audit_records TO aiagent_runtime;

-- Narrow SECURITY DEFINER work-discovery function for the runtime worker scheduler.
-- Returns only opaque IDs (work_kind, tenant_id, job_id, data_category) without exposing
-- any personal data, allowing the worker to open per-tenant RLS-isolated transactions.
CREATE OR REPLACE FUNCTION agent.privacy_list_pending_work(p_limit integer DEFAULT 50)
RETURNS TABLE (
    work_kind text,
    tenant_id uuid,
    job_id uuid,
    data_category text
)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = agent, pg_temp
AS $$
    (
        SELECT
            CASE
                WHEN j.kind = 'dsar_export' THEN 'dsar_export'
                WHEN j.kind = 'erasure' THEN 'erasure_resume'
                ELSE 'retention_gc'
            END AS work_kind,
            j.tenant_id,
            j.id AS job_id,
            NULL::text AS data_category
        FROM agent.privacy_jobs j
        WHERE (
            j.kind = 'dsar_export'
            AND (
                j.status = 'queued'
                OR (j.status = 'running' AND j.lease_expires_at IS NOT NULL AND j.lease_expires_at <= now())
            )
        )
        OR (
            j.kind = 'erasure'
            AND (
                j.status IN ('partial', 'retryable')
                OR (j.status = 'running' AND j.lease_expires_at IS NOT NULL AND j.lease_expires_at <= now())
            )
        )
        ORDER BY j.created_at ASC
        LIMIT GREATEST(1, LEAST(p_limit, 200))
    )
    UNION ALL
    (
        SELECT DISTINCT ON (p.tenant_id)
            'retention_gc'::text AS work_kind,
            p.tenant_id,
            NULL::uuid AS job_id,
            p.data_category
        FROM agent.privacy_retention_policies p
        LEFT JOIN agent.privacy_retention_cursors c
            ON c.tenant_id = p.tenant_id AND c.data_category = p.data_category
        WHERE p.enabled = true
          AND (
              c.id IS NULL
              OR (
                  c.status <> 'running'
                  AND (c.lease_expires_at IS NULL OR c.lease_expires_at <= now())
              )
              OR (c.status = 'running' AND c.lease_expires_at IS NOT NULL AND c.lease_expires_at <= now())
          )
        ORDER BY p.tenant_id, p.data_category ASC
        LIMIT GREATEST(1, LEAST(p_limit, 200))
    )
    LIMIT GREATEST(1, LEAST(p_limit, 200));
$$;

REVOKE ALL ON FUNCTION agent.privacy_list_pending_work(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.privacy_list_pending_work(integer) TO aiagent_runtime, aiagent_ops;

-- System-wide post-restore erasure tombstone reconciliation state (mirrors agent.memory_restore_state).
CREATE TABLE IF NOT EXISTS agent.privacy_restore_state (
    restore_incarnation bigint PRIMARY KEY CHECK (restore_incarnation >= 1),
    status text NOT NULL CHECK (status IN ('pending', 'reconciled', 'conflict_legal_hold', 'failed')),
    external_generation bigint NOT NULL DEFAULT 0 CHECK (external_generation >= 0),
    tombstone_chain_head char(64) NOT NULL CHECK (tombstone_chain_head ~ '^[0-9a-f]{64}$'),
    tombstones_processed integer NOT NULL DEFAULT 0 CHECK (tombstones_processed >= 0),
    conflict_count integer NOT NULL DEFAULT 0 CHECK (conflict_count >= 0),
    conflicts_json jsonb NOT NULL DEFAULT '[]'::jsonb,
    reconciled_at timestamptz,
    reconciled_by text NOT NULL DEFAULT 'ops-restore' CHECK (length(reconciled_by) BETWEEN 1 AND 200),
    updated_at timestamptz NOT NULL DEFAULT now()
);

REVOKE ALL ON agent.privacy_restore_state FROM PUBLIC;
GRANT SELECT ON agent.privacy_restore_state TO aiagent_api, aiagent_runtime, aiagent_ops;
GRANT INSERT, UPDATE ON agent.privacy_restore_state TO aiagent_ops;
