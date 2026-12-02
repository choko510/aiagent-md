"""Gateway-mediated, owner-scoped offline Web Extraction executor (`web_extract_artifact`)."""

from __future__ import annotations

import asyncio
from typing import Any

from aiagent_core import config, control
from aiagent_core.control import Claim
from aiagent_core.db import Database
from aiagent_web_extraction.adapters import (
    from_http_fetch_response,
    to_evidence_records,
    to_observation_records,
)
from aiagent_web_extraction.contracts import (
    ExpectedFieldSpec,
    SelectorQuery,
    WebExtractionError,
)
from aiagent_web_extraction.service import (
    OwnerPrincipal,
    PostgresWebArtifactStore,
    WebExtractionService,
    web_extraction_availability_decision,
)

from .executors import Destination, ExecutorFailed


class WebExtractionToolExecutor:
    """Extracts structured data & grounded Evidence from admitted web artifacts inside an offline worker."""

    def __init__(
        self,
        db: Database | None = None,
        *,
        service: WebExtractionService | None = None,
    ) -> None:
        self.db = db
        if service is not None:
            self.service = service
        elif db is not None:
            self.service = WebExtractionService(store=PostgresWebArtifactStore(db))
        else:
            self.service = WebExtractionService()
        self.context: dict[str, dict[str, Any]] = {}

    def destination(self) -> Destination | None:
        # Strict separation of fetch vs extract: zero network egress.
        return None

    def _resolve_principal(
        self, ctx: dict[str, Any], *, for_update: bool = False
    ) -> tuple[OwnerPrincipal, Claim | None]:
        tenant_id = str(ctx["tenant_id"])
        owner_user_id = str(ctx["owner_user_id"])
        task_id = str(ctx["task_id"])
        if self.db is None:
            workspace_id = str(ctx.get("workspace_id") or f"ws:{tenant_id}")
            return OwnerPrincipal(tenant_id, owner_user_id, workspace_id), None

        claim = Claim(
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            task_id=task_id,
            run_id=str(ctx["run_id"]),
            lease_epoch=int(ctx["lease_epoch"]),
            goal_revision=int(ctx["goal_revision"]),
            worker_ref=str(ctx["worker_ref"]),
            restore_incarnation=int(ctx["restore_incarnation"]),
        )
        with self.db.tx(tenant=claim.tenant_id) as c:
            try:
                control.check_current(c, claim, for_update=for_update)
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
        return OwnerPrincipal(claim.tenant_id, claim.owner_user_id, workspace_id), claim

    def record_fetch_response(self, ctx: dict[str, Any], response: Any) -> str | None:
        """Persist an immutable HTTP fetch response as an owner-scoped artifact for offline extraction."""
        if not ctx or not {"tenant_id", "owner_user_id", "task_id"}.issubset(ctx):
            return None
        principal, _ = self._resolve_principal(ctx, for_update=False)
        req = from_http_fetch_response(response, provenance_kind="SERVER_FETCH")
        stored = self.service.register_artifact(principal, req.artifact)
        return stored.artifact_id

    def _execute_sync(self, ctx: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
        allowed, reason = web_extraction_availability_decision(profile=config.profile())
        if not allowed:
            raise ExecutorFailed(reason)

        principal, claim = self._resolve_principal(ctx, for_update=False)
        artifact_id = str(args["artifactId"])

        expected_fields = tuple(
            ExpectedFieldSpec.from_dict(item) for item in (args.get("expectedFields") or ()) if isinstance(item, dict)
        )
        selectors = tuple(
            SelectorQuery.from_dict(item) for item in (args.get("selectors") or ()) if isinstance(item, dict)
        )
        result = self.service.extract_artifact(
            principal,
            artifact_id,
            expected_fields=expected_fields,
            selectors=selectors,
            locale_hint=args.get("localeHint"),
            timezone_hint=args.get("timezoneHint"),
            char_budget=int(args.get("charBudget", 16_384)),
            max_claims=int(args.get("maxClaims", 100)),
        )

        # Re-verify live Run fence and active scope before returning grounded Evidence.
        if self.db is not None and claim is not None:
            self._resolve_principal(ctx, for_update=True)

        payload = result.to_context_payload()
        payload["artifactId"] = artifact_id
        payload["evidence"] = to_evidence_records(result, artifact_id=artifact_id)
        payload["observations"] = to_observation_records(
            result,
            task_id=str(ctx.get("task_id") or "") or None,
            run_id=str(ctx.get("run_id") or "") or None,
            owner_user_id=principal.owner_user_id,
            artifact_id=artifact_id,
        )
        return payload

    async def execute(self, effect_key: str, args: dict[str, Any], permit: str | None) -> dict[str, Any]:
        del permit
        ctx = self.context.pop(effect_key, None)
        if ctx is None:
            raise ExecutorFailed("missing web extraction execution context")
        try:
            return await asyncio.to_thread(self._execute_sync, ctx, args)
        except ExecutorFailed:
            raise
        except WebExtractionError as exc:
            raise ExecutorFailed(exc.code) from exc

    async def query(self, effect_key: str, permit: str | None = None) -> dict[str, Any] | None:
        del effect_key, permit
        return None
