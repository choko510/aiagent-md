"""PostgreSQL persistence, RLS and least-privilege checks for Skill lifecycle."""

from __future__ import annotations

import asyncio
import io
import os
import zipfile
from pathlib import Path

import psycopg
import pytest
from aiagent_core import admin, control
from aiagent_core.commands import Scope, submit_task
from aiagent_core.db import Database
from aiagent_domain.rpcwire import RpcError
from aiagent_gateways.model_gateway import ModelGateway, Route, SealedModelRequest
from aiagent_gateways.providers import FakeModelProvider
from aiagent_gateways.skill_executor import SkillToolExecutor
from aiagent_gateways.tool_gateway import ToolGateway
from aiagent_skills.approval import approval_binding_digest
from aiagent_skills.contracts import InstallationState, ReleaseState
from aiagent_skills.digest import capability_digest, dependency_digest
from aiagent_skills.errors import ApprovalInvalid, SkillError, SkillNotFound
from aiagent_skills.pg_store import PostgresSkillStore, run_is_owned
from aiagent_skills.policy import validate_requested
from aiagent_skills.quarantine import QuarantineStore
from aiagent_skills.registry import SkillRegistry, make_approval
from aiagent_skills.sources import upload_source
from conftest import PgEnv

pytestmark = pytest.mark.pg


def make_zip(name: str, version: str) -> bytes:
    body = (
        "---\n"
        f"name: {name}\n"
        "description: PostgreSQL lifecycle test Skill.\n"
        f"version: {version}\n"
        "allowed-tools: tool:web.search\n"
        "---\n\n# Test\n\nContent is data.\n"
    ).encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("SKILL.md", body)
        archive.writestr("references/notes.md", b"notes")
    return buffer.getvalue()


def test_postgres_lifecycle_rls_and_least_privilege(
    memory_pg: PgEnv,
    memory_dbs: dict[str, Database],
    memory_tenant: dict[str, str],
    tmp_path: Path,
) -> None:
    tenant_id = memory_tenant["tenantId"]
    owner_id = memory_tenant["userId"]
    store = PostgresSkillStore(memory_dbs["api"])
    quarantine = QuarantineStore(tmp_path / "quarantine")
    seeded = submit_task(
        memory_dbs["api"],
        Scope(tenant_id, owner_id, memory_tenant["workspaceId"]),
        "seed a run for the Skill pin test",
    )
    registry = SkillRegistry(
        store,
        quarantine=quarantine,
        run_authorizer=lambda tenant, run, owner: run_is_owned(memory_dbs["api"], tenant, run, owner),
    )
    name = f"pg-skill-{tenant_id[-8:]}"

    archive = make_zip(name, "1.0.0")
    ingested = registry.ingest(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        source=upload_source(archive).source,
        archive=archive,
        request_id="pg-ingest-1",
    )
    assert ingested.release_id is not None
    release = store.get_release(tenant_id, ingested.release_id)
    assert release.state is ReleaseState.STAGED_FOR_REVIEW
    assert len(release.content_digest) == 64

    with memory_dbs["owner"].tx(tenant_id) as conn:
        row = conn.execute(
            "SELECT tenant_id, content_digest, scan_digest FROM agent.skill_releases WHERE id=%s",
            (release.id,),
        ).fetchone()
    assert row is not None
    assert str(row["tenant_id"]) == tenant_id
    assert row["content_digest"] == release.content_digest
    assert row["scan_digest"] == release.scan_digest
    assert len(row["scan_digest"]) == 64

    other = admin.provision_tenant(memory_pg.owner)
    with pytest.raises(SkillNotFound):
        store.get_release(other["tenantId"], release.id)
    with memory_dbs["api"].tx(other["tenantId"]) as conn:
        assert conn.execute("SELECT count(*) AS n FROM agent.skill_releases").fetchone()["n"] == 0

    capability = capability_digest(validate_requested(release.manifest.requested_capabilities))
    approval = make_approval(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        action="install",
        release=release,
        capability_digest_value=capability,
        policy_revision="policy:pg",
        request_id="pg-install-1",
        expected_installation_revision=0,
    )
    installed = registry.install(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        release_id=release.id,
        approval=approval,
        capability_digest_value=capability,
        policy_revision="policy:pg",
        request_id="pg-install-1",
    )
    assert installed.installation_id is not None
    installation = store.get_installation(tenant_id, installed.installation_id)
    assert installation.effective is InstallationState.INSTALLED_DISABLED

    enable = make_approval(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        action="enable",
        release=release,
        capability_digest_value=capability,
        policy_revision="policy:pg",
        request_id="pg-enable-1",
        expected_installation_revision=installation.record_version,
        installation_id=installation.id,
    )
    registry.enable(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        installation_id=installation.id,
        approval=enable,
        capability_digest_value=capability,
        policy_revision="policy:pg",
        expected_revision=installation.record_version,
        request_id="pg-enable-1",
    )
    enabled = store.get_installation(tenant_id, installation.id)
    assert enabled.effective is InstallationState.ENABLED

    pin = registry.pin_for_run(
        tenant_id=tenant_id,
        run_id=seeded["runId"],
        installation_id=installation.id,
        capability_digest_value=capability,
        dependency_digest_value=dependency_digest({}),
    )
    stored_pin = store.get_pin(tenant_id, pin.run_id, installation.id)
    assert stored_pin is not None
    assert stored_pin.release_id == pin.release_id
    assert stored_pin.content_digest == pin.content_digest
    assert stored_pin.dependency_digest == pin.dependency_digest
    assert stored_pin.revocation_epoch == 0

    registry.disable(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        installation_id=installation.id,
        expected_revision=enabled.record_version,
        request_id="pg-disable-after-pin",
    )
    suspended = store.get_installation(tenant_id, installation.id)
    assert suspended.revocation_epoch == 1
    resume = make_approval(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        action="enable",
        release=release,
        capability_digest_value=capability,
        policy_revision="policy:pg",
        request_id="pg-reenable-after-pin",
        expected_installation_revision=suspended.record_version,
        installation_id=installation.id,
    )
    registry.enable(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        installation_id=installation.id,
        approval=resume,
        capability_digest_value=capability,
        policy_revision="policy:pg",
        expected_revision=suspended.record_version,
        request_id="pg-reenable-after-pin",
    )
    with pytest.raises(SkillError):
        registry.load_pinned_body(
            tenant_id=tenant_id,
            run_id=seeded["runId"],
            installation_id=installation.id,
        )

    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with memory_dbs["runtime"].tx(tenant_id) as conn:
            conn.execute(
                "INSERT INTO agent.skill_releases (id, tenant_id, owner_user_id, skill_name, version,"
                " content_digest, state, trust_level, scan_digest, scan, manifest, source_kind, created_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,now())",
                (
                    "018f0000-0000-7000-8000-0000000000cc",
                    tenant_id,
                    owner_id,
                    "forbidden",
                    "1.0.0",
                    "a" * 64,
                    "STAGED_FOR_REVIEW",
                    "third_party_untrusted",
                    "b" * 64,
                    "{}",
                    "{}",
                    "upload",
                ),
            )

    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with memory_dbs["api"].tx(tenant_id) as conn:
            conn.execute("UPDATE agent.skill_run_pins SET policy_revision='changed' WHERE run_id=%s", (pin.run_id,))


