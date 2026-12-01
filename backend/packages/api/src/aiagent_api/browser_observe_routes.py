"""Authenticated read-only Browser Live Observation HTTP & WebSocket relay routes.

All endpoints are gated behind `AIAGENT_BROWSER_LIVE_OBSERVE_ENABLED` (default-off -> 503).
Observe tickets are short-lived, opaque, stored only by SHA-256 hash, never passed in URL query strings,
and strictly isolated from Human Takeover / Tool Approval / CDP authority.
"""

import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import secrets
import struct
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from aiagent_browser import (
    FrameProducerConfig,
    LiveObservationManager,
    ObserveEvent,
    PrivacyGate,
)
from aiagent_domain import is_uuid7, uuid7
from aiagent_domain.canonical import canonical_json, sha256_bytes, sha256_hex
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field

_OBSERVE_SUBPROTOCOL = "aiagent-observe-v1"
_TICKET_SUBPROTOCOL_PREFIX = "observe-ticket."
_ALLOWED_VIEWER_COMMANDS = frozenset({"pause", "resume", "ping", "close"})
_FORBIDDEN_QUERY_KEYS = frozenset({"ticket", "token", "auth", "authorization", "key", "secret"})
_TERMINAL_RUN_STATES = frozenset(
    {
        "CANCELLED",
        "CANCELLING",
        "PAUSED",
        "FAILED",
        "SUCCEEDED",
        "PARTIAL",
        "EXPIRED",
        "BUDGET_EXHAUSTED",
    }
)


def browser_live_observe_availability_decision(*, profile: str | None = None) -> tuple[bool, str]:
    """Default-off feature gate for Browser Live Observation; hard-off in production until worker relay is wired."""
    raw = os.environ.get("AIAGENT_BROWSER_LIVE_OBSERVE_ENABLED", "").strip().lower()
    if raw not in ("1", "true", "yes", "on"):
        return False, "BROWSER_LIVE_OBSERVE_DISABLED"
    eff_profile = (profile if profile is not None else os.environ.get("AIAGENT_PROFILE", "development")).strip().lower()
    if eff_profile == "production":
        return False, "BROWSER_LIVE_OBSERVE_PRODUCTION_DISABLED"
    return True, "OK"


def browser_live_observe_enabled(*, profile: str | None = None) -> bool:
    """Default-off feature flag for Browser Live Observation."""
    return browser_live_observe_availability_decision(profile=profile)[0]


def allowed_observe_origins_from_env() -> frozenset[str]:
    raw = os.environ.get("AIAGENT_BROWSER_LIVE_OBSERVE_ALLOWED_ORIGINS", "")
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


def _hash_ticket(raw_ticket: str) -> str:
    return hashlib.sha256(raw_ticket.encode("utf-8")).hexdigest()


def _same_origin_ws(websocket: WebSocket, *, require_origin: bool) -> bool:
    host_hdr = (websocket.headers.get("host") or "").strip().lower()
    origin_raw = (websocket.headers.get("origin") or "").strip()
    if not origin_raw:
        return not require_origin
    if not host_hdr:
        return False
    try:
        ou = urlsplit(origin_raw)
        o_scheme = ou.scheme.lower()
        o_host = (ou.hostname or "").lower()
        if o_scheme not in ("http", "https") or not o_host:
            return False
        o_port = ou.port or (443 if o_scheme == "https" else 80)

        ws_scheme = websocket.url.scheme.lower()
        expected_http_scheme = "https" if ws_scheme in ("wss", "https") else "http"
        hu = urlsplit(f"{expected_http_scheme}://{host_hdr}")
        h_scheme = hu.scheme.lower()
        h_host = (hu.hostname or "").lower()
        h_port = hu.port or (443 if h_scheme == "https" else 80)
    except ValueError:
        return False
    return o_host == h_host and o_port == h_port


def _extract_ws_ticket(websocket: WebSocket) -> tuple[str | None, bool]:
    """Extract opaque ticket from Sec-WebSocket-Protocol or X-Observe-Ticket header; never query string."""
    proto_hdr = websocket.headers.get("sec-websocket-protocol") or ""
    offered = [p.strip() for p in proto_hdr.split(",") if p.strip()]
    wants_subprotocol = _OBSERVE_SUBPROTOCOL in offered
    for item in offered:
        if item.startswith(_TICKET_SUBPROTOCOL_PREFIX):
            tok = item[len(_TICKET_SUBPROTOCOL_PREFIX) :].strip()
            if tok and len(tok) <= 256:
                return tok, wants_subprotocol
    hdr_tok = (websocket.headers.get("x-observe-ticket") or "").strip()
    if hdr_tok and len(hdr_tok) <= 256:
        return hdr_tok, wants_subprotocol
    return None, wants_subprotocol


