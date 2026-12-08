"""Deterministic, fail-closed Middleware Lifecycle chain for Agent Runtime (BE-06)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol


class MiddlewarePhase(StrEnum):
    BEFORE_PLAN = "before_plan"
    BEFORE_TOOL = "before_tool"
    AFTER_TOOL = "after_tool"
    BEFORE_VERIFY = "before_verify"
    ON_ERROR = "on_error"
    ON_CANCEL = "on_cancel"


@dataclass(frozen=True)
class MiddlewareDecision:
    allow: bool
    middleware_name: str
    reason: str = ""
    mutations: dict[str, Any] = field(default_factory=dict)


@dataclass
class MiddlewareContext:
    run_id: str
    tenant_id: str
    phase: MiddlewarePhase
    tool_name: str | None = None
    tool_args: dict[str, Any] = field(default_factory=dict)
    tool_result: dict[str, Any] | None = None
    spent_micro_usd: int = 0
    budget_micro_usd: int | None = None
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class RuntimeMiddleware(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def priority(self) -> int: ...

    async def handle(self, ctx: MiddlewareContext) -> MiddlewareDecision: ...


class PolicyGuardMiddleware:
    """Blocks tools outside the allowed tool surface (fail-closed)."""

    def __init__(self, allowed_tools: frozenset[str], *, priority: int = 10) -> None:
        self._allowed_tools = allowed_tools
        self._priority = priority

    @property
    def name(self) -> str:
        return "policy_guard"

    @property
    def priority(self) -> int:
        return self._priority

    async def handle(self, ctx: MiddlewareContext) -> MiddlewareDecision:
        if ctx.phase == MiddlewarePhase.BEFORE_TOOL and (not ctx.tool_name or ctx.tool_name not in self._allowed_tools):
            return MiddlewareDecision(
                allow=False,
                middleware_name=self.name,
                reason=f"tool {ctx.tool_name!r} is not in allowed_tools",
            )
        return MiddlewareDecision(allow=True, middleware_name=self.name)


class BudgetGuardMiddleware:
    """Enforces run-level micro-USD budget ceiling before tool or plan execution."""

    def __init__(self, *, priority: int = 20) -> None:
        self._priority = priority

    @property
    def name(self) -> str:
        return "budget_guard"

    @property
    def priority(self) -> int:
        return self._priority

    async def handle(self, ctx: MiddlewareContext) -> MiddlewareDecision:
        if (
            ctx.phase in (MiddlewarePhase.BEFORE_PLAN, MiddlewarePhase.BEFORE_TOOL)
            and ctx.budget_micro_usd is not None
            and ctx.spent_micro_usd >= ctx.budget_micro_usd
        ):
            return MiddlewareDecision(
                allow=False,
                middleware_name=self.name,
                reason=f"budget exhausted ({ctx.spent_micro_usd} >= {ctx.budget_micro_usd})",
            )
        return MiddlewareDecision(allow=True, middleware_name=self.name)


class MiddlewareChain:
    """Executes registered middleware in deterministic priority order, failing closed on error."""

    def __init__(self, middlewares: list[RuntimeMiddleware] | None = None) -> None:
        self._middlewares: list[RuntimeMiddleware] = sorted(middlewares or [], key=lambda m: (m.priority, m.name))
        self.audit_log: list[tuple[MiddlewarePhase, MiddlewareDecision]] = []

    def register(self, middleware: RuntimeMiddleware) -> None:
        self._middlewares.append(middleware)
        self._middlewares.sort(key=lambda m: (m.priority, m.name))

    async def run(self, ctx: MiddlewareContext) -> MiddlewareDecision:
        for mw in self._middlewares:
            try:
                decision = await mw.handle(ctx)
            except Exception as exc:
                denied = MiddlewareDecision(
                    allow=False,
                    middleware_name=mw.name,
                    reason=f"middleware raised error (fail-closed): {exc}",
                )
                self.audit_log.append((ctx.phase, denied))
                return denied
            self.audit_log.append((ctx.phase, decision))
            if not decision.allow:
                return decision
            if decision.mutations:
                ctx.metadata.update(decision.mutations)
        return MiddlewareDecision(allow=True, middleware_name="chain")
