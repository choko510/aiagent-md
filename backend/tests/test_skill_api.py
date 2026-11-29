from __future__ import annotations

import io
import zipfile
from pathlib import Path
from types import SimpleNamespace

from aiagent_api.skills import build_skills_router
from aiagent_skills.contracts import InstallationState
from aiagent_skills.quarantine import QuarantineStore
from aiagent_skills.registry import InMemorySkillStore, SkillRegistry
from fastapi import FastAPI
from fastapi.testclient import TestClient

TENANT = "018f0000-0000-7000-8000-000000000001"
OWNER = "018f0000-0000-7000-8000-000000000002"


def make_zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "SKILL.md",
            "---\nname: api-demo\ndescription: API lifecycle demo.\nversion: 1.0.0\n"
            "allowed-tools: tool:web.search\n---\n\n# Demo\n\nbody\n",
        )
    return buffer.getvalue()


def build_client(tmp_path: Path, *, policy: str = "policy:1") -> tuple[TestClient, SkillRegistry]:
    store = InMemorySkillStore()
    registry = SkillRegistry(
        store,
        quarantine=QuarantineStore(tmp_path / "q"),
        run_authorizer=lambda _tenant, _run, _owner: True,
    )
    app = FastAPI()
    app.include_router(
        build_skills_router(
            registry_factory=lambda: registry,
            scope_dep=lambda: SimpleNamespace(tenant_id=TENANT, user_id=OWNER, workspace_id="ws"),
            policy_revision=policy,
        )
    )
    return TestClient(app), registry


def _approve(
    client: TestClient,
    *,
    action: str,
    release_id: str,
    content_digest: str,
    key: str,
    expected_revision: int = 0,
    installation_id: str | None = None,
    target_release_id: str | None = None,
    enable_after: bool = False,
    reenable: bool = False,
) -> str:
    payload: dict[str, object] = {
        "action": action,
        "releaseId": release_id,
        "expectedContentDigest": content_digest,
        "expectedRevision": expected_revision,
        "enableAfter": enable_after,
        "reenable": reenable,
    }
    if installation_id is not None:
        payload["installationId"] = installation_id
    if target_release_id is not None:
        payload["targetReleaseId"] = target_release_id
    resp = client.post("/v1/extensions/skills/approvals", json=payload, headers={"Idempotency-Key": f"apr-{key}"})
    assert resp.status_code == 201, resp.text
    return str(resp.json()["receipt"]["result"]["approvalId"])


def test_api_ingest_install_enable_and_preview(tmp_path: Path) -> None:
    client, registry = build_client(tmp_path)
    response = client.post(
        "/v1/extensions/skills/ingest",
        content=make_zip(),
        headers={"Content-Type": "application/zip", "Idempotency-Key": "api-ingest"},
    )
    assert response.status_code == 201, response.text
    receipt = response.json()["receipt"]
    release_id = receipt["releaseId"]
    assert receipt["result"]["scan"]["blocking"] is False
    release = registry.store.get_release(TENANT, release_id)
    assert release.scan is not None

    no_apr = client.post(
        f"/v1/extensions/skills/releases/{release_id}/install",
        json={"expectedContentDigest": release.content_digest},
        headers={"Idempotency-Key": "api-install-no-apr"},
    )
    assert no_apr.status_code == 403

    install_apr = _approve(
        client,
        action="install",
        release_id=release_id,
        content_digest=release.content_digest,
        key="api-install",
    )
    installed = client.post(
        f"/v1/extensions/skills/releases/{release_id}/install",
        json={"expectedContentDigest": release.content_digest, "approvalId": install_apr},
        headers={"Idempotency-Key": "api-install"},
    )
    assert installed.status_code == 201, installed.text
    installation = registry.store.get_installation(TENANT, installed.json()["receipt"]["installationId"])
    assert installation.effective is InstallationState.INSTALLED_DISABLED

    enable_apr = _approve(
        client,
        action="enable",
        release_id=release_id,
        content_digest=release.content_digest,
        expected_revision=installation.record_version,
        installation_id=installation.id,
        key="api-enable",
    )
    enabled = client.post(
        f"/v1/extensions/skills/installations/{installation.id}/enable",
        json={
            "expectedRevision": installation.record_version,
            "expectedContentDigest": release.content_digest,
            "approvalId": enable_apr,
        },
        headers={"Idempotency-Key": "api-enable"},
    )
    assert enabled.status_code == 200, enabled.text

    catalog = client.get("/v1/skills")
    assert catalog.status_code == 200
    assert [item["name"] for item in catalog.json()["skills"]] == ["api-demo"]

    preview = client.get(f"/v1/extensions/skills/releases/{release_id}/files/SKILL.md")
    assert preview.status_code == 200
    assert preview.headers["x-content-type-options"] == "nosniff"
    assert preview.headers["x-skill-content-digest"] == release.content_digest
    assert preview.headers["x-skill-file-sha256"] == release.manifest.files[0].sha256
    assert "body" in preview.text

    # Corrupting a quarantined file must fail preview closed (SKL-J05).
    q_dir = registry.quarantine._object(str(release.manifest.provenance["bundleDigest"]))  # type: ignore[union-attr]
    (q_dir / "SKILL.md").write_bytes(b"tampered")
    tampered = client.get(f"/v1/extensions/skills/releases/{release_id}/files/SKILL.md")
    assert tampered.status_code >= 400

    files = client.get(f"/v1/extensions/skills/releases/{release_id}/files")
    assert files.status_code == 200
    assert files.json()["files"][0]["relativePath"] == "SKILL.md"


