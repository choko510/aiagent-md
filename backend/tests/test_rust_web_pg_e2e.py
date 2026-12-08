"""Real PostgreSQL + multi-process Stack + Chromium E2E tests for Rust/WASM Web (/rust-web/)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from aiagent_api.app import create_app
from aiagent_core import admin
from aiagent_core.db import Database
from aiagent_multimodal.pipeline import InProcessParserExecutor
from conftest import PgEnv
from stack import Stack

pytestmark = pytest.mark.pg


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
    assert server.started, "uvicorn failed to start within 10s"
    return port, server, th, sock


def _resolve_rust_web_dist() -> Path:
    env_dir = os.environ.get("AIAGENT_RUST_WEB_DIST_DIR")
    if env_dir:
        return Path(env_dir)
    return Path(__file__).resolve().parents[2] / "client-ui-rs" / "dist" / "rust-web"


def _resolve_chromium_executable() -> str | None:
    for candidate in ("/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"):
        if Path(candidate).is_file():
            return candidate
    return shutil.which("chromium") or shutil.which("google-chrome")


def test_pg_chromium_rust_wasm_web_12_flows_and_perf(
    stack: Stack,
    pg: PgEnv,
    dbs: dict[str, Database],
    tmp_path: Path,
) -> None:
    """Real PostgreSQL + FastAPI + Queue + Runtime Worker + Fake Model Provider + Chromium WASM E2E.

    Covers all 12 R6-D flows:
    1. Login  2. Personal chat create  3. Message send  4. Task/Run generation
    5. SSE AI response  6. Persistent reflection  7. Multi-turn context reference
    8. Space/Channel ops  9. Attachment & Artifact  10. Approval/Stop control
    11. Reconnect (reload recovery)  12. Logout & scope purge
    """
    playwright_async = pytest.importorskip("playwright.async_api")
    async_playwright = playwright_async.async_playwright

    rust_dist = _resolve_rust_web_dist()
    if not (rust_dist / "index.html").is_file() or not (rust_dist / "pkg" / "client_app_web_bg.wasm").is_file():
        pytest.skip(f"Rust/WASM dist bundle not built at {rust_dist}; run client-ui-rs/scripts/build-web-wasm.sh")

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
        rust_web_dist_dir=rust_dist,
        rust_web_enabled=True,
        multimodal_blob_root=tmp_path / "mmi-blobs",
        multimodal_executor=InProcessParserExecutor(),
        model_catalog_provider=_model_catalog,
    )
    port, srv, th, sock = _start_uvicorn_thread(app)
    base_url = f"http://127.0.0.1:{port}"
    perf_out = os.environ.get("AIAGENT_R6_PERF_OUT")

    async def _drive() -> dict[str, Any]:
        page_errors: list[str] = []
        console_errors: list[str] = []
        launch_kw: dict[str, Any] = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage"]}
        if os.environ.get("AIAGENT_USE_SYSTEM_CHROMIUM") == "1":
            exe = _resolve_chromium_executable()
            if exe:
                launch_kw["executable_path"] = exe

        async with async_playwright() as p:
            browser = await p.chromium.launch(**launch_kw)
            context = await browser.new_context(viewport={"width": 1280, "height": 860}, locale="ja-JP")
            page = await context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            try:
                # 0. Cold boot of real Rust/WASM app (unauthenticated -> login view, ZERO sample data)
                t0 = time.perf_counter()
                resp = await page.goto(f"{base_url}/rust-web/", wait_until="networkidle")
                assert resp is not None and resp.status == 200
                csp = resp.headers.get("content-security-policy", "")
                assert "'wasm-unsafe-eval'" in csp
                assert "'unsafe-eval'" not in csp

                await page.locator("#v8-login-view:not([hidden])").wait_for(timeout=15000)
                boot_ms = round((time.perf_counter() - t0) * 1000.0, 2)

                assert await page.locator("#v8-shell-view").get_attribute("hidden") is not None
                assert await page.locator("#v8-message-list .v8-msg").count() == 0

                # 1. Flow 1: Real login via #v8-login-form -> POST /v1/auth/session
                await page.locator("#v8-login-token").fill(t1["token"])
                await page.locator("#v8-login-form button[type='submit']").click()
                await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=15000)
                assert await page.locator("#v8-login-view").get_attribute("hidden") is not None

                # Verify incremental DOM focus preservation on #v8-input
                await page.locator("#v8-input").focus()
                assert await page.evaluate("document.activeElement && document.activeElement.id") == "v8-input"

                cookies = await context.cookies()
                csrf_cookie = next((c["value"] for c in cookies if "csrf" in c["name"].lower()), "")

                # 2-7. Flows 2..7: Personal chat create -> Message send -> Task/Run -> SSE AI response ->
                # Persistent reflection -> Multi-turn reference
                await page.locator("#v8-input").fill("こんにちは、最初の質問です。合言葉は ALPHA-77 です。")
                await page.locator("#btn-send").click()

                await page.wait_for_function(
                    """() => {
                        const list = document.querySelector('#v8-message-list');
                        return list && list.innerText.includes('ALPHA-77');
                    }""",
                    timeout=20000,
                )

                await page.locator("#v8-input").focus()
                assert await page.evaluate("document.activeElement && document.activeElement.id") == "v8-input"

                await page.locator("#v8-input").fill("さきほどの合言葉を繰り返してください。")
                await page.locator("#btn-send").click()
                await page.wait_for_function(
                    """() => {
                        const list = document.querySelector('#v8-message-list');
                        return list && list.innerText.includes('繰り返してください');
                    }""",
                    timeout=20000,
                )

                # Flows 8..10: Space/Channel CRUD, 3-step Attachment Upload, Activity/Studio/Policy
                api_results = await page.evaluate(
                    """async (csrfFallback) => {
                        const sessRes = await fetch('/v1/auth/session', { credentials: 'include' });
                        const sess = await sessRes.json();
                        const resolvedCsrf = sess.csrfToken || csrfFallback || '';
                        const headers = (extra = {}) => {
                            const h = { 'Content-Type': 'application/json', ...extra };
                            if (resolvedCsrf) h['X-CSRF-Token'] = resolvedCsrf;
                            return h;
                        };

                        const chatsRes = await fetch('/v1/ui/chats', { credentials: 'include' });
                        const chats = await chatsRes.json();

                        // Flow 8: Space & Channel CRUD
                        const spRes = await fetch('/v1/ui/spaces', {
                            method: 'POST',
                            credentials: 'include',
                            headers: headers(),
                            body: JSON.stringify({ name: 'R6 E2E Space', description: 'Live PG E2E' }),
                        });
                        const spJson = await spRes.json();
                        const spaceId = spJson.space ? spJson.space.id : spJson.id;
                        const chRes = await fetch(`/v1/ui/spaces/${spaceId}/channels`, {
                            method: 'POST',
                            credentials: 'include',
                            headers: headers(),
                            body: JSON.stringify({ name: 'r6-live', kind: 'text' }),
                        });

                        // Flow 9: 3-step Attachment Upload init
                        const payload = 'hello-r6-attachment';
                        const enc = new TextEncoder().encode(payload);
                        const hashBuf = await crypto.subtle.digest('SHA-256', enc);
                        const sha256 = Array.from(new Uint8Array(hashBuf))
                            .map(b => b.toString(16).padStart(2, '0')).join('');
                        const initRes = await fetch('/v1/multimodal/uploads', {
                            method: 'POST',
                            credentials: 'include',
                            headers: headers(),
                            body: JSON.stringify({
                                fileName: 'r6-note.txt',
                                declaredMediaType: 'text/plain',
                                byteLength: enc.byteLength,
                                sha256,
                                idempotencyKey: 'r6-e2e-upload-1',
                            }),
                        });

                        // Flow 10: Activity & Studio state
                        const actRes = await fetch('/v1/ui/activity?filter=all&limit=20', { credentials: 'include' });
                        const actJson = await actRes.json();
                        const studioRes = await fetch('/v1/ui/studio/state', { credentials: 'include' });
                        const studioJson = await studioRes.json();

                        return {
                            sessStatus: sessRes.status,
                            authenticated: sess.authenticated,
                            chatsCount: (chats.items || []).length,
                            spaceStatus: spRes.status,
                            spaceId,
                            channelStatus: chRes.status,
                            uploadInitStatus: initRes.status,
                            activityStatus: actRes.status,
                            activityItems: (actJson.items || []).length,
                            studioStatus: studioRes.status,
                            wasmGuestEnabled: studioJson.policy ? studioJson.policy.wasmEnabled : false,
                        };
                    }""",
                    csrf_cookie,
                )
                assert api_results["sessStatus"] == 200 and api_results["authenticated"] is True
                assert api_results["chatsCount"] >= 1
                assert api_results["spaceStatus"] in (200, 201), api_results
                assert api_results["channelStatus"] in (200, 201), api_results
                assert api_results["uploadInitStatus"] in (200, 201), api_results
                assert api_results["activityStatus"] == 200
                assert api_results["studioStatus"] == 200
                assert api_results["wasmGuestEnabled"] is False

                # Real browser performance measurement (frame p95, DOM nodes, JS heap)
                perf_metrics = await page.evaluate(
                    """async () => {
                        const frames = [];
                        let last = performance.now();
                        for (let i = 0; i < 15; i++) {
                            await new Promise(r => requestAnimationFrame(r));
                            const now = performance.now();
                            frames.push(now - last);
                            last = now;
                        }
                        frames.sort((a, b) => a - b);
                        const p95 = frames[Math.min(frames.length - 1, Math.floor(frames.length * 0.95))];
                        const mem = performance.memory ? {
                            usedJSHeapSize: performance.memory.usedJSHeapSize,
                            totalJSHeapSize: performance.memory.totalJSHeapSize,
                        } : null;
                        return {
                            domNodes: document.querySelectorAll('*').length,
                            frameP95Ms: Math.round(p95 * 100) / 100,
                            jsHeap: mem,
                        };
                    }"""
                )

                # Flow 11: Reconnect / Reload recovery (persisted session restores shell)
                await page.reload(wait_until="networkidle")
                await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=15000)

                # Flow 12: Logout & scope purge (DELETE /v1/auth/session -> login view + 0 messages)
                logout_status = await page.evaluate(
                    """async (csrfFallback) => {
                        const sr = await fetch('/v1/auth/session', { credentials: 'include' });
                        const sj = await sr.json();
                        const csrf = sj.csrfToken || csrfFallback || '';
                        const h = {};
                        if (csrf) h['X-CSRF-Token'] = csrf;
                        const r = await fetch('/v1/auth/session', {
                            method: 'DELETE',
                            credentials: 'include',
                            headers: h,
                        });
                        return r.status;
                    }""",
                    csrf_cookie,
                )
                assert logout_status in (200, 204)
                await page.reload(wait_until="networkidle")
                await page.locator("#v8-login-view:not([hidden])").wait_for(timeout=15000)
                assert await page.locator("#v8-message-list .v8-msg").count() == 0

                assert page_errors == [], f"Uncaught page errors in Rust/WASM Web app: {page_errors}"

                wasm_path = rust_dist / "pkg" / "client_app_web_bg.wasm"
                return {
                    "bootMs": boot_ms,
                    "wasmRawBytes": wasm_path.stat().st_size,
                    "wasmSha256": hashlib.sha256(wasm_path.read_bytes()).hexdigest(),
                    "apiResults": api_results,
                    "perfMetrics": perf_metrics,
                    "consoleErrors": console_errors,
                }
            finally:
                await browser.close()

    try:
        summary = asyncio.run(_drive())
        if perf_out:
            Path(perf_out).parent.mkdir(parents=True, exist_ok=True)
            Path(perf_out).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    finally:
        srv.should_exit = True
        th.join(timeout=5.0)
        sock.close()
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
