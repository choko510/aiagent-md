"""Opportunity Radar (12-01: RAD-001..RAD-020).

Executes bounded DiscoveryPlans with explicit exploration slots beyond known watchlist IDs,
enforces provider admission & resource caps, compares prices ONLY when entity identity and
condition match, discloses unexplored regions/coverage, and never auto-purchases/notifies/watches.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from aiagent_domain import sha256_hex
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .adapters import from_search_results, from_web_fetch
from .contracts import EntityKind, IntelligenceError, Principal, SourceRecord, ensure_utc
from .decision_risk import DecisionRiskResult, PriceComponent, ScenarioInput, evaluate_decision_risk
from .entity_resolution import ResolutionPolicy, compare_records
from .reliability import AdmissionStatus

SlotStrategy = Literal["category", "deal_feed", "search_expansion", "changed_collection"]
DiscoveryStatus = Literal[
    "QUEUED",
    "PLANNED",
    "RUNNING",
    "VERIFYING",
    "PARTIAL",
    "COMPLETED",
    "COMPLETED_EMPTY",
    "EXHAUSTED",
    "CANCELLED",
    "FAILED",
]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DiscoverySlot(_StrictModel):
    provider_id: str = Field(min_length=1, max_length=128)
    strategy: SlotStrategy
    query: str = Field(min_length=1, max_length=512)
    region: str = Field(default="JP", min_length=1, max_length=32)
    category: str = Field(default="general", min_length=1, max_length=128)
    entity_kind: EntityKind = "product"
    is_exploration: bool = False
    admission: AdmissionStatus = "ALLOWED"
    page_cursor: str | None = Field(default=None, max_length=2048)

    def slot_key(self, tenant_id: str, plan_id: str, strategy_version: str) -> str:
        return sha256_hex(
            "|".join(
                [
                    tenant_id,
                    plan_id,
                    strategy_version,
                    self.provider_id,
                    self.strategy,
                    self.query,
                    self.region,
                    self.page_cursor or "",
                ]
            )
        )


class DiscoveryPlan(_StrictModel):
    schema_version: Literal["1.0"] = "1.0"
    plan_id: str = Field(min_length=1, max_length=128)
    tenant_id: str = Field(min_length=1, max_length=128)
    owner_user_id: str = Field(min_length=1, max_length=128)
    workspace_id: str = Field(min_length=1, max_length=128)
    goal_revision: int = Field(default=1, ge=1)
    target_classes: tuple[EntityKind, ...] = ("product",)
    regions: tuple[str, ...] = ("JP",)
    excluded_sources: tuple[str, ...] = ()
    excluded_categories: tuple[str, ...] = ()
    slots: tuple[DiscoverySlot, ...] = Field(min_length=1, max_length=100)
    max_requests: int = Field(default=20, ge=1, le=200)
    max_candidates: int = Field(default=100, ge=1, le=500)
    max_exploration_slots: int = Field(default=10, ge=0, le=50)
    target_currency: str = Field(default="JPY", min_length=3, max_length=3)
    min_profit_minor: int | None = None
    deadline_at: datetime
    strategy_version: str = Field(default="radar.v1", max_length=64)

    @field_validator("deadline_at", mode="before")
    @classmethod
    def _val_dl(cls, v: Any) -> datetime | None:
        return ensure_utc(v, field_name="deadline_at")


class RadarProviderAdapter(Protocol):
    """Read-only provider adapter returning candidate SourceRecords for an admitted DiscoverySlot."""

    def fetch_slot(self, slot: DiscoverySlot, *, principal: Principal, max_items: int) -> list[SourceRecord]: ...


class SearchFetchRadarAdapter:
    """Real input path wrapping existing search / http_fetch structured payloads into SourceRecords."""

    def __init__(
        self,
        *,
        search_payloads: dict[str, dict[str, Any]] | None = None,
        fetch_payloads: dict[str, dict[str, Any]] | None = None,
        records_by_slot_query: dict[str, list[SourceRecord]] | None = None,
    ) -> None:
        self.search_payloads = search_payloads or {}
        self.fetch_payloads = fetch_payloads or {}
        self.records_by_slot_query = records_by_slot_query or {}

    def fetch_slot(self, slot: DiscoverySlot, *, principal: Principal, max_items: int) -> list[SourceRecord]:
        out: list[SourceRecord] = []
        if slot.query in self.records_by_slot_query:
            for rec in self.records_by_slot_query[slot.query][:max_items]:
                rec.assert_principal(principal)
                out.append(rec)
        if slot.query in self.search_payloads:
            out.extend(
                from_search_results(
                    self.search_payloads[slot.query],
                    principal=principal,
                    query=slot.query,
                    entity_kind=slot.entity_kind,
                    max_items=max_items,
                )
            )
        if slot.query in self.fetch_payloads:
            out.append(
                from_web_fetch(
                    self.fetch_payloads[slot.query],
                    principal=principal,
                    source_id=slot.provider_id,
                    entity_kind=slot.entity_kind,
                )
            )
        return out[:max_items]


@dataclass(frozen=True, slots=True)
class RadarCandidateEntry:
    candidate_key: str
    slot_key: str
    record_key: str
    source_id: str
    title: str
    entity_kind: EntityKind
    stage: Literal["VERIFIED", "NEEDS_REVIEW", "EXCLUDED"]
    exclusion_reason: str | None
    decision_risk: dict[str, Any] | None
    evidence_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidateKey": self.candidate_key,
            "slotKey": self.slot_key,
            "recordKey": self.record_key,
            "sourceId": self.source_id,
            "title": self.title,
            "entityKind": self.entity_kind,
            "stage": self.stage,
            "exclusionReason": self.exclusion_reason,
            "decisionRisk": self.decision_risk,
            "evidenceId": self.evidence_id,
        }


@dataclass(frozen=True, slots=True)
class DiscoveryOutcome:
    plan_id: str
    goal_revision: int
    status: DiscoveryStatus
    seen_candidates: int
    unique_candidates: int
    verified_opportunities: tuple[RadarCandidateEntry, ...]
    needs_review: tuple[RadarCandidateEntry, ...]
    excluded_candidates: tuple[RadarCandidateEntry, ...]
    explored_slots: tuple[str, ...]
    unexplored_slots: tuple[dict[str, str], ...]
    coverage_ratio: float
    bias_warnings: tuple[str, ...]
    auto_purchase_executed: Literal[False]
    auto_notify_executed: Literal[False]
    auto_watch_registered: Literal[False]
    computed_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "planId": self.plan_id,
            "goalRevision": self.goal_revision,
            "status": self.status,
            "seenCandidates": self.seen_candidates,
            "uniqueCandidates": self.unique_candidates,
            "verifiedOpportunities": [c.to_dict() for c in self.verified_opportunities],
            "needsReview": [c.to_dict() for c in self.needs_review],
            "excludedCandidates": [c.to_dict() for c in self.excluded_candidates],
            "exploredSlots": list(self.explored_slots),
            "unexploredSlots": list(self.unexplored_slots),
            "coverageRatio": self.coverage_ratio,
            "biasWarnings": list(self.bias_warnings),
            "autoPurchaseExecuted": self.auto_purchase_executed,
            "autoNotifyExecuted": self.auto_notify_executed,
            "autoWatchRegistered": self.auto_watch_registered,
            "computedAt": self.computed_at.isoformat(),
        }


def execute_discovery_plan(
    plan: DiscoveryPlan,
    *,
    principal: Principal,
    adapter: RadarProviderAdapter,
    reference_records: Sequence[SourceRecord] = (),
    resolution_policy: ResolutionPolicy | None = None,
    cancelled: bool = False,
    current_goal_revision: int | None = None,
    now: datetime | None = None,
) -> DiscoveryOutcome:
    """Execute a bounded DiscoveryPlan against admitted slots with strict identity & condition gating."""
    if (plan.tenant_id, plan.owner_user_id, plan.workspace_id) != principal.scope_key():
        raise IntelligenceError("CROSS_OWNER_DENIED", "discovery plan belongs to another owner", http_status=404)
    for ref in reference_records:
        ref.assert_principal(principal)

    eval_now = ensure_utc(now, field_name="now") or datetime.now(UTC)

    explored: list[str] = []
    unexplored: list[dict[str, str]] = []
    seen_candidates = 0
    unique_map: dict[str, tuple[str, SourceRecord]] = {}
    excluded: list[RadarCandidateEntry] = []
    bias_warnings: list[str] = []

    if cancelled or (current_goal_revision is not None and current_goal_revision != plan.goal_revision):
        return DiscoveryOutcome(
            plan_id=plan.plan_id,
            goal_revision=plan.goal_revision,
            status="CANCELLED",
            seen_candidates=0,
            unique_candidates=0,
            verified_opportunities=(),
            needs_review=(),
            excluded_candidates=(),
            explored_slots=(),
            unexplored_slots=tuple(
                {
                    "slotKey": s.slot_key(plan.tenant_id, plan.plan_id, plan.strategy_version),
                    "reason": "CANCELLED_OR_STALE_GOAL",
                }
                for s in plan.slots
            ),
            coverage_ratio=0.0,
            bias_warnings=("CANCELLED_BEFORE_DISPATCH",),
            auto_purchase_executed=False,
            auto_notify_executed=False,
            auto_watch_registered=False,
            computed_at=eval_now,
        )

    requests_used = 0
    exploration_used = 0
    exhausted = False
    partial = False

    excluded_sources = {s.lower() for s in plan.excluded_sources}
    excluded_cats = {c.lower() for c in plan.excluded_categories}

    for slot in plan.slots:
        skey = slot.slot_key(plan.tenant_id, plan.plan_id, plan.strategy_version)
        if eval_now > plan.deadline_at:
            unexplored.append({"slotKey": skey, "reason": "DEADLINE_EXCEEDED"})
            exhausted = True
            continue
        if requests_used >= plan.max_requests:
            unexplored.append({"slotKey": skey, "reason": "MAX_REQUESTS_REACHED"})
            exhausted = True
            continue
        if len(unique_map) >= plan.max_candidates:
            unexplored.append({"slotKey": skey, "reason": "MAX_CANDIDATES_REACHED"})
            exhausted = True
            continue
        if slot.is_exploration and exploration_used >= plan.max_exploration_slots:
            unexplored.append({"slotKey": skey, "reason": "MAX_EXPLORATION_SLOTS_REACHED"})
            partial = True
            continue
        if slot.provider_id.lower() in excluded_sources:
            unexplored.append({"slotKey": skey, "reason": "SOURCE_EXCLUDED_BY_USER"})
            partial = True
            continue
        if slot.category.lower() in excluded_cats:
            unexplored.append({"slotKey": skey, "reason": "CATEGORY_EXCLUDED_BY_USER"})
            partial = True
            continue
        if slot.entity_kind not in plan.target_classes:
            unexplored.append({"slotKey": skey, "reason": "CLASS_OUTSIDE_GOAL"})
            partial = True
            continue
        if slot.admission != "ALLOWED":
            unexplored.append({"slotKey": skey, "reason": f"PROVIDER_NOT_ENTITLED:{slot.admission}"})
            partial = True
            continue

        requests_used += 1
        if slot.is_exploration:
            exploration_used += 1
        explored.append(skey)

        remaining_cap = plan.max_candidates - len(unique_map)
        fetched = adapter.fetch_slot(slot, principal=principal, max_items=max(1, remaining_cap))
        for rec in fetched:
            seen_candidates += 1
            rec.assert_principal(principal)
            if rec.source_id.lower() in excluded_sources:
                ckey = sha256_hex(f"{plan.tenant_id}|{rec.record_key()}")
                excluded.append(
                    RadarCandidateEntry(
                        candidate_key=ckey,
                        slot_key=skey,
                        record_key=rec.record_key(),
                        source_id=rec.source_id,
                        title=rec.title,
                        entity_kind=rec.entity_kind,
                        stage="EXCLUDED",
                        exclusion_reason="EXCLUDED_SOURCE",
                        decision_risk=None,
                        evidence_id=rec.evidence_ref.evidence_id,
                    )
                )
                continue
            ckey = sha256_hex(f"{plan.tenant_id}|{rec.record_key()}")
            if ckey not in unique_map and len(unique_map) < plan.max_candidates:
                unique_map[ckey] = (skey, rec)

    if unexplored:
        bias_warnings.append("PARTIAL_UNEXPLORED_FRONTIER_PRESENT")
    if exploration_used == 0 and any(s.is_exploration for s in plan.slots):
        bias_warnings.append("NO_EXPLORATION_SLOTS_EXECUTED")

    verified: list[RadarCandidateEntry] = []
    needs_review: list[RadarCandidateEntry] = []
    pol = resolution_policy or ResolutionPolicy()

    for ckey, (skey, cand_rec) in unique_map.items():
        if cand_rec.acquisition_outcome != "SUCCESS":
            excluded.append(
                RadarCandidateEntry(
                    candidate_key=ckey,
                    slot_key=skey,
                    record_key=cand_rec.record_key(),
                    source_id=cand_rec.source_id,
                    title=cand_rec.title,
                    entity_kind=cand_rec.entity_kind,
                    stage="EXCLUDED",
                    exclusion_reason=f"ACQUISITION_FAILED:{cand_rec.acquisition_outcome}",
                    decision_risk=None,
                    evidence_id=cand_rec.evidence_ref.evidence_id,
                )
            )
            continue

        if not reference_records:
            # No reference sell/catalog record to compare against; candidate remains NEEDS_REVIEW (not verified profit!).
            needs_review.append(
                RadarCandidateEntry(
                    candidate_key=ckey,
                    slot_key=skey,
                    record_key=cand_rec.record_key(),
                    source_id=cand_rec.source_id,
                    title=cand_rec.title,
                    entity_kind=cand_rec.entity_kind,
                    stage="NEEDS_REVIEW",
                    exclusion_reason="NO_MATCHED_COUNTERPART_FOR_COMPARISON",
                    decision_risk=None,
                    evidence_id=cand_rec.evidence_ref.evidence_id,
                )
            )
            continue

        best_match: tuple[SourceRecord, Any] | None = None
        last_reason = "IDENTITY_UNRESOLVED"
        for ref_rec in reference_records:
            cmp = compare_records(cand_rec, ref_rec, policy=pol)
            if cmp.decision == "MATCH":
                # Price comparison ONLY when identity AND condition match!
                if cand_rec.condition != ref_rec.condition and "UNKNOWN" in (cand_rec.condition, ref_rec.condition):
                    last_reason = "CONDITION_UNVERIFIED_CANNOT_COMPARE"
                    continue
                if cand_rec.condition != ref_rec.condition:
                    last_reason = "CONDITION_MISMATCH"
                    continue
                best_match = (ref_rec, cmp)
                break
            if cmp.decision == "REJECT":
                last_reason = f"IDENTITY_REJECTED:{','.join(cmp.veto_codes)}"
            elif cmp.decision == "REVIEW":
                last_reason = f"IDENTITY_REVIEW_REQUIRED:{','.join(cmp.reasons)}"

        if best_match is None:
            if last_reason.startswith("IDENTITY_REJECTED") or last_reason == "CONDITION_MISMATCH":
                excluded.append(
                    RadarCandidateEntry(
                        candidate_key=ckey,
                        slot_key=skey,
                        record_key=cand_rec.record_key(),
                        source_id=cand_rec.source_id,
                        title=cand_rec.title,
                        entity_kind=cand_rec.entity_kind,
                        stage="EXCLUDED",
                        exclusion_reason=last_reason,
                        decision_risk=None,
                        evidence_id=cand_rec.evidence_ref.evidence_id,
                    )
                )
            else:
                needs_review.append(
                    RadarCandidateEntry(
                        candidate_key=ckey,
                        slot_key=skey,
                        record_key=cand_rec.record_key(),
                        source_id=cand_rec.source_id,
                        title=cand_rec.title,
                        entity_kind=cand_rec.entity_kind,
                        stage="NEEDS_REVIEW",
                        exclusion_reason=last_reason,
                        decision_risk=None,
                        evidence_id=cand_rec.evidence_ref.evidence_id,
                    )
                )
            continue

        ref_rec, cmp = best_match
        buy_money = cand_rec.money()
        sell_money = ref_rec.money()
        buy_confirmed = (
            buy_money is not None
            and cand_rec.provenance == "VERIFIED_ACQUISITION"
            and cand_rec.price_role == "purchase_offer"
        )
        sell_confirmed = (
            sell_money is not None
            and ref_rec.provenance == "VERIFIED_ACQUISITION"
            and ref_rec.price_role in {"buyback_quote", "net_payout"}
        )
        buy_comp = PriceComponent(
            component_id=f"buy:{ckey[:16]}",
            kind="purchase",
            direction="COST",
            amount=buy_money,
            quality="CONFIRMED" if buy_confirmed else ("ESTIMATE" if buy_money is not None else "UNKNOWN"),
            evidence_ref=cand_rec.evidence_ref,
        )
        sell_comp = PriceComponent(
            component_id=f"sell:{ckey[:16]}",
            kind="resale",
            direction="REVENUE",
            amount=sell_money if ref_rec.price_role in {"buyback_quote", "net_payout", "resale_estimate"} else None,
            quality="CONFIRMED"
            if sell_confirmed
            else (
                "ESTIMATE"
                if (sell_money is not None and ref_rec.price_role in {"buyback_quote", "net_payout", "resale_estimate"})
                else "UNKNOWN"
            ),
            evidence_ref=ref_rec.evidence_ref,
        )
        risk_res: DecisionRiskResult = evaluate_decision_risk(
            ScenarioInput(
                tenant_id=principal.tenant_id,
                owner_user_id=principal.owner_user_id,
                workspace_id=principal.workspace_id,
                scenario_id=f"radar:{plan.plan_id}:{ckey[:16]}",
                target_currency=plan.target_currency,
                quantity=1,
                entity_id=f"ent:{cand_rec.entity_kind}:{cmp.pair_key[:16]}",
                entity_mapping_revision=1,
                identity_decision="MATCH",
                stock_available=cand_rec.stock_available,
                buyback_condition_verified=ref_rec.condition_verified,
                buy_components=(buy_comp,),
                sell_components=(sell_comp,),
                min_profit_minor=plan.min_profit_minor,
                evaluated_at=eval_now,
            ),
            principal=principal,
            now=eval_now,
        )
        if risk_res.status == "ELIGIBLE" and risk_res.quality == "CONFIRMED":
            verified.append(
                RadarCandidateEntry(
                    candidate_key=ckey,
                    slot_key=skey,
                    record_key=cand_rec.record_key(),
                    source_id=cand_rec.source_id,
                    title=cand_rec.title,
                    entity_kind=cand_rec.entity_kind,
                    stage="VERIFIED",
                    exclusion_reason=None,
                    decision_risk=risk_res.to_dict(),
                    evidence_id=cand_rec.evidence_ref.evidence_id,
                )
            )
        else:
            needs_review.append(
                RadarCandidateEntry(
                    candidate_key=ckey,
                    slot_key=skey,
                    record_key=cand_rec.record_key(),
                    source_id=cand_rec.source_id,
                    title=cand_rec.title,
                    entity_kind=cand_rec.entity_kind,
                    stage="NEEDS_REVIEW",
                    exclusion_reason=f"RISK_NOT_ELIGIBLE:{risk_res.status}",
                    decision_risk=risk_res.to_dict(),
                    evidence_id=cand_rec.evidence_ref.evidence_id,
                )
            )

    coverage_ratio = round(len(explored) / len(plan.slots), 4) if plan.slots else 0.0
    if exhausted:
        final_status: DiscoveryStatus = "EXHAUSTED"
    elif partial:
        final_status = "PARTIAL"
    elif seen_candidates == 0 and not verified and not needs_review:
        final_status = "COMPLETED_EMPTY"
    else:
        final_status = "COMPLETED"

    return DiscoveryOutcome(
        plan_id=plan.plan_id,
        goal_revision=plan.goal_revision,
        status=final_status,
        seen_candidates=seen_candidates,
        unique_candidates=len(unique_map),
        verified_opportunities=tuple(verified),
        needs_review=tuple(needs_review),
        excluded_candidates=tuple(excluded),
        explored_slots=tuple(explored),
        unexplored_slots=tuple(unexplored),
        coverage_ratio=coverage_ratio,
        bias_warnings=tuple(dict.fromkeys(bias_warnings)),
        auto_purchase_executed=False,
        auto_notify_executed=False,
        auto_watch_registered=False,
        computed_at=eval_now,
    )