def test_api_requires_idempotency_and_exact_digest(tmp_path: Path) -> None:
    client, registry = build_client(tmp_path)
    archive = make_zip()
    assert client.post("/v1/extensions/skills/ingest", content=archive).status_code == 400

    response = client.post(
        "/v1/extensions/skills/ingest",
        content=archive,
        headers={"Content-Type": "application/zip", "Idempotency-Key": "k1"},
    )
    assert response.status_code == 201
    release_id = response.json()["receipt"]["releaseId"]

    mismatch = client.post(
        f"/v1/extensions/skills/releases/{release_id}/install",
        json={"expectedContentDigest": "0" * 64},
        headers={"Idempotency-Key": "k2"},
    )
    assert mismatch.status_code == 409

    idempotent = client.post(
        "/v1/extensions/skills/ingest",
        content=archive,
        headers={"Content-Type": "application/zip", "Idempotency-Key": "k1"},
    )
    assert idempotent.status_code == 201
    assert idempotent.json()["receipt"]["id"] == response.json()["receipt"]["id"]
    assert registry.store.get_release(TENANT, release_id).scan is not None


def ingest_version(client: TestClient, version: str, key: str) -> str:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "SKILL.md",
            f"---\nname: api-demo\ndescription: API lifecycle demo.\nversion: {version}\n"
            "allowed-tools: tool:web.search\n---\n\n# Demo\n\nbody\n",
        )
    response = client.post(
        "/v1/extensions/skills/ingest",
        content=buffer.getvalue(),
        headers={"Content-Type": "application/zip", "Idempotency-Key": key},
    )
    assert response.status_code == 201, response.text
    return response.json()["receipt"]["releaseId"]


