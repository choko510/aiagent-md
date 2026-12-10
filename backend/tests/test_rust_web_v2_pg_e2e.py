"""Real PostgreSQL 15 + FastAPI + Headless Chromium E2E test for AI Customization Platform 2.0 (R10-02 & R10-05).

All product flows are driven exclusively through real browser DOM interactions
(login form submit, Studio 2.0 prompt input & buttons, Extension Manager buttons, page reload)
routed through Rust/WASM (`browser_executor.rs::wasm_net`) — zero `page.evaluate("fetch(...)")` shortcuts.
"""

from __future__ import annotations

import asyncio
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

try:
    from conftest import PgEnv
except ModuleNotFoundError:
    from tests.conftest import PgEnv

pytestmark = pytest.mark.pg

ALL_16_SLOTS: tuple[str, ...] = (
    "navigation.items",
    "chat.header.actions",
    "chat.header.widgets",
    "chat.message.actions",
    "chat.message.footer",
    "composer.actions",
    "composer.shortcuts",
    "workspace.panels",
    "workspace.dashboard",
    "home.widgets",
    "home.layout",
    "settings.sections",
    "mobile.bottom_navigation",
    "app.routes",
    "command.palette",
    "notifications.items",
)


def _start_uvicorn_thread(
    app: Any, host: str = "127.0.0.1"
) -> tuple[int, uvicorn.Server, threading.Thread, socket.socket]:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.bind((host, 0))
    sock.listen(128)
    port = int(sock.getsockname()[1])
    cfg = uvicorn.Config(app, host=host, port=port, log_level="warning")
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


