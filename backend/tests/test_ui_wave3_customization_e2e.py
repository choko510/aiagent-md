"""Spaces V8 Wave 3 AI Customization Studio real Chromium Playwright E2E suite.

Covers: CUI-T07, CUI-T08, CUI-T09, CUI-T10, CUI-T14 subset, CUI-T19, CUI-T22, V8-T06, V8-T13.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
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


class _StudioE2EDb:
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


def _build_studio_e2e_env(
    dist_dir: Path,
    *,
    wired_gateway: bool = True,
) -> tuple[FastAPI, InMemoryUiSpacesStore, InMemoryUiCustomizationStore, dict[str, str]]:
    from aiagent_gateways.model_gateway import ModelGateway, Route
    from aiagent_gateways.providers import FakeModelProvider

    db = _StudioE2EDb()
    spaces_store = InMemoryUiSpacesStore()
    studio_store = InMemoryUiCustomizationStore()

    owner_a = {
        "token": f"aiag_studio_e2e_{secrets.token_hex(8)}",
        "tenant_id": "019a3bc3-4d5e-7abc-8def-123456789001",
        "user_id": "019a3bc3-4d5e-7abc-8def-123456789002",
        "workspace_id": "019a3bc3-4d5e-7abc-8def-123456789003",
    }
    db.register_token(
        owner_a["token"],
        tenant_id=owner_a["tenant_id"],
        user_id=owner_a["user_id"],
        workspace_id=owner_a["workspace_id"],
    )

    scope_a = Scope(owner_a["tenant_id"], owner_a["user_id"], owner_a["workspace_id"])
    spaces_store.create_space(
        scope_a,
        name="Studio Ops Space",
        icon="🛠️",
        accent=None,
        description="Studio E2E workspace",
        pinned=False,
    )

    gw = (
        ModelGateway(
            None,  # type: ignore[arg-type]
            {"fake": FakeModelProvider()},
            {"fake-gateway": [Route("fake", "f")]},
        )
        if wired_gateway
        else None
    )

    app = create_app(
        db,  # type: ignore[arg-type]
        web_dist_dir=dist_dir,
        ui_spaces_store=spaces_store,
        ui_customization_store=studio_store,
        model_catalog_provider=gw,
        model_studio_invoker=gw,
    )
    return app, spaces_store, studio_store, owner_a


async def _is_ui3b_merged(page: Any) -> bool:
    """Detect whether UI3-B's real PreviewSandbox replaced the pre-merge stub."""
    sandbox = page.get_by_test_id("v8-studio-preview-sandbox")
    return await sandbox.locator("*").count() > 0


