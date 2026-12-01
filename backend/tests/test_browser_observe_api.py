"""HTTP + WebSocket admission, isolation, privacy-gate, backpressure, and flag-off tests for Browser Live Observation."""

from __future__ import annotations

import hashlib
import http.server
import json
import socketserver
import struct
import threading
import time
import urllib.request
from contextlib import contextmanager
from dataclasses import replace

import pytest
from aiagent_api.app import create_app
from aiagent_api.browser_observe_routes import (
    BrowserObserveHub,
    ObserveAdmissionSnapshot,
    ObserveTicketRegistry,
    browser_live_observe_enabled,
)
from aiagent_browser import (
    BrowserError,
    BrowserTarget,
    FrameProducerConfig,
    LiveObservationManager,
    PrivacyGate,
    PrivacyInspection,
    RawCaptureResult,
    State,
    TabSummary,
    safe_origin_of,
)
from aiagent_domain import uuid7
from aiagent_domain.canonical import sha256_bytes
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect


class _FakeDb:
    """Minimal in-memory DB stub supporting API token auth and browser session listing."""

    def __init__(self) -> None:
        self.tokens: dict[bytes, dict] = {}
        self.web_sessions: dict[bytes, dict] = {}
        self.browser_rows: list[dict] = []

    def register_token(self, token: str, tenant_id: str, user_id: str, workspace_id: str) -> None:
        self.tokens[sha256_bytes(token.encode("utf-8"))] = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "workspace_id": workspace_id,
        }

    def one(self, sql: str, params: tuple = ()):
        if "resolve_api_token" in sql:
            return self.tokens.get(params[0])
        if "resolve_web_session" in sql:
            return self.web_sessions.get(params[0])
        return None

    @contextmanager
    def tx(self, tenant: str | None = None):
        class _Cur:
            def __init__(self, rows: list[dict]) -> None:
                self._rows = rows
                self._result: list[dict] = []

            def execute(self, sql: str, params: tuple = ()):
                if "FROM agent.browser_sessions" in sql and len(params) >= 2:
                    t_id, u_id = str(params[0]), str(params[1])
                    self._result = [r for r in self._rows if r["tenant_id"] == t_id and r["owner_user_id"] == u_id]
                else:
                    self._result = []
                return self

            def fetchall(self):
                return list(self._result)

            def fetchone(self):
                return self._result[0] if self._result else None

        del tenant
        yield _Cur(self.browser_rows)

    def close(self) -> None:
        return None


