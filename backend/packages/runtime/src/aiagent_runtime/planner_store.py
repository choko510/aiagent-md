"""PostgreSQL persistence helpers for R1 GoalSpec and R2/R8 ExecutionPlan (CAMP-A)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from aiagent_core.db import Database
from psycopg.types.json import Jsonb

from aiagent_runtime.planner import (
    ExecutionPlan,
    ExplorationLoopGuard,
    GoalSpec,
    PlanStep,
    RunControlStatus,
)


def _format_deadline(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _row_to_goal_spec(row: dict[str, Any]) -> GoalSpec:
    forbidden_raw = tuple(str(x) for x in (row.get("forbidden_actions_json") or ()))
    return GoalSpec(
        goal_id=str(row["goal_id"]),
        objective=str(row["objective"]),
        hard_constraints=tuple(str(x) for x in (row.get("hard_constraints_json") or ())),
        soft_preferences=tuple(str(x) for x in (row.get("soft_preferences_json") or ())),
        acceptance_criteria=tuple(str(x) for x in (row.get("acceptance_criteria_json") or ())),
        allowed_tools=frozenset(str(x) for x in (row.get("allowed_tools_json") or ())),
        forbidden_actions=frozenset(forbidden_raw),
        forbidden_tools=frozenset(forbidden_raw),
        max_micro_usd=int(row["budget_micro_usd"]) if row.get("budget_micro_usd") is not None else None,
        deadline_at=_format_deadline(row.get("deadline_at")),
        required_approvals=tuple(str(x) for x in (row.get("required_approvals_json") or ())),
        evidence_requirements=tuple(str(x) for x in (row.get("evidence_requirements_json") or ())),
        source=str(row.get("source") or "user"),
    )


def save_goal_spec(
    db: Database,
    tenant_id: str,
    task_id: str,
    goal_revision: int,
    owner_user_id: str,
    spec: GoalSpec,
) -> str:
    """Append-only insert of a GoalSpec into agent.task_goal_specs (ON CONFLICT DO NOTHING)."""
    record_id = str(uuid.uuid4())
    forbidden_combined = sorted(spec.forbidden_actions | spec.forbidden_tools)
    with db.tx(tenant=tenant_id) as c:
        row = c.execute(
            "INSERT INTO agent.task_goal_specs ("
            " id, tenant_id, task_id, goal_revision, owner_user_id, goal_id, objective,"
            " acceptance_criteria_json, hard_constraints_json, soft_preferences_json,"
            " allowed_tools_json, forbidden_actions_json, budget_micro_usd, deadline_at,"
            " required_approvals_json, evidence_requirements_json, source, immutable_sha256"
            ") VALUES ("
            " %s, %s, %s, %s, %s, %s, %s,"
            " %s, %s, %s,"
            " %s, %s, %s, %s,"
            " %s, %s, %s, %s"
            ") ON CONFLICT (tenant_id, task_id, goal_revision) DO NOTHING"
            " RETURNING id",
            (
                record_id,
                tenant_id,
                task_id,
                goal_revision,
                owner_user_id,
                spec.goal_id,
                spec.objective,
                Jsonb(list(spec.acceptance_criteria)),
                Jsonb(list(spec.hard_constraints)),
                Jsonb(list(spec.soft_preferences)),
                Jsonb(sorted(spec.allowed_tools)),
                Jsonb(forbidden_combined),
                spec.max_micro_usd,
                spec.deadline_at,
                Jsonb(list(spec.required_approvals)),
                Jsonb(list(spec.evidence_requirements)),
                spec.source,
                spec.canonical_sha256(),
            ),
        ).fetchone()
        if row is not None:
            return str(row["id"])
        existing = c.execute(
            "SELECT id FROM agent.task_goal_specs WHERE tenant_id = %s AND task_id = %s AND goal_revision = %s",
            (tenant_id, task_id, goal_revision),
        ).fetchone()
        return str(existing["id"]) if existing is not None else record_id


def load_goal_spec(
    db: Database,
    tenant_id: str,
    task_id: str,
    goal_revision: int | None = None,
) -> GoalSpec | None:
    """Load a specific or latest GoalSpec for a task from agent.task_goal_specs."""
    with db.tx(tenant=tenant_id) as c:
        if goal_revision is not None:
            row = c.execute(
                "SELECT goal_id, objective, acceptance_criteria_json, hard_constraints_json,"
                " soft_preferences_json, allowed_tools_json, forbidden_actions_json,"
                " budget_micro_usd, deadline_at, required_approvals_json,"
                " evidence_requirements_json, source"
                " FROM agent.task_goal_specs"
                " WHERE tenant_id = %s AND task_id = %s AND goal_revision = %s",
                (tenant_id, task_id, goal_revision),
            ).fetchone()
        else:
            row = c.execute(
                "SELECT goal_id, objective, acceptance_criteria_json, hard_constraints_json,"
                " soft_preferences_json, allowed_tools_json, forbidden_actions_json,"
                " budget_micro_usd, deadline_at, required_approvals_json,"
                " evidence_requirements_json, source"
                " FROM agent.task_goal_specs"
                " WHERE tenant_id = %s AND task_id = %s"
                " ORDER BY goal_revision DESC LIMIT 1",
                (tenant_id, task_id),
            ).fetchone()
    if row is None:
        return None
    return _row_to_goal_spec(dict(row))


def save_execution_plan(
    db: Database,
    tenant_id: str,
    task_id: str,
    run_id: str,
    goal_revision: int,
    plan: ExecutionPlan,
    replan_reason: str = "initial",
) -> str:
    """Upsert an ExecutionPlan revision into agent.run_execution_plans."""
    record_id = str(uuid.uuid4())
    steps_payload = [step.to_dict() for step in plan.steps.values()]
    loop_guard_payload = plan.loop_guard.to_dict()
    loop_guard_payload["_goal_snapshot"] = plan.goal.to_dict()
    loop_guard_payload["_replan_history"] = list(plan.replan_history)
    effective_reason = replan_reason or plan.last_replan_reason or "initial"

    with db.tx(tenant=tenant_id) as c:
        row = c.execute(
            "INSERT INTO agent.run_execution_plans ("
            " id, tenant_id, task_id, run_id, goal_revision, plan_revision,"
            " replan_count, replan_reason, steps_json, control_status,"
            " steer_notes_json, loop_guard_state_json, planner_llm_calls, planner_latency_ms"
            ") VALUES ("
            " %s, %s, %s, %s, %s, %s,"
            " %s, %s, %s, %s,"
            " %s, %s, %s, %s"
            ") ON CONFLICT (tenant_id, run_id, plan_revision) DO UPDATE SET"
            " goal_revision = EXCLUDED.goal_revision,"
            " replan_count = EXCLUDED.replan_count,"
            " replan_reason = EXCLUDED.replan_reason,"
            " steps_json = EXCLUDED.steps_json,"
            " control_status = EXCLUDED.control_status,"
            " steer_notes_json = EXCLUDED.steer_notes_json,"
            " loop_guard_state_json = EXCLUDED.loop_guard_state_json,"
            " planner_llm_calls = EXCLUDED.planner_llm_calls,"
            " planner_latency_ms = EXCLUDED.planner_latency_ms,"
            " updated_at = now()"
            " RETURNING id",
            (
                record_id,
                tenant_id,
                task_id,
                run_id,
                goal_revision,
                plan.revision,
                plan.replan_count,
                effective_reason,
                Jsonb(steps_payload),
                plan.control_status.value,
                Jsonb(list(plan.steer_notes)),
                Jsonb(loop_guard_payload),
                plan.planner_llm_calls,
                plan.planner_latency_ms,
            ),
        ).fetchone()
    return str(row["id"]) if row is not None else record_id


def load_latest_execution_plan(
    db: Database,
    tenant_id: str,
    run_id: str,
) -> ExecutionPlan | None:
    """Load the latest ExecutionPlan revision for a run from agent.run_execution_plans."""
    with db.tx(tenant=tenant_id) as c:
        row = c.execute(
            "SELECT task_id, goal_revision, plan_revision, replan_count, replan_reason,"
            " steps_json, control_status, steer_notes_json, loop_guard_state_json,"
            " planner_llm_calls, planner_latency_ms"
            " FROM agent.run_execution_plans"
            " WHERE tenant_id = %s AND run_id = %s"
            " ORDER BY plan_revision DESC LIMIT 1",
            (tenant_id, run_id),
        ).fetchone()
        if row is None:
            return None

        task_id = str(row["task_id"])
        goal_revision = int(row["goal_revision"])
        goal_row = c.execute(
            "SELECT goal_id, objective, acceptance_criteria_json, hard_constraints_json,"
            " soft_preferences_json, allowed_tools_json, forbidden_actions_json,"
            " budget_micro_usd, deadline_at, required_approvals_json,"
            " evidence_requirements_json, source"
            " FROM agent.task_goal_specs"
            " WHERE tenant_id = %s AND task_id = %s AND goal_revision = %s",
            (tenant_id, task_id, goal_revision),
        ).fetchone()

    lg_state = dict(row.get("loop_guard_state_json") or {})
    goal_snapshot = lg_state.pop("_goal_snapshot", None)
    replan_history = lg_state.pop("_replan_history", [])

    if goal_row is not None:
        goal = _row_to_goal_spec(dict(goal_row))
    elif isinstance(goal_snapshot, dict):
        goal = GoalSpec.from_dict(goal_snapshot)
    else:
        goal = GoalSpec(goal_id=f"task-{task_id}", objective="restored execution plan")

    raw_steps = row.get("steps_json") or []
    steps = {str(item["step_id"]): PlanStep.from_dict(dict(item)) for item in raw_steps}
    plan = ExecutionPlan(
        goal=goal,
        steps=steps,
        revision=int(row["plan_revision"]),
        replan_count=int(row["replan_count"]),
        control_status=RunControlStatus(str(row["control_status"])),
        steer_notes=[str(x) for x in (row.get("steer_notes_json") or ())],
        planner_llm_calls=int(row.get("planner_llm_calls", 0)),
        planner_latency_ms=int(row.get("planner_latency_ms", 0)),
        last_replan_reason=str(row.get("replan_reason") or "initial"),
        replan_history=[dict(x) for x in replan_history] if isinstance(replan_history, list) else [],
    )
    if lg_state:
        plan.loop_guard = ExplorationLoopGuard.from_dict(lg_state)
    return plan
