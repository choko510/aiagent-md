"""Notification Intelligence with deterministic priority, quiet hours, digest, dedup, and zero required-notification loss (BE-21)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class NotificationIntent(StrEnum):
    REQUIRED_ALERT = "required_alert"
    ACTION_APPROVAL = "action_approval"
    OPPORTUNITY = "opportunity"
    DIGEST_UPDATE = "digest_update"
    LOW_PRIORITY = "low_priority"


class DeliveryAction(StrEnum):
    DELIVER_NOW = "deliver_now"
    DEFER_DIGEST = "defer_digest"
    SUPPRESS = "suppress"


@dataclass(frozen=True)
class NotificationCandidate:
    notification_id: str
    tenant_id: str
    destination_id: str
    dedup_key: str
    intent: NotificationIntent
    title: str
    body: str
    created_epoch: float
    expires_epoch: float | None = None
    user_required: bool = False
    learned_suppress_score: float = 0.0


@dataclass(frozen=True)
class NotificationDecision:
    notification_id: str
    destination_id: str
    action: DeliveryAction
    priority: int
    suppression_reason: str | None = None


_BASE_PRIORITY: dict[NotificationIntent, int] = {
    NotificationIntent.REQUIRED_ALERT: 100,
    NotificationIntent.ACTION_APPROVAL: 90,
    NotificationIntent.OPPORTUNITY: 60,
    NotificationIntent.DIGEST_UPDATE: 40,
    NotificationIntent.LOW_PRIORITY: 20,
}


class NotificationIntelligenceEngine:
    """Routes notifications per destination while strictly preserving user-required alerts."""

    def __init__(self, *, quiet_start_hour: int = 23, quiet_end_hour: int = 7, suppress_threshold: float = 0.8) -> None:
        self._quiet_start = quiet_start_hour
        self._quiet_end = quiet_end_hour
        self._suppress_threshold = suppress_threshold
        self._seen_by_dest: dict[str, set[str]] = {}
        self._digest_queues: dict[str, list[NotificationCandidate]] = {}
        self.audit_log: list[NotificationDecision] = []

    def _in_quiet_hours(self, local_hour: int) -> bool:
        if self._quiet_start > self._quiet_end:
            return local_hour >= self._quiet_start or local_hour < self._quiet_end
        return self._quiet_start <= local_hour < self._quiet_end

    def evaluate(self, candidate: NotificationCandidate, *, now_epoch: float, local_hour: int) -> NotificationDecision:
        prio = _BASE_PRIORITY[candidate.intent]
        dest_scope = f"{candidate.tenant_id}|{candidate.destination_id}"

        # Hard invariant: user-designated required notifications are NEVER suppressed by learning or quiet hours
        if candidate.user_required or candidate.intent == NotificationIntent.REQUIRED_ALERT:
            dec = NotificationDecision(
                notification_id=candidate.notification_id,
                destination_id=candidate.destination_id,
                action=DeliveryAction.DELIVER_NOW,
                priority=max(prio, 100),
                suppression_reason=None,
            )
            self.audit_log.append(dec)
            return dec

        if candidate.expires_epoch is not None and now_epoch >= candidate.expires_epoch:
            dec = NotificationDecision(
                notification_id=candidate.notification_id,
                destination_id=candidate.destination_id,
                action=DeliveryAction.SUPPRESS,
                priority=prio,
                suppression_reason="expired",
            )
            self.audit_log.append(dec)
            return dec

        seen = self._seen_by_dest.setdefault(dest_scope, set())
        if candidate.dedup_key in seen:
            dec = NotificationDecision(
                notification_id=candidate.notification_id,
                destination_id=candidate.destination_id,
                action=DeliveryAction.SUPPRESS,
                priority=prio,
                suppression_reason="duplicate_for_destination",
            )
            self.audit_log.append(dec)
            return dec
        seen.add(candidate.dedup_key)

        if (
            candidate.learned_suppress_score >= self._suppress_threshold
            and candidate.intent != NotificationIntent.ACTION_APPROVAL
        ):
            dec = NotificationDecision(
                notification_id=candidate.notification_id,
                destination_id=candidate.destination_id,
                action=DeliveryAction.SUPPRESS,
                priority=prio,
                suppression_reason="learned_low_value",
            )
            self.audit_log.append(dec)
            return dec

        if self._in_quiet_hours(local_hour) and candidate.intent != NotificationIntent.ACTION_APPROVAL:
            self._digest_queues.setdefault(dest_scope, []).append(candidate)
            dec = NotificationDecision(
                notification_id=candidate.notification_id,
                destination_id=candidate.destination_id,
                action=DeliveryAction.DEFER_DIGEST,
                priority=prio,
                suppression_reason="quiet_hours_digest",
            )
            self.audit_log.append(dec)
            return dec

        dec = NotificationDecision(
            notification_id=candidate.notification_id,
            destination_id=candidate.destination_id,
            action=DeliveryAction.DELIVER_NOW,
            priority=prio,
        )
        self.audit_log.append(dec)
        return dec

    def flush_digest(self, *, tenant_id: str, destination_id: str) -> list[NotificationCandidate]:
        return self._digest_queues.pop(f"{tenant_id}|{destination_id}", [])


class PostgresNotificationDigestStore:
    """PostgreSQL-backed durable notification intelligence & digest queue (Migration 0053, R1-C)."""

    def __init__(self, conn: Any, *, engine: NotificationIntelligenceEngine | None = None) -> None:
        self._conn = conn
        self._engine = engine or NotificationIntelligenceEngine()

    def enqueue(
        self,
        *,
        candidate: NotificationCandidate,
        owner_user_id: str,
        now_epoch: float,
        local_hour: int,
    ) -> NotificationDecision:
        import uuid

        dec = self._engine.evaluate(candidate, now_epoch=now_epoch, local_hour=local_hour)
        nid = str(uuid.uuid4())
        ins = self._conn.execute(
            """
            INSERT INTO agent.notification_digest_queue (
              tenant_id, id, owner_user_id, destination_id, dedup_key, intent,
              title, body, user_required, action, priority, suppression_reason
            ) VALUES (
              %s::uuid, %s::uuid, %s::uuid, %s, %s, %s,
              %s, %s, %s, %s, %s, %s
            )
            ON CONFLICT (tenant_id, destination_id, dedup_key) DO NOTHING
            RETURNING id::text
            """,
            (
                candidate.tenant_id,
                nid,
                owner_user_id,
                candidate.destination_id,
                candidate.dedup_key,
                candidate.intent.value,
                candidate.title,
                candidate.body,
                candidate.user_required,
                dec.action.value,
                dec.priority,
                dec.suppression_reason,
            ),
        ).fetchone()
        if ins is None and not candidate.user_required:
            return NotificationDecision(
                notification_id=candidate.notification_id,
                destination_id=candidate.destination_id,
                action=DeliveryAction.SUPPRESS,
                priority=dec.priority,
                suppression_reason="duplicate_in_pg_outbox",
            )
        return dec

    def flush_pending_digest(self, *, tenant_id: str, destination_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            UPDATE agent.notification_digest_queue
               SET flushed_at = now()
             WHERE tenant_id = %s::uuid
               AND destination_id = %s
               AND action = 'defer_digest'
               AND flushed_at IS NULL
            RETURNING id::text, title, body, intent, priority
            """,
            (tenant_id, destination_id),
        ).fetchall()
        return [dict(r) for r in rows]
