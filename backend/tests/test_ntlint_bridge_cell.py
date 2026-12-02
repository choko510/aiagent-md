"""Opt-in real Cell-process/bridge test with synthetic local responses only."""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from aiagent_development.code_intelligence.git_proof import build_git_tree_proof
from aiagent_development.code_intelligence.git_reader import GitSnapshot
from aiagent_development.code_intelligence.indexer_recipe import approved_recipe_digest
from aiagent_development.code_intelligence.models import AuthorizedSnapshot, Identity
from aiagent_development.code_intelligence.projection import prepare_projection, projection_manifest_digest
from aiagent_development.code_intelligence.projection_stage import cell_source_traversal, stage_git_projection
from aiagent_development.code_intelligence.projection_stream import ProjectionEncoder
from aiagent_development.ntlint_report import parse_ntlint_jsonl
from aiagent_development.ntlint_scan_recipe import ntlint_scan_recipe
from aiagent_development.ntlint_toolchain import measure_ntlint_toolchain
from aiagent_development.workspace_authority import PreparedExecution
from aiagent_domain import canonical_json, sha256_hex, uuid7
from aiagent_gateways.ntlint_bridge import serve_ntlint_bridge
from aiagent_sandbox.command_authority import command_template_digest
from aiagent_sandbox.command_receipt import sign_command_receipt
from aiagent_sandbox.grant import Grant, GrantError, sign
from aiagent_sandbox.ntlint_channel import NtlintChannelClient, NtlintChannelContext, serve_ntlint_channel
from aiagent_sandbox.ntlint_report_artifact import pack_ntlint_report_artifact
from aiagent_sandbox.projected_output import projected_output
from aiagent_sandbox.source_ticket import sign_source_ticket
from aiagent_sandbox.supervisor import Limits, Supervisor

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0 or os.environ.get("AIAGENT_NTLINT_BRIDGE_FIXTURE") != "1",
    reason="requires disposable privileged Cell fixture",
)


