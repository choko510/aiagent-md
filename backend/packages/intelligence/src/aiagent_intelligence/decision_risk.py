"""Decision & Risk Engine (12-04: RISK-001..RISK-018).

Exact integer minor-unit arithmetic (integer JPY with zero floats; Decimal/minor-unit
conversion with explicit FxRateEvidence and rounding for foreign currencies).
Propagates UNKNOWN rather than inventing 0 for missing fees, shipping, taxes, or conditions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .contracts import (
    EvidenceRef,
    FxRateEvidence,
    IntelligenceError,
    Money,
    Principal,
    ResolutionDecision,
    ValueQuality,
    currency_exponent,
    ensure_utc,
    input_digest_of,
)

RULES_VERSION = "risk.rules.v1"

ComponentKind = Literal[
    "purchase",
    "tax",
    "shipping",
    "payment_fee",
    "coupon",
    "points",
    "resale",
    "buyback_discount",
    "selling_fee",
    "other",
]
ComponentDirection = Literal["COST", "REVENUE", "DISCOUNT"]
DecisionStatus = Literal[
    "ELIGIBLE",
    "CONDITIONAL",
    "INSUFFICIENT_DATA",
    "STALE",
    "UNCOMPARABLE",
    "INELIGIBLE",
]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PriceComponent(_StrictModel):
    component_id: str = Field(min_length=1, max_length=128)
    kind: ComponentKind
    direction: ComponentDirection
    amount: Money | None = None
    quality: ValueQuality = "CONFIRMED"
    per_unit: bool = True
    tax_included: bool | None = None
    condition_met: bool | None = None
    period_days: int | None = Field(default=None, ge=0, le=3650)
    valid_until: datetime | None = None
    evidence_ref: EvidenceRef | None = None
    note: str | None = Field(default=None, max_length=256)

    @field_validator("valid_until", mode="before")
    @classmethod
    def _val_ts(cls, v: Any) -> datetime | None:
        return ensure_utc(v, field_name="valid_until")


class ScenarioInput(_StrictModel):
    schema_version: Literal["1.0"] = "1.0"
    tenant_id: str = Field(min_length=1, max_length=128)
    owner_user_id: str = Field(min_length=1, max_length=128)
    workspace_id: str = Field(min_length=1, max_length=128)
    scenario_id: str = Field(min_length=1, max_length=128)
    revision: int = Field(default=1, ge=1)
    target_currency: str = Field(default="JPY", min_length=3, max_length=3)
    quantity: int = Field(default=1, ge=1, le=1000)
    entity_id: str = Field(min_length=1, max_length=128)
    entity_mapping_revision: int = Field(default=1, ge=1)
    identity_decision: ResolutionDecision = "UNRESOLVED"
    mapping_stale: bool = False
    stock_available: bool | None = None
    buyback_condition_verified: bool | None = None
    buy_components: tuple[PriceComponent, ...] = Field(min_length=1, max_length=100)
    sell_components: tuple[PriceComponent, ...] = Field(default=(), max_length=100)
    fx_rates: tuple[FxRateEvidence, ...] = Field(default=(), max_length=20)
    min_profit_minor: int | None = None
    evaluated_at: datetime | None = None

    @field_validator("target_currency", mode="before")
    @classmethod
    def _val_cur(cls, v: Any) -> str:
        code = str(v).strip().upper()
        currency_exponent(code)
        return code

    @field_validator("evaluated_at", mode="before")
    @classmethod
    def _val_eval(cls, v: Any) -> datetime | None:
        return ensure_utc(v, field_name="evaluated_at")


@dataclass(frozen=True, slots=True)
class ComponentBreakdown:
    component_id: str
    kind: ComponentKind
    direction: ComponentDirection
    quality: ValueQuality
    converted_minor: int | None
    currency: str
    evidence_id: str | None
    note: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "componentId": self.component_id,
            "kind": self.kind,
            "direction": self.direction,
            "quality": self.quality,
            "convertedMinor": str(self.converted_minor) if self.converted_minor is not None else None,
            "currency": self.currency,
            "evidenceId": self.evidence_id,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class DecisionRiskResult:
    scenario_id: str
    revision: int
    entity_id: str
    entity_mapping_revision: int
    status: DecisionStatus
    quality: ValueQuality
    currency: str
    exponent: int
    quantity: int
    total_cost_worst_minor: int | None
    total_cost_base_minor: int | None
    total_cost_best_minor: int | None
    gross_revenue_worst_minor: int | None
    gross_revenue_base_minor: int | None
    gross_revenue_best_minor: int | None
    net_pnl_worst_minor: int | None
    net_pnl_base_minor: int | None
    net_pnl_best_minor: int | None
    meets_min_profit_confirmed: bool
    unknown_factors: tuple[str, ...]
    condition_failures: tuple[str, ...]
    breakdown: tuple[ComponentBreakdown, ...]
    evidence_refs: tuple[EvidenceRef, ...]
    rules_version: str
    input_digest: str
    computed_at: datetime

    def to_dict(self) -> dict[str, Any]:
        def _m(v: int | None) -> str | None:
            return str(v) if v is not None else None

        return {
            "scenarioId": self.scenario_id,
            "revision": self.revision,
            "entityId": self.entity_id,
            "entityMappingRevision": self.entity_mapping_revision,
            "status": self.status,
            "quality": self.quality,
            "currency": self.currency,
            "exponent": self.exponent,
            "quantity": self.quantity,
            "totalCost": {
                "worstMinor": _m(self.total_cost_worst_minor),
                "baseMinor": _m(self.total_cost_base_minor),
                "bestMinor": _m(self.total_cost_best_minor),
            },
            "grossRevenue": {
                "worstMinor": _m(self.gross_revenue_worst_minor),
                "baseMinor": _m(self.gross_revenue_base_minor),
                "bestMinor": _m(self.gross_revenue_best_minor),
            },
            "netPnl": {
                "worstMinor": _m(self.net_pnl_worst_minor),
                "baseMinor": _m(self.net_pnl_base_minor),
                "bestMinor": _m(self.net_pnl_best_minor),
            },
            "meetsMinProfitConfirmed": self.meets_min_profit_confirmed,
            "unknownFactors": list(self.unknown_factors),
            "conditionFailures": list(self.condition_failures),
            "breakdown": [b.to_dict() for b in self.breakdown],
            "evidenceRefs": [e.model_dump(mode="json") for e in self.evidence_refs],
            "rulesVersion": self.rules_version,
            "inputDigest": self.input_digest,
            "computedAt": self.computed_at.isoformat(),
        }


def _find_fx(
    fx_rates: tuple[FxRateEvidence, ...],
    *,
    base: str,
    quote: str,
    at_time: datetime,
) -> FxRateEvidence | None:
    candidates = [
        fx
        for fx in fx_rates
        if fx.base_currency == base
        and fx.quote_currency == quote
        and (fx.valid_until is None or fx.valid_until >= at_time)
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda fx: fx.quoted_at)


def _worst_quality(qualities: list[ValueQuality]) -> ValueQuality:
    order: dict[ValueQuality, int] = {"UNKNOWN": 0, "ESTIMATE": 1, "CONDITIONAL": 2, "CONFIRMED": 3}
    if not qualities:
        return "UNKNOWN"
    return min(qualities, key=lambda q: order[q])


def evaluate_decision_risk(
    scenario: ScenarioInput,
    *,
    principal: Principal,
    now: datetime | None = None,
) -> DecisionRiskResult:
    """Evaluate worst/base/best net PnL with integer minor-unit precision and strict unknown propagation."""
    if (scenario.tenant_id, scenario.owner_user_id, scenario.workspace_id) != principal.scope_key():
        raise IntelligenceError("CROSS_OWNER_DENIED", "scenario does not belong to principal", http_status=404)

    eval_time = ensure_utc(now, field_name="now") or scenario.evaluated_at or datetime.now(UTC)
    tgt_cur = scenario.target_currency
    tgt_exp = currency_exponent(tgt_cur)
    digest = input_digest_of(scenario.model_dump(mode="json"))

    evidence_refs: list[EvidenceRef] = []
    for comp in (*scenario.buy_components, *scenario.sell_components):
        if comp.evidence_ref is not None:
            evidence_refs.append(comp.evidence_ref)

    def _empty_result(
        status: DecisionStatus,
        quality: ValueQuality,
        unknowns: list[str],
        failures: list[str],
        breakdown: list[ComponentBreakdown] | None = None,
    ) -> DecisionRiskResult:
        return DecisionRiskResult(
            scenario_id=scenario.scenario_id,
            revision=scenario.revision,
            entity_id=scenario.entity_id,
            entity_mapping_revision=scenario.entity_mapping_revision,
            status=status,
            quality=quality,
            currency=tgt_cur,
            exponent=tgt_exp,
            quantity=scenario.quantity,
            total_cost_worst_minor=None,
            total_cost_base_minor=None,
            total_cost_best_minor=None,
            gross_revenue_worst_minor=None,
            gross_revenue_base_minor=None,
            gross_revenue_best_minor=None,
            net_pnl_worst_minor=None,
            net_pnl_base_minor=None,
            net_pnl_best_minor=None,
            meets_min_profit_confirmed=False,
            unknown_factors=tuple(dict.fromkeys(unknowns)),
            condition_failures=tuple(dict.fromkeys(failures)),
            breakdown=tuple(breakdown or ()),
            evidence_refs=tuple(evidence_refs),
            rules_version=RULES_VERSION,
            input_digest=digest,
            computed_at=eval_time,
        )

    if scenario.mapping_stale:
        return _empty_result("STALE", "UNKNOWN", [], ["ENTITY_MAPPING_STALE"])
    if scenario.identity_decision != "MATCH":
        return _empty_result(
            "INELIGIBLE",
            "UNKNOWN",
            [],
            [f"IDENTITY_NOT_MATCHED:{scenario.identity_decision}"],
        )

    # Deduplicate component_ids and guard against duplicate tax when purchase is tax_included=True.
    seen_ids: set[str] = set()
    purchase_tax_included = any(c.kind == "purchase" and c.tax_included is True for c in scenario.buy_components)

    unknowns: list[str] = []
    failures: list[str] = []
    qualities: list[ValueQuality] = []
    breakdown: list[ComponentBreakdown] = []

    if scenario.stock_available is False:
        failures.append("STOCK_UNAVAILABLE")
    elif scenario.stock_available is None:
        unknowns.append("STOCK_AVAILABILITY_UNKNOWN")
        qualities.append("CONDITIONAL")

    if scenario.buyback_condition_verified is False:
        failures.append("BUYBACK_CONDITION_FAILED")
    elif scenario.buyback_condition_verified is None:
        unknowns.append("BUYBACK_CONDITION_UNVERIFIED")
        qualities.append("CONDITIONAL")

    cost_worst = 0
    cost_base = 0
    cost_best = 0
    rev_worst = 0
    rev_base = 0
    rev_best = 0
    cost_worst_known = True
    cost_base_known = True
    cost_best_known = True
    rev_worst_known = bool(scenario.sell_components)
    rev_base_known = bool(scenario.sell_components)
    rev_best_known = bool(scenario.sell_components)

    if not scenario.sell_components:
        unknowns.append("NO_SELL_COMPONENTS")

    for side, comps in (("buy", scenario.buy_components), ("sell", scenario.sell_components)):
        for comp in comps:
            if comp.component_id in seen_ids:
                raise IntelligenceError(
                    "DUPLICATE_COMPONENT_ID",
                    f"duplicate component_id prevents double-counting: {comp.component_id}",
                    http_status=422,
                )
            seen_ids.add(comp.component_id)

            if side == "buy" and comp.kind == "tax" and purchase_tax_included:
                failures.append(f"DUPLICATE_TAX_IGNORED:{comp.component_id}")
                continue

            if comp.valid_until is not None and comp.valid_until < eval_time:
                failures.append(f"EXPIRED_COMPONENT:{comp.component_id}")
                if comp.direction == "COST":
                    unknowns.append(f"EXPIRED_COST:{comp.kind}")
                    cost_worst_known = False
                    cost_base_known = False
                continue

            if (
                comp.evidence_ref is not None
                and comp.evidence_ref.valid_until is not None
                and comp.evidence_ref.valid_until < eval_time
            ):
                return _empty_result("STALE", "UNKNOWN", [f"EVIDENCE_EXPIRED:{comp.component_id}"], failures)

            # Unknown monetary amount propagates UNKNOWN — NEVER defaults to 0!
            if comp.amount is None or comp.quality == "UNKNOWN":
                unknowns.append(f"UNKNOWN_{comp.kind.upper()}:{comp.component_id}")
                qualities.append("UNKNOWN")
                breakdown.append(
                    ComponentBreakdown(
                        component_id=comp.component_id,
                        kind=comp.kind,
                        direction=comp.direction,
                        quality="UNKNOWN",
                        converted_minor=None,
                        currency=tgt_cur,
                        evidence_id=comp.evidence_ref.evidence_id if comp.evidence_ref else None,
                        note=comp.note or "UNKNOWN_AMOUNT_NEVER_ZERO",
                    )
                )
                if comp.direction == "COST":
                    cost_worst_known = False
                    cost_base_known = False
                    if comp.kind in {"purchase", "tax", "shipping", "selling_fee"}:
                        cost_best_known = False
                elif comp.direction == "REVENUE":
                    rev_worst_known = False
                    rev_base_known = False
                    rev_best_known = False
                continue

            # Currency conversion (exact Decimal with explicit FX & rounding)
            money = comp.amount
            if money.currency != tgt_cur:
                fx = _find_fx(scenario.fx_rates, base=money.currency, quote=tgt_cur, at_time=eval_time)
                if fx is None:
                    return _empty_result(
                        "UNCOMPARABLE",
                        "UNKNOWN",
                        [f"MISSING_OR_EXPIRED_FX:{money.currency}->{tgt_cur}"],
                        failures,
                        breakdown,
                    )
                evidence_refs.append(fx.evidence_ref)
                rounding: Literal["CEIL", "FLOOR"] = "CEIL" if comp.direction == "COST" else "FLOOR"
                money = fx.convert(money, target_currency=tgt_cur, rounding=rounding)

            qty_mult = scenario.quantity if comp.per_unit else 1
            minor_total = money.minor_units * qty_mult
            qualities.append(comp.quality)

            breakdown.append(
                ComponentBreakdown(
                    component_id=comp.component_id,
                    kind=comp.kind,
                    direction=comp.direction,
                    quality=comp.quality,
                    converted_minor=minor_total,
                    currency=tgt_cur,
                    evidence_id=comp.evidence_ref.evidence_id if comp.evidence_ref else None,
                    note=comp.note,
                )
            )

            # Coupon / points / conditional discount eligibility
            if comp.direction == "DISCOUNT":
                if comp.condition_met is False:
                    failures.append(f"DISCOUNT_INELIGIBLE:{comp.component_id}")
                    continue
                if comp.quality == "CONFIRMED" and comp.condition_met is True:
                    cost_worst -= minor_total
                    cost_base -= minor_total
                    cost_best -= minor_total
                elif comp.quality in {"CONDITIONAL", "ESTIMATE"} or comp.condition_met is None:
                    # Conservative worst case does NOT deduct unconfirmed coupons/points.
                    qualities.append("CONDITIONAL")
                    cost_base -= minor_total if comp.quality == "CONDITIONAL" else 0
                    cost_best -= minor_total
                    if comp.quality == "ESTIMATE":
                        cost_base_known = cost_base_known and True
            elif comp.direction == "COST":
                if comp.quality in {"CONFIRMED", "CONDITIONAL"}:
                    cost_worst += minor_total
                    cost_base += minor_total
                    cost_best += minor_total
                else:
                    # ESTIMATE cost: worst/base remain conservative or marked ESTIMATE
                    cost_worst += minor_total
                    cost_base += minor_total
                    cost_best += minor_total
            elif comp.direction == "REVENUE":
                if comp.quality == "CONFIRMED":
                    rev_worst += minor_total
                    rev_base += minor_total
                    rev_best += minor_total
                elif comp.quality == "CONDITIONAL":
                    # Conditional buyback quote: worst excludes or requires verification
                    rev_base += minor_total
                    rev_best += minor_total
                    rev_worst_known = False
                    unknowns.append(f"CONDITIONAL_REVENUE_WORST_UNKNOWN:{comp.component_id}")
                else:
                    # ESTIMATE (e.g. "max buyback up to X"): best only; worst/base cannot pretend confirmed!
                    rev_best += minor_total
                    rev_worst_known = False
                    rev_base_known = False
                    unknowns.append(f"ESTIMATE_REVENUE_NOT_CONFIRMED:{comp.component_id}")

    overall_quality = _worst_quality(qualities)

    net_worst = (rev_worst - cost_worst) if (rev_worst_known and cost_worst_known) else None
    net_base = (rev_base - cost_base) if (rev_base_known and cost_base_known) else None
    net_best = (rev_best - cost_best) if (rev_best_known and cost_best_known) else None

    if scenario.stock_available is False or scenario.buyback_condition_verified is False:
        status: DecisionStatus = "INELIGIBLE"
    elif (net_worst is None and net_base is None and unknowns) or overall_quality == "UNKNOWN":
        status = "INSUFFICIENT_DATA"
    elif overall_quality in {"CONDITIONAL", "ESTIMATE"} or unknowns:
        status = "CONDITIONAL"
    else:
        status = "ELIGIBLE"

    meets_min = bool(
        scenario.min_profit_minor is not None
        and net_worst is not None
        and net_worst >= scenario.min_profit_minor
        and status == "ELIGIBLE"
        and overall_quality == "CONFIRMED"
    )

    return DecisionRiskResult(
        scenario_id=scenario.scenario_id,
        revision=scenario.revision,
        entity_id=scenario.entity_id,
        entity_mapping_revision=scenario.entity_mapping_revision,
        status=status,
        quality=overall_quality,
        currency=tgt_cur,
        exponent=tgt_exp,
        quantity=scenario.quantity,
        total_cost_worst_minor=cost_worst if cost_worst_known else None,
        total_cost_base_minor=cost_base if cost_base_known else None,
        total_cost_best_minor=cost_best if cost_best_known else None,
        gross_revenue_worst_minor=rev_worst if rev_worst_known else None,
        gross_revenue_base_minor=rev_base if rev_base_known else None,
        gross_revenue_best_minor=rev_best if rev_best_known else None,
        net_pnl_worst_minor=net_worst,
        net_pnl_base_minor=net_base,
        net_pnl_best_minor=net_best,
        meets_min_profit_confirmed=meets_min,
        unknown_factors=tuple(dict.fromkeys(unknowns)),
        condition_failures=tuple(dict.fromkeys(failures)),
        breakdown=tuple(breakdown),
        evidence_refs=tuple(evidence_refs),
        rules_version=RULES_VERSION,
        input_digest=digest,
        computed_at=eval_time,
    )
