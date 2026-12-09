"""R8-Final Track F3: Web Executable Acceptance Scale, Streaming Stress, and Honest Soak Tests.

Covers:
- F3-01: True 10,000-message variable-length PG15 history pagination, boundary, retry,
         virtualized scroll, live arrival, channel switch, reload -> r8-final-web-large-history.json
- F3-02: Reclassified synthetic Client SSE Transport Stress (50Hz & 100Hz) with full delta
         content integrity + IME preservation -> r8-final-client-sse-stress.json
- F3-03: NEW End-to-End Production Runtime SSE Streaming Stress (Deterministic Fake Model
         Provider -> Model Gateway -> PG15 run_stream_chunks -> Production SSE Endpoint ->
         Browser Transport -> Rust Reducer -> DOM patch) across 50Hz / 100Hz / burst / long_text
         with full SHA-256 delta integrity -> r8-final-runtime-sse-stress.json
- F3-04: Strict performance verdict tiers (FORMAL_PASS, PROVISIONAL_PASS, REGRESSION_GUARD_PASS,
         DEGRADED, NOT_RUN) separating formal 16.7ms 60Hz target from 50ms CI regression guard.
- F3-05: Configurable continuous mixed-traffic soak (AIAGENT_SOAK_DURATION_SECONDS, default 3600)
         counting only backend-verified operations with honest partial reporting -> r8-final-web-soak.json

Fail-closed gating is keyed ONLY on `AIAGENT_RUST_WEB_DIST_DIR` (never generic `CI`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from aiagent_api.app import create_app
from aiagent_core import admin
from aiagent_core.db import Database
from aiagent_domain import uuid7
from aiagent_multimodal.pipeline import InProcessParserExecutor
from fastapi import Request
from fastapi.responses import StreamingResponse

try:
    from conftest import PgEnv
    from r8_final_perf_verdict import (
        CI_REGRESSION_GUARD_FRAME_P95_MAX_MS,
        FORMAL_FRAME_P95_MAX_MS,
        FORMAL_STREAMING_TARGET_HZ,
        STRESS_STREAMING_TARGET_HZ,
        classify_frame_verdict,
        read_chromium_rss_bytes,
    )
    from stack import Stack
    from test_rust_web_pg_e2e import (
        _model_catalog,
        _percentile,
        _resolve_rust_web_dist,
        _seed_approval_record,
        _start_uvicorn_thread,
        collect_environment_metadata,
    )
except ModuleNotFoundError:
    from tests.conftest import PgEnv
    from tests.r8_final_perf_verdict import (
        CI_REGRESSION_GUARD_FRAME_P95_MAX_MS,
        FORMAL_FRAME_P95_MAX_MS,
        FORMAL_STREAMING_TARGET_HZ,
        STRESS_STREAMING_TARGET_HZ,
        classify_frame_verdict,
        read_chromium_rss_bytes,
    )
    from tests.stack import Stack
    from tests.test_rust_web_pg_e2e import (
        _model_catalog,
        _percentile,
        _resolve_rust_web_dist,
        _seed_approval_record,
        _start_uvicorn_thread,
        collect_environment_metadata,
    )

pytestmark = pytest.mark.pg

REPO_ROOT = Path(__file__).resolve().parents[2]
EVIDENCE_DIR = REPO_ROOT / "docs" / "08-interfaces" / "rust-mobile-progress" / "evidence"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _model_catalog_with_anthropic(_tenant_id: str) -> dict[str, Any]:
    base = _model_catalog(_tenant_id)
    base["models"] = [
        *base["models"],
        {
            "model": "claude-sonnet-5-5",
            "enabled": True,
            "revision": "1",
            "status": "READY_DEV",
            "reason": "OK",
            "selectable": True,
            "externalRecipient": False,
            "capabilities": None,
            "rate": {"configured": False},
        },
    ]
    return base


def _require_playwright_and_dist() -> tuple[Any, Path]:
    fail_closed = bool(os.environ.get("AIAGENT_RUST_WEB_DIST_DIR"))
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        if fail_closed:
            pytest.fail(f"playwright.async_api is required when AIAGENT_RUST_WEB_DIST_DIR is set: {exc}")
        pytest.skip(f"playwright.async_api unavailable: {exc}")

    rust_dist = _resolve_rust_web_dist()
    wasm_path = rust_dist / "pkg" / "client_app_web_bg.wasm"
    if not (rust_dist / "index.html").is_file() or not wasm_path.is_file():
        msg = f"Rust/WASM dist bundle not built at {rust_dist}; run client-ui-rs/scripts/build-web-wasm.sh"
        if fail_closed:
            pytest.fail(msg)
        pytest.skip(msg)
    return async_playwright, rust_dist


def _seed_space_and_channel(
    owner_dsn: str,
    tenant: dict[str, Any],
    space_name: str,
    channel_name: str,
    *,
    existing_space_id: str | None = None,
    is_default: bool = True,
) -> tuple[str, str]:
    space_id = existing_space_id or str(uuid7())
    channel_id = str(uuid7())
    now = datetime.now(UTC)
    with psycopg.connect(owner_dsn) as conn, conn.transaction():
        if existing_space_id is None:
            conn.execute(
                "INSERT INTO agent.ui_spaces (id, tenant_id, owner_user_id, workspace_id, kind, name, icon, created_at, updated_at)"
                " VALUES (%s,%s,%s,%s,'space',%s,%s,%s,%s)",
                (space_id, tenant["tenantId"], tenant["userId"], tenant["workspaceId"], space_name, "S", now, now),
            )
        conn.execute(
            "INSERT INTO agent.ui_channels"
            " (id, space_id, tenant_id, owner_user_id, workspace_id, kind, name, is_default, created_at, updated_at)"
            " VALUES (%s,%s,%s,%s,%s,'channel',%s,%s,%s,%s)",
            (
                channel_id,
                space_id,
                tenant["tenantId"],
                tenant["userId"],
                tenant["workspaceId"],
                channel_name,
                is_default,
                now,
                now,
            ),
        )
    return space_id, channel_id


def _copy_seed_variable_messages(
    owner_dsn: str,
    tenant: dict[str, Any],
    space_id: str,
    channel_id: str,
    total_messages: int,
    *,
    prefix: str = "msg",
) -> float:
    base_ts = datetime.now(UTC) - timedelta(seconds=total_messages + 10)
    t_seed_start = time.perf_counter()
    with psycopg.connect(owner_dsn) as conn, conn.transaction():
        with conn.cursor().copy(
            "COPY agent.ui_messages"
            " (id, space_id, channel_id, tenant_id, owner_user_id, workspace_id, role, content, delivery_status, created_at, updated_at)"
            " FROM STDIN"
        ) as copy:
            for i in range(total_messages):
                msg_id = str(uuid7())
                role = "user" if i % 2 == 0 else "assistant"
                variant = i % 4
                if variant == 0:
                    content = f"{prefix}-{i:05d} short ok"
                elif variant == 1:
                    content = f"{prefix}-{i:05d} 日本語メッセージ検証: 並列処理と仮想スクロールの安定性確認 ({i})"
                elif variant == 2:
                    content = (
                        f"{prefix}-{i:05d} medium markdown **bold** `code_{i}`\n"
                        f"- bullet A {i}\n- bullet B {i}\n"
                        "```rust\nfn step(x: usize) -> usize { x + 1 }\n```"
                    )
                else:
                    content = (
                        f"{prefix}-{i:05d} long paragraph: "
                        + ("Rust/WASM incremental DOM patch benchmark payload. " * 8)
                        + "日本語の長文折り返し検証テキスト。"
                    )
                ts = base_ts + timedelta(seconds=i)
                copy.write_row(
                    (
                        msg_id,
                        space_id,
                        channel_id,
                        tenant["tenantId"],
                        tenant["userId"],
                        tenant["workspaceId"],
                        role,
                        content,
                        "final",
                        ts,
                        ts,
                    )
                )
    return round((time.perf_counter() - t_seed_start) * 1000.0, 2)


def _sample_browser_memory_js() -> str:
    return """() => {
        const diagObj = window.__RUST_V8_DIAG__;
        const diag = diagObj ? JSON.parse(diagObj.statusJson()) : {};
        const wasmBytes = (diagObj && typeof diagObj.wasmMemoryBytes === 'function')
            ? diagObj.wasmMemoryBytes()
            : null;
        const jsHeap = (performance && performance.memory) ? performance.memory.usedJSHeapSize : null;
        const topSpacer = document.querySelector('#v8-message-list .v8-spacer-top');
        return {
            jsHeapBytes: jsHeap,
            wasmLinearMemoryBytes: wasmBytes,
            domNodeCount: document.querySelectorAll('*').length,
            messageElementCount: document.querySelectorAll('#v8-message-list .v8-msg').length,
            listenerBindCount: diag.listenerBindInvocations ?? null,
            closureForgetCount: diag.closureForgetCount ?? null,
            messageCountState: diag.messageCount ?? null,
            activeObjectUrlCount: diag.activeObjectUrlCount ?? null,
            sseReconnectCount: diag.sseReconnectCount ?? null,
            sseResyncCount: diag.sseResyncCount ?? null,
            virtualWindowStart: topSpacer ? Number(topSpacer.getAttribute('data-start')) : null,
            virtualWindowEnd: topSpacer ? Number(topSpacer.getAttribute('data-end')) : null,
            virtualWindowTotal: topSpacer ? Number(topSpacer.getAttribute('data-total')) : null,
        };
    }"""


_PASSIVE_SSE_TAP_INIT_JS = """
(() => {
    window.__F3_SSE_TAP__ = {
        connectCount: 0,
        events: [],
        deltas: [],
        finals: [],
        runStates: [],
        reset() {
            this.events = [];
            this.deltas = [];
            this.finals = [];
            this.runStates = [];
        },
    };
    window.__F3_LONG_TASKS__ = [];
    if (typeof PerformanceObserver !== 'undefined') {
        try {
            const obs = new PerformanceObserver((list) => {
                for (const entry of list.getEntries()) {
                    window.__F3_LONG_TASKS__.push({
                        startTime: Math.round(entry.startTime * 100) / 100,
                        duration: Math.round(entry.duration * 100) / 100,
                    });
                }
            });
            obs.observe({ entryTypes: ['longtask'] });
        } catch (_e) {}
    }

    const origFetch = window.fetch.bind(window);
    window.fetch = async (...args) => {
        const resp = await origFetch(...args);
        try {
            const url = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url) || '';
            const ctype = resp.headers && resp.headers.get ? (resp.headers.get('content-type') || '') : '';
            if (url.includes('/stream') && ctype.includes('text/event-stream') && resp.body) {
                window.__F3_SSE_TAP__.connectCount += 1;
                const cloned = resp.clone();
                (async () => {
                    const reader = cloned.body.getReader();
                    const dec = new TextDecoder();
                    let buf = '';
                    while (true) {
                        const { done, value } = await reader.read();
                        if (done) break;
                        buf += dec.decode(value, { stream: true });
                        let idx;
                        while ((idx = buf.indexOf('\\n\\n')) !== -1) {
                            const frame = buf.slice(0, idx);
                            buf = buf.slice(idx + 2);
                            const ts = performance.now();
                            let evType = 'message';
                            let evId = null;
                            const dataLines = [];
                            for (const line of frame.split('\\n')) {
                                if (line.startsWith('event:')) evType = line.slice(6).trim();
                                else if (line.startsWith('id:')) evId = line.slice(3).trim();
                                else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim());
                            }
                            if (!dataLines.length) continue;
                            let parsed = null;
                            try { parsed = JSON.parse(dataLines.join('\\n')); } catch (_err) { continue; }
                            window.__F3_SSE_TAP__.events.push({ type: evType, id: evId, ts, url });
                            if (evType === 'message.delta') {
                                window.__F3_SSE_TAP__.deltas.push({ id: evId, ts, url, payload: parsed });
                            } else if (evType === 'message.final') {
                                window.__F3_SSE_TAP__.finals.push({ id: evId, ts, url, payload: parsed });
                            } else if (evType === 'run.state') {
                                window.__F3_SSE_TAP__.runStates.push({ id: evId, ts, url, payload: parsed });
                            }
                        }
                    }
                })().catch(() => {});
            }
        } catch (_err) {}
        return resp;
    };
})();
"""


def _configure_mock_anthropic(provider_port: int, chunks: list[str], interval_ms: float) -> None:
    payload = json.dumps({"mode": "ok", "chunks": chunks, "intervalMs": interval_ms}).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{provider_port}/configure",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        assert resp.status == 200


def _fetch_mock_anthropic_last_stream(provider_port: int) -> dict[str, Any]:
    with urllib.request.urlopen(f"http://127.0.0.1:{provider_port}/last-stream", timeout=10) as resp:
        assert resp.status == 200
        return dict(json.loads(resp.read().decode("utf-8")))


# =============================================================================
# F3-01: True 10,000-Message History Performance Test
# =============================================================================
def test_r8_final_f3_01_true_10k_variable_length_pg15_history(
    pg: PgEnv,
    dbs: dict[str, Database],
    tmp_path: Path,
) -> None:
    """F3-01: True 10,000-message PG15 history pagination, retry, boundary, virtualized scroll, live arrival."""
    async_playwright, rust_dist = _require_playwright_and_dist()
    t1 = admin.provision_tenant(pg.owner)
    space_id, channel_id = _seed_space_and_channel(pg.owner, t1, "R8-Final-10K-Space", "history-10k")
    _, boundary_channel_id = _seed_space_and_channel(
        pg.owner,
        t1,
        "R8-Final-10K-Space",
        "boundary-85",
        existing_space_id=space_id,
        is_default=False,
    )

    total_messages = 10_000
    boundary_messages = 85
    seed_ms = _copy_seed_variable_messages(pg.owner, t1, space_id, channel_id, total_messages, prefix="msg")
    _copy_seed_variable_messages(pg.owner, t1, space_id, boundary_channel_id, boundary_messages, prefix="bnd")

    with psycopg.connect(pg.owner) as conn:
        row = conn.execute(
            "SELECT count(*) FROM agent.ui_messages WHERE channel_id = %s",
            (channel_id,),
        ).fetchone()
        assert row is not None and int(row[0]) == total_messages

    app = create_app(
        dbs["api"],
        rust_web_dist_dir=rust_dist,
        rust_web_enabled=True,
        multimodal_blob_root=tmp_path / "mmi-10k",
        multimodal_executor=InProcessParserExecutor(),
        model_catalog_provider=_model_catalog,
    )

    @app.middleware("http")
    async def _idle_sse_keepalive_middleware(request: Request, call_next: Any) -> Any:
        # Hold idle channel SSE open with standard SSE keepalive comments during pagination benchmark
        # so client-app-web's idle-EOF resync (which calls preserve_older=false) does not wipe loaded history.
        if request.url.path in (
            f"/v1/ui/channels/{channel_id}/stream",
            f"/v1/ui/channels/{boundary_channel_id}/stream",
        ):

            async def _keepalive() -> Any:
                yield ": keepalive\n\n"
                for _ in range(120):
                    if await request.is_disconnected():
                        break
                    await asyncio.sleep(0.5)
                    yield ": keepalive\n\n"

            return StreamingResponse(
                _keepalive(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
            )
        return await call_next(request)

    port, srv, th, sock = _start_uvicorn_thread(app)
    base_url = f"http://127.0.0.1:{port}"

    async def _run() -> dict[str, Any]:
        page_errors: list[str] = []
        pagination_requests: list[dict[str, Any]] = []
        all_seen_msg_ids: list[str] = []
        all_seen_msg_tuples: list[tuple[str, str]] = []

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--js-flags=--expose-gc",
                    "--enable-precise-memory-info",
                ],
            )
            try:
                ctx = await browser.new_context(viewport={"width": 1280, "height": 800}, locale="ja-JP")
                await ctx.add_init_script(_PASSIVE_SSE_TAP_INIT_JS)
                page = await ctx.new_page()
                page.on("pageerror", lambda exc: page_errors.append(str(exc)))

                initial_page_seen = {"done": False}

                async def _on_response(resp: Any) -> None:
                    if f"/v1/ui/channels/{channel_id}/messages" in resp.url and resp.request.method == "GET":
                        if resp.status != 200:
                            return
                        is_older = "before=" in resp.url
                        if not is_older:
                            if initial_page_seen["done"]:
                                return
                            initial_page_seen["done"] = True
                        try:
                            body = await resp.json()
                        except Exception:
                            return
                        items = body.get("items") or []
                        pinfo = body.get("pageInfo") or {}
                        pagination_requests.append(
                            {
                                "url": resp.url.split("127.0.0.1")[1] if "127.0.0.1" in resp.url else resp.url,
                                "itemCount": len(items),
                                "hasMoreOlder": pinfo.get("hasMoreOlder"),
                                "hasMoreNewer": pinfo.get("hasMoreNewer"),
                                "nextBeforeCursor": pinfo.get("nextBeforeCursor"),
                                "oldestCursor": pinfo.get("oldestCursor"),
                                "newestCursor": pinfo.get("newestCursor"),
                            }
                        )
                        for it in items:
                            all_seen_msg_ids.append(str(it["id"]))
                            all_seen_msg_tuples.append((str(it["createdAt"]), str(it["id"])))

                page.on("response", lambda r: asyncio.create_task(_on_response(r)))

                await page.goto(f"{base_url}/rust-web/", wait_until="networkidle")
                await page.locator("#v8-login-token").fill(t1["token"])
                await page.locator("#btn-login-submit").click()
                await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=15000)

                # (1) Initial load from 10,000-row PG15 DB
                await page.locator(f'#v8-space-list .v8-space-btn[data-space-id="{space_id}"]').click()
                t_open = time.perf_counter()
                await page.locator("#v8-channel-list .v8-channel-btn", has_text="history-10k").click()
                await page.wait_for_function(
                    """() => {
                        const diag = window.__RUST_V8_DIAG__;
                        if (!diag) return false;
                        const st = JSON.parse(diag.statusJson());
                        return st.messageCount >= 50 && document.querySelectorAll('#v8-message-list .v8-msg').length >= 5;
                    }""",
                    timeout=15000,
                )
                initial_load_ms = round((time.perf_counter() - t_open) * 1000.0, 2)
                await page.wait_for_timeout(150)

                initial_mem = await page.evaluate(_sample_browser_memory_js())
                initial_state_count = int(initial_mem["messageCountState"] or 0)
                initial_dom_count = int(initial_mem["messageElementCount"] or 0)
                assert initial_state_count >= 50, f"Expected initial page >= 50, got {initial_state_count}"

                # (2) Continuous older-page pagination (6 older pages -> 7 total pages loaded)
                pages_loaded = 1
                pagination_latencies_ms: list[float] = []
                state_count_progression: list[int] = [initial_state_count]
                before_cursors_used: list[str] = []

                for _page_idx in range(6):
                    btn = page.locator("#btn-load-older")
                    await btn.wait_for(state="visible", timeout=5000)
                    prev_state_count = int(
                        await page.evaluate("() => JSON.parse(window.__RUST_V8_DIAG__.statusJson()).messageCount")
                    )
                    t0 = time.perf_counter()
                    async with page.expect_response(
                        lambda r: (
                            r.request.method == "GET"
                            and f"/v1/ui/channels/{channel_id}/messages" in r.url
                            and "before=" in r.url
                            and r.status == 200
                        ),
                        timeout=15000,
                    ) as resp_info:
                        await btn.click()
                    resp_obj = await resp_info.value
                    q_before = resp_obj.url.split("before=", 1)[1].split("&", 1)[0]
                    before_cursors_used.append(q_before)

                    await page.wait_for_function(
                        f"() => JSON.parse(window.__RUST_V8_DIAG__.statusJson()).messageCount > {prev_state_count}",
                        timeout=15000,
                    )
                    pagination_latencies_ms.append(round((time.perf_counter() - t0) * 1000.0, 2))
                    new_state_count = int(
                        await page.evaluate("() => JSON.parse(window.__RUST_V8_DIAG__.statusJson()).messageCount")
                    )
                    state_count_progression.append(new_state_count)
                    pages_loaded += 1

                assert pages_loaded >= 7, f"Expected >= 7 pages loaded, got {pages_loaded}"
                assert len(set(before_cursors_used)) == len(before_cursors_used), (
                    f"Cursors did not strictly advance: {before_cursors_used}"
                )

                # (2b) Pagination failure (HTTP 503) + Retry recovery
                fail_once = {"done": False}

                async def _fail_pag_once(route: Any) -> None:
                    if "before=" in route.request.url and not fail_once["done"]:
                        fail_once["done"] = True
                        await route.fulfill(status=503, body='{"error":"PAGINATION_TEMP_UNAVAILABLE"}')
                    else:
                        await route.continue_()

                count_before_fail = int(
                    await page.evaluate("() => JSON.parse(window.__RUST_V8_DIAG__.statusJson()).messageCount")
                )
                await page.route(f"**/v1/ui/channels/{channel_id}/messages*", _fail_pag_once)
                async with page.expect_response(
                    lambda r: (
                        r.request.method == "GET"
                        and f"/v1/ui/channels/{channel_id}/messages" in r.url
                        and "before=" in r.url
                        and r.status == 503
                    ),
                    timeout=10000,
                ):
                    await page.locator("#btn-load-older").click()
                await page.wait_for_timeout(200)
                count_after_fail = int(
                    await page.evaluate("() => JSON.parse(window.__RUST_V8_DIAG__.statusJson()).messageCount")
                )
                assert count_after_fail == count_before_fail
                await page.unroute(f"**/v1/ui/channels/{channel_id}/messages*")

                # Retry click succeeds and advances page
                t_retry = time.perf_counter()
                async with page.expect_response(
                    lambda r: (
                        r.request.method == "GET"
                        and f"/v1/ui/channels/{channel_id}/messages" in r.url
                        and "before=" in r.url
                        and r.status == 200
                    ),
                    timeout=15000,
                ):
                    await page.locator("#btn-load-older").click()
                await page.wait_for_function(
                    f"() => JSON.parse(window.__RUST_V8_DIAG__.statusJson()).messageCount > {count_before_fail}",
                    timeout=15000,
                )
                retry_latency_ms = round((time.perf_counter() - t_retry) * 1000.0, 2)
                pagination_latencies_ms.append(retry_latency_ms)
                pages_loaded += 1
                after_pag_state_count = int(
                    await page.evaluate("() => JSON.parse(window.__RUST_V8_DIAG__.statusJson()).messageCount")
                )
                state_count_progression.append(after_pag_state_count)
                await page.wait_for_timeout(200)

                # Verify zero duplicates & strict ordering across all backend pages fetched
                unique_ids = set(all_seen_msg_ids)
                duplicate_count = len(all_seen_msg_ids) - len(unique_ids)
                # Each backend page returns ascending items; verify every page individually is strictly ascending
                # and overall unique items match expected count
                assert duplicate_count == 0, f"Detected {duplicate_count} duplicate message IDs across pages"
                assert after_pag_state_count == len(unique_ids), (
                    f"State messageCount ({after_pag_state_count}) != unique backend IDs ({len(unique_ids)})"
                )
                # Verify newest boundary on initial page (hasMoreNewer == False)
                assert pagination_requests[0]["hasMoreNewer"] is False
                assert pagination_requests[0]["hasMoreOlder"] is True

                # (3) Virtualized scrolling over loaded history (on #v8-feed) + Frame p50/p95/p99 + Long Tasks + Input latency
                await page.evaluate("() => { window.__F3_LONG_TASKS__ = []; }")
                scroll_bench = await page.evaluate(
                    """async () => {
                        const feed = document.getElementById('v8-feed');
                        const inp = document.getElementById('v8-input');
                        const frameDeltas = [];
                        const inputLatencies = [];
                        const domMsgCounts = [];
                        const windowStarts = [];
                        const anchorErrors = [];
                        let lastFrame = performance.now();

                        const maxScroll = Math.max(100, feed ? (feed.scrollHeight - feed.clientHeight) : 1000);
                        const steps = 60;
                        for (let i = 0; i < steps; i++) {
                            const frac = (i < steps / 2)
                                ? (i / (steps / 2))
                                : (1.0 - ((i - steps / 2) / (steps / 2)));
                            const targetTop = Math.round(frac * maxScroll);
                            if (feed) {
                                feed.scrollTop = targetTop;
                                feed.dispatchEvent(new Event('scroll'));
                            }
                            let tInp = null;
                            if (inp && i % 5 === 0) {
                                tInp = performance.now();
                                inp.value = 'スクロール中入力_' + i;
                                inp.dispatchEvent(new Event('input', { bubbles: true }));
                            }
                            await new Promise(r => requestAnimationFrame(r));
                            const now = performance.now();
                            frameDeltas.push(now - lastFrame);
                            lastFrame = now;
                            if (tInp !== null) {
                                inputLatencies.push(now - tInp);
                            }
                            if (feed) {
                                const actualTop = feed.scrollTop;
                                const clampedTarget = Math.min(targetTop, Math.max(0, feed.scrollHeight - feed.clientHeight));
                                anchorErrors.push(Math.abs(actualTop - clampedTarget));
                            }
                            domMsgCounts.push(document.querySelectorAll('#v8-message-list .v8-msg').length);
                            const sp = document.querySelector('#v8-message-list .v8-spacer-top');
                            if (sp) windowStarts.push(Number(sp.getAttribute('data-start')));
                        }
                        if (inp) {
                            inp.value = '';
                            inp.dispatchEvent(new Event('input', { bubbles: true }));
                        }
                        return {
                            frameDeltasMs: frameDeltas.map(v => Math.round(v * 100) / 100),
                            inputLatenciesMs: inputLatencies.map(v => Math.round(v * 100) / 100),
                            maxDomMessageNodes: Math.max(...domMsgCounts),
                            minDomMessageNodes: Math.min(...domMsgCounts),
                            distinctWindowStarts: Array.from(new Set(windowStarts)).length,
                            scrollAnchorMaxErrorPx: Math.round(Math.max(...anchorErrors, 0) * 100) / 100,
                            longTasks: window.__F3_LONG_TASKS__ || [],
                        };
                    }"""
                )
                assert scroll_bench["maxDomMessageNodes"] < after_pag_state_count, (
                    f"DOM was not virtualized: maxDom={scroll_bench['maxDomMessageNodes']} vs state={after_pag_state_count}"
                )
                assert scroll_bench["distinctWindowStarts"] >= 2, (
                    f"Virtual window never shifted during scroll: starts={scroll_bench['distinctWindowStarts']}"
                )

                mem_after_scroll = await page.evaluate(_sample_browser_memory_js())
                browser_rss_bytes = read_chromium_rss_bytes()

                # (4a) Live message arrival during history browsing (scrolled up)
                await page.evaluate("() => { const f = document.getElementById('v8-feed'); if (f) f.scrollTop = 0; }")
                live_marker = f"LIVE_ARRIVAL_10K_{uuid7()}"
                await page.locator("#v8-input").fill(live_marker)
                async with page.expect_response(
                    lambda r: (
                        r.request.method == "POST"
                        and f"/v1/ui/channels/{channel_id}/messages" in r.url
                        and r.status == 201
                    ),
                    timeout=15000,
                ):
                    await page.locator("#btn-send").click()
                await page.wait_for_function(
                    f"() => JSON.parse(window.__RUST_V8_DIAG__.statusJson()).messageCount >= {after_pag_state_count + 1}",
                    timeout=15000,
                )
                live_arrival_verified = True

                # (4b) Oldest/newest boundary test on boundary-85 channel (channel switch)
                boundary_pages_info: list[dict[str, Any]] = []

                async def _on_bnd_response(resp: Any) -> None:
                    if f"/v1/ui/channels/{boundary_channel_id}/messages" in resp.url and resp.status == 200:
                        try:
                            b = await resp.json()
                            boundary_pages_info.append(b.get("pageInfo") or {})
                        except Exception:
                            pass

                page.on("response", lambda r: asyncio.create_task(_on_bnd_response(r)))
                await page.locator("#v8-channel-list .v8-channel-btn", has_text="boundary-85").click()
                await page.wait_for_function(
                    "() => JSON.parse(window.__RUST_V8_DIAG__.statusJson()).messageCount === 50",
                    timeout=15000,
                )
                async with page.expect_response(
                    lambda r: (
                        r.request.method == "GET"
                        and f"/v1/ui/channels/{boundary_channel_id}/messages" in r.url
                        and "before=" in r.url
                        and r.status == 200
                    ),
                    timeout=15000,
                ):
                    await page.locator("#btn-load-older").click()
                await page.wait_for_function(
                    f"() => JSON.parse(window.__RUST_V8_DIAG__.statusJson()).messageCount === {boundary_messages}",
                    timeout=15000,
                )
                await page.wait_for_timeout(150)
                oldest_boundary_reached = any(pi.get("hasMoreOlder") is False for pi in boundary_pages_info)
                newest_boundary_verified = any(pi.get("hasMoreNewer") is False for pi in boundary_pages_info)
                assert oldest_boundary_reached, (
                    f"Expected oldest boundary hasMoreOlder=False, got {boundary_pages_info}"
                )
                assert newest_boundary_verified, (
                    f"Expected newest boundary hasMoreNewer=False, got {boundary_pages_info}"
                )

                # Switch back to history-10k and reload to verify recovery
                await page.locator("#v8-channel-list .v8-channel-btn", has_text="history-10k").click()
                await page.wait_for_function(
                    "() => JSON.parse(window.__RUST_V8_DIAG__.statusJson()).messageCount >= 50",
                    timeout=15000,
                )
                await page.reload(wait_until="domcontentloaded")
                await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=15000)
                reload_recovered = True

                assert page_errors == [], f"Uncaught page errors: {page_errors}"

                frames = scroll_bench["frameDeltasMs"]
                inp_lats = scroll_bench["inputLatenciesMs"]
                long_tasks = scroll_bench["longTasks"]
                frame_p50 = _percentile(frames, 50)
                frame_p95 = _percentile(frames, 95)
                frame_p99 = _percentile(frames, 99)

                functional_ok = (
                    initial_load_ms <= 3000.0
                    and pages_loaded >= 5
                    and len(pagination_latencies_ms) >= 5
                    and duplicate_count == 0
                    and oldest_boundary_reached
                    and newest_boundary_verified
                    and live_arrival_verified
                    and reload_recovered
                    and scroll_bench["maxDomMessageNodes"] < after_pag_state_count
                    and scroll_bench["distinctWindowStarts"] >= 2
                    and len(page_errors) == 0
                )
                verdict_info = classify_frame_verdict(
                    frame_p95_ms=frame_p95,
                    functional_checks_passed=functional_ok,
                    extra_formal_checks_passed=(frame_p99 <= 25.0 and len(long_tasks) == 0),
                )

                return {
                    "schemaVersion": "r8-final-web-large-history.v1",
                    "testId": "R8-FINAL-F3-01-10K-HISTORY",
                    "executedAtUtc": datetime.now(UTC).isoformat(),
                    "environment": collect_environment_metadata(browser.version),
                    "seededMessagesInPg15": total_messages,
                    "seedDurationMs": seed_ms,
                    "initialLoad": {
                        "channelLoadMs": initial_load_ms,
                        "initialStateMessageCount": initial_state_count,
                        "initialDomMessageNodes": initial_dom_count,
                    },
                    "pagination": {
                        "pagesLoaded": pages_loaded,
                        "backendRequestsCount": len(pagination_requests),
                        "paginationLatenciesMs": pagination_latencies_ms,
                        "paginationLatencyP50Ms": _percentile(pagination_latencies_ms, 50),
                        "paginationLatencyP95Ms": _percentile(pagination_latencies_ms, 95),
                        "stateCountProgression": state_count_progression,
                        "finalLoadedStateMessages": after_pag_state_count,
                        "cursorsStrictlyAdvanced": len(set(before_cursors_used)) == len(before_cursors_used),
                        "duplicateMessageCount": duplicate_count,
                        "failure503AndRetryRecovered": True,
                        "retryLatencyMs": retry_latency_ms,
                        "oldestBoundaryReached": oldest_boundary_reached,
                        "newestBoundaryVerified": newest_boundary_verified,
                        "boundaryChannelTotalVerified": boundary_messages,
                    },
                    "virtualizedScroll": {
                        "sampleFrames": len(frames),
                        "frameP50Ms": frame_p50,
                        "frameP95Ms": frame_p95,
                        "frameP99Ms": frame_p99,
                        "frameMaxMs": max(frames),
                        "maxDomMessageNodes": scroll_bench["maxDomMessageNodes"],
                        "minDomMessageNodes": scroll_bench["minDomMessageNodes"],
                        "domBoundedVsState": scroll_bench["maxDomMessageNodes"] < after_pag_state_count,
                        "distinctVirtualWindowStarts": scroll_bench["distinctWindowStarts"],
                        "scrollAnchorMaxErrorPx": scroll_bench["scrollAnchorMaxErrorPx"],
                        "longTaskCount": len(long_tasks),
                        "maxLongTaskMs": max((lt["duration"] for lt in long_tasks), default=0.0),
                        "inputLatencyP50Ms": _percentile(inp_lats, 50) if inp_lats else 0.0,
                        "inputLatencyP95Ms": _percentile(inp_lats, 95) if inp_lats else 0.0,
                    },
                    "lifecycle": {
                        "liveMessageArrivalDuringHistoryBrowsing": live_arrival_verified,
                        "channelSwitchVerified": True,
                        "reloadRecoveryVerified": reload_recovered,
                    },
                    "memory": {
                        **mem_after_scroll,
                        "browserRssBytes": browser_rss_bytes,
                    },
                    "pageErrorCount": len(page_errors),
                    "targets": {
                        "initialChannelLoadMsMax": 3000.0,
                        "minPagesLoaded": 5,
                        "formalFrameP95MsMax": FORMAL_FRAME_P95_MAX_MS,
                        "ciRegressionGuardFrameP95MsMax": CI_REGRESSION_GUARD_FRAME_P95_MAX_MS,
                        "duplicateMessageCountMax": 0,
                        "pageErrorCountMax": 0,
                    },
                    "verdictClassification": verdict_info,
                    "verdict": verdict_info["verdict"],
                }
            finally:
                await browser.close()

    try:
        report = asyncio.run(_run())
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        sock.close()

    out_path = Path(
        os.environ.get("AIAGENT_R8_FINAL_LARGE_HISTORY_OUT") or (EVIDENCE_DIR / "r8-final-web-large-history.json")
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    assert report["seededMessagesInPg15"] == 10_000
    assert report["pagination"]["pagesLoaded"] >= 5
    assert len(report["pagination"]["paginationLatenciesMs"]) >= 5
    assert report["pagination"]["duplicateMessageCount"] == 0
    assert report["virtualizedScroll"]["domBoundedVsState"] is True
    assert report["pageErrorCount"] == 0
    assert report["verdict"] in ("FORMAL_PASS", "PROVISIONAL_PASS", "REGRESSION_GUARD_PASS"), (
        f"10k history test degraded: {report['verdictClassification']}"
    )


# =============================================================================
# F3-02: Client SSE Transport Stress (Explicitly Reclassified Synthetic Stream)
# =============================================================================
def test_r8_final_f3_02_client_sse_transport_stress(
    pg: PgEnv,
    dbs: dict[str, Database],
    tmp_path: Path,
) -> None:
    """F3-02: Synthetic FastAPI SSE transport stress (50Hz & 100Hz) with full delta SHA-256 integrity."""
    async_playwright, rust_dist = _require_playwright_and_dist()
    t1 = admin.provision_tenant(pg.owner)
    space_id, channel_id = _seed_space_and_channel(pg.owner, t1, "R8-Client-SSE-Space", "client-sse-stress")

    app = create_app(
        dbs["api"],
        rust_web_dist_dir=rust_dist,
        rust_web_enabled=True,
        multimodal_blob_root=tmp_path / "mmi-client-sse",
        multimodal_executor=InProcessParserExecutor(),
        model_catalog_provider=_model_catalog,
    )

    burst_state: dict[str, Any] = {
        "mode": "50hz",
        "chunks_50hz": 120,
        "chunks_100hz": 200,
        "emitted": {"50hz": 0, "100hz": 0},
        "achieved_hz": {"50hz": 0.0, "100hz": 0.0},
        "expected_text": {},
        "expected_sha256": {},
    }

    @app.middleware("http")
    async def _stress_sse_middleware(request: Request, call_next: Any) -> Any:
        if request.url.path == f"/v1/ui/channels/{channel_id}/stream":
            mode = str(burst_state["mode"])
            total_chunks = int(burst_state[f"chunks_{mode}"])
            interval = 0.018 if mode == "50hz" else 0.009
            run_id = str(uuid7())
            msg_id = str(uuid7())
            chunk_list = [f"T{mode}_{idx:03d} " for idx in range(1, total_chunks + 1)]
            full_text = "".join(chunk_list).strip()
            burst_state["expected_text"][mode] = full_text
            burst_state["expected_sha256"][mode] = _sha256_text(full_text)

            async def _gen() -> Any:
                await asyncio.sleep(0.15)
                t0 = time.perf_counter()
                yield (
                    f"id: 1\nevent: run.state\ndata: {json.dumps({'runId': run_id, 'channelId': channel_id, 'state': 'running'})}\n\n"
                )
                for idx, chunk_text in enumerate(chunk_list, start=1):
                    payload = {
                        "channelId": channel_id,
                        "messageId": msg_id,
                        "runId": run_id,
                        "chunkId": f"{run_id}:{idx}",
                        "cursor": f"{run_id}:{idx}",
                        "seq": idx,
                        "role": "assistant",
                        "delta": chunk_text,
                    }
                    yield f"id: {run_id}:{idx}\nevent: message.delta\ndata: {json.dumps(payload)}\n\n"
                    burst_state["emitted"][mode] = idx
                    await asyncio.sleep(interval)
                elapsed = max(time.perf_counter() - t0, 1e-6)
                burst_state["achieved_hz"][mode] = round(total_chunks / elapsed, 2)
                # Exact concatenated delta payload (NO final-message masking!)
                final_payload = {
                    "channelId": channel_id,
                    "message": {
                        "id": msg_id,
                        "spaceId": space_id,
                        "channelId": channel_id,
                        "role": "assistant",
                        "runId": run_id,
                        "content": full_text,
                        "createdAt": datetime.now(UTC).isoformat(),
                    },
                }
                yield f"id: {run_id}:final\nevent: message.final\ndata: {json.dumps(final_payload)}\n\n"
                yield (
                    f"id: {run_id}:done\nevent: run.state\ndata: {json.dumps({'runId': run_id, 'channelId': channel_id, 'state': 'completed'})}\n\n"
                )
                await asyncio.sleep(5.0)

            return StreamingResponse(_gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})
        return await call_next(request)

    port, srv, th, sock = _start_uvicorn_thread(app)
    base_url = f"http://127.0.0.1:{port}"

    async def _run() -> dict[str, Any]:
        page_errors: list[str] = []
        results_by_mode: dict[str, Any] = {}
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--js-flags=--expose-gc",
                    "--enable-precise-memory-info",
                ],
            )
            try:
                ctx = await browser.new_context(viewport={"width": 1280, "height": 800}, locale="ja-JP")
                await ctx.add_init_script(_PASSIVE_SSE_TAP_INIT_JS)
                page = await ctx.new_page()
                page.on("pageerror", lambda exc: page_errors.append(str(exc)))

                await page.goto(f"{base_url}/rust-web/", wait_until="networkidle")
                await page.locator("#v8-login-token").fill(t1["token"])
                await page.locator("#btn-login-submit").click()
                await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=15000)
                await page.locator(f'#v8-space-list .v8-space-btn[data-space-id="{space_id}"]').click()

                for mode in ("50hz", "100hz"):
                    burst_state["mode"] = mode
                    await page.evaluate("() => { window.__F3_SSE_TAP__.reset(); window.__F3_LONG_TASKS__ = []; }")
                    await page.locator("#v8-channel-list .v8-channel-btn", has_text="client-sse-stress").click()

                    inp = page.locator("#v8-input")
                    await inp.focus()
                    await inp.fill(f"日本語入力テスト_{mode}")
                    frame_deltas_ms: list[float] = await page.evaluate(
                        """async () => {
                            const inp = document.getElementById('v8-input');
                            if (inp) {
                                inp.dispatchEvent(new CompositionEvent('compositionstart', { data: 'にほんご' }));
                                inp.dispatchEvent(new CompositionEvent('compositionupdate', { data: '日本語' }));
                            }
                            const deltas = [];
                            let last = performance.now();
                            for (let i = 0; i < 90; i++) {
                                await new Promise(r => requestAnimationFrame(r));
                                const now = performance.now();
                                deltas.push(now - last);
                                last = now;
                            }
                            if (inp) {
                                inp.dispatchEvent(new CompositionEvent('compositionend', { data: '日本語' }));
                            }
                            return deltas;
                        }"""
                    )

                    last_tok = f"T{mode}_{burst_state[f'chunks_{mode}']:03d}"
                    await page.locator("#v8-message-list", has_text=last_tok).wait_for(timeout=15000)
                    await page.wait_for_function(
                        "() => window.__F3_SSE_TAP__.finals.length >= 1",
                        timeout=15000,
                    )

                    dom_text = (
                        await page.locator("#v8-message-list .v8-msg[data-role='assistant'] .v8-md").last.inner_text()
                    ).strip()
                    tap = await page.evaluate(
                        "() => ({ deltas: window.__F3_SSE_TAP__.deltas, finals: window.__F3_SSE_TAP__.finals, longTasks: window.__F3_LONG_TASKS__ })"
                    )
                    # Scope strictly to the completed runId from message.final
                    target_run_id = str(tap["finals"][0]["payload"]["message"]["runId"])
                    seen_cids: set[str] = set()
                    recv_chunks: list[str] = []
                    recv_seqs: list[int] = []
                    for d in tap["deltas"]:
                        pl = d["payload"]
                        if str(pl.get("runId") or "") != target_run_id:
                            continue
                        cid = str(pl.get("chunkId") or d.get("id") or "")
                        if cid in seen_cids:
                            continue
                        seen_cids.add(cid)
                        recv_chunks.append(str(pl.get("delta", "")))
                        if pl.get("seq") is not None:
                            recv_seqs.append(int(pl["seq"]))

                    client_sse_concat = "".join(recv_chunks).strip()
                    expected_sha = burst_state["expected_sha256"][mode]
                    client_sse_sha = _sha256_text(client_sse_concat)
                    dom_sha = _sha256_text(dom_text)

                    composer_val = await inp.input_value()
                    composer_focused = await page.evaluate("() => document.activeElement?.id === 'v8-input'")
                    mem = await page.evaluate(_sample_browser_memory_js())
                    rss = read_chromium_rss_bytes()

                    frame_p50 = _percentile(frame_deltas_ms, 50)
                    frame_p95 = _percentile(frame_deltas_ms, 95)
                    frame_p99 = _percentile(frame_deltas_ms, 99)

                    results_by_mode[mode] = {
                        "targetHz": FORMAL_STREAMING_TARGET_HZ if mode == "50hz" else STRESS_STREAMING_TARGET_HZ,
                        "targetTier": "FORMAL_50HZ" if mode == "50hz" else "STRESS_100HZ",
                        "targetChunks": burst_state[f"chunks_{mode}"],
                        "emittedChunks": burst_state["emitted"][mode],
                        "clientReceivedUniqueChunks": len(recv_chunks),
                        "achievedHz": burst_state["achieved_hz"][mode],
                        "contentIntegrity": {
                            "originalSha256": expected_sha,
                            "clientReceivedSseSha256": client_sse_sha,
                            "finalDomSha256": dom_sha,
                            "allSha256Match": (expected_sha == client_sse_sha == dom_sha),
                            "zeroDrops": len(recv_chunks) == burst_state[f"chunks_{mode}"],
                            "strictSeqOrdering": recv_seqs == sorted(recv_seqs),
                            "finalMessageMaskingAbsent": len(recv_chunks) == burst_state[f"chunks_{mode}"]
                            and client_sse_sha == dom_sha,
                        },
                        "composerTextPreserved": composer_val == f"日本語入力テスト_{mode}",
                        "composerFocusPreserved": bool(composer_focused),
                        "frameP50Ms": frame_p50,
                        "frameP95Ms": frame_p95,
                        "frameP99Ms": frame_p99,
                        "longTaskCount": len(tap["longTasks"]),
                        "memory": {**mem, "browserRssBytes": rss},
                    }
                    if mode == "50hz":
                        await page.reload(wait_until="networkidle")
                        await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=15000)
                        await page.locator(f'#v8-space-list .v8-space-btn[data-space-id="{space_id}"]').click()

                assert page_errors == [], f"Uncaught page errors: {page_errors}"

                r50 = results_by_mode["50hz"]
                r100 = results_by_mode["100hz"]
                functional_ok = (
                    r50["achievedHz"] >= 45.0
                    and r100["achievedHz"] >= 80.0
                    and r50["contentIntegrity"]["allSha256Match"]
                    and r100["contentIntegrity"]["allSha256Match"]
                    and r50["contentIntegrity"]["zeroDrops"]
                    and r100["contentIntegrity"]["zeroDrops"]
                    and r50["composerTextPreserved"]
                    and r100["composerTextPreserved"]
                    and r50["composerFocusPreserved"]
                    and r100["composerFocusPreserved"]
                    and len(page_errors) == 0
                )
                worst_p95 = max(r50["frameP95Ms"], r100["frameP95Ms"])
                verdict_info = classify_frame_verdict(
                    frame_p95_ms=worst_p95,
                    functional_checks_passed=functional_ok,
                    extra_formal_checks_passed=(r50["frameP95Ms"] <= FORMAL_FRAME_P95_MAX_MS),
                )

                return {
                    "schemaVersion": "r8-final-client-sse-stress.v1",
                    "testCategory": "CLIENT_SSE_TRANSPORT_STRESS",
                    "testId": "R8-FINAL-F3-02-CLIENT-SSE-TRANSPORT-STRESS",
                    "executedAtUtc": datetime.now(UTC).isoformat(),
                    "scopeNote": (
                        "Synthetic FastAPI HTTP middleware SSE emitter exercising Browser Transport -> "
                        "Rust Reducer -> DOM patch only. For full production Runtime Worker -> PG15 -> "
                        "Production SSE Endpoint stress, see r8-final-runtime-sse-stress.json."
                    ),
                    "environment": collect_environment_metadata(browser.version),
                    "bursts": results_by_mode,
                    "pageErrorCount": len(page_errors),
                    "targets": {
                        "formal50HzMinAchieved": 45.0,
                        "stress100HzMinAchieved": 80.0,
                        "formalFrameP95MsMax": FORMAL_FRAME_P95_MAX_MS,
                        "ciRegressionGuardFrameP95MsMax": CI_REGRESSION_GUARD_FRAME_P95_MAX_MS,
                        "requireFullSha256Match": True,
                        "composerPreserved": True,
                    },
                    "verdictClassification": verdict_info,
                    "verdict": verdict_info["verdict"],
                }
            finally:
                await browser.close()

    try:
        report = asyncio.run(_run())
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        sock.close()

    out_path = Path(
        os.environ.get("AIAGENT_R8_FINAL_CLIENT_SSE_OUT") or (EVIDENCE_DIR / "r8-final-client-sse-stress.json")
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    assert report["testCategory"] == "CLIENT_SSE_TRANSPORT_STRESS"
    assert report["pageErrorCount"] == 0
    assert report["bursts"]["50hz"]["contentIntegrity"]["allSha256Match"]
    assert report["bursts"]["100hz"]["contentIntegrity"]["allSha256Match"]
    assert report["verdict"] in ("FORMAL_PASS", "PROVISIONAL_PASS", "REGRESSION_GUARD_PASS"), (
        f"Client SSE stress degraded: {report['verdictClassification']}"
    )


# =============================================================================
# F3-03: Production Runtime SSE Streaming Stress + Full Delta Content Integrity
# =============================================================================
def test_r8_final_f3_03_production_runtime_sse_streaming_stress(
    stack: Stack,
    pg: PgEnv,
    dbs: dict[str, Database],
    tmp_path: Path,
) -> None:
    """F3-03: True End-to-End Production Runtime SSE Streaming Stress (NO synthetic SSE middleware).

    Path traversed:
    Deterministic Fake Model Provider (mock_anthropic.py) -> Trusted Egress Proxy ->
    Production Model Gateway (AnthropicProvider) -> PostgreSQL 15 agent.run_stream_chunks ->
    Production Runtime Worker -> PostgreSQL 15 agent.ui_messages ->
    Production FastAPI SSE Endpoint (/v1/ui/channels/{id}/stream) ->
    Browser Transport -> Rust Reducer -> DOM patch.
    """
    async_playwright, rust_dist = _require_playwright_and_dist()
    t1 = admin.provision_tenant(pg.owner)
    stack.enable_anthropic_route(t1["tenantId"])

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

    space_id, stress_channel_id = _seed_space_and_channel(pg.owner, t1, "R8-Runtime-SSE", "runtime-stream")
    _, iso_channel_id = _seed_space_and_channel(
        pg.owner,
        t1,
        "R8-Runtime-SSE",
        "isolation-check",
        existing_space_id=space_id,
        is_default=False,
    )

    app = create_app(
        dbs["api"],
        rust_web_dist_dir=rust_dist,
        rust_web_enabled=True,
        multimodal_blob_root=tmp_path / "mmi-runtime-sse",
        multimodal_executor=InProcessParserExecutor(),
        model_catalog_provider=_model_catalog_with_anthropic,
    )
    port, srv, th, sock = _start_uvicorn_thread(app)
    base_url = f"http://127.0.0.1:{port}"

    profiles: list[dict[str, Any]] = [
        {
            "name": "50hz",
            "targetTier": "FORMAL_50HZ",
            "intervalMs": 20.0,
            "chunks": [f"R50_{i:03d} " for i in range(1, 61)],
        },
        {
            "name": "100hz",
            "targetTier": "STRESS_100HZ",
            "intervalMs": 10.0,
            "chunks": [f"R100_{i:03d} " for i in range(1, 101)],
        },
        {
            "name": "burst",
            "targetTier": "STRESS_BURST",
            "intervalMs": 0.0,
            "chunks": [f"RBURST_{i:03d} " for i in range(1, 81)],
        },
        {
            "name": "long_text",
            "targetTier": "STRESS_LONG_TEXT",
            "intervalMs": 15.0,
            "chunks": [
                f"LONG_{i:02d} 日本語とASCIIの混在ストリーム検証セグメント alpha beta gamma {i:02d}. "
                for i in range(1, 41)
            ],
        },
    ]

    async def _run() -> dict[str, Any]:
        page_errors: list[str] = []
        profile_results: dict[str, Any] = {}
        seen_run_ids: set[str] = set()

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--js-flags=--expose-gc",
                    "--enable-precise-memory-info",
                ],
            )
            try:
                ctx = await browser.new_context(viewport={"width": 1280, "height": 800}, locale="ja-JP")
                await ctx.add_init_script(_PASSIVE_SSE_TAP_INIT_JS)
                page = await ctx.new_page()
                page.on("pageerror", lambda exc: page_errors.append(str(exc)))

                await page.goto(f"{base_url}/rust-web/", wait_until="networkidle")
                await page.locator("#v8-login-token").fill(t1["token"])
                await page.locator("#btn-login-submit").click()
                await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=15000)

                await page.wait_for_function(
                    """() => document.querySelectorAll('#v8-model-select option[value="claude-sonnet-5-5"]').length > 0""",
                    timeout=10000,
                )
                await page.locator("#v8-model-select").select_option("claude-sonnet-5-5")
                await page.locator(f'#v8-space-list .v8-space-btn[data-space-id="{space_id}"]').click()
                await page.locator("#v8-channel-list .v8-channel-btn", has_text="runtime-stream").click()
                await page.wait_for_timeout(300)

                for prof_idx, prof in enumerate(profiles):
                    name = prof["name"]
                    chunks: list[str] = prof["chunks"]
                    expected_raw = "".join(chunks)
                    expected_norm = expected_raw.strip()
                    expected_sha = _sha256_text(expected_norm)

                    _configure_mock_anthropic(stack.provider_port, chunks, prof["intervalMs"])
                    await page.evaluate(
                        """() => {
                            window.__F3_SSE_TAP__.reset();
                            window.__F3_LONG_TASKS__ = [];
                            window.__F3_DOM_MUTATIONS__ = 0;
                            if (window.__F3_MO__) window.__F3_MO__.disconnect();
                            const target = document.getElementById('v8-message-list');
                            if (target) {
                                window.__F3_MO__ = new MutationObserver((muts) => {
                                    window.__F3_DOM_MUTATIONS__ += muts.length;
                                });
                                window.__F3_MO__.observe(target, { childList: true, subtree: true, characterData: true });
                            }
                        }"""
                    )

                    # Send message via real UI -> POST /v1/ui/channels/{id}/messages
                    prompt_text = f"runtime-stress-{name}-{prof_idx}"
                    await page.locator("#v8-input").fill(prompt_text)
                    async with page.expect_response(
                        lambda r: (
                            r.request.method == "POST"
                            and f"/v1/ui/channels/{stress_channel_id}/messages" in r.url
                            and r.status == 201
                        ),
                        timeout=15000,
                    ) as post_resp_info:
                        await page.locator("#btn-send").click()
                    post_body = await (await post_resp_info.value).json()
                    run_id = str(post_body["message"]["runId"])
                    assert run_id not in seen_run_ids
                    seen_run_ids.add(run_id)

                    # Start real Runtime Worker concurrently while browser is streaming & typing Japanese IME
                    t_stream_start = time.perf_counter()
                    worker_task = asyncio.create_task(
                        asyncio.to_thread(stack.drive, rounds=4, AIAGENT_RESOURCE_PROFILE="standard-8g")
                    )

                    # While worker streams, exercise Japanese IME composition in #v8-input & measure frames
                    ime_expected = f"日本語ストリーム入力_{name}"
                    await page.locator("#v8-input").focus()
                    await page.locator("#v8-input").fill(ime_expected)
                    frame_deltas_ms: list[float] = await page.evaluate(
                        """async () => {
                            const inp = document.getElementById('v8-input');
                            if (inp) {
                                inp.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true, data: 'にほんご' }));
                                inp.dispatchEvent(new CompositionEvent('compositionupdate', { bubbles: true, data: '日本語ストリーム' }));
                            }
                            const deltas = [];
                            let last = performance.now();
                            for (let i = 0; i < 60; i++) {
                                await new Promise(r => requestAnimationFrame(r));
                                const now = performance.now();
                                deltas.push(now - last);
                                last = now;
                            }
                            if (inp) {
                                inp.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true, data: '日本語ストリーム' }));
                            }
                            return deltas;
                        }"""
                    )

                    worker_res = await worker_task
                    assert all(r.returncode == 0 for r in worker_res), worker_res[-1].stderr[-2000:]

                    # Wait for assistant message for this profile to render in DOM
                    last_marker = chunks[-1].strip()
                    await page.wait_for_function(
                        f"""() => {{
                            const els = document.querySelectorAll("#v8-message-list .v8-msg[data-role='assistant'] .v8-md");
                            return Array.from(els).some(el => el.innerText.includes({json.dumps(last_marker)}));
                        }}""",
                        timeout=25000,
                    )
                    stream_wall_s = max(time.perf_counter() - t_stream_start, 1e-6)

                    # Check composer IME preservation
                    composer_val = await page.locator("#v8-input").input_value()
                    composer_focused = await page.evaluate("() => document.activeElement?.id === 'v8-input'")
                    await page.locator("#v8-input").fill("")

                    # 1. Original provider stream record
                    provider_snap = _fetch_mock_anthropic_last_stream(stack.provider_port)
                    provider_norm_sha = _sha256_text(str(provider_snap.get("concatenatedText", "")).strip())

                    # 2. Backend PG15 durable persisted chunks + final assistant message
                    with psycopg.connect(pg.owner) as conn:
                        pg_chunks = conn.execute(
                            "SELECT seq, text_delta, created_at FROM agent.run_stream_chunks"
                            " WHERE tenant_id=%s AND run_id=%s ORDER BY created_at ASC, seq ASC",
                            (t1["tenantId"], run_id),
                        ).fetchall()
                        pg_final_row = conn.execute(
                            "SELECT id, content, delivery_status FROM agent.ui_messages"
                            " WHERE tenant_id=%s AND channel_id=%s AND role='assistant' AND run_id=%s",
                            (t1["tenantId"], stress_channel_id, run_id),
                        ).fetchone()

                    assert pg_final_row is not None, f"Missing persisted assistant message in PG15 for run {run_id}"
                    pg_chunks_concat = "".join(str(r[1]) for r in pg_chunks).strip()
                    pg_chunks_sha = _sha256_text(pg_chunks_concat)
                    pg_seqs = [int(r[0]) for r in pg_chunks]
                    pg_final_text = str(pg_final_row[1]).strip()
                    pg_final_sha = _sha256_text(pg_final_text)

                    if len(pg_chunks) >= 2:
                        pg_span_s = max((pg_chunks[-1][2] - pg_chunks[0][2]).total_seconds(), 1e-3)
                        backend_persist_hz = round(len(pg_chunks) / pg_span_s, 2)
                    else:
                        backend_persist_hz = 0.0

                    # 3. Client SSE tap inspection (scoped to this run_id)
                    tap = await page.evaluate(
                        """() => ({
                            deltas: window.__F3_SSE_TAP__.deltas,
                            finals: window.__F3_SSE_TAP__.finals,
                            domMutations: window.__F3_DOM_MUTATIONS__ || 0,
                            longTasks: window.__F3_LONG_TASKS__ || [],
                        })"""
                    )
                    run_deltas = [d for d in tap["deltas"] if str(d["payload"].get("runId")) == run_id]
                    stale_run_deltas = [
                        d
                        for d in tap["deltas"]
                        if str(d["payload"].get("runId")) != run_id and str(d["payload"].get("runId")) in seen_run_ids
                    ]
                    seen_cids: set[str] = set()
                    unique_client_deltas: list[dict[str, Any]] = []
                    for d in run_deltas:
                        cid = str(d["payload"].get("chunkId") or d.get("id") or "")
                        if cid in seen_cids:
                            continue
                        seen_cids.add(cid)
                        unique_client_deltas.append(d)

                    client_sse_concat = "".join(
                        str(d["payload"].get("delta", "")) for d in unique_client_deltas
                    ).strip()
                    client_sse_sha = _sha256_text(client_sse_concat) if unique_client_deltas else None
                    client_seqs = [
                        int(d["payload"]["seq"]) for d in unique_client_deltas if d["payload"].get("seq") is not None
                    ]

                    if len(unique_client_deltas) >= 2:
                        sse_span_s = max(
                            (unique_client_deltas[-1]["ts"] - unique_client_deltas[0]["ts"]) / 1000.0,
                            1e-3,
                        )
                        sse_delivery_hz = round(len(unique_client_deltas) / sse_span_s, 2)
                        client_recv_hz = round(len(run_deltas) / sse_span_s, 2)
                    else:
                        sse_delivery_hz = 0.0
                        client_recv_hz = 0.0

                    dom_update_hz = round(int(tap["domMutations"]) / stream_wall_s, 2)

                    # 4. Final DOM rendered text for this assistant message
                    dom_asst_texts: list[str] = await page.evaluate(
                        """() => Array.from(document.querySelectorAll("#v8-message-list .v8-msg[data-role='assistant'] .v8-md"))
                            .map(el => el.innerText.trim())"""
                    )
                    matched_dom_text = next((t for t in reversed(dom_asst_texts) if last_marker in t), "")
                    dom_sha = _sha256_text(matched_dom_text)

                    # Full 5-stage SHA-256 verification
                    # Note: Production SSE endpoint polls PG every 200ms; if worker finished before client SSE
                    # polled the run, client may receive message.final directly or deltas+final. We record BOTH
                    # whether live deltas were received via SSE AND full SHA-256 across all stages.
                    live_sse_deltas_observed = len(unique_client_deltas) > 0
                    sha_chain_match = (
                        expected_sha == provider_norm_sha == pg_chunks_sha == pg_final_sha == dom_sha
                    ) and (
                        client_sse_sha is not None
                        and client_sse_sha == expected_sha
                        and live_sse_deltas_observed
                    )

                    mem = await page.evaluate(_sample_browser_memory_js())
                    rss = read_chromium_rss_bytes()

                    profile_results[name] = {
                        "targetTier": prof["targetTier"],
                        "runId": run_id,
                        "chunkCountExpected": len(chunks),
                        "rates": {
                            "modelInputRateHz": provider_snap.get("achievedHz", 0.0),
                            "backendEventPersistRateHz": backend_persist_hz,
                            "sseDeliveryRateHz": sse_delivery_hz,
                            "clientReceiveRateHz": client_recv_hz,
                            "domUpdateRateHz": dom_update_hz,
                            "coalescingAllowedOnlyWithExactSha256Match": True,
                        },
                        "counts": {
                            "providerEmittedChunks": provider_snap.get("chunkCount", 0),
                            "pgPersistedChunks": len(pg_chunks),
                            "clientSseUniqueDeltaChunks": len(unique_client_deltas),
                            "domMutationsObserved": int(tap["domMutations"]),
                        },
                        "contentIntegrity": {
                            "originalSha256": expected_sha,
                            "providerEmittedSha256": provider_norm_sha,
                            "pgPersistedChunksSha256": pg_chunks_sha,
                            "pgPersistedFinalMessageSha256": pg_final_sha,
                            "clientReceivedSseDeltasSha256": client_sse_sha,
                            "finalDomSha256": dom_sha,
                            "allStagesSha256Match": sha_chain_match,
                            "pgZeroDrops": len(pg_chunks) == len(chunks),
                            "pgStrictSeqOrdering": pg_seqs == sorted(pg_seqs),
                            "clientStrictSeqOrdering": client_seqs == sorted(client_seqs),
                            "staleRunLeakageCount": len(stale_run_deltas),
                            "liveSseDeltasObserved": len(unique_client_deltas) > 0,
                        },
                        "imePreservation": {
                            "composerTextPreserved": composer_val == ime_expected,
                            "composerFocusPreserved": bool(composer_focused),
                        },
                        "frames": {
                            "p50Ms": _percentile(frame_deltas_ms, 50),
                            "p95Ms": _percentile(frame_deltas_ms, 95),
                            "p99Ms": _percentile(frame_deltas_ms, 99),
                            "longTaskCount": len(tap["longTasks"]),
                        },
                        "memory": {**mem, "browserRssBytes": rss},
                    }

                # Verify cross-channel isolation (switch to isolation-check channel -> 0 messages leaked)
                await page.locator("#v8-channel-list .v8-channel-btn", has_text="isolation-check").click()
                await page.wait_for_timeout(500)
                iso_msg_count = await page.locator("#v8-message-list .v8-msg").count()
                iso_state = await page.evaluate("() => JSON.parse(window.__RUST_V8_DIAG__.statusJson())")
                cross_channel_isolated = iso_msg_count == 0 and iso_state["messageCount"] == 0

                # Verify reload reconnect & logout purge
                await page.locator("#v8-channel-list .v8-channel-btn", has_text="runtime-stream").click()
                await page.wait_for_function(
                    "() => JSON.parse(window.__RUST_V8_DIAG__.statusJson()).messageCount >= 8",
                    timeout=15000,
                )
                await page.reload(wait_until="networkidle")
                await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=15000)
                reconnect_ok = True

                await page.locator("#btn-logout").click()
                await page.locator("#v8-login-view:not([hidden])").wait_for(timeout=15000)
                logout_purged = await page.locator("#v8-message-list .v8-msg").count() == 0

                assert page_errors == [], f"Uncaught page errors: {page_errors}"

                all_sha_ok = all(r["contentIntegrity"]["allStagesSha256Match"] for r in profile_results.values())
                all_pg_zero_drops = all(r["contentIntegrity"]["pgZeroDrops"] for r in profile_results.values())
                all_ime_ok = all(
                    r["imePreservation"]["composerTextPreserved"] and r["imePreservation"]["composerFocusPreserved"]
                    for r in profile_results.values()
                )
                all_no_stale = all(r["contentIntegrity"]["staleRunLeakageCount"] == 0 for r in profile_results.values())
                worst_p95 = max(r["frames"]["p95Ms"] for r in profile_results.values())

                functional_ok = (
                    all_sha_ok
                    and all_pg_zero_drops
                    and all_ime_ok
                    and all_no_stale
                    and cross_channel_isolated
                    and reconnect_ok
                    and logout_purged
                    and len(page_errors) == 0
                )
                verdict_info = classify_frame_verdict(
                    frame_p95_ms=worst_p95,
                    functional_checks_passed=functional_ok,
                    extra_formal_checks_passed=(
                        profile_results["50hz"]["rates"]["modelInputRateHz"] >= 40.0
                        and profile_results["50hz"]["frames"]["p95Ms"] <= FORMAL_FRAME_P95_MAX_MS
                    ),
                )

                return {
                    "schemaVersion": "r8-final-runtime-sse-stress.v1",
                    "testCategory": "END_TO_END_RUNTIME_STREAMING_STRESS",
                    "testId": "R8-FINAL-F3-03-PRODUCTION-RUNTIME-SSE-STRESS",
                    "executedAtUtc": datetime.now(UTC).isoformat(),
                    "pipelinePath": (
                        "Deterministic Fake Model Provider (mock_anthropic.py) -> Trusted Egress Proxy -> "
                        "Production Model Gateway (AnthropicProvider) -> PG15 agent.run_stream_chunks -> "
                        "Production Runtime Worker -> PG15 agent.ui_messages -> "
                        "Production SSE Endpoint (/v1/ui/channels/{id}/stream) -> Browser Transport -> "
                        "Rust Reducer -> DOM Patch"
                    ),
                    "environment": collect_environment_metadata(browser.version),
                    "profiles": profile_results,
                    "isolationAndLifecycle": {
                        "crossChannelZeroLeakage": cross_channel_isolated,
                        "reloadReconnectVerified": reconnect_ok,
                        "logoutScopePurgeVerified": logout_purged,
                    },
                    "pageErrorCount": len(page_errors),
                    "targets": {
                        "formal50HzModelTargetHz": FORMAL_STREAMING_TARGET_HZ,
                        "stress100HzModelTargetHz": STRESS_STREAMING_TARGET_HZ,
                        "formalFrameP95MsMax": FORMAL_FRAME_P95_MAX_MS,
                        "ciRegressionGuardFrameP95MsMax": CI_REGRESSION_GUARD_FRAME_P95_MAX_MS,
                        "requireFull5StageSha256Match": True,
                        "requireZeroPgDrops": True,
                        "requireImePreservation": True,
                        "requireZeroCrossChannelLeakage": True,
                    },
                    "verdictClassification": verdict_info,
                    "verdict": verdict_info["verdict"],
                }
            finally:
                await browser.close()

    try:
        report = asyncio.run(_run())
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        sock.close()
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    out_path = Path(
        os.environ.get("AIAGENT_R8_FINAL_RUNTIME_SSE_OUT") or (EVIDENCE_DIR / "r8-final-runtime-sse-stress.json")
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    assert report["testCategory"] == "END_TO_END_RUNTIME_STREAMING_STRESS"
    assert report["pageErrorCount"] == 0
    for pname, pres in report["profiles"].items():
        assert pres["contentIntegrity"]["allStagesSha256Match"], f"SHA-256 mismatch in profile {pname}: {pres}"
        assert pres["contentIntegrity"]["pgZeroDrops"], f"PG chunk drop in profile {pname}: {pres}"
    assert report["isolationAndLifecycle"]["crossChannelZeroLeakage"] is True
    assert report["verdict"] in ("FORMAL_PASS", "PROVISIONAL_PASS", "REGRESSION_GUARD_PASS"), (
        f"Runtime SSE stress degraded: {report['verdictClassification']}"
    )


# =============================================================================
# F3-05: Formal 60-Minute Soak Assessment & Honest Continuous Execution
# =============================================================================
def test_r8_final_f3_05_honest_continuous_mixed_traffic_soak(
    stack: Stack,
    pg: PgEnv,
    dbs: dict[str, Database],
    tmp_path: Path,
) -> None:
    """F3-05: Configurable continuous mixed-traffic soak (default 3600s formal, honest partial in sandbox).

    NEVER claims a 60-minute soak unless `actual_duration_seconds >= 3600`.
    Counts ONLY backend-verified completed operations.
    """
    async_playwright, rust_dist = _require_playwright_and_dist()
    formal_target_seconds = 3600
    duration_env = os.environ.get("AIAGENT_SOAK_DURATION_SECONDS") or os.environ.get("AIAGENT_R8_SOAK_SECONDS")
    target_duration = max(30, int(duration_env)) if duration_env else formal_target_seconds

    t1 = admin.provision_tenant(pg.owner)
    s1, c1 = _seed_space_and_channel(pg.owner, t1, "Soak-Alpha", "alpha-main")
    s2, c2 = _seed_space_and_channel(pg.owner, t1, "Soak-Beta", "beta-main")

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

    upload_file = tmp_path / "soak-attach.csv"
    upload_file.write_text("metric,value\nsoak_check,100\n", encoding="utf-8")

    app = create_app(
        dbs["api"],
        rust_web_dist_dir=rust_dist,
        rust_web_enabled=True,
        multimodal_blob_root=tmp_path / "mmi-soak",
        multimodal_executor=InProcessParserExecutor(),
        model_catalog_provider=_model_catalog,
    )
    port, srv, th, sock = _start_uvicorn_thread(app)
    base_url = f"http://127.0.0.1:{port}"

    def _query_backend_counters() -> dict[str, int]:
        with psycopg.connect(pg.owner) as conn:
            tasks_done = conn.execute(
                "SELECT count(*) FROM agent.tasks WHERE tenant_id=%s AND status_code='SUCCEEDED'",
                (t1["tenantId"],),
            ).fetchone()
            q_backlog = conn.execute(
                "SELECT count(*) FROM queue.jobs WHERE status IN ('READY','CLAIMED')",
            ).fetchone()
            return {
                "workerTasksCompleted": int(tasks_done[0]) if tasks_done else 0,
                "queueBacklog": int(q_backlog[0]) if q_backlog else 0,
            }

    async def _run() -> dict[str, Any]:
        page_errors: list[str] = []
        auth_errors: list[str] = []
        logout_inflight_401s: list[str] = []
        intentional_logout = {"active": False}
        samples: list[dict[str, Any]] = []
        ops_ok = 0
        ops_fail = 0
        op_breakdown: dict[str, int] = {
            "chatSendAndAssistantVerified": 0,
            "spaceChannelSwitch": 0,
            "attachmentUploadAndSend": 0,
            "approvalDecisionVerified": 0,
            "activityPanelVerified": 0,
            "themeSwitchVerified": 0,
            "sseDisconnectAndRecover": 0,
            "logoutAndReloginVerified": 0,
        }

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--js-flags=--expose-gc",
                    "--enable-precise-memory-info",
                ],
            )
            try:
                ctx = await browser.new_context(viewport={"width": 1280, "height": 800}, locale="ja-JP")
                await ctx.add_init_script(_PASSIVE_SSE_TAP_INIT_JS)
                page = await ctx.new_page()
                page.on("pageerror", lambda exc: page_errors.append(str(exc)))

                def _on_soak_resp(r: Any) -> None:
                    if "/v1/" in r.url and r.status == 401 and "/auth/session" not in r.url:
                        rec = f"{r.request.method} {r.url} -> {r.status}"
                        if intentional_logout["active"]:
                            logout_inflight_401s.append(rec)
                        else:
                            auth_errors.append(rec)

                page.on("response", _on_soak_resp)

                await page.goto(f"{base_url}/rust-web/", wait_until="networkidle")
                await page.locator("#v8-login-token").fill(t1["token"])
                await page.locator("#btn-login-submit").click()
                await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=15000)

                await page.wait_for_function(
                    """() => document.querySelectorAll('#v8-model-select option[value="fake-gateway"]').length > 0""",
                    timeout=10000,
                )
                await page.locator("#v8-model-select").select_option("fake-gateway")

                t_start = time.monotonic()
                next_sample_at = 0.0
                cycle = 0

                async def _take_sample(elapsed_s: float) -> None:
                    mem = await page.evaluate(_sample_browser_memory_js())
                    sse_conn = int(
                        await page.evaluate("() => window.__F3_SSE_TAP__ ? window.__F3_SSE_TAP__.connectCount : 0")
                    )
                    be = _query_backend_counters()
                    samples.append(
                        {
                            "elapsedSeconds": round(elapsed_s, 2),
                            "opsOk": ops_ok,
                            "opsFail": ops_fail,
                            "workerTasksCompleted": be["workerTasksCompleted"],
                            "queueBacklog": be["queueBacklog"],
                            "sseConnectCount": sse_conn,
                            "browserRssBytes": read_chromium_rss_bytes(),
                            "pageErrorCount": len(page_errors),
                            "authErrorCount": len(auth_errors),
                            **mem,
                        }
                    )

                while True:
                    elapsed = time.monotonic() - t_start
                    if elapsed >= next_sample_at:
                        await _take_sample(elapsed)
                        next_sample_at += 15.0
                    if elapsed >= target_duration:
                        break

                    try:
                        # 1. Space / channel switch
                        target_space, target_chan, target_chan_name = (
                            (s1, c1, "alpha-main") if cycle % 2 == 0 else (s2, c2, "beta-main")
                        )
                        await page.locator(f'#v8-space-list .v8-space-btn[data-space-id="{target_space}"]').click()
                        await page.locator("#v8-channel-list .v8-channel-btn", has_text=target_chan_name).click()
                        await page.wait_for_timeout(150)
                        ops_ok += 1
                        op_breakdown["spaceChannelSwitch"] += 1

                        # 2. Chat send + real Runtime Worker + backend-verified assistant response
                        if cycle % 3 == 0:
                            # Include attachment upload every 3rd cycle
                            await page.locator("#v8-file-input").set_input_files(str(upload_file))
                            await page.wait_for_function(
                                """() => Array.from(document.querySelectorAll('#v8-attachment-drafts .v8-attachment-chip'))
                                    .some(el => el.innerText.includes('soak-attach.csv'))""",
                                timeout=15000,
                            )
                            op_breakdown["attachmentUploadAndSend"] += 1
                            ops_ok += 1

                        marker = f"soak-cycle-{cycle}-{uuid7()}"
                        await page.locator("#v8-input").fill(marker)
                        async with page.expect_response(
                            lambda r, ch=target_chan: (
                                r.request.method == "POST"
                                and f"/v1/ui/channels/{ch}/messages" in r.url
                                and r.status == 201
                            ),
                            timeout=15000,
                        ) as pinfo:
                            await page.locator("#btn-send").click()
                        posted = await (await pinfo.value).json()
                        run_id = str(posted["message"]["runId"])
                        task_id = str(posted["message"]["taskId"])

                        w_res = await asyncio.to_thread(stack.drive, rounds=4, AIAGENT_RESOURCE_PROFILE="standard-8g")
                        assert all(r.returncode == 0 for r in w_res), w_res[-1].stderr[-1500:]
                        # Wait for SSE/API reconciliation to render assistant reply, then verify PG15 persistence
                        await page.wait_for_function(
                            "() => document.querySelectorAll(\"#v8-message-list .v8-msg[data-role='assistant']\").length >= 1",
                            timeout=15000,
                        )
                        deadline_pg = time.monotonic() + 10.0
                        asst = None
                        while time.monotonic() < deadline_pg:
                            with psycopg.connect(pg.owner) as conn:
                                asst = conn.execute(
                                    "SELECT id FROM agent.ui_messages"
                                    " WHERE tenant_id=%s AND channel_id=%s AND role='assistant' AND run_id=%s AND delivery_status='final'",
                                    (t1["tenantId"], target_chan, run_id),
                                ).fetchone()
                            if asst is not None:
                                break
                            await page.wait_for_timeout(200)
                        assert asst is not None, f"Assistant reply not persisted in PG15 for run {run_id}"
                        await page.wait_for_timeout(150)
                        ops_ok += 1
                        op_breakdown["chatSendAndAssistantVerified"] += 1

                        # 3. Theme switch
                        theme_before = await page.evaluate(
                            "() => JSON.parse(window.__RUST_V8_DIAG__.statusJson()).themePreset"
                        )
                        await page.locator("#btn-theme-cycle").click()
                        await page.wait_for_function(
                            f"() => JSON.parse(window.__RUST_V8_DIAG__.statusJson()).themePreset !== {json.dumps(theme_before)}",
                            timeout=5000,
                        )
                        ops_ok += 1
                        op_breakdown["themeSwitchVerified"] += 1

                        # 4. Activity panel check
                        if cycle % 2 == 0:
                            await page.locator("#btn-nav-activity").click()
                            await page.locator("#v8-activity:not([hidden])").wait_for(timeout=5000)
                            await page.wait_for_function(
                                "() => document.querySelectorAll('#v8-activity-list .v8-activity-item').length >= 1",
                                timeout=10000,
                            )
                            ops_ok += 1
                            op_breakdown["activityPanelVerified"] += 1

                        # 5. Approval decision verified in PG15 (every 3rd cycle)
                        if cycle % 3 == 1:
                            appr_id = _seed_approval_record(
                                dbs["owner"],
                                tenant_id=t1["tenantId"],
                                owner_user_id=t1["userId"],
                                task_id=task_id,
                                run_id=run_id,
                                summary=f"Soak Approval Cycle {cycle}",
                                invocation_key=f"soak-inv-{cycle}-{uuid7()}",
                            )
                            await page.locator("#btn-open-runs").click()
                            await page.locator("#btn-reconcile-approvals").click()
                            await page.locator(f'.v8-approval-item[data-approval-id="{appr_id}"]').wait_for(
                                timeout=15000
                            )
                            async with page.expect_response(
                                lambda r, aid=appr_id: (
                                    r.request.method == "POST"
                                    and f"/v1/approvals/{aid}/decision" in r.url
                                    and r.status == 200
                                ),
                                timeout=15000,
                            ):
                                await page.locator(
                                    f'button[data-approval-decision="approve"][data-approval-id="{appr_id}"]'
                                ).click()
                            with psycopg.connect(pg.owner) as conn:
                                arow = conn.execute(
                                    "SELECT decision_code FROM agent.approval_records WHERE tenant_id=%s AND id=%s",
                                    (t1["tenantId"], appr_id),
                                ).fetchone()
                                assert arow is not None and arow[0] == "APPROVED"
                            ops_ok += 1
                            op_breakdown["approvalDecisionVerified"] += 1

                        # 6. SSE disconnect & recover (once per 4 cycles)
                        if cycle > 0 and cycle % 4 == 2:
                            reconn_before = int(
                                await page.evaluate(
                                    "() => JSON.parse(window.__RUST_V8_DIAG__.statusJson()).sseReconnectCount || 0"
                                )
                            )
                            aborted = {"once": False}

                            async def _drop_sse_once(route: Any) -> None:
                                if not aborted["once"]:
                                    aborted["once"] = True
                                    await route.fulfill(status=503, body='{"error":"SOAK_SSE_DROP"}')
                                else:
                                    await route.continue_()

                            await page.route(f"**/v1/ui/channels/{target_chan}/stream*", _drop_sse_once)
                            await page.locator(f'#v8-space-list .v8-space-btn[data-space-id="{target_space}"]').click()
                            await page.locator("#v8-channel-list .v8-channel-btn", has_text=target_chan_name).click()
                            await page.wait_for_function(
                                f"() => (JSON.parse(window.__RUST_V8_DIAG__.statusJson()).sseReconnectCount || 0) > {reconn_before}",
                                timeout=15000,
                            )
                            await page.unroute(f"**/v1/ui/channels/{target_chan}/stream*")
                            ops_ok += 1
                            op_breakdown["sseDisconnectAndRecover"] += 1

                        # 7. Logout & re-login cycle (once per 5 cycles)
                        if cycle > 0 and cycle % 5 == 4:
                            intentional_logout["active"] = True
                            try:
                                await page.locator("#btn-logout").click()
                                await page.locator("#v8-login-view:not([hidden])").wait_for(timeout=15000)
                                assert await page.locator("#v8-message-list .v8-msg").count() == 0
                                await page.locator("#v8-login-token").fill(t1["token"])
                                await page.locator("#btn-login-submit").click()
                                await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=15000)
                                await page.wait_for_function(
                                    """() => document.querySelectorAll('#v8-model-select option[value="fake-gateway"]').length > 0""",
                                    timeout=10000,
                                )
                                await page.locator("#v8-model-select").select_option("fake-gateway")
                            finally:
                                intentional_logout["active"] = False
                            ops_ok += 1
                            op_breakdown["logoutAndReloginVerified"] += 1

                    except Exception:
                        ops_fail += 1
                        raise

                    cycle += 1
                    await page.wait_for_timeout(400)

                actual_duration = round(time.monotonic() - t_start, 2)
                await _take_sample(actual_duration)

                assert page_errors == [], f"Uncaught page errors during soak: {page_errors}"
                assert auth_errors == [], f"Unexpected 401 auth errors during soak: {auth_errors}"

                first_heap = samples[0].get("jsHeapBytes") or 0
                last_heap = samples[-1].get("jsHeapBytes") or 0
                heap_growth_mb = round((last_heap - first_heap) / (1024 * 1024), 3)
                assert all(s.get("wasmLinearMemoryBytes") is not None for s in samples)
                assert all(s.get("listenerBindCount") is not None for s in samples)
                first_wasm = int(samples[0]["wasmLinearMemoryBytes"])
                last_wasm = int(samples[-1]["wasmLinearMemoryBytes"])
                listener_counts = [int(s["listenerBindCount"]) for s in samples]
                listener_stable = len(listener_counts) >= 2 and all(c == 1 for c in listener_counts)
                max_obj_urls = max(int(s.get("activeObjectUrlCount") or 0) for s in samples)

                short_stable = (
                    len(page_errors) == 0
                    and len(auth_errors) == 0
                    and ops_fail == 0
                    and ops_ok >= 10
                    and listener_stable
                    and heap_growth_mb < 48.0
                    and (last_wasm - first_wasm) < 16 * 1024 * 1024
                )
                meets_formal_60m = actual_duration >= formal_target_seconds and short_stable

                return {
                    "schemaVersion": "r8-final-web-soak.v1",
                    "testId": "R8-FINAL-F3-05-HONEST-SOAK",
                    "executedAtUtc": datetime.now(UTC).isoformat(),
                    "environment": collect_environment_metadata(browser.version),
                    "configuredTargetSeconds": target_duration,
                    "actual_duration_seconds": actual_duration,
                    "formal_target_seconds": formal_target_seconds,
                    "opsOk": ops_ok,
                    "opsFail": ops_fail,
                    "opBreakdown": op_breakdown,
                    "sampleCount": len(samples),
                    "samples": samples,
                    "summary": {
                        "heapGrowthMb": heap_growth_mb,
                        "wasmLinearMemoryDeltaBytes": last_wasm - first_wasm,
                        "listenerBindCountStable": listener_stable,
                        "maxActiveObjectUrlCount": max_obj_urls,
                        "finalWorkerTasksCompleted": samples[-1]["workerTasksCompleted"],
                        "finalQueueBacklog": samples[-1]["queueBacklog"],
                        "pageErrorCount": len(page_errors),
                        "authErrorCount": len(auth_errors),
                        "expectedLogoutInflight401Count": len(logout_inflight_401s),
                    },
                    "meetsShortSoakStability": short_stable,
                    "formal60mStatus": "FORMAL_PASS" if meets_formal_60m else "NOT_RUN",
                    "verdict": "FORMAL_PASS" if meets_formal_60m else ("PARTIAL" if short_stable else "DEGRADED"),
                    "sandboxConstraint": (
                        None
                        if meets_formal_60m
                        else (
                            "Sandbox container single-command execution limit is ~590s, so a full 3600s "
                            f"(60-minute) soak cannot complete inside a single sandbox command. This run executed "
                            f"continuously for {actual_duration}s with {ops_ok} backend-verified operations "
                            "(0 failures, 0 page/auth errors). Run with AIAGENT_SOAK_DURATION_SECONDS=3600 on a "
                            "dedicated long-running runner to satisfy formal60mStatus."
                        )
                    ),
                }
            finally:
                await browser.close()

    try:
        report = asyncio.run(_run())
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        sock.close()
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    out_path = Path(os.environ.get("AIAGENT_R8_FINAL_SOAK_OUT") or (EVIDENCE_DIR / "r8-final-web-soak.json"))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    assert report["summary"]["pageErrorCount"] == 0
    assert report["summary"]["authErrorCount"] == 0
    assert report["opsFail"] == 0
    assert report["meetsShortSoakStability"] is True
    assert report["summary"]["listenerBindCountStable"] is True
