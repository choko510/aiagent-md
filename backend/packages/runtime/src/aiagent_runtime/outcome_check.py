"""Outcome checking and independent verification ledger for Agent Runtime (BE-03 / CAMP-A R3 & R16-01)."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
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


class TaskVerificationKind(StrEnum):
    CONVERSATIONAL = "conversational"
    EXECUTION_TASK = "execution_task"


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
_SUCCESS_RECEIPT_STATUSES = frozenset({"done", "confirmed", "succeeded", "completed", "ok"})
_FAILED_RECEIPT_STATUSES = frozenset(
    {"failed", "error", "cancelled", "denied", "rejected", "expired", "stale_goal", "revoked", "budget_exhausted"}
)
_UNSETTLED_RECEIPT_STATUSES = frozenset(
    {"unknown", "sending", "pending", "pending_approval", "queued", "running", "waiting_approval"}
)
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
        "verify",
        "ensure",
        "include",
        "check",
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
    tenant_id: str | None = None
    owner_user_id: str | None = None
    workspace_id: str | None = None
    source_artifact_id: str | None = None
    source_locator: str | None = None
    verification_status: str = "verified"
    revoked: bool = False
    valid_until: str | None = None
    authority_current: bool = True
    goal_revision: int | None = None
    summary_text: str = ""


@dataclass(frozen=True)
class CanonicalEvidenceRef:
    """CAMP-G CanonicalEvidenceV1-compatible reference validated by ResultVerifier (R16-01)."""

    evidence_id: str
    tenant_id: str
    owner_user_id: str
    workspace_id: str
    source_artifact_id: str
    content_digest: str
    verification_status: str = "verified"
    revoked: bool = False
    valid_until: str | None = None
    source_locator: str = ""
    authority_current: bool = True
    goal_revision: int | None = None
    source_artifact_kind: str = "tool_output"
    summary_text: str = ""


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def validate_canonical_evidence(
    ev: CanonicalEvidenceRef | EvidenceRecord,
    *,
    expected_tenant_id: str | None = None,
    expected_owner_user_id: str | None = None,
    expected_workspace_id: str | None = None,
    expected_goal_revision: int | None = None,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Validate CAMP-G CanonicalEvidence authority, tenant/owner/workspace scope, digest, revocation, validity, and goal revision."""
    if isinstance(ev, CanonicalEvidenceRef):
        if not ev.evidence_id.strip():
            return False, "missing_evidence_id"
        if not ev.source_artifact_id.strip():
            return False, "missing_source_artifact_id"
        if not ev.content_digest.strip():
            return False, "missing_content_digest"
        if not ev.source_locator.strip():
            return False, "missing_source_locator"
        if ev.revoked:
            return False, "evidence_revoked"
        if not ev.authority_current:
            return False, "evidence_authority_superseded"
        if ev.verification_status.strip().lower() != "verified":
            return False, f"evidence_unverified:{ev.verification_status}"
        if expected_tenant_id and ev.tenant_id != expected_tenant_id:
            return False, "evidence_tenant_mismatch"
        if expected_owner_user_id and ev.owner_user_id != expected_owner_user_id:
            return False, "evidence_owner_mismatch"
        if expected_workspace_id and ev.workspace_id != expected_workspace_id:
            return False, "evidence_workspace_mismatch"
        if (
            expected_goal_revision is not None
            and ev.goal_revision is not None
            and ev.goal_revision != expected_goal_revision
        ):
            return False, "evidence_goal_revision_mismatch"
        if ev.valid_until is not None:
            exp_dt = _parse_iso_dt(ev.valid_until)
            cur_dt = now or datetime.now(UTC)
            if exp_dt is None or exp_dt < cur_dt:
                return False, "evidence_expired"
        return True, "ok"

    # Legacy EvidenceRecord with optional extended authority attributes
    if not ev.verified or not ev.digest.strip():
        return False, "evidence_unverified_or_missing_digest"
    if ev.revoked or ev.verification_status.strip().lower() != "verified":
        return False, f"evidence_invalid_status:{ev.verification_status}"
    if not ev.authority_current:
        return False, "evidence_authority_superseded"
    if expected_tenant_id and ev.tenant_id is not None and ev.tenant_id != expected_tenant_id:
        return False, "evidence_tenant_mismatch"
    if expected_owner_user_id and ev.owner_user_id is not None and ev.owner_user_id != expected_owner_user_id:
        return False, "evidence_owner_mismatch"
    if expected_workspace_id and ev.workspace_id is not None and ev.workspace_id != expected_workspace_id:
        return False, "evidence_workspace_mismatch"
    if (
        expected_goal_revision is not None
        and ev.goal_revision is not None
        and ev.goal_revision != expected_goal_revision
    ):
        return False, "evidence_goal_revision_mismatch"
    if ev.valid_until is not None:
        exp_dt = _parse_iso_dt(ev.valid_until)
        cur_dt = now or datetime.now(UTC)
        if exp_dt is None or exp_dt < cur_dt:
            return False, "evidence_expired"
    return True, "ok"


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
    task_kind: TaskVerificationKind = TaskVerificationKind.CONVERSATIONAL
    rejected_evidence: tuple[str, ...] = ()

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
            "task_kind": self.task_kind.value,
            "satisfied_required": list(self.satisfied_required),
            "missing_required": list(self.missing_required),
            "ungrounded_criteria": list(self.ungrounded_criteria),
            "constraint_violations": list(self.constraint_violations),
            "rejected_evidence": list(self.rejected_evidence),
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
                task_kind=TaskVerificationKind.EXECUTION_TASK,
            )
        if not criteria:
            return VerificationReport(
                verdict=VerificationVerdict.UNKNOWN,
                reasons=("no criteria",),
                canonical_verdict="INCONCLUSIVE",
                recommended_action=RecommendedAction.REPLAN,
                task_kind=TaskVerificationKind.EXECUTION_TASK,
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
                    if eid in evidence_store and validate_canonical_evidence(evidence_store[eid])[0]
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
                task_kind=TaskVerificationKind.EXECUTION_TASK,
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
                task_kind=TaskVerificationKind.EXECUTION_TASK,
            )
        return VerificationReport(
            verdict=VerificationVerdict.VERIFIED,
            satisfied_required=tuple(ok_req),
            reasons=("all required criteria verified",),
            canonical_verdict="VERIFIED",
            recommended_action=RecommendedAction.COMPLETE,
            task_kind=TaskVerificationKind.EXECUTION_TASK,
        )


