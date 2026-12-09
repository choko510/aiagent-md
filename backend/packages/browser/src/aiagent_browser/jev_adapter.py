"""Feature-flagged non-authoritative Jev advisory adapter (BE-23)."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ActionProposal:
    proposal_id: str
    action: str
    selector: str
    confidence: float
    rationale: str = ""
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class JevDecision:
    enabled: bool
    accepted_proposals: tuple[ActionProposal, ...]
    rejected_proposals: tuple[tuple[str, str], ...]
    budget_spent_micro_usd: int


GatewayCheckFn = Callable[[ActionProposal], Awaitable[bool]]


class JevAdvisoryAdapter:
    """Bounded, non-authoritative Jev proposal adapter; never owns BrowserSession or bypasses Gateway."""

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        max_proposals: int = 3,
        max_budget_micro_usd: int = 50_000,
    ) -> None:
        self._enabled = enabled if enabled is not None else os.environ.get("AIAGENT_JEV_ADAPTER_ENABLED", "0") == "1"
        self._max_proposals = max_proposals
        self._max_budget = max_budget_micro_usd

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def filter_proposals(
        self,
        *,
        proposals: list[ActionProposal],
        estimated_cost_micro_usd: int,
        gateway_authorize: GatewayCheckFn,
    ) -> JevDecision:
        if not self._enabled:
            return JevDecision(
                enabled=False,
                accepted_proposals=(),
                rejected_proposals=tuple((p.proposal_id, "jev_adapter_disabled") for p in proposals),
                budget_spent_micro_usd=0,
            )
        if estimated_cost_micro_usd > self._max_budget:
            return JevDecision(
                enabled=True,
                accepted_proposals=(),
                rejected_proposals=tuple((p.proposal_id, "jev_budget_exceeded") for p in proposals),
                budget_spent_micro_usd=0,
            )

        accepted: list[ActionProposal] = []
        rejected: list[tuple[str, str]] = []
        for prop in proposals[: self._max_proposals]:
            if await gateway_authorize(prop):
                accepted.append(prop)
            else:
                rejected.append((prop.proposal_id, "gateway_denied"))
        for extra in proposals[self._max_proposals :]:
            rejected.append((extra.proposal_id, "exceeded_max_proposals"))

        return JevDecision(
            enabled=True,
            accepted_proposals=tuple(accepted),
            rejected_proposals=tuple(rejected),
            budget_spent_micro_usd=max(0, estimated_cost_micro_usd),
        )
