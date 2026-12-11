"""R8 / R11–R14: Authenticated Rust-first UI API routes, Declarative UI IR, Admin Permissions, Handoff, and Monitor Controls for X Connector 2.0."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from aiagent_connectors.x_v2.auth_lifecycle import XAccountLifecycleManager
from aiagent_connectors.x_v2.contracts import (
    XConnectionState,
    XErrorCode,
    XPostObservation,
    XProviderError,
    XProviderId,
    XQueryPurpose,
    XQueryResult,
)
from aiagent_connectors.x_v2.permission_authority import (
    XPermissionAuthority,
    verify_tenant_admin,
)
from aiagent_connectors.x_v2.port import XProviderRegistry
from aiagent_connectors.x_v2.write_controller import XWritePreview
from aiagent_core.commands import Scope
from fastapi import APIRouter, Depends, FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field


class XProviderToggleRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    tenant_id: str | None = None
    enabled: bool
    expected_version: int | None = None


class XHandoffStartRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str | None = None
    owner_id: str | None = None
    provider_id: XProviderId = "twifork"
    browser_session_id: str | None = None
    user_consent_attested: bool = False
    purpose: XQueryPurpose = "chat"
    read_scope: bool = True
    write_scope: bool = False


class XHandoffCompleteRequest(BaseModel):
    """Complete a browser handoff strictly via browser_session_id (raw cookies/storage_state forbidden)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str | None = None
    owner_id: str | None = None
    handoff_id: str = Field(min_length=1)
    browser_session_id: str | None = None
    provider_id: XProviderId = "twifork"
    write_scope_granted: bool = False


