"""FastAPI routes for AI-08 Event-driven Agent (subscriptions & signature-verified webhook ingress).

Security invariants:
- Owner identity `(tenant_id, user_id, workspace_id)` comes strictly from authenticated API `Scope`.
- Webhook ingress resolves scope strictly server-side from opaque `subscription_ref` and verifies raw-bytes HMAC.
- Signing secrets are returned ONCE on creation/rotation only and never exposed in list/get/logs.
- Default-off (`AIAGENT_EVENT_INGESTION_ENABLED=1` required); production fails closed unless attested/allowed.
"""

import asyncio
import json
import os
import threading
from collections.abc import Callable
from typing import Annotated, Any, NoReturn

from aiagent_core import config
from aiagent_core.commands import Scope
from aiagent_core.db import Database
from aiagent_core.logging import redact as redact_secrets
from aiagent_domain import is_uuid7
from aiagent_event_ingestion.contracts import (
    MAX_WEBHOOK_BODY_BYTES,
    BudgetCap,
    EventIngestionError,
    FilterRules,
    event_ingestion_availability_decision,
)
from aiagent_event_ingestion.hmac_verify import load_secret_ring_from_env
from aiagent_event_ingestion.service import EventIngestionService
from aiagent_event_ingestion.service_worker import EventWorkerSupervisor, read_worker_health
from aiagent_event_ingestion.store import PostgresEventIngestionStore
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import ValidationError

_MAX_MGMT_JSON_BYTES = 128 * 1024
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def event_auto_worker_enabled() -> bool:
    return os.environ.get("AIAGENT_EVENT_INGESTION_AUTO_WORKER", "0").strip().lower() in _TRUTHY


def _dispatch_mode() -> str:
    return "auto_worker" if event_auto_worker_enabled() else "manual_dispatch_only"


def _scope_ids(s: Scope) -> tuple[str, str, str]:
    if not s.workspace_id:
        raise HTTPException(400, detail={"error": "WORKSPACE_REQUIRED"})
    return s.tenant_id, s.user_id, s.workspace_id


async def _read_bounded_stream(request: Request, *, max_bytes: int, err_code: str) -> bytes:
    raw_cl = request.headers.get("content-length")
    if raw_cl is not None:
        try:
            if int(raw_cl) > max_bytes:
                raise HTTPException(413, detail={"error": err_code})
        except ValueError:
            raise HTTPException(400, detail={"error": "INVALID_CONTENT_LENGTH"}) from None
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > max_bytes:
            raise HTTPException(413, detail={"error": err_code})
        buf.extend(chunk)
    return bytes(buf)


async def _read_json_obj(request: Request) -> dict[str, Any]:
    raw = await _read_bounded_stream(request, max_bytes=_MAX_MGMT_JSON_BYTES, err_code="BODY_TOO_LARGE")
    try:
        obj = json.loads(raw.decode("utf-8", "strict")) if raw else {}
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(422, detail={"error": "INVALID_JSON"}) from None
    if not isinstance(obj, dict):
        raise HTTPException(422, detail={"error": "JSON_OBJECT_REQUIRED"})
    return obj


def _raise_event_http(exc: EventIngestionError) -> NoReturn:
    raise HTTPException(
        exc.http_status,
        detail={"error": exc.code, "detail": redact_secrets(exc.detail) if exc.detail else ""},
    ) from None


def _parse_revision(if_match: str | None, body: dict[str, Any]) -> int | None:
    raw = if_match if if_match is not None else body.get("expectedRevision")
    if raw is None or raw == "":
        return None
    cleaned = str(raw).strip().strip('"')
    if cleaned.startswith("W/"):
        cleaned = cleaned[2:].strip().strip('"')
    try:
        val = int(cleaned)
    except ValueError:
        raise HTTPException(422, detail={"error": "INVALID_REVISION"}) from None
    if val < 1:
        raise HTTPException(422, detail={"error": "INVALID_REVISION"})
    return val


