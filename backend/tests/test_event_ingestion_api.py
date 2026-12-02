"""FastAPI route and security boundary tests for AI-08 Event-driven Agent."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest
from aiagent_api.app import create_app
from aiagent_domain.canonical import sha256_bytes
from aiagent_event_ingestion import EventIngestionService, InMemoryEventIngestionStore, sign_github_body
from fastapi.testclient import TestClient

TENANT_ID = "01980000-0000-7000-8000-000000000001"
USER_A = "01980000-0000-7000-8000-000000000002"
USER_B = "01980000-0000-7000-8000-000000000099"
WS_A = "01980000-0000-7000-8000-000000000003"
WS_B = "01980000-0000-7000-8000-000000000098"
_HASH_A = sha256_bytes(b"token-a")
_HASH_B = sha256_bytes(b"token-b")


class _FakeAuthDb:
    """Minimal DB stub verifying bearer tokens via resolve_api_token without a live PostgreSQL server."""

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        if "resolve_api_token" in sql and params:
            h = params[0]
            if h == _HASH_A:
                return {"tenant_id": TENANT_ID, "user_id": USER_A, "workspace_id": WS_A}
            if h == _HASH_B:
                return {"tenant_id": TENANT_ID, "user_id": USER_B, "workspace_id": WS_B}
        return None

    def tx(self, *, tenant: str | None = None) -> Any:
        del tenant
        raise AssertionError("unexpected DB tx in memory test")

    def conn(self) -> Any:
        raise AssertionError("unexpected DB conn in memory test")


def test_event_routes_flag_off_lifecycle_owner_isolation_and_webhook_e2e(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.delenv("AIAGENT_EVENT_INGESTION_ENABLED", raising=False)

    store = InMemoryEventIngestionStore()
    svc = EventIngestionService(store)
    app = create_app(_FakeAuthDb(), event_ingestion_service=svc)  # type: ignore[arg-type]

    with TestClient(app) as client:
        hdr_a = {"Authorization": "Bearer token-a"}
        hdr_b = {"Authorization": "Bearer token-b"}

        # 1. Unauthenticated management route -> 401.
        assert client.get("/v1/events/subscriptions").status_code == 401

        # 2. Flag-off: list returns enabled=False cleanly; mutations & ingress fail closed 503.
        r_off = client.get("/v1/events/subscriptions", headers=hdr_a)
        assert r_off.status_code == 200 and r_off.json()["enabled"] is False
        assert r_off.json()["dispatchMode"] == "manual_dispatch_only"
        assert (
            client.post(
                "/v1/events/subscriptions",
                headers=hdr_a,
                json={"provider": "github", "providerStableIdentity": "octo/repo", "goalTemplate": "Watch"},
            ).status_code
            == 503
        )
        assert client.post("/v1/events/ingress/ev_nonexistent", json={}).status_code == 503

        # 3. Flag-on: create returns signingSecret ONCE, never leaked on subsequent GET/list.
        monkeypatch.setenv("AIAGENT_EVENT_INGESTION_ENABLED", "1")
        created = client.post(
            "/v1/events/subscriptions",
            headers=hdr_a,
            json={
                "provider": "github",
                "providerStableIdentity": "octo/repo",
                "eventTypes": ["push"],
                "goalTemplate": "Summarize push event",
            },
        )
        assert created.status_code == 201, created.text
        c_json = created.json()
        sub = c_json["subscription"]
        secret = c_json["signingSecret"]
        assert sub["status"] == "disabled"
        assert isinstance(secret, str) and len(secret) == 64

        sub_id = sub["subscriptionId"]
        sub_ref = sub["subscriptionRef"]

        got_a = client.get(f"/v1/events/subscriptions/{sub_id}", headers=hdr_a)
        assert got_a.status_code == 200
        assert "signingSecret" not in got_a.json()
        assert secret not in got_a.text

        # Cross-owner access indistinguishable from 404.
        assert client.get(f"/v1/events/subscriptions/{sub_id}", headers=hdr_b).status_code == 404
        assert client.post(f"/v1/events/subscriptions/{sub_id}/enable", headers=hdr_b).status_code == 404

        # Dry-run before enable returns wouldDispatch=False.
        dry = client.post(
            f"/v1/events/subscriptions/{sub_id}/dry-run",
            headers=hdr_a,
            json={
                "eventType": "push",
                "payload": {"ref": "refs/heads/main", "repository": {"full_name": "octo/repo"}},
            },
        )
        assert dry.status_code == 200 and dry.json()["wouldDispatch"] is False
        assert len(store.submitted_tasks) == 0

        # Enable, send signed webhook -> 202, duplicate -> 202, altered body collision -> 409, bad sig -> 401.
        en = client.post(f"/v1/events/subscriptions/{sub_id}/enable", headers=hdr_a)
        assert en.status_code == 200 and en.json()["subscription"]["status"] == "enabled"

        body = json.dumps({"ref": "refs/heads/main", "repository": {"full_name": "octo/repo"}}).encode("utf-8")
        bad_res = client.post(
            f"/v1/events/ingress/{sub_ref}",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": "api-d1",
                "X-Hub-Signature-256": "sha256=" + "f" * 64,
            },
        )
        assert bad_res.status_code == 401

        good_hdrs = {
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": "api-d1",
            "X-Hub-Signature-256": sign_github_body(secret, body),
        }
        r1 = client.post(f"/v1/events/ingress/{sub_ref}", content=body, headers=good_hdrs)
        assert r1.status_code == 202 and r1.json()["status"] == "accepted"
        r2 = client.post(f"/v1/events/ingress/{sub_ref}", content=body, headers=good_hdrs)
        assert r2.status_code == 202 and r2.json()["status"] == "duplicate"

        altered = json.dumps({"ref": "refs/heads/other", "repository": {"full_name": "octo/repo"}}).encode("utf-8")
        r_col = client.post(
            f"/v1/events/ingress/{sub_ref}",
            content=altered,
            headers={**good_hdrs, "X-Hub-Signature-256": sign_github_body(secret, altered)},
        )
        assert r_col.status_code == 409

        # Dispatch pending creates exactly 1 task.
        disp = client.post(f"/v1/events/subscriptions/{sub_id}/dispatch-pending", headers=hdr_a)
        assert disp.status_code == 200 and len(disp.json()["dispatches"]) == 1
        assert len(store.submitted_tasks) == 1

        # Deliveries history shows 1 ingress and 1 dispatch.
        hist = client.get(f"/v1/events/subscriptions/{sub_id}/deliveries", headers=hdr_a)
        assert hist.status_code == 200
        assert len(hist.json()["ingress"]) == 1 and len(hist.json()["dispatches"]) == 1

        # Streaming oversized ingress body rejected with 413 without allocating arbitrary bytes.
        too_big = client.post(
            f"/v1/events/ingress/{sub_ref}",
            content=b"{" + (b" " * (65 * 1024)) + b"}",
            headers={"Content-Type": "application/json"},
        )
        assert too_big.status_code == 413


def test_event_auto_worker_mode_dispatches_in_background(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_EVENT_INGESTION_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_EVENT_INGESTION_AUTO_WORKER", "1")

    store = InMemoryEventIngestionStore()
    svc = EventIngestionService(store)
    app = create_app(_FakeAuthDb(), event_ingestion_service=svc)  # type: ignore[arg-type]

    with TestClient(app) as client:
        hdr_a = {"Authorization": "Bearer token-a"}
        caps = client.get("/v1/events/capabilities", headers=hdr_a)
        assert caps.status_code == 200 and caps.json()["dispatchMode"] == "auto_worker"

        created = client.post(
            "/v1/events/subscriptions",
            headers=hdr_a,
            json={"provider": "github", "providerStableIdentity": "octo/repo", "goalTemplate": "Auto watch"},
        )
        sub_id = created.json()["subscription"]["subscriptionId"]
        sub_ref = created.json()["subscription"]["subscriptionRef"]
        secret = created.json()["signingSecret"]
        client.post(f"/v1/events/subscriptions/{sub_id}/enable", headers=hdr_a)

        body = json.dumps({"ref": "refs/heads/main", "repository": {"full_name": "octo/repo"}}).encode("utf-8")
        res = client.post(
            f"/v1/events/ingress/{sub_ref}",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": "auto-d1",
                "X-Hub-Signature-256": sign_github_body(secret, body),
            },
        )
        assert res.status_code == 202

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not store.submitted_tasks:
            time.sleep(0.05)
        assert len(store.submitted_tasks) == 1

        caps_live = client.get("/v1/events/capabilities", headers=hdr_a).json()
        assert caps_live["workerHealth"]["status"] == "running"
        assert caps_live["workerHealth"]["processedCount"] >= 1


def test_lifespan_shutdown_waits_for_inflight_worker_before_closing_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_EVENT_INGESTION_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_EVENT_INGESTION_AUTO_WORKER", "1")

    events_order: list[str] = []
    worker_started = threading.Event()

    class _SlowStore(InMemoryEventIngestionStore):
        def known_tenants(self) -> list[str]:
            return [TENANT_ID]

        def claim_next_receipt(self, **kw: Any) -> Any:
            worker_started.set()
            time.sleep(0.15)
            events_order.append("worker_poll_finished")
            return None

    class _SpyDb(_FakeAuthDb):
        def close(self) -> None:
            events_order.append("db_closed")

    store = _SlowStore()
    svc = EventIngestionService(store)
    spy_db = _SpyDb()
    # Pass db=None? No: test _SpyDb with explicit supervisor shutdown order, AND test workerHealth without active supervisor
    app = create_app(spy_db, event_ingestion_service=svc)  # type: ignore[arg-type]
    with TestClient(app) as client:
        assert worker_started.wait(timeout=3.0)
        res = client.get("/v1/events/capabilities", headers={"Authorization": "Bearer token-a"})
        assert res.status_code == 200
        assert res.json()["workerHealth"]["status"] == "running"

    # Wait must finish BEFORE lifespan exits (even with external db, worker finishes cleanly during exit)
    assert "worker_poll_finished" in events_order

    # Also test when create_app owns DB lifecycle (db=None -> AIAGENT_API_DSN) end-to-end
    import aiagent_event_ingestion
    from aiagent_api import app as app_mod

    events_owned: list[str] = []
    started_owned = threading.Event()

    class _OwnedSlowStore(InMemoryEventIngestionStore):
        def known_tenants(self) -> list[str]:
            return [TENANT_ID]

        def claim_next_receipt(self, **kw: Any) -> Any:
            started_owned.set()
            time.sleep(0.15)
            events_owned.append("owned_worker_finished")
            return None

    class _OwnedDb(_FakeAuthDb):
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        def conn(self) -> Any:
            class _Ctx:
                def __enter__(self) -> Any:
                    return self

                def __exit__(self, *a: Any) -> None:
                    return None

                def execute(self, *a: Any, **kw: Any) -> Any:
                    class _Res:
                        def fetchall(self) -> list[dict[str, Any]]:
                            return [{"id": TENANT_ID}]

                        def fetchone(self) -> None:
                            return None

                    return _Res()

            return _Ctx()

        def tx(self, *, tenant: str | None = None) -> Any:
            del tenant
            return self.conn()

        def close(self) -> None:
            events_owned.append("owned_db_closed")

    monkeypatch.setenv("AIAGENT_API_DSN", "postgresql://unused:unused@127.0.0.1:1/unused")
    monkeypatch.setenv("AIAGENT_EVENT_INGESTION_SECRET_KEYS", json.dumps({"active": "k1", "keys": {"k1": "11" * 32}}))
    monkeypatch.setattr(app_mod, "Database", _OwnedDb)
    monkeypatch.setattr(aiagent_event_ingestion, "PostgresEventIngestionStore", lambda db, **kw: _OwnedSlowStore())

    owned_app = create_app()
    with TestClient(owned_app):
        assert started_owned.wait(timeout=3.0)
    assert events_owned[0] == "owned_worker_finished"
    assert events_owned[-1] == "owned_db_closed"
