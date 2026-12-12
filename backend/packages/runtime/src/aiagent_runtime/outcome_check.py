"""Outcome checking and independent verification ledger for Agent Runtime (BE-03 / CAMP-A R3)."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

if TYPE_CHECKING:
    from aiagent_core.db import Database

    from aiagent_runtime.planner import GoalSpec


class VerificationVerdict(StrEnum):
    VERIFIED = "verified"
    PARTIAL = "partial"
    PARTIALLY_VERIFIED = "partially_verified"
    UNKNOWN = "unknown"
    INCONCLUSIVE = "inconclusive"
    REJECTED = "rejected"
    FAILED = "failed"
    USER_INPUT_REQUIRED = "user_input_required"
    EXTERNAL_GATE_PENDING = "external_gate_pending"


class RecommendedAction(StrEnum):
    COMPLETE = "COMPLETE"
    REPLAN = "REPLAN"
    REQUEST_CONFIRMATION = "REQUEST_CONFIRMATION"
    SAFE_STOP = "SAFE_STOP"


_CANONICAL_VERDICT_MAP: dict[VerificationVerdict, str] = {
    VerificationVerdict.VERIFIED: "VERIFIED",
    VerificationVerdict.PARTIAL: "PARTIALLY_VERIFIED",
    VerificationVerdict.PARTIALLY_VERIFIED: "PARTIALLY_VERIFIED",
    VerificationVerdict.REJECTED: "FAILED",
    VerificationVerdict.FAILED: "FAILED",
    VerificationVerdict.UNKNOWN: "INCONCLUSIVE",
    VerificationVerdict.INCONCLUSIVE: "INCONCLUSIVE",
    VerificationVerdict.USER_INPUT_REQUIRED: "USER_INPUT_REQUIRED",
    VerificationVerdict.EXTERNAL_GATE_PENDING: "EXTERNAL_GATE_PENDING",
}

_DEFAULT_ACTION_MAP: dict[str, RecommendedAction] = {
    "VERIFIED": RecommendedAction.COMPLETE,
    "PARTIALLY_VERIFIED": RecommendedAction.REPLAN,
    "FAILED": RecommendedAction.SAFE_STOP,
    "INCONCLUSIVE": RecommendedAction.REPLAN,
    "USER_INPUT_REQUIRED": RecommendedAction.REQUEST_CONFIRMATION,
    "EXTERNAL_GATE_PENDING": RecommendedAction.REQUEST_CONFIRMATION,
}

_VALID_VERIFIER_KINDS = frozenset({"deterministic", "evidence", "independent", "composite"})
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "must",
        "have",
        "are",
        "was",
        "were",
        "all",
        "not",
        "into",
        "using",
        "should",
    }
)


def to_canonical_verdict(verdict: VerificationVerdict) -> str:
    """Map any VerificationVerdict (including legacy aliases) to the 6 canonical DB verdict strings."""
    return _CANONICAL_VERDICT_MAP[verdict]


@dataclass(frozen=True)
class EvidenceRecord:
    evidence_id: str
    digest: str
    verified: bool = True
    source: str = ""


@dataclass(frozen=True)
class VerificationCriterion:
    criterion_id: str
    description: str
    required: bool = True
    requires_evidence: bool = True


@dataclass(frozen=True)
class CriterionClaim:
    criterion_id: str
    satisfied: bool
    evidence_ids: tuple[str, ...] = ()
    notes: str = ""


@dataclass(frozen=True)
class VerificationReport:
    verdict: VerificationVerdict
    satisfied_required: tuple[str, ...] = ()
    missing_required: tuple[str, ...] = ()
    ungrounded_criteria: tuple[str, ...] = ()
    constraint_violations: tuple[str, ...] = ()
    reasons: tuple[str, ...] = field(default_factory=tuple)
    canonical_verdict: str = ""
    recommended_action: RecommendedAction | None = None

    def __post_init__(self) -> None:
        canonical = self.canonical_verdict or to_canonical_verdict(self.verdict)
        object.__setattr__(self, "canonical_verdict", canonical)
        if self.recommended_action is None:
            object.__setattr__(self, "recommended_action", _DEFAULT_ACTION_MAP[canonical])

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict.value,
            "canonical_verdict": self.canonical_verdict,
            "recommended_action": self.recommended_action.value if self.recommended_action else "SAFE_STOP",
            "satisfied_required": list(self.satisfied_required),
            "missing_required": list(self.missing_required),
            "ungrounded_criteria": list(self.ungrounded_criteria),
            "constraint_violations": list(self.constraint_violations),
            "reasons": list(self.reasons),
        }


class ResultVerifier:
    """Checks task claims against stored records."""

    def verify(
        self,
        *,
        criteria: list[VerificationCriterion],
        claims: list[CriterionClaim],
        evidence_store: dict[str, EvidenceRecord],
        constraint_violations: list[str] | None = None,
    ) -> VerificationReport:
        bad = tuple(item for item in (constraint_violations or []) if item.strip())
        if bad:
            return VerificationReport(
                verdict=VerificationVerdict.REJECTED,
                constraint_violations=bad,
                reasons=tuple(f"violation: {item}" for item in bad),
                canonical_verdict="FAILED",
                recommended_action=RecommendedAction.SAFE_STOP,
            )
        if not criteria:
            return VerificationReport(
                verdict=VerificationVerdict.UNKNOWN,
                reasons=("no criteria",),
                canonical_verdict="INCONCLUSIVE",
                recommended_action=RecommendedAction.REPLAN,
            )
        by_id = {c.criterion_id: c for c in claims}
        ok_req: list[str] = []
        miss_req: list[str] = []
        no_proof: list[str] = []
        notes: list[str] = []
        for crit in criteria:
            claim = by_id.get(crit.criterion_id)
            if claim is None or not claim.satisfied:
                if crit.required:
                    miss_req.append(crit.criterion_id)
                    notes.append(f"missing: {crit.criterion_id}")
                continue
            if crit.requires_evidence:
                found = [
                    eid
                    for eid in claim.evidence_ids
                    if eid in evidence_store and evidence_store[eid].verified and bool(evidence_store[eid].digest)
                ]
                if not found:
                    no_proof.append(crit.criterion_id)
                    notes.append(f"ungrounded: {crit.criterion_id}")
                    continue
            if crit.required:
                ok_req.append(crit.criterion_id)
        if no_proof and not miss_req:
            return VerificationReport(
                verdict=VerificationVerdict.UNKNOWN,
                satisfied_required=tuple(ok_req),
                ungrounded_criteria=tuple(no_proof),
                reasons=tuple(notes),
                canonical_verdict="INCONCLUSIVE",
                recommended_action=RecommendedAction.REPLAN,
            )
        if miss_req or no_proof:
            verdict = (
                VerificationVerdict.PARTIAL
                if ok_req
                else (VerificationVerdict.UNKNOWN if no_proof else VerificationVerdict.REJECTED)
            )
            return VerificationReport(
                verdict=verdict,
                satisfied_required=tuple(ok_req),
                missing_required=tuple(miss_req),
                ungrounded_criteria=tuple(no_proof),
                reasons=tuple(notes),
            )
        return VerificationReport(
            verdict=VerificationVerdict.VERIFIED,
            satisfied_required=tuple(ok_req),
            reasons=("all required criteria verified",),
            canonical_verdict="VERIFIED",
            recommended_action=RecommendedAction.COMPLETE,
        )


def _extract_tokens(text: str) -> set[str]:
    return {tok for tok in re.findall(r"[a-z0-9_]+", text.lower()) if len(tok) >= 3 and tok not in _STOPWORDS}


def _criterion_matches_corpus(criterion: str, corpus_lower: str, corpus_tokens: set[str]) -> bool:
    needle = criterion.strip().lower()
    if not needle:
        return True
    if needle in corpus_lower:
        return True
    crit_tokens = _extract_tokens(needle)
    if not crit_tokens:
        return False
    return crit_tokens.issubset(corpus_tokens)


def verify_run_outcome(
    *,
    goal: GoalSpec | None = None,
    output_text: str = "",
    acceptance_criteria: Sequence[str] = (),
    hard_constraints: Sequence[str] = (),
    tool_receipts: Sequence[dict[str, Any]] = (),
    external_effects: Sequence[dict[str, Any]] = (),
    artifacts: Sequence[dict[str, Any] | str] = (),
    test_results: Sequence[dict[str, Any]] = (),
    evidence_store: dict[str, EvidenceRecord] | None = None,
    budget_exceeded: bool = False,
    pending_approvals: Sequence[str] = (),
    user_input_needed: str | None = None,
    constraint_violations: Sequence[str] = (),
) -> VerificationReport:
    """Deterministic run-level verifier producing one of the 6 canonical verdicts and a RecommendedAction."""
    all_criteria: list[str] = []
    seen_crit: set[str] = set()
    for raw in (*(goal.acceptance_criteria if goal else ()), *acceptance_criteria):
        cleaned = raw.strip()
        if cleaned and cleaned.lower() not in seen_crit:
            seen_crit.add(cleaned.lower())
            all_criteria.append(cleaned)

    all_hard: list[str] = []
    seen_hard: set[str] = set()
    for raw in (*(goal.hard_constraints if goal else ()), *hard_constraints):
        cleaned = raw.strip()
        if cleaned and cleaned.lower() not in seen_hard:
            seen_hard.add(cleaned.lower())
            all_hard.append(cleaned)

    violations: list[str] = [v.strip() for v in constraint_violations if v.strip()]
    if budget_exceeded:
        violations.append("budget_exceeded")

    forbidden_surface = (goal.forbidden_tools | goal.forbidden_actions) if goal else frozenset()
    allowed_surface = goal.allowed_tools if goal else frozenset()

    for receipt in tool_receipts:
        tname = str(receipt.get("tool_name") or receipt.get("tool") or "").strip()
        if not tname:
            continue
        if tname in forbidden_surface:
            violations.append(f"forbidden tool executed: {tname}")
        if allowed_surface and tname not in allowed_surface:
            violations.append(f"tool outside allowed_tools: {tname}")

    for eff in external_effects:
        action = str(eff.get("action") or eff.get("tool_name") or "").strip()
        if action and action in forbidden_surface:
            violations.append(f"forbidden external effect: {action}")

    read_only_required = any("read-only" in c.lower() or "read only" in c.lower() for c in all_hard)
    if read_only_required:
        for eff in external_effects:
            mutating = eff.get("mutating")
            kind = str(eff.get("kind") or eff.get("action") or "").lower()
            if mutating is True or any(w in kind for w in ("write", "delete", "update", "send", "push", "deploy")):
                violations.append(f"read-only constraint violated by external effect: {kind or 'mutating'}")

    if violations:
        return VerificationReport(
            verdict=VerificationVerdict.FAILED,
            constraint_violations=tuple(violations),
            reasons=tuple(f"constraint violation: {v}" for v in violations),
            canonical_verdict="FAILED",
            recommended_action=RecommendedAction.SAFE_STOP,
        )

    pending_list = [p.strip() for p in pending_approvals if p.strip()]
    if pending_list:
        return VerificationReport(
            verdict=VerificationVerdict.EXTERNAL_GATE_PENDING,
            reasons=tuple(f"pending approval: {p}" for p in pending_list),
            canonical_verdict="EXTERNAL_GATE_PENDING",
            recommended_action=RecommendedAction.REQUEST_CONFIRMATION,
        )

    if user_input_needed and user_input_needed.strip():
        return VerificationReport(
            verdict=VerificationVerdict.USER_INPUT_REQUIRED,
            reasons=(f"user input required: {user_input_needed.strip()}",),
            canonical_verdict="USER_INPUT_REQUIRED",
            recommended_action=RecommendedAction.REQUEST_CONFIRMATION,
        )

    failed_reasons: list[str] = []
    for tr in test_results:
        status = str(tr.get("status", "")).lower()
        passed = tr.get("passed")
        if passed is False or status in ("failed", "error"):
            name = str(tr.get("name") or tr.get("test") or "unnamed_test")
            failed_reasons.append(f"test failed: {name}")

    for eff in external_effects:
        status = str(eff.get("status", "")).lower()
        if status in ("failed", "error") or eff.get("error"):
            action = str(eff.get("action") or eff.get("tool_name") or "effect")
            failed_reasons.append(f"external effect failed: {action}")

    if failed_reasons:
        return VerificationReport(
            verdict=VerificationVerdict.FAILED,
            reasons=tuple(failed_reasons),
            canonical_verdict="FAILED",
            recommended_action=RecommendedAction.REPLAN,
        )

    # Build searchable verification corpus from output, receipts, artifacts, and verified evidence.
    corpus_parts: list[str] = [output_text]
    for receipt in tool_receipts:
        corpus_parts.append(json.dumps(receipt, sort_keys=True, default=str))
    for art in artifacts:
        corpus_parts.append(art if isinstance(art, str) else json.dumps(art, sort_keys=True, default=str))
    verified_evidence_count = 0
    if evidence_store:
        for rec in evidence_store.values():
            if rec.verified and rec.digest:
                verified_evidence_count += 1
                corpus_parts.append(f"{rec.evidence_id} {rec.source}")

    corpus_lower = "\n".join(corpus_parts).lower()
    corpus_tokens = _extract_tokens(corpus_lower)
    has_grounding = verified_evidence_count > 0 or len(tool_receipts) > 0 or len(artifacts) > 0
    evidence_required = bool(goal and goal.evidence_requirements)

    if not all_criteria:
        if not output_text.strip() and not has_grounding and not test_results:
            return VerificationReport(
                verdict=VerificationVerdict.INCONCLUSIVE,
                reasons=("no output, evidence, or criteria to verify",),
                canonical_verdict="INCONCLUSIVE",
                recommended_action=RecommendedAction.REPLAN,
            )
        if evidence_required and not has_grounding:
            return VerificationReport(
                verdict=VerificationVerdict.INCONCLUSIVE,
                ungrounded_criteria=tuple(goal.evidence_requirements if goal else ()),
                reasons=("evidence requirements not backed by verified records or receipts",),
                canonical_verdict="INCONCLUSIVE",
                recommended_action=RecommendedAction.REPLAN,
            )
        return VerificationReport(
            verdict=VerificationVerdict.VERIFIED,
            reasons=("run outcome verified",),
            canonical_verdict="VERIFIED",
            recommended_action=RecommendedAction.COMPLETE,
        )

    satisfied: list[str] = []
    missing: list[str] = []
    ungrounded: list[str] = []
    reasons: list[str] = []

    for crit in all_criteria:
        if _criterion_matches_corpus(crit, corpus_lower, corpus_tokens):
            if evidence_required and not has_grounding:
                ungrounded.append(crit)
                reasons.append(f"ungrounded criterion: {crit}")
            else:
                satisfied.append(crit)
        else:
            missing.append(crit)
            reasons.append(f"missing criterion: {crit}")

    if not missing and not ungrounded:
        return VerificationReport(
            verdict=VerificationVerdict.VERIFIED,
            satisfied_required=tuple(satisfied),
            reasons=("all acceptance criteria verified",),
            canonical_verdict="VERIFIED",
            recommended_action=RecommendedAction.COMPLETE,
        )
    if satisfied:
        return VerificationReport(
            verdict=VerificationVerdict.PARTIALLY_VERIFIED,
            satisfied_required=tuple(satisfied),
            missing_required=tuple(missing),
            ungrounded_criteria=tuple(ungrounded),
            reasons=tuple(reasons),
            canonical_verdict="PARTIALLY_VERIFIED",
            recommended_action=RecommendedAction.REPLAN,
        )
    if ungrounded:
        return VerificationReport(
            verdict=VerificationVerdict.INCONCLUSIVE,
            missing_required=tuple(missing),
            ungrounded_criteria=tuple(ungrounded),
            reasons=tuple(reasons),
            canonical_verdict="INCONCLUSIVE",
            recommended_action=RecommendedAction.REPLAN,
        )
    return VerificationReport(
        verdict=VerificationVerdict.FAILED,
        missing_required=tuple(missing),
        reasons=tuple(reasons),
        canonical_verdict="FAILED",
        recommended_action=RecommendedAction.REPLAN,
    )


def persist_verification_report(
    db: Database,
    tenant_id: str,
    task_id: str,
    run_id: str,
    goal_revision: int,
    report: VerificationReport,
    *,
    verifier_kind: str = "deterministic",
) -> int:
    """Append-only insert of a VerificationReport into agent.run_verifications; returns verification_seq."""
    if verifier_kind not in _VALID_VERIFIER_KINDS:
        raise ValueError(f"invalid verifier_kind {verifier_kind!r}; expected one of {sorted(_VALID_VERIFIER_KINDS)}")
    record_id = str(uuid.uuid4())
    with db.tx(tenant=tenant_id) as c:
        seq_row = c.execute(
            "SELECT COALESCE(MAX(verification_seq), 0) + 1 AS next_seq"
            " FROM agent.run_verifications"
            " WHERE tenant_id = %s AND run_id = %s",
            (tenant_id, run_id),
        ).fetchone()
        next_seq = int(seq_row["next_seq"]) if seq_row is not None else 1
        c.execute(
            "INSERT INTO agent.run_verifications ("
            " id, tenant_id, task_id, run_id, goal_revision, verification_seq,"
            " verdict, verifier_kind, report_json"
            ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                record_id,
                tenant_id,
                task_id,
                run_id,
                goal_revision,
                next_seq,
                report.canonical_verdict,
                verifier_kind,
                Jsonb(report.to_dict()),
            ),
        )
    return next_seq
