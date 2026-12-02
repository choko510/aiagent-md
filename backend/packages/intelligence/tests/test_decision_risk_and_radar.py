from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from aiagent_intelligence import (
    DiscoveryPlan,
    DiscoverySlot,
    EvidenceRef,
    FxRateEvidence,
    IntelligenceError,
    Money,
    PriceComponent,
    Principal,
    ScenarioInput,
    SearchFetchRadarAdapter,
    SourceRecord,
    evaluate_decision_risk,
    execute_discovery_plan,
    from_observation,
    parse_money,
)


def _principal(tenant: str = "t1", owner: str = "u1", ws: str = "w1") -> Principal:
    return Principal(tenant_id=tenant, owner_user_id=owner, workspace_id=ws)


def _ev(eid: str, ts: datetime) -> EvidenceRef:
    return EvidenceRef(evidence_id=eid, source_id="src", fetched_at=ts, observed_at=ts)


def test_money_rejects_floats_and_fractional_jpy() -> None:
    with pytest.raises(IntelligenceError, match="INVALID_MONEY"):
        parse_money(100.5, "JPY")  # type: ignore[arg-type]
    with pytest.raises(IntelligenceError, match="FRACTIONAL_MINOR_UNIT"):
        parse_money("100.5", "JPY")
    assert parse_money("40000", "JPY") == Money(currency="JPY", minor_units=40000, exponent=0)
    assert parse_money("19.99", "USD") == Money(currency="USD", minor_units=1999, exponent=2)


def test_decision_risk_jpy_exact_unknown_fee_and_conditional_coupon() -> None:
    p = _principal()
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

    # Confirmed purchase 40,000 + confirmed coupon 1,000 + shipping 500 vs resale 45,000 - selling shipping 700 = +4,800 JPY
    confirmed_res = evaluate_decision_risk(
        ScenarioInput(
            tenant_id="t1",
            owner_user_id="u1",
            workspace_id="w1",
            scenario_id="scn-1",
            target_currency="JPY",
            quantity=1,
            entity_id="ent:product:1",
            entity_mapping_revision=1,
            identity_decision="MATCH",
            stock_available=True,
            buyback_condition_verified=True,
            buy_components=(
                PriceComponent(
                    component_id="buy-1",
                    kind="purchase",
                    direction="COST",
                    amount=parse_money("40000", "JPY"),
                    quality="CONFIRMED",
                    tax_included=True,
                    evidence_ref=_ev("ev-buy", now),
                ),
                PriceComponent(
                    component_id="dup-tax",
                    kind="tax",
                    direction="COST",
                    amount=parse_money("4000", "JPY"),  # must NOT double-count when purchase is tax_included=True
                    quality="CONFIRMED",
                ),
                PriceComponent(
                    component_id="ship-in",
                    kind="shipping",
                    direction="COST",
                    amount=parse_money("500", "JPY"),
                    quality="CONFIRMED",
                ),
                PriceComponent(
                    component_id="cpn-1",
                    kind="coupon",
                    direction="DISCOUNT",
                    amount=parse_money("1000", "JPY"),
                    quality="CONFIRMED",
                    condition_met=True,
                ),
            ),
            sell_components=(
                PriceComponent(
                    component_id="sell-1",
                    kind="resale",
                    direction="REVENUE",
                    amount=parse_money("45000", "JPY"),
                    quality="CONFIRMED",
                    evidence_ref=_ev("ev-sell", now),
                ),
                PriceComponent(
                    component_id="ship-out",
                    kind="shipping",
                    direction="COST",
                    amount=parse_money("700", "JPY"),
                    quality="CONFIRMED",
                ),
            ),
            min_profit_minor=3000,
            evaluated_at=now,
        ),
        principal=p,
        now=now,
    )
    assert confirmed_res.status == "ELIGIBLE"
    assert confirmed_res.quality == "CONFIRMED"
    assert confirmed_res.total_cost_base_minor == 40200
    assert confirmed_res.gross_revenue_base_minor == 44300 + 700  # 45000 gross - (39500 buy + 700 ship_out)
    assert confirmed_res.net_pnl_worst_minor == 4800
    assert confirmed_res.net_pnl_base_minor == 4800
    assert confirmed_res.meets_min_profit_confirmed is True
    assert "DUPLICATE_TAX_IGNORED:dup-tax" in confirmed_res.condition_failures

    # Unknown shipping fee must stay UNKNOWN (never 0) and block confirmed profit!
    unknown_fee_res = evaluate_decision_risk(
        ScenarioInput(
            tenant_id="t1",
            owner_user_id="u1",
            workspace_id="w1",
            scenario_id="scn-unknown",
            target_currency="JPY",
            quantity=1,
            entity_id="ent:product:1",
            entity_mapping_revision=1,
            identity_decision="MATCH",
            stock_available=True,
            buyback_condition_verified=True,
            buy_components=(
                PriceComponent(
                    component_id="buy-1",
                    kind="purchase",
                    direction="COST",
                    amount=parse_money("40000", "JPY"),
                    quality="CONFIRMED",
                ),
                PriceComponent(
                    component_id="ship-unknown",
                    kind="shipping",
                    direction="COST",
                    amount=None,
                    quality="UNKNOWN",
                ),
            ),
            sell_components=(
                PriceComponent(
                    component_id="sell-1",
                    kind="resale",
                    direction="REVENUE",
                    amount=parse_money("45000", "JPY"),
                    quality="CONFIRMED",
                ),
            ),
            min_profit_minor=3000,
            evaluated_at=now,
        ),
        principal=p,
        now=now,
    )
    assert unknown_fee_res.status == "INSUFFICIENT_DATA"
    assert unknown_fee_res.quality == "UNKNOWN"
    assert unknown_fee_res.net_pnl_worst_minor is None
    assert unknown_fee_res.net_pnl_base_minor is None
    assert unknown_fee_res.meets_min_profit_confirmed is False
    assert "UNKNOWN_SHIPPING:ship-unknown" in unknown_fee_res.unknown_factors


