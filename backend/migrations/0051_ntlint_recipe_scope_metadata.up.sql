-- Retain only the already operator-approved dry-run path list and arm so the
-- Development UI can present a selectable, preapproved recipe. These fields
-- never authorize execution; callers must recompute the normal
-- request/template/recipe digests.
ALTER TABLE agent.execution_recipe_approvals
  ADD COLUMN ntlint_paths_json jsonb,
  ADD COLUMN ntlint_arm text,
  ADD CONSTRAINT execution_recipe_ntlint_metadata CHECK (
    (ntlint_paths_json IS NULL) = (ntlint_arm IS NULL)
    AND (
      ntlint_paths_json IS NULL
      OR CASE
        WHEN kind <> 'static-check' OR test_id IS NOT NULL OR ntlint_arm NOT IN ('bare','file') THEN false
        WHEN jsonb_typeof(ntlint_paths_json) <> 'array' THEN false
        ELSE jsonb_array_length(ntlint_paths_json) BETWEEN 1 AND 55
      END
    )
  );

CREATE OR REPLACE FUNCTION agent.execution_recipe_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF ROW(NEW.tenant_id, NEW.id, NEW.cycle_id, NEW.goal_revision, NEW.plan_sha256, NEW.plan_json, NEW.kind, NEW.test_id,
         NEW.request_sha256, NEW.template_sha256, NEW.recipe_sha256, NEW.toolchain_sha256, NEW.image_digest, NEW.approval_ref,
         NEW.ntlint_paths_json, NEW.ntlint_arm, NEW.created_at)
     IS DISTINCT FROM
     ROW(OLD.tenant_id, OLD.id, OLD.cycle_id, OLD.goal_revision, OLD.plan_sha256, OLD.plan_json, OLD.kind, OLD.test_id,
         OLD.request_sha256, OLD.template_sha256, OLD.recipe_sha256, OLD.toolchain_sha256, OLD.image_digest, OLD.approval_ref,
         OLD.ntlint_paths_json, OLD.ntlint_arm, OLD.created_at)
     OR (NOT OLD.active AND NEW.active)
  THEN
    RAISE EXCEPTION 'INVALID_RECIPE_UPDATE' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
