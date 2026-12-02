"""Combined integration tests (INT-J01..J04): unified migrations, flag-off baseline, and additive tool surface."""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from aiagent_core import config, migrate
from aiagent_domain import tools as domain_tools
from aiagent_runtime import adapter as runtime_adapter
from aiagent_runtime.agent import (
    STUBS,
    build_graph,
    format_multimodal_catalog,
    format_skill_catalog,
    make_mcp_tools,
    tool_surface,
)


def test_migrations_sequential_0001_to_0041() -> None:
    mig_dir = migrate.default_dir()
    files = sorted(p.name for p in mig_dir.iterdir() if p.is_file())
    ups: dict[int, str] = {}
    downs: dict[int, str] = {}
    for name in files:
        match = re.fullmatch(r"(\d{4})_(.+)\.(up|down)\.sql", name)
        assert match is not None, f"unexpected migration file name: {name}"
        ver = int(match.group(1))
        slug = match.group(2)
        kind = match.group(3)
        bucket = ups if kind == "up" else downs
        assert ver not in bucket, f"duplicate migration version {ver:04d} ({kind})"
        bucket[ver] = slug
    assert migrate.APP_SCHEMA_VERSION == 41
    expected = list(range(1, 42))
    assert sorted(ups) == expected
    assert sorted(downs) == expected
    assert ups == downs
    assert ups[29] == "autonomous_development"
    assert ups[30] == "mcp_authority"
    assert ups[31] == "skill_lifecycle"
    assert ups[32] == "multimodal_ingestion"
    assert ups[33] == "device_gateway_authority"
    assert ups[34] == "artifact_generation"
    assert ups[35] == "connector_framework"
    assert ups[36] == "intelligence_foundation"
    assert ups[37] == "change_intelligence"
    assert ups[38] == "event_ingestion"
    assert ups[39] == "next_wave_hardening"
    assert ups[40] == "next_wave_r2_hardening"
    assert ups[41] == "device_live_relay"
    assert ups[42] == "connector_mcp_live"
    assert ups[43] == "artifact_storage_and_mmi_verification"
    assert ups[44] == "intelligence_wex_canonical"
    assert ups[45] == "watch_event_automation_live"
    assert ups[46] == "marketplace_catalog_and_mcp_registry"


