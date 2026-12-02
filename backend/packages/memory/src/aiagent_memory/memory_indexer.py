"""Bounded semantic index worker with CAS on revision/source_epoch/restore_incarnation."""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal, Protocol

from aiagent_context.models import SafeStop, forbid_secrets, utc_instant

from .mem0_adapter import Mem0SemanticAdapter, semantic_memory_availability_decision
from .retrieval import MemoryRecord


@dataclass(frozen=True, slots=True)
class MemoryIndexJob:
    tenant_id: str
    job_id: str
    owner_user_id: str
    task_id: str
    memory_id: str
    job_kind: Literal["upsert", "delete", "reindex"]
    target_revision: int
    target_source_epoch: int
    restore_incarnation: int
    embedding_model_version: str
    attempts: int = 1
    max_attempts: int = 5


@dataclass(frozen=True, slots=True)
class MemoryIndexMaterial:
    record: MemoryRecord
    current_source_epoch: int
    current_restore_incarnation: int


@dataclass(frozen=True, slots=True)
class MemoryIndexBatchReport:
    claimed: int = 0
    indexed: int = 0
    deleted: int = 0
    rejected_stale: int = 0
    failed: int = 0
    disabled_reason: str | None = None


class MemoryIndexQueuePort(Protocol):
    def claim_jobs(self, worker_id: str, *, limit: int) -> tuple[MemoryIndexJob, ...]: ...
    def load_active_material(self, job: MemoryIndexJob, *, now: datetime) -> MemoryIndexMaterial | None: ...
    def complete_delete(self, job: MemoryIndexJob, *, reason: str | None = None) -> None: ...
    def reject_stale(self, job: MemoryIndexJob, *, reason: str) -> None: ...
    def fail_job(self, job: MemoryIndexJob, *, error_code: str) -> None: ...
    def commit_indexed(
        self,
        job: MemoryIndexJob,
        *,
        content_digest: str,
        vector_dims: int,
        vector: tuple[float, ...] | None = None,
    ) -> Literal["indexed", "rejected_stale"]: ...


class BoundedMemoryIndexer:
    """Processes bounded batches of durable memory_index_jobs with strict CAS checks."""

    def __init__(
        self,
        queue: MemoryIndexQueuePort,
        adapter: Mem0SemanticAdapter,
        *,
        worker_id: str = "mem0-indexer",
        max_jobs_per_batch: int = 20,
        deadline_s: float = 10.0,
    ) -> None:
        self.queue = queue
        self.adapter = adapter
        self.worker_id = worker_id
        self.max_jobs_per_batch = max(1, min(max_jobs_per_batch, 100))
        self.deadline_s = max(0.1, min(deadline_s, 120.0))

    def process_batch(self, *, now: datetime | None = None) -> MemoryIndexBatchReport:
        allowed, reason = semantic_memory_availability_decision()
        if not allowed:
            return MemoryIndexBatchReport(disabled_reason=reason)
        cur_now = now or datetime.now(UTC)
        started = time.monotonic()
        jobs = self.queue.claim_jobs(self.worker_id, limit=self.max_jobs_per_batch)
        indexed = 0
        deleted = 0
        rejected_stale = 0
        failed = 0

        for job in jobs:
            if time.monotonic() - started > self.deadline_s:
                self.queue.fail_job(job, error_code="INDEX_BATCH_DEADLINE")
                failed += 1
                continue
            try:
                if job.job_kind == "delete":
                    self.adapter.delete_record(
                        tenant_id=job.tenant_id,
                        memory_id=job.memory_id,
                    )
                    self.queue.complete_delete(job, reason="REVOKED")
                    deleted += 1
                    continue

                if job.embedding_model_version != self.adapter.model_version:
                    self.queue.reject_stale(job, reason="MODEL_VERSION_MISMATCH")
                    rejected_stale += 1
                    continue

                material = self.queue.load_active_material(job, now=cur_now)
                if material is None or not self._is_material_current(job, material, cur_now):
                    # Ensure stale/revoked vectors never linger.
                    self.adapter.delete_record(tenant_id=job.tenant_id, memory_id=job.memory_id)
                    self.queue.reject_stale(job, reason="STALE_INDEX_JOB")
                    rejected_stale += 1
                    continue

                digest = self.adapter.index_record(
                    material.record,
                    task_id=job.task_id,
                    source_epoch=material.current_source_epoch,
                    restore_incarnation=material.current_restore_incarnation,
                )
                expected_digest = sha256(material.record.text.encode("utf-8")).hexdigest()
                if digest != expected_digest:
                    self.queue.reject_stale(job, reason="DIGEST_MISMATCH")
                    rejected_stale += 1
                    continue
                outcome = self.queue.commit_indexed(
                    job,
                    content_digest=digest,
                    vector_dims=self.adapter._embedding_port.dimensions,
                )
                if outcome == "indexed":
                    indexed += 1
                else:
                    rejected_stale += 1
            except SafeStop as exc:
                self.queue.fail_job(job, error_code=exc.code)
                failed += 1
            except Exception as exc:
                self.queue.fail_job(job, error_code=type(exc).__name__)
                failed += 1

        return MemoryIndexBatchReport(
            claimed=len(jobs),
            indexed=indexed,
            deleted=deleted,
            rejected_stale=rejected_stale,
            failed=failed,
        )

    @staticmethod
    def _is_material_current(job: MemoryIndexJob, material: MemoryIndexMaterial, now: datetime) -> bool:
        rec = material.record
        if rec.tenant_id != job.tenant_id or rec.owner_id != job.owner_user_id:
            return False
        if rec.scope_task_id is not None and rec.scope_task_id != job.task_id:
            return False
        if rec.status != "active":
            return False
        if utc_instant(rec.expires_at) <= now:
            return False
        if rec.revision != job.target_revision:
            return False
        if material.current_restore_incarnation != job.restore_incarnation:
            return False
        if material.current_source_epoch != job.target_source_epoch:
            return False
        forbid_secrets(rec.text)
        return True