def test_decision_risk_decimal_fx_conversion_and_identity_gate() -> None:
    p = _principal()
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    fx = FxRateEvidence(
        base_currency="USD",
        quote_currency="JPY",
        rate_decimal=Decimal("150.25"),
        quoted_at=now,
        fee_bps=100,  # 1% FX spread
        evidence_ref=_ev("ev-fx", now),
    )

    # Missing FX rate -> UNCOMPARABLE
    no_fx = evaluate_decision_risk(
        ScenarioInput(
            tenant_id="t1",
            owner_user_id="u1",
            workspace_id="w1",
            scenario_id="scn-nofx",
            target_currency="JPY",
            entity_id="ent:1",
            identity_decision="MATCH",
            stock_available=True,
            buyback_condition_verified=True,
            buy_components=(
                PriceComponent(
                    component_id="usd-buy",
                    kind="purchase",
                    direction="COST",
                    amount=parse_money("100.00", "USD"),
                    quality="CONFIRMED",
                ),
            ),
            sell_components=(
                PriceComponent(
                    component_id="jpy-sell",
                    kind="resale",
                    direction="REVENUE",
                    amount=parse_money("20000", "JPY"),
                    quality="CONFIRMED",
                ),
            ),
            evaluated_at=now,
        ),
        principal=p,
        now=now,
    )
    assert no_fx.status == "UNCOMPARABLE"

    # With explicit FX evidence: 100.00 USD * 150.25 * 1.01 = 15175.25 -> CEIL = 15176 JPY
    with_fx = evaluate_decision_risk(
        ScenarioInput(
            tenant_id="t1",
            owner_user_id="u1",
            workspace_id="w1",
            scenario_id="scn-fx",
            target_currency="JPY",
            entity_id="ent:1",
            identity_decision="MATCH",
            stock_available=True,
            buyback_condition_verified=True,
            buy_components=(
                PriceComponent(
                    component_id="usd-buy",
                    kind="purchase",
                    direction="COST",
                    amount=parse_money("100.00", "USD"),
                    quality="CONFIRMED",
                ),
            ),
            sell_components=(
                PriceComponent(
                    component_id="jpy-sell",
                    kind="resale",
                    direction="REVENUE",
                    amount=parse_money("20000", "JPY"),
                    quality="CONFIRMED",
                ),
            ),
            fx_rates=(fx,),
            evaluated_at=now,
        ),
        principal=p,
        now=now,
    )
    assert with_fx.status == "ELIGIBLE"
    assert with_fx.total_cost_worst_minor == 15176
    assert with_fx.net_pnl_worst_minor == 20000 - 15176

    # Unresolved identity blocks profit calculation.
    unresolved = evaluate_decision_risk(
        ScenarioInput(
            tenant_id="t1",
            owner_user_id="u1",
            workspace_id="w1",
            scenario_id="scn-unres",
            target_currency="JPY",
            entity_id="ent:1",
            identity_decision="REVIEW",
            buy_components=(
                PriceComponent(
                    component_id="b1",
                    kind="purchase",
                    direction="COST",
                    amount=parse_money("1000", "JPY"),
                    quality="CONFIRMED",
                ),
            ),
            sell_components=(
                PriceComponent(
                    component_id="s1",
                    kind="resale",
                    direction="REVENUE",
                    amount=parse_money("5000", "JPY"),
                    quality="CONFIRMED",
                ),
            ),
            evaluated_at=now,
        ),
        principal=p,
        now=now,
    )
    assert unresolved.status == "INELIGIBLE"
    assert unresolved.net_pnl_worst_minor is None


