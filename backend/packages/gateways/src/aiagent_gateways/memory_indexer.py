"""PostgreSQL + KeyRing + ModelGateway runner for the bounded Mem0 semantic index worker."""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any, Literal

from aiagent_context.models import SafeStop
from aiagent_core import config
from aiagent_core.db import Database
from aiagent_memory.mem0_adapter import Mem0SemanticAdapter, VectorHit
from aiagent_memory.memory_indexer import (
    BoundedMemoryIndexer,
    MemoryIndexBatchReport,
    MemoryIndexJob,
    MemoryIndexMaterial,
)
from aiagent_memory.retrieval import MemoryRecord
from psycopg.types.json import Jsonb

from .context_artifacts import artifact_aad
from .context_keys import KeyRing
from .providers import FakeEmbeddingProvider


class _BufferedVectorStore:
    """Buffers vector output from Mem0SemanticAdapter so Postgres commit_vector is one atomic TX."""

    def __init__(self) -> None:
        self.pending: dict[tuple[str, str], tuple[float, ...]] = {}

    def upsert_vector(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        task_id: str,
        memory_id: str,
        revision: int,
        source_epoch: int,
        restore_incarnation: int,
        embedding_model_version: str,
        content_digest: str,
        vector: tuple[float, ...],
    ) -> None:
        del owner_id, task_id, revision, source_epoch, restore_incarnation, embedding_model_version, content_digest
        self.pending[(tenant_id, memory_id)] = tuple(float(x) for x in vector)

    def search_vectors(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        task_id: str,
        restore_incarnation: int,
        embedding_model_version: str,
        query_vector: tuple[float, ...],
        top_k: int,
    ) -> tuple[VectorHit, ...]:
        del tenant_id, owner_id, task_id, restore_incarnation, embedding_model_version, query_vector, top_k
        return ()

    def delete_vector(
        self,
        *,
        tenant_id: str,
        memory_id: str,
        embedding_model_version: str | None = None,
    ) -> None:
        del embedding_model_version
        self.pending.pop((tenant_id, memory_id), None)


class PostgresModelGatewayIndexQueue:
    """Claims and processes jobs purely through SECURITY DEFINER routines (zero direct table SELECT)."""

    def __init__(
        self,
        db: Database,
        key_ring: KeyRing,
        buffered_store: _BufferedVectorStore,
        *,
        lease_seconds: int = 60,
    ) -> None:
        self.db = db
        self.key_ring = key_ring
        self.buffered_store = buffered_store
        self.lease_seconds = max(5, min(lease_seconds, 600))
        self._worker_id = "mem0-indexer"

    def claim_jobs(self, worker_id: str, *, limit: int) -> tuple[MemoryIndexJob, ...]:
        self._worker_id = worker_id
        with self.db.tx() as c:
            rows = c.execute(
                "SELECT * FROM agent.memory_index_claim_jobs(%s,%s,%s)",
                (worker_id, limit, self.lease_seconds),
            ).fetchall()
        return tuple(
            MemoryIndexJob(
                tenant_id=str(r["tenant_id"]),
                job_id=str(r["job_id"]),
                owner_user_id=str(r["owner_user_id"]),
                task_id=str(r["task_id"]),
                memory_id=str(r["memory_id"]),
                job_kind=r["job_kind"],
                target_revision=int(r["target_revision"]),
                target_source_epoch=int(r["target_source_epoch"]),
                restore_incarnation=int(r["restore_incarnation"]),
                embedding_model_version=str(r["embedding_model_version"]),
                attempts=int(r["attempts"]),
                max_attempts=int(r["max_attempts"]),
            )
            for r in rows
        )

    def load_active_material(self, job: MemoryIndexJob, *, now: datetime) -> MemoryIndexMaterial | None:
        with self.db.tx() as c:
            row = c.execute(
                "SELECT * FROM agent.memory_index_fetch_ciphertext(%s,%s,%s,%s,%s,%s)",
                (
                    job.tenant_id,
                    job.owner_user_id,
                    job.task_id,
                    job.memory_id,
                    job.job_id,
                    self._worker_id,
                ),
            ).fetchone()
        if row is None:
            return None
        if not bool(row["consent_ok"]):
            raise SafeStop("RECIPIENT_CONSENT")
        key_id = str(row["key_id"])
        try:
            cipher = self.key_ring.cipher(key_id)
        except KeyError as exc:
            raise SafeStop("KEY_UNAVAILABLE") from exc
        proj_id = str(row["projection_artifact_id"])
        aad = artifact_aad(job.tenant_id, job.owner_user_id, job.task_id, str(row["run_id"]), proj_id, key_id)
        decoded = json.loads(cipher.decrypt(bytes(row["nonce"]), bytes(row["ciphertext"]), aad))
        body = base64.b64decode(decoded["body"], validate=True)
        if sha256(body).hexdigest() != str(row["content_sha256"]).strip() or len(body) != int(row["byte_length"]):
            raise SafeStop("SOURCE_MISMATCH")
        text = body.decode("utf-8", "strict")
        rec = MemoryRecord(
            ref=job.memory_id,
            tenant_id=job.tenant_id,
            owner_id=job.owner_user_id,
            scope_task_id=job.task_id,
            text=text,
            source_refs=(str(row["source_artifact_id"]),),
            observed_at=row["observed_at"].isoformat(),
            expires_at=(row["expires_at"] or (now + timedelta(days=1))).isoformat(),
            status="active",
            consent_basis=str(row["consent_basis"]),
            revision=int(row["current_revision"]),
        )
        return MemoryIndexMaterial(
            record=rec,
            current_source_epoch=int(row["current_source_epoch"]),
            current_restore_incarnation=int(row["current_restore_incarnation"]),
        )

    def complete_delete(self, job: MemoryIndexJob, *, reason: str | None = None) -> None:
        with self.db.tx() as c:
            c.execute(
                "SELECT agent.memory_index_complete_delete(%s,%s,%s,%s)",
                (job.tenant_id, job.job_id, self._worker_id, reason),
            )

    def reject_stale(self, job: MemoryIndexJob, *, reason: str) -> None:
        with self.db.tx() as c:
            c.execute(
                "SELECT agent.memory_index_fail_job(%s,%s,%s,%s,true)",
                (job.tenant_id, job.job_id, self._worker_id, reason),
            )

    def fail_job(self, job: MemoryIndexJob, *, error_code: str) -> None:
        with self.db.tx() as c:
            c.execute(
                "SELECT agent.memory_index_fail_job(%s,%s,%s,%s,false)",
                (job.tenant_id, job.job_id, self._worker_id, error_code),
            )

    def commit_indexed(
        self,
        job: MemoryIndexJob,
        *,
        content_digest: str,
        vector_dims: int,
        vector: tuple[float, ...] | None = None,
    ) -> Literal["indexed", "rejected_stale"]:
        vec = vector if vector is not None else self.buffered_store.pending.pop((job.tenant_id, job.memory_id), None)
        if vec is None:
            self.fail_job(job, error_code="VECTOR_MISSING")
            return "rejected_stale"
        with self.db.tx() as c:
            row = c.execute(
                "SELECT agent.memory_index_commit_vector(%s,%s,%s,%s,%s,%s) AS outcome",
                (
                    job.tenant_id,
                    job.job_id,
                    self._worker_id,
                    content_digest,
                    vector_dims,
                    Jsonb([float(x) for x in vec]),
                ),
            ).fetchone()
        outcome = str(row["outcome"]) if row else "rejected_stale"
        return "indexed" if outcome == "indexed" else "rejected_stale"


