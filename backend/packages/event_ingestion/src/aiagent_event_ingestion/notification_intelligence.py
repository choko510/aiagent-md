"""Notification Intelligence with deterministic priority, quiet hours, digest, dedup, and zero required-notification loss (BE-21)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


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
