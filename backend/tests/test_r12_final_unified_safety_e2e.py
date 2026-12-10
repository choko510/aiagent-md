"""R12-Final Agent C — Unified Operation Safety & Receipt Closure E2E & Regression Suite.

Covers both:
1. Real PG15 + FastAPI + Rust/WASM Chromium E2E (`test_r12_final_unified_safety_real_browser_e2e`):
   - Backend Commit -> Response Lost via Playwright route interception
   - Secret-free `localStorage["aiagent.v8.idempotency.unresolved.v1"]` (`version == 3`)
   - Lock enforcement across double-click, full page reload, and multi-tab (`context.new_page()`)
   - Cross-account isolation on logout -> Account B login (Account A lock neither blocks Account B
     nor gets overwritten/deleted) -> Account A re-login (Account A lock still enforced)
   - Tampered/mismatched receipt fail-closed (wrong `operationKey` and `authoritativeProof: false`)
     keeps `#v8-reconciliation-status` at `unknown_locked` and preserves the unresolved lock
   - Authoritative real receipt reconciliation settles to `confirmed_committed`, clears unresolved
     entry from `localStorage`, issues ZERO duplicate POSTs, and preserves strictly 1 DB side effect
   - Legitimate new operation succeeds cleanly with a distinct `Idempotency-Key`
2. Real PG15 API/DB Contract Regression Tests (non-browser, run in both backend & wasm CI):
   - `abconfirmx.example` wildcard immunity (64-cap enforcement, GC retention, receipt lookup)
   - Cross-extension same `operationId` isolation & mandatory `extensionId` (400 `EXTENSION_ID_REQUIRED`)
   - Long >256-char key collision prevention (`v2k:` hash keys across store and HTTP receipt endpoints)
   - Compound `context.compact.run` partial success (HTTP 4xx, HTTP 5xx, corrupt JSON, `IN_PROGRESS`,
     message-only `OUTCOME_UNKNOWN`, full `COMMITTED_SUCCESS`) & zero duplicate downstream side effects
     on recovery.
"""

from __future__ import annotations

import copy
import json
import os
import secrets
import socket
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from aiagent_api.app import create_app
from aiagent_core import admin
from aiagent_core.commands import Scope
from aiagent_core.db import Database
from aiagent_core.ui_customization_v2 import (
    REFERENCE_EXTENSIONS,
    CapabilityDispatcherV2,
    PostgresUiCustomizationV2Store,
    ProductionChatService,
    ProductionContextService,
    UiCustomizationV2Error,
    _build_downstream_op_key,
    _build_v2_guard_key,
    canonical_sha256,
)
from aiagent_domain import uuid7
from aiagent_gateways.context_keys import KeyRing
from fastapi.testclient import TestClient

try:
    from conftest import PgEnv
except ModuleNotFoundError:
    from tests.conftest import PgEnv

REPO_ROOT = Path(__file__).resolve().parents[2]
UNRESOLVED_STORAGE_KEY = "aiagent.v8.idempotency.unresolved.v1"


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
) -> tuple[str, dict[str, str], dict[str, str], uvicorn.Server, threading.Thread, socket.socket, Database]:
    account_a = admin.provision_tenant(pg.owner)
    account_b = admin.provision_tenant(pg.owner)
    owner_db = Database(pg.owner)
    ring = KeyRing.single(b"a" * 32, key_id="r12-final-store")
    notify_ring = KeyRing.single(b"b" * 32, key_id="r12-final-notify")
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
    return base_url, account_a, account_b, server, th, sock, owner_db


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


def _activate_pg_ext(store: PostgresUiCustomizationV2Store, scope: Scope, ext_id: str) -> dict[str, Any]:
    manifest = copy.deepcopy(REFERENCE_EXTENSIONS[ext_id])
    rel = store.create_release(
        scope,
        extension_id=ext_id,
        version="1.0.0",
        package_kind="client-ui",
        manifest=manifest,
    )
    store.approve_release(
        scope,
        release_id=rel["releaseId"],
        expected_artifact_sha256=rel["artifactSha256"],
        approved_capabilities=list(manifest.get("permissions", [])),
    )
    st = store.get_state(scope)
    store.activate_release(
        scope,
        release_id=rel["releaseId"],
        expected_artifact_sha256=rel["artifactSha256"],
        expected_config_revision=int(st["configRevision"]),
    )
    return rel


def _seed_pg_space_and_channel(owner_db: Database, scope: Scope, name_prefix: str) -> tuple[str, str]:
    space_id = uuid7()
    channel_id = uuid7()
    with owner_db.tx() as c:
        c.execute(
            "INSERT INTO agent.ui_spaces (id, tenant_id, owner_user_id, workspace_id, kind, name)"
            " VALUES (%s, %s, %s, %s, 'personal', %s)",
            (space_id, scope.tenant_id, scope.user_id, scope.workspace_id, f"{name_prefix} Space"),
        )
        c.execute(
            "INSERT INTO agent.ui_channels"
            " (id, space_id, tenant_id, owner_user_id, workspace_id, kind, name, is_default)"
            " VALUES (%s, %s, %s, %s, %s, 'main', %s, true)",
            (channel_id, space_id, scope.tenant_id, scope.user_id, scope.workspace_id, f"{name_prefix} Channel"),
        )
    return space_id, channel_id