def _extract_tokens(text: str) -> set[str]:
    ascii_toks = {tok for tok in re.findall(r"[a-z0-9_.-]{3,}", text.lower()) if tok not in _STOPWORDS}
    cjk_toks = set(re.findall(r"[\u3040-\u30ff\u4e00-\u9fff]{2,}", text))
    return ascii_toks | cjk_toks


def _criterion_matches_evidence_item(
    criterion: str,
    *,
    successful_receipts: Sequence[dict[str, Any]],
    verified_artifacts: Sequence[dict[str, Any]],
    passing_tests: Sequence[dict[str, Any]],
    valid_evidence: Sequence[tuple[str, str]],
    plan_completed: bool,
) -> tuple[bool, str]:
    """Verify one acceptance criterion strictly against independent execution evidence (NEVER LLM output_text)."""
    raw = criterion.strip()
    lower = raw.lower()
    if not raw:
        return True, "empty"

    # Machine-verifiable typed prefixes: tool:<name>, artifact:<name/sha>, file:<name>, test:pass, effect:confirmed, evidence:<id>, plan:completed
    if lower.startswith("tool:"):
        target = lower.split(":", 1)[1].strip()
        for rec in successful_receipts:
            tname = str(rec.get("tool_name") or rec.get("tool") or "").strip().lower()
            if tname == target:
                return True, f"tool_receipt:{tname}"
        return False, f"missing_tool_receipt:{target}"

    if lower.startswith(("artifact:", "file:")):
        target = lower.split(":", 1)[1].strip()
        for art in verified_artifacts:
            blob = json.dumps(art, sort_keys=True, default=str).lower()
            if target in blob:
                return True, f"artifact:{target}"
        return False, f"missing_artifact:{target}"

    if lower.startswith("test:"):
        target = lower.split(":", 1)[1].strip()
        if not passing_tests:
            return False, "missing_passing_tests"
        if target in ("pass", "passed", "all", "ok"):
            return True, "tests_passed"
        for tr in passing_tests:
            blob = json.dumps(tr, sort_keys=True, default=str).lower()
            if target in blob:
                return True, f"test_passed:{target}"
        return False, f"missing_test:{target}"

    if lower.startswith("evidence:"):
        target = lower.split(":", 1)[1].strip()
        for eid, _ in valid_evidence:
            if eid.lower() == target:
                return True, f"canonical_evidence:{eid}"
        return False, f"missing_canonical_evidence:{target}"

    if lower.startswith("plan:"):
        return (True, "plan_completed") if plan_completed else (False, "plan_incomplete")

    # General criterion: must match at least one independent verified evidence record/receipt/artifact/test
    independent_items: list[tuple[str, str]] = []
    for rec in successful_receipts:
        independent_items.append(("receipt", json.dumps(rec, sort_keys=True, default=str)))
    for art in verified_artifacts:
        independent_items.append(("artifact", json.dumps(art, sort_keys=True, default=str)))
    for tr in passing_tests:
        independent_items.append(("test", json.dumps(tr, sort_keys=True, default=str)))
    for eid, txt in valid_evidence:
        independent_items.append((f"evidence:{eid}", txt))

    if not independent_items:
        return False, "no_independent_evidence"

    crit_tokens = _extract_tokens(raw)
    if not crit_tokens:
        return False, "criterion_not_verifiable_against_evidence"

    # Require direct match against a single evidence item (or union of verified evidence items, never output_text).
    # Unrelated receipts with zero token overlap are rejected.
    matched_tokens: set[str] = set()
    matched_sources: list[str] = []
    for src, text in independent_items:
        item_lower = text.lower()
        if lower in item_lower:
            return True, src
        item_tokens = _extract_tokens(text)
        overlap = crit_tokens & item_tokens
        if overlap:
            matched_tokens |= overlap
            matched_sources.append(src)
    if crit_tokens.issubset(matched_tokens):
        return True, ",".join(matched_sources[:3])
    return False, "evidence_mismatch"


