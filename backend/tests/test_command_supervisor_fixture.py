"""Opt-in actual command Cell fixture; no canonical DB or production adapter claim."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path

import pytest
from aiagent_core.rpc import RpcClient
from aiagent_development.code_intelligence.git_proof import build_git_tree_proof
from aiagent_development.code_intelligence.git_reader import GitSnapshot
from aiagent_development.code_intelligence.indexer_recipe import approved_recipe_digest, measure_command_toolchain
from aiagent_development.code_intelligence.models import AuthorizedSnapshot, Identity
from aiagent_development.code_intelligence.projection import prepare_projection, projection_manifest_digest
from aiagent_development.code_intelligence.projection_stream import ProjectionEncoder
from aiagent_development.ntlint_dry_run import parse_ntlint_dry_run
from aiagent_development.ntlint_recipe import ntlint_dry_run_recipe
from aiagent_development.ntlint_scan_recipe import ntlint_scan_recipe
from aiagent_development.ntlint_toolchain import measure_ntlint_toolchain
from aiagent_domain import sha256_hex, uuid7
from aiagent_domain.rpcwire import RpcError
from aiagent_gateways.source_transfer import register_source, send_source_for_capture
from aiagent_sandbox.command_authority import command_template_digest, issue_command_grant
from aiagent_sandbox.command_execution import command_registration_factory
from aiagent_sandbox.command_receipt import verify_command_receipt
from aiagent_sandbox.grant import GrantError, sign, verify
from aiagent_sandbox.ntlint_dry_run_receipt import verify_ntlint_dry_run_receipt
from aiagent_sandbox.source_rpc import SourceSessions
from aiagent_sandbox.source_ticket import sign_source_ticket
from aiagent_sandbox.supervisor import Limits, Supervisor, serve

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or os.environ.get("AIAGENT_SCIP_FIXTURE") != "1" or os.geteuid() != 0,
    reason="requires disposable privileged Cell fixture",
)


def test_real_approved_commands_produce_scoped_signed_outcomes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    git = shutil.which("git")
    assert git
    repo = tmp_path / "command-repo"
    repo.mkdir()

    def git_run(*args: str) -> bytes:
        return subprocess.check_output([git, "-C", str(repo), *args], stderr=subprocess.DEVNULL)

    git_run("init")
    git_run("config", "user.name", "Fixture")
    git_run("config", "user.email", "fixture@example.invalid")
    ntlint_enabled = os.environ.get("AIAGENT_NTLINT_FIXTURE") == "1"
    (repo / "app.py").write_text(
        "import pathlib, sys, time\n"
        "mode = sys.argv[1]\n"
        "if mode == 'fail': raise SystemExit(7)\n"
        "if mode == 'timeout': time.sleep(5)\n"
        "if mode == 'overflow': print('x' * 100000, flush=True)\n"
        "if mode == 'readonly':\n"
        " try: pathlib.Path('app.py').write_text('changed')\n"
        " except PermissionError: pass\n"
        " else: raise SystemExit(9)\n"
        "print('sensitive-output')\n"
        "def test_sample():\n"
        " assert 1 + 1 == 2\n"
    )
    if ntlint_enabled:
        (repo / "sample.test.js").write_text("test('sample', () => { expect(2).toBe(2); });\n")
        (repo / "sample.rs").write_text("#[test] fn sample() { assert_eq!(1 + 1, 2); }\n")
        (repo / "sample_test.go").write_text(
            'package sample\nimport "testing"\nfunc TestSample(t *testing.T) { if 1+1 != 2 { t.Fatal("wrong") } }\n'
        )
        (repo / "not-selected.rs").write_text("#[test] fn excluded() {}\n")
    git_run("add", ".")
    git_run("commit", "-m", "fixture")
    commit = git_run("rev-parse", "HEAD").decode().strip()
    identity = Identity("tenant", "owner", "repository", "1", commit)
    snapshot = GitSnapshot(AuthorizedSnapshot(identity, repo), Path(git))
    manifest = (
        prepare_projection(
            snapshot,
            identity,
            snapshot.tree,
            policy="ntlint-selected-v1",
            paths=("app.py", "sample.test.js", "sample.rs", "sample_test.go"),
        )
        if ntlint_enabled
        else prepare_projection(snapshot, identity, snapshot.tree)
    )
    git_proof = build_git_tree_proof(snapshot)
    encoder = ProjectionEncoder(snapshot, manifest)
    chunks = list(encoder.chunks())
    assert encoder.receipt is not None
    binary = "/usr/local/bin/python3.13"
    toolchain = measure_command_toolchain(binary)
    ntlint_binary = "/usr/local/bin/node"
    ntlint_toolchain = measure_ntlint_toolchain() if ntlint_enabled else ""
    ntlint_stdout_sha = ""
    if ntlint_enabled:
        recipe = ntlint_dry_run_recipe(
            manifest, ("app.py", "sample.test.js", "sample.rs", "sample_test.go"), arm="bare"
        )
        expected_stdout = subprocess.check_output(recipe.argv, cwd=repo, timeout=30)
        estimate = parse_ntlint_dry_run(
            expected_stdout.decode("utf-8"), exit_code=0, timed_out=False, truncated=False, expected_files=4
        )
        assert estimate.status == "ESTIMATED" and estimate.tests == 4
        ntlint_stdout_sha = hashlib.sha256(expected_stdout).hexdigest()

    with tempfile.TemporaryDirectory(prefix="codex-command-cell-", dir="/tmp") as directory:
        root = Path(directory)
        os.chown(root, -1, 20001)
        root.chmod(0o710)
        source, output, gateway = (root / name for name in ("source", "output", "gateway"))
        for path in (source, output, gateway):
            path.mkdir(mode=0o700)
        supervisor = Supervisor(
            root / "cells",
            b"g" * 32,
            limits=Limits(cpu_s=60, memory_bytes=2 * 1024**3, nproc=64),
            require_netns=True,
            cell_uid=20001,
            cell_gid=20001,
        )

        async def exercise() -> None:
            command_factory = command_registration_factory(supervisor, source, output, b"c" * 32, (binary,))
            ntlint_factory = (
                command_registration_factory(
                    supervisor, source, output, b"c" * 32, (ntlint_binary,), ntlint_dry_run=recipe
                )
                if ntlint_enabled
                else None
            )

            def selected_factory(ticket):
                if ntlint_factory is not None and ticket["_command_descriptor"]["argv"] == list(recipe.argv):
                    with pytest.raises(GrantError, match="COMMAND_SOURCE_POLICY_MISMATCH"):
                        command_factory(ticket)
                    return ntlint_factory(ticket)
                return command_factory(ticket)

            sessions = SourceSessions(
                source,
                ticket_key=b"t" * 32,
                registration_factory=selected_factory,
            )
            endpoint = f"unix:{root / 'supervisor.sock'}"
            server = asyncio.create_task(
                serve(supervisor, {"tool_gateway": b"r" * 32}, endpoint, source_sessions=sessions)
            )
            try:
                for _ in range(300):
                    if (root / "supervisor.sock").exists():
                        break
                    await asyncio.sleep(0.01)
                modes = [
                    ("build", "success", None),
                    ("static-check", "readonly", None),
                    ("test", "success", "unit"),
                    ("test", "fail", "failure"),
                    ("test", "timeout", "timeout"),
                    ("test", "overflow", "overflow"),
                ]
                if ntlint_enabled:
                    modes = [("static-check", "ntlint-scan-denied", None), ("static-check", "ntlint-dry-run", None)]
                for kind, mode, test_id in modes:
                    execution, attempt, session_id, snapshot_id, recipe_id = (uuid7() for _ in range(5))
                    if mode == "ntlint-scan-denied":
                        argv = list(ntlint_scan_recipe(manifest, tuple(recipe.argv[4:-5]), arm="bare").argv)
                    else:
                        argv = list(recipe.argv) if mode == "ntlint-dry-run" else [binary, "-B", "app.py", mode]
                    measured = ntlint_toolchain if mode.startswith("ntlint-") else toolchain
                    descriptor = {
                        "kind": kind,
                        "test_id": test_id,
                        "argv": argv,
                        "cwdRelative": ".",
                    }
                    request_sha = sha256_hex(
                        {"tool": "sandbox_exec", "args": {"argv": descriptor["argv"], "cwdRelative": "."}}
                    )
                    recipe_sha = approved_recipe_digest(
                        kind=kind,
                        test_id=test_id,
                        plan_sha256="a" * 64,
                        request_sha256=request_sha,
                        template_sha256=command_template_digest(descriptor),
                        toolchain_sha256=measured,
                        image_digest="sha256:" + "b" * 64,
                    )
                    binding = {
                        "execution": execution,
                        "tenant": identity.tenant_id,
                        "owner": identity.owner_id,
                        "task": "task",
                        "run": "run",
                        "workspace": "workspace",
                        "goal_revision": 1,
                        "lease_epoch": 1,
                        "intent": "intent",
                        "attempt": attempt,
                        "snapshot": snapshot_id,
                        "recipe_id": recipe_id,
                        "repository_binding": identity.binding_id,
                        "workspace_revision": 1,
                        "commit": identity.commit,
                        "tree": manifest.tree,
                        "manifest_sha256": projection_manifest_digest(manifest),
                        "source_sha256": encoder.receipt.sha256,
                        "test_id": test_id,
                        "plan_sha256": "a" * 64,
                        "request_sha256": request_sha,
                        "toolchain_sha256": measured,
                        "image_digest": "sha256:" + "b" * 64,
                        "recipe_sha256": recipe_sha,
                    }
                    payload = {
                        "version": 1,
                        "direction": "gateway-to-supervisor",
                        "session": session_id,
                        "tenant": identity.tenant_id,
                        "owner": identity.owner_id,
                        "task": "task",
                        "run": "run",
                        "goal": 1,
                        "lease": 1,
                        "execution": execution,
                        "attempt": attempt,
                        "snapshot": snapshot_id,
                        "recipe": recipe_id,
                        "binding_sha256": sha256_hex(binding),
                        "repository_binding": identity.binding_id,
                        "revision": "1",
                        "commit": identity.commit,
                        "tree": manifest.tree,
                        "manifest_sha256": projection_manifest_digest(manifest),
                        "source_sha256": encoder.receipt.sha256,
                        "source_bytes": encoder.receipt.byte_length,
                        "expires_at": int(time.time()) + 35,
                    }
                    ticket = sign_source_ticket(b"t" * 32, payload)
                    token = issue_command_grant(b"t" * 32, b"g" * 32, ticket, binding, descriptor)
                    if mode == "timeout":
                        token = sign(b"g" * 32, replace(verify(b"g" * 32, token, descriptor["argv"], "."), wall_ms=200))
                    deadline = time.monotonic() + 30
                    if mode == "ntlint-scan-denied":
                        with pytest.raises(RpcError):
                            await register_source(
                                endpoint,
                                b"r" * 32,
                                b"t" * 32,
                                ticket,
                                manifest,
                                git_proof,
                                deadline=deadline,
                                execution_binding=binding,
                                grant=token,
                                command_descriptor=descriptor,
                            )
                        assert not list(source.iterdir())
                        continue
                    sid, transfer_key, transfer_binding = await register_source(
                        endpoint,
                        b"r" * 32,
                        b"t" * 32,
                        ticket,
                        manifest,
                        git_proof,
                        deadline=deadline,
                        execution_binding=binding,
                        grant=token,
                        command_descriptor=descriptor,
                    )
                    scope = {
                        "tenantId": identity.tenant_id,
                        "sessionId": sid,
                        "executionId": execution,
                        "attemptId": attempt,
                        "bindingSha256": sha256_hex(binding),
                    }
                    first = await RpcClient(endpoint, "tool_gateway", b"r" * 32).call("source.heartbeat", scope)
                    assert first == {"renewed": True}

                    async def pulse() -> None:
                        while True:
                            answer = await RpcClient(endpoint, "tool_gateway", b"r" * 32).call(
                                "source.heartbeat", scope
                            )
                            if not answer.get("renewed"):
                                return
                            await asyncio.sleep(0.1)

                    heartbeat = asyncio.create_task(pulse())
                    try:
                        async with send_source_for_capture(
                            endpoint,
                            b"r" * 32,
                            sid,
                            transfer_key,
                            transfer_binding,
                            chunks,
                            gateway,
                            deadline=deadline,
                            active=lambda: True,
                        ) as (fd, receipt):
                            body = os.read(fd, 20001)
                            assert b"sensitive-output" not in body
                            if mode == "ntlint-dry-run":
                                envelope = body
                                body, estimate = verify_ntlint_dry_run_receipt(
                                    b"c" * 32, envelope, receipt, binding, descriptor, recipe
                                )
                                assert estimate.status == "ESTIMATED" and estimate.tests == 4
                                changed = json.loads(envelope)
                                changed["stdout"] = changed["stdout"].replace("4 test(s)", "5 test(s)")
                                from aiagent_domain import canonical_json

                                with pytest.raises(ValueError):
                                    verify_ntlint_dry_run_receipt(
                                        b"c" * 32,
                                        canonical_json(changed).encode(),
                                        receipt,
                                        binding,
                                        descriptor,
                                        recipe,
                                    )
                                with pytest.raises(ValueError):
                                    verify_ntlint_dry_run_receipt(
                                        b"c" * 32, envelope, receipt, {**binding, "owner": "other"}, descriptor, recipe
                                    )
                                with pytest.raises(ValueError):
                                    verify_ntlint_dry_run_receipt(
                                        b"c" * 32,
                                        envelope,
                                        receipt,
                                        {**binding, "commit": "0" * 40},
                                        descriptor,
                                        recipe,
                                    )
                                with pytest.raises(ValueError):
                                    verify_ntlint_dry_run_receipt(
                                        b"c" * 32, envelope, receipt, binding, {**descriptor, "argv": []}, recipe
                                    )
                            result = verify_command_receipt(b"c" * 32, body, receipt, binding, descriptor)
                            assert result["kind"] == kind and result["test_id"] == test_id
                            assert result["timed_out"] is (mode == "timeout")
                            assert result["truncated"] is (mode == "overflow")
                            if mode == "fail":
                                assert result["exit_code"] == 7
                            elif mode in ("success", "readonly", "ntlint-dry-run"):
                                assert result["exit_code"] == 0
                            if mode == "ntlint-dry-run":
                                assert result["stdout_sha256"] == ntlint_stdout_sha
                    finally:
                        heartbeat.cancel()
                        await asyncio.gather(heartbeat, return_exceptions=True)
                    assert not list(source.iterdir()) and not list(output.iterdir()) and not list(gateway.iterdir())
            finally:
                server.cancel()
                await asyncio.gather(server, return_exceptions=True)

        asyncio.run(exercise())
    assert hashlib.sha256((repo / "app.py").read_bytes()).hexdigest() == manifest.files[0].sha256
