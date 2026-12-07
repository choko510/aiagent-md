"""Spaces V8 real Chromium Playwright acceptance & security E2E suite (V8-T01..V8-T15)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from aiagent_api.ui_spaces_routes import InMemoryUiSpacesStore, build_ui_spaces_router
from aiagent_core import migrate, ops
from aiagent_core.commands import Scope
from aiagent_core.resources import ResourceGovernor
from aiagent_domain import uuid7
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse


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


def _build_v8_e2e_app(dist_dir: Path) -> tuple[FastAPI, dict[str, Any]]:
    app = FastAPI()
    store = InMemoryUiSpacesStore()

    owner_a = {
        "token": "aiag_v8_owner_a_token_123456",
        "cookie": "sess_v8_owner_a",
        "csrf": "csrf_v8_owner_a",
        "tenant_id": "019a2bc3-4d5e-7abc-8def-123456789001",
        "user_id": "019a2bc3-4d5e-7abc-8def-123456789002",
        "workspace_id": "019a2bc3-4d5e-7abc-8def-123456789003",
    }
    owner_b = {
        "token": "aiag_v8_owner_b_token_654321",
        "cookie": "sess_v8_owner_b",
        "csrf": "csrf_v8_owner_b",
        "tenant_id": "019a2bc3-4d5e-7abc-8def-123456789099",
        "user_id": "019a2bc3-4d5e-7abc-8def-123456789098",
        "workspace_id": "019a2bc3-4d5e-7abc-8def-123456789097",
    }

    now = dt.datetime.now(dt.UTC)
    now_iso = now.isoformat().replace("+00:00", "Z")
    past_iso = (now - dt.timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    future_iso = (now + dt.timedelta(hours=4)).isoformat().replace("+00:00", "Z")

    state: dict[str, Any] = {
        "owner_a": owner_a,
        "owner_b": owner_b,
        "active_sessions": {},
        "pre_auth_protected_calls": [],
        "tasks": {},
        "store": store,
        "sse_calls": {},
        "sse_last_event_ids": [],
        "sse_410_once": set(),
        "approval_decisions": [],
        "uploads": {},
        "multimodal_503": False,
        "uploads_fail_chunk_once": False,
    }

    def _current_user(request: Request, *, check_csrf: bool = False) -> dict[str, str]:
        sess_cookie = request.cookies.get("aiagent_session")
        user = state["active_sessions"].get(sess_cookie) if sess_cookie else None
        if user is None:
            state["pre_auth_protected_calls"].append(request.url.path)
            raise HTTPException(401, detail={"error": "UNAUTHENTICATED"})
        if check_csrf and request.headers.get("x-csrf-token") != user["csrf"]:
            raise HTTPException(403, detail={"error": "CSRF_INVALID"})
        return user

    def _scope_dep(request: Request) -> Scope:
        check_csrf = request.method.upper() in ("POST", "PUT", "PATCH", "DELETE")
        u = _current_user(request, check_csrf=check_csrf)
        return Scope(u["tenant_id"], u["user_id"], u["workspace_id"])

    def _dispatch_task(
        s: Scope,
        goal: str,
        *,
        profile: str = "default",
        model: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, str]:
        del idempotency_key
        tid = uuid7()
        rid = uuid7()
        t_now = dt.datetime.now(dt.UTC)
        t_iso = t_now.isoformat().replace("+00:00", "Z")
        task_obj = {
            "schemaVersion": "1.0",
            "id": tid,
            "state": "RUNNING",
            "profile": profile,
            "goalRevision": "1",
            "recordVersion": "1",
            "deadlineAt": future_iso,
            "createdAt": t_iso,
            "updatedAt": t_iso,
            "goalText": goal,
            "goalRevisions": [{"revision": "1", "goalText": goal, "createdAt": t_iso}],
            "budget": {"tokenBudget": 200000, "tokensUsed": 10, "maxModelCalls": 64, "modelCalls": 1},
            "run": {
                "id": rid,
                "state": "RUNNING",
                "attemptNo": 1,
                "leaseEpoch": "1",
                "headRevision": "1",
                "allowedModels": [model or "fake-gateway"],
                "result": None,
                "errorCode": None,
            },
            "approvals": [],
            "effects": [],
        }
        state["tasks"][tid] = task_obj
        store.tasks.append(
            {
                "id": tid,
                "tenant_id": s.tenant_id,
                "owner_user_id": s.user_id,
                "workspace_id": s.workspace_id,
                "status_code": "RUNNING",
                "profile_code": profile,
                "goal_revision": 1,
                "active_run_id": rid,
                "run_state": "RUNNING",
                "goal_text": goal,
                "deadline_at": t_now + dt.timedelta(hours=2),
                "lease_expires_at": t_now + dt.timedelta(minutes=5),
                "error_code": None,
                "created_at": t_now,
                "updated_at": t_now,
            }
        )
        return {"taskId": tid, "runId": rid}

    # Seed Owner A data in InMemoryUiSpacesStore for Activity, Approvals, Watches, Artifacts, and SSE
    scope_a = Scope(owner_a["tenant_id"], owner_a["user_id"], owner_a["workspace_id"])
    sp_res_space, sp_res_ch = store.create_space(
        scope_a, name="E2E Ops Space", icon="🚀", accent=None, description="Ops", pinned=False
    )
    sp_id = sp_res_space["id"]
    ch_id = sp_res_ch["id"]

    # Seed artifacts (html_sandbox, denied 403, unsupported)
    art_html_id = uuid7()
    art_denied_id = uuid7()
    art_unsup_id = uuid7()
    for aid, fname, fmt, mime in (
        (art_html_id, "report.html", "html", "text/html"),
        (art_denied_id, "secret.pdf", "pdf", "application/pdf"),
        (art_unsup_id, "raw.bin", "bin", "application/octet-stream"),
    ):
        store.artifacts.append(
            {
                "id": aid,
                "tenant_id": owner_a["tenant_id"],
                "owner_user_id": owner_a["user_id"],
                "workspace_id": owner_a["workspace_id"],
                "task_id": None,
                "run_id": None,
                "artifact_kind": "generated",
                "file_name": fname,
                "format": fmt,
                "mime_type": mime,
                "byte_length": 512,
                "status": "verified",
                "created_at": now,
                "expires_at": now + dt.timedelta(days=7),
            }
        )

    # Link artifacts to a message in Ops Space main channel
    store.create_message(
        scope_a,
        channel_id=ch_id,
        thread_id=None,
        role="assistant",
        content="Ops artifacts generated",
        artifact_ids=[art_html_id, art_denied_id, art_unsup_id],
        ui_surface=None,
        idempotency_key="seed-msg-arts",
    )

    # Seed Tasks:
    # 1) Active SSE task linked to Ops Space message
    sse_task_id = uuid7()
    sse_run_id = uuid7()
    state["sse_410_once"].add(sse_task_id)
    state["tasks"][sse_task_id] = {
        "schemaVersion": "1.0",
        "id": sse_task_id,
        "state": "RUNNING",
        "profile": "default",
        "goalRevision": "1",
        "recordVersion": "1",
        "deadlineAt": future_iso,
        "createdAt": now_iso,
        "updatedAt": now_iso,
        "goalText": "Ops Space SSE Stream Task",
        "goalRevisions": [{"revision": "1", "goalText": "Ops Space SSE Stream Task", "createdAt": now_iso}],
        "run": {
            "id": sse_run_id,
            "state": "RUNNING",
            "attemptNo": 1,
            "leaseEpoch": "1",
            "headRevision": "1",
            "allowedModels": ["fake-gateway"],
            "result": None,
            "errorCode": None,
        },
        "approvals": [],
        "effects": [],
    }
    store.tasks.append(
        {
            "id": sse_task_id,
            "tenant_id": owner_a["tenant_id"],
            "owner_user_id": owner_a["user_id"],
            "workspace_id": owner_a["workspace_id"],
            "status_code": "RUNNING",
            "profile_code": "default",
            "goal_revision": 1,
            "active_run_id": sse_run_id,
            "run_state": "RUNNING",
            "goal_text": "Ops Space SSE Stream Task",
            "deadline_at": now + dt.timedelta(hours=1),
            "lease_expires_at": now + dt.timedelta(minutes=5),
            "error_code": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    store.create_message(
        scope_a,
        channel_id=ch_id,
        thread_id=None,
        role="user",
        content="Start Ops SSE task",
        artifact_ids=[],
        ui_surface=None,
        idempotency_key="seed-msg-sse",
        task_id=sse_task_id,
        run_id=sse_run_id,
    )

    # 2) Task with UNKNOWN/stale/timedOut flags for Activity Center
    unknown_task_id = uuid7()
    unknown_run_id = uuid7()
    state["tasks"][unknown_task_id] = {
        "schemaVersion": "1.0",
        "id": unknown_task_id,
        "state": "WAITING_RECONCILIATION",
        "profile": "default",
        "goalRevision": "1",
        "recordVersion": "1",
        "deadlineAt": past_iso,
        "createdAt": now_iso,
        "updatedAt": now_iso,
        "goalText": "Stale Unknown Effect Task",
        "run": {
            "id": unknown_run_id,
            "state": "WAITING_RECONCILIATION",
            "attemptNo": 1,
            "leaseEpoch": "1",
            "headRevision": "2",
            "result": None,
            "errorCode": "TIMEOUT",
        },
        "approvals": [],
        "effects": [{"id": "ef-unk", "tool": "http.post", "status": "UNKNOWN", "riskClass": "external_irreversible"}],
    }
    store.tasks.append(
        {
            "id": unknown_task_id,
            "tenant_id": owner_a["tenant_id"],
            "owner_user_id": owner_a["user_id"],
            "workspace_id": owner_a["workspace_id"],
            "status_code": "RUNNING",
            "profile_code": "default",
            "goal_revision": 1,
            "active_run_id": unknown_run_id,
            "run_state": "RUNNING",
            "goal_text": "Stale Unknown Effect Task",
            "deadline_at": now - dt.timedelta(minutes=10),
            "lease_expires_at": now - dt.timedelta(minutes=5),
            "error_code": "EXECUTION_TIMEOUT",
            "created_at": now - dt.timedelta(minutes=15),
            "updated_at": now - dt.timedelta(minutes=1),
        }
    )
    store.tool_intents.append({"tenant_id": owner_a["tenant_id"], "task_id": unknown_task_id, "status_code": "UNKNOWN"})

    # 3) Completed task
    done_task_id = uuid7()
    done_run_id = uuid7()
    store.tasks.append(
        {
            "id": done_task_id,
            "tenant_id": owner_a["tenant_id"],
            "owner_user_id": owner_a["user_id"],
            "workspace_id": owner_a["workspace_id"],
            "status_code": "SUCCEEDED",
            "profile_code": "default",
            "goal_revision": 1,
            "active_run_id": done_run_id,
            "run_state": "SUCCEEDED",
            "goal_text": "Completed Daily Digest",
            "deadline_at": None,
            "lease_expires_at": None,
            "error_code": None,
            "created_at": now - dt.timedelta(hours=2),
            "updated_at": now - dt.timedelta(hours=1),
        }
    )

    # 4) Approvals tasks:
    #    - apr_task_id: expired, ntlint (actionAvailable=False), conflict-409, and valid approval
    #    - apr_rec_task_id: dedicated task for reconciliationRequired / UNKNOWN flow
    apr_task_id = uuid7()
    apr_run_id = uuid7()
    apr_rec_task_id = uuid7()
    apr_rec_run_id = uuid7()
    apr_expired_id = uuid7()
    apr_ntlint_id = uuid7()
    apr_conflict_id = uuid7()
    apr_reconcile_id = uuid7()
    apr_valid_id = uuid7()
    ntlint_disclosure = {
        "projectId": "proj-v8",
        "repository": "aiagent-md",
        "commitSha": "503b29ab038d913da5f199fb17174704b3424ef7",
        "snapshotId": "snap-1",
        "manifestSha256": "a" * 64,
        "workspaceId": owner_a["workspace_id"],
        "bindingId": "bind-1",
        "workspaceRevision": "1",
        "toolchainSha256": "b" * 64,
        "imageDigest": "sha256:" + "c" * 64,
        "recipeSha256": "d" * 64,
        "toolVersion": "0.1.1",
        "paths": ["web/src/spaces-v8/TrustedApprovalDialog.tsx"],
        "arm": "bare",
        "provider": "typesafe-systemone",
        "sourceBytes": 2048,
        "maxInputTokens": 4096,
        "maxCostMicroUsd": 1500,
        "wallMs": 5000,
    }
    state["tasks"][apr_task_id] = {
        "schemaVersion": "1.0",
        "id": apr_task_id,
        "state": "WAITING_INPUT",
        "profile": "default",
        "goalRevision": "2",
        "recordVersion": "1",
        "deadlineAt": future_iso,
        "createdAt": now_iso,
        "updatedAt": now_iso,
        "goalText": "Approval Matrix Verification",
        "run": {
            "id": apr_run_id,
            "state": "WAITING_APPROVAL",
            "attemptNo": 1,
            "leaseEpoch": "1",
            "headRevision": "3",
            "result": None,
            "errorCode": None,
        },
        "approvals": [
            {
                "id": apr_expired_id,
                "tool": "http.post",
                "summary": "Expired Webhook Post",
                "decision": "PENDING",
                "requestSha256": "1" * 64,
                "recordVersion": "1",
                "goalRevision": "2",
                "expiresAt": past_iso,
                "expired": True,
                "requestedAt": now_iso,
                "riskClass": "external_irreversible",
                "safeArguments": {"url": "https://api.example.com/expired"},
            },
            {
                "id": apr_ntlint_id,
                "tool": "ntlint.scan",
                "summary": "ntlint Scan Unavailable",
                "decision": "PENDING",
                "requestSha256": "2" * 64,
                "recordVersion": "1",
                "goalRevision": "2",
                "expiresAt": future_iso,
                "expired": False,
                "actionAvailable": False,
                "disclosure": ntlint_disclosure,
                "requestedAt": now_iso,
                "riskClass": "external_irreversible",
            },
            {
                "id": apr_conflict_id,
                "tool": "http.post",
                "summary": "Server 409 Conflict Approval",
                "decision": "PENDING",
                "requestSha256": "3" * 64,
                "recordVersion": "1",
                "goalRevision": "2",
                "expiresAt": future_iso,
                "expired": False,
                "requestedAt": now_iso,
                "riskClass": "external_irreversible",
                "safeArguments": {"target": "conflict-endpoint"},
            },
            {
                "id": apr_valid_id,
                "tool": "http.post",
                "summary": "Valid External Publish",
                "decision": "PENDING",
                "requestSha256": "5" * 64,
                "recordVersion": "1",
                "goalRevision": "2",
                "expiresAt": future_iso,
                "expired": False,
                "requestedAt": now_iso,
                "riskClass": "external_irreversible",
                "safeArguments": {"target": "https://api.example.com/publish"},
            },
        ],
        "effects": [],
    }
    state["tasks"][apr_rec_task_id] = {
        "schemaVersion": "1.0",
        "id": apr_rec_task_id,
        "state": "WAITING_INPUT",
        "profile": "default",
        "goalRevision": "1",
        "recordVersion": "1",
        "deadlineAt": future_iso,
        "createdAt": now_iso,
        "updatedAt": now_iso,
        "goalText": "Approval Reconciliation Verification",
        "run": {
            "id": apr_rec_run_id,
            "state": "WAITING_APPROVAL",
            "attemptNo": 1,
            "leaseEpoch": "1",
            "headRevision": "1",
            "result": None,
            "errorCode": None,
        },
        "approvals": [
            {
                "id": apr_reconcile_id,
                "tool": "http.post",
                "summary": "Reconciliation Required Approval",
                "decision": "PENDING",
                "requestSha256": "4" * 64,
                "recordVersion": "1",
                "goalRevision": "1",
                "expiresAt": future_iso,
                "expired": False,
                "requestedAt": now_iso,
                "riskClass": "external_irreversible",
                "safeArguments": {"target": "reconcile-endpoint"},
            }
        ],
        "effects": [],
    }
    store.tasks.append(
        {
            "id": apr_rec_task_id,
            "tenant_id": owner_a["tenant_id"],
            "owner_user_id": owner_a["user_id"],
            "workspace_id": owner_a["workspace_id"],
            "status_code": "WAITING_INPUT",
            "profile_code": "default",
            "goal_revision": 1,
            "active_run_id": apr_rec_run_id,
            "run_state": "WAITING_APPROVAL",
            "goal_text": "Approval Reconciliation Verification",
            "deadline_at": now + dt.timedelta(hours=4),
            "lease_expires_at": None,
            "error_code": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    store.tasks.append(
        {
            "id": apr_task_id,
            "tenant_id": owner_a["tenant_id"],
            "owner_user_id": owner_a["user_id"],
            "workspace_id": owner_a["workspace_id"],
            "status_code": "WAITING_INPUT",
            "profile_code": "default",
            "goal_revision": 2,
            "active_run_id": apr_run_id,
            "run_state": "WAITING_APPROVAL",
            "goal_text": "Approval Matrix Verification",
            "deadline_at": now + dt.timedelta(hours=4),
            "lease_expires_at": None,
            "error_code": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    for aid, tid, rid, grev, tool, summ, exp_dt in (
        (apr_expired_id, apr_task_id, apr_run_id, 2, "http.post", "Expired Webhook Post", now - dt.timedelta(hours=1)),
        (
            apr_ntlint_id,
            apr_task_id,
            apr_run_id,
            2,
            "ntlint.scan",
            "ntlint Scan Unavailable",
            now + dt.timedelta(hours=4),
        ),
        (
            apr_conflict_id,
            apr_task_id,
            apr_run_id,
            2,
            "http.post",
            "Server 409 Conflict Approval",
            now + dt.timedelta(hours=4),
        ),
        (
            apr_reconcile_id,
            apr_rec_task_id,
            apr_rec_run_id,
            1,
            "http.post",
            "Reconciliation Required Approval",
            now + dt.timedelta(hours=4),
        ),
        (apr_valid_id, apr_task_id, apr_run_id, 2, "http.post", "Valid External Publish", now + dt.timedelta(hours=4)),
    ):
        store.approval_records.append(
            {
                "id": aid,
                "tenant_id": owner_a["tenant_id"],
                "owner_user_id": owner_a["user_id"],
                "task_id": tid,
                "run_id": rid,
                "tool_key": tool,
                "safe_summary": summ,
                "decision_code": "PENDING",
                "goal_revision": grev,
                "expires_at": exp_dt,
                "requested_at": now,
                "decided_at": None,
                "record_version": 1,
            }
        )

    # 5) Active Watch
    watch_id = uuid7()
    store.watches.append(
        {
            "watch_id": watch_id,
            "tenant_id": owner_a["tenant_id"],
            "owner_user_id": owner_a["user_id"],
            "workspace_id": owner_a["workspace_id"],
            "timezone_id": "UTC",
            "local_hour": 9,
            "local_minute": 0,
            "start_utc": now - dt.timedelta(days=1),
            "max_occurrences": 10,
            "revision": 1,
            "active": True,
            "target_url": "https://user:secretpass@monitor.example.com/feed?token=tok_leak",
            "source_config_json": {"lifecycleState": "active"},
            "profile_code": "default",
            "auto_dispatch_enabled": True,
            "created_at": now - dt.timedelta(hours=1),
            "updated_at": now,
        }
    )

    state["ids"] = {
        "space_id": sp_id,
        "channel_id": ch_id,
        "sse_task_id": sse_task_id,
        "sse_run_id": sse_run_id,
        "unknown_task_id": unknown_task_id,
        "unknown_run_id": unknown_run_id,
        "done_task_id": done_task_id,
        "done_run_id": done_run_id,
        "apr_task_id": apr_task_id,
        "apr_expired_id": apr_expired_id,
        "apr_ntlint_id": apr_ntlint_id,
        "apr_conflict_id": apr_conflict_id,
        "apr_reconcile_id": apr_reconcile_id,
        "apr_valid_id": apr_valid_id,
        "watch_id": watch_id,
        "art_html_id": art_html_id,
        "art_denied_id": art_denied_id,
        "art_unsup_id": art_unsup_id,
    }

    # Auth endpoints
    @app.get("/v1/auth/session")
    async def get_session(request: Request) -> dict[str, Any]:
        sess_cookie = request.cookies.get("aiagent_session")
        user = state["active_sessions"].get(sess_cookie) if sess_cookie else None
        if user is None:
            raise HTTPException(401, "unauthenticated")
        return {
            "schemaVersion": "1.0",
            "authenticated": True,
            "authMode": "session",
            "tenantId": user["tenant_id"],
            "userId": user["user_id"],
            "workspaceId": user["workspace_id"],
            "csrfToken": user["csrf"],
            "expiresAt": future_iso,
        }

    @app.post("/v1/auth/session", status_code=201)
    async def login(request: Request) -> JSONResponse:
        body = await request.json()
        tok = body.get("token")
        user = owner_a if tok == owner_a["token"] else owner_b if tok == owner_b["token"] else None
        if user is None:
            raise HTTPException(401, "unauthenticated")
        state["active_sessions"][user["cookie"]] = user
        resp = JSONResponse(
            {
                "schemaVersion": "1.0",
                "authenticated": True,
                "authMode": "session",
                "tenantId": user["tenant_id"],
                "userId": user["user_id"],
                "workspaceId": user["workspace_id"],
                "csrfToken": user["csrf"],
                "expiresAt": future_iso,
            },
            status_code=201,
        )
        resp.set_cookie("aiagent_session", user["cookie"], httponly=True, samesite="lax", path="/")
        return resp

    @app.delete("/v1/auth/session")
    async def logout(request: Request) -> JSONResponse:
        u = _current_user(request, check_csrf=True)
        state["active_sessions"].pop(u["cookie"], None)
        resp = JSONResponse({"schemaVersion": "1.0", "authenticated": False})
        resp.delete_cookie("aiagent_session", path="/")
        return resp

    def _model_catalog_snapshot() -> dict[str, Any]:
        return {
            "schemaVersion": "1.0",
            "gatewayConnected": True,
            "profile": "development",
            "catalogRevision": "1",
            "models": [
                {
                    "model": "fake-gateway",
                    "enabled": True,
                    "revision": "1",
                    "status": "READY_DEV",
                    "reason": "OK",
                    "selectable": True,
                    "externalRecipient": False,
                    "capabilities": None,
                    "rate": {"configured": False},
                },
                {
                    "model": "claude-sonnet-5-5",
                    "enabled": False,
                    "revision": "0",
                    "status": "UNWIRED",
                    "reason": "MODEL_GATEWAY_UNWIRED",
                    "selectable": False,
                    "externalRecipient": True,
                    "capabilities": None,
                    "rate": {"configured": False},
                },
            ],
        }

    # Mount real Spaces V8 UI router
    app.include_router(
        build_ui_spaces_router(
            lambda: None,  # type: ignore[arg-type,return-value]
            _scope_dep,
            store=store,
            model_catalog_provider=lambda _tid: _model_catalog_snapshot(),
            task_dispatcher=_dispatch_task,
        )
    )

    @app.get("/v1/models")
    async def models_list(request: Request) -> dict[str, Any]:
        _current_user(request)
        return _model_catalog_snapshot()

    @app.get("/v1/tasks")
    async def list_tasks(request: Request) -> dict[str, Any]:
        u = _current_user(request)
        items = [
            {
                "id": t["id"],
                "state": t["status_code"],
                "profile": t["profile_code"],
                "goalRevision": str(t["goal_revision"]),
                "goalSummary": str(t["goal_text"])[:160],
                "activeRunId": t["active_run_id"],
                "runState": t["run_state"],
                "createdAt": now_iso,
                "updatedAt": now_iso,
            }
            for t in store.tasks
            if t["owner_user_id"] == u["user_id"]
        ]
        return {"schemaVersion": "1.0", "items": items, "total": len(items), "hasMore": False}

    @app.get("/v1/tasks/{task_id}")
    async def get_task(task_id: str, request: Request) -> dict[str, Any]:
        _current_user(request)
        t = state["tasks"].get(task_id)
        if t is None:
            raise HTTPException(404, detail={"error": "NOT_FOUND"})
        return t

    @app.get("/v1/tasks/{task_id}/stream")
    async def get_task_stream_deltas(task_id: str, request: Request) -> dict[str, Any]:
        _current_user(request)
        del task_id
        return {"provisional": True, "deltas": []}

    @app.get("/v1/tasks/{task_id}/memory")
    async def get_task_mem(task_id: str, request: Request) -> dict[str, Any]:
        _current_user(request)
        del task_id
        return {"items": []}

    @app.get("/v1/tasks/{task_id}/context-policy")
    async def get_task_pol(task_id: str, request: Request) -> dict[str, Any]:
        _current_user(request)
        del task_id
        return {"policy": None}

    @app.get("/v1/tasks/{task_id}/events/stream")
    async def stream_task_events(
        task_id: str,
        request: Request,
        after_offset: int = 0,
        follow: bool = False,
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> Any:
        _current_user(request)
        t = state["tasks"].get(task_id)
        if t is None:
            raise HTTPException(404, detail={"error": "NOT_FOUND"})
        if last_event_id:
            state["sse_last_event_ids"].append(last_event_id)
        calls = state["sse_calls"].get(task_id, 0) + 1
        state["sse_calls"][task_id] = calls

        if follow and task_id in state["sse_410_once"]:
            state["sse_410_once"].remove(task_id)
            return JSONResponse({"error": "STREAM_CURSOR_EXPIRED"}, status_code=410)

        if follow:
            t["state"] = "SUCCEEDED"
            t["run"]["state"] = "SUCCEEDED"
            t["run"]["result"] = "Completed after 410 resync"
            for st_row in store.tasks:
                if st_row["id"] == task_id:
                    st_row["status_code"] = "SUCCEEDED"
                    st_row["run_state"] = "SUCCEEDED"

            async def burst_events() -> Any:
                # Emit out-of-order + duplicate + >200 burst + secret thinking field
                offsets = [5, 2, 3, 2, *range(4, 230)]
                for off in offsets:
                    ev = {
                        "id": f"ev-{off}",
                        "kind": "task.step",
                        "offset": off,
                        "payload": {"step": off, "thinking": "SECRET_THOUGHT_MUST_NOT_LEAK"},
                        "occurredAt": now_iso,
                    }
                    yield f"id: {off}\nevent: task.step\ndata: {json.dumps(ev)}\n\n"

            return StreamingResponse(burst_events(), media_type="text/event-stream")

        if after_offset == 0:
            ev = {
                "id": "ev-1",
                "kind": "task.accepted",
                "offset": 1,
                "payload": {"goalRevision": "1"},
                "occurredAt": now_iso,
            }
            return StreamingResponse(
                iter([f"id: 1\nevent: task.accepted\ndata: {json.dumps(ev)}\n\n"]),
                media_type="text/event-stream",
            )
        return StreamingResponse(iter([]), media_type="text/event-stream")

    @app.post("/v1/tasks/{task_id}/{action}")
    async def control_task(task_id: str, action: str, request: Request) -> dict[str, str]:
        _current_user(request, check_csrf=True)
        t = state["tasks"].get(task_id)
        if t is None:
            raise HTTPException(404, detail={"error": "NOT_FOUND"})
        new_state = {"pause": "PAUSED", "resume": "RUNNING", "cancel": "CANCELLED"}.get(action)
        if new_state is None:
            raise HTTPException(422, detail={"error": "INVALID_ACTION"})
        t["state"] = new_state
        t["run"]["state"] = new_state
        for st_row in store.tasks:
            if st_row["id"] == task_id:
                st_row["status_code"] = new_state
                st_row["run_state"] = new_state
        return {"taskId": task_id, "state": new_state}

    @app.post("/v1/approvals/{approval_id}/decision")
    async def decide_approval(approval_id: str, request: Request) -> dict[str, Any]:
        _current_user(request, check_csrf=True)
        body = await request.json()
        if approval_id == apr_conflict_id:
            raise HTTPException(409, detail={"error": "STALE_RECORD_VERSION"})
        if approval_id == apr_reconcile_id:
            t = state["tasks"][apr_rec_task_id]
            t["state"] = "WAITING_RECONCILIATION"
            t["run"]["state"] = "WAITING_RECONCILIATION"
            t["effects"].append({"id": "ef-rec", "tool": "http.post", "status": "UNKNOWN"})
            return {"status": "UNKNOWN", "reconciliationRequired": True}
        for t in state["tasks"].values():
            for a in t["approvals"]:
                if a["id"] == approval_id:
                    if a.get("expired"):
                        a["decision"] = "EXPIRED"
                        raise HTTPException(409, detail={"error": "EXPIRED"})
                    a["decision"] = body["decision"]
                    for rec in store.approval_records:
                        if rec["id"] == approval_id:
                            rec["decision_code"] = body["decision"]
                            rec["decided_at"] = dt.datetime.now(dt.UTC)
                    state["approval_decisions"].append((approval_id, body["decision"]))
                    return {"status": body["decision"], "approvalId": approval_id}
        raise HTTPException(404, detail={"error": "NOT_FOUND"})

    @app.post("/v1/watches/{watch_id}/{action}")
    async def control_watch(watch_id: str, action: str, request: Request) -> dict[str, Any]:
        _current_user(request, check_csrf=True)
        for w in store.watches:
            if w["watch_id"] == watch_id:
                if action == "pause":
                    w["active"] = False
                    w["source_config_json"] = {"lifecycleState": "paused"}
                elif action == "resume":
                    w["active"] = True
                    w["source_config_json"] = {"lifecycleState": "active"}
                elif action == "retire":
                    w["active"] = False
                    w["source_config_json"] = {"lifecycleState": "retired"}
                else:
                    raise HTTPException(422, detail={"error": "INVALID_ACTION"})
                w["updated_at"] = dt.datetime.now(dt.UTC)
                return {"watchId": watch_id, "lifecycleState": w["source_config_json"]["lifecycleState"]}
        raise HTTPException(404, detail={"error": "NOT_FOUND"})

    @app.get("/v1/multimodal/capabilities")
    async def mm_caps(request: Request) -> JSONResponse:
        _current_user(request)
        if state["multimodal_503"]:
            return JSONResponse({"error": "MULTIMODAL_DISABLED"}, status_code=503)
        return JSONResponse(
            {
                "parserIsolation": "subprocess_rlimit",
                "externalVision": False,
                "localOcr": "unavailable",
                "note": "E2E test multimodal",
            }
        )

    @app.post("/v1/multimodal/uploads", status_code=201)
    async def mm_start_upload(request: Request) -> JSONResponse:
        _current_user(request, check_csrf=True)
        if state["multimodal_503"]:
            return JSONResponse({"error": "MULTIMODAL_DISABLED"}, status_code=503)
        body = await request.json()
        uid = uuid7()
        state["uploads"][uid] = {"meta": body, "chunks": {}}
        return JSONResponse({"uploadId": uid}, status_code=201)

    @app.put("/v1/multimodal/uploads/{upload_id}/chunks/{idx}")
    async def mm_put_chunk(upload_id: str, idx: int, request: Request) -> JSONResponse:
        _current_user(request, check_csrf=True)
        if state["uploads_fail_chunk_once"]:
            state["uploads_fail_chunk_once"] = False
            return JSONResponse({"error": "TEMP_CHUNK_ERROR"}, status_code=502)
        up = state["uploads"].get(upload_id)
        if up is None:
            raise HTTPException(404, detail={"error": "NOT_FOUND"})
        up["chunks"][idx] = await request.body()
        return JSONResponse({"ok": True, "chunkIndex": idx})

    @app.post("/v1/multimodal/uploads/{upload_id}/complete")
    async def mm_complete_upload(upload_id: str, request: Request) -> dict[str, Any]:
        u = _current_user(request, check_csrf=True)
        up = state["uploads"].get(upload_id)
        if up is None:
            raise HTTPException(404, detail={"error": "NOT_FOUND"})
        aid = uuid7()
        store.artifacts.append(
            {
                "id": aid,
                "tenant_id": u["tenant_id"],
                "owner_user_id": u["user_id"],
                "workspace_id": u["workspace_id"],
                "task_id": None,
                "run_id": None,
                "artifact_kind": "multimodal",
                "file_name": up["meta"]["fileName"],
                "format": "txt",
                "mime_type": up["meta"]["declaredMediaType"],
                "byte_length": up["meta"]["byteLength"],
                "status": "verified",
                "created_at": dt.datetime.now(dt.UTC),
                "expires_at": None,
            }
        )
        return {
            "artifactId": aid,
            "displayName": up["meta"]["fileName"],
            "format": "txt",
            "sha256": up["meta"]["sha256"],
            "byteLength": up["meta"]["byteLength"],
            "quarantineState": "verified",
        }

    @app.get("/v1/artifacts/generated/{artifact_id}/preview")
    async def gen_preview(artifact_id: str, request: Request) -> JSONResponse:
        _current_user(request)
        if artifact_id == art_denied_id:
            return JSONResponse({"error": "ARTIFACT_ACCESS_DENIED"}, status_code=403)
        if artifact_id == art_unsup_id:
            return JSONResponse(
                {
                    "artifact": {"artifactId": artifact_id, "fileName": "raw.bin", "format": "bin"},
                    "inspection": {"passed": True, "verifier": "test"},
                    "preview": {"available": False, "kind": "none", "reason": "UNSUPPORTED_BINARY_FORMAT"},
                }
            )
        if artifact_id == art_html_id:
            return JSONResponse(
                {
                    "artifact": {"artifactId": artifact_id, "fileName": "report.html", "format": "html"},
                    "inspection": {"passed": True, "verifier": "test"},
                    "preview": {
                        "available": True,
                        "kind": "html_sandbox",
                        "html": "<html><body><p>Sandboxed HTML Report</p><script>window.__html_xss_hit = 1;</script></body></html>",
                    },
                }
            )
        raise HTTPException(404, detail={"error": "NOT_FOUND"})

    @app.get("/v1/artifacts/generated/{artifact_id}/download")
    async def gen_download(artifact_id: str, request: Request) -> Response:
        _current_user(request)
        if artifact_id == art_denied_id:
            return JSONResponse({"error": "ARTIFACT_ACCESS_DENIED"}, status_code=403)
        return Response(
            content=b"<html><body>Sandboxed Report</body></html>",
            media_type="text/html",
            headers={"Content-Disposition": 'attachment; filename="report.html"'},
        )

    @app.get("/v1/browser/sessions")
    async def list_browser(request: Request) -> dict[str, Any]:
        _current_user(request)
        return {"items": []}

    @app.get("/v1/step4/capabilities")
    async def step4_caps(request: Request) -> dict[str, Any]:
        _current_user(request)
        return {"schemaVersion": "1.0", "capabilities": []}

    @app.get("/v1/resources")
    async def resources_status(request: Request) -> dict[str, Any]:
        _current_user(request)
        return ResourceGovernor().projection(role="api")

    @app.get("/v1/system/status")
    async def sys_status(request: Request) -> dict[str, Any]:
        _current_user(request)
        return {
            "schemaVersion": "1.0",
            "profile": "development",
            "environmentLabel": "development",
            "isProduction": False,
            "authorizesExecution": False,
            "operatorControlsAvailable": False,
            "schema": {
                "dbReachable": True,
                "appSchemaVersion": migrate.APP_SCHEMA_VERSION,
                "schemaVersion": migrate.APP_SCHEMA_VERSION,
                "minCompatibleWriter": 48,
                "restoreIncarnation": 1,
                "dispatchPaused": False,
                "compatible": True,
                "reason": "OK",
            },
            "resources": ResourceGovernor().projection(role="api"),
            "models": {
                "schemaVersion": "1.0",
                "gatewayConnected": False,
                "profile": "development",
                "mode": "passive",
                "status": "UNWIRED",
                "reason": "MODEL_GATEWAY_UNWIRED",
                "providers": [],
            },
            "features": ops.evaluate_features("development"),
            "step4Capabilities": [],
            "workers": {"eventWorkers": [], "runningCount": 0, "degradedCount": 0, "stoppedCount": 0},
            "recoveryHints": [],
        }

    # Stub endpoints for ConsoleToolDrawer lazy sub-tabs (development, marketplace, installed, etc.)
    @app.get("/v1/development/projects")
    async def dev_projects(request: Request) -> dict[str, Any]:
        _current_user(request)
        return {"items": []}

    @app.get("/v1/marketplace/status")
    async def mkt_status(request: Request) -> dict[str, Any]:
        _current_user(request)
        return {"enabled": True, "reason": "OK", "profile": "development", "productionReady": False}

    @app.get("/v1/marketplace/items")
    async def mkt_items(request: Request) -> dict[str, Any]:
        _current_user(request)
        return {"items": [], "nextCursor": None, "warnings": [], "partial": False}

    @app.get("/v1/marketplace/jobs")
    async def mkt_jobs(request: Request) -> dict[str, Any]:
        _current_user(request)
        return {"items": []}

    @app.get("/", include_in_schema=False)
    async def web_index() -> FileResponse:
        return FileResponse(dist_dir / "index.html")

    @app.get("/assets/{asset_path:path}", include_in_schema=False)
    async def web_assets(asset_path: str) -> FileResponse:
        candidate = (dist_dir / "assets" / asset_path).resolve()
        assets_dir = (dist_dir / "assets").resolve()
        if not candidate.is_relative_to(assets_dir) or not candidate.is_file():
            raise HTTPException(404)
        return FileResponse(candidate)

    return app, state


def test_v8_e2e_core_shell_activity_approval_right_panel_console_and_classic() -> None:
    """V8-T01, V8-T09, V8-T10, V8-T11, V8-T12, V8-T13, V8-T15 in real Chromium against compiled web/dist."""
    playwright_async = pytest.importorskip("playwright.async_api")
    async_playwright = playwright_async.async_playwright
    dist_dir = Path(__file__).resolve().parents[2] / "web" / "dist"
    assert (dist_dir / "index.html").is_file(), "Run `npm --prefix web run build` before Playwright tests"

    app, state = _build_v8_e2e_app(dist_dir)
    ids = state["ids"]
    port, srv, th, sock = _start_uvicorn_thread(app)
    base_url = f"http://127.0.0.1:{port}"

    async def _drive() -> None:
        page_errors: list[str] = []
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(viewport={"width": 1366, "height": 900}, locale="ja-JP")
            page = await context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            try:
                # V8-T01: Auth Gate & Zero Pre-Auth Protected Calls
                await page.goto(f"{base_url}/?ui=v8", wait_until="networkidle")
                await page.get_by_test_id("v8-auth-gate").wait_for(timeout=10000)
                assert state["pre_auth_protected_calls"] == []
                trusted_opacity = await page.get_by_test_id("v8-trusted-bar").evaluate(
                    "el => getComputedStyle(el).opacity"
                )
                assert trusted_opacity == "1"

                # Login Owner A
                await page.get_by_test_id("v8-login-token-input").fill(state["owner_a"]["token"])
                await page.get_by_test_id("v8-login-submit-btn").click()
                await page.get_by_test_id("v8-auth-status-badge").get_by_text("AUTHENTICATED").wait_for(timeout=10000)

                # Real pendingApprovals badge on Activity rail button (5 seeded pending approvals - 1 expired = 4)
                badge_text = await page.get_by_test_id("v8-rail-activity-badge").inner_text()
                assert int(badge_text.strip()) == 4

                # V8-T09: Activity Center (5 filters, Watch vs Run vs Approval, UNKNOWN/stale/timedOut, controls, jump)
                await page.get_by_test_id("v8-rail-activity").click()
                await page.get_by_test_id("activity-center").wait_for(timeout=10000)

                # Watch filter + pause/resume control
                await page.get_by_test_id("activity-filter-watch").click()
                watch_card = page.get_by_test_id(f"activity-item-{ids['watch_id']}")
                await watch_card.wait_for(timeout=10000)
                assert await watch_card.get_attribute("data-activity-kind") == "watch"
                assert "secretpass" not in await watch_card.inner_text()
                assert "tok_leak" not in await watch_card.inner_text()
                await page.get_by_test_id(f"activity-watch-pause-{ids['watch_id']}").click()
                await watch_card.get_by_text("paused").first.wait_for(timeout=10000)
                await page.get_by_test_id(f"activity-watch-resume-{ids['watch_id']}").click()
                await watch_card.get_by_text("active").first.wait_for(timeout=10000)

                # Running filter -> UNKNOWN / WAITING_RECONCILIATION / stale / timedOut must NEVER be styled green
                await page.get_by_test_id("activity-filter-running").click()
                unk_card = page.get_by_test_id(f"activity-item-{ids['unknown_run_id']}")
                await unk_card.wait_for(timeout=10000)
                assert await unk_card.get_attribute("data-activity-kind") == "run"
                assert await unk_card.locator(".v8-ir-badge-success").count() == 0
                await unk_card.get_by_text("WAITING_RECONCILIATION").first.wait_for(timeout=10000)
                await unk_card.get_by_text("STALE").first.wait_for(timeout=10000)
                await unk_card.get_by_text("TIMED_OUT").first.wait_for(timeout=10000)

                # Completed filter -> must NOT include UNKNOWN task
                await page.get_by_test_id("activity-filter-completed").click()
                await page.get_by_test_id(f"activity-item-{ids['done_run_id']}").wait_for(timeout=10000)
                assert await page.get_by_test_id(f"activity-item-{ids['unknown_run_id']}").count() == 0

                # V8-T10: Approval filter & Trusted Approval Dialog
                await page.get_by_test_id("activity-filter-approval").click()

                # 1) Expired approval -> Approve button disabled; backdrop click does NOT dismiss or approve
                await page.get_by_test_id(f"activity-open-approval-{ids['apr_expired_id']}").click()
                dlg = page.get_by_test_id("trusted-approval-dialog")
                await dlg.wait_for(timeout=10000)
                assert await dlg.evaluate("el => getComputedStyle(el).opacity") == "1"
                assert await page.get_by_test_id("trusted-approval-approve-btn").is_disabled()
                await page.get_by_test_id("trusted-approval-backdrop").click(position={"x": 5, "y": 5}, force=True)
                await dlg.wait_for(timeout=3000)
                await page.get_by_test_id("trusted-approval-cancel-btn").click()
                assert await dlg.count() == 0

                # 2) ntlint.scan with actionAvailable=False -> disclosure metadata visible, Approve disabled
                await page.get_by_test_id(f"activity-open-approval-{ids['apr_ntlint_id']}").click()
                await dlg.wait_for(timeout=10000)
                await page.get_by_test_id("trusted-approval-ntlint").wait_for(timeout=10000)
                ntlint_txt = await page.get_by_test_id("trusted-approval-ntlint").inner_text()
                assert "typesafe-systemone" in ntlint_txt
                assert "TrustedApprovalDialog.tsx" in ntlint_txt
                assert await page.get_by_test_id("trusted-approval-approve-btn").is_disabled()
                await page.get_by_test_id("trusted-approval-cancel-btn").click()

                # 3) Server 409 error -> NEVER fakes success, shows STALE_RECORD_VERSION
                await page.get_by_test_id(f"activity-open-approval-{ids['apr_conflict_id']}").click()
                await dlg.wait_for(timeout=10000)
                await page.get_by_test_id("trusted-approval-approve-btn").click()
                await (
                    page.get_by_test_id("trusted-approval-result-banner")
                    .get_by_text("STALE_RECORD_VERSION")
                    .wait_for(timeout=10000)
                )
                await page.get_by_test_id("trusted-approval-cancel-btn").click()

                # 4) Server reconciliationRequired / UNKNOWN -> fetches /v1/tasks/{taskId} and displays WAITING_RECONCILIATION
                await page.get_by_test_id(f"activity-open-approval-{ids['apr_reconcile_id']}").click()
                await dlg.wait_for(timeout=10000)
                await page.get_by_test_id("trusted-approval-approve-btn").click()
                await (
                    page.get_by_test_id("trusted-approval-result-banner")
                    .get_by_text("WAITING_RECONCILIATION")
                    .wait_for(timeout=10000)
                )
                await page.get_by_test_id("trusted-approval-cancel-btn").click()

                # 5) Valid approval -> APPROVED confirmed by server
                await page.get_by_test_id(f"activity-open-approval-{ids['apr_valid_id']}").click()
                await dlg.wait_for(timeout=10000)
                await page.get_by_test_id("trusted-approval-approve-btn").click()
                await (
                    page.get_by_test_id("trusted-approval-result-banner")
                    .get_by_text("APPROVED")
                    .wait_for(timeout=10000)
                )
                await page.get_by_test_id("trusted-approval-cancel-btn").click()
                assert (ids["apr_valid_id"], "APPROVED") in state["approval_decisions"]

                # V8-T09 + V8-T11: Deep-link "元へ移動" jumps to Ops Space + opens Runs tab with SSE 410 recovery
                await page.get_by_test_id("activity-filter-all").click()
                await page.get_by_test_id(f"activity-jump-{ids['sse_run_id']}").click()
                await page.get_by_test_id("workspace-right-panel").wait_for(timeout=10000)
                await page.get_by_test_id("right-panel-runs").wait_for(timeout=10000)
                await page.get_by_test_id("runs-task-state").get_by_text("SUCCEEDED").wait_for(timeout=15000)
                sse_log = await page.get_by_test_id("runs-sse-log").inner_text()
                assert "SECRET_THOUGHT_MUST_NOT_LEAK" not in sse_log
                await page.get_by_test_id("runs-sse-truncated").wait_for(timeout=10000)
                await page.get_by_test_id("runs-browser-disabled-reason").wait_for(timeout=10000)

                # V8-T11: Threads tab (create + reply)
                await page.get_by_test_id("right-panel-tab-threads").click()
                await page.get_by_test_id("thread-create-input").fill("Release Check Thread")
                await page.get_by_test_id("thread-create-btn").click()
                await page.get_by_test_id("thread-detail-box").wait_for(timeout=10000)
                await page.get_by_test_id("thread-reply-input").fill("Thread reply message")
                await page.get_by_test_id("thread-reply-send-btn").click()
                await (
                    page.get_by_test_id("thread-detail-box").get_by_text("Thread reply message").wait_for(timeout=10000)
                )

                # V8-T11: Notes tab (create + shareScope + delete)
                await page.get_by_test_id("right-panel-tab-notes").click()
                await page.get_by_test_id("note-title-input").fill("Ops Note")
                await page.get_by_test_id("note-body-input").fill("Keep audit trail clean")
                await page.get_by_test_id("note-share-scope-select").select_option("space")
                await page.get_by_test_id("note-create-btn").click()
                await page.get_by_test_id("right-panel-notes").get_by_text("Ops Note").wait_for(timeout=10000)
                await (
                    page.locator("[data-testid^='note-scope-']")
                    .get_by_text("space", exact=True)
                    .wait_for(timeout=10000)
                )
                await page.locator("[data-testid^='note-delete-']").first.click()
                await page.get_by_test_id("notes-empty").wait_for(timeout=10000)

                # V8-T11: Artifacts tab (html_sandbox iframe, 403 denied, unsupported)
                await page.get_by_test_id("right-panel-tab-artifacts").click()
                await page.get_by_test_id(f"artifact-preview-btn-{ids['art_html_id']}").click()
                iframe = page.get_by_test_id("artifact-preview-iframe")
                await iframe.wait_for(timeout=10000)
                assert await iframe.get_attribute("sandbox") == ""
                assert await page.evaluate("() => window.__html_xss_hit") is None

                await page.get_by_test_id(f"artifact-preview-btn-{ids['art_denied_id']}").click()
                await page.get_by_test_id("artifact-preview-denied").wait_for(timeout=10000)

                await page.get_by_test_id(f"artifact-preview-btn-{ids['art_unsup_id']}").click()
                await page.get_by_test_id("artifact-preview-unsupported").wait_for(timeout=10000)

                # V8-T11: Location switch immediately clears stale right-panel data
                await page.get_by_test_id("v8-rail-create").click()
                await page.get_by_test_id("v8-create-space-name").fill("Clean Scope Space")
                await page.get_by_test_id("v8-create-space-submit").click()
                await page.get_by_test_id("v8-header-title").get_by_text("Clean Scope Space").wait_for(timeout=10000)
                await page.get_by_test_id("artifacts-empty").wait_for(timeout=10000)

                # V8-T15: ConsoleToolDrawer (shares auth/CSRF, hosts development/marketplace/settings)
                await page.get_by_test_id("v8-trusted-console-btn").click()
                drawer = page.get_by_test_id("console-tool-drawer")
                await drawer.wait_for(timeout=10000)
                await page.get_by_test_id("console-drawer-tab-development").click()
                await drawer.get_by_text("AUTHENTICATED").first.wait_for(timeout=10000)
                await page.get_by_test_id("console-drawer-tab-marketplace").click()
                await page.get_by_test_id("console-drawer-tab-settings").click()
                await page.get_by_test_id("settings-view").wait_for(timeout=10000)
                await page.get_by_test_id("console-drawer-close").click()
                assert await drawer.count() == 0

                # V8-T12: Reload restores session & deep link, Logout purges all state & URL
                await page.reload(wait_until="networkidle")
                await page.get_by_test_id("v8-auth-status-badge").get_by_text("AUTHENTICATED").wait_for(timeout=10000)
                await page.get_by_test_id("v8-trusted-logout-btn").click()
                await page.get_by_test_id("v8-auth-gate").wait_for(timeout=10000)
                assert "space=" not in page.url
                assert "channel=" not in page.url
                assert "task=" not in page.url

                # Login as Owner B -> verify zero cross-owner Spaces/Activity leak from Owner A
                await page.get_by_test_id("v8-login-token-input").fill(state["owner_b"]["token"])
                await page.get_by_test_id("v8-login-submit-btn").click()
                await page.get_by_test_id("v8-auth-status-badge").get_by_text("AUTHENTICATED").wait_for(timeout=10000)
                assert await page.get_by_test_id(f"v8-rail-space-{ids['space_id']}").count() == 0
                assert await page.get_by_test_id("v8-rail-activity-badge").count() == 0
                await page.get_by_test_id("v8-trusted-logout-btn").click()
                await page.get_by_test_id("v8-auth-gate").wait_for(timeout=10000)

                # V8-T13: Safe-Start (?safe_mode=1) + Ctrl+Alt+Shift+R + Mobile 390px / 360px zero overflow
                await page.goto(f"{base_url}/?ui=v8&safe_mode=1", wait_until="networkidle")
                root = page.get_by_test_id("v8-shell-root")
                assert await root.get_attribute("data-safe-mode") == "true"
                await page.get_by_test_id("v8-safestart-banner").wait_for(timeout=10000)
                await page.keyboard.press("Control+Alt+Shift+r")
                assert await root.get_attribute("data-safe-mode") == "false"
                assert await root.get_attribute("data-theme-id") == "builtin.dark"

                for vw, vh in ((390, 844), (360, 800)):
                    await page.set_viewport_size({"width": vw, "height": vh})
                    fits = await page.evaluate(
                        "() => document.documentElement.scrollWidth <= document.documentElement.clientWidth"
                    )
                    assert fits, f"Horizontal overflow at {vw}x{vh}"
                await page.get_by_test_id("v8-mobile-nav-toggle").click()
                await page.get_by_test_id("v8-close-nav").wait_for(timeout=10000)
                await page.get_by_test_id("v8-close-nav").click()

                # V8-T15: Classic Console fallback
                await page.set_viewport_size({"width": 1366, "height": 900})
                await page.get_by_test_id("v8-classic-link").click()
                await page.get_by_test_id("nav-console").wait_for(timeout=10000)
                assert page_errors == []
            finally:
                await context.close()
                await browser.close()

    try:
        _run(_drive())
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        sock.close()


def test_v8_e2e_ui2b_integrated_flows() -> None:
    """Full V8-T02..V8-T08 & V8-T14 E2E exercising HomeFlyout, ChannelSidebar, MessageFeed,
    ComposerBox (per-target drafts, models, multimodal chunk upload + 503 disabled), and SettingsModal.
    Run after UI2-B + UI2-C merge."""
    playwright_async = pytest.importorskip("playwright.async_api")
    async_playwright = playwright_async.async_playwright
    dist_dir = Path(__file__).resolve().parents[2] / "web" / "dist"
    assert (dist_dir / "index.html").is_file(), "Run `npm --prefix web run build` before Playwright tests"

    app, state = _build_v8_e2e_app(dist_dir)
    ids = state["ids"]
    port, srv, th, sock = _start_uvicorn_thread(app)
    base_url = f"http://127.0.0.1:{port}"

    async def _drive() -> None:
        page_errors: list[str] = []
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(viewport={"width": 1440, "height": 900}, locale="ja-JP")
            page = await context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            try:
                await page.goto(f"{base_url}/?ui=v8", wait_until="networkidle")
                await page.get_by_test_id("v8-login-token-input").fill(state["owner_a"]["token"])
                await page.get_by_test_id("v8-login-submit-btn").click()
                await page.get_by_test_id("v8-auth-status-badge").get_by_text("AUTHENTICATED").wait_for(timeout=10000)

                # V8-T02: Home 200ms hover flyout + zero main layout shift
                home_btn = page.get_by_test_id("v8-rail-home")
                main_box_before = await page.get_by_test_id("v8-main").bounding_box()
                await home_btn.hover()
                await page.wait_for_timeout(320)
                flyout = page.get_by_test_id("v8-home-flyout")
                assert "open" in (await flyout.get_attribute("class") or "")
                main_box_after = await page.get_by_test_id("v8-main").bounding_box()
                assert main_box_before and main_box_after
                assert abs(main_box_before["width"] - main_box_after["width"]) < 1.0

                # V8-T03 & V8-T04: ComposerBox submit auto-creates Home chat & preserves per-target draft
                composer_input = page.get_by_test_id("v8-composer-input")
                await composer_input.fill("First personal chat task")
                await page.get_by_test_id("v8-composer-send").click()
                await page.get_by_test_id("v8-feed").get_by_text("First personal chat task").wait_for(timeout=10000)

                # V8-T03: HomeFlyout search, pin, rename, archive, delete confirm
                await home_btn.click()
                await page.get_by_test_id("v8-flyout-search").fill("First personal")
                first_chat_id = next(
                    str(c["id"])
                    for c in state["store"].spaces.values()
                    if c["kind"] == "personal" and str(c["name"]).startswith("First personal")
                )
                await page.get_by_test_id(f"v8-flyout-chat-menu-btn-{first_chat_id}").click()
                await page.get_by_test_id(f"v8-chat-pin-{first_chat_id}").click()
                await page.get_by_test_id(f"v8-flyout-pin-{first_chat_id}").wait_for(timeout=5000)

                await page.get_by_test_id(f"v8-flyout-chat-menu-btn-{first_chat_id}").click()
                await page.get_by_test_id(f"v8-chat-rename-{first_chat_id}").click()
                await page.get_by_test_id(f"v8-chat-rename-input-{first_chat_id}").fill("Renamed Personal Chat")
                await page.get_by_test_id(f"v8-chat-rename-save-{first_chat_id}").click()
                await page.get_by_test_id(f"v8-chat-rename-input-{first_chat_id}").wait_for(
                    state="detached", timeout=5000
                )
                await page.get_by_test_id("v8-flyout-search").fill("")
                await (
                    page.get_by_test_id(f"v8-flyout-chat-{first_chat_id}")
                    .get_by_text("Renamed Personal Chat")
                    .wait_for(timeout=5000)
                )

                # Create a disposable chat to test archive & delete confirmation
                await page.get_by_test_id("v8-new-chat").click()
                await composer_input.fill("Temp Chat To Delete")
                await page.get_by_test_id("v8-composer-send").click()
                await page.get_by_test_id("v8-feed").get_by_text("Temp Chat To Delete").wait_for(timeout=10000)
                temp_chat_id = next(
                    str(c["id"])
                    for c in state["store"].spaces.values()
                    if c["kind"] == "personal" and str(c["name"]).startswith("Temp Chat")
                )
                await home_btn.click()
                await page.get_by_test_id(f"v8-flyout-chat-menu-btn-{temp_chat_id}").click()
                await page.get_by_test_id(f"v8-chat-archive-{temp_chat_id}").click()
                await page.get_by_test_id("v8-flyout-archived-toggle").click()
                await page.get_by_test_id(f"v8-flyout-arch-{temp_chat_id}").wait_for(timeout=5000)
                await page.get_by_test_id(f"v8-flyout-chat-menu-btn-{temp_chat_id}").click()
                await page.get_by_test_id(f"v8-chat-delete-{temp_chat_id}").click()
                await page.get_by_test_id("v8-delete-chat-dialog").wait_for(timeout=5000)
                await page.get_by_test_id("v8-delete-chat-confirm").click()
                await page.get_by_test_id(f"v8-flyout-item-{temp_chat_id}").wait_for(state="detached", timeout=5000)
                assert await page.get_by_test_id(f"v8-flyout-item-{temp_chat_id}").count() == 0

                # Switch back to Renamed Personal Chat & verify strict per-target draft preservation (V8-T04 / V8-T08)
                await page.get_by_test_id(f"v8-flyout-chat-{first_chat_id}").click()
                await page.get_by_test_id("v8-feed").get_by_text("First personal chat task").wait_for(timeout=5000)
                await composer_input.fill("Unsent Home Draft")
                await page.get_by_test_id(f"v8-rail-space-{ids['space_id']}").click()
                await page.get_by_test_id("v8-channels").wait_for(timeout=10000)
                assert await composer_input.input_value() == ""
                await composer_input.fill("Unsent Space Draft")
                # Return to the exact personal chat and assert strict draft restore
                await page.get_by_test_id("v8-rail-home").click()
                await page.get_by_test_id("v8-rail-home").click()
                await page.get_by_test_id(f"v8-flyout-chat-{first_chat_id}").click()
                assert await composer_input.input_value() == "Unsent Home Draft"
                # Switch back to Space and assert Space draft is strictly preserved too
                await page.get_by_test_id(f"v8-rail-space-{ids['space_id']}").click()
                await page.get_by_test_id("v8-channels").wait_for(timeout=10000)
                assert await composer_input.input_value() == "Unsent Space Draft"
                await composer_input.fill("")

                # V8-T05 & V8-T06: Space channels, MessageFeed branch thread + Space proposal accept
                await page.get_by_test_id("v8-create-channel-toggle").click()
                await page.get_by_test_id("v8-create-channel-input").fill("雪・道路状況")
                await page.get_by_test_id("v8-create-channel-submit").click()
                await page.get_by_test_id("v8-channels").get_by_text("雪・道路状況").wait_for(timeout=5000)

                # Switch to personal chat message, propose Space, and accept proposal -> creates new Space without copying Runs
                await page.get_by_test_id("v8-rail-home").click()
                await page.get_by_test_id("v8-rail-home").click()
                await page.get_by_test_id(f"v8-flyout-chat-{first_chat_id}").click()
                first_msg_id = next(
                    str(m["id"])
                    for m in state["store"].messages.values()
                    if "First personal chat task" in str(m["content"])
                )
                await page.get_by_test_id(f"v8-msg-branch-thread-{first_msg_id}").click()
                await page.get_by_test_id("workspace-right-panel").wait_for(timeout=5000)
                await page.get_by_test_id("right-panel-close-btn").click()
                await page.get_by_test_id(f"v8-msg-propose-space-{first_msg_id}").click()
                await page.get_by_test_id("v8-proposals").wait_for(timeout=5000)
                prop_id = next(iter(state["store"].proposals.keys()))
                await page.get_by_test_id(f"v8-proposal-accept-{prop_id}").click()
                await page.get_by_test_id("v8-channels").wait_for(timeout=10000)
                assert state["store"].proposals[prop_id]["status"] == "accepted"

                await page.get_by_test_id(f"v8-rail-space-{ids['space_id']}").click()
                await page.get_by_test_id("v8-channels").wait_for(timeout=10000)

                # V8-T07: Japanese IME composition Enter guard + Multimodal chunk upload
                cdp = await context.new_cdp_session(page)
                await composer_input.focus()
                await cdp.send("Input.imeSetComposition", {"text": "にほんご", "selectionStart": 4, "selectionEnd": 4})
                await page.wait_for_timeout(30)
                await cdp.send(
                    "Input.dispatchKeyEvent",
                    {"type": "rawKeyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13},
                )
                await cdp.send(
                    "Input.dispatchKeyEvent",
                    {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13},
                )
                await page.wait_for_timeout(120)
                assert await page.get_by_test_id("v8-feed").get_by_text("にほんご").count() == 0
                await cdp.send("Input.insertText", {"text": "日本語テスト"})
                await page.wait_for_timeout(50)
                await page.keyboard.press("Enter")
                await page.get_by_test_id("v8-feed").get_by_text("日本語テスト").wait_for(timeout=10000)

                file_input = page.get_by_test_id("v8-file-input")
                await file_input.set_input_files(
                    {"name": "spec.txt", "mimeType": "text/plain", "buffer": b"Spaces V8 attachment bytes"}
                )
                await page.get_by_test_id("v8-attachments-list").get_by_text("spec.txt").wait_for(timeout=10000)

                # V8-T08 & V8-T13 & V8-T15: SettingsModal (theme switch + console tool entrypoint)
                await page.get_by_test_id("v8-rail-settings").click()
                settings_modal = page.get_by_test_id("v8-settings-modal")
                await settings_modal.wait_for(timeout=10000)
                await page.get_by_test_id("v8-settings-theme-builtin.light").click()
                assert await page.get_by_test_id("v8-shell-root").get_attribute("data-theme-base") == "light"
                await page.get_by_test_id("v8-settings-close").click()

                # V8-T07 Mobile: 390x844 drawer + zero horizontal overflow
                mctx = await browser.new_context(viewport={"width": 390, "height": 844}, locale="ja-JP")
                mpage = await mctx.new_page()
                try:
                    await mpage.goto(f"{base_url}/?ui=v8", wait_until="networkidle")
                    await mpage.get_by_test_id("v8-login-token-input").fill(state["owner_a"]["token"])
                    await mpage.get_by_test_id("v8-login-submit-btn").click()
                    await (
                        mpage.get_by_test_id("v8-auth-status-badge")
                        .get_by_text("AUTHENTICATED")
                        .wait_for(timeout=10000)
                    )
                    overflow = await mpage.evaluate(
                        "document.documentElement.scrollWidth > document.documentElement.clientWidth"
                    )
                    assert overflow is False
                    await mpage.get_by_test_id("v8-mobile-nav-toggle").click()
                    await mpage.get_by_test_id("v8-channels-home-mobile").wait_for(timeout=5000)
                    assert (
                        await mpage.evaluate(
                            "document.documentElement.scrollWidth > document.documentElement.clientWidth"
                        )
                    ) is False
                    await mpage.get_by_test_id("v8-close-nav").click()
                    await mpage.get_by_test_id("v8-mobile-nav-toggle").click()
                    await mpage.get_by_test_id(f"v8-rail-space-{ids['space_id']}").click()
                    await mpage.get_by_test_id("v8-channels").wait_for(state="attached", timeout=5000)
                    await mpage.get_by_test_id("v8-mobile-nav-toggle").click()
                    await mpage.get_by_test_id("v8-channels").wait_for(timeout=5000)
                    assert (
                        await mpage.evaluate(
                            "document.documentElement.scrollWidth > document.documentElement.clientWidth"
                        )
                    ) is False
                    await mpage.get_by_test_id("v8-close-drawer").click()
                    await mpage.get_by_test_id("v8-toggle-right-panel").click()
                    await mpage.get_by_test_id("workspace-right-panel").wait_for(timeout=5000)
                    assert (
                        await mpage.evaluate(
                            "document.documentElement.scrollWidth > document.documentElement.clientWidth"
                        )
                    ) is False
                finally:
                    await mctx.close()

                assert page_errors == []
            finally:
                await context.close()
                await browser.close()

    try:
        _run(_drive())
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        sock.close()


def test_v8_chat_streaming_and_reload_recovery_e2e() -> None:
    """Non-PG Chromium test for real-time SSE streaming, message.final replacement, reload recovery, and thread dispatch."""
    playwright_async = pytest.importorskip("playwright.async_api")
    async_playwright = playwright_async.async_playwright
    dist_dir = Path(__file__).resolve().parents[2] / "web" / "dist"
    assert (dist_dir / "index.html").is_file(), "Run `npm --prefix web run build` before Playwright tests"

    app, state = _build_v8_e2e_app(dist_dir)
    store: InMemoryUiSpacesStore = state["store"]
    port, srv, th, sock = _start_uvicorn_thread(app)
    base_url = f"http://127.0.0.1:{port}"

    async def _drive() -> None:
        page_errors: list[str] = []
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(viewport={"width": 1280, "height": 860}, locale="ja-JP")
            page = await context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            try:
                await page.goto(f"{base_url}/?ui=v8", wait_until="networkidle")
                await page.get_by_test_id("v8-login-token-input").fill(state["owner_a"]["token"])
                await page.get_by_test_id("v8-login-submit-btn").click()
                await page.get_by_test_id("v8-auth-status-badge").get_by_text("AUTHENTICATED").wait_for(timeout=10000)

                # 1. Send message -> stream delta -> final replacement without duplicates
                await page.get_by_test_id("v8-composer-input").fill("Stream test turn 1")
                async with page.expect_response(
                    lambda r: "/v1/ui/channels/" in r.url and r.url.endswith("/messages") and r.request.method == "POST"
                ) as resp_info:
                    await page.get_by_test_id("v8-composer-send").click()
                resp_json = await (await resp_info.value).json()
                run1_id = resp_json["message"]["runId"]
                assert run1_id

                feed = page.get_by_test_id("v8-feed")
                await feed.get_by_text("Stream test turn 1").wait_for(timeout=10000)
                await page.wait_for_function("() => window.location.search.includes('chat=')")

                store.stream_chunks[run1_id] = [
                    {"seq": 0, "text_delta": "Streaming chunk 1 "},
                    {"seq": 1, "text_delta": "and chunk 2"},
                ]
                await feed.get_by_text("Streaming chunk 1 and chunk 2").wait_for(timeout=10000)

                # Mark task SUCCEEDED -> message.final replaces streaming bubble cleanly
                t1_rec = next(t for t in store.tasks if t.get("active_run_id") == run1_id)
                t1_rec["status_code"] = "SUCCEEDED"
                t1_rec["run_state"] = "SUCCEEDED"
                t1_rec["result_text"] = "Final authoritative reply 1"
                await feed.get_by_text("Final authoritative reply 1").wait_for(timeout=10000)
                assert await feed.get_by_text("Final authoritative reply 1").count() == 1

                # 2. Send Turn 2 -> complete while page reloads -> UI recovers persisted reply
                await page.get_by_test_id("v8-composer-input").fill("Reload recovery turn 2")
                async with page.expect_response(
                    lambda r: "/v1/ui/channels/" in r.url and r.url.endswith("/messages") and r.request.method == "POST"
                ) as resp2_info:
                    await page.get_by_test_id("v8-composer-send").click()
                run2_id = (await (await resp2_info.value).json())["message"]["runId"]
                t2_rec = next(t for t in store.tasks if t.get("active_run_id") == run2_id)
                t2_rec["status_code"] = "SUCCEEDED"
                t2_rec["run_state"] = "SUCCEEDED"
                t2_rec["result_text"] = "Recovered reply after reload 2"

                await page.reload(wait_until="networkidle")
                await feed.get_by_text("Recovered reply after reload 2").wait_for(timeout=10000)

                # 3. Thread dispatch & streaming in Right Panel
                if not await page.get_by_test_id("right-panel-tab-threads").is_visible():
                    await page.get_by_test_id("v8-toggle-right-panel").click()
                await page.get_by_test_id("right-panel-tab-threads").click()
                await page.get_by_test_id("thread-create-input").fill("Live Thread")
                await page.get_by_test_id("thread-create-btn").click()
                await page.get_by_test_id("thread-detail-box").wait_for(timeout=10000)

                await page.get_by_test_id("thread-reply-input").fill("Thread live question")
                async with page.expect_response(
                    lambda r: "/v1/ui/threads/" in r.url and r.url.endswith("/messages") and r.request.method == "POST"
                ) as th_resp_info:
                    await page.get_by_test_id("thread-reply-send-btn").click()
                th_run_id = (await (await th_resp_info.value).json())["message"]["runId"]
                th_rec = next(t for t in store.tasks if t.get("active_run_id") == th_run_id)
                th_rec["status_code"] = "SUCCEEDED"
                th_rec["run_state"] = "SUCCEEDED"
                th_rec["result_text"] = "Thread streamed answer"

                await (
                    page.get_by_test_id("thread-detail-box")
                    .get_by_text("Thread streamed answer")
                    .wait_for(timeout=10000)
                )

                # 4. Mid-stream reload dedup (provisionalContent + chunkIds -> NO duplicate concatenation!)
                await page.get_by_test_id("v8-composer-input").fill("Reload dedup turn 3")
                async with page.expect_response(
                    lambda r: "/v1/ui/channels/" in r.url and r.url.endswith("/messages") and r.request.method == "POST"
                ) as resp3_info:
                    await page.get_by_test_id("v8-composer-send").click()
                run3_id = (await (await resp3_info.value).json())["message"]["runId"]
                t3_rec = next(t for t in store.tasks if t.get("active_run_id") == run3_id)
                store.stream_chunks[run3_id] = [{"seq": 0, "text_delta": "ReloadDedupPart1 "}]
                await feed.get_by_text("ReloadDedupPart1 ").wait_for(timeout=10000)

                await page.evaluate(
                    "() => { const u = new URL(window.location.href); u.searchParams.delete('task'); window.history.replaceState(null, '', u.toString()); }"
                )
                await page.reload(wait_until="domcontentloaded")
                await feed.get_by_text("ReloadDedupPart1 ").wait_for(timeout=10000)
                # Append a second chunk after reload while stream reconnects; Part1 MUST NOT duplicate!
                store.stream_chunks[run3_id].append({"seq": 1, "text_delta": "Part2"})
                await feed.get_by_text("ReloadDedupPart1 Part2").wait_for(timeout=10000)
                assert await feed.get_by_text("ReloadDedupPart1 Part2").count() == 1
                assert await feed.get_by_text("ReloadDedupPart1 ReloadDedupPart1").count() == 0
                t3_rec["status_code"] = "SUCCEEDED"
                t3_rec["run_state"] = "SUCCEEDED"
                t3_rec["result_text"] = "ReloadDedupFinal3"
                await feed.get_by_text("ReloadDedupFinal3").wait_for(timeout=10000)

                # 5. Thread switch isolation: active stream on Thread A aborted on switch to Thread B
                if not await page.get_by_test_id("right-panel-tab-threads").is_visible():
                    await page.get_by_test_id("v8-toggle-right-panel").click()
                await page.get_by_test_id("right-panel-tab-threads").click()
                await page.get_by_test_id("thread-create-input").fill("Thread A Busy")
                await page.get_by_test_id("thread-create-btn").click()
                await page.get_by_test_id("thread-detail-box").wait_for(timeout=10000)

                await page.get_by_test_id("thread-reply-input").fill("Busy thread question")
                async with page.expect_response(
                    lambda r: "/v1/ui/threads/" in r.url and r.url.endswith("/messages") and r.request.method == "POST"
                ) as tha_resp_info:
                    await page.get_by_test_id("thread-reply-send-btn").click()
                tha_run_id = (await (await tha_resp_info.value).json())["message"]["runId"]
                store.stream_chunks[tha_run_id] = [{"seq": 0, "text_delta": "ThreadA-LiveChunk "}]
                await page.get_by_test_id("thread-detail-box").get_by_text("ThreadA-LiveChunk ").wait_for(timeout=10000)

                # Create and switch to Thread B while Thread A is still streaming
                await page.get_by_test_id("thread-create-input").fill("Thread B Clean")
                await page.get_by_test_id("thread-create-btn").click()
                await page.get_by_test_id("thread-detail-box").wait_for(timeout=10000)

                # Emit additional slow chunks & complete Thread A -> MUST NOT contaminate Thread B
                store.stream_chunks[tha_run_id].append({"seq": 1, "text_delta": "ThreadA-LateDelta"})
                tha_rec = next(t for t in store.tasks if t.get("active_run_id") == tha_run_id)
                tha_rec["status_code"] = "SUCCEEDED"
                tha_rec["run_state"] = "SUCCEEDED"
                tha_rec["result_text"] = "ThreadA-FinalShouldNotLeakIntoB"
                await page.wait_for_timeout(600)

                thread_box = page.get_by_test_id("thread-detail-box")
                assert await thread_box.get_by_text("ThreadA-LiveChunk").count() == 0
                assert await thread_box.get_by_text("ThreadA-LateDelta").count() == 0
                assert await thread_box.get_by_text("ThreadA-FinalShouldNotLeakIntoB").count() == 0
                assert await thread_box.get_by_text("Busy thread question").count() == 0

                assert page_errors == [], f"Unexpected browser pageerrors: {page_errors}"
            finally:
                await context.close()
                await browser.close()

    try:
        _run(_drive())
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        sock.close()


def test_v8_history_cursor_pagination_and_bench_gate_e2e() -> None:
    """Chromium E2E for P1-03 real cursor pagination, scroll anchor, streaming coexistence & P2-1 bench gate."""
    playwright_async = pytest.importorskip("playwright.async_api")
    async_playwright = playwright_async.async_playwright
    dist_dir = Path(__file__).resolve().parents[2] / "web" / "dist"
    assert (dist_dir / "index.html").is_file(), "Run `npm --prefix web run build` before Playwright tests"

    app, state = _build_v8_e2e_app(dist_dir)
    store: InMemoryUiSpacesStore = state["store"]
    owner_a = state["owner_a"]
    scope_a = Scope(owner_a["tenant_id"], owner_a["user_id"], owner_a["workspace_id"])
    chat_obj = store.create_chat(
        scope_a, title="History 135 Chat", icon=None, accent=None, description="", pinned=False
    )
    ch_id = chat_obj["defaultChannelId"]
    space_id = chat_obj["id"]

    # Seed 135 real server messages with strictly ordered timestamps
    base_dt = dt.datetime(2026, 12, 1, 9, 0, 0, tzinfo=dt.UTC)
    for idx in range(1, 136):
        ts = base_dt + dt.timedelta(seconds=idx * 10)
        mid = uuid7()
        store.messages[mid] = {
            "id": mid,
            "space_id": space_id,
            "channel_id": ch_id,
            "thread_id": None,
            "tenant_id": owner_a["tenant_id"],
            "owner_user_id": owner_a["user_id"],
            "workspace_id": owner_a["workspace_id"],
            "role": "user" if idx % 2 == 1 else "assistant",
            "content": f"HIST_MSG_{idx:03d}: Real cursor pagination item {idx}",
            "task_id": None,
            "run_id": None,
            "artifact_ids_json": [],
            "ui_surface_json": None,
            "proposal_id": None,
            "idempotency_key": None,
            "reply_to_message_id": None,
            "delivery_status": "final",
            "created_at": ts,
            "updated_at": ts,
        }

    port, srv, th, sock = _start_uvicorn_thread(app)
    base_url = f"http://127.0.0.1:{port}"

    async def _drive() -> None:
        page_errors: list[str] = []
        before_requests: list[str] = []
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(viewport={"width": 1280, "height": 860}, locale="ja-JP")
            page = await context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "request",
                lambda req: (
                    before_requests.append(req.url)
                    if f"/v1/ui/channels/{ch_id}/messages" in req.url and "before=" in req.url
                    else None
                ),
            )
            try:
                # 1. P2-1 Gate: normal /?ui=v8 MUST NOT expose window.__v8FeedBench
                await page.goto(f"{base_url}/?ui=v8", wait_until="networkidle")
                assert await page.evaluate("() => typeof window.__v8FeedBench") == "undefined"

                await page.get_by_test_id("v8-login-token-input").fill(owner_a["token"])
                await page.get_by_test_id("v8-login-submit-btn").click()
                await page.get_by_test_id("v8-auth-status-badge").get_by_text("AUTHENTICATED").wait_for(timeout=10000)

                assert await page.evaluate("() => typeof window.__v8FeedBench") == "undefined"

                # Open the 135-message chat via Home flyout
                await page.get_by_test_id("v8-rail-home").click()
                await page.get_by_test_id(f"v8-flyout-chat-{space_id}").click()

                feed = page.get_by_test_id("v8-feed")
                # Initial load renders latest page (HIST_MSG_086..HIST_MSG_135) at bottom, NOT HIST_MSG_001
                await feed.get_by_text("HIST_MSG_135:").wait_for(timeout=10000)
                await page.get_by_test_id("v8-load-older-messages").wait_for(timeout=10000)
                initial_count = await page.locator('[data-testid="v8-messages"]').get_attribute("data-total-count")
                assert initial_count == "50"
                assert await feed.get_by_text("HIST_MSG_001:").count() == 0

                # Verify initial scroll is near bottom
                scroll_info_0 = await page.evaluate(
                    """() => {
                      const f = document.querySelector('[data-testid="v8-feed"]');
                      return { top: f.scrollTop, height: f.scrollHeight, client: f.clientHeight };
                    }"""
                )
                assert scroll_info_0["top"] > 0
                assert (scroll_info_0["height"] - scroll_info_0["top"] - scroll_info_0["client"]) <= 80

                # 2. Scroll to top (< 120px) to trigger real API ?before=... pagination (page 2 -> 100 messages)
                async with page.expect_response(
                    lambda r: f"/v1/ui/channels/{ch_id}/messages" in r.url and "before=" in r.url
                ):
                    await page.evaluate("() => { document.querySelector('[data-testid=\"v8-feed\"]').scrollTop = 0; }")

                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"v8-messages\"]')?.getAttribute('data-total-count') === '100'",
                    timeout=10000,
                )
                assert len(before_requests) >= 1

                # Anchor preserved cleanly: scrollTop MUST NOT snap to 0 or jump to bottom!
                scroll_info_1 = await page.evaluate(
                    """() => {
                      const f = document.querySelector('[data-testid="v8-feed"]');
                      return { top: f.scrollTop, height: f.scrollHeight, client: f.clientHeight };
                    }"""
                )
                assert scroll_info_1["top"] > 200, f"Scroll snapped near top after prepend: {scroll_info_1}"
                assert (scroll_info_1["height"] - scroll_info_1["top"] - scroll_info_1["client"]) > 200, (
                    f"Scroll jumped to bottom after prepend: {scroll_info_1}"
                )

                # 3. Load final older page (page 3 -> all 135 messages) via scroll-up
                async with page.expect_response(
                    lambda r: f"/v1/ui/channels/{ch_id}/messages" in r.url and "before=" in r.url
                ):
                    await page.evaluate("() => { document.querySelector('[data-testid=\"v8-feed\"]').scrollTop = 0; }")

                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"v8-messages\"]')?.getAttribute('data-total-count') === '135'",
                    timeout=10000,
                )
                # hasMoreOlder is now False -> load-older button hidden
                assert await page.get_by_test_id("v8-load-older-messages").count() == 0

                # Scroll to very top to verify HIST_MSG_001 is reachable
                await page.evaluate("() => { document.querySelector('[data-testid=\"v8-feed\"]').scrollTop = 0; }")
                await feed.get_by_text("HIST_MSG_001:").wait_for(timeout=10000)

                # 4. Send & stream a new message while all 135 older messages are loaded -> older pages MUST stay intact!
                await page.get_by_test_id("v8-composer-input").fill("Tail turn after history load")
                async with page.expect_response(
                    lambda r: f"/v1/ui/channels/{ch_id}/messages" in r.url and r.request.method == "POST"
                ) as post_info:
                    await page.get_by_test_id("v8-composer-send").click()
                tail_run_id = (await (await post_info.value).json())["message"]["runId"]
                tail_task = next(t for t in store.tasks if t.get("active_run_id") == tail_run_id)
                tail_task["status_code"] = "SUCCEEDED"
                tail_task["run_state"] = "SUCCEEDED"
                tail_task["result_text"] = "Tail streamed reply preserved history"

                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"v8-messages\"]')?.getAttribute('data-total-count') === '137'",
                    timeout=10000,
                )
                await page.get_by_test_id("v8-jump-latest").click()
                await feed.get_by_text("Tail streamed reply preserved history").wait_for(timeout=10000)

                # 5. P2-1 Gate enabled via ?v8Bench=1 + virtualization threshold crossing (30 -> 55)
                await page.goto(f"{base_url}/?ui=v8&v8Bench=1", wait_until="networkidle")
                await page.wait_for_function("() => Boolean(window.__v8FeedBench)", timeout=10000)
                threshold_res = await page.evaluate(
                    """() => new Promise((resolve) => {
                      window.__v8FeedBench.loadSyntheticMessages(30, { scrollTo: 'top' });
                      requestAnimationFrame(() => requestAnimationFrame(() => {
                        const feedEl = document.querySelector('[data-testid="v8-feed"]');
                        feedEl.scrollTop = 120;
                        requestAnimationFrame(() => requestAnimationFrame(() => {
                          const feedRect = feedEl.getBoundingClientRect();
                          const msgs = Array.from(document.querySelectorAll('.v8-msg'));
                          const anchor = msgs.find(el => el.getBoundingClientRect().top >= feedRect.top) || msgs[0];
                          const anchorTestId = anchor.getAttribute('data-testid');
                          const topBefore = anchor.getBoundingClientRect().top;
                          window.__v8FeedBench.prependSyntheticMessages(25);
                          requestAnimationFrame(() => requestAnimationFrame(() => {
                            const st = window.__v8FeedBench.getFeedState();
                            const afterEl = document.querySelector(`[data-testid="${anchorTestId}"]`);
                            const topAfter = afterEl ? afterEl.getBoundingClientRect().top : null;
                            resolve({
                              virtualized: st.virtualized,
                              totalCount: st.totalCount,
                              scrollTop: st.scrollTop,
                              topBefore,
                              topAfter,
                              drift: topAfter === null ? null : Math.abs(topAfter - topBefore),
                            });
                          }));
                        }));
                      }));
                    })"""
                )
                assert threshold_res["virtualized"] is True
                assert threshold_res["totalCount"] == 55
                assert threshold_res["scrollTop"] > 200
                assert threshold_res["drift"] is not None and threshold_res["drift"] < 8.0

                assert page_errors == [], f"Unexpected browser pageerrors: {page_errors}"
            finally:
                await context.close()
                await browser.close()

    try:
        _run(_drive())
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        sock.close()
