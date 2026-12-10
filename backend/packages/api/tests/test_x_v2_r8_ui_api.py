"""R8 / R11–R14 unit tests: Authenticated Rust-first X Connector UI API, Admin Permissions, Handoff, Monitors, and Declarative UI IR."""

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
from aiagent_connectors.x_v2.permission_authority import InMemoryXPermissionStore, XPermissionAuthority
from aiagent_connectors.x_v2.port import OfficialXApiV2Provider, XProviderRegistry, XProviderRouter
from aiagent_connectors.x_v2.write_controller import (
    XControlledWriteController,
    XWriteAction,
    XWritePolicyConfig,
    XWriteRequest,
)
from aiagent_core.commands import Scope
from aiagent_event_ingestion.x_v2_monitor import XAutonomousMonitorService
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient


def _make_app() -> tuple[FastAPI, XProviderRegistry, XAccountLifecycleManager, XPermissionAuthority]:
    vault = CredentialVaultCrypto(keys={"v1": b"0123456789abcdef0123456789abcdef"}, active_key_id="v1")
    perm_auth = XPermissionAuthority(
        store=InMemoryXPermissionStore(), admin_verifier=lambda t, u: t == "t1" and u == "admin1"
    )
    lifecycle = XAccountLifecycleManager(crypto=vault, permission_authority=perm_auth)
    registry = XProviderRegistry()
    registry.register(OfficialXApiV2Provider(), enabled_by_default=True)
    router = XProviderRouter(registry)
    monitor_service = XAutonomousMonitorService(router=router)
    app = FastAPI()

    def _scope_dep(authorization: str | None = Header(default=None)) -> Scope:
        if authorization == "Bearer valid-t1-u1":
            return Scope(tenant_id="t1", user_id="u1", workspace_id="ws1")
        if authorization == "Bearer valid-t1-admin":
            return Scope(tenant_id="t1", user_id="admin1", workspace_id="ws1")
        if authorization == "Bearer valid-t2-u2":
            return Scope(tenant_id="t2", user_id="u2", workspace_id="ws2")
        raise HTTPException(status_code=401, detail="unauthenticated")

    register_x_connector_routes(
        app,
        registry=registry,
        lifecycle=lifecycle,
        scope_dep=_scope_dep,
        admin_verifier=lambda t, u: t == "t1" and u == "admin1",
        permission_authority=perm_auth,
        monitor_service=monitor_service,
    )
    return app, registry, lifecycle, perm_auth


