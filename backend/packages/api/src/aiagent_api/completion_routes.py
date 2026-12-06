"""Additive authenticated API routes wiring Durable Feedback Learning, Persistent Goals, Notification Intelligence, and Telegram into create_app() (R1-1)."""

import os
from collections.abc import Callable
from typing import Annotated, Any

from aiagent_automation.persistent_goal import PostgresPersistentGoalStore
from aiagent_connectors.telegram_adapter import TelegramAuthError, TelegramBidirectionalAdapter
from aiagent_core.commands import Scope
from aiagent_event_ingestion.notification_intelligence import (
    NotificationCandidate,
    NotificationIntent,
    PostgresNotificationDigestStore,
)
from aiagent_memory.feedback_learning import (
    FeedbackError,
    FeedbackIntent,
    FeedbackScope,
    PostgresFeedbackLearningStore,
)
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field


class FeedbackRecordIn(BaseModel):
    key: str = Field(min_length=1, max_length=128)
    intent: FeedbackIntent
    scope: FeedbackScope
    scope_id: str = Field(min_length=1, max_length=256)
    value: Any
    expected_version: int | None = None
    source_task_id: str | None = None
    evidence_id: str | None = None
    reason: str = ""


class FeedbackUndoIn(BaseModel):
    key: str = Field(min_length=1, max_length=128)
    scope: FeedbackScope
    scope_id: str = Field(min_length=1, max_length=256)
    expected_version: int = Field(ge=1)


class GoalCreateIn(BaseModel):
    objective: str = Field(min_length=1, max_length=4000)
    constraints: list[str] = Field(default_factory=list)
    budget_micro_usd: int = Field(default=1_000_000, ge=0)
    priority: int = 50
    deadline_iso: str | None = None


class GoalHeartbeatIn(BaseModel):
    worker_id: str = Field(min_length=1, max_length=128)
    state_fingerprint: str = Field(min_length=1, max_length=256)
    logical_event_key: str | None = None
    reserve_micro_usd: int = Field(default=0, ge=0)
    lease_seconds: int = Field(default=30, ge=1, le=300)


class NotificationEvalIn(BaseModel):
    notification_id: str = Field(min_length=1, max_length=128)
    destination_id: str = Field(min_length=1, max_length=256)
    dedup_key: str = Field(min_length=1, max_length=256)
    intent: NotificationIntent
    title: str = Field(min_length=1, max_length=256)
    body: str = Field(min_length=1, max_length=4000)
    user_required: bool = False
    now_epoch: float = 0.0
    local_hour: int = Field(default=12, ge=0, le=23)
    learned_suppress_score: float = Field(default=0.0, ge=0.0, le=1.0)


class TelegramInboundIn(BaseModel):
    update_id: int
    chat_id: int
    text: str = Field(min_length=1, max_length=4000)


