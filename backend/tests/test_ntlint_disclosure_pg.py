"""Owner-scoped approval display; ntlint sending is deliberately unavailable."""

from __future__ import annotations

import asyncio

import pytest
from aiagent_core import admin, commands, control
from aiagent_core.commands import CommandError, Scope
from aiagent_development.code_intelligence.models import Coverage, Identity
from aiagent_development.code_intelligence.projection import ProjectionFile, ProjectionManifest
from aiagent_development.contracts import ProjectScope
from aiagent_development.ntlint_disclosure import disclosure_request, disclosure_request_sha256
from aiagent_development.ntlint_scan_recipe import ntlint_scan_recipe
from aiagent_domain import uuid7
from aiagent_domain.rpcwire import RpcError
from aiagent_gateways.ntlint_provider import NtlintProviderDenied, NtlintTypesafeSender
from aiagent_gateways.sentinel_port import LocalSentinel
from aiagent_sentinel.authority import DestinationPolicy, EgressConfig, Sentinel
from psycopg.types.json import Jsonb

pytestmark = pytest.mark.pg


def test_owner_can_inspect_but_cannot_approve_unavailable_scan(dbs, pg, tenant, api):
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    ids = commands.submit_task(dbs["api"], scope, "synthetic disclosure", profile="development")
    claim = control.claim_run(dbs["runtime"], tenant["tenantId"], ids["runId"], "fixture-worker")
    project = ProjectScope(
        claim.tenant_id, claim.owner_user_id, "project", tenant["workspaceId"], "example/repo", "feat/a", "a" * 40, "1"
    )
    manifest = ProjectionManifest(
        Identity(claim.tenant_id, claim.owner_user_id, "binding", "1", "b" * 40),
        "c" * 40,
        (ProjectionFile("tests/test_a.py", "d" * 40, "e" * 64, 20),),
        20,
        Coverage.PARTIAL,
        (),
        "ntlint-selected-v1",
    )
    args = disclosure_request(
        project,
        manifest,
        ntlint_scan_recipe(manifest, ("tests/test_a.py",), arm="bare"),
        snapshot_id="snapshot",
        max_input_tokens=1000,
        max_cost_micro_usd=2500,
        wall_ms=30000,
        toolchain_sha256="f" * 64,
        image_digest="sha256:" + "1" * 64,
    )
    digest, intent_id, approval_id = disclosure_request_sha256(args), uuid7(), uuid7()
    with dbs["owner"].tx() as c:
        c.execute(
            "INSERT INTO agent.tool_intents(tenant_id,id,task_id,run_id,tool_key,invocation_key,request_sha256,"
            "safe_arguments_json,risk_class,goal_revision,status_code) "
            "VALUES (%s,%s,%s,%s,'ntlint.scan','fixture',%s,%s,'external_irreversible',%s,'PENDING_APPROVAL')",
            (claim.tenant_id, intent_id, claim.task_id, claim.run_id, digest, Jsonb(args), claim.goal_revision),
        )
        c.execute(
            "INSERT INTO agent.approval_records(tenant_id,id,tool_intent_id,task_id,run_id,owner_user_id,tool_key,"
            "request_sha256,goal_revision,safe_summary,expires_at,decision_code,record_version) "
            "VALUES (%s,%s,%s,%s,%s,%s,'ntlint.scan',%s,%s,'fixture',now()+interval '1 hour','PENDING',1)",
            (
                claim.tenant_id,
                approval_id,
                intent_id,
                claim.task_id,
                claim.run_id,
                claim.owner_user_id,
                digest,
                claim.goal_revision,
            ),
        )
    response = api.get(f"/v1/tasks/{claim.task_id}", headers={"Authorization": f"Bearer {tenant['token']}"})
    assert response.status_code == 200
    approval = response.json()["approvals"][0]
    assert approval["disclosure"]["paths"] == ["tests/test_a.py"]
    assert approval["disclosure"]["commitSha"] == "b" * 40 and approval["actionAvailable"] is False
    other_intent, other_approval = uuid7(), uuid7()
    with dbs["owner"].tx() as c:
        c.execute(
            "INSERT INTO agent.tool_intents(tenant_id,id,task_id,run_id,tool_key,invocation_key,request_sha256,"
            "safe_arguments_json,risk_class,goal_revision,status_code) "
            "VALUES (%s,%s,%s,%s,'send_message','other-fixture',%s,%s,'external_irreversible',%s,'PENDING_APPROVAL')",
            (
                claim.tenant_id,
                other_intent,
                claim.task_id,
                claim.run_id,
                "a" * 64,
                Jsonb({"to": "fixture", "body": "do-not-display"}),
                claim.goal_revision,
            ),
        )
        c.execute(
            "INSERT INTO agent.approval_records(tenant_id,id,tool_intent_id,task_id,run_id,owner_user_id,tool_key,"
            "request_sha256,goal_revision,safe_summary,expires_at,decision_code,record_version) "
            "VALUES (%s,%s,%s,%s,%s,%s,'send_message',%s,%s,'message',now()+interval '1 hour','PENDING',1)",
            (
                claim.tenant_id,
                other_approval,
                other_intent,
                claim.task_id,
                claim.run_id,
                claim.owner_user_id,
                "a" * 64,
                claim.goal_revision,
            ),
        )
    listed = api.get(f"/v1/tasks/{claim.task_id}", headers={"Authorization": f"Bearer {tenant['token']}"}).json()
    message = next(item for item in listed["approvals"] if item["id"] == other_approval)
    assert "disclosure" not in message and "actionAvailable" not in message and "do-not-display" not in str(listed)
    assert message["safeArguments"] == {"to": "fixture", "body": "[redacted]"}
    sentinel = Sentinel(
        dbs["sentinel"],
        EgressConfig(
            {"typesafe-ai": DestinationPolicy("typesafe-ai", "https", "api.typesafe.ai", 443, frozenset({"POST"}))}
        ),
        b"s" * 32,
    )
    with pytest.raises(RpcError) as denied:
        sentinel.authorize(
            claim, intent_id, "https", "api.typesafe.ai", 443, "POST", target_path="/v1/systemone", body_sha256="a" * 64
        )
    assert denied.value.code == "DESTINATION_NOT_BOUND_TO_TOOL"

    async def sender_cannot_bypass_sentinel():
        from test_ntlint_provider import FixtureAuthority, credential, setup_request, start_proxy

        _, _, _, synthetic_body = setup_request()
        authority = FixtureAuthority(claim, digest, intent_id=intent_id)
        server, proxy, seen = await start_proxy()
        try:
            sender = NtlintTypesafeSender(
                proxy_url=proxy, sentinel=LocalSentinel(sentinel), authority=authority, resolve_credential=credential
            )
            with pytest.raises(NtlintProviderDenied):
                await sender.send(claim, intent_id, args, digest, synthetic_body)
            assert not seen and authority.events[-1] == ("NOT_SENT", None, None)
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(sender_cannot_bypass_sentinel())
    other = admin.add_user(pg.owner, tenant["tenantId"])
    assert (
        api.get(f"/v1/tasks/{claim.task_id}", headers={"Authorization": f"Bearer {other['token']}"}).status_code == 404
    )
    with pytest.raises(CommandError) as error:
        commands.decide_approval(dbs["api"], scope, approval_id, "APPROVED", digest, 1)
    assert error.value.code == "NTLINT_UNAVAILABLE"
    decision = api.post(
        f"/v1/approvals/{approval_id}/decision",
        headers={"Authorization": f"Bearer {tenant['token']}"},
        json={"schemaVersion": "1.0", "decision": "APPROVED", "requestSha256": digest, "expectedRecordVersion": "1"},
    )
    assert decision.status_code == 409 and decision.json()["error"] == "NTLINT_UNAVAILABLE"
    # A mismatched stored request must not be presented as reviewable.
    with dbs["owner"].tx() as c:
        c.execute(
            "UPDATE agent.tool_intents SET safe_arguments_json=%s WHERE tenant_id=%s AND id=%s",
            (Jsonb({**args, "arm": "file"}), claim.tenant_id, intent_id),
        )
    changed = api.get(f"/v1/tasks/{claim.task_id}", headers={"Authorization": f"Bearer {tenant['token']}"})
    changed_approval = next(item for item in changed.json()["approvals"] if item["id"] == approval_id)
    assert changed_approval["disclosure"] is None
    assert commands.decide_approval(dbs["api"], scope, approval_id, "REJECTED", digest, 1)["decision"] == "REJECTED"
