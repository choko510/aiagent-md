"""Isolated Mem0 OSS adapter (lazy-loaded, telemetry-disabled, plaintext-free).

CRITICAL BOUNDARIES:
1. Default-OFF (`AIAGENT_MEMORY_SEMANTIC_ENABLED=0`) and hard-off in `production`.
   When disabled, `mem0` is NEVER imported: zero SDK init, zero `~/.mem0` writes,
   zero SQLite history DB, zero PostHog telemetry, zero embedding calls.
2. When enabled in dev/test, `MEM0_TELEMETRY=false` and `MEM0_DIR` (isolated temp dir)
   are set BEFORE importing `mem0`, and `mem0.memory.telemetry` hooks are neutralized.
3. Wraps Mem0's actual OSS components (`EmbeddingBase`, `VectorStoreBase`, `OutputData`,
   `score_and_rank`) while blocking Mem0's autonomous `add`/`update`/`delete`, local
   SQLite `SQLiteManager`, Qdrant, and direct provider API calls.
4. Vector payloads NEVER store plaintext, PII, secrets, or encryption keys.
"""

from __future__ import annotations

import math
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, Protocol

from aiagent_context.models import SafeStop, Scope, forbid_secrets, utc_instant

from .lazy_runtime import BoundedMemoryCache, LazyResource
from .managed_mem0 import ProductionMem0ActivationContext, evaluate_conditional_production_activation
from .retrieval import MemoryRecord, SemanticCandidate

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FORBIDDEN_VECTOR_PAYLOAD_KEYS = frozenset(
    {"text", "data", "memory", "content", "plaintext", "secret", "token", "cookie", "password", "api_key", "key"}
)
_MEM0_LOCK = threading.Lock()
_MEM0_DIR_PATH: str | None = None
_MEM0_COMPONENTS: _Mem0Components | None = None


def semantic_memory_availability_decision(
    *,
    profile: str | None = None,
    enabled: bool | None = None,
    production_ctx: ProductionMem0ActivationContext | None = None,
) -> tuple[bool, str]:
    """Unified fail-closed availability gate: delegates to aiagent_core.config when production_ctx is omitted (R5-1)."""
    if production_ctx is None:
        from aiagent_core import config as core_config

        return core_config.semantic_memory_availability_decision(profile=profile, enabled=enabled)
    eff_profile = (profile if profile is not None else os.environ.get("AIAGENT_PROFILE", "production")).strip().lower()
    if enabled is None:
        enabled = os.environ.get("AIAGENT_MEMORY_SEMANTIC_ENABLED", "0").strip().lower() in _TRUTHY
    ok, reason, _missing = evaluate_conditional_production_activation(
        profile=eff_profile, enabled=enabled, ctx=production_ctx
    )
    return ok, reason


def _isolated_mem0_dir() -> str:
    global _MEM0_DIR_PATH
    configured = os.environ.get("AIAGENT_MEM0_DIR", "").strip()
    if configured:
        Path(configured).mkdir(parents=True, exist_ok=True)
        return configured
    if _MEM0_DIR_PATH is None:
        _MEM0_DIR_PATH = tempfile.mkdtemp(prefix="aiagent-mem0-")
    return _MEM0_DIR_PATH


def _noop_telemetry(*_args: Any, **_kwargs: Any) -> None:
    return None


def _return_none(*_args: Any, **_kwargs: Any) -> None:
    return None


@dataclass(frozen=True, slots=True)
class _Mem0Components:
    version: str
    EmbeddingBase: type[Any]
    BaseEmbedderConfig: type[Any]
    VectorStoreBase: type[Any]
    OutputData: type[Any]
    score_and_rank: Any


