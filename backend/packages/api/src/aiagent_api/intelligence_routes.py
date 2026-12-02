"""Owner-scoped HTTP routes for Intelligence Foundation (/v1/intelligence/*).

Inherits the API's bearer/session + CSRF auth dependency. Never accepts tenant/owner
scope from request payloads and fails closed when disabled or unattested in production.
"""

import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from aiagent_domain import uuid7
from aiagent_intelligence import (
    CanonicalEvidenceResolver,
    DiscoveryPlan,
    DiscoverySlot,
    FxRateEvidence,
    IntelligenceError,
    IntelligenceService,
    PostgresIntelligenceStore,
    PriceComponent,
    Principal,
    SearchFetchRadarAdapter,
    SourceRecord,
    intelligence_availability_decision,
)
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AnalyzeRequest(_Strict):
    records: list[dict[str, Any]] = Field(min_length=1, max_length=50)
    target_currency: str = Field(default="JPY", alias="targetCurrency", min_length=3, max_length=3)
    min_profit_minor: int | None = Field(default=None, alias="minProfitMinor")
    extra_buy_components: list[dict[str, Any]] = Field(default_factory=list, alias="extraBuyComponents", max_length=20)
    extra_sell_components: list[dict[str, Any]] = Field(
        default_factory=list, alias="extraSellComponents", max_length=20
    )
    fx_rates: list[dict[str, Any]] = Field(default_factory=list, alias="fxRates", max_length=10)
    trend_metric: Literal[
        "post_count",
        "price",
        "buyback_price",
        "availability",
        "site_change_count",
        "verified_announcement_count",
    ] = Field(default="price", alias="trendMetric")


class MappingOverrideRequest(_Strict):
    expected_revision: int = Field(alias="expectedRevision", ge=1)
    action: Literal["MATCH", "REJECT", "SPLIT"]
    reason: str = Field(min_length=1, max_length=512)
    second_confirmation: bool = Field(default=False, alias="secondConfirmation")


class RadarSlotInput(_Strict):
    provider_id: str = Field(alias="providerId", min_length=1, max_length=128)
    strategy: Literal["category", "deal_feed", "search_expansion", "changed_collection"] = "search_expansion"
    query: str = Field(min_length=1, max_length=512)
    region: str = Field(default="JP", min_length=1, max_length=32)
    category: str = Field(default="general", min_length=1, max_length=128)
    entity_kind: Literal[
        "product",
        "hotel_property",
        "hotel_rate",
        "organization",
        "retailer_storefront",
        "public_person",
        "service",
        "topic",
    ] = Field(default="product", alias="entityKind")
    is_exploration: bool = Field(default=False, alias="isExploration")
    admission: Literal["ALLOWED", "PENDING_REVIEW", "BLOCKED", "EXPIRED", "UNKNOWN"] = "ALLOWED"


class RadarPlanRequest(_Strict):
    plan_id: str | None = Field(default=None, alias="planId", max_length=128)
    goal_revision: int = Field(default=1, alias="goalRevision", ge=1)
    target_classes: list[
        Literal[
            "product",
            "hotel_property",
            "hotel_rate",
            "organization",
            "retailer_storefront",
            "public_person",
            "service",
            "topic",
        ]
    ] = Field(default=["product"], alias="targetClasses", min_length=1, max_length=8)
    regions: list[str] = Field(default_factory=lambda: ["JP"], min_length=1, max_length=16)
    excluded_sources: list[str] = Field(default_factory=list, alias="excludedSources", max_length=32)
    excluded_categories: list[str] = Field(default_factory=list, alias="excludedCategories", max_length=32)
    slots: list[RadarSlotInput] = Field(min_length=1, max_length=50)
    max_requests: int = Field(default=20, alias="maxRequests", ge=1, le=200)
    max_candidates: int = Field(default=100, alias="maxCandidates", ge=1, le=500)
    max_exploration_slots: int = Field(default=10, alias="maxExplorationSlots", ge=0, le=50)
    target_currency: str = Field(default="JPY", alias="targetCurrency", min_length=3, max_length=3)
    min_profit_minor: int | None = Field(default=None, alias="minProfitMinor")
    deadline_seconds: int = Field(default=60, alias="deadlineSeconds", ge=5, le=600)
    records_by_query: dict[str, list[dict[str, Any]]] = Field(default_factory=dict, alias="recordsByQuery")
    search_payloads: dict[str, dict[str, Any]] = Field(default_factory=dict, alias="searchPayloads")
    fetch_payloads: dict[str, dict[str, Any]] = Field(default_factory=dict, alias="fetchPayloads")
    reference_records: list[dict[str, Any]] = Field(default_factory=list, alias="referenceRecords", max_length=50)