@pytest.mark.pg
def test_r12_final_unified_safety_real_browser_e2e(pg: PgEnv, dbs: dict[str, Database], tmp_path: Path) -> None:
    """Real PG15 + FastAPI + Rust/WASM Chromium E2E for R12-Final unified operation safety.

    Verifies all 7 safety invariants end-to-end:
    1. Backend Commit -> Response Lost persists `version == 3` secret-free unresolved lock.
    2. Double-click / repeat submit blocked with ZERO duplicate POST & ZERO duplicate DB row.
    3. Full page reload & Multi-tab (`context.new_page()`) preserve lock with ZERO duplicate POST.
    4. Account switch (Account A -> logout -> Account B -> logout -> Account A) isolates locks
       without overwriting/deleting Account A's persisted record and still blocks Account A.
    5. Tampered/mismatched receipts (wrong `operationKey` and `authoritativeProof: false`)
       fail closed (`unknown_locked`) without clearing the unresolved lock.
    6. Authoritative real receipt reconciliation settles to `confirmed_committed`, clears
       Account A's unresolved entry from `localStorage`, issues ZERO duplicate POSTs, and keeps
       strictly 1 side effect in PG15.
    7. Legitimate new operation succeeds cleanly with a distinct `Idempotency-Key`.
    """
    pw = _require_wasm_and_playwright()
    base_url, account_a, account_b, server, th, sock, owner_db = _make_live_server(pg, dbs, tmp_path)
    token_a = str(account_a["token"])
    token_b = str(account_b["token"])
    api_a, csrf_a = _api_session(base_url, token_a)
    api_b, csrf_b = _api_session(base_url, token_b)

    goal_a = "R12-Final Unified Safety Goal Alpha"
    goal_b = "R12-Final Unified Safety Goal Beta"
    observed_posts: list[dict[str, str]] = []
    commit_lost_done = {"triggered": False, "committed_status": 0}
    tamper_mode: dict[str, str] = {"mode": "off"}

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
                    resp = route.fetch()
                    commit_lost_done["committed_status"] = resp.status
                    route.abort("failed")
                    return

                route.continue_()

            def handle_receipt_tamper_route(route: Any) -> None:
                mode = tamper_mode["mode"]
                if mode == "off" or route.request.method != "GET":
                    route.continue_()
                    return
                resp = route.fetch()
                payload = resp.json()
                if mode == "wrong_key":
                    payload["operationKey"] = "tampered-mismatched-operation-key"
                    payload["status"] = "COMMITTED"
                    payload["authoritativeProof"] = True
                elif mode == "unproven":
                    payload["status"] = "COMMITTED"
                    payload["authoritativeProof"] = False
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(payload),
                )

            context.route("**/v1/tasks", handle_tasks_route)
            page = context.new_page()

            # 1. Account A logs in and submits Goal A -> Backend commits to PG15, response lost.
            _login_in_page(page, base_url, token_a)
            _open_console_tasks(page)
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
            assert commit_lost_done["triggered"] is True
            assert commit_lost_done["committed_status"] in (200, 201)
            assert len(observed_posts) == 1
            assert observed_posts[0]["goal"] == goal_a
            assert observed_posts[0]["idempotency_key"]

            raw_storage = page.evaluate(
                "(key) => window.localStorage.getItem(key)",
                UNRESOLVED_STORAGE_KEY,
            )
            assert isinstance(raw_storage, str) and raw_storage
            parsed_storage = json.loads(raw_storage)
            assert isinstance(parsed_storage, dict)
            assert parsed_storage.get("version") == 3
            unresolved_a = parsed_storage.get("unresolved")
            assert isinstance(unresolved_a, list) and len(unresolved_a) == 1
            account_a_scope_fp = str(unresolved_a[0].get("scopeFingerprint") or "")
            account_a_idem_key = str(unresolved_a[0].get("idempotencyKey") or "")
            assert account_a_scope_fp
            assert account_a_idem_key == observed_posts[0]["idempotency_key"]

            lower_raw = raw_storage.lower()
            for secret_val in (token_a, token_b, csrf_a, csrf_b):
                assert secret_val not in raw_storage
            for forbidden_marker in (
                "authorization",
                "bearer ",
                "password",
                "csrf",
                "cookie",
                "session_token",
            ):
                assert forbidden_marker not in lower_raw

            # 2. Double-click / repeat submit -> blocked by lock, ZERO duplicate POST, ZERO duplicate DB row.
            page.fill("#v8-console-task-goal", goal_a)
            page.click('#v8-console-create-task-form button[type="submit"]')
            page.click('#v8-console-create-task-form button[type="submit"]')
            page.wait_for_timeout(400)
            assert len(observed_posts) == 1, f"Double-click bypassed lock: {observed_posts}"
            assert "ロック中" in page.inner_text('[data-testid="workspace-error"]')

            tasks_a_resp = api_a.get("/v1/tasks")
            assert tasks_a_resp.status_code == 200, tasks_a_resp.text
            items_a = tasks_a_resp.json().get("items") or tasks_a_resp.json().get("tasks") or []
            goals_a_pg = [str(it.get("goalSummary") or it.get("goal") or "") for it in items_a]
            assert goals_a_pg.count(goal_a) == 1

            # 3. Full page reload + Multi-tab (context.new_page()) -> lock preserved, ZERO duplicate POST.
            page.reload(wait_until="networkidle")
            page.wait_for_selector('#v8-root[data-auth-state="authenticated"]', timeout=15000)
            _open_console_tasks(page)
            page.fill("#v8-console-task-goal", goal_a)
            page.click('#v8-console-create-task-form button[type="submit"]')
            page.wait_for_timeout(400)
            assert len(observed_posts) == 1, f"Page reload bypassed lock: {observed_posts}"
            assert "ロック中" in page.inner_text('[data-testid="workspace-error"]')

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

            # 4. Account switch: logout A -> login B -> B is NOT blocked by A's lock & A's record stays intact ->
            #    logout B -> re-login A -> A's lock is STILL enforced.
            page.click("#btn-logout")
            page.wait_for_selector("#v8-login-view:not([hidden])", timeout=10000)

            _login_in_page(page, base_url, token_b)
            _open_console_tasks(page)
            page.fill("#v8-console-task-goal", goal_a)
            page.click('#v8-console-create-task-form button[type="submit"]')
            page.wait_for_function(
                "(goal) => (document.body.innerText || '').includes(goal)",
                arg=goal_a,
                timeout=10000,
            )
            assert len(observed_posts) == 2, f"Account B should not be blocked by Account A's lock: {observed_posts}"
            assert observed_posts[1]["goal"] == goal_a
            assert observed_posts[1]["idempotency_key"]

            # Verify Account B committed to PG15 and Account A's localStorage lock was NOT overwritten/deleted.
            tasks_b_resp = api_b.get("/v1/tasks")
            assert tasks_b_resp.status_code == 200, tasks_b_resp.text
            items_b = tasks_b_resp.json().get("items") or tasks_b_resp.json().get("tasks") or []
            goals_b_pg = [str(it.get("goalSummary") or it.get("goal") or "") for it in items_b]
            assert goals_b_pg.count(goal_a) == 1

            storage_during_b = json.loads(
                page.evaluate("(key) => window.localStorage.getItem(key)", UNRESOLVED_STORAGE_KEY)
            )
            assert storage_during_b.get("version") == 3
            preserved_a = [
                entry
                for entry in (storage_during_b.get("unresolved") or [])
                if entry.get("scopeFingerprint") == account_a_scope_fp
                and entry.get("idempotencyKey") == account_a_idem_key
            ]
            assert len(preserved_a) == 1, f"Account B overwrote/deleted Account A's lock: {storage_during_b}"

            # Logout Account B -> re-login Account A -> Account A's lock MUST still block Goal A.
            page.click("#btn-logout")
            page.wait_for_selector("#v8-login-view:not([hidden])", timeout=10000)
            _login_in_page(page, base_url, token_a)
            _open_console_tasks(page)
            page.fill("#v8-console-task-goal", goal_a)
            page.click('#v8-console-create-task-form button[type="submit"]')
            page.wait_for_timeout(400)
            assert len(observed_posts) == 2, f"Account switch bypassed Account A's lock: {observed_posts}"
            assert "ロック中" in page.inner_text('[data-testid="workspace-error"]')

            # 5. Tampered/mismatched receipt fail-closed -> stays `unknown_locked` and lock NOT cleared.
            context.route("**/v1/idempotency/receipts/**", handle_receipt_tamper_route)

            # 5a. Wrong operationKey in receipt response
            tamper_mode["mode"] = "wrong_key"
            page.click("#v8-reconcile-unresolved-btn")
            page.wait_for_selector(
                '#v8-reconciliation-status[data-reconcile-status="unknown_locked"]',
                timeout=10000,
            )
            after_wrong_key = json.loads(
                page.evaluate("(key) => window.localStorage.getItem(key)", UNRESOLVED_STORAGE_KEY)
            )
            assert len(after_wrong_key.get("unresolved") or []) == 1, (
                f"Wrong operationKey receipt must NOT clear lock: {after_wrong_key}"
            )

            # 5b. authoritativeProof: false in receipt response
            tamper_mode["mode"] = "unproven"
            page.click("#v8-reconcile-unresolved-btn")
            page.wait_for_selector(
                '#v8-reconciliation-status[data-reconcile-status="unknown_locked"]',
                timeout=10000,
            )
            after_unproven = json.loads(
                page.evaluate("(key) => window.localStorage.getItem(key)", UNRESOLVED_STORAGE_KEY)
            )
            assert len(after_unproven.get("unresolved") or []) == 1, (
                f"Unproven receipt (authoritativeProof=false) must NOT clear lock: {after_unproven}"
            )

            # Confirm lock is still enforced after both tampered receipt attempts.
            page.fill("#v8-console-task-goal", goal_a)
            page.click('#v8-console-create-task-form button[type="submit"]')
            page.wait_for_timeout(400)
            assert len(observed_posts) == 2, f"Tampered receipt unlocked Goal A: {observed_posts}"

            # 6. Authoritative real receipt reconciliation -> settles to `confirmed_committed`,
            #    clears unresolved entry from localStorage, ZERO duplicate POST, strictly 1 DB side effect.
            tamper_mode["mode"] = "off"
            context.unroute("**/v1/idempotency/receipts/**", handle_receipt_tamper_route)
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
                parsed_after = json.loads(after_reconcile)
                assert len(parsed_after.get("unresolved") or []) == 0, (
                    f"Expected unresolved cleared after real COMMITTED receipt: {parsed_after}"
                )
            assert len(observed_posts) == 2, f"Reconciliation must not re-POST task: {observed_posts}"

            tasks_a_after_rec = api_a.get("/v1/tasks")
            assert tasks_a_after_rec.status_code == 200
            items_a_after = tasks_a_after_rec.json().get("items") or tasks_a_after_rec.json().get("tasks") or []
            goals_a_after = [str(it.get("goalSummary") or it.get("goal") or "") for it in items_a_after]
            assert goals_a_after.count(goal_a) == 1

            # 7. Legitimate new operation (Goal B) succeeds cleanly with a distinct key.
            page.fill("#v8-console-task-goal", goal_b)
            page.click('#v8-console-create-task-form button[type="submit"]')
            page.wait_for_function(
                "(goal) => (document.body.innerText || '').includes(goal)",
                arg=goal_b,
                timeout=10000,
            )
            assert len(observed_posts) == 3
            assert observed_posts[2]["goal"] == goal_b
            assert observed_posts[2]["idempotency_key"]
            assert observed_posts[2]["idempotency_key"] != observed_posts[0]["idempotency_key"]

            tasks_a_final = api_a.get("/v1/tasks")
            assert tasks_a_final.status_code == 200
            items_a_final = tasks_a_final.json().get("items") or tasks_a_final.json().get("tasks") or []
            goals_a_final = [str(it.get("goalSummary") or it.get("goal") or "") for it in items_a_final]
            assert goals_a_final.count(goal_a) == 1
            assert goals_a_final.count(goal_b) == 1

            context.close()
            browser.close()
    finally:
        api_a.close()
        api_b.close()
        _stop_live_server(server, th, sock, owner_db)


