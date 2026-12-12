-- 0072_camp_a_agent_runtime_closure: CAMP-A Agent Runtime Product Integration & Execution Loop Closure.
-- Adds tenant-isolated, FORCE-RLS-enforced tables for:
--   1. agent.task_goal_specs          (R1: append-only typed GoalSpec & Hard Constraint authority)
--   2. agent.run_execution_plans      (R2/R8: durable DAG execution plans, replanning & loop-guard state)
--   3. agent.run_verifications        (R3: append-only independent ResultVerifier ledger)
--   4. agent.subagent_delegations     (R5: parent/child Task+Run delegation & atomic budget reservation)
--   5. agent.sandbox_pipeline_runs    (R6: durable SandboxToolPipeline checkpoints & effect receipts)
--   6. agent.control_command_receipts (R9: Idempotency-Key + If-Match control receipts)

-- ------------------------------------------------------------------ 1. R1 Typed Goal & Hard Constraints
CREATE TABLE IF NOT EXISTS agent.task_goal_specs (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES agent.tenants(id) ON DELETE CASCADE,
    task_id uuid NOT NULL,
    goal_revision bigint NOT NULL CHECK (goal_revision >= 1),
    owner_user_id uuid NOT NULL,
    goal_id text NOT NULL CHECK (length(goal_id) BETWEEN 1 AND 200),
    objective text NOT NULL CHECK (length(objective) BETWEEN 1 AND 20000),
    acceptance_criteria_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(acceptance_criteria_json) = 'array'),
    hard_constraints_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(hard_constraints_json) = 'array'),
    soft_preferences_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(soft_preferences_json) = 'array'),
    allowed_tools_json jsonb DEFAULT NULL CHECK (allowed_tools_json IS NULL OR jsonb_typeof(allowed_tools_json) = 'array'),
    forbidden_actions_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(forbidden_actions_json) = 'array'),
    budget_micro_usd bigint CHECK (budget_micro_usd IS NULL OR budget_micro_usd >= 0),
    deadline_at timestamptz,
    required_approvals_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(required_approvals_json) = 'array'),
    evidence_requirements_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(evidence_requirements_json) = 'array'),
    source text NOT NULL DEFAULT 'user' CHECK (source IN ('user', 'steer', 'delegation')),
    parent_authority_json jsonb CHECK (parent_authority_json IS NULL OR jsonb_typeof(parent_authority_json) = 'object'),
    immutable_sha256 char(64) NOT NULL CHECK (immutable_sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, task_id, goal_revision),
    FOREIGN KEY (tenant_id, task_id, goal_revision)
        REFERENCES agent.task_goal_revisions(tenant_id, task_id, revision) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_task_goal_specs_task_rev
    ON agent.task_goal_specs (tenant_id, task_id, goal_revision DESC);

CREATE OR REPLACE FUNCTION agent.forbid_mutation_unless_privacy_erasure()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'DELETE' AND current_setting('aiagent.privacy_erasure', true) = '1' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'append-only table % cannot be modified', TG_TABLE_NAME
        USING ERRCODE = '55000';
END;
$$;

CREATE TRIGGER task_goal_specs_append_only
    BEFORE UPDATE OR DELETE ON agent.task_goal_specs
    FOR EACH ROW EXECUTE FUNCTION agent.forbid_mutation_unless_privacy_erasure();

