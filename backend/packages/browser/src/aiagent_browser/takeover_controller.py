"""Strict Observe vs Human Takeover session controller with credential masking and revoke cleanup (BE-28, BE-29)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class ObservationMode(StrEnum):
    NONE = "none"
    OBSERVE = "observe"
    TAKEOVER = "takeover"


class TakeoverError(PermissionError):
    """Raised on unauthorized viewer, origin violation, or agent action during human takeover."""


SENSITIVE_URL_TOKENS: tuple[str, ...] = ("/login", "/signin", "/oauth", "/checkout", "/payment", "/billing", "/2fa")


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
