"""Explicit configuration is required for the development-only dry-run path."""

import asyncio

import pytest
from aiagent_core.config import ConfigError
from aiagent_development.code_intelligence.git_proof import GitTreeProof
from aiagent_development.code_intelligence.models import Coverage, Identity
from aiagent_development.code_intelligence.projection import (
    ProjectionFile,
    ProjectionManifest,
    projection_manifest_digest,
)
from aiagent_development.code_intelligence.projection_stream import ProjectionStreamReceipt
from aiagent_domain.rpcwire import RpcError
from aiagent_gateways.ntlint_configured_runtime import configured_ntlint_runtime
from aiagent_gateways.ntlint_dry_run_service import NtlintDryRunProjection, NtlintDryRunServiceAdapter
from aiagent_sandbox.ntlint_source_worker import serve_configured_worker


def test_runtime_and_source_worker_remain_disabled_without_explicit_development_configuration(monkeypatch):
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.delenv("AIAGENT_NTLINT_DRY_RUN_ENABLED", raising=False)
    assert configured_ntlint_runtime(None) is None
    monkeypatch.setenv("AIAGENT_NTLINT_DRY_RUN_ENABLED", "1")
    with pytest.raises(ConfigError, match="unavailable in production"):
        configured_ntlint_runtime(None)
    with pytest.raises(ConfigError, match="isolated development Cell"):
        asyncio.run(serve_configured_worker())
    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.delenv("AIAGENT_NTLINT_ISOLATED_WORKER", raising=False)
    with pytest.raises(ConfigError, match="isolated development Cell"):
        asyncio.run(serve_configured_worker())


@pytest.mark.asyncio
async def test_dry_run_service_rejects_concurrent_execution(monkeypatch):
    service = NtlintDryRunServiceAdapter(None)
    entered, release = asyncio.Event(), asyncio.Event()

    async def run_one(_scope, _paths, _arm):
        entered.set()
        await release.wait()
        return {"status": "done"}

    monkeypatch.setattr(service, "_run", run_one)
    first = asyncio.create_task(service.run({}, ("a.py",), "bare"))
    await asyncio.wait_for(entered.wait(), 1)
    with pytest.raises(RpcError, match="NTLINT_RUNNER_BUSY"):
        await service.run({}, ("a.py",), "bare")
    release.set()
    assert await first == {"status": "done"}


@pytest.mark.asyncio
async def test_candidates_preserve_approved_recipe_order():
    identity = Identity("tenant", "owner", "binding", "1", "a" * 40)
    files = (
        ProjectionFile("a_test.py", "b" * 40, "c" * 64, 1),
        ProjectionFile("z_test.py", "d" * 40, "e" * 64, 1),
    )
    manifest = ProjectionManifest(identity, "f" * 40, files, 2, Coverage.PARTIAL, ())
    receipt = ProjectionStreamReceipt("1" * 64, 100, 2)
    projection = NtlintDryRunProjection(
        manifest, receipt, GitTreeProof(b"commit", ()), (b"synthetic",), ("z_test.py", "a_test.py"), "bare"
    )

    class Runtime:
        def projection(self, _scope):
            return projection

    scope = {
        "tenantId": "tenant",
        "ownerUserId": "owner",
        "commitSha": "a" * 40,
        "workspaceRevision": "1",
        "manifestSha256": projection_manifest_digest(manifest),
        "sourceSha256": receipt.sha256,
        "sourceBytes": receipt.byte_length,
    }
    result = await NtlintDryRunServiceAdapter(Runtime()).candidates(scope)
    assert [item["path"] for item in result["files"]] == ["z_test.py", "a_test.py"]