def test_opportunity_radar_bounded_exploration_condition_gating_and_no_auto_actions() -> None:
    p = _principal()
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

    # Candidate 1: matches reference NEW product
    obs_new = from_observation(
        {
            "observationId": "cand-new",
            "sourceRef": "deal_feed_a",
            "entityKind": "product",
            "title": "Acme Widget 256GB",
            "fetchedAtUtc": now.isoformat(),
            "observedAtUtc": now.isoformat(),
            "outcome": "valid",
            "price": {"minorUnits": "38000", "currency": "JPY", "condition": "NEW"},
            "attributes": {"brand": "Acme", "mpn": "AW-256", "capacity": "256GB"},
        },
        principal=p,
    ).model_copy(
        update={
            "price_role": "purchase_offer",
            "provenance": "VERIFIED_ACQUISITION",
            "stock_available": True,
        }
    )
    # Candidate 2: USED condition -> must be excluded from NEW comparison!
    obs_used = from_observation(
        {
            "observationId": "cand-used",
            "sourceRef": "deal_feed_a",
            "entityKind": "product",
            "title": "Acme Widget 256GB Used",
            "fetchedAtUtc": now.isoformat(),
            "observedAtUtc": now.isoformat(),
            "outcome": "valid",
            "price": {"minorUnits": "20000", "currency": "JPY", "condition": "USED"},
            "attributes": {"brand": "Acme", "mpn": "AW-256", "capacity": "256GB"},
        },
        principal=p,
    )
    ref_new = SourceRecord.model_validate(
        {
            "tenant_id": "t1",
            "owner_user_id": "u1",
            "workspace_id": "w1",
            "source_id": "buyback_ref",
            "listing_id": "ref-1",
            "entity_kind": "product",
            "title": "Acme Widget 256GB",
            "extractor_revision": "v1",
            "fetched_at": now,
            "observed_at": now,
            "evidence_ref": {"evidence_id": "ev-ref", "source_id": "buyback_ref", "fetched_at": now},
            "currency": "JPY",
            "price_minor": 45000,
            "price_exponent": 0,
            "price_role": "buyback_quote",
            "provenance": "VERIFIED_ACQUISITION",
            "condition_verified": True,
            "condition": "NEW",
            "attributes": {"brand": "Acme", "mpn": "AW-256", "capacity": "256GB"},
        }
    )

    plan = DiscoveryPlan(
        plan_id="plan-001",
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="w1",
        target_classes=("product",),
        regions=("JP",),
        slots=(
            DiscoverySlot(
                provider_id="deal_feed_a",
                strategy="search_expansion",
                query="acme-deals",
                is_exploration=True,
                admission="ALLOWED",
            ),
            DiscoverySlot(
                provider_id="blocked_site",
                strategy="category",
                query="blocked-q",
                is_exploration=True,
                admission="BLOCKED",
            ),
            DiscoverySlot(
                provider_id="extra_slot",
                strategy="deal_feed",
                query="extra-q",
                is_exploration=True,
                admission="ALLOWED",
            ),
        ),
        max_requests=2,
        max_candidates=10,
        max_exploration_slots=1,
        target_currency="JPY",
        min_profit_minor=3000,
        deadline_at=now + timedelta(minutes=5),
    )

    adapter = SearchFetchRadarAdapter(
        records_by_slot_query={"acme-deals": [obs_new, obs_used]},
        search_payloads={
            "extra-q": {
                "backend": "searxng",
                "observedAt": now.isoformat(),
                "results": [{"title": "Ignored Over Cap", "url": "https://example.invalid/x", "snippet": "test"}],
            }
        },
    )
    outcome = execute_discovery_plan(plan, principal=p, adapter=adapter, reference_records=[ref_new], now=now)
    assert outcome.status == "PARTIAL"
    assert len(outcome.explored_slots) == 1
    assert len(outcome.unexplored_slots) == 2
    assert outcome.coverage_ratio == round(1 / 3, 4)
    assert len(outcome.verified_opportunities) == 1
    assert outcome.verified_opportunities[0].record_key == obs_new.record_key()
    assert outcome.verified_opportunities[0].decision_risk is not None
    assert outcome.verified_opportunities[0].decision_risk["netPnl"]["worstMinor"] == "7000"
    assert len(outcome.excluded_candidates) == 1
    assert "VETO_CONDITION_MISMATCH" in (outcome.excluded_candidates[0].exclusion_reason or "")
    assert outcome.auto_purchase_executed is False
    assert outcome.auto_notify_executed is False
    assert outcome.auto_watch_registered is False


