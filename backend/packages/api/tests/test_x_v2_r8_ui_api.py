"""R8 unit tests: Rust-first X Connector UI API routes, settings status, handoff, toggle, disconnect, and chat cards."""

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
    XCoverageReport,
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
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _make_app() -> tuple[FastAPI, XProviderRegistry, XAccountLifecycleManager]:
    vault = CredentialVaultCrypto(keys={"v1": b"0123456789abcdef0123456789abcdef"}, active_key_id="v1")
    lifecycle = XAccountLifecycleManager(crypto=vault)
    registry = XProviderRegistry()
    registry.register(OfficialXApiV2Provider(), enabled_by_default=True)
    app = FastAPI()
    register_x_connector_routes(
        app,
        registry=registry,
        lifecycle=lifecycle,
        monitor_list_fn=lambda t, o: [{"subscription_id": "sub_1", "delivery_mode": "polling", "is_realtime_stream": False}],
        monitor_stop_fn=lambda t, o, sid: sid == "sub_1",
    )
    return app, registry, lifecycle


def test_settings_status_toggle_handoff_and_disconnect_zero_secrets() -> None:
    app, _, _ = _make_app()
    client = TestClient(app)

    res = client.get("/v1/connectors/x/status", params={"tenant_id": "t1", "owner_id": "u1"})
    assert res.status_code == 200
    body = res.json()
    assert body["ui_contract_version"] == "x-connector-ui-v2"
    assert len(body["providers"]) == 3
    assert "auth_token" not in json.dumps(body)
    assert body["monitors"][0]["is_realtime_stream"] is False

    # Toggle twscrape enabled
    tog = client.post("/v1/connectors/x/providers/twscrape/toggle", json={"tenant_id": "t1", "enabled": True})
    assert tog.status_code == 200
    assert tog.json()["enabled"] is False  # not registered yet

    # Handoff blocked without written permission
    blocked = client.post(
        "/v1/connectors/x/handoff/start",
        json={"tenant_id": "t1", "owner_id": "u1", "provider_id": "twifork", "written_permission_attested": False, "user_consent_attested": True},
    )
    assert blocked.status_code == 403
    assert blocked.json()["detail"]["code"] == "BLOCKED_POLICY"

    # Handoff succeeds with written permission + user consent
    ok = client.post(
        "/v1/connectors/x/handoff/start",
        json={"tenant_id": "t1", "owner_id": "u1", "provider_id": "twifork", "written_permission_attested": True, "user_consent_attested": True},
    )
    assert ok.status_code == 200
    assert ok.json()["state"] == "WAITING_USER_LOGIN"
    assert ok.json()["manual_cookie_paste_allowed"] is False

    # Disconnect
    disc = client.post("/v1/connectors/x/disconnect", json={"tenant_id": "t1", "owner_id": "u1", "provider_id": "twifork"})
    assert disc.status_code == 200
    assert disc.json()["state"] == "REVOKED"

    # Stop monitor
    stop = client.post("/v1/connectors/x/monitors/sub_1/stop", params={"tenant_id": "t1", "owner_id": "u1"})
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