def test_wave3_customization_studio_e2e() -> None:
    """End-to-end Playwright verification for Wave 3 AI Customization Studio & Lifecycle."""
    playwright_async = pytest.importorskip("playwright.async_api")
    async_playwright = playwright_async.async_playwright
    dist_dir = Path(__file__).resolve().parents[2] / "web" / "dist"
    assert (dist_dir / "index.html").is_file(), "Run `npm --prefix web run build` before Playwright tests"

    app, spaces_store, studio_store, owner_a = _build_studio_e2e_env(dist_dir)
    scope_a = Scope(owner_a["tenant_id"], owner_a["user_id"], owner_a["workspace_id"])
    port, srv, th, sock = _start_uvicorn_thread(app)
    base_url = f"http://127.0.0.1:{port}"

    async def _drive() -> None:
        page_errors: list[str] = []
        request_log: list[tuple[str, str]] = []

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(viewport={"width": 1366, "height": 900}, locale="ja-JP")
            page = await context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on("request", lambda req: request_log.append((req.method.upper(), req.url)))

            try:
                # 1) Auth gate & Wave 5 badge: zero /v1/ui/studio/* calls before login
                await page.goto(f"{base_url}/?ui=v8", wait_until="networkidle")
                await page.get_by_test_id("v8-auth-gate").wait_for(timeout=10000)
                pre_auth_studio = [u for _, u in request_log if "/v1/ui/studio" in u]
                assert pre_auth_studio == [], f"Unexpected pre-auth studio calls: {pre_auth_studio}"
                assert await page.get_by_test_id("v8-trusted-studio-btn").is_disabled()

                # Login as Owner A
                await page.get_by_test_id("v8-login-token-input").fill(owner_a["token"])
                await page.get_by_test_id("v8-login-submit-btn").click()
                await page.get_by_test_id("v8-auth-status-badge").get_by_text("AUTHENTICATED").wait_for(timeout=10000)

                # Also verify SettingsModal has v8-settings-open-studio button and opens Studio
                await page.get_by_test_id("v8-rail-settings").click()
                await page.get_by_test_id("v8-settings-modal").wait_for(timeout=10000)
                await page.get_by_test_id("v8-settings-open-studio").click()
                studio_modal = page.get_by_test_id("v8-studio-modal")
                await studio_modal.wait_for(timeout=10000)

                # Verify Wave 5 disabled badge & backend 403 WASM_DISABLED_WAVE5
                wasm_badge = page.get_by_test_id("v8-studio-wasm-disabled-badge")
                await wasm_badge.wait_for(timeout=10000)
                assert "WASM / HTML実行 (Tier 2): Wave 5 対象外のため無効" in await wasm_badge.inner_text()

                # Verify honest LLM Gateway generation badge & mode selector when wired
                gen_mode_badge = page.get_by_test_id("v8-studio-generation-mode-badge")
                await gen_mode_badge.get_by_text("AI LLM生成 (Model Gateway: fake-gateway)").wait_for(timeout=10000)
                await page.get_by_test_id("v8-studio-gen-mode-select").select_option("template")
                await gen_mode_badge.get_by_text(
                    "テンプレートモード (モデル未接続 — AI自由生成ではありません)"
                ).wait_for(timeout=10000)
                await page.get_by_test_id("v8-studio-gen-mode-select").select_option("auto")
                await gen_mode_badge.get_by_text("AI LLM生成 (Model Gateway: fake-gateway)").wait_for(timeout=10000)

                wasm_resp = await page.evaluate(
                    """async () => {
                      const s = await fetch('/v1/auth/session', { credentials: 'include' }).then(r => r.json());
                      const r = await fetch('/v1/ui/studio/generate', {
                        method: 'POST',
                        credentials: 'include',
                        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': s.csrfToken },
                        body: JSON.stringify({ packageKind: 'wasm', prompt: 'run wasm guest' })
                      });
                      return { status: r.status, body: await r.json() };
                    }"""
                )
                assert wasm_resp["status"] == 403
                assert wasm_resp["body"]["detail"]["error"] == "WASM_DISABLED_WAVE5" or (
                    wasm_resp["body"].get("error") == "WASM_DISABLED_WAVE5"
                )

                # 2) CUI-T07 + CUI-T08: Preview Zero-Effects & WCAG contrast
                req_mark = len(request_log)
                await page.get_by_test_id("v8-studio-kind").select_option("client-theme")
                await page.get_by_test_id("v8-studio-title").fill("Ocean Compact")
                await page.get_by_test_id("v8-studio-prompt").fill("Ocean dark compact theme with crisp contrast")
                await page.get_by_test_id("v8-studio-generate-btn").click()

                await page.get_by_test_id("v8-studio-repair-badge").get_by_text("PREVIEW_READY").wait_for(timeout=10000)
                await (
                    page.get_by_test_id("v8-studio-result-provenance")
                    .get_by_text("AI LLM (fake-gateway")
                    .wait_for(timeout=10000)
                )
                await page.get_by_test_id("v8-studio-preview-sandbox").wait_for(timeout=10000)

                ui3b_merged = await _is_ui3b_merged(page)
                allow_stub = os.environ.get("ALLOW_UI3B_STUB") == "1"
                assert ui3b_merged or allow_stub, (
                    "PreviewSandbox stub detected; set ALLOW_UI3B_STUB=1 only for pre-merge standalone UI3-C checks"
                )
                if ui3b_merged:
                    await (
                        page.get_by_test_id("v8-studio-contrast-summary")
                        .get_by_text("WCAG AA PASS")
                        .wait_for(timeout=10000)
                    )
                    await page.get_by_test_id("v8-preview-audit").wait_for(timeout=10000)

                theme_releases = studio_store.list_releases(scope_a, package_kind="client-theme")
                assert len(theme_releases) == 1
                theme_id_1 = theme_releases[0]["id"]
                await page.get_by_test_id(f"v8-studio-release-{theme_id_1}").wait_for(timeout=10000)

                # Generate client-ui widget and verify zero side-effect API calls during preview
                await page.get_by_test_id("v8-studio-kind").select_option("client-ui")
                await page.get_by_test_id("v8-studio-title").fill("Ops Status Widget")
                await page.get_by_test_id("v8-studio-prompt").fill("Progress status widget with table")
                await page.get_by_test_id("v8-studio-cap-emit_action_intent").check()
                await page.get_by_test_id("v8-studio-generate-btn").click()

                await page.get_by_test_id("v8-studio-repair-badge").get_by_text("PREVIEW_READY").wait_for(timeout=10000)
                await (
                    page.get_by_test_id("v8-studio-result-provenance")
                    .get_by_text("AI LLM (fake-gateway")
                    .wait_for(timeout=10000)
                )
                await page.get_by_test_id("v8-studio-preview-sandbox").wait_for(timeout=10000)

                if ui3b_merged:
                    stage = page.get_by_test_id("v8-preview-stage")
                    sandbox_btn = (
                        stage.locator("button").first
                        if await stage.count() > 0
                        else page.get_by_test_id("v8-studio-preview-sandbox").locator("button").first
                    )
                    assert await sandbox_btn.count() > 0, "Expected interactive button inside PreviewSandbox"
                    await sandbox_btn.click()
                    await page.get_by_test_id("v8-preview-blocked-effect").wait_for(timeout=10000)

                preview_requests = request_log[req_mark:]
                side_effect_hits = [
                    (m, u)
                    for m, u in preview_requests
                    if any(seg in u for seg in ("/messages", "/tasks", "/approvals", "/tools", "/v1/ui/spaces"))
                    and m != "GET"
                ]
                assert side_effect_hits == [], f"Preview triggered unexpected side-effect requests: {side_effect_hits}"

                widget_releases = studio_store.list_releases(scope_a, package_kind="client-ui")
                assert len(widget_releases) == 1
                widget_id = widget_releases[0]["id"]

                # 3) CUI-T09: Approve -> Install -> Activate + LKG Apply
                await page.get_by_test_id(f"v8-studio-approve-{theme_id_1}").click()
                await (
                    page.get_by_test_id(f"v8-studio-release-{theme_id_1}")
                    .get_by_text("USER_APPROVED")
                    .wait_for(timeout=10000)
                )
                await page.get_by_test_id(f"v8-studio-install-{theme_id_1}").click()
                await (
                    page.get_by_test_id(f"v8-studio-release-{theme_id_1}")
                    .get_by_text("INSTALLED_DISABLED")
                    .wait_for(timeout=10000)
                )
                await page.get_by_test_id(f"v8-studio-activate-{theme_id_1}").click()
                rel_card_1 = page.get_by_test_id(f"v8-studio-release-{theme_id_1}")
                await rel_card_1.get_by_text("ACTIVE", exact=True).wait_for(timeout=10000)
                await rel_card_1.get_by_text("LKG", exact=True).wait_for(timeout=10000)

                state_after_act = studio_store.get_state(scope_a)
                assert state_after_act["activeThemeRelease"]["id"] == theme_id_1
                assert state_after_act["lkgThemeRelease"]["id"] == theme_id_1

                if ui3b_merged:
                    assert (
                        await page.get_by_test_id("v8-shell-root").get_attribute("data-theme-id")
                        == theme_releases[0]["extensionId"]
                    )

                await page.reload(wait_until="networkidle")
                await page.get_by_test_id("v8-auth-status-badge").get_by_text("AUTHENTICATED").wait_for(timeout=10000)

                if ui3b_merged:
                    assert (
                        await page.get_by_test_id("v8-shell-root").get_attribute("data-theme-id")
                        == theme_releases[0]["extensionId"]
                    )
                    lkg_raw = await page.evaluate("localStorage.getItem('aiagent.v8.studio.lkg.v1.record')")
                    assert lkg_raw is not None
                    lkg_json = json.loads(lkg_raw)
                    assert lkg_json.get("lkgReleaseId") == theme_id_1

                # 4) V8-T13 / Crash Quarantine -> LKG Fallback & Safe-Start Emergency Reset
                await page.get_by_test_id("v8-trusted-studio-btn").click()
                await studio_modal.wait_for(timeout=10000)
                await page.get_by_test_id("v8-studio-kind").select_option("client-theme")
                await page.get_by_test_id("v8-studio-title").fill("Amber Sunset Candidate")
                await page.get_by_test_id("v8-studio-prompt").fill("Amber sunset warm light theme")
                await page.get_by_test_id("v8-studio-generate-btn").click()
                await page.get_by_test_id("v8-studio-repair-badge").get_by_text("PREVIEW_READY").wait_for(timeout=10000)

                all_themes = studio_store.list_releases(scope_a, package_kind="client-theme")
                theme_id_2 = next(r["id"] for r in all_themes if r["id"] != theme_id_1)

                await page.get_by_test_id(f"v8-studio-approve-{theme_id_2}").click()
                await (
                    page.get_by_test_id(f"v8-studio-release-{theme_id_2}")
                    .get_by_text("USER_APPROVED")
                    .wait_for(timeout=10000)
                )
                await page.get_by_test_id(f"v8-studio-install-{theme_id_2}").click()
                await (
                    page.get_by_test_id(f"v8-studio-release-{theme_id_2}")
                    .get_by_text("INSTALLED_DISABLED")
                    .wait_for(timeout=10000)
                )
                await page.get_by_test_id(f"v8-studio-activate-{theme_id_2}").click()
                await (
                    page.get_by_test_id(f"v8-studio-release-{theme_id_2}")
                    .get_by_text("ACTIVE", exact=True)
                    .wait_for(timeout=10000)
                )

                if ui3b_merged:
                    await page.evaluate(
                        """(badId) => {
                          const key = 'aiagent.v8.studio.lkg.v1.record';
                          const raw = localStorage.getItem(key);
                          const rec = raw ? JSON.parse(raw) : { schemaVersion: 1, revocationEpoch: 1, quarantinedReleaseIds: [] };
                          rec.attemptingReleaseId = badId;
                          localStorage.setItem(key, JSON.stringify(rec));
                        }""",
                        theme_id_2,
                    )
                    await page.reload(wait_until="networkidle")
                    await (
                        page.get_by_test_id("v8-auth-status-badge").get_by_text("AUTHENTICATED").wait_for(timeout=10000)
                    )
                    await page.get_by_test_id("v8-safestart-banner").wait_for(timeout=10000)
                    deadline = time.time() + 5.0
                    while time.time() < deadline:
                        st_q = studio_store.get_state(scope_a)
                        if st_q["activeThemeRelease"] and st_q["activeThemeRelease"]["id"] == theme_id_1:
                            break
                        await page.wait_for_timeout(100)
                    rel2_after = next(r for r in studio_store.list_releases(scope_a) if r["id"] == theme_id_2)
                    assert rel2_after["status"] == "QUARANTINED"
                    assert studio_store.get_state(scope_a)["activeThemeRelease"]["id"] == theme_id_1
                else:
                    # Pre-merge stub mode: exercise backend quarantine endpoint + LKG restoration directly
                    q_res = await page.evaluate(
                        """async (badId) => {
                          const s = await fetch('/v1/auth/session', { credentials: 'include' }).then(r => r.json());
                          const r = await fetch(`/v1/ui/studio/releases/${badId}/quarantine`, {
                            method: 'POST',
                            credentials: 'include',
                            headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': s.csrfToken },
                            body: JSON.stringify({ faultCode: 'CRASH_LOOP', reason: 'simulated crash' })
                          });
                          return r.json();
                        }""",
                        theme_id_2,
                    )
                    assert q_res["release"]["status"] == "QUARANTINED"
                    assert q_res["restoredRelease"]["id"] == theme_id_1
                    await page.get_by_test_id("v8-studio-refresh-btn").click()
                    await (
                        page.get_by_test_id(f"v8-studio-release-{theme_id_2}")
                        .get_by_text("QUARANTINED")
                        .wait_for(timeout=10000)
                    )
                    await page.get_by_test_id("v8-studio-close").click()

                # Emergency Reset (Ctrl+Alt+Shift+R) -> built-in dark theme + Safe-Start banner
                await page.keyboard.press("Control+Alt+Shift+KeyR")
                await page.get_by_test_id("v8-safestart-banner").wait_for(timeout=10000)
                assert await page.get_by_test_id("v8-shell-root").get_attribute("data-theme-id") == "builtin.dark"
                assert await page.get_by_test_id("v8-shell-root").get_attribute("data-theme-base") == "dark"

                # Exit Safe-Start override via SettingsModal so widget tests run normally
                await page.get_by_test_id("v8-rail-settings").click()
                await page.get_by_test_id("v8-settings-toggle-safemode").click()
                await page.get_by_test_id("v8-settings-open-studio").click()
                await studio_modal.wait_for(timeout=10000)

                # 5) CUI-T10: Rollback Re-auth + Revocation Epoch Fence
                await page.get_by_test_id("v8-studio-rollback-kind").select_option("client-theme")
                assert await page.get_by_test_id("v8-studio-rollback-reauth").is_checked() is False
                await page.get_by_test_id("v8-studio-rollback-btn").click()
                await page.get_by_test_id("v8-studio-error").get_by_text("REAUTH_REQUIRED").wait_for(timeout=10000)

                await page.get_by_test_id("v8-studio-rollback-reauth").check()
                await page.get_by_test_id("v8-studio-rollback-btn").click()
                await page.get_by_test_id("v8-studio-notice").get_by_text("ロールバック完了").wait_for(timeout=10000)

                epoch_before = studio_store.get_state(scope_a)["revocationEpoch"]
                await page.get_by_test_id(f"v8-studio-revoke-{theme_id_1}").click()
                await (
                    page.get_by_test_id(f"v8-studio-release-{theme_id_1}")
                    .get_by_text("REVOKED", exact=True)
                    .wait_for(timeout=10000)
                )
                epoch_after = studio_store.get_state(scope_a)["revocationEpoch"]
                assert epoch_after == epoch_before + 1
                await (
                    page.get_by_test_id("v8-studio-revocation-epoch")
                    .get_by_text(str(epoch_after))
                    .wait_for(timeout=10000)
                )
                assert studio_store.get_state(scope_a)["activeThemeRelease"] is None

                # 6) CUI-T14 subset & CUI-T19: Widget lifecycle + Right Panel render + Disable + Sanitized Export
                await page.get_by_test_id(f"v8-studio-approve-{widget_id}").click()
                await (
                    page.get_by_test_id(f"v8-studio-release-{widget_id}")
                    .get_by_text("USER_APPROVED")
                    .wait_for(timeout=10000)
                )
                await page.get_by_test_id(f"v8-studio-install-{widget_id}").click()
                await (
                    page.get_by_test_id(f"v8-studio-release-{widget_id}")
                    .get_by_text("INSTALLED_DISABLED")
                    .wait_for(timeout=10000)
                )
                await page.get_by_test_id(f"v8-studio-activate-{widget_id}").click()
                await (
                    page.get_by_test_id(f"v8-studio-release-{widget_id}")
                    .get_by_text("ACTIVE", exact=True)
                    .wait_for(timeout=10000)
                )

                await page.get_by_test_id("v8-studio-close").click()
                await page.get_by_test_id("v8-toggle-right-panel").click()
                right_panel = page.get_by_test_id("workspace-right-panel")
                await right_panel.wait_for(timeout=10000)
                await page.get_by_test_id("v8-studio-widgets-panel").wait_for(timeout=10000)
                await page.get_by_test_id(f"v8-studio-widget-{widget_id}").wait_for(timeout=10000)
                await page.get_by_test_id(f"v8-studio-widget-surface-{widget_id}").wait_for(timeout=10000)

                # Disable widget & export sanitized JSON
                await page.get_by_test_id("v8-trusted-studio-btn").click()
                await studio_modal.wait_for(timeout=10000)
                await page.get_by_test_id(f"v8-studio-disable-{widget_id}").click()
                await (
                    page.get_by_test_id(f"v8-studio-release-{widget_id}")
                    .get_by_text("DISABLED", exact=True)
                    .wait_for(timeout=10000)
                )

                await page.get_by_test_id(f"v8-studio-export-{widget_id}").click()
                export_out = page.get_by_test_id("v8-studio-export-output")
                await export_out.get_by_text("artifactSha256").wait_for(timeout=10000)
                export_text = await export_out.inner_text()
                assert "artifactSha256" in export_text
                for forbidden in ("tenantId", "workspaceId", "ownerUserId", "secret", owner_a["token"]):
                    assert forbidden not in export_text

                # 7) CUI-T22: Read-only Space Proposal (no Space or Run mutation)
                spaces_before = len(spaces_store.spaces)
                tasks_before = len(spaces_store.tasks)
                await page.get_by_test_id("v8-studio-prompt").fill("Travel planning for Kyoto hotels and flights")
                await page.get_by_test_id("v8-studio-space-proposal-btn").click()
                proposal_box = page.get_by_test_id("v8-studio-space-proposal-result")
                await proposal_box.wait_for(timeout=10000)
                await (
                    page.get_by_test_id("v8-studio-space-proposal-readonly-badge")
                    .get_by_text("mutated: false")
                    .wait_for(timeout=10000)
                )
                await (
                    page.get_by_test_id("v8-studio-space-proposal-provenance")
                    .get_by_text("AI LLM (fake-gateway")
                    .wait_for(timeout=10000)
                )
                assert "旅行・旅程プラン" in await proposal_box.inner_text()
                assert len(spaces_store.spaces) == spaces_before
                assert len(spaces_store.tasks) == tasks_before

                # Verify widget removed from Right Panel after disable
                await page.get_by_test_id("v8-studio-close").click()
                assert await page.get_by_test_id(f"v8-studio-widget-{widget_id}").count() == 0

                # Verify /ui-reply ephemeral-reply rendering via composer
                await page.get_by_test_id("v8-composer-input").fill("/ui-reply Progress status summary")
                await page.get_by_test_id("v8-composer-send").click()
                await page.locator("[data-testid^='v8-msg-surface-']").first.wait_for(timeout=10000)

                # 8) V8-T12: Logout -> login purges CustomizationStudioModal internal state cleanly
                await page.get_by_test_id("v8-trusted-logout-btn").click()
                await page.get_by_test_id("v8-auth-gate").wait_for(timeout=10000)
                await page.get_by_test_id("v8-login-token-input").fill(owner_a["token"])
                await page.get_by_test_id("v8-login-submit-btn").click()
                await page.get_by_test_id("v8-auth-status-badge").get_by_text("AUTHENTICATED").wait_for(timeout=10000)
                await page.get_by_test_id("v8-trusted-studio-btn").click()
                await studio_modal.wait_for(timeout=10000)
                assert await page.get_by_test_id("v8-studio-title").input_value() == ""
                assert await page.get_by_test_id("v8-studio-prompt").input_value() == ""
                assert await page.get_by_test_id("v8-studio-repair-badge").count() == 0
                assert await page.get_by_test_id("v8-studio-space-proposal-result").count() == 0
                assert await page.get_by_test_id("v8-studio-preview-sandbox").count() == 0
                assert "artifactSha256" not in await page.get_by_test_id("v8-studio-export-output").inner_text()
                await page.get_by_test_id("v8-studio-close").click()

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


