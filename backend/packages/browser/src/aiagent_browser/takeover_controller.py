"""Strict Observe vs Human Takeover session controller, One-time Handoff Tickets & Exclusive Control Lease (R10).

Implements:
- Legacy `BrowserSessionControl` (BE-28, BE-29) for session-level observe/takeover transitions.
- `TakeoverHandoffManager` (SPEC-GAP-0038, HND-003, HND-007, HND-008, HND-017..023):
  - Cryptographically random one-time handoff tickets (`secrets.token_urlsafe(32)`), stored ONLY as SHA-256 hash,
    strictly bound to `(tenant_id, owner_id, workspace_id, session_id)`, short TTL (default 120s, max 300s),
    single-use (`TICKET_REPLAYED`), explicit revocation (`TICKET_REVOKED`), expiration (`TICKET_EXPIRED`),
    and cross-tenant/cross-owner rejection (`TICKET_OWNER_MISMATCH`).
  - Exclusive control lease: pauses Agent (`AGENT_PAUSED_FOR_TAKEOVER`), rejects concurrent takeovers
    (`CONCURRENT_TAKEOVER_DENIED`), forwards bounded human input events (`click`, `type`, `key`, `scroll`,
    `navigate`, `submit`) without exposing credentials/cookies to LLM or audit logs, and cleanly hands back control.
  - Explicit CapSolver fail-closed policy (`CAPSOLVER_DISABLED_BY_POLICY`): routes detected CAPTCHA/login
    challenges to manual human takeover (`NEEDS_LOGIN` / `CAPTCHA_CHALLENGE`) without automatic bypass.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal
from urllib.parse import urlsplit

CAPSOLVER_POLICY_REASON = "CAPSOLVER_DISABLED_BY_POLICY"
TAKEOVER_AUDIENCE = "browser-takeover"
ALLOWED_TAKEOVER_INPUT_KINDS: frozenset[str] = frozenset({"click", "type", "key", "scroll", "navigate", "submit"})

_SENSITIVE_AUDIT_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "pass",
        "pwd",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "cookie",
        "cookies",
        "set-cookie",
        "set_cookie",
        "authorization",
        "auth",
        "otp",
        "totp",
        "mfa",
        "pin",
        "cvv",
        "cvc",
        "text",
        "ticket",
        "raw_ticket",
        "storage_state",
        "storagestate",
        "credential",
        "credentials",
    }
)

_SENSITIVE_VALUE_RE = re.compile(
    r"(?:bearer\s+\S+|cookie\s*[:=]\s*\S+|set-cookie\s*[:=]\s*\S+|password\s*[:=]\s*\S+|sessionid\s*=\s*\S+)",
    re.IGNORECASE,
)


class ObservationMode(StrEnum):
    NONE = "none"
    OBSERVE = "observe"
    TAKEOVER = "takeover"


class TakeoverError(PermissionError):
    """Raised on unauthorized viewer, origin violation, ticket failure, or agent action during human takeover."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code: str = code or message


SENSITIVE_URL_TOKENS: tuple[str, ...] = ("/login", "/signin", "/oauth", "/checkout", "/payment", "/billing", "/2fa")


def evaluate_capsolver_policy(*, origin: str | None = None, challenge_kind: str = "captcha") -> tuple[bool, str]:
    """Fail-closed CapSolver policy (HND-017..023).

    CapSolver is explicitly kept DISABLED by safety/ToS policy; all CAPTCHA and login challenges
    must route to manual human takeover (`NEEDS_LOGIN` / `CAPTCHA_CHALLENGE`) or safe stop.
    """
    del origin, challenge_kind
    return False, CAPSOLVER_POLICY_REASON


@dataclass(frozen=True, slots=True)
class ChallengeRouteDecision:
    """Routing decision for detected login/2FA/CAPTCHA challenges."""

    challenge_kind: Literal["login", "two_factor", "captcha", "access_denied"]
    route: Literal["HUMAN_TAKEOVER"]
    takeover_reason: Literal["NEEDS_LOGIN", "CAPTCHA_CHALLENGE"]
    capsolver_allowed: bool = False
    capsolver_reason: str = CAPSOLVER_POLICY_REASON