def _encode_binary_frame(subscription_id: str, event: ObserveEvent) -> bytes:
    assert event.frame is not None
    frame = event.frame
    meta = json.dumps(
        {
            "type": "frame",
            "sessionId": frame.session_id,
            "subscriptionId": subscription_id,
            "tabId": frame.tab_id,
            "frameSeq": frame.frame_seq,
            "capturedAt": frame.captured_at,
            "width": frame.width,
            "height": frame.height,
            "mimeType": frame.mime_type,
            "sessionGeneration": frame.session_generation,
            "pageGeneration": frame.page_generation,
            "privacyState": frame.privacy_state,
            "safeOrigin": frame.safe_origin,
        },
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return struct.pack(">I", len(meta)) + meta + frame.data


def _encode_status_payload(subscription_id: str, session_id: str, event: ObserveEvent) -> dict[str, Any]:
    return {
        "type": "status",
        "sessionId": session_id,
        "subscriptionId": subscription_id,
        "state": event.state,
        "reason": event.reason,
        "tabId": event.tab_id,
        "safeOrigin": event.safe_origin,
        "sessionGeneration": event.session_generation,
        "pageGeneration": event.page_generation,
        "wipeFrame": event.wipe_frame,
        "timestamp": event.timestamp,
    }


@dataclass(frozen=True, slots=True)
class ObserveAdmissionSnapshot:
    """Server-authoritative snapshot of browser session, task, run lease, and restore incarnation."""

    tenant_id: str
    owner_user_id: str
    workspace_id: str
    task_id: str
    run_id: str
    session_id: str
    state: str
    mode: str
    session_generation: int
    lease_epoch: str
    restore_incarnation: str
    current_incarnation: str
    lease_alive: bool
    task_active: bool
    scope_active: bool

    def admission_block_reason(self) -> str | None:
        if not self.scope_active:
            return "SCOPE_REVOKED"
        if str(self.restore_incarnation) != str(self.current_incarnation):
            return "RESTORE_INCARNATION_MISMATCH"
        if self.mode != "AGENT":
            return "HUMAN_TAKEOVER_ACTIVE"
        if self.state != "ACTIVE":
            return f"SESSION_{self.state}"
        if not self.task_active:
            return "TASK_NOT_ACTIVE"
        if not self.lease_alive:
            return "LEASE_EXPIRED"
        return None


AdmissionLookupFn = Callable[[str, str, str], Awaitable[ObserveAdmissionSnapshot | None]]


def pg_admission_lookup(get_db: Callable[[], Any]) -> AdmissionLookupFn:
    """Query PostgreSQL authoritative state for tenant/owner-scoped browser session admission."""

    async def _lookup(tenant_id: str, owner_user_id: str, session_id: str) -> ObserveAdmissionSnapshot | None:
        def q() -> ObserveAdmissionSnapshot | None:
            with get_db().tx(tenant=tenant_id) as c:
                row = c.execute(
                    "SELECT bs.tenant_id, bs.owner_user_id, t.workspace_id, bs.task_id, bs.run_id,"
                    " bs.id AS session_id, bs.state, bs.mode, bs.generation, bs.lease_epoch,"
                    " bs.restore_incarnation, sc.restore_incarnation AS current_incarnation,"
                    " (bs.closed_at IS NULL) AS not_closed,"
                    " (t.active_run_id = bs.run_id AND r.task_id = t.id"
                    "  AND r.lease_epoch = bs.lease_epoch AND r.lease_owner_ref IS NOT NULL"
                    "  AND r.lease_expires_at > clock_timestamp()) AS lease_alive,"
                    " (NOT r.cancel_requested AND NOT r.pause_requested"
                    "  AND r.status_code <> ALL(%s)) AS task_active,"
                    " (r.restore_incarnation = sc.restore_incarnation) AS run_incarnation_ok,"
                    " agent.scope_active(%s, %s, t.workspace_id) AS scope_active"
                    " FROM agent.browser_sessions bs"
                    " JOIN agent.tasks t ON t.tenant_id = bs.tenant_id AND t.id = bs.task_id"
                    " JOIN agent.runs r ON r.tenant_id = bs.tenant_id AND r.id = bs.run_id"
                    " JOIN agent.schema_control sc ON sc.singleton"
                    " WHERE bs.tenant_id = %s AND bs.owner_user_id = %s AND bs.id = %s",
                    (list(_TERMINAL_RUN_STATES), tenant_id, owner_user_id, tenant_id, owner_user_id, session_id),
                ).fetchone()
                if row is None:
                    return None
                if not bool(row["scope_active"]):
                    return None
                lease_alive = bool(row["lease_alive"]) and bool(row["not_closed"]) and bool(row["run_incarnation_ok"])
                return ObserveAdmissionSnapshot(
                    tenant_id=str(row["tenant_id"]),
                    owner_user_id=str(row["owner_user_id"]),
                    workspace_id=str(row["workspace_id"]),
                    task_id=str(row["task_id"]),
                    run_id=str(row["run_id"]),
                    session_id=str(row["session_id"]),
                    state=str(row["state"]),
                    mode=str(row["mode"]),
                    session_generation=int(row["generation"]),
                    lease_epoch=str(row["lease_epoch"]),
                    restore_incarnation=str(row["restore_incarnation"]),
                    current_incarnation=str(row["current_incarnation"]),
                    lease_alive=lease_alive,
                    task_active=bool(row["task_active"]),
                    scope_active=bool(row["scope_active"]),
                )

        return await asyncio.to_thread(q)

    return _lookup


@dataclass(slots=True)
class ObserveTicketRecord:
    """Server-side subscription + SHA-256 ticket binding (never stores plaintext ticket)."""

    subscription_id: str
    ticket_hash: str
    tenant_id: str
    owner_user_id: str
    workspace_id: str
    task_id: str
    run_id: str
    session_id: str
    tab_id: str
    session_generation: int
    page_generation: int
    lease_epoch: str
    restore_incarnation: str
    revocation_counter: int
    expires_at_epoch: float
    expires_at_iso: str
    fps: float
    image_format: Literal["jpeg", "webp"]
    revoked: bool = False
    ended: bool = False
    revoked_reason: str | None = None

    def matches_admission(self, snap: ObserveAdmissionSnapshot, current_rev_counter: int | None) -> str | None:
        if self.revoked or self.ended:
            return self.revoked_reason or "SUBSCRIPTION_ENDED"
        if time.time() >= self.expires_at_epoch:
            return "TICKET_EXPIRED"
        if (
            snap.tenant_id != self.tenant_id
            or snap.owner_user_id != self.owner_user_id
            or snap.workspace_id != self.workspace_id
            or snap.task_id != self.task_id
            or snap.run_id != self.run_id
            or snap.session_id != self.session_id
        ):
            return "SCOPE_MISMATCH"
        if snap.lease_epoch != self.lease_epoch:
            return "LEASE_EPOCH_CHANGED"
        if snap.restore_incarnation != self.restore_incarnation or snap.current_incarnation != self.restore_incarnation:
            return "RESTORE_INCARNATION_MISMATCH"
        if snap.session_generation != self.session_generation:
            return "SESSION_GENERATION_CHANGED"
        if current_rev_counter is None or current_rev_counter != self.revocation_counter:
            return "SESSION_REVOKED"
        return snap.admission_block_reason()


class ObserveTicketRegistry:
    """In-memory short-lived ticket and idempotency registry for Browser Live Observation."""

    def __init__(self, *, ticket_ttl_seconds: int = 60, max_viewers_per_session: int = 2) -> None:
        if not (10 <= ticket_ttl_seconds <= 300):
            raise ValueError("invalid ticket_ttl_seconds")
        if not (1 <= max_viewers_per_session <= 10):
            raise ValueError("invalid max_viewers_per_session")
        self._ttl = ticket_ttl_seconds
        self._max_viewers = max_viewers_per_session
        self._by_sub: dict[str, ObserveTicketRecord] = {}
        self._idempotency: dict[tuple[str, str, str, str], tuple[str, str]] = {}

    def prune_expired(self) -> None:
        now = time.time()
        for sub_id, rec in list(self._by_sub.items()):
            if rec.ended or now >= rec.expires_at_epoch:
                rec.ended = True
                self._by_sub.pop(sub_id, None)

    def active_count_for_session(self, session_id: str) -> int:
        now = time.time()
        return sum(
            1
            for rec in self._by_sub.values()
            if rec.session_id == session_id and not rec.revoked and not rec.ended and now < rec.expires_at_epoch
        )

    def lookup_idempotency(
        self, tenant_id: str, user_id: str, session_id: str, idem_key: str, payload_sha: str
    ) -> ObserveTicketRecord | None:
        entry = self._idempotency.get((tenant_id, user_id, session_id, idem_key))
        if entry is None:
            return None
        saved_sha, sub_id = entry
        if saved_sha != payload_sha:
            raise HTTPException(409, detail={"error": "IDEMPOTENCY_KEY_REUSED"})
        rec = self._by_sub.get(sub_id)
        if rec is None or rec.ended or rec.revoked or time.time() >= rec.expires_at_epoch:
            return None
        return rec

    def mint(
        self,
        snap: ObserveAdmissionSnapshot,
        *,
        tab_id: str,
        page_generation: int,
        revocation_counter: int,
        fps: float,
        image_format: Literal["jpeg", "webp"],
        idem_key: str | None = None,
        payload_sha: str | None = None,
    ) -> tuple[ObserveTicketRecord, str]:
        self.prune_expired()
        if self.active_count_for_session(snap.session_id) >= self._max_viewers:
            raise HTTPException(429, detail={"error": "OBSERVATION_CAPACITY_EXCEEDED"})
        sub_id = uuid7()
        raw_ticket = secrets.token_hex(32)
        now = time.time()
        exp = now + self._ttl
        exp_iso = datetime.fromtimestamp(exp, tz=UTC).isoformat()
        rec = ObserveTicketRecord(
            subscription_id=sub_id,
            ticket_hash=_hash_ticket(raw_ticket),
            tenant_id=snap.tenant_id,
            owner_user_id=snap.owner_user_id,
            workspace_id=snap.workspace_id,
            task_id=snap.task_id,
            run_id=snap.run_id,
            session_id=snap.session_id,
            tab_id=tab_id,
            session_generation=snap.session_generation,
            page_generation=page_generation,
            lease_epoch=snap.lease_epoch,
            restore_incarnation=snap.restore_incarnation,
            revocation_counter=revocation_counter,
            expires_at_epoch=exp,
            expires_at_iso=exp_iso,
            fps=fps,
            image_format=image_format,
        )
        self._by_sub[sub_id] = rec
        if idem_key and payload_sha:
            self._idempotency[(snap.tenant_id, snap.owner_user_id, snap.session_id, idem_key)] = (payload_sha, sub_id)
        return rec, raw_ticket

    def rotate_ticket(self, rec: ObserveTicketRecord) -> str:
        raw_ticket = secrets.token_hex(32)
        rec.ticket_hash = _hash_ticket(raw_ticket)
        return raw_ticket

    def get_for_owner(self, subscription_id: str, tenant_id: str, user_id: str) -> ObserveTicketRecord | None:
        rec = self._by_sub.get(subscription_id)
        if rec is None or rec.tenant_id != tenant_id or rec.owner_user_id != user_id:
            return None
        return rec

    def verify_ws_ticket(self, session_id: str, subscription_id: str, raw_ticket: str) -> ObserveTicketRecord | None:
        rec = self._by_sub.get(subscription_id)
        if rec is None or rec.session_id != session_id:
            return None
        if rec.revoked or rec.ended or time.time() >= rec.expires_at_epoch:
            return None
        cand = _hash_ticket(raw_ticket)
        if not hmac.compare_digest(rec.ticket_hash, cand):
            return None
        return rec

    def revoke(self, subscription_id: str, *, reason: str = "VIEWER_CLOSED") -> ObserveTicketRecord | None:
        rec = self._by_sub.get(subscription_id)
        if rec is None:
            return None
        rec.revoked = True
        rec.ended = True
        rec.revoked_reason = reason
        return rec


class BrowserObserveHub:
    """Combines LiveObservationManager and ObserveTicketRegistry for API + Worker coordination."""

    def __init__(
        self,
        *,
        manager: LiveObservationManager | None = None,
        tickets: ObserveTicketRegistry | None = None,
        admission_lookup: AdmissionLookupFn | None = None,
        require_ws_origin: bool = False,
        auth_check_interval_s: float = 0.4,
    ) -> None:
        self.manager = manager
        self.tickets = tickets or ObserveTicketRegistry()
        self.admission_lookup = admission_lookup
        self.require_ws_origin = require_ws_origin
        self.auth_check_interval_s = auth_check_interval_s


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateObservationRequest(_StrictModel):
    tab_id: str | None = Field(default=None, alias="tabId", min_length=1, max_length=64)
    fps: float | None = Field(default=None, ge=0.2, le=5.0)
    format: Literal["jpeg", "webp"] | None = Field(default=None)


class SwitchTabRequest(_StrictModel):
    tab_id: str = Field(alias="tabId", min_length=1, max_length=64)


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"


def build_browser_observe_router(
    *,
    get_db: Callable[[], Any],
    scope_dep: Callable[..., Any],
    hub: BrowserObserveHub,
    enabled: Callable[[], bool] = browser_live_observe_enabled,
    profile: str = "production",
) -> APIRouter:
    router = APIRouter(tags=["browser-live-observation"])
    lookup_admission: AdmissionLookupFn = hub.admission_lookup or pg_admission_lookup(get_db)

    def _require_enabled() -> None:
        if profile == "production" or not enabled():
            raise HTTPException(503, detail={"error": "LIVE_OBSERVATION_UNAVAILABLE"})

    def _require_manager() -> LiveObservationManager:
        if hub.manager is None:
            raise HTTPException(503, detail={"error": "LIVE_PRODUCER_UNAVAILABLE"})
        return hub.manager

    def _scope_ids(scope: Any) -> tuple[str, str, str]:
        return str(scope.tenant_id), str(scope.user_id), str(scope.workspace_id)

    scope_dep_type = Annotated[Any, Depends(scope_dep)]

    @router.get("/v1/browser/sessions/{session_id}/live-observation")
    async def get_live_observation_status(session_id: str, response: Response, s: scope_dep_type) -> dict[str, Any]:
        _no_store(response)
        _require_enabled()
        if not is_uuid7(session_id):
            raise HTTPException(404)
        tenant_id, user_id, _ = _scope_ids(s)
        snap = await lookup_admission(tenant_id, user_id, session_id)
        if snap is None:
            raise HTTPException(404)
        block_reason = snap.admission_block_reason()
        tabs_payload: list[dict[str, Any]] = []
        active_tab_id = "tab-1"
        mgr = hub.manager
        if mgr is not None and mgr.has_session(session_id):
            with contextlib.suppress(Exception):
                tabs = await mgr.list_tabs(session_id)
                tabs_payload = [
                    {
                        "tabId": t.tab_id,
                        "title": t.title,
                        "safeOrigin": t.safe_origin,
                        "active": t.active,
                        "pageGeneration": t.page_generation,
                    }
                    for t in tabs
                ]
                for t in tabs:
                    if t.active:
                        active_tab_id = t.tab_id
                        break
        elif block_reason is None:
            block_reason = "BROWSER_WORKER_OBSERVE_UNWIRED"
        return {
            "schemaVersion": "1.0",
            "sessionId": snap.session_id,
            "taskId": snap.task_id,
            "runId": snap.run_id,
            "observationAvailable": block_reason is None and mgr is not None and mgr.has_session(session_id),
            "blockReason": block_reason,
            "state": snap.state,
            "mode": snap.mode,
            "sessionGeneration": snap.session_generation,
            "tabs": tabs_payload,
            "activeTabId": active_tab_id,
            "supportedTransports": [_OBSERVE_SUBPROTOCOL],
            "observeOnly": True,
        }

    @router.post("/v1/browser/sessions/{session_id}/observations", status_code=201)
    async def create_observation(
        session_id: str,
        request: Request,
        response: Response,
        s: scope_dep_type,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        _no_store(response)
        _require_enabled()
        if not is_uuid7(session_id):
            raise HTTPException(404)
        raw_body = await request.body()
        if len(raw_body) > 16 * 1024:
            raise HTTPException(413, detail={"error": "BODY_TOO_LARGE"})
        parsed_body: dict[str, Any] = {}
        if raw_body:
            try:
                loaded = json.loads(raw_body)
            except ValueError:
                raise HTTPException(422, detail={"error": "INVALID_JSON"}) from None
            if not isinstance(loaded, dict):
                raise HTTPException(422, detail={"error": "INVALID_REQUEST"})
            parsed_body = loaded
        req_model = CreateObservationRequest.model_validate(parsed_body)

        tenant_id, user_id, _ = _scope_ids(s)
        snap = await lookup_admission(tenant_id, user_id, session_id)
        if snap is None:
            raise HTTPException(404)
        block_reason = snap.admission_block_reason()
        if block_reason is not None:
            raise HTTPException(409, detail={"error": "OBSERVATION_ADMISSION_CONFLICT", "reason": block_reason})

        mgr = _require_manager()
        if not mgr.has_session(session_id):
            raise HTTPException(503, detail={"error": "LIVE_PRODUCER_UNAVAILABLE"})

        tabs = await mgr.list_tabs(session_id)
        if not tabs:
            raise HTTPException(503, detail={"error": "LIVE_PRODUCER_UNAVAILABLE"})
        target_tab = next(
            (t for t in tabs if (req_model.tab_id is None and t.active) or t.tab_id == req_model.tab_id), None
        )
        if target_tab is None:
            raise HTTPException(404, detail={"error": "TAB_NOT_FOUND"})
        if req_model.tab_id is not None and not target_tab.active:
            target_tab = await mgr.select_tab(session_id, req_model.tab_id)

        rev_counter = mgr.revocation_counter_for(session_id)
        if rev_counter is None:
            raise HTTPException(503, detail={"error": "LIVE_PRODUCER_UNAVAILABLE"})

        chosen_fps = min(float(req_model.fps or mgr.config.fps), mgr.config.max_fps)
        chosen_fmt: Literal["jpeg", "webp"] = req_model.format or mgr.config.image_format
        payload_sha = sha256_hex(canonical_json(parsed_body))

        if idempotency_key:
            if len(idempotency_key) > 128:
                raise HTTPException(400, detail={"error": "INVALID_IDEMPOTENCY_KEY"})
            existing = hub.tickets.lookup_idempotency(tenant_id, user_id, session_id, idempotency_key, payload_sha)
            if existing is not None:
                rotated = hub.tickets.rotate_ticket(existing)
                return {
                    "schemaVersion": "1.0",
                    "subscriptionId": existing.subscription_id,
                    "sessionId": session_id,
                    "tabId": existing.tab_id,
                    "sessionGeneration": existing.session_generation,
                    "pageGeneration": existing.page_generation,
                    "transport": "ws_frames",
                    "subprotocol": _OBSERVE_SUBPROTOCOL,
                    "wsPath": f"/v1/browser/sessions/{session_id}/observations/{existing.subscription_id}/frames",
                    "ticket": rotated,
                    "expiresAt": existing.expires_at_iso,
                    "observeOnly": True,
                }

        rec, raw_ticket = hub.tickets.mint(
            snap,
            tab_id=target_tab.tab_id,
            page_generation=target_tab.page_generation,
            revocation_counter=rev_counter,
            fps=chosen_fps,
            image_format=chosen_fmt,
            idem_key=idempotency_key,
            payload_sha=payload_sha,
        )
        try:
            mgr.subscribe(
                session_id,
                rec.subscription_id,
                tab_id=target_tab.tab_id,
                fps=chosen_fps,
                image_format=chosen_fmt,
            )
        except Exception:
            hub.tickets.revoke(rec.subscription_id, reason="SUBSCRIBE_FAILED")
            raise HTTPException(429, detail={"error": "OBSERVATION_CAPACITY_EXCEEDED"}) from None

        return {
            "schemaVersion": "1.0",
            "subscriptionId": rec.subscription_id,
            "sessionId": session_id,
            "tabId": rec.tab_id,
            "sessionGeneration": rec.session_generation,
            "pageGeneration": rec.page_generation,
            "transport": "ws_frames",
            "subprotocol": _OBSERVE_SUBPROTOCOL,
            "wsPath": f"/v1/browser/sessions/{session_id}/observations/{rec.subscription_id}/frames",
            "ticket": raw_ticket,
            "expiresAt": rec.expires_at_iso,
            "observeOnly": True,
        }

    @router.get("/v1/browser/sessions/{session_id}/observations/{subscription_id}")
    async def get_observation_subscription(
        session_id: str,
        subscription_id: str,
        response: Response,
        s: scope_dep_type,
    ) -> dict[str, Any]:
        _no_store(response)
        _require_enabled()
        if not is_uuid7(session_id) or not is_uuid7(subscription_id):
            raise HTTPException(404)
        tenant_id, user_id, _ = _scope_ids(s)
        rec = hub.tickets.get_for_owner(subscription_id, tenant_id, user_id)
        if rec is None or rec.session_id != session_id:
            raise HTTPException(404)
        snap = await lookup_admission(tenant_id, user_id, session_id)
        if snap is None:
            raise HTTPException(404)
        mgr = _require_manager()
        rev_counter = mgr.revocation_counter_for(session_id)
        mismatch = rec.matches_admission(snap, rev_counter)
        viewer = mgr.get_viewer(subscription_id)
        state_str = "ENDED" if mismatch else ("PAUSED" if viewer and viewer.paused else "LIVE")
        return {
            "schemaVersion": "1.0",
            "subscriptionId": rec.subscription_id,
            "sessionId": session_id,
            "tabId": viewer.tab_id if viewer else rec.tab_id,
            "state": state_str,
            "blockReason": mismatch,
            "expiresAt": rec.expires_at_iso,
            "lastFrameAt": viewer.last_frame_at if viewer else None,
            "framesSent": viewer.frames_sent if viewer else 0,
            "framesDropped": viewer.frames_dropped if viewer else 0,
            "bytesSent": viewer.bytes_sent if viewer else 0,
            "observeOnly": True,
        }

    @router.post("/v1/browser/sessions/{session_id}/observations/{subscription_id}/tab")
    async def switch_observation_tab(
        session_id: str,
        subscription_id: str,
        request: Request,
        response: Response,
        s: scope_dep_type,
    ) -> dict[str, Any]:
        _no_store(response)
        _require_enabled()
        if not is_uuid7(session_id) or not is_uuid7(subscription_id):
            raise HTTPException(404)
        raw_body = await request.body()
        try:
            loaded = json.loads(raw_body) if raw_body else {}
        except ValueError:
            raise HTTPException(422, detail={"error": "INVALID_JSON"}) from None
        req_model = SwitchTabRequest.model_validate(loaded)
        tenant_id, user_id, _ = _scope_ids(s)
        rec = hub.tickets.get_for_owner(subscription_id, tenant_id, user_id)
        if rec is None or rec.session_id != session_id:
            raise HTTPException(404)
        snap = await lookup_admission(tenant_id, user_id, session_id)
        if snap is None:
            raise HTTPException(404)
        mgr = _require_manager()
        mismatch = rec.matches_admission(snap, mgr.revocation_counter_for(session_id))
        if mismatch is not None:
            raise HTTPException(409, detail={"error": "OBSERVATION_ADMISSION_CONFLICT", "reason": mismatch})
        tabs = await mgr.list_tabs(session_id)
        if not any(t.tab_id == req_model.tab_id for t in tabs):
            raise HTTPException(404, detail={"error": "TAB_NOT_FOUND"})
        selected = await mgr.select_tab(session_id, req_model.tab_id)
        rec.tab_id = selected.tab_id
        rec.page_generation = selected.page_generation
        return {
            "schemaVersion": "1.0",
            "subscriptionId": subscription_id,
            "sessionId": session_id,
            "tabId": selected.tab_id,
            "safeOrigin": selected.safe_origin,
            "pageGeneration": selected.page_generation,
            "observeOnly": True,
        }

    @router.post("/v1/browser/sessions/{session_id}/observations/{subscription_id}/close")
    async def close_observation(
        session_id: str,
        subscription_id: str,
        response: Response,
        s: scope_dep_type,
    ) -> dict[str, Any]:
        _no_store(response)
        _require_enabled()
        if not is_uuid7(session_id) or not is_uuid7(subscription_id):
            raise HTTPException(404)
        tenant_id, user_id, _ = _scope_ids(s)
        rec = hub.tickets.get_for_owner(subscription_id, tenant_id, user_id)
        if rec is None or rec.session_id != session_id:
            raise HTTPException(404)
        hub.tickets.revoke(subscription_id, reason="VIEWER_CLOSED")
        if hub.manager is not None:
            hub.manager.unsubscribe(subscription_id)
        return {
            "schemaVersion": "1.0",
            "subscriptionId": subscription_id,
            "sessionId": session_id,
            "state": "ENDED",
            "observeOnly": True,
        }

    @router.websocket("/v1/browser/sessions/{session_id}/observations/{subscription_id}/frames")
    async def stream_observation_frames(websocket: WebSocket, session_id: str, subscription_id: str) -> None:
        if not enabled() or hub.manager is None:
            await websocket.close(code=1013, reason="LIVE_OBSERVATION_UNAVAILABLE")
            return
        if not is_uuid7(session_id) or not is_uuid7(subscription_id):
            await websocket.close(code=1008, reason="NOT_FOUND")
            return
        # Never accept tickets or auth tokens in URL query parameters.
        if any(k.lower() in _FORBIDDEN_QUERY_KEYS for k in websocket.query_params):
            await websocket.close(code=1008, reason="QUERY_TOKEN_FORBIDDEN")
            return

        has_session_cookie = bool(websocket.cookies.get("aiagent_session"))
        require_origin = hub.require_ws_origin or has_session_cookie or (profile == "production")
        if not _same_origin_ws(websocket, require_origin=require_origin):
            await websocket.close(code=1008, reason="ORIGIN_MISMATCH")
            return

        raw_ticket, wants_subprotocol = _extract_ws_ticket(websocket)
        if not raw_ticket:
            await websocket.close(code=1008, reason="TICKET_REQUIRED")
            return

        rec = hub.tickets.verify_ws_ticket(session_id, subscription_id, raw_ticket)
        if rec is None:
            await websocket.close(code=1008, reason="TICKET_INVALID")
            return

        # If web session cookie is present, bind WS upgrade to matching authenticated web session.
        if has_session_cookie:
            raw_cookie = websocket.cookies.get("aiagent_session") or ""
            if len(raw_cookie) > 256:
                await websocket.close(code=1008, reason="UNAUTHENTICATED")
                return
            c_hash = sha256_bytes(raw_cookie.encode("utf-8"))
            row = await asyncio.to_thread(get_db().one, "SELECT * FROM agent.resolve_web_session(%s)", (c_hash,))
            if row is None or str(row["tenant_id"]) != rec.tenant_id or str(row["user_id"]) != rec.owner_user_id:
                await websocket.close(code=1008, reason="SESSION_MISMATCH")
                return

        mgr = hub.manager
        snap = await lookup_admission(rec.tenant_id, rec.owner_user_id, session_id)
        if snap is None:
            await websocket.close(code=1008, reason="NOT_FOUND")
            return
        mismatch = rec.matches_admission(snap, mgr.revocation_counter_for(session_id))
        if mismatch is not None:
            await websocket.close(code=1008, reason=mismatch[:100])
            return

        viewer = mgr.get_viewer(subscription_id)
        if viewer is None or viewer.closed:
            await websocket.close(code=1008, reason="SUBSCRIPTION_CLOSED")
            return

        if wants_subprotocol:
            await websocket.accept(subprotocol=_OBSERVE_SUBPROTOCOL)
        else:
            await websocket.accept()

        await websocket.send_json(
            {
                "type": "status",
                "sessionId": session_id,
                "subscriptionId": subscription_id,
                "state": "CONNECTING",
                "tabId": viewer.tab_id,
                "sessionGeneration": rec.session_generation,
                "pageGeneration": rec.page_generation,
                "wipeFrame": False,
                "observeOnly": True,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )

        stop_event = asyncio.Event()
        close_reason = "ENDED"

        async def _reject_input() -> None:
            nonlocal close_reason
            close_reason = "INPUT_FORBIDDEN"
            with contextlib.suppress(Exception):
                await websocket.send_json({"type": "error", "code": "INPUT_FORBIDDEN"})
            with contextlib.suppress(Exception):
                await websocket.close(code=1008, reason="INPUT_FORBIDDEN")
            stop_event.set()

        async def _reader() -> None:
            nonlocal close_reason
            try:
                while not stop_event.is_set():
                    msg = await websocket.receive()
                    msg_type = msg.get("type")
                    if msg_type == "websocket.disconnect":
                        close_reason = "VIEWER_DISCONNECTED"
                        stop_event.set()
                        return
                    if msg.get("bytes") is not None:
                        await _reject_input()
                        return
                    text = msg.get("text")
                    if not isinstance(text, str) or len(text) > 1024:
                        await _reject_input()
                        return
                    try:
                        cmd = json.loads(text)
                    except ValueError:
                        await _reject_input()
                        return
                    if not isinstance(cmd, dict):
                        await _reject_input()
                        return
                    action = cmd.get("type")
                    if action not in _ALLOWED_VIEWER_COMMANDS or set(cmd.keys()) != {"type"}:
                        await _reject_input()
                        return
                    if action == "pause":
                        mgr.pause_viewer(subscription_id)
                        await websocket.send_json(
                            {
                                "type": "status",
                                "sessionId": session_id,
                                "subscriptionId": subscription_id,
                                "state": "PAUSED",
                                "reason": "VIEWER_PAUSED",
                                "tabId": viewer.tab_id,
                                "wipeFrame": False,
                                "timestamp": datetime.now(UTC).isoformat(),
                            }
                        )
                    elif action == "resume":
                        mgr.resume_viewer(subscription_id)
                        await websocket.send_json(
                            {
                                "type": "status",
                                "sessionId": session_id,
                                "subscriptionId": subscription_id,
                                "state": "CONNECTING",
                                "reason": "VIEWER_RESUMED",
                                "tabId": viewer.tab_id,
                                "wipeFrame": False,
                                "timestamp": datetime.now(UTC).isoformat(),
                            }
                        )
                    elif action == "ping":
                        await websocket.send_json({"type": "pong", "ts": datetime.now(UTC).isoformat()})
                    elif action == "close":
                        close_reason = "VIEWER_CLOSED"
                        stop_event.set()
                        return
            except WebSocketDisconnect:
                close_reason = "VIEWER_DISCONNECTED"
                stop_event.set()
            except Exception:
                close_reason = "STREAM_ERROR"
                stop_event.set()

        async def _writer() -> None:
            nonlocal close_reason
            last_auth_check = 0.0
            try:
                while not stop_event.is_set():
                    now_mono = time.monotonic()
                    if now_mono - last_auth_check >= hub.auth_check_interval_s:
                        last_auth_check = now_mono
                        cur_snap = await lookup_admission(rec.tenant_id, rec.owner_user_id, session_id)
                        if cur_snap is None:
                            close_reason = "SESSION_NOT_FOUND"
                            await _send_terminal_and_close("ENDED", close_reason, wipe=True)
                            return
                        cur_mismatch = rec.matches_admission(cur_snap, mgr.revocation_counter_for(session_id))
                        if cur_mismatch is not None:
                            close_reason = cur_mismatch
                            await _send_terminal_and_close("ENDED", cur_mismatch, wipe=True)
                            return

                    evt = await mgr.pop_event(subscription_id, wait_seconds=min(0.25, hub.auth_check_interval_s))
                    if evt is None:
                        if viewer.closed:
                            await asyncio.sleep(0.01)
                        continue
                    if evt.kind == "status":
                        await websocket.send_json(_encode_status_payload(subscription_id, session_id, evt))
                        if evt.state == "ENDED":
                            close_reason = evt.reason or "ENDED"
                            with contextlib.suppress(Exception):
                                await websocket.close(code=1000, reason=close_reason[:100])
                            stop_event.set()
                            return
                        continue

                    # Linearized final pre-send gate: re-verify admission & revocation immediately before sending bytes.
                    cur_snap = await lookup_admission(rec.tenant_id, rec.owner_user_id, session_id)
                    if cur_snap is None:
                        await _send_terminal_and_close("ENDED", "SESSION_NOT_FOUND", wipe=True)
                        return
                    cur_mismatch = rec.matches_admission(cur_snap, mgr.revocation_counter_for(session_id))
                    if cur_mismatch is not None:
                        await _send_terminal_and_close("ENDED", cur_mismatch, wipe=True)
                        return
                    if (
                        evt.frame is None
                        or evt.frame.session_generation != rec.session_generation
                        or evt.frame.tab_id != rec.tab_id
                        or evt.frame.page_generation != rec.page_generation
                        or evt.frame.privacy_state != "ALLOW"
                    ):
                        continue
                    payload = _encode_binary_frame(subscription_id, evt)
                    await websocket.send_bytes(payload)
                    viewer.frames_sent += 1
                    viewer.bytes_sent += len(payload)
                    viewer.last_frame_at = evt.frame.captured_at
            except WebSocketDisconnect:
                stop_event.set()
            except Exception:
                stop_event.set()

        async def _send_terminal_and_close(state_str: str, reason: str, *, wipe: bool) -> None:
            with contextlib.suppress(Exception):
                await websocket.send_json(
                    {
                        "type": "status",
                        "sessionId": session_id,
                        "subscriptionId": subscription_id,
                        "state": state_str,
                        "reason": reason,
                        "tabId": viewer.tab_id,
                        "wipeFrame": wipe,
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                )
            with contextlib.suppress(Exception):
                await websocket.close(code=1008, reason=reason[:100])
            stop_event.set()

        reader_task = asyncio.create_task(_reader())
        writer_task = asyncio.create_task(_writer())
        try:
            await stop_event.wait()
        finally:
            stop_event.set()
            reader_task.cancel()
            writer_task.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.gather(reader_task, writer_task, return_exceptions=True)
            hub.tickets.revoke(subscription_id, reason=close_reason)
            mgr.unsubscribe(subscription_id)

    return router


def build_default_observe_hub(tool_gateway: Any = None, *, profile: str = "production") -> BrowserObserveHub:
    """Resolve LiveObservationManager from an injected ToolGateway browser executor if present."""
    mgr: LiveObservationManager | None = None
    if tool_gateway is not None:
        executors = getattr(tool_gateway, "_executors", None) or getattr(tool_gateway, "executors", None)
        if isinstance(executors, dict):
            for ex in executors.values():
                live_obs = getattr(ex, "live_observer", None)
                if live_obs is not None:
                    mgr = live_obs
                    break
                if hasattr(ex, "attach_live_observer") and hasattr(ex, "_worker"):
                    origins = allowed_observe_origins_from_env()
                    try:
                        mgr = ex.attach_live_observer(
                            allowed_origins=origins,
                            allow_insecure_http=(profile != "production"),
                            producer_config=FrameProducerConfig(),
                        )
                        break
                    except Exception:
                        mgr = None
    return BrowserObserveHub(
        manager=mgr,
        tickets=ObserveTicketRegistry(),
        require_ws_origin=(profile == "production"),
    )


__all__ = [
    "AdmissionLookupFn",
    "BrowserObserveHub",
    "ObserveAdmissionSnapshot",
    "ObserveTicketRecord",
    "ObserveTicketRegistry",
    "PrivacyGate",
    "allowed_observe_origins_from_env",
    "browser_live_observe_enabled",
    "build_browser_observe_router",
    "build_default_observe_hub",
    "pg_admission_lookup",
]