def _import_mem0_components() -> _Mem0Components:
    os.environ["MEM0_TELEMETRY"] = "false"
    os.environ["MEM0_DIR"] = _isolated_mem0_dir()

    import mem0
    import mem0.memory.main as mem0_main
    import mem0.memory.telemetry as mem0_telemetry
    from mem0.configs.embeddings.base import BaseEmbedderConfig
    from mem0.embeddings.base import EmbeddingBase
    from mem0.utils.scoring import score_and_rank
    from mem0.vector_stores.base import VectorStoreBase

    try:
        from mem0.vector_stores.pgvector import OutputData
    except ImportError:  # isolated environments without psycopg/psycopg2
        from pydantic import BaseModel

        class _Mem0OutputData(BaseModel):
            id: str | None = None
            score: float | None = None
            payload: dict[str, Any] | None = None

        OutputData = _Mem0OutputData  # type: ignore[misc]

    # Neutralize every telemetry hook verified in mem0ai==2.2.1.
    mem0_telemetry.MEM0_TELEMETRY = False
    mem0_telemetry.capture_event = _noop_telemetry
    mem0_telemetry.capture_client_event = _noop_telemetry
    mem0_telemetry._get_oss_telemetry = _return_none
    if getattr(mem0_telemetry, "client_telemetry", None) is not None:
        try:
            mem0_telemetry.client_telemetry.close()
        except Exception:
            mem0_telemetry.client_telemetry.posthog = None
    mem0_main.MEM0_TELEMETRY = False
    mem0_main.capture_event = _noop_telemetry

    return _Mem0Components(
        version=str(getattr(mem0, "__version__", "unknown")),
        EmbeddingBase=EmbeddingBase,
        BaseEmbedderConfig=BaseEmbedderConfig,
        VectorStoreBase=VectorStoreBase,
        OutputData=OutputData,
        score_and_rank=score_and_rank,
    )


_MEM0_COMPONENTS_LAZY: LazyResource[_Mem0Components] = LazyResource(_import_mem0_components)


def _load_mem0_components() -> _Mem0Components:
    """Lazy-load Mem0 OSS classes via LazyResource only when enabled, with telemetry & HOME isolated."""
    allowed, reason = semantic_memory_availability_decision()
    if not allowed:
        raise SafeStop(reason)
    global _MEM0_COMPONENTS
    with _MEM0_LOCK:
        if _MEM0_COMPONENTS is not None:
            return _MEM0_COMPONENTS
        _MEM0_COMPONENTS = _MEM0_COMPONENTS_LAZY.get()
        return _MEM0_COMPONENTS


class EmbeddingPort(Protocol):
    @property
    def model_version(self) -> str: ...
    @property
    def dimensions(self) -> int: ...
    def embed(
        self,
        text: str,
        *,
        purpose: Literal["memory_index", "memory_search"],
        tenant_id: str,
        owner_id: str,
        task_id: str,
        deadline_ms: int = 1500,
    ) -> tuple[float, ...]: ...


@dataclass(frozen=True, slots=True)
class VectorHit:
    memory_id: str
    score: float
    metadata: dict[str, Any]


class SemanticVectorStorePort(Protocol):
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
    ) -> None: ...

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
    ) -> tuple[VectorHit, ...]: ...

    def delete_vector(
        self,
        *,
        tenant_id: str,
        memory_id: str,
        embedding_model_version: str | None = None,
    ) -> None: ...


def _validate_non_plaintext_payload(payload: dict[str, Any]) -> None:
    if _FORBIDDEN_VECTOR_PAYLOAD_KEYS & set(payload):
        raise SafeStop("VECTOR_PAYLOAD_MINIMIZATION_VIOLATION")


