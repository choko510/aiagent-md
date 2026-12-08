"""Outcome checking for Agent Runtime (BE-03)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class VerificationVerdict(StrEnum):
    VERIFIED = "verified"
    PARTIAL = "partial"
    UNKNOWN = "unknown"
    REJECTED = "rejected"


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
            )
        if not criteria:
            return VerificationReport(verdict=VerificationVerdict.UNKNOWN, reasons=("no criteria",))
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
        )