@pytest.mark.pg
def test_r12_final_wildcard_extension_immunity_pg15(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
) -> None:
    """PG15 regression: `abconfirmx.example` wildcard immunity across 64-cap enforcement,
    GC retention of backdated unresolved rows, and both HTTP receipt endpoints.
    """
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    api_db = Database(pg.dsn["api"])
    try:
        store = PostgresUiCustomizationV2Store(api_db)
        wildcard_ext = "abconfirmx.example"
        p_sha = canonical_sha256({"text": "wildcard-regression"})
        art_sha = canonical_sha256({"manifest": wildcard_ext})

        op_ids: list[str] = []
        for idx in range(64):
            op_id = f"op-r12f-wc-{idx:02d}-{secrets.token_hex(3)}"
            op_ids.append(op_id)
            store.acquire_idempotency(
                scope,
                extension_id=wildcard_ext,
                idempotency_key=op_id,
                capability_id="chat.messages.send",
                payload_sha256=p_sha,
                artifact_sha256=art_sha,
            )

        # 65th unresolved operation MUST fail closed with 429 UNRESOLVED_OPERATIONS_LIMIT.
        with pytest.raises(UiCustomizationV2Error) as exc_cap:
            store.acquire_idempotency(
                scope,
                extension_id=wildcard_ext,
                idempotency_key=f"op-r12f-wc-65-{secrets.token_hex(3)}",
                capability_id="chat.messages.send",
                payload_sha256=p_sha,
                artifact_sha256=art_sha,
            )
        assert exc_cap.value.http_status == 429
        assert exc_cap.value.code == "UNRESOLVED_OPERATIONS_LIMIT"

        # Backdate expires_at on first unresolved row -> GC MUST retain all 64 unresolved rows.
        target_op = op_ids[0]
        with dbs["owner"].tx() as c:
            c.execute(
                "UPDATE agent.ui_capability_runtime_guard SET expires_at = now() - interval '3 days'"
                " WHERE tenant_id = %s AND guard_key = %s",
                (scope.tenant_id, f"{wildcard_ext}:{target_op}"),
            )
        gc_res = store.gc_idempotency_guards(scope)
        assert gc_res["deleted"] == 0
        assert gc_res["retainedUnresolved"] == 64

        # Both store & HTTP receipt endpoints must resolve wildcard_ext cleanly.
        receipt = store.lookup_operation_receipt(scope, operation_key=target_op, extension_id=wildcard_ext)
        assert receipt["status"] == "IN_PROGRESS"
        assert receipt["extensionId"] == wildcard_ext

        app = create_app(api_db)
        app.state.ui_customization_v2_store = store
        hdr = {"Authorization": f"Bearer {tenant['token']}"}
        with TestClient(app) as client:
            r_unified = client.get(
                f"/v1/idempotency/receipts/{target_op}?operationName=ui.v2.capability&extensionId={wildcard_ext}",
                headers=hdr,
            )
            assert r_unified.status_code == 200, r_unified.text
            assert r_unified.json()["status"] == "IN_PROGRESS"
            assert r_unified.json()["extensionId"] == wildcard_ext

            r_v2 = client.get(
                f"/v1/ui/v2/capabilities/receipts/{target_op}?extensionId={wildcard_ext}",
                headers=hdr,
            )
            assert r_v2.status_code == 200, r_v2.text
            assert r_v2.json()["status"] == "IN_PROGRESS"
            assert r_v2.json()["extensionId"] == wildcard_ext
    finally:
        api_db.close()


