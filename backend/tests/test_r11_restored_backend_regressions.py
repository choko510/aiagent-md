"""Wave 4 AI-04 (Product UI / Chat / Agent UX) acceptance & regression tests (UX-T01..UX-T04)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import secrets
import socket
import threading
import time
from typing import Any
from unittest.mock import MagicMock

import pytest
import uvicorn
from aiagent_api.app import create_app
from aiagent_api.system_status import build_system_status
from aiagent_core import admin, commands, control, migrate, ops
from aiagent_core.commands import CommandError, Scope, _parse_deadline
from aiagent_core.db import Database
from aiagent_core.resources import ResourceGovernor
from aiagent_domain import uuid7
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _start_uvicorn_thread(app: FastAPI) -> tuple[int, uvicorn.Server, threading.Thread, socket.socket]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = int(sock.getsockname()[1])
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(cfg)
    th = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    th.start()
    deadline = time.time() + 10.0
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn test server failed to start"
    return port, server, th, sock


def test_ux_backend_deadline_validation_and_system_status_secret_free() -> None:
    """UX-02/UX-05: Deadline validation and secret-free fail-closed system status projection."""
    with pytest.raises(CommandError, match="INVALID_DEADLINE"):
        _parse_deadline("not-a-timestamp")
    past = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    with pytest.raises(CommandError, match="DEADLINE_IN_PAST"):
        _parse_deadline(past)
    future = (dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    parsed = _parse_deadline(future)
    assert parsed is not None and parsed.tzinfo is not None

    # Failing DB connection must report compatible=False cleanly without leaking details
    broken_db = MagicMock(spec=Database)
    broken_db.conn.side_effect = RuntimeError("postgresql://user:secretpw@127.0.0.1:5432/db connection refused")
    gov = ResourceGovernor()
    proj = _run(build_system_status(broken_db, gov))
    assert proj["schemaVersion"] == "1.0"
    assert proj["authorizesExecution"] is False
    assert proj["operatorControlsAvailable"] is False
    assert proj["schema"]["dbReachable"] is False
    assert proj["schema"]["compatible"] is False
    assert proj["schema"]["appSchemaVersion"] == migrate.APP_SCHEMA_VERSION
    assert proj["models"]["gatewayConnected"] is False
    assert proj["models"]["status"] in ("UNWIRED", "DEGRADED")
    assert len(proj["recoveryHints"]) > 0
    ops.assert_secret_free_payload(proj)

    # Unauthenticated GET /v1/system/status fails closed with 401
    app = create_app(broken_db)
    with TestClient(app) as client:
        assert client.get("/v1/system/status").status_code == 401


def test_ux_pg_tasks_search_pagination_deadline_approval_and_system_status(
    pg: Any, dbs: dict[str, Database], tenant: dict[str, str]
) -> None:
    """PG16 integration: Task search/paging, deadlineAt validation, approval expiry/safeArguments redaction,
    cross-owner isolation, and /v1/system/status secret-free projection."""
    other = admin.provision_tenant(pg.owner)
    app = create_app(dbs["api"], egress_proxy="")
    h1 = {"Authorization": f"Bearer {tenant['token']}"}
    h2 = {"Authorization": f"Bearer {other['token']}"}

    future_iso = (dt.datetime.now(dt.UTC) + dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    past_iso = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    with TestClient(app) as client:
        # Past deadline rejected with 422
        r_past = client.post(
            "/v1/tasks",
            headers=h1,
            json={"schemaVersion": "1.0", "goal": "past deadline", "deadlineAt": past_iso},
        )
        assert r_past.status_code == 422

        # Idempotent submit with deadlineAt
        idem_key = f"ux-pg-{secrets.token_hex(6)}"
        r1 = client.post(
            "/v1/tasks",
            headers={**h1, "Idempotency-Key": idem_key},
            json={"schemaVersion": "1.0", "goal": "Alpha research task", "deadlineAt": future_iso},
        )
        assert r1.status_code == 201, r1.text
        r1_dup = client.post(
            "/v1/tasks",
            headers={**h1, "Idempotency-Key": idem_key},
            json={"schemaVersion": "1.0", "goal": "Alpha research task", "deadlineAt": future_iso},
        )
        assert r1_dup.status_code == 201
        assert r1_dup.json()["taskId"] == r1.json()["taskId"]

        r2 = client.post(
            "/v1/tasks",
            headers=h1,
            json={"schemaVersion": "1.0", "goal": "Beta deployment check"},
        )
        assert r2.status_code == 201

        # Search + pagination + cross-owner isolation
        listed = client.get("/v1/tasks?q=Alpha&limit=10", headers=h1)
        assert listed.status_code == 200
        assert [x["id"] for x in listed.json()["items"]] == [r1.json()["taskId"]]
        assert listed.json()["total"] == 1

        paged = client.get("/v1/tasks?limit=1&offset=0", headers=h1)
        assert paged.status_code == 200
        assert len(paged.json()["items"]) == 1
        assert paged.json()["hasMore"] is True

        assert client.get("/v1/tasks", headers=h2).json()["items"] == []
        assert client.get(f"/v1/tasks/{r1.json()['taskId']}", headers=h2).status_code == 404

        # Seed expired approval and verify /v1/tasks/{id} + /v1/approvals/{id}/decision 409 EXPIRED
        scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
        t_apr = commands.submit_task(dbs["api"], scope, "Expired approval PG check")
        claim = control.claim_run(dbs["runtime"], tenant["tenantId"], t_apr["runId"], "ux-pg-worker")
        int_id = uuid7()
        apr_id = uuid7()
        req_sha = secrets.token_hex(32)
        with dbs["owner"].tx() as c:
            c.execute(
                "INSERT INTO agent.tool_intents(tenant_id, id, task_id, run_id, tool_key, invocation_key,"
                " request_sha256, safe_arguments_json, risk_class, goal_revision, status_code)"
                ' VALUES (%s,%s,%s,%s,\'http_message\',\'inv-ux-exp\',%s,\'{"destination":"https://example.com","apiKey":"sk-secret-value-12345"}\'::jsonb,'
                " 'external_irreversible',%s,'PENDING_APPROVAL')",
                (tenant["tenantId"], int_id, t_apr["taskId"], t_apr["runId"], req_sha, claim.goal_revision),
            )
            c.execute(
                "INSERT INTO agent.approval_records(tenant_id, id, tool_intent_id, task_id, run_id, owner_user_id,"
                " tool_key, request_sha256, goal_revision, safe_summary, expires_at, decision_code, record_version)"
                " VALUES (%s,%s,%s,%s,%s,%s,'http_message',%s,%s,'Expired external post',now() - interval '5 minutes','PENDING',1)",
                (
                    tenant["tenantId"],
                    apr_id,
                    int_id,
                    t_apr["taskId"],
                    t_apr["runId"],
                    tenant["userId"],
                    req_sha,
                    claim.goal_revision,
                ),
            )

        detail = client.get(f"/v1/tasks/{t_apr['taskId']}", headers=h1)
        assert detail.status_code == 200
        djson = detail.json()
        assert djson["approvals"][0]["expired"] is True
        assert djson["approvals"][0]["riskClass"] == "external_irreversible"
        assert "sk-secret-value-12345" not in json.dumps(djson)

        dec_exp = client.post(
            f"/v1/approvals/{apr_id}/decision",
            headers=h1,
            json={
                "schemaVersion": "1.0",
                "decision": "APPROVED",
                "requestSha256": req_sha,
                "expectedRecordVersion": "1",
            },
        )
        assert dec_exp.status_code == 409
        assert dec_exp.json()["error"] == "EXPIRED"

        # /v1/system/status against real PG16
        assert client.get("/v1/system/status").status_code == 401
        st = client.get("/v1/system/status", headers=h1)
        assert st.status_code == 200
        sjson = st.json()
        assert sjson["schema"]["compatible"] is True
        assert sjson["schema"]["schemaVersion"] == migrate.APP_SCHEMA_VERSION
        assert sjson["operatorControlsAvailable"] is False
        assert sjson["authorizesExecution"] is False
        ops.assert_secret_free_payload(sjson)
