"""FastAPI routes & Tool Gateway executor integration tests for AI-02 Artifact Generation."""

from __future__ import annotations

from pathlib import Path

import pytest
from aiagent_api.artifact_gen_routes import build_artifact_gen_router
from aiagent_artifact_generation.store import InMemoryArtifactGenStore
from aiagent_core.commands import Scope
from aiagent_gateways.artifact_gen_executor import ArtifactGenToolExecutor
from aiagent_gateways.executors import ExecutorFailed
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient


def _make_test_app(
    tmp_path: Path,
    *,
    profile: str = "test",
) -> TestClient:
    store = InMemoryArtifactGenStore()
    app = FastAPI()

    async def auth_scope(x_test_user: str | None = Header(default="u1")) -> Scope:
        if x_test_user == "u1":
            return Scope(
                tenant_id="01940000-0000-7000-8000-000000000001",
                user_id="01940000-0000-7000-8000-000000000101",
                workspace_id="01940000-0000-7000-8000-000000000201",
            )
        if x_test_user == "u2":
            return Scope(
                tenant_id="01940000-0000-7000-8000-000000000001",
                user_id="01940000-0000-7000-8000-000000000102",
                workspace_id="01940000-0000-7000-8000-000000000202",
            )
        raise HTTPException(401, "unauthenticated")

    router = build_artifact_gen_router(
        lambda: None,
        auth_scope,
        blob_root=tmp_path / "api_blobs",
        store=store,
        profile=profile,
    )
    app.include_router(router)
    return TestClient(app)


def test_api_flag_off_and_production_fail_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("AIAGENT_ARTIFACT_GEN_ENABLED", raising=False)
    monkeypatch.delenv("AIAGENT_ARTIFACT_GEN_ATTESTED_WORKER", raising=False)
    client_off = _make_test_app(tmp_path, profile="development")

    caps = client_off.get("/v1/artifacts/generated/capabilities")
    assert caps.status_code == 200
    assert caps.json()["enabled"] is False
    assert caps.json()["reason"] == "ARTGEN_DISABLED"

    denied = client_off.get("/v1/artifacts/generated")
    assert denied.status_code == 503
    assert denied.json()["detail"]["error"] == "ARTGEN_DISABLED"

    monkeypatch.setenv("AIAGENT_ARTIFACT_GEN_ENABLED", "1")
    client_prod = _make_test_app(tmp_path / "prod", profile="production")
    caps_prod = client_prod.get("/v1/artifacts/generated/capabilities")
    assert caps_prod.status_code == 200
    assert caps_prod.json()["enabled"] is False
    assert caps_prod.json()["reason"] == "ARTGEN_PRODUCTION_DISABLED"
    assert client_prod.get("/v1/artifacts/generated").status_code == 503


def test_api_end_to_end_generate_preview_download_revise_and_owner_fencing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AIAGENT_ARTIFACT_GEN_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_ARTIFACT_GEN_KEY", "22" * 32)
    client = _make_test_app(tmp_path, profile="test")

    caps = client.get("/v1/artifacts/generated/capabilities")
    assert caps.status_code == 200
    assert caps.json()["enabled"] is True
    assert caps.json()["encryptedAtRest"] is True

    create_res = client.post(
        "/v1/artifacts/generated",
        headers={"X-Test-User": "u1"},
        json={
            "schemaVersion": "1.0",
            "format": "pptx",
            "fileName": "提案資料.pptx",
            "plan": {
                "title": "提案資料",
                "aspectRatio": "16:9",
                "slides": [
                    {"layout": "title", "title": "表紙"},
                    {"layout": "title_content", "title": "課題", "bullets": ["手作業削減"]},
                    {"layout": "title_content", "title": "結論v1", "bullets": ["初版"]},
                ],
            },
        },
    )
    assert create_res.status_code == 201, create_res.text
    v1 = create_res.json()["artifact"]
    v1_id = v1["artifactId"]
    assert v1["version"] == 1

    # Owner u2 cannot read, preview, download, revise, or delete u1's artifact (404).
    assert client.get(f"/v1/artifacts/generated/{v1_id}", headers={"X-Test-User": "u2"}).status_code == 404
    assert client.get(f"/v1/artifacts/generated/{v1_id}/preview", headers={"X-Test-User": "u2"}).status_code == 404
    assert client.get(f"/v1/artifacts/generated/{v1_id}/download", headers={"X-Test-User": "u2"}).status_code == 404
    assert (
        client.post(
            f"/v1/artifacts/generated/{v1_id}/revise",
            headers={"X-Test-User": "u2"},
            json={"title": "Hijack"},
        ).status_code
        == 404
    )
    assert client.delete(f"/v1/artifacts/generated/{v1_id}", headers={"X-Test-User": "u2"}).status_code == 404

    # Revise slide 3 for u1 -> v2
    rev_res = client.post(
        f"/v1/artifacts/generated/{v1_id}/revise",
        headers={"X-Test-User": "u1"},
        json={
            "slideUpdates": [
                {
                    "slideNumber": 3,
                    "slide": {"layout": "title_content", "title": "結論v2", "bullets": ["改訂"]},
                }
            ]
        },
    )
    assert rev_res.status_code == 201
    v2_id = rev_res.json()["artifact"]["artifactId"]
    assert rev_res.json()["artifact"]["version"] == 2
    assert rev_res.json()["artifact"]["parentArtifactId"] == v1_id

    # Visual preview explicitly unavailable for office pptx
    vis = client.get(f"/v1/artifacts/generated/{v2_id}/preview?mode=visual", headers={"X-Test-User": "u1"})
    assert vis.status_code == 200
    assert vis.json()["preview"]["available"] is False
    assert vis.json()["preview"]["reason"] == "OFFICE_RASTER_PREVIEW_UNAVAILABLE"

    # Authenticated download returns valid PPTX bytes with nosniff + sandbox CSP
    dl = client.get(f"/v1/artifacts/generated/{v2_id}/download", headers={"X-Test-User": "u1"})
    assert dl.status_code == 200
    assert dl.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in dl.headers["content-security-policy"]
    assert dl.content[:2] == b"PK"

    # Revoke v1 -> v1 becomes gone (410) while v2 remains downloadable
    del_res = client.delete(f"/v1/artifacts/generated/{v1_id}", headers={"X-Test-User": "u1"})
    assert del_res.status_code == 200
    assert client.get(f"/v1/artifacts/generated/{v1_id}/download", headers={"X-Test-User": "u1"}).status_code == 410
    assert client.get(f"/v1/artifacts/generated/{v2_id}/download", headers={"X-Test-User": "u1"}).status_code == 200


@pytest.mark.asyncio
async def test_gateway_executor_requires_enabled_and_admission_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AIAGENT_ARTIFACT_GEN_ENABLED", raising=False)
    ex = ArtifactGenToolExecutor(db=None)  # type: ignore[arg-type]
    with pytest.raises(ExecutorFailed, match="no admission context"):
        await ex.execute("ek1", {}, None)

    ex.context["ek1"] = {
        "tenant_id": "t",
        "owner_user_id": "u",
        "task_id": "tk",
        "run_id": "rn",
        "lease_epoch": 1,
        "goal_revision": 1,
        "worker_ref": "w",
        "restore_incarnation": 1,
    }
    with pytest.raises(ExecutorFailed, match="ARTGEN_DISABLED"):
        await ex.execute("ek1", {"format": "html", "fileName": "a.html", "plan": {}}, None)