@pytest.mark.pg
def test_r12_final_cross_extension_isolation_and_mandatory_extension_id_pg15(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
) -> None:
    """PG15 regression: cross-extension same `operationId` isolation across receipts and
    downstream chat/compaction side effects, plus mandatory `extensionId` (400 `EXTENSION_ID_REQUIRED`).
    """
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    api_db = Database(pg.dsn["api"])
    try:
        store = PostgresUiCustomizationV2Store(api_db)
        app = create_app(api_db)
        app.state.ui_customization_v2_store = store
        hdr = {"Authorization": f"Bearer {tenant['token']}"}
        shared_op = f"op-r12f-iso-{secrets.token_hex(5)}"

        # 1. Missing or blank extensionId MUST return 400 EXTENSION_ID_REQUIRED on both endpoints.
        with TestClient(app) as client:
            for url in (
                f"/v1/idempotency/receipts/{shared_op}?operationName=ui.v2.capability",
                f"/v1/idempotency/receipts/{shared_op}?operationName=ui.v2.capability&extensionId=",
                f"/v1/idempotency/receipts/{shared_op}?operationName=ui.v2.capability&extensionId=%20%20",
                f"/v1/ui/v2/capabilities/receipts/{shared_op}",
                f"/v1/ui/v2/capabilities/receipts/{shared_op}?extensionId=",
                f"/v1/ui/v2/capabilities/receipts/{shared_op}?extensionId=%20",
            ):
                resp = client.get(url, headers=hdr)
                assert resp.status_code == 400, f"{url} -> {resp.status_code} {resp.text}"
                assert resp.json()["detail"]["error"] == "EXTENSION_ID_REQUIRED"

        # 2. Same operationId across ext.alpha and ext.beta stays completely isolated in receipts.
        p_sha_a = canonical_sha256({"ext": "alpha"})
        p_sha_b = canonical_sha256({"ext": "beta"})
        art_sha = canonical_sha256({"art": "shared"})
        for ext_id, p_sha, msg_id in (
            ("ext.alpha", p_sha_a, "msg-alpha-1"),
            ("ext.beta", p_sha_b, "msg-beta-1"),
        ):
            store.acquire_idempotency(
                scope,
                extension_id=ext_id,
                idempotency_key=shared_op,
                capability_id="chat.messages.send",
                payload_sha256=p_sha,
                artifact_sha256=art_sha,
            )
            store.complete_idempotency(
                scope,
                extension_id=ext_id,
                idempotency_key=shared_op,
                capability_id="chat.messages.send",
                payload_sha256=p_sha,
                artifact_sha256=art_sha,
                envelope={"result": {"messageId": msg_id}},
            )

        with TestClient(app) as client:
            r_a = client.get(
                f"/v1/idempotency/receipts/{shared_op}?operationName=ui.v2.capability&extensionId=ext.alpha",
                headers=hdr,
            )
            r_b = client.get(
                f"/v1/idempotency/receipts/{shared_op}?operationName=ui.v2.capability&extensionId=ext.beta",
                headers=hdr,
            )
            r_c = client.get(
                f"/v1/idempotency/receipts/{shared_op}?operationName=ui.v2.capability&extensionId=ext.gamma",
                headers=hdr,
            )
            assert r_a.status_code == 200 and r_a.json()["resourceId"] == "msg-alpha-1"
            assert r_b.status_code == 200 and r_b.json()["resourceId"] == "msg-beta-1"
            assert r_c.status_code == 200 and r_c.json()["status"] == "NOT_FOUND"

        # 3. Same operationId across ext.alpha and ext.beta is isolated in downstream chat & compact.
        _space_id, channel_id = _seed_pg_space_and_channel(dbs["owner"], scope, "R12F-Iso")
        chat_svc = ProductionChatService(lambda: api_db)
        out_a = chat_svc.send_message(
            scope,
            text="alpha isolated message",
            payload={"channelId": channel_id},
            idempotency_key=shared_op,
            extension_id="ext.alpha",
        )
        out_b = chat_svc.send_message(
            scope,
            text="beta isolated message",
            payload={"channelId": channel_id},
            idempotency_key=shared_op,
            extension_id="ext.beta",
        )
        assert out_a["messageId"] != out_b["messageId"]

        dispatched_keys: list[str] = []

        def _fake_task_dispatcher(
            sc: Scope, goal: str, *, profile: str = "default", idempotency_key: str = ""
        ) -> dict[str, Any]:
            del sc, goal, profile
            dispatched_keys.append(idempotency_key)
            return {"taskId": f"task-iso-{len(dispatched_keys)}"}

        ctx_svc = ProductionContextService(lambda: api_db, task_dispatcher=_fake_task_dispatcher)
        c_a = ctx_svc.compact(scope, {"channelId": channel_id}, idempotency_key=shared_op, extension_id="ext.alpha")
        c_b = ctx_svc.compact(scope, {"channelId": channel_id}, idempotency_key=shared_op, extension_id="ext.beta")
        assert c_a["summaryMessageId"] != c_b["summaryMessageId"]
        assert c_a["taskId"] != c_b["taskId"]
        assert len(dispatched_keys) == 2 and dispatched_keys[0] != dispatched_keys[1]
    finally:
        api_db.close()


