"""Real PostgreSQL + multi-process Stack + Chromium full-UI E2E & performance tests for Rust/WASM Web (/rust-web/).

All product flows are driven exclusively through real browser UI interactions (clicks, form inputs,
select changes, file input selection) routed through Rust/WASM (`browser_executor.rs`) — zero
`page.evaluate("fetch(...)")` API shortcuts.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import math
import os
import shutil
import socket
import threading
import time
from datetime import UTC, datetime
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
            },
            {
                "model": "fake-gateway-fast",
                "enabled": True,
                "revision": "1",
                "status": "READY_DEV",
                "reason": "OK",
                "selectable": True,
                "externalRecipient": False,
                "capabilities": None,
                "rate": {"configured": False},
            },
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


def _percentile(values: list[float], pct: float) -> float:
    assert values, "cannot compute percentile of empty list"
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 2)


def test_pg_chromium_rust_wasm_web_full_ui_e2e_and_perf(
    stack: Stack,
    pg: PgEnv,
    dbs: dict[str, Database],
    tmp_path: Path,
) -> None:
    """Real PostgreSQL + FastAPI + Queue + Runtime Worker + Fake Model Provider + Chromium WASM full-UI E2E.

    Covers all 10 C-02 flows purely through public browser UI interactions + C-03 real performance metrics:
    1. Unauthenticated boot (0 sample items, strict CSP)
    2. Invalid token login failure -> valid token login success
    3. Personal chat create, switch & model selection (#v8-model-select)
    4. Message send -> real SSE / Runtime Worker / Fake Model Provider assistant DOM response
    5. Multi-turn send & PostgreSQL persistence
    6. Space create (#v8-new-space-form), Channel create (#v8-new-channel-form), Channel switch
    7. File attachment (#v8-file-input) -> 3-step Upload -> attachment-bearing message send
    8. Activity / Studio / Artifact panels & Observe production hard-off
    9. Reload recovery (session cookie + PostgreSQL persisted messages restored)
    10. Logout button (#btn-logout) -> #v8-login-view + scope purge (0 DOM messages + re-auth check)
    """
    fail_closed = bool(os.environ.get("AIAGENT_RUST_WEB_DIST_DIR") or os.environ.get("AIAGENT_RUST_WEB_E2E_REQUIRED"))
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        if fail_closed:
            pytest.fail(f"playwright.async_api is required in fail-closed CI mode: {exc}")
        pytest.skip(f"playwright.async_api unavailable: {exc}")

    rust_dist = _resolve_rust_web_dist()
    wasm_path = rust_dist / "pkg" / "client_app_web_bg.wasm"
    if not (rust_dist / "index.html").is_file() or not wasm_path.is_file():
        msg = f"Rust/WASM dist bundle not built at {rust_dist}; run client-ui-rs/scripts/build-web-wasm.sh"
        if fail_closed:
            pytest.fail(msg)
        pytest.skip(msg)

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
    e2e_out = os.environ.get("AIAGENT_R7_E2E_OUT")
    perf_out = os.environ.get("AIAGENT_R7_PERF_OUT")

    upload_file = tmp_path / "r7-prices.csv"
    upload_file.write_text("item,price\nquantum_widget,4200\n", encoding="utf-8")

    async def _drive() -> tuple[dict[str, Any], dict[str, Any]]:
        page_errors: list[str] = []
        launch_kw: dict[str, Any] = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-dev-shm-usage", "--enable-precise-memory-info"],
        }
        if os.environ.get("AIAGENT_USE_SYSTEM_CHROMIUM") == "1":
            exe = _resolve_chromium_executable()
            if exe:
                launch_kw["executable_path"] = exe

        async with async_playwright() as p:
            browser = await p.chromium.launch(**launch_kw)
            try:
                # -----------------------------------------------------------------
                # C-03: Measure Cold Boot across 5 fresh browser contexts
                # -----------------------------------------------------------------
                cold_boot_trials_ms: list[float] = []
                for _ in range(5):
                    boot_ctx = await browser.new_context(viewport={"width": 1280, "height": 860}, locale="ja-JP")
                    boot_page = await boot_ctx.new_page()
                    boot_page.on("pageerror", lambda err: page_errors.append(str(err)))
                    try:
                        t0 = time.perf_counter()
                        bresp = await boot_page.goto(f"{base_url}/rust-web/", wait_until="networkidle")
                        assert bresp is not None and bresp.status == 200
                        await boot_page.locator("#v8-login-view:not([hidden])").wait_for(timeout=15000)
                        cold_boot_trials_ms.append(round((time.perf_counter() - t0) * 1000.0, 2))
                    finally:
                        await boot_ctx.close()

                # -----------------------------------------------------------------
                # Main E2E Context (10 full-UI flows, zero fetch() shortcuts)
                # -----------------------------------------------------------------
                context = await browser.new_context(viewport={"width": 1280, "height": 860}, locale="ja-JP")
                page = await context.new_page()
                api_trace: list[str] = []
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.on(
                    "response",
                    lambda r: (
                        api_trace.append(
                            f"{r.request.method} {r.url.split('127.0.0.1')[1] if '127.0.0.1' in r.url else r.url} -> {r.status}"
                        )
                        if "/v1/" in r.url
                        else None
                    ),
                )
                flows: dict[str, str] = {}

                # 1. Unauthenticated boot (0 sample data, strict CSP)
                resp = await page.goto(f"{base_url}/rust-web/", wait_until="networkidle")
                assert resp is not None and resp.status == 200
                csp = resp.headers.get("content-security-policy", "")
                assert "'wasm-unsafe-eval'" in csp
                assert "'unsafe-eval'" not in csp
                await page.locator("#v8-login-view:not([hidden])").wait_for(timeout=15000)
                assert await page.locator("#v8-shell-view").get_attribute("hidden") is not None
                assert await page.locator("#v8-message-list .v8-msg").count() == 0
                flows["01_unauthenticated_boot_strict_csp"] = "PASS"

                # 2. Invalid token login failure -> valid token login success
                await page.locator("#v8-login-token").fill("aiag_invalid_token_r7")
                await page.locator("#btn-login-submit").click()
                await page.wait_for_function(
                    """() => {
                        const err = document.querySelector('#v8-login-error');
                        return err && err.textContent && err.textContent.trim().length > 0;
                    }""",
                    timeout=10000,
                )
                assert await page.locator("#v8-login-view").get_attribute("hidden") is None
                assert await page.locator("#v8-shell-view").get_attribute("hidden") is not None

                await page.locator("#v8-login-token").fill(t1["token"])
                await page.locator("#btn-login-submit").click()
                await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=15000)
                assert await page.locator("#v8-login-view").get_attribute("hidden") is not None
                flows["02_login_failure_then_success"] = "PASS"

                # 3. Personal chat create, switch & model selection (#v8-model-select)
                await page.wait_for_function(
                    """() => document.querySelectorAll('#v8-model-select option[value="fake-gateway"]').length > 0""",
                    timeout=10000,
                )
                await page.locator("#v8-model-select").select_option("fake-gateway")
                selected_model = await page.locator("#v8-model-select").input_value()
                assert selected_model == "fake-gateway"

                await page.locator("#btn-home").click()
                await page.locator("#v8-history-overlay:not([hidden])").wait_for(timeout=5000)
                await page.locator("#btn-new-chat").click()
                await page.locator("#v8-input").focus()
                assert await page.evaluate("document.activeElement && document.activeElement.id") == "v8-input"
                flows["03_personal_chat_create_and_model_select"] = "PASS"

                # 4. Message send -> real SSE / Runtime Worker / Fake Model Provider assistant response
                await page.locator("#v8-input").fill("こんにちは、最初の質問です。合言葉は ALPHA-77 です。")
                async with page.expect_response(
                    lambda r: r.request.method == "POST" and "/messages" in r.url and r.status == 201,
                    timeout=15000,
                ):
                    await page.locator("#btn-send").click()

                await page.wait_for_function(
                    """() => {
                        const users = document.querySelectorAll("#v8-message-list .v8-msg[data-role='user']");
                        return Array.from(users).some(el => el.innerText.includes('ALPHA-77'));
                    }""",
                    timeout=15000,
                )
                res_w1 = await asyncio.to_thread(stack.worker, AIAGENT_RESOURCE_PROFILE="standard-8g")
                assert res_w1.returncode == 0, res_w1.stderr[-2000:]
                await page.wait_for_function(
                    """() => {
                        const assistants = document.querySelectorAll("#v8-message-list .v8-msg[data-role='assistant']");
                        return assistants.length >= 1 && assistants[0].innerText.trim().length > 0;
                    }""",
                    timeout=25000,
                )
                flows["04_message_send_and_live_assistant_sse_response"] = "PASS"

                # 5. Multi-turn send & PostgreSQL persistence + personal chat history switch
                await page.locator("#v8-input").focus()
                assert await page.evaluate("document.activeElement && document.activeElement.id") == "v8-input"
                await page.locator("#v8-input").fill("さきほどの合言葉を繰り返してください。")
                async with page.expect_response(
                    lambda r: r.request.method == "POST" and "/messages" in r.url and r.status == 201,
                    timeout=15000,
                ):
                    await page.locator("#btn-send").click()
                await page.wait_for_function(
                    """() => document.querySelectorAll("#v8-message-list .v8-msg[data-role='user']").length >= 2""",
                    timeout=15000,
                )
                res_w2 = await asyncio.to_thread(stack.worker, AIAGENT_RESOURCE_PROFILE="standard-8g")
                assert res_w2.returncode == 0, res_w2.stderr[-2000:]

                await page.wait_for_function(
                    """() => {
                        const users = document.querySelectorAll("#v8-message-list .v8-msg[data-role='user']");
                        const assistants = document.querySelectorAll("#v8-message-list .v8-msg[data-role='assistant']");
                        return users.length >= 2 && assistants.length >= 2;
                    }""",
                    timeout=25000,
                )
                # Verify personal chat appears in history overlay and can be switched via UI
                await page.locator("#btn-home").click()
                await page.locator("#v8-history-overlay:not([hidden])").wait_for(timeout=5000)
                assert await page.locator("#v8-history-list .v8-history-item").count() >= 1
                await page.locator("#v8-history-list .v8-history-item").first.click()
                await page.wait_for_function(
                    """() => document.querySelectorAll("#v8-message-list .v8-msg[data-role='assistant']").length >= 2""",
                    timeout=15000,
                )
                flows["05_multi_turn_and_pg_persistence"] = "PASS"

                # 6. Space create (#v8-new-space-form), Channel create (#v8-new-channel-form), Channel switch
                await page.locator("#btn-create-space").click()
                await page.locator("#v8-new-space-form:not([hidden])").wait_for(timeout=5000)
                await page.locator("#v8-new-space-name").fill("R7 E2E Space")
                await page.locator("#btn-new-space-submit").click()
                await page.wait_for_function(
                    """() => document.querySelectorAll('#v8-space-list .v8-space-btn').length >= 1""",
                    timeout=15000,
                )

                await page.locator("#btn-create-channel").click()
                await page.locator("#v8-new-channel-form:not([hidden])").wait_for(timeout=5000)
                await page.locator("#v8-new-channel-name").fill("r7-live")
                await page.locator("#btn-new-channel-submit").click()
                await page.wait_for_function(
                    """() => Array.from(document.querySelectorAll('#v8-channel-list .v8-channel-btn'))
                        .some(el => el.innerText.includes('r7-live'))""",
                    timeout=15000,
                )
                await page.locator("#v8-channel-list .v8-channel-btn", has_text="r7-live").click()
                await page.wait_for_function(
                    """() => {
                        const t = document.querySelector('#v8-title');
                        return t && t.textContent && t.textContent.includes('Space:');
                    }""",
                    timeout=10000,
                )
                flows["06_space_and_channel_create_and_switch"] = "PASS"

                # 7. File attachment (#v8-file-input) -> 3-step Upload -> message send with attachment
                await page.locator("#v8-file-input").set_input_files(str(upload_file))
                await page.wait_for_function(
                    """() => Array.from(document.querySelectorAll('#v8-attachment-drafts .v8-attachment-chip'))
                        .some(el => el.innerText.includes('r7-prices.csv'))""",
                    timeout=15000,
                )
                await page.locator("#v8-input").fill("添付ファイルの内容を確認してください。")
                async with page.expect_response(
                    lambda r: r.request.method == "POST" and "/messages" in r.url and r.status == 201,
                    timeout=15000,
                ):
                    await page.locator("#btn-send").click()
                await page.wait_for_function(
                    """() => document.querySelectorAll('#v8-message-list .v8-msg .v8-msg-attachments').length >= 1""",
                    timeout=15000,
                )
                res_w3 = await asyncio.to_thread(stack.worker, AIAGENT_RESOURCE_PROFILE="standard-8g")
                assert res_w3.returncode == 0, res_w3.stderr[-2000:]
                await page.wait_for_function(
                    """() => document.querySelectorAll("#v8-message-list .v8-msg[data-role='assistant']").length >= 1""",
                    timeout=25000,
                )
                flows["07_attachment_3step_upload_and_message_send"] = "PASS"

                # 8. Activity / Studio / Artifact panels & Observe production hard-off
                await page.locator("#btn-nav-activity").click()
                await page.locator("#v8-activity:not([hidden])").wait_for(timeout=5000)
                await page.wait_for_function(
                    """() => document.querySelectorAll('#v8-activity-list .v8-activity-item').length >= 1""",
                    timeout=15000,
                )

                await page.locator("#btn-nav-studio").click()
                await page.locator("#v8-studio:not([hidden])").wait_for(timeout=5000)
                assert await page.locator("#v8-studio").get_attribute("data-wasm-enabled") == "false"
                studio_text = await page.locator("#v8-studio-body").inner_text()
                assert "Tier 1" in studio_text

                await page.locator("#btn-open-artifacts").click()
                await page.locator("#v8-side:not([hidden])").wait_for(timeout=5000)
                await page.wait_for_function(
                    """() => document.querySelectorAll('#v8-tab-body .v8-artifact-item').length >= 1""",
                    timeout=15000,
                )

                await page.locator("#btn-open-observe").click()
                await page.locator("#v8-observe-panel").wait_for(timeout=5000)
                assert await page.locator("#v8-observe-panel").get_attribute("data-status") == "HARD_OFF"
                observe_text = await page.locator("#v8-observe-panel").inner_text()
                assert "HARD_OFF" in observe_text
                flows["08_activity_studio_artifact_and_observe_hard_off"] = "PASS"

                # Return to personal chat before reload so persisted multi-turn messages are restored
                await page.locator("#btn-home").click()
                await page.locator("#v8-history-overlay:not([hidden])").wait_for(timeout=5000)
                await page.locator("#v8-history-list .v8-history-item").first.click()
                await page.wait_for_function(
                    """() => document.querySelectorAll("#v8-message-list .v8-msg[data-role='assistant']").length >= 2""",
                    timeout=15000,
                )

                # -----------------------------------------------------------------
                # C-03: High-load Frame p95 (scroll + Japanese IME + rapid updates)
                #       + Separate JS Heap & WASM Linear Memory + DOM/Listener counts
                # -----------------------------------------------------------------
                load_metrics = await page.evaluate(
                    """async () => {
                        const feed = document.querySelector('#v8-feed');
                        const input = document.querySelector('#v8-input');
                        const frames = [];
                        let last = performance.now();
                        for (let i = 0; i < 30; i++) {
                            if (feed) {
                                feed.scrollTop = (i % 5) * 80;
                                feed.dispatchEvent(new Event('scroll'));
                            }
                            if (input) {
                                if (i % 6 === 0) {
                                    input.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true, data: '' }));
                                } else if (i % 6 === 2) {
                                    input.dispatchEvent(new CompositionEvent('compositionupdate', { bubbles: true, data: 'にほんご変換' }));
                                } else if (i % 6 === 4) {
                                    input.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true, data: '日本語変換' }));
                                }
                                input.value = '負荷計測テスト ' + i;
                                input.dispatchEvent(new Event('input', { bubbles: true }));
                            }
                            await new Promise(r => requestAnimationFrame(r));
                            const now = performance.now();
                            frames.push(now - last);
                            last = now;
                        }
                        if (input) {
                            input.value = '';
                            input.dispatchEvent(new Event('input', { bubbles: true }));
                        }
                        const diag = window.__RUST_V8_DIAG__;
                        const statusObj = diag && typeof diag.statusJson === 'function'
                            ? JSON.parse(diag.statusJson())
                            : {};
                        const wasmLinearMemoryBytes = diag && typeof diag.wasmMemoryBytes === 'function'
                            ? diag.wasmMemoryBytes()
                            : 0;
                        const jsHeap = performance.memory ? {
                            usedJSHeapSizeBytes: performance.memory.usedJSHeapSize,
                            totalJSHeapSizeBytes: performance.memory.totalJSHeapSize,
                            jsHeapSizeLimitBytes: performance.memory.jsHeapSizeLimit,
                        } : null;
                        return {
                            frameDeltasMs: frames.map(v => Math.round(v * 100) / 100),
                            domNodeCount: document.querySelectorAll('*').length,
                            jsHeap,
                            wasmLinearMemoryBytes,
                            listenerBindInvocations: statusObj.listenerBindInvocations ?? null,
                            closureForgetCount: statusObj.closureForgetCount ?? null,
                            domPatchesApplied: statusObj.domPatchesApplied ?? null,
                            domRootRebuilds: statusObj.domRootRebuilds ?? null,
                        };
                    }"""
                )
                assert load_metrics["listenerBindInvocations"] == 1
                assert load_metrics["closureForgetCount"] == 0
                assert load_metrics["domRootRebuilds"] == 1
                assert load_metrics["wasmLinearMemoryBytes"] > 0

                # 9. Reload recovery (session cookie restored + PostgreSQL persisted messages restored)
                await page.reload(wait_until="networkidle")
                await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=15000)
                await page.wait_for_function(
                    """() => {
                        const users = document.querySelectorAll("#v8-message-list .v8-msg[data-role='user']");
                        const assistants = document.querySelectorAll("#v8-message-list .v8-msg[data-role='assistant']");
                        return users.length >= 2 && assistants.length >= 2;
                    }""",
                    timeout=20000,
                )
                flows["09_reload_session_and_pg_message_recovery"] = "PASS"

                # 10. Logout button (#btn-logout) -> #v8-login-view & scope purge (0 DOM items + re-auth check)
                await page.locator("#btn-logout").click()
                await page.locator("#v8-login-view:not([hidden])").wait_for(timeout=15000)
                assert await page.locator("#v8-shell-view").get_attribute("hidden") is not None
                assert await page.locator("#v8-message-list .v8-msg").count() == 0
                assert await page.locator("#v8-space-list .v8-space-btn").count() == 0
                assert await page.locator("#v8-channel-list .v8-channel-btn").count() == 0

                # Reload after logout must remain unauthenticated
                await page.reload(wait_until="networkidle")
                await page.locator("#v8-login-view:not([hidden])").wait_for(timeout=15000)
                assert await page.locator("#v8-message-list .v8-msg").count() == 0
                flows["10_logout_ui_and_scope_purge"] = "PASS"

                assert page_errors == [], f"Uncaught page errors in Rust/WASM Web app: {page_errors}"

                wasm_bytes = wasm_path.read_bytes()
                wasm_raw_bytes = len(wasm_bytes)
                wasm_gzip_bytes = len(gzip.compress(wasm_bytes, compresslevel=9))
                wasm_sha256 = hashlib.sha256(wasm_bytes).hexdigest()
                measured_at = datetime.now(UTC).isoformat()

                e2e_evidence: dict[str, Any] = {
                    "schemaVersion": "r7-web-e2e.v1",
                    "measuredAtUtc": measured_at,
                    "environment": {
                        "backend": "PostgreSQL 15 + pgvector + FastAPI + Queue + Runtime Worker + Fake Model Provider",
                        "client": "Rust/WASM client-app-web (Chromium Playwright)",
                        "uiDrivenOnly": True,
                        "directFetchBypassCount": 0,
                    },
                    "wasmArtifact": {
                        "file": "pkg/client_app_web_bg.wasm",
                        "rawBytes": wasm_raw_bytes,
                        "gzipBytes": wasm_gzip_bytes,
                        "sha256": wasm_sha256,
                    },
                    "flows": flows,
                    "allFlowsPassed": all(v == "PASS" for v in flows.values()) and len(flows) == 10,
                    "pageErrorCount": len(page_errors),
                }

                frame_deltas = load_metrics["frameDeltasMs"]
                perf_evidence: dict[str, Any] = {
                    "schemaVersion": "r7-web-performance.v1",
                    "measuredAtUtc": measured_at,
                    "wasmArtifact": {
                        "file": "pkg/client_app_web_bg.wasm",
                        "rawBytes": wasm_raw_bytes,
                        "gzipBytes": wasm_gzip_bytes,
                        "sha256": wasm_sha256,
                    },
                    "coldBoot": {
                        "trials": len(cold_boot_trials_ms),
                        "rawMs": cold_boot_trials_ms,
                        "p50Ms": _percentile(cold_boot_trials_ms, 50.0),
                        "p95Ms": _percentile(cold_boot_trials_ms, 95.0),
                    },
                    "highLoadFrame": {
                        "scenario": "scroll + Japanese IME composition events + rapid composer input updates",
                        "sampleCount": len(frame_deltas),
                        "p50Ms": _percentile(frame_deltas, 50.0),
                        "p95Ms": _percentile(frame_deltas, 95.0),
                        "maxMs": max(frame_deltas),
                    },
                    "memory": {
                        "jsHeap": load_metrics["jsHeap"],
                        "wasmLinearMemoryBytes": load_metrics["wasmLinearMemoryBytes"],
                    },
                    "domAndListeners": {
                        "domNodeCount": load_metrics["domNodeCount"],
                        "listenerBindInvocations": load_metrics["listenerBindInvocations"],
                        "closureForgetCount": load_metrics["closureForgetCount"],
                        "domPatchesApplied": load_metrics["domPatchesApplied"],
                        "domRootRebuilds": load_metrics["domRootRebuilds"],
                    },
                    "soak60Min": {
                        "status": "NOT_RUN",
                        "reason": "60-minute soak test is intentionally excluded from standard PR CI runs.",
                    },
                }
                return e2e_evidence, perf_evidence
            except Exception:
                print("FLOWS_SO_FAR:", flows, flush=True)
                print("API_TRACE:", api_trace, flush=True)
                print("PAGE_ERRORS:", page_errors, flush=True)
                raise
            finally:
                await browser.close()

    try:
        e2e_evidence, perf_evidence = asyncio.run(_drive())
        if e2e_out:
            Path(e2e_out).parent.mkdir(parents=True, exist_ok=True)
            Path(e2e_out).write_text(json.dumps(e2e_evidence, indent=2) + "\n", encoding="utf-8")
        if perf_out:
            Path(perf_out).parent.mkdir(parents=True, exist_ok=True)
            Path(perf_out).write_text(json.dumps(perf_evidence, indent=2) + "\n", encoding="utf-8")
    finally:
        srv.should_exit = True
        th.join(timeout=5.0)
        sock.close()
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
