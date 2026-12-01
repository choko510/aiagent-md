from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aiagent_api.app import create_app
from aiagent_api.change_routes import build_change_router, change_intelligence_enabled
from aiagent_automation.change_store import InMemoryChangeStore, WatchRegistration
from aiagent_core.commands import Scope
from fastapi import FastAPI
from fastapi.testclient import TestClient

T0 = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
TENANT_ID = "01980000-0000-7000-8000-000000000001"
USER_A = "01980000-0000-7000-8000-000000000002"
USER_B = "01980000-0000-7000-8000-000000000099"
WS_ID = "01980000-0000-7000-8000-000000000003"
BINDING_ID = "01980000-0000-7000-8000-000000000010"


def _build_test_client(
    *, user_id: str = USER_A
) -> tuple[TestClient, InMemoryChangeStore, list[dict[str, Any]], dict[str, datetime]]:
    sent: list[dict[str, Any]] = []
    clock_box = {"now": T0}

    class Sink:
        def emit(self, **kw: Any) -> dict[str, Any]:
            item = {
                "id": f"outbox-{len(sent) + 1}",
                "bindingId": BINDING_ID,
                "semanticEventKey": kw["semantic_event_key"],
                "sourceKind": "watch",
                "sourceRef": kw["watch_id"],
                "title": kw["title"],
                "summaryText": kw["summary_text"],
                "evidenceUrls": kw["evidence_urls"],
                "status": "QUEUED",
                "observedAt": (kw["observed_at"] or clock_box["now"]).isoformat(),
                "createdAt": clock_box["now"].isoformat(),
            }
            sent.append(item)
            return item

    store = InMemoryChangeStore(outbox_sink=Sink())
    store.register_watch(
        WatchRegistration(
            tenant_id=TENANT_ID,
            watch_id="watch-1",
            owner_user_id=USER_A,
            workspace_id=WS_ID,
            revision=1,
            active=True,
            timezone_id="Asia/Tokyo",
        )
    )

    state = {"user_id": user_id}
    app = FastAPI()
    app.include_router(
        build_change_router(
            store_factory=lambda: store,
            scope_dep=lambda: Scope(TENANT_ID, state["user_id"], WS_ID),
            now_fn=lambda: clock_box["now"],
        )
    )
    return TestClient(app), store, sent, clock_box


def test_flag_off_returns_503_and_keeps_existing_watches_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AIAGENT_CHANGE_INTELLIGENCE_ENABLED", raising=False)
    assert change_intelligence_enabled() is False

    client, _, _, _ = _build_test_client()
    r = client.get("/v1/watches/watch-1/changes")
    assert r.status_code == 503
    assert r.json()["detail"]["error"] == "CHANGE_INTELLIGENCE_DISABLED"

    r_prev = client.post("/v1/watches/watch-1/changes/preview", json={"status": "ok"})
    assert r_prev.status_code == 503

    # Existing /v1/watches route in create_app remains unaffected (returns 401 unauthenticated, not 503/500).
    app = create_app(db=object())  # type: ignore[arg-type]
    with TestClient(app) as full_client:
        assert full_client.get("/v1/watches").status_code == 401
        assert full_client.get("/v1/watches/watch-1/changes").status_code == 401


