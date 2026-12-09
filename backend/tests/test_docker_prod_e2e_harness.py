"""Unit tests for the R1-04 Real Production Compose E2E harness, overlay, and mock LLM provider."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml  # type: ignore[import-untyped]
from aiagent_core.config import Secret
from aiagent_gateways.providers import AnthropicProvider, validate_provider_endpoint

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = REPO_ROOT / "backend" / "tools"
OVERLAY_PATH = REPO_ROOT / "deploy" / "compose" / "compose.prod-e2e.test.yaml"


def _load_tool_module(name: str) -> Any:
    path = TOOLS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"e2e_tool_{name}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


e2e_mod = _load_tool_module("docker_prod_e2e")
mock_mod = _load_tool_module("mock_llm_provider")


# ------------------------------------------------------------------ 20-step checklist & report contract
def test_step_manifest_covers_all_20_mandatory_steps() -> None:
    manifest = e2e_mod.STEP_MANIFEST
    assert len(manifest) == 20
    assert [n for n, _ in manifest] == list(range(1, 21))
    names = [name for _, name in manifest]
    assert len(set(names)) == 20

    harness = e2e_mod.ProdComposeE2EHarness(repo_root=REPO_ROOT)
    dispatch = harness._step_dispatch()
    assert [(n, name) for n, name, _ in dispatch] == list(manifest)
    assert all(callable(fn) for _, _, fn in dispatch)


def test_required_production_images_and_honesty_constants() -> None:
    assert set(e2e_mod.REQUIRED_IMAGES) == {"api", "runtime", "gateways", "sentinel", "migrate", "cell"}
    assert e2e_mod.EXPECTED_SCHEMA_VERSION == 62
    assert e2e_mod.PROVIDER_MODE == "local_test_fixture_via_sentinel"
    assert e2e_mod.LIVE_EXTERNAL_PROVIDER_VERIFIED is False


def test_build_report_schema_and_honesty_fields() -> None:
    steps = [
        e2e_mod.StepResult(step=n, name=name, status="PASS", duration_s=0.1, evidence={"ok": True})
        for n, name in e2e_mod.STEP_MANIFEST
    ]
    report = e2e_mod.build_report(
        steps=steps,
        profile="core-2g",
        image_prefix="aiagent",
        tag="dev",
        project="aiagent-r1e2e-test",
        started_at="2026-12-09T00:00:00Z",
        finished_at="2026-12-09T00:01:00Z",
        duration_s=60.0,
    )
    assert report["campaign"] == "R1-04"
    assert report["providerMode"] == "local_test_fixture_via_sentinel"
    assert report["liveExternalProviderVerified"] is False
    assert report["ok"] is True
    assert report["passedCount"] == 20
    assert report["failedCount"] == 0
    assert len(report["steps"]) == 20
    for idx, entry in enumerate(report["steps"], start=1):
        assert set(entry.keys()) == {"step", "name", "status", "durationS", "evidence"}
        assert entry["step"] == idx
        assert entry["status"] == "PASS"


def test_harness_run_all_success_and_cli_exit_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = e2e_mod.ProdComposeE2EHarness(repo_root=REPO_ROOT, project="aiagent-unit-ok")
    for _, _, fn in harness._step_dispatch():
        monkeypatch.setattr(harness, fn.__name__, lambda: {"mocked": True})

    report = harness.run_all()
    assert report["ok"] is True
    assert report["passedCount"] == 20
    assert report["failedCount"] == 0
    assert report["providerMode"] == "local_test_fixture_via_sentinel"
    assert report["liveExternalProviderVerified"] is False

    out_file = tmp_path / "report.json"
    monkeypatch.setattr(e2e_mod, "ProdComposeE2EHarness", lambda **_kw: harness)
    rc = e2e_mod.main(["--out", str(out_file)])
    assert rc == 0
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved["ok"] is True
    assert saved["passedCount"] == 20


def test_harness_run_all_failure_runs_teardown_and_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = e2e_mod.ProdComposeE2EHarness(repo_root=REPO_ROOT, project="aiagent-unit-fail")
    teardown_called = False

    for step_num, _, fn in harness._step_dispatch():
        if step_num == 5:

            def _boom() -> dict[str, Any]:
                raise RuntimeError("attestation probe failed")

            monkeypatch.setattr(harness, fn.__name__, _boom)
        elif step_num == 20:

            def _teardown() -> dict[str, Any]:
                nonlocal teardown_called
                teardown_called = True
                return {"composeDownRc": 0, "workdirRemoved": True}

            monkeypatch.setattr(harness, fn.__name__, _teardown)
        else:
            monkeypatch.setattr(harness, fn.__name__, lambda: {"ok": True})

    report = harness.run_all()
    assert teardown_called is True
    assert report["ok"] is False
    assert report["failedCount"] == 15  # steps 5..19
    assert report["passedCount"] == 5  # steps 1..4 + step 20 teardown
    assert report["steps"][4]["status"] == "FAIL"
    assert "attestation probe failed" in report["steps"][4]["evidence"]["error"]
    assert report["steps"][19]["status"] == "PASS"

    out_file = tmp_path / "fail-report.json"
    monkeypatch.setattr(e2e_mod, "ProdComposeE2EHarness", lambda **_kw: harness)
    rc = e2e_mod.main(["--out", str(out_file)])
    assert rc == 1


# ------------------------------------------------------------------ Production-profile overlay invariants
def test_prod_e2e_overlay_preserves_production_invariants() -> None:
    assert OVERLAY_PATH.is_file()
    summary = e2e_mod.validate_overlay_production_invariants(OVERLAY_PATH)
    assert summary["e2eNetworkInternal"] is True
    assert summary["e2eNetworkServices"] == ["e2e-world", "sentinel"]
    assert summary["fakeModelEnabled"] is False
    assert summary["profilePreserved"] == "production"
    # Verify the configured Anthropic URL passes production SSRF/HTTPS validation!
    validated = validate_provider_endpoint(summary["anthropicUrl"], external_recipient=True, profile="production")
    assert validated == "https://e2e-world:8443/v1/messages"


def test_overlay_validator_rejects_dev_profile_or_fakemodel(tmp_path: Path) -> None:
    base = yaml.safe_load(OVERLAY_PATH.read_text(encoding="utf-8"))

    # Reject AIAGENT_PROFILE=development
    bad_prof = json.loads(json.dumps(base))
    bad_prof["services"]["model-gateway"]["environment"]["AIAGENT_PROFILE"] = "development"
    p1 = tmp_path / "bad_prof.yaml"
    p1.write_text(yaml.safe_dump(bad_prof), encoding="utf-8")
    with pytest.raises(ValueError, match="AIAGENT_PROFILE"):
        e2e_mod.validate_overlay_production_invariants(p1)

    # Reject FakeModel
    bad_fake = json.loads(json.dumps(base))
    bad_fake["services"]["model-gateway"]["environment"]["AIAGENT_MODEL"] = "fake-gateway"
    p2 = tmp_path / "bad_fake.yaml"
    p2.write_text(yaml.safe_dump(bad_fake), encoding="utf-8")
    with pytest.raises(ValueError, match="FakeModel"):
        e2e_mod.validate_overlay_production_invariants(p2)

    # Reject attaching runtime to e2e-egress
    bad_net = json.loads(json.dumps(base))
    bad_net["services"]["runtime"] = {"networks": ["e2e-egress"]}
    p3 = tmp_path / "bad_net.yaml"
    p3.write_text(yaml.safe_dump(bad_net), encoding="utf-8")
    with pytest.raises(ValueError, match="sentinel and e2e-world"):
        e2e_mod.validate_overlay_production_invariants(p3)

    # Reject plain HTTP Anthropic URL
    bad_http = json.loads(json.dumps(base))
    bad_http["services"]["model-gateway"]["environment"]["AIAGENT_ANTHROPIC_URL"] = "http://e2e-world:8099/v1/messages"
    p4 = tmp_path / "bad_http.yaml"
    p4.write_text(yaml.safe_dump(bad_http), encoding="utf-8")
    with pytest.raises(ValueError, match="https://e2e-world:"):
        e2e_mod.validate_overlay_production_invariants(p4)


# ------------------------------------------------------------------ Mock LLM provider HTTP protocol tests
def test_mock_llm_provider_http_and_anthropic_streaming_protocol(tmp_path: Path) -> None:
    log_path = tmp_path / "requests.jsonl"
    srv, _thread = mock_mod.start_mock_server("127.0.0.1", 0, request_log=log_path)
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    secret_key = "sk-ant-e2e-unit-secret-do-not-log"

    try:
        with httpx.Client(base_url=base, timeout=5.0) as client:
            # 1. /healthz and /allowed-probe
            hz = client.get("/healthz")
            assert hz.status_code == 200
            assert hz.json()["providerMode"] == "local_test_fixture_via_sentinel"

            probe = client.get("/allowed-probe")
            assert probe.status_code == 200
            assert probe.json()["ok"] is True

            # 2. /v1/models requires x-api-key
            assert client.get("/v1/models").status_code == 401
            models_resp = client.get("/v1/models", headers={"x-api-key": secret_key, "anthropic-version": "2023-06-01"})
            assert models_resp.status_code == 200
            model_ids = [m["id"] for m in models_resp.json()["data"]]
            assert "claude-sonnet-5-5" in model_ids

            # 3. /v1/messages requires x-api-key
            assert (
                client.post(
                    "/v1/messages",
                    json={
                        "model": "claude-sonnet-5-5",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                ).status_code
                == 401
            )

            # 4. Non-streaming JSON response
            non_stream = client.post(
                "/v1/messages",
                headers={"x-api-key": secret_key, "anthropic-version": "2023-06-01"},
                json={
                    "model": "claude-sonnet-5-5",
                    "max_tokens": 64,
                    "stream": False,
                    "messages": [{"role": "user", "content": "ping"}],
                },
            )
            assert non_stream.status_code == 200
            ns_data = non_stream.json()
            assert ns_data["role"] == "assistant"
            assert ns_data["content"][0]["text"] == mock_mod.DEFAULT_RESPONSE_TEXT

        # 5. Real AnthropicProvider streaming SSE integration!
        provider = AnthropicProvider(
            Secret(secret_key),
            proxy=None,
            url=f"{base}/v1/messages",
            external_recipient=False,
        )

        async def _collect() -> tuple[list[str], list[dict[str, int]], bool]:
            texts: list[str] = []
            usages: list[dict[str, int]] = []
            stopped = False
            async for ev in provider.stream(
                "claude-sonnet-5-5",
                "system prompt",
                [{"kind": "user", "content": "hello"}],
                [],
            ):
                if ev.type == "text":
                    texts.append(ev.text)
                elif ev.type == "usage":
                    usages.append(ev.usage)
                elif ev.type == "stop":
                    stopped = True
            return texts, usages, stopped

        texts, usages, stopped = asyncio.run(_collect())
        assert "".join(texts) == mock_mod.DEFAULT_RESPONSE_TEXT
        assert stopped is True
        assert any(u.get("input_tokens") == 42 for u in usages)
        assert any(u.get("output_tokens") == 16 for u in usages)

        # 6. Request log never leaks API key
        log_text = log_path.read_text(encoding="utf-8")
        assert secret_key not in log_text
        entries = [json.loads(line) for line in log_text.strip().splitlines()]
        assert any(e.get("path") == "/v1/messages" and e.get("stream") is True for e in entries)
    finally:
        srv.shutdown()
        srv.server_close()