def test_combined_flag_off_and_production_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aiagent_api.browser_observe_routes import browser_live_observe_enabled
    from aiagent_api.change_routes import change_intelligence_enabled
    from aiagent_api.marketplace_routes import marketplace_availability_decision
    from aiagent_api.skills import skill_lifecycle_enabled
    from aiagent_artifact_generation.contracts import artgen_availability_decision
    from aiagent_connectors.service import connector_availability_decision
    from aiagent_event_ingestion.contracts import event_ingestion_availability_decision
    from aiagent_gateways.device_executor import device_real_drivers_enabled
    from aiagent_gateways.executors import from_env as executors_from_env
    from aiagent_gateways.mcp_executor import mcp_from_env
    from aiagent_intelligence import intelligence_availability_decision
    from aiagent_multimodal.limits import mmi_availability_decision
    from aiagent_web_extraction.service import web_extraction_availability_decision

    for var in (
        "AIAGENT_MCP_ENABLED",
        "MCP_ADAPTER_ENABLED",
        "AIAGENT_SKILLS_ENABLED",
        "AIAGENT_MMI_ENABLED",
        "AIAGENT_DEVICE_REAL_DRIVERS_ENABLED",
        "AIAGENT_DEVICE_GATEWAY_ATTESTED",
        "AIAGENT_BROWSER_LIVE_OBSERVE_ENABLED",
        "AIAGENT_ARTIFACT_GEN_ENABLED",
        "AIAGENT_ARTIFACT_GEN_ATTESTED_WORKER",
        "AIAGENT_CONNECTORS_ENABLED",
        "AIAGENT_WEB_EXTRACTION_ENABLED",
        "AIAGENT_WEB_EXTRACTION_ISOLATED_ATTESTED",
        "AIAGENT_INTELLIGENCE_ENABLED",
        "AIAGENT_INTELLIGENCE_ALLOW_PRODUCTION",
        "AIAGENT_CHANGE_INTELLIGENCE_ENABLED",
        "AIAGENT_EVENT_INGESTION_ENABLED",
        "AIAGENT_EVENT_INGESTION_ALLOW_PRODUCTION",
        "AIAGENT_MARKETPLACE_ENABLED",
        "AIAGENT_PROFILE",
    ):
        monkeypatch.delenv(var, raising=False)

    assert skill_lifecycle_enabled() is False
    assert browser_live_observe_enabled() is False
    assert change_intelligence_enabled() is False
    assert marketplace_availability_decision(profile="development") == (False, "MARKETPLACE_DISABLED")
    assert marketplace_availability_decision(profile="production", enabled=True) == (
        False,
        "MARKETPLACE_PRODUCTION_DISABLED",
    )
    assert mcp_from_env(None, None) is None
    assert mmi_availability_decision(profile="production") == (False, "MMI_PRODUCTION_DISABLED")
    assert device_real_drivers_enabled(profile="production") == (False, "DEVICE_REAL_DRIVERS_DISABLED")
    assert artgen_availability_decision(profile="development") == (False, "ARTGEN_DISABLED")
    assert artgen_availability_decision(profile="production", enabled_env="1") == (False, "ARTGEN_PRODUCTION_DISABLED")
    assert connector_availability_decision(profile="production") == (False, "CONNECTORS_DISABLED")
    assert web_extraction_availability_decision(profile="development") == (False, "WEB_EXTRACTION_DISABLED")
    assert web_extraction_availability_decision(profile="production", enabled=True) == (
        False,
        "WEB_EXTRACTION_PRODUCTION_DISABLED",
    )
    assert intelligence_availability_decision(profile="development") == (False, "INTELLIGENCE_DISABLED")
    assert intelligence_availability_decision(profile="production", enabled=True) == (
        False,
        "INTELLIGENCE_PRODUCTION_DISABLED",
    )
    assert event_ingestion_availability_decision(profile="development") == (False, "EVENT_INGESTION_DISABLED")
    assert event_ingestion_availability_decision(profile="production", enabled=True) == (
        False,
        "EVENT_INGESTION_PRODUCTION_DISABLED",
    )

    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    execs_off = executors_from_env(db=None, sentinel=None)
    assert "mcp" not in execs_off
    assert "skill" not in execs_off
    assert "multimodal" not in execs_off
    assert "device" not in execs_off
    assert "web_extraction" not in execs_off
    assert "artifact_gen" not in execs_off
    assert "connector" not in execs_off
    assert "intelligence" not in execs_off

    # Device real drivers are NOT wired into the normal runtime factory even when enabled in development (M1 / R2-02).
    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    dev_execs = executors_from_env(db=object(), sentinel=None)  # type: ignore[arg-type]
    assert "device" not in dev_execs
    assert "dev_github_pr" in dev_execs

    # Production with valid fixture isolation attestation + vault + proxy + ALL *_ENABLED=1 MUST FAIL CLOSED (M1).
    att_file = tmp_path / "isolation.json"
    att_file.write_text(json.dumps({k: True for k in config.REQUIRED_ATTESTATION}), encoding="utf-8")
    key_file = tmp_path / "connector.keys"
    key_file.write_text(json.dumps({"active": "v1", "keys": {"v1": "00" * 32}}), encoding="utf-8")
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_ISOLATION_ATTESTATION_FILE", str(att_file))
    monkeypatch.setenv("AIAGENT_CONNECTOR_KEYS_FILE", str(key_file))
    monkeypatch.setenv("AIAGENT_EGRESS_PROXY", "http://127.0.0.1:9999")
    for k in (
        "AIAGENT_DEVICE_REAL_DRIVERS_ENABLED",
        "AIAGENT_DEVICE_GATEWAY_ATTESTED",
        "AIAGENT_BROWSER_LIVE_OBSERVE_ENABLED",
        "AIAGENT_ARTIFACT_GEN_ENABLED",
        "AIAGENT_ARTIFACT_GEN_ATTESTED_WORKER",
        "AIAGENT_CONNECTORS_ENABLED",
        "AIAGENT_WEB_EXTRACTION_ENABLED",
        "AIAGENT_WEB_EXTRACTION_ISOLATED_ATTESTED",
        "AIAGENT_INTELLIGENCE_ENABLED",
        "AIAGENT_INTELLIGENCE_ALLOW_PRODUCTION",
        "AIAGENT_CHANGE_INTELLIGENCE_ENABLED",
        "AIAGENT_EVENT_INGESTION_ENABLED",
        "AIAGENT_EVENT_INGESTION_ALLOW_PRODUCTION",
        "AIAGENT_MARKETPLACE_ENABLED",
    ):
        monkeypatch.setenv(k, "1")
    assert connector_availability_decision(profile="production") == (False, "CONNECTORS_PRODUCTION_DISABLED")
    assert marketplace_availability_decision(profile="production") == (False, "MARKETPLACE_PRODUCTION_DISABLED")
    assert artgen_availability_decision(profile="production") == (False, "ARTGEN_PRODUCTION_DISABLED")
    assert web_extraction_availability_decision(profile="production") == (False, "WEB_EXTRACTION_PRODUCTION_DISABLED")
    assert intelligence_availability_decision(profile="production") == (False, "INTELLIGENCE_PRODUCTION_DISABLED")
    assert change_intelligence_enabled(profile="production") is False
    assert event_ingestion_availability_decision(profile="production") == (
        False,
        "EVENT_INGESTION_PRODUCTION_DISABLED",
    )
    assert device_real_drivers_enabled(profile="production") == (False, "DEVICE_PRODUCTION_DISABLED")
    assert browser_live_observe_enabled() is False
    prod_execs = executors_from_env(db=object(), sentinel=None)  # type: ignore[arg-type]
    assert not {"device", "web_extraction", "artifact_gen", "connector", "intelligence"} & set(prod_execs)
    assert {"mock_search", "http_fetch", "dev_github_pr"}.issubset(prod_execs)

    # Default / development baseline graph tool surfaces are preserved intact.
    assert tool_surface(build_graph("default", None)) == {"tools": ["read_file", "search", "send_message", "task"]}
    assert tool_surface(build_graph("development", None)) == {
        "tools": ["dev_github_pr", "read_file", "sandbox_exec", "search", "task"]
    }
    assert {
        "dev_github_pr",
        "skill_read",
        "ingest_file_readonly",
        "device_inspect_readonly",
        "device_action",
        "web_extract_artifact",
        "generate_artifact",
        "connector_invoke_readonly",
        "intelligence_analyze",
    }.issubset(domain_tools.TOOLS)


