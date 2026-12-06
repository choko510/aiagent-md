"""Canonical preflight for a Development command's approved recipe and snapshot.

Final Tool Intent, attempt, receipt and execution authorization remain owned by
the existing Gateway and Execution lifecycle.
"""

from __future__ import annotations

from typing import Literal

from aiagent_core import config, control
from aiagent_core.control import Claim
from aiagent_core.db import Database
from aiagent_development.code_intelligence.indexer_recipe import approved_recipe_digest
from aiagent_development.code_intelligence.models import ReadError
from aiagent_development.code_intelligence.projection import ProjectionManifest, projection_manifest_digest
from aiagent_development.contracts import InvalidEvidence, ProjectScope, RunFence, ScopeDenied
from aiagent_development.ntlint_recipe import NtlintDryRunRecipe, ntlint_dry_run_recipe
from aiagent_domain import is_uuid7, sha256_hex
from aiagent_sandbox.command_authority import command_template_digest


def find_operator_approved_ntlint_dry_run(
    db: Database,
    claim: Claim,
    *,
    cycle_id: str,
    snapshot_id: str,
    manifest: ProjectionManifest,
    paths: tuple[str, ...],
    arm: Literal["bare", "file"],
    toolchain_sha256: str,
    image_digest: str,
) -> tuple[str, NtlintDryRunRecipe]:
    """Resolve an existing operator-approved offline recipe without creating one.

    The request is reconstructed from the authenticated current snapshot and the
    caller-selected files. Only an immutable `execution_recipe_approvals` row
    already matching that exact request, plan, toolchain, image and template can
    authorize dispatch. The function grants no permission by itself.
    """
    if not isinstance(cycle_id, str) or not 1 <= len(cycle_id) <= 200 or not is_uuid7(snapshot_id):
        raise ScopeDenied("ntlint recipe approval unavailable")
    if manifest.identity.tenant_id != claim.tenant_id or manifest.identity.owner_id != claim.owner_user_id:
        raise ScopeDenied("ntlint recipe approval unavailable")
    try:
        recipe = ntlint_dry_run_recipe(manifest, paths, arm=arm)
        descriptor = {"kind": "static-check", "test_id": None, "argv": list(recipe.argv), "cwdRelative": "."}
        template_sha = command_template_digest(descriptor)
    except (InvalidEvidence, ReadError, TypeError, ValueError) as exc:
        raise ScopeDenied("ntlint recipe approval unavailable") from exc
    request_sha = sha256_hex({"tool": "sandbox_exec", "args": {"argv": list(recipe.argv), "cwdRelative": "."}})
    with db.tx(tenant=claim.tenant_id) as c:
        current = control.check_current(c, claim)
        row = c.execute(
            "SELECT c.owner_user_id,c.workspace_id,c.task_id,c.run_id,c.cycle_json,c.phase,"
            "s.id AS current_snapshot,s.owner_user_id AS snapshot_owner,s.binding_id,s.commit_sha,s.tree_sha,"
            "s.workspace_revision,s.manifest_sha256,b.owner_user_id AS binding_owner,b.active AS binding_active,"
            "b.repository_ref,b.approved_commit,b.approved_branch,"
            "b.generation AS binding_generation,s.binding_generation AS snapshot_generation,"
            "b.workspace_revision AS binding_revision,s.workspace_revision AS snapshot_revision,"
            "r.id AS recipe_id,r.plan_sha256,r.plan_json,r.recipe_sha256,r.approval_ref,"
            "r.ntlint_paths_json,r.ntlint_arm "
            "FROM agent.dev_cycles c "
            "JOIN agent.workspace_snapshot_heads h ON h.tenant_id=c.tenant_id AND h.workspace_id=c.workspace_id "
            "JOIN agent.workspace_snapshot_attestations s ON s.tenant_id=h.tenant_id AND s.id=h.snapshot_id "
            "JOIN agent.repository_bindings b ON b.tenant_id=s.tenant_id AND b.id=s.binding_id "
            "JOIN agent.execution_recipe_approvals r ON r.tenant_id=c.tenant_id AND r.cycle_id=c.id "
            "WHERE c.tenant_id=%s AND c.id=%s AND c.owner_user_id=%s AND c.task_id=%s AND c.run_id=%s "
            "AND s.id=%s AND r.active AND r.kind='static-check' AND r.test_id IS NULL "
            "AND r.goal_revision=%s AND r.request_sha256=%s AND r.template_sha256=%s "
            "AND r.toolchain_sha256=%s AND r.image_digest=%s",
            (
                claim.tenant_id,
                cycle_id,
                claim.owner_user_id,
                claim.task_id,
                claim.run_id,
                snapshot_id,
                claim.goal_revision,
                request_sha,
                template_sha,
                toolchain_sha256,
                image_digest,
            ),
        ).fetchall()
    if len(row) != 1:
        raise ScopeDenied("operator-approved ntlint dry-run recipe unavailable")
    approved = row[0]
    cycle = dict(approved["cycle_json"] or {})
    plan = cycle.get("plan")
    scope = cycle.get("scope")
    commit = cycle.get("commit")
    if (
        str(current["workspace_id"]) != str(approved["workspace_id"])
        or str(approved["owner_user_id"]) != claim.owner_user_id
        or str(approved["snapshot_owner"]) != claim.owner_user_id
        or str(approved["binding_owner"]) != claim.owner_user_id
        or not approved["binding_active"]
        or int(approved["binding_generation"]) != int(approved["snapshot_generation"])
        or int(approved["binding_revision"]) != int(approved["snapshot_revision"])
        or approved["phase"] not in ("COMMITTED", "REVIEWING", "CODE_READY")
        or not isinstance(scope, dict)
        or scope.get("tenant_id") != claim.tenant_id
        or scope.get("owner_user_id") != claim.owner_user_id
        or scope.get("workspace_id") != str(approved["workspace_id"])
        or scope.get("repository") != approved["repository_ref"]
        or (approved["approved_branch"] is not None and scope.get("branch") != approved["approved_branch"])
        or not isinstance(commit, dict)
        or commit.get("commit_sha") != str(approved["approved_commit"])
        or not isinstance(plan, dict)
        or plan != approved["plan_json"]
        or sha256_hex(plan) != str(approved["plan_sha256"]).strip()
        or manifest.identity.binding_id != str(approved["binding_id"])
        or manifest.identity.revision != str(approved["workspace_revision"])
        or manifest.identity.commit != str(approved["commit_sha"])
        or manifest.tree != str(approved["tree_sha"])
        or projection_manifest_digest(manifest) != str(approved["manifest_sha256"]).strip()
        or not isinstance(approved["approval_ref"], str)
        or not approved["approval_ref"]
        or approved["ntlint_paths_json"] != list(paths)
        or approved["ntlint_arm"] != arm
    ):
        raise ScopeDenied("operator-approved ntlint dry-run recipe unavailable")
    expected = approved_recipe_digest(
        kind="static-check",
        test_id=None,
        plan_sha256=str(approved["plan_sha256"]).strip(),
        request_sha256=request_sha,
        template_sha256=template_sha,
        toolchain_sha256=toolchain_sha256,
        image_digest=image_digest,
    )
    if expected != str(approved["recipe_sha256"]).strip():
        raise InvalidEvidence("operator-approved ntlint recipe digest is invalid")
    return str(approved["recipe_id"]), recipe


