"""Persistent Goal model and deterministic zero-LLM idle Heartbeat loop (BE-16, BE-17, BE-22)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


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


class PostgresPersistentGoalStore:
    """PostgreSQL-backed Persistent Goal store enforcing owner/workspace isolation, lease expiry, CAS revision,
    canonical Task creation (commands.create_task_tx), and idempotent settlements (R2-03, R2-04, R2-C)."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def create_goal(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        workspace_id: str,
        objective: str,
        constraints: list[str] | None = None,
        budget_micro_usd: int = 1_000_000,
        priority: int = 50,
        deadline_iso: str | None = None,
        goal_kind: str = "until_stopped",
        target_cycles: int | None = None,
        eval_interval_seconds: int | None = None,
        cron_expr: str | None = None,
        achievement_criteria: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        import json
        import uuid

        goal_id = str(uuid.uuid4())
        row = self._conn.execute(
            """
            INSERT INTO agent.persistent_goals (
              tenant_id, id, owner_user_id, workspace_id, objective, constraints_json,
              budget_micro_usd, priority, deadline_at, goal_kind, target_cycles,
              eval_interval_seconds, cron_expr, achievement_criteria_json
            ) VALUES (
              %s::uuid, %s::uuid, %s::uuid, %s::uuid, %s, %s::jsonb,
              %s, %s, %s::timestamptz, %s, %s, %s, %s, %s::jsonb
            )
            RETURNING id::text, tenant_id::text, owner_user_id::text, workspace_id::text,
                      objective, budget_micro_usd, reserved_micro_usd, spent_micro_usd,
                      progress, revision, state, goal_kind, target_cycles,
                      eval_interval_seconds, cron_expr, lease_token, completed_cycles
            """,
            (
                tenant_id,
                goal_id,
                owner_user_id,
                workspace_id,
                objective,
                json.dumps(constraints or []),
                budget_micro_usd,
                priority,
                deadline_iso,
                goal_kind,
                target_cycles,
                eval_interval_seconds,
                cron_expr,
                json.dumps(achievement_criteria or []),
            ),
        ).fetchone()
        return dict(row)

    def get_goal(self, *, tenant_id: str, owner_user_id: str, workspace_id: str, goal_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT id::text, tenant_id::text, owner_user_id::text, workspace_id::text,
                   objective, constraints_json, budget_micro_usd, reserved_micro_usd, spent_micro_usd,
                   progress, revision, state, goal_kind, target_cycles, eval_interval_seconds,
                   active_task_id, active_reservation_id::text, active_reservation_micro_usd,
                   last_state_fingerprint, lease_owner, lease_token, completed_cycles, deadline_at, next_eval_at
              FROM agent.persistent_goals
             WHERE tenant_id = %s::uuid AND owner_user_id = %s::uuid
               AND workspace_id = %s::uuid AND id = %s::uuid
            """,
            (tenant_id, owner_user_id, workspace_id, goal_id),
        ).fetchone()
        return dict(row) if row is not None else None

    def revise_goal(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        workspace_id: str,
        goal_id: str,
        expected_revision: int,
        objective: str | None = None,
        budget_micro_usd: int | None = None,
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            UPDATE agent.persistent_goals
               SET objective = COALESCE(%s, objective),
                   budget_micro_usd = COALESCE(%s, budget_micro_usd),
                   revision = revision + 1,
                   updated_at = now()
             WHERE tenant_id = %s::uuid AND owner_user_id = %s::uuid
               AND workspace_id = %s::uuid AND id = %s::uuid
               AND revision = %s
               AND state NOT IN ('cancelled', 'completed')
            RETURNING id::text, objective, budget_micro_usd, revision, state
            """,
            (objective, budget_micro_usd, tenant_id, owner_user_id, workspace_id, goal_id, expected_revision),
        ).fetchone()
        return dict(row) if row is not None else None

    def pause_goal(self, *, tenant_id: str, owner_user_id: str, workspace_id: str, goal_id: str) -> bool:
        row = self._conn.execute(
            """
            UPDATE agent.persistent_goals
               SET state = 'paused', updated_at = now()
             WHERE tenant_id = %s::uuid AND owner_user_id = %s::uuid
               AND workspace_id = %s::uuid AND id = %s::uuid AND state = 'active'
            RETURNING id
            """,
            (tenant_id, owner_user_id, workspace_id, goal_id),
        ).fetchone()
        return row is not None

    def resume_goal(self, *, tenant_id: str, owner_user_id: str, workspace_id: str, goal_id: str) -> bool:
        row = self._conn.execute(
            """
            UPDATE agent.persistent_goals
               SET state = 'active', next_eval_at = now(), updated_at = now()
             WHERE tenant_id = %s::uuid AND owner_user_id = %s::uuid
               AND workspace_id = %s::uuid AND id = %s::uuid AND state IN ('paused', 'sleeping_budget')
            RETURNING id
            """,
            (tenant_id, owner_user_id, workspace_id, goal_id),
        ).fetchone()
        return row is not None

    def cancel_goal(
        self, *, tenant_id: str, owner_user_id: str, workspace_id: str, goal_id: str
    ) -> tuple[bool, str | None]:
        """Cancels an owned goal and returns (cancelled, active_task_id_to_cancel)."""
        row = self._conn.execute(
            """
            UPDATE agent.persistent_goals
               SET state = 'cancelled', lease_expires_at = NULL, updated_at = now()
             WHERE tenant_id = %s::uuid AND owner_user_id = %s::uuid
               AND workspace_id = %s::uuid AND id = %s::uuid
            RETURNING id, active_task_id
            """,
            (tenant_id, owner_user_id, workspace_id, goal_id),
        ).fetchone()
        if row is None:
            return False, None
        return True, row["active_task_id"]

    def acquire_atomic_lease(
        self, *, tenant_id: str, goal_id: str, worker_id: str, lease_seconds: int = 30
    ) -> int | None:
        row = self._conn.execute(
            """
            UPDATE agent.persistent_goals
               SET lease_owner = %s,
                   lease_token = lease_token + 1,
                   lease_expires_at = now() + make_interval(secs => %s),
                   updated_at = now()
             WHERE tenant_id = %s::uuid
               AND id = %s::uuid
               AND (lease_expires_at IS NULL OR lease_expires_at < now() OR lease_owner = %s)
            RETURNING lease_token
            """,
            (worker_id, lease_seconds, tenant_id, goal_id, worker_id),
        ).fetchone()
        return int(row["lease_token"]) if row is not None else None

    def evaluate_and_dispatch(
        self,
        *,
        tenant_id: str,
        goal_id: str,
        worker_id: str,
        lease_token: int,
        state_fingerprint: str,
        logical_event_key: str | None = None,
        reserve_micro_usd: int = 0,
        next_eval_interval_s: int = 60,
    ) -> HeartbeatDecision:
        """Transactional fenced dispatch: verifies unexpired lease, scope_active, budget, and mints a REAL canonical Task via commands.create_task_tx."""
        from aiagent_core.commands import create_task_tx

        row = self._conn.execute(
            """
            SELECT owner_user_id::text, workspace_id::text, objective, state, active_task_id,
                   last_state_fingerprint, budget_micro_usd, reserved_micro_usd, spent_micro_usd,
                   progress, lease_owner, lease_token,
                   (lease_expires_at IS NULL OR lease_expires_at <= now()) AS lease_expired,
                   (deadline_at IS NOT NULL AND deadline_at <= now()) AS past_deadline
              FROM agent.persistent_goals
             WHERE tenant_id = %s::uuid AND id = %s::uuid
             FOR UPDATE
            """,
            (tenant_id, goal_id),
        ).fetchone()
        if row is None:
            return HeartbeatDecision(goal_id, HeartbeatAction.SKIP_STOPPED, llm_calls=0, reason="goal not found")
        if str(row["lease_owner"] or "") != worker_id or int(row["lease_token"]) != lease_token:
            return HeartbeatDecision(goal_id, HeartbeatAction.NOOP_IDLE, llm_calls=0, reason="stale lease fence")
        if bool(row["lease_expired"]):
            return HeartbeatDecision(goal_id, HeartbeatAction.NOOP_IDLE, llm_calls=0, reason="lease expired")

        state = str(row["state"])
        if state in ("paused", "cancelled", "completed"):
            return HeartbeatDecision(goal_id, HeartbeatAction.SKIP_STOPPED, llm_calls=0, reason=f"goal is {state}")
        if bool(row["past_deadline"]):
            self._conn.execute(
                "UPDATE agent.persistent_goals SET state = 'cancelled', updated_at = now() WHERE tenant_id = %s::uuid AND id = %s::uuid",
                (tenant_id, goal_id),
            )
            return HeartbeatDecision(goal_id, HeartbeatAction.SKIP_STOPPED, llm_calls=0, reason="deadline expired")
        if float(row["progress"]) >= 1.0:
            self._conn.execute(
                "UPDATE agent.persistent_goals SET state = 'completed', updated_at = now() WHERE tenant_id = %s::uuid AND id = %s::uuid",
                (tenant_id, goal_id),
            )
            return HeartbeatDecision(goal_id, HeartbeatAction.MARK_COMPLETED, llm_calls=0, reason="goal achieved")
        if int(row["spent_micro_usd"]) + int(row["reserved_micro_usd"]) + reserve_micro_usd > int(
            row["budget_micro_usd"]
        ):
            self._conn.execute(
                "UPDATE agent.persistent_goals SET state = 'sleeping_budget', updated_at = now() WHERE tenant_id = %s::uuid AND id = %s::uuid",
                (tenant_id, goal_id),
            )
            return HeartbeatDecision(
                goal_id, HeartbeatAction.SLEEP_BUDGET_EXHAUSTED, llm_calls=0, reason="budget exhausted"
            )
        if row["active_task_id"] is not None:
            return HeartbeatDecision(
                goal_id, HeartbeatAction.SKIP_ACTIVE_TASK, llm_calls=0, reason="task already active"
            )

        prev_fp = str(row["last_state_fingerprint"] or "")
        if logical_event_key is None and prev_fp == state_fingerprint and prev_fp != "":
            self._conn.execute(
                "UPDATE agent.persistent_goals SET next_eval_at = now() + make_interval(secs => %s), updated_at = now() WHERE tenant_id = %s::uuid AND id = %s::uuid",
                (next_eval_interval_s, tenant_id, goal_id),
            )
            return HeartbeatDecision(
                goal_id, HeartbeatAction.NOOP_IDLE, llm_calls=0, reason="idle heartbeat (no change)"
            )

        if logical_event_key is not None:
            dup = self._conn.execute(
                "SELECT 1 FROM agent.persistent_goal_events WHERE tenant_id = %s::uuid AND goal_id = %s::uuid AND logical_event_key = %s",
                (tenant_id, goal_id, logical_event_key),
            ).fetchone()
            if dup is not None:
                return HeartbeatDecision(
                    goal_id, HeartbeatAction.SKIP_DUPLICATE_EVENT, llm_calls=0, reason="duplicate logical event"
                )

        # Create a REAL canonical Task + Run + outbox(run.start) in the SAME PostgreSQL transaction!
        created = create_task_tx(
            self._conn,
            tenant_id=tenant_id,
            owner_user_id=str(row["owner_user_id"]),
            workspace_id=str(row["workspace_id"]),
            goal=str(row["objective"]),
            actor={"type": "service", "id": worker_id},
            trigger_key=logical_event_key or f"goal:{goal_id}:fp:{state_fingerprint}",
        )
        task_id = created["taskId"]

        if logical_event_key is not None:
            self._conn.execute(
                """
                INSERT INTO agent.persistent_goal_events (tenant_id, goal_id, logical_event_key, task_id)
                VALUES (%s::uuid, %s::uuid, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (tenant_id, goal_id, logical_event_key, task_id),
            )

        self._conn.execute(
            """
            UPDATE agent.persistent_goals
               SET active_task_id = %s,
                   last_state_fingerprint = %s,
                   reserved_micro_usd = reserved_micro_usd + %s,
                   next_eval_at = now() + make_interval(secs => %s),
                   updated_at = now()
             WHERE tenant_id = %s::uuid AND id = %s::uuid AND lease_token = %s
            """,
            (
                task_id,
                state_fingerprint,
                max(0, reserve_micro_usd),
                next_eval_interval_s,
                tenant_id,
                goal_id,
                lease_token,
            ),
        )
        return HeartbeatDecision(
            goal_id, HeartbeatAction.DISPATCH_TASK, llm_calls=0, task_id=task_id, reason="canonical task dispatched"
        )

    def settle_task_idempotent(
        self,
        *,
        tenant_id: str,
        goal_id: str,
        settlement_key: str,
        task_id: str,
        lease_token: int,
        released_reservation_micro_usd: int,
        actual_spend_micro_usd: int,
        progress_delta: float,
    ) -> tuple[bool, str]:
        """Idempotently settles a bound Task's spend & progress; never revives a cancelled goal (R2-04)."""
        row = self._conn.execute(
            """
            SELECT state, active_task_id, lease_token
              FROM agent.persistent_goals
             WHERE tenant_id = %s::uuid AND id = %s::uuid
             FOR UPDATE
            """,
            (tenant_id, goal_id),
        ).fetchone()
        if row is None:
            return False, "goal not found"
        if str(row["active_task_id"] or "") != task_id:
            return False, f"task_id mismatch: expected {row['active_task_id']!r}, got {task_id!r}"

        ins = self._conn.execute(
            """
            INSERT INTO agent.persistent_goal_settlements (
              tenant_id, goal_id, settlement_key, task_id, lease_token,
              released_reservation_micro_usd, actual_spend_micro_usd
            ) VALUES (%s::uuid, %s::uuid, %s, %s, %s, %s, %s)
            ON CONFLICT (tenant_id, goal_id, settlement_key) DO NOTHING
            RETURNING settlement_key
            """,
            (
                tenant_id,
                goal_id,
                settlement_key,
                task_id,
                lease_token,
                max(0, released_reservation_micro_usd),
                max(0, actual_spend_micro_usd),
            ),
        ).fetchone()
        if ins is None:
            return True, "already_settled_idempotent"

        was_cancelled = str(row["state"]) == "cancelled"
        self._conn.execute(
            """
            UPDATE agent.persistent_goals
               SET active_task_id = NULL,
                   active_reservation_id = NULL,
                   active_reservation_micro_usd = 0,
                   active_goal_revision = NULL,
                   lease_expires_at = NULL,
                   reserved_micro_usd = GREATEST(0, reserved_micro_usd - GREATEST(active_reservation_micro_usd, %s)),
                   spent_micro_usd = spent_micro_usd + %s,
                   progress = CASE WHEN %s THEN progress ELSE LEAST(1.0, progress + %s) END,
                   completed_cycles = completed_cycles + CASE WHEN %s THEN 0 ELSE 1 END,
                   state = CASE
                     WHEN %s THEN 'cancelled'
                     WHEN progress + %s >= 1.0 THEN 'completed'
                     ELSE state
                   END,
                   updated_at = now()
             WHERE tenant_id = %s::uuid AND id = %s::uuid
            """,
            (
                max(0, released_reservation_micro_usd),
                max(0, actual_spend_micro_usd),
                was_cancelled,
                max(0.0, progress_delta),
                was_cancelled,
                was_cancelled,
                max(0.0, progress_delta),
                tenant_id,
                goal_id,
            ),
        )
        return True, "settled"