def test_adapters_and_radar_empty_vs_exhausted_and_expired_coupon() -> None:
    from aiagent_intelligence import from_search_results, from_web_fetch

    p = _principal()
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

    # Failed observation must never produce price=0.
    failed_obs = from_observation(
        {
            "observationId": "obs-fail",
            "sourceRef": "keepa",
            "fetchedAtUtc": now.isoformat(),
            "outcome": "unavailable",
        },
        principal=p,
    )
    assert failed_obs.acquisition_outcome == "NO_DATA"
    assert failed_obs.price_minor is None

    # Failed web_fetch (403) must preserve failure and redact secrets in text.
    wf = from_web_fetch(
        {
            "finalUrl": "https://shop.example.invalid/item?api_key=secret",
            "status": 403,
            "observedAt": now.isoformat(),
            "text": "Forbidden",
        },
        principal=p,
    )
    assert wf.acquisition_outcome == "HTTP_403"
    assert wf.price_minor is None
    assert wf.evidence_ref.source_url_sanitized == "https://shop.example.invalid/item?api_key=REDACTED"

    # Search adapter produces bounded untrusted records.
    sr = from_search_results(
        {
            "backend": "brave",
            "observedAt": now.isoformat(),
            "results": [{"title": "Deal 1", "url": "https://deal.example.invalid/1", "snippet": "info"}],
        },
        principal=p,
        query="deal search",
    )
    assert len(sr) == 1
    assert sr[0].trust_boundary == "UNTRUSTED_EXTERNAL_DATA"

    # Expired coupon must not reduce cost in Decision Risk.
    exp_coupon_res = evaluate_decision_risk(
        ScenarioInput(
            tenant_id="t1",
            owner_user_id="u1",
            workspace_id="w1",
            scenario_id="scn-exp-cpn",
            target_currency="JPY",
            entity_id="ent:1",
            identity_decision="MATCH",
            buy_components=(
                PriceComponent(
                    component_id="buy",
                    kind="purchase",
                    direction="COST",
                    amount=parse_money("10000", "JPY"),
                    quality="CONFIRMED",
                ),
                PriceComponent(
                    component_id="cpn-expired",
                    kind="coupon",
                    direction="DISCOUNT",
                    amount=parse_money("2000", "JPY"),
                    quality="CONFIRMED",
                    condition_met=True,
                    valid_until=now - timedelta(hours=1),
                ),
            ),
            sell_components=(
                PriceComponent(
                    component_id="sell",
                    kind="resale",
                    direction="REVENUE",
                    amount=parse_money("12000", "JPY"),
                    quality="CONFIRMED",
                ),
            ),
            evaluated_at=now,
        ),
        principal=p,
        now=now,
    )
    assert exp_coupon_res.total_cost_worst_minor == 10000
    assert exp_coupon_res.net_pnl_worst_minor == 2000
    assert "EXPIRED_COMPONENT:cpn-expired" in exp_coupon_res.condition_failures

    # Empty radar search distinguishes COMPLETED_EMPTY cleanly.
    empty_plan = DiscoveryPlan(
        plan_id="plan-empty",
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="w1",
        slots=(DiscoverySlot(provider_id="search", strategy="category", query="nothing-here", is_exploration=True),),
        deadline_at=now + timedelta(minutes=5),
    )
    empty_outcome = execute_discovery_plan(empty_plan, principal=p, adapter=SearchFetchRadarAdapter(), now=now)
    assert empty_outcome.status == "COMPLETED_EMPTY"
    assert empty_outcome.coverage_ratio == 1.0
