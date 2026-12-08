"""Lazy Initialization, Bounded Retrieval Cache & Event-Driven Extraction Deduplication for Memory/Mem0 (D3-D, D3-G).

Ensures:
- Embedding clients and optional local models are NOT initialized/loaded until first real memory request.
- Idle state triggers zero LLM calls and zero token consumption.
- Bounded per-tenant LRU retrieval cache prevents unbounded memory growth.
- Extraction deduplication avoids redundant LLM extraction calls for unchanged turn digests.
- Does NOT weaken Mem0 deletion, tombstone, or reconciliation authority.
"""

from __future__ import annotations

import collections
import hashlib
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

T = TypeVar("T")


class LazyResource(Generic[T]):
    """Thread-safe lazy loader ensuring optional heavy clients/models are never loaded while idle."""

    def __init__(self, factory: Callable[[], T]) -> None:
        self._factory = factory
        self._lock = threading.Lock()
        self._value: T | None = None
        self._loaded = False

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    def get(self) -> T:
        if self._loaded:
            assert self._value is not None
            return self._value
        with self._lock:
            if not self._loaded:
                self._value = self._factory()
                self._loaded = True
            assert self._value is not None
            return self._value

    def unload(self) -> None:
        with self._lock:
            self._value = None
            self._loaded = False


@dataclass
class BoundedMemoryCache:
    """Tenant-scoped bounded LRU cache for memory retrieval results (invalidated on write/delete/tombstone)."""

    max_entries: int = 256
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _store: collections.OrderedDict[tuple[str, str], Any] = field(default_factory=collections.OrderedDict)
    _hits: int = 0
    _misses: int = 0

    def get(self, tenant_id: str, query_key: str) -> Any | None:
        k = (tenant_id, query_key)
        with self._lock:
            if k not in self._store:
                self._misses += 1
                return None
            self._store.move_to_end(k)
            self._hits += 1
            return self._store[k]

    def put(self, tenant_id: str, query_key: str, value: Any) -> None:
        k = (tenant_id, query_key)
        with self._lock:
            self._store[k] = value
            self._store.move_to_end(k)
            while len(self._store) > max(1, self.max_entries):
                self._store.popitem(last=False)

    def invalidate_tenant(self, tenant_id: str) -> int:
        """Must be called on any memory write, delete, or tombstone for the tenant."""
        with self._lock:
            keys = [k for k in self._store if k[0] == tenant_id]
            for k in keys:
                del self._store[k]
            return len(keys)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "entries": len(self._store),
                "maxEntries": self.max_entries,
                "hits": self._hits,
                "misses": self._misses,
            }


@dataclass
class ExtractionDeduplicator:
    """Event-driven deduplication of memory extraction requests so idle/repeated turns spend 0 LLM tokens."""

    max_digests: int = 1024
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _seen: collections.OrderedDict[str, bool] = field(default_factory=collections.OrderedDict)
    _skipped: int = 0

    @staticmethod
    def digest_for(tenant_id: str, conversation_id: str, payload: str) -> str:
        raw = f"{tenant_id}\x00{conversation_id}\x00{payload}".encode()
        return hashlib.sha256(raw).hexdigest()

    def should_extract(self, tenant_id: str, conversation_id: str, payload: str) -> bool:
        if not payload.strip():
            with self._lock:
                self._skipped += 1
            return False
        d = self.digest_for(tenant_id, conversation_id, payload)
        with self._lock:
            if d in self._seen:
                self._seen.move_to_end(d)
                self._skipped += 1
                return False
            self._seen[d] = True
            while len(self._seen) > max(1, self.max_digests):
                self._seen.popitem(last=False)
            return True

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"trackedDigests": len(self._seen), "skippedDuplicates": self._skipped}