-- ------------------------------------------------------------------ 2. R2/R8 Execution Plans & Loop Guard
CREATE TABLE IF NOT EXISTS agent.run_execution_plans (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES agent.tenants(id) ON DELETE CASCADE,
    task_id uuid NOT NULL,
    run_id uuid NOT NULL,
    goal_revision bigint NOT NULL CHECK (goal_revision >= 1),
    plan_revision integer NOT NULL DEFAULT 1 CHECK (plan_revision >= 1),
    replan_count integer NOT NULL DEFAULT 0 CHECK (replan_count >= 0),
    replan_reason text NOT NULL DEFAULT 'initial',
    steps_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(steps_json) = 'array'),
    control_status text NOT NULL DEFAULT 'running'
        CHECK (control_status IN ('running', 'paused', 'cancelled', 'completed', 'partial', 'failed')),
    steer_notes_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(steer_notes_json) = 'array'),
    loop_guard_state_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(loop_guard_state_json) = 'object'),
    planner_llm_calls integer NOT NULL DEFAULT 0 CHECK (planner_llm_calls >= 0),
    planner_latency_ms integer NOT NULL DEFAULT 0 CHECK (planner_latency_ms >= 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, run_id, plan_revision),
    FOREIGN KEY (tenant_id, task_id) REFERENCES agent.tasks(tenant_id, id) ON DELETE CASCADE,
    FOREIGN KEY (tenant_id, run_id) REFERENCES agent.runs(tenant_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_run_execution_plans_run
    ON agent.run_execution_plans (tenant_id, run_id, plan_revision DESC);

-- ------------------------------------------------------------------ 3. R3 Independent Verification Ledger
CREATE TABLE IF NOT EXISTS agent.run_verifications (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES agent.tenants(id) ON DELETE CASCADE,
    task_id uuid NOT NULL,
    run_id uuid NOT NULL,
    goal_revision bigint NOT NULL CHECK (goal_revision >= 1),
    verification_seq integer NOT NULL CHECK (verification_seq >= 1),
    verdict text NOT NULL CHECK (verdict IN (
        'VERIFIED', 'PARTIALLY_VERIFIED', 'FAILED', 'INCONCLUSIVE',
        'USER_INPUT_REQUIRED', 'EXTERNAL_GATE_PENDING'
    )),
    verifier_kind text NOT NULL DEFAULT 'deterministic'
        CHECK (verifier_kind IN ('deterministic', 'evidence', 'independent', 'composite')),
    report_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(report_json) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, run_id, verification_seq),
    FOREIGN KEY (tenant_id, task_id) REFERENCES agent.tasks(tenant_id, id) ON DELETE CASCADE,
    FOREIGN KEY (tenant_id, run_id) REFERENCES agent.runs(tenant_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_run_verifications_run
    ON agent.run_verifications (tenant_id, run_id, verification_seq DESC);

CREATE TRIGGER run_verifications_append_only
    BEFORE UPDATE OR DELETE ON agent.run_verifications
    FOR EACH ROW EXECUTE FUNCTION agent.forbid_mutation_unless_privacy_erasure();

-- ------------------------------------------------------------------ 4. R5 Subagent Delegations
CREATE TABLE IF NOT EXISTS agent.subagent_delegations (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES agent.tenants(id) ON DELETE CASCADE,
    parent_task_id uuid NOT NULL,
    parent_run_id uuid NOT NULL,
    child_task_id uuid,
    child_run_id uuid,
    subagent_id text NOT NULL CHECK (length(subagent_id) BETWEEN 1 AND 200),
    role text NOT NULL CHECK (length(role) BETWEEN 1 AND 128),
    execution_mode text NOT NULL DEFAULT 'child_run' CHECK (execution_mode IN ('in_process', 'child_run')),
    depth integer NOT NULL CHECK (depth >= 1 AND depth <= 8),
    allowed_tools_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(allowed_tools_json) = 'array'),
    reserved_micro_usd bigint NOT NULL DEFAULT 0 CHECK (reserved_micro_usd >= 0),
    spent_micro_usd bigint NOT NULL DEFAULT 0 CHECK (spent_micro_usd >= 0),
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'paused', 'completed', 'failed', 'cancelled', 'budget_exceeded')),
    verification_verdict text CHECK (verification_verdict IS NULL OR verification_verdict IN (
        'VERIFIED', 'PARTIALLY_VERIFIED', 'FAILED', 'INCONCLUSIVE',
        'USER_INPUT_REQUIRED', 'EXTERNAL_GATE_PENDING'
    )),
    result_summary text,
    evidence_ids_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(evidence_ids_json) = 'array'),
    error_message text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    settled_at timestamptz,
    UNIQUE (tenant_id, parent_run_id, subagent_id),
    FOREIGN KEY (tenant_id, parent_task_id) REFERENCES agent.tasks(tenant_id, id) ON DELETE CASCADE,
    FOREIGN KEY (tenant_id, parent_run_id) REFERENCES agent.runs(tenant_id, id) ON DELETE CASCADE,
    FOREIGN KEY (tenant_id, child_task_id) REFERENCES agent.tasks(tenant_id, id) ON DELETE SET NULL,
    FOREIGN KEY (tenant_id, child_run_id) REFERENCES agent.runs(tenant_id, id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_subagent_delegations_parent
    ON agent.subagent_delegations (tenant_id, parent_run_id, status);

CREATE INDEX IF NOT EXISTS idx_subagent_delegations_child
    ON agent.subagent_delegations (tenant_id, child_task_id)
    WHERE child_task_id IS NOT NULL;

-- ------------------------------------------------------------------ 5. R6 Sandbox Tool Pipeline Runs
CREATE TABLE IF NOT EXISTS agent.sandbox_pipeline_runs (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES agent.tenants(id) ON DELETE CASCADE,
    task_id uuid NOT NULL,
    run_id uuid NOT NULL,
    pipeline_id text NOT NULL CHECK (length(pipeline_id) BETWEEN 1 AND 200),
    steps_json jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(steps_json) = 'array'),
    completed_outputs_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(completed_outputs_json) = 'object'),
    artifact_refs_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(artifact_refs_json) = 'object'),
    attempts_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(attempts_json) = 'object'),
    effect_receipts_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(effect_receipts_json) = 'object'),
    status text NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'succeeded', 'failed', 'cancelled', 'awaiting_approval')),
    failed_step_id text,
    error_message text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, run_id, pipeline_id),
    FOREIGN KEY (tenant_id, task_id) REFERENCES agent.tasks(tenant_id, id) ON DELETE CASCADE,
    FOREIGN KEY (tenant_id, run_id) REFERENCES agent.runs(tenant_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_sandbox_pipeline_runs_run
    ON agent.sandbox_pipeline_runs (tenant_id, run_id, updated_at DESC);

-- ------------------------------------------------------------------ 6. R9 Control Command Receipts
CREATE TABLE IF NOT EXISTS agent.control_command_receipts (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES agent.tenants(id) ON DELETE CASCADE,
    actor_user_id uuid NOT NULL,
    command_kind text NOT NULL CHECK (command_kind IN ('steer', 'cancel', 'pause', 'resume', 'approve', 'reject')),
    target_id uuid NOT NULL,
    idempotency_key text NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 200),
    request_sha256 char(64) NOT NULL CHECK (request_sha256 ~ '^[0-9a-f]{64}$'),
    expected_revision bigint,
    resulting_revision bigint,
    http_status integer NOT NULL DEFAULT 200,
    response_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(response_json) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, actor_user_id, command_kind, target_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_control_command_receipts_target
    ON agent.control_command_receipts (tenant_id, target_id, created_at DESC);

-- ------------------------------------------------------------------ RLS & Least-Privilege Grants
ALTER TABLE agent.task_goal_specs ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.task_goal_specs FORCE ROW LEVEL SECURITY;

ALTER TABLE agent.run_execution_plans ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.run_execution_plans FORCE ROW LEVEL SECURITY;

ALTER TABLE agent.run_verifications ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.run_verifications FORCE ROW LEVEL SECURITY;

ALTER TABLE agent.subagent_delegations ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.subagent_delegations FORCE ROW LEVEL SECURITY;

ALTER TABLE agent.sandbox_pipeline_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.sandbox_pipeline_runs FORCE ROW LEVEL SECURITY;

ALTER TABLE agent.control_command_receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent.control_command_receipts FORCE ROW LEVEL SECURITY;

CREATE POLICY task_goal_specs_tenant_iso ON agent.task_goal_specs
    TO aiagent_api, aiagent_runtime, aiagent_model_gateway, aiagent_tool_gateway, aiagent_relay, aiagent_ops
    USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY run_execution_plans_tenant_iso ON agent.run_execution_plans
    TO aiagent_api, aiagent_runtime, aiagent_model_gateway, aiagent_ops
    USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY run_verifications_tenant_iso ON agent.run_verifications
    TO aiagent_api, aiagent_runtime, aiagent_ops
    USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY subagent_delegations_tenant_iso ON agent.subagent_delegations
    TO aiagent_api, aiagent_runtime, aiagent_model_gateway, aiagent_tool_gateway, aiagent_ops
    USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY sandbox_pipeline_runs_tenant_iso ON agent.sandbox_pipeline_runs
    TO aiagent_api, aiagent_runtime, aiagent_tool_gateway, aiagent_ops
    USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

CREATE POLICY control_command_receipts_tenant_iso ON agent.control_command_receipts
    TO aiagent_api, aiagent_runtime, aiagent_ops
    USING (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('aiagent.tenant_id', true), '')::uuid);

