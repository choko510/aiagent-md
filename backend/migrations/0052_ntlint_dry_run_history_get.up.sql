-- Replay lookup is keyed by its canonical execution, independent of the
-- newest-50 display page. It uses the same scope and revocation joins.
CREATE FUNCTION agent.ntlint_dry_run_history_get(
  p_tenant uuid, p_owner uuid, p_workspace uuid, p_project text, p_cycle text,
  p_snapshot uuid, p_manifest char(64), p_commit text, p_execution uuid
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
     AND h.manifest_sha256=p_manifest AND h.commit_sha=p_commit AND h.execution_id=p_execution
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
   LIMIT 1
$$;

REVOKE ALL ON FUNCTION agent.ntlint_dry_run_history_get(uuid,uuid,uuid,text,text,uuid,char,text,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.ntlint_dry_run_history_get(uuid,uuid,uuid,text,text,uuid,char,text,uuid)
  TO aiagent_tool_gateway;