def test_pg_persisted_approvals_rls_and_run_lease_scope_fences(
    memory_pg: PgEnv,
    memory_dbs: dict[str, Database],
    memory_tenant: dict[str, str],
    tmp_path: Path,
) -> None:
    tenant_id = memory_tenant["tenantId"]
    owner_id = memory_tenant["userId"]
    workspace_id = memory_tenant["workspaceId"]
    store = PostgresSkillStore(memory_dbs["api"])
    quarantine = QuarantineStore(tmp_path / "quarantine-b0")
    seeded = submit_task(
        memory_dbs["api"],
        Scope(tenant_id, owner_id, workspace_id),
        "seed a run for persisted approval and lease fence tests",
    )
    claim = control.claim_run(memory_dbs["runtime"], tenant_id, seeded["runId"], "skill-worker-b0")
    registry = SkillRegistry(
        store,
        quarantine=quarantine,
        run_authorizer=lambda tenant, run, owner: run_is_owned(memory_dbs["api"], tenant, run, owner),
    )
    name = f"pg-b0-{tenant_id[-8:]}"
    archive = make_zip(name, "1.0.0")
    ingested = registry.ingest(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        source=upload_source(archive).source,
        archive=archive,
        request_id="pg-b0-ingest",
    )
    assert ingested.release_id is not None
    release = store.get_release(tenant_id, ingested.release_id)

    app_receipt = registry.record_approval(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        action="install",
        release_id=release.id,
        expected_content_digest=release.content_digest,
        policy_revision="policy:pg",
        request_id="pg-b0-approve-install",
    )
    approval_id = app_receipt.result["approvalId"]
    stored = store.get_approval(tenant_id, approval_id)
    assert stored is not None
    stored_approval, stored_digest, status = stored
    assert status == "APPROVED"
    assert stored_digest == approval_binding_digest(stored_approval)

    other = admin.provision_tenant(memory_pg.owner)
    assert store.get_approval(other["tenantId"], approval_id) is None

    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with memory_dbs["runtime"].tx(tenant_id) as conn:
            conn.execute(
                "UPDATE agent.skill_approvals SET status='REVOKED' WHERE id=%s",
                (approval_id,),
            )

    registry.install(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        release_id=release.id,
        approval=stored_approval,
        capability_digest_value=stored_approval.capability_digest,
        policy_revision="policy:pg",
        request_id="pg-b0-install-1",
    )
    consumed = store.get_approval(tenant_id, approval_id)
    assert consumed is not None and consumed[2] == "CONSUMED"
    with pytest.raises(ApprovalInvalid):
        store.consume_approval(tenant_id, approval_id, request_id="pg-b0-replay", now=stored_approval.created_at)

    assert run_is_owned(
        memory_dbs["api"],
        tenant_id,
        seeded["runId"],
        owner_id,
        workspace_id=workspace_id,
        lease_epoch=claim.lease_epoch,
        goal_revision=claim.goal_revision,
    )
    assert not run_is_owned(
        memory_dbs["api"],
        tenant_id,
        seeded["runId"],
        owner_id,
        workspace_id=other["workspaceId"],
        lease_epoch=claim.lease_epoch,
        goal_revision=claim.goal_revision,
    )
    assert not run_is_owned(
        memory_dbs["api"],
        tenant_id,
        seeded["runId"],
        owner_id,
        workspace_id=workspace_id,
        lease_epoch=claim.lease_epoch + 1,
        goal_revision=claim.goal_revision,
    )
    assert not run_is_owned(
        memory_dbs["api"],
        tenant_id,
        seeded["runId"],
        owner_id,
        workspace_id=workspace_id,
        lease_epoch=claim.lease_epoch,
        goal_revision=claim.goal_revision + 1,
    )

    single_db = Database(memory_pg.dsn["api"], min_size=1, max_size=1, name="skill_single")
    try:
        single_store = PostgresSkillStore(single_db)
        with single_store.atomic(tenant_id):
            assert run_is_owned(
                single_db,
                tenant_id,
                seeded["runId"],
                owner_id,
                workspace_id=workspace_id,
                lease_epoch=claim.lease_epoch,
                goal_revision=claim.goal_revision,
            )
    finally:
        single_db.close()


