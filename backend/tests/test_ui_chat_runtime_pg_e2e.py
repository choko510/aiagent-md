"""Real PostgreSQL 16 + multi-process Stack + Playwright Chromium E2E tests for P1-01 Chat Runtime."""

from __future__ import annotations

import asyncio
import hashlib
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from aiagent_api.app import create_app
from aiagent_core import admin, control
from aiagent_core.db import Database
from aiagent_domain import uuid7
from aiagent_multimodal.pipeline import InProcessParserExecutor
from conftest import PgEnv
from fastapi.testclient import TestClient
from stack import Stack

pytestmark = pytest.mark.pg


def _hdr(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _model_catalog(_tenant_id: str) -> dict[str, Any]:
    return {
        "schemaVersion": "1.0",
        "gatewayConnected": True,
        "profile": "test",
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
            }
        ],
    }


def _valid_surface() -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "catalog": "aiagent.basic.v1",
        "surfaceId": "pg-studio-reply-1",
        "revision": 1,
        "root": "root-col",
        "fallbackText": "Studio summary card",
        "actions": [],
        "nodes": [
            {"id": "root-col", "kind": "Column", "children": ["txt-1"]},
            {"id": "txt-1", "kind": "Text", "props": {"text": "Studio card body"}},
        ],
    }


def _start_uvicorn_thread(app: Any) -> tuple[int, uvicorn.Server, threading.Thread, socket.socket]:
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
    assert server.started, "uvicorn server failed to start"
    return port, server, th, sock


