-- Keep a small, sanitized result index after the Run lease ends. Receipt bodies
-- and source remain in their existing stores and remain subject to lease checks.
CREATE TABLE agent.ntlint_dry_run_history (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  project_id text NOT NULL,
  cycle_id text NOT NULL,
  run_id uuid NOT NULL,
  snapshot_id uuid NOT NULL,
  manifest_sha256 char(64) NOT NULL CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
  commit_sha text NOT NULL CHECK (commit_sha ~ '^([0-9a-f]{40}|[0-9a-f]{64})$'),
  recipe_id uuid NOT NULL,
  execution_id uuid NOT NULL,
  receipt_id uuid NOT NULL,
  body_sha256 char(64) NOT NULL CHECK (body_sha256 ~ '^[0-9a-f]{64}$'),
  arm text NOT NULL CHECK (arm IN ('bare','file')),
  paths_json jsonb NOT NULL CHECK (jsonb_typeof(paths_json) = 'array' AND jsonb_array_length(paths_json) BETWEEN 1 AND 55),
  status text NOT NULL CHECK (status IN ('ESTIMATED','NO_TESTS')),
  test_count integer NOT NULL CHECK (test_count BETWEEN 0 AND 10000000),
  file_count integer NOT NULL CHECK (file_count BETWEEN 1 AND 55),
  question_count integer NOT NULL CHECK (question_count BETWEEN 0 AND 10000000),
  estimated_input_tokens bigint NOT NULL CHECK (estimated_input_tokens BETWEEN 0 AND 10000000),
  displayed_usd text NOT NULL CHECK (displayed_usd ~ '^[0-9]{1,8}[.][0-9]{4}$'),
  displayed_usd_per_million text NOT NULL CHECK (displayed_usd_per_million ~ '^[0-9]{1,8}([.][0-9]{1,8})?$'),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, execution_id),
  UNIQUE (tenant_id, receipt_id),
  FOREIGN KEY (tenant_id, workspace_id, owner_user_id) REFERENCES agent.workspaces(tenant_id, id, owner_user_id),
  FOREIGN KEY (tenant_id, project_id) REFERENCES agent.dev_projects(tenant_id, id),
  FOREIGN KEY (tenant_id, cycle_id) REFERENCES agent.dev_cycles(tenant_id, id),
  FOREIGN KEY (tenant_id, run_id) REFERENCES agent.runs(tenant_id, id),
  FOREIGN KEY (tenant_id, workspace_id, snapshot_id)
    REFERENCES agent.workspace_snapshot_attestations(tenant_id, workspace_id, id),
  FOREIGN KEY (tenant_id, recipe_id) REFERENCES agent.execution_recipe_approvals(tenant_id, id),
  FOREIGN KEY (tenant_id, execution_id) REFERENCES agent.execution_instances(tenant_id, id),
  FOREIGN KEY (tenant_id, receipt_id) REFERENCES agent.execution_command_receipts(tenant_id, receipt_id),
  CHECK (file_count = jsonb_array_length(paths_json))
);

CREATE INDEX ntlint_dry_run_history_scope
  ON agent.ntlint_dry_run_history (tenant_id, owner_user_id, workspace_id, project_id, cycle_id, created_at DESC);

ALTER TABLE agent.ntlint_dry_run_history ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON agent.ntlint_dry_run_history FROM PUBLIC;

