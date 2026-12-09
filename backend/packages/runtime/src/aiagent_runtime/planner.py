"""Goal constraint representation, DAG planning, replanning, loop guards, and control state (BE-01)."""

from __future__ import annotations

import hashlib
import json
from collections import deque
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class StepStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


class RunControlStatus(StrEnum):
    RUNNING = "running"
    PAUSED = "paused"
    CANCELLED = "cancelled"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"


class PlanValidationError(ValueError):
    """Raised when a plan violates DAG, dependency, or constraint invariants."""


@dataclass(frozen=True)
class GoalSpec:
    """Explicit, immutable representation of a task goal and its hard constraints."""

    goal_id: str
    objective: str
    constraints: tuple[str, ...] = ()
    acceptance_criteria: tuple[str, ...] = ()
    forbidden_tools: frozenset[str] = frozenset()
    max_steps: int = 32
    max_replans: int = 3
    max_micro_usd: int | None = None
    max_identical_actions: int = 3

    def __post_init__(self) -> None:
        if not self.goal_id.strip():
            raise PlanValidationError("goal_id must be non-empty")
        if not self.objective.strip():
            raise PlanValidationError("objective must be non-empty")
        if self.max_steps < 1:
            raise PlanValidationError("max_steps must be >= 1")
        if self.max_replans < 0:
            raise PlanValidationError("max_replans must be >= 0")
        if self.max_identical_actions < 1:
            raise PlanValidationError("max_identical_actions must be >= 1")


@dataclass
class PlanStep:
    """Single bounded step inside an execution DAG."""

    step_id: str
    description: str
    tool_name: str | None = None
    depends_on: tuple[str, ...] = ()
    required: bool = True
    status: StepStatus = StepStatus.PENDING
    output_summary: str | None = None
    evidence_ids: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass
class ExplorationLoopGuard:
    """Detects and blocks repetitive, non-productive exploration loops."""

    max_repeats: int = 3
    _counts: dict[str, int] = field(default_factory=dict)

    def fingerprint(self, tool_name: str, args: dict[str, Any]) -> str:
        payload = json.dumps({"tool": tool_name, "args": args}, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]

    def record_and_check(self, tool_name: str, args: dict[str, Any]) -> bool:
        """Record an action and return True if allowed, False if loop limit exceeded."""
        fp = self.fingerprint(tool_name, args)
        count = self._counts.get(fp, 0) + 1
        self._counts[fp] = count
        return count <= self.max_repeats

    def count_of(self, tool_name: str, args: dict[str, Any]) -> int:
        return self._counts.get(self.fingerprint(tool_name, args), 0)


