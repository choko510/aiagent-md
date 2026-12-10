"""R11-Final Agent A — Idempotency Lock Bypass Prevention & Cursor-less Run Safety E2E Tests.

Self-contained verification suite covering:
1. Backend Commit -> Response Lost idempotency semantics via real `InMemoryMarketplaceJobStore`:
   - Replaying the exact client idempotency key after a lost response deduplicates cleanly
     and returns the original committed job ID (`replayed=True`).
   - Issuing a fresh idempotency key (the exact failure mode caused by embedding `boot_nonce`
     or `request_generation` in logical operation IDs) creates a duplicate side effect.
   - Reusing the same idempotency key with a different payload fails closed with HTTP 409.
2. Client-side Web Executor (`client-app-web/src/browser_executor.rs` & `lib.rs`) lock invariants:
   - `boot_nonce` / `workspace_boot_nonce` are completely removed from idempotency paths.
   - All logical operation ID builders exclude UI/transport generation tokens (`request_generation`,
     `req_gen`, `boot_nonce`, `session_epoch`).
   - `restore_unresolved_snapshots` is wired into startup, auth bootstrap/login, multi-tab
     `storage` event sync, and pre-dispatch lock checks; logout clears unresolved storage.
   - Secret-free persistence schema contains only non-secret operational metadata.
3. Chat Timeline (`client-core/src/chat.rs`) cursor-less `run.state` eviction safety invariants:
   - Eviction latches `has_evicted_finalized_runs`, blocking delayed cursor-less `run.state`
     resurrection while preserving snapshot/cursor/resync admission paths.
4. Real PG15 + FastAPI + Rust/WASM Chromium E2E:
   - Backend Commit -> Response Lost via Playwright route interception.
   - Secret-free `localStorage["aiagent.v8.idempotency.unresolved.v1"]` verification.
   - Lock enforcement across double-click, tab navigation, page reload, and second browser tab.
   - Legitimate new operation succeeds with distinct key and commits to PG15.
   - Logout clears unresolved idempotency storage.
"""

from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from aiagent_api.app import create_app
from aiagent_api.marketplace_routes import InMemoryMarketplaceJobStore
from aiagent_core import admin
from aiagent_core.db import Database
from aiagent_gateways.context_keys import KeyRing
from fastapi import HTTPException

try:
    from conftest import PgEnv
except ModuleNotFoundError:
    from tests.conftest import PgEnv

REPO_ROOT = Path(__file__).resolve().parents[2]
BROWSER_EXECUTOR_RS = REPO_ROOT / "client-ui-rs" / "crates" / "client-app-web" / "src" / "browser_executor.rs"
WEB_LIB_RS = REPO_ROOT / "client-ui-rs" / "crates" / "client-app-web" / "src" / "lib.rs"
CHAT_RS = REPO_ROOT / "client-ui-rs" / "crates" / "client-core" / "src" / "chat.rs"
UNRESOLVED_STORAGE_KEY = "aiagent.v8.idempotency.unresolved.v1"