CREATE FUNCTION agent.ntlint_dry_run_history_record(
  p_tenant uuid, p_owner uuid, p_workspace uuid, p_project text, p_cycle text,
  p_snapshot uuid, p_manifest char(64), p_commit text, p_recipe uuid,
  p_execution uuid, p_receipt uuid, p_body_sha char(64), p_arm text, p_paths jsonb,
  p_status text, p_tests integer, p_files integer, p_questions integer,
  p_tokens bigint, p_usd text, p_rate text
) RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
DECLARE distinct_paths bigint;
BEGIN
  IF p_tenant IS NULL OR p_owner IS NULL OR p_workspace IS NULL OR p_project IS NULL OR p_cycle IS NULL
     OR p_snapshot IS NULL OR p_manifest IS NULL OR p_commit IS NULL OR p_recipe IS NULL
     OR p_execution IS NULL OR p_receipt IS NULL OR p_body_sha IS NULL OR p_arm IS NULL
     OR p_paths IS NULL OR p_status IS NULL OR p_tests IS NULL OR p_files IS NULL
     OR p_questions IS NULL OR p_tokens IS NULL OR p_usd IS NULL OR p_rate IS NULL
     OR NOT agent.scope_active(p_tenant, p_owner, p_workspace)
     OR p_arm NOT IN ('bare','file') OR p_status NOT IN ('ESTIMATED','NO_TESTS')
     OR p_manifest !~ '^[0-9a-f]{64}$' OR p_body_sha !~ '^[0-9a-f]{64}$'
     OR p_commit !~ '^([0-9a-f]{40}|[0-9a-f]{64})$'
     OR jsonb_typeof(p_paths) <> 'array' OR jsonb_array_length(p_paths) NOT BETWEEN 1 AND 55
     OR p_tests NOT BETWEEN 0 AND 10000000 OR p_files NOT BETWEEN 1 AND 55
     OR p_questions NOT BETWEEN 0 AND 10000000 OR p_tokens NOT BETWEEN 0 AND 10000000
     OR p_usd !~ '^[0-9]{1,8}[.][0-9]{4}$'
     OR p_rate !~ '^[0-9]{1,8}([.][0-9]{1,8})?$'
  THEN RAISE EXCEPTION 'NTLINT_HISTORY_INVALID' USING ERRCODE='check_violation'; END IF;

  SELECT count(DISTINCT value #>> '{}') INTO distinct_paths
    FROM jsonb_array_elements(p_paths) AS x(value)
   WHERE jsonb_typeof(value) = 'string';
  IF distinct_paths <> jsonb_array_length(p_paths) OR p_files <> jsonb_array_length(p_paths) THEN
    RAISE EXCEPTION 'NTLINT_HISTORY_INVALID' USING ERRCODE='check_violation';
  END IF;

  -- The signed receipt and completed canonical execution must still be present
  -- when the summary is written. Current snapshot and operator recipe are
  -- checked here as well as by the trusted Python adapter.
  IF NOT EXISTS (
    SELECT 1
      FROM agent.dev_cycles cy
      JOIN agent.dev_projects p ON p.tenant_id=cy.tenant_id AND p.id=cy.project_id
      JOIN agent.workspace_snapshot_heads sh ON sh.tenant_id=cy.tenant_id AND sh.workspace_id=cy.workspace_id
      JOIN agent.workspace_snapshot_attestations s
        ON s.tenant_id=sh.tenant_id AND s.workspace_id=sh.workspace_id AND s.id=sh.snapshot_id
      JOIN agent.repository_bindings b ON b.tenant_id=s.tenant_id AND b.id=s.binding_id
      JOIN agent.execution_instances e ON e.tenant_id=cy.tenant_id AND e.id=p_execution
      JOIN agent.execution_command_receipts r
        ON r.tenant_id=e.tenant_id AND r.execution_id=e.id AND r.receipt_id=p_receipt
      JOIN agent.execution_recipe_approvals a
        ON a.tenant_id=e.tenant_id AND a.id=e.recipe_id
      JOIN agent.tool_intents i ON i.tenant_id=e.tenant_id AND i.id=e.tool_intent_id
     WHERE cy.tenant_id=p_tenant AND cy.id=p_cycle AND cy.owner_user_id=p_owner
       AND cy.workspace_id=p_workspace AND cy.project_id=p_project AND cy.run_id=e.run_id
       AND cy.task_id=e.task_id AND cy.phase IN ('COMMITTED','REVIEWING','CODE_READY')
       AND cy.cycle_json #>> '{commit,commit_sha}'=p_commit
       AND p.status='ACTIVE' AND p.owner_user_id=p_owner AND p.workspace_id=p_workspace
       AND sh.snapshot_id=p_snapshot AND s.owner_user_id=p_owner AND s.manifest_sha256=p_manifest
       AND s.commit_sha=p_commit AND b.active AND b.owner_user_id=p_owner
       AND b.generation=s.binding_generation AND b.workspace_revision=s.workspace_revision
       AND b.approved_commit=s.commit_sha
       AND e.owner_user_id=p_owner AND e.workspace_id=p_workspace AND e.snapshot_id=p_snapshot
       AND e.recipe_id=p_recipe AND e.state IN ('FINISHED','PUBLISHED')
       AND r.kind='static-check' AND r.test_id IS NULL AND r.body_sha256=p_body_sha
       AND a.cycle_id=p_cycle AND a.active AND a.kind='static-check' AND a.test_id IS NULL
       AND i.status_code='CONFIRMED'
  ) THEN RAISE EXCEPTION 'NTLINT_HISTORY_SCOPE_UNAVAILABLE' USING ERRCODE='insufficient_privilege'; END IF;

  INSERT INTO agent.ntlint_dry_run_history (
    tenant_id,owner_user_id,workspace_id,project_id,cycle_id,run_id,snapshot_id,manifest_sha256,
    commit_sha,recipe_id,execution_id,receipt_id,body_sha256,arm,paths_json,status,test_count,
    file_count,question_count,estimated_input_tokens,displayed_usd,displayed_usd_per_million
  )
  VALUES (
    p_tenant,p_owner,p_workspace,p_project,p_cycle,
    (SELECT run_id FROM agent.execution_instances WHERE tenant_id=p_tenant AND id=p_execution),
    p_snapshot,p_manifest,p_commit,p_recipe,p_execution,p_receipt,p_body_sha,p_arm,p_paths,p_status,
    p_tests,p_files,p_questions,p_tokens,p_usd,p_rate
  ) ON CONFLICT (tenant_id,execution_id) DO NOTHING;
END $$;

REVOKE ALL ON FUNCTION agent.ntlint_dry_run_history_record(
  uuid,uuid,uuid,text,text,uuid,char,text,uuid,uuid,uuid,char,text,jsonb,text,integer,integer,integer,bigint,text,text
) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.ntlint_dry_run_history_record(
  uuid,uuid,uuid,text,text,uuid,char,text,uuid,uuid,uuid,char,text,jsonb,text,integer,integer,integer,bigint,text,text
) TO aiagent_tool_gateway;

CREATE FUNCTION agent.ntlint_dry_run_history_list(
  p_tenant uuid, p_owner uuid, p_workspace uuid, p_project text, p_cycle text,
  p_snapshot uuid, p_manifest char(64), p_commit text
) RETURNS TABLE (
  status text, commit_sha text, paths_json jsonb, execution_id uuid, receipt_id uuid,
  tests integer, files integer, questions integer, estimated_input_tokens bigint,
  displayed_usd text, displayed_usd_per_million text, created_at text
) LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, agent AS $$
  SELECT h.status,h.commit_sha,h.paths_json,h.execution_id,h.receipt_id,h.test_count,h.file_count,
         h.question_count,h.estimated_input_tokens,h.displayed_usd,h.displayed_usd_per_million,
         to_char(h.created_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"')
    FROM agent.ntlint_dry_run_history h
    JOIN agent.dev_cycles cy ON cy.tenant_id=h.tenant_id AND cy.id=h.cycle_id
    JOIN agent.dev_projects p ON p.tenant_id=cy.tenant_id AND p.id=cy.project_id
    JOIN agent.workspace_snapshot_heads sh ON sh.tenant_id=h.tenant_id AND sh.workspace_id=h.workspace_id
    JOIN agent.workspace_snapshot_attestations s
      ON s.tenant_id=sh.tenant_id AND s.workspace_id=sh.workspace_id AND s.id=sh.snapshot_id
    JOIN agent.repository_bindings b ON b.tenant_id=s.tenant_id AND b.id=s.binding_id
    JOIN agent.execution_instances e ON e.tenant_id=h.tenant_id AND e.id=h.execution_id
    JOIN agent.execution_command_receipts r
      ON r.tenant_id=e.tenant_id AND r.execution_id=e.id AND r.receipt_id=h.receipt_id
    JOIN agent.execution_recipe_approvals a ON a.tenant_id=e.tenant_id AND a.id=e.recipe_id
   WHERE agent.scope_active(p_tenant,p_owner,p_workspace)
     AND h.tenant_id=p_tenant AND h.owner_user_id=p_owner AND h.workspace_id=p_workspace
     AND h.project_id=p_project AND h.cycle_id=p_cycle AND h.snapshot_id=p_snapshot
     AND h.manifest_sha256=p_manifest AND h.commit_sha=p_commit
     AND cy.owner_user_id=p_owner AND cy.workspace_id=p_workspace AND cy.project_id=p_project
     AND cy.phase IN ('COMMITTED','REVIEWING','CODE_READY') AND cy.cycle_json #>> '{commit,commit_sha}'=p_commit
     AND p.status='ACTIVE' AND p.owner_user_id=p_owner AND p.workspace_id=p_workspace
     AND sh.snapshot_id=p_snapshot AND s.owner_user_id=p_owner AND s.manifest_sha256=p_manifest
     AND s.commit_sha=p_commit AND b.active AND b.owner_user_id=p_owner
     AND b.generation=s.binding_generation AND b.workspace_revision=s.workspace_revision AND b.approved_commit=s.commit_sha
     AND e.owner_user_id=p_owner AND e.workspace_id=p_workspace AND e.run_id=h.run_id
     AND e.snapshot_id=p_snapshot AND e.recipe_id=h.recipe_id AND e.state IN ('FINISHED','PUBLISHED')
     AND r.body_sha256=h.body_sha256 AND r.kind='static-check' AND r.test_id IS NULL
     AND a.cycle_id=p_cycle AND a.active AND a.kind='static-check' AND a.test_id IS NULL
   ORDER BY h.created_at DESC LIMIT 50
$$;

REVOKE ALL ON FUNCTION agent.ntlint_dry_run_history_list(uuid,uuid,uuid,text,text,uuid,char,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.ntlint_dry_run_history_list(uuid,uuid,uuid,text,text,uuid,char,text)
  TO aiagent_tool_gateway;
