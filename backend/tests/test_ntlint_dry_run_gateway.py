"""Owner-scoped Gateway contract for the optional product dry-run service."""

from __future__ import annotations

import asyncio
import io
import time
from typing import Any

import pytest
from aiagent_core import control
from aiagent_development.code_intelligence.indexer_recipe import approved_recipe_digest
from aiagent_development.contracts import CommitEvidence, Cycle, Phase, ProjectScope, RunFence, TaskPlan
from aiagent_development.ntlint_recipe import ntlint_dry_run_recipe
from aiagent_development.pg_store import PostgresCycleStore
from aiagent_development.store import PostgresDevStore
from aiagent_development.workspace_authority import register_verified_snapshot
from aiagent_domain import sha256_hex, uuid7
from aiagent_domain.rpcwire import RpcError
from aiagent_domain.tools import TOOLS
from aiagent_gateways.command_dispatch import AuthorizedCommandExecutor
from aiagent_gateways.tool_gateway import ToolGateway
from aiagent_sandbox.command_authority import command_template_digest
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


def _commit_preapproved_ntlint_proposal(dbs, claim, project_id, cycle_id, snapshot, manifest):
    from psycopg.types.json import Jsonb

    paths = ("a.py",)
    recipe = ntlint_dry_run_recipe(manifest, paths, arm="bare")
    args = {"argv": list(recipe.argv), "cwdRelative": "."}
    request_sha = sha256_hex({"tool": "sandbox_exec", "args": args})
    plan = {"plan_ref": "plan", "change_request_ref": "change", "required_tests": ["unit"], "goal_revision": 1}
    plan_sha = sha256_hex(plan)
    descriptor = {"kind": "static-check", "test_id": None, **args}
    template_sha = command_template_digest(descriptor)
    toolchain_sha = "b" * 64
    image_digest = "sha256:" + "c" * 64
    recipe_sha = approved_recipe_digest(
        kind="static-check",
        test_id=None,
        plan_sha256=plan_sha,
        request_sha256=request_sha,
        template_sha256=template_sha,
        toolchain_sha256=toolchain_sha,
        image_digest=image_digest,
    )
    recipe_id = uuid7()
    dbs["owner"].one(
        "INSERT INTO agent.execution_recipe_approvals(tenant_id,id,cycle_id,goal_revision,plan_sha256,plan_json,kind,test_id,"
        "request_sha256,template_sha256,recipe_sha256,toolchain_sha256,image_digest,approval_ref)"
        " VALUES (%s,%s,%s,%s,%s,%s,'static-check',NULL,%s,%s,%s,%s,%s,%s) RETURNING id",
        (
            claim.tenant_id,
            recipe_id,
            cycle_id,
            claim.goal_revision,
            plan_sha,
            Jsonb(plan),
            request_sha,
            template_sha,
            recipe_sha,
            toolchain_sha,
            image_digest,
            "operator-fixture",
        ),
    )
    tool_call_id = "ntlint-call"
    with dbs["owner"].tx(tenant=claim.tenant_id) as connection:
        control.append_head(
            connection,
            claim,
            "assistant",
            {
                "kind": "assistant",
                "content": "",
                "tool_calls": [{"id": tool_call_id, "name": "sandbox_exec", "args": args}],
            },
            writer="fixture-runtime",
            request_key=sha256_hex({"fixture": "ntlint-proposal"}),
        )
    return recipe_id, recipe, args, tool_call_id


