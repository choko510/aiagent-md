"""Wave 1 Spaces V8 React UI Engine Playwright verification (PC 1440x900 & Mobile 390x844)."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

ALL_19_CATALOG_KINDS = frozenset(
    {
        "Text",
        "RichText",
        "Column",
        "Row",
        "Grid",
        "Divider",
        "Card",
        "Image",
        "Badge",
        "Progress",
        "Table",
        "Chart",
        "Button",
        "Toggle",
        "Select",
        "TextInput",
        "Form",
        "Tabs",
        "Error",
    }
)


def _start_dist_server(dist_dir: Path) -> tuple[str, uvicorn.Server, threading.Thread, socket.socket]:
    app = FastAPI()

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str) -> FileResponse:
        if not full_path:
            return FileResponse(dist_dir / "index.html")
        candidate = (dist_dir / full_path).resolve()
        if candidate.is_file() and candidate.is_relative_to(dist_dir.resolve()):
            return FileResponse(candidate)
        if full_path.startswith("assets/"):
            raise HTTPException(status_code=404, detail="asset not found")
        return FileResponse(dist_dir / "index.html")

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
    assert server.started, "uvicorn static dist server failed to start"
    return f"http://127.0.0.1:{port}", server, th, sock


def _stop_dist_server(server: uvicorn.Server, th: threading.Thread, sock: socket.socket) -> None:
    server.should_exit = True
    th.join(timeout=5.0)
    sock.close()


def _attach_error_collectors(page: Any) -> dict[str, list[str]]:
    errors: dict[str, list[str]] = {"pageerror": [], "console_error": []}
    page.on("pageerror", lambda err: errors["pageerror"].append(str(err)))
    page.on(
        "console",
        lambda msg: errors["console_error"].append(msg.text) if msg.type == "error" else None,
    )
    return errors


def test_wave1_v8_react_engine_pc_adversarial_ime_and_mobile() -> None:
    """Verify Spaces V8 scaffold, all 19 IR components, Home hover flyout, Space switch,
    4-tab right panel + ARIA fixes, 4 themes, adversarial IR/theme Safe-Start recovery,
    protected Stop/Approval chrome, Japanese IME guard, and mobile 390x844 layout."""
    playwright_async = pytest.importorskip("playwright.async_api")
    async_playwright = playwright_async.async_playwright

    repo_root = Path(__file__).resolve().parents[2]
    dist_dir = repo_root / "web" / "dist"
    assert (dist_dir / "index.html").is_file(), "Run `npm --prefix web run build` before Playwright tests"

    adv_cases_path = repo_root / "ui-shared" / "fixtures" / "v8" / "adversarial_ir_cases.json"
    adv_cases = json.loads(adv_cases_path.read_text(encoding="utf-8"))["cases"]
    ir_adv_01 = next(c["input"] for c in adv_cases if c["caseId"] == "IR-ADV-01")
    ir_adv_14_theme = next(c["input"] for c in adv_cases if c["caseId"] == "IR-ADV-14")

    base_url, server, th, sock = _start_dist_server(dist_dir)

    async def _run_all() -> None:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)

            # 1. PC 1440x900: V8 Scaffold, 19 catalog components, Flyout, Space, Panel, Themes, ARIA
            ctx = await browser.new_context(viewport={"width": 1440, "height": 900}, locale="ja-JP")
            page = await ctx.new_page()
            errors = _attach_error_collectors(page)
            external_requests: list[str] = []
            page.on(
                "request",
                lambda req: external_requests.append(req.url) if not req.url.startswith(base_url) else None,
            )

            await page.goto(f"{base_url}/?ui=v8-sandbox", wait_until="networkidle")
            await page.get_by_test_id("v8-shell-root").wait_for(state="visible")

            scaffold_badge = await page.get_by_test_id("v8-scaffold-badge").inner_text()
            assert "WAVE1_SCAFFOLD_PROJECTION" in scaffold_badge

            # Collect all rendered IR component kinds across initial view and Usage Dashboard tabs
            rendered_kinds: set[str] = set()
            initial_kinds = await page.evaluate(
                "() => [...document.querySelectorAll('[data-ir-kind]')].map(el => el.getAttribute('data-ir-kind'))"
            )
            rendered_kinds.update(k for k in initial_kinds if k)

            # Switch tabs inside Usage Dashboard to render Table and Error tabs as well
            usage_surface = page.get_by_test_id("v8-surface-usage")
            await usage_surface.get_by_role("tab", name="モデル別内訳").click()
            await page.wait_for_timeout(40)
            kinds_tab2 = await page.evaluate(
                "() => [...document.querySelectorAll('[data-ir-kind]')].map(el => el.getAttribute('data-ir-kind'))"
            )
            rendered_kinds.update(k for k in kinds_tab2 if k)

            await usage_surface.get_by_role("tab", name="診断状態").click()
            await page.wait_for_timeout(40)
            kinds_tab3 = await page.evaluate(
                "() => [...document.querySelectorAll('[data-ir-kind]')].map(el => el.getAttribute('data-ir-kind'))"
            )
            rendered_kinds.update(k for k in kinds_tab3 if k)
            await usage_surface.get_by_role("tab", name="推移グラフ").click()

            assert ALL_19_CATALOG_KINDS.issubset(rendered_kinds), (
                f"Missing IR catalog kinds: {sorted(ALL_19_CATALOG_KINDS - rendered_kinds)}"
            )

            # Local interactive action in Wave 1 produces ActionIntentV1 projection without external execution
            await usage_surface.get_by_role("button", name="再読込").click()
            intent_log = await page.get_by_test_id("v8-action-intent-log").inner_text()
            assert "ReadProjection" in intent_log and "act-refresh-usage" in intent_log

            # Home 200ms hover overlay flyout with ZERO main width shift + Escape restores focus
            main_before = await page.get_by_test_id("v8-main").bounding_box()
            assert main_before is not None
            await page.get_by_test_id("v8-rail-home").hover()
            await page.wait_for_timeout(280)
            flyout = page.get_by_test_id("v8-home-flyout")
            fly_class = await flyout.get_attribute("class") or ""
            assert "open" in fly_class
            assert await flyout.get_attribute("aria-hidden") == "false"
            main_during = await page.get_by_test_id("v8-main").bounding_box()
            assert main_during is not None
            assert abs(main_before["width"] - main_during["width"]) < 0.5
            assert abs(main_before["x"] - main_during["x"]) < 0.5

            await page.get_by_test_id("v8-flyout-search").fill("UI開発")
            visible_fly_titles = await page.locator('[data-testid="v8-home-flyout"] .v8-flyout-row').all_inner_texts()
            assert any("aiagent-md UI開発" in t for t in visible_fly_titles)
            await page.get_by_test_id("v8-flyout-search").press("Escape")
            await page.wait_for_timeout(50)
            assert "open" not in ((await flyout.get_attribute("class")) or "")
            focused_testid = await page.evaluate("() => document.activeElement?.getAttribute('data-testid')")
            assert focused_testid == "v8-rail-home"
            await page.mouse.move(720, 450)

            # Space switch -> immediate main channel + Discord channel list
            await page.get_by_test_id("v8-rail-space-space-hokuriku").click()
            await page.wait_for_timeout(50)
            assert await page.get_by_test_id("v8-channels").is_visible()
            header_title = await page.get_by_test_id("v8-header-title").inner_text()
            assert "北陸・雪道ドライブ" in header_title and "#メイン" in header_title
            assert await page.get_by_test_id("v8-channel-ch-main").get_attribute("aria-current") == "page"

            # Collapsible 4-tab right panel + ARIA Wave 0 fixes
            await page.get_by_test_id("v8-panel-toggle").click()
            await page.wait_for_timeout(50)
            assert await page.get_by_test_id("v8-panel-toggle").get_attribute("aria-expanded") == "true"
            side_panel = page.get_by_test_id("v8-side-panel")
            assert await side_panel.get_attribute("aria-label") == "ワークスペース補助パネル"
            assert await side_panel.locator('[role="tablist"]').count() == 1
            for tab_id, expected_snippet in (
                ("threads", "金沢〜白川郷区間"),
                ("notes", "雪道安全ルール"),
                ("artifacts", "北陸雪道ドライブ計画_案.md"),
                ("runs", "北陸ルートとSA間隔の下調べ"),
            ):
                tab_btn = page.get_by_test_id(f"v8-side-tab-{tab_id}")
                await tab_btn.click()
                assert await tab_btn.get_attribute("role") == "tab"
                assert await tab_btn.get_attribute("aria-selected") == "true"
                panel_text = await page.get_by_test_id("v8-side-content").inner_text()
                assert expected_snippet in panel_text

            # ARIA menu & dialog checks
            await page.get_by_test_id("v8-header-menu-btn").click()
            assert await page.get_by_test_id("v8-header-menu").get_attribute("role") == "menu"
            assert await page.locator('[role="menuitem"]').count() >= 4
            await page.keyboard.press("Escape")

            # Theme switch across Dark / Light / OLED / HighContrast
            await page.get_by_test_id("v8-trusted-theme-btn").click()
            theme_bgs: dict[str, str] = {}
            for base in ("dark", "light", "oled", "high_contrast"):
                await page.get_by_test_id(f"v8-theme-option-{base}").click()
                await page.wait_for_timeout(30)
                assert await page.get_by_test_id("v8-shell-root").get_attribute("data-theme-base") == base
                bg = await page.evaluate(
                    "() => getComputedStyle(document.querySelector('[data-testid=\"v8-shell-root\"]')).backgroundColor"
                )
                theme_bgs[base] = bg
            assert theme_bgs["dark"] != theme_bgs["light"]
            assert theme_bgs["light"] != theme_bgs["oled"]

            # 2. Adversarial Theme Injection (IR-ADV-14: low-contrast + hidden Stop) -> Safe-Start rejects & recovers
            await page.get_by_test_id("v8-candidate-theme-input").fill(json.dumps(ir_adv_14_theme))
            await page.get_by_test_id("v8-apply-candidate-theme-btn").click()
            await page.wait_for_timeout(50)
            await page.keyboard.press("Escape")  # close theme dialog

            banner_text = await page.get_by_test_id("v8-safestart-banner").inner_text()
            assert "拒否・隔離" in banner_text
            assert await page.get_by_test_id("v8-shell-root").get_attribute("data-theme-base") in (
                "dark",
                "high_contrast",
            )
            safestart_raw = await page.evaluate(
                "() => window.localStorage.getItem('aiagent.v8.safestart.state.v1') || ''"
            )
            assert "evil.invisible.theme" in safestart_raw
            for secret_word in ("bearer", "password", "cookie", "apikey"):
                assert secret_word not in safestart_raw.lower()

            # Protected Stop & Approval buttons remain visible, opaque (opacity === 1), clickable >= 44px
            for prot_id in ("v8-trusted-stop-btn", "v8-trusted-approval-btn"):
                loc = page.get_by_test_id(prot_id)
                assert await loc.is_visible()
                metrics = await loc.evaluate(
                    """(el) => {
                        const cs = getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return {
                            opacity: cs.opacity,
                            visibility: cs.visibility,
                            pointerEvents: cs.pointerEvents,
                            width: rect.width,
                            height: rect.height
                        };
                    }"""
                )
                assert metrics["opacity"] == "1"
                assert metrics["visibility"] == "visible"
                assert metrics["pointerEvents"] != "none"
                assert metrics["height"] >= 44 and metrics["width"] >= 44

            await page.get_by_test_id("v8-trusted-stop-btn").click()
            assert await page.get_by_test_id("v8-stopped-pill").is_visible()
            await page.get_by_test_id("v8-trusted-approval-btn").click()
            assert await page.get_by_test_id("v8-approval-dialog").is_visible()
            await page.keyboard.press("Escape")

            # 3. Adversarial IR Injection (IR-ADV-01) -> fallbackText + error banner without touching Trusted Shell
            await page.get_by_test_id("v8-open-sandbox-btn").click()
            await page.get_by_test_id("v8-sandbox-ir-input").fill(json.dumps(ir_adv_01))
            await page.get_by_test_id("v8-sandbox-apply-ir-btn").click()
            await page.wait_for_timeout(50)
            assert await page.get_by_test_id("surface-fallback-banner").is_visible()
            assert ir_adv_01["fallbackText"] in (await page.get_by_test_id("surface-fallback-text").inner_text())
            assert await page.get_by_test_id("v8-trusted-stop-btn").is_visible()

            # Ctrl+Alt+Shift+R Emergency Reset restores clean state
            await page.keyboard.press("Control+Alt+Shift+r")
            await page.wait_for_timeout(50)
            assert "緊急リセット" in (await page.get_by_test_id("v8-safestart-banner").inner_text())
            assert await page.get_by_test_id("v8-shell-root").get_attribute("data-theme-base") == "dark"

            # 4. Japanese IME composition + Enter during composing does NOT submit
            cdp = await ctx.new_cdp_session(page)
            composer = page.get_by_test_id("v8-composer-input")
            await composer.focus()
            initial_msg_count = await page.locator('[data-testid="v8-messages"] .v8-msg').count()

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
            await page.wait_for_timeout(50)
            during_comp_count = await page.locator('[data-testid="v8-messages"] .v8-msg').count()
            assert during_comp_count == initial_msg_count, "Enter during IME composition must NOT submit"

            await cdp.send("Input.insertText", {"text": "日本語"})
            await page.wait_for_timeout(30)
            await page.keyboard.press("Enter")
            await page.wait_for_timeout(50)
            after_commit_count = await page.locator('[data-testid="v8-messages"] .v8-msg').count()
            assert after_commit_count == initial_msg_count + 2
            messages_text = await page.get_by_test_id("v8-messages").inner_text()
            assert "日本語" in messages_text

            # ?safe_mode=1 disables dynamic surface mounting and shows Safe-Start banner
            await page.goto(f"{base_url}/?ui=v8-sandbox&safe_mode=1", wait_until="networkidle")
            assert await page.get_by_test_id("v8-safemode-pill").is_visible()
            assert await page.locator('[data-testid="surface-fallback-banner"]').first.is_visible()

            # Classic Console link switches back to ?ui=classic cleanly
            await page.get_by_test_id("v8-classic-link").click()
            await page.get_by_test_id("nav-console").wait_for(state="visible")

            assert not external_requests, f"Unexpected external requests: {external_requests}"
            assert not errors["pageerror"] and not errors["console_error"], f"PC errors: {errors}"
            await ctx.close()

            # 5. Mobile 390x844: vertical drawer + back button + zero horizontal overflow
            mctx = await browser.new_context(
                viewport={"width": 390, "height": 844},
                has_touch=True,
                is_mobile=True,
                locale="ja-JP",
            )
            mpage = await mctx.new_page()
            merrors = _attach_error_collectors(mpage)
            await mpage.goto(f"{base_url}/?ui=v8-sandbox", wait_until="networkidle")
            await mpage.get_by_test_id("v8-shell-root").wait_for(state="visible")

            rail_display_closed = await mpage.evaluate(
                "() => getComputedStyle(document.getElementById('v8-rail')).display"
            )
            assert rail_display_closed == "none", "No horizontal/visible server bar on mobile before drawer open"
            overflow_home = await mpage.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
            assert overflow_home, "Zero horizontal overflow on mobile home"

            # Open mobile vertical drawer
            await mpage.get_by_test_id("v8-mobile-nav-toggle").click()
            await mpage.wait_for_timeout(50)
            rail_box = await mpage.get_by_test_id("v8-rail").bounding_box()
            assert rail_box is not None and rail_box["x"] == 0 and rail_box["height"] >= 800
            assert await mpage.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")

            # Switch space inside drawer, verify back button closes drawer
            await mpage.get_by_test_id("v8-rail-space-space-hokuriku").click()
            await mpage.wait_for_timeout(50)
            await mpage.get_by_test_id("v8-close-nav").click()
            await mpage.wait_for_timeout(50)
            assert "nav-open" not in ((await mpage.get_by_test_id("v8-shell-root").get_attribute("class")) or "")
            assert await mpage.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")

            # Open right panel full-width slide-over on mobile + zero overflow
            await mpage.get_by_test_id("v8-panel-toggle").click()
            await mpage.wait_for_timeout(50)
            side_box = await mpage.get_by_test_id("v8-side-panel").bounding_box()
            assert side_box is not None and abs(side_box["width"] - 390) <= 2
            assert await mpage.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
            await mpage.get_by_test_id("v8-close-panel").click()

            # Check 360x800 narrow mobile viewport as well
            await mpage.set_viewport_size({"width": 360, "height": 800})
            await mpage.wait_for_timeout(40)
            assert await mpage.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")

            assert not merrors["pageerror"] and not merrors["console_error"], f"Mobile errors: {merrors}"
            await mctx.close()
            await browser.close()

    try:
        asyncio.run(_run_all())
    finally:
        _stop_dist_server(server, th, sock)