class _HttpTestWorker:
    """Worker fetching real HTML from local safe HTTP test server for end-to-end observe pipeline tests."""

    def __init__(self) -> None:
        self.tabs: dict[str, dict[str, dict]] = {}
        self.active_tab: dict[str, str] = {}
        self.crashed = False
        self.capture_seq = 0

    async def start(self, session_id: str) -> None:
        self.tabs[session_id] = {
            "tab-1": {"url": "", "html": "", "title": "Tab 1", "page_generation": 1, "scroll_y": 0},
            "tab-2": {
                "url": "",
                "html": "<h1>Second Tab</h1>",
                "title": "Tab 2",
                "page_generation": 1,
                "scroll_y": 0,
            },
        }
        self.active_tab[session_id] = "tab-1"

    def set_page(self, session_id: str, url: str, *, tab_id: str = "tab-1") -> None:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=2.0) as resp:  # noqa: S310
            html = resp.read().decode("utf-8")
        tab = self.tabs[session_id][tab_id]
        tab["url"] = url
        tab["html"] = html
        tab["page_generation"] += 1

    async def scroll(self, session_id: str, delta_y: int = 200, *, tab_id: str | None = None) -> None:
        tid = tab_id or self.active_tab[session_id]
        self.tabs[session_id][tid]["scroll_y"] += delta_y

    async def list_tabs(self, session_id: str) -> list[TabSummary]:
        act = self.active_tab[session_id]
        return [
            TabSummary(
                tab_id=tid,
                title=t["title"],
                safe_origin=safe_origin_of(t["url"]),
                active=(tid == act),
                page_generation=t["page_generation"],
            )
            for tid, t in self.tabs[session_id].items()
        ]

    async def select_tab(self, session_id: str, tab_id: str) -> TabSummary:
        if session_id not in self.tabs or tab_id not in self.tabs[session_id]:
            raise BrowserError("TAB_NOT_FOUND")
        self.active_tab[session_id] = tab_id
        t = self.tabs[session_id][tab_id]
        t["page_generation"] += 1
        return TabSummary(
            tab_id=tab_id,
            title=t["title"],
            safe_origin=safe_origin_of(t["url"]),
            active=True,
            page_generation=t["page_generation"],
        )

    async def inspect_privacy(self, session_id: str, tab_id: str | None = None) -> PrivacyInspection:
        if self.crashed or session_id not in self.tabs:
            raise BrowserError("BROWSER_CRASHED")
        tid = tab_id or self.active_tab[session_id]
        t = self.tabs[session_id].get(tid)
        if t is None:
            raise BrowserError("TAB_NOT_FOUND")
        html = str(t["html"]).lower()
        reason = None
        if "type='password'" in html or 'type="password"' in html:
            reason = "PASSWORD_FIELD"
        elif "one-time-code" in html:
            reason = "OTP_FIELD"
        elif "<canvas" in html:
            reason = "UNINSPECTABLE_MEDIA"
        elif "indeterminate-page" in html:
            reason = "INDETERMINATE"
        sig = hashlib.sha256(f"{t['url']}|{t['scroll_y']}|{t['page_generation']}|{reason}".encode()).hexdigest()
        return PrivacyInspection(
            allowed=(reason is None),
            reason=reason,
            tab_id=tid,
            page_generation=t["page_generation"],
            frame_count=1,
            dom_signature=sig,
            safe_origin=safe_origin_of(t["url"]),
            url=t["url"],
        )

    async def capture_frame(
        self,
        session_id: str,
        *,
        tab_id: str | None = None,
        image_format="jpeg",
        quality=70,
        max_width=1280,
        max_height=720,
        max_bytes=512 * 1024,
        skip_if_busy=True,
    ) -> RawCaptureResult | None:
        del image_format, quality, max_bytes, skip_if_busy
        tid = tab_id or self.active_tab[session_id]
        t = self.tabs[session_id][tid]
        self.capture_seq += 1
        # Valid JPEG SOI + metadata marker bytes for wire parsing tests
        jpg = b"\xff\xd8\xff\xe0" + f"{tid}:y={t['scroll_y']}:seq={self.capture_seq}".encode() + b"\xff\xd9"
        return RawCaptureResult(
            data=jpg,
            width=min(1280, max_width),
            height=min(720, max_height),
            mime_type="image/jpeg",
            tab_id=tid,
            page_generation=t["page_generation"],
        )

    async def render(self, session_id: str, html: str) -> str | None:
        del session_id, html
        return "OK"

    async def observe(self, session_id: str) -> str:
        tid = self.active_tab[session_id]
        return str(self.tabs[session_id][tid]["html"])

    async def click(self, session_id: str, target: BrowserTarget, *, timeout_ms: int = 5000) -> str:
        del session_id, target, timeout_ms
        return "OK"

    async def submit(self, session_id: str, target: BrowserTarget, inputs=(), *, timeout_ms: int = 5000) -> str:
        del session_id, target, inputs, timeout_ms
        return "OK"

    async def close(self, session_id: str) -> None:
        self.tabs.pop(session_id, None)


def _decode_binary_frame(raw: bytes) -> tuple[dict, bytes]:
    (meta_len,) = struct.unpack(">I", raw[:4])
    meta = json.loads(raw[4 : 4 + meta_len].decode("utf-8"))
    img = raw[4 + meta_len :]
    return meta, img