@pytest.mark.pg
def test_r12_final_long_key_collision_prevention_pg15(
    pg: PgEnv,
    tenant: dict[str, str],
) -> None:
    """PG15 regression: >256-char (extensionId + operationId) keys never collide in guard storage
    or HTTP receipt lookups.
    """
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    api_db = Database(pg.dsn["api"])
    try:
        store = PostgresUiCustomizationV2Store(api_db)
        long_ext = "ext." + ("k" * 116)
        long_op_1 = ("z" * 170) + "-first"
        long_op_2 = ("z" * 170) + "-second"
        assert len(f"{long_ext}:{long_op_1}") > 256
        assert len(f"{long_ext}:{long_op_2}") > 256

        gk1 = _build_v2_guard_key(long_ext, long_op_1)
        gk2 = _build_v2_guard_key(long_ext, long_op_2)
        assert gk1 != gk2
        assert len(gk1) == 68 and gk1.startswith("v2k:")
        assert len(gk2) == 68 and gk2.startswith("v2k:")

        art_sha = canonical_sha256({"art": "long-key"})
        for op_key, res_id in ((long_op_1, "pg-long-1"), (long_op_2, "pg-long-2")):
            p_sha = canonical_sha256({"op": op_key})
            store.acquire_idempotency(
                scope,
                extension_id=long_ext,
                idempotency_key=op_key,
                capability_id="chat.messages.send",
                payload_sha256=p_sha,
                artifact_sha256=art_sha,
            )
            store.complete_idempotency(
                scope,
                extension_id=long_ext,
                idempotency_key=op_key,
                capability_id="chat.messages.send",
                payload_sha256=p_sha,
                artifact_sha256=art_sha,
                envelope={"result": {"messageId": res_id}},
            )

        assert (
            store.lookup_operation_receipt(scope, operation_key=long_op_1, extension_id=long_ext)["resourceId"]
            == "pg-long-1"
        )
        assert (
            store.lookup_operation_receipt(scope, operation_key=long_op_2, extension_id=long_ext)["resourceId"]
            == "pg-long-2"
        )

        app = create_app(api_db)
        app.state.ui_customization_v2_store = store
        hdr = {"Authorization": f"Bearer {tenant['token']}"}
        with TestClient(app) as client:
            r1 = client.get(
                f"/v1/idempotency/receipts/{long_op_1}?operationName=ui.v2.capability&extensionId={long_ext}",
                headers=hdr,
            )
            r2 = client.get(
                f"/v1/idempotency/receipts/{long_op_2}?operationName=ui.v2.capability&extensionId={long_ext}",
                headers=hdr,
            )
            assert r1.status_code == 200 and r1.json()["resourceId"] == "pg-long-1"
            assert r2.status_code == 200 and r2.json()["resourceId"] == "pg-long-2"
    finally:
        api_db.close()


