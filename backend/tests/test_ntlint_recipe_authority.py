"""Resolve only existing operator-approved fixed ntlint recipes."""

from __future__ import annotations

from dataclasses import asdict, replace

import pytest
from aiagent_core import control
from aiagent_development.code_intelligence.indexer_recipe import approved_recipe_digest
from aiagent_development.contracts import ScopeDenied, TaskPlan
from aiagent_development.ntlint_recipe import ntlint_dry_run_recipe
from aiagent_domain import sha256_hex, uuid7
from aiagent_gateways.development_authorization import find_operator_approved_ntlint_dry_run
from aiagent_sandbox.command_authority import command_template_digest
from psycopg.types.json import Jsonb
from test_ntlint_dry_run_gateway import _committed_cycle
from test_verified_workspace_pg import verified_setup as _verified_setup  # noqa: F401

pytestmark = pytest.mark.pg


def test_dry_run_recipe_lookup_requires_an_existing_exact_operator_approval(dbs, request):
    setup = request.getfixturevalue("_verified_setup")
    claim, project_id, cycle_id, snapshot = _committed_cycle(dbs, setup)
    _, _, manifest, _, _, _, _ = setup
    plan = TaskPlan("plan", "change", ("unit",), claim.goal_revision)
    recipe = ntlint_dry_run_recipe(manifest, ("a.py",), arm="bare")
    descriptor = {"kind": "static-check", "test_id": None, "argv": list(recipe.argv), "cwdRelative": "."}
    request_sha = sha256_hex({"tool": "sandbox_exec", "args": {"argv": list(recipe.argv), "cwdRelative": "."}})
    template_sha = command_template_digest(descriptor)
    toolchain_sha, image_digest, recipe_id = "a" * 64, "sha256:" + "b" * 64, uuid7()
    plan_json = asdict(plan)
    plan_sha = sha256_hex(plan_json)
    approval_sha = approved_recipe_digest(
        kind="static-check",
        test_id=None,
        plan_sha256=plan_sha,
        request_sha256=request_sha,
        template_sha256=template_sha,
        toolchain_sha256=toolchain_sha,
        image_digest=image_digest,
    )
    with pytest.raises(ScopeDenied, match="operator-approved"):
        find_operator_approved_ntlint_dry_run(
            dbs["tool_gateway"],
            claim,
            cycle_id=cycle_id,
            snapshot_id=snapshot.id,
            manifest=manifest,
            paths=("a.py",),
            arm="bare",
            toolchain_sha256=toolchain_sha,
            image_digest=image_digest,
        )

    dbs["owner"].one(
        "INSERT INTO agent.execution_recipe_approvals(tenant_id,id,cycle_id,goal_revision,plan_sha256,plan_json,"
        "kind,test_id,request_sha256,template_sha256,recipe_sha256,toolchain_sha256,image_digest,approval_ref)"
        " VALUES (%s,%s,%s,%s,%s,%s,'static-check',NULL,%s,%s,%s,%s,%s,%s) RETURNING id",
        (
            claim.tenant_id,
            recipe_id,
            cycle_id,
            claim.goal_revision,
            plan_sha,
            Jsonb(plan_json),
            request_sha,
            template_sha,
            approval_sha,
            toolchain_sha,
            image_digest,
            "operator-fixture",
        ),
    )
    # The cycle retains its parent SHA after a commit; the approved current
    # snapshot and the cycle's commit, not that parent, identify the target.
    dbs["owner"].one(
        "UPDATE agent.dev_cycles SET cycle_json=jsonb_set(cycle_json,'{scope,base_sha}',to_jsonb(%s::text)) "
        "WHERE tenant_id=%s AND id=%s RETURNING id",
        ("b" * 40, claim.tenant_id, cycle_id),
    )
    found_id, found_recipe = find_operator_approved_ntlint_dry_run(
        dbs["tool_gateway"],
        claim,
        cycle_id=cycle_id,
        snapshot_id=snapshot.id,
        manifest=manifest,
        paths=("a.py",),
        arm="bare",
        toolchain_sha256=toolchain_sha,
        image_digest=image_digest,
    )
    assert found_id == recipe_id and found_recipe == recipe
    with pytest.raises(ScopeDenied, match="operator-approved"):
        find_operator_approved_ntlint_dry_run(
            dbs["tool_gateway"],
            claim,
            cycle_id=cycle_id,
            snapshot_id=snapshot.id,
            manifest=manifest,
            paths=("a.py",),
            arm="file",
            toolchain_sha256=toolchain_sha,
            image_digest=image_digest,
        )
    dbs["owner"].one(
        "UPDATE agent.execution_recipe_approvals SET active=false WHERE tenant_id=%s AND id=%s RETURNING id",
        (claim.tenant_id, recipe_id),
    )
    with pytest.raises(ScopeDenied, match="operator-approved"):
        find_operator_approved_ntlint_dry_run(
            dbs["tool_gateway"],
            claim,
            cycle_id=cycle_id,
            snapshot_id=snapshot.id,
            manifest=manifest,
            paths=("a.py",),
            arm="bare",
            toolchain_sha256=toolchain_sha,
            image_digest=image_digest,
        )
    with pytest.raises(control.ControlError):
        find_operator_approved_ntlint_dry_run(
            dbs["tool_gateway"],
            replace(claim, lease_epoch=claim.lease_epoch + 1),
            cycle_id=cycle_id,
            snapshot_id=snapshot.id,
            manifest=manifest,
            paths=("a.py",),
            arm="bare",
            toolchain_sha256=toolchain_sha,
            image_digest=image_digest,
        )
