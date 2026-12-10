"""R8 unit tests: Rust-first X Connector UI API routes, auth scope enforcement, settings status, handoff, toggle, disconnect, and chat cards."""

from __future__ import annotations

import json

from aiagent_api.x_connector_routes import (
    build_x_chat_search_card,
    build_x_write_approval_card,
    register_x_connector_routes,
)
from aiagent_connectors.credentials import CredentialVaultCrypto
from aiagent_connectors.x_v2.auth_lifecycle import XAccountLifecycleManager
from aiagent_connectors.x_v2.contracts import (
    XCapability,
    XCoverageReport,
    XErrorCode,
    XExecutionContext,
    XPostObservation,
    XQueryResult,
    XReferencedPost,
)
from aiagent_connectors.x_v2.port import OfficialXApiV2Provider, XProviderRegistry
from aiagent_connectors.x_v2.write_controller import (
    XControlledWriteController,
    XWriteAction,
    XWritePolicyConfig,
    XWriteRequest,
)
from aiagent_core.commands import Scope
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient


def _make_app() -> tuple[FastAPI, XProviderRegistry, XAccountLifecycleManager]:
    vault = CredentialVaultCrypto(keys={"v1": b"0123456789abcdef0123456789abcdef"}, active_key_id="v1")
    lifecycle = XAccountLifecycleManager(crypto=vault)
    registry = XProviderRegistry()
    registry.register(OfficialXApiV2Provider(), enabled_by_default=True)
    app = FastAPI()

    def _scope_dep(authorization: str | None = Header(default=None)) -> Scope:
        if authorization != "Bearer valid-t1-u1":
            raise HTTPException(status_code=401, detail="unauthenticated")
        return Scope(tenant_id="t1", user_id="u1", workspace_id="ws1")

    register_x_connector_routes(
        app,
        registry=registry,
        lifecycle=lifecycle,
        scope_dep=_scope_dep,
        monitor_list_fn=lambda t, o: [
            {"subscription_id": "sub_1", "delivery_mode": "polling", "is_realtime_stream": False}
        ],
        monitor_stop_fn=lambda t, o, sid: sid == "sub_1",
    )
    return app, registry, lifecycle


def test_settings_status_toggle_handoff_and_disconnect_zero_secrets() -> None:
    app, registry, _ = _make_app()
    client = TestClient(app)
    headers = {"Authorization": "Bearer valid-t1-u1"}

    # Unauthenticated requests rejected with 401 across all endpoints
    assert client.get("/v1/connectors/x/status").status_code == 401
    assert client.post("/v1/connectors/x/providers/twscrape/toggle", json={"enabled": True}).status_code == 401
    assert client.post("/v1/connectors/x/handoff/start", json={"provider_id": "twifork"}).status_code == 401
    assert client.post("/v1/connectors/x/disconnect", json={"provider_id": "twifork"}).status_code == 401
    assert client.post("/v1/connectors/x/monitors/sub_1/stop").status_code == 401

    # Cross-tenant / cross-owner spoofing rejected with 403
    spoof_status = client.get("/v1/connectors/x/status", params={"tenant_id": "t2", "owner_id": "u1"}, headers=headers)
    assert spoof_status.status_code == 403
    assert spoof_status.json()["detail"]["code"] == "TENANT_ISOLATION_VIOLATION"

    spoof_disc = client.post(
        "/v1/connectors/x/disconnect",
        json={"tenant_id": "t1", "owner_id": "victim", "provider_id": "twifork"},
        headers=headers,
    )
    assert spoof_disc.status_code == 403
    assert spoof_disc.json()["detail"]["code"] == "TENANT_ISOLATION_VIOLATION"

    # Per-tenant circuit breaker health isolation: trip t2, verify t1 remains healthy
    for _ in range(5):
        registry.circuit_breaker.record_failure(
            "official_x_api", XCapability.SEARCH_POSTS, XErrorCode.UPSTREAM_ERROR, tenant_id="t2"
        )

    res = client.get("/v1/connectors/x/status", headers=headers)
    assert res.status_code == 200
    body = res.json()
    assert body["tenant_id"] == "t1"
    assert body["owner_id"] == "u1"
    assert body["ui_contract_version"] == "x-connector-ui-v2"
    assert len(body["providers"]) == 3
    official_entry = next(p for p in body["providers"] if p["provider_id"] == "official_x_api")
    assert official_entry["capability_health"][XCapability.SEARCH_POSTS.value] == "HEALTHY"
    assert "auth_token" not in json.dumps(body)
    assert body["monitors"][0]["is_realtime_stream"] is False

    # Toggle twscrape enabled
    tog = client.post("/v1/connectors/x/providers/twscrape/toggle", json={"enabled": True}, headers=headers)
    assert tog.status_code == 200
    assert tog.json()["tenant_id"] == "t1"
    assert tog.json()["enabled"] is False  # not registered yet

    # Handoff blocked without written permission
    blocked = client.post(
        "/v1/connectors/x/handoff/start",
        json={"provider_id": "twifork", "written_permission_attested": False, "user_consent_attested": True},
        headers=headers,
    )
    assert blocked.status_code == 403
    assert blocked.json()["detail"]["code"] == "BLOCKED_POLICY"

    # Handoff succeeds with written permission + user consent
    ok = client.post(
        "/v1/connectors/x/handoff/start",
        json={"provider_id": "twifork", "written_permission_attested": True, "user_consent_attested": True},
        headers=headers,
    )
    assert ok.status_code == 200
    assert ok.json()["state"] == "WAITING_USER_LOGIN"
    assert ok.json()["manual_cookie_paste_allowed"] is False

    # Disconnect
    disc = client.post("/v1/connectors/x/disconnect", json={"provider_id": "twifork"}, headers=headers)
    assert disc.status_code == 200
    assert disc.json()["state"] == "REVOKED"

    # Stop monitor
    stop = client.post("/v1/connectors/x/monitors/sub_1/stop", headers=headers)
    assert stop.status_code == 200
    assert stop.json()["stopped"] is True