def test_pg_chromium_rust_wasm_platform_v2_studio_lifecycle_and_reload(
    pg: PgEnv,
    dbs: dict[str, Database],
) -> None:
    """Real PG15 + FastAPI + Chromium E2E:
    1. Login via real DOM form.
    2. Assert all 16 Platform 2.0 slot product anchors exist in live DOM & trusted shell is immutable.
    3. Open Studio -> Studio Generate -> Approve -> Activate -> LKG Promote -> Sync -> Toggle Disable.
    4. Reload page -> verify persisted PG15 state is restored automatically in the DOM.
    5. Verify real PostgreSQL 15 tables (`ui_workspace_config_head`, `ui_extension_installations`, `ui_device_sync_state`).
    """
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

    tenant = admin.provision_tenant(pg.owner)
    app = create_app(
        dbs["api"],
        rust_web_dist_dir=rust_dist,
        rust_web_enabled=True,
    )
    bind_host = os.environ.get("AIAGENT_E2E_BIND_HOST", "127.0.0.1")
    port, srv, th, sock = _start_uvicorn_thread(app, host=bind_host)
    url_host = f"[{bind_host}]" if ":" in bind_host else bind_host
    base_url = f"http://{url_host}:{port}"

    async def _drive() -> dict[str, Any]:
        page_errors: list[str] = []
        v2_api_trace: list[tuple[str, str, int]] = []
        launch_kw: dict[str, Any] = {
            "headless": True,
            "args": [
                "--no-sandbox",
                "--disable-dev-shm-usage",
                f"--unsafely-treat-insecure-origin-as-secure={base_url}",
            ],
        }
        exe = _resolve_chromium_executable()
        if exe and os.environ.get("AIAGENT_USE_SYSTEM_CHROMIUM") == "1":
            launch_kw["executable_path"] = exe

        async with async_playwright() as p:
            browser = await p.chromium.launch(**launch_kw)
            try:
                context = await browser.new_context(viewport={"width": 1280, "height": 860}, locale="ja-JP")
                page = await context.new_page()
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                def _on_resp(r: Any) -> None:
                    if "/v1/ui/v2/" in r.url:
                        path = r.url.split("/v1/ui/v2/", 1)[1]
                        v2_api_trace.append((r.request.method, f"/v1/ui/v2/{path}", r.status))

                page.on("response", _on_resp)

                # 1. Boot & Login through real DOM form
                resp = await page.goto(f"{base_url}/", wait_until="networkidle")
                assert resp is not None and resp.status == 200
                await page.locator("#v8-login-view:not([hidden])").wait_for(timeout=15000)

                await page.locator("#v8-login-token").fill(tenant["token"])
                await page.locator("#btn-login-submit").click()
                await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=15000)

                # 2. Verify all 16 product slot anchors exist in live DOM & trusted shell is intact
                for slot in ALL_16_SLOTS:
                    cnt = await page.locator(f'[data-product-anchor="{slot}"]').count()
                    assert cnt >= 1, f"Missing live product anchor for slot {slot}"
                assert await page.locator("#v8-trusted-shell #btn-emergency-stop").count() == 1

                # 3. Navigate to Studio tab via real click
                await page.locator("#btn-nav-studio").click()
                await page.locator("#v8-studio:not([hidden])").wait_for(timeout=10000)
                await page.locator("#v8-customization-v2-panel").wait_for(timeout=10000)

                # 4. Studio 2.0 Generate Draft (real input + button click -> POST /v1/ui/v2/studio/generate)
                await page.locator("#v2-studio-prompt-input").fill("Add a compact context meter widget")
                await page.locator('[data-v2-studio-action="generate"]').click()
                await page.wait_for_function(
                    """() => {
                        const sec = document.querySelector('.v2-studio');
                        return sec && sec.getAttribute('data-pending') === 'false'
                            && (sec.getAttribute('data-candidate-release-id') || '').length > 0;
                    }""",
                    timeout=15000,
                )
                release_id = await page.locator(".v2-studio").get_attribute("data-candidate-release-id")
                assert release_id and len(release_id) > 8

                # 5. Approve Digest (real button click -> POST /v1/ui/v2/releases/{id}/approve)
                await page.locator('[data-v2-studio-action="approve"]').click()
                await page.wait_for_function(
                    """() => {
                        const st = document.querySelector('.v2-studio-status');
                        return st && st.getAttribute('data-v2-pending') === 'false'
                            && (st.textContent || '').includes('Approved release');
                    }""",
                    timeout=15000,
                )

                # 6. Activate Release (real button click -> POST /v1/ui/v2/releases/{id}/activate + GET /v1/ui/v2/state)
                await page.locator('[data-v2-studio-action="activate"]').click()
                await page.wait_for_function(
                    """() => {
                        const items = document.querySelectorAll('.v2-installed-item');
                        const bar = document.querySelector('.v2-sync-bar');
                        const rev = bar ? Number(bar.getAttribute('data-config-revision') || '0') : 0;
                        return items.length >= 1 && rev >= 2;
                    }""",
                    timeout=15000,
                )

                # 7. Promote LKG (real button click -> POST /v1/ui/v2/lkg/promote)
                await page.locator('[data-v2-mgr-action="promote-lkg"]').click()
                await page.wait_for_function(
                    """() => {
                        const st = document.querySelector('.v2-studio-status');
                        return st && st.getAttribute('data-v2-pending') === 'false';
                    }""",
                    timeout=15000,
                )

                # 8. Device Sync (real button click -> POST /v1/ui/v2/devices/sync)
                await page.locator('[data-v2-mgr-action="sync"]').click()
                await page.wait_for_function(
                    """() => {
                        const st = document.querySelector('.v2-studio-status');
                        return st && st.getAttribute('data-v2-pending') === 'false';
                    }""",
                    timeout=15000,
                )

                # 9. Toggle Extension -> Disabled (real button click -> POST /v1/ui/v2/extensions/{ext_id}/disable)
                await page.locator('.v2-installed-item [data-v2-mgr-action="toggle"]').first.click()
                await page.wait_for_function(
                    """() => {
                        const item = document.querySelector('.v2-installed-item');
                        return item && item.getAttribute('data-status') === 'disabled';
                    }""",
                    timeout=15000,
                )

                rev_before_reload = int(
                    (await page.locator(".v2-sync-bar").get_attribute("data-config-revision")) or "0"
                )
                assert rev_before_reload >= 2

                # 10. Real Page Reload -> verify persisted PG15 state is restored automatically
                await page.reload(wait_until="networkidle")
                await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=15000)
                await page.locator("#btn-nav-studio").click()
                await page.locator("#v8-studio:not([hidden])").wait_for(timeout=10000)
                await page.wait_for_function(
                    """(expectedRev) => {
                        const bar = document.querySelector('.v2-sync-bar');
                        const item = document.querySelector('.v2-installed-item');
                        const rev = bar ? Number(bar.getAttribute('data-config-revision') || '0') : 0;
                        return rev >= expectedRev && item && item.getAttribute('data-status') === 'disabled';
                    }""",
                    arg=rev_before_reload,
                    timeout=15000,
                )

                return {
                    "release_id": release_id,
                    "rev_before_reload": rev_before_reload,
                    "page_errors": page_errors,
                    "v2_api_trace": v2_api_trace,
                }
            finally:
                await browser.close()

    try:
        result = asyncio.run(_drive())
    finally:
        srv.should_exit = True
        th.join(timeout=5.0)
        sock.close()

    assert result["page_errors"] == [], f"Unexpected browser page errors: {result['page_errors']}"

    # Verify real HTTP calls hit /v1/ui/v2/* with 2xx status
    methods_paths = [(m, p, s) for (m, p, s) in result["v2_api_trace"]]
    assert any(m == "POST" and p == "/v1/ui/v2/studio/generate" and s == 201 for m, p, s in methods_paths), (
        methods_paths
    )
    assert any(m == "POST" and p.endswith("/approve") and s == 200 for m, p, s in methods_paths), methods_paths
    assert any(m == "POST" and p.endswith("/activate") and s == 200 for m, p, s in methods_paths), methods_paths
    assert any(m == "POST" and p == "/v1/ui/v2/lkg/promote" and s == 200 for m, p, s in methods_paths), methods_paths
    assert any(m == "POST" and p == "/v1/ui/v2/devices/sync" and s == 200 for m, p, s in methods_paths), methods_paths
    assert any(m == "POST" and p.endswith("/disable") and s == 200 for m, p, s in methods_paths), methods_paths
    assert sum(1 for m, p, s in methods_paths if m == "GET" and p == "/v1/ui/v2/state" and s == 200) >= 2

    # Verify real PostgreSQL 15 persistence
    with dbs["owner"].conn() as conn:
        head_row = conn.execute(
            "SELECT config_revision, lkg_snapshot_id FROM agent.ui_workspace_config_head "
            "WHERE tenant_id = %s AND owner_user_id = %s",
            (tenant["tenantId"], tenant["userId"]),
        ).fetchone()
        assert head_row is not None
        assert int(head_row["config_revision"]) >= result["rev_before_reload"]
        assert head_row["lkg_snapshot_id"] is not None

        inst_rows = conn.execute(
            "SELECT extension_id, enabled FROM agent.ui_extension_installations "
            "WHERE tenant_id = %s AND owner_user_id = %s",
            (tenant["tenantId"], tenant["userId"]),
        ).fetchall()
        assert len(inst_rows) >= 1
        assert any(row["enabled"] is False for row in inst_rows)

        sync_rows = conn.execute(
            "SELECT device_id, platform FROM agent.ui_device_sync_state WHERE tenant_id = %s AND owner_user_id = %s",
            (tenant["tenantId"], tenant["userId"]),
        ).fetchall()
        assert len(sync_rows) >= 1
        assert sync_rows[0]["platform"] == "web"
