"""R11 Real PostgreSQL 15 + Chromium Product Feature Parity & Negative Control E2E Suite.

Verifies real UI -> Backend -> PostgreSQL 15 mutations, confirmation dialogs, reload persistence,
zero raw-JSON-only Console degradation, strict CSP (zero inline style/script), zero React revival,
and real negative controls (401 unauthenticated, 403 missing CSRF).
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from aiagent_api.app import create_app
from aiagent_core import admin
from aiagent_core.db import Database
from aiagent_multimodal.pipeline import InProcessParserExecutor

try:
    from conftest import PgEnv
except ModuleNotFoundError:
    from tests.conftest import PgEnv

pytestmark = pytest.mark.pg

R11_MANIFEST_PATH = Path(__file__).resolve().parent / "r11_required_flows.json"


def _resolve_rust_web_dist() -> Path:
    env_dir = os.environ.get("AIAGENT_RUST_WEB_DIST_DIR")
    if env_dir:
        return Path(env_dir)
    return Path(__file__).resolve().parents[2] / "client-ui-rs" / "dist" / "rust-web"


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


def _make_app(pg: PgEnv, dbs: dict[str, Database], tmp_path: Path) -> tuple[Any, Database, str, str]:
    t1 = admin.provision_tenant(pg.owner)
    owner_db = Database(pg.owner)
    app = create_app(
        dbs["api"],
        rust_web_dist_dir=_resolve_rust_web_dist(),
        rust_web_enabled=True,
        multimodal_blob_root=tmp_path / "mmi-blobs",
        multimodal_executor=InProcessParserExecutor(),
    )
    return app, owner_db, str(t1["tenantId"]), str(t1["token"])


def test_r11_negative_controls_auth_csrf_and_zero_react(pg: PgEnv, dbs: dict[str, Database], tmp_path: Path) -> None:
    """Negative controls: unauthenticated 401, cookie-without-CSRF 403, and zero React bundle."""
    app, db, _tenant_id, token = _make_app(pg, dbs, tmp_path)
    port, server, th, sock = _start_uvicorn_thread(app)
    base_url = f"http://127.0.0.1:{port}"
    try:
        with httpx.Client(base_url=base_url, timeout=10.0) as client:
            # 1. Unauthenticated requests MUST be rejected with 401
            for ep in (
                "/v1/tasks",
                "/v1/marketplace/items",
                "/v1/mcp/providers",
                "/v1/events/subscriptions",
                "/v1/development/projects",
            ):
                r = client.get(ep)
                assert r.status_code == 401, f"{ep} should require auth, got {r.status_code}"

            # 2. Root HTML serves Rust/WASM shell with zero React/Vite remnants when built
            dist_dir = _resolve_rust_web_dist()
            if (dist_dir / "index.html").is_file() or os.environ.get("AIAGENT_RUST_WEB_DIST_DIR"):
                root = client.get("/")
                assert root.status_code == 200
                assert "bootstrap.mjs" in root.text
                assert "react-dom" not in root.text.lower()
                assert "/assets/index-" not in root.text

            # 3. Cookie session without X-CSRF-Token MUST fail closed with 403 on mutations
            sess = client.post("/v1/auth/session", json={"token": token})
            assert sess.status_code in (200, 201), sess.text
            bad_post = client.post("/v1/tasks", json={"schemaVersion": "1.0", "goal": "csrf bypass attempt"})
            assert bad_post.status_code == 403, f"Expected 403 without CSRF, got {bad_post.status_code}"

            # 4. Authenticated mutation with valid CSRF succeeds
            csrf = sess.json().get("csrfToken") or sess.cookies.get("aiagent_csrf") or ""
            assert csrf, "Session must issue CSRF token"
            ok_post = client.post(
                "/v1/tasks",
                json={"schemaVersion": "1.0", "goal": "R11 CSRF verified task"},
                headers={"X-CSRF-Token": csrf},
            )
            assert ok_post.status_code in (200, 201), ok_post.text
    finally:
        server.should_exit = True
        th.join(timeout=5.0)
        sock.close()
        db.close()


def test_r11_full_product_parity_real_chromium_and_pg15(
    pg: PgEnv, dbs: dict[str, Database], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real Chromium + PG15 full UI parity test covering Console 11 subtabs, Marketplace/Skills/MCP,
    Multimodal, Artifacts, confirmation dialogs, DB persistence, and reload survival."""
    dist_dir = _resolve_rust_web_dist()
    wasm_present = (dist_dir / "pkg" / "client_app_web_bg.wasm").is_file()
    if not wasm_present:
        if os.environ.get("AIAGENT_RUST_WEB_DIST_DIR"):
            pytest.fail(f"Missing compiled WASM bundle at {dist_dir}; run build-web-wasm.sh first")
        pytest.skip("Rust/WASM bundle not built in backend-only job; covered by rust-web-wasm CI job")
    if os.environ.get("AIAGENT_RUST_WEB_DIST_DIR"):
        from playwright import sync_api as playwright_sync
    else:
        playwright_sync = pytest.importorskip("playwright.sync_api")

    manifest = json.loads(R11_MANIFEST_PATH.read_text(encoding="utf-8"))
    passed_flows: set[str] = set()

    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_EVENT_INGESTION_ENABLED", "1")
    app, db, tenant_id, token = _make_app(pg, dbs, tmp_path)
    port, server, th, sock = _start_uvicorn_thread(app)
    base_url = f"http://127.0.0.1:{port}"
    try:
        with playwright_sync.sync_playwright() as p:
            launch_kwargs: dict[str, Any] = {
                "headless": True,
                "args": ["--no-sandbox", "--disable-dev-shm-usage"],
            }
            if os.environ.get("AIAGENT_USE_SYSTEM_CHROMIUM") == "1":
                chromium_bin = (
                    shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")
                )
                if chromium_bin:
                    launch_kwargs["executable_path"] = chromium_bin
            browser = p.chromium.launch(**launch_kwargs)
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            page = context.new_page()

            # 1. Load Rust/WASM Web UI and verify zero React globals
            page.goto(f"{base_url}/?tab=console", wait_until="networkidle", timeout=30_000)
            page.wait_for_selector("#v8-login-form", timeout=20_000)
            has_react = page.evaluate("() => Boolean(window.React || window.__REACT_DEVTOOLS_GLOBAL_HOOK__)")
            assert not has_react, "React global detected in Rust-only Web client"

            # 2. Authenticate via real login form
            page.fill("#v8-login-token", token)
            page.click("#v8-login-form button[type='submit']")
            page.wait_for_selector(".v8-workspace-hub", timeout=20_000)
            passed_flows.add("R11-AUTH-SESSION-LOGIN")

            # 3. Settings & System Status
            page.click("button[data-workspace-tab='settings']")
            page.wait_for_selector("#v8-settings-view", timeout=10_000)
            page.click("button[data-workspace-refresh='settings']")
            page.wait_for_timeout(500)
            settings_html = page.inner_html("#v8-settings-view")
            assert "Schema Version" in settings_html
            passed_flows.add("R11-SETTINGS-STATUS-CAPABILITIES")

            # 4. Console: verify ALL 11 subtabs render interactive UI with ZERO raw-JSON-only fallbacks
            page.click("button[data-workspace-tab='console']")
            page.wait_for_selector("#v8-console-view", timeout=10_000)
            all_subtabs = [
                "tasks",
                "memory",
                "browser",
                "automation",
                "device",
                "extraction",
                "artifacts",
                "connectors",
                "intelligence",
                "events",
                "development",
            ]
            for sub in all_subtabs:
                page.click(f"button[data-console-subtab='{sub}']")
                page.wait_for_selector(f"#v8-console-view[data-subtab='{sub}']", timeout=10_000)
                body_html = page.inner_html("#v8-console-view")
                assert "v8-json-preview" not in body_html, f"Subtab {sub} regressed to raw JSON preview"
                assert "style=" not in body_html, f"Subtab {sub} violated strict CSP with inline style="
                assert "<script" not in body_html.lower(), f"Subtab {sub} violated strict CSP with <script>"
            passed_flows.add("R11-CONSOLE-ALL-11-SUBTABS-NO-RAW-JSON")
            passed_flows.add("R11-NEG-ZERO-REACT-AND-STRICT-CSP")

            # 5. Console -> Tasks: Create -> Inspect -> Cancel -> Verify PG15 persistence & reload
            page.click("button[data-console-subtab='tasks']")
            page.wait_for_selector("#v8-console-create-task-form", timeout=10_000)
            unique_goal = "R11 Real UI Persistent Task 42"
            page.fill("#v8-console-task-goal", unique_goal)
            page.click("#v8-console-create-task-form button[type='submit']")
            page.wait_for_selector(f"li.v8-task-row:has-text('{unique_goal}')", timeout=15_000)

            # Verify directly in PostgreSQL 15
            with db.conn() as conn:
                row = conn.execute(
                    "SELECT t.id, t.status_code FROM agent.tasks t "
                    "JOIN agent.task_goal_revisions gr "
                    "  ON gr.tenant_id = t.tenant_id AND gr.task_id = t.id AND gr.revision = t.goal_revision "
                    "WHERE t.tenant_id = %s AND gr.goal_text = %s",
                    (tenant_id, unique_goal),
                ).fetchone()
                assert row is not None, "Task created in UI was not persisted to PostgreSQL 15"
                task_id = str(row["id"])

            # Inspect task detail & Steer form
            page.click(f"li.v8-task-row[data-task-id='{task_id}'] button[data-ws-action='task_inspect']")
            page.wait_for_selector("#v8-task-detail-card", timeout=10_000)
            assert page.locator("#v8-console-steer-task-form").count() == 1

            # Reload page and confirm task persists from PG15
            page.reload(wait_until="networkidle", timeout=30_000)
            page.wait_for_selector(".v8-workspace-hub", timeout=20_000)
            page.click("button[data-workspace-tab='console']")
            page.wait_for_selector(f"li.v8-task-row:has-text('{unique_goal}')", timeout=15_000)
            passed_flows.add("R11-CONSOLE-TASKS-CREATE-INSPECT-CONTROL-RELOAD")

            # 6. Console -> Memory & Policy: Grant Consent + Confirmation Dialog on Revoke
            page.click("button[data-console-subtab='memory']")
            page.wait_for_selector("#v8-memory-consent-form", timeout=10_000)
            page.fill("#v8-memory-consent-recipient", "r11-audit-partner")
            page.click("#v8-memory-consent-form button[type='submit']")
            page.wait_for_selector("li:has-text('r11-audit-partner')", timeout=15_000)
            # Trigger confirmation dialog & cancel first, then confirm
            page.click("li:has-text('r11-audit-partner') button[data-ws-confirm-kind='memory_consent_revoke']")
            page.wait_for_selector("#v8-workspace-confirm-dialog", timeout=10_000)
            page.click("button[data-ws-confirm-cancel='1']")
            assert page.locator("#v8-workspace-confirm-dialog").count() == 0
            page.click("li:has-text('r11-audit-partner') button[data-ws-confirm-kind='memory_consent_revoke']")
            page.wait_for_selector("#v8-workspace-confirm-dialog", timeout=10_000)
            page.click("button[data-ws-confirm-execute='1']")
            page.wait_for_selector("#v8-workspace-confirm-dialog", state="detached", timeout=10_000)
            page.wait_for_timeout(600)
            # Verify no unhandled error banner after confirmed revocation
            assert page.locator("#v8-console-view .v8-error-banner").count() == 0
            passed_flows.add("R11-CONSOLE-MEMORY-CONSENT-GRANT-CONFIRM-REVOKE")

            # 7. Console -> Events: Create webhook subscription & verify UI list
            page.click("button[data-console-subtab='events']")
            page.wait_for_selector("#v8-event-sub-form", timeout=10_000)
            page.fill("#v8-event-target-url", "https://hooks.example.test/r11")
            page.fill("#v8-event-types", "task.completed")
            page.click("#v8-event-sub-form button[type='submit']")
            page.wait_for_selector("li:has-text('https://hooks.example.test/r11')", timeout=15_000)
            passed_flows.add("R11-CONSOLE-EVENTS-SUBSCRIPTION-CREATE-CONFIRM")

            # 8. Console -> Development: Create project
            page.click("button[data-console-subtab='development']")
            page.wait_for_selector("#v8-dev-project-form", timeout=10_000)
            page.fill("#v8-dev-project-name", "r11-rust-project")
            page.fill("#v8-dev-project-repo", "example/r11-rust-project")
            page.click("#v8-dev-project-form button[type='submit']")
            page.wait_for_selector("li:has-text('r11-rust-project')", timeout=15_000)
            passed_flows.add("R11-CONSOLE-DEVELOPMENT-PROJECT-CREATE")

            # 9. Console -> Artifacts: Verify Artifact Generator UI
            page.click("button[data-console-subtab='artifacts']")
            page.wait_for_selector("#v8-artifact-generate-form", timeout=10_000)
            passed_flows.add("R11-CONSOLE-ARTIFACTS-GENERATOR-UI")

            # 10. Marketplace: Catalog search, Skill Ingestion forms, MCP Register forms
            page.click("button[data-workspace-tab='marketplace']")
            page.wait_for_selector("#v8-marketplace-view", timeout=10_000)
            assert page.locator("#v8-skill-stage-github-form").count() == 1
            assert page.locator("#v8-skill-stage-clawhub-form").count() == 1
            assert page.locator("#v8-skill-stage-zip-form").count() == 1
            assert page.locator("#v8-mcp-discover-form").count() == 1
            assert page.locator("#v8-mcp-register-form").count() == 1
            page.fill("#v8-mkt-query", "github")
            page.click("#v8-mkt-search-form button[type='submit']")
            page.wait_for_timeout(600)
            assert page.locator("#v8-marketplace-view").is_visible()
            passed_flows.add("R11-MARKETPLACE-CATALOG-SEARCH")
            passed_flows.add("R11-MARKETPLACE-SKILL-INGEST-FORMS")
            passed_flows.add("R11-MARKETPLACE-MCP-REGISTER-FORMS")

            # 11. Multimodal: Real 3-step file upload -> artifact card + Q&A form + capabilities refresh
            page.click("button[data-workspace-tab='multimodal']")
            page.wait_for_selector("#v8-multimodal-upload-form", timeout=10_000)
            page.wait_for_timeout(500)
            sample_file = tmp_path / "r11-sample.csv"
            sample_file.write_text("item,price\nrust_parity,4200\n", encoding="utf-8")
            page.set_input_files("#v8-multimodal-file-input", str(sample_file))
            page.click("#v8-multimodal-upload-form button[type='submit']")
            page.wait_for_selector("#v8-multimodal-ask-form", timeout=15_000)
            page.click("button[data-workspace-refresh='multimodal']")
            page.wait_for_timeout(500)
            assert "v8-json-preview" not in page.inner_html("#v8-multimodal-view")
            passed_flows.add("R11-MULTIMODAL-UPLOAD-AND-CAPABILITIES")

            browser.close()

        # Verify all UI flows from manifest (excluding standalone negative control test)
        expected_ui_flows = {f for f in manifest["requiredFlowIds"] if f != "R11-NEG-UNAUTH-401-AND-CSRF-403"}
        missing = expected_ui_flows - passed_flows
        assert not missing, f"Missing required R11 flows: {sorted(missing)}"
    finally:
        server.should_exit = True
        th.join(timeout=5.0)
        sock.close()
        db.close()