def build_completion_router(
    get_db: Callable[[], Any],
    scope_dep: Callable[..., Any],
    *,
    telegram_adapter: TelegramBidirectionalAdapter | None = None,
) -> APIRouter:
    router = APIRouter(tags=["backend-completion"])
    S = Annotated[Scope, Depends(scope_dep)]
    tg = telegram_adapter or TelegramBidirectionalAdapter(
        pairing_secret=os.environ.get("AIAGENT_TELEGRAM_PAIRING_SECRET", "dev-only-telegram-pairing-key-00")
    )

    @router.post("/v1/feedback-learning")
    async def record_feedback(body: FeedbackRecordIn, sc: S) -> dict[str, Any]:
        with get_db().tx(tenant=sc.tenant_id) as conn:
            store = PostgresFeedbackLearningStore(conn)
            try:
                entry = store.record(
                    tenant_id=str(sc.tenant_id),
                    owner_user_id=str(sc.user_id),
                    workspace_id=str(sc.workspace_id),
                    key=body.key,
                    intent=body.intent,
                    scope=body.scope,
                    scope_id=body.scope_id,
                    value=body.value,
                    expected_version=body.expected_version,
                    source_task_id=body.source_task_id,
                    evidence_id=body.evidence_id,
                    reason=body.reason,
                )
            except FeedbackError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "entryId": entry.entry_id,
            "key": entry.key,
            "version": entry.version,
            "scope": entry.scope.value,
            "scopeId": entry.scope_id,
            "value": entry.value,
            "active": entry.active,
        }

    @router.get("/v1/feedback-learning/resolve")
    async def resolve_feedback(
        sc: S,
        task_id: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        scopes: dict[FeedbackScope, str] = {
            FeedbackScope.USER: str(sc.user_id),
            FeedbackScope.WORKSPACE: str(sc.workspace_id),
        }
        if project_id:
            scopes[FeedbackScope.PROJECT] = project_id
        if task_id:
            scopes[FeedbackScope.TASK] = task_id
        with get_db().tx(tenant=sc.tenant_id) as conn:
            resolved = PostgresFeedbackLearningStore(conn).resolve_deterministic(
                tenant_id=str(sc.tenant_id), scopes=scopes
            )
        return {
            "entries": {
                k: {
                    "entryId": v.entry_id,
                    "version": v.version,
                    "scope": v.scope.value,
                    "intent": v.intent.value,
                    "value": v.value,
                }
                for k, v in resolved.items()
            }
        }

    @router.post("/v1/feedback-learning/undo")
    async def undo_feedback(body: FeedbackUndoIn, sc: S) -> dict[str, Any]:
        with get_db().tx(tenant=sc.tenant_id) as conn:
            store = PostgresFeedbackLearningStore(conn)
            try:
                restored = store.undo(
                    tenant_id=str(sc.tenant_id),
                    owner_user_id=str(sc.user_id),
                    workspace_id=str(sc.workspace_id),
                    scope=body.scope,
                    scope_id=body.scope_id,
                    key=body.key,
                    expected_version=body.expected_version,
                )
            except FeedbackError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "restored": restored is not None,
            "version": restored.version if restored is not None else None,
            "value": restored.value if restored is not None else None,
        }

    @router.post("/v1/goals")
    async def create_goal(body: GoalCreateIn, sc: S) -> dict[str, Any]:
        with get_db().tx(tenant=sc.tenant_id) as conn:
            goal = PostgresPersistentGoalStore(conn).create_goal(
                tenant_id=str(sc.tenant_id),
                owner_user_id=str(sc.user_id),
                workspace_id=str(sc.workspace_id),
                objective=body.objective,
                constraints=body.constraints,
                budget_micro_usd=body.budget_micro_usd,
                priority=body.priority,
                deadline_iso=body.deadline_iso,
            )
        return goal

    @router.get("/v1/goals/{goal_id}")
    async def get_goal(goal_id: str, sc: S) -> dict[str, Any]:
        with get_db().tx(tenant=sc.tenant_id) as conn:
            goal = PostgresPersistentGoalStore(conn).get_goal(tenant_id=str(sc.tenant_id), goal_id=goal_id)
        if goal is None:
            raise HTTPException(status_code=404, detail="goal not found")
        return goal

    @router.post("/v1/goals/{goal_id}/heartbeat")
    async def goal_heartbeat(goal_id: str, body: GoalHeartbeatIn, sc: S) -> dict[str, Any]:
        with get_db().tx(tenant=sc.tenant_id) as conn:
            store = PostgresPersistentGoalStore(conn)
            token = store.acquire_atomic_lease(
                tenant_id=str(sc.tenant_id),
                goal_id=goal_id,
                worker_id=body.worker_id,
                lease_seconds=body.lease_seconds,
            )
            if token is None:
                return {"action": "noop_idle", "llmCalls": 0, "reason": "lease held by another worker"}
            dec = store.evaluate_and_dispatch(
                tenant_id=str(sc.tenant_id),
                goal_id=goal_id,
                worker_id=body.worker_id,
                lease_token=token,
                state_fingerprint=body.state_fingerprint,
                logical_event_key=body.logical_event_key,
                reserve_micro_usd=body.reserve_micro_usd,
            )
        return {
            "action": dec.action.value,
            "llmCalls": dec.llm_calls,
            "taskId": dec.task_id,
            "leaseToken": token,
            "reason": dec.reason,
        }

    @router.post("/v1/goals/{goal_id}/cancel")
    async def cancel_goal(goal_id: str, sc: S) -> dict[str, Any]:
        with get_db().tx(tenant=sc.tenant_id) as conn:
            ok = PostgresPersistentGoalStore(conn).cancel_goal(tenant_id=str(sc.tenant_id), goal_id=goal_id)
        if not ok:
            raise HTTPException(status_code=404, detail="goal not found")
        return {"cancelled": True, "goalId": goal_id}

    @router.post("/v1/notifications/evaluate")
    async def evaluate_notification(body: NotificationEvalIn, sc: S) -> dict[str, Any]:
        cand = NotificationCandidate(
            notification_id=body.notification_id,
            tenant_id=str(sc.tenant_id),
            destination_id=body.destination_id,
            dedup_key=body.dedup_key,
            intent=body.intent,
            title=body.title,
            body=body.body,
            created_epoch=body.now_epoch,
            user_required=body.user_required,
            learned_suppress_score=body.learned_suppress_score,
        )
        with get_db().tx(tenant=sc.tenant_id) as conn:
            dec = PostgresNotificationDigestStore(conn).enqueue(
                candidate=cand,
                owner_user_id=str(sc.user_id),
                now_epoch=body.now_epoch,
                local_hour=body.local_hour,
            )
        return {
            "action": dec.action.value,
            "priority": dec.priority,
            "suppressionReason": dec.suppression_reason,
        }

    @router.post("/v1/channels/telegram/inbound")
    async def telegram_inbound(body: TelegramInboundIn, sc: S) -> dict[str, Any]:
        try:
            cmd = tg.handle_inbound(update_id=body.update_id, chat_id=body.chat_id, text=body.text)
        except TelegramAuthError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if cmd.tenant_id != str(sc.tenant_id):
            raise HTTPException(status_code=403, detail="telegram chat tenant mismatch")
        return {
            "kind": cmd.kind.value,
            "targetId": cmd.target_id,
            "text": cmd.text,
            "tenantId": cmd.tenant_id,
            "userId": cmd.user_id,
        }

    return router
