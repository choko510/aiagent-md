"""Persistent Goal model and deterministic zero-LLM idle Heartbeat loop (BE-16, BE-17, BE-22)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class GoalState(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    SLEEPING_BUDGET = "sleeping_budget"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class HeartbeatAction(StrEnum):
    NOOP_IDLE = "noop_idle"
    DISPATCH_TASK = "dispatch_task"
    SKIP_DUPLICATE_EVENT = "skip_duplicate_event"
    SKIP_ACTIVE_TASK = "skip_active_task"
    SLEEP_BUDGET_EXHAUSTED = "sleep_budget_exhausted"
    SKIP_STOPPED = "skip_stopped"
    MARK_COMPLETED = "mark_completed"


@dataclass
class PersistentGoal:
    goal_id: str
    tenant_id: str
    objective: str
    constraints: tuple[str, ...] = ()
    budget_micro_usd: int = 1_000_000
    spent_micro_usd: int = 0
    progress: float = 0.0
    next_eval_epoch: float = 0.0
    revision: int = 1
    deadline_epoch: float | None = None
    priority: int = 50
    state: GoalState = GoalState.ACTIVE
    active_task_id: str | None = None
    last_state_fingerprint: str = ""
    dispatched_event_keys: set[str] = field(default_factory=set)
    completed_cycles: int = 0

    def pause(self) -> None:
        if self.state == GoalState.ACTIVE:
            self.state = GoalState.PAUSED

    def resume(self) -> None:
        if self.state in (GoalState.PAUSED, GoalState.SLEEPING_BUDGET):
            self.state = GoalState.ACTIVE

    def cancel(self) -> None:
        self.state = GoalState.CANCELLED
        self.active_task_id = None

    def revise(self, *, objective: str | None = None, budget_micro_usd: int | None = None) -> None:
        if objective is not None:
            self.objective = objective
        if budget_micro_usd is not None:
            self.budget_micro_usd = budget_micro_usd
        self.revision += 1

    def to_snapshot(self) -> dict[str, object]:
        return {
            "goal_id": self.goal_id,
            "tenant_id": self.tenant_id,
            "objective": self.objective,
            "constraints": list(self.constraints),
            "budget_micro_usd": self.budget_micro_usd,
            "spent_micro_usd": self.spent_micro_usd,
            "progress": self.progress,
            "next_eval_epoch": self.next_eval_epoch,
            "revision": self.revision,
            "deadline_epoch": self.deadline_epoch,
            "priority": self.priority,
            "state": self.state.value,
            "active_task_id": self.active_task_id,
            "last_state_fingerprint": self.last_state_fingerprint,
            "dispatched_event_keys": sorted(self.dispatched_event_keys),
            "completed_cycles": self.completed_cycles,
        }

    @classmethod
    def from_snapshot(cls, data: dict[str, object]) -> PersistentGoal:
        raw_constraints = data.get("constraints", [])
        constraints = tuple(str(x) for x in raw_constraints) if isinstance(raw_constraints, list) else ()
        raw_keys = data.get("dispatched_event_keys", [])
        keys = {str(x) for x in raw_keys} if isinstance(raw_keys, list) else set()
        raw_deadline = data.get("deadline_epoch")
        deadline = float(raw_deadline) if isinstance(raw_deadline, (int, float)) else None
        raw_active = data.get("active_task_id")
        return cls(
            goal_id=str(data["goal_id"]),
            tenant_id=str(data["tenant_id"]),
            objective=str(data["objective"]),
            constraints=constraints,
            budget_micro_usd=int(str(data["budget_micro_usd"])),
            spent_micro_usd=int(str(data["spent_micro_usd"])),
            progress=float(str(data["progress"])),
            next_eval_epoch=float(str(data["next_eval_epoch"])),
            revision=int(str(data["revision"])),
            deadline_epoch=deadline,
            priority=int(str(data["priority"])),
            state=GoalState(str(data["state"])),
            active_task_id=str(raw_active) if raw_active is not None else None,
            last_state_fingerprint=str(data.get("last_state_fingerprint", "")),
            dispatched_event_keys=keys,
            completed_cycles=int(str(data.get("completed_cycles", 0))),
        )


@dataclass(frozen=True)
class HeartbeatDecision:
    goal_id: str
    action: HeartbeatAction
    llm_calls: int = 0
    task_id: str | None = None
    reason: str = ""


class DeterministicHeartbeatLoop:
    """Evaluates persistent goals deterministically with 0 LLM calls on idle ticks."""

    def __init__(self) -> None:
        self._leases: dict[str, str] = {}
        self._task_seq = 0

    def acquire_lease(self, goal_id: str, worker_id: str) -> bool:
        holder = self._leases.get(goal_id)
        if holder is not None and holder != worker_id:
            return False
        self._leases[goal_id] = worker_id
        return True

    def release_lease(self, goal_id: str, worker_id: str) -> None:
        if self._leases.get(goal_id) == worker_id:
            del self._leases[goal_id]

    def evaluate_tick(
        self,
        *,
        goal: PersistentGoal,
        worker_id: str,
        now_epoch: float,
        state_fingerprint: str,
        logical_event_key: str | None = None,
        resource_pressure_high: bool = False,
    ) -> HeartbeatDecision:
        if not self.acquire_lease(goal.goal_id, worker_id):
            return HeartbeatDecision(
                goal.goal_id, HeartbeatAction.NOOP_IDLE, llm_calls=0, reason="lease held by another worker"
            )

        if goal.state in (GoalState.PAUSED, GoalState.CANCELLED, GoalState.COMPLETED):
            return HeartbeatDecision(
                goal.goal_id, HeartbeatAction.SKIP_STOPPED, llm_calls=0, reason=f"goal is {goal.state.value}"
            )

        if goal.deadline_epoch is not None and now_epoch >= goal.deadline_epoch:
            goal.state = GoalState.COMPLETED
            return HeartbeatDecision(
                goal.goal_id, HeartbeatAction.MARK_COMPLETED, llm_calls=0, reason="deadline reached"
            )

        if goal.progress >= 1.0:
            goal.state = GoalState.COMPLETED
            return HeartbeatDecision(goal.goal_id, HeartbeatAction.MARK_COMPLETED, llm_calls=0, reason="goal achieved")

        if goal.spent_micro_usd >= goal.budget_micro_usd:
            goal.state = GoalState.SLEEPING_BUDGET
            return HeartbeatDecision(
                goal.goal_id, HeartbeatAction.SLEEP_BUDGET_EXHAUSTED, llm_calls=0, reason="budget exhausted"
            )

        if goal.active_task_id is not None:
            return HeartbeatDecision(
                goal.goal_id, HeartbeatAction.SKIP_ACTIVE_TASK, llm_calls=0, reason="task already running"
            )

        if resource_pressure_high:
            return HeartbeatDecision(
                goal.goal_id, HeartbeatAction.NOOP_IDLE, llm_calls=0, reason="deferred under resource pressure"
            )

        if logical_event_key is not None and logical_event_key in goal.dispatched_event_keys:
            return HeartbeatDecision(
                goal.goal_id, HeartbeatAction.SKIP_DUPLICATE_EVENT, llm_calls=0, reason="duplicate logical event"
            )

        # Deterministic idle check: no material state change and not due -> ZERO LLM calls
        material_change = state_fingerprint != goal.last_state_fingerprint or logical_event_key is not None
        if not material_change and now_epoch < goal.next_eval_epoch:
            return HeartbeatDecision(
                goal.goal_id, HeartbeatAction.NOOP_IDLE, llm_calls=0, reason="idle heartbeat (no change)"
            )

        if not material_change and goal.last_state_fingerprint:
            return HeartbeatDecision(
                goal.goal_id, HeartbeatAction.NOOP_IDLE, llm_calls=0, reason="no material change since last cycle"
            )

        self._task_seq += 1
        task_id = f"gtask-{goal.goal_id}-{self._task_seq:04d}"
        goal.active_task_id = task_id
        goal.last_state_fingerprint = state_fingerprint
        if logical_event_key is not None:
            goal.dispatched_event_keys.add(logical_event_key)
        return HeartbeatDecision(
            goal.goal_id,
            HeartbeatAction.DISPATCH_TASK,
            llm_calls=0,
            task_id=task_id,
            reason="material change or event triggered bounded task dispatch",
        )

    def complete_task(
        self, goal: PersistentGoal, *, cost_micro_usd: int, progress_delta: float, next_eval_epoch: float
    ) -> None:
        goal.active_task_id = None
        goal.spent_micro_usd += max(0, cost_micro_usd)
        goal.progress = min(1.0, goal.progress + max(0.0, progress_delta))
        goal.next_eval_epoch = next_eval_epoch
        goal.completed_cycles += 1
        if goal.progress >= 1.0:
            goal.state = GoalState.COMPLETED
