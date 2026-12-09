"""Learned Browser Actions with read-only allowlist, DOM/ARIA fingerprinting, RunFence, Gateway re-auth, and fallback (BE-09)."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

# Hard-blocked mutating / high-risk actions that MUST NEVER be auto-replayed
FORBIDDEN_REPLAY_ACTIONS: frozenset[str] = frozenset(
    {
        "purchase",
        "checkout",
        "book",
        "reserve",
        "post",
        "submit",
        "send",
        "login",
        "authenticate",
        "grant_permission",
        "delete",
        "payment",
    }
)

READ_ONLY_ACTIONS: frozenset[str] = frozenset(
    {"navigate", "scroll", "extract", "wait_selector", "snapshot", "click_filter"}
)


class ReplayStatus(StrEnum):
    REPLAYED = "replayed"
    FALLBACK_DOM_DRIFT = "fallback_dom_drift"
    FALLBACK_STALE = "fallback_stale"
    REJECTED_UNAUTHORIZED = "rejected_unauthorized"
    REJECTED_FENCE = "rejected_fence"
    REJECTED_FORBIDDEN_ACTION = "rejected_forbidden_action"


class RecipeError(ValueError):
    """Raised when attempting to record an unsafe or invalid browser recipe."""


@dataclass(frozen=True)
class DomFingerprint:
    origin: str
    url_pattern: str
    dom_hash: str
    aria_hash: str

    def matches(self, other: DomFingerprint) -> bool:
        return (
            self.origin == other.origin
            and self.url_pattern == other.url_pattern
            and self.dom_hash == other.dom_hash
            and self.aria_hash == other.aria_hash
        )


@dataclass(frozen=True)
class RecordedBrowserStep:
    step_id: str
    action: str
    selector: str
    required_capability: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class BrowserRecipe:
    recipe_id: str
    tenant_id: str
    owner_id: str
    purpose: str
    fingerprint: DomFingerprint
    steps: tuple[RecordedBrowserStep, ...]
    read_only: bool = True
    stale: bool = False
    replays_attempted: int = 0
    replays_succeeded: int = 0
    llm_calls_saved: int = 0


@dataclass(frozen=True)
class RunSessionFence:
    run_id: str
    session_id: str
    tenant_id: str
    owner_id: str
    active: bool = True


@dataclass(frozen=True)
class ReplayOutcome:
    status: ReplayStatus
    outputs: list[dict[str, Any]] = field(default_factory=list)
    llm_calls_saved: int = 0
    elapsed_ms: float = 0.0
    reason: str = ""


StepAuthorizeFn = Callable[[RunSessionFence, RecordedBrowserStep], Awaitable[bool]]
StepExecuteFn = Callable[[RunSessionFence, RecordedBrowserStep], Awaitable[dict[str, Any]]]


class LearnedBrowserActionEngine:
    """Records verified read-only browser recipes and replays them deterministically under strict security checks."""

    def __init__(self) -> None:
        self._recipes: dict[str, BrowserRecipe] = {}

    def record_recipe(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        purpose: str,
        fingerprint: DomFingerprint,
        steps: list[RecordedBrowserStep],
    ) -> BrowserRecipe:
        if not steps:
            raise RecipeError("recipe must contain at least one step")
        for step in steps:
            act = step.action.strip().lower()
            if act in FORBIDDEN_REPLAY_ACTIONS or act not in READ_ONLY_ACTIONS:
                raise RecipeError(f"action {step.action!r} is forbidden for learned browser replay")
        rid = hashlib.sha256(
            f"{tenant_id}|{owner_id}|{fingerprint.origin}|{fingerprint.url_pattern}|{purpose}".encode()
        ).hexdigest()[:16]
        recipe = BrowserRecipe(
            recipe_id=f"brec-{rid}",
            tenant_id=tenant_id,
            owner_id=owner_id,
            purpose=purpose,
            fingerprint=fingerprint,
            steps=tuple(steps),
            read_only=True,
        )
        self._recipes[recipe.recipe_id] = recipe
        return recipe

    async def replay(
        self,
        *,
        recipe_id: str,
        fence: RunSessionFence,
        live_fingerprint: DomFingerprint,
        authorize_step: StepAuthorizeFn,
        execute_step: StepExecuteFn,
    ) -> ReplayOutcome:
        t0 = time.monotonic()
        recipe = self._recipes.get(recipe_id)
        if recipe is None or recipe.stale:
            return ReplayOutcome(status=ReplayStatus.FALLBACK_STALE, reason="recipe missing or marked stale")

        if not fence.active or fence.tenant_id != recipe.tenant_id or fence.owner_id != recipe.owner_id:
            return ReplayOutcome(
                status=ReplayStatus.REJECTED_FENCE,
                reason="RunSessionFence inactive or tenant/owner mismatch",
            )

        if not recipe.fingerprint.matches(live_fingerprint):
            recipe.stale = True
            return ReplayOutcome(
                status=ReplayStatus.FALLBACK_DOM_DRIFT,
                elapsed_ms=(time.monotonic() - t0) * 1000.0,
                reason="DOM/ARIA/origin fingerprint drift detected; recipe invalidated",
            )

        recipe.replays_attempted += 1
        outputs: list[dict[str, Any]] = []
        for step in recipe.steps:
            if step.action.strip().lower() in FORBIDDEN_REPLAY_ACTIONS:
                return ReplayOutcome(
                    status=ReplayStatus.REJECTED_FORBIDDEN_ACTION,
                    reason=f"forbidden action {step.action!r}",
                )
            # Mandatory per-step Gateway re-authorization (never reuses past approvals)
            if not await authorize_step(fence, step):
                return ReplayOutcome(
                    status=ReplayStatus.REJECTED_UNAUTHORIZED,
                    elapsed_ms=(time.monotonic() - t0) * 1000.0,
                    reason=f"gateway denied replay step {step.step_id!r}",
                )
            out = await execute_step(fence, step)
            outputs.append(out)

        saved = len(recipe.steps)
        recipe.replays_succeeded += 1
        recipe.llm_calls_saved += saved
        return ReplayOutcome(
            status=ReplayStatus.REPLAYED,
            outputs=outputs,
            llm_calls_saved=saved,
            elapsed_ms=(time.monotonic() - t0) * 1000.0,
            reason="deterministic read-only replay succeeded",
        )
