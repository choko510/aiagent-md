"""Spaces V8 Wave 4 Mobile Responsive, Japanese IME/A11y & CUI-T18 WASM Exclusion E2E suite.

Covers:
1. Mobile Responsive Matrix across 390x844 (portrait phone), 844x390 (landscape phone),
   360x800 (small Android Web viewport), and 768x1024 (tablet):
   - Zero horizontal overflow (scrollWidth <= clientWidth) in Home, Mobile Nav drawer,
     Space channel view, and Right Panel.
   - Safe-area inset CSS rules & .v8-mobile-safe-root active.
   - >= 44px touch targets on 390x844 (and <= 768px) for rail icons, header toggles,
     composer send, channel rows, and protected stop/approval controls.
2. Mobile Japanese IME & Keyboard Access (390x844):
   - CDP Input.imeSetComposition Enter guard ("かな変換" does NOT submit prematurely;
     "確定テキスト" submits cleanly).
   - ARIA landmarks (navigation, main, region, complementary) and :focus-visible outline.
3. CUI-T18 Dynamic WASM / Guest Exclusion Policy Verification:
   - Static inspection of built web/dist, web/package.json, and client-ui-rs Cargo configs
     to assert zero WASM guest execution runtime is bundled or configured.
   - GET /v1/ui/studio/state policy.wasmEnabled === false & tier2DisabledReason === "WASM_DISABLED_WAVE5".
   - POST /v1/ui/studio/generate with packageKind "wasm", "mcp-html", "tier2-wasm" -> 403 WASM_DISABLED_WAVE5,
     and fallback keeps Spaces V8 UI usable.
   - UI Studio modal renders v8-studio-wasm-disabled-badge cleanly on 390x844 mobile without overflow.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import secrets
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from aiagent_api.app import create_app
from aiagent_api.ui_customization_routes import InMemoryUiCustomizationStore
from aiagent_api.ui_spaces_routes import InMemoryUiSpacesStore
from aiagent_core.commands import Scope
from aiagent_domain.canonical import sha256_bytes
from fastapi import FastAPI

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = REPO_ROOT / "web"
DIST_DIR = WEB_DIR / "dist"
RUST_DIR = REPO_ROOT / "client-ui-rs"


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


class _Wave4E2EDb:
    """Minimal Database stub backing `create_app` cookie/token auth for Playwright E2E."""

    def __init__(self) -> None:
        self.tokens: dict[bytes, dict[str, str]] = {}
        self.sessions: dict[bytes, dict[str, Any]] = {}

    def register_token(self, token: str, *, tenant_id: str, user_id: str, workspace_id: str) -> None:
        self.tokens[sha256_bytes(token.encode("utf-8"))] = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "workspace_id": workspace_id,
        }

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        if "resolve_api_token" in sql and params:
            return self.tokens.get(params[0])
        if "create_web_session" in sql and len(params) >= 5:
            token_sha, _sess_id, sess_sha, csrf_tok, ttl_s = params[:5]
            tok_row = self.tokens.get(token_sha)
            if tok_row is None:
                return None
            expires_at = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=int(ttl_s))
            rec = {
                "tenant_id": tok_row["tenant_id"],
                "user_id": tok_row["user_id"],
                "workspace_id": tok_row["workspace_id"],
                "csrf_token": csrf_tok,
                "expires_at": expires_at,
            }
            self.sessions[sess_sha] = rec
            return rec
        if "resolve_web_session" in sql and params:
            rec = self.sessions.get(params[0])
            if rec is None:
                return None
            if rec["expires_at"] <= dt.datetime.now(dt.UTC):
                self.sessions.pop(params[0], None)
                return None
            return rec
        if "revoke_web_session" in sql and params:
            self.sessions.pop(params[0], None)
            return {"revoke_web_session": True}
        return None

    @contextmanager
    def tx(self, tenant: str | None = None):
        del tenant

        class _Cur:
            def execute(self, sql: str, params: Any = None):
                del sql, params
                return self

            def fetchall(self) -> list[dict[str, Any]]:
                return []

            def fetchone(self) -> dict[str, Any] | None:
                return None

        yield _Cur()

    def close(self) -> None:
        return None


def _build_wave4_e2e_env(
    dist_dir: Path,
) -> tuple[FastAPI, InMemoryUiSpacesStore, InMemoryUiCustomizationStore, dict[str, str], dict[str, str]]:
    db = _Wave4E2EDb()
    spaces_store = InMemoryUiSpacesStore()
    studio_store = InMemoryUiCustomizationStore()

    owner_a = {
        "token": f"aiag_wave4_e2e_{secrets.token_hex(8)}",
        "tenant_id": "019a4bc3-4d5e-7abc-8def-123456789001",
        "user_id": "019a4bc3-4d5e-7abc-8def-123456789002",
        "workspace_id": "019a4bc3-4d5e-7abc-8def-123456789003",
    }
    db.register_token(
        owner_a["token"],
        tenant_id=owner_a["tenant_id"],
        user_id=owner_a["user_id"],
        workspace_id=owner_a["workspace_id"],
    )

    scope_a = Scope(owner_a["tenant_id"], owner_a["user_id"], owner_a["workspace_id"])
    sp, ch = spaces_store.create_space(
        scope_a,
        name="Mobile Ops Space",
        icon="📱",
        accent=None,
        description="Mobile & Policy Audit Space",
        pinned=False,
    )
    spaces_store.create_message(
        scope_a,
        channel_id=ch["id"],
        thread_id=None,
        role="assistant",
        content=(
            "Welcome to Mobile Ops Space.\n\n"
            "```python\n"
            "print('responsive_layout_long_token_without_spaces_0123456789abcdef0123456789abcdef')\n"
            "```"
        ),
        artifact_ids=[],
        ui_surface=None,
        idempotency_key="wave4-seed-msg-1",
    )

    app = create_app(
        db,  # type: ignore[arg-type]
        web_dist_dir=dist_dir,
        ui_spaces_store=spaces_store,
        ui_customization_store=studio_store,
        model_catalog_provider=lambda _tid: {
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
                }
            ],
        },
    )
    return app, spaces_store, studio_store, owner_a, {"space_id": sp["id"], "channel_id": ch["id"]}


async def _assert_no_horizontal_overflow(page: Any, context_label: str) -> None:
    metrics = await page.evaluate(
        """() => ({
          scrollWidth: document.documentElement.scrollWidth,
          clientWidth: document.documentElement.clientWidth,
          innerWidth: window.innerWidth,
        })"""
    )
    assert metrics["scrollWidth"] <= metrics["clientWidth"], (
        f"Horizontal overflow at {context_label}: "
        f"scrollWidth={metrics['scrollWidth']} > clientWidth={metrics['clientWidth']}"
    )


async def _assert_min_touch_target(locator: Any, label: str, *, min_px: float = 44.0) -> None:
    await locator.wait_for(state="visible", timeout=10000)
    box = await locator.bounding_box()
    assert box is not None, f"Missing bounding box for {label}"
    assert box["width"] >= min_px, f"{label} width {box['width']}px < {min_px}px"
    assert box["height"] >= min_px, f"{label} height {box['height']}px < {min_px}px"


def test_cui_t18_static_wasm_guest_exclusion_audit() -> None:
    """CUI-T18 part 1: Assert zero WASM guest execution runtime in built web/dist, web/package.json, and client-ui-rs."""
    assert (DIST_DIR / "index.html").is_file(), "Run `npm --prefix web run build` before Wave 4 tests"

    # 1) No .wasm binary assets anywhere in web/dist
    wasm_files = list(DIST_DIR.rglob("*.wasm"))
    assert wasm_files == [], f"Unexpected .wasm artifacts in web/dist: {wasm_files}"

    # 2) Inspect built JS/HTML/CSS/manifest in web/dist for guest WASM execution runtimes
    forbidden_runtime_re = re.compile(
        r"\bwasmtime\b|\bwasmer\b|\bwasm[-_]bindgen\b|\bextism\b|WebAssembly\.(?:instantiate|instantiateStreaming|compile)",
        re.IGNORECASE,
    )
    dist_hits: list[tuple[str, str]] = []
    for path in DIST_DIR.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in {".js", ".mjs", ".html", ".css", ".json"}:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        m = forbidden_runtime_re.search(text)
        if m:
            dist_hits.append((path.relative_to(REPO_ROOT).as_posix(), m.group(0)))
    assert dist_hits == [], f"Forbidden WASM guest runtime pattern in web/dist: {dist_hits}"

    # 3) Verify built CSS contains safe-area insets and >= 44px mobile rules from spaces-v8-mobile.css
    css_bundles = list((DIST_DIR / "assets").glob("SpacesV8App-*.css"))
    assert css_bundles, "Expected compiled SpacesV8App CSS bundle in web/dist/assets"
    css_text = "\n".join(p.read_text(encoding="utf-8") for p in css_bundles)
    assert "safe-area-inset-top" in css_text
    assert "safe-area-inset-bottom" in css_text
    assert "v8-mobile-safe-root" in css_text
    assert "768px" in css_text

    # 4) Inspect web/package.json dependencies for WASM guest runtimes
    pkg_json = json.loads((WEB_DIR / "package.json").read_text(encoding="utf-8"))
    all_deps = {
        **pkg_json.get("dependencies", {}),
        **pkg_json.get("devDependencies", {}),
    }
    for dep_name in all_deps:
        lower = dep_name.lower()
        assert not any(k in lower for k in ("wasmtime", "wasmer", "wasm-bindgen", "extism", "wasm")), (
            f"Forbidden WASM dependency in web/package.json: {dep_name}"
        )

    # 5) Inspect client-ui-rs Cargo.toml manifests & Cargo.lock for WASM guest host runtimes.
    # Distinguish trusted first-party static Web app WASM (strictly limited to client-app-web)
    # from Wave 5 dynamic guest WASM host runtimes (forbidden everywhere).
    trusted_static_web_wasm_crates = frozenset({"crates/client-app-web/Cargo.toml"})
    cargo_files = [RUST_DIR / "Cargo.toml", *RUST_DIR.glob("crates/*/Cargo.toml")]
    for cargo_toml in cargo_files:
        assert cargo_toml.is_file()
        rel_manifest = cargo_toml.relative_to(RUST_DIR).as_posix()
        toml_lower = cargo_toml.read_text(encoding="utf-8").lower()
        for forbidden_guest in ("wasmtime", "wasmer", "extism", "wasmi", "wasm3"):
            assert re.search(rf"\b{re.escape(forbidden_guest)}\b", toml_lower) is None, (
                f"Forbidden guest WASM host crate {forbidden_guest} in {cargo_toml}"
            )
        if rel_manifest not in trusted_static_web_wasm_crates:
            assert "wasm-bindgen" not in toml_lower, (
                f"wasm-bindgen is only permitted in trusted static web crate {sorted(trusted_static_web_wasm_crates)}, "
                f"found in {cargo_toml}"
            )

    # Verify client-app-web enforces CUI-T18 static-only guard and forbids dynamic guest WASM / eval
    cui_guard_rs = RUST_DIR / "crates/client-app-web/src/cui_t18_guard.rs"
    assert cui_guard_rs.is_file(), "client-app-web must retain CUI-T18 static-only separation guard"
    guard_text = cui_guard_rs.read_text(encoding="utf-8")
    assert "DynamicGuestWasmForbidden" in guard_text or "guest" in guard_text.lower()

    bootstrap_mjs = RUST_DIR / "crates/client-app-web/web-shell/bootstrap.mjs"
    assert bootstrap_mjs.is_file()
    bootstrap_text = bootstrap_mjs.read_text(encoding="utf-8")
    assert "eval(" not in bootstrap_text and "new Function" not in bootstrap_text
    assert "./pkg/client_app_web.js" in bootstrap_text

    cargo_lock = RUST_DIR / "Cargo.lock"
    if cargo_lock.is_file():
        lock_text = cargo_lock.read_text(encoding="utf-8")
        for forbidden_pkg in ('name = "wasmtime"', 'name = "wasmer"', 'name = "extism"', 'name = "wasmi"'):
            assert forbidden_pkg not in lock_text, f"Forbidden guest WASM package {forbidden_pkg} in Cargo.lock"


def test_wave4_mobile_responsive_ime_a11y_and_cui_t18_e2e() -> None:
    """Real Chromium E2E across 390x844, 844x390, 360x800, 768x1024 + Japanese IME + ARIA + CUI-T18."""
    playwright_async = pytest.importorskip("playwright.async_api")
    async_playwright = playwright_async.async_playwright
    assert (DIST_DIR / "index.html").is_file(), "Run `npm --prefix web run build` before Playwright tests"

    app, _spaces_store, _studio_store, owner_a, ids = _build_wave4_e2e_env(DIST_DIR)
    port, srv, th, sock = _start_uvicorn_thread(app)
    base_url = f"http://127.0.0.1:{port}"

    async def _drive() -> None:
        page_errors: list[str] = []

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)

            try:
                # ================================================================
                # Part A: Mobile Responsive Matrix (390x844, 844x390, 360x800, 768x1024)
                # ================================================================
                matrix = [
                    ("portrait_phone_390x844", 390, 844, True),
                    ("landscape_phone_844x390", 844, 390, False),
                    ("small_android_360x800", 360, 800, True),
                    ("tablet_768x1024", 768, 1024, False),
                ]

                for label, vw, vh, uses_mobile_drawer in matrix:
                    ctx = await browser.new_context(
                        viewport={"width": vw, "height": vh},
                        locale="ja-JP",
                        has_touch=True,
                    )
                    page = await ctx.new_page()
                    page.on("pageerror", lambda err: page_errors.append(f"[{label}] {err}"))
                    try:
                        await page.goto(f"{base_url}/?ui=v8", wait_until="networkidle")
                        await page.get_by_test_id("v8-auth-gate").wait_for(timeout=10000)
                        await _assert_no_horizontal_overflow(page, f"{label}:auth_gate")

                        # Verify mobile safe-area root class is mounted
                        shell_class = await page.get_by_test_id("v8-shell-root").get_attribute("class") or ""
                        assert "v8-mobile-safe-root" in shell_class

                        # Login
                        await page.get_by_test_id("v8-login-token-input").fill(owner_a["token"])
                        await page.get_by_test_id("v8-login-submit-btn").click()
                        await (
                            page.get_by_test_id("v8-auth-status-badge")
                            .get_by_text("AUTHENTICATED")
                            .wait_for(timeout=10000)
                        )

                        # 1) Home state
                        await _assert_no_horizontal_overflow(page, f"{label}:home")

                        # 2) Mobile Nav drawer (<=600px) OR persistent left rail (>600px)
                        if uses_mobile_drawer:
                            await page.get_by_test_id("v8-mobile-nav-toggle").click()
                            await page.get_by_test_id("v8-channels-home-mobile").wait_for(state="visible", timeout=5000)
                            await _assert_no_horizontal_overflow(page, f"{label}:home_nav_drawer")

                            # Verify drawer sizing fits viewport cleanly
                            rail_box = await page.get_by_test_id("v8-rail").bounding_box()
                            home_drawer_box = await page.get_by_test_id("v8-channels-home-mobile").bounding_box()
                            assert rail_box and home_drawer_box
                            assert rail_box["x"] >= 0
                            assert home_drawer_box["x"] + home_drawer_box["width"] <= vw + 1

                            # On 390x844, verify >= 44px touch targets on rail icons & drawer controls
                            if (vw, vh) == (390, 844):
                                for tid in (
                                    "v8-rail-home",
                                    "v8-rail-activity",
                                    f"v8-rail-space-{ids['space_id']}",
                                    "v8-rail-create",
                                    "v8-rail-theme-cycle",
                                    "v8-rail-settings",
                                    "v8-close-nav",
                                ):
                                    await _assert_min_touch_target(page.get_by_test_id(tid), f"{label}:{tid}")

                            # Open Space from inside the drawer
                            await page.get_by_test_id(f"v8-rail-space-{ids['space_id']}").click()
                            await (
                                page.get_by_test_id("v8-feed")
                                .get_by_text("Welcome to Mobile Ops Space")
                                .wait_for(timeout=10000)
                            )
                            await _assert_no_horizontal_overflow(page, f"{label}:space_channel")

                            # Re-open drawer in Space mode and verify ChannelSidebar + channel row >= 44px on 390x844
                            await page.get_by_test_id("v8-mobile-nav-toggle").click()
                            await page.get_by_test_id("v8-channels").wait_for(state="visible", timeout=5000)
                            await _assert_no_horizontal_overflow(page, f"{label}:space_nav_drawer")
                            if (vw, vh) == (390, 844):
                                await _assert_min_touch_target(
                                    page.get_by_test_id(f"v8-channel-{ids['channel_id']}"),
                                    f"{label}:channel_row",
                                )
                                await _assert_min_touch_target(
                                    page.get_by_test_id("v8-close-drawer"),
                                    f"{label}:close_drawer",
                                )
                            await page.get_by_test_id(f"v8-channel-{ids['channel_id']}").click()
                        else:
                            # Tablet (768x1024) & Landscape Phone (844x390): rail & channels directly visible
                            await page.get_by_test_id("v8-rail").wait_for(state="visible", timeout=5000)
                            await page.get_by_test_id(f"v8-rail-space-{ids['space_id']}").click()
                            await page.get_by_test_id("v8-channels").wait_for(state="visible", timeout=5000)
                            await (
                                page.get_by_test_id("v8-feed")
                                .get_by_text("Welcome to Mobile Ops Space")
                                .wait_for(timeout=10000)
                            )
                            await _assert_no_horizontal_overflow(page, f"{label}:space_channel")

                        # Verify >= 44px touch targets on 390x844 & 768x1024 (max-width: 768px rule)
                        if vw <= 768:
                            touch_testids = [
                                "v8-toggle-right-panel",
                                "v8-composer-send",
                                "v8-trusted-approval-btn",
                                "v8-trusted-stop-btn",
                            ]
                            if uses_mobile_drawer:
                                touch_testids.append("v8-mobile-nav-toggle")
                            else:
                                touch_testids.extend(
                                    [
                                        "v8-rail-home",
                                        "v8-rail-activity",
                                        f"v8-channel-{ids['channel_id']}",
                                    ]
                                )
                            for tid in touch_testids:
                                await _assert_min_touch_target(page.get_by_test_id(tid), f"{label}:{tid}")

                        # 3) Right Panel open & tab switch
                        await page.get_by_test_id("v8-toggle-right-panel").click()
                        right_panel = page.get_by_test_id("workspace-right-panel")
                        await right_panel.wait_for(state="visible", timeout=10000)
                        panel_box = await right_panel.bounding_box()
                        assert panel_box is not None
                        assert panel_box["width"] <= vw + 1
                        assert panel_box["x"] >= -1
                        await _assert_no_horizontal_overflow(page, f"{label}:right_panel_threads")

                        for tab_id in ("notes", "artifacts", "runs", "extensions"):
                            await page.get_by_test_id(f"right-panel-tab-{tab_id}").click()
                            await _assert_no_horizontal_overflow(page, f"{label}:right_panel_{tab_id}")

                        await page.get_by_test_id("right-panel-close-btn").click()
                    finally:
                        await ctx.close()

                # ================================================================
                # Part B: Mobile 390x844 Japanese IME, Keyboard Access & CUI-T18
                # ================================================================
                mctx = await browser.new_context(
                    viewport={"width": 390, "height": 844},
                    locale="ja-JP",
                    has_touch=True,
                )
                mpage = await mctx.new_page()
                mpage.on("pageerror", lambda err: page_errors.append(f"[mobile_ime_policy] {err}"))
                try:
                    await mpage.goto(f"{base_url}/?ui=v8", wait_until="networkidle")
                    await mpage.get_by_test_id("v8-login-token-input").fill(owner_a["token"])
                    await mpage.get_by_test_id("v8-login-submit-btn").click()
                    await (
                        mpage.get_by_test_id("v8-auth-status-badge")
                        .get_by_text("AUTHENTICATED")
                        .wait_for(timeout=10000)
                    )

                    # Navigate to Space channel on 390x844
                    await mpage.get_by_test_id("v8-mobile-nav-toggle").click()
                    await mpage.get_by_test_id(f"v8-rail-space-{ids['space_id']}").click()
                    await (
                        mpage.get_by_test_id("v8-feed")
                        .get_by_text("Welcome to Mobile Ops Space")
                        .wait_for(timeout=10000)
                    )

                    # 1) Mobile Japanese IME Enter Guard via CDP Input.imeSetComposition
                    cdp = await mctx.new_cdp_session(mpage)
                    composer = mpage.get_by_test_id("v8-composer-input")
                    await composer.focus()
                    await cdp.send(
                        "Input.imeSetComposition",
                        {"text": "かな変換", "selectionStart": 4, "selectionEnd": 4},
                    )
                    await mpage.wait_for_timeout(30)
                    await cdp.send(
                        "Input.dispatchKeyEvent",
                        {"type": "rawKeyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13},
                    )
                    await cdp.send(
                        "Input.dispatchKeyEvent",
                        {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13},
                    )
                    await mpage.wait_for_timeout(120)
                    assert await mpage.get_by_test_id("v8-feed").get_by_text("かな変換").count() == 0, (
                        "IME composition Enter prematurely submitted text!"
                    )

                    await cdp.send("Input.insertText", {"text": "確定テキスト"})
                    await mpage.wait_for_timeout(50)
                    await mpage.keyboard.press("Enter")
                    await mpage.get_by_test_id("v8-feed").get_by_text("確定テキスト").wait_for(timeout=10000)

                    # 2) ARIA landmarks & :focus-visible outline check
                    landmarks = await mpage.evaluate(
                        """() => ({
                          navRail: document.querySelector('#v8-rail')?.getAttribute('aria-label'),
                          main: document.querySelector('#v8-main')?.tagName,
                          mainLabel: document.querySelector('#v8-main')?.getAttribute('aria-label'),
                          trustedRegion: document.querySelector('.v8-trusted-bar')?.getAttribute('role'),
                          trustedLabel: document.querySelector('.v8-trusted-bar')?.getAttribute('aria-label'),
                          sideAside: document.querySelector('#v8-side')?.getAttribute('aria-label'),
                        })"""
                    )
                    assert landmarks["navRail"]
                    assert landmarks["main"] == "MAIN"
                    assert landmarks["mainLabel"]
                    assert landmarks["trustedRegion"] == "region"
                    assert landmarks["trustedLabel"]
                    assert landmarks["sideAside"]

                    # Focus visibility via keyboard Tab
                    toggle_btn = mpage.get_by_test_id("v8-mobile-nav-toggle")
                    await toggle_btn.focus()
                    # Trigger keyboard focus-visible by pressing Tab from previous focusable button
                    await mpage.get_by_test_id("v8-classic-link").focus()
                    await mpage.keyboard.press("Tab")
                    focus_info = await mpage.evaluate(
                        """() => {
                          const el = document.activeElement;
                          if (!el) return null;
                          const st = getComputedStyle(el);
                          return {
                            testid: el.getAttribute('data-testid'),
                            outlineStyle: st.outlineStyle,
                            outlineWidth: st.outlineWidth,
                            matchesFocusVisible: el.matches(':focus-visible'),
                          };
                        }"""
                    )
                    assert focus_info is not None
                    assert focus_info["matchesFocusVisible"] is True
                    assert focus_info["outlineStyle"] != "none"
                    assert float(focus_info["outlineWidth"].replace("px", "")) >= 2.0

                    # Escape closes mobile nav drawer
                    await mpage.get_by_test_id("v8-mobile-nav-toggle").click()
                    await mpage.get_by_test_id("v8-channels").wait_for(state="visible", timeout=5000)
                    await mpage.keyboard.press("Escape")
                    shell_cls_after_esc = await mpage.get_by_test_id("v8-shell-root").get_attribute("class") or ""
                    assert "nav-open" not in shell_cls_after_esc

                    # 3) CUI-T18 API Policy Verification: GET /v1/ui/studio/state
                    studio_state_res = await mpage.evaluate(
                        """async () => {
                          const r = await fetch('/v1/ui/studio/state', { credentials: 'include' });
                          return { status: r.status, body: await r.json() };
                        }"""
                    )
                    assert studio_state_res["status"] == 200
                    policy = studio_state_res["body"].get("policy", {})
                    assert policy.get("wasmEnabled") is False
                    assert policy.get("tier2DisabledReason") == "WASM_DISABLED_WAVE5"

                    # 4) CUI-T18 Fail-Closed 403 WASM_DISABLED_WAVE5 for wasm / mcp-html / tier2-wasm
                    for forbidden_kind in ("wasm", "mcp-html", "tier2-wasm"):
                        gen_res = await mpage.evaluate(
                            """async (pkgKind) => {
                              const s = await fetch('/v1/auth/session', { credentials: 'include' }).then(r => r.json());
                              const r = await fetch('/v1/ui/studio/generate', {
                                method: 'POST',
                                credentials: 'include',
                                headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': s.csrfToken },
                                body: JSON.stringify({ packageKind: pkgKind, prompt: 'execute dynamic guest runtime' })
                              });
                              return { status: r.status, body: await r.json() };
                            }""",
                            forbidden_kind,
                        )
                        assert gen_res["status"] == 403, f"Expected 403 for {forbidden_kind}, got {gen_res}"
                        detail_err = gen_res["body"].get("detail", {}).get("error") or gen_res["body"].get("error")
                        assert detail_err == "WASM_DISABLED_WAVE5", (
                            f"Expected WASM_DISABLED_WAVE5 for {forbidden_kind}, got {gen_res}"
                        )

                    # 5) UI Studio modal on 390x844 mobile shows v8-studio-wasm-disabled-badge & fits without overflow
                    await mpage.get_by_test_id("v8-trusted-studio-btn").click()
                    await mpage.get_by_test_id("v8-studio-modal").wait_for(state="visible", timeout=10000)
                    wasm_badge = mpage.get_by_test_id("v8-studio-wasm-disabled-badge")
                    await wasm_badge.wait_for(state="visible", timeout=10000)
                    assert "WASM / HTML実行 (Tier 2): Wave 5 対象外のため無効" in await wasm_badge.inner_text()
                    await _assert_no_horizontal_overflow(mpage, "390x844:studio_modal")

                    # Verify fallback: normal client-theme generation still works cleanly after 403 rejections
                    await mpage.get_by_test_id("v8-studio-kind").select_option("client-theme")
                    await mpage.get_by_test_id("v8-studio-title").fill("Mobile Safe Theme")
                    await mpage.get_by_test_id("v8-studio-prompt").fill("Clean mobile dark theme with high contrast")
                    await mpage.get_by_test_id("v8-studio-generate-btn").click()
                    await (
                        mpage.get_by_test_id("v8-studio-repair-badge")
                        .get_by_text("PREVIEW_READY")
                        .wait_for(timeout=10000)
                    )
                    await mpage.get_by_test_id("v8-studio-close").click()

                    # Verify Spaces V8 composer remains completely usable after WASM rejection fallback
                    await composer.fill("フォールバック後も送信可能")
                    await mpage.get_by_test_id("v8-composer-send").click()
                    await (
                        mpage.get_by_test_id("v8-feed")
                        .get_by_text("フォールバック後も送信可能")
                        .wait_for(timeout=10000)
                    )
                finally:
                    await mctx.close()

                assert page_errors == [], f"Unexpected browser pageerrors: {page_errors}"
            finally:
                await browser.close()

    try:
        _run(_drive())
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        sock.close()