def classify_challenge_route(
    challenge_kind: Literal["login", "two_factor", "captcha", "access_denied"],
    *,
    origin: str | None = None,
) -> ChallengeRouteDecision:
    """Deterministically route detected challenges to manual Human Takeover (never auto-bypass)."""
    allowed, policy_reason = evaluate_capsolver_policy(origin=origin, challenge_kind=challenge_kind)
    takeover_reason: Literal["NEEDS_LOGIN", "CAPTCHA_CHALLENGE"] = (
        "CAPTCHA_CHALLENGE" if challenge_kind == "captcha" else "NEEDS_LOGIN"
    )
    return ChallengeRouteDecision(
        challenge_kind=challenge_kind,
        route="HUMAN_TAKEOVER",
        takeover_reason=takeover_reason,
        capsolver_allowed=allowed,
        capsolver_reason=policy_reason,
    )


def _hash_takeover_ticket(raw_ticket: str) -> str:
    return hashlib.sha256(raw_ticket.encode("utf-8")).hexdigest()


def _now_iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts, tz=UTC).isoformat()


def _sanitize_url_for_audit(raw_url: str | None) -> str | None:
    if not raw_url or not isinstance(raw_url, str):
        return None
    try:
        parts = urlsplit(raw_url.strip())
    except ValueError:
        return "[REDACTED_URL]"
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return "[REDACTED_URL]"
    default_port = 443 if scheme == "https" else 80
    try:
        port = parts.port
    except ValueError:
        return "[REDACTED_URL]"
    host_part = f"{host}:{port}" if port is not None and port != default_port else host
    # Strip userinfo, query string, and fragment to prevent token/credential leakage.
    return f"{scheme}://{host_part}{parts.path or '/'}"