def test_api_update_rollback_pin_disable_remove(tmp_path: Path) -> None:
    client, registry = build_client(tmp_path)
    v1 = ingest_version(client, "1.0.0", "v1")
    release1 = registry.store.get_release(TENANT, v1)
    apr_inst = _approve(client, action="install", release_id=v1, content_digest=release1.content_digest, key="iv1")
    installed = client.post(
        f"/v1/extensions/skills/releases/{v1}/install",
        json={"expectedContentDigest": release1.content_digest, "approvalId": apr_inst},
        headers={"Idempotency-Key": "install-v1"},
    )
    assert installed.status_code == 201, installed.text
    installation_id = installed.json()["receipt"]["installationId"]
    installation = registry.store.get_installation(TENANT, installation_id)
    apr_en = _approve(
        client,
        action="enable",
        release_id=v1,
        content_digest=release1.content_digest,
        expected_revision=installation.record_version,
        installation_id=installation_id,
        key="ev1",
    )
    enabled = client.post(
        f"/v1/extensions/skills/installations/{installation_id}/enable",
        json={
            "expectedRevision": installation.record_version,
            "expectedContentDigest": release1.content_digest,
            "approvalId": apr_en,
        },
        headers={"Idempotency-Key": "enable-v1"},
    )
    assert enabled.status_code == 200, enabled.text
    installation = registry.store.get_installation(TENANT, installation_id)

    pin = client.post(
        f"/v1/extensions/skills/installations/{installation_id}/pin",
        json={"runId": "018f0000-0000-7000-8000-0000000000aa"},
        headers={"Idempotency-Key": "pin-1"},
    )
    assert pin.status_code == 201, pin.text
    assert pin.json()["pin"]["releaseId"] == v1
    assert pin.json()["pin"]["activationGeneration"] == installation.activation_generation

    v2 = ingest_version(client, "1.1.0", "v2")
    release2 = registry.store.get_release(TENANT, v2)
    apr_upd = _approve(
        client,
        action="update",
        release_id=v2,
        content_digest=release2.content_digest,
        expected_revision=installation.record_version,
        installation_id=installation_id,
        target_release_id=v2,
        enable_after=True,
        key="uv2",
    )
    updated = client.post(
        f"/v1/extensions/skills/installations/{installation_id}/update",
        json={
            "targetReleaseId": v2,
            "expectedRevision": installation.record_version,
            "expectedContentDigest": release2.content_digest,
            "enableAfter": True,
            "approvalId": apr_upd,
        },
        headers={"Idempotency-Key": "update-v2"},
    )
    assert updated.status_code == 200, updated.text
    installation = registry.store.get_installation(TENANT, installation_id)
    assert installation.release_id == v2

    apr_rb = _approve(
        client,
        action="rollback",
        release_id=v1,
        content_digest=release1.content_digest,
        expected_revision=installation.record_version,
        installation_id=installation_id,
        target_release_id=v1,
        reenable=True,
        key="rbv1",
    )
    rolled = client.post(
        f"/v1/extensions/skills/installations/{installation_id}/rollback",
        json={
            "targetReleaseId": v1,
            "expectedRevision": installation.record_version,
            "expectedContentDigest": release1.content_digest,
            "reenable": True,
            "approvalId": apr_rb,
        },
        headers={"Idempotency-Key": "rollback-v1"},
    )
    assert rolled.status_code == 200, rolled.text
    installation = registry.store.get_installation(TENANT, installation_id)
    assert installation.release_id == v1

    disabled = client.post(
        f"/v1/extensions/skills/installations/{installation_id}/disable",
        json={"expectedRevision": installation.record_version},
        headers={"Idempotency-Key": "disable-v1"},
    )
    assert disabled.status_code == 200, disabled.text
    assert client.get("/v1/skills").json()["skills"] == []
    installation = registry.store.get_installation(TENANT, installation_id)

    removed = client.post(
        f"/v1/extensions/skills/installations/{installation_id}/remove",
        json={"expectedRevision": installation.record_version},
        headers={"Idempotency-Key": "remove-v1"},
    )
    assert removed.status_code == 200, removed.text
    removed_view = client.get(f"/v1/extensions/skills/installations/{installation_id}")
    assert removed_view.status_code == 200
    assert removed_view.json()["installation"]["effective"] == "REMOVED"


def test_api_upload_limits_and_preview_traversal(tmp_path: Path) -> None:
    client, _ = build_client(tmp_path)
    wrong_type = client.post(
        "/v1/extensions/skills/ingest",
        content=b"not a zip",
        headers={"Content-Type": "text/plain", "Idempotency-Key": "type"},
    )
    assert wrong_type.status_code == 415

    response = client.post(
        "/v1/extensions/skills/ingest",
        content=make_zip(),
        headers={"Content-Type": "application/zip", "Idempotency-Key": "preview"},
    )
    release_id = response.json()["receipt"]["releaseId"]
    assert client.get(f"/v1/extensions/skills/releases/{release_id}/files/..%2F..%2Fetc%2Fpasswd").status_code == 404
    assert client.get("/v1/extensions/skills/releases/missing").status_code == 404
    assert client.get("/v1/extensions/skills/installations/not-a-uuid").status_code == 404