GRANT SELECT, INSERT ON agent.task_goal_specs TO aiagent_api, aiagent_runtime, aiagent_relay, aiagent_ops;
GRANT DELETE ON agent.task_goal_specs, agent.run_execution_plans, agent.run_verifications, agent.subagent_delegations, agent.sandbox_pipeline_runs, agent.control_command_receipts TO aiagent_api, aiagent_ops;
GRANT SELECT ON agent.task_goal_specs TO aiagent_model_gateway, aiagent_tool_gateway;

GRANT SELECT, INSERT, UPDATE ON agent.run_execution_plans TO aiagent_runtime, aiagent_ops;
GRANT SELECT ON agent.run_execution_plans TO aiagent_api, aiagent_model_gateway;

GRANT SELECT, INSERT ON agent.run_verifications TO aiagent_runtime, aiagent_ops;
GRANT SELECT ON agent.run_verifications TO aiagent_api;

GRANT SELECT, INSERT, UPDATE ON agent.subagent_delegations TO aiagent_runtime, aiagent_ops;
GRANT SELECT, INSERT, UPDATE ON agent.subagent_delegations TO aiagent_api;
GRANT SELECT ON agent.subagent_delegations TO aiagent_model_gateway, aiagent_tool_gateway;

GRANT SELECT, INSERT, UPDATE ON agent.sandbox_pipeline_runs TO aiagent_runtime, aiagent_tool_gateway, aiagent_ops;
GRANT SELECT ON agent.sandbox_pipeline_runs TO aiagent_api;

GRANT SELECT, INSERT ON agent.control_command_receipts TO aiagent_api, aiagent_ops;
GRANT SELECT ON agent.control_command_receipts TO aiagent_runtime;


CREATE TRIGGER control_command_receipts_append_only
    BEFORE UPDATE OR DELETE ON agent.control_command_receipts
    FOR EACH ROW EXECUTE FUNCTION agent.forbid_mutation_unless_privacy_erasure();

-- Narrow metadata-only read for ModelGateway structured compaction anchors (R7)
GRANT SELECT (id, tenant_id, run_id, tool_key, decision_code, requested_at)
    ON agent.approval_records TO aiagent_model_gateway;
GRANT EXECUTE ON FUNCTION agent.run_cost_settlement_summary(uuid, uuid) TO aiagent_api;