def _cosine_similarity(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return max(0.0, min(1.0, dot / (na * nb)))


class InMemorySemanticVectorStore:
    """Deterministic plaintext-free vector store fixture implementing SemanticVectorStorePort."""

    def __init__(self) -> None:
        # Keyed by (tenant_id, memory_id, embedding_model_version)
        self._rows: dict[tuple[str, str, str], dict[str, Any]] = {}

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
        if not vector:
            raise SafeStop("INVALID_EMBEDDING_VECTOR")
        key = (tenant_id, memory_id, embedding_model_version)
        existing = self._rows.get(key)
        if existing is not None:
            if int(existing["revision"]) > revision:
                return
            if int(existing["revision"]) == revision and int(existing["restore_incarnation"]) > restore_incarnation:
                return
        self._rows[key] = {
            "tenant_id": tenant_id,
            "owner_user_id": owner_id,
            "task_id": task_id,
            "memory_id": memory_id,
            "revision": revision,
            "source_epoch": source_epoch,
            "restore_incarnation": restore_incarnation,
            "embedding_model_version": embedding_model_version,
            "content_digest": content_digest,
            "vector": tuple(float(v) for v in vector),
        }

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
        scored: list[VectorHit] = []
        for row in self._rows.values():
            if (
                row["tenant_id"] != tenant_id
                or row["owner_user_id"] != owner_id
                or row["task_id"] != task_id
                or int(row["restore_incarnation"]) != restore_incarnation
                or row["embedding_model_version"] != embedding_model_version
            ):
                continue
            sim = _cosine_similarity(query_vector, row["vector"])
            meta = {k: v for k, v in row.items() if k != "vector"}
            _validate_non_plaintext_payload(meta)
            scored.append(VectorHit(memory_id=str(row["memory_id"]), score=sim, metadata=meta))
        scored.sort(key=lambda h: (-h.score, h.memory_id))
        return tuple(scored[: max(1, min(top_k, 80))])

    def delete_vector(
        self,
        *,
        tenant_id: str,
        memory_id: str,
        embedding_model_version: str | None = None,
    ) -> None:
        to_delete = [
            key
            for key in self._rows
            if key[0] == tenant_id
            and key[1] == memory_id
            and (embedding_model_version is None or key[2] == embedding_model_version)
        ]
        for key in to_delete:
            self._rows.pop(key, None)

    def count(self, *, tenant_id: str | None = None, owner_id: str | None = None) -> int:
        return sum(
            1
            for row in self._rows.values()
            if (tenant_id is None or row["tenant_id"] == tenant_id)
            and (owner_id is None or row["owner_user_id"] == owner_id)
        )


def create_mem0_embedder(
    port: EmbeddingPort,
    *,
    tenant_id: str,
    owner_id: str,
    task_id: str,
    deadline_ms: int = 1500,
) -> Any:
    """Instantiate a Mem0 `EmbeddingBase` subclass delegating strictly to `EmbeddingPort`."""
    comp = _load_mem0_components()
    cfg = comp.BaseEmbedderConfig(model=port.model_version, embedding_dims=port.dimensions)
    embedding_base: Any = comp.EmbeddingBase

    class _GatewayMem0Embedder(embedding_base):  # type: ignore[misc]
        def __init__(self) -> None:
            super().__init__(cfg)

        def embed(self, text: str, memory_action: Literal["add", "search", "update"] | None = None) -> list[float]:
            forbid_secrets(text)
            purpose: Literal["memory_index", "memory_search"] = (
                "memory_search" if memory_action == "search" else "memory_index"
            )
            vec = port.embed(
                text,
                purpose=purpose,
                tenant_id=tenant_id,
                owner_id=owner_id,
                task_id=task_id,
                deadline_ms=deadline_ms,
            )
            if len(vec) != port.dimensions:
                raise SafeStop("EMBEDDING_DIMENSION_MISMATCH")
            return [float(x) for x in vec]

        def embed_batch(self, texts: list[str], memory_action: str = "add") -> list[list[float]]:
            action: Literal["add", "search", "update"] = "search" if memory_action == "search" else "add"
            return [self.embed(t, action) for t in texts]

    return _GatewayMem0Embedder()


def create_mem0_vector_store(store: SemanticVectorStorePort) -> Any:
    """Instantiate a Mem0 `VectorStoreBase` subclass wrapping our plaintext-free store."""
    comp = _load_mem0_components()
    vector_store_base: Any = comp.VectorStoreBase

    class _ManagedMem0VectorStore(vector_store_base):  # type: ignore[misc]
        def create_col(self, name: str, vector_size: int, distance: str = "cosine") -> None:
            del name, vector_size, distance

        def insert(
            self,
            vectors: list[list[float]],
            payloads: list[dict[str, Any]] | None = None,
            ids: list[str] | None = None,
        ) -> None:
            if not payloads or not ids or len(vectors) != len(payloads) or len(vectors) != len(ids):
                raise SafeStop("INVALID_VECTOR_INSERT")
            for vec, payload, mem_id in zip(vectors, payloads, ids, strict=True):
                _validate_non_plaintext_payload(payload)
                store.upsert_vector(
                    tenant_id=str(payload["tenant_id"]),
                    owner_id=str(payload["owner_user_id"]),
                    task_id=str(payload["task_id"]),
                    memory_id=str(mem_id),
                    revision=int(payload["revision"]),
                    source_epoch=int(payload["source_epoch"]),
                    restore_incarnation=int(payload["restore_incarnation"]),
                    embedding_model_version=str(payload["embedding_model_version"]),
                    content_digest=str(payload["content_digest"]),
                    vector=tuple(float(x) for x in vec),
                )

        def search(
            self,
            query: str,
            vectors: list[float],
            top_k: int = 5,
            filters: dict[str, Any] | None = None,
        ) -> list[Any]:
            del query
            if not filters:
                raise SafeStop("VECTOR_SCOPE_REQUIRED")
            hits = store.search_vectors(
                tenant_id=str(filters["tenant_id"]),
                owner_id=str(filters["owner_user_id"]),
                task_id=str(filters["task_id"]),
                restore_incarnation=int(filters.get("restore_incarnation", 1)),
                embedding_model_version=str(filters["embedding_model_version"]),
                query_vector=tuple(float(x) for x in vectors),
                top_k=top_k,
            )
            out: list[Any] = []
            for h in hits:
                _validate_non_plaintext_payload(h.metadata)
                out.append(comp.OutputData(id=h.memory_id, score=float(h.score), payload=h.metadata))
            return out

        def delete(self, vector_id: str, *, tenant_id: str = "", embedding_model_version: str | None = None) -> None:
            if not tenant_id:
                raise SafeStop("VECTOR_SCOPE_REQUIRED")
            store.delete_vector(
                tenant_id=tenant_id,
                memory_id=vector_id,
                embedding_model_version=embedding_model_version,
            )

        def update(
            self, vector_id: str, vector: list[float] | None = None, payload: dict[str, Any] | None = None
        ) -> None:
            if vector is None or payload is None:
                raise SafeStop("INVALID_VECTOR_UPDATE")
            self.insert([vector], [payload], [vector_id])

        def get(self, vector_id: str) -> Any:
            del vector_id
            return None

        def list_cols(self) -> list[str]:
            return ["memory_semantic_vectors"]

        def delete_col(self) -> None:
            raise SafeStop("MEM0_AUTONOMOUS_MUTATION_FORBIDDEN")

        def col_info(self) -> dict[str, Any]:
            return {"name": "memory_semantic_vectors"}

        def list(self, filters: dict[str, Any] | None = None, top_k: int | None = None) -> list[Any]:
            del filters, top_k
            return []

        def reset(self) -> None:
            raise SafeStop("MEM0_AUTONOMOUS_MUTATION_FORBIDDEN")

    return _ManagedMem0VectorStore()


class Mem0SemanticAdapter:
    """Adapter connecting Mem0 OSS EmbeddingBase + VectorStoreBase + score_and_rank to MemoryRetriever.

    Autonomous Mem0 write operations (`add`, `update`, `delete`, `delete_all`, `get_all`)
    are strictly forbidden and fail closed.
    """

    def __init__(
        self,
        embedding_port: EmbeddingPort,
        vector_store: SemanticVectorStorePort,
        *,
        restore_incarnation: int = 1,
        min_score: float = 0.25,
        retrieval_cache: BoundedMemoryCache | None = None,
        cache_max_entries: int = 256,
        cache_ttl_seconds: float | None = 60.0,
    ) -> None:
        self._embedding_port = embedding_port
        self._vector_store = vector_store
        self._restore_incarnation = restore_incarnation
        self._min_score = min_score
        # Defer Mem0 vector-store bridge initialization until first real memory read/write.
        self._vector_store_bridge: LazyResource[Any] = LazyResource(
            lambda: create_mem0_vector_store(self._vector_store)
        )
        self._retrieval_cache = (
            retrieval_cache
            if retrieval_cache is not None
            else BoundedMemoryCache(max_entries=cache_max_entries, ttl_seconds=cache_ttl_seconds)
        )

    def invalidate_tenant_cache(self, tenant_id: str) -> int:
        """Invalidate all cached semantic retrieval entries for a tenant (write/delete/tombstone)."""
        return self._retrieval_cache.invalidate_tenant(tenant_id)

    def runtime_stats(self) -> dict[str, Any]:
        return {
            "mem0ComponentsLoaded": _MEM0_COMPONENTS_LAZY.is_loaded,
            "vectorStoreBridgeLoaded": self._vector_store_bridge.is_loaded,
            "retrievalCache": self._retrieval_cache.stats(),
        }

    @property
    def model_version(self) -> str:
        return self._embedding_port.model_version

    def _forbidden(self, *_args: Any, **_kwargs: Any) -> Any:
        raise SafeStop("MEM0_AUTONOMOUS_MUTATION_FORBIDDEN")

    add = _forbidden
    update = _forbidden
    delete = _forbidden
    delete_all = _forbidden
    get_all = _forbidden
    reset = _forbidden

    def index_record(
        self,
        record: MemoryRecord,
        *,
        task_id: str,
        source_epoch: int,
        restore_incarnation: int | None = None,
        deadline_ms: int = 1500,
        now: datetime | None = None,
    ) -> str:
        """Index one canonical active MemoryRecord via Mem0 EmbeddingBase + VectorStoreBase (no plaintext stored)."""
        allowed, reason = semantic_memory_availability_decision()
        if not allowed:
            raise SafeStop(reason)
        if record.status != "active":
            raise SafeStop("MEMORY_NOT_ACTIVE")
        if now is not None and utc_instant(record.expires_at) <= now:
            raise SafeStop("MEMORY_EXPIRED")
        forbid_secrets(record.text)
        embedder = create_mem0_embedder(
            self._embedding_port,
            tenant_id=record.tenant_id,
            owner_id=record.owner_id,
            task_id=task_id,
            deadline_ms=deadline_ms,
        )
        store_bridge = self._vector_store_bridge.get()
        vec = embedder.embed(record.text, memory_action="add")
        digest = sha256(record.text.encode("utf-8")).hexdigest()
        inc = self._restore_incarnation if restore_incarnation is None else restore_incarnation
        payload = {
            "tenant_id": record.tenant_id,
            "owner_user_id": record.owner_id,
            "task_id": task_id,
            "memory_id": record.ref,
            "revision": record.revision,
            "source_epoch": source_epoch,
            "restore_incarnation": inc,
            "embedding_model_version": self._embedding_port.model_version,
            "content_digest": digest,
        }
        store_bridge.insert([vec], [payload], [record.ref])
        self._retrieval_cache.invalidate_tenant(record.tenant_id)
        return digest

    def delete_record(
        self,
        *,
        tenant_id: str,
        memory_id: str,
        embedding_model_version: str | None = None,
    ) -> None:
        allowed, reason = semantic_memory_availability_decision()
        if not allowed:
            raise SafeStop(reason)
        store_bridge = self._vector_store_bridge.get()
        store_bridge.delete(
            memory_id,
            tenant_id=tenant_id,
            embedding_model_version=embedding_model_version,
        )
        self._retrieval_cache.invalidate_tenant(tenant_id)

    def search_candidates(
        self,
        scope: Scope,
        query: str,
        *,
        limit: int = 40,
        deadline_ms: int = 250,
    ) -> tuple[SemanticCandidate, ...]:
        """Search semantic candidates via Mem0 OSS components under strict scope/model/deadline isolation."""
        allowed, reason = semantic_memory_availability_decision()
        if not allowed:
            raise SafeStop(reason)
        forbid_secrets(query)
        bounded_limit = max(1, min(limit, 40))
        q_hash = sha256(query.encode("utf-8")).hexdigest()
        cache_key = (
            f"{scope.owner_id}|{scope.task_id}|{self._restore_incarnation}|"
            f"{self._embedding_port.model_version}|{bounded_limit}|{self._min_score:.4f}|{q_hash}"
        )
        cached = self._retrieval_cache.get(scope.tenant_id, cache_key)
        if cached is not None:
            return tuple(cached)

        comp = _load_mem0_components()
        started = time.monotonic()

        embedder = create_mem0_embedder(
            self._embedding_port,
            tenant_id=scope.tenant_id,
            owner_id=scope.owner_id,
            task_id=scope.task_id,
            deadline_ms=deadline_ms,
        )
        query_vec = embedder.embed(query, memory_action="search")
        elapsed_ms = (time.monotonic() - started) * 1000.0
        if elapsed_ms > deadline_ms:
            raise SafeStop("VECTOR_DEADLINE_EXCEEDED")

        store_bridge = self._vector_store_bridge.get()
        raw_hits = store_bridge.search(
            query="",
            vectors=query_vec,
            top_k=bounded_limit,
            filters={
                "tenant_id": scope.tenant_id,
                "owner_user_id": scope.owner_id,
                "task_id": scope.task_id,
                "restore_incarnation": self._restore_incarnation,
                "embedding_model_version": self._embedding_port.model_version,
            },
        )
        semantic_dicts = [
            {"id": str(h.id), "score": float(h.score or 0.0), "payload": h.payload or {}} for h in raw_hits
        ]
        ranked = comp.score_and_rank(
            semantic_results=semantic_dicts,
            bm25_scores={},
            entity_boosts={},
            threshold=self._min_score,
            top_k=bounded_limit,
        )

        candidates: list[SemanticCandidate] = []
        for item in ranked:
            payload = item.get("payload") or {}
            if (
                payload.get("tenant_id") != scope.tenant_id
                or payload.get("owner_user_id") != scope.owner_id
                or payload.get("task_id") != scope.task_id
                or int(payload.get("restore_incarnation", -1)) != self._restore_incarnation
                or payload.get("embedding_model_version") != self._embedding_port.model_version
            ):
                continue
            candidates.append(
                SemanticCandidate(
                    ref=str(item["id"]),
                    score=float(item["score"]),
                    revision=int(payload["revision"]),
                    source_epoch=str(payload["source_epoch"]),
                    embedding_model_version=str(payload["embedding_model_version"]),
                    content_digest=str(payload.get("content_digest") or ""),
                )
            )
        result = tuple(candidates)
        self._retrieval_cache.put(scope.tenant_id, cache_key, result)
        return result
