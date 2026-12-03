"""PostgreSQL-backed MemoryRetriever ports, still unavailable as an agent Tool.

The supplied claim is authenticated by the existing gateway boundary. Candidate
IDs are not authority: every row, consent and encrypted source is checked again
through claim-bound SECURITY DEFINER functions. Direct table access is not
granted to the Model Gateway role.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import psycopg
from aiagent_context.models import SafeStop, Scope
from aiagent_core import control
from aiagent_core.db import Database, Row
from aiagent_memory.mem0_adapter import VectorHit
from aiagent_memory.retrieval import MemoryRecord, MemoryRetriever, Retrieval, SemanticCandidatePort

from .context_artifacts import PostgresArtifactStore

_KEYWORD_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "do",
        "for",
        "from",
        "have",
        "how",
        "in",
        "is",
        "it",
        "me",
        "my",
        "of",
        "on",
        "or",
        "please",
        "that",
        "the",
        "this",
        "to",
        "what",
        "when",
        "where",
        "which",
        "who",
        "will",
        "with",
        "you",
        "your",
    }
)
_ASCII_WORD_RE = re.compile(r"[a-z0-9_]{2,}")
_CJK_RUN_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]{2,}")


def _keyword_tokens(text: str) -> set[str]:
    norm = text.casefold()
    tokens = {tok for tok in _ASCII_WORD_RE.findall(norm) if tok not in _KEYWORD_STOPWORDS}
    for run in _CJK_RUN_RE.findall(norm):
        tokens.add(run)
        if len(run) > 2:
            for i in range(len(run) - 1):
                tokens.add(run[i : i + 2])
    return tokens


def _keyword_match_score(query: str, text: str) -> tuple[bool, int]:
    q = query.casefold().strip()
    t = text.casefold()
    if not q or not t:
        return False, 0
    exact = q in t
    q_tokens = _keyword_tokens(q)
    if not q_tokens:
        return exact, 1 if exact else 0
    overlap = len(q_tokens & _keyword_tokens(t))
    return exact, overlap


class PostgresMemoryRepository:
    def __init__(
        self,
        db: Database,
        claim: control.Claim,
        store: PostgresArtifactStore,
        *,
        semantic: SemanticCandidatePort | None = None,
    ):
        if claim != store._claim or db is not store._db:
            raise ValueError("memory and artifact authority must match")
        self.db, self.claim, self.store = db, claim, store
        self.semantic = semantic

    def _args(self, scope: Scope) -> tuple[str, str, str, str, int, str]:
        claim = self.claim
        if (scope.tenant_id, scope.owner_id, scope.task_id, scope.run_id) != (
            claim.tenant_id,
            claim.owner_user_id,
            claim.task_id,
            claim.run_id,
        ):
            raise SafeStop("ARTIFACT_UNAVAILABLE")
        return (claim.tenant_id, claim.owner_user_id, claim.task_id, claim.run_id, claim.lease_epoch, claim.worker_ref)

    def _call_tx(self, c: psycopg.Connection[Row], name: str, scope: Scope, *args: Any) -> Row | None:
        try:
            return c.execute(
                f"SELECT * FROM agent.{name}(%s,%s,%s,%s,%s,%s{',%s' * len(args)})",
                (*self._args(scope), *args),
            ).fetchone()
        except psycopg.errors.InsufficientPrivilege as exc:
            text = str(exc)
            if "memory policy unavailable" in text:
                raise SafeStop("MEMORY_POLICY_UNAVAILABLE") from exc
            if "context claim denied" in text:
                raise SafeStop("MEMORY_RESTORE_RECONCILIATION_REQUIRED") from exc
            raise SafeStop("STALE_CONTEXT") from exc

    def _call(self, name: str, scope: Scope, *args: Any) -> Row | None:
        with self.db.tx() as c:
            return self._call_tx(c, name, scope, *args)

    def epoch(self, scope: Scope) -> str:
        row = self._call("memory_epoch", scope)
        if row is None:
            raise SafeStop("MEMORY_POLICY_UNAVAILABLE")
        return str(row["memory_epoch"])

    def _row(self, scope: Scope, ref: str) -> dict[str, Any] | None:
        row = self._call("memory_row", scope, ref)
        return dict(row) if row is not None else None

    def get(self, scope: Scope, ref: str) -> MemoryRecord | None:
        row = self._row(scope, ref)
        if row is None:
            return None
        try:
            data, _, _ = self.store._get(scope, row["projection_artifact_id"], "raw")
            text = data.decode("utf-8", "strict")
        except UnicodeError as exc:
            raise SafeStop("MEMORY_INVALID_ENCODING") from exc
        return MemoryRecord(
            ref=row["id"],
            tenant_id=scope.tenant_id,
            owner_id=scope.owner_id,
            scope_task_id=scope.task_id,
            text=text,
            source_refs=(row["source_artifact_id"],),
            observed_at=row["observed_at"].isoformat(),
            expires_at=row["expires_at"].isoformat(),
            consent_basis=row["consent_basis"],
            revision=row["revision"],
        )

    def search(self, scope: Scope, query: str, limit: int) -> tuple[str, ...]:
        # Bounded candidate discovery. Each candidate is fully checked and decrypted again.
        try:
            with self.db.tx() as c:
                rows = c.execute(
                    "SELECT id FROM agent.memory_live_rows(%s,%s,%s,%s,%s,%s) LIMIT %s",
                    (*self._args(scope), min(limit * 4, 320)),
                ).fetchall()
        except psycopg.errors.InsufficientPrivilege as exc:
            raise SafeStop("MEMORY_RESTORE_RECONCILIATION_REQUIRED") from exc
        scored: list[tuple[bool, int, int, str]] = []
        for idx, row in enumerate(rows):
            record = self.get(scope, row["id"])
            if record is None:
                continue
            exact, overlap = _keyword_match_score(query, record.text)
            if exact or overlap > 0:
                scored.append((exact, overlap, -idx, record.ref))
        scored.sort(key=lambda item: (not item[0], -item[1], -item[2]))
        return tuple(ref for _, _, _, ref in scored[:limit])

    def retention_ok(self, scope: Scope, ref: str, revision: int, observed_at: str) -> bool:
        row = self._row(scope, ref)
        if row is None or row["revision"] != revision:
            return False
        try:
            return datetime.fromisoformat(row["expires_at"].isoformat()) > datetime.fromisoformat(observed_at)
        except ValueError:
            return False

    def retrieval(
        self,
        scope: Scope,
        *,
        query: str,
        recipient: str,
        semantic: SemanticCandidatePort | None = None,
    ) -> Retrieval:
        sem = semantic if semantic is not None else self.semantic
        return MemoryRetriever(
            self,
            consent=_Consent(self),
            retention=_Retention(self),
            sources=_Sources(self),
            semantic=sem,
        ).read(scope, query=query, recipient=recipient)


class PostgresSemanticVectorStore:
    """Claim-bound SECURITY DEFINER pgvector reader (never runs DDL; degrades cleanly when vector absent)."""

    def __init__(self, db: Database, claim: control.Claim) -> None:
        self.db = db
        self.claim = claim

    def pgvector_available(self) -> bool:
        try:
            with self.db.conn() as c:
                row = c.execute("SELECT agent.pgvector_available() AS ok").fetchone()
            return bool(row and row["ok"])
        except Exception:
            return False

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
        # Writes happen exclusively via memory_indexer.py CAS routines, never from retrieval path.
        del (
            tenant_id,
            owner_id,
            task_id,
            memory_id,
            revision,
            source_epoch,
            restore_incarnation,
            embedding_model_version,
            content_digest,
            vector,
        )
        raise SafeStop("VECTOR_READ_ONLY_STORE")

    def delete_vector(
        self,
        *,
        tenant_id: str,
        memory_id: str,
        embedding_model_version: str | None = None,
    ) -> None:
        del tenant_id, memory_id, embedding_model_version
        raise SafeStop("VECTOR_READ_ONLY_STORE")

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
        from psycopg.types.json import Jsonb

        claim = self.claim
        if (tenant_id, owner_id, task_id, restore_incarnation) != (
            claim.tenant_id,
            claim.owner_user_id,
            claim.task_id,
            claim.restore_incarnation,
        ):
            raise SafeStop("VECTOR_SCOPE_MISMATCH")
        if not self.pgvector_available():
            raise SafeStop("PGVECTOR_UNAVAILABLE")
        try:
            with self.db.tx() as c:
                rows = c.execute(
                    "SELECT * FROM agent.memory_semantic_candidates(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        claim.tenant_id,
                        claim.owner_user_id,
                        claim.task_id,
                        claim.run_id,
                        claim.lease_epoch,
                        claim.worker_ref,
                        embedding_model_version,
                        Jsonb([float(x) for x in query_vector]),
                        max(1, min(top_k, 80)),
                    ),
                ).fetchall()
        except psycopg.errors.FeatureNotSupported as exc:
            raise SafeStop("PGVECTOR_UNAVAILABLE") from exc
        except psycopg.errors.InsufficientPrivilege as exc:
            raise SafeStop("MEMORY_RESTORE_RECONCILIATION_REQUIRED") from exc
        out: list[VectorHit] = []
        for r in rows:
            out.append(
                VectorHit(
                    memory_id=str(r["memory_id"]),
                    score=float(r["score"]),
                    metadata={
                        "tenant_id": claim.tenant_id,
                        "owner_user_id": claim.owner_user_id,
                        "task_id": claim.task_id,
                        "memory_id": str(r["memory_id"]),
                        "revision": int(r["revision"]),
                        "source_epoch": int(r["source_epoch"]),
                        "restore_incarnation": claim.restore_incarnation,
                        "embedding_model_version": str(r["embedding_model_version"]),
                        "content_digest": str(r["content_digest"]),
                    },
                )
            )
        return tuple(out)


class _Consent:
    def __init__(self, repository: PostgresMemoryRepository):
        self.repository = repository

    def permits(self, scope: Scope, record: MemoryRecord, recipient: str) -> bool:
        row = self.repository._row(scope, record.ref)
        return bool(row and row["recipient"] == recipient and row["revision"] == record.revision)


class _Retention:
    def __init__(self, repository: PostgresMemoryRepository):
        self.repository = repository

    def permits(self, scope: Scope, record: MemoryRecord, now: datetime) -> bool:
        row = self.repository._row(scope, record.ref)
        return bool(row and row["revision"] == record.revision and row["expires_at"] > now)


class _Sources:
    def __init__(self, repository: PostgresMemoryRepository):
        self.repository = repository

    def permits(self, scope: Scope, source_refs: tuple[str, ...]) -> bool:
        if not source_refs:
            return False
        for ref in source_refs:
            row = self.repository._call("memory_source_usable", scope, ref)
            if row is None or not row["memory_source_usable"]:
                return False
        return True
