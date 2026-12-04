"""Canonical full-Python snapshot comes from the isolated Git worker only."""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
from aiagent_core import control
from aiagent_development.contracts import InvalidPath
from aiagent_development.git_commit_worker import IsolatedGitCommitWorker
from aiagent_development.workspace_authority import register_verified_snapshot
from aiagent_domain import uuid7
from aiagent_gateways.git_source_projection import fetch_git_source_projection
from aiagent_sandbox.git_operation_journal import GitOperationJournal
from aiagent_sandbox.git_worker_rpc import GitWorkerAuthority, GitWorkerService, build_git_worker_server
from test_verified_workspace_pg import verified_setup as _verified_setup  # noqa: F401

pytestmark = [pytest.mark.pg, pytest.mark.skipif(sys.platform != "linux", reason="isolated Git worker requires Linux")]


def test_projection_producer_rehydrates_snapshot_and_uses_isolated_worker(dbs, request, tmp_path):
    setup = request.getfixturevalue("_verified_setup")
    claim, binding_id, manifest, proof, source_receipt, wire, private = setup
    git = shutil.which("git")
    assert git
    repo = tmp_path / "repo"

    def git_run(*args: str) -> bytes:
        return subprocess.check_output([git, "-C", str(repo), *args], stderr=subprocess.DEVNULL)  # noqa: S603

    git_run("branch", "-m", "feat/source")
    dbs["owner"].one(
        "UPDATE agent.repository_bindings SET approved_branch='feat/source',generation=generation+1 "
        "WHERE tenant_id=%s AND id=%s RETURNING id",
        (claim.tenant_id, binding_id),
    )
    dbs["owner"].one(
        "UPDATE agent.repository_bindings SET approved_branch='feat/source',generation=generation+1 "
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
        private,
        deadline=time.monotonic() + 10,
    )
    journal_dir = tmp_path / "worker-journal"
    journal_dir.mkdir(mode=0o700)
    journal = GitOperationJournal(journal_dir.resolve(), b"j" * 32)
    service = GitWorkerService(
        IsolatedGitCommitWorker(repo.resolve(), Path(git).resolve(), "feat/source"),
        journal,
        tenant=claim.tenant_id,
        binding=binding_id,
        branch="feat/source",
        grant_key=b"g" * 32,
        transfer_key=b"t" * 32,
        result_key=b"s" * 32,
        worker_id="source-fixture",
        authority=GitWorkerAuthority(5),
    )

    async def fetch():
        endpoint = "unix:" + str(tmp_path / "source-worker.sock")
        server = build_git_worker_server(
            endpoint, b"r" * 32, service, allowed_uid=os.getuid(), enable_source_projection=True
        )
        await server.start()
        try:
            return await fetch_git_source_projection(
                dbs["tool_gateway"],
                claim,
                snapshot_id=snapshot.id,
                binding_id=binding_id,
                selected_paths=("a.py",),
                arm="bare",
                branch="feat/source",
                worker_endpoint=endpoint,
                rpc_key=b"r" * 32,
                grant_key=b"g" * 32,
                transfer_key=b"t" * 32,
                deadline=time.monotonic() + 20,
            )
        finally:
            await server.close()

    try:
        bundle = asyncio.run(fetch())
        assert bundle.manifest == manifest
        assert bundle.receipt == source_receipt
        assert bundle.selected_paths == ("a.py",) and bundle.recipe.argv[-3] == "bare"
        assert b"value = 42" in b"".join(bundle.chunks)
        assert "value = 42" not in repr(bundle)
        with pytest.raises((control.ControlError, ValueError)):
            asyncio.run(
                fetch_git_source_projection(
                    dbs["tool_gateway"],
                    replace(claim, owner_user_id=uuid7()),
                    snapshot_id=snapshot.id,
                    binding_id=binding_id,
                    selected_paths=("a.py",),
                    arm="bare",
                    branch="feat/source",
                    worker_endpoint="unix:" + str(tmp_path / "missing.sock"),
                    rpc_key=b"r" * 32,
                    grant_key=b"g" * 32,
                    transfer_key=b"t" * 32,
                    deadline=time.monotonic() + 5,
                )
            )
        with pytest.raises(ValueError):
            asyncio.run(
                fetch_git_source_projection(
                    dbs["tool_gateway"],
                    claim,
                    snapshot_id=uuid7(),
                    binding_id=binding_id,
                    selected_paths=("a.py",),
                    arm="bare",
                    branch="feat/source",
                    worker_endpoint="unix:" + str(tmp_path / "missing.sock"),
                    rpc_key=b"r" * 32,
                    grant_key=b"g" * 32,
                    transfer_key=b"t" * 32,
                    deadline=time.monotonic() + 5,
                )
            )
        with pytest.raises(InvalidPath):
            asyncio.run(
                fetch_git_source_projection(
                    dbs["tool_gateway"],
                    claim,
                    snapshot_id=snapshot.id,
                    binding_id=binding_id,
                    selected_paths=("../secret.py",),
                    arm="bare",
                    branch="feat/source",
                    worker_endpoint="unix:" + str(tmp_path / "missing.sock"),
                    rpc_key=b"r" * 32,
                    grant_key=b"g" * 32,
                    transfer_key=b"t" * 32,
                    deadline=time.monotonic() + 5,
                )
            )
    finally:
        journal.close()
