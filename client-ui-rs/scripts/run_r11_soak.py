#!/usr/bin/env python3
"""HF-07 Reproducible R11 Soak Runner (Real FastAPI + PG15 + Rust/WASM + Playwright Chromium).

Usage:
    backend/.venv/bin/python client-ui-rs/scripts/run_r11_soak.py \
        --duration-seconds 3600 \
        --output-json docs/08-interfaces/rust-mobile-progress/evidence/r11-final-soak-60m.json
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_TESTS_DIR = REPO_ROOT / "backend" / "tests"
if str(BACKEND_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_TESTS_DIR))

import uvicorn  # noqa: E402
from aiagent_api.app import create_app  # noqa: E402
from aiagent_api.mcp_registry import PostgresMcpRegistryStore  # noqa: E402
from aiagent_core import admin, migrate  # noqa: E402
from aiagent_core.db import Database, connect  # noqa: E402
from aiagent_gateways.mcp_authority import PostgresMcpAuthority  # noqa: E402
from aiagent_multimodal.pipeline import InProcessParserExecutor  # noqa: E402
from playwright.async_api import async_playwright  # noqa: E402
from stack import Stack  # noqa: E402


def _iso_utc() -> str:
    return datetime.now(UTC).isoformat()


def _with_db(url: str, dbname: str, user: str | None = None, password: str | None = None) -> str:
    parsed = urlsplit(url)
    netloc = parsed.netloc
    if user is not None:
        host = netloc.rsplit("@", 1)[-1]
        netloc = f"{user}:{password}@{host}"
    return urlunsplit((parsed.scheme, netloc, "/" + dbname, parsed.query, parsed.fragment))


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 2)


def _latency_summary(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "p50": 0.0, "p95": 0.0, "max": 0.0}
    return {
        "count": len(values),
        "p50": _percentile(values, 50.0),
        "p95": _percentile(values, 95.0),
        "max": round(max(values), 2),
    }


def _git_head_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=str(REPO_ROOT),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
    except Exception:
        return "unknown"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_rust_web_dist(cli_dir: str | None) -> Path:
    if cli_dir:
        return Path(cli_dir).resolve()
    env_dir = os.environ.get("AIAGENT_RUST_WEB_DIST_DIR")
    if env_dir:
        return Path(env_dir).resolve()
    return (REPO_ROOT / "client-ui-rs" / "dist" / "rust-web").resolve()


def _resolve_chromium_executable() -> str | None:
    for candidate in ("/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"):
        if Path(candidate).is_file():
            return candidate
    return shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")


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
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    deadline = time.time() + 15.0
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("uvicorn failed to start within 15s")
    return port, server, thread, sock


def _read_proc_rss_kb(pid: int) -> int | None:
    try:
        for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except Exception:
        return None
    return None


BROWSER_METRICS_JS = """() => {
    const diagObj = window.__RUST_V8_DIAG__;
    let diag = {};
    let wasmBytes = null;
    if (diagObj) {
        try {
            if (typeof diagObj.statusJson === 'function') {
                diag = JSON.parse(diagObj.statusJson());
            }
        } catch (_) {}
        try {
            if (typeof diagObj.wasmMemoryBytes === 'function') {
                wasmBytes = diagObj.wasmMemoryBytes();
            }
        } catch (_) {}
    }
    const jsHeap = (performance && performance.memory) ? performance.memory.usedJSHeapSize : null;
    return {
        js_heap_used_bytes: jsHeap,
        wasm_memory_bytes: wasmBytes,
        dom_node_count: document.querySelectorAll('*').length,
        message_dom_count: document.querySelectorAll('#v8-message-list .v8-msg').length,
        sse_reconnect_count: diag.sseReconnectCount ?? null,
    };
}"""


async def _launch_browser(playwright_obj: Any) -> Any:
    launch_kwargs: dict[str, Any] = {
        "headless": True,
        "args": ["--no-sandbox", "--disable-dev-shm-usage", "--enable-precise-memory-info"],
    }
    if os.environ.get("AIAGENT_USE_SYSTEM_CHROMIUM") == "1":
        exe = _resolve_chromium_executable()
        if exe:
            launch_kwargs["executable_path"] = exe
        return await playwright_obj.chromium.launch(**launch_kwargs)

    try:
        return await playwright_obj.chromium.launch(**launch_kwargs)
    except Exception:
        exe = _resolve_chromium_executable()
        if not exe:
            raise
        launch_kwargs["executable_path"] = exe
        return await playwright_obj.chromium.launch(**launch_kwargs)


async def _ensure_chat_view(page: Any) -> None:
    ws_hidden = await page.locator("#v8-workspace").get_attribute("hidden")
    if ws_hidden is None:
        await page.locator("#btn-home").click()
        await page.wait_for_timeout(150)
    overlay_hidden = await page.locator("#v8-history-overlay").get_attribute("hidden")
    if overlay_hidden is None:
        await page.locator("#btn-home").click()
        await page.wait_for_timeout(150)
    await page.locator("#v8-input").wait_for(state="visible", timeout=10_000)


async def _run_soak(args: argparse.Namespace) -> dict[str, Any]:
    pg_url = args.pg_url or os.environ.get("AIAGENT_TEST_PG_URL")
    if not pg_url:
        raise RuntimeError("AIAGENT_TEST_PG_URL or --pg-url is required")

    rust_dist = _resolve_rust_web_dist(args.rust_web_dist_dir)
    wasm_path = rust_dist / "pkg" / "client_app_web_bg.wasm"
    if not (rust_dist / "index.html").is_file() or not wasm_path.is_file():
        raise RuntimeError(f"Rust/WASM dist bundle missing at {rust_dist}")

    wasm_sha256 = _sha256_file(wasm_path)
    head_sha = _git_head_sha()
    started_at = _iso_utc()

    os.environ["AIAGENT_PROFILE"] = "test"
    os.environ["AIAGENT_EVENT_INGESTION_ENABLED"] = "1"
    os.environ["AIAGENT_SKILLS_ENABLED"] = "1"
    os.environ["AIAGENT_MARKETPLACE_ENABLED"] = "1"
    os.environ["AIAGENT_ARTIFACT_GEN_ENABLED"] = "1"

    db_name = f"aiagent_soak_{secrets.token_hex(4)}"
    role_pw = "soak-" + secrets.token_hex(8)
    role_prefix = f"aiagent_sk{secrets.token_hex(3)}_"
    with connect(pg_url) as conn:
        conn.execute(f'CREATE DATABASE "{db_name}"')

    owner_dsn = _with_db(pg_url, db_name)
    dbs: dict[str, Database] = {}
    stack: Stack | None = None
    server: uvicorn.Server | None = None
    thread: threading.Thread | None = None
    sock: socket.socket | None = None
    tmp_dir = Path(tempfile.mkdtemp(prefix="r11_soak_"))

    pre_login_console_errors: list[dict[str, str]] = []
    post_login_console_errors: list[dict[str, str]] = []
    page_errors: list[dict[str, str]] = []
    http_5xx_events: list[dict[str, Any]] = []
    action_latencies_ms: list[float] = []
    samples: list[dict[str, Any]] = []
    failure_reasons: list[str] = []

    iterations = 0
    chat_messages_sent = 0
    sse_responses_verified = 0
    tab_switches = 0
    refresh_clicks = 0
    reloads_verified = 0
    soak_t0 = time.monotonic()

    try:
        migrate.up(owner_dsn)
        logins = admin.create_logins(owner_dsn, {k: role_pw for k in admin.GROUPS}, prefix=role_prefix)
        dsns = {k: _with_db(pg_url, db_name, v, role_pw) for k, v in logins.items()}
        tenant = admin.provision_tenant(owner_dsn)
        token = str(tenant["token"])

        dbs = {k: Database(dsns[k], max_size=16) for k in dsns}
        dbs["owner"] = Database(owner_dsn, max_size=8)

        stack = Stack(dsns, tmp_dir / "stack", owner_dsn=owner_dsn).start_all()
        os.environ["AIAGENT_MODEL_GATEWAY_ENDPOINT"] = f"tcp:127.0.0.1:{stack.ports['model']}"
        os.environ["AIAGENT_API_MODEL_RPC_KEY"] = stack.keys["api_model"]
        os.environ["AIAGENT_ARTIFACT_GEN_BLOB_ROOT"] = str(tmp_dir / "art-blobs")
        os.environ.update(stack.tombstone_env())

        app = create_app(
            dbs["api"],
            rust_web_dist_dir=rust_dist,
            rust_web_enabled=True,
            multimodal_blob_root=tmp_dir / "mmi-blobs",
            multimodal_executor=InProcessParserExecutor(),
            model_catalog_provider=_model_catalog,
            mcp_registry_store=PostgresMcpRegistryStore(
                dbs["api"],
                authority=PostgresMcpAuthority(dbs["tool_gateway"]),
            ),
        )
        port, server, thread, sock = _start_uvicorn_thread(app)
        base_url = f"http://127.0.0.1:{port}"

        post_login_phase = False
        sse_stream_seen = False

        async with async_playwright() as p:
            browser = await _launch_browser(p)
            chromium_version = browser.version
            try:
                context = await browser.new_context(viewport={"width": 1280, "height": 900}, locale="ja-JP")
                page = await context.new_page()

                def _on_console(msg: Any) -> None:
                    if msg.type != "error":
                        return
                    entry = {"timestamp": _iso_utc(), "message": msg.text}
                    if post_login_phase:
                        post_login_console_errors.append(entry)
                    else:
                        pre_login_console_errors.append(entry)

                def _on_pageerror(err: Any) -> None:
                    page_errors.append({"timestamp": _iso_utc(), "message": str(err)})

                def _on_response(resp: Any) -> None:
                    nonlocal sse_stream_seen
                    if resp.status >= 500:
                        http_5xx_events.append(
                            {
                                "timestamp": _iso_utc(),
                                "status": resp.status,
                                "method": resp.request.method,
                                "url": resp.url,
                            }
                        )
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if "text/event-stream" in ctype or "/stream" in resp.url or "/events" in resp.url:
                        sse_stream_seen = True

                page.on("console", _on_console)
                page.on("pageerror", _on_pageerror)
                page.on("response", _on_response)

                # Initial unauthenticated boot (expected 401 probe recorded in pre_login_console_errors)
                resp = await page.goto(f"{base_url}/", wait_until="networkidle", timeout=30_000)
                if resp is None or resp.status != 200:
                    raise RuntimeError(f"Root GET / failed: status={resp.status if resp else None}")
                await page.locator("#v8-login-form").wait_for(timeout=20_000)
                await page.wait_for_timeout(300)

                # Switch to post-login bucket right before login submit
                post_login_phase = True
                await page.locator("#v8-login-token").fill(token)
                await page.locator("#v8-login-form button[type='submit']").click()
                await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=20_000)

                # Select fake-gateway model and open a fresh chat
                await page.wait_for_function(
                    """() => document.querySelectorAll('#v8-model-select option[value="fake-gateway"]').length > 0""",
                    timeout=10_000,
                )
                await page.locator("#v8-model-select").select_option("fake-gateway")
                await page.locator("#btn-home").click()
                await page.locator("#v8-history-overlay:not([hidden])").wait_for(timeout=5_000)
                await page.locator("#btn-new-chat").click()
                await page.locator("#v8-input").wait_for(state="visible", timeout=10_000)

                soak_t0 = time.monotonic()
                deadline = soak_t0 + float(args.duration_seconds)
                sample_interval = (
                    float(args.sample_interval_seconds)
                    if args.sample_interval_seconds is not None
                    else (5.0 if args.duration_seconds <= 60 else 30.0)
                )
                last_sample_at = -sample_interval
                console_subtabs = ("tasks", "memory", "events", "artifacts", "development")

                async def _record_sample() -> None:
                    nonlocal last_sample_at
                    now_elapsed = round(time.monotonic() - soak_t0, 2)
                    metrics = await page.evaluate(BROWSER_METRICS_JS)
                    samples.append(
                        {
                            "elapsed_s": now_elapsed,
                            "iterations": iterations,
                            "js_heap_used_bytes": metrics.get("js_heap_used_bytes"),
                            "wasm_memory_bytes": metrics.get("wasm_memory_bytes"),
                            "dom_node_count": metrics.get("dom_node_count"),
                            "action_latency_ms": _latency_summary(action_latencies_ms),
                            "post_login_console_errors": len(post_login_console_errors),
                            "page_errors": len(page_errors),
                            "http_5xx_count": len(http_5xx_events),
                            "server_rss_kb": _read_proc_rss_kb(os.getpid()),
                        }
                    )
                    last_sample_at = now_elapsed

                async def _timed_action(coro: Any) -> Any:
                    t_a = time.perf_counter()
                    res = await coro
                    action_latencies_ms.append(round((time.perf_counter() - t_a) * 1000.0, 2))
                    return res

                await _record_sample()

                while True:
                    iterations += 1
                    probe_tag = f"SOAK-{iterations:04d}-{secrets.token_hex(3)}"

                    # 1. Chat message send + real SSE streaming verification
                    await _timed_action(_ensure_chat_view(page))
                    tab_switches += 1

                    prior_assistant_count = await page.locator("#v8-message-list .v8-msg[data-role='assistant']").count()
                    await page.locator("#v8-input").fill(f"R11 soak verification message {probe_tag}")
                    t_send = time.perf_counter()
                    async with page.expect_response(
                        lambda r: r.request.method == "POST" and "/messages" in r.url and r.status == 201,
                        timeout=15_000,
                    ):
                        await page.locator("#btn-send").click()
                    await page.wait_for_function(
                        """(tag) => Array.from(document.querySelectorAll("#v8-message-list .v8-msg[data-role='user']"))
                            .some(el => el.innerText.includes(tag))""",
                        arg=probe_tag,
                        timeout=15_000,
                    )
                    chat_messages_sent += 1

                    drive_res = await asyncio.to_thread(
                        stack.drive,
                        rounds=4,
                        AIAGENT_RESOURCE_PROFILE="standard-8g",
                    )
                    if not all(r.returncode == 0 for r in drive_res):
                        raise RuntimeError(f"Runtime worker drive failed: {drive_res[-1].stderr[-500:]}")
                    await page.wait_for_function(
                        """(prevCount) => {
                            const list = document.querySelectorAll("#v8-message-list .v8-msg[data-role='assistant']");
                            return list.length > prevCount && list[list.length - 1].innerText.trim().length > 0;
                        }""",
                        arg=prior_assistant_count,
                        timeout=25_000,
                    )
                    action_latencies_ms.append(round((time.perf_counter() - t_send) * 1000.0, 2))
                    sse_responses_verified += 1

                    # 2. Workspace tab switches + refresh clicks (Settings / Console / Marketplace / Multimodal)
                    await _timed_action(page.locator("#btn-nav-workspace").click())
                    await page.locator(".v8-workspace-hub").wait_for(state="visible", timeout=10_000)

                    await _timed_action(page.locator("button[data-workspace-tab='settings']").click())
                    tab_switches += 1
                    await page.locator("#v8-settings-view").wait_for(timeout=10_000)
                    await _timed_action(page.locator("button[data-workspace-refresh='settings']").click())
                    refresh_clicks += 1

                    await _timed_action(page.locator("button[data-workspace-tab='console']").click())
                    tab_switches += 1
                    await page.locator("#v8-console-view").wait_for(timeout=10_000)
                    subtab = console_subtabs[(iterations - 1) % len(console_subtabs)]
                    await _timed_action(page.locator(f"button[data-console-subtab='{subtab}']").click())
                    await page.locator(f"#v8-console-view[data-subtab='{subtab}']").wait_for(timeout=10_000)
                    await _timed_action(page.locator("button[data-workspace-refresh='console']").click())
                    refresh_clicks += 1

                    await _timed_action(page.locator("button[data-workspace-tab='marketplace']").click())
                    tab_switches += 1
                    await page.locator("#v8-marketplace-view").wait_for(timeout=10_000)
                    await _timed_action(page.locator("button[data-workspace-refresh='marketplace']").click())
                    refresh_clicks += 1

                    await _timed_action(page.locator("button[data-workspace-tab='multimodal']").click())
                    tab_switches += 1
                    await page.locator("#v8-multimodal-view").wait_for(timeout=10_000)
                    await _timed_action(page.locator("button[data-workspace-refresh='multimodal']").click())
                    refresh_clicks += 1

                    # Return to Chat
                    await _timed_action(_ensure_chat_view(page))
                    tab_switches += 1

                    # 3. Periodic page reload & session/message persistence verification
                    if iterations == 1 or iterations % 3 == 0:
                        t_reload = time.perf_counter()
                        await page.reload(wait_until="networkidle", timeout=30_000)
                        await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=20_000)
                        await _ensure_chat_view(page)
                        await page.wait_for_function(
                            """(tag) => Array.from(document.querySelectorAll("#v8-message-list .v8-msg[data-role='user']"))
                                .some(el => el.innerText.includes(tag))""",
                            arg=probe_tag,
                            timeout=15_000,
                        )
                        action_latencies_ms.append(round((time.perf_counter() - t_reload) * 1000.0, 2))
                        reloads_verified += 1

                    elapsed_now = time.monotonic() - soak_t0
                    if elapsed_now - last_sample_at >= sample_interval:
                        await _record_sample()

                    if time.monotonic() >= deadline:
                        break

                # Final sample at end of soak
                await _record_sample()
                await context.close()
            finally:
                await browser.close()

        if len(post_login_console_errors) > 0:
            failure_reasons.append(f"post_login_console_errors={len(post_login_console_errors)} (must be 0)")
        if len(page_errors) > 0:
            failure_reasons.append(f"page_errors={len(page_errors)} (must be 0)")
        if len(http_5xx_events) > 0:
            failure_reasons.append(f"http_5xx_count={len(http_5xx_events)} (must be 0)")
        if chat_messages_sent == 0 or sse_responses_verified == 0:
            failure_reasons.append("No chat+SSE iterations completed")
        if reloads_verified == 0:
            failure_reasons.append("No reload persistence checks completed")
        if not sse_stream_seen:
            failure_reasons.append("No SSE stream endpoint response observed")

        verdict = "PASS" if not failure_reasons else "FAIL"
        actual_duration = round(time.monotonic() - soak_t0, 2)
        return {
            "kind": "r11_hf07_reproducible_soak",
            "head_sha": head_sha,
            "wasm_sha256": wasm_sha256,
            "chromium_version": chromium_version,
            "started_at": started_at,
            "finished_at": _iso_utc(),
            "target_duration_seconds": args.duration_seconds,
            "duration_seconds": actual_duration,
            "verdict": verdict,
            "failure_reasons": failure_reasons,
            "iterations": iterations,
            "workload_counts": {
                "chat_messages_sent": chat_messages_sent,
                "sse_responses_verified": sse_responses_verified,
                "tab_switches": tab_switches,
                "refresh_clicks": refresh_clicks,
                "reloads_verified": reloads_verified,
            },
            "pre_login_console_errors_count": len(pre_login_console_errors),
            "pre_login_console_errors": pre_login_console_errors,
            "post_login_console_errors_count": len(post_login_console_errors),
            "post_login_console_errors": post_login_console_errors,
            "page_errors_count": len(page_errors),
            "page_errors": page_errors,
            "http_5xx_count": len(http_5xx_events),
            "http_5xx_events": http_5xx_events,
            "action_latency_ms": _latency_summary(action_latencies_ms),
            "samples": samples,
        }
    finally:
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=5.0)
        if sock is not None:
            sock.close()
        if stack is not None:
            stack.close()
        for db in dbs.values():
            try:
                db.close()
            except Exception:
                pass
        try:
            with connect(pg_url) as conn:
                conn.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
        except Exception:
            pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="HF-07 Reproducible R11 Soak Runner")
    parser.add_argument(
        "--duration-seconds",
        type=float,
        default=3600.0,
        help="Soak duration in seconds (default: 3600)",
    )
    parser.add_argument(
        "--output-json",
        required=True,
        help="Output path for structured JSON evidence",
    )
    parser.add_argument(
        "--sample-interval-seconds",
        type=float,
        default=None,
        help="Metrics snapshot interval in seconds (default: 5s for <=60s runs, 30s otherwise)",
    )
    parser.add_argument(
        "--pg-url",
        default=None,
        help="PostgreSQL superuser DSN (defaults to AIAGENT_TEST_PG_URL)",
    )
    parser.add_argument(
        "--rust-web-dist-dir",
        default=None,
        help="Path to compiled Rust/WASM dist dir (defaults to AIAGENT_RUST_WEB_DIST_DIR or client-ui-rs/dist/rust-web)",
    )
    args = parser.parse_args()

    out_path = Path(args.output_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    report = asyncio.run(_run_soak(args))
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(
        f"R11_SOAK_RESULT verdict={report['verdict']} duration_s={report['duration_seconds']} "
        f"iterations={report['iterations']} pre_login_errors={report['pre_login_console_errors_count']} "
        f"post_login_errors={report['post_login_console_errors_count']} page_errors={report['page_errors_count']} "
        f"http_5xx={report['http_5xx_count']} latency_p50_ms={report['action_latency_ms']['p50']} "
        f"latency_p95_ms={report['action_latency_ms']['p95']} output={out_path}"
    )
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
