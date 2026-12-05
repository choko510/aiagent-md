CREATE OR REPLACE FUNCTION agent.execution_recipe_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF ROW(NEW.tenant_id, NEW.id, NEW.cycle_id, NEW.goal_revision, NEW.plan_sha256, NEW.plan_json, NEW.kind, NEW.test_id,
         NEW.request_sha256, NEW.template_sha256, NEW.recipe_sha256, NEW.toolchain_sha256, NEW.image_digest, NEW.approval_ref, NEW.created_at)
     IS DISTINCT FROM
     ROW(OLD.tenant_id, OLD.id, OLD.cycle_id, OLD.goal_revision, OLD.plan_sha256, OLD.plan_json, OLD.kind, OLD.test_id,
         OLD.request_sha256, OLD.template_sha256, OLD.recipe_sha256, OLD.toolchain_sha256, OLD.image_digest, OLD.approval_ref, OLD.created_at)
     OR (NOT OLD.active AND NEW.active)
  THEN
    RAISE EXCEPTION 'INVALID_RECIPE_UPDATE' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;

ALTER TABLE agent.execution_recipe_approvals
  DROP CONSTRAINT execution_recipe_ntlint_metadata,
  DROP COLUMN ntlint_paths_json,
  DROP COLUMN ntlint_arm;