def test_settings_status_permissions_handoff_monitors_and_declarative_ir() -> None:
    app, registry, _, _ = _make_app()
    client = TestClient(app)
    user_headers = {"Authorization": "Bearer valid-t1-u1"}
    admin_headers = {"Authorization": "Bearer valid-t1-admin"}
    other_headers = {"Authorization": "Bearer valid-t2-u2"}

    # Unauthenticated requests rejected with 401 across all endpoints
    assert client.get("/v1/connectors/x/status").status_code == 401
    assert client.get("/v1/connectors/x/ui-ir/settings").status_code == 401
    assert client.post("/v1/connectors/x/providers/twscrape/toggle", json={"enabled": True}).status_code == 401
    assert client.post("/v1/connectors/x/handoff/start", json={"provider_id": "twifork"}).status_code == 401
    assert client.post("/v1/connectors/x/disconnect", json={"provider_id": "twifork"}).status_code == 401
    assert client.get("/v1/connectors/x/monitors").status_code == 401

    # Cross-tenant / cross-owner spoofing rejected with 403
    spoof_status = client.get(
        "/v1/connectors/x/status", params={"tenant_id": "t2", "owner_id": "u1"}, headers=user_headers
    )
    assert spoof_status.status_code == 403
    assert spoof_status.json()["detail"]["code"] == "TENANT_ISOLATION_VIOLATION"

    # Non-admin cannot issue XPermissionRecord
    non_admin_perm = client.post(
        "/v1/connectors/x/permissions",
        json={"owner_id": "u1", "provider_id": "twifork", "evidence_ref": "legal-ticket-1"},
        headers=user_headers,
    )
    assert non_admin_perm.status_code == 403
    assert non_admin_perm.json()["detail"]["code"] == "ADMIN_REQUIRED"

    # Handoff blocked without trusted admin XPermissionRecord (even if user sends consent)
    blocked = client.post(
        "/v1/connectors/x/handoff/start",
        json={"provider_id": "twifork", "user_consent_attested": True},
        headers=user_headers,
    )
    assert blocked.status_code == 403
    assert blocked.json()["detail"]["code"] == "BLOCKED_POLICY"

    # Admin issues trusted XPermissionRecord for chat
    issued_chat = client.post(
        "/v1/connectors/x/permissions",
        json={"owner_id": "u1", "provider_id": "twifork", "purpose": "chat", "evidence_ref": "legal-approval-001"},
        headers=admin_headers,
    )
    assert issued_chat.status_code == 200
    assert issued_chat.json()["reviewed_by"] == "admin1"

    # Handoff now succeeds with server-verified permission + user consent
    ok = client.post(
        "/v1/connectors/x/handoff/start",
        json={"provider_id": "twifork", "user_consent_attested": True, "purpose": "chat"},
        headers=user_headers,
    )
    assert ok.status_code == 200
    assert ok.json()["state"] == "WAITING_USER_LOGIN"
    assert ok.json()["manual_cookie_paste_allowed"] is False

    # Handoff complete rejects raw cookies / storage_state (extra="forbid")
    raw_cookie_attempt = client.post(
        "/v1/connectors/x/handoff/complete",
        json={"handoff_id": ok.json()["handoff_id"], "storage_state": {"cookies": []}},
        headers=user_headers,
    )
    assert raw_cookie_attempt.status_code == 422

    # Admin updates permission purpose for monitoring, then real monitor CRUD (zero HTTP 501 / zero empty mock list)
    issued_mon = client.post(
        "/v1/connectors/x/permissions",
        json={
            "owner_id": "u1",
            "provider_id": "twifork",
            "purpose": "monitoring",
            "evidence_ref": "legal-approval-002",
        },
        headers=admin_headers,
    )
    assert issued_mon.status_code == 200
    created_mon = client.post(
        "/v1/connectors/x/monitors",
        json={
            "transport": "x_twifork_poll",
            "monitor_kind": "keyword_watch",
            "query": "aiagent",
            "purpose": "monitoring",
            "interval_s": 60.0,
            "user_consent_attested": True,
        },
        headers=user_headers,
    )
    assert created_mon.status_code == 200
    sub_id = created_mon.json()["subscription_id"]
    assert created_mon.json()["is_realtime_stream"] is False
    assert created_mon.json()["delivery_mode"] == "polling"

    listed = client.get("/v1/connectors/x/monitors", headers=user_headers)
    assert listed.status_code == 200
    assert len(listed.json()["monitors"]) == 1

    # Cross-tenant monitor stop rejected with 403
    cross_stop = client.post(f"/v1/connectors/x/monitors/{sub_id}/stop", headers=other_headers)
    assert cross_stop.status_code == 403
    assert cross_stop.json()["detail"]["code"] == "TENANT_ISOLATION_VIOLATION"

    # Pause -> Resume -> Stop lifecycle
    paused = client.post(f"/v1/connectors/x/monitors/{sub_id}/pause", headers=user_headers)
    assert paused.status_code == 200
    assert paused.json()["status"] == "paused"

    resumed = client.post(f"/v1/connectors/x/monitors/{sub_id}/resume", headers=user_headers)
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "active"

    # Per-tenant circuit breaker health isolation + Declarative UI IR check
    for _ in range(5):
        registry.circuit_breaker.record_failure(
            "official_x_api", XCapability.SEARCH_POSTS, XErrorCode.UPSTREAM_ERROR, tenant_id="t2"
        )

    res = client.get("/v1/connectors/x/status", headers=user_headers)
    assert res.status_code == 200
    body = res.json()
    official_entry = next(p for p in body["providers"] if p["provider_id"] == "official_x_api")
    assert official_entry["capability_health"][XCapability.SEARCH_POSTS.value] == "HEALTHY"
    assert "auth_token" not in json.dumps(body)

    ir = client.get("/v1/connectors/x/ui-ir/settings", headers=user_headers)
    assert ir.status_code == 200
    ir_body = ir.json()
    assert ir_body["schema_version"] == 1
    assert ir_body["catalog_id"] == "aiagent.basic.v1"
    assert len(ir_body["root"]["children"]) <= 256
    assert len(ir_body["actions"]) <= 64
    assert ir_body["metadata"]["write_default_disabled"] is True
    assert ir_body["metadata"]["manual_cookie_paste_allowed"] is False

    # Stop monitor + Disconnect
    stopped = client.post(f"/v1/connectors/x/monitors/{sub_id}/stop", headers=user_headers)
    assert stopped.status_code == 200
    assert stopped.json()["stopped"] is True

    disc = client.post("/v1/connectors/x/disconnect", json={"provider_id": "twifork"}, headers=user_headers)
    assert disc.status_code == 200
    assert disc.json()["state"] == "REVOKED"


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
