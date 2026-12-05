"""Operator-only pre-approval for an exact offline ntlint dry-run command.

The owner-facing UI cannot create command approvals. This helper is run with the
existing `aiagent_ops` database role before the Run proposes the command. The
normal Tool Gateway still requires a fresh committed proposal and rechecks the
active Run, plan, snapshot, fixed recipe, toolchain and image before dispatch.
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import shlex
import sys
from dataclasses import dataclass
from typing import Any, Literal

from aiagent_core import config, control
from aiagent_core.control import Claim
from aiagent_core.db import Database
from aiagent_development.code_intelligence.indexer_recipe import approved_recipe_digest
from aiagent_development.contracts import InvalidEvidence, ScopeDenied
from aiagent_development.ntlint_recipe import NtlintDryRunRecipe, ntlint_dry_run_recipe_for_snapshot
from aiagent_domain import sha256_hex, uuid7
from aiagent_sandbox.command_authority import command_template_digest
from psycopg.types.json import Jsonb


@dataclass(frozen=True, slots=True)
class NtlintDryRunApprovalPreview:
    """Reviewable facts and fixed command that the operator is about to approve."""

    tenant_id: str
    owner_user_id: str
    workspace_id: str
    task_id: str
    run_id: str
    cycle_id: str
    goal_revision: int
    snapshot_id: str
    commit_sha: str
    manifest_sha256: str
    plan_sha256: str
    dry_run_recipe_sha256: str
    argv: tuple[str, ...]
    request_sha256: str
    template_sha256: str
    recipe_sha256: str
    toolchain_sha256: str
    image_digest: str
    arm: Literal["bare", "file"]

    @property
    def args(self) -> dict[str, object]:
        return {"argv": list(self.argv), "cwdRelative": "."}


def _require_ops_role(c: Any) -> str:
    row = c.execute(
        "SELECT current_user AS role_name,r.rolsuper,r.rolbypassrls,"
        "pg_has_role(current_user,'aiagent_ops','MEMBER') AS is_ops "
        "FROM pg_roles r WHERE r.rolname=current_user"
    ).fetchone()
    if row is None or not row["is_ops"] or row["rolsuper"] or row["rolbypassrls"]:
        raise ScopeDenied("operator database role unavailable")
    return str(row["role_name"])


def _load_preview(
    db: Database,
    *,
    tenant_id: str,
    cycle_id: str,
    paths: tuple[str, ...],
    arm: Literal["bare", "file"],
    toolchain_sha256: str,
    image_digest: str,
) -> NtlintDryRunApprovalPreview:
    if (
        not tenant_id
        or not cycle_id
        or not isinstance(paths, tuple)
        or not 1 <= len(paths) <= 55
        or arm not in ("bare", "file")
        or re.fullmatch(r"[a-f0-9]{64}", toolchain_sha256) is None
        or re.fullmatch(r"sha256:[a-f0-9]{64}", image_digest) is None
    ):
        raise InvalidEvidence("invalid ntlint approval request")
    with db.tx(tenant=tenant_id) as c:
        c.execute("SELECT set_config('statement_timeout','2000ms',true)")
        _require_ops_role(c)
        scope_row = c.execute(
            "SELECT workspace_id FROM agent.dev_cycles WHERE tenant_id=%s AND id=%s",
            (tenant_id, cycle_id),
        ).fetchone()
        if scope_row is None:
            raise ScopeDenied("ntlint cycle approval unavailable")
        workspace_id = str(scope_row["workspace_id"])
        c.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (f"execution-workspace:{tenant_id}:{workspace_id}",),
        )
        row = c.execute(
            "SELECT c.owner_user_id,c.workspace_id,c.task_id,c.run_id,c.cycle_json,c.phase,"
            "t.owner_user_id AS task_owner,t.workspace_id AS task_workspace,t.goal_revision,t.active_run_id,"
            "r.lease_epoch,r.lease_owner_ref,r.restore_incarnation,"
            "s.id AS current_snapshot,s.owner_user_id AS snapshot_owner,s.binding_id,s.commit_sha,s.tree_sha,"
            "s.workspace_revision,s.manifest_sha256,s.binding_generation AS snapshot_generation,"
            "b.owner_user_id AS binding_owner,b.active AS binding_active,b.repository_ref,b.approved_commit,"
            "b.approved_branch,b.generation AS binding_generation,b.workspace_revision AS binding_revision "
            "FROM agent.dev_cycles c "
            "JOIN agent.tasks t ON t.tenant_id=c.tenant_id AND t.id=c.task_id "
            "JOIN agent.runs r ON r.tenant_id=c.tenant_id AND r.id=c.run_id AND r.task_id=c.task_id "
            "JOIN agent.workspace_snapshot_heads h ON h.tenant_id=c.tenant_id AND h.workspace_id=c.workspace_id "
            "JOIN agent.workspace_snapshot_attestations s ON s.tenant_id=h.tenant_id AND s.id=h.snapshot_id "
            "JOIN agent.repository_bindings b ON b.tenant_id=s.tenant_id AND b.id=s.binding_id "
            "WHERE c.tenant_id=%s AND c.id=%s",
            (tenant_id, cycle_id),
        ).fetchone()
        if row is None:
            raise ScopeDenied("ntlint cycle approval unavailable")
        claim = Claim(
            tenant_id,
            str(row["owner_user_id"]),
            str(row["task_id"]),
            str(row["run_id"]),
            int(row["lease_epoch"]),
            int(row["goal_revision"]),
            str(row["lease_owner_ref"] or ""),
            int(row["restore_incarnation"]),
        )
        try:
            current = control.check_current(c, claim)
        except control.ControlError as exc:
            raise ScopeDenied("ntlint cycle approval requires an active Run") from exc
        cycle = dict(row["cycle_json"] or {})
        scope = cycle.get("scope")
        commit = cycle.get("commit")
        plan = cycle.get("plan")
        if (
            not control.verify_head_chain(c, tenant_id, claim.run_id)
            or str(current["workspace_id"]) != workspace_id
            or row["task_owner"] != claim.owner_user_id
            or row["task_workspace"] != workspace_id
            or str(row["active_run_id"]) != claim.run_id
            or row["phase"] not in ("COMMITTED", "REVIEWING", "CODE_READY")
            or row["snapshot_owner"] != claim.owner_user_id
            or row["binding_owner"] != claim.owner_user_id
            or not row["binding_active"]
            or int(row["binding_generation"]) != int(row["snapshot_generation"])
            or int(row["binding_revision"]) != int(row["workspace_revision"])
            or row["approved_commit"] != row["commit_sha"]
            or not isinstance(scope, dict)
            or scope.get("tenant_id") != tenant_id
            or scope.get("owner_user_id") != claim.owner_user_id
            or scope.get("workspace_id") != workspace_id
            or scope.get("repository") != row["repository_ref"]
            or (row["approved_branch"] is not None and scope.get("branch") != row["approved_branch"])
            or not isinstance(commit, dict)
            or commit.get("commit_sha") != row["commit_sha"]
            or not isinstance(plan, dict)
            or type(plan.get("goal_revision")) is not int
            or plan["goal_revision"] != claim.goal_revision
        ):
            raise ScopeDenied("ntlint cycle or snapshot approval unavailable")
        manifest_sha = str(row["manifest_sha256"]).strip()
        try:
            recipe: NtlintDryRunRecipe = ntlint_dry_run_recipe_for_snapshot(manifest_sha, paths, arm=arm)
        except (InvalidEvidence, TypeError, ValueError) as exc:
            raise ScopeDenied("ntlint fixed recipe unavailable") from exc
        args = {"argv": list(recipe.argv), "cwdRelative": "."}
        request_sha = sha256_hex({"tool": "sandbox_exec", "args": args})
        template_sha = command_template_digest(
            {"kind": "static-check", "test_id": None, "argv": list(recipe.argv), "cwdRelative": "."}
        )
        plan_sha = sha256_hex(plan)
        recipe_sha = approved_recipe_digest(
            kind="static-check",
            test_id=None,
            plan_sha256=plan_sha,
            request_sha256=request_sha,
            template_sha256=template_sha,
            toolchain_sha256=toolchain_sha256,
            image_digest=image_digest,
        )
        return NtlintDryRunApprovalPreview(
            tenant_id=tenant_id,
            owner_user_id=claim.owner_user_id,
            workspace_id=workspace_id,
            task_id=claim.task_id,
            run_id=claim.run_id,
            cycle_id=cycle_id,
            goal_revision=claim.goal_revision,
            snapshot_id=str(row["current_snapshot"]),
            commit_sha=str(row["commit_sha"]),
            manifest_sha256=manifest_sha,
            plan_sha256=plan_sha,
            dry_run_recipe_sha256=recipe.recipe_sha256,
            argv=recipe.argv,
            request_sha256=request_sha,
            template_sha256=template_sha,
            recipe_sha256=recipe_sha,
            toolchain_sha256=toolchain_sha256,
            image_digest=image_digest,
            arm=arm,
        )


def preview_ntlint_dry_run_approval(
    db: Database,
    *,
    tenant_id: str,
    cycle_id: str,
    paths: tuple[str, ...],
    arm: Literal["bare", "file"],
    toolchain_sha256: str,
    image_digest: str,
) -> NtlintDryRunApprovalPreview:
    """Read and validate current canonical bindings for an operator preview."""
    if config.profile() == "production":
        raise ScopeDenied("ntlint dry-run approvals are development-only")
    return _load_preview(
        db,
        tenant_id=tenant_id,
        cycle_id=cycle_id,
        paths=paths,
        arm=arm,
        toolchain_sha256=toolchain_sha256,
        image_digest=image_digest,
    )


def record_ntlint_dry_run_approval(
    db: Database,
    preview: NtlintDryRunApprovalPreview,
    *,
    operator: str,
    approval_ref: str,
) -> tuple[str, bool]:
    """Recheck the preview and record one immutable approval using `aiagent_ops`."""
    if config.profile() == "production":
        raise ScopeDenied("ntlint dry-run approvals are development-only")
    operator = operator.strip()
    approval_ref = approval_ref.strip()
    if not operator or len(operator) > 96 or any(ch in operator for ch in "\r\n\x00"):
        raise InvalidEvidence("operator identity is required")
    if not approval_ref or len(approval_ref) > 128 or any(ch in approval_ref for ch in "\r\n\x00"):
        raise InvalidEvidence("approval reference is required")
    approval_label = f"operator:{operator}:{approval_ref}"
    with db.tx(tenant=preview.tenant_id) as c:
        c.execute("SELECT set_config('statement_timeout','2000ms',true)")
        _require_ops_role(c)
        c.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (f"execution-workspace:{preview.tenant_id}:{preview.workspace_id}",),
        )
        row = c.execute(
            "SELECT c.owner_user_id,c.workspace_id,c.task_id,c.run_id,c.cycle_json,c.phase,"
            "t.owner_user_id AS task_owner,t.workspace_id AS task_workspace,t.goal_revision,t.active_run_id,"
            "r.lease_epoch,r.lease_owner_ref,r.restore_incarnation,"
            "s.id AS current_snapshot,s.owner_user_id AS snapshot_owner,s.binding_generation AS snapshot_generation,s.commit_sha,"
            "s.workspace_revision,s.manifest_sha256,b.owner_user_id AS binding_owner,b.active AS binding_active,"
            "b.generation AS current_generation,b.workspace_revision AS current_revision,b.approved_commit,"
            "b.repository_ref,b.approved_branch "
            "FROM agent.dev_cycles c "
            "JOIN agent.tasks t ON t.tenant_id=c.tenant_id AND t.id=c.task_id "
            "JOIN agent.runs r ON r.tenant_id=c.tenant_id AND r.id=c.run_id AND r.task_id=c.task_id "
            "JOIN agent.workspace_snapshot_heads h ON h.tenant_id=c.tenant_id AND h.workspace_id=c.workspace_id "
            "JOIN agent.workspace_snapshot_attestations s ON s.tenant_id=h.tenant_id AND s.id=h.snapshot_id "
            "JOIN agent.repository_bindings b ON b.tenant_id=s.tenant_id AND b.id=s.binding_id "
            "WHERE c.tenant_id=%s AND c.id=%s",
            (preview.tenant_id, preview.cycle_id),
        ).fetchone()
        if row is None:
            raise ScopeDenied("ntlint approval preview became stale")
        claim = Claim(
            preview.tenant_id,
            str(row["owner_user_id"]),
            str(row["task_id"]),
            str(row["run_id"]),
            int(row["lease_epoch"]),
            int(row["goal_revision"]),
            str(row["lease_owner_ref"] or ""),
            int(row["restore_incarnation"]),
        )
        try:
            control.check_current(c, claim)
        except control.ControlError as exc:
            raise ScopeDenied("ntlint approval preview became stale") from exc
        cycle = dict(row["cycle_json"] or {})
        plan = cycle.get("plan")
        scope = cycle.get("scope")
        commit = cycle.get("commit")
        expected_recipe = ntlint_dry_run_recipe_for_snapshot(
            str(row["manifest_sha256"]).strip(), preview.argv[4:-5], arm=preview.arm
        )
        if (
            not control.verify_head_chain(c, preview.tenant_id, claim.run_id)
            or row["owner_user_id"] != preview.owner_user_id
            or row["task_owner"] != preview.owner_user_id
            or row["workspace_id"] != preview.workspace_id
            or row["task_workspace"] != preview.workspace_id
            or row["task_id"] != preview.task_id
            or row["run_id"] != preview.run_id
            or row["active_run_id"] != preview.run_id
            or row["phase"] not in ("COMMITTED", "REVIEWING", "CODE_READY")
            or row["current_snapshot"] != preview.snapshot_id
            or row["snapshot_owner"] != preview.owner_user_id
            or row["binding_owner"] != preview.owner_user_id
            or not row["binding_active"]
            or int(row["snapshot_generation"]) != int(row["current_generation"])
            or int(row["workspace_revision"]) != int(row["current_revision"])
            or row["commit_sha"] != preview.commit_sha
            or row["approved_commit"] != preview.commit_sha
            or str(row["manifest_sha256"]).strip() != preview.manifest_sha256
            or not isinstance(scope, dict)
            or scope.get("tenant_id") != preview.tenant_id
            or scope.get("owner_user_id") != preview.owner_user_id
            or scope.get("workspace_id") != preview.workspace_id
            or scope.get("repository") != row["repository_ref"]
            or (row["approved_branch"] is not None and scope.get("branch") != row["approved_branch"])
            or not isinstance(commit, dict)
            or commit.get("commit_sha") != preview.commit_sha
            or not isinstance(plan, dict)
            or sha256_hex(plan) != preview.plan_sha256
            or expected_recipe.argv != preview.argv
            or expected_recipe.recipe_sha256 != preview.dry_run_recipe_sha256
        ):
            raise ScopeDenied("ntlint approval preview became stale")
        c.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (f"ntlint-recipe:{preview.tenant_id}:{preview.cycle_id}:{preview.request_sha256}",),
        )
        existing = c.execute(
            "SELECT id,plan_sha256,template_sha256,recipe_sha256,toolchain_sha256,image_digest,"
            "ntlint_paths_json,ntlint_arm "
            "FROM agent.execution_recipe_approvals WHERE tenant_id=%s AND cycle_id=%s AND goal_revision=%s "
            "AND active AND kind='static-check' AND test_id IS NULL AND request_sha256=%s ORDER BY created_at LIMIT 2",
            (preview.tenant_id, preview.cycle_id, preview.goal_revision, preview.request_sha256),
        ).fetchall()
        if existing:
            if (
                len(existing) == 1
                and str(existing[0]["plan_sha256"]).strip() == preview.plan_sha256
                and str(existing[0]["template_sha256"]).strip() == preview.template_sha256
                and str(existing[0]["recipe_sha256"]).strip() == preview.recipe_sha256
                and str(existing[0]["toolchain_sha256"]).strip() == preview.toolchain_sha256
                and str(existing[0]["image_digest"]) == preview.image_digest
                and existing[0]["ntlint_paths_json"] == list(preview.argv[4:-5])
                and existing[0]["ntlint_arm"] == preview.arm
            ):
                return str(existing[0]["id"]), False
            raise ScopeDenied("another active recipe approval already covers this command")
        recipe_id = uuid7()
        inserted = c.execute(
            "INSERT INTO agent.execution_recipe_approvals(tenant_id,id,cycle_id,goal_revision,plan_sha256,plan_json,"
            "kind,test_id,request_sha256,template_sha256,recipe_sha256,toolchain_sha256,image_digest,approval_ref,"
            "ntlint_paths_json,ntlint_arm) "
            "VALUES (%s,%s,%s,%s,%s,%s,'static-check',NULL,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (
                preview.tenant_id,
                recipe_id,
                preview.cycle_id,
                preview.goal_revision,
                preview.plan_sha256,
                Jsonb(plan),
                preview.request_sha256,
                preview.template_sha256,
                preview.recipe_sha256,
                preview.toolchain_sha256,
                preview.image_digest,
                approval_label,
                Jsonb(list(preview.argv[4:-5])),
                preview.arm,
            ),
        ).fetchone()
        if inserted is None:
            raise ScopeDenied("ntlint approval scope changed before recording")
    return str(recipe_id), True


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Approve one fixed offline ntlint dry-run recipe for an active Cycle.")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--cycle-id", required=True)
    parser.add_argument("--path", action="append", required=True, dest="paths")
    parser.add_argument("--arm", choices=("bare", "file"), required=True)
    parser.add_argument("--toolchain-sha256", required=True)
    parser.add_argument("--image-digest", required=True)
    parser.add_argument("--approval-ref", required=True, help="Operator ticket/change record reference")
    args = parser.parse_args(argv)
    if config.profile() == "production":
        parser.error("set AIAGENT_PROFILE=development or test; production recipe approvals are disabled")
    operator = os.environ.get("AIAGENT_OPERATOR", getpass.getuser()).strip()
    dsn = config.require_secret("AIAGENT_OPS_DSN")
    db = Database(dsn, max_size=1, name="ntlint-operator-approval")
    try:
        preview = preview_ntlint_dry_run_approval(
            db,
            tenant_id=args.tenant_id,
            cycle_id=args.cycle_id,
            paths=tuple(args.paths),
            arm=args.arm,
            toolchain_sha256=args.toolchain_sha256,
            image_digest=args.image_digest,
        )
        print(f"operator: {operator}")
        print(f"approval reference: {args.approval_ref}")
        print(f"cycle: {preview.cycle_id} / run: {preview.run_id}")
        print(f"owner: {preview.owner_user_id} / workspace: {preview.workspace_id}")
        print(f"commit: {preview.commit_sha} / snapshot: {preview.snapshot_id}")
        print(f"tests: {', '.join(preview.argv[4:-5])}")
        print(f"arm: {preview.arm} / toolchain: {preview.toolchain_sha256} / image: {preview.image_digest}")
        print(f"fixed offline command: {shlex.join(preview.argv)}")
        print("Provider access: disabled; this approval permits only the CLI --dry-run command.")
        if not sys.stdin.isatty() or input("Type APPROVE to record this recipe: ") != "APPROVE":
            print("approval not recorded")
            return 2
        recipe_id, created = record_ntlint_dry_run_approval(
            db,
            preview,
            operator=operator,
            approval_ref=args.approval_ref,
        )
        print(f"{'approved' if created else 'already approved'} recipe: {recipe_id}")
        print("A fresh committed sandbox_exec proposal with these exact arguments is still required for execution.")
        print("The UI runner also requires explicit development configuration and the current isolated source worker.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(_cli())