def test_b1_vertical_skill_read_tool_and_model_gateway_isolation(
    memory_pg: PgEnv,
    memory_dbs: dict[str, Database],
    memory_tenant: dict[str, str],
    tmp_path: Path,
) -> None:
    tenant_id = memory_tenant["tenantId"]
    owner_id = memory_tenant["userId"]
    workspace_id = memory_tenant["workspaceId"]
    store = PostgresSkillStore(memory_dbs["api"])
    quarantine = QuarantineStore(tmp_path / "quarantine-b1")
    registry = SkillRegistry(
        store,
        quarantine=quarantine,
        run_authorizer=lambda tenant, run, owner: run_is_owned(memory_dbs["api"], tenant, run, owner),
    )
    name = f"pg-b1-{tenant_id[-8:]}"
    body = (
        "---\n"
        f"name: {name}\n"
        "description: B1 vertical Skill summary.\n"
        "version: 1.0.0\n"
        "---\n\n# Vertical Skill Guide\n\nFollow structured verification.\n"
    ).encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as arc:
        arc.writestr("SKILL.md", body)
    ingested = registry.ingest(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        source=upload_source(buf.getvalue()).source,
        archive=buf.getvalue(),
        request_id="b1-ingest",
    )
    assert ingested.release_id is not None
    release = store.get_release(tenant_id, ingested.release_id)
    install_app = registry.record_approval(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        action="install",
        release_id=release.id,
        expected_content_digest=release.content_digest,
        policy_revision="policy:pg",
        request_id="b1-approve-install",
    )
    stored_inst_app = store.get_approval(tenant_id, install_app.result["approvalId"])
    assert stored_inst_app is not None
    installed = registry.install(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        release_id=release.id,
        approval=stored_inst_app[0],
        capability_digest_value=stored_inst_app[0].capability_digest,
        policy_revision="policy:pg",
        request_id="b1-install",
    )
    assert installed.installation_id is not None
    inst = store.get_installation(tenant_id, installed.installation_id)
    enable_app = registry.record_approval(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        action="enable",
        release_id=release.id,
        expected_content_digest=release.content_digest,
        policy_revision="policy:pg",
        expected_installation_revision=inst.record_version,
        installation_id=inst.id,
        request_id="b1-approve-enable",
    )
    stored_en_app = store.get_approval(tenant_id, enable_app.result["approvalId"])
    assert stored_en_app is not None
    registry.enable(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        installation_id=inst.id,
        approval=stored_en_app[0],
        capability_digest_value=stored_en_app[0].capability_digest,
        policy_revision="policy:pg",
        expected_revision=inst.record_version,
        request_id="b1-enable",
    )
    enabled_inst = store.get_installation(tenant_id, inst.id)

    task = submit_task(memory_dbs["api"], Scope(tenant_id, owner_id, workspace_id), "execute B1 skill read")
    claim = control.claim_run(memory_dbs["runtime"], tenant_id, task["runId"], "b1-worker")

    tool_gw = ToolGateway(
        memory_dbs["tool_gateway"], {"skill": SkillToolExecutor(memory_dbs["tool_gateway"], quarantine)}
    )
    model_gw = ModelGateway(
        memory_dbs["model_gateway"],
        {"fake": FakeModelProvider()},
        {"fake-gateway": [Route("fake", "f")]},
    )

    listed = tool_gw.list_run_skills(claim)
    assert len(listed) == 1
    assert listed[0]["installationId"] == inst.id
    assert listed[0]["name"] == name
    assert "Vertical Skill Guide" not in str(listed)

    sub_req = SealedModelRequest.from_wire(
        {
            "claim": claim.to_wire(),
            "stream": "subagent:researcher",
            "system": "s",
            "model": "fake-gateway",
            "messages": [{"kind": "user", "content": "hi"}],
            "tools": ["search", "skill_read"],
        }
    )
    with pytest.raises(RpcError, match="TOOL_SURFACE"):
        asyncio.run(model_gw.complete(sub_req))

    main_req = SealedModelRequest.from_wire(
        {
            "claim": claim.to_wire(),
            "stream": "main",
            "system": "s",
            "model": "fake-gateway",
            "messages": [{"kind": "user", "content": "hi"}],
            "tools": ["search", "send_message", "skill_read"],
        }
    )
    completed = asyncio.run(model_gw.complete(main_req))
    assert completed["message"]["kind"] == "assistant"

    other = admin.provision_tenant(memory_pg.owner)
    other_task = submit_task(
        memory_dbs["api"],
        Scope(other["tenantId"], other["userId"], other["workspaceId"]),
        "no skills installed",
    )
    other_claim = control.claim_run(memory_dbs["runtime"], other["tenantId"], other_task["runId"], "b1-other")
    other_req = SealedModelRequest.from_wire(
        {
            "claim": other_claim.to_wire(),
            "stream": "main",
            "system": "s",
            "model": "fake-gateway",
            "messages": [{"kind": "user", "content": "hi"}],
            "tools": ["search", "skill_read"],
        }
    )
    with pytest.raises(RpcError, match="TOOL_SURFACE"):
        asyncio.run(model_gw.complete(other_req))

    args = {"installationId": inst.id}
    with memory_dbs["model_gateway"].tx() as c:
        control.append_head(
            c,
            claim,
            "assistant",
            {
                "kind": "assistant",
                "content": "",
                "tool_calls": [{"id": "tc-skill-1", "name": "skill_read", "args": args}],
            },
            writer="test",
            request_key=os.urandom(32).hex(),
        )
    res1 = asyncio.run(tool_gw.submit(claim, "tc-skill-1", "skill_read", args))
    assert res1["status"] == "DONE", res1
    assert res1["result"]["untrustedData"] is True
    assert "Vertical Skill Guide" in res1["result"]["text"]

    pin_row = store.get_pin(tenant_id, claim.run_id, inst.id)
    assert pin_row is not None
    assert pin_row.owner_user_id == owner_id
    assert pin_row.release_id == release.id

    registry.disable(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        installation_id=inst.id,
        expected_revision=enabled_inst.record_version,
        request_id="b1-disable-after-read",
    )
    with memory_dbs["model_gateway"].tx() as c:
        control.append_head(
            c,
            claim,
            "assistant",
            {
                "kind": "assistant",
                "content": "",
                "tool_calls": [{"id": "tc-skill-2", "name": "skill_read", "args": args}],
            },
            writer="test",
            request_key=os.urandom(32).hex(),
        )
    res2 = asyncio.run(tool_gw.submit(claim, "tc-skill-2", "skill_read", args))
    assert res2["status"] == "FAILED", res2
    assert "SKILL_RELEASE_REVOKED" in res2["result"]["error"]