def _make_harness(monkeypatch: pytest.MonkeyPatch, *, enabled: bool = True, max_viewers: int = 2):
    if enabled:
        monkeypatch.setenv("AIAGENT_BROWSER_LIVE_OBSERVE_ENABLED", "1")
    else:
        monkeypatch.delenv("AIAGENT_BROWSER_LIVE_OBSERVE_ENABLED", raising=False)
    monkeypatch.setenv("AIAGENT_PROFILE", "development")

    t1 = uuid7()
    u1_a = uuid7()
    u1_b = uuid7()
    w1 = uuid7()
    t2 = uuid7()
    u2 = uuid7()
    w2 = uuid7()
    task1 = uuid7()
    run1 = uuid7()
    sid1 = uuid7()
    sid_other_task = uuid7()

    db = _FakeDb()
    tok_a = "tok-owner-a-0001"
    tok_b = "tok-owner-b-0002"
    tok_t2 = "tok-tenant-2-0003"
    db.register_token(tok_a, t1, u1_a, w1)
    db.register_token(tok_b, t1, u1_b, w1)
    db.register_token(tok_t2, t2, u2, w2)

    snaps: dict[str, ObserveAdmissionSnapshot] = {
        sid1: ObserveAdmissionSnapshot(
            tenant_id=t1,
            owner_user_id=u1_a,
            workspace_id=w1,
            task_id=task1,
            run_id=run1,
            session_id=sid1,
            state="ACTIVE",
            mode="AGENT",
            session_generation=1,
            lease_epoch="1",
            restore_incarnation="1",
            current_incarnation="1",
            lease_alive=True,
            task_active=True,
            scope_active=True,
        ),
        sid_other_task: ObserveAdmissionSnapshot(
            tenant_id=t1,
            owner_user_id=u1_b,
            workspace_id=w1,
            task_id=uuid7(),
            run_id=uuid7(),
            session_id=sid_other_task,
            state="ACTIVE",
            mode="AGENT",
            session_generation=1,
            lease_epoch="1",
            restore_incarnation="1",
            current_incarnation="1",
            lease_alive=True,
            task_active=True,
            scope_active=True,
        ),
    }

    async def lookup(tenant_id: str, owner_user_id: str, session_id: str) -> ObserveAdmissionSnapshot | None:
        s = snaps.get(session_id)
        if s is None or s.tenant_id != tenant_id or s.owner_user_id != owner_user_id or not s.scope_active:
            return None
        return s

    worker = _HttpTestWorker()
    gate = PrivacyGate(allowed_origins=frozenset({"http://127.0.0.1:*", "fixture://*"}))
    mgr = LiveObservationManager(
        worker=worker,
        privacy_gate=gate,
        config=FrameProducerConfig(fps=5.0, max_viewers_per_session=max_viewers, max_queue_size=2),
    )
    hub = BrowserObserveHub(
        manager=mgr,
        tickets=ObserveTicketRegistry(ticket_ttl_seconds=60, max_viewers_per_session=max_viewers),
        admission_lookup=lookup,
        auth_check_interval_s=0.05,
    )
    app = create_app(db=db, browser_observe_hub=hub)  # type: ignore[arg-type]
    return {
        "app": app,
        "db": db,
        "snaps": snaps,
        "worker": worker,
        "mgr": mgr,
        "hub": hub,
        "sid1": sid1,
        "sid_other_task": sid_other_task,
        "hdr_a": {"Authorization": f"Bearer {tok_a}"},
        "hdr_b": {"Authorization": f"Bearer {tok_b}"},
        "hdr_t2": {"Authorization": f"Bearer {tok_t2}"},
    }


def test_flag_off_returns_503_and_preserves_existing_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AIAGENT_BROWSER_LIVE_OBSERVE_ENABLED", raising=False)
    assert browser_live_observe_enabled() is False

    h = _make_harness(monkeypatch, enabled=False)
    sid = h["sid1"]
    sub_id = uuid7()
    with TestClient(h["app"]) as client:
        # Existing route continues working
        res_list = client.get("/v1/browser/sessions", headers=h["hdr_a"])
        assert res_list.status_code == 200

        # All live observation endpoints return 503 when flag is off
        assert client.get(f"/v1/browser/sessions/{sid}/live-observation", headers=h["hdr_a"]).status_code == 503
        assert client.post(f"/v1/browser/sessions/{sid}/observations", headers=h["hdr_a"]).status_code == 503
        assert client.get(f"/v1/browser/sessions/{sid}/observations/{sub_id}", headers=h["hdr_a"]).status_code == 503
        assert (
            client.post(
                f"/v1/browser/sessions/{sid}/observations/{sub_id}/tab",
                headers=h["hdr_a"],
                json={"tabId": "tab-1"},
            ).status_code
            == 503
        )
        assert (
            client.post(f"/v1/browser/sessions/{sid}/observations/{sub_id}/close", headers=h["hdr_a"]).status_code
            == 503
        )
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(f"/v1/browser/sessions/{sid}/observations/{sub_id}/frames"):
                pass