def test_pg_chat_runtime_multi_turn_thread_isolation_spoof_idempotency_and_multimodal(
    stack: Stack,
    pg: PgEnv,
    dbs: dict[str, Database],
    tmp_path: Path,
) -> None:
    t1 = admin.provision_tenant(pg.owner)
    t2 = admin.provision_tenant(pg.owner)
    h1 = _hdr(t1["token"])
    h2 = _hdr(t2["token"])

    old_env = {
        k: os.environ.get(k)
        for k in (
            "AIAGENT_MODEL_GATEWAY_ENDPOINT",
            "AIAGENT_API_MODEL_RPC_KEY",
            "AIAGENT_MEMORY_TOMBSTONE_LOG",
            "AIAGENT_MEMORY_TOMBSTONE_HMAC_KEY",
        )
    }
    os.environ["AIAGENT_MODEL_GATEWAY_ENDPOINT"] = f"tcp:127.0.0.1:{stack.ports['model']}"
    os.environ["AIAGENT_API_MODEL_RPC_KEY"] = stack.keys["api_model"]
    os.environ.update(stack.tombstone_env())

    try:
        app = create_app(
            dbs["api"],
            multimodal_blob_root=tmp_path / "mmi-blobs",
            multimodal_executor=InProcessParserExecutor(),
            model_catalog_provider=_model_catalog,
        )
        with TestClient(app) as client:
            # 1. Personal chat Turn 1 -> real RuntimeWorker -> stream chunks + persisted assistant reply + HEAD chain
            chat_a = client.post("/v1/ui/chats", headers=h1, json={"title": "Chat A"}).json()["chat"]
            ch_a = chat_a["defaultChannelId"]

            p1 = client.post(
                f"/v1/ui/channels/{ch_a}/messages",
                headers=h1,
                json={
                    "idempotencyKey": "pg-turn-1",
                    "content": "Remember my project codename is Orion-77.",
                    "model": "fake-gateway",
                    "dispatchTask": True,
                },
            )
            assert p1.status_code == 201
            m1 = p1.json()["message"]
            assert m1["role"] == "user"
            assert m1["taskId"] and m1["runId"]

            res_w1 = stack.worker()
            assert res_w1.returncode == 0, res_w1.stderr[-2000:]

            with Database(pg.owner).conn() as oc:
                assert control.verify_head_chain(oc, t1["tenantId"], m1["runId"])
                chunks1 = oc.execute(
                    "SELECT text_delta FROM agent.run_stream_chunks WHERE tenant_id=%s AND run_id=%s ORDER BY created_at, seq",
                    (t1["tenantId"], m1["runId"]),
                ).fetchall()
                assert len(chunks1) >= 1

            list1 = client.get(f"/v1/ui/channels/{ch_a}/messages", headers=h1).json()
            assert list1["activeRuns"] == []
            assert len(list1["items"]) == 2
            a1 = list1["items"][1]
            assert a1["role"] == "assistant"
            assert a1["replyToMessageId"] == m1["id"]
            assert a1["deliveryStatus"] == "final"
            assert "orion-77" in a1["content"].lower()

            sse_res = client.get(
                f"/v1/ui/channels/{ch_a}/stream",
                headers=h1,
                params={"taskId": m1["taskId"], "follow": "false"},
            )
            assert sse_res.status_code == 200
            assert "event: message.delta" in sse_res.text
            assert "event: message.final" in sse_res.text

            # 2. Turn 2 follow-up in same chat -> answer references Turn 1 context
            p2 = client.post(
                f"/v1/ui/channels/{ch_a}/messages",
                headers=h1,
                json={
                    "idempotencyKey": "pg-turn-2",
                    "content": "What is my project codename?",
                    "model": "fake-gateway",
                    "dispatchTask": True,
                },
            )
            assert p2.status_code == 201
            m2 = p2.json()["message"]
            res_w2 = stack.worker()
            assert res_w2.returncode == 0, res_w2.stderr[-2000:]

            with Database(pg.owner).conn() as oc:
                assert control.verify_head_chain(oc, t1["tenantId"], m2["runId"])

            list2 = client.get(f"/v1/ui/channels/{ch_a}/messages", headers=h1).json()
            assert len(list2["items"]) == 4
            a2 = list2["items"][3]
            assert a2["role"] == "assistant"
            assert a2["replyToMessageId"] == m2["id"]
            assert a2["deliveryStatus"] == "final"
            assert "ctx=" in a2["content"]
            assert "Orion-77" in a2["content"]

            # 3. Separate chat isolation -> zero cross-chat context bleed
            chat_b = client.post("/v1/ui/chats", headers=h1, json={"title": "Chat B"}).json()["chat"]
            ch_b = chat_b["defaultChannelId"]
            pb = client.post(
                f"/v1/ui/channels/{ch_b}/messages",
                headers=h1,
                json={
                    "idempotencyKey": "pg-chatb-1",
                    "content": "Independent question in Chat B",
                    "model": "fake-gateway",
                    "dispatchTask": True,
                },
            )
            assert pb.status_code == 201
            assert stack.worker().returncode == 0
            list_b = client.get(f"/v1/ui/channels/{ch_b}/messages", headers=h1).json()
            assert len(list_b["items"]) == 2
            ab = list_b["items"][1]
            assert "Orion-77" not in ab["content"]
            assert "ctx=" not in ab["content"]

            # 4. Thread dispatch -> assistant reply persisted ONLY inside that thread
            th = client.post(
                f"/v1/ui/channels/{ch_a}/threads",
                headers=h1,
                json={"title": "Codename Thread", "originMessageId": m1["id"]},
            ).json()["thread"]
            pth = client.post(
                f"/v1/ui/threads/{th['id']}/messages",
                headers=h1,
                json={
                    "idempotencyKey": "pg-th-1",
                    "content": "Thread follow-up question",
                    "model": "fake-gateway",
                    "dispatchTask": True,
                },
            )
            assert pth.status_code == 201
            m_th = pth.json()["message"]
            assert stack.worker().returncode == 0

            th_msgs = client.get(f"/v1/ui/threads/{th['id']}/messages", headers=h1).json()["items"]
            assert len(th_msgs) == 2
            a_th = th_msgs[1]
            assert a_th["role"] == "assistant"
            assert a_th["threadId"] == th["id"]
            assert a_th["replyToMessageId"] == m_th["id"]
            assert a_th["deliveryStatus"] == "final"
            assert "Orion-77" in a_th["content"]
            # Main channel message count remains 4 (thread replies stay isolated in thread)
            assert len(client.get(f"/v1/ui/channels/{ch_a}/messages", headers=h1).json()["items"]) == 4

            # 5. Multimodal upload + parse -> ingest_file_readonly -> grounded answer + foreign artifact 404
            csv_bytes = b"item,price\nquantum_widget,950\n"
            csv_sha = hashlib.sha256(csv_bytes).hexdigest()
            up_start = client.post(
                "/v1/multimodal/uploads",
                headers=h1,
                json={
                    "fileName": "prices.csv",
                    "declaredMediaType": "text/csv",
                    "byteLength": len(csv_bytes),
                    "sha256": csv_sha,
                    "idempotencyKey": "pg-mmi-up-1",
                },
            )
            assert up_start.status_code == 201
            upload_id = up_start.json()["uploadId"]
            put_res = client.put(
                f"/v1/multimodal/uploads/{upload_id}/chunks/0",
                headers={**h1, "Content-Type": "application/octet-stream", "X-Chunk-Sha256": csv_sha},
                content=csv_bytes,
            )
            assert put_res.status_code == 200
            comp_res = client.post(f"/v1/multimodal/uploads/{upload_id}/complete", headers=h1, json={})
            assert comp_res.status_code == 200
            art_id = comp_res.json()["artifactId"]

            job_res = client.post(
                f"/v1/multimodal/artifacts/{art_id}/jobs",
                headers=h1,
                json={
                    "requestedFields": ["summary", "amount", "text"],
                    "allowLocalOcr": False,
                    "idempotencyKey": "pg-mmi-job-1",
                },
            )
            assert job_res.status_code == 202
            job_id = job_res.json()["jobId"]
            run_job_res = client.post(f"/v1/multimodal/jobs/{job_id}/run", headers=h1, json={})
            assert run_job_res.status_code == 200
            assert run_job_res.json()["status"] == "succeeded"

            # Foreign / missing artifactId rejected with 404 ARTIFACT_NOT_FOUND without creating orphan runs
            runs_before_404 = Database(pg.owner).one(
                "SELECT count(*) AS n FROM agent.runs WHERE tenant_id=%s", (t1["tenantId"],)
            )["n"]
            foreign_res = client.post(
                f"/v1/ui/channels/{ch_b}/messages",
                headers=h2,
                json={"content": "Should fail", "artifactIds": [art_id], "dispatchTask": True},
            )
            assert foreign_res.status_code == 404
            missing_res = client.post(
                f"/v1/ui/channels/{ch_b}/messages",
                headers=h1,
                json={"content": "Missing art", "artifactIds": [uuid7()], "dispatchTask": True},
            )
            assert missing_res.status_code == 404
            assert missing_res.json()["detail"]["error"] == "ARTIFACT_NOT_FOUND"
            runs_after_404 = Database(pg.owner).one(
                "SELECT count(*) AS n FROM agent.runs WHERE tenant_id=%s", (t1["tenantId"],)
            )["n"]
            assert runs_after_404 == runs_before_404

            # Dispatch with owned parsed artifact -> Runtime calls ingest_file_readonly
            p_mmi = client.post(
                f"/v1/ui/channels/{ch_b}/messages",
                headers=h1,
                json={
                    "idempotencyKey": "pg-mmi-msg-1",
                    "content": "What is the price of quantum_widget?",
                    "artifactIds": [art_id],
                    "model": "fake-gateway",
                    "dispatchTask": True,
                },
            )
            assert p_mmi.status_code == 201
            m_mmi = p_mmi.json()["message"]
            assert stack.worker().returncode == 0
            with Database(pg.owner).conn() as oc:
                intents = oc.execute(
                    "SELECT tool_key, status_code FROM agent.tool_intents WHERE tenant_id=%s AND run_id=%s",
                    (t1["tenantId"], m_mmi["runId"]),
                ).fetchall()
                assert any(i["tool_key"] == "ingest_file_readonly" and i["status_code"] == "DONE" for i in intents)
            mmi_msgs = client.get(f"/v1/ui/channels/{ch_b}/messages", headers=h1).json()["items"]
            mmi_reply = next(m for m in mmi_msgs if m.get("replyToMessageId") == m_mmi["id"])
            assert art_id in mmi_reply["content"]
            assert "950" in mmi_reply["content"]

            # 6. Client role spoofing rejected 403 ROLE_FORBIDDEN; studio-reply persists assistant
            for bad_role in ("assistant", "system"):
                r_spoof = client.post(
                    f"/v1/ui/channels/{ch_a}/messages",
                    headers=h1,
                    json={"content": "spoof", "role": bad_role},
                )
                assert r_spoof.status_code == 403
                assert r_spoof.json()["detail"]["error"] == "ROLE_FORBIDDEN"

            r_studio = client.post(
                f"/v1/ui/channels/{ch_a}/studio-reply",
                headers=h1,
                json={"uiSurface": _valid_surface(), "idempotencyKey": "pg-studio-1"},
            )
            assert r_studio.status_code == 201
            assert r_studio.json()["message"]["role"] == "assistant"
            assert r_studio.json()["message"]["deliveryStatus"] == "final"

            # 7. Idempotent retry -> zero duplicate Runs, zero duplicate assistant messages
            runs_before_idem = Database(pg.owner).one(
                "SELECT count(*) AS n FROM agent.runs WHERE tenant_id=%s", (t1["tenantId"],)
            )["n"]
            p_retry = client.post(
                f"/v1/ui/channels/{ch_a}/messages",
                headers=h1,
                json={
                    "idempotencyKey": "pg-turn-1",
                    "content": "Remember my project codename is Orion-77.",
                    "model": "fake-gateway",
                    "dispatchTask": True,
                },
            )
            assert p_retry.status_code == 201
            assert p_retry.json()["replayed"] is True
            assert p_retry.json()["message"]["id"] == m1["id"]
            assert p_retry.json()["message"]["runId"] == m1["runId"]
            runs_after_idem = Database(pg.owner).one(
                "SELECT count(*) AS n FROM agent.runs WHERE tenant_id=%s", (t1["tenantId"],)
            )["n"]
            assert runs_after_idem == runs_before_idem
            asst_count = Database(pg.owner).one(
                "SELECT count(*) AS n FROM agent.ui_messages WHERE tenant_id=%s AND run_id=%s AND role='assistant'",
                (t1["tenantId"], m1["runId"]),
            )["n"]
            assert asst_count == 1
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_pg_playwright_chat_reload_recovery_and_multi_turn(
    stack: Stack,
    pg: PgEnv,
    dbs: dict[str, Database],
    tmp_path: Path,
) -> None:
    playwright_async = pytest.importorskip("playwright.async_api")
    async_playwright = playwright_async.async_playwright
    dist_dir = Path(__file__).resolve().parents[2] / "web" / "dist"
    assert (dist_dir / "index.html").is_file(), "Run `npm --prefix web run build` before Playwright tests"

    t1 = admin.provision_tenant(pg.owner)
    old_env = {
        k: os.environ.get(k)
        for k in (
            "AIAGENT_MODEL_GATEWAY_ENDPOINT",
            "AIAGENT_API_MODEL_RPC_KEY",
            "AIAGENT_MEMORY_TOMBSTONE_LOG",
            "AIAGENT_MEMORY_TOMBSTONE_HMAC_KEY",
        )
    }
    os.environ["AIAGENT_MODEL_GATEWAY_ENDPOINT"] = f"tcp:127.0.0.1:{stack.ports['model']}"
    os.environ["AIAGENT_API_MODEL_RPC_KEY"] = stack.keys["api_model"]
    os.environ.update(stack.tombstone_env())

    app = create_app(
        dbs["api"],
        web_dist_dir=dist_dir,
        multimodal_blob_root=tmp_path / "mmi-blobs",
        multimodal_executor=InProcessParserExecutor(),
        model_catalog_provider=_model_catalog,
    )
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
                await page.get_by_test_id("v8-login-token-input").fill(t1["token"])
                await page.get_by_test_id("v8-login-submit-btn").click()
                await page.get_by_test_id("v8-auth-status-badge").get_by_text("AUTHENTICATED").wait_for(timeout=10000)

                # Turn 1: send message in Personal Chat
                composer = page.get_by_test_id("v8-composer-input")
                await composer.fill("My secret codename is Cobalt-99")
                async with page.expect_response(
                    lambda r: "/v1/ui/channels/" in r.url and r.url.endswith("/messages") and r.request.method == "POST"
                ):
                    await page.get_by_test_id("v8-composer-send").click()
                feed = page.get_by_test_id("v8-feed")
                await feed.get_by_text("My secret codename is Cobalt-99").wait_for(timeout=10000)
                await page.wait_for_function("() => window.location.search.includes('chat=')")

                # Worker completes Run while page reloads -> UI recovers persisted reply in DOM
                await asyncio.to_thread(stack.worker)
                await page.reload(wait_until="networkidle")
                await feed.get_by_text("answer: my secret codename is cobalt-99").wait_for(timeout=15000)

                # Turn 2: follow-up in same chat -> streamed & persisted reply shows Turn 1 context
                await page.get_by_test_id("v8-composer-input").fill("Repeat my codename")
                async with page.expect_response(
                    lambda r: "/v1/ui/channels/" in r.url and r.url.endswith("/messages") and r.request.method == "POST"
                ):
                    await page.get_by_test_id("v8-composer-send").click()
                await asyncio.to_thread(stack.worker)
                await feed.get_by_text(
                    "answer (ctx=My secret codename is Cobalt-99): Repeat my codename", exact=False
                ).wait_for(timeout=15000)
                assert page_errors == [], f"Unexpected browser pageerrors: {page_errors}"
            finally:
                await context.close()
                await browser.close()

    try:
        asyncio.run(_drive())
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        sock.close()
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