def test_chat_search_card_and_write_approval_card_ir() -> None:
    post = XPostObservation(
        post_id="1900000000000000001",
        author_user_id="9007199254740993",
        author_username="alice",
        author_display_name="Alice",
        text="X Connector 2.0 launched",
        created_at="2026-12-10T01:00:00Z",
        retrieved_at="2026-12-10T01:01:00Z",
        source_url="https://x.com/alice/status/1900000000000000001",
        referenced_posts=(XReferencedPost(relation="quoted", post_id="1800000000000000001"),),
        provider_id="twifork",
        provider_version="2.5.0",
    )
    qr = XQueryResult(
        posts=(post,),
        coverage=XCoverageReport(
            complete=False,
            partial=True,
            returned_count=1,
            pages_read=1,
            truncated_reason="max_posts_reached",
            provider_id="twifork",
            provider_version="2.5.0",
            source_query_kind="twifork_search",
        ),
    )
    card = build_x_chat_search_card(status="partial", query_text="aiagent", result=qr)
    assert card["component"] == "x_search_panel"
    assert card["partial"] is True
    assert card["posts"][0]["post_id"] == "1900000000000000001"
    assert card["posts"][0]["untrusted_input"] is True

    login_card = build_x_chat_search_card(status="login_required", query_text="aiagent", error_code="LOGIN_REQUIRED")
    assert login_card["action_cta"] == "connect_x_via_browser_handoff"

    ctrl = XControlledWriteController(
        policy=XWritePolicyConfig(writes_enabled=True, owner_approved_operations=frozenset({XWriteAction.CREATE_POST}))
    )
    ctx = XExecutionContext(
        tenant_id="t1",
        owner_id="u1",
        written_permission_attested=True,
        user_consent_attested=True,
        read_scope_granted=True,
        write_scope_granted=True,
    )
    preview = ctrl.prepare_preview(
        XWriteRequest(action=XWriteAction.CREATE_POST, idempotency_key="idem_card_001", text="Hello X"), ctx
    )
    appr_card = build_x_write_approval_card(preview)
    assert appr_card["component"] == "x_write_approval_card"
    assert appr_card["payload_hash"] == preview.payload_hash
    assert appr_card["requires_explicit_approval"] is True
