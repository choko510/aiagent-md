"""End-to-end Intelligence Foundation orchestration service (owner-scoped, fail-closed)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from aiagent_domain import uuid7

from .contracts import (
    EntityMapping,
    FxRateEvidence,
    IntelligenceError,
    Principal,
    SourceRecord,
    input_digest_of,
)
from .decision_risk import PriceComponent, ScenarioInput, evaluate_decision_risk
from .entity_resolution import ResolutionPolicy, resolve_batch
from .opportunity_radar import (
    DiscoveryOutcome,
    DiscoveryPlan,
    RadarProviderAdapter,
    SearchFetchRadarAdapter,
    execute_discovery_plan,
)
from .reliability import ReliabilityTracker, SourceAttemptReceipt, SourceKey
from .store import InMemoryIntelligenceStore, IntelligenceStore
from .trend_fusion import TrendMetric, evaluate_trend, points_from_source_records


class IntelligenceService:
    """Coordinates Entity Resolution, Source Reliability, Trend Fusion, Decision Risk, and Opportunity Radar."""

    def __init__(
        self,
        store: IntelligenceStore | None = None,
        *,
        min_independent_clusters: int = 30,
    ) -> None:
        self.store: IntelligenceStore = store or InMemoryIntelligenceStore()
        self.min_independent_clusters = min_independent_clusters

    def _build_tracker(self, principal: Principal) -> ReliabilityTracker:
        tracker = ReliabilityTracker(min_independent_clusters=self.min_independent_clusters)
        for receipt in self.store.list_reliability_receipts(principal):
            tracker.record_attempt(receipt)
        return tracker

    def record_source_records(self, principal: Principal, records: Sequence[SourceRecord]) -> list[SourceKey]:
        keys: dict[str, SourceKey] = {}
        for rec in records:
            rec.assert_principal(principal)
            self.store.upsert_source_record(principal, rec)
            skey = SourceKey(
                provider_id=rec.source_id,
                method="http" if rec.evidence_ref.source_url_sanitized else "api",
                endpoint_class=rec.entity_kind,
                domain=rec.source_id,
                field_name="price" if rec.price_minor is not None else "record",
                region=(rec.region or "global").lower(),
            )
            # INF-02: Only server-verified acquisition records contribute receipts to reliability metrics.
            # User-provided / unverified JSON inputs must never inflate or poison availability rates.
            if rec.provenance == "VERIFIED_ACQUISITION":
                receipt = SourceAttemptReceipt(
                    tenant_id=principal.tenant_id,
                    owner_user_id=principal.owner_user_id,
                    workspace_id=principal.workspace_id,
                    source_key=skey,
                    attempt_id=f"{rec.listing_id}:{rec.extractor_revision}:{rec.fetched_at.isoformat()}",
                    outcome=rec.acquisition_outcome
                    if rec.acquisition_outcome
                    in {
                        "SUCCESS",
                        "NO_DATA",
                        "HTTP_429",
                        "HTTP_403",
                        "TIMEOUT",
                        "PARSER_ERROR",
                        "REVOKED",
                        "UNKNOWN",
                    }
                    else "UNKNOWN",  # type: ignore[arg-type]
                    fetched_at=rec.fetched_at,
                    observed_at=rec.observed_at,
                    source_published_at=rec.source_published_at,
                    upstream_cluster_id=rec.upstream_origin_id,
                    evidence_ids=(rec.evidence_ref.evidence_id,),
                )
                self.store.save_reliability_receipt(principal, receipt)
            keys[skey.digest()] = skey
        return list(keys.values())

    def analyze_records(
        self,
        principal: Principal,
        records: Sequence[SourceRecord],
        *,
        target_currency: str = "JPY",
        min_profit_minor: int | None = None,
        extra_buy_components: Sequence[PriceComponent] = (),
        extra_sell_components: Sequence[PriceComponent] = (),
        fx_rates: Sequence[FxRateEvidence] = (),
        trend_metric: TrendMetric = "price",
        resolution_policy: ResolutionPolicy | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Run ER -> Reliability -> Trend Fusion -> Decision Risk end-to-end and persist owner-scoped receipts."""
        if not records:
            raise IntelligenceError("NO_RECORDS", "at least one SourceRecord is required", http_status=422)
        eval_now = now or datetime.now(UTC)
        source_keys = self.record_source_records(principal, records)
        tracker = self._build_tracker(principal)
        reliability_profiles = [
            tracker.profile_for(
                tenant_id=principal.tenant_id,
                owner_user_id=principal.owner_user_id,
                workspace_id=principal.workspace_id,
                source_key=sk,
            ).to_dict()
            for sk in source_keys
        ]

        comparisons, raw_mappings, too_broad = resolve_batch(records, principal=principal, policy=resolution_policy)
        existing_by_pair = {m.pair_key: m for m in self.store.list_mappings(principal) if m.status == "ACTIVE"}
        persisted_mappings: list[EntityMapping] = []
        for m in raw_mappings:
            active_existing = existing_by_pair.get(m.pair_key)
            if active_existing is not None:
                persisted_mappings.append(active_existing)
            else:
                persisted_mappings.append(self.store.save_mapping(principal, m))

        by_key = {r.record_key(): r for r in records}
        decision_results: list[dict[str, Any]] = []
        has_explicit_costs = any(
            c.kind in {"shipping", "payment_fee", "selling_fee", "tax"}
            for c in (*extra_buy_components, *extra_sell_components)
        )
        for m in persisted_mappings:
            left_rec = by_key.get(m.member_record_keys[0])
            right_rec = by_key.get(m.member_record_keys[1]) if len(m.member_record_keys) > 1 else None
            if left_rec is None or right_rec is None:
                continue

            # INF-01: Two retail reference prices must NEVER be fabricated into confirmed resale profit.
            # Pair as purchase_offer -> buyback_quote/net_payout ONLY when explicit roles identify buy and sell sides.
            pair = (left_rec, right_rec)
            buy_rec: SourceRecord | None = next((r for r in pair if r.price_role == "purchase_offer"), None)
            sell_rec: SourceRecord | None = next(
                (r for r in pair if r.price_role in {"buyback_quote", "net_payout"} and r is not buy_rec),
                None,
            )
            explicit_trade_pair = buy_rec is not None and sell_rec is not None

            if not explicit_trade_pair:
                ref_buy = left_rec
                ref_sell = right_rec
                if (
                    left_rec.price_minor is not None
                    and right_rec.price_minor is not None
                    and left_rec.currency == right_rec.currency
                    and left_rec.price_minor > right_rec.price_minor
                ):
                    ref_buy, ref_sell = right_rec, left_rec
                buy_q: Literal["CONFIRMED", "CONDITIONAL", "ESTIMATE", "UNKNOWN"] = (
                    "ESTIMATE"
                    if (ref_buy.money() is not None and ref_buy.provenance == "VERIFIED_ACQUISITION")
                    else "UNKNOWN"
                )
                buy_comps: list[PriceComponent] = [
                    PriceComponent(
                        component_id=f"buy:{ref_buy.record_key()}",
                        kind="purchase",
                        direction="COST",
                        amount=ref_buy.money(),
                        quality=buy_q,
                        evidence_ref=ref_buy.evidence_ref,
                        note=f"unverified_or_non_trade_role:{ref_buy.price_role}",
                    ),
                    *extra_buy_components,
                ]
                sell_comps: list[PriceComponent] = [
                    PriceComponent(
                        component_id=f"sell_ref:{ref_sell.record_key()}",
                        kind="resale",
                        direction="REVENUE",
                        amount=None,
                        quality="UNKNOWN",
                        evidence_ref=ref_sell.evidence_ref,
                        note="Retail reference price is not verified resale or buyback revenue",
                    ),
                    *extra_sell_components,
                ]
                stock_avail = ref_buy.stock_available
                cond_verif = ref_sell.condition_verified
            else:
                assert buy_rec is not None and sell_rec is not None
                buy_confirmed = buy_rec.money() is not None and buy_rec.provenance == "VERIFIED_ACQUISITION"
                sell_confirmed = sell_rec.money() is not None and sell_rec.provenance == "VERIFIED_ACQUISITION"
                buy_comps = [
                    PriceComponent(
                        component_id=f"buy:{buy_rec.record_key()}",
                        kind="purchase",
                        direction="COST",
                        amount=buy_rec.money(),
                        quality="CONFIRMED"
                        if buy_confirmed
                        else ("ESTIMATE" if buy_rec.money() is not None else "UNKNOWN"),
                        evidence_ref=buy_rec.evidence_ref,
                    ),
                    *extra_buy_components,
                ]
                if not has_explicit_costs:
                    buy_comps.append(
                        PriceComponent(
                            component_id=f"unspecified_costs:{buy_rec.record_key()}",
                            kind="shipping",
                            direction="COST",
                            amount=None,
                            quality="UNKNOWN",
                            note="Explicit shipping/fees required before confirming profit",
                        )
                    )
                sell_comps = [
                    PriceComponent(
                        component_id=f"sell:{sell_rec.record_key()}",
                        kind="resale",
                        direction="REVENUE",
                        amount=sell_rec.money(),
                        quality="CONFIRMED"
                        if sell_confirmed
                        else ("ESTIMATE" if sell_rec.money() is not None else "UNKNOWN"),
                        evidence_ref=sell_rec.evidence_ref,
                    ),
                    *extra_sell_components,
                ]
                stock_avail = buy_rec.stock_available
                cond_verif = sell_rec.condition_verified

            risk = evaluate_decision_risk(
                ScenarioInput(
                    tenant_id=principal.tenant_id,
                    owner_user_id=principal.owner_user_id,
                    workspace_id=principal.workspace_id,
                    scenario_id=f"scn:{m.canonical_entity_id}",
                    revision=m.revision,
                    target_currency=target_currency,
                    quantity=1,
                    entity_id=m.canonical_entity_id,
                    entity_mapping_revision=m.revision,
                    identity_decision=m.decision,
                    mapping_stale=(m.status == "STALE"),
                    stock_available=stock_avail,
                    buyback_condition_verified=cond_verif,
                    buy_components=tuple(buy_comps),
                    sell_components=tuple(sell_comps),
                    fx_rates=tuple(fx_rates),
                    min_profit_minor=min_profit_minor,
                    evaluated_at=eval_now,
                ),
                principal=principal,
                now=eval_now,
            )
            decision_results.append(risk.to_dict())

        # Optional trend evaluation when >= 2 compatible records share entity & metric
        trend_assessments: list[dict[str, Any]] = []
        if persisted_mappings:
            primary = persisted_mappings[0]
            group_recs = [by_key[k] for k in primary.member_record_keys if k in by_key]
            if group_recs:
                pts = points_from_source_records(
                    group_recs,
                    entity_id=primary.canonical_entity_id,
                    entity_mapping_revision=primary.revision,
                    metric=trend_metric,
                )
                # Only evaluate trend if all points share scope (e.g. same currency/condition/region).
                if len({p.scope_key() for p in pts}) == 1:
                    times = [p.source_at or p.observed_at or p.fetched_at for p in pts]
                    ws = min(times) - timedelta(hours=1)
                    we = max(times) + timedelta(hours=1)
                    try:
                        ta = evaluate_trend(
                            pts,
                            principal=principal,
                            window_start=ws,
                            window_end=we,
                            bucket_seconds=3600,
                            now=eval_now,
                        )
                        trend_assessments.append(ta.to_dict())
                    except IntelligenceError:
                        pass

        analysis_id = str(uuid7())
        unverified_input = any(r.provenance != "VERIFIED_ACQUISITION" for r in records)
        payload = {
            "comparisons": [c.to_dict() for c in comparisons],
            "tooBroad": too_broad,
            "mappings": [m.model_dump(mode="json") for m in persisted_mappings],
            "reliabilityProfiles": reliability_profiles,
            "trendAssessments": trend_assessments,
            "decisionRisks": decision_results,
            "verifiedAcquisition": not unverified_input,
            "unverifiedInput": unverified_input,
            "autoActionsExecuted": False,
        }
        primary_entity = persisted_mappings[0].canonical_entity_id if persisted_mappings else records[0].record_key()
        primary_rev = persisted_mappings[0].revision if persisted_mappings else 1
        saved = self.store.save_assessment(
            principal,
            assessment_id=analysis_id,
            kind="analysis",
            entity_id=primary_entity,
            mapping_revision=primary_rev,
            input_digest=input_digest_of(
                {
                    "records": [
                        {
                            "key": r.record_key(),
                            "currency": r.currency,
                            "priceMinor": r.price_minor,
                            "priceRole": r.price_role,
                            "provenance": r.provenance,
                            "stockAvailable": r.stock_available,
                            "conditionVerified": r.condition_verified,
                        }
                        for r in records
                    ],
                    "targetCurrency": target_currency,
                    "minProfit": min_profit_minor,
                    "extraBuy": [c.model_dump(mode="json") for c in extra_buy_components],
                    "extraSell": [c.model_dump(mode="json") for c in extra_sell_components],
                    "mappings": [(m.mapping_id, m.revision, m.decision) for m in persisted_mappings],
                }
            ),
            status="COMPLETED",
            payload=payload,
        )
        return saved

    def get_analysis(self, principal: Principal, analysis_id: str) -> dict[str, Any]:
        row = self.store.get_assessment(principal, analysis_id)
        if row is None:
            raise IntelligenceError("ANALYSIS_NOT_FOUND", "analysis not found", http_status=404)
        return row

    def list_mappings(self, principal: Principal) -> list[EntityMapping]:
        return self.store.list_mappings(principal)

    def override_mapping(
        self,
        principal: Principal,
        *,
        mapping_id: str,
        expected_revision: int,
        action: Literal["MATCH", "REJECT", "SPLIT"],
        reason: str,
        second_confirmation: bool = False,
    ) -> dict[str, Any]:
        """Manual override or split with CAS revision fencing and downstream STALE invalidation."""
        cur = self.store.get_mapping(principal, mapping_id)
        if cur is None:
            raise IntelligenceError("MAPPING_NOT_FOUND", "mapping not found", http_status=404)
        if action == "MATCH" and (cur.veto_codes or cur.decision == "REVIEW") and not second_confirmation:
            raise IntelligenceError(
                "SECOND_CONFIRMATION_REQUIRED",
                "forcing MATCH over review or hard-veto requires second_confirmation=True",
                http_status=422,
            )

        now = datetime.now(UTC)
        new_id = str(uuid7())
        if action == "SPLIT":
            new_canonical = f"ent:{cur.entity_kind}:split:{new_id[:12]}"
            new_mapping = EntityMapping(
                mapping_id=new_id,
                tenant_id=cur.tenant_id,
                owner_user_id=cur.owner_user_id,
                workspace_id=cur.workspace_id,
                canonical_entity_id=new_canonical,
                entity_kind=cur.entity_kind,
                pair_key=cur.pair_key,
                revision=cur.revision + 1,
                status="ACTIVE",
                decision="REJECT",
                member_record_keys=cur.member_record_keys,
                reason_codes=(*cur.reason_codes, f"MANUAL_SPLIT:{reason}"),
                veto_codes=cur.veto_codes,
                created_by=principal.owner_user_id,
                created_at=now,
                supersedes_mapping_id=cur.mapping_id,
                note=reason[:512],
            )
            old_mark = "SPLIT"
        else:
            new_mapping = EntityMapping(
                mapping_id=new_id,
                tenant_id=cur.tenant_id,
                owner_user_id=cur.owner_user_id,
                workspace_id=cur.workspace_id,
                canonical_entity_id=cur.canonical_entity_id,
                entity_kind=cur.entity_kind,
                pair_key=cur.pair_key,
                revision=cur.revision + 1,
                status="ACTIVE",
                decision=action,
                member_record_keys=cur.member_record_keys,
                reason_codes=(*cur.reason_codes, f"MANUAL_OVERRIDE_{action}:{reason}"),
                veto_codes=() if action == "MATCH" else cur.veto_codes,
                created_by=principal.owner_user_id,
                created_at=now,
                supersedes_mapping_id=cur.mapping_id,
                note=reason[:512],
            )
            old_mark = "STALE"

        updated = self.store.update_mapping_cas(
            principal,
            mapping_id=mapping_id,
            expected_revision=expected_revision,
            new_mapping=new_mapping,
            mark_old_status=old_mark,
        )
        invalidated_ids = self.store.invalidate_assessments_for_entity(
            principal,
            entity_id=cur.canonical_entity_id,
            stale_reason=f"MAPPING_{action}:rev{updated.revision}",
        )
        return {
            "mapping": updated.model_dump(mode="json"),
            "invalidatedAssessmentIds": invalidated_ids,
        }

    def get_reliability_summary(self, principal: Principal) -> list[dict[str, Any]]:
        receipts = self.store.list_reliability_receipts(principal)
        tracker = self._build_tracker(principal)
        seen_keys: dict[str, SourceKey] = {}
        for r in receipts:
            seen_keys[r.source_key.digest()] = r.source_key
        return [
            tracker.profile_for(
                tenant_id=principal.tenant_id,
                owner_user_id=principal.owner_user_id,
                workspace_id=principal.workspace_id,
                source_key=sk,
            ).to_dict()
            for sk in seen_keys.values()
        ]

    def run_radar(
        self,
        principal: Principal,
        plan: DiscoveryPlan,
        *,
        adapter: RadarProviderAdapter | None = None,
        reference_records: Sequence[SourceRecord] = (),
        cancelled: bool = False,
        current_goal_revision: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        eff_adapter = adapter or SearchFetchRadarAdapter()
        outcome: DiscoveryOutcome = execute_discovery_plan(
            plan,
            principal=principal,
            adapter=eff_adapter,
            reference_records=reference_records,
            cancelled=cancelled,
            current_goal_revision=current_goal_revision,
            now=now,
        )
        return self.store.save_radar_outcome(
            principal,
            plan_id=plan.plan_id,
            goal_revision=plan.goal_revision,
            status=outcome.status,
            plan_payload=plan.model_dump(mode="json"),
            outcome_payload=outcome.to_dict(),
        )

    def get_radar(self, principal: Principal, plan_id: str) -> dict[str, Any]:
        row = self.store.get_radar_outcome(principal, plan_id)
        if row is None:
            raise IntelligenceError("RADAR_PLAN_NOT_FOUND", "radar plan not found", http_status=404)
        return row