@pytest.mark.pg
def test_r12_final_compound_context_compact_partial_success_and_recovery_pg15(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
) -> None:
    """PG15 regression: compound `context.compact.run` classification across HTTP 4xx, HTTP 5xx,
    corrupt JSON, `IN_PROGRESS`, message-only `OUTCOME_UNKNOWN`, full `COMMITTED_SUCCESS`,
    and zero duplicate downstream side effects on recovery.
    """
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    api_db = Database(pg.dsn["api"])
    try:
        store = PostgresUiCustomizationV2Store(api_db)
        rel_ctx = _activate_pg_ext(store, scope, "ext.context-meter")
        art_sha = str(rel_ctx["artifactSha256"])
        ext_id = "ext.context-meter"

        space_id, channel_id = _seed_pg_space_and_channel(dbs["owner"], scope, "R12F-Compact")
        p_sha = canonical_sha256({"channelId": channel_id})

        def _seed_summary(op_id: str) -> str:
            msg_id = uuid7()
            sum_key = _build_downstream_op_key("compact_msg", ext_id, op_id)
            with dbs["owner"].tx() as c:
                c.execute(
                    "INSERT INTO agent.ui_messages"
                    " (id, space_id, channel_id, tenant_id, owner_user_id, workspace_id, role, content, idempotency_key)"
                    " VALUES (%s, %s, %s, %s, %s, %s, 'system', '[summary]', %s)",
                    (msg_id, space_id, channel_id, scope.tenant_id, scope.user_id, scope.workspace_id, sum_key),
                )
            return msg_id

        def _seed_task_row(
            op_id: str,
            *,
            http_status: int | None,
            resp_json: Any,
            completed: bool,
        ) -> None:
            task_key = _build_downstream_op_key("compact_task", ext_id, op_id)
            with dbs["owner"].tx() as c:
                c.execute(
                    """
                    INSERT INTO agent.api_idempotency (
                        tenant_id, actor_user_id, operation_name, operation_key, request_sha256,
                        response_http_status, response_json, completed_at, expires_at
                    )
                    VALUES (%s, %s, 'task.submit', %s, %s, %s, %s::jsonb, %s, now() + interval '1 day')
                    """,
                    (
                        scope.tenant_id,
                        scope.user_id,
                        task_key,
                        p_sha,
                        http_status,
                        json.dumps(resp_json) if resp_json is not None else None,
                        datetime.now(UTC) if completed else None,
                    ),
                )

        dispatch_calls: list[str] = []

        def _task_dispatcher(
            sc: Scope, goal: str, *, profile: str = "default", idempotency_key: str = ""
        ) -> dict[str, Any]:
            del sc, goal, profile
            dispatch_calls.append(idempotency_key)
            tid = f"task-r12f-{len(dispatch_calls)}"
            with dbs["owner"].tx() as c:
                c.execute(
                    """
                    INSERT INTO agent.api_idempotency (
                        tenant_id, actor_user_id, operation_name, operation_key, request_sha256,
                        response_http_status, response_json, completed_at, expires_at
                    )
                    VALUES (%s, %s, 'task.submit', %s, %s, 201, %s::jsonb, now(), now() + interval '1 day')
                    ON CONFLICT DO NOTHING
                    """,
                    (scope.tenant_id, scope.user_id, idempotency_key, p_sha, json.dumps({"taskId": tid})),
                )
            return {"taskId": tid}

        ctx_svc = ProductionContextService(lambda: api_db, task_dispatcher=_task_dispatcher)
        disp = CapabilityDispatcherV2(store=store, context_service=ctx_svc)

        def _acquire(tag: str) -> str:
            op_id = f"op-r12f-{tag}-{secrets.token_hex(4)}"
            store.acquire_idempotency(
                scope,
                extension_id=ext_id,
                idempotency_key=op_id,
                capability_id="context.compact.run",
                payload_sha256=p_sha,
                artifact_sha256=art_sha,
            )
            return op_id

        # 1. HTTP 4xx partial failure -> COMMITTED_FAILURE
        op_4xx = _acquire("4xx")
        msg_4xx = _seed_summary(op_4xx)
        _seed_task_row(op_4xx, http_status=422, resp_json={"error": "INVALID_TASK"}, completed=True)
        rec_4xx = disp.reconcile_unresolved_operation(scope, extension_id=ext_id, idempotency_key=op_4xx)
        assert rec_4xx["outcomeClassification"] == "COMMITTED_FAILURE"
        assert rec_4xx["httpStatus"] == 422
        assert rec_4xx["reconciliationStatus"] == "RECONCILED_FAILED"
        se_4xx = {se["kind"]: se for se in rec_4xx["sideEffects"]}
        assert se_4xx["compact_summary_message"]["resourceId"] == msg_4xx
        assert se_4xx["compact_task"]["outcomeClassification"] == "COMMITTED_FAILURE"

        # 2. HTTP 5xx partial failure -> COMMITTED_FAILURE
        op_5xx = _acquire("5xx")
        _seed_summary(op_5xx)
        _seed_task_row(op_5xx, http_status=503, resp_json={"error": "BACKEND_DOWN"}, completed=True)
        rec_5xx = disp.reconcile_unresolved_operation(scope, extension_id=ext_id, idempotency_key=op_5xx)
        assert rec_5xx["outcomeClassification"] == "COMMITTED_FAILURE"
        assert rec_5xx["httpStatus"] == 503
        assert rec_5xx["reconciliationStatus"] == "RECONCILED_FAILED"

        # 3. Corrupt JSON (HTTP 201 without taskId) -> COMMITTED_FAILURE
        op_corrupt = _acquire("corrupt")
        _seed_summary(op_corrupt)
        _seed_task_row(op_corrupt, http_status=201, resp_json={"malformed": True}, completed=True)
        rec_corrupt = disp.reconcile_unresolved_operation(scope, extension_id=ext_id, idempotency_key=op_corrupt)
        assert rec_corrupt["outcomeClassification"] == "COMMITTED_FAILURE"
        assert rec_corrupt["httpStatus"] >= 400

        # 4. Task IN_PROGRESS (completed_at IS NULL) -> IN_PROGRESS
        op_inprog = _acquire("inprog")
        _seed_summary(op_inprog)
        _seed_task_row(op_inprog, http_status=None, resp_json=None, completed=False)
        rec_inprog = disp.reconcile_unresolved_operation(scope, extension_id=ext_id, idempotency_key=op_inprog)
        assert rec_inprog["status"] == "IN_PROGRESS"
        assert rec_inprog["outcomeClassification"] == "IN_PROGRESS"

        # 5. Message-only (compact_task ABSENT) -> OUTCOME_UNKNOWN (never COMMITTED_SUCCESS)
        op_msg_only = _acquire("msgonly")
        _seed_summary(op_msg_only)
        rec_msg_only = disp.reconcile_unresolved_operation(
            scope, extension_id=ext_id, idempotency_key=op_msg_only, mark_not_executed_if_absent=True
        )
        assert rec_msg_only["outcomeClassification"] == "OUTCOME_UNKNOWN"
        assert rec_msg_only["status"] != "COMMITTED"

        # 6. Full COMMITTED_SUCCESS -> COMMITTED / 200
        op_ok = _acquire("ok")
        msg_ok = _seed_summary(op_ok)
        _seed_task_row(op_ok, http_status=201, resp_json={"taskId": "task-ok-r12f"}, completed=True)
        rec_ok = disp.reconcile_unresolved_operation(scope, extension_id=ext_id, idempotency_key=op_ok)
        assert rec_ok["status"] == "COMMITTED"
        assert rec_ok["httpStatus"] == 200
        assert rec_ok["outcomeClassification"] == "COMMITTED_SUCCESS"
        assert rec_ok["resourceId"] == msg_ok

        # 7. Recovery produces ZERO duplicate downstream messages or tasks.
        op_recover = f"op-r12f-recover-{secrets.token_hex(4)}"
        before_calls = len(dispatch_calls)
        first = ctx_svc.compact(scope, {"channelId": channel_id}, idempotency_key=op_recover, extension_id=ext_id)
        second = ctx_svc.compact(scope, {"channelId": channel_id}, idempotency_key=op_recover, extension_id=ext_id)
        assert first["summaryMessageId"] == second["summaryMessageId"]
        assert first["taskId"] == second["taskId"]
        assert len(dispatch_calls) == before_calls + 1

        sum_key = _build_downstream_op_key("compact_msg", ext_id, op_recover)
        with dbs["owner"].tx() as c:
            cnt = c.execute(
                "SELECT count(*) AS cnt FROM agent.ui_messages WHERE tenant_id = %s AND idempotency_key = %s",
                (scope.tenant_id, sum_key),
            ).fetchone()["cnt"]
        assert int(cnt) == 1
    finally:
        api_db.close()


