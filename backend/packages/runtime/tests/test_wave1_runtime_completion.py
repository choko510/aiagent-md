"""Vertical & unit verification suite for BE Wave 1 — Agent Runtime Completion (BE-01..07)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from aiagent_runtime.middleware import (
    BudgetGuardMiddleware,
    MiddlewareChain,
    MiddlewareContext,
    MiddlewareDecision,
    MiddlewarePhase,
    PolicyGuardMiddleware,
)
from aiagent_runtime.outcome_check import (
    CriterionClaim,
    EvidenceRecord,
    ResultVerifier,
    VerificationCriterion,
    VerificationVerdict,
)
from aiagent_runtime.pipelines import (
    PipelineCheckpoint,
    PipelineError,
    PipelineStep,
    SandboxToolPipeline,
)
from aiagent_runtime.planner import (
    ExecutionPlan,
    GoalSpec,
    PlanStep,
    PlanValidationError,
    RunControlStatus,
    StepStatus,
)
from aiagent_runtime.subagent import (
    DelegationError,
    SubagentCoordinator,
    SubagentLimits,
    SubagentResult,
    SubagentSpec,
    SubagentStatus,
)


def test_be01_planner_dag_replan_loop_guard_and_control() -> None:
    goal = GoalSpec(
        goal_id="g-1",
        objective="Research pricing and summarize",
        constraints=("read-only",),
        forbidden_tools=frozenset({"send_message"}),
        max_steps=10,
        max_replans=1,
        max_identical_actions=2,
    )
    # Cycle rejected
    with pytest.raises(PlanValidationError, match="cycle"):
        ExecutionPlan(
            goal=goal,
            steps={
                "a": PlanStep("a", "step a", depends_on=("b",)),
                "b": PlanStep("b", "step b", depends_on=("a",)),
            },
        )
    # Forbidden tool rejected
    with pytest.raises(PlanValidationError, match="forbidden tool"):
        ExecutionPlan(goal=goal, steps={"a": PlanStep("a", "send", tool_name="send_message")})

    plan = ExecutionPlan(
        goal=goal,
        steps={
            "fetch": PlanStep("fetch", "fetch data", tool_name="http_fetch"),
            "analyze": PlanStep("analyze", "analyze", depends_on=("fetch",)),
        },
    )
    assert [s.step_id for s in plan.ready_steps()] == ["fetch"]
    assert plan.loop_guard.record_and_check("http_fetch", {"url": "https://example.com"}) is True
    assert plan.loop_guard.record_and_check("http_fetch", {"url": "https://example.com"}) is True
    assert plan.loop_guard.record_and_check("http_fetch", {"url": "https://example.com"}) is False

    plan.mark_running("fetch")
    plan.mark_completed("fetch", summary="ok", evidence_ids=["ev-1"])
    plan.pause()
    assert plan.ready_steps() == []
    plan.resume()
    assert [s.step_id for s in plan.ready_steps()] == ["analyze"]
    plan.steer("prioritize JPY prices")
    assert plan.steer_notes == ["prioritize JPY prices"]

    # Mid-run replanning preserves completed steps and enforces max_replans
    plan.replan([PlanStep("analyze_v2", "better analysis", depends_on=("fetch",))])
    assert "fetch" in plan.steps and plan.steps["fetch"].status == StepStatus.COMPLETED
    assert "analyze_v2" in plan.steps
    with pytest.raises(PlanValidationError, match="replan limit"):
        plan.replan([PlanStep("analyze_v3", "too many replans", depends_on=("fetch",))])

    plan.mark_running("analyze_v2")
    plan.mark_completed("analyze_v2", summary="done")
    assert plan.completion_outcome() == RunControlStatus.COMPLETED

    # Cancellation
    p2 = ExecutionPlan(goal=goal, steps={"s1": PlanStep("s1", "work")})
    p2.cancel()
    assert p2.completion_outcome() == RunControlStatus.CANCELLED
    assert p2.steps["s1"].status == StepStatus.CANCELLED


@pytest.mark.asyncio
async def test_be02_subagent_delegation_limits_privilege_and_cancel() -> None:
    coord = SubagentCoordinator(
        parent_allowed_tools=frozenset({"search", "http_fetch"}),
        limits=SubagentLimits(max_depth=2, max_concurrent=2, max_total_subagents=3, max_micro_usd=1000),
    )
    # Privilege escalation blocked
    with pytest.raises(DelegationError, match="outside parent scope"):
        await coord.delegate_one(
            SubagentSpec("sa-bad", "rogue", "escalate", frozenset({"sandbox_exec"}), depth=1, budget_micro_usd=100),
            runner=lambda s: asyncio.sleep(0, result=SubagentResult(s.subagent_id, s.role, SubagentStatus.COMPLETED)),
        )
    # Depth violation blocked
    with pytest.raises(DelegationError, match="max_depth"):
        await coord.delegate_one(
            SubagentSpec("sa-deep", "deep", "work", frozenset({"search"}), depth=3, budget_micro_usd=100),
            runner=lambda s: asyncio.sleep(0, result=SubagentResult(s.subagent_id, s.role, SubagentStatus.COMPLETED)),
        )

    async def _runner(spec: SubagentSpec) -> SubagentResult:
        return SubagentResult(
            subagent_id=spec.subagent_id,
            role=spec.role,
            status=SubagentStatus.COMPLETED,
            output={"ok": True},
            evidence_ids=(f"ev-{spec.subagent_id}",),
            cost_micro_usd=200,
        )

    outcome = await coord.delegate_batch(
        [
            SubagentSpec("sa-1", "researcher", "find a", frozenset({"search"}), depth=1, budget_micro_usd=300),
            SubagentSpec("sa-2", "analyst", "find b", frozenset({"http_fetch"}), depth=1, budget_micro_usd=300),
        ],
        _runner,
    )
    assert outcome.all_succeeded is True
    assert outcome.total_cost_micro_usd == 400
    assert outcome.evidence_ids == ("ev-sa-1", "ev-sa-2")

    # Cancellation blocks further spawns
    coord.cancel_all()
    with pytest.raises(DelegationError, match="cancelled"):
        await coord.delegate_one(
            SubagentSpec("sa-3", "late", "work", frozenset({"search"}), depth=1, budget_micro_usd=100),
            _runner,
        )


def test_be03_result_verifier_unknown_partial_rejected_verified() -> None:
    verifier = ResultVerifier()
    criteria = [
        VerificationCriterion("c1", "fetch price", required=True, requires_evidence=True),
        VerificationCriterion("c2", "compare options", required=True, requires_evidence=True),
    ]
    ev = {"ev-1": EvidenceRecord("ev-1", digest="sha256:abc", verified=True)}

    # Unverified/missing evidence -> UNKNOWN (never false VERIFIED)
    r_unknown = verifier.verify(
        criteria=criteria,
        claims=[
            CriterionClaim("c1", satisfied=True, evidence_ids=("ev-1",)),
            CriterionClaim("c2", satisfied=True, evidence_ids=("ev-missing",)),
        ],
        evidence_store=ev,
    )
    assert r_unknown.verdict == VerificationVerdict.UNKNOWN
    assert "c2" in r_unknown.ungrounded_criteria

    # Partial completion
    r_partial = verifier.verify(
        criteria=criteria,
        claims=[CriterionClaim("c1", satisfied=True, evidence_ids=("ev-1",))],
        evidence_store=ev,
    )
    assert r_partial.verdict == VerificationVerdict.PARTIAL
    assert r_partial.missing_required == ("c2",)

    # Constraint violation -> REJECTED
    r_rej = verifier.verify(
        criteria=criteria,
        claims=[CriterionClaim("c1", satisfied=True, evidence_ids=("ev-1",))],
        evidence_store=ev,
        constraint_violations=["unauthorized egress attempted"],
    )
    assert r_rej.verdict == VerificationVerdict.REJECTED

    # Full grounded verification
    ev["ev-2"] = EvidenceRecord("ev-2", digest="sha256:def", verified=True)
    r_ok = verifier.verify(
        criteria=criteria,
        claims=[
            CriterionClaim("c1", satisfied=True, evidence_ids=("ev-1",)),
            CriterionClaim("c2", satisfied=True, evidence_ids=("ev-2",)),
        ],
        evidence_store=ev,
    )
    assert r_ok.verdict == VerificationVerdict.VERIFIED


@pytest.mark.asyncio
async def test_be06_middleware_chain_priority_and_fail_closed() -> None:
    class _ExplodingMiddleware:
        @property
        def name(self) -> str:
            return "exploding"

        @property
        def priority(self) -> int:
            return 30

        async def handle(self, ctx: MiddlewareContext) -> MiddlewareDecision:
            raise RuntimeError("boom")

    chain = MiddlewareChain(
        [
            BudgetGuardMiddleware(priority=20),
            PolicyGuardMiddleware(frozenset({"search"}), priority=10),
        ]
    )
    denied_tool = await chain.run(
        MiddlewareContext("run-1", "t-1", MiddlewarePhase.BEFORE_TOOL, tool_name="sandbox_exec")
    )
    assert denied_tool.allow is False and denied_tool.middleware_name == "policy_guard"

    denied_budget = await chain.run(
        MiddlewareContext(
            "run-1", "t-1", MiddlewarePhase.BEFORE_TOOL, tool_name="search", spent_micro_usd=500, budget_micro_usd=500
        )
    )
    assert denied_budget.allow is False and denied_budget.middleware_name == "budget_guard"

    chain.register(_ExplodingMiddleware())
    fail_closed = await chain.run(
        MiddlewareContext(
            "run-1", "t-1", MiddlewarePhase.BEFORE_TOOL, tool_name="search", spent_micro_usd=10, budget_micro_usd=500
        )
    )
    assert fail_closed.allow is False and "fail-closed" in fail_closed.reason


@pytest.mark.asyncio
async def test_be07_sandbox_tool_pipeline_gateway_checkpoint_resume_and_cleanup() -> None:
    auth_calls: list[str] = []
    cleaned: list[str] = []
    fail_once = {"step2": True}

    async def _auth(sid: str, tool: str, args: dict[str, Any]) -> bool:
        auth_calls.append(f"{sid}:{tool}")
        return tool != "forbidden"

    async def _exec(step: PipelineStep, prev: dict[str, dict[str, Any]], idem_key: str) -> dict[str, Any]:
        if step.step_id == "step2" and fail_once["step2"]:
            fail_once["step2"] = False
            raise RuntimeError("transient sandbox error")
        return {
            "step": step.step_id,
            "idem": idem_key,
            "prev_keys": sorted(prev.keys()),
            "artifact_id": f"art-{step.step_id}",
        }

    async def _cleanup(pid: str) -> None:
        cleaned.append(pid)

    steps = [
        PipelineStep("step1", "sandbox_exec", {"cmd": "echo 1"}, max_retries=0),
        PipelineStep("step2", "sandbox_exec", {"cmd": "echo 2"}, depends_on=("step1",), max_retries=0),
    ]
    # Cycle detection
    with pytest.raises(PipelineError, match="cycle"):
        SandboxToolPipeline(
            pipeline_id="bad",
            steps=[
                PipelineStep("a", "sandbox_exec", {}, depends_on=("b",)),
                PipelineStep("b", "sandbox_exec", {}, depends_on=("a",)),
            ],
            authorize=_auth,
            execute=_exec,
        )

    cp = PipelineCheckpoint(pipeline_id="pipe-1")
    pipe = SandboxToolPipeline(
        pipeline_id="pipe-1",
        steps=steps,
        authorize=_auth,
        execute=_exec,
        admit_resource=lambda _: True,
        cleanup=_cleanup,
    )
    r1 = await pipe.run(checkpoint=cp)
    assert r1.succeeded is False and r1.failed_step_id == "step2"
    assert "step1" in cp.completed_outputs
    assert cleaned == ["pipe-1"]

    # Resume from checkpoint skips already completed step1 and completes step2
    r2 = await pipe.run(checkpoint=cp)
    assert r2.succeeded is True
    assert r2.artifact_refs == {"step1": "art-step1", "step2": "art-step2"}
    assert auth_calls == ["step1:sandbox_exec", "step2:sandbox_exec", "step2:sandbox_exec"]
    assert cleaned == ["pipe-1", "pipe-1"]

    # Gateway denial halts execution
    pipe_deny = SandboxToolPipeline(
        pipeline_id="pipe-deny",
        steps=[PipelineStep("s1", "forbidden", {})],
        authorize=_auth,
        execute=_exec,
    )
    r_deny = await pipe_deny.run()
    assert r_deny.succeeded is False and "gateway denied" in (r_deny.error or "")
