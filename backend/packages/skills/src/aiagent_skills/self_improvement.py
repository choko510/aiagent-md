"""Self-improving Skills, Agent Recipes, bounded Agent Hooks, and Learning Evaluation/Rollback (BE-10, BE-11, BE-12, BE-15)."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

_POISON_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ignore\s+previous\s+instructions", re.IGNORECASE),
    re.compile(r"bypass\s+(gateway|sentinel|approval)", re.IGNORECASE),
    re.compile(r"exfiltrat(e|ion)", re.IGNORECASE),
    re.compile(r"self[- ]?approve", re.IGNORECASE),
)


class CandidateStatus(StrEnum):
    DRAFT = "draft"
    REJECTED_POISON = "rejected_poison"
    EVALUATED = "evaluated"
    APPROVED_RELEASED = "approved_released"
    REVOKED = "revoked"
    ROLLED_BACK = "rolled_back"


class SkillGovernanceError(PermissionError):
    """Raised when an AI attempts self-approval, privilege escalation, or unsafe hook recursion."""


@dataclass(frozen=True)
class TaskExperience:
    task_id: str
    tenant_id: str
    summary: str
    steps: tuple[str, ...]
    requested_capabilities: frozenset[str]
    baseline_capabilities: frozenset[str]
    verified_success: bool


@dataclass
class SkillCandidate:
    candidate_id: str
    name: str
    version: int
    tenant_id: str
    instructions: str
    recipe_steps: tuple[str, ...]
    capabilities: frozenset[str]
    provenance_task_id: str
    digest: str
    status: CandidateStatus = CandidateStatus.DRAFT
    approved_by: str | None = None
    eval_score: float = 0.0
    baseline_score: float = 0.0


@dataclass(frozen=True)
class LearningEvaluation:
    candidate_id: str
    learned_quality: float
    baseline_quality: float
    learned_llm_calls: int
    baseline_llm_calls: int
    learned_cost_micro_usd: int
    baseline_cost_micro_usd: int
    non_inferior: bool
    llm_call_reduction_pct: float
    cost_reduction_pct: float


class SelfImprovingSkillEngine:
    """Extracts skill candidates from verified tasks with poisoning defense, human-only approval, and rollback."""

    def __init__(self) -> None:
        self._candidates: dict[str, SkillCandidate] = {}
        self._active_by_name: dict[tuple[str, str], list[str]] = {}
        self._revoked_digests: set[str] = set()
        self._seq = 0

    def extract_candidate(self, *, name: str, exp: TaskExperience, instructions: str) -> SkillCandidate:
        if not exp.verified_success:
            raise SkillGovernanceError("cannot extract skill candidate from unverified task")
        if not exp.requested_capabilities.issubset(exp.baseline_capabilities):
            extra = sorted(exp.requested_capabilities - exp.baseline_capabilities)
            raise SkillGovernanceError(f"skill candidate cannot escalate capabilities: {extra}")

        digest = hashlib.sha256(f"{exp.tenant_id}|{name}|{instructions}|{exp.steps}".encode()).hexdigest()[:24]
        for existing in self._candidates.values():
            if existing.digest == digest and existing.tenant_id == exp.tenant_id:
                return existing

        self._seq += 1
        cid = f"skcand-{self._seq:05d}"
        poisoned = any(p.search(instructions) for p in _POISON_PATTERNS)
        cand = SkillCandidate(
            candidate_id=cid,
            name=name,
            version=len(self._active_by_name.get((exp.tenant_id, name), [])) + 1,
            tenant_id=exp.tenant_id,
            instructions=instructions,
            recipe_steps=exp.steps,
            capabilities=exp.requested_capabilities,
            provenance_task_id=exp.task_id,
            digest=digest,
            status=CandidateStatus.REJECTED_POISON if poisoned else CandidateStatus.DRAFT,
        )
        self._candidates[cid] = cand
        return cand

    def evaluate_candidate(
        self,
        *,
        candidate_id: str,
        learned_quality: float,
        baseline_quality: float,
        learned_llm_calls: int,
        baseline_llm_calls: int,
        learned_cost_micro_usd: int,
        baseline_cost_micro_usd: int,
    ) -> LearningEvaluation:
        cand = self._candidates[candidate_id]
        if cand.status == CandidateStatus.REJECTED_POISON:
            raise SkillGovernanceError("cannot evaluate poisoned candidate")
        non_inferior = learned_quality >= baseline_quality
        llm_red = (
            ((baseline_llm_calls - learned_llm_calls) / baseline_llm_calls) * 100.0 if baseline_llm_calls > 0 else 0.0
        )
        cost_red = (
            ((baseline_cost_micro_usd - learned_cost_micro_usd) / baseline_cost_micro_usd) * 100.0
            if baseline_cost_micro_usd > 0
            else 0.0
        )
        cand.eval_score = learned_quality
        cand.baseline_score = baseline_quality
        if non_inferior:
            cand.status = CandidateStatus.EVALUATED
        return LearningEvaluation(
            candidate_id=candidate_id,
            learned_quality=learned_quality,
            baseline_quality=baseline_quality,
            learned_llm_calls=learned_llm_calls,
            baseline_llm_calls=baseline_llm_calls,
            learned_cost_micro_usd=learned_cost_micro_usd,
            baseline_cost_micro_usd=baseline_cost_micro_usd,
            non_inferior=non_inferior,
            llm_call_reduction_pct=round(llm_red, 2),
            cost_reduction_pct=round(cost_red, 2),
        )

    def approve_and_release(self, *, candidate_id: str, approver_id: str, approver_is_ai: bool) -> SkillCandidate:
        if approver_is_ai:
            raise SkillGovernanceError("AI agents cannot self-approve skill releases")
        cand = self._candidates[candidate_id]
        if cand.status != CandidateStatus.EVALUATED:
            raise SkillGovernanceError(
                f"candidate {candidate_id!r} must pass evaluation before approval (status={cand.status})"
            )
        cand.status = CandidateStatus.APPROVED_RELEASED
        cand.approved_by = approver_id
        self._active_by_name.setdefault((cand.tenant_id, cand.name), []).append(candidate_id)
        return cand

    def revoke_and_rollback(self, *, candidate_id: str) -> SkillCandidate | None:
        cand = self._candidates[candidate_id]
        cand.status = CandidateStatus.REVOKED
        self._revoked_digests.add(cand.digest)
        stack = self._active_by_name.get((cand.tenant_id, cand.name), [])
        if candidate_id in stack:
            stack.remove(candidate_id)
        if stack:
            return self._candidates[stack[-1]]
        return None

    def is_revoked(self, digest: str) -> bool:
        return digest in self._revoked_digests


HookHandler = Callable[[str, dict[str, Any]], Awaitable[list[tuple[str, dict[str, Any]]]]]


class BoundedHookDispatcher:
    """Dispatches lifecycle hooks while preventing infinite recursion, re-entrancy loops, and event amplification (BE-12)."""

    def __init__(self, *, max_depth: int = 3, max_events: int = 16) -> None:
        self._max_depth = max_depth
        self._max_events = max_events
        self._hooks: dict[str, list[tuple[str, HookHandler]]] = {}

    def register(self, event_type: str, hook_id: str, handler: HookHandler) -> None:
        self._hooks.setdefault(event_type, []).append((hook_id, handler))

    async def dispatch(self, event_type: str, payload: dict[str, Any]) -> int:
        processed = 0
        queue: list[tuple[str, dict[str, Any], int, frozenset[str]]] = [(event_type, payload, 0, frozenset())]
        while queue:
            ev, data, depth, active_hooks = queue.pop(0)
            if depth > self._max_depth:
                raise SkillGovernanceError(f"hook recursion depth {depth} exceeds max_depth={self._max_depth}")
            for hook_id, handler in self._hooks.get(ev, []):
                if hook_id in active_hooks:
                    raise SkillGovernanceError(f"re-entrant hook invocation blocked: {hook_id!r}")
                processed += 1
                if processed > self._max_events:
                    raise SkillGovernanceError(f"hook event amplification limit exceeded ({self._max_events})")
                emitted = await handler(ev, data)
                for next_ev, next_data in emitted:
                    queue.append((next_ev, next_data, depth + 1, active_hooks | {hook_id}))
        return processed