def test_combined_surface_composes_mcp_skill_and_multimodal_additively(monkeypatch: pytest.MonkeyPatch) -> None:
    mcp_specs = [
        {
            "name": "mcp_demo_echo",
            "description": "Echo tool from MCP provider.",
            "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        }
    ]
    skills = [
        {
            "installationId": "01940000-0000-7000-8000-000000000001",
            "name": "repo-guide",
            "version": "1.0.0",
            "description": "Style guide",
        }
    ]
    artifacts = [
        {
            "artifactId": "01940000-0000-7000-8000-000000000002",
            "format": "pdf",
            "displayName": "spec.pdf",
        }
    ]

    extra_tools = [
        *make_mcp_tools(mcp_specs),
        STUBS["skill_read"],
        STUBS["ingest_file_readonly"],
    ]
    prompt = "\n\n".join([format_skill_catalog(skills), format_multimodal_catalog(artifacts)])
    graph = build_graph("default", None, extra_tools=extra_tools, extra_system_prompt=prompt)
    assert tool_surface(graph) == {
        "tools": ["ingest_file_readonly", "mcp_demo_echo", "read_file", "search", "send_message", "skill_read", "task"]
    }

    # Verify adapter.run_segment composes MCP + Skills + Multimodal into a single build_graph invocation.
    captured: dict[str, Any] = {}

    class _FakeGraph:
        async def ainvoke(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {}

    def _capture_build_graph(
        profile: str,
        checkpointer: Any,
        *,
        max_input_tokens: int = 200_000,
        extra_tools: Any = None,
        extra_system_prompt: str = "",
    ) -> _FakeGraph:
        captured["profile"] = profile
        captured["extra_tools"] = [t.name for t in (extra_tools or ())]
        captured["extra_system_prompt"] = extra_system_prompt
        return _FakeGraph()

    class _FakeToolRpc:
        async def call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
            del payload
            if method == "tool.list_mcp_tools":
                return {"tools": mcp_specs}
            if method == "tool.list_run_skills":
                return {"skills": skills}
            if method == "tool.list_run_multimodal_artifacts":
                return {"artifacts": artifacts}
            raise AssertionError(f"unexpected rpc method: {method}")

    class _FakeGw:
        tool = _FakeToolRpc()

    class _FakeDb:
        @contextmanager
        def conn(self) -> Any:
            yield None

    class _StopAfterGraphBuild(RuntimeError):
        pass

    async def _fake_context_eligible(_rc: Any) -> Any:
        return None

    async def _fake_maybe_compact(_rc: Any, *, auto_if_needed: bool = True) -> Any:
        del auto_if_needed
        return None

    monkeypatch.setattr(runtime_adapter, "build_graph", _capture_build_graph)
    monkeypatch.setattr(runtime_adapter, "context_eligible", _fake_context_eligible)
    monkeypatch.setattr(runtime_adapter, "maybe_compact_context", _fake_maybe_compact)
    monkeypatch.setattr(runtime_adapter.control, "framework_ref", lambda *_args: None)
    monkeypatch.setattr(runtime_adapter.control, "discard_framework_ref", lambda *_args: None)
    monkeypatch.setattr(
        runtime_adapter.control, "transcript", lambda *_args: (_ for _ in ()).throw(_StopAfterGraphBuild())
    )

    class _Claim:
        tenant_id = "t1"
        owner_user_id = "u1"
        task_id = "task1"
        run_id = "run1"
        lease_epoch = 1
        goal_revision = 1
        worker_ref = "w1"
        restore_incarnation = 1

        def to_wire(self) -> dict[str, Any]:
            return {
                "tenantId": self.tenant_id,
                "ownerUserId": self.owner_user_id,
                "taskId": self.task_id,
                "runId": self.run_id,
                "leaseEpoch": self.lease_epoch,
                "goalRevision": self.goal_revision,
                "workerRef": self.worker_ref,
                "restoreIncarnation": self.restore_incarnation,
            }

    rt = runtime_adapter.DeepAgentsRuntime(_FakeDb(), "postgresql://unused", _FakeGw())  # type: ignore[arg-type]
    outcome = asyncio.run(rt.run_segment(_Claim(), "default"))  # type: ignore[arg-type]
    assert outcome.status == "REBUILD"

    assert captured["profile"] == "default"
    assert sorted(captured["extra_tools"]) == ["ingest_file_readonly", "mcp_demo_echo", "skill_read"]
    assert "<enabled_skills>" in captured["extra_system_prompt"]
    assert "repo-guide@1.0.0" in captured["extra_system_prompt"]
    assert "spec.pdf" in captured["extra_system_prompt"]
    assert "ingest_file_readonly" in captured["extra_system_prompt"]

    # INT-01: When Next-Wave tool flags are enabled, run_segment queries tool.list_run_capabilities additively
    # (never exposing device_* stubs and preserving flag-off defaults above).
    monkeypatch.setenv("AIAGENT_ARTIFACT_GEN_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_WEB_EXTRACTION_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_INTELLIGENCE_ENABLED", "1")

    class _FakeToolRpcNextWave:
        async def call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
            del payload
            if method == "tool.list_mcp_tools":
                return {"tools": []}
            if method == "tool.list_run_skills":
                return {"skills": []}
            if method == "tool.list_run_multimodal_artifacts":
                return {"artifacts": []}
            if method == "tool.list_run_capabilities":
                return {"tools": ["generate_artifact", "web_extract_artifact", "intelligence_analyze"]}
            raise AssertionError(f"unexpected rpc method: {method}")

    class _FakeGwNextWave:
        tool = _FakeToolRpcNextWave()

    rt_nw = runtime_adapter.DeepAgentsRuntime(_FakeDb(), "postgresql://unused", _FakeGwNextWave())  # type: ignore[arg-type]
    assert asyncio.run(rt_nw.run_segment(_Claim(), "default")).status == "REBUILD"  # type: ignore[arg-type]
    assert sorted(captured["extra_tools"]) == ["generate_artifact", "intelligence_analyze", "web_extract_artifact"]
    assert "device_action" not in captured["extra_tools"]
    assert "device_inspect_readonly" not in captured["extra_tools"]


def test_mcp_from_env_rejects_duplicate_and_mismatched_provider_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    import json as _json

    from aiagent_core.config import ConfigError
    from aiagent_gateways.mcp_executor import mcp_from_env

    class _ReadyAuthority:
        def __init__(self, _db: Any, *, require_core_run: bool = True) -> None:
            self.require_core_run = require_core_run

        def schema_ready(self) -> bool:
            return True

    monkeypatch.setattr("aiagent_gateways.mcp_authority.PostgresMcpAuthority", _ReadyAuthority)
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_MCP_ENABLED", "1")
    monkeypatch.setenv("MCP_ADAPTER_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_EGRESS_PROXY", "http://127.0.0.1:3128")

    prov = {
        "provider_id": "dup_p",
        "tenant_id": "01940000-0000-7000-8000-000000000001",
        "owner_user_id": "01940000-0000-7000-8000-000000000002",
        "display_name": "Dup MCP",
        "endpoint": "http://127.0.0.1:18080/mcp",
        "allow_loopback_for_tests": True,
    }
    monkeypatch.setenv("AIAGENT_MCP_PROVIDERS_JSON", _json.dumps([prov, prov]))
    with pytest.raises(ConfigError, match="duplicate MCP provider_id"):
        mcp_from_env(object(), object())

    monkeypatch.setenv("AIAGENT_MCP_PROVIDERS_JSON", _json.dumps({"other_key": prov}))
    with pytest.raises(ConfigError, match="mismatches provider_id"):
        mcp_from_env(object(), object())


def test_skill_executor_capability_is_advisory_and_dev_pr_receipt_url_strict() -> None:
    from types import SimpleNamespace

    from aiagent_gateways.dev_github_executor import validate_pr_receipt
    from aiagent_gateways.skill_executor import SkillToolExecutor

    release = SimpleNamespace(
        manifest=SimpleNamespace(requested_capabilities=["tool:search", "tool:dev_github_pr", "tool:nonexistent"])
    )
    decision = SkillToolExecutor._effective_decision(release, "default")
    # Default profile exposes search & send_message; dev_github_pr and nonexistent must not survive.
    assert sorted(decision.effective) == ["tool:search"]

    common_kwargs = {
        "expected_repo": "org/repo",
        "expected_branch": "feat/x",
        "expected_sha": "a" * 40,
        "expected_base": "main",
        "expected_draft": True,
        "expected_title": "PR",
        "expected_body": "Body",
        "api_host": "api.github.com",
    }
    base_item = {
        "number": 12,
        "html_url": "https://github.com/org/repo/pull/12",
        "head": {"sha": "a" * 40, "ref": "feat/x", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
        "draft": True,
        "title": "PR",
        "body": "Body",
    }
    assert validate_pr_receipt(base_item, **common_kwargs) == (12, "https://github.com/org/repo/pull/12")
    for bad_url in (
        "http://github.com/org/repo/pull/12",
        "https://user@github.com/org/repo/pull/12",
        "https://github.com:8443/org/repo/pull/12",
        "https://github.com/org/repo/pull/12?x=1",
        "https://github.com/org/repo/pull/12#frag",
        "https://github.com:[invalid/org/repo/pull/12",
    ):
        assert validate_pr_receipt({**base_item, "html_url": bad_url}, **common_kwargs) is None