def test_change_routes_end_to_end_detail_preview_evaluate_rebaseline_and_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AIAGENT_CHANGE_INTELLIGENCE_ENABLED", "1")
    client, _, sent, clock_box = _build_test_client()

    # 1. Seed baseline via evaluate (10,000 JPY -> 0 notifications)
    r_seed = client.post(
        "/v1/watches/watch-1/changes/evaluate",
        headers={"If-Match": "0"},
        json={
            "observationId": "obs-1",
            "bindingId": BINDING_ID,
            "currency": "JPY",
            "fields": [
                {
                    "fieldPath": "price.current",
                    "kind": "price",
                    "status": "valid",
                    "value": {"kind": "money", "minorUnits": "10000", "currency": "JPY", "taxMode": "included"},
                }
            ],
        },
    )
    assert r_seed.status_code == 200, r_seed.text
    assert r_seed.json()["decision"]["outcome"] == "seed"
    assert len(sent) == 0

    # 2. Preview 8,000 JPY -> changed, but 0 notifications emitted!
    clock_box["now"] = T0 + timedelta(minutes=5)
    r_prev = client.post(
        "/v1/watches/watch-1/changes/preview",
        json={
            "observationId": "obs-prev",
            "currency": "JPY",
            "fields": [
                {
                    "fieldPath": "price.current",
                    "kind": "price",
                    "status": "valid",
                    "value": {"kind": "money", "minorUnits": "8000", "currency": "JPY", "taxMode": "included"},
                }
            ],
        },
    )
    assert r_prev.status_code == 200, r_prev.text
    prev_body = r_prev.json()
    assert prev_body["preview"] is True
    assert prev_body["emittedNotifications"] == 0
    assert prev_body["decision"]["outcome"] == "changed"
    assert prev_body["decision"]["changedFields"][0]["deltaMinorUnits"] == "-2000"
    assert len(sent) == 0

    # 3. Evaluate 8,000 JPY -> emits 1 Outbox notification
    r_eval = client.post(
        "/v1/watches/watch-1/changes/evaluate",
        headers={"If-Match": "1"},
        json={
            "observationId": "obs-2",
            "bindingId": BINDING_ID,
            "currency": "JPY",
            "fields": [
                {
                    "fieldPath": "price.current",
                    "kind": "price",
                    "status": "valid",
                    "value": {"kind": "money", "minorUnits": "8000", "currency": "JPY", "taxMode": "included"},
                }
            ],
        },
    )
    assert r_eval.status_code == 200, r_eval.text
    assert r_eval.json()["decision"]["outcome"] == "changed"
    assert len(sent) == 1

    # 4. Stale If-Match rejected 412
    r_stale = client.post(
        "/v1/watches/watch-1/changes/evaluate",
        headers={"If-Match": "1"},
        json={
            "observationId": "obs-stale",
            "currency": "JPY",
            "fields": [
                {
                    "fieldPath": "price.current",
                    "kind": "price",
                    "status": "valid",
                    "value": {"kind": "money", "minorUnits": "7500", "currency": "JPY", "taxMode": "included"},
                }
            ],
        },
    )
    assert r_stale.status_code == 412

    # 5. Rebaseline requires consent (422) and If-Match (428)
    r_no_consent = client.post(
        "/v1/watches/watch-1/changes/rebaseline",
        headers={"If-Match": "2"},
        json={"observationId": "obs-rb-0", "currency": "JPY"},
    )
    assert r_no_consent.status_code == 422

    r_no_if_match = client.post(
        "/v1/watches/watch-1/changes/rebaseline",
        json={"confirmRebaseline": True, "observationId": "obs-rb-0", "currency": "JPY"},
    )
    assert r_no_if_match.status_code == 428

    clock_box["now"] = T0 + timedelta(minutes=10)
    r_rb = client.post(
        "/v1/watches/watch-1/changes/rebaseline",
        headers={"If-Match": "2"},
        json={
            "confirmRebaseline": True,
            "observationId": "obs-rb-1",
            "currency": "JPY",
            "extractorRevision": "v2",
            "fields": [
                {
                    "fieldPath": "price.current",
                    "kind": "price",
                    "status": "valid",
                    "value": {"kind": "money", "minorUnits": "9500", "currency": "JPY", "taxMode": "included"},
                }
            ],
        },
    )
    assert r_rb.status_code == 200, r_rb.text
    assert r_rb.json()["decision"]["outcome"] == "seed"
    assert r_rb.json()["decision"]["shouldNotify"] is False
    assert len(sent) == 1

    # 6. Detail endpoint shows baseline, latestDecision, lastSuccessfulObservation, nextRunUtc, notifications
    r_det = client.get("/v1/watches/watch-1/changes")
    assert r_det.status_code == 200, r_det.text
    det = r_det.json()
    assert det["watch"]["nextRunUtc"] is not None
    assert det["lastSuccessfulObservation"] is not None
    assert len(det["notifications"]) == 1

    # 7. Cross-owner access fails closed with 404
    client_other, _, _, _ = _build_test_client(user_id=USER_B)
    assert client_other.get("/v1/watches/watch-1/changes").status_code == 404
