"""API TestClient -> ToolGateway ledger -> AuthorizedCommandExecutor -> real CLI fixture."""

from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
import threading
import time
from dataclasses import asdict
from pathlib import Path

import pytest
from aiagent_core import control
from aiagent_development.code_intelligence.indexer_recipe import approved_recipe_digest
from aiagent_development.code_intelligence.projection import projection_manifest_digest
from aiagent_development.contracts import CommitEvidence, Cycle, Phase, ProjectScope, TaskPlan
from aiagent_development.ntlint_recipe import ntlint_dry_run_recipe
from aiagent_development.pg_store import PostgresCycleStore
from aiagent_development.store import PostgresDevStore
from aiagent_domain import is_uuid7, sha256_hex, uuid7
from aiagent_gateways.development_authorization import find_operator_approved_ntlint_dry_run
from aiagent_gateways.execution_capture_proof import HmacCaptureVerifier
from aiagent_gateways.execution_lifecycle import ExecutionLifecycle
from aiagent_gateways.ntlint_dry_run_service import (
    NtlintDryRunExecution,
    NtlintDryRunProjection,
    NtlintDryRunServiceAdapter,
)
from aiagent_gateways.tool_gateway import ToolGateway
from aiagent_sandbox.command_authority import command_template_digest
from aiagent_sandbox.command_execution import command_registration_factory
from aiagent_sandbox.source_rpc import SourceSessions
from aiagent_sandbox.supervisor import Limits, Supervisor, serve
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from test_verified_workspace_pg import verified_setup as _verified_setup  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.name != "posix" or os.environ.get("AIAGENT_NTLINT_PRODUCT_API_E2E") != "1",
    reason="requires opt-in disposable PostgreSQL and privileged Linux Supervisor fixture",
)


