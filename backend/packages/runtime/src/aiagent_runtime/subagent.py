"""Bounded subagent delegation with depth, count, budget, privilege-subset, and cancellation guarantees (BE-02)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class SubagentStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    BUDGET_EXCEEDED = "budget_exceeded"


class DelegationError(RuntimeError):
    """Raised when a delegation violates depth, concurrency, budget, or privilege invariants."""


@dataclass(frozen=True)
class SubagentLimits:
    max_depth: int = 2
    max_concurrent: int = 3
    max_total_subagents: int = 8
    max_micro_usd: int = 500_000


@dataclass(frozen=True)
class SubagentSpec:
    subagent_id: str
    role: str
    objective: str
    allowed_tools: frozenset[str]
    depth: int
    budget_micro_usd: int
    context_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class SubagentResult:
    subagent_id: str
    role: str
    status: SubagentStatus
    output: dict[str, Any] = field(default_factory=dict)
    evidence_ids: tuple[str, ...] = ()
    cost_micro_usd: int = 0
    error: str | None = None


SubagentRunner = Callable[[SubagentSpec], Awaitable[SubagentResult]]


@dataclass
class AggregatedSubagentOutcome:
    results: list[SubagentResult]
    total_cost_micro_usd: int
    all_succeeded: bool
    partial_success: bool
    evidence_ids: tuple[str, ...]


class SubagentCoordinator:
    """Enforces safe bounded delegation and deterministic result aggregation."""

    def __init__(
        self,
        *,
        parent_allowed_tools: frozenset[str],
        limits: SubagentLimits | None = None,
    ) -> None:
        self._parent_allowed_tools = parent_allowed_tools
        self._limits = limits or SubagentLimits()
        self._total_spawned = 0
        self._spent_micro_usd = 0
        self._cancelled = False
        self._active_tasks: set[asyncio.Task[SubagentResult]] = set()
        self._sem = asyncio.Semaphore(self._limits.max_concurrent)

    @property
    def total_spawned(self) -> int:
        return self._total_spawned

    @property
    def spent_micro_usd(self) -> int:
        return self._spent_micro_usd

    def cancel_all(self) -> None:
        self._cancelled = True
        for task in list(self._active_tasks):
            if not task.done():
                task.cancel()

    def _validate_spec(self, spec: SubagentSpec) -> None:
        if self._cancelled:
            raise DelegationError("parent run is cancelled; cannot spawn subagent")
        if spec.depth < 1 or spec.depth > self._limits.max_depth:
            raise DelegationError(f"subagent depth {spec.depth} exceeds max_depth={self._limits.max_depth}")
        if not spec.allowed_tools.issubset(self._parent_allowed_tools):
            extra = sorted(spec.allowed_tools - self._parent_allowed_tools)
            raise DelegationError(f"subagent requested tools outside parent scope: {extra}")
        if self._total_spawned >= self._limits.max_total_subagents:
            raise DelegationError(f"max_total_subagents={self._limits.max_total_subagents} reached")
        if spec.budget_micro_usd < 0:
            raise DelegationError("subagent budget_micro_usd must be >= 0")
        if self._spent_micro_usd + spec.budget_micro_usd > self._limits.max_micro_usd:
            raise DelegationError(
                f"delegation budget {self._spent_micro_usd + spec.budget_micro_usd} exceeds cap {self._limits.max_micro_usd}"
            )

    async def delegate_one(self, spec: SubagentSpec, runner: SubagentRunner) -> SubagentResult:
        self._validate_spec(spec)
        self._total_spawned += 1

        async def _run() -> SubagentResult:
            async with self._sem:
                if self._cancelled:
                    return SubagentResult(
                        subagent_id=spec.subagent_id,
                        role=spec.role,
                        status=SubagentStatus.CANCELLED,
                        error="cancelled before execution",
                    )
                try:
                    res = await runner(spec)
                except asyncio.CancelledError:
                    return SubagentResult(
                        subagent_id=spec.subagent_id,
                        role=spec.role,
                        status=SubagentStatus.CANCELLED,
                        error="cancelled during execution",
                    )
                except Exception as exc:
                    return SubagentResult(
                        subagent_id=spec.subagent_id,
                        role=spec.role,
                        status=SubagentStatus.FAILED,
                        error=str(exc),
                    )
                self._spent_micro_usd += max(0, res.cost_micro_usd)
                if self._spent_micro_usd > self._limits.max_micro_usd:
                    return SubagentResult(
                        subagent_id=spec.subagent_id,
                        role=spec.role,
                        status=SubagentStatus.BUDGET_EXCEEDED,
                        output=res.output,
                        evidence_ids=res.evidence_ids,
                        cost_micro_usd=res.cost_micro_usd,
                        error="delegation budget exceeded",
                    )
                return res

        task: asyncio.Task[SubagentResult] = asyncio.create_task(_run())
        self._active_tasks.add(task)
        try:
            return await task
        finally:
            self._active_tasks.discard(task)

    async def delegate_batch(self, specs: list[SubagentSpec], runner: SubagentRunner) -> AggregatedSubagentOutcome:
        results: list[SubagentResult] = []
        coros = [self.delegate_one(spec, runner) for spec in specs]
        gathered = await asyncio.gather(*coros)
        results.extend(gathered)
        ev: list[str] = []
        for r in results:
            for eid in r.evidence_ids:
                if eid not in ev:
                    ev.append(eid)
        succeeded = [r for r in results if r.status == SubagentStatus.COMPLETED]
        return AggregatedSubagentOutcome(
            results=results,
            total_cost_micro_usd=sum(r.cost_micro_usd for r in results),
            all_succeeded=len(succeeded) == len(results) and len(results) > 0,
            partial_success=0 < len(succeeded) < len(results),
            evidence_ids=tuple(ev),
        )
