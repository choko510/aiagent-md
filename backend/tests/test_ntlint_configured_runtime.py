"""Explicit configuration is required for the development-only dry-run path."""

import asyncio

import pytest
from aiagent_core.config import ConfigError
from aiagent_domain.rpcwire import RpcError
from aiagent_gateways.ntlint_configured_runtime import configured_ntlint_runtime
from aiagent_gateways.ntlint_dry_run_service import NtlintDryRunServiceAdapter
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
