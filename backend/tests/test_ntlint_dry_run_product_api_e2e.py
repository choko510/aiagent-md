"""API TestClient -> ToolGateway ledger -> AuthorizedCommandExecutor -> real CLI fixture."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from aiagent_core import control
from aiagent_development.contracts import CommitEvidence, Cycle, Phase, ProjectScope, TaskPlan
from aiagent_development.git_commit_worker import IsolatedGitCommitWorker
from aiagent_development.pg_store import PostgresCycleStore
from aiagent_development.store import PostgresDevStore
from aiagent_domain import is_uuid7, uuid7
from aiagent_gateways.ntlint_configured_runtime import configured_ntlint_runtime
from aiagent_gateways.ntlint_dry_run_service import NtlintDryRunServiceAdapter
from aiagent_gateways.tool_gateway import ToolGateway
from aiagent_sandbox.command_execution import command_registration_factory
from aiagent_sandbox.git_operation_journal import GitOperationJournal
from aiagent_sandbox.git_worker_rpc import GitWorkerAuthority, GitWorkerService, build_git_worker_server
from aiagent_sandbox.source_rpc import SourceSessions
from aiagent_sandbox.supervisor import Limits, Supervisor, serve
from fastapi.testclient import TestClient
from test_verified_workspace_pg import verified_setup as _verified_setup  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.name != "posix" or os.environ.get("AIAGENT_NTLINT_PRODUCT_API_E2E") != "1",
    reason="requires opt-in disposable PostgreSQL and privileged Linux Supervisor fixture",
)


@pytest.mark.parametrize("dispatch_order", ["ui-first", "agent-first"])
def test_api_dry_run_dispatches_canonical_approved_recipe_to_real_cli(
    dbs, pg, request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dispatch_order: str
) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_NTLINT_ARTIFACT_E2E", "1")
    tenant = request.getfixturevalue("tenant")
    claim, binding_id, old_manifest, proof, source_receipt, wire, parent = request.getfixturevalue("_verified_setup")
    from aiagent_development.workspace_authority import register_verified_snapshot

    manifest = old_manifest
    git = shutil.which("git")
    assert git is not None
    subprocess.run([git, "-C", str(tmp_path / "repo"), "branch", "-m", "feature"], check=True, capture_output=True)
    dbs["owner"].one(
        "UPDATE agent.repository_bindings SET approved_branch='feature',generation=generation+1 "
        "WHERE tenant_id=%s AND id=%s RETURNING id",
        (claim.tenant_id, binding_id),
    )
    snapshot = register_verified_snapshot(
        dbs["tool_gateway"],
        claim,
        binding_id,
        manifest,
        proof,
        source_receipt,
        io.BytesIO(wire),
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
    from aiagent_gateways.ntlint_operator_approval import (
        preview_ntlint_dry_run_approval,
        record_ntlint_dry_run_approval,
    )

    toolchain = __import__(
        "aiagent_development.ntlint_toolchain", fromlist=["measure_ntlint_toolchain"]
    ).measure_ntlint_toolchain()
    image = "sha256:" + "c" * 64
    preview = preview_ntlint_dry_run_approval(
        dbs["ops"],
        tenant_id=claim.tenant_id,
        cycle_id=cycle_id,
        paths=("a.py",),
        arm="bare",
        toolchain_sha256=toolchain,
        image_digest=image,
    )
    recipe_id, created = record_ntlint_dry_run_approval(
        dbs["ops"], preview, operator="test-operator", approval_ref="fixture-approval"
    )
    assert created
    args = preview.args
    tool_call_id = uuid7()
    unapproved_args = dict(args)
    unapproved_recipe = __import__(
        "aiagent_development.ntlint_recipe", fromlist=["ntlint_dry_run_recipe_for_snapshot"]
    ).ntlint_dry_run_recipe_for_snapshot(preview.manifest_sha256, ("a.py",), arm="file")
    unapproved_args["argv"] = list(unapproved_recipe.argv)
    unapproved_call_id = uuid7()
    wrong_owner_call_id = uuid7()
    assert len({tool_call_id, unapproved_call_id, wrong_owner_call_id}) == 3
    with dbs["model_gateway"].tx(tenant=claim.tenant_id) as connection:
        control.append_head(
            connection,
            claim,
            "assistant",
            {
                "kind": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": tool_call_id, "name": "sandbox_exec", "args": args},
                    {"id": unapproved_call_id, "name": "sandbox_exec", "args": unapproved_args},
                    {"id": wrong_owner_call_id, "name": "sandbox_exec", "args": unapproved_args},
                ],
            },
            writer="test",
            request_key=hashlib.sha256(tool_call_id.encode()).hexdigest(),
        )
    capture_key, ticket_key, grant_key, rpc_key = b"c" * 32, b"t" * 32, b"g" * 32, b"r" * 32
    temporary_root = tempfile.TemporaryDirectory(prefix="ntlint-product-e2e-", dir="/tmp")
    root = Path(temporary_root.name)
    os.chown(root, -1, 20001)
    root.chmod(0o710)
    source, output, gateway_parent = root / "source", root / "output", root / "gateway-private"
    source.mkdir(mode=0o700)
    output.mkdir(mode=0o700)
    gateway_parent.mkdir(mode=0o700)
    journal_dir = root / "journal"
    journal_dir.mkdir(mode=0o700)
    journal = GitOperationJournal(journal_dir, b"j" * 32)
    git_worker = GitWorkerService(
        IsolatedGitCommitWorker((tmp_path / "repo").resolve(), Path(git).resolve(), "feature"),
        journal,
        tenant=claim.tenant_id,
        binding=binding_id,
        branch="feature",
        grant_key=b"q" * 32,
        transfer_key=b"u" * 32,
        result_key=b"v" * 32,
        worker_id="source-fixture",
        authority=GitWorkerAuthority(5),
    )
    for name, value in {
        "AIAGENT_NTLINT_DRY_RUN_ENABLED": "1",
        "AIAGENT_NTLINT_GIT_WORKER_ENDPOINT": "unix:" + str(root / "git-worker.sock"),
        "AIAGENT_NTLINT_GIT_RPC_KEY": (b"p" * 32).hex(),
        "AIAGENT_NTLINT_GIT_GRANT_KEY": (b"q" * 32).hex(),
        "AIAGENT_NTLINT_GIT_TRANSFER_KEY": (b"u" * 32).hex(),
        "AIAGENT_SANDBOX_ENDPOINT": "unix:" + str(root / "ntlint-supervisor.sock"),
        "AIAGENT_SANDBOX_RPC_KEY": rpc_key.hex(),
        "AIAGENT_SANDBOX_SOURCE_TICKET_KEY": ticket_key.hex(),
        "AIAGENT_SANDBOX_GRANT_KEY": grant_key.hex(),
        "AIAGENT_SANDBOX_CAPTURE_KEY": capture_key.hex(),
        "AIAGENT_NTLINT_CAPTURE_ROOT": str(gateway_parent),
        "AIAGENT_NTLINT_TOOLCHAIN_SHA256": toolchain,
        "AIAGENT_NTLINT_IMAGE_DIGEST": image,
    }.items():
        monkeypatch.setenv(name, value)
    runtime = configured_ntlint_runtime(dbs["tool_gateway"])
    assert runtime is not None
    service = NtlintDryRunServiceAdapter(runtime)
    gateway = ToolGateway(dbs["tool_gateway"], {}, ntlint_dry_run_service=service)
    service.bind_gateway(gateway)
    wrong_owner = replace(claim, owner_user_id=uuid7())
    denied_other_owner = asyncio.run(gateway.submit(wrong_owner, wrong_owner_call_id, "sandbox_exec", unapproved_args))
    assert denied_other_owner["status"] == "DENIED"
    denied_unapproved = asyncio.run(gateway.submit(claim, unapproved_call_id, "sandbox_exec", unapproved_args))
    assert denied_unapproved["status"] == "DENIED"
    with dbs["model_gateway"].conn() as connection:
        assert control.find_tool(connection, claim.tenant_id, claim.run_id, tool_call_id) is None
    assert (
        dbs["owner"].one(
            "SELECT count(*) AS count FROM agent.execution_instances WHERE tenant_id=%s AND run_id=%s",
            (claim.tenant_id, claim.run_id),
        )["count"]
        == 0
    )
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
            source_server = build_git_worker_server(
                "unix:" + str(root / "git-worker.sock"),
                b"p" * 32,
                git_worker,
                allowed_uid=20001,
                enable_source_projection=True,
            )
            # The disposable test container runs the API/Gateway as root so it
            # can also host the privileged Supervisor. Production uses a
            # separately provisioned non-root peer identity.
            source_server.allowed_uids["tool_gateway"] = {os.getuid()}
            await source_server.start()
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
            await source_server.close()

        asyncio.run(run_server())

    thread = threading.Thread(target=serve_fixture, daemon=True)
    thread.start()
    assert server_ready.wait(5)
    if dispatch_order == "agent-first":
        normal_submit = asyncio.run(gateway.submit(claim, tool_call_id, "sandbox_exec", args))
        assert normal_submit["status"] == "CONFIRMED", normal_submit
        assert normal_submit["result"]["kind"] == "static-check"
    from aiagent_api.app import create_app

    try:
        with TestClient(create_app(dbs["api"], tool_gateway=gateway)) as client:
            base = f"/v1/development/projects/{project_id}/cycles/{cycle_id}/ntlint"
            candidates = client.get(f"{base}/candidates", headers={"Authorization": f"Bearer {tenant['token']}"})
            assert candidates.status_code == 200 and candidates.json()["files"][0]["path"] == "a.py"
            assert candidates.json()["approvedArm"] == "bare"
            history_before_ui_run = client.get(
                f"{base}/history", headers={"Authorization": f"Bearer {tenant['token']}"}
            )
            assert history_before_ui_run.status_code == 200
            assert len(history_before_ui_run.json()["items"]) == (1 if dispatch_order == "agent-first" else 0)
            response = client.post(
                f"{base}/dry-run",
                headers={"Authorization": f"Bearer {tenant['token']}"},
                json={"paths": ["a.py"], "arm": "bare"},
            )
            assert response.status_code == 200, response.text
            if dispatch_order == "ui-first":
                normal_submit = asyncio.run(gateway.submit(claim, tool_call_id, "sandbox_exec", args))
                assert normal_submit["status"] == "CONFIRMED"
                assert normal_submit["result"]["executionId"] == response.json()["executionId"]
            expired_call_id = uuid7()
            with dbs["model_gateway"].tx(tenant=claim.tenant_id) as connection:
                control.append_head(
                    connection,
                    claim,
                    "assistant",
                    {
                        "kind": "assistant",
                        "content": "",
                        "tool_calls": [{"id": expired_call_id, "name": "sandbox_exec", "args": args}],
                    },
                    writer="test",
                    request_key=hashlib.sha256(expired_call_id.encode()).hexdigest(),
                )
            history = client.get(f"{base}/history", headers={"Authorization": f"Bearer {tenant['token']}"})
            assert history.status_code == 200 and len(history.json()["items"]) == 1
            finished = dbs["owner"].one(
                "SELECT state FROM agent.execution_instances WHERE tenant_id=%s AND id=%s",
                (claim.tenant_id, response.json()["executionId"]),
            )
            assert finished["state"] == "FINISHED"
            dbs["owner"].one(
                "UPDATE agent.runs SET lease_expires_at=clock_timestamp()-interval '1 second' "
                "WHERE tenant_id=%s AND id=%s RETURNING id",
                (claim.tenant_id, claim.run_id),
            )
            denied_expired = asyncio.run(gateway.submit(claim, expired_call_id, "sandbox_exec", args))
            assert denied_expired["status"] == "DENIED"
            assert (
                dbs["owner"].one(
                    "SELECT count(*) AS count FROM agent.execution_instances WHERE tenant_id=%s AND run_id=%s",
                    (claim.tenant_id, claim.run_id),
                )["count"]
                == 1
            )
            history_after_lease = client.get(f"{base}/history", headers={"Authorization": f"Bearer {tenant['token']}"})
            assert history_after_lease.status_code == 200
            assert history_after_lease.json()["items"] == history.json()["items"]
            dbs["owner"].one(
                "UPDATE agent.execution_instances SET state='REVOKED' WHERE tenant_id=%s AND id=%s RETURNING id",
                (claim.tenant_id, response.json()["executionId"]),
            )
            revoked_history = client.get(f"{base}/history", headers={"Authorization": f"Bearer {tenant['token']}"})
            assert revoked_history.status_code == 200 and revoked_history.json()["items"] == []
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
        assert execution["state"] == "REVOKED"
    finally:
        server_stop.set()
        thread.join(timeout=5)
        journal.close()
        temporary_root.cleanup()