def scrub_takeover_audit_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively scrub credentials, cookies, tokens, typed text, and raw tickets from audit/API dicts."""
    cleaned: dict[str, Any] = {}
    for key, val in payload.items():
        low_key = str(key).strip().lower()
        if low_key in _SENSITIVE_AUDIT_KEYS or any(
            tok in low_key for tok in ("password", "passwd", "secret", "cookie", "token", "otp", "credential")
        ):
            cleaned[str(key)] = "[REDACTED]"
            continue
        if isinstance(val, Mapping):
            cleaned[str(key)] = scrub_takeover_audit_payload(val)
        elif isinstance(val, str):
            if _SENSITIVE_VALUE_RE.search(val):
                cleaned[str(key)] = "[REDACTED]"
            else:
                cleaned[str(key)] = val
        elif isinstance(val, (list, tuple)):
            out_list: list[Any] = []
            for item in val:
                if isinstance(item, Mapping):
                    out_list.append(scrub_takeover_audit_payload(item))
                elif isinstance(item, str) and _SENSITIVE_VALUE_RE.search(item):
                    out_list.append("[REDACTED]")
                else:
                    out_list.append(item)
            cleaned[str(key)] = out_list
        else:
            cleaned[str(key)] = val
    return cleaned


@dataclass(frozen=True, slots=True)
class TakeoverInputEvent:
    """Single bounded human input event forwarded during an exclusive Takeover lease."""

    kind: Literal["click", "type", "key", "scroll", "navigate", "submit"]
    x: float | None = None
    y: float | None = None
    selector: str | None = None
    text: str | None = None
    key: str | None = None
    delta_x: int | None = None
    delta_y: int | None = None
    url: str | None = None
    sensitive: bool = False

    def to_safe_audit_dict(self) -> dict[str, Any]:
        """Return strictly redacted metadata for audit logs (never includes typed text or credentials)."""
        detail: dict[str, Any] = {
            "kind": self.kind,
            "sensitive": bool(self.sensitive or self.text is not None),
        }
        if self.x is not None:
            detail["x"] = float(self.x)
        if self.y is not None:
            detail["y"] = float(self.y)
        if self.selector is not None:
            detail["selector"] = self.selector[:128]
        if self.text is not None:
            detail["textMasked"] = True
            detail["charCount"] = len(self.text)
        if self.key is not None:
            is_single_char = len(self.key) == 1
            detail["key"] = "[REDACTED]" if (self.sensitive or is_single_char) else self.key[:32]
        if self.delta_x is not None:
            detail["deltaX"] = int(self.delta_x)
        if self.delta_y is not None:
            detail["deltaY"] = int(self.delta_y)
        if self.url is not None:
            detail["safeUrl"] = _sanitize_url_for_audit(self.url)
        return detail


@dataclass(slots=True)
class TakeoverTicketRecord:
    """Server-side one-time handoff ticket metadata (stores SHA-256 hash ONLY, never plaintext ticket)."""

    ticket_id: str
    ticket_hash: str
    tenant_id: str
    owner_id: str
    workspace_id: str
    session_id: str
    audience: str
    reason: str
    issued_at: float
    expires_at: float
    consumed: bool = False
    consumed_at: float | None = None
    revoked: bool = False
    revoked_at: float | None = None
    revoked_reason: str | None = None

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "ticketId": self.ticket_id,
            "tenantId": self.tenant_id,
            "ownerId": self.owner_id,
            "workspaceId": self.workspace_id,
            "sessionId": self.session_id,
            "audience": self.audience,
            "reason": self.reason,
            "issuedAt": _now_iso(self.issued_at),
            "expiresAt": _now_iso(self.expires_at),
            "consumed": self.consumed,
            "revoked": self.revoked,
        }


@dataclass(slots=True)
class TakeoverLease:
    """Exclusive human control lease that pauses Agent execution until handback or revocation."""

    lease_id: str
    ticket_id: str
    tenant_id: str
    owner_id: str
    workspace_id: str
    session_id: str
    reason: str
    acquired_at: float
    expires_at: float
    agent_paused: bool = True
    active: bool = True
    input_count: int = 0
    generation: int = 1
    storage_state_attached: bool = False

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "leaseId": self.lease_id,
            "ticketId": self.ticket_id,
            "sessionId": self.session_id,
            "reason": self.reason,
            "acquiredAt": _now_iso(self.acquired_at),
            "expiresAt": _now_iso(self.expires_at),
            "agentPaused": self.agent_paused,
            "active": self.active,
            "inputCount": self.input_count,
            "generation": self.generation,
            "storageStateAttached": self.storage_state_attached,
        }


@dataclass(frozen=True, slots=True)
class TakeoverAuditEvent:
    """Credential-free audit record for Human Takeover & Login Handoff lifecycle."""

    event_type: str
    session_id: str
    tenant_id: str
    owner_id: str
    workspace_id: str
    timestamp: str
    detail: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "eventType": self.event_type,
            "sessionId": self.session_id,
            "tenantId": self.tenant_id,
            "ownerId": self.owner_id,
            "workspaceId": self.workspace_id,
            "timestamp": self.timestamp,
            "detail": dict(self.detail),
        }


class TakeoverHandoffManager:
    """Cryptographically sound One-time Handoff Ticket & Exclusive Control Lease manager (R10)."""

    def __init__(
        self,
        *,
        default_ticket_ttl_s: int = 120,
        max_ticket_ttl_s: int = 300,
        default_lease_ttl_s: int = 1800,
        max_inputs_per_lease: int = 500,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not (1 <= default_ticket_ttl_s <= max_ticket_ttl_s <= 300):
            raise ValueError("ticket TTL must satisfy 1 <= default_ticket_ttl_s <= max_ticket_ttl_s <= 300")
        if default_lease_ttl_s <= 0:
            raise ValueError("default_lease_ttl_s must be positive")
        if max_inputs_per_lease <= 0:
            raise ValueError("max_inputs_per_lease must be positive")
        self._default_ticket_ttl_s = default_ticket_ttl_s
        self._max_ticket_ttl_s = max_ticket_ttl_s
        self._default_lease_ttl_s = default_lease_ttl_s
        self._max_inputs_per_lease = max_inputs_per_lease
        self._clock: Callable[[], float] = clock or time.time
        self._lock = threading.RLock()
        self._tickets_by_id: dict[str, TakeoverTicketRecord] = {}
        self._active_leases: dict[str, TakeoverLease] = {}
        self._session_generations: dict[str, int] = {}
        self._audit: list[TakeoverAuditEvent] = []

    def _record_audit(
        self,
        *,
        event_type: str,
        session_id: str,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        now = self._clock()
        self._audit.append(
            TakeoverAuditEvent(
                event_type=event_type,
                session_id=session_id,
                tenant_id=tenant_id,
                owner_id=owner_id,
                workspace_id=workspace_id,
                timestamp=_now_iso(now),
                detail=scrub_takeover_audit_payload(detail or {}),
            )
        )

    def _expire_stale_lease_locked(self, session_id: str) -> TakeoverLease | None:
        lease = self._active_leases.get(session_id)
        if lease is None:
            return None
        if not lease.active or self._clock() >= lease.expires_at:
            lease.active = False
            lease.agent_paused = False
            self._active_leases.pop(session_id, None)
            self._record_audit(
                event_type="lease_expired",
                session_id=lease.session_id,
                tenant_id=lease.tenant_id,
                owner_id=lease.owner_id,
                workspace_id=lease.workspace_id,
                detail={"leaseId": lease.lease_id},
            )
            return None
        return lease

    def issue_ticket(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        session_id: str,
        reason: str = "NEEDS_LOGIN",
        ttl_seconds: int | None = None,
    ) -> tuple[TakeoverTicketRecord, str]:
        """Issue a cryptographically random one-time handoff ticket stored only as SHA-256 hash."""
        if not all(isinstance(v, str) and v.strip() for v in (tenant_id, owner_id, workspace_id, session_id)):
            raise TakeoverError("INVALID_TICKET_SCOPE", code="INVALID_TICKET_SCOPE")
        eff_ttl = self._default_ticket_ttl_s if ttl_seconds is None else int(ttl_seconds)
        if eff_ttl <= 0 or eff_ttl > self._max_ticket_ttl_s:
            raise TakeoverError("INVALID_TICKET_TTL", code="INVALID_TICKET_TTL")

        raw_ticket = secrets.token_urlsafe(32)
        ticket_hash = _hash_takeover_ticket(raw_ticket)
        ticket_id = f"tk_{secrets.token_hex(12)}"
        clean_reason = (reason.strip() or "NEEDS_LOGIN")[:64]

        with self._lock:
            now = self._clock()
            rec = TakeoverTicketRecord(
                ticket_id=ticket_id,
                ticket_hash=ticket_hash,
                tenant_id=tenant_id,
                owner_id=owner_id,
                workspace_id=workspace_id,
                session_id=session_id,
                audience=TAKEOVER_AUDIENCE,
                reason=clean_reason,
                issued_at=now,
                expires_at=now + eff_ttl,
            )
            self._tickets_by_id[ticket_id] = rec
            self._record_audit(
                event_type="ticket_issued",
                session_id=session_id,
                tenant_id=tenant_id,
                owner_id=owner_id,
                workspace_id=workspace_id,
                detail={"ticketId": ticket_id, "reason": clean_reason, "ttlSeconds": eff_ttl},
            )
            return rec, raw_ticket

    def redeem_ticket(
        self,
        *,
        raw_ticket: str,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        session_id: str,
        lease_ttl_seconds: int | None = None,
    ) -> TakeoverLease:
        """Atomically verify and consume a one-time handoff ticket, acquiring an exclusive control lease."""
        if not isinstance(raw_ticket, str) or not raw_ticket.strip():
            raise TakeoverError("TICKET_INVALID", code="TICKET_INVALID")
        cand_hash = _hash_takeover_ticket(raw_ticket.strip())

        with self._lock:
            matched: TakeoverTicketRecord | None = None
            for rec in self._tickets_by_id.values():
                if hmac.compare_digest(rec.ticket_hash, cand_hash):
                    matched = rec
                    break
            if matched is None:
                raise TakeoverError("TICKET_INVALID", code="TICKET_INVALID")

            if (
                matched.tenant_id != tenant_id
                or matched.owner_id != owner_id
                or matched.workspace_id != workspace_id
                or matched.session_id != session_id
            ):
                self._record_audit(
                    event_type="ticket_owner_mismatch",
                    session_id=session_id,
                    tenant_id=tenant_id,
                    owner_id=owner_id,
                    workspace_id=workspace_id,
                    detail={"ticketId": matched.ticket_id},
                )
                raise TakeoverError("TICKET_OWNER_MISMATCH", code="TICKET_OWNER_MISMATCH")

            if matched.revoked:
                raise TakeoverError("TICKET_REVOKED", code="TICKET_REVOKED")
            if matched.consumed:
                self._record_audit(
                    event_type="ticket_replayed",
                    session_id=session_id,
                    tenant_id=tenant_id,
                    owner_id=owner_id,
                    workspace_id=workspace_id,
                    detail={"ticketId": matched.ticket_id},
                )
                raise TakeoverError("TICKET_REPLAYED", code="TICKET_REPLAYED")

            now = self._clock()
            if now >= matched.expires_at:
                raise TakeoverError("TICKET_EXPIRED", code="TICKET_EXPIRED")

            existing_lease = self._expire_stale_lease_locked(session_id)
            if existing_lease is not None:
                self._record_audit(
                    event_type="concurrent_takeover_denied",
                    session_id=session_id,
                    tenant_id=tenant_id,
                    owner_id=owner_id,
                    workspace_id=workspace_id,
                    detail={"ticketId": matched.ticket_id, "activeLeaseId": existing_lease.lease_id},
                )
                raise TakeoverError("CONCURRENT_TAKEOVER_DENIED", code="CONCURRENT_TAKEOVER_DENIED")

            matched.consumed = True
            matched.consumed_at = now
            eff_lease_ttl = self._default_lease_ttl_s if lease_ttl_seconds is None else max(1, int(lease_ttl_seconds))
            next_gen = self._session_generations.get(session_id, 0) + 1
            self._session_generations[session_id] = next_gen
            lease = TakeoverLease(
                lease_id=f"lease_{secrets.token_hex(12)}",
                ticket_id=matched.ticket_id,
                tenant_id=tenant_id,
                owner_id=owner_id,
                workspace_id=workspace_id,
                session_id=session_id,
                reason=matched.reason,
                acquired_at=now,
                expires_at=now + eff_lease_ttl,
                agent_paused=True,
                active=True,
                generation=next_gen,
            )
            self._active_leases[session_id] = lease
            self._record_audit(
                event_type="takeover_acquired",
                session_id=session_id,
                tenant_id=tenant_id,
                owner_id=owner_id,
                workspace_id=workspace_id,
                detail={
                    "ticketId": matched.ticket_id,
                    "leaseId": lease.lease_id,
                    "reason": matched.reason,
                    "generation": next_gen,
                },
            )
            return lease

    def revoke_ticket(self, ticket_id: str, *, reason: str = "REVOKED") -> bool:
        with self._lock:
            rec = self._tickets_by_id.get(ticket_id)
            if rec is None:
                return False
            rec.revoked = True
            rec.revoked_at = self._clock()
            rec.revoked_reason = reason
            self._record_audit(
                event_type="ticket_revoked",
                session_id=rec.session_id,
                tenant_id=rec.tenant_id,
                owner_id=rec.owner_id,
                workspace_id=rec.workspace_id,
                detail={"ticketId": ticket_id, "reason": reason},
            )
            return True

    def revoke_session(self, session_id: str, *, reason: str = "SESSION_REVOKED") -> None:
        with self._lock:
            now = self._clock()
            for rec in self._tickets_by_id.values():
                if rec.session_id == session_id and not rec.revoked:
                    rec.revoked = True
                    rec.revoked_at = now
                    rec.revoked_reason = reason
            lease = self._active_leases.pop(session_id, None)
            if lease is not None:
                lease.active = False
                lease.agent_paused = False
                self._record_audit(
                    event_type="takeover_revoked",
                    session_id=session_id,
                    tenant_id=lease.tenant_id,
                    owner_id=lease.owner_id,
                    workspace_id=lease.workspace_id,
                    detail={"leaseId": lease.lease_id, "reason": reason},
                )

    def get_ticket_record(self, ticket_id: str) -> TakeoverTicketRecord | None:
        with self._lock:
            return self._tickets_by_id.get(ticket_id)

    def get_active_lease(self, session_id: str) -> TakeoverLease | None:
        with self._lock:
            return self._expire_stale_lease_locked(session_id)

    def is_agent_paused(self, session_id: str) -> bool:
        with self._lock:
            lease = self._expire_stale_lease_locked(session_id)
            return lease is not None and lease.agent_paused

    def assert_agent_allowed(self, session_id: str) -> None:
        """Block all Agent actions while an exclusive Human Takeover lease is active."""
        if self.is_agent_paused(session_id):
            raise TakeoverError("AGENT_PAUSED_FOR_TAKEOVER", code="AGENT_PAUSED_FOR_TAKEOVER")

    def forward_human_input(
        self,
        *,
        lease_id: str,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        session_id: str,
        event: TakeoverInputEvent,
        sink: Callable[[str, TakeoverInputEvent], Any] | None = None,
    ) -> dict[str, Any]:
        """Forward a bounded human input event under an active exclusive control lease without leaking secrets."""
        if event.kind not in ALLOWED_TAKEOVER_INPUT_KINDS:
            raise TakeoverError("UNSUPPORTED_INPUT_KIND", code="UNSUPPORTED_INPUT_KIND")
        if event.kind == "navigate" and event.url is not None:
            try:
                scheme = urlsplit(event.url.strip()).scheme.lower()
            except ValueError:
                scheme = ""
            if scheme not in ("http", "https"):
                raise TakeoverError("FORBIDDEN_NAVIGATION_SCHEME", code="FORBIDDEN_NAVIGATION_SCHEME")

        with self._lock:
            lease = self._expire_stale_lease_locked(session_id)
            if lease is None:
                raise TakeoverError("TAKEOVER_LEASE_NOT_ACTIVE", code="TAKEOVER_LEASE_NOT_ACTIVE")
            if lease.lease_id != lease_id:
                raise TakeoverError("TAKEOVER_LEASE_MISMATCH", code="TAKEOVER_LEASE_MISMATCH")
            if lease.tenant_id != tenant_id or lease.owner_id != owner_id or lease.workspace_id != workspace_id:
                raise TakeoverError("TICKET_OWNER_MISMATCH", code="TICKET_OWNER_MISMATCH")
            if lease.input_count >= self._max_inputs_per_lease:
                raise TakeoverError("TAKEOVER_INPUT_LIMIT_EXCEEDED", code="TAKEOVER_INPUT_LIMIT_EXCEEDED")

            if sink is None:
                raise TakeoverError("TAKEOVER_INPUT_SINK_UNAVAILABLE", code="TAKEOVER_INPUT_SINK_UNAVAILABLE")
            sink(session_id, event)
            lease.input_count += 1
            safe_detail = event.to_safe_audit_dict()
            safe_detail["leaseId"] = lease.lease_id
            safe_detail["inputCount"] = lease.input_count
            self._record_audit(
                event_type="human_input_forwarded",
                session_id=session_id,
                tenant_id=tenant_id,
                owner_id=owner_id,
                workspace_id=workspace_id,
                detail=safe_detail,
            )
            return {
                "accepted": True,
                "sessionId": session_id,
                "leaseId": lease.lease_id,
                "kind": event.kind,
                "inputCount": lease.input_count,
                "masked": bool(event.text is not None or event.sensitive),
                "agentPaused": lease.agent_paused,
            }

    def handback(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        session_id: str,
        lease_id: str | None = None,
        storage_state_attached: bool = False,
    ) -> dict[str, Any]:
        """Release exclusive human control lease so the Agent can resume inside the authorized BrowserContext."""
        with self._lock:
            lease = self._expire_stale_lease_locked(session_id)
            if lease is None:
                raise TakeoverError("TAKEOVER_LEASE_NOT_ACTIVE", code="TAKEOVER_LEASE_NOT_ACTIVE")
            if lease_id is not None and lease.lease_id != lease_id:
                raise TakeoverError("TAKEOVER_LEASE_MISMATCH", code="TAKEOVER_LEASE_MISMATCH")
            if lease.tenant_id != tenant_id or lease.owner_id != owner_id or lease.workspace_id != workspace_id:
                raise TakeoverError("TICKET_OWNER_MISMATCH", code="TICKET_OWNER_MISMATCH")

            lease.active = False
            lease.agent_paused = False
            lease.storage_state_attached = bool(storage_state_attached)
            self._active_leases.pop(session_id, None)
            self._record_audit(
                event_type="takeover_handback",
                session_id=session_id,
                tenant_id=tenant_id,
                owner_id=owner_id,
                workspace_id=workspace_id,
                detail={
                    "leaseId": lease.lease_id,
                    "inputCount": lease.input_count,
                    "storageStateAttached": lease.storage_state_attached,
                    "generation": lease.generation,
                },
            )
            return {
                "sessionId": session_id,
                "leaseId": lease.lease_id,
                "agentPaused": False,
                "mode": "AGENT",
                "storageStateAttached": lease.storage_state_attached,
                "generation": lease.generation,
            }

    def status_snapshot(self, session_id: str) -> dict[str, Any]:
        """Return safe, secret-free takeover status for API/UI inspection."""
        with self._lock:
            lease = self._expire_stale_lease_locked(session_id)
            return {
                "sessionId": session_id,
                "agentPaused": bool(lease is not None and lease.agent_paused),
                "mode": "HUMAN" if lease is not None else "AGENT",
                "activeLeaseId": lease.lease_id if lease is not None else None,
                "inputCount": lease.input_count if lease is not None else 0,
                "capsolverEnabled": False,
                "capsolverPolicy": CAPSOLVER_POLICY_REASON,
            }

    def audit_log(self, session_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = self._audit if session_id is None else [e for e in self._audit if e.session_id == session_id]
            return [e.to_dict() for e in items]


@dataclass
class BrowserSessionControl:
    session_id: str
    tenant_id: str
    owner_id: str
    allowed_origins: frozenset[str]
    mode: ObservationMode = ObservationMode.NONE
    active_viewer_id: str | None = None
    agent_paused: bool = False
    revoked: bool = False
    frame_cache_generation: int = 0
    audit_events: list[str] = field(default_factory=list)

    def _check_access(self, *, tenant_id: str, viewer_id: str, origin: str) -> None:
        if self.revoked:
            raise TakeoverError("browser session has been revoked")
        if tenant_id != self.tenant_id or viewer_id != self.owner_id:
            raise TakeoverError("viewer unauthorized for browser session")
        if origin not in self.allowed_origins:
            raise TakeoverError(f"origin {origin!r} not in allowed_origins")

    def start_observe(self, *, tenant_id: str, viewer_id: str, origin: str) -> dict[str, object]:
        self._check_access(tenant_id=tenant_id, viewer_id=viewer_id, origin=origin)
        if self.mode != ObservationMode.TAKEOVER:
            self.mode = ObservationMode.OBSERVE
            self.active_viewer_id = viewer_id
            # Observe-only does NOT pause the agent
            self.agent_paused = False
            self.audit_events.append(f"observe_start:{viewer_id}")
        return self.to_api_projection()

    def start_takeover(self, *, tenant_id: str, viewer_id: str, origin: str) -> dict[str, object]:
        self._check_access(tenant_id=tenant_id, viewer_id=viewer_id, origin=origin)
        self.mode = ObservationMode.TAKEOVER
        self.active_viewer_id = viewer_id
        self.agent_paused = True
        self.frame_cache_generation += 1
        self.audit_events.append(f"takeover_start:{viewer_id}")
        return self.to_api_projection()

    def release_takeover(self, *, tenant_id: str, viewer_id: str, origin: str) -> dict[str, object]:
        self._check_access(tenant_id=tenant_id, viewer_id=viewer_id, origin=origin)
        if self.mode == ObservationMode.TAKEOVER:
            self.mode = ObservationMode.OBSERVE
            self.agent_paused = False
            self.frame_cache_generation += 1
            self.audit_events.append(f"takeover_release:{viewer_id}")
        return self.to_api_projection()

    def revoke_and_disconnect(self, reason: str = "revoked") -> None:
        self.revoked = True
        self.mode = ObservationMode.NONE
        self.active_viewer_id = None
        self.agent_paused = True
        self.frame_cache_generation += 1
        self.audit_events.append(f"revoke:{reason}")

    def assert_agent_may_act(self) -> None:
        if self.revoked:
            raise TakeoverError("agent blocked: session revoked")
        if self.mode == ObservationMode.TAKEOVER or self.agent_paused:
            raise TakeoverError("agent blocked during active human takeover")

    @staticmethod
    def should_mask_frame(current_url: str, *, has_password_input: bool = False) -> bool:
        if has_password_input:
            return True
        low = current_url.lower()
        return any(tok in low for tok in SENSITIVE_URL_TOKENS)

    def to_api_projection(self) -> dict[str, object]:
        return {
            "sessionId": self.session_id,
            "mode": self.mode.value,
            "agentPaused": self.agent_paused,
            "revoked": self.revoked,
            "frameCacheGeneration": self.frame_cache_generation,
        }