def test_wave3_customization_studio_unwired_mode_honest_badge_e2e() -> None:
    """Verify Studio UI honestly displays template-only mode when Model Gateway is unwired."""
    playwright_async = pytest.importorskip("playwright.async_api")
    async_playwright = playwright_async.async_playwright
    dist_dir = Path(__file__).resolve().parents[2] / "web" / "dist"
    assert (dist_dir / "index.html").is_file(), "Run `npm --prefix web run build` before Playwright tests"

    app, _, _, owner_a = _build_studio_e2e_env(dist_dir, wired_gateway=False)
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
                await page.goto(f"{base_url}/?ui=v8", wait_until="networkidle")
                await page.get_by_test_id("v8-login-token-input").fill(owner_a["token"])
                await page.get_by_test_id("v8-login-submit-btn").click()
                await page.get_by_test_id("v8-auth-status-badge").get_by_text("AUTHENTICATED").wait_for(timeout=10000)

                await page.get_by_test_id("v8-trusted-studio-btn").click()
                await page.get_by_test_id("v8-studio-modal").wait_for(timeout=10000)

                gen_badge = page.get_by_test_id("v8-studio-generation-mode-badge")
                await gen_badge.get_by_text("テンプレートモード (モデル未接続 — AI自由生成ではありません)").wait_for(
                    timeout=10000
                )
                await page.get_by_test_id("v8-studio-llm-unavailable-notice").wait_for(timeout=10000)

                llm_opt_disabled = await (
                    page.get_by_test_id("v8-studio-gen-mode-select").locator("option[value='llm']").is_disabled()
                )
                assert llm_opt_disabled is True

                await page.get_by_test_id("v8-studio-kind").select_option("client-theme")
                await page.get_by_test_id("v8-studio-prompt").fill("Ocean dark theme")
                await page.get_by_test_id("v8-studio-generate-btn").click()

                await page.get_by_test_id("v8-studio-repair-badge").get_by_text("PREVIEW_READY").wait_for(timeout=10000)
                await (
                    page.get_by_test_id("v8-studio-result-provenance")
                    .get_by_text("テンプレート生成 (AI自由生成ではありません)")
                    .wait_for(timeout=10000)
                )

                await page.get_by_test_id("v8-studio-space-proposal-btn").click()
                await (
                    page.get_by_test_id("v8-studio-space-proposal-provenance")
                    .get_by_text("テンプレート生成 (AI自由生成ではありません)")
                    .wait_for(timeout=10000)
                )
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