def _to_http(exc: IntelligenceError) -> HTTPException:
    return HTTPException(exc.http_status, detail={"error": exc.code, "message": exc.detail})


def _bind_records(
    raw_list: list[dict[str, Any]],
    principal: Principal,
    *,
    evidence_resolver: CanonicalEvidenceResolver | None = None,
    now: datetime | None = None,
) -> list[SourceRecord]:
    resolver = evidence_resolver or CanonicalEvidenceResolver()
    try:
        return resolver.resolve_records(principal, raw_list, now=now)
    except IntelligenceError as exc:
        raise _to_http(exc) from None
    except Exception as exc:
        raise HTTPException(422, detail={"error": "INVALID_SOURCE_RECORD", "message": str(exc)}) from None


def build_intelligence_router(
    get_db: Callable[[], Any],
    auth_scope: Callable[..., Any],
    *,
    profile: str = "test",
    service_factory: Callable[[], IntelligenceService] | None = None,
    web_artifact_store: Any = None,
    mmi_store: Any = None,
) -> APIRouter:
    router = APIRouter(prefix="/v1/intelligence", tags=["intelligence"])
    lock = threading.Lock()
    holder: dict[str, IntelligenceService] = {}

    def _service() -> IntelligenceService:
        allowed, reason = intelligence_availability_decision(profile=profile)
        if not allowed:
            raise HTTPException(503, detail={"error": reason})
        if service_factory is not None:
            return service_factory()
        with lock:
            if "svc" not in holder:
                holder["svc"] = IntelligenceService(store=PostgresIntelligenceStore(get_db()))
            return holder["svc"]

    def _evidence_resolver() -> CanonicalEvidenceResolver:
        db = get_db()
        return CanonicalEvidenceResolver(
            db=db,
            wex_store=web_artifact_store,
            mmi_store=mmi_store,
            profile=profile,
        )

    async def _principal(s: Annotated[Any, Depends(auth_scope)]) -> Principal:
        return Principal(
            tenant_id=str(s.tenant_id),
            owner_user_id=str(s.user_id),
            workspace_id=str(s.workspace_id),
        )

    P = Annotated[Principal, Depends(_principal)]

    @router.get("/status")
    async def status(_p: P) -> dict[str, Any]:
        allowed, reason = intelligence_availability_decision(profile=profile)
        return {
            "enabled": allowed,
            "reason": reason,
            "profile": profile,
            "productionReady": False,
            "autoPurchaseEnabled": False,
            "autoNotifyEnabled": False,
            "autoWatchEnabled": False,
        }

    @router.post("/analyze")
    async def analyze(body: AnalyzeRequest, principal: P) -> dict[str, Any]:
        svc = _service()
        resolver = _evidence_resolver()
        records = await run_in_threadpool(_bind_records, body.records, principal, evidence_resolver=resolver)
        try:
            extra_buy = [PriceComponent.model_validate(c) for c in body.extra_buy_components]
            extra_sell = [PriceComponent.model_validate(c) for c in body.extra_sell_components]
            fx_rates = [FxRateEvidence.model_validate(f) for f in body.fx_rates]
            return await run_in_threadpool(
                svc.analyze_records,
                principal,
                records,
                target_currency=body.target_currency,
                min_profit_minor=body.min_profit_minor,
                extra_buy_components=extra_buy,
                extra_sell_components=extra_sell,
                fx_rates=fx_rates,
                trend_metric=body.trend_metric,
            )
        except IntelligenceError as exc:
            raise _to_http(exc) from None
        except Exception as exc:
            raise HTTPException(422, detail={"error": "INVALID_ANALYZE_INPUT", "message": str(exc)}) from None

    @router.get("/analyses/{analysis_id}")
    async def get_analysis(analysis_id: str, principal: P) -> dict[str, Any]:
        svc = _service()
        try:
            return await run_in_threadpool(svc.get_analysis, principal, analysis_id)
        except IntelligenceError as exc:
            raise _to_http(exc) from None

    @router.get("/mappings")
    async def list_mappings(principal: P) -> dict[str, Any]:
        svc = _service()
        rows = await run_in_threadpool(svc.list_mappings, principal)
        return {"mappings": [m.model_dump(mode="json") for m in rows]}

    @router.post("/mappings/{mapping_id}/override")
    async def override_mapping(mapping_id: str, body: MappingOverrideRequest, principal: P) -> dict[str, Any]:
        svc = _service()
        try:
            return await run_in_threadpool(
                svc.override_mapping,
                principal,
                mapping_id=mapping_id,
                expected_revision=body.expected_revision,
                action=body.action,
                reason=body.reason,
                second_confirmation=body.second_confirmation,
            )
        except IntelligenceError as exc:
            raise _to_http(exc) from None

    @router.get("/reliability")
    async def reliability_summary(principal: P) -> dict[str, Any]:
        svc = _service()
        profiles = await run_in_threadpool(svc.get_reliability_summary, principal)
        return {"profiles": profiles}

    @router.post("/radar/plan")
    async def run_radar_plan(body: RadarPlanRequest, principal: P) -> dict[str, Any]:
        svc = _service()
        resolver = _evidence_resolver()
        now = datetime.now(UTC)
        plan = DiscoveryPlan(
            plan_id=body.plan_id or f"plan:{uuid7()}",
            tenant_id=principal.tenant_id,
            owner_user_id=principal.owner_user_id,
            workspace_id=principal.workspace_id,
            goal_revision=body.goal_revision,
            target_classes=tuple(body.target_classes),
            regions=tuple(body.regions),
            excluded_sources=tuple(body.excluded_sources),
            excluded_categories=tuple(body.excluded_categories),
            slots=tuple(
                DiscoverySlot(
                    provider_id=s.provider_id,
                    strategy=s.strategy,
                    query=s.query,
                    region=s.region,
                    category=s.category,
                    entity_kind=s.entity_kind,
                    is_exploration=s.is_exploration,
                    admission=s.admission,
                )
                for s in body.slots
            ),
            max_requests=body.max_requests,
            max_candidates=body.max_candidates,
            max_exploration_slots=body.max_exploration_slots,
            target_currency=body.target_currency,
            min_profit_minor=body.min_profit_minor,
            deadline_at=now + timedelta(seconds=body.deadline_seconds),
        )
        records_by_query = {
            q: await run_in_threadpool(_bind_records, raw_list, principal, evidence_resolver=resolver, now=now)
            for q, raw_list in body.records_by_query.items()
        }
        ref_records = await run_in_threadpool(
            _bind_records, body.reference_records, principal, evidence_resolver=resolver, now=now
        )
        adapter = SearchFetchRadarAdapter(
            search_payloads=body.search_payloads,
            fetch_payloads=body.fetch_payloads,
            records_by_slot_query=records_by_query,
        )
        try:
            return await run_in_threadpool(
                svc.run_radar,
                principal,
                plan,
                adapter=adapter,
                reference_records=ref_records,
                now=now,
            )
        except IntelligenceError as exc:
            raise _to_http(exc) from None

    @router.get("/radar/{plan_id}")
    async def get_radar(plan_id: str, principal: P) -> dict[str, Any]:
        svc = _service()
        try:
            return await run_in_threadpool(svc.get_radar, principal, plan_id)
        except IntelligenceError as exc:
            raise _to_http(exc) from None

    return router
