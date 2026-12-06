"""Read-only Memory projection. Search/index matches are NEVER authorization evidence.

All guards are separate explicit ports and deny on absent/failed policy, consent,
retention or source verification. No auto-learning, mutation or cross-conversation
search exists here. Caller-supplied Scope must originate at authenticated server.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Protocol

from aiagent_context.models import MemoryProjection, SafeStop, Scope, forbid_secrets, utc_instant


@dataclass(frozen=True, slots=True)
class MemoryRecord:
    ref: str
    tenant_id: str
    owner_id: str
    scope_task_id: str | None
    text: str
    source_refs: tuple[str, ...]
    observed_at: str
    expires_at: str
    status: str = "active"
    consent_basis: str = "user_explicit"
    revision: int = 1
    sensitivity: str = "normal"

    def __post_init__(self) -> None:
        if not self.ref or not self.tenant_id or not self.owner_id or not self.source_refs or self.revision < 1:
            raise SafeStop("INVALID_MEMORY_RECORD")
        utc_instant(self.observed_at)
        utc_instant(self.expires_at)
        forbid_secrets(self.text)
        for source_ref in self.source_refs:
            forbid_secrets(source_ref)


class RepositoryPort(Protocol):
    def search(self, scope: Scope, query: str, limit: int) -> tuple[str, ...]: ...
    def get(self, scope: Scope, ref: str) -> MemoryRecord | None: ...
    def epoch(self, scope: Scope) -> str: ...


class ConsentPort(Protocol):
    def permits(self, scope: Scope, record: MemoryRecord, recipient: str) -> bool: ...


class RetentionPort(Protocol):
    def permits(self, scope: Scope, record: MemoryRecord, now: datetime) -> bool: ...


class SourcePort(Protocol):
    def permits(self, scope: Scope, source_refs: tuple[str, ...]) -> bool: ...


@dataclass(frozen=True, slots=True)
class SemanticCandidate:
    """Non-authoritative vector index hit. Must be re-authorized against canonical DB state."""

    ref: str
    score: float
    revision: int
    source_epoch: str
    embedding_model_version: str = ""
    content_digest: str = ""

    def __post_init__(self) -> None:
        if not self.ref or self.revision < 1 or not self.source_epoch or not math.isfinite(self.score):
            raise SafeStop("INVALID_SEMANTIC_CANDIDATE")


class SemanticCandidatePort(Protocol):
    def search_candidates(
        self,
        scope: Scope,
        query: str,
        *,
        limit: int,
        deadline_ms: int = 250,
    ) -> tuple[SemanticCandidate, ...]: ...


@dataclass(frozen=True, slots=True)
class Retrieval:
    projections: tuple[MemoryProjection, ...]
    source_epoch: str
    recipient: str
    degraded: tuple[str, ...] = ()


class MemoryRetriever:
    def __init__(
        self,
        repository: RepositoryPort,
        *,
        consent: ConsentPort,
        retention: RetentionPort,
        sources: SourcePort,
        semantic: SemanticCandidatePort | None = None,
        semantic_min_score: float = 0.25,
        semantic_deadline_ms: int = 250,
        semantic_max_candidates: int = 40,
    ):
        self.repository = repository
        self.consent = consent
        self.retention = retention
        self.sources = sources
        self.semantic = semantic
        self.semantic_min_score = semantic_min_score
        self.semantic_deadline_ms = max(1, min(semantic_deadline_ms, 5000))
        self.semantic_max_candidates = max(1, min(semantic_max_candidates, 40))

    def read(
        self,
        scope: Scope,
        *,
        query: str,
        recipient: str,
        now: datetime | None = None,
        max_items: int = 8,
        max_bytes: int = 4000,
    ) -> Retrieval:
        forbid_secrets(query)
        if not query or len(query) > 2000 or not recipient or not 1 <= max_items <= 20 or not 0 < max_bytes <= 20000:
            raise SafeStop("INVALID_MEMORY_QUERY")
        if now is None:
            now = datetime.now(UTC)
        if now.tzinfo is None or now.utcoffset() is None:
            raise SafeStop("INVALID_TIMESTAMP")
        try:
            start_epoch = self.repository.epoch(scope)
        except SafeStop:
            raise
        except Exception as exc:
            raise SafeStop("MEMORY_POLICY_UNAVAILABLE") from exc
        if not start_epoch:
            raise SafeStop("MEMORY_POLICY_UNAVAILABLE")
        try:
            keyword_refs = self.repository.search(scope, query, min(max_items * 4, 80))
        except SafeStop:
            raise
        except Exception as exc:
            raise SafeStop("MEMORY_POLICY_UNAVAILABLE") from exc

        degraded: list[str] = []
        semantic_by_ref: dict[str, SemanticCandidate] = {}
        if self.semantic is not None:
            expected_mv = getattr(self.semantic, "model_version", None)
            try:
                raw_candidates = self.semantic.search_candidates(
                    scope,
                    query,
                    limit=min(max_items * 4, self.semantic_max_candidates),
                    deadline_ms=self.semantic_deadline_ms,
                )
                seen_versions: set[str] = set()
                for cand in raw_candidates:
                    if not math.isfinite(cand.score) or cand.score < self.semantic_min_score:
                        continue
                    if cand.embedding_model_version:
                        if isinstance(expected_mv, str) and expected_mv and cand.embedding_model_version != expected_mv:
                            continue
                        seen_versions.add(cand.embedding_model_version)
                        if len(seen_versions) > 1:
                            raise SafeStop("VECTOR_MODEL_MISMATCH")
                    prev = semantic_by_ref.get(cand.ref)
                    if prev is None or cand.score > prev.score:
                        semantic_by_ref[cand.ref] = cand
            except Exception:
                degraded.append("VECTOR_UNAVAILABLE")
                semantic_by_ref.clear()

        keyword_rank: dict[str, int] = {}
        ordered_refs: list[str] = []
        for idx, ref in enumerate(dict.fromkeys(keyword_refs)):
            keyword_rank[ref] = idx
            ordered_refs.append(ref)
        for ref in sorted(semantic_by_ref, key=lambda r: (-semantic_by_ref[r].score, r)):
            if ref not in keyword_rank:
                ordered_refs.append(ref)

        authorized: list[tuple[MemoryRecord, float, int]] = []
        # Unknown/other-tenant ID returned by malicious index cannot escape.
        for ref in ordered_refs:
            try:
                record = self.repository.get(scope, ref)
            except SafeStop:
                raise
            except Exception as exc:
                raise SafeStop("MEMORY_POLICY_UNAVAILABLE") from exc
            if record is None or record.tenant_id != scope.tenant_id or record.owner_id != scope.owner_id:
                continue
            if record.scope_task_id is not None and record.scope_task_id != scope.task_id:
                continue
            if record.status != "active" or record.consent_basis not in {
                "user_explicit",
                "approved_setting",
                "reviewed_import",
            }:
                continue
            if utc_instant(record.expires_at) <= now:
                continue
            forbid_secrets(record.text)
            for source_ref in record.source_refs:
                forbid_secrets(source_ref)

            is_keyword = ref in keyword_rank
            sem = semantic_by_ref.get(ref)
            sem_score = 0.0
            if sem is not None:
                text_digest = sha256(record.text.encode("utf-8")).hexdigest()
                if sem.revision != record.revision or (sem.content_digest and sem.content_digest != text_digest):
                    # Stale or poisoned semantic candidate: never admit a semantic-only hit.
                    if not is_keyword:
                        continue
                else:
                    sem_score = sem.score

            # Fail closed if one of the independent ports is unavailable/raises.
            try:
                permitted = (
                    self.consent.permits(scope, record, recipient)
                    and self.retention.permits(scope, record, now)
                    and self.sources.permits(scope, record.source_refs)
                )
            except SafeStop:
                raise
            except Exception as exc:
                raise SafeStop("MEMORY_POLICY_UNAVAILABLE") from exc
            if not permitted:
                continue

            kw_rank = keyword_rank.get(ref)
            kw_score = (1.0 / (1.0 + kw_rank)) if kw_rank is not None else 0.0
            combined_score = kw_score + sem_score
            authorized.append((record, combined_score, kw_rank if kw_rank is not None else 1_000_000))

        # Preserve exact repository.search() ordering when no verified semantic signal applies;
        # otherwise sort deterministically by combined score, keyword priority, revision, freshness, and ref.
        if any((score > 0.0 and kw_rank == 1_000_000) or (score > 1.0) for _, score, kw_rank in authorized):
            authorized.sort(
                key=lambda item: (
                    -item[1],
                    item[2],
                    -item[0].revision,
                    -utc_instant(item[0].observed_at).timestamp(),
                    item[0].ref,
                )
            )

        selected: list[MemoryProjection] = []
        used = 0
        for record, _, _ in authorized:
            encoded_length = len(record.text.encode("utf-8"))
            if used + encoded_length > max_bytes:
                break
            selected.append(
                MemoryProjection(
                    record.ref,
                    record.text,
                    record.source_refs,
                    start_epoch,
                    record_revision=record.revision,
                    expires_at=record.expires_at,
                )
            )
            used += encoded_length
            if len(selected) >= max_items:
                break
        try:
            end_epoch = self.repository.epoch(scope)
        except SafeStop:
            raise
        except Exception as exc:
            raise SafeStop("MEMORY_POLICY_UNAVAILABLE") from exc
        if end_epoch != start_epoch:
            raise SafeStop("STALE_MEMORY")
        return Retrieval(tuple(selected), start_epoch, recipient, degraded=tuple(degraded))


class MockMemoryRepository:
    """Fixed fixture store; ID hits can be deliberately poisoned to test reauthorization."""

    def __init__(self, records: tuple[MemoryRecord, ...] = ()):
        self.records = {r.ref: r for r in records}
        self.epoch_value = "epoch-1"
        self.index_override: tuple[str, ...] | None = None
        self.after_search = None

    def epoch(self, scope: Scope) -> str:
        return self.epoch_value

    def search(self, scope: Scope, query: str, limit: int) -> tuple[str, ...]:
        hits = (
            self.index_override
            if self.index_override is not None
            else tuple(r.ref for r in self.records.values() if query.lower() in r.text.lower())
        )
        if self.after_search:
            self.after_search(self)
        return hits[:limit]

    def get(self, scope: Scope, ref: str) -> MemoryRecord | None:
        return self.records.get(ref)  # intentionally untrusted: retriever must recheck


class MockConsent:
    def __init__(self, allowed: bool = False):
        self.allowed = allowed

    def permits(self, scope: Scope, record: MemoryRecord, recipient: str) -> bool:
        return self.allowed


class MockRetention:
    def __init__(self, allowed: bool = False):
        self.allowed = allowed

    def permits(self, scope: Scope, record: MemoryRecord, now: datetime) -> bool:
        return self.allowed


class MockSources:
    def __init__(self, allowed: set[str] | None = None):
        self.allowed = allowed or set()

    def permits(self, scope: Scope, source_refs: tuple[str, ...]) -> bool:
        return bool(source_refs) and all(ref in self.allowed for ref in source_refs)