def test_gateway_dispatch_uses_only_exact_committed_proposal_and_scoped_executor(dbs, request, monkeypatch):
    setup = request.getfixturevalue("_verified_setup")
    claim, project_id, cycle_id, snapshot = _committed_cycle(dbs, setup)
    _, _, manifest, proof, receipt, _, parent = setup
    recipe_id, recipe, args, call_id = _commit_preapproved_ntlint_proposal(
        dbs, claim, project_id, cycle_id, snapshot, manifest
    )

    class SyntheticAuthorizedExecutor(AuthorizedCommandExecutor):
        async def execute(self, effect_key, submitted_args, permit):
            assert self.context[effect_key]["intent_id"]
            assert submitted_args == args and permit is None
            return {"toolAttemptId": self.context[effect_key]["attempt_id"], "receipt": "fixture:dry-run"}

    lifecycle = object()
    executor = SyntheticAuthorizedExecutor(
        dbs["tool_gateway"],
        claim,
        snapshot.id,
        recipe_id,
        lifecycle,
        manifest,
        receipt,
        proof,
        (),
        "unix:/unused",
        b"r" * 32,
        b"t" * 32,
        b"g" * 32,
        b"c" * 32,
        parent,
        ntlint_dry_run=recipe,
    )
    gateway = ToolGateway(dbs["tool_gateway"], {})
    result = asyncio.run(
        gateway.dispatch_approved_ntlint_dry_run(
            tenant_id=claim.tenant_id,
            owner_user_id=claim.owner_user_id,
            workspace_id=snapshot.workspace_id,
            project_id=project_id,
            cycle_id=cycle_id,
            paths=("a.py",),
            arm="bare",
            expected_args=args,
            command_executor=executor,
        )
    )
    assert result["status"] == "CONFIRMED" and result["result"]["receipt"] == "fixture:dry-run"
    assert gateway._executor_for(TOOLS["sandbox_exec"]) is None

    async def fail_submit(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        assert gateway._executor_for(TOOLS["sandbox_exec"]) is executor
        raise RuntimeError("dispatch fixture failure")

    monkeypatch.setattr(gateway, "submit", fail_submit)
    with pytest.raises(RuntimeError, match="dispatch fixture failure"):
        asyncio.run(
            gateway.dispatch_approved_ntlint_dry_run(
                tenant_id=claim.tenant_id,
                owner_user_id=claim.owner_user_id,
                workspace_id=snapshot.workspace_id,
                project_id=project_id,
                cycle_id=cycle_id,
                paths=("a.py",),
                arm="bare",
                expected_args=args,
                command_executor=executor,
            )
        )
    assert gateway._executor_for(TOOLS["sandbox_exec"]) is None
    with pytest.raises(RpcError, match="NTLINT_EXECUTOR_UNAVAILABLE"):
        asyncio.run(
            gateway.dispatch_approved_ntlint_dry_run(
                tenant_id=claim.tenant_id,
                owner_user_id=claim.owner_user_id,
                workspace_id=snapshot.workspace_id,
                project_id=project_id,
                cycle_id=cycle_id,
                paths=("a.py",),
                arm="bare",
                expected_args=args,
                command_executor=AuthorizedCommandExecutor(
                    dbs["tool_gateway"],
                    claim,
                    snapshot.id,
                    recipe_id,
                    lifecycle,
                    manifest,
                    receipt,
                    proof,
                    (),
                    "unix:/unused",
                    b"r" * 32,
                    b"t" * 32,
                    b"g" * 32,
                    b"c" * 32,
                    parent,
                    ntlint_dry_run=ntlint_dry_run_recipe(manifest, ("a.py",), arm="file"),
                ),
            )
        )
    dbs["owner"].one(
        "UPDATE agent.runs SET lease_expires_at=clock_timestamp()-interval '1 second' "
        "WHERE tenant_id=%s AND id=%s RETURNING id",
        (claim.tenant_id, claim.run_id),
    )
    with pytest.raises(RpcError, match="NTLINT_RUN_CLAIM_UNAVAILABLE"):
        asyncio.run(
            gateway.dispatch_approved_ntlint_dry_run(
                tenant_id=claim.tenant_id,
                owner_user_id=claim.owner_user_id,
                workspace_id=snapshot.workspace_id,
                project_id=project_id,
                cycle_id=cycle_id,
                paths=("a.py",),
                arm="bare",
                expected_args=args,
                command_executor=executor,
            )
        )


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