def test_api_dry_run_dispatches_canonical_approved_recipe_to_real_cli(
    dbs, pg, request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_NTLINT_ARTIFACT_E2E", "1")
    tenant = request.getfixturevalue("tenant")
    claim, binding_id, old_manifest, proof, source_receipt, wire, parent = request.getfixturevalue("_verified_setup")
    from aiagent_development.workspace_authority import register_verified_snapshot

    manifest = old_manifest
    snapshot = register_verified_snapshot(
        dbs["tool_gateway"],
        claim,
        binding_id,
        manifest,
        proof,
        source_receipt,
        __import__("io").BytesIO(wire),
        parent,
        deadline=time.monotonic() + 10,
    )
    project_id, cycle_id = "ntlint-product", "ntlint-product-cycle"
    PostgresDevStore(dbs["api"]).create_project(
        tenant_id=claim.tenant_id,
        owner_user_id=claim.owner_user_id,
        workspace_id=snapshot.workspace_id,
        project_id=project_id,
        name="ntlint product fixture",
        repository="fixture/repo",
        default_branch="feature",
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
    plan = TaskPlan("ntlint-plan", "fixture change", ("unit",), claim.goal_revision)
    cycle = Cycle(
        cycle_id,
        scope,
        __import__("aiagent_development.contracts", fromlist=["RunFence"]).RunFence(
            claim.task_id,
            claim.run_id,
            claim.goal_revision,
            claim.lease_epoch,
            claim.restore_incarnation,
            claim.worker_ref,
        ),
        Phase.COMMITTED,
        "fixture change",
        plan=plan,
        commit=CommitEvidence("d" * 40, snapshot.commit, "e" * 64, "patch-artifact", "commit-receipt"),
    )
    PostgresCycleStore(dbs["tool_gateway"]).create(cycle)
    recipe = ntlint_dry_run_recipe(manifest, ("a.py",), arm="bare")
    args = {"argv": list(recipe.argv), "cwdRelative": "."}
    request_sha = sha256_hex({"tool": "sandbox_exec", "args": args})
    descriptor = {"kind": "static-check", "test_id": None, **args}
    template_sha = command_template_digest(descriptor)
    toolchain = __import__(
        "aiagent_development.ntlint_toolchain", fromlist=["measure_ntlint_toolchain"]
    ).measure_ntlint_toolchain()
    image = "sha256:" + "c" * 64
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
            sha256_hex(asdict(plan)),
            Jsonb(asdict(plan)),
            request_sha,
            template_sha,
            approved_recipe_digest(
                kind="static-check",
                test_id=None,
                plan_sha256=sha256_hex(asdict(plan)),
                request_sha256=request_sha,
                template_sha256=template_sha,
                toolchain_sha256=toolchain,
                image_digest=image,
            ),
            toolchain,
            image,
            "operator-fixture",
        ),
    )
    tool_call_id = uuid7()
    with dbs["model_gateway"].tx(tenant=claim.tenant_id) as connection:
        control.append_head(
            connection,
            claim,
            "assistant",
            {
                "kind": "assistant",
                "content": "",
                "tool_calls": [{"id": tool_call_id, "name": "sandbox_exec", "args": args}],
            },
            writer="test",
            request_key=hashlib.sha256(tool_call_id.encode()).hexdigest(),
        )
    capture_key, ticket_key, grant_key, rpc_key = b"c" * 32, b"t" * 32, b"g" * 32, b"r" * 32
    lifecycle = ExecutionLifecycle(dbs["tool_gateway"], claim, HmacCaptureVerifier(dbs["tool_gateway"], capture_key))
    projection = NtlintDryRunProjection(manifest, source_receipt, proof, (wire,))
    gateway_runtime_scope = {
        "tenantId": claim.tenant_id,
        "ownerUserId": claim.owner_user_id,
        "workspaceId": scope.workspace_id,
        "projectId": project_id,
        "cycleId": cycle_id,
        "taskId": claim.task_id,
        "runId": claim.run_id,
        "commitSha": snapshot.commit,
        "snapshotId": snapshot.id,
        "workspaceRevision": str(snapshot.revision),
        "manifestSha256": projection_manifest_digest(manifest),
        "sourceSha256": source_receipt.sha256,
        "sourceBytes": source_receipt.byte_length,
    }

    class RuntimeFixture:
        def projection(self, checked_scope):
            assert all(checked_scope.get(key) == value for key, value in gateway_runtime_scope.items())
            return projection

        def execution(self, checked_scope, paths, arm):
            assert all(checked_scope.get(key) == value for key, value in gateway_runtime_scope.items())
            assert paths == ("a.py",) and arm == "bare"
            approved_id, approved_recipe = find_operator_approved_ntlint_dry_run(
                dbs["tool_gateway"],
                claim,
                cycle_id=cycle_id,
                snapshot_id=snapshot.id,
                manifest=manifest,
                paths=paths,
                arm=arm,
                toolchain_sha256=toolchain,
                image_digest=image,
            )
            return NtlintDryRunExecution(
                claim,
                snapshot.id,
                approved_id,
                approved_recipe,
                projection,
                capture_key,
                lifecycle,
                "unix:" + str(root / "ntlint-supervisor.sock"),
                rpc_key,
                ticket_key,
                grant_key,
                root / "gateway-private",
                30,
            )

        def history(self, _scope):
            return {"status": "AVAILABLE", "items": []}

    runtime = RuntimeFixture()
    service = NtlintDryRunServiceAdapter(runtime)
    gateway = ToolGateway(dbs["tool_gateway"], {}, ntlint_dry_run_service=service)
    service.bind_gateway(gateway)
    temporary_root = tempfile.TemporaryDirectory(prefix="ntlint-product-e2e-", dir="/tmp")
    root = Path(temporary_root.name)
    os.chown(root, -1, 20001)
    root.chmod(0o710)
    source, output, gateway_parent = root / "source", root / "output", root / "gateway-private"
    source.mkdir(mode=0o700)
    output.mkdir(mode=0o700)
    gateway_parent.mkdir(mode=0o700)
    supervisor = Supervisor(
        root / "cells",
        grant_key,
        limits=Limits(cpu_s=60, memory_bytes=2 * 1024**3, nproc=64),
        require_netns=True,
        cell_uid=20001,
        cell_gid=20001,
    )
    sessions = SourceSessions(
        source,
        ticket_key=ticket_key,
        registration_factory=command_registration_factory(
            supervisor,
            source,
            output,
            capture_key,
            ("/usr/local/bin/node",),
            ntlint_dry_run_dynamic=True,
        ),
    )
    server_ready, server_stop = threading.Event(), threading.Event()

    def serve_fixture():
        async def run_server():
            server = asyncio.create_task(
                serve(
                    supervisor,
                    {"tool_gateway": rpc_key},
                    "unix:" + str(root / "ntlint-supervisor.sock"),
                    source_sessions=sessions,
                )
            )
            for _ in range(500):
                if (root / "ntlint-supervisor.sock").exists():
                    server_ready.set()
                    break
                await asyncio.sleep(0.01)
            while not server_stop.is_set():
                await asyncio.sleep(0.02)
            server.cancel()
            await asyncio.gather(server, return_exceptions=True)

        asyncio.run(run_server())

    thread = threading.Thread(target=serve_fixture, daemon=True)
    thread.start()
    assert server_ready.wait(5)
    from aiagent_api.app import create_app

    try:
        with TestClient(create_app(dbs["api"], tool_gateway=gateway)) as client:
            response = client.post(
                f"/v1/development/projects/{project_id}/cycles/{cycle_id}/ntlint/dry-run",
                headers={"Authorization": f"Bearer {tenant['token']}"},
                json={"paths": ["a.py"], "arm": "bare"},
            )
            assert response.status_code == 200, response.text
        result = response.json()
        assert result["status"] == "ESTIMATED" and result["commitSha"] == snapshot.commit
        assert result["paths"] == ["a.py"] and result["estimate"]["tests"] == 1
        assert is_uuid7(result["executionId"]) and is_uuid7(result["receiptId"])
        ledger = dbs["owner"].one(
            "SELECT status_code,result_json FROM agent.tool_intents WHERE tenant_id=%s AND run_id=%s "
            "AND tool_key='sandbox_exec' ORDER BY created_at DESC LIMIT 1",
            (claim.tenant_id, claim.run_id),
        )
        assert ledger["status_code"] == "CONFIRMED" and ledger["result_json"]["executionId"] == result["executionId"]
        execution = dbs["owner"].one(
            "SELECT state FROM agent.execution_instances WHERE tenant_id=%s AND id=%s",
            (claim.tenant_id, result["executionId"]),
        )
        assert execution["state"] == "FINISHED"
    finally:
        server_stop.set()
        thread.join(timeout=5)
        temporary_root.cleanup()
