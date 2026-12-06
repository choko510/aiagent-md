"""Wave 4 AI-04 (Product UI / Chat / Agent UX) acceptance & regression tests (UX-T01..UX-T04)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import secrets
import socket
import threading
import time
from pathlib import Path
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
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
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


def test_ux_t01_t02_t03_t04_real_chromium_against_web_dist() -> None:
    """UX-T01..T04: Real Chromium against compiled web/dist verifying auth boundary,
    idempotent retry, SSE reconnect/410/bounded-DOM, SafeMarkdown XSS defense,
    approval expiry UI, Settings read-only status, deep-link reload, mobile width, and logout cleanup."""
    playwright_async = pytest.importorskip("playwright.async_api")
    async_playwright = playwright_async.async_playwright
    dist_dir = Path(__file__).resolve().parents[2] / "web" / "dist"
    assert (dist_dir / "index.html").is_file(), "Run `npm --prefix web run build` before Playwright tests"

    app = FastAPI()
    valid_token = "aiag_test_token_ux_e2e_123456"
    session_cookie_val = "sess_ux_cookie_secret"
    csrf_val = "csrf_ux_token_value"
    tenant_id = "019a2bc3-4d5e-7abc-8def-123456789001"
    user_id = "019a2bc3-4d5e-7abc-8def-123456789002"
    workspace_id = "019a2bc3-4d5e-7abc-8def-123456789003"

    state: dict[str, Any] = {
        "authenticated": False,
        "pre_auth_protected_calls": [],
        "tasks": {},
        "task_order": [],
        "idem": {},
        "submit_keys_seen": [],
        "sse_calls": 0,
        "sse_last_event_ids": [],
        "simulate_503_once": True,
        "simulate_sse_faults": True,
        "approval_decisions": [],
    }

    # Pre-seed one completed task with XSS payload in result and one task with expired + valid approvals
    xss_task_id = "019a2bc3-4d5e-7abc-8def-123456789100"
    apr_task_id = "019a2bc3-4d5e-7abc-8def-123456789200"
    now_iso = "2026-12-03T08:00:00.000Z"
    past_iso = "2020-01-01T00:00:00.000Z"
    future_iso = "2099-01-01T00:00:00.000Z"

    state["tasks"][xss_task_id] = {
        "schemaVersion": "1.0",
        "id": xss_task_id,
        "state": "PARTIAL",
        "profile": "default",
        "goalRevision": "1",
        "recordVersion": "1",
        "deadlineAt": None,
        "createdAt": now_iso,
        "updatedAt": now_iso,
        "goalText": "XSS safety and evidence test",
        "goalRevisions": [{"revision": "1", "goalText": "XSS safety and evidence test", "createdAt": now_iso}],
        "budget": {"tokenBudget": 200000, "tokensUsed": 120, "maxModelCalls": 64, "modelCalls": 1},
        "run": {
            "id": "019a2bc3-4d5e-7abc-8def-123456789101",
            "state": "PARTIAL",
            "attemptNo": 1,
            "leaseEpoch": "1",
            "headRevision": "2",
            "allowedModels": ["fake-gateway"],
            "result": (
                "# Summary\n"
                "<script>window.__xss_hit = 1;</script>\n"
                '<img src="https://evil.example/pixel.png" onerror="window.__xss_hit = 2" />\n'
                "[Unsafe Link](javascript:alert(1))\n"
                "[Verified Source](https://example.com/evidence)\n"
            ),
            "errorCode": None,
        },
        "approvals": [],
        "effects": [{"id": "ef-1", "tool": "http_fetch", "status": "DONE", "riskClass": "read"}],
        "usage": {
            "currency": "USD",
            "totalInputTokens": 100,
            "totalOutputTokens": 20,
            "estimatedCostMicroUsd": 45,
            "hasUnknownUsage": False,
            "qualityCounts": {"MEASURED": 1, "ESTIMATED": 0, "UNKNOWN": 0},
            "attempts": [],
        },
    }
    state["tasks"][apr_task_id] = {
        "schemaVersion": "1.0",
        "id": apr_task_id,
        "state": "WAITING_INPUT",
        "profile": "default",
        "goalRevision": "1",
        "recordVersion": "1",
        "deadlineAt": future_iso,
        "createdAt": now_iso,
        "updatedAt": now_iso,
        "goalText": "Approval expiry and valid check",
        "goalRevisions": [{"revision": "1", "goalText": "Approval expiry and valid check", "createdAt": now_iso}],
        "run": {
            "id": "019a2bc3-4d5e-7abc-8def-123456789201",
            "state": "WAITING_APPROVAL",
            "attemptNo": 1,
            "leaseEpoch": "1",
            "headRevision": "2",
            "allowedModels": ["fake-gateway"],
            "result": None,
            "errorCode": None,
        },
        "approvals": [
            {
                "id": "019a2bc3-4d5e-7abc-8def-123456789210",
                "tool": "http_post",
                "summary": "Expired external message",
                "requestSha256": "a" * 64,
                "decision": "PENDING",
                "recordVersion": "1",
                "goalRevision": "1",
                "expiresAt": past_iso,
                "expired": True,
                "requestedAt": now_iso,
                "decidedAt": None,
                "riskClass": "external_irreversible",
                "safeArguments": {"destination": "https://api.example.com/send", "amount": "100 JPY"},
            },
            {
                "id": "019a2bc3-4d5e-7abc-8def-123456789211",
                "tool": "http_post",
                "summary": "Valid external confirmation",
                "requestSha256": "b" * 64,
                "decision": "PENDING",
                "recordVersion": "1",
                "goalRevision": "1",
                "expiresAt": future_iso,
                "expired": False,
                "requestedAt": now_iso,
                "decidedAt": None,
                "riskClass": "external_irreversible",
                "safeArguments": {"destination": "https://api.example.com/confirm"},
            },
        ],
        "effects": [],
    }
    state["task_order"] = [apr_task_id, xss_task_id]

    def _require_auth(request: Request, check_csrf: bool = False) -> None:
        if not state["authenticated"] or request.cookies.get("aiagent_session") != session_cookie_val:
            state["pre_auth_protected_calls"].append(request.url.path)
            raise HTTPException(401, "unauthenticated")
        if check_csrf and request.headers.get("x-csrf-token") != csrf_val:
            raise HTTPException(403, detail={"error": "CSRF_INVALID"})

    @app.get("/v1/auth/session")
    async def get_session(request: Request) -> dict[str, Any]:
        if not state["authenticated"] or request.cookies.get("aiagent_session") != session_cookie_val:
            raise HTTPException(401, "unauthenticated")
        return {
            "schemaVersion": "1.0",
            "authenticated": True,
            "authMode": "session",
            "tenantId": tenant_id,
            "userId": user_id,
            "workspaceId": workspace_id,
            "csrfToken": csrf_val,
            "expiresAt": future_iso,
        }

    @app.post("/v1/auth/session", status_code=201)
    async def login(request: Request) -> JSONResponse:
        body = await request.json()
        if body.get("token") != valid_token:
            raise HTTPException(401, "unauthenticated")
        state["authenticated"] = True
        resp = JSONResponse(
            {
                "schemaVersion": "1.0",
                "authenticated": True,
                "authMode": "session",
                "tenantId": tenant_id,
                "userId": user_id,
                "workspaceId": workspace_id,
                "csrfToken": csrf_val,
                "expiresAt": future_iso,
            },
            status_code=201,
        )
        resp.set_cookie("aiagent_session", session_cookie_val, httponly=True, samesite="lax", path="/")
        return resp

    @app.delete("/v1/auth/session")
    async def logout(request: Request) -> JSONResponse:
        _require_auth(request, check_csrf=True)
        state["authenticated"] = False
        resp = JSONResponse({"schemaVersion": "1.0", "authenticated": False})
        resp.delete_cookie("aiagent_session", path="/")
        return resp

    @app.get("/v1/tasks")
    async def list_tasks(
        request: Request,
        limit: int = 25,
        offset: int = 0,
        q: str | None = None,
        state_q: str | None = None,
    ) -> dict[str, Any]:
        _require_auth(request)
        st_filter = request.query_params.get("state") or state_q
        items = []
        for tid in state["task_order"]:
            t = state["tasks"][tid]
            if st_filter and t["state"] != st_filter:
                continue
            if q and q.lower() not in (t["goalText"] or "").lower() and q.lower() not in tid.lower():
                continue
            items.append(
                {
                    "id": tid,
                    "state": t["state"],
                    "profile": t["profile"],
                    "goalRevision": t["goalRevision"],
                    "goalSummary": (t["goalText"] or "")[:160],
                    "activeRunId": t["run"]["id"],
                    "runState": t["run"]["state"],
                    "deadlineAt": t["deadlineAt"],
                    "createdAt": t["createdAt"],
                    "updatedAt": t["updatedAt"],
                }
            )
        sliced = items[offset : offset + limit]
        return {
            "schemaVersion": "1.0",
            "items": sliced,
            "total": len(items),
            "limit": limit,
            "offset": offset,
            "hasMore": offset + len(sliced) < len(items),
        }

    @app.post("/v1/tasks", status_code=201)
    async def create_task(request: Request, idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        _require_auth(request, check_csrf=True)
        if state["simulate_503_once"]:
            state["simulate_503_once"] = False
            if idempotency_key:
                state["submit_keys_seen"].append(("503", idempotency_key))
            return JSONResponse(
                {"error": "PRESSURE_HIGH", "retryAfterSeconds": 1},
                status_code=503,
                headers={"Retry-After": "1"},
            )
        body = await request.json()
        if idempotency_key:
            state["submit_keys_seen"].append(("201", idempotency_key))
            if idempotency_key in state["idem"]:
                return JSONResponse(state["idem"][idempotency_key], status_code=201)
        tid = uuid7()
        rid = uuid7()
        state["tasks"][tid] = {
            "schemaVersion": "1.0",
            "id": tid,
            "state": "RUNNING",
            "profile": body.get("profile") or "default",
            "goalRevision": "1",
            "recordVersion": "1",
            "deadlineAt": body.get("deadlineAt"),
            "createdAt": now_iso,
            "updatedAt": now_iso,
            "goalText": body["goal"],
            "goalRevisions": [{"revision": "1", "goalText": body["goal"], "createdAt": now_iso}],
            "budget": {"tokenBudget": 200000, "tokensUsed": 0, "maxModelCalls": 64, "modelCalls": 0},
            "run": {
                "id": rid,
                "state": "RUNNING",
                "attemptNo": 1,
                "leaseEpoch": "1",
                "headRevision": "1",
                "allowedModels": [body.get("model") or "fake-gateway"],
                "result": None,
                "errorCode": None,
            },
            "approvals": [],
            "effects": [],
        }
        state["task_order"].insert(0, tid)
        out = {"taskId": tid, "runId": rid}
        if idempotency_key:
            state["idem"][idempotency_key] = out
        return JSONResponse(out, status_code=201)

    @app.get("/v1/tasks/{task_id}")
    async def get_task(task_id: str, request: Request) -> dict[str, Any]:
        _require_auth(request)
        t = state["tasks"].get(task_id)
        if t is None:
            raise HTTPException(404, "not found")
        return t

    @app.get("/v1/tasks/{task_id}/stream")
    async def get_stream_deltas(task_id: str, request: Request) -> dict[str, Any]:
        _require_auth(request)
        del task_id
        return {"provisional": True, "deltas": []}

    @app.get("/v1/tasks/{task_id}/memory")
    async def get_task_mem(task_id: str, request: Request) -> dict[str, Any]:
        _require_auth(request)
        del task_id
        return {"items": []}

    @app.get("/v1/tasks/{task_id}/context-policy")
    async def get_task_pol(task_id: str, request: Request) -> dict[str, Any]:
        _require_auth(request)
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
        _require_auth(request)
        t = state["tasks"].get(task_id)
        if t is None:
            raise HTTPException(404, "not found")
        if last_event_id:
            state["sse_last_event_ids"].append(last_event_id)
        state["sse_calls"] += 1
        if follow and state["simulate_sse_faults"]:
            # First follow poll returns 502 (RECONNECTING), second returns 410 (cursor reset), third returns 230 events + SUCCEEDED
            if state["sse_calls"] == 2:
                return JSONResponse({"error": "UPSTREAM_502"}, status_code=502)
            if state["sse_calls"] == 3:
                return JSONResponse({"error": "STREAM_CURSOR_EXPIRED"}, status_code=410)
            state["simulate_sse_faults"] = False
            t["state"] = "SUCCEEDED"
            t["run"]["state"] = "SUCCEEDED"
            t["run"]["result"] = "Completed after SSE recovery"

            async def burst_sse() -> Any:
                for off in range(1, 231):
                    ev = {
                        "id": f"ev-{off}",
                        "kind": "task.step",
                        "offset": off,
                        "payload": {"step": off, "thinking": "HIDDEN_THOUGHT_MUST_NOT_SHOW"},
                        "occurredAt": now_iso,
                    }
                    yield f"id: {off}\nevent: task.step\ndata: {json.dumps(ev)}\n\n"

            return StreamingResponse(burst_sse(), media_type="text/event-stream")

        if after_offset == 0:
            ev = {
                "id": "ev-0",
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
        _require_auth(request, check_csrf=True)
        t = state["tasks"].get(task_id)
        if t is None:
            raise HTTPException(404, "not found")
        if action == "pause":
            t["state"] = "PAUSED"
            t["run"]["state"] = "PAUSED"
        elif action == "resume":
            t["state"] = "RUNNING"
            t["run"]["state"] = "RUNNING"
        elif action == "cancel":
            t["state"] = "CANCELLED"
            t["run"]["state"] = "CANCELLED"
        return {"taskId": task_id, "state": t["state"]}

    @app.post("/v1/approvals/{approval_id}/decision")
    async def decide_approval(approval_id: str, request: Request) -> dict[str, str]:
        _require_auth(request, check_csrf=True)
        body = await request.json()
        for t in state["tasks"].values():
            for a in t["approvals"]:
                if a["id"] == approval_id:
                    if a.get("expired"):
                        a["decision"] = "EXPIRED"
                        raise HTTPException(409, detail={"error": "EXPIRED"})
                    a["decision"] = body["decision"]
                    state["approval_decisions"].append((approval_id, body["decision"]))
                    return {"approvalId": approval_id, "decision": body["decision"]}
        raise HTTPException(404, "not found")

    @app.get("/v1/browser/sessions")
    async def list_browser(request: Request) -> dict[str, Any]:
        _require_auth(request)
        return {"items": []}

    @app.get("/v1/step4/capabilities")
    async def step4_caps(request: Request) -> dict[str, Any]:
        _require_auth(request)
        return {"schemaVersion": "1.0", "capabilities": []}

    @app.get("/v1/models")
    async def models_list(request: Request) -> dict[str, Any]:
        _require_auth(request)
        return {
            "schemaVersion": "1.0",
            "gatewayConnected": False,
            "profile": "development",
            "catalogRevision": "0",
            "reason": "MODEL_GATEWAY_UNWIRED",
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

    @app.get("/v1/resources")
    async def resources_status(request: Request) -> dict[str, Any]:
        _require_auth(request)
        return ResourceGovernor().projection(role="api")

    @app.get("/v1/system/status")
    async def sys_status(request: Request) -> dict[str, Any]:
        _require_auth(request)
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
            "recoveryHints": [
                {
                    "component": "model_gateway",
                    "state": "UNWIRED",
                    "reason": "MODEL_GATEWAY_UNWIRED",
                    "remediation": "AIAGENT_MODEL_GATEWAY_ENDPOINT を設定してください。",
                }
            ],
        }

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

    port, srv, th, sock = _start_uvicorn_thread(app)
    base_url = f"http://127.0.0.1:{port}"

    async def _drive() -> None:
        page_errors: list[str] = []
        loaded_assets: list[str] = []
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(viewport={"width": 1280, "height": 900})
            page = await context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on("response", lambda res: loaded_assets.append(res.url) if "/assets/" in res.url else None)
            try:
                await page.goto(base_url, wait_until="networkidle")

                # UX-01: Zero protected fetches before login
                assert state["pre_auth_protected_calls"] == []
                # UX-07: Lazy chunks (SettingsView/Marketplace) are NOT loaded eagerly on initial Console load
                assert not any("SettingsView" in u for u in loaded_assets)
                assert not any("MarketplacePanel" in u for u in loaded_assets)

                # Login
                await page.get_by_label("APIトークン").fill(valid_token)
                await page.get_by_role("button", name="セッション開始").click()
                await page.get_by_text("AUTHENTICATED").wait_for(timeout=10000)

                # UX-02 / UX-T02: 503 preserves form input & retry uses SAME Idempotency-Key
                await page.get_by_label("新しいTask目標").fill("Resilient Idempotent Task")
                await page.get_by_role("button", name="Task 送信").click()
                await page.get_by_test_id("task-submit-recovery").wait_for(timeout=10000)
                assert await page.get_by_label("新しいTask目標").input_value() == "Resilient Idempotent Task"
                await page.get_by_test_id("retry-same-idempotency-btn").click()
                await page.get_by_text("タスクを投入しました。").wait_for(timeout=10000)
                assert len(state["submit_keys_seen"]) == 2
                assert state["submit_keys_seen"][0][1] == state["submit_keys_seen"][1][1]

                # UX-03 / UX-T02: SSE 502 + 410 recovery + bounded 200-event DOM cap + no hidden thinking
                await page.get_by_test_id("task-detail-panel").get_by_text("SUCCEEDED").first.wait_for(timeout=15000)
                sse_log = await page.get_by_test_id("task-sse-log").inner_text()
                assert "HIDDEN_THOUGHT_MUST_NOT_SHOW" not in sse_log
                await page.get_by_text("古いイベント 31 件は DOM 保護のため省略しています。").wait_for(timeout=10000)
                assert len(state["sse_last_event_ids"]) >= 1

                # UX-01 / UX-T01: Deep-link URL persisted -> reload preserves session & task
                assert "task=" in page.url
                await page.reload(wait_until="networkidle")
                await page.get_by_text("AUTHENTICATED").wait_for(timeout=10000)
                await (
                    page.get_by_test_id("task-detail-panel")
                    .get_by_text("Resilient Idempotent Task")
                    .wait_for(timeout=10000)
                )

                # UX-01: Search & State filter
                await page.get_by_test_id("task-search-input").fill("XSS safety")
                await page.get_by_role("button", name="検索").click()
                await page.get_by_test_id(f"task-item-{xss_task_id}").wait_for(timeout=10000)

                # UX-06 / UX-T04: SafeMarkdown XSS defense + PARTIAL banner + safe external link
                await page.get_by_test_id(f"task-item-{xss_task_id}").click()
                await page.get_by_test_id("task-partial-banner").wait_for(timeout=10000)
                await page.get_by_test_id("task-result-markdown").wait_for(timeout=10000)
                assert await page.evaluate("() => window.__xss_hit") is None
                assert await page.locator("[data-testid='task-result-markdown'] script").count() == 0
                assert await page.locator("[data-testid='task-result-markdown'] img").count() == 0
                assert await page.locator("[data-testid='task-result-markdown'] a[href^='javascript:']").count() == 0
                safe_link = page.locator("[data-testid='task-result-markdown'] a[href='https://example.com/evidence']")
                assert await safe_link.get_attribute("rel") == "noopener noreferrer nofollow"

                # UX-04 / UX-T02: Expired approval disabled, valid approval works, Pause/Cancel work
                await page.get_by_test_id("task-search-input").fill("")
                await page.get_by_role("button", name="検索").click()
                await page.get_by_test_id(f"task-item-{apr_task_id}").click()
                exp_card = page.get_by_test_id("approval-019a2bc3-4d5e-7abc-8def-123456789210")
                await exp_card.get_by_text("期限切れ").first.wait_for(timeout=10000)
                assert await exp_card.get_by_role("button", name="承認 (APPROVE)").is_disabled()

                val_card = page.get_by_test_id("approval-019a2bc3-4d5e-7abc-8def-123456789211")
                await val_card.get_by_role("button", name="承認 (APPROVE)").click()
                await page.get_by_test_id("confirm-dialog-confirm").click()
                await val_card.get_by_text("判定: APPROVED").wait_for(timeout=10000)

                await page.get_by_role("button", name="Pause").click()
                await page.get_by_test_id("task-detail-panel").get_by_text("PAUSED").first.wait_for(timeout=10000)
                await page.get_by_role("button", name="Cancel").click()
                await page.get_by_test_id("confirm-dialog-confirm").click()
                await page.get_by_test_id("task-detail-panel").get_by_text("CANCELLED").first.wait_for(timeout=10000)

                # UX-05 / UX-T03: Settings view (lazy loaded) shows UNWIRED & no operator controls
                await page.get_by_test_id("nav-settings").click()
                await page.get_by_test_id("settings-view").wait_for(timeout=10000)
                await (
                    page.get_by_test_id("settings-models-panel")
                    .get_by_text("MODEL_GATEWAY_UNWIRED")
                    .first.wait_for(timeout=10000)
                )
                await (
                    page.get_by_test_id("settings-env-panel")
                    .get_by_text("無効（ユーザーUIでは非公開）")
                    .wait_for(timeout=10000)
                )
                await page.get_by_test_id("settings-recovery-panel").wait_for(timeout=10000)

                # UX-07 / UX-T04: Mobile 320px & 375px zero horizontal overflow
                for vw in (320, 375):
                    await page.set_viewport_size({"width": vw, "height": 800})
                    fits = await page.evaluate(
                        "() => document.documentElement.scrollWidth <= document.documentElement.clientWidth"
                    )
                    assert fits, f"Overflow in Settings at width={vw}"
                await page.get_by_test_id("nav-console").click()
                await page.get_by_test_id("task-workspace").wait_for(timeout=10000)
                fits_console = await page.evaluate(
                    "() => document.documentElement.scrollWidth <= document.documentElement.clientWidth"
                )
                assert fits_console, "Overflow in Console at width=375"

                # UX-01 / UX-T02: Logout clears state & URL task param
                await page.set_viewport_size({"width": 1280, "height": 900})
                await page.get_by_role("button", name="ログアウト").click()
                await page.get_by_label("APIトークン").wait_for(timeout=10000)
                assert "task=" not in page.url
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


@pytest.mark.pg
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