def test_install_replay_survives_a_policy_revision_change(tmp_path: Path) -> None:
    first_client, registry = build_client(tmp_path, policy="policy:1")
    ingested = first_client.post(
        "/v1/extensions/skills/ingest",
        content=make_zip(),
        headers={"Content-Type": "application/zip", "Idempotency-Key": "policy-replay-ingest"},
    )
    release_id = ingested.json()["receipt"]["releaseId"]
    release = registry.store.get_release(TENANT, release_id)
    apr_id = _approve(
        first_client, action="install", release_id=release_id, content_digest=release.content_digest, key="pr"
    )
    body = {"expectedContentDigest": release.content_digest, "ttlSeconds": 120, "approvalId": apr_id}
    first = first_client.post(
        f"/v1/extensions/skills/releases/{release_id}/install",
        json=body,
        headers={"Idempotency-Key": "policy-replay-install"},
    )
    assert first.status_code == 201, first.text

    second_app = FastAPI()
    second_app.include_router(
        build_skills_router(
            registry_factory=lambda: registry,
            scope_dep=lambda: SimpleNamespace(tenant_id=TENANT, user_id=OWNER, workspace_id="ws"),
            policy_revision="policy:2",
        )
    )
    replay = TestClient(second_app).post(
        f"/v1/extensions/skills/releases/{release_id}/install",
        json=body,
        headers={"Idempotency-Key": "policy-replay-install"},
    )
    assert replay.status_code == 201, replay.text
    assert replay.json()["receipt"] == first.json()["receipt"]


def test_feature_flag_off_hides_routes(tmp_path: Path) -> None:
    registry = SkillRegistry(InMemorySkillStore(), quarantine=QuarantineStore(tmp_path / "q"))
    app = FastAPI()
    app.include_router(
        build_skills_router(
            registry_factory=lambda: registry,
            scope_dep=lambda: SimpleNamespace(tenant_id=TENANT, user_id=OWNER, workspace_id="ws"),
            policy_revision="policy:1",
            enabled=lambda: False,
        )
    )
    client = TestClient(app)
    assert client.get("/v1/skills").status_code == 404
    assert (
        client.post(
            "/v1/extensions/skills/ingest",
            content=make_zip(),
            headers={"Content-Type": "application/zip", "Idempotency-Key": "off"},
        ).status_code
        == 404
    )