class XHandoffAbortRequest(BaseModel):
    """Backward-compatible JSON body for POST /v1/connectors/x/handoff/abort (R19-F02)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str | None = None
    owner_id: str | None = None
    handoff_id: str | None = None
    browser_session_id: str | None = None
    provider_id: XProviderId | None = None


class XDisconnectRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    tenant_id: str | None = None
    owner_id: str | None = None
    provider_id: XProviderId | None = None


class XPermissionIssueRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    owner_id: str = Field(min_length=1)
    provider_id: XProviderId
    purpose: XQueryPurpose = "chat"
    read_allowed: bool = True
    write_allowed: bool = False
    evidence_ref: str = Field(min_length=1)
    expires_in_hours: int = Field(default=720, ge=1, le=8760)
    allowed_hosts: tuple[str, ...] = ("x.com", "api.x.com")


class XMonitorCreateRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    tenant_id: str | None = None
    owner_id: str | None = None
    transport: Literal["x_twifork_poll", "x_twscrape_poll", "x_official_poll"] = "x_twifork_poll"
    monitor_kind: Literal["keyword_watch", "account_watch", "reply_watch"] = "keyword_watch"
    query: str = Field(min_length=1, max_length=512)
    purpose: XQueryPurpose = "monitoring"
    interval_s: float = Field(default=60.0, ge=10.0, le=86400.0)
    user_consent_attested: bool = False


def _resolve_authorized_scope(
    caller_scope: Scope,
    *,
    requested_tenant_id: str | None = None,
    requested_owner_id: str | None = None,
) -> tuple[str, str]:
    """Derive authoritative (tenant_id, owner_id) from authenticated Scope; fail closed on mismatch."""
    auth_tenant = str(caller_scope.tenant_id)
    auth_owner = str(caller_scope.user_id)
    if requested_tenant_id is not None and requested_tenant_id != auth_tenant:
        raise HTTPException(
            status_code=403,
            detail={
                "code": XErrorCode.TENANT_ISOLATION_VIOLATION.value,
                "message": "Requested tenant_id does not match authenticated scope",
            },
        )
    if requested_owner_id is not None and requested_owner_id != auth_owner:
        raise HTTPException(
            status_code=403,
            detail={
                "code": XErrorCode.TENANT_ISOLATION_VIOLATION.value,
                "message": "Requested owner_id does not match authenticated scope",
            },
        )
    return auth_tenant, auth_owner


def build_x_post_card_ir(post: XPostObservation) -> dict[str, Any]:
    """Build a secret-free UI IR post card for Rust-first clients (Web/Windows/Android/iOS)."""
    return {
        "component": "x_post_card",
        "post_id": post.post_id,
        "author": {
            "user_id": post.author_user_id,
            "username": post.author_username,
            "display_name": post.author_display_name,
        },
        "text": post.text,
        "created_at": post.created_at,
        "retrieved_at": post.retrieved_at,
        "source_url": post.source_url,
        "references": [
            {"relation": ref.relation, "post_id": ref.post_id, "source_url": ref.source_url}
            for ref in post.referenced_posts
        ],
        "media": [
            {
                "media_id": m.media_id,
                "media_type": m.media_type,
                "url": m.url,
                "preview_url": m.preview_url,
                "alt_text": m.alt_text,
            }
            for m in post.media
        ],
        "metrics": post.metrics.model_dump(mode="json"),
        "provider_id": post.provider_id,
        "untrusted_input": True,
    }


def build_x_chat_search_card(
    *,
    status: Literal["searching", "completed", "partial", "error", "login_required", "blocked_policy"],
    query_text: str,
    result: XQueryResult | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> dict[str, Any]:
    """Build a chat UI IR projection for X search progress, post cards, partial results, and faults."""
    cards = [build_x_post_card_ir(p) for p in result.posts] if result is not None else []
    return {
        "component": "x_search_panel",
        "status": status,
        "query": query_text,
        "result_count": len(cards),
        "partial": bool(result.coverage.partial) if result is not None else False,
        "truncated_reason": result.coverage.truncated_reason if result is not None else None,
        "provider_id": result.coverage.provider_id if result is not None else None,
        "posts": cards,
        "error": {"code": error_code, "message": error_message} if error_code else None,
        "action_cta": "connect_x_via_browser_handoff" if status == "login_required" else None,
    }


def build_x_write_approval_card(preview: XWritePreview) -> dict[str, Any]:
    """Build a chat UI IR approval card for controlled X write operations (R7/R8)."""
    return {
        "component": "x_write_approval_card",
        "preview_id": preview.preview_id,
        "provider_id": preview.provider_id,
        "action": preview.action.value,
        "target_summary": preview.target_summary,
        "text_preview": preview.text_preview,
        "payload_hash": preview.payload_hash,
        "expires_at": preview.expires_at,
        "requires_explicit_approval": True,
    }


def build_x_settings_declarative_ir(status_payload: dict[str, Any]) -> dict[str, Any]:
    """Build an `aiagent.basic.v1` (SCHEMA_VERSION=1) Declarative UI IR document for Rust-first clients (X-P10)."""
    nodes: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []

    nodes.append(
        {
            "id": "x_header",
            "kind": "heading",
            "text": "X Connector 2.0 Settings",
            "level": 2,
        }
    )

    for prov in status_payload.get("providers", []):
        pid = str(prov.get("provider_id", "unknown"))
        conn = prov.get("connection") or {}
        conn_state = str(conn.get("state", "DISCONNECTED"))
        enabled = bool(prov.get("enabled", False))
        registered = bool(prov.get("registered", False))
        write_enabled = bool(conn.get("write_enabled", False))
        nodes.append(
            {
                "id": f"x_prov_{pid}",
                "kind": "card",
                "title": f"Provider: {pid}",
                "subtitle": f"registered={registered} enabled={enabled} state={conn_state} write={write_enabled}",
                "children": [
                    {
                        "id": f"x_prov_{pid}_health",
                        "kind": "kv_list",
                        "items": [
                            {"key": k, "value": str(v)}
                            for k, v in sorted((prov.get("capability_health") or {}).items())
                        ],
                    }
                ],
            }
        )
        actions.append(
            {
                "id": f"x_toggle_{pid}",
                "label": f"{'Disable' if enabled else 'Enable'} {pid}",
                "intent": "connector_toggle",
                "method": "POST",
                "endpoint": f"/v1/connectors/x/providers/{pid}/toggle",
                "payload": {"enabled": not enabled},
            }
        )
        if pid in {"twifork", "twscrape"}:
            actions.append(
                {
                    "id": f"x_handoff_{pid}",
                    "label": f"Connect {pid} via Browser Handoff",
                    "intent": "connector_browser_handoff",
                    "method": "POST",
                    "endpoint": "/v1/connectors/x/handoff/start",
                    "payload": {"provider_id": pid, "user_consent_attested": True},
                }
            )

    actions.append(
        {
            "id": "x_disconnect_all",
            "label": "Disconnect & Revoke X Sessions",
            "intent": "connector_revoke",
            "method": "POST",
            "endpoint": "/v1/connectors/x/disconnect",
            "requires_confirmation": True,
            "payload": {},
        }
    )

    for mon in status_payload.get("monitors", []):
        sid = str(mon.get("subscription_id", ""))
        if not sid:
            continue
        nodes.append(
            {
                "id": f"x_mon_{sid}",
                "kind": "card",
                "title": f"Monitor: {mon.get('monitor_kind', 'watch')} ({mon.get('status', 'unknown')})",
                "subtitle": f"transport={mon.get('transport', 'polling')} mode={mon.get('delivery_mode', 'polling')}",
            }
        )
        actions.append(
            {
                "id": f"x_mon_stop_{sid}",
                "label": f"Stop Monitor {sid}",
                "intent": "monitor_stop",
                "method": "POST",
                "endpoint": f"/v1/connectors/x/monitors/{sid}/stop",
                "payload": {},
            }
        )

    # Build CanonicalUiSurfaceV1 (camelCase) compatible with Rust client-ui-model (PR #168)
    canonical_nodes: list[dict[str, Any]] = []
    root_children: list[str] = ["x_header"]
    canonical_nodes.append(
        {
            "id": "x_header",
            "kind": "Text",
            "props": {"text": "X Connector 2.0 Settings", "variant": "heading"},
        }
    )
    canonical_actions: list[dict[str, Any]] = []
    for prov in status_payload.get("providers", []):
        pid = str(prov.get("provider_id", "unknown")).replace("-", "_")
        conn = prov.get("connection") or {}
        conn_state = str(conn.get("state", "DISCONNECTED"))
        enabled = bool(prov.get("enabled", False))
        registered = bool(prov.get("registered", False))
        write_enabled = bool(conn.get("write_enabled", False))
        card_id = f"x_prov_{pid}"
        summary_id = f"x_prov_{pid}_summary"
        root_children.append(card_id)
        canonical_nodes.append(
            {
                "id": card_id,
                "kind": "Card",
                "children": [summary_id],
                "props": {"title": f"Provider: {pid}"},
            }
        )
        canonical_nodes.append(
            {
                "id": summary_id,
                "kind": "Text",
                "props": {
                    "text": f"registered={registered} enabled={enabled} state={conn_state} write={write_enabled}"
                },
            }
        )
        canonical_actions.append(
            {
                "id": f"x_toggle_{pid}",
                "kind": "LocalToggle",
                "label": f"{'Disable' if enabled else 'Enable'} {pid}",
                "target": f"/v1/connectors/x/providers/{pid}/toggle",
                "defaults": {"enabled": not enabled},
            }
        )
        if pid in {"twifork", "twscrape"}:
            canonical_actions.append(
                {
                    "id": f"x_handoff_{pid}",
                    "kind": "SubmitForm",
                    "label": f"Connect {pid} via Browser Handoff",
                    "target": "/v1/connectors/x/handoff/start",
                    "defaults": {"provider_id": pid, "user_consent_attested": True},
                }
            )

    canonical_actions.append(
        {
            "id": "x_disconnect_all",
            "kind": "SubmitForm",
            "label": "Disconnect & Revoke X Sessions",
            "target": "/v1/connectors/x/disconnect",
            "requiresConfirmation": True,
            "defaults": {},
        }
    )

    for mon in status_payload.get("monitors", []):
        if len(root_children) >= 64 or len(canonical_actions) >= 64:
            break
        sid = str(mon.get("subscription_id", "")).replace("-", "_")
        if not sid:
            continue
        mcard_id = f"x_mon_{sid}"
        mtext_id = f"x_mon_{sid}_text"
        root_children.append(mcard_id)
        canonical_nodes.append(
            {
                "id": mcard_id,
                "kind": "Card",
                "children": [mtext_id],
                "props": {"title": f"Monitor: {mon.get('monitor_kind', 'watch')}"},
            }
        )
        canonical_nodes.append(
            {
                "id": mtext_id,
                "kind": "Text",
                "props": {"text": f"status={mon.get('status', 'unknown')} mode={mon.get('delivery_mode', 'polling')}"},
            }
        )
        canonical_actions.append(
            {
                "id": f"x_mon_stop_{sid}",
                "kind": "SubmitForm",
                "label": f"Stop Monitor {sid}",
                "target": f"/v1/connectors/x/monitors/{mon.get('subscription_id', sid)}/stop",
                "defaults": {},
            }
        )

    canonical_nodes.insert(
        0,
        {
            "id": "x_settings_root",
            "kind": "Column",
            "children": root_children[:64],
        },
    )

    canonical_surface: dict[str, Any] = {
        "schemaVersion": 1,
        "catalog": "aiagent.basic.v1",
        "surfaceId": "connectors_x_settings",
        "revision": 1,
        "root": "x_settings_root",
        "title": "X Connector 2.0 Settings",
        "fallbackText": "X Connector 2.0 Settings (write default disabled, manual cookie paste forbidden)",
        "nodes": canonical_nodes[:256],
        "actions": canonical_actions[:64],
    }

    return {
        "schema_version": 1,
        "catalog_id": "aiagent.basic.v1",
        "surface": "connectors.x.settings",
        "root": {
            "id": "x_settings_root",
            "kind": "stack",
            "children": nodes[:250],
        },
        "actions": actions[:64],
        "canonicalSurface": canonical_surface,
        "metadata": {
            "ui_contract_version": "x-connector-ui-v2",
            "write_default_disabled": True,
            "manual_cookie_paste_allowed": False,
        },
    }


def _serialize_monitor(sub: Any) -> dict[str, Any]:
    if isinstance(sub, dict):
        return dict(sub)
    if hasattr(sub, "model_dump"):
        data = sub.model_dump(mode="json")
        data.setdefault("is_realtime_stream", False)
        data.setdefault("delivery_mode", "polling")
        return dict(data)
    return {"subscription_id": str(sub), "is_realtime_stream": False, "delivery_mode": "polling"}


def create_x_connector_router(
    *,
    registry: XProviderRegistry,
    lifecycle: XAccountLifecycleManager,
    scope_dep: Any,
    get_db: Callable[[], Any] | None = None,
    admin_verifier: Callable[[str, str], bool] | None = None,
    permission_authority: XPermissionAuthority | None = None,
    monitor_service: Any = None,
    diagnostics_fn: Callable[[], dict[str, Any]] | None = None,
    monitor_list_fn: Any = None,
    monitor_stop_fn: Any = None,
) -> APIRouter:
    """Create the authenticated `/v1/connectors/x` APIRouter for Rust-first Settings and Chat UIs."""
    if scope_dep is None:
        raise ValueError("scope_dep is required to enforce tenant/owner authentication on X Connector routes")

    router = APIRouter(prefix="/v1/connectors/x", tags=["x-connector-v2"])
    scope_dependency = Depends(scope_dep)
    eff_perm_auth = permission_authority or getattr(lifecycle, "_permission_authority", None)

    def _assert_admin(tenant_id: str, user_id: str) -> None:
        if callable(admin_verifier):
            allowed = bool(admin_verifier(tenant_id, user_id))
        elif callable(get_db):
            allowed = verify_tenant_admin(get_db(), tenant_id, user_id)
        else:
            allowed = False
        if not allowed:
            raise HTTPException(
                status_code=403,
                detail={"code": "ADMIN_REQUIRED", "message": "Tenant admin role is required to manage X permissions"},
            )

    def _list_monitors(tenant_id: str, owner_id: str, workspace_id: str) -> list[dict[str, Any]]:
        if callable(monitor_list_fn):
            try:
                raw_mons = monitor_list_fn(tenant_id, owner_id, workspace_id=workspace_id)
            except TypeError:
                raw_mons = monitor_list_fn(tenant_id, owner_id)
            return [
                _serialize_monitor(m)
                for m in raw_mons
                if (m.get("workspace_id") if isinstance(m, dict) else getattr(m, "workspace_id", None)) == workspace_id
            ]
        if monitor_service is not None and hasattr(monitor_service, "list_subscriptions"):
            subs = monitor_service.list_subscriptions(
                tenant_id=tenant_id,
                owner_id=owner_id,
                workspace_id=workspace_id,
            )
            return [_serialize_monitor(s) for s in subs]
        return []

    def _assert_monitor_owner(subscription_id: str, tenant_id: str, owner_id: str, workspace_id: str) -> Any:
        if monitor_service is None or not hasattr(monitor_service, "get_subscription"):
            raise HTTPException(status_code=503, detail="monitor_service_not_configured")
        try:
            sub = monitor_service.get_subscription(subscription_id)
        except Exception as exc:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": str(exc)}) from exc
        if sub.tenant_id != tenant_id or sub.owner_id != owner_id or sub.workspace_id != workspace_id:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": XErrorCode.TENANT_ISOLATION_VIOLATION.value,
                    "message": "Monitor subscription belongs to a different tenant, owner, or workspace",
                },
            )
        return sub

    def _build_status(auth_tenant: str, auth_owner: str, workspace_id: str | None = None) -> dict[str, Any]:
        providers_payload: list[dict[str, Any]] = []
        diag = diagnostics_fn() if callable(diagnostics_fn) else None
        diag_provs = (diag or {}).get("providers", {}) if isinstance(diag, dict) else {}
        for pid in ("twifork", "twscrape", "official_x_api"):
            typed_pid: XProviderId = pid  # type: ignore[assignment]
            ui_status = lifecycle.get_ui_status(
                tenant_id=auth_tenant,
                owner_id=auth_owner,
                provider_id=typed_pid,
                workspace_id=workspace_id or "default",
            )
            caps = registry.discover_capabilities(typed_pid)
            cap_health = {
                k: v.value
                for k, v in registry.circuit_breaker.health_map(typed_pid, caps, tenant_id=auth_tenant).items()
            }
            p_diag = diag_provs.get(typed_pid, {})
            perm_summary: dict[str, Any] = {
                "status": "not_required" if typed_pid == "official_x_api" else "missing",
                "read_allowed": typed_pid == "official_x_api",
                "write_allowed": False,
                "purpose": None,
                "policy_revision": None,
                "allowed_hosts": [],
                "expires_at": None,
            }
            if eff_perm_auth is not None and typed_pid in {"twifork", "twscrape"}:
                prec = eff_perm_auth.store.get_permission(auth_tenant, auth_owner, workspace_id or "default", typed_pid)
                if prec is not None:
                    perm_status = "revoked" if prec.revoked_at is not None else "active"
                    perm_summary = {
                        "status": perm_status,
                        "read_allowed": bool(prec.read_allowed),
                        "write_allowed": bool(prec.write_allowed),
                        "purpose": prec.purpose,
                        "policy_revision": int(prec.policy_revision),
                        "allowed_hosts": list(prec.allowed_hosts),
                        "expires_at": prec.expires_at,
                    }
            providers_payload.append(
                {
                    "provider_id": typed_pid,
                    "registered": registry.get(typed_pid) is not None,
                    "available": bool(p_diag.get("available", registry.get(typed_pid) is not None)),
                    "missing_dependencies": list(p_diag.get("missing_dependencies", [])),
                    "enabled": registry.is_enabled(auth_tenant, typed_pid),
                    "connection": ui_status.model_dump(mode="json"),
                    "permission": perm_summary,
                    "capability_health": cap_health,
                    "usage": registry.rate_budget.usage_snapshot(auth_tenant, typed_pid),
                }
            )
        monitors = _list_monitors(auth_tenant, auth_owner, workspace_id or "default")
        return {
            "tenant_id": auth_tenant,
            "owner_id": auth_owner,
            "ui_contract_version": "x-connector-ui-v2",
            "providers": providers_payload,
            "monitors": monitors,
            "diagnostics": diag,
        }

    @router.get("/status")
    async def get_x_settings_status(
        tenant_id: str | None = None,
        owner_id: str | None = None,
        caller_scope: Scope = scope_dependency,
    ) -> dict[str, Any]:
        auth_tenant, auth_owner = _resolve_authorized_scope(
            caller_scope,
            requested_tenant_id=tenant_id,
            requested_owner_id=owner_id,
        )
        return _build_status(auth_tenant, auth_owner, workspace_id=str(caller_scope.workspace_id))

    @router.get("/ui-ir/settings")
    async def get_x_settings_ui_ir(
        tenant_id: str | None = None,
        owner_id: str | None = None,
        caller_scope: Scope = scope_dependency,
    ) -> dict[str, Any]:
        auth_tenant, auth_owner = _resolve_authorized_scope(
            caller_scope,
            requested_tenant_id=tenant_id,
            requested_owner_id=owner_id,
        )
        return build_x_settings_declarative_ir(
            _build_status(auth_tenant, auth_owner, workspace_id=str(caller_scope.workspace_id))
        )

    @router.post("/permissions")
    async def issue_x_permission(
        body: XPermissionIssueRequest,
        caller_scope: Scope = scope_dependency,
    ) -> dict[str, Any]:
        """Admin-only route to issue a trusted XPermissionRecord (X-P03)."""
        auth_tenant, auth_admin = _resolve_authorized_scope(caller_scope)
        _assert_admin(auth_tenant, auth_admin)
        if eff_perm_auth is None:
            raise HTTPException(status_code=503, detail="permission_authority_not_configured")
        from datetime import UTC, datetime, timedelta

        expires_at = (datetime.now(UTC) + timedelta(hours=body.expires_in_hours)).isoformat()
        record = eff_perm_auth.issue_permission(
            tenant_id=auth_tenant,
            owner_id=body.owner_id,
            workspace_id=str(caller_scope.workspace_id),
            provider_id=body.provider_id,
            purpose=body.purpose,
            read_allowed=body.read_allowed,
            write_allowed=body.write_allowed,
            evidence_ref=body.evidence_ref,
            reviewed_by=auth_admin,
            expires_at=expires_at,
            allowed_hosts=body.allowed_hosts,
        )
        return record.model_dump(mode="json")

    @router.post("/permissions/{provider_id}/revoke")
    async def revoke_x_permission(
        provider_id: XProviderId,
        owner_id: str,
        caller_scope: Scope = scope_dependency,
    ) -> dict[str, Any]:
        """Admin-only route to revoke a trusted XPermissionRecord (X-P03)."""
        auth_tenant, auth_admin = _resolve_authorized_scope(caller_scope)
        _assert_admin(auth_tenant, auth_admin)
        if eff_perm_auth is None:
            raise HTTPException(status_code=503, detail="permission_authority_not_configured")
        revoked = eff_perm_auth.revoke_permission(
            auth_tenant,
            owner_id,
            provider_id,
            revoked_by=auth_admin,
            workspace_id=str(caller_scope.workspace_id),
        )
        if revoked is None:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "Permission record not found"})
        return revoked.model_dump(mode="json")

    @router.post("/providers/{provider_id}/toggle")
    async def toggle_provider(
        provider_id: XProviderId,
        body: XProviderToggleRequest,
        caller_scope: Scope = scope_dependency,
    ) -> dict[str, Any]:
        auth_tenant, auth_owner = _resolve_authorized_scope(caller_scope, requested_tenant_id=body.tenant_id)
        if callable(admin_verifier) or callable(get_db):
            _assert_admin(auth_tenant, auth_owner)
        if body.enabled and provider_id in {"twifork", "twscrape"} and eff_perm_auth is not None:
            try:
                eff_perm_auth.assert_permitted(
                    tenant_id=auth_tenant,
                    owner_id=auth_owner,
                    workspace_id=str(caller_scope.workspace_id),
                    provider_id=provider_id,
                    purpose="chat",
                )
            except XProviderError as exc:
                raise HTTPException(
                    status_code=403,
                    detail={"code": exc.code.value, "message": exc.message},
                ) from exc
        try:
            ver = registry.set_tenant_provider_enabled(
                auth_tenant,
                provider_id,
                body.enabled,
                actor_user_id=auth_owner,
                workspace_id=str(caller_scope.workspace_id),
                expected_version=body.expected_version,
            )
        except XProviderError as exc:
            status_code = 409 if "VERSION_CONFLICT" in exc.message else 400
            raise HTTPException(
                status_code=status_code,
                detail={"code": exc.code.value, "message": exc.message},
            ) from exc
        return {
            "tenant_id": auth_tenant,
            "provider_id": provider_id,
            "enabled": registry.is_enabled(auth_tenant, provider_id),
            "version": ver,
        }

    @router.post("/handoff/start")
    async def start_browser_handoff(
        body: XHandoffStartRequest,
        caller_scope: Scope = scope_dependency,
    ) -> dict[str, Any]:
        """Start Human Browser Handoff; server-side XPermissionAuthority verifies permission (user booleans never grant permission)."""
        auth_tenant, auth_owner = _resolve_authorized_scope(
            caller_scope,
            requested_tenant_id=body.tenant_id,
            requested_owner_id=body.owner_id,
        )
        if body.provider_id == "official_x_api":
            raise HTTPException(
                status_code=400,
                detail={
                    "code": XErrorCode.BLOCKED_POLICY.value,
                    "message": "Official X API uses standard OAuth (/v1/connectors/providers/official_x_api/oauth/start), not unofficial Browser Handoff",
                },
            )
        if eff_perm_auth is None:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": XErrorCode.BLOCKED_POLICY.value,
                    "message": "Trusted XPermissionAuthority is required before starting browser handoff",
                    "state": XConnectionState.BLOCKED_POLICY.value,
                },
            )
        try:
            eff_perm_auth.assert_permitted(
                tenant_id=auth_tenant,
                owner_id=auth_owner,
                workspace_id=str(caller_scope.workspace_id),
                provider_id=body.provider_id,
                purpose=body.purpose,
                require_write=body.write_scope,
            )
            handoff = lifecycle.begin_handoff(
                tenant_id=auth_tenant,
                owner_id=auth_owner,
                provider_id=body.provider_id,
                workspace_id=str(caller_scope.workspace_id),
                written_permission_attested=True,
                user_consent_attested=body.user_consent_attested,
                requested_scope="read_write" if body.write_scope else "read",
                purpose=body.purpose,
                browser_session_id=body.browser_session_id,
            )
        except XProviderError as exc:
            status_code = 403 if exc.code == XErrorCode.BLOCKED_POLICY else 400
            raise HTTPException(
                status_code=status_code,
                detail={"code": exc.code.value, "message": exc.message, "state": XConnectionState.BLOCKED_POLICY.value},
            ) from exc
        takeover_route = (
            f"/v1/browser/sessions/{handoff.browser_session_id}/takeover/start" if handoff.browser_session_id else None
        )
        return {
            "provider_id": body.provider_id,
            "state": handoff.state.value,
            "handoff_id": handoff.handoff_id,
            "browser_session_id": handoff.browser_session_id,
            "expires_at": handoff.expires_at,
            "takeover_start_route": takeover_route,
            "login_url": "https://x.com/i/flow/login",
            "manual_cookie_paste_allowed": False,
        }

    @router.post("/handoff/complete")
    async def complete_browser_handoff(
        body: XHandoffCompleteRequest,
        caller_scope: Scope = scope_dependency,
    ) -> dict[str, Any]:
        """Complete Human Browser Handoff strictly from trusted browser session storage (raw cookies forbidden)."""
        auth_tenant, auth_owner = _resolve_authorized_scope(
            caller_scope,
            requested_tenant_id=body.tenant_id,
            requested_owner_id=body.owner_id,
        )
        provider = registry.get(body.provider_id)
        if provider is None:
            raise HTTPException(status_code=404, detail={"code": "PROVIDER_NOT_REGISTERED"})
        try:
            status = await lifecycle.complete_handoff_and_validate(
                handoff_id=body.handoff_id,
                tenant_id=auth_tenant,
                owner_id=auth_owner,
                workspace_id=str(caller_scope.workspace_id),
                browser_session_id=body.browser_session_id,
                provider_id=body.provider_id,
                provider=provider,
                storage_state=None,
                write_scope_granted=body.write_scope_granted,
            )
        except XProviderError as exc:
            status_code = 403 if exc.code in {XErrorCode.BLOCKED_POLICY, XErrorCode.TENANT_ISOLATION_VIOLATION} else 400
            raise HTTPException(
                status_code=status_code,
                detail={"code": exc.code.value, "message": exc.message},
            ) from exc
        return status.model_dump(mode="json")

    @router.post("/handoff/abort")
    async def abort_browser_handoff(
        handoff_id: str | None = None,
        body: XHandoffAbortRequest | None = None,
        caller_scope: Scope = scope_dependency,
    ) -> dict[str, Any]:
        """Cancel/abort an in-progress Browser Handoff across processes (R17-05 / R19-F02 backward-compatible query or JSON body)."""
        auth_tenant, auth_owner = _resolve_authorized_scope(
            caller_scope,
            requested_tenant_id=body.tenant_id if body is not None else None,
            requested_owner_id=body.owner_id if body is not None else None,
        )
        body_hid = body.handoff_id.strip() if (body is not None and body.handoff_id) else None
        query_hid = handoff_id.strip() if handoff_id else None
        if body_hid and query_hid and body_hid != query_hid:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": XErrorCode.BLOCKED_POLICY.value,
                    "message": "Conflicting handoff_id between query parameter and JSON body",
                },
            )
        eff_handoff_id = body_hid or query_hid
        if not eff_handoff_id:
            raise HTTPException(
                status_code=422,
                detail={"code": "MISSING_HANDOFF_ID", "message": "handoff_id is required in query or JSON body"},
            )
        req_bsid = body.browser_session_id if body is not None else None
        req_pid = body.provider_id if body is not None else None
        try:
            lifecycle.abort_handoff(
                handoff_id=eff_handoff_id,
                tenant_id=auth_tenant,
                owner_id=auth_owner,
                workspace_id=str(caller_scope.workspace_id),
                provider_id=req_pid,
                browser_session_id=req_bsid,
            )
        except XProviderError as exc:
            status_code = 403 if exc.code == XErrorCode.TENANT_ISOLATION_VIOLATION else 404
            raise HTTPException(
                status_code=status_code,
                detail={"code": exc.code.value, "message": exc.message},
            ) from exc
        return {"handoff_id": eff_handoff_id, "aborted": True}

    @router.post("/disconnect")
    async def disconnect_x_account(
        body: XDisconnectRequest,
        caller_scope: Scope = scope_dependency,
    ) -> dict[str, Any]:
        auth_tenant, auth_owner = _resolve_authorized_scope(
            caller_scope,
            requested_tenant_id=body.tenant_id,
            requested_owner_id=body.owner_id,
        )
        await lifecycle.disconnect_and_revoke(
            tenant_id=auth_tenant,
            owner_id=auth_owner,
            provider_id=body.provider_id,
            workspace_id=str(caller_scope.workspace_id),
        )
        return {
            "tenant_id": auth_tenant,
            "owner_id": auth_owner,
            "provider_id": body.provider_id or "all",
            "state": XConnectionState.REVOKED.value,
        }

    @router.get("/monitors")
    async def list_x_monitors(
        tenant_id: str | None = None,
        owner_id: str | None = None,
        caller_scope: Scope = scope_dependency,
    ) -> dict[str, Any]:
        auth_tenant, auth_owner = _resolve_authorized_scope(
            caller_scope,
            requested_tenant_id=tenant_id,
            requested_owner_id=owner_id,
        )
        return {"monitors": _list_monitors(auth_tenant, auth_owner, str(caller_scope.workspace_id))}

    @router.post("/monitors")
    async def create_x_monitor(
        body: XMonitorCreateRequest,
        caller_scope: Scope = scope_dependency,
    ) -> dict[str, Any]:
        auth_tenant, auth_owner = _resolve_authorized_scope(
            caller_scope,
            requested_tenant_id=body.tenant_id,
            requested_owner_id=body.owner_id,
        )
        if not body.user_consent_attested:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": XErrorCode.BLOCKED_POLICY.value,
                    "message": "Explicit user consent is required to start monitoring",
                },
            )
        if monitor_service is None:
            raise HTTPException(status_code=503, detail="monitor_service_not_configured")
        provider_id: XProviderId = (
            "twifork"
            if body.transport == "x_twifork_poll"
            else ("twscrape" if body.transport == "x_twscrape_poll" else "official_x_api")
        )
        if provider_id in {"twifork", "twscrape"} and eff_perm_auth is not None:
            try:
                eff_perm_auth.assert_permitted(
                    tenant_id=auth_tenant,
                    owner_id=auth_owner,
                    workspace_id=str(caller_scope.workspace_id),
                    provider_id=provider_id,
                    purpose=body.purpose,
                )
            except XProviderError as exc:
                raise HTTPException(status_code=403, detail={"code": exc.code.value, "message": exc.message}) from exc
        try:
            sub = monitor_service.start_subscription(
                tenant_id=auth_tenant,
                owner_id=auth_owner,
                workspace_id=str(caller_scope.workspace_id),
                transport=body.transport,
                monitor_kind=body.monitor_kind,
                query=body.query,
                purpose=body.purpose,
                interval_s=body.interval_s,
            )
        except XProviderError as exc:
            raise HTTPException(status_code=400, detail={"code": exc.code.value, "message": exc.message}) from exc
        return _serialize_monitor(sub)

    @router.post("/monitors/{subscription_id}/pause")
    async def pause_x_monitor(
        subscription_id: str,
        tenant_id: str | None = None,
        owner_id: str | None = None,
        caller_scope: Scope = scope_dependency,
    ) -> dict[str, Any]:
        auth_tenant, auth_owner = _resolve_authorized_scope(
            caller_scope,
            requested_tenant_id=tenant_id,
            requested_owner_id=owner_id,
        )
        _assert_monitor_owner(subscription_id, auth_tenant, auth_owner, str(caller_scope.workspace_id))
        sub = monitor_service.pause_subscription(subscription_id)
        return _serialize_monitor(sub)

    @router.post("/monitors/{subscription_id}/resume")
    async def resume_x_monitor(
        subscription_id: str,
        tenant_id: str | None = None,
        owner_id: str | None = None,
        caller_scope: Scope = scope_dependency,
    ) -> dict[str, Any]:
        auth_tenant, auth_owner = _resolve_authorized_scope(
            caller_scope,
            requested_tenant_id=tenant_id,
            requested_owner_id=owner_id,
        )
        _assert_monitor_owner(subscription_id, auth_tenant, auth_owner, str(caller_scope.workspace_id))
        sub = monitor_service.resume_subscription(subscription_id)
        return _serialize_monitor(sub)

    @router.post("/monitors/{subscription_id}/stop")
    async def stop_x_monitor(
        subscription_id: str,
        tenant_id: str | None = None,
        owner_id: str | None = None,
        caller_scope: Scope = scope_dependency,
    ) -> dict[str, Any]:
        auth_tenant, auth_owner = _resolve_authorized_scope(
            caller_scope,
            requested_tenant_id=tenant_id,
            requested_owner_id=owner_id,
        )
        if callable(monitor_stop_fn):
            if monitor_service is not None and hasattr(monitor_service, "get_subscription"):
                _assert_monitor_owner(subscription_id, auth_tenant, auth_owner, str(caller_scope.workspace_id))
            try:
                stopped = monitor_stop_fn(
                    auth_tenant,
                    auth_owner,
                    subscription_id,
                    workspace_id=str(caller_scope.workspace_id),
                )
            except TypeError:
                stopped = monitor_stop_fn(auth_tenant, auth_owner, subscription_id)
            return {"subscription_id": subscription_id, "stopped": bool(stopped)}
        _assert_monitor_owner(subscription_id, auth_tenant, auth_owner, str(caller_scope.workspace_id))
        sub = monitor_service.stop_subscription(subscription_id, reason="user_stopped")
        return {
            "subscription_id": sub.subscription_id,
            "stopped": True,
            "generation": sub.generation,
            "status": sub.status,
        }

    return router


def register_x_connector_routes(
    app: FastAPI,
    *,
    registry: XProviderRegistry,
    lifecycle: XAccountLifecycleManager,
    scope_dep: Any,
    get_db: Callable[[], Any] | None = None,
    admin_verifier: Callable[[str, str], bool] | None = None,
    permission_authority: XPermissionAuthority | None = None,
    monitor_service: Any = None,
    diagnostics_fn: Callable[[], dict[str, Any]] | None = None,
    monitor_list_fn: Any = None,
    monitor_stop_fn: Any = None,
) -> None:
    """Mount authenticated X Connector 2.0 UI routes onto the FastAPI application."""
    app.include_router(
        create_x_connector_router(
            registry=registry,
            lifecycle=lifecycle,
            scope_dep=scope_dep,
            get_db=get_db,
            admin_verifier=admin_verifier,
            permission_authority=permission_authority,
            monitor_service=monitor_service,
            diagnostics_fn=diagnostics_fn,
            monitor_list_fn=monitor_list_fn,
            monitor_stop_fn=monitor_stop_fn,
        )
    )
