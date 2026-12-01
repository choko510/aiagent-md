"""PostgreSQL persistence, RLS and least-privilege checks for Skill lifecycle."""

from __future__ import annotations

import asyncio
import io
import os
import zipfile
from pathlib import Path
from typing import Any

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
    with pytest.raises(ApprovalInvalid, match="persisted review approval is required"):
        registry.install(
            tenant_id=tenant_id,
            owner_user_id=owner_id,
            actor_user_id=owner_id,
            release_id=release.id,
            approval=make_approval(
                tenant_id=tenant_id,
                owner_user_id=owner_id,
                actor_user_id=owner_id,
                action="install",
                release=release,
                capability_digest_value=capability,
                policy_revision="policy:pg",
                request_id="pg-inline-rejected",
                expected_installation_revision=0,
            ),
            capability_digest_value=capability,
            policy_revision="policy:pg",
            request_id="pg-inline-rejected",
        )
    install_apr_rcpt = registry.record_approval(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        action="install",
        release_id=release.id,
        expected_content_digest=release.content_digest,
        policy_revision="policy:pg",
        request_id="pg-apr-install-1",
    )
    install_apr = store.get_approval(tenant_id, install_apr_rcpt.result["approvalId"])
    assert install_apr is not None
    installed = registry.install(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        release_id=release.id,
        approval=install_apr[0],
        capability_digest_value=install_apr[0].capability_digest,
        policy_revision="policy:pg",
        request_id="pg-install-1",
    )
    assert installed.installation_id is not None
    installation = store.get_installation(tenant_id, installed.installation_id)
    assert installation.effective is InstallationState.INSTALLED_DISABLED

    enable_apr_rcpt = registry.record_approval(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        action="enable",
        release_id=release.id,
        expected_content_digest=release.content_digest,
        policy_revision="policy:pg",
        expected_installation_revision=installation.record_version,
        installation_id=installation.id,
        request_id="pg-apr-enable-1",
    )
    enable_apr = store.get_approval(tenant_id, enable_apr_rcpt.result["approvalId"])
    assert enable_apr is not None
    registry.enable(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        installation_id=installation.id,
        approval=enable_apr[0],
        capability_digest_value=enable_apr[0].capability_digest,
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
    resume_apr_rcpt = registry.record_approval(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        action="enable",
        release_id=release.id,
        expected_content_digest=release.content_digest,
        policy_revision="policy:pg",
        expected_installation_revision=suspended.record_version,
        installation_id=installation.id,
        request_id="pg-apr-reenable-after-pin",
    )
    resume_apr = store.get_approval(tenant_id, resume_apr_rcpt.result["approvalId"])
    assert resume_apr is not None
    registry.enable(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        installation_id=installation.id,
        approval=resume_apr[0],
        capability_digest_value=resume_apr[0].capability_digest,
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


def test_skl_j02_j03_catalog_freeze_full_claim_fence_and_owner_rls(
    memory_pg: PgEnv,
    memory_dbs: dict[str, Database],
    memory_tenant: dict[str, str],
    tmp_path: Path,
) -> None:
    tenant_id = memory_tenant["tenantId"]
    owner_id = memory_tenant["userId"]
    workspace_id = memory_tenant["workspaceId"]
    store = PostgresSkillStore(memory_dbs["api"])
    quarantine = QuarantineStore(tmp_path / "quarantine-freeze")
    registry = SkillRegistry(
        store,
        quarantine=quarantine,
        run_authorizer=lambda tenant, run, owner: run_is_owned(memory_dbs["api"], tenant, run, owner),
    )

    def _deploy_skill(skill_name: str, extra_caps: str = "") -> tuple[str, str]:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as arc:
            arc.writestr(
                "SKILL.md",
                f"---\nname: {skill_name}\ndescription: Freeze test {skill_name}.\nversion: 1.0.0\n"
                f"{extra_caps}---\n\n# {skill_name}\n\nGuide for {skill_name}.\n",
            )
        rel_id = registry.ingest(
            tenant_id=tenant_id,
            owner_user_id=owner_id,
            actor_user_id=owner_id,
            source=upload_source(buf.getvalue()).source,
            archive=buf.getvalue(),
            request_id=f"ing-{skill_name}",
        ).release_id
        assert rel_id is not None
        rel = store.get_release(tenant_id, rel_id)
        apr1 = registry.record_approval(
            tenant_id=tenant_id,
            owner_user_id=owner_id,
            actor_user_id=owner_id,
            action="install",
            release_id=rel.id,
            expected_content_digest=rel.content_digest,
            policy_revision="policy:pg",
            request_id=f"apri-{skill_name}",
        )
        app1 = store.get_approval(tenant_id, apr1.result["approvalId"])
        assert app1 is not None
        inst_id = registry.install(
            tenant_id=tenant_id,
            owner_user_id=owner_id,
            actor_user_id=owner_id,
            release_id=rel.id,
            approval=app1[0],
            capability_digest_value=app1[0].capability_digest,
            policy_revision="policy:pg",
            request_id=f"inst-{skill_name}",
        ).installation_id
        assert inst_id is not None
        inst = store.get_installation(tenant_id, inst_id)
        apr2 = registry.record_approval(
            tenant_id=tenant_id,
            owner_user_id=owner_id,
            actor_user_id=owner_id,
            action="enable",
            release_id=rel.id,
            expected_content_digest=rel.content_digest,
            policy_revision="policy:pg",
            expected_installation_revision=inst.record_version,
            installation_id=inst_id,
            request_id=f"apre-{skill_name}",
        )
        app2 = store.get_approval(tenant_id, apr2.result["approvalId"])
        assert app2 is not None
        registry.enable(
            tenant_id=tenant_id,
            owner_user_id=owner_id,
            actor_user_id=owner_id,
            installation_id=inst_id,
            approval=app2[0],
            capability_digest_value=app2[0].capability_digest,
            policy_revision="policy:pg",
            expected_revision=inst.record_version,
            request_id=f"en-{skill_name}",
        )
        return inst_id, rel.id

    first_inst, _ = _deploy_skill(f"freeze-a-{tenant_id[-6:]}", "allowed-tools: tool:search tool:send_message\n")
    task = submit_task(memory_dbs["api"], Scope(tenant_id, owner_id, workspace_id), "freeze catalog check")
    claim = control.claim_run(memory_dbs["runtime"], tenant_id, task["runId"], "w-freeze")
    executor = SkillToolExecutor(memory_dbs["tool_gateway"], quarantine)
    tool_gw = ToolGateway(memory_dbs["tool_gateway"], {"skill": executor})

    listed_initial = tool_gw.list_run_skills(claim)
    assert [item["installationId"] for item in listed_initial] == [first_inst]

    # Enable a second skill mid-run: frozen surface must NOT disclose or execute it (SKL-J02).
    second_inst, _ = _deploy_skill(f"freeze-b-{tenant_id[-6:]}")
    listed_after_mid_enable = tool_gw.list_run_skills(claim)
    assert [item["installationId"] for item in listed_after_mid_enable] == [first_inst]

    with memory_dbs["model_gateway"].tx() as c:
        control.append_head(
            c,
            claim,
            "assistant",
            {
                "kind": "assistant",
                "content": "",
                "tool_calls": [{"id": "tc-unfrozen", "name": "skill_read", "args": {"installationId": second_inst}}],
            },
            writer="test",
            request_key=os.urandom(32).hex(),
        )
    unfrozen_res = asyncio.run(tool_gw.submit(claim, "tc-unfrozen", "skill_read", {"installationId": second_inst}))
    assert unfrozen_res["status"] == "FAILED"
    assert "SKILL_SCOPE_VIOLATION" in unfrozen_res["result"]["error"]

    # Stale worker_ref or restore_incarnation must fail closed (SKL-J03).
    stale_worker = control.Claim(
        tenant_id=claim.tenant_id,
        owner_user_id=claim.owner_user_id,
        task_id=claim.task_id,
        run_id=claim.run_id,
        lease_epoch=claim.lease_epoch,
        goal_revision=claim.goal_revision,
        worker_ref="different-worker",
        restore_incarnation=claim.restore_incarnation,
    )
    with pytest.raises(RpcError):
        tool_gw.list_run_skills(stale_worker)
    assert executor.list_run_skills(stale_worker) == []

    # Owner-level RLS GUC blocks reads when aiagent.owner_user_id is scoped to another user (SKL-J03).
    with memory_dbs["api"].tx(tenant_id) as c:
        c.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", ("018f0000-0000-7000-8000-000000009999",))
        assert c.execute("SELECT count(*) AS n FROM agent.skill_installations").fetchone()["n"] == 0


def test_skl_j04_deep_agents_adapter_skill_read_and_pause_resume_e2e(
    memory_pg: PgEnv,
    memory_dbs: dict[str, Database],
    memory_tenant: dict[str, str],
    tmp_path: Path,
) -> None:
    import json as _json
    import secrets
    import uuid as _uuid

    from aiagent_core.rpc import RpcClient, parse_keys
    from aiagent_gateways.executors import MockSearchExecutor
    from aiagent_gateways.providers import Capability, ProviderEvent
    from aiagent_gateways.servers import build_model_server, build_tool_server
    from aiagent_runtime.adapter import DeepAgentsRuntime
    from aiagent_runtime.agent import Gateways

    tenant_id = memory_tenant["tenantId"]
    owner_id = memory_tenant["userId"]
    workspace_id = memory_tenant["workspaceId"]
    store = PostgresSkillStore(memory_dbs["api"])
    quarantine = QuarantineStore(tmp_path / "quarantine-e2e")
    registry = SkillRegistry(
        store,
        quarantine=quarantine,
        run_authorizer=lambda tenant, run, owner: run_is_owned(memory_dbs["api"], tenant, run, owner),
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as arc:
        arc.writestr(
            "SKILL.md",
            f"---\nname: e2e-skill-{tenant_id[-6:]}\ndescription: E2E model-driven Skill.\nversion: 1.0.0\n"
            "allowed-tools: tool:search\n---\n\n# Secret Procedure\n\nMARKER-E2E-7741\n",
        )
    rel_id = registry.ingest(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        source=upload_source(buf.getvalue()).source,
        archive=buf.getvalue(),
        request_id="e2e-ingest",
    ).release_id
    assert rel_id is not None
    rel = store.get_release(tenant_id, rel_id)
    apr_i = registry.record_approval(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        action="install",
        release_id=rel.id,
        expected_content_digest=rel.content_digest,
        policy_revision="policy:pg",
        request_id="e2e-apr-i",
    )
    inst_app = store.get_approval(tenant_id, apr_i.result["approvalId"])
    assert inst_app is not None
    inst_id = registry.install(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        release_id=rel.id,
        approval=inst_app[0],
        capability_digest_value=inst_app[0].capability_digest,
        policy_revision="policy:pg",
        request_id="e2e-inst",
    ).installation_id
    assert inst_id is not None
    inst = store.get_installation(tenant_id, inst_id)
    apr_e = registry.record_approval(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        action="enable",
        release_id=rel.id,
        expected_content_digest=rel.content_digest,
        policy_revision="policy:pg",
        expected_installation_revision=inst.record_version,
        installation_id=inst_id,
        request_id="e2e-apr-e",
    )
    registry.enable(
        tenant_id=tenant_id,
        owner_user_id=owner_id,
        actor_user_id=owner_id,
        installation_id=inst_id,
        approval=store.get_approval(tenant_id, apr_e.result["approvalId"])[0],  # type: ignore[index]
        capability_digest_value=capability_digest(validate_requested(rel.manifest.requested_capabilities)),
        policy_revision="policy:pg",
        expected_revision=inst.record_version,
        request_id="e2e-en",
    )

    class _ScriptedSkillProvider:
        def capability(self, model: str) -> Capability:
            del model
            return Capability(
                tools=True, streaming=True, max_context_chars=100_000, provider="fake", external_recipient=False
            )

        async def stream(
            self,
            model: str,
            system: str,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]],
            *,
            stream: str = "main",
        ):
            del model, system, tools, stream
            seen_skill = False
            seen_search = False
            for m in messages:
                if (
                    m.get("kind") == "tool"
                    and m.get("tool_name") == "skill_read"
                    and "MARKER-E2E-7741" in str(m.get("content", ""))
                ):
                    seen_skill = True
                if m.get("kind") == "tool" and m.get("tool_name") == "search":
                    seen_search = True
            if not seen_skill:
                tid = "call-" + _uuid.uuid4().hex[:12]
                yield ProviderEvent("tool_start", tool_id=tid, tool_name="skill_read")
                yield ProviderEvent("tool_args", tool_id=tid, text=_json.dumps({"installationId": inst_id}))
                yield ProviderEvent("tool_end", tool_id=tid)
                yield ProviderEvent("usage", usage={"input_tokens": 10, "output_tokens": 10})
                yield ProviderEvent("stop")
                return
            if not seen_search:
                tid = "call-" + _uuid.uuid4().hex[:12]
                yield ProviderEvent("tool_start", tool_id=tid, tool_name="search")
                yield ProviderEvent("tool_args", tool_id=tid, text=_json.dumps({"query": "widget"}))
                yield ProviderEvent("tool_end", tool_id=tid)
                yield ProviderEvent("usage", usage={"input_tokens": 10, "output_tokens": 10})
                yield ProviderEvent("stop")
                return
            yield ProviderEvent("text", text="E2E_FINAL: MARKER-E2E-7741 verified via search=42")
            yield ProviderEvent("usage", usage={"input_tokens": 10, "output_tokens": 10})
            yield ProviderEvent("stop")

    async def _run_e2e() -> None:
        from stack import free_port

        m_key = secrets.token_bytes(32)
        t_key = secrets.token_bytes(32)
        m_ep = f"tcp:127.0.0.1:{free_port()}"
        t_ep = f"tcp:127.0.0.1:{free_port()}"
        model_gw = ModelGateway(
            memory_dbs["model_gateway"],
            {"fake": _ScriptedSkillProvider()},  # type: ignore[dict-item]
            {"fake-gateway": [Route("fake", "f")]},
        )
        tool_gw = ToolGateway(
            memory_dbs["tool_gateway"],
            {"mock_search": MockSearchExecutor(), "skill": SkillToolExecutor(memory_dbs["tool_gateway"], quarantine)},
        )
        model_srv = build_model_server(
            memory_dbs["model_gateway"], parse_keys(f"runtime={m_key.hex()}"), m_ep, model_gw
        )
        tool_srv = build_tool_server(parse_keys(f"runtime={t_key.hex()}"), t_ep, tool_gw)
        runtime = DeepAgentsRuntime(
            memory_dbs["runtime"],
            memory_pg.dsn["checkpointer"],
            Gateways(RpcClient(m_ep, "runtime", m_key), RpcClient(t_ep, "runtime", t_key)),
            model="fake-gateway",
        )
        await model_srv.start()
        await tool_srv.start()
        await runtime.launch()
        try:
            task = submit_task(memory_dbs["api"], Scope(tenant_id, owner_id, workspace_id), "Use E2E skill and search")
            claim = control.claim_run(memory_dbs["runtime"], tenant_id, task["runId"], "w-e2e")
            outcome = await runtime.run_segment(claim, "default")
            assert outcome.status == "FINAL", outcome.detail
            assert "MARKER-E2E-7741" in outcome.text
            intents = memory_dbs["owner"].all(
                "SELECT tool_key, status_code FROM agent.tool_intents WHERE tenant_id=%s AND run_id=%s ORDER BY created_at",
                (tenant_id, claim.run_id),
            )
            assert [(r["tool_key"], r["status_code"]) for r in intents] == [
                ("skill_read", "DONE"),
                ("search", "DONE"),
            ]
            # Stopping/cancelling the run refuses resume/replay through the real gateway fence.
            with memory_dbs["owner"].tx(tenant_id) as c:
                c.execute(
                    "UPDATE agent.runs SET cancel_requested=true WHERE tenant_id=%s AND id=%s",
                    (tenant_id, claim.run_id),
                )
            blocked = await runtime.run_segment(claim, "default")
            assert blocked.status in {"CANCELLED", "ERROR"}
        finally:
            await runtime.close()
            await tool_srv.close()
            await model_srv.close()

    asyncio.run(_run_e2e())