def _run_embed_provider(provider: Any, model_name: str, text: str, purpose: str) -> tuple[float, ...]:
    async def _call() -> tuple[float, ...]:
        vec, _ = await provider.embed(model_name, text, purpose=purpose)
        return tuple(float(x) for x in vec)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_call())
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _call()).result()


def run_postgres_index_batch(
    db: Database,
    key_ring: KeyRing,
    *,
    embedding_providers: dict[str, Any] | None = None,
    worker_id: str = "mem0-indexer",
    max_jobs_per_batch: int = 20,
    now: datetime | None = None,
) -> MemoryIndexBatchReport:
    """Run one bounded indexing batch against PostgreSQL using gateway-held KeyRing + EmbeddingProvider."""
    allowed, reason = config.semantic_memory_availability_decision(profile=config.profile())
    if not allowed:
        return MemoryIndexBatchReport(disabled_reason=reason)

    provider_name, cfg_version, cfg_dims = config.configured_embedding_provider_and_model()
    model_name = cfg_version.split(":")[1]
    providers = (
        embedding_providers if embedding_providers is not None else {"fake": FakeEmbeddingProvider(dimensions=cfg_dims)}
    )
    provider = providers.get(provider_name)
    if provider is None:
        return MemoryIndexBatchReport(disabled_reason="EMBEDDING_PROVIDER_UNAVAILABLE")

    class _ProviderEmbeddingPort:
        @property
        def model_version(self) -> str:
            return cfg_version

        @property
        def dimensions(self) -> int:
            return cfg_dims

        def embed(
            self,
            text: str,
            *,
            purpose: Literal["memory_index", "memory_search"],
            tenant_id: str,
            owner_id: str,
            task_id: str,
            deadline_ms: int = 1500,
        ) -> tuple[float, ...]:
            del tenant_id, owner_id, task_id, deadline_ms
            return _run_embed_provider(provider, model_name, text, purpose)

    buffered = _BufferedVectorStore()
    queue = PostgresModelGatewayIndexQueue(db, key_ring, buffered)
    adapter = Mem0SemanticAdapter(_ProviderEmbeddingPort(), buffered)
    worker = BoundedMemoryIndexer(queue, adapter, worker_id=worker_id, max_jobs_per_batch=max_jobs_per_batch)
    return worker.process_batch(now=now or datetime.now(UTC))