class DevelopmentCommandAuthorization:
    """Bind Workflow preflight to an operator-approved command recipe."""

    def __init__(self, db: Database, claim: Claim, *, recipe_id: str, snapshot_id: str, cycle_id: str) -> None:
        if config.profile() == "production" or not is_uuid7(recipe_id) or not is_uuid7(snapshot_id) or not cycle_id:
            raise ValueError("Development command authority unavailable")
        self._db, self._claim, self._recipe, self._snapshot, self._cycle = db, claim, recipe_id, snapshot_id, cycle_id

    def require_operation(
        self, scope: ProjectScope, run: RunFence, operation: str, target_sha: str, intent_ref: str
    ) -> None:
        claim = self._claim
        if (
            config.profile() == "production"
            or scope.tenant_id != claim.tenant_id
            or scope.owner_user_id != claim.owner_user_id
            or (run.task_id, run.run_id, run.goal_revision, run.lease_epoch, run.restore_incarnation, run.worker_ref)
            != (
                claim.task_id,
                claim.run_id,
                claim.goal_revision,
                claim.lease_epoch,
                claim.restore_incarnation,
                claim.worker_ref,
            )
            or operation not in ("sandbox.build", "sandbox.static-check", "sandbox.test")
            or not intent_ref
        ):
            raise ScopeDenied("Development command authority unavailable")
        with self._db.tx(tenant=claim.tenant_id) as c:
            current = control.check_current(c, claim)
            row = c.execute(
                "SELECT r.kind,r.test_id,r.active,r.goal_revision,r.plan_json,c.cycle_json,c.owner_user_id,c.workspace_id,"
                "c.task_id,c.run_id,s.commit_sha,s.binding_generation,s.workspace_revision,b.generation,b.active AS binding_active,"
                "s.owner_user_id AS snapshot_owner,b.owner_user_id AS binding_owner,b.workspace_id AS binding_workspace,"
                "b.repository_ref,b.approved_commit,b.workspace_revision AS binding_revision FROM agent.execution_recipe_approvals r "
                "JOIN agent.dev_cycles c ON c.tenant_id=r.tenant_id AND c.id=r.cycle_id "
                "JOIN agent.workspace_snapshot_heads h ON h.tenant_id=c.tenant_id AND h.workspace_id=c.workspace_id "
                "JOIN agent.workspace_snapshot_attestations s ON s.tenant_id=h.tenant_id AND s.id=h.snapshot_id "
                "JOIN agent.repository_bindings b ON b.tenant_id=s.tenant_id AND b.id=s.binding_id "
                "WHERE r.tenant_id=%s AND r.id=%s AND r.cycle_id=%s AND s.id=%s",
                (claim.tenant_id, self._recipe, self._cycle, self._snapshot),
            ).fetchone()
        if (
            row is None
            or str(current["workspace_id"]) != scope.workspace_id
            or str(row["workspace_id"]) != scope.workspace_id
            or str(row["owner_user_id"]) != claim.owner_user_id
            or str(row["snapshot_owner"]) != claim.owner_user_id
            or str(row["binding_owner"]) != claim.owner_user_id
            or str(row["binding_workspace"]) != scope.workspace_id
            or row["repository_ref"] != scope.repository
            or str(row["task_id"]) != claim.task_id
            or str(row["run_id"]) != claim.run_id
            or not row["active"]
            or not row["binding_active"]
            or row["kind"] != operation.removeprefix("sandbox.")
            or row["goal_revision"] != claim.goal_revision
            or row["cycle_json"].get("plan") != row["plan_json"]
            or row["commit_sha"] != target_sha
            or row["approved_commit"] != target_sha
            or row["binding_generation"] != row["generation"]
            or row["workspace_revision"] != row["binding_revision"]
            or (
                operation == "sandbox.test"
                and (
                    not isinstance(row["plan_json"], dict)
                    or not isinstance(row["plan_json"].get("required_tests"), list)
                    or row["test_id"] not in row["plan_json"]["required_tests"]
                )
            )
        ):
            raise ScopeDenied("Development command authority unavailable")
