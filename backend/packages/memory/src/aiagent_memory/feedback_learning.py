"""Typed Feedback Learning with scope isolation, CAS versioning, undo/revoke, and deterministic retrieval (BE-08, BE-13, BE-14)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class FeedbackIntent(StrEnum):
    PREFERENCE = "preference"
    CORRECTION = "correction"
    RATING = "rating"
    EXCLUSION = "exclusion"


class FeedbackScope(StrEnum):
    TASK = "task"
    WATCH = "watch"
    PROJECT = "project"
    WORKSPACE = "workspace"
    USER = "user"


class FeedbackError(ValueError):
    """Raised on CAS mismatch, invalid scope, or immutable-evidence violation."""


_SCOPE_PRECEDENCE: dict[FeedbackScope, int] = {
    FeedbackScope.USER: 1,
    FeedbackScope.WORKSPACE: 2,
    FeedbackScope.PROJECT: 3,
    FeedbackScope.WATCH: 4,
    FeedbackScope.TASK: 5,
}


@dataclass(frozen=True)
class FeedbackProvenance:
    tenant_id: str
    user_id: str
    source_task_id: str | None = None
    evidence_id: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class FeedbackEntry:
    entry_id: str
    key: str
    intent: FeedbackIntent
    scope: FeedbackScope
    scope_id: str
    value: Any
    version: int
    provenance: FeedbackProvenance
    active: bool = True
    content_hash: str = ""
    prior_version: int | None = None


@dataclass(frozen=True)
class FeedbackApplication:
    entry_id: str
    key: str
    version: int
    consumer_task_id: str
    scope_matched: FeedbackScope


class FeedbackLearningStore:
    """Authoritative deterministic store for explicit user feedback (Mem0 is never authoritative)."""

    def __init__(self) -> None:
        self._entries: dict[str, list[FeedbackEntry]] = {}
        self._applications: list[FeedbackApplication] = []
        self._seq = 0

    def _slot(self, tenant_id: str, scope: FeedbackScope, scope_id: str, key: str) -> str:
        return f"{tenant_id}|{scope.value}|{scope_id}|{key}"

    @staticmethod
    def _hash_payload(intent: FeedbackIntent, key: str, value: Any) -> str:
        raw = json.dumps({"intent": intent.value, "key": key, "value": value}, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def record(
        self,
        *,
        key: str,
        intent: FeedbackIntent,
        scope: FeedbackScope,
        scope_id: str,
        value: Any,
        provenance: FeedbackProvenance,
        expected_version: int | None = None,
        mutates_evidence: bool = False,
    ) -> FeedbackEntry:
        if mutates_evidence:
            raise FeedbackError("feedback learning must never mutate immutable Evidence records")
        if not key.strip() or not scope_id.strip():
            raise FeedbackError("key and scope_id must be non-empty")

        slot = self._slot(provenance.tenant_id, scope, scope_id, key)
        history = self._entries.get(slot, [])
        current_version = history[-1].version if history else 0

        if expected_version is not None and expected_version != current_version:
            raise FeedbackError(f"CAS mismatch for {key!r}: expected version {expected_version}, got {current_version}")

        digest = self._hash_payload(intent, key, value)
        # Duplicate detection: return existing active entry unchanged
        if history and history[-1].active and history[-1].content_hash == digest:
            return history[-1]

        self._seq += 1
        entry = FeedbackEntry(
            entry_id=f"fb-{self._seq:06d}",
            key=key,
            intent=intent,
            scope=scope,
            scope_id=scope_id,
            value=value,
            version=current_version + 1,
            provenance=provenance,
            active=True,
            content_hash=digest,
            prior_version=current_version if current_version > 0 else None,
        )
        history.append(entry)
        self._entries[slot] = history
        return entry

    def undo(
        self, *, tenant_id: str, scope: FeedbackScope, scope_id: str, key: str, expected_version: int
    ) -> FeedbackEntry | None:
        """Revert the latest revision and restore prior state (or deactivate if v1)."""
        slot = self._slot(tenant_id, scope, scope_id, key)
        history = self._entries.get(slot, [])
        if not history:
            raise FeedbackError(f"no feedback entry found for {key!r}")
        latest = history[-1]
        if latest.version != expected_version:
            raise FeedbackError(f"CAS mismatch on undo: expected {expected_version}, got {latest.version}")

        self._seq += 1
        if len(history) >= 2 and history[-2].active:
            prev = history[-2]
            restored = FeedbackEntry(
                entry_id=f"fb-{self._seq:06d}",
                key=key,
                intent=prev.intent,
                scope=scope,
                scope_id=scope_id,
                value=prev.value,
                version=latest.version + 1,
                provenance=prev.provenance,
                active=True,
                content_hash=prev.content_hash,
                prior_version=latest.version,
            )
            history.append(restored)
            return restored

        revoked = FeedbackEntry(
            entry_id=f"fb-{self._seq:06d}",
            key=key,
            intent=latest.intent,
            scope=scope,
            scope_id=scope_id,
            value=None,
            version=latest.version + 1,
            provenance=latest.provenance,
            active=False,
            content_hash="",
            prior_version=latest.version,
        )
        history.append(revoked)
        return None

    def resolve_deterministic(
        self,
        *,
        tenant_id: str,
        scopes: dict[FeedbackScope, str],
        consumer_task_id: str,
    ) -> dict[str, FeedbackEntry]:
        """Deterministically resolve active feedback for the exact scope chain (most specific scope wins)."""
        resolved: dict[str, FeedbackEntry] = {}
        ordered_scopes = sorted(scopes.items(), key=lambda kv: _SCOPE_PRECEDENCE[kv[0]])
        for scope, scope_id in ordered_scopes:
            prefix = f"{tenant_id}|{scope.value}|{scope_id}|"
            for slot, history in self._entries.items():
                if not slot.startswith(prefix) or not history:
                    continue
                latest = history[-1]
                if not latest.active:
                    resolved.pop(latest.key, None)
                    continue
                resolved[latest.key] = latest
        for entry in resolved.values():
            self._applications.append(
                FeedbackApplication(
                    entry_id=entry.entry_id,
                    key=entry.key,
                    version=entry.version,
                    consumer_task_id=consumer_task_id,
                    scope_matched=entry.scope,
                )
            )
        return resolved

    def application_history(self, consumer_task_id: str | None = None) -> list[FeedbackApplication]:
        if consumer_task_id is None:
            return list(self._applications)
        return [a for a in self._applications if a.consumer_task_id == consumer_task_id]