@dataclass
class ExecutionPlan:
    """Validated DAG execution plan with mid-run replanning and control state."""

    goal: GoalSpec
    steps: dict[str, PlanStep]
    revision: int = 1
    replan_count: int = 0
    control_status: RunControlStatus = RunControlStatus.RUNNING
    steer_notes: list[str] = field(default_factory=list)
    loop_guard: ExplorationLoopGuard = field(init=False)

    def __post_init__(self) -> None:
        self.loop_guard = ExplorationLoopGuard(max_repeats=self.goal.max_identical_actions)
        self.validate()

    def validate(self) -> None:
        if len(self.steps) > self.goal.max_steps:
            raise PlanValidationError(f"plan has {len(self.steps)} steps exceeding max_steps={self.goal.max_steps}")
        for sid, step in self.steps.items():
            if step.step_id != sid:
                raise PlanValidationError(f"step key {sid!r} does not match step_id {step.step_id!r}")
            if step.tool_name and step.tool_name in self.goal.forbidden_tools:
                raise PlanValidationError(f"step {sid!r} references forbidden tool {step.tool_name!r}")
            for dep in step.depends_on:
                if dep not in self.steps:
                    raise PlanValidationError(f"step {sid!r} depends on unknown step {dep!r}")
                if dep == sid:
                    raise PlanValidationError(f"step {sid!r} cannot depend on itself")
        # Kahn topological cycle check
        in_deg: dict[str, int] = {sid: 0 for sid in self.steps}
        adj: dict[str, list[str]] = {sid: [] for sid in self.steps}
        for sid, step in self.steps.items():
            for dep in step.depends_on:
                adj[dep].append(sid)
                in_deg[sid] += 1
        q = deque(sid for sid, deg in in_deg.items() if deg == 0)
        visited = 0
        while q:
            cur = q.popleft()
            visited += 1
            for nxt in adj[cur]:
                in_deg[nxt] -= 1
                if in_deg[nxt] == 0:
                    q.append(nxt)
        if visited != len(self.steps):
            raise PlanValidationError("plan dependency graph contains a cycle")

    def ready_steps(self) -> list[PlanStep]:
        if self.control_status != RunControlStatus.RUNNING:
            return []
        ready: list[PlanStep] = []
        for step in self.steps.values():
            if step.status != StepStatus.PENDING:
                continue
            if all(self.steps[d].status == StepStatus.COMPLETED for d in step.depends_on):
                ready.append(step)
        return ready

    def mark_running(self, step_id: str) -> None:
        if self.control_status != RunControlStatus.RUNNING:
            raise PlanValidationError(f"cannot start step while control_status={self.control_status}")
        step = self.steps[step_id]
        if step.status != StepStatus.PENDING:
            raise PlanValidationError(f"step {step_id!r} is {step.status}, expected pending")
        step.status = StepStatus.RUNNING

    def mark_completed(self, step_id: str, *, summary: str = "", evidence_ids: list[str] | None = None) -> None:
        step = self.steps[step_id]
        step.status = StepStatus.COMPLETED
        step.output_summary = summary
        if evidence_ids:
            step.evidence_ids.extend(evidence_ids)

    def mark_failed(self, step_id: str, error: str) -> None:
        step = self.steps[step_id]
        step.status = StepStatus.FAILED
        step.error = error

    def pause(self) -> None:
        if self.control_status == RunControlStatus.RUNNING:
            self.control_status = RunControlStatus.PAUSED

    def resume(self) -> None:
        if self.control_status == RunControlStatus.PAUSED:
            self.control_status = RunControlStatus.RUNNING

    def cancel(self) -> None:
        self.control_status = RunControlStatus.CANCELLED
        for step in self.steps.values():
            if step.status in (StepStatus.PENDING, StepStatus.RUNNING):
                step.status = StepStatus.CANCELLED

    def steer(self, instruction: str) -> None:
        if self.control_status in (RunControlStatus.CANCELLED, RunControlStatus.COMPLETED):
            raise PlanValidationError(f"cannot steer plan in terminal status {self.control_status}")
        cleaned = instruction.strip()
        if cleaned:
            self.steer_notes.append(cleaned)

    def replan(self, new_pending_steps: list[PlanStep]) -> None:
        """Replace remaining pending/failed steps while preserving completed history."""
        if self.control_status == RunControlStatus.CANCELLED:
            raise PlanValidationError("cannot replan a cancelled execution")
        if self.replan_count >= self.goal.max_replans:
            raise PlanValidationError(f"replan limit reached ({self.goal.max_replans})")
        preserved = {
            sid: st for sid, st in self.steps.items() if st.status in (StepStatus.COMPLETED, StepStatus.RUNNING)
        }
        merged = dict(preserved)
        for st in new_pending_steps:
            if st.step_id in preserved:
                raise PlanValidationError(f"cannot overwrite completed/running step {st.step_id!r}")
            merged[st.step_id] = st
        prev_steps = self.steps
        self.steps = merged
        try:
            self.validate()
        except Exception:
            self.steps = prev_steps
            raise
        self.replan_count += 1
        self.revision += 1

    def completion_outcome(self) -> RunControlStatus:
        """Distinguish full completion, partial completion, failure, and cancellation."""
        if self.control_status == RunControlStatus.CANCELLED:
            return RunControlStatus.CANCELLED
        required = [s for s in self.steps.values() if s.required]
        optional = [s for s in self.steps.values() if not s.required]
        if required and all(s.status == StepStatus.COMPLETED for s in required):
            if any(s.status == StepStatus.FAILED for s in optional):
                return RunControlStatus.PARTIAL
            return RunControlStatus.COMPLETED
        if any(s.status == StepStatus.COMPLETED for s in self.steps.values()) and all(
            s.status in (StepStatus.COMPLETED, StepStatus.FAILED, StepStatus.SKIPPED, StepStatus.CANCELLED)
            for s in self.steps.values()
        ):
            return (
                RunControlStatus.PARTIAL
                if any(s.status == StepStatus.FAILED for s in required)
                else RunControlStatus.COMPLETED
            )
        if any(s.status == StepStatus.FAILED for s in required):
            return RunControlStatus.FAILED
        return self.control_status
