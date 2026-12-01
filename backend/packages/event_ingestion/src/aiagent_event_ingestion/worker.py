"""Durable inbox worker for AI-08 Event-driven Agent (SKIP LOCKED + lease fencing + idempotent Task dispatch)."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime

from .contracts import DispatchReceipt, EventIngestionError, EventValidationError
from .store import EventIngestionStore

_LOG = logging.getLogger("aiagent.event_ingestion.worker")


class EventIngestionWorker:
    """Claims durable ingress receipts and dispatches at most one Task per (subscription_generation, delivery_id)."""

    def __init__(
        self,
        store: EventIngestionStore,
        *,
        worker_id: str | None = None,
        lease_seconds: float = 30.0,
        max_attempts: int = 5,
        backoff_seconds: float = 5.0,
    ) -> None:
        self.store = store
        self.worker_id = worker_id or f"event-worker-{uuid.uuid4().hex[:12]}"
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts
        self.backoff_seconds = backoff_seconds

    def process_one(
        self,
        *,
        tenant_id: str | None = None,
        subscription_id: str | None = None,
        now: datetime | None = None,
    ) -> DispatchReceipt | None:
        receipt = self.store.claim_next_receipt(
            worker_id=self.worker_id,
            lease_seconds=self.lease_seconds,
            max_attempts=self.max_attempts,
            tenant_id=tenant_id,
            subscription_id=subscription_id,
            now=now,
        )
        if receipt is None:
            return None

        try:
            return self.store.settle_receipt_tx(
                receipt,
                expected_lease_epoch=receipt.lease_epoch,
                expected_claim_owner=self.worker_id,
                now=now,
            )
        except (EventValidationError, ValueError) as exc:
            _LOG.warning(
                "non-retryable event dispatch error receipt=%s code=%s", receipt.receipt_id, type(exc).__name__
            )
            self.store.nack_receipt(
                receipt.tenant_id,
                receipt.receipt_id,
                lease_epoch=receipt.lease_epoch,
                expected_claim_owner=self.worker_id,
                error_code=exc.code if isinstance(exc, EventIngestionError) else type(exc).__name__,
                retryable=False,
                backoff_seconds=self.backoff_seconds,
                now=now,
            )
            return None
        except Exception as exc:
            _LOG.warning("retryable event dispatch failure receipt=%s err=%s", receipt.receipt_id, type(exc).__name__)
            self.store.nack_receipt(
                receipt.tenant_id,
                receipt.receipt_id,
                lease_epoch=receipt.lease_epoch,
                expected_claim_owner=self.worker_id,
                error_code=exc.code if isinstance(exc, EventIngestionError) else type(exc).__name__,
                retryable=receipt.attempts < min(self.max_attempts, receipt.max_attempts),
                backoff_seconds=self.backoff_seconds,
                now=now,
            )
            return None

    def run_once(
        self,
        *,
        batch: int = 20,
        tenant_id: str | None = None,
        subscription_id: str | None = None,
        now: datetime | None = None,
    ) -> list[DispatchReceipt]:
        bounded = max(1, min(batch, 100))
        out: list[DispatchReceipt] = []
        for _ in range(bounded):
            disp = self.process_one(tenant_id=tenant_id, subscription_id=subscription_id, now=now)
            if disp is None:
                break
            out.append(disp)
        return out