@pytest.mark.pg
def test_r12_final_v2_capability_response_lost_reload_receipt_chromium_e2e(
    pg: PgEnv, dbs: dict[str, Database], tmp_path: Path
) -> None:
    """Real PG15 + FastAPI + Rust/WASM Chromium E2E for Customization V2 side-effect safety.

    Verifies end-to-end on a real Customization V2 action (`ext.context-meter` -> `context.compact.run`):
    1. User clicks `act_compact` in real Chromium UI -> HTTP 409 `USER_CONFIRMATION_REQUIRED`
       opens Trusted Shell confirmation modal -> user clicks `[data-v2-confirm-approve]`.
    2. Confirmed `POST /v1/ui/v2/capabilities/execute` commits to real PG15 (HTTP 200),
       then Playwright aborts the response (`Response Lost`).
    3. `localStorage["aiagent.v8.idempotency.unresolved.v1"]` (`version == 3`) persists the
       secret-free unresolved lock with `operationName == "ui.v2.capability"` and
       `v2CapabilityExpectation.extensionId == "ext.context-meter"`.
    4. Repeat click on `act_compact` BEFORE reload is blocked (0 duplicate POSTs, 1 PG15 side effect).
    5. Full `page.reload()` preserves the lock; clicking `act_compact` AFTER reload is still blocked
       (0 duplicate POSTs).
    6. Clicking product recovery UI (`#v8-reconcile-unresolved-btn`) queries the real
       `GET /v1/idempotency/receipts/{key}?operationName=ui.v2.capability&extensionId=ext.context-meter`,
       settles to `confirmed_committed`, clears the unresolved lock, and preserves strictly 1 PG15
       downstream compaction task & message (ZERO duplicate side effects).
    """
    pw = _require_wasm_and_playwright()
    base_url, account_a, _account_b, server, th, sock, owner_db = _make_live_server(pg, dbs, tmp_path)
    token_a = str(account_a["token"])
    api_a, csrf_a = _api_session(base_url, token_a)

    scope_a = Scope(
        tenant_id=str(account_a["tenantId"]),
        user_id=str(account_a["userId"]),
        workspace_id=str(account_a["workspaceId"]),
    )

    # Seed a real personal chat + message and activate `ext.context-meter` in PG15
    chat_resp = api_a.post(
        "/v1/ui/chats",
        json={"title": "R12-Final V2 Safety Chat"},
        headers={"X-CSRF-Token": csrf_a},
    )
    assert chat_resp.status_code == 201, chat_resp.text
    chat_obj = chat_resp.json().get("chat") or chat_resp.json()
    channel_id = str(
        chat_obj.get("defaultChannelId") or chat_obj.get("channelId") or chat_obj.get("channel_id") or chat_obj["id"]
    )
    msg_resp = api_a.post(
        f"/v1/ui/channels/{channel_id}/messages",
        json={"content": "R12-Final V2 compaction seed message"},
        headers={"X-CSRF-Token": csrf_a},
    )
    assert msg_resp.status_code == 201, msg_resp.text

    store = PostgresUiCustomizationV2Store(dbs["api"])
    _activate_pg_ext(store, scope_a, "ext.context-meter")

    observed_compact_executes: list[dict[str, Any]] = []
    observed_v2_receipts: list[str] = []
    commit_lost = {"triggered": False, "committed_status": 0}

    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 1000})

            def handle_v2_execute(route: Any) -> None:
                req = route.request
                if req.method != "POST":
                    route.continue_()
                    return
                body = req.post_data_json or {}
                cap_id = str(body.get("capabilityId") or "")
                if cap_id != "context.compact.run":
                    route.continue_()
                    return
                idem_key = req.headers.get("idempotency-key", "") or str(body.get("idempotencyKey") or "")
                has_token = bool(body.get("confirmationToken"))
                observed_compact_executes.append(
                    {
                        "idempotency_key": idem_key,
                        "has_confirmation_token": has_token,
                        "extension_id": str(body.get("extensionId") or ""),
                    }
                )
                # Let the confirmed side-effect POST commit in real PG15, then drop the response.
                if has_token and not commit_lost["triggered"]:
                    commit_lost["triggered"] = True
                    resp = route.fetch()
                    commit_lost["committed_status"] = resp.status
                    route.abort("failed")
                    return
                route.continue_()

            def handle_v2_receipt_observe(route: Any) -> None:
                if route.request.method == "GET":
                    observed_v2_receipts.append(route.request.url)
                route.continue_()

            context.route("**/v1/ui/v2/capabilities/execute", handle_v2_execute)
            context.route("**/v1/idempotency/receipts/**", handle_v2_receipt_observe)
            page = context.new_page()

            def _open_seeded_chat() -> None:
                if (
                    page.locator(".v8-history-item").count() == 0
                    or not page.locator(".v8-history-item").first.is_visible()
                ):
                    if page.locator("#btn-home").count() > 0:
                        page.locator("#btn-home").click()
                chat_btn = page.locator(".v8-history-item").first
                chat_btn.wait_for(timeout=15000)
                chat_btn.click()
                page.locator(
                    '[data-product-anchor="chat.header.widgets"] [data-v2-ext="ext.context-meter"] '
                    '[data-v2-ext-action="act_compact"]'
                ).first.wait_for(timeout=15000)

            # 1. Login, open seeded chat, click real V2 extension button -> 409 Trusted Shell modal
            _login_in_page(page, base_url, token_a)
            _open_seeded_chat()

            compact_btn = page.locator(
                '[data-product-anchor="chat.header.widgets"] [data-v2-ext="ext.context-meter"] '
                '[data-v2-ext-action="act_compact"]'
            ).first
            compact_btn.click()

            modal = page.locator("#v8-trusted-shell #v8-v2-confirm-modal:not([hidden])")
            modal.wait_for(timeout=15000)
            modal_text = modal.text_content() or ""
            assert "ext.context-meter" in modal_text
            assert "context.compact.run" in modal_text

            # 2. Approve in Trusted Shell -> confirmed execute commits in PG15, response lost
            page.locator("#v8-v2-confirm-modal [data-v2-confirm-approve]").click()

            page.wait_for_function(
                """(key) => {
                    const raw = window.localStorage.getItem(key);
                    if (!raw) return false;
                    try {
                        const parsed = JSON.parse(raw);
                        return Array.isArray(parsed.unresolved) && parsed.unresolved.some(
                            (e) => e.kind === 'customization_v2_capability'
                                && e.outcome && typeof e.outcome === 'object'
                                && 'unknown_needs_reconciliation' in e.outcome
                        );
                    } catch {
                        return false;
                    }
                }""",
                arg=UNRESOLVED_STORAGE_KEY,
                timeout=15000,
            )
            assert commit_lost["triggered"] is True
            assert commit_lost["committed_status"] in (200, 201)
            # Exactly 2 POSTs to context.compact.run: initial 409 challenge + confirmed commit (same key)
            assert len(observed_compact_executes) == 2, observed_compact_executes
            assert observed_compact_executes[0]["has_confirmation_token"] is False
            assert observed_compact_executes[1]["has_confirmation_token"] is True
            assert observed_compact_executes[0]["idempotency_key"] == observed_compact_executes[1]["idempotency_key"]
            op_key = observed_compact_executes[1]["idempotency_key"]
            assert op_key

            # 3. Verify localStorage v3 persistence & zero secrets
            raw_storage = page.evaluate(
                "(key) => window.localStorage.getItem(key)",
                UNRESOLVED_STORAGE_KEY,
            )
            assert isinstance(raw_storage, str) and raw_storage
            assert token_a not in raw_storage
            assert csrf_a not in raw_storage
            parsed_storage = json.loads(raw_storage)
            assert parsed_storage.get("version") == 3
            v2_entries = [
                e for e in (parsed_storage.get("unresolved") or []) if e.get("kind") == "customization_v2_capability"
            ]
            assert len(v2_entries) == 1, parsed_storage
            assert v2_entries[0].get("idempotencyKey") == op_key
            exp = v2_entries[0].get("v2CapabilityExpectation") or {}
            assert exp.get("extensionId") == "ext.context-meter"
            assert exp.get("capabilityId") == "context.compact.run"

            # Verify strictly 1 downstream compaction summary message committed in PG15
            msgs_before = api_a.get(f"/v1/ui/channels/{channel_id}/messages")
            assert msgs_before.status_code == 200, msgs_before.text
            compact_msgs_before = [
                m
                for m in (msgs_before.json().get("items") or [])
                if "[Context compacted:" in str(m.get("content") or "")
            ]
            assert len(compact_msgs_before) == 1, (
                f"Expected strictly 1 PG15 compaction summary message: {msgs_before.json()}"
            )
            compact_msg_id = str(compact_msgs_before[0].get("id") or "")
            assert compact_msg_id

            # 4. Repeat click BEFORE reload -> blocked by lock, ZERO duplicate POST
            compact_btn.click()
            page.wait_for_timeout(500)
            assert len(observed_compact_executes) == 2, (
                f"Repeat click before reload bypassed V2 lock: {observed_compact_executes}"
            )

            # 5. Full page reload -> lock preserved, clicking `act_compact` still blocked (ZERO duplicate POST)
            page.reload(wait_until="networkidle")
            page.wait_for_selector('#v8-root[data-auth-state="authenticated"]', timeout=15000)
            _open_seeded_chat()
            page.locator(
                '[data-product-anchor="chat.header.widgets"] [data-v2-ext="ext.context-meter"] '
                '[data-v2-ext-action="act_compact"]'
            ).first.click()
            page.wait_for_timeout(500)
            assert len(observed_compact_executes) == 2, (
                f"Click after reload bypassed V2 lock: {observed_compact_executes}"
            )

            # 6. Product UI Receipt reconciliation (`#v8-reconcile-unresolved-btn`) ->
            #    calls real GET /v1/idempotency/receipts/{op_key}?operationName=ui.v2.capability&extensionId=ext.context-meter,
            #    settles to `confirmed_committed`, clears unresolved lock, ZERO duplicate side effects in PG15.
            _open_console_tasks(page)
            page.click("#v8-reconcile-unresolved-btn")
            page.wait_for_selector(
                '#v8-reconciliation-status[data-reconcile-status="confirmed_committed"]',
                timeout=15000,
            )
            assert any(
                "operationName=ui.v2.capability" in u and "extensionId=ext.context-meter" in u
                for u in observed_v2_receipts
            ), f"Expected real V2 receipt query with extensionId, got {observed_v2_receipts}"

            after_reconcile = page.evaluate(
                "(key) => window.localStorage.getItem(key)",
                UNRESOLVED_STORAGE_KEY,
            )
            if after_reconcile:
                parsed_after = json.loads(after_reconcile)
                assert len(parsed_after.get("unresolved") or []) == 0, parsed_after

            assert len(observed_compact_executes) == 2, observed_compact_executes
            msgs_after = api_a.get(f"/v1/ui/channels/{channel_id}/messages")
            assert msgs_after.status_code == 200, msgs_after.text
            compact_msgs_after = [
                m
                for m in (msgs_after.json().get("items") or [])
                if "[Context compacted:" in str(m.get("content") or "")
            ]
            assert len(compact_msgs_after) == 1, (
                f"Expected strictly 1 PG15 compaction summary message after recovery: {msgs_after.json()}"
            )
            assert str(compact_msgs_after[0].get("id") or "") == compact_msg_id

            context.close()
            browser.close()
    finally:
        api_a.close()
        _stop_live_server(server, th, sock, owner_db)
