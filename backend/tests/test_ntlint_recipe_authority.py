"""Resolve only existing operator-approved fixed ntlint recipes."""

from __future__ import annotations

from dataclasses import replace

import pytest
from aiagent_core import control
from aiagent_development.contracts import ScopeDenied
from aiagent_development.ntlint_recipe import ntlint_dry_run_recipe
from aiagent_gateways.development_authorization import find_operator_approved_ntlint_dry_run
from aiagent_gateways.ntlint_operator_approval import (
    preview_ntlint_dry_run_approval,
    record_ntlint_dry_run_approval,
)
from psycopg.errors import InsufficientPrivilege
from test_ntlint_dry_run_gateway import _committed_cycle
from test_verified_workspace_pg import verified_setup as _verified_setup  # noqa: F401

pytestmark = pytest.mark.pg


def test_dry_run_recipe_lookup_requires_an_existing_exact_operator_approval(dbs, request):
    setup = request.getfixturevalue("_verified_setup")
    claim, project_id, cycle_id, snapshot = _committed_cycle(dbs, setup)
    _, _, manifest, _, _, _, _ = setup
    recipe = ntlint_dry_run_recipe(manifest, ("a.py",), arm="bare")
    toolchain_sha, image_digest = "a" * 64, "sha256:" + "b" * 64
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

    with pytest.raises(InsufficientPrivilege):
        dbs["api"].one(
            "INSERT INTO agent.execution_recipe_approvals(tenant_id) VALUES (%s) RETURNING tenant_id",
            (claim.tenant_id,),
        )
    preview = preview_ntlint_dry_run_approval(
        dbs["ops"],
        tenant_id=claim.tenant_id,
        cycle_id=cycle_id,
        paths=("a.py",),
        arm="bare",
        toolchain_sha256=toolchain_sha,
        image_digest=image_digest,
    )
    recipe_id, created = record_ntlint_dry_run_approval(
        dbs["ops"], preview, operator="fixture-operator", approval_ref="fixture-approval"
    )
    assert created
    same_recipe_id, created_again = record_ntlint_dry_run_approval(
        dbs["ops"], preview, operator="fixture-operator", approval_ref="fixture-approval"
    )
    assert same_recipe_id == recipe_id and not created_again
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
