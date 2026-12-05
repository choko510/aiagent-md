"""Resolve only existing operator-approved fixed ntlint recipes."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiagent_core import control
from aiagent_development.code_intelligence.projection import projection_manifest_digest
from aiagent_development.contracts import ScopeDenied
from aiagent_development.ntlint_recipe import ntlint_dry_run_recipe
from aiagent_domain.rpcwire import RpcError
from aiagent_gateways.development_authorization import find_operator_approved_ntlint_dry_run
from aiagent_gateways.ntlint_configured_runtime import ConfiguredNtlintRuntime, NtlintRuntimeConfig
from aiagent_gateways.ntlint_operator_approval import (
    preview_ntlint_dry_run_approval,
    record_ntlint_dry_run_approval,
)
from psycopg.errors import CheckViolation, InsufficientPrivilege
from psycopg.types.json import Jsonb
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
    with dbs["tool_gateway"].tx(tenant=claim.tenant_id) as c:
        saved_scope = c.execute(
            "SELECT ntlint_paths_json,ntlint_arm FROM agent.execution_recipe_approvals WHERE tenant_id=%s AND id=%s",
            (claim.tenant_id, recipe_id),
        ).fetchone()
    assert saved_scope["ntlint_paths_json"] == ["a.py"] and saved_scope["ntlint_arm"] == "bare"
    with pytest.raises(CheckViolation, match="INVALID_RECIPE_UPDATE"):
        dbs["ops"].one(
            "UPDATE agent.execution_recipe_approvals SET ntlint_paths_json=%s "
            "WHERE tenant_id=%s AND id=%s RETURNING id",
            (Jsonb(["other.py"]), claim.tenant_id, recipe_id),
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


def test_approved_scope_candidates_and_user_request_recheck_exact_metadata(dbs, request, monkeypatch, tmp_path):
    setup = request.getfixturevalue("_verified_setup")
    claim, project_id, cycle_id, snapshot = _committed_cycle(dbs, setup)
    _, _, manifest, _, _, _, _ = setup
    toolchain_sha, image_digest = "a" * 64, "sha256:" + "b" * 64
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
    settings = NtlintRuntimeConfig(
        git_endpoint="unix:/tmp/ntlint-git.sock",
        git_rpc_key=b"a" * 32,
        git_grant_key=b"b" * 32,
        git_transfer_key=b"c" * 32,
        supervisor_endpoint="unix:/tmp/ntlint-supervisor.sock",
        supervisor_rpc_key=b"d" * 32,
        ticket_key=b"e" * 32,
        grant_key=b"f" * 32,
        receipt_key=b"g" * 32,
        private_parent=Path(tmp_path).resolve(),
        toolchain_sha256=toolchain_sha,
        image_digest=image_digest,
    )
    runtime = ConfiguredNtlintRuntime(dbs["tool_gateway"], settings)

    def source(_scope, _claim, recipe):
        return SimpleNamespace(
            manifest=manifest,
            allowed_paths=tuple(recipe.argv[4:-5]),
            allowed_arm=recipe.argv[-3],
        )

    monkeypatch.setattr(runtime, "_source", source)
    scope = {
        "tenantId": claim.tenant_id,
        "ownerUserId": claim.owner_user_id,
        "workspaceId": snapshot.workspace_id,
        "projectId": project_id,
        "cycleId": cycle_id,
        "taskId": claim.task_id,
        "runId": claim.run_id,
        "snapshotId": snapshot.id,
        "manifestSha256": projection_manifest_digest(manifest),
        "commitSha": snapshot.commit,
        "branch": "feature",
    }

    candidates = runtime.approved_scope_candidates(scope)
    assert candidates == {
        "status": "AVAILABLE",
        "commitSha": snapshot.commit,
        "recipeId": recipe_id,
        "files": [{"path": "a.py", "language": "python"}],
        "approvedArm": "bare",
    }
    execution = runtime.execution_for_user_request(scope, ("a.py",), "bare")
    assert execution.recipe.argv[4:-5] == ("a.py",)
    assert execution.recipe.argv[-3] == "bare"
    assert execution.recipe_id == recipe_id
    with pytest.raises(RpcError, match="NTLINT_CANDIDATES_UNAVAILABLE"):
        runtime.approved_scope_candidates({**scope, "ownerUserId": "different-owner"})
    with pytest.raises(RpcError, match="NTLINT_CANDIDATES_UNAVAILABLE"):
        runtime.approved_scope_candidates({**scope, "manifestSha256": "0" * 64})
    with pytest.raises(RpcError, match="NTLINT_CANDIDATES_UNAVAILABLE"):
        runtime.approved_scope_candidates({**scope, "commitSha": "0" * 40})
    with pytest.raises(RpcError, match="NTLINT_CANDIDATES_UNAVAILABLE"):
        runtime.execution_for_user_request(scope, ("other.py",), "bare")

    second_preview = preview_ntlint_dry_run_approval(
        dbs["ops"],
        tenant_id=claim.tenant_id,
        cycle_id=cycle_id,
        paths=("a.py",),
        arm="file",
        toolchain_sha256=toolchain_sha,
        image_digest=image_digest,
    )
    _, second_created = record_ntlint_dry_run_approval(
        dbs["ops"], second_preview, operator="fixture-operator", approval_ref="fixture-approval-file"
    )
    assert second_created
    with pytest.raises(RpcError, match="NTLINT_CANDIDATES_UNAVAILABLE"):
        runtime.approved_scope_candidates(scope)
    file_execution = runtime.execution_for_user_request(scope, ("a.py",), "file")
    assert file_execution.recipe.argv[-3] == "file"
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
