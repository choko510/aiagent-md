"""Owner-scoped Gateway contract for the optional product dry-run service."""

from __future__ import annotations

import asyncio
import io
import time

import pytest
from aiagent_development.contracts import CommitEvidence, Cycle, Phase, ProjectScope, RunFence, TaskPlan
from aiagent_development.pg_store import PostgresCycleStore
from aiagent_development.store import PostgresDevStore
from aiagent_development.workspace_authority import register_verified_snapshot
from aiagent_domain import uuid7
from aiagent_domain.rpcwire import RpcError
from aiagent_gateways.tool_gateway import ToolGateway
from test_verified_workspace_pg import verified_setup as _verified_setup  # noqa: F401

pytestmark = pytest.mark.pg


def _committed_cycle(dbs, verified_setup):
    claim, binding_id, manifest, proof, receipt, wire, parent = verified_setup
    snapshot = register_verified_snapshot(
        dbs["tool_gateway"],
        claim,
        binding_id,
        manifest,
        proof,
        receipt,
        io.BytesIO(wire),
        parent,
        deadline=time.monotonic() + 10,
    )
    project_id, cycle_id = "ntlint-project", "ntlint-cycle"
    PostgresDevStore(dbs["api"]).create_project(
        tenant_id=claim.tenant_id,
        owner_user_id=claim.owner_user_id,
        workspace_id=snapshot.workspace_id,
        project_id=project_id,
        name="fixture",
        repository="fixture/repo",
        default_branch="main",
        framework="python",
        repository_binding_id=binding_id,
    )
    scope = ProjectScope(
        claim.tenant_id,
        claim.owner_user_id,
        project_id,
        snapshot.workspace_id,
        "fixture/repo",
        "feature",
        snapshot.commit,
        str(snapshot.revision),
    )
    fence = RunFence(
        claim.task_id, claim.run_id, claim.goal_revision, claim.lease_epoch, claim.restore_incarnation, claim.worker_ref
    )
    PostgresCycleStore(dbs["tool_gateway"]).create(
        Cycle(
            cycle_id,
            scope,
            fence,
            Phase.COMMITTED,
            "fixture change",
            plan=TaskPlan("plan", "change", ("unit",), claim.goal_revision),
            commit=CommitEvidence("b" * 40, snapshot.commit, "c" * 64, "artifact", "receipt"),
        )
    )
    return claim, project_id, cycle_id, snapshot


def test_dry_run_gateway_revalidates_cycle_snapshot_and_fails_closed_when_unconfigured(dbs, request):
    setup = request.getfixturevalue("_verified_setup")
    claim, project_id, cycle_id, snapshot = _committed_cycle(dbs, setup)
    gateway = ToolGateway(dbs["tool_gateway"], {})
    args = dict(
        tenant_id=claim.tenant_id,
        owner_user_id=claim.owner_user_id,
        workspace_id=snapshot.workspace_id,
        project_id=project_id,
        cycle_id=cycle_id,
    )
    with pytest.raises(RpcError, match="NTLINT_RUNNER_UNAVAILABLE"):
        asyncio.run(gateway.ntlint_dry_run_candidates(**args))
    with pytest.raises(RpcError, match="NTLINT_RUNNER_UNAVAILABLE"):
        asyncio.run(gateway.run_ntlint_dry_run(**args, paths=["a.py"], arm="bare"))
    with pytest.raises(RpcError, match="NTLINT_RUNNER_UNAVAILABLE"):
        asyncio.run(gateway.ntlint_dry_run_history(**args))
    with pytest.raises(RpcError, match="BAD_REQUEST"):
        asyncio.run(gateway.run_ntlint_dry_run(**args, paths=["../secret.py"], arm="bare"))
    with pytest.raises(RpcError, match="NOT_FOUND"):
        asyncio.run(gateway.ntlint_dry_run_candidates(**{**args, "owner_user_id": uuid7()}))


def test_configured_service_gets_only_rehydrated_snapshot_scope(dbs, request):
    setup = request.getfixturevalue("_verified_setup")
    claim, project_id, cycle_id, snapshot = _committed_cycle(dbs, setup)

    class Runner:
        async def candidates(self, scope):
            assert scope["commitSha"] == snapshot.commit
            return {
                "status": "AVAILABLE",
                "commitSha": scope["commitSha"],
                "files": [{"path": "a.py", "language": "python"}],
            }

        async def run(self, scope, paths, arm):
            assert scope["snapshotId"] == snapshot.id and paths == ("a.py",) and arm == "bare"
            return {"status": "NO_TESTS", "commitSha": scope["commitSha"], "paths": list(paths)}

        async def history(self, scope):
            return {"commitSha": scope["commitSha"], "items": []}

    gateway = ToolGateway(dbs["tool_gateway"], {}, ntlint_dry_run_service=Runner())
    args = dict(
        tenant_id=claim.tenant_id,
        owner_user_id=claim.owner_user_id,
        workspace_id=snapshot.workspace_id,
        project_id=project_id,
        cycle_id=cycle_id,
    )
    assert asyncio.run(gateway.ntlint_dry_run_candidates(**args))["files"][0]["path"] == "a.py"
    result = asyncio.run(gateway.run_ntlint_dry_run(**args, paths=["a.py"], arm="bare"))
    assert result["status"] == "NO_TESTS"
    assert asyncio.run(gateway.ntlint_dry_run_history(**args))["items"] == []


def test_development_api_ntlint_routes_are_owner_scoped_and_fail_closed(api, dbs, pg, tenant, request):
    from aiagent_core import admin

    setup = request.getfixturevalue("_verified_setup")
    _, project_id, cycle_id, _snapshot = _committed_cycle(dbs, setup)
    headers = {"Authorization": f"Bearer {tenant['token']}"}
    base = f"/v1/development/projects/{project_id}/cycles/{cycle_id}/ntlint"

    candidates = api.get(f"{base}/candidates", headers=headers)
    history = api.get(f"{base}/history", headers=headers)
    run = api.post(f"{base}/dry-run", headers=headers, json={"paths": ["a.py"], "arm": "bare"})
    assert candidates.status_code == history.status_code == run.status_code == 503
    assert candidates.json()["detail"]["error"] == "TOOL_GATEWAY_RPC_UNAVAILABLE"
    assert run.json()["detail"]["error"] == "TOOL_GATEWAY_RPC_UNAVAILABLE"

    invalid = api.post(f"{base}/dry-run", headers=headers, json={"paths": ["../secret.py"], "arm": "bare"})
    assert invalid.status_code == 422 and invalid.json()["detail"]["error"] == "INVALID_NTLINT_REQUEST"

    other = admin.provision_tenant(pg.owner)
    foreign = api.get(
        f"/v1/development/projects/{project_id}/cycles/{cycle_id}/ntlint/candidates",
        headers={"Authorization": f"Bearer {other['token']}"},
    )
    assert foreign.status_code == 404