def register_event_routes(
    app: FastAPI,
    *,
    get_db: Callable[[], Database],
    scope_dep: Callable[..., Any],
    event_ingestion_service: EventIngestionService | None = None,
    worker_supervisor_getter: Callable[[], EventWorkerSupervisor | None] | None = None,
) -> None:
    """Register `/v1/events/...` routes on the FastAPI app."""
    lock = threading.Lock()
    holder: dict[str, EventIngestionService] = {}

    def _service() -> EventIngestionService:
        if event_ingestion_service is not None:
            return event_ingestion_service
        with lock:
            svc = holder.get("svc")
            if svc is None:
                ring = load_secret_ring_from_env(profile=config.profile())
                store = PostgresEventIngestionStore(get_db(), key_ring=ring)
                svc = EventIngestionService(store)
                holder["svc"] = svc
            return svc

    def _require_enabled() -> EventIngestionService:
        ok, reason = event_ingestion_availability_decision(profile=config.profile())
        if not ok:
            raise HTTPException(503, detail={"error": reason})
        return _service()

    def _pg_db_if_backed() -> Database | None:
        if event_ingestion_service is not None and not isinstance(
            event_ingestion_service.store, PostgresEventIngestionStore
        ):
            return None
        return get_db()

    def _worker_health_and_stats(tenant_id: str, ok: bool) -> tuple[dict[str, Any], dict[str, Any]]:
        sup = worker_supervisor_getter() if worker_supervisor_getter is not None else None
        pg_db = _pg_db_if_backed()
        svc = _service() if ok else None
        store = svc.store if svc is not None else None
        health = read_worker_health(
            db=pg_db,
            supervisor=sup,
            store=store,
            auto_worker_enabled=event_auto_worker_enabled(),
            ingestion_enabled=ok,
        ).to_public_projection()
        stats = {"pendingCount": 0, "retryCount": 0, "deadLetterCount": 0, "duplicateCount": 0, "lagSeconds": 0.0}
        stats_fn = getattr(store, "receipt_stats", None) if store is not None else None
        if callable(stats_fn):
            try:
                stats = dict(stats_fn(tenant_id=tenant_id))
            except Exception:
                pass
        return health, stats

    ApiScope = Annotated[Scope, Depends(scope_dep)]

    @app.get("/v1/events/capabilities")
    async def event_capabilities(s: ApiScope) -> dict[str, Any]:
        tenant_id, _, _ = _scope_ids(s)
        ok, reason = event_ingestion_availability_decision(profile=config.profile())
        health, stats = await asyncio.to_thread(lambda: _worker_health_and_stats(tenant_id, ok))
        return {
            "enabled": ok,
            "reason": reason,
            "dispatchMode": _dispatch_mode(),
            "workerHealth": health,
            "stats": stats,
        }

    @app.get("/v1/events/subscriptions")
    async def list_event_subscriptions(s: ApiScope) -> dict[str, Any]:
        tenant_id, user_id, _ = _scope_ids(s)
        ok, reason = event_ingestion_availability_decision(profile=config.profile())
        if not ok:
            health, stats = await asyncio.to_thread(lambda: _worker_health_and_stats(tenant_id, False))
            return {
                "enabled": False,
                "reason": reason,
                "dispatchMode": _dispatch_mode(),
                "workerHealth": health,
                "stats": stats,
                "subscriptions": [],
            }
        try:
            subs = await asyncio.to_thread(
                lambda: _service().list_subscriptions(tenant_id=tenant_id, owner_user_id=user_id)
            )
            health, stats = await asyncio.to_thread(lambda: _worker_health_and_stats(tenant_id, True))
        except EventIngestionError as exc:
            _raise_event_http(exc)
        return {
            "enabled": True,
            "reason": "OK",
            "dispatchMode": _dispatch_mode(),
            "workerHealth": health,
            "stats": stats,
            "subscriptions": [sub.to_public_projection() for sub in subs],
        }

    @app.post("/v1/events/subscriptions", status_code=201)
    async def create_event_subscription(request: Request, s: ApiScope) -> dict[str, Any]:
        svc = _require_enabled()
        tenant_id, user_id, workspace_id = _scope_ids(s)
        body = await _read_json_obj(request)
        provider = str(body.get("provider") or "github")
        transport = str(body.get("transport") or "signed_webhook")
        if provider not in ("github", "x", "gmail", "webhook"):
            raise HTTPException(422, detail={"error": "INVALID_PROVIDER"})
        if transport not in ("signed_webhook", "connector_poll", "connector_stream"):
            raise HTTPException(422, detail={"error": "INVALID_TRANSPORT"})
        stable_id = str(body.get("providerStableIdentity") or "").strip()
        goal_template = str(body.get("goalTemplate") or "").strip()
        if not stable_id or not goal_template:
            raise HTTPException(422, detail={"error": "MISSING_REQUIRED_FIELDS"})
        raw_types = body.get("eventTypes")
        if raw_types is not None and (
            not isinstance(raw_types, list) or not all(isinstance(x, str) for x in raw_types)
        ):
            raise HTTPException(422, detail={"error": "INVALID_EVENT_TYPES"})
        try:
            filter_rules = FilterRules.model_validate(body["filterRules"]) if "filterRules" in body else FilterRules()
            budget_cap = BudgetCap.model_validate(body["budgetCap"]) if "budgetCap" in body else BudgetCap()
            sub, signing_secret = await asyncio.to_thread(
                lambda: svc.create_subscription(
                    tenant_id=tenant_id,
                    owner_user_id=user_id,
                    workspace_id=workspace_id,
                    provider=provider,  # type: ignore[arg-type]
                    transport=transport,  # type: ignore[arg-type]
                    provider_stable_identity=stable_id,
                    display_hint=str(body["displayHint"]) if body.get("displayHint") else None,
                    event_types=list(raw_types or []),
                    filter_rules=filter_rules,
                    goal_template=goal_template,
                    profile=str(body.get("profile") or "default"),
                    budget_cap=budget_cap,
                    purpose=str(body.get("purpose") or ""),
                    consent_ref=str(body["consentRef"]) if body.get("consentRef") else None,
                )
            )
        except (ValidationError, ValueError) as exc:
            raise HTTPException(422, detail={"error": "INVALID_SUBSCRIPTION", "detail": str(exc)}) from None
        except EventIngestionError as exc:
            _raise_event_http(exc)
        return {
            "subscription": sub.to_public_projection(),
            # Returned ONCE on creation only; subsequent reads never expose secret material.
            "signingSecret": signing_secret,
        }

    @app.get("/v1/events/subscriptions/{subscription_id}")
    async def get_event_subscription(subscription_id: str, s: ApiScope) -> dict[str, Any]:
        svc = _require_enabled()
        tenant_id, user_id, _ = _scope_ids(s)
        if not is_uuid7(subscription_id):
            raise HTTPException(404)
        try:
            sub = await asyncio.to_thread(
                lambda: svc.get_subscription(
                    tenant_id=tenant_id, owner_user_id=user_id, subscription_id=subscription_id
                )
            )
        except EventIngestionError as exc:
            _raise_event_http(exc)
        return {"subscription": sub.to_public_projection()}

    @app.patch("/v1/events/subscriptions/{subscription_id}")
    async def update_event_subscription(
        subscription_id: str,
        request: Request,
        s: ApiScope,
        if_match: Annotated[str | None, Header(alias="If-Match")] = None,
    ) -> dict[str, Any]:
        svc = _require_enabled()
        tenant_id, user_id, _ = _scope_ids(s)
        if not is_uuid7(subscription_id):
            raise HTTPException(404)
        body = await _read_json_obj(request)
        if "tenantId" in body or "ownerUserId" in body or "workspaceId" in body:
            raise HTTPException(422, detail={"error": "SCOPE_FIELDS_FORBIDDEN"})
        exp_rev = _parse_revision(if_match, body)
        raw_types = body.get("eventTypes")
        if raw_types is not None and (
            not isinstance(raw_types, list) or not all(isinstance(x, str) for x in raw_types)
        ):
            raise HTTPException(422, detail={"error": "INVALID_EVENT_TYPES"})
        try:
            filter_rules = FilterRules.model_validate(body["filterRules"]) if "filterRules" in body else None
            budget_cap = BudgetCap.model_validate(body["budgetCap"]) if "budgetCap" in body else None
            sub = await asyncio.to_thread(
                lambda: svc.update_subscription(
                    tenant_id=tenant_id,
                    owner_user_id=user_id,
                    subscription_id=subscription_id,
                    expected_revision=exp_rev,
                    event_types=list(raw_types) if raw_types is not None else None,
                    filter_rules=filter_rules,
                    goal_template=str(body["goalTemplate"]) if "goalTemplate" in body else None,
                    profile=str(body["profile"]) if "profile" in body else None,
                    budget_cap=budget_cap,
                    display_hint=str(body["displayHint"]) if "displayHint" in body else None,
                    purpose=str(body["purpose"]) if "purpose" in body else None,
                )
            )
        except (ValidationError, ValueError) as exc:
            raise HTTPException(422, detail={"error": "INVALID_SUBSCRIPTION_UPDATE", "detail": str(exc)}) from None
        except EventIngestionError as exc:
            _raise_event_http(exc)
        return {"subscription": sub.to_public_projection()}

    async def _transition(
        subscription_id: str,
        action: str,
        s: Scope,
        if_match: str | None,
    ) -> dict[str, Any]:
        svc = _require_enabled()
        tenant_id, user_id, _ = _scope_ids(s)
        if not is_uuid7(subscription_id):
            raise HTTPException(404)
        exp_rev = _parse_revision(if_match, {})
        try:
            sub = await asyncio.to_thread(
                lambda: svc.transition_status(
                    tenant_id=tenant_id,
                    owner_user_id=user_id,
                    subscription_id=subscription_id,
                    action=action,  # type: ignore[arg-type]
                    expected_revision=exp_rev,
                )
            )
        except EventIngestionError as exc:
            _raise_event_http(exc)
        return {"subscription": sub.to_public_projection()}

    @app.post("/v1/events/subscriptions/{subscription_id}/enable")
    async def enable_event_subscription(
        subscription_id: str,
        s: ApiScope,
        if_match: Annotated[str | None, Header(alias="If-Match")] = None,
    ) -> dict[str, Any]:
        return await _transition(subscription_id, "enable", s, if_match)

    @app.post("/v1/events/subscriptions/{subscription_id}/pause")
    async def pause_event_subscription(
        subscription_id: str,
        s: ApiScope,
        if_match: Annotated[str | None, Header(alias="If-Match")] = None,
    ) -> dict[str, Any]:
        return await _transition(subscription_id, "pause", s, if_match)

    @app.post("/v1/events/subscriptions/{subscription_id}/resume")
    async def resume_event_subscription(
        subscription_id: str,
        s: ApiScope,
        if_match: Annotated[str | None, Header(alias="If-Match")] = None,
    ) -> dict[str, Any]:
        return await _transition(subscription_id, "resume", s, if_match)

    @app.delete("/v1/events/subscriptions/{subscription_id}")
    async def delete_event_subscription(
        subscription_id: str,
        s: ApiScope,
        if_match: Annotated[str | None, Header(alias="If-Match")] = None,
    ) -> dict[str, Any]:
        return await _transition(subscription_id, "revoke", s, if_match)

    @app.post("/v1/events/subscriptions/{subscription_id}/rotate-secret")
    async def rotate_event_subscription_secret(
        subscription_id: str,
        request: Request,
        s: ApiScope,
        if_match: Annotated[str | None, Header(alias="If-Match")] = None,
    ) -> dict[str, Any]:
        svc = _require_enabled()
        tenant_id, user_id, _ = _scope_ids(s)
        if not is_uuid7(subscription_id):
            raise HTTPException(404)
        body = await _read_json_obj(request)
        exp_rev = _parse_revision(if_match, body)
        grace_raw = body.get("graceSeconds", 3600)
        if type(grace_raw) is not int or grace_raw < 0 or grace_raw > 86400:
            raise HTTPException(422, detail={"error": "INVALID_GRACE_SECONDS"})
        try:
            sub, new_secret = await asyncio.to_thread(
                lambda: svc.rotate_secret(
                    tenant_id=tenant_id,
                    owner_user_id=user_id,
                    subscription_id=subscription_id,
                    grace_seconds=grace_raw,
                    expected_revision=exp_rev,
                )
            )
        except EventIngestionError as exc:
            _raise_event_http(exc)
        return {"subscription": sub.to_public_projection(), "signingSecret": new_secret}

    @app.post("/v1/events/subscriptions/{subscription_id}/dry-run")
    async def dry_run_event_subscription(subscription_id: str, request: Request, s: ApiScope) -> dict[str, Any]:
        svc = _require_enabled()
        tenant_id, user_id, _ = _scope_ids(s)
        if not is_uuid7(subscription_id):
            raise HTTPException(404)
        body = await _read_json_obj(request)
        payload = body.get("payload")
        if not isinstance(payload, dict):
            raise HTTPException(422, detail={"error": "PAYLOAD_OBJECT_REQUIRED"})
        event_type = str(body.get("eventType") or "push")
        delivery_id = str(body.get("deliveryId") or "dry-run-1")
        try:
            return await asyncio.to_thread(
                lambda: svc.dry_run_subscription(
                    tenant_id=tenant_id,
                    owner_user_id=user_id,
                    subscription_id=subscription_id,
                    payload=payload,
                    event_type=event_type,
                    delivery_id=delivery_id,
                )
            )
        except EventIngestionError as exc:
            _raise_event_http(exc)

    @app.get("/v1/events/subscriptions/{subscription_id}/deliveries")
    async def list_event_subscription_deliveries(subscription_id: str, s: ApiScope) -> dict[str, Any]:
        svc = _require_enabled()
        tenant_id, user_id, _ = _scope_ids(s)
        if not is_uuid7(subscription_id):
            raise HTTPException(404)
        try:
            ingress = await asyncio.to_thread(
                lambda: svc.list_ingress_receipts(
                    tenant_id=tenant_id, owner_user_id=user_id, subscription_id=subscription_id
                )
            )
            dispatches = await asyncio.to_thread(
                lambda: svc.list_dispatch_receipts(
                    tenant_id=tenant_id, owner_user_id=user_id, subscription_id=subscription_id
                )
            )
            sub_stats_fn = getattr(svc.store, "receipt_stats", None)
            sub_stats = (
                await asyncio.to_thread(
                    lambda: dict(sub_stats_fn(tenant_id=tenant_id, subscription_id=subscription_id))
                )
                if callable(sub_stats_fn)
                else {"pendingCount": 0, "retryCount": 0, "deadLetterCount": 0, "duplicateCount": 0, "lagSeconds": 0.0}
            )
        except EventIngestionError as exc:
            _raise_event_http(exc)
        return {
            "ingress": [r.to_public_projection() for r in ingress],
            "dispatches": [d.to_public_projection() for d in dispatches],
            "stats": sub_stats,
        }

    @app.post("/v1/events/subscriptions/{subscription_id}/dispatch-pending")
    async def dispatch_pending_subscription_events(subscription_id: str, s: ApiScope) -> dict[str, Any]:
        svc = _require_enabled()
        tenant_id, user_id, _ = _scope_ids(s)
        if not is_uuid7(subscription_id):
            raise HTTPException(404)
        try:
            await asyncio.to_thread(
                lambda: svc.get_subscription(
                    tenant_id=tenant_id, owner_user_id=user_id, subscription_id=subscription_id
                )
            )
            dispatches = await asyncio.to_thread(
                lambda: svc.worker.run_once(tenant_id=tenant_id, subscription_id=subscription_id)
            )
        except EventIngestionError as exc:
            _raise_event_http(exc)
        return {"dispatches": [d.to_public_projection() for d in dispatches]}

    @app.post("/v1/events/ingress/{subscription_ref}", status_code=202)
    async def receive_webhook_ingress(subscription_ref: str, request: Request) -> dict[str, Any]:
        svc = _require_enabled()
        raw_body = await _read_bounded_stream(request, max_bytes=MAX_WEBHOOK_BODY_BYTES, err_code="PAYLOAD_TOO_LARGE")

        headers = {k: v for k, v in request.headers.items()}
        try:
            result = await asyncio.to_thread(
                lambda: svc.ingest_webhook(subscription_ref, raw_body=raw_body, headers=headers)
            )
        except EventIngestionError as exc:
            _raise_event_http(exc)
        if result.status == "conflict":
            raise HTTPException(
                409,
                detail={"error": "DELIVERY_DIGEST_CONFLICT", "receiptId": result.receipt.receipt_id},
            )
        return {
            "status": result.status,
            "subscriptionId": result.subscription_id,
            "receipt": result.receipt.to_public_projection(),
        }