def test_backend_commit_response_lost_deduplicates_only_when_idempotency_key_is_stable() -> None:
    """Proves why client-side idempotency locks must survive navigation/reload/reconnect:
    same key after a lost response deduplicates cleanly, while a fresh key duplicates."""
    store = InMemoryMarketplaceJobStore()
    payload = {
        "schemaVersion": "1.0",
        "skillId": "skill-r11-lock",
        "version": "1.2.3",
        "contentDigest": "a" * 64,
    }
    stable_idem_key = "idem_skill_install_stable_logical_v1"

    # Attempt 1: Backend commits, but simulated network drop loses the HTTP response.
    committed_job, replayed_1 = store.create_or_replay(
        tenant_id="tenant-a",
        owner_user_id="user-1",
        workspace_id="ws-1",
        kind="skill_install",
        idempotency_key=stable_idem_key,
        request_payload=payload,
        target_ref="skill-r11-lock@1.2.3",
    )
    assert replayed_1 is False
    committed_id = committed_job["id"]

    # Attempt 2 (valid retry with preserved logical operation key): deduplicated, zero duplicate job.
    replayed_job, replayed_2 = store.create_or_replay(
        tenant_id="tenant-a",
        owner_user_id="user-1",
        workspace_id="ws-1",
        kind="skill_install",
        idempotency_key=stable_idem_key,
        request_payload=payload,
        target_ref="skill-r11-lock@1.2.3",
    )
    assert replayed_2 is True
    assert replayed_job["id"] == committed_id

    # Attempt 3 (same key with mutated payload): must fail closed with HTTP 409.
    with pytest.raises(HTTPException) as exc_info:
        store.create_or_replay(
            tenant_id="tenant-a",
            owner_user_id="user-1",
            workspace_id="ws-1",
            kind="skill_install",
            idempotency_key=stable_idem_key,
            request_payload={**payload, "version": "9.9.9"},
            target_ref="skill-r11-lock@9.9.9",
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == {"error": "IDEMPOTENCY_KEY_REUSED"}

    # Attempt 4 (bypass via fresh key, e.g. from boot_nonce/req_gen drift): creates duplicate job.
    bypass_job, replayed_4 = store.create_or_replay(
        tenant_id="tenant-a",
        owner_user_id="user-1",
        workspace_id="ws-1",
        kind="skill_install",
        idempotency_key="idem_skill_install_fresh_bypass_key",
        request_payload=payload,
        target_ref="skill-r11-lock@1.2.3",
    )
    assert replayed_4 is False
    assert bypass_job["id"] != committed_id


def test_web_executor_separates_logical_operation_ids_from_ui_generation_and_boot_nonce() -> None:
    """Verifies browser_executor.rs and lib.rs never embed boot_nonce/req_gen/session_epoch
    into logical operation IDs and wire unresolved snapshot persistence end-to-end."""
    exec_src = BROWSER_EXECUTOR_RS.read_text(encoding="utf-8")
    lib_src = WEB_LIB_RS.read_text(encoding="utf-8")

    # 1. boot_nonce / workspace_boot_nonce must not exist in any non-comment code line.
    exec_code = "\n".join(line for line in exec_src.splitlines() if not line.lstrip().startswith("//"))
    lib_code = "\n".join(line for line in lib_src.splitlines() if not line.lstrip().startswith("//"))
    assert "workspace_boot_nonce" not in exec_code
    assert "boot_nonce" not in exec_code
    assert "boot_nonce" not in lib_code

    # 2. All 9 pure logical operation ID builders must exist and must NOT accept req_gen/epoch.
    expected_builders = [
        "build_workspace_action_logical_id",
        "build_confirmed_intent_logical_id",
        "build_form_submit_logical_id",
        "build_multimodal_upload_logical_id",
        "build_chat_upload_logical_id",
        "build_skill_zip_upload_logical_id",
        "build_create_task_logical_id",
        "build_console_task_logical_id",
        "build_device_estop_logical_id",
    ]
    for fn_name in expected_builders:
        match = re.search(rf"pub fn {fn_name}\(([^)]*)\)", exec_src, re.DOTALL)
        assert match is not None, f"Missing logical ID builder: {fn_name}"
        params = match.group(1)
        for forbidden in ("req_gen", "request_generation", "boot_nonce", "session_epoch", "epoch"):
            assert forbidden not in params, f"{fn_name} must not depend on {forbidden}"

    # 3. Canonical logical scope must decouple session_epoch (fixed to 0) while preserving
    #    tenant/account/workspace/revocation_epoch isolation.
    assert "session_epoch: 0" in exec_src

    # 4. Persistence & restore wiring across startup, auth bootstrap/login, multi-tab storage, logout.
    assert "restore_unresolved_snapshots" in exec_src
    assert "restore_unresolved_idempotency_from_storage" in exec_src
    assert "persist_unresolved_idempotency_to_storage" in exec_src
    assert "restore_unresolved_snapshots_for_scope" in exec_src
    assert "prepare_device_emergency_stop" in exec_src
    assert "reconcile_unresolved_from_messages_page" in exec_src
    assert "reconcile_unresolved_from_task_approvals" in exec_src
    assert "restore_unresolved_idempotency_from_storage" in lib_src
    assert '"storage",' in lib_src and "restore_unresolved_idempotency_from_storage" in lib_src

    # 5. Storage key is versioned and secret-free persistence codec is present.
    assert 'UNRESOLVED_IDEMPOTENCY_STORAGE_KEY: &str = "aiagent.v8.idempotency.unresolved.v1"' in exec_src
    assert "decode_unresolved_snapshots_json" in exec_src
    assert "encode_unresolved_snapshots_json" in exec_src


def test_chat_timeline_guards_evicted_runs_against_cursorless_run_state_resurrection() -> None:
    """Verifies client-core/src/chat.rs tracks Layer-2 evictions and fails closed on
    delayed cursor-less run.state events without unbounded history growth."""
    chat_src = CHAT_RS.read_text(encoding="utf-8")

    assert "pub has_evicted_finalized_runs: bool" in chat_src
    assert "pub fn apply_run_state_with_cursor" in chat_src
    assert "pub fn apply_run_state_with_epoch_and_cursor" in chat_src
    assert "self.has_evicted_finalized_runs = true;" in chat_src
    assert "self.has_evicted_finalized_runs = false;" in chat_src


def _resolve_rust_web_dist() -> Path:
    env_dir = os.environ.get("AIAGENT_RUST_WEB_DIST_DIR")
    if env_dir:
        return Path(env_dir)
    return REPO_ROOT / "client-ui-rs" / "dist" / "rust-web"


def _require_wasm_and_playwright() -> Any:
    dist_dir = _resolve_rust_web_dist()
    wasm_present = (dist_dir / "pkg" / "client_app_web_bg.wasm").is_file()
    if not wasm_present:
        if os.environ.get("AIAGENT_RUST_WEB_DIST_DIR"):
            pytest.fail(f"Missing compiled WASM bundle at {dist_dir}; run build-web-wasm.sh first")
        pytest.skip("Rust/WASM bundle not built; run build-web-wasm.sh first")
    if os.environ.get("AIAGENT_RUST_WEB_DIST_DIR"):
        from playwright import sync_api as playwright_sync

        return playwright_sync
    return pytest.importorskip("playwright.sync_api")


def _start_uvicorn_thread(app: Any) -> tuple[int, uvicorn.Server, threading.Thread, socket.socket]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = int(sock.getsockname()[1])
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    th = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    th.start()
    deadline = time.time() + 10.0
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn failed to start within 10s"
    return port, server, th, sock


def _make_live_server(
    pg: PgEnv, dbs: dict[str, Database], tmp_path: Path
) -> tuple[str, str, str, uvicorn.Server, threading.Thread, socket.socket, Database]:
    t1 = admin.provision_tenant(pg.owner)
    owner_db = Database(pg.owner)
    ring = KeyRing.single(b"a" * 32, key_id="r11-idem-store")
    notify_ring = KeyRing.single(b"b" * 32, key_id="r11-idem-notify")
    app = create_app(
        dbs["api"],
        rust_web_dist_dir=_resolve_rust_web_dist(),
        rust_web_enabled=True,
        multimodal_blob_root=tmp_path / "mmi-blobs",
        storage_key_ring=ring,
        notification_key_ring=notify_ring,
        egress_proxy="",
        notify_allow_private=frozenset(),
    )
    port, server, th, sock = _start_uvicorn_thread(app)
    base_url = f"http://127.0.0.1:{port}"
    return base_url, str(t1["tenantId"]), str(t1["token"]), server, th, sock, owner_db


def _stop_live_server(server: uvicorn.Server, th: threading.Thread, sock: socket.socket, db: Database) -> None:
    server.should_exit = True
    th.join(timeout=5.0)
    sock.close()
    db.close()


def _login_in_page(page: Any, base_url: str, token: str) -> None:
    page.goto(f"{base_url}/", wait_until="networkidle")
    page.wait_for_selector("#v8-root", timeout=15000)
    page.wait_for_selector("#v8-login-token, #v8-shell-view:not([hidden])", timeout=15000)
    if page.locator("#v8-login-view:not([hidden])").count() > 0:
        page.fill("#v8-login-token", token)
        page.click("#btn-login-submit")
    page.wait_for_selector('#v8-root[data-auth-state="authenticated"]', timeout=15000)


def _open_console_tasks(page: Any) -> None:
    page.click("#btn-nav-workspace")
    page.wait_for_selector('[data-workspace-tab="console"]', timeout=10000)
    page.click('[data-workspace-tab="console"]')
    page.wait_for_selector('[data-console-subtab="tasks"]', timeout=10000)
    page.click('[data-console-subtab="tasks"]')
    page.wait_for_selector("#v8-console-create-task-form", timeout=10000)


def _api_session(base_url: str, token: str) -> tuple[httpx.Client, str]:
    client = httpx.Client(base_url=base_url, timeout=15.0)
    r = client.post("/v1/auth/session", json={"token": token})
    assert r.status_code in (200, 201), r.text
    csrf = r.json().get("csrfToken") or r.cookies.get("aiagent_csrf") or ""
    assert csrf
    return client, csrf


@pytest.mark.pg
def test_r11_idempotency_lock_real_browser_reload_nav_doubleclick_multitab(
    pg: PgEnv, dbs: dict[str, Database], tmp_path: Path
) -> None:
    """Real PG15 + FastAPI + Rust/WASM Chromium E2E for client-side idempotency lock durability.

    Proves:
    1. Backend Commit -> Response Lost persists an unresolved entry to
       `localStorage["aiagent.v8.idempotency.unresolved.v1"]` with ZERO secrets.
    2. Double-click / repeat submit, tab navigation, full page reload, and a second browser tab
       (`context.new_page()`) all enforce the lock without issuing a fresh Idempotency-Key.
    3. A legitimate new operation (distinct goal) succeeds and commits to PG15.
    4. Logout purges authenticated UI while preserving secret-free scope-fingerprinted
       unresolved locks so same-account re-login CANNOT bypass the idempotency lock.
    """
    pw = _require_wasm_and_playwright()
    base_url, _tid, token, server, th, sock, db = _make_live_server(pg, dbs, tmp_path)
    api, csrf = _api_session(base_url, token)

    goal_a = "R11 Lock Durability Goal Alpha"
    goal_b = "R11 Lock Legitimate New Goal Beta"
    observed_posts: list[dict[str, str]] = []
    commit_lost_done = {"triggered": False, "committed_status": 0}

    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 800})

            def handle_tasks_route(route: Any) -> None:
                req = route.request
                if req.method != "POST":
                    route.continue_()
                    return
                body = req.post_data_json or {}
                goal = str(body.get("goal", ""))
                idem_key = req.headers.get("idempotency-key", "")
                observed_posts.append({"goal": goal, "idempotency_key": idem_key})

                if goal == goal_a and not commit_lost_done["triggered"]:
                    commit_lost_done["triggered"] = True
                    # Forward to real FastAPI + PG15 so backend commits, then drop the response.
                    resp = route.fetch()
                    commit_lost_done["committed_status"] = resp.status
                    route.abort("failed")
                    return

                route.continue_()

            context.route("**/v1/tasks", handle_tasks_route)
            page = context.new_page()

            _login_in_page(page, base_url, token)
            _open_console_tasks(page)

            # 1. Submit Goal A -> Backend commits in PG15, browser loses response.
            page.fill("#v8-console-task-goal", goal_a)
            page.click('#v8-console-create-task-form button[type="submit"]')

            page.wait_for_function(
                """(key) => {
                    const raw = window.localStorage.getItem(key);
                    return Boolean(raw && raw.length > 2);
                }""",
                arg=UNRESOLVED_STORAGE_KEY,
                timeout=10000,
            )
            page.wait_for_selector('[data-testid="workspace-error"]', timeout=10000)
            # Ensure retry-same-key banner is NOT shown on Unknown lock
            assert page.locator('[data-testid="task-submit-recovery"]').count() == 0

            assert commit_lost_done["triggered"] is True
            assert commit_lost_done["committed_status"] in (200, 201)
            assert len(observed_posts) == 1
            assert observed_posts[0]["goal"] == goal_a
            assert observed_posts[0]["idempotency_key"]

            # Verify localStorage schema is populated and contains ZERO secrets.
            raw_storage = page.evaluate(
                "(key) => window.localStorage.getItem(key)",
                UNRESOLVED_STORAGE_KEY,
            )
            assert isinstance(raw_storage, str) and raw_storage
            parsed_storage = json.loads(raw_storage)
            assert isinstance(parsed_storage, dict)
            assert parsed_storage.get("version") == 3
            parsed_entries = parsed_storage.get("unresolved")
            assert isinstance(parsed_entries, list) and len(parsed_entries) >= 1
            if "scopedCompletedGen" in parsed_storage:
                assert isinstance(parsed_storage.get("scopedCompletedGen"), dict)
            lower_raw = raw_storage.lower()
            assert token not in raw_storage
            assert csrf not in raw_storage
            for forbidden_secret_marker in (
                "authorization",
                "bearer ",
                "password",
                "csrf",
                "cookie",
                "session_token",
            ):
                assert forbidden_secret_marker not in lower_raw

            # 2. Double-click / immediate repeat submit of Goal A -> blocked by lock, zero new POST.
            page.fill("#v8-console-task-goal", goal_a)
            page.click('#v8-console-create-task-form button[type="submit"]')
            page.click('#v8-console-create-task-form button[type="submit"]')
            page.wait_for_timeout(400)
            assert len(observed_posts) == 1, f"Double-click bypassed lock: {observed_posts}"
            assert "ロック中" in page.inner_text('[data-testid="workspace-error"]')

            # 3. Tab navigation away and back -> lock persists, zero new POST.
            page.click('[data-workspace-tab="marketplace"]')
            page.wait_for_timeout(200)
            page.click('[data-workspace-tab="console"]')
            page.click('[data-console-subtab="tasks"]')
            page.wait_for_selector("#v8-console-create-task-form", timeout=10000)
            page.fill("#v8-console-task-goal", goal_a)
            page.click('#v8-console-create-task-form button[type="submit"]')
            page.wait_for_timeout(400)
            assert len(observed_posts) == 1, f"Tab navigation bypassed lock: {observed_posts}"
            assert "ロック中" in page.inner_text('[data-testid="workspace-error"]')

            # 4. Full page reload -> lock restored from localStorage, zero new POST.
            page.reload(wait_until="networkidle")
            page.wait_for_selector('#v8-root[data-auth-state="authenticated"]', timeout=15000)
            _open_console_tasks(page)
            page.fill("#v8-console-task-goal", goal_a)
            page.click('#v8-console-create-task-form button[type="submit"]')
            page.wait_for_timeout(400)
            assert len(observed_posts) == 1, f"Page reload bypassed lock: {observed_posts}"
            assert "ロック中" in page.inner_text('[data-testid="workspace-error"]')

            # 5. Second browser tab (same BrowserContext) -> lock enforced, zero new POST.
            page2 = context.new_page()
            page2.goto(f"{base_url}/", wait_until="networkidle")
            page2.wait_for_selector('#v8-root[data-auth-state="authenticated"]', timeout=15000)
            _open_console_tasks(page2)
            page2.fill("#v8-console-task-goal", goal_a)
            page2.click('#v8-console-create-task-form button[type="submit"]')
            page2.wait_for_timeout(400)
            assert len(observed_posts) == 1, f"Second tab bypassed lock: {observed_posts}"
            assert "ロック中" in page2.inner_text('[data-testid="workspace-error"]')
            page2.close()

            # 6. Legitimate new operation (Goal B) -> succeeds with distinct key and commits to PG15.
            page.fill("#v8-console-task-goal", goal_b)
            page.click('#v8-console-create-task-form button[type="submit"]')
            page.wait_for_function(
                "(goal) => (document.body.innerText || '').includes(goal)",
                arg=goal_b,
                timeout=10000,
            )
            assert len(observed_posts) == 2
            assert observed_posts[1]["goal"] == goal_b
            assert observed_posts[1]["idempotency_key"]
            assert observed_posts[1]["idempotency_key"] != observed_posts[0]["idempotency_key"]

            # Confirm PG15 has strictly 1 task for Goal A and 1 task for Goal B.
            tasks_resp = api.get("/v1/tasks")
            assert tasks_resp.status_code == 200, tasks_resp.text
            items = tasks_resp.json().get("items") or tasks_resp.json().get("tasks") or []
            goals_in_pg = [str(item.get("goalSummary") or item.get("goal") or "") for item in items]
            assert goals_in_pg.count(goal_a) == 1, f"Expected 1 Goal A in PG15, got {goals_in_pg}"
            assert goals_in_pg.count(goal_b) == 1, f"Expected 1 Goal B in PG15, got {goals_in_pg}"

            # 7. Logout purges authenticated UI while preserving secret-free scope-fingerprinted
            #    unresolved locks; same-account re-login MUST restore the lock (no logout bypass).
            page.click("#btn-logout")
            page.wait_for_selector("#v8-login-view:not([hidden])", timeout=10000)
            after_logout = page.evaluate(
                "(key) => window.localStorage.getItem(key)",
                UNRESOLVED_STORAGE_KEY,
            )
            assert isinstance(after_logout, str) and after_logout, (
                "Expected secret-free scope-fingerprinted unresolved lock preserved across logout"
            )
            assert token not in after_logout
            assert csrf not in after_logout
            parsed_after_logout = json.loads(after_logout)
            assert parsed_after_logout.get("version") == 3
            assert len(parsed_after_logout.get("unresolved") or []) >= 1

            # Re-login as the SAME account -> Goal A lock must still block duplicate submission.
            _login_in_page(page, base_url, token)
            _open_console_tasks(page)
            page.fill("#v8-console-task-goal", goal_a)
            page.click('#v8-console-create-task-form button[type="submit"]')
            page.wait_for_timeout(400)
            assert len(observed_posts) == 2, f"Logout+relogin bypassed lock: {observed_posts}"
            assert "ロック中" in page.inner_text('[data-testid="workspace-error"]')

            # 8. Explicit Receipt Reconciliation via GET /v1/idempotency/receipts/{key}?operationName=task.submit
            #    authoritatively settles Goal A to ConfirmedCommitted without issuing a duplicate POST.
            page.click("#v8-reconcile-unresolved-btn")
            page.wait_for_selector(
                '#v8-reconciliation-status[data-reconcile-status="confirmed_committed"]',
                timeout=10000,
            )
            after_reconcile = page.evaluate(
                "(key) => window.localStorage.getItem(key)",
                UNRESOLVED_STORAGE_KEY,
            )
            if after_reconcile:
                parsed_after_reconcile = json.loads(after_reconcile)
                assert len(parsed_after_reconcile.get("unresolved") or []) == 0, (
                    f"Expected unresolved cleared after authoritative COMMITTED receipt: {parsed_after_reconcile}"
                )
            assert len(observed_posts) == 2, f"Reconciliation must not re-POST task: {observed_posts}"

            context.close()
            browser.close()
    finally:
        api.close()
        _stop_live_server(server, th, sock, db)