def classify_task_verification_kind(
    *,
    goal: GoalSpec | None = None,
    acceptance_criteria: Sequence[str] = (),
    external_effects: Sequence[dict[str, Any]] = (),
    artifacts: Sequence[dict[str, Any] | str] = (),
    test_results: Sequence[dict[str, Any]] = (),
    canonical_evidence: Sequence[CanonicalEvidenceRef] = (),
    evidence_store: dict[str, EvidenceRecord] | None = None,
    plan_incomplete_steps: Sequence[str] = (),
    plan_step_count: int = 0,
) -> TaskVerificationKind:
    """Distinguish lightweight conversational chat from execution tasks requiring independent evidence (R16-01)."""
    if (
        acceptance_criteria
        or external_effects
        or artifacts
        or test_results
        or canonical_evidence
        or evidence_store
        or plan_incomplete_steps
        or plan_step_count > 1
    ):
        return TaskVerificationKind.EXECUTION_TASK
    if goal is not None and (
        goal.acceptance_criteria
        or goal.evidence_requirements
        or goal.required_approvals
        or goal.forbidden_actions
        or goal.forbidden_tools
        or goal.allowed_tools is not None
    ):
        return TaskVerificationKind.EXECUTION_TASK
    return TaskVerificationKind.CONVERSATIONAL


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
    canonical_evidence: Sequence[CanonicalEvidenceRef] = (),
    budget_exceeded: bool = False,
    pending_approvals: Sequence[str] = (),
    user_input_needed: str | None = None,
    constraint_violations: Sequence[str] = (),
    plan_incomplete_steps: Sequence[str] = (),
    plan_step_count: int = 0,
    subagent_failures: Sequence[str] = (),
    expected_tenant_id: str | None = None,
    expected_owner_user_id: str | None = None,
    expected_workspace_id: str | None = None,
    expected_goal_revision: int | None = None,
    now: datetime | None = None,
) -> VerificationReport:
    """Independent run-level verifier producing one of 6 canonical verdicts (never trusts LLM self-attestation)."""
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

    task_kind = classify_task_verification_kind(
        goal=goal,
        acceptance_criteria=all_criteria,
        external_effects=external_effects,
        artifacts=artifacts,
        test_results=test_results,
        canonical_evidence=canonical_evidence,
        evidence_store=evidence_store,
        plan_incomplete_steps=plan_incomplete_steps,
        plan_step_count=plan_step_count,
    )

    violations: list[str] = [v.strip() for v in constraint_violations if v.strip()]
    if budget_exceeded:
        violations.append("budget_exceeded")

    forbidden_surface = (goal.forbidden_tools | goal.forbidden_actions) if goal else frozenset()
    allowed_surface = goal.allowed_tools if goal else None

    successful_receipts: list[dict[str, Any]] = []
    unsettled_effects: list[str] = []
    failed_reasons: list[str] = []

    for receipt in tool_receipts:
        tname = str(receipt.get("tool_name") or receipt.get("tool") or "").strip()
        status = str(receipt.get("status") or receipt.get("status_code") or "").strip().lower()
        if tname:
            if tname in forbidden_surface:
                violations.append(f"forbidden tool executed: {tname}")
            if allowed_surface is not None and tname not in allowed_surface:
                violations.append(f"tool outside allowed_tools: {tname}")
        if status in _SUCCESS_RECEIPT_STATUSES and not receipt.get("error"):
            successful_receipts.append(receipt)
        elif status in _UNSETTLED_RECEIPT_STATUSES:
            unsettled_effects.append(f"{tname or 'tool'}:{status}")
        elif status in _FAILED_RECEIPT_STATUSES or receipt.get("error"):
            failed_reasons.append(f"tool failed ({status or 'error'}): {tname or 'tool'}")
        else:
            unsettled_effects.append(f"{tname or 'tool'}:{status or 'missing_status'}")

    for eff in external_effects:
        action = str(eff.get("action") or eff.get("tool_name") or "").strip()
        status = str(eff.get("status") or eff.get("status_code") or "").strip().lower()
        if action and action in forbidden_surface:
            violations.append(f"forbidden external effect: {action}")
        if status in _SUCCESS_RECEIPT_STATUSES and not eff.get("error"):
            pass
        elif status in _UNSETTLED_RECEIPT_STATUSES:
            unsettled_effects.append(f"{action or 'effect'}:{status}")
        elif status in _FAILED_RECEIPT_STATUSES or eff.get("error"):
            failed_reasons.append(f"external effect failed ({status or 'error'}): {action or 'effect'}")
        else:
            unsettled_effects.append(f"{action or 'effect'}:{status or 'missing_status'}")

    read_only_required = any(
        any(tok in c.lower() for tok in ("read-only", "read only", "読み取り専用", "変更禁止")) for c in all_hard
    )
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
            task_kind=task_kind,
        )

    pending_list = [p.strip() for p in pending_approvals if p.strip()]
    if pending_list:
        return VerificationReport(
            verdict=VerificationVerdict.EXTERNAL_GATE_PENDING,
            reasons=tuple(f"pending approval: {p}" for p in pending_list),
            canonical_verdict="EXTERNAL_GATE_PENDING",
            recommended_action=RecommendedAction.REQUEST_CONFIRMATION,
            task_kind=task_kind,
        )

    if user_input_needed and user_input_needed.strip():
        return VerificationReport(
            verdict=VerificationVerdict.USER_INPUT_REQUIRED,
            reasons=(f"user input required: {user_input_needed.strip()}",),
            canonical_verdict="USER_INPUT_REQUIRED",
            recommended_action=RecommendedAction.REQUEST_CONFIRMATION,
            task_kind=task_kind,
        )

    passing_tests: list[dict[str, Any]] = []
    for tr in test_results:
        status = str(tr.get("status", "")).lower()
        passed = tr.get("passed")
        if passed is False or status in ("failed", "error"):
            name = str(tr.get("name") or tr.get("test") or "unnamed_test")
            failed_reasons.append(f"test failed: {name}")
        elif passed is True or status in ("passed", "ok", "succeeded"):
            passing_tests.append(tr)

    for sf in subagent_failures:
        if sf.strip():
            failed_reasons.append(f"subagent failed: {sf.strip()}")

    if failed_reasons:
        return VerificationReport(
            verdict=VerificationVerdict.FAILED,
            reasons=tuple(failed_reasons),
            canonical_verdict="FAILED",
            recommended_action=RecommendedAction.REPLAN,
            task_kind=task_kind,
        )

    if unsettled_effects:
        return VerificationReport(
            verdict=VerificationVerdict.INCONCLUSIVE,
            reasons=tuple(f"unsettled effect: {u}" for u in unsettled_effects),
            canonical_verdict="INCONCLUSIVE",
            recommended_action=RecommendedAction.REQUEST_CONFIRMATION,
            task_kind=task_kind,
        )

    # Validate artifacts (must have real content digest/sha256 or verified flag when dict)
    verified_artifacts: list[dict[str, Any]] = []
    for art in artifacts:
        if isinstance(art, dict):
            has_hash = bool(str(art.get("sha256") or art.get("content_hash") or art.get("digest") or "").strip())
            if art.get("verified") is False:
                continue
            if has_hash or art.get("verified") is True or art.get("artifact_id"):
                verified_artifacts.append(art)
        elif isinstance(art, str) and art.strip():
            verified_artifacts.append({"name": art.strip()})

    # Validate CanonicalEvidence and EvidenceRecord entries strictly
    valid_evidence: list[tuple[str, str]] = []
    rejected_evidence: list[str] = []
    for cev in canonical_evidence:
        ok, reason = validate_canonical_evidence(
            cev,
            expected_tenant_id=expected_tenant_id,
            expected_owner_user_id=expected_owner_user_id,
            expected_workspace_id=expected_workspace_id,
            expected_goal_revision=expected_goal_revision,
            now=now,
        )
        if ok:
            valid_evidence.append(
                (cev.evidence_id, f"{cev.evidence_id} {cev.source_artifact_id} {cev.source_locator} {cev.summary_text}")
            )
        else:
            rejected_evidence.append(f"{cev.evidence_id}:{reason}")

    if evidence_store:
        for rec in evidence_store.values():
            ok, reason = validate_canonical_evidence(
                rec,
                expected_tenant_id=expected_tenant_id,
                expected_owner_user_id=expected_owner_user_id,
                expected_workspace_id=expected_workspace_id,
                expected_goal_revision=expected_goal_revision,
                now=now,
            )
            if ok:
                valid_evidence.append((rec.evidence_id, f"{rec.evidence_id} {rec.source} {rec.summary_text}"))
            else:
                rejected_evidence.append(f"{rec.evidence_id}:{reason}")

    has_independent_grounding = (
        len(valid_evidence) > 0 or len(successful_receipts) > 0 or len(verified_artifacts) > 0 or len(passing_tests) > 0
    )
    evidence_required = bool(goal and goal.evidence_requirements)
    incomplete_steps = [s.strip() for s in plan_incomplete_steps if s.strip()]
    plan_completed = len(incomplete_steps) == 0

    if not all_criteria:
        if task_kind == TaskVerificationKind.CONVERSATIONAL:
            if not output_text.strip() and not has_independent_grounding:
                return VerificationReport(
                    verdict=VerificationVerdict.INCONCLUSIVE,
                    reasons=("empty response with no execution evidence",),
                    canonical_verdict="INCONCLUSIVE",
                    recommended_action=RecommendedAction.REPLAN,
                    task_kind=task_kind,
                    rejected_evidence=tuple(rejected_evidence),
                )
            return VerificationReport(
                verdict=VerificationVerdict.VERIFIED,
                reasons=("conversational response verified",),
                canonical_verdict="VERIFIED",
                recommended_action=RecommendedAction.COMPLETE,
                task_kind=task_kind,
                rejected_evidence=tuple(rejected_evidence),
            )

        # EXECUTION_TASK with no explicit criteria
        if incomplete_steps:
            return VerificationReport(
                verdict=VerificationVerdict.PARTIALLY_VERIFIED,
                missing_required=tuple(incomplete_steps),
                reasons=tuple(f"incomplete plan step: {s}" for s in incomplete_steps),
                canonical_verdict="PARTIALLY_VERIFIED",
                recommended_action=RecommendedAction.REPLAN,
                task_kind=task_kind,
                rejected_evidence=tuple(rejected_evidence),
            )
        if evidence_required and not (valid_evidence or successful_receipts or verified_artifacts):
            return VerificationReport(
                verdict=VerificationVerdict.INCONCLUSIVE,
                ungrounded_criteria=tuple(goal.evidence_requirements if goal else ()),
                reasons=("evidence requirements not backed by valid canonical evidence, receipts, or artifacts",),
                canonical_verdict="INCONCLUSIVE",
                recommended_action=RecommendedAction.REPLAN,
                task_kind=task_kind,
                rejected_evidence=tuple(rejected_evidence),
            )
        if rejected_evidence and not has_independent_grounding:
            return VerificationReport(
                verdict=VerificationVerdict.INCONCLUSIVE,
                reasons=tuple(f"rejected evidence: {r}" for r in rejected_evidence),
                canonical_verdict="INCONCLUSIVE",
                recommended_action=RecommendedAction.REPLAN,
                task_kind=task_kind,
                rejected_evidence=tuple(rejected_evidence),
            )
        if not output_text.strip() and not has_independent_grounding:
            return VerificationReport(
                verdict=VerificationVerdict.INCONCLUSIVE,
                reasons=("no output or independent evidence to verify",),
                canonical_verdict="INCONCLUSIVE",
                recommended_action=RecommendedAction.REPLAN,
                task_kind=task_kind,
                rejected_evidence=tuple(rejected_evidence),
            )
        return VerificationReport(
            verdict=VerificationVerdict.VERIFIED,
            reasons=("execution outcome verified",),
            canonical_verdict="VERIFIED",
            recommended_action=RecommendedAction.COMPLETE,
            task_kind=task_kind,
            rejected_evidence=tuple(rejected_evidence),
        )

    # EXECUTION_TASK with explicit acceptance criteria: NEVER trust LLM output_text alone!
    satisfied: list[str] = []
    missing: list[str] = []
    ungrounded: list[str] = []
    reasons: list[str] = []

    for crit in all_criteria:
        matched, detail = _criterion_matches_evidence_item(
            crit,
            successful_receipts=successful_receipts,
            verified_artifacts=verified_artifacts,
            passing_tests=passing_tests,
            valid_evidence=valid_evidence,
            plan_completed=plan_completed,
        )
        if matched:
            satisfied.append(crit)
        elif detail == "no_independent_evidence":
            ungrounded.append(crit)
            reasons.append(f"ungrounded criterion (LLM self-attestation rejected): {crit}")
        else:
            missing.append(crit)
            reasons.append(f"unverified criterion ({detail}): {crit}")

    if incomplete_steps:
        for s in incomplete_steps:
            missing.append(f"plan_step:{s}")
            reasons.append(f"incomplete plan step: {s}")

    if not missing and not ungrounded:
        return VerificationReport(
            verdict=VerificationVerdict.VERIFIED,
            satisfied_required=tuple(satisfied),
            reasons=("all acceptance criteria independently verified",),
            canonical_verdict="VERIFIED",
            recommended_action=RecommendedAction.COMPLETE,
            task_kind=task_kind,
            rejected_evidence=tuple(rejected_evidence),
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
            task_kind=task_kind,
            rejected_evidence=tuple(rejected_evidence),
        )
    if ungrounded and not missing:
        return VerificationReport(
            verdict=VerificationVerdict.INCONCLUSIVE,
            missing_required=tuple(missing),
            ungrounded_criteria=tuple(ungrounded),
            reasons=tuple(reasons),
            canonical_verdict="INCONCLUSIVE",
            recommended_action=RecommendedAction.REPLAN,
            task_kind=task_kind,
            rejected_evidence=tuple(rejected_evidence),
        )
    return VerificationReport(
        verdict=VerificationVerdict.FAILED,
        missing_required=tuple(missing),
        ungrounded_criteria=tuple(ungrounded),
        reasons=tuple(reasons),
        canonical_verdict="FAILED",
        recommended_action=RecommendedAction.REPLAN,
        task_kind=task_kind,
        rejected_evidence=tuple(rejected_evidence),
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
