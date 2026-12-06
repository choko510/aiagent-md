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


def format_feedback_prompt(entries: dict[str, FeedbackEntry]) -> str:
    """Formats deterministic active user feedback into a bounded system-prompt block for ModelGateway."""
    if not entries:
        return ""
    lines = ["[Active User Feedback Preferences — deterministic scope-resolved]"]
    for key in sorted(entries):
        e = entries[key]
        lines.append(f"- ({e.scope.value}/{e.intent.value}) {e.key}: {json.dumps(e.value, ensure_ascii=False)}")
    return "\n".join(lines)


class PostgresFeedbackLearningStore:
    """PostgreSQL-backed authoritative Feedback Learning store with strict tenant+owner+workspace isolation (R2-03)."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def validate_scope_ownership(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        workspace_id: str,
        scope: FeedbackScope,
        scope_id: str,
    ) -> None:
        """Enforces that a principal can only write/undo feedback within scopes they own."""
        if scope == FeedbackScope.USER and scope_id != owner_user_id:
            raise PermissionError("cannot access another user's feedback scope")
        if scope == FeedbackScope.WORKSPACE and scope_id != workspace_id:
            raise PermissionError("cannot access another workspace's feedback scope")
        if scope == FeedbackScope.TASK:
            row = self._conn.execute(
                """
                SELECT 1 FROM agent.tasks
                 WHERE tenant_id = %s::uuid AND id = %s::uuid
                   AND owner_user_id = %s::uuid AND workspace_id = %s::uuid
                """,
                (tenant_id, scope_id, owner_user_id, workspace_id),
            ).fetchone()
            if row is None:
                raise PermissionError("task scope not owned by caller")

    def record(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        workspace_id: str,
        key: str,
        intent: FeedbackIntent,
        scope: FeedbackScope,
        scope_id: str,
        value: Any,
        expected_version: int | None = None,
        source_task_id: str | None = None,
        evidence_id: str | None = None,
        reason: str = "",
        mutates_evidence: bool = False,
    ) -> FeedbackEntry:
        import uuid

        if mutates_evidence:
            raise FeedbackError("feedback learning must never mutate immutable Evidence records")
        if not key.strip() or not scope_id.strip():
            raise FeedbackError("key and scope_id must be non-empty")

        self.validate_scope_ownership(
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            workspace_id=workspace_id,
            scope=scope,
            scope_id=scope_id,
        )

        digest = FeedbackLearningStore._hash_payload(intent, key, value)
        row = self._conn.execute(
            """
            SELECT entry_id::text, version, active, content_hash, prior_version
              FROM agent.feedback_learning_entries
             WHERE tenant_id = %s::uuid AND owner_user_id = %s::uuid AND workspace_id = %s::uuid
               AND scope = %s AND scope_id = %s AND entry_key = %s
             ORDER BY version DESC
             LIMIT 1
            """,
            (tenant_id, owner_user_id, workspace_id, scope.value, scope_id, key),
        ).fetchone()
        cur_ver = int(row["version"]) if row is not None else 0
        if expected_version is not None and expected_version != cur_ver:
            raise FeedbackError(f"CAS mismatch for {key!r}: expected version {expected_version}, got {cur_ver}")
        if row is not None and bool(row["active"]) and str(row["content_hash"]) == digest:
            return FeedbackEntry(
                entry_id=str(row["entry_id"]),
                key=key,
                intent=intent,
                scope=scope,
                scope_id=scope_id,
                value=value,
                version=cur_ver,
                provenance=FeedbackProvenance(tenant_id, owner_user_id, source_task_id, evidence_id, reason),
                active=True,
                content_hash=digest,
                prior_version=row["prior_version"],
            )

        new_ver = cur_ver + 1
        entry_id = str(uuid.uuid4())
        prior = cur_ver if cur_ver > 0 else None
        try:
            self._conn.execute(
                """
                INSERT INTO agent.feedback_learning_entries (
                  tenant_id, entry_id, owner_user_id, workspace_id, scope, scope_id, entry_key,
                  version, intent, value_json, content_hash, active, prior_version,
                  source_task_id, evidence_id, reason
                ) VALUES (
                  %s::uuid, %s::uuid, %s::uuid, %s::uuid, %s, %s, %s,
                  %s, %s, %s::jsonb, %s, true, %s, %s, %s, %s
                )
                """,
                (
                    tenant_id,
                    entry_id,
                    owner_user_id,
                    workspace_id,
                    scope.value,
                    scope_id,
                    key,
                    new_ver,
                    intent.value,
                    json.dumps(value),
                    digest,
                    prior,
                    source_task_id,
                    evidence_id,
                    reason,
                ),
            )
        except Exception as exc:
            raise FeedbackError("CAS conflict writing feedback revision") from exc

        return FeedbackEntry(
            entry_id=entry_id,
            key=key,
            intent=intent,
            scope=scope,
            scope_id=scope_id,
            value=value,
            version=new_ver,
            provenance=FeedbackProvenance(tenant_id, owner_user_id, source_task_id, evidence_id, reason),
            active=True,
            content_hash=digest,
            prior_version=prior,
        )

    def undo(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        workspace_id: str,
        scope: FeedbackScope,
        scope_id: str,
        key: str,
        expected_version: int,
    ) -> FeedbackEntry | None:
        import uuid

        self.validate_scope_ownership(
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            workspace_id=workspace_id,
            scope=scope,
            scope_id=scope_id,
        )

        rows = self._conn.execute(
            """
            SELECT entry_id::text, version, intent, value_json, content_hash, active
              FROM agent.feedback_learning_entries
             WHERE tenant_id = %s::uuid AND owner_user_id = %s::uuid AND workspace_id = %s::uuid
               AND scope = %s AND scope_id = %s AND entry_key = %s
             ORDER BY version DESC
             LIMIT 2
            """,
            (tenant_id, owner_user_id, workspace_id, scope.value, scope_id, key),
        ).fetchall()
        if not rows:
            raise FeedbackError(f"no feedback entry found for {key!r}")
        latest = rows[0]
        if int(latest["version"]) != expected_version:
            raise FeedbackError(f"CAS mismatch on undo: expected {expected_version}, got {latest['version']}")

        new_ver = int(latest["version"]) + 1
        entry_id = str(uuid.uuid4())
        if len(rows) >= 2 and bool(rows[1]["active"]):
            prev = rows[1]
            self._conn.execute(
                """
                INSERT INTO agent.feedback_learning_entries (
                  tenant_id, entry_id, owner_user_id, workspace_id, scope, scope_id, entry_key,
                  version, intent, value_json, content_hash, active, prior_version, reason
                ) VALUES (
                  %s::uuid, %s::uuid, %s::uuid, %s::uuid, %s, %s, %s,
                  %s, %s, %s::jsonb, %s, true, %s, 'undo_restore'
                )
                """,
                (
                    tenant_id,
                    entry_id,
                    owner_user_id,
                    workspace_id,
                    scope.value,
                    scope_id,
                    key,
                    new_ver,
                    str(prev["intent"]),
                    json.dumps(prev["value_json"]),
                    str(prev["content_hash"]),
                    int(latest["version"]),
                ),
            )
            return FeedbackEntry(
                entry_id=entry_id,
                key=key,
                intent=FeedbackIntent(str(prev["intent"])),
                scope=scope,
                scope_id=scope_id,
                value=prev["value_json"],
                version=new_ver,
                provenance=FeedbackProvenance(tenant_id, owner_user_id, reason="undo_restore"),
                active=True,
                content_hash=str(prev["content_hash"]),
                prior_version=int(latest["version"]),
            )

        self._conn.execute(
            """
            INSERT INTO agent.feedback_learning_entries (
              tenant_id, entry_id, owner_user_id, workspace_id, scope, scope_id, entry_key,
              version, intent, value_json, content_hash, active, prior_version, reason
            ) VALUES (
              %s::uuid, %s::uuid, %s::uuid, %s::uuid, %s, %s, %s,
              %s, %s, NULL, '', false, %s, 'undo_revoke'
            )
            """,
            (
                tenant_id,
                entry_id,
                owner_user_id,
                workspace_id,
                scope.value,
                scope_id,
                key,
                new_ver,
                str(latest["intent"]),
                int(latest["version"]),
            ),
        )
        return None

    def resolve_deterministic(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        workspace_id: str,
        scopes: dict[FeedbackScope, str],
    ) -> dict[str, FeedbackEntry]:
        resolved: dict[str, FeedbackEntry] = {}
        ordered_scopes = sorted(scopes.items(), key=lambda kv: _SCOPE_PRECEDENCE[kv[0]])
        for scope, scope_id in ordered_scopes:
            rows = self._conn.execute(
                """
                SELECT DISTINCT ON (entry_key)
                  entry_id::text, owner_user_id::text, entry_key, version, intent, value_json,
                  content_hash, active, prior_version, source_task_id, evidence_id, reason
                  FROM agent.feedback_learning_entries
                 WHERE tenant_id = %s::uuid AND owner_user_id = %s::uuid AND workspace_id = %s::uuid
                   AND scope = %s AND scope_id = %s
                 ORDER BY entry_key, version DESC
                """,
                (tenant_id, owner_user_id, workspace_id, scope.value, scope_id),
            ).fetchall()
            for r in rows:
                k = str(r["entry_key"])
                if not bool(r["active"]):
                    resolved.pop(k, None)
                    continue
                resolved[k] = FeedbackEntry(
                    entry_id=str(r["entry_id"]),
                    key=k,
                    intent=FeedbackIntent(str(r["intent"])),
                    scope=scope,
                    scope_id=scope_id,
                    value=r["value_json"],
                    version=int(r["version"]),
                    provenance=FeedbackProvenance(
                        tenant_id,
                        str(r["owner_user_id"]),
                        r["source_task_id"],
                        r["evidence_id"],
                        str(r["reason"] or ""),
                    ),
                    active=True,
                    content_hash=str(r["content_hash"]),
                    prior_version=r["prior_version"],
                )
        return resolved