@pytest.mark.parametrize("fail", [False, True])
def test_real_cli_uses_framed_bridge_and_stops_on_unknown(tmp_path: Path, monkeypatch, fail: bool) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    git = shutil.which("git")
    assert git
    repo = tmp_path / "repo"
    repo.mkdir()

    def git_run(*args: str) -> bytes:
        return subprocess.check_output([git, "-C", str(repo), *args], stderr=subprocess.DEVNULL)

    git_run("init")
    git_run("config", "user.name", "Fixture")
    git_run("config", "user.email", "fixture@example.invalid")
    (repo / "test_sample.py").write_text("def test_sample():\n    assert 1 + 1 == 2\n")
    git_run("add", ".")
    git_run("commit", "-m", "fixture")
    identity = Identity("tenant", "owner", "binding", "1", git_run("rev-parse", "HEAD").decode().strip())
    snapshot = GitSnapshot(AuthorizedSnapshot(identity, repo), Path(git))
    manifest = prepare_projection(
        snapshot, identity, snapshot.tree, policy="ntlint-selected-v1", paths=("test_sample.py",)
    )
    proof = build_git_tree_proof(snapshot)
    encoder = ProjectionEncoder(snapshot, manifest)
    wire = b"".join(encoder.chunks())
    assert encoder.receipt is not None
    recipe = ntlint_scan_recipe(manifest, ("test_sample.py",), arm="bare")

    with tempfile.TemporaryDirectory(prefix="ntlint-bridge-", dir="/tmp") as directory:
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
        execution, attempt, snapshot_id, recipe_id = uuid7(), uuid7(), uuid7(), uuid7()
        descriptor = {"kind": "static-check", "test_id": None, "argv": list(recipe.argv), "cwdRelative": "."}
        request_sha = sha256_hex({"tool": "sandbox_exec", "args": {"argv": descriptor["argv"], "cwdRelative": "."}})
        toolchain = measure_ntlint_toolchain()
        image = "sha256:" + "b" * 64
        approved = approved_recipe_digest(
            kind="static-check",
            test_id=None,
            plan_sha256="c" * 64,
            request_sha256=request_sha,
            template_sha256=command_template_digest(descriptor),
            toolchain_sha256=toolchain,
            image_digest=image,
        )
        binding = {
            "version": "dev13-execution-binding-v1",
            "execution": execution,
            "tenant": "tenant",
            "owner": "owner",
            "workspace": "workspace",
            "task": "task",
            "run": "run",
            "goal_revision": 1,
            "lease_epoch": 1,
            "worker_ref": "worker",
            "restore_incarnation": 1,
            "intent": "intent",
            "attempt": attempt,
            "snapshot": snapshot_id,
            "repository_binding": "binding",
            "workspace_revision": 1,
            "commit": identity.commit,
            "tree": manifest.tree,
            "source_sha256": encoder.receipt.sha256,
            "manifest_sha256": projection_manifest_digest(manifest),
            "recipe_id": recipe_id,
            "plan_sha256": "c" * 64,
            "request_sha256": request_sha,
            "recipe_sha256": approved,
            "toolchain_sha256": toolchain,
            "image_digest": image,
            "test_id": None,
        }
        prepared = PreparedExecution(
            execution,
            attempt,
            "intent",
            snapshot_id,
            recipe_id,
            identity.commit,
            manifest.tree,
            1,
            approved,
            toolchain,
            image,
            None,
            sha256_hex(binding),
            encoder.receipt.sha256,
            projection_manifest_digest(manifest),
        )
        grant = Grant(
            uuid7(),
            "tenant",
            "task",
            "run",
            "intent",
            1,
            recipe.argv,
            ".",
            10000,
            2 * 1024**3,
            int(time.time()) + 30,
            attempt_id=attempt,
            attempt_binding_version=1,
            execution_binding_version=1,
            execution_id=execution,
            execution_binding_sha256=prepared.binding_sha256,
        )
        token = sign(b"g" * 32, grant)
        session_id = uuid7()
        ticket = sign_source_ticket(
            b"t" * 32,
            {
                "version": 1,
                "direction": "gateway-to-supervisor",
                "session": session_id,
                "tenant": "tenant",
                "owner": "owner",
                "task": "task",
                "run": "run",
                "goal": 1,
                "lease": 1,
                "execution": execution,
                "attempt": attempt,
                "snapshot": snapshot_id,
                "recipe": recipe_id,
                "binding_sha256": prepared.binding_sha256,
                "repository_binding": "binding",
                "revision": "1",
                "commit": identity.commit,
                "tree": manifest.tree,
                "manifest_sha256": projection_manifest_digest(manifest),
                "source_sha256": encoder.receipt.sha256,
                "source_bytes": encoder.receipt.byte_length,
                "expires_at": int(time.time()) + 30,
            },
        )
        channel_context = NtlintChannelContext.from_ticket(b"t" * 32, ticket)
        deadline = time.monotonic() + 20
        with stage_git_projection(
            source, io.BytesIO(wire), manifest, encoder.receipt, proof, identity, deadline=deadline
        ) as staged:
            with cell_source_traversal(source, cell_gid=20001):
                with projected_output(output, grant, cell_uid=20001, cell_gid=20001) as output_fd:

                    async def exercise():
                        parent, child = socket.socketpair()
                        parent.setblocking(False)
                        reader, writer = await asyncio.open_connection(sock=parent)
                        revoked = asyncio.Event()
                        requests = []
                        proxy_server = None
                        transport_seen = []
                        budget = None
                        sender = None
                        if os.environ.get("AIAGENT_NTLINT_BRIDGE_FULL") == "1":
                            from aiagent_core.control import Claim
                            from aiagent_development.contracts import ProjectScope
                            from aiagent_development.ntlint_disclosure import (
                                disclosure_request,
                                disclosure_request_sha256,
                            )
                            from aiagent_gateways.ntlint_provider import NtlintCredentialResolver, NtlintTypesafeSender
                            from aiagent_mcp_adapter.config import ProviderConfig
                            from aiagent_mcp_adapter.credentials import StaticCredentialBroker
                            from aiagent_mcp_adapter.transport import Credential
                            from test_ntlint_provider import FixtureAuthority, FixtureSentinel, start_proxy

                            claim = Claim("tenant", "owner", "task", "run", 1, 1, "worker", 1)
                            scope = ProjectScope(
                                "tenant",
                                "owner",
                                "project",
                                "workspace",
                                "example/repo",
                                "feat/test",
                                identity.commit,
                                "1",
                            )
                            args = disclosure_request(
                                scope,
                                manifest,
                                recipe,
                                snapshot_id="snapshot",
                                max_input_tokens=1000,
                                max_cost_micro_usd=2500,
                                wall_ms=10000,
                                toolchain_sha256="a" * 64,
                                image_digest="sha256:" + "b" * 64,
                            )
                            digest = disclosure_request_sha256(args)
                            budget = FixtureAuthority(claim, digest)
                            provider = ProviderConfig(
                                provider_id="typesafe",
                                tenant_id="tenant",
                                owner_user_id="owner",
                                display_name="fixture",
                                endpoint="https://api.typesafe.ai/v1/systemone",
                                enabled=True,
                                auth_mode="bearer",
                                credential_binding_ref="fixture",
                                credential_version=1,
                            )
                            resolver = NtlintCredentialResolver(
                                StaticCredentialBroker({"typesafe": Credential("Authorization", "synthetic-key")}),
                                provider,
                            )
                            proxy_server, proxy_url, transport_seen = await start_proxy(reset=fail)
                            sender = NtlintTypesafeSender(
                                proxy_url=proxy_url,
                                sentinel=FixtureSentinel(),
                                authority=budget,
                                resolve_credential=resolver,
                            )

                        async def fake_sender(body: bytes) -> str:
                            request = json.loads(body)
                            assert request["state"] == "" and b"sandbox-bridge-placeholder" not in body
                            requests.append(tuple(request["questions"]))
                            if sender is not None:
                                return await sender.send(claim, "intent", args, digest, body)
                            if fail:
                                raise RuntimeError("synthetic unknown")
                            answers = {key: {"type": "noul", "noul": 0.99} for key in request["questions"]}
                            return canonical_json(
                                {"answers": answers, "usage": {"input_tokens": 100, "output_tokens": 0}}
                            )

                        channel_left, channel_right = socket.socketpair()
                        channel_left.setblocking(False)
                        channel_right.setblocking(False)
                        remote_reader, remote_writer = await asyncio.open_connection(sock=channel_left)
                        local_reader, local_writer = await asyncio.open_connection(sock=channel_right)
                        consumed = set()

                        async def consume(session):
                            if session in consumed:
                                raise ValueError("fixture replay")
                            consumed.add(session)

                        remote = asyncio.create_task(
                            serve_ntlint_channel(
                                remote_reader,
                                remote_writer,
                                channel_context,
                                consume=consume,
                                send=fake_sender,
                                active=lambda: True,
                                revoked=revoked,
                                deadline=deadline,
                            )
                        )
                        client = NtlintChannelClient(
                            local_reader,
                            local_writer,
                            channel_context,
                            active=lambda: True,
                            revoked=revoked,
                            deadline=deadline,
                            allow_plaintext_fixture=True,
                        )
                        bridge = asyncio.create_task(
                            serve_ntlint_bridge(reader, writer, send=client.send, revoked=revoked, deadline=deadline)
                        )
                        try:
                            monkeypatch.setenv("AIAGENT_PROFILE", "production")
                            with pytest.raises(GrantError, match="NTLINT_BRIDGE_UNAVAILABLE"):
                                await supervisor._execute(
                                    token,
                                    list(recipe.argv),
                                    ".",
                                    source_fd=staged.root_fd,
                                    output_fd=output_fd,
                                    output_path=output / execution,
                                    source_cwd=True,
                                    revoked=revoked,
                                    heartbeat_seconds=10,
                                    ntlint_bridge_fd=child.fileno(),
                                )
                            monkeypatch.setenv("AIAGENT_PROFILE", "test")
                            invalid_argv = list(recipe.argv)
                            invalid_argv[-1] = "cache.json"
                            with pytest.raises(GrantError, match="NTLINT_BRIDGE_UNAVAILABLE"):
                                await supervisor._execute(
                                    token,
                                    invalid_argv,
                                    ".",
                                    source_fd=staged.root_fd,
                                    output_fd=output_fd,
                                    output_path=output / execution,
                                    source_cwd=True,
                                    revoked=revoked,
                                    heartbeat_seconds=10,
                                    ntlint_bridge_fd=child.fileno(),
                                )
                            result = await supervisor._execute(
                                token,
                                list(recipe.argv),
                                ".",
                                source_fd=staged.root_fd,
                                output_fd=output_fd,
                                output_path=output / execution,
                                source_cwd=True,
                                revoked=revoked,
                                heartbeat_seconds=10,
                                ntlint_bridge_fd=child.fileno(),
                            )
                        finally:
                            child.close()
                        await asyncio.wait_for(bridge, timeout=5)
                        await client.close()
                        await asyncio.wait_for(remote, timeout=5)
                        assert consumed == {session_id}
                        if proxy_server is not None:
                            proxy_server.close()
                            await proxy_server.wait_closed()
                            assert len(transport_seen) == 1
                            assert budget.events[-1][0] == ("UNKNOWN" if fail else "CONFIRMED")
                        return result, requests

                    result, requests = asyncio.run(exercise())
    assert len(requests) == 1
    if fail:
        assert result["status"] == "REVOKED"
    else:
        assert result["status"] == "EXITED" and result["exitCode"] == 0
        report = parse_ntlint_jsonl(
            result["stdout"],
            exit_code=result["exitCode"],
            source_sha=identity.commit,
            expected_sha=identity.commit,
            allowed_paths=("test_sample.py",),
        )
        assert report.status == "REVIEW_REQUIRED" and len(report.findings) == 5
        if os.environ.get("AIAGENT_NTLINT_BRIDGE_FULL") == "1":
            from aiagent_core.control import Claim
            from aiagent_gateways.ntlint_artifacts import NtlintArtifactVerifier

            body, receipt_proof = sign_command_receipt(b"r" * 32, grant, binding, descriptor, result)
            artifact = pack_ntlint_report_artifact(body, receipt_proof, result["stdout"])
            verifier = NtlintArtifactVerifier(
                Claim("tenant", "owner", "task", "run", 1, 1, "worker", 1),
                prepared,
                manifest,
                binding,
                descriptor,
                recipe,
                b"r" * 32,
                max_input_tokens=1000,
                max_cost_micro_usd=2500,
            )
            assert (
                verifier.parse(Claim("tenant", "owner", "task", "run", 1, 1, "worker", 1), execution, artifact)
                == report
            )