def test_cross_tenant_and_same_tenant_cross_owner_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _make_harness(monkeypatch, enabled=True)
    sid1 = h["sid1"]
    import asyncio

    asyncio.run(h["worker"].start(sid1))
    h["mgr"].attach_session(sid1)

    with TestClient(h["app"]) as client:
        # Unauthenticated rejected with 401
        assert client.get(f"/v1/browser/sessions/{sid1}/live-observation").status_code == 401
        assert client.post(f"/v1/browser/sessions/{sid1}/observations").status_code == 401

        # Owner A succeeds
        r_status = client.get(f"/v1/browser/sessions/{sid1}/live-observation", headers=h["hdr_a"])
        assert r_status.status_code == 200
        assert r_status.headers.get("cache-control") == "private, no-store"
        assert r_status.json()["observationAvailable"] is True

        r_create = client.post(
            f"/v1/browser/sessions/{sid1}/observations",
            headers={**h["hdr_a"], "Idempotency-Key": "idem-1"},
            json={"tabId": "tab-1"},
        )
        assert r_create.status_code == 201
        sub_id = r_create.json()["subscriptionId"]
        ticket = r_create.json()["ticket"]
        assert "ticket" in r_create.json()

        # Same-tenant different owner (hdr_b) AND different tenant (hdr_t2) get 404 everywhere
        for bad_hdr in (h["hdr_b"], h["hdr_t2"]):
            assert client.get(f"/v1/browser/sessions/{sid1}/live-observation", headers=bad_hdr).status_code == 404
            assert client.post(f"/v1/browser/sessions/{sid1}/observations", headers=bad_hdr).status_code == 404
            assert client.get(f"/v1/browser/sessions/{sid1}/observations/{sub_id}", headers=bad_hdr).status_code == 404
            assert (
                client.post(
                    f"/v1/browser/sessions/{sid1}/observations/{sub_id}/tab",
                    headers=bad_hdr,
                    json={"tabId": "tab-2"},
                ).status_code
                == 404
            )
            assert (
                client.post(f"/v1/browser/sessions/{sid1}/observations/{sub_id}/close", headers=bad_hdr).status_code
                == 404
            )

        # Stored ticket is hashed, never plaintext
        rec = h["hub"].tickets.get_for_owner(sub_id, h["snaps"][sid1].tenant_id, h["snaps"][sid1].owner_user_id)
        assert rec is not None and rec.ticket_hash != ticket


def test_ws_rejects_query_ticket_bad_origin_and_all_viewer_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _make_harness(monkeypatch, enabled=True)
    sid1 = h["sid1"]
    import asyncio

    asyncio.run(h["worker"].start(sid1))
    h["worker"].tabs[sid1]["tab-1"]["url"] = "fixture://alpha.test/safe"
    h["worker"].tabs[sid1]["tab-1"]["html"] = "<h1>Safe</h1>"
    h["mgr"].attach_session(sid1)

    with TestClient(h["app"]) as client:
        r_create = client.post(f"/v1/browser/sessions/{sid1}/observations", headers=h["hdr_a"], json={})
        assert r_create.status_code == 201
        ticket = r_create.json()["ticket"]
        ws_path = r_create.json()["wsPath"]

        # 1. Ticket in query string is strictly rejected
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(f"{ws_path}?ticket={ticket}"):
                pass

        # 2. Mismatched Origin header is strictly rejected
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                ws_path,
                headers={"Origin": "https://evil.attacker.test", "X-Observe-Ticket": ticket},
            ):
                pass

        # 3. Valid Sec-WebSocket-Protocol ticket connects and echoes ONLY aiagent-observe-v1
        with client.websocket_connect(
            ws_path,
            subprotocols=["aiagent-observe-v1", f"observe-ticket.{ticket}"],
            headers={"Origin": "http://testserver"},
        ) as ws:
            init_msg = ws.receive_json()
            assert init_msg["type"] == "status" and init_msg["state"] == "CONNECTING"
            ws.send_json({"type": "ping"})
            pong = None
            for _ in range(10):
                m = ws.receive()
                if m.get("text"):
                    parsed = json.loads(m["text"])
                    if parsed.get("type") == "pong":
                        pong = parsed
                        break
            assert pong is not None and pong["type"] == "pong"

            # Forbidden viewer input (click/key/JS/CDP) rejected immediately with INPUT_FORBIDDEN
            ws.send_json({"type": "click", "x": 10, "y": 20})
            err = None
            for _ in range(10):
                m = ws.receive()
                if m.get("text"):
                    parsed = json.loads(m["text"])
                    if parsed.get("type") == "error":
                        err = parsed
                        break
            assert err == {"type": "error", "code": "INPUT_FORBIDDEN"}
            closed_msg = None
            for _ in range(10):
                m = ws.receive()
                if m.get("type") == "websocket.close":
                    closed_msg = m
                    break
            assert closed_msg is not None and closed_msg.get("code") == 1008

        # 4. Also reject eval/CDP/binary messages on a fresh subscription
        r_create2 = client.post(f"/v1/browser/sessions/{sid1}/observations", headers=h["hdr_a"], json={})
        assert r_create2.status_code == 201
        with client.websocket_connect(
            r_create2.json()["wsPath"],
            subprotocols=["aiagent-observe-v1", f"observe-ticket.{r_create2.json()['ticket']}"],
        ) as ws2:
            ws2.receive_json()
            ws2.send_json({"type": "cdp", "method": "Runtime.evaluate", "params": {"expression": "document.cookie"}})
            err2 = None
            for _ in range(10):
                m = ws2.receive()
                if m.get("text"):
                    parsed = json.loads(m["text"])
                    if parsed.get("type") == "error":
                        err2 = parsed
                        break
            assert err2 == {"type": "error", "code": "INPUT_FORBIDDEN"}


