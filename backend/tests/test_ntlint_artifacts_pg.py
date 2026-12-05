"""Synthetic signed report through the real encrypted execution Artifact store."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import time
from dataclasses import replace
from pathlib import Path

import pytest
from aiagent_core.control import FencedOut
from aiagent_development.adaptive_testing import AdaptiveTestingGate, AdaptiveTestPlan
from aiagent_development.code_intelligence.git_reader import GitSnapshot
from aiagent_development.code_intelligence.models import AuthorizedSnapshot
from aiagent_development.code_intelligence.projection import prepare_projection
from aiagent_development.code_intelligence.projection_stream import ProjectionEncoder
from aiagent_development.contracts import CommitEvidence, Cycle, Phase, ProjectScope, ReviewVerdict, RunFence, TaskPlan
from aiagent_development.factory import MultiReviewerRunner, ReviewerCheckSpec
from aiagent_development.mock import MemoryCycleStore, MockAuthority, MockGitProvider, MockSandbox
from aiagent_development.ntlint_scan_recipe import ntlint_scan_recipe
from aiagent_development.workflow import DevelopmentWorkflow
from aiagent_gateways.context_keys import KeyRing
from aiagent_gateways.execution_artifacts import ExecutionArtifactError, PostgresExecutionArtifactStore
from aiagent_gateways.execution_capture_proof import HmacCaptureVerifier
from aiagent_gateways.execution_lifecycle import ExecutionLifecycle
from aiagent_gateways.ntlint_artifacts import NtlintArtifactLoader, NtlintArtifactVerifier
from aiagent_sandbox.capture_signing import sign_capture
from aiagent_sandbox.command_authority import issue_command_grant
from aiagent_sandbox.command_receipt import sign_command_receipt
from aiagent_sandbox.grant import verify
from aiagent_sandbox.ntlint_report_artifact import pack_ntlint_report_artifact
from test_verified_workspace_pg import prepared_execution_fixture
from test_verified_workspace_pg import verified_setup as _verified_setup  # noqa: F401

pytestmark = [pytest.mark.pg, pytest.mark.skipif(os.name != "posix", reason="requires POSIX private descriptors")]


def _supervised_mock_scan(
    lifecycle, prepared, ticket, token, grant, binding, descriptor, manifest, receipt, proof, wire, claim, arguments
):
    """Run the pinned CLI through the Provider adapter and a local mock proxy."""
    import asyncio
    import socket
    from concurrent.futures import ThreadPoolExecutor

    from aiagent_development.code_intelligence.projection_stage import cell_source_traversal
    from aiagent_domain.rpcwire import RpcError
    from aiagent_gateways.execution_watch import pulse_source_authority
    from aiagent_gateways.ntlint_bridge import serve_ntlint_bridge
    from aiagent_gateways.ntlint_channel_dispatch import serve_execution_ntlint_channel
    from aiagent_gateways.ntlint_provider import NtlintCredentialResolver, NtlintTypesafeSender
    from aiagent_gateways.source_transfer import register_issued_source, register_source, send_source
    from aiagent_mcp_adapter.config import ProviderConfig
    from aiagent_mcp_adapter.credentials import StaticCredentialBroker
    from aiagent_mcp_adapter.transport import Credential
    from aiagent_sandbox.ntlint_channel import NtlintChannelClient, NtlintChannelContext
    from aiagent_sandbox.projected_output import projected_output
    from aiagent_sandbox.source_rpc import SourceAuthority, SourceSessions
    from aiagent_sandbox.supervisor import Limits, Supervisor, serve
    from test_ntlint_provider import FixtureAuthority, FixtureSentinel, start_proxy

    with tempfile.TemporaryDirectory(prefix="ntlint-artifact-cell-", dir="/tmp") as directory:
        root = Path(directory)
        os.chown(root, -1, 20001)
        root.chmod(0o710)
        source, output = root / "source", root / "output"
        source.mkdir(mode=0o700)
        output.mkdir(mode=0o700)
        supervisor = Supervisor(
            root / "cells",
            b"g" * 32,
            limits=Limits(cpu_s=60, memory_bytes=2 * 1024**3, nproc=64),
            require_netns=True,
            cell_uid=20001,
            cell_gid=20001,
        )
        deadline = time.monotonic() + 20
        results = []
        authority = SourceAuthority(ticket["payload"]["expires_at"], heartbeat_seconds=3)

        async def run_staged(source_fd):
            with cell_source_traversal(source, cell_gid=20001):
                with projected_output(output, grant, cell_uid=20001, cell_gid=20001) as output_fd:

                    async def execute_cell():
                        proxy_server, proxy_url, proxy_seen = await start_proxy()
                        provider = ProviderConfig(
                            provider_id="typesafe",
                            tenant_id=claim.tenant_id,
                            owner_user_id=claim.owner_user_id,
                            display_name="local ntlint fixture",
                            endpoint="https://api.typesafe.ai/v1/systemone",
                            enabled=True,
                            auth_mode="bearer",
                            credential_binding_ref="fixture-only",
                            credential_version=1,
                        )
                        resolver = NtlintCredentialResolver(
                            StaticCredentialBroker(
                                {"typesafe": Credential("Authorization", "synthetic-key", version=1)}
                            ),
                            provider,
                        )
                        sender = NtlintTypesafeSender(
                            proxy_url=proxy_url,
                            sentinel=FixtureSentinel(),
                            authority=FixtureAuthority(claim, arguments["request_sha256"]),
                            resolve_credential=resolver,
                        )
                        parent, child = socket.socketpair()
                        parent.setblocking(False)
                        bridge_reader, bridge_writer = await asyncio.open_connection(sock=parent)
                        left, right = socket.socketpair()
                        left.setblocking(False)
                        right.setblocking(False)
                        (sr, sw), (cr, cw) = (
                            await asyncio.open_connection(sock=left),
                            await asyncio.open_connection(sock=right),
                        )
                        revoked = authority.revoked
                        context = NtlintChannelContext.from_ticket(b"t" * 32, ticket)

                        async def send(body):
                            return await sender.send(
                                claim,
                                "intent",
                                arguments["request"],
                                arguments["request_sha256"],
                                body,
                            )

                        remote = asyncio.create_task(
                            serve_execution_ntlint_channel(
                                sr,
                                sw,
                                lifecycle=lifecycle,
                                prepared=prepared,
                                ticket_key=b"t" * 32,
                                ticket=ticket,
                                send=send,
                                active=authority,
                                revoked=revoked,
                                deadline=deadline,
                                allow_plaintext_fixture=True,
                            )
                        )
                        client = NtlintChannelClient(
                            cr,
                            cw,
                            context,
                            active=authority,
                            revoked=revoked,
                            deadline=deadline,
                            allow_plaintext_fixture=True,
                        )
                        bridge = asyncio.create_task(
                            serve_ntlint_bridge(
                                bridge_reader,
                                bridge_writer,
                                send=client.send,
                                revoked=revoked,
                                deadline=deadline,
                            )
                        )
                        try:
                            result = await supervisor._execute(
                                token,
                                descriptor["argv"],
                                ".",
                                source_fd=source_fd,
                                output_fd=output_fd,
                                output_path=output / prepared.id,
                                source_cwd=True,
                                revoked=revoked,
                                heartbeat_seconds=10,
                                ntlint_bridge_fd=child.fileno(),
                            )
                        finally:
                            child.close()
                        await asyncio.wait_for(bridge, 5)
                        await client.close()
                        await asyncio.wait_for(remote, 5)
                        assert len(proxy_seen) == 1
                        assert proxy_seen[0][0] == "POST https://api.typesafe.ai/v1/systemone HTTP/1.1"
                        assert proxy_seen[0][1]["authorization"] == "Bearer synthetic-key"
                        proxy_server.close()
                        await proxy_server.wait_closed()
                        return result

                    results.append(await execute_cell())

        def registration(payload):
            assert payload["_projection_policy"] == "ntlint-selected-v1"
            return authority, run_staged, False

        async def exercise():
            sessions = SourceSessions(
                source, ticket_key=b"t" * 32, registration_factory=registration, ntlint_scan_fixture=True
            )
            endpoint = f"unix:{root / 'supervisor.sock'}"
            server = asyncio.create_task(
                serve(supervisor, {"tool_gateway": b"r" * 32}, endpoint, source_sessions=sessions)
            )
            pulse = None
            stop, revoked, ready = asyncio.Event(), asyncio.Event(), asyncio.Event()
            try:
                for _ in range(300):
                    if (root / "supervisor.sock").exists():
                        break
                    await asyncio.sleep(0.01)
                sessions._ntlint_scan_fixture = False
                with pytest.raises(RpcError):
                    await register_source(
                        endpoint,
                        b"r" * 32,
                        b"t" * 32,
                        ticket,
                        manifest,
                        proof,
                        deadline=deadline,
                        execution_binding=binding,
                        grant=token,
                        command_descriptor=descriptor,
                    )
                sessions._ntlint_scan_fixture = True
                session_id, transfer_key, source_binding = await register_issued_source(
                    lifecycle,
                    prepared,
                    endpoint,
                    b"r" * 32,
                    b"t" * 32,
                    ticket,
                    manifest,
                    proof,
                    deadline=deadline,
                    execution_binding=binding,
                    grant=token,
                    command_descriptor=descriptor,
                )
                pulse = asyncio.create_task(
                    pulse_source_authority(
                        lifecycle,
                        endpoint,
                        b"r" * 32,
                        revoked,
                        stop,
                        ready,
                        tenant_id=ticket["payload"]["tenant"],
                        session_id=session_id,
                        execution_id=prepared.id,
                        attempt_id=prepared.attempt_id,
                        binding_sha256=prepared.binding_sha256,
                    )
                )
                await asyncio.wait_for(ready.wait(), 5)
                await send_source(
                    endpoint, b"r" * 32, session_id, transfer_key, source_binding, [wire], deadline=deadline
                )
                assert not revoked.is_set() and len(results) == 1
                return results[0]
            finally:
                stop.set()
                if pulse is not None:
                    await asyncio.gather(pulse, return_exceptions=True)
                server.cancel()
                await asyncio.gather(server, return_exceptions=True)

        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(lambda: asyncio.run(exercise())).result(timeout=25)
    assert result["status"] == "EXITED" and result["exitCode"] == 0
    return result


def test_ntlint_report_is_encrypted_fenced_and_scoped(dbs, request, tmp_path):
    setup = request.getfixturevalue("_verified_setup")
    claim, binding_id, old_manifest, git_proof, _, _, parent = setup
    git = shutil.which("git")
    assert git
    reader = GitSnapshot(AuthorizedSnapshot(old_manifest.identity, tmp_path / "repo"), Path(git))
    manifest = prepare_projection(
        reader, old_manifest.identity, reader.tree, policy="ntlint-selected-v1", paths=("a.py",)
    )
    encoder = ProjectionEncoder(reader, manifest)
    wire = b"".join(encoder.chunks())
    assert encoder.receipt is not None
    source_receipt = encoder.receipt
    setup = (claim, binding_id, manifest, git_proof, source_receipt, wire, parent)
    recipe = ntlint_scan_recipe(manifest, ("a.py",), arm="bare")

    def publish(claim, prepared, snapshot, _parent):
        capture = HmacCaptureVerifier(dbs["tool_gateway"], b"c" * 32)
        lifecycle = ExecutionLifecycle(dbs["tool_gateway"], claim, capture)
        ticket = lifecycle.issue_source_session(
            prepared, manifest, source_receipt, b"t" * 32, deadline=time.monotonic() + 10
        )
        binding, descriptor = lifecycle.running_command_binding(prepared, deadline=time.monotonic() + 10)
        token = issue_command_grant(b"t" * 32, b"g" * 32, ticket, binding, descriptor)
        grant = verify(b"g" * 32, token, descriptor["argv"], ".")
        finding = {
            "type": "finding",
            "ruleId": "test-name-verifies-claim",
            "docs": None,
            "severity": "warning",
            "messageId": "candidate",
            "file": "a.py",
            "line": 1,
            "endLine": 1,
            "subject": "private subject",
            "subjectSource": "test",
            "value": 0.9,
            "at": 0.5,
            "margin": 1.8,
            "confidence": None,
        }
        summary = {
            "type": "summary",
            "verdicts": 1,
            "reported": 1,
            "candidates": 1,
            "unsure": 0,
            "missing": 0,
            "requests": 1,
            "inputTokens": 10,
            "usd": 0.000001,
            "cached": 0,
            "failures": 0,
            "complete": True,
        }
        if os.environ.get("AIAGENT_NTLINT_CELL_ARTIFACT_E2E") == "1":
            from aiagent_development.ntlint_disclosure import disclosure_request, disclosure_request_sha256

            scope = ProjectScope(
                claim.tenant_id,
                claim.owner_user_id,
                "project",
                snapshot.workspace_id,
                "fixture/repo",
                "feature",
                snapshot.commit,
                str(snapshot.revision),
            )
            request = disclosure_request(
                scope,
                manifest,
                recipe,
                snapshot_id=prepared.snapshot_id,
                max_input_tokens=1000,
                max_cost_micro_usd=1000,
                wall_ms=20_000,
                toolchain_sha256=prepared.toolchain_sha256,
                image_digest=prepared.image_digest,
            )
            result = _supervised_mock_scan(
                lifecycle,
                prepared,
                ticket,
                token,
                grant,
                binding,
                descriptor,
                manifest,
                source_receipt,
                git_proof,
                wire,
                claim,
                {"request": request, "request_sha256": disclosure_request_sha256(request)},
            )
            output = result["stdout"]
        elif os.environ.get("AIAGENT_NTLINT_ARTIFACT_E2E") == "1":
            from test_ntlint_cli_fixture import _run_fixture

            cli = _run_fixture(fail=False, source=tmp_path / "repo", target="a.py")
            assert cli.returncode == 0
            output = cli.stdout
        else:
            output = "\n".join(json.dumps(item) for item in (finding, summary))
        if os.environ.get("AIAGENT_NTLINT_CELL_ARTIFACT_E2E") != "1":
            result = {
                "status": "EXITED",
                "executionId": prepared.id,
                "attemptId": prepared.attempt_id,
                "exitCode": 0,
                "timedOut": False,
                "truncated": False,
                "stdout": output,
                "stderr": "",
            }
        body, proof = sign_command_receipt(b"r" * 32, grant, binding, descriptor, result)
        artifact = pack_ntlint_report_artifact(body, proof, output)
        validator = NtlintArtifactVerifier(
            claim,
            prepared,
            manifest,
            binding,
            descriptor,
            recipe,
            b"r" * 32,
            max_input_tokens=1000,
            max_cost_micro_usd=1000,
        )
        store = PostgresExecutionArtifactStore(
            dbs["tool_gateway"],
            claim,
            KeyRing.single(b"k" * 32, "fixture"),
            capture=capture,
            index=validator,
            artifact_kind="ntlint",
        )
        with tempfile.TemporaryFile(dir=tmp_path) as f:
            f.write(artifact)
            f.flush()
            fd = os.open(f"/proc/self/fd/{f.fileno()}", os.O_RDONLY)
            try:
                signature = sign_capture(
                    b"c" * 32,
                    grant,
                    binding,
                    fd,
                    expected_sha256=hashlib.sha256(artifact).hexdigest(),
                    size=len(artifact),
                    deadline=time.monotonic() + 10,
                )
                lifecycle.finish(prepared.id, fd, signature, deadline=time.monotonic() + 10)
                ref = store.publish(prepared.id, fd, signature, deadline=time.monotonic() + 10)
            finally:
                os.close(fd)
        assert ref.coverage == "PARTIAL" and ref.sha256 == hashlib.sha256(artifact).hexdigest()
        stored = dbs["owner"].one(
            "SELECT ciphertext FROM agent.execution_artifacts WHERE tenant_id=%s AND id=%s",
            (claim.tenant_id, ref.id),
        )
        assert b"subject" not in bytes(stored["ciphertext"])
        scope = ProjectScope(
            claim.tenant_id,
            claim.owner_user_id,
            "project",
            snapshot.workspace_id,
            "fixture/repo",
            "feature",
            snapshot.commit,
            str(snapshot.revision),
        )
        run = RunFence(
            claim.task_id,
            claim.run_id,
            claim.goal_revision,
            claim.lease_epoch,
            claim.restore_incarnation,
            claim.worker_ref,
        )
        loader = NtlintArtifactLoader(claim, prepared, lifecycle, store, validator)
        report = loader(scope, run, snapshot.commit)
        assert report.status == "REVIEW_REQUIRED" and report.findings[0].file == "a.py"
        assert not hasattr(report.findings[0], "subject")

        class PassingMockSandbox(MockSandbox):
            def execute(self, request):
                return replace(super().execute(request), test_id=request.test_id)

        adaptive = AdaptiveTestingGate(
            PassingMockSandbox(), receipt_verifier=lambda _request, _evidence: True, semantic_diagnostic=loader
        ).run_gate(
            scope=scope,
            run=run,
            plan=TaskPlan("plan", "change", ("unit",), 1),
            adaptive_plan=AdaptiveTestPlan(("a.py",), ("a.py",), (), False, ()),
            toolchain_digest="b" * 64,
            intent_prefix="adaptive",
            target_commit_sha=snapshot.commit,
            run_mandatory=False,
        )
        assert adaptive.semantic_status == "COMPLETE" and adaptive.semantic_report == report
        assert adaptive.mandatory_status == "SKIPPED" and not adaptive.overall_passed
        evidence = loader.load_evidence(scope, run, snapshot.commit)
        assert evidence.report == report and evidence.artifact_id == ref.id and evidence.artifact_sha256 == ref.sha256
        assert (evidence.execution_id, evidence.attempt_id) == (prepared.id, prepared.attempt_id)
        assert evidence.receipt_sha256 == hashlib.sha256(body).hexdigest()
        assert evidence.receipt_proof_sha256 == hashlib.sha256(proof).hexdigest()
        assert evidence.tool_version == "0.1.1" and evidence.selected_paths == ("a.py",)
        fresh = ExecutionLifecycle(dbs["tool_gateway"], claim, capture)
        rehydrated, recovered_binding, recovered_descriptor = fresh.published_command_binding(
            prepared.id, deadline=time.monotonic() + 10
        )
        assert rehydrated == prepared and recovered_binding == binding and recovered_descriptor == descriptor
        recovered_validator = NtlintArtifactVerifier(
            claim,
            rehydrated,
            manifest,
            recovered_binding,
            recovered_descriptor,
            recipe,
            b"r" * 32,
            max_input_tokens=1000,
            max_cost_micro_usd=1000,
        )
        assert (
            NtlintArtifactLoader(claim, rehydrated, fresh, store, recovered_validator)(scope, run, snapshot.commit)
            == report
        )
        # Real encrypted Artifact loader -> reviewer seam, with independent
        # test-only reviewers. No required test is supplied, so gate stays shut.
        auth = MockAuthority(scope, run)
        git_port = MockGitProvider(scope, auth)
        git_port.heads[(scope.repository, scope.branch, scope.workspace_id)] = snapshot.commit
        cycle_store = MemoryCycleStore()
        cycle_store.create(
            Cycle(
                "review-cycle",
                scope,
                run,
                Phase.COMMITTED,
                "change",
                plan=TaskPlan("plan", "change", ("unit",), 1),
                commit=CommitEvidence("0" * 40, snapshot.commit, "a" * 64, "artifact", "receipt"),
            )
        )
        workflow = DevelopmentWorkflow(
            runs=auth,
            reviewers=auth,
            workspaces=auth,
            gateway=auth,
            sandbox=MockSandbox(),
            git=git_port,
            store=cycle_store,
        )
        seen = []

        def review(cycle, hint, role):
            seen.append((role, hint.source_sha, hint.findings[0].file))
            return ReviewVerdict(f"task-{role}", role, cycle.commit.commit_sha, True, f"review-{role}")

        specs = tuple(
            ReviewerCheckSpec(
                role,
                f"task-{role}",
                lambda c, r=role: ReviewVerdict(f"task-{r}", r, c.commit.commit_sha, True, "review"),
                lambda c, h, r=role: review(c, h, r),
            )
            for role in ("functional", "security", "ui-e2e")
        )
        reviewed = MultiReviewerRunner(workflow, specs, ntlint_loader=loader).run_review_round(scope, "review-cycle")
        assert len(seen) == 3 and reviewed.phase == Phase.REVIEWING
        assert all(not item.findings for item in reviewed.reviews)
        with pytest.raises(ExecutionArtifactError):
            loader(replace(scope, owner_user_id="other"), run, snapshot.commit)
        with pytest.raises(ExecutionArtifactError):
            loader(scope, run, "0" * 40)
        with pytest.raises(ExecutionArtifactError):
            loader(scope, replace(run, lease_epoch=run.lease_epoch + 1), snapshot.commit)
        wrong_domain = PostgresExecutionArtifactStore(
            dbs["tool_gateway"], claim, KeyRing.single(b"k" * 32, "fixture"), capture=capture, index=validator
        )
        with pytest.raises(ExecutionArtifactError, match="ARTIFACT_INTEGRITY"):
            wrong_domain.fetch(prepared.id, deadline=time.monotonic() + 10)
        stale = ExecutionLifecycle(dbs["tool_gateway"], replace(claim, lease_epoch=claim.lease_epoch + 1), capture)
        with pytest.raises(FencedOut):
            stale.check_snapshot_target(
                scope.workspace_id, snapshot.revision, snapshot.commit, deadline=time.monotonic() + 10
            )
        dbs["owner"].one(
            "UPDATE agent.execution_artifacts SET created_at=clock_timestamp()-interval '2 minutes', "
            "expires_at=clock_timestamp()-interval '1 minute' WHERE tenant_id=%s AND id=%s RETURNING id",
            (claim.tenant_id, ref.id),
        )
        with pytest.raises(ExecutionArtifactError):
            loader(scope, run, snapshot.commit)
        with pytest.raises(ExecutionArtifactError):
            fresh.published_command_binding(prepared.id, deadline=time.monotonic() + 10)
        dbs["owner"].one(
            "UPDATE agent.execution_artifacts SET expires_at=clock_timestamp()+interval '1 hour', "
            "revoked_at=clock_timestamp() WHERE tenant_id=%s AND id=%s RETURNING id",
            (claim.tenant_id, ref.id),
        )
        with pytest.raises(ExecutionArtifactError):
            loader(scope, run, snapshot.commit)

    toolchain = "b" * 64
    if os.environ.get("AIAGENT_NTLINT_CELL_ARTIFACT_E2E") == "1":
        from aiagent_development.ntlint_toolchain import measure_ntlint_toolchain

        toolchain = measure_ntlint_toolchain()
    prepared_execution_fixture(
        dbs, setup, on_prepared=publish, expected_state="PUBLISHED", ntlint_scan=True, toolchain_digest=toolchain
    )
