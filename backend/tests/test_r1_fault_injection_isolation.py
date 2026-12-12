"""CAMP-K R1 / SPEC-GAP-0107: Production Fault Injection Isolation tests.

Proves via real subprocesses and unit checks that:
1. Outside AIAGENT_PROFILE=test (production, development, unset, invalid),
   AIAGENT_FAULT is rejected at daemon startup with ConfigError.
2. Outside AIAGENT_PROFILE=test, calling _fault / maybe_fault across all 4 core
   daemons (relay, model_gateway, tool_gateway, agent) is strictly fail-closed
   and NEVER calls os._exit(137).
3. Under AIAGENT_PROFILE=test, fault injection continues to work (exit 137) so
   existing crash-recovery tests remain intact.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from aiagent_core import config, fault_injection, service


def _run_py(code: str, env_overrides: dict[str, str | None]) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    for k, v in env_overrides.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize("profile", ["production", "development", None, "staging_invalid"])
def test_validate_fault_injection_rejects_non_test_profiles(profile: str | None) -> None:
    env: dict[str, str] = {"AIAGENT_FAULT": "relay_after_claim"}
    if profile is not None:
        env["AIAGENT_PROFILE"] = profile
    assert fault_injection.is_fault_injection_allowed(env) is False
    with pytest.raises(config.ConfigError, match="AIAGENT_FAULT is forbidden"):
        fault_injection.validate_fault_injection_config(env)


def test_lifecycle_startup_rejects_aiagent_fault_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_FAULT", "model_after_response")
    with pytest.raises(config.ConfigError, match="AIAGENT_FAULT is forbidden"):
        service.Lifecycle("model-gateway")


def test_validate_fault_injection_allows_test_profile() -> None:
    env = {"AIAGENT_PROFILE": "test", "AIAGENT_FAULT": "relay_after_claim"}
    assert fault_injection.is_fault_injection_allowed(env) is True
    fault_injection.validate_fault_injection_config(env)


@pytest.mark.parametrize("profile", ["production", "development", None])
@pytest.mark.parametrize(
    "module_stmt",
    [
        "from aiagent_core.relay import _fault; _fault('relay_after_claim')",
        "from aiagent_gateways.model_gateway import fault; fault('model_after_response')",
        "from aiagent_gateways.tool_gateway import fault; fault('gateway_after_send')",
        "from aiagent_runtime.agent import fault; fault('worker_after_step')",
    ],
)
def test_subprocess_fault_is_noop_outside_test_profile(profile: str | None, module_stmt: str) -> None:
    r = _run_py(
        f"{module_stmt}; print('SURVIVED')",
        {
            "AIAGENT_PROFILE": profile,
            "AIAGENT_FAULT": "relay_after_claim,model_after_response,gateway_after_send,worker_after_step",
        },
    )
    assert r.returncode == 0, f"Process exited unexpectedly ({r.returncode}): {r.stderr}"
    assert "SURVIVED" in r.stdout


def test_subprocess_fault_triggers_137_in_test_profile() -> None:
    r = _run_py(
        "from aiagent_core.relay import _fault; _fault('relay_after_claim'); print('SHOULD_NOT_PRINT')",
        {"AIAGENT_PROFILE": "test", "AIAGENT_FAULT": "relay_after_claim"},
    )
    assert r.returncode == 137
    assert "SHOULD_NOT_PRINT" not in r.stdout


def test_create_app_rejects_fault_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    from aiagent_api.app import create_app
    from aiagent_core.config import ConfigError

    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_FAULT", "relay_after_claim")
    with pytest.raises(ConfigError, match="AIAGENT_FAULT"):
        create_app()