def test_real_local_http_streaming_scroll_tab_switch_privacy_and_revocation(monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end streaming over FastAPI WebSocket with local HTTP server, 2 viewers, tab switch, privacy block, takeover & PITR."""

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/safe":
                body = b"<h1>Safe Catalog</h1><p>Product A</p>"
            elif self.path == "/tab2":
                body = b"<h1>Safe Tab 2</h1><p>Details</p>"
            elif self.path == "/login":
                body = b"<h1>Login</h1><input type='password' name='pw'>"
            elif self.path == "/canvas":
                body = b"<h1>Game</h1><canvas width='200' height='200'></canvas>"
            else:
                body = b"<h1>Unknown</h1>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

    class _ReusableTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    srv = _ReusableTCPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()

    h = _make_harness(monkeypatch, enabled=True, max_viewers=2)
    sid1 = h["sid1"]
    worker: _HttpTestWorker = h["worker"]
    mgr: LiveObservationManager = h["mgr"]

    try:
        import asyncio

        asyncio.run(worker.start(sid1))
        worker.set_page(sid1, f"http://127.0.0.1:{port}/safe", tab_id="tab-1")
        worker.set_page(sid1, f"http://127.0.0.1:{port}/tab2", tab_id="tab-2")
        mgr.attach_session(
            sid1, state=State.ACTIVE, mode="AGENT", session_generation=1, tab_id="tab-1", page_generation=2
        )

        with TestClient(h["app"]) as client:
            # Create 2 concurrent viewers (at capacity=2); 3rd rejected with 429
            c1 = client.post(f"/v1/browser/sessions/{sid1}/observations", headers=h["hdr_a"], json={"fps": 5.0})
            c2 = client.post(f"/v1/browser/sessions/{sid1}/observations", headers=h["hdr_a"], json={"fps": 5.0})
            c3 = client.post(f"/v1/browser/sessions/{sid1}/observations", headers=h["hdr_a"], json={"fps": 5.0})
            assert c1.status_code == 201 and c2.status_code == 201 and c3.status_code == 429

            with (
                client.websocket_connect(
                    c1.json()["wsPath"],
                    subprotocols=["aiagent-observe-v1", f"observe-ticket.{c1.json()['ticket']}"],
                ) as ws1,
                client.websocket_connect(
                    c2.json()["wsPath"],
                    subprotocols=["aiagent-observe-v1", f"observe-ticket.{c2.json()['ticket']}"],
                ) as ws2,
            ):
                assert ws1.receive_json()["state"] == "CONNECTING"
                assert ws2.receive_json()["state"] == "CONNECTING"

                # Both viewers receive valid JPEG frames from safe page
                raw1 = ws1.receive_bytes()
                raw2 = ws2.receive_bytes()
                meta1, img1 = _decode_binary_frame(raw1)
                meta2, img2 = _decode_binary_frame(raw2)
                assert meta1["tabId"] == "tab-1" and meta1["privacyState"] == "ALLOW"
                assert meta1["safeOrigin"] == f"http://127.0.0.1:{port}"
                assert img1[:2] == b"\xff\xd8" and img2[:2] == b"\xff\xd8"

                # Tab switch wipes old frame and switches stream to tab-2
                sw = client.post(
                    f"/v1/browser/sessions/{sid1}/observations/{c1.json()['subscriptionId']}/tab",
                    headers=h["hdr_a"],
                    json={"tabId": "tab-2"},
                )
                assert sw.status_code == 200
                # Wait until we see a CONNECTING wipeFrame or tab-2 frame
                seen_tab2 = False
                for _ in range(25):
                    msg = ws1.receive()
                    if msg.get("type") == "websocket.close":
                        break
                    if msg.get("text"):
                        st = json.loads(msg["text"])
                        if st.get("wipeFrame") is True and st.get("tabId") == "tab-2":
                            continue
                    elif msg.get("bytes"):
                        m, _ = _decode_binary_frame(msg["bytes"])
                        if m["tabId"] == "tab-2":
                            seen_tab2 = True
                            break
                assert seen_tab2

                # Navigate to password /login page -> PRIVACY_BLOCKED status with zero frame bytes!
                worker.set_page(sid1, f"http://127.0.0.1:{port}/login", tab_id="tab-2")
                mgr.update_session_state(sid1, page_generation=worker.tabs[sid1]["tab-2"]["page_generation"])
                saw_privacy_block = False
                for _ in range(25):
                    msg = ws1.receive()
                    if msg.get("type") == "websocket.close":
                        break
                    if msg.get("text"):
                        st = json.loads(msg["text"])
                        if st.get("state") == "PRIVACY_BLOCKED" and st.get("wipeFrame") is True:
                            saw_privacy_block = True
                            break
                assert saw_privacy_block

                # Navigate back to safe page, then trigger Human Takeover -> stream immediately ENDED & closes
                worker.set_page(sid1, f"http://127.0.0.1:{port}/tab2", tab_id="tab-2")
                mgr.update_session_state(sid1, page_generation=worker.tabs[sid1]["tab-2"]["page_generation"])
                h["snaps"][sid1] = replace(h["snaps"][sid1], mode="HUMAN", state="PAUSED")
                mgr.revoke_session(sid1, reason="HUMAN_TAKEOVER")

                saw_ended = False
                for _ in range(15):
                    try:
                        msg = ws1.receive()
                    except WebSocketDisconnect:
                        saw_ended = True
                        break
                    if msg.get("type") == "websocket.close":
                        saw_ended = True
                        break
                    if msg.get("text"):
                        st = json.loads(msg["text"])
                        if st.get("state") == "ENDED" and st.get("wipeFrame") is True:
                            saw_ended = True
                            break
                assert saw_ended

                # While mode=HUMAN, new observe creation is rejected with 409
                r_human = client.post(f"/v1/browser/sessions/{sid1}/observations", headers=h["hdr_a"], json={})
                assert r_human.status_code == 409

            # Lease expiry / PITR restore_incarnation bump blocks and disconnects active stream
            h["snaps"][sid1] = replace(
                h["snaps"][sid1],
                mode="AGENT",
                state="ACTIVE",
                session_generation=2,
                lease_epoch="2",
            )
            mgr.attach_session(
                sid1, state=State.ACTIVE, mode="AGENT", session_generation=2, tab_id="tab-2", page_generation=4
            )
            c_pitr = client.post(f"/v1/browser/sessions/{sid1}/observations", headers=h["hdr_a"], json={})
            assert c_pitr.status_code == 201
            with client.websocket_connect(
                c_pitr.json()["wsPath"],
                subprotocols=["aiagent-observe-v1", f"observe-ticket.{c_pitr.json()['ticket']}"],
            ) as ws_pitr:
                assert ws_pitr.receive_json()["state"] == "CONNECTING"
                # Bump current_incarnation (PITR restore fence) -> stream terminates immediately
                h["snaps"][sid1] = replace(h["snaps"][sid1], current_incarnation="2")
                ended_pitr = False
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    try:
                        msg = ws_pitr.receive()
                    except WebSocketDisconnect:
                        ended_pitr = True
                        break
                    if msg.get("type") == "websocket.close":
                        ended_pitr = True
                        break
                    if msg.get("text") and json.loads(msg["text"]).get("state") == "ENDED":
                        ended_pitr = True
                        break
                assert ended_pitr
    finally:
        srv.shutdown()
        srv.server_close()


def test_slow_consumer_backpressure_and_lease_loss_disconnects(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _make_harness(monkeypatch, enabled=True, max_viewers=2)
    sid1 = h["sid1"]
    import asyncio

    asyncio.run(h["worker"].start(sid1))
    h["worker"].tabs[sid1]["tab-1"]["url"] = "fixture://alpha.test/scroll"
    h["worker"].tabs[sid1]["tab-1"]["html"] = "<h1>Scrollable</h1>"
    h["mgr"].attach_session(sid1)

    with TestClient(h["app"]) as client:
        c = client.post(f"/v1/browser/sessions/{sid1}/observations", headers=h["hdr_a"], json={"fps": 5.0})
        assert c.status_code == 201
        sub_id = c.json()["subscriptionId"]
        ticket = c.json()["ticket"]

        # Push 12 frames directly to simulate slow consumer before WS drains
        for _ in range(12):
            asyncio.run(h["worker"].scroll(sid1, 100))
            asyncio.run(h["mgr"].capture_once(sid1))
        sub = h["mgr"].get_viewer(sub_id)
        assert sub is not None
        assert len(sub.queue) <= 2
        assert sub.frames_dropped >= 10

        with client.websocket_connect(
            c.json()["wsPath"],
            subprotocols=["aiagent-observe-v1", f"observe-ticket.{ticket}"],
        ) as ws:
            assert ws.receive_json()["state"] == "CONNECTING"
            meta, _ = _decode_binary_frame(ws.receive_bytes())
            # Must receive recent frame (not stale seq 1)
            assert meta["frameSeq"] >= 10

            # Simulate run lease expiration -> stream disconnects with ENDED
            h["snaps"][sid1] = replace(h["snaps"][sid1], lease_alive=False)
            ended = False
            for _ in range(15):
                msg = ws.receive()
                if msg.get("type") == "websocket.close":
                    ended = True
                    break
                if msg.get("text") and json.loads(msg["text"]).get("state") == "ENDED":
                    ended = True
                    break
            assert ended


def test_cookie_csrf_enforcement_and_no_secret_leakage(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _make_harness(monkeypatch, enabled=True)
    sid1 = h["sid1"]
    snap = h["snaps"][sid1]
    import asyncio

    asyncio.run(h["worker"].start(sid1))
    h["worker"].tabs[sid1]["tab-1"]["url"] = "fixture://alpha.test/safe?query=opaque_param_value"
    h["worker"].tabs[sid1]["tab-1"]["html"] = "<h1>Safe</h1>"
    h["mgr"].attach_session(sid1)

    session_secret = "web-session-cookie-secret-xyz"
    csrf_tok = "csrf-token-123456"
    h["db"].web_sessions[sha256_bytes(session_secret.encode("utf-8"))] = {
        "tenant_id": snap.tenant_id,
        "user_id": snap.owner_user_id,
        "workspace_id": snap.workspace_id,
        "csrf_token": csrf_tok,
    }

    with TestClient(h["app"]) as client:
        client.cookies.set("aiagent_session", session_secret)

        # Missing CSRF token -> 403
        r_no_csrf = client.post(
            f"/v1/browser/sessions/{sid1}/observations",
            headers={"Origin": "http://testserver"},
            json={},
        )
        assert r_no_csrf.status_code == 403

        # Cross-origin -> 403
        r_bad_origin = client.post(
            f"/v1/browser/sessions/{sid1}/observations",
            headers={"Origin": "https://evil.test", "X-CSRF-Token": csrf_tok},
            json={},
        )
        assert r_bad_origin.status_code == 403

        # Valid same-origin + CSRF -> 201
        r_ok = client.post(
            f"/v1/browser/sessions/{sid1}/observations",
            headers={"Origin": "http://testserver", "X-CSRF-Token": csrf_tok},
            json={},
        )
        assert r_ok.status_code == 201
        sub_id = r_ok.json()["subscriptionId"]
        ticket = r_ok.json()["ticket"]

        # GET status & subscription never leak ticket, cookies, CDP, or URL query secrets
        r_live = client.get(f"/v1/browser/sessions/{sid1}/live-observation")
        r_sub = client.get(f"/v1/browser/sessions/{sid1}/observations/{sub_id}")
        assert r_live.status_code == 200 and r_sub.status_code == 200
        dumped = json.dumps({"live": r_live.json(), "sub": r_sub.json()})
        for secret_val in (ticket, session_secret, csrf_tok, "opaque_param_value", "ws://", "devtools"):
            assert secret_val not in dumped

        # Cookie-authenticated WS requires matching Origin header
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                r_ok.json()["wsPath"],
                subprotocols=["aiagent-observe-v1", f"observe-ticket.{ticket}"],
            ):
                pass

        with client.websocket_connect(
            r_ok.json()["wsPath"],
            subprotocols=["aiagent-observe-v1", f"observe-ticket.{ticket}"],
            headers={"Origin": "http://testserver"},
        ) as ws:
            assert ws.receive_json()["state"] == "CONNECTING"
            meta, _ = _decode_binary_frame(ws.receive_bytes())
            assert "opaque_param_value" not in json.dumps(meta)
            assert meta["safeOrigin"] == "fixture://alpha.test"


def test_blo02_pre_send_drops_mismatched_tab_or_stale_page_generation_and_blo01_unwired_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from aiagent_api.browser_observe_routes import build_browser_observe_router
    from aiagent_browser.contracts import CapturedFrame
    from aiagent_browser.live_observe import ObserveEvent
    from fastapi import FastAPI

    h = _make_harness(monkeypatch, enabled=True)
    sid1 = h["sid1"]
    asyncio.run(h["worker"].start(sid1))
    h["worker"].tabs[sid1]["tab-1"]["url"] = "fixture://alpha.test/page"
    h["worker"].tabs[sid1]["tab-1"]["html"] = "<h1>Tab1</h1>"
    h["worker"].tabs[sid1]["tab-1"]["page_generation"] = 5
    h["mgr"].attach_session(sid1, tab_id="tab-1", page_generation=5)

    with TestClient(h["app"]) as client:
        c = client.post(f"/v1/browser/sessions/{sid1}/observations", headers=h["hdr_a"], json={"fps": 5.0})
        assert c.status_code == 201
        assert c.json()["pageGeneration"] == 5
        sub_id = c.json()["subscriptionId"]
        ticket = c.json()["ticket"]

        with client.websocket_connect(
            c.json()["wsPath"],
            subprotocols=["aiagent-observe-v1", f"observe-ticket.{ticket}"],
        ) as ws:
            assert ws.receive_json()["state"] == "CONNECTING"
            viewer = h["mgr"].get_viewer(sub_id)
            assert viewer is not None
            viewer.max_queue_size = 10
            now_iso = datetime.now(UTC).isoformat()
            wrong_tab_frame = CapturedFrame(
                session_id=sid1,
                tab_id="tab-999",
                frame_seq=901,
                captured_at=now_iso,
                width=320,
                height=240,
                mime_type="image/jpeg",
                session_generation=1,
                page_generation=5,
                privacy_state="ALLOW",
                safe_origin="fixture://alpha.test",
                data=b"\xff\xd8\xff\xe0wrong-tab\xff\xd9",
            )
            stale_gen_frame = CapturedFrame(
                session_id=sid1,
                tab_id="tab-1",
                frame_seq=902,
                captured_at=now_iso,
                width=320,
                height=240,
                mime_type="image/jpeg",
                session_generation=1,
                page_generation=4,
                privacy_state="ALLOW",
                safe_origin="fixture://alpha.test",
                data=b"\xff\xd8\xff\xe0stale-gen\xff\xd9",
            )
            good_frame = CapturedFrame(
                session_id=sid1,
                tab_id="tab-1",
                frame_seq=903,
                captured_at=now_iso,
                width=320,
                height=240,
                mime_type="image/jpeg",
                session_generation=1,
                page_generation=5,
                privacy_state="ALLOW",
                safe_origin="fixture://alpha.test",
                data=b"\xff\xd8\xff\xe0good-frame\xff\xd9",
            )
            viewer.push_frame(
                ObserveEvent(
                    kind="frame",
                    state="LIVE",
                    tab_id="tab-999",
                    session_generation=1,
                    page_generation=5,
                    timestamp=now_iso,
                    frame=wrong_tab_frame,
                )
            )
            viewer.push_frame(
                ObserveEvent(
                    kind="frame",
                    state="LIVE",
                    tab_id="tab-1",
                    session_generation=1,
                    page_generation=4,
                    timestamp=now_iso,
                    frame=stale_gen_frame,
                )
            )
            viewer.push_frame(
                ObserveEvent(
                    kind="frame",
                    state="LIVE",
                    tab_id="tab-1",
                    session_generation=1,
                    page_generation=5,
                    timestamp=now_iso,
                    frame=good_frame,
                )
            )

            seen_seqs: list[int] = []
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                msg = ws.receive()
                if msg.get("bytes"):
                    meta, _ = _decode_binary_frame(msg["bytes"])
                    seen_seqs.append(meta["frameSeq"])
                    if meta["frameSeq"] >= 903:
                        break
            assert 901 not in seen_seqs
            assert 902 not in seen_seqs
            assert 903 in seen_seqs

    # BLO-01: manager=None explicitly reports BROWSER_WORKER_OBSERVE_UNWIRED.
    unwired_app = FastAPI()
    unwired_hub = BrowserObserveHub(manager=None, admission_lookup=h["hub"].admission_lookup)
    unwired_app.include_router(
        build_browser_observe_router(
            get_db=lambda: h["db"],
            scope_dep=lambda: SimpleNamespace(
                tenant_id=h["snaps"][sid1].tenant_id,
                user_id=h["snaps"][sid1].owner_user_id,
                workspace_id=h["snaps"][sid1].workspace_id,
            ),
            hub=unwired_hub,
            enabled=lambda: True,
            profile="development",
        )
    )
    with TestClient(unwired_app) as uw_client:
        st = uw_client.get(f"/v1/browser/sessions/{sid1}/live-observation")
        assert st.status_code == 200
        assert st.json()["observationAvailable"] is False
        assert st.json()["blockReason"] == "BROWSER_WORKER_OBSERVE_UNWIRED"