def test_enable_retry_after_disable_returns_the_original_receipt(tmp_path: Path) -> None:
    client, registry = build_client(tmp_path)
    ingested = client.post(
        "/v1/extensions/skills/ingest",
        content=make_zip(),
        headers={"Content-Type": "application/zip", "Idempotency-Key": "replay-ingest"},
    )
    release_id = ingested.json()["receipt"]["releaseId"]
    release = registry.store.get_release(TENANT, release_id)
    apr_inst = _approve(
        client, action="install", release_id=release_id, content_digest=release.content_digest, key="rpl-i"
    )
    installed = client.post(
        f"/v1/extensions/skills/releases/{release_id}/install",
        json={"expectedContentDigest": release.content_digest, "approvalId": apr_inst},
        headers={"Idempotency-Key": "replay-install"},
    )
    installation_id = installed.json()["receipt"]["installationId"]
    installation = registry.store.get_installation(TENANT, installation_id)
    apr_en = _approve(
        client,
        action="enable",
        release_id=release_id,
        content_digest=release.content_digest,
        expected_revision=installation.record_version,
        installation_id=installation_id,
        key="rpl-e",
    )
    enable_body = {
        "expectedRevision": installation.record_version,
        "expectedContentDigest": release.content_digest,
        "approvalId": apr_en,
    }
    first = client.post(
        f"/v1/extensions/skills/installations/{installation_id}/enable",
        json=enable_body,
        headers={"Idempotency-Key": "replay-enable"},
    )
    assert first.status_code == 200, first.text
    enabled = registry.store.get_installation(TENANT, installation_id)
    disabled = client.post(
        f"/v1/extensions/skills/installations/{installation_id}/disable",
        json={"expectedRevision": enabled.record_version},
        headers={"Idempotency-Key": "replay-disable"},
    )
    assert disabled.status_code == 200, disabled.text
    replay = client.post(
        f"/v1/extensions/skills/installations/{installation_id}/enable",
        json=enable_body,
        headers={"Idempotency-Key": "replay-enable"},
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["receipt"] == first.json()["receipt"]


def test_two_step_persisted_approval_single_use_and_pin_receipts(tmp_path: Path) -> None:
    client, registry = build_client(tmp_path)
    ingested = client.post(
        "/v1/extensions/skills/ingest",
        content=make_zip(),
        headers={"Content-Type": "application/zip", "Idempotency-Key": "two-step-ingest"},
    )
    assert ingested.status_code == 201
    release_id = ingested.json()["receipt"]["releaseId"]
    release = registry.store.get_release(TENANT, release_id)

    bad_digest = client.post(
        "/v1/extensions/skills/approvals",
        json={
            "action": "install",
            "releaseId": release_id,
            "expectedContentDigest": "0" * 64,
        },
        headers={"Idempotency-Key": "approve-bad-digest"},
    )
    assert bad_digest.status_code == 409

    approved_install = client.post(
        "/v1/extensions/skills/approvals",
        json={
            "action": "install",
            "releaseId": release_id,
            "expectedContentDigest": release.content_digest,
        },
        headers={"Idempotency-Key": "approve-install-1"},
    )
    assert approved_install.status_code == 201, approved_install.text
    install_approval_id = approved_install.json()["receipt"]["result"]["approvalId"]

    installed = client.post(
        f"/v1/extensions/skills/releases/{release_id}/install",
        json={
            "expectedContentDigest": release.content_digest,
            "approvalId": install_approval_id,
        },
        headers={"Idempotency-Key": "two-step-install"},
    )
    assert installed.status_code == 201, installed.text
    installation_id = installed.json()["receipt"]["installationId"]
    installation = registry.store.get_installation(TENANT, installation_id)

    reused_approval = client.post(
        f"/v1/extensions/skills/releases/{release_id}/install",
        json={
            "expectedContentDigest": release.content_digest,
            "approvalId": install_approval_id,
        },
        headers={"Idempotency-Key": "two-step-install-retry-diff-key"},
    )
    assert reused_approval.status_code == 403

    approved_enable = client.post(
        "/v1/extensions/skills/approvals",
        json={
            "action": "enable",
            "releaseId": release_id,
            "expectedContentDigest": release.content_digest,
            "expectedRevision": installation.record_version,
            "installationId": installation_id,
        },
        headers={"Idempotency-Key": "approve-enable-1"},
    )
    assert approved_enable.status_code == 201, approved_enable.text
    enable_approval_id = approved_enable.json()["receipt"]["result"]["approvalId"]

    enabled = client.post(
        f"/v1/extensions/skills/installations/{installation_id}/enable",
        json={
            "expectedRevision": installation.record_version,
            "expectedContentDigest": release.content_digest,
            "approvalId": enable_approval_id,
        },
        headers={"Idempotency-Key": "two-step-enable"},
    )
    assert enabled.status_code == 200, enabled.text

    run_id = "018f0000-0000-7000-8000-0000000000aa"
    first_pin = client.post(
        f"/v1/extensions/skills/installations/{installation_id}/pin",
        json={"runId": run_id},
        headers={"Idempotency-Key": "pin-idem-1"},
    )
    assert first_pin.status_code == 201, first_pin.text
    assert first_pin.json()["receipt"]["action"] == "pin"

    replay_pin = client.post(
        f"/v1/extensions/skills/installations/{installation_id}/pin",
        json={"runId": run_id},
        headers={"Idempotency-Key": "pin-idem-1"},
    )
    assert replay_pin.status_code == 201
    assert replay_pin.json()["receipt"] == first_pin.json()["receipt"]

    conflict_pin = client.post(
        f"/v1/extensions/skills/installations/{installation_id}/pin",
        json={"runId": "018f0000-0000-7000-8000-0000000000bb"},
        headers={"Idempotency-Key": "pin-idem-1"},
    )
    assert conflict_pin.status_code == 409
