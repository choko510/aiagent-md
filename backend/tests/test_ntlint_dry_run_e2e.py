"""Opt-in canonical DB, Source Broker and Supervisor dry-run fixture."""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from aiagent_development.code_intelligence.git_reader import GitSnapshot
from aiagent_development.code_intelligence.models import AuthorizedSnapshot
from aiagent_development.code_intelligence.projection import prepare_projection
from aiagent_development.code_intelligence.projection_stream import ProjectionEncoder
from aiagent_development.ntlint_recipe import ntlint_dry_run_recipe
from aiagent_development.ntlint_toolchain import measure_ntlint_toolchain
from aiagent_gateways.command_dispatch import dispatch_command
from aiagent_gateways.execution_artifacts import ExecutionArtifactError
from aiagent_gateways.execution_capture_proof import HmacCaptureVerifier
from aiagent_gateways.execution_lifecycle import ExecutionLifecycle
from aiagent_sandbox.command_execution import command_registration_factory
from aiagent_sandbox.source_rpc import SourceSessions
from aiagent_sandbox.supervisor import Limits, Supervisor, serve
from test_verified_workspace_pg import prepared_execution_fixture
from test_verified_workspace_pg import verified_setup as _verified_setup  # noqa: F401

pytestmark = [
    pytest.mark.pg,
    pytest.mark.skipif(
        sys.platform != "linux" or os.environ.get("AIAGENT_NTLINT_PG_E2E") != "1" or os.geteuid() != 0,
        reason="requires disposable privileged ntlint Cell and PostgreSQL fixture",
    ),
]


def test_ntlint_dry_run_from_broker_to_canonical_receipt(dbs, request, tmp_path):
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
    recipe = ntlint_dry_run_recipe(manifest, ("a.py",), arm="bare")
    toolchain = measure_ntlint_toolchain()

    def finish(claim, prepared, _snapshot, _parent):
        lifecycle = ExecutionLifecycle(dbs["tool_gateway"], claim, HmacCaptureVerifier(dbs["tool_gateway"], b"c" * 32))
        with tempfile.TemporaryDirectory(prefix="ntlint-e2e-", dir="/tmp") as directory:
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

            async def exercise():
                sessions = SourceSessions(
                    source,
                    ticket_key=b"t" * 32,
                    registration_factory=command_registration_factory(
                        supervisor, source, output, b"c" * 32, ("/usr/local/bin/node",), ntlint_dry_run=recipe
                    ),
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
                    return await dispatch_command(
                        lifecycle,
                        prepared,
                        manifest,
                        source_receipt,
                        git_proof,
                        [wire],
                        endpoint,
                        b"r" * 32,
                        b"t" * 32,
                        b"g" * 32,
                        b"c" * 32,
                        gateway,
                        deadline=time.monotonic() + 30,
                        ntlint_dry_run=recipe,
                    )
                finally:
                    server.cancel()
                    await asyncio.gather(server, return_exceptions=True)

            with ThreadPoolExecutor(max_workers=1) as pool:
                receipt_id, payload, digest = pool.submit(lambda: asyncio.run(exercise())).result(timeout=45)
            assert payload["ntlint_dry_run"]["status"] == "NO_TESTS"
            loaded, loaded_digest = lifecycle.fetch_command_receipt(
                prepared.id, receipt_id, b"c" * 32, deadline=time.monotonic() + 10, ntlint_dry_run=recipe
            )
            assert loaded == payload and loaded_digest == digest
            with pytest.raises(ExecutionArtifactError, match="COMMAND_RECEIPT_INVALID"):
                lifecycle.fetch_command_receipt(prepared.id, receipt_id, b"c" * 32, deadline=time.monotonic() + 10)

    prepared_execution_fixture(
        dbs,
        setup,
        on_prepared=finish,
        expected_state="FINISHED",
        ntlint_recipe=True,
        toolchain_digest=toolchain,
    )
