"""R8: Cross-platform Rust-first UI API routes and UI IR card projections for X Connector 2.0."""

from __future__ import annotations

from typing import Any, Literal

from aiagent_connectors.x_v2.auth_lifecycle import XAccountLifecycleManager
from aiagent_connectors.x_v2.contracts import (
    XConnectionState,
    XErrorCode,
    XPostObservation,
    XProviderError,
    XProviderId,
    XQueryResult,
)
from aiagent_connectors.x_v2.port import XProviderRegistry
from aiagent_connectors.x_v2.write_controller import XWritePreview
from fastapi import APIRouter, FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field


class XProviderToggleRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    tenant_id: str = Field(min_length=1)
    enabled: bool


class XHandoffStartRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    tenant_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    provider_id: XProviderId = "twifork"
    written_permission_attested: bool = False
    user_consent_attested: bool = False
    purpose: str = "x_research"
    read_scope: bool = True
    write_scope: bool = False


class XDisconnectRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    tenant_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    provider_id: XProviderId | None = None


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


def create_x_connector_router(
    *,
    registry: XProviderRegistry,
    lifecycle: XAccountLifecycleManager,
    monitor_list_fn: Any = None,
    monitor_stop_fn: Any = None,
) -> APIRouter:
    """Create the `/v1/connectors/x` APIRouter for Rust-first Settings and Chat UIs."""
    router = APIRouter(prefix="/v1/connectors/x", tags=["x-connector-v2"])

    @router.get("/status")
    async def get_x_settings_status(tenant_id: str, owner_id: str) -> dict[str, Any]:
        providers_payload: list[dict[str, Any]] = []
        for pid in ("twifork", "twscrape", "official_x_api"):
            typed_pid: XProviderId = pid  # type: ignore[assignment]
            ui_status = lifecycle.get_ui_status(tenant_id=tenant_id, owner_id=owner_id, provider_id=typed_pid)
            caps = registry.discover_capabilities(typed_pid)
            cap_health = {
                k: v.value for k, v in registry.circuit_breaker.health_map(typed_pid, caps).items()
            }
            providers_payload.append(
                {
                    "provider_id": typed_pid,
                    "registered": registry.get(typed_pid) is not None,
                    "enabled": registry.is_enabled(tenant_id, typed_pid),
                    "connection": ui_status.model_dump(mode="json"),
                    "capability_health": cap_health,
                    "usage": registry.rate_budget.usage_snapshot(tenant_id, typed_pid),
                }
            )
        monitors = monitor_list_fn(tenant_id, owner_id) if callable(monitor_list_fn) else []
        return {
            "tenant_id": tenant_id,
            "owner_id": owner_id,
            "ui_contract_version": "x-connector-ui-v2",
            "providers": providers_payload,
            "monitors": monitors,
        }

    @router.post("/providers/{provider_id}/toggle")
    async def toggle_provider(provider_id: XProviderId, body: XProviderToggleRequest) -> dict[str, Any]:
        registry.set_tenant_provider_enabled(body.tenant_id, provider_id, body.enabled)
        return {
            "tenant_id": body.tenant_id,
            "provider_id": provider_id,
            "enabled": registry.is_enabled(body.tenant_id, provider_id),
        }

    @router.post("/handoff/start")
    async def start_browser_handoff(body: XHandoffStartRequest) -> dict[str, Any]:
        try:
            handoff = lifecycle.begin_handoff(
                tenant_id=body.tenant_id,
                owner_id=body.owner_id,
                provider_id=body.provider_id,
                written_permission_attested=body.written_permission_attested,
                user_consent_attested=body.user_consent_attested,
                requested_scope="read_write" if body.write_scope else "read",
            )
        except XProviderError as exc:
            status_code = 403 if exc.code == XErrorCode.BLOCKED_POLICY else 400
            raise HTTPException(
                status_code=status_code,
                detail={"code": exc.code.value, "message": exc.message, "state": XConnectionState.BLOCKED_POLICY.value},
            ) from exc
        return {
            "provider_id": body.provider_id,
            "state": handoff.state.value,
            "handoff_id": handoff.handoff_id,
            "login_url": "https://x.com/i/flow/login",
            "manual_cookie_paste_allowed": False,
        }

    @router.post("/disconnect")
    async def disconnect_x_account(body: XDisconnectRequest) -> dict[str, Any]:
        await lifecycle.disconnect_and_revoke(
            tenant_id=body.tenant_id,
            owner_id=body.owner_id,
            provider_id=body.provider_id,
        )
        return {
            "tenant_id": body.tenant_id,
            "owner_id": body.owner_id,
            "provider_id": body.provider_id or "all",
            "state": XConnectionState.REVOKED.value,
        }

    @router.post("/monitors/{subscription_id}/stop")
    async def stop_x_monitor(subscription_id: str, tenant_id: str, owner_id: str) -> dict[str, Any]:
        if not callable(monitor_stop_fn):
            raise HTTPException(status_code=501, detail="monitor_stop_fn_not_configured")
        stopped = monitor_stop_fn(tenant_id, owner_id, subscription_id)
        return {"subscription_id": subscription_id, "stopped": bool(stopped)}

    return router


def register_x_connector_routes(
    app: FastAPI,
    *,
    registry: XProviderRegistry,
    lifecycle: XAccountLifecycleManager,
    monitor_list_fn: Any = None,
    monitor_stop_fn: Any = None,
) -> None:
    """Mount X Connector 2.0 UI routes onto the FastAPI application."""
    app.include_router(
        create_x_connector_router(
            registry=registry,
            lifecycle=lifecycle,
            monitor_list_fn=monitor_list_fn,
            monitor_stop_fn=monitor_stop_fn,
        )
    )
