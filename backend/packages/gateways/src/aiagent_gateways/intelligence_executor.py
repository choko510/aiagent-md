"""Gateway-mediated, owner-scoped read-only Intelligence Foundation executor (with X Deep Research)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from aiagent_connectors.x_v2.contracts import XExecutionContext, XProviderError, XProviderId
from aiagent_connectors.x_v2.port import XProviderRouter
from aiagent_core import config, control
from aiagent_core.control import Claim
from aiagent_core.db import Database
from aiagent_domain import uuid7
from aiagent_intelligence import (
    CanonicalEvidenceResolver,
    DiscoveryPlan,
    DiscoverySlot,
    InMemoryIntelligenceStore,
    IntelligenceError,
    IntelligenceService,
    IntelligenceStore,
    PostgresIntelligenceStore,
    Principal,
    SearchFetchRadarAdapter,
    SourceRecord,
    intelligence_availability_decision,
)
from aiagent_intelligence.x_research import XDeepResearchPipeline, XResearchBudget

from .executors import Destination, ExecutorFailed


class IntelligenceToolExecutor:
    """Executes read-only Intelligence analysis behind Tool Gateway with Run fencing."""

    def __init__(
        self,
        db: Database | None = None,
        *,
        store: IntelligenceStore | None = None,
        web_artifact_store: Any = None,
        mmi_store: Any = None,
        x_router: XProviderRouter | None = None,
    ) -> None:
        self.db = db
        self._store = store
        self._web_artifact_store = web_artifact_store
        self._mmi_store = mmi_store
        self._x_router = x_router
        self.context: dict[str, dict[str, Any]] = {}

    def destination(self) -> Destination | None:
        return None

    def _resolve_principal_and_store(self, ctx: dict[str, Any]) -> tuple[Principal, IntelligenceStore, Claim | None]:
        if not ctx or "tenant_id" not in ctx or "owner_user_id" not in ctx:
            raise ExecutorFailed("NO_ADMISSION_CONTEXT")
        if self.db is not None:
            claim = Claim(
                tenant_id=str(ctx["tenant_id"]),
                owner_user_id=str(ctx["owner_user_id"]),
                task_id=str(ctx["task_id"]),
                run_id=str(ctx["run_id"]),
                lease_epoch=int(ctx["lease_epoch"]),
                goal_revision=int(ctx["goal_revision"]),
                worker_ref=str(ctx["worker_ref"]),
                restore_incarnation=int(ctx["restore_incarnation"]),
            )
            with self.db.tx(tenant=claim.tenant_id) as c:
                try:
                    control.check_current(c, claim)
                except control.ControlError as exc:
                    raise ExecutorFailed(exc.code) from exc
                task = c.execute(
                    "SELECT workspace_id FROM agent.tasks WHERE tenant_id=%s AND id=%s AND owner_user_id=%s",
                    (claim.tenant_id, claim.task_id, claim.owner_user_id),
                ).fetchone()
                if task is None:
                    raise ExecutorFailed("SCOPE_REVOKED")
                workspace_id = str(task["workspace_id"])
                if not control.scope_active(c, claim.tenant_id, claim.owner_user_id, workspace_id):
                    raise ExecutorFailed("SCOPE_REVOKED")
            principal = Principal(
                tenant_id=claim.tenant_id,
                owner_user_id=claim.owner_user_id,
                workspace_id=workspace_id,
            )
            return principal, self._store or PostgresIntelligenceStore(self.db), claim

        workspace_id = str(ctx.get("workspace_id") or "")
        if not workspace_id:
            raise ExecutorFailed("SCOPE_REVOKED")
        principal = Principal(
            tenant_id=str(ctx["tenant_id"]),
            owner_user_id=str(ctx["owner_user_id"]),
            workspace_id=workspace_id,
        )
        return principal, self._store or InMemoryIntelligenceStore(), None

    def _recheck_run_fence(self, claim: Claim | None, principal: Principal) -> None:
        if self.db is not None and claim is not None:
            with self.db.tx(tenant=claim.tenant_id) as c:
                try:
                    control.check_current(c, claim, for_update=True)
                except control.ControlError as exc:
                    raise ExecutorFailed(exc.code) from exc
                if not control.scope_active(c, claim.tenant_id, claim.owner_user_id, principal.workspace_id):
                    raise ExecutorFailed("SCOPE_REVOKED")

    async def _run_x_deep_research(self, ctx: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
        allowed, reason = intelligence_availability_decision(profile=config.profile())
        if not allowed:
            raise ExecutorFailed(reason)
        if self._x_router is None:
            raise ExecutorFailed("X_RESEARCH_ROUTER_UNCONFIGURED")

        principal, store, claim = await asyncio.to_thread(self._resolve_principal_and_store, ctx)
        service = IntelligenceService(store=store)

        topic = str(args.get("xQuery") or args.get("query") or "").strip()
        if not topic:
            raise ExecutorFailed("X_RESEARCH_TOPIC_REQUIRED")

        raw_provider = args.get("xProvider")
        preferred_provider: XProviderId | None = None
        if raw_provider in ("twifork", "twscrape", "official_x_api"):
            preferred_provider = raw_provider

        max_cand = int(args.get("maxCandidates") or 50)
        budget = XResearchBudget(
            max_queries=min(4, max(1, int(args.get("maxQueries") or 4))),
            max_total_posts=min(max(1, max_cand), 500),
            max_posts_per_query=min(max(1, max_cand), 500),
        )

        fence_checker = None
        if self.db is not None and claim is not None:
            from aiagent_connectors.x_v2.run_fence import PostgresRunFenceAuthority

            fence_checker = PostgresRunFenceAuthority(self.db).as_checker()

        x_ctx = XExecutionContext(
            tenant_id=principal.tenant_id,
            owner_id=principal.owner_user_id,
            workspace_id=principal.workspace_id,
            principal_kind="user_run",
            task_id=claim.task_id if claim is not None else None,
            run_id=claim.run_id if claim is not None else None,
            run_lease_epoch=claim.lease_epoch if claim is not None else None,
            expected_lease_epoch=claim.lease_epoch if claim is not None else None,
            goal_revision=claim.goal_revision if claim is not None else None,
            worker_ref=claim.worker_ref if claim is not None else None,
            written_permission_attested=False,  # X-P03: enforced by XPermissionAuthority
            user_consent_attested=True,
            read_scope_granted=True,
            write_scope_granted=False,
            credential_ref=str(args["credentialRef"]) if args.get("credentialRef") else None,
            run_fence_checker=fence_checker,
        )

        pipeline = XDeepResearchPipeline(self._x_router, intelligence_service=service)
        try:
            report = await pipeline.run(
                topic,
                x_ctx,
                budget=budget,
                preferred_provider=preferred_provider,
            )
        except XProviderError as exc:
            raise ExecutorFailed(exc.code.value) from exc
        except IntelligenceError as exc:
            raise ExecutorFailed(exc.code) from exc

        await asyncio.to_thread(self._recheck_run_fence, claim, principal)
        return {
            "untrustedData": True,
            "action": "x_deep_research",
            "result": report.model_dump(mode="json"),
        }

    def _run_sync(self, ctx: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
        allowed, reason = intelligence_availability_decision(profile=config.profile())
        if not allowed:
            raise ExecutorFailed(reason)

        principal, store, claim = self._resolve_principal_and_store(ctx)
        service = IntelligenceService(store=store)
        resolver = CanonicalEvidenceResolver(
            db=self.db,
            wex_store=self._web_artifact_store,
            mmi_store=self._mmi_store,
            profile=config.profile(),
        )

        raw_records = args.get("records") or []
        parsed_records: list[SourceRecord] = []
        for raw in raw_records:
            if not isinstance(raw, dict):
                raise ExecutorFailed("INVALID_RECORD")
            scoped_in = dict(raw)
            if "entity_kind" not in scoped_in and args.get("entityKind"):
                scoped_in["entity_kind"] = args["entityKind"]
            try:
                parsed_records.append(resolver.resolve_record(principal, scoped_in))
            except IntelligenceError as exc:
                raise ExecutorFailed(exc.code) from exc
            except Exception as exc:
                raise ExecutorFailed(f"INVALID_RECORD:{exc}") from exc

        action = str(args["action"])
        try:
            if action in {"analyze", "compare"}:
                min_profit = int(args["minProfitMinor"]) if args.get("minProfitMinor") is not None else None
                target_currency = str(args.get("targetCurrency") or "JPY")
                res = service.analyze_records(
                    principal,
                    parsed_records,
                    target_currency=target_currency,
                    min_profit_minor=min_profit,
                )
            elif action == "reliability":
                if parsed_records:
                    service.record_source_records(principal, parsed_records)
                res = {"profiles": service.get_reliability_summary(principal)}
            elif action == "radar":
                query = str(args.get("query") or "discovery")
                kind: Literal[
                    "product",
                    "hotel_property",
                    "hotel_rate",
                    "organization",
                    "retailer_storefront",
                    "public_person",
                    "service",
                    "topic",
                ] = args.get("entityKind") or "product"
                regions = tuple(str(r) for r in (args.get("regions") or ["JP"]))
                max_cand = int(args.get("maxCandidates") or 50)
                now = datetime.now(UTC)
                plan = DiscoveryPlan(
                    plan_id=f"plan:{uuid7()}",
                    tenant_id=principal.tenant_id,
                    owner_user_id=principal.owner_user_id,
                    workspace_id=principal.workspace_id,
                    goal_revision=claim.goal_revision if claim is not None else 1,
                    target_classes=(kind,),
                    regions=regions,
                    slots=(
                        DiscoverySlot(
                            provider_id="tool_input",
                            strategy="search_expansion",
                            query=query,
                            region=regions[0],
                            entity_kind=kind,
                            is_exploration=True,
                        ),
                    ),
                    max_requests=5,
                    max_candidates=max_cand,
                    max_exploration_slots=2,
                    target_currency=str(args.get("targetCurrency") or "JPY"),
                    min_profit_minor=int(args["minProfitMinor"]) if args.get("minProfitMinor") is not None else None,
                    deadline_at=now + timedelta(seconds=60),
                )
                adapter = SearchFetchRadarAdapter(records_by_slot_query={query: parsed_records})
                res = service.run_radar(principal, plan, adapter=adapter, now=now)
            else:
                raise ExecutorFailed("UNSUPPORTED_ACTION")
        except IntelligenceError as exc:
            raise ExecutorFailed(exc.code) from exc

        self._recheck_run_fence(claim, principal)
        return {
            "untrustedData": True,
            "action": action,
            "result": res,
        }

    async def execute(self, effect_key: str, args: dict[str, Any], permit: str | None) -> dict[str, Any]:
        del permit
        ctx = self.context.pop(effect_key, {})
        if str(args.get("action") or "") == "x_deep_research":
            return await self._run_x_deep_research(ctx, args)
        return await asyncio.to_thread(self._run_sync, ctx, args)

    async def query(self, effect_key: str, permit: str | None = None) -> dict[str, Any] | None:
        del effect_key, permit
        return None
