"""Owner-scoped storage abstraction (InMemory + PostgreSQL RLS) for Intelligence Foundation."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from typing import Any, Protocol

from aiagent_core.db import Database
from aiagent_domain import uuid7
from psycopg.types.json import Jsonb

from .contracts import EntityMapping, IntelligenceError, Principal, SourceRecord
from .reliability import SourceAttemptReceipt


class IntelligenceStore(Protocol):
    def upsert_source_record(self, principal: Principal, record: SourceRecord) -> None: ...
    def list_source_records(self, principal: Principal) -> list[SourceRecord]: ...
    def save_mapping(self, principal: Principal, mapping: EntityMapping) -> EntityMapping: ...
    def get_mapping(self, principal: Principal, mapping_id: str) -> EntityMapping | None: ...
    def list_mappings(self, principal: Principal) -> list[EntityMapping]: ...
    def update_mapping_cas(
        self,
        principal: Principal,
        *,
        mapping_id: str,
        expected_revision: int,
        new_mapping: EntityMapping,
        mark_old_status: str,
    ) -> EntityMapping: ...
    def save_reliability_receipt(self, principal: Principal, receipt: SourceAttemptReceipt) -> bool: ...
    def list_reliability_receipts(self, principal: Principal) -> list[SourceAttemptReceipt]: ...
    def save_assessment(
        self,
        principal: Principal,
        *,
        assessment_id: str,
        kind: str,
        entity_id: str,
        mapping_revision: int,
        input_digest: str,
        status: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]: ...
    def get_assessment(self, principal: Principal, assessment_id: str) -> dict[str, Any] | None: ...
    def invalidate_assessments_for_entity(
        self, principal: Principal, *, entity_id: str, stale_reason: str
    ) -> list[str]: ...
    def save_radar_outcome(
        self,
        principal: Principal,
        *,
        plan_id: str,
        goal_revision: int,
        status: str,
        plan_payload: dict[str, Any],
        outcome_payload: dict[str, Any],
    ) -> dict[str, Any]: ...
    def get_radar_outcome(self, principal: Principal, plan_id: str) -> dict[str, Any] | None: ...


class InMemoryIntelligenceStore:
    """Thread-safe in-memory store enforcing strict (tenant_id, owner_user_id, workspace_id) isolation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[tuple[str, str, str, str], SourceRecord] = {}
        self._mappings: dict[tuple[str, str, str, str], EntityMapping] = {}
        self._receipts: dict[tuple[str, str, str, str, str], SourceAttemptReceipt] = {}
        self._assessments: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self._radar: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    def upsert_source_record(self, principal: Principal, record: SourceRecord) -> None:
        record.assert_principal(principal)
        with self._lock:
            self._records[(*principal.scope_key(), record.record_key())] = record

    def list_source_records(self, principal: Principal) -> list[SourceRecord]:
        scope = principal.scope_key()
        with self._lock:
            return [r for k, r in self._records.items() if k[:3] == scope]

    def save_mapping(self, principal: Principal, mapping: EntityMapping) -> EntityMapping:
        if (mapping.tenant_id, mapping.owner_user_id, mapping.workspace_id) != principal.scope_key():
            raise IntelligenceError("CROSS_OWNER_DENIED", "mapping scope mismatch", http_status=404)
        with self._lock:
            # Keep idempotent by (scope, pair_key, revision)
            for existing in self._mappings.values():
                if (
                    (existing.tenant_id, existing.owner_user_id, existing.workspace_id) == principal.scope_key()
                    and existing.pair_key == mapping.pair_key
                    and existing.revision == mapping.revision
                ):
                    return existing
            self._mappings[(*principal.scope_key(), mapping.mapping_id)] = mapping
            return mapping

    def get_mapping(self, principal: Principal, mapping_id: str) -> EntityMapping | None:
        with self._lock:
            return self._mappings.get((*principal.scope_key(), mapping_id))

    def list_mappings(self, principal: Principal) -> list[EntityMapping]:
        scope = principal.scope_key()
        with self._lock:
            return [m for k, m in self._mappings.items() if k[:3] == scope]

    def update_mapping_cas(
        self,
        principal: Principal,
        *,
        mapping_id: str,
        expected_revision: int,
        new_mapping: EntityMapping,
        mark_old_status: str,
    ) -> EntityMapping:
        scope = principal.scope_key()
        with self._lock:
            cur = self._mappings.get((*scope, mapping_id))
            if cur is None:
                raise IntelligenceError("MAPPING_NOT_FOUND", "mapping not found", http_status=404)
            if cur.revision != expected_revision or cur.status != "ACTIVE":
                raise IntelligenceError(
                    "REVISION_CONFLICT",
                    f"expected revision {expected_revision} (ACTIVE), found {cur.revision} ({cur.status})",
                    http_status=409,
                )
            retired = cur.model_copy(update={"status": mark_old_status})
            self._mappings[(*scope, mapping_id)] = retired
            self._mappings[(*scope, new_mapping.mapping_id)] = new_mapping
            return new_mapping

    def save_reliability_receipt(self, principal: Principal, receipt: SourceAttemptReceipt) -> bool:
        if (receipt.tenant_id, receipt.owner_user_id, receipt.workspace_id) != principal.scope_key():
            raise IntelligenceError("CROSS_OWNER_DENIED", "receipt scope mismatch", http_status=404)
        key = (*principal.scope_key(), receipt.source_key.digest(), receipt.attempt_id)
        with self._lock:
            if key in self._receipts:
                return False
            self._receipts[key] = receipt
            return True

    def list_reliability_receipts(self, principal: Principal) -> list[SourceAttemptReceipt]:
        scope = principal.scope_key()
        with self._lock:
            return [r for k, r in self._receipts.items() if k[:3] == scope]

    def save_assessment(
        self,
        principal: Principal,
        *,
        assessment_id: str,
        kind: str,
        entity_id: str,
        mapping_revision: int,
        input_digest: str,
        status: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        scope = principal.scope_key()
        with self._lock:
            for existing in self._assessments.values():
                if (
                    existing["tenantId"] == principal.tenant_id
                    and existing["ownerUserId"] == principal.owner_user_id
                    and existing["workspaceId"] == principal.workspace_id
                    and existing["kind"] == kind
                    and existing["inputDigest"] == input_digest
                ):
                    return existing
            row = {
                "assessmentId": assessment_id,
                "tenantId": principal.tenant_id,
                "ownerUserId": principal.owner_user_id,
                "workspaceId": principal.workspace_id,
                "kind": kind,
                "entityId": entity_id,
                "mappingRevision": mapping_revision,
                "inputDigest": input_digest,
                "status": status,
                "payload": payload,
                "staleReason": None,
                "invalidatedAt": None,
                "createdAt": datetime.now(UTC).isoformat(),
            }
            self._assessments[(*scope, assessment_id)] = row
            return row

    def get_assessment(self, principal: Principal, assessment_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._assessments.get((*principal.scope_key(), assessment_id))

    def invalidate_assessments_for_entity(
        self, principal: Principal, *, entity_id: str, stale_reason: str
    ) -> list[str]:
        scope = principal.scope_key()
        now_iso = datetime.now(UTC).isoformat()
        invalidated: list[str] = []
        with self._lock:
            for k, row in list(self._assessments.items()):
                if k[:3] == scope and row["entityId"] == entity_id and row["status"] != "STALE":
                    updated = {
                        **row,
                        "status": "STALE",
                        "staleReason": stale_reason,
                        "invalidatedAt": now_iso,
                    }
                    self._assessments[k] = updated
                    invalidated.append(str(row["assessmentId"]))
        return invalidated

    def save_radar_outcome(
        self,
        principal: Principal,
        *,
        plan_id: str,
        goal_revision: int,
        status: str,
        plan_payload: dict[str, Any],
        outcome_payload: dict[str, Any],
    ) -> dict[str, Any]:
        scope = principal.scope_key()
        row = {
            "planId": plan_id,
            "tenantId": principal.tenant_id,
            "ownerUserId": principal.owner_user_id,
            "workspaceId": principal.workspace_id,
            "goalRevision": goal_revision,
            "status": status,
            "plan": plan_payload,
            "outcome": outcome_payload,
            "updatedAt": datetime.now(UTC).isoformat(),
        }
        with self._lock:
            self._radar[(*scope, plan_id)] = row
        return row

    def get_radar_outcome(self, principal: Principal, plan_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._radar.get((*principal.scope_key(), plan_id))


class PostgresIntelligenceStore:
    """PostgreSQL RLS-enforced store backed by provisional 0033_intelligence_foundation tables."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def upsert_source_record(self, principal: Principal, record: SourceRecord) -> None:
        record.assert_principal(principal)
        with self.db.tx(tenant=principal.tenant_id) as c:
            c.execute(
                "INSERT INTO agent.intel_source_records"
                " (tenant_id, id, owner_user_id, workspace_id, source_id, listing_id,"
                "  extractor_revision, entity_kind, record_json, evidence_ref_json, fetched_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT (tenant_id, owner_user_id, workspace_id, source_id, listing_id, extractor_revision) DO NOTHING",
                (
                    principal.tenant_id,
                    str(uuid7()),
                    principal.owner_user_id,
                    principal.workspace_id,
                    record.source_id,
                    record.listing_id,
                    record.extractor_revision,
                    record.entity_kind,
                    Jsonb(record.model_dump(mode="json")),
                    Jsonb(record.evidence_ref.model_dump(mode="json")),
                    record.fetched_at,
                ),
            )

    def list_source_records(self, principal: Principal) -> list[SourceRecord]:
        with self.db.tx(tenant=principal.tenant_id) as c:
            rows = c.execute(
                "SELECT record_json FROM agent.intel_source_records"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " ORDER BY created_at DESC LIMIT 500",
                (principal.tenant_id, principal.owner_user_id, principal.workspace_id),
            ).fetchall()
        return [SourceRecord.model_validate(r["record_json"]) for r in rows]

    def save_mapping(self, principal: Principal, mapping: EntityMapping) -> EntityMapping:
        if (mapping.tenant_id, mapping.owner_user_id, mapping.workspace_id) != principal.scope_key():
            raise IntelligenceError("CROSS_OWNER_DENIED", "mapping scope mismatch", http_status=404)
        with self.db.tx(tenant=principal.tenant_id) as c:
            c.execute(
                "INSERT INTO agent.intel_entity_mappings"
                " (tenant_id, id, owner_user_id, workspace_id, canonical_entity_id, entity_kind,"
                "  pair_key, revision, status, decision, mapping_json, supersedes_mapping_id, created_by)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT (tenant_id, owner_user_id, workspace_id, pair_key, revision) DO NOTHING",
                (
                    principal.tenant_id,
                    mapping.mapping_id,
                    principal.owner_user_id,
                    principal.workspace_id,
                    mapping.canonical_entity_id,
                    mapping.entity_kind,
                    mapping.pair_key,
                    mapping.revision,
                    mapping.status,
                    mapping.decision,
                    Jsonb(mapping.model_dump(mode="json")),
                    mapping.supersedes_mapping_id,
                    mapping.created_by,
                ),
            )
            row = c.execute(
                "SELECT mapping_json FROM agent.intel_entity_mappings"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND pair_key=%s AND revision=%s",
                (
                    principal.tenant_id,
                    principal.owner_user_id,
                    principal.workspace_id,
                    mapping.pair_key,
                    mapping.revision,
                ),
            ).fetchone()
        assert row is not None
        return EntityMapping.model_validate(row["mapping_json"])

    def get_mapping(self, principal: Principal, mapping_id: str) -> EntityMapping | None:
        with self.db.tx(tenant=principal.tenant_id) as c:
            row = c.execute(
                "SELECT mapping_json FROM agent.intel_entity_mappings"
                " WHERE tenant_id=%s AND id=%s AND owner_user_id=%s AND workspace_id=%s",
                (principal.tenant_id, mapping_id, principal.owner_user_id, principal.workspace_id),
            ).fetchone()
        return EntityMapping.model_validate(row["mapping_json"]) if row is not None else None

    def list_mappings(self, principal: Principal) -> list[EntityMapping]:
        with self.db.tx(tenant=principal.tenant_id) as c:
            rows = c.execute(
                "SELECT mapping_json FROM agent.intel_entity_mappings"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " ORDER BY created_at DESC LIMIT 200",
                (principal.tenant_id, principal.owner_user_id, principal.workspace_id),
            ).fetchall()
        return [EntityMapping.model_validate(r["mapping_json"]) for r in rows]

    def update_mapping_cas(
        self,
        principal: Principal,
        *,
        mapping_id: str,
        expected_revision: int,
        new_mapping: EntityMapping,
        mark_old_status: str,
    ) -> EntityMapping:
        with self.db.tx(tenant=principal.tenant_id) as c:
            existing = c.execute(
                "SELECT id, revision, status, mapping_json FROM agent.intel_entity_mappings"
                " WHERE tenant_id=%s AND id=%s AND owner_user_id=%s AND workspace_id=%s FOR UPDATE",
                (principal.tenant_id, mapping_id, principal.owner_user_id, principal.workspace_id),
            ).fetchone()
            if existing is None:
                raise IntelligenceError("MAPPING_NOT_FOUND", "mapping not found", http_status=404)
            if int(existing["revision"]) != expected_revision or existing["status"] != "ACTIVE":
                raise IntelligenceError("REVISION_CONFLICT", "mapping revision conflict", http_status=409)
            old_obj = EntityMapping.model_validate(existing["mapping_json"]).model_copy(
                update={"status": mark_old_status}
            )
            c.execute(
                "UPDATE agent.intel_entity_mappings SET status=%s, mapping_json=%s, updated_at=now()"
                " WHERE tenant_id=%s AND id=%s AND owner_user_id=%s AND workspace_id=%s AND revision=%s",
                (
                    mark_old_status,
                    Jsonb(old_obj.model_dump(mode="json")),
                    principal.tenant_id,
                    mapping_id,
                    principal.owner_user_id,
                    principal.workspace_id,
                    expected_revision,
                ),
            )
            c.execute(
                "INSERT INTO agent.intel_entity_mappings"
                " (tenant_id, id, owner_user_id, workspace_id, canonical_entity_id, entity_kind,"
                "  pair_key, revision, status, decision, mapping_json, supersedes_mapping_id, created_by)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    principal.tenant_id,
                    new_mapping.mapping_id,
                    principal.owner_user_id,
                    principal.workspace_id,
                    new_mapping.canonical_entity_id,
                    new_mapping.entity_kind,
                    new_mapping.pair_key,
                    new_mapping.revision,
                    new_mapping.status,
                    new_mapping.decision,
                    Jsonb(new_mapping.model_dump(mode="json")),
                    mapping_id,
                    new_mapping.created_by,
                ),
            )
        return new_mapping

    def save_reliability_receipt(self, principal: Principal, receipt: SourceAttemptReceipt) -> bool:
        if (receipt.tenant_id, receipt.owner_user_id, receipt.workspace_id) != principal.scope_key():
            raise IntelligenceError("CROSS_OWNER_DENIED", "receipt scope mismatch", http_status=404)
        with self.db.tx(tenant=principal.tenant_id) as c:
            cur = c.execute(
                "INSERT INTO agent.intel_reliability_receipts"
                " (tenant_id, id, owner_user_id, workspace_id, source_key_digest, attempt_id, outcome, receipt_json, fetched_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT (tenant_id, owner_user_id, workspace_id, source_key_digest, attempt_id) DO NOTHING",
                (
                    principal.tenant_id,
                    str(uuid7()),
                    principal.owner_user_id,
                    principal.workspace_id,
                    receipt.source_key.digest(),
                    receipt.attempt_id,
                    receipt.outcome,
                    Jsonb(receipt.model_dump(mode="json")),
                    receipt.fetched_at,
                ),
            )
            return cur.rowcount == 1

    def list_reliability_receipts(self, principal: Principal) -> list[SourceAttemptReceipt]:
        with self.db.tx(tenant=principal.tenant_id) as c:
            rows = c.execute(
                "SELECT receipt_json FROM agent.intel_reliability_receipts"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " ORDER BY fetched_at DESC LIMIT 1000",
                (principal.tenant_id, principal.owner_user_id, principal.workspace_id),
            ).fetchall()
        return [SourceAttemptReceipt.model_validate(r["receipt_json"]) for r in rows]

    def save_assessment(
        self,
        principal: Principal,
        *,
        assessment_id: str,
        kind: str,
        entity_id: str,
        mapping_revision: int,
        input_digest: str,
        status: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        with self.db.tx(tenant=principal.tenant_id) as c:
            c.execute(
                "INSERT INTO agent.intel_assessments"
                " (tenant_id, id, owner_user_id, workspace_id, kind, entity_id, mapping_revision, input_digest, status, payload_json)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT (tenant_id, owner_user_id, workspace_id, kind, input_digest) DO NOTHING",
                (
                    principal.tenant_id,
                    assessment_id,
                    principal.owner_user_id,
                    principal.workspace_id,
                    kind,
                    entity_id,
                    mapping_revision,
                    input_digest,
                    status,
                    Jsonb(payload),
                ),
            )
            row = c.execute(
                "SELECT id, kind, entity_id, mapping_revision, input_digest, status, payload_json, stale_reason, invalidated_at, created_at"
                " FROM agent.intel_assessments"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND kind=%s AND input_digest=%s",
                (principal.tenant_id, principal.owner_user_id, principal.workspace_id, kind, input_digest),
            ).fetchone()
        assert row is not None
        return {
            "assessmentId": str(row["id"]),
            "kind": row["kind"],
            "entityId": row["entity_id"],
            "mappingRevision": int(row["mapping_revision"]),
            "inputDigest": row["input_digest"],
            "status": row["status"],
            "payload": row["payload_json"],
            "staleReason": row["stale_reason"],
            "invalidatedAt": row["invalidated_at"].isoformat() if row["invalidated_at"] else None,
            "createdAt": row["created_at"].isoformat(),
        }

    def get_assessment(self, principal: Principal, assessment_id: str) -> dict[str, Any] | None:
        with self.db.tx(tenant=principal.tenant_id) as c:
            row = c.execute(
                "SELECT id, kind, entity_id, mapping_revision, input_digest, status, payload_json, stale_reason, invalidated_at, created_at"
                " FROM agent.intel_assessments"
                " WHERE tenant_id=%s AND id=%s AND owner_user_id=%s AND workspace_id=%s",
                (principal.tenant_id, assessment_id, principal.owner_user_id, principal.workspace_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "assessmentId": str(row["id"]),
            "kind": row["kind"],
            "entityId": row["entity_id"],
            "mappingRevision": int(row["mapping_revision"]),
            "inputDigest": row["input_digest"],
            "status": row["status"],
            "payload": row["payload_json"],
            "staleReason": row["stale_reason"],
            "invalidatedAt": row["invalidated_at"].isoformat() if row["invalidated_at"] else None,
            "createdAt": row["created_at"].isoformat(),
        }

    def invalidate_assessments_for_entity(
        self, principal: Principal, *, entity_id: str, stale_reason: str
    ) -> list[str]:
        with self.db.tx(tenant=principal.tenant_id) as c:
            rows = c.execute(
                "UPDATE agent.intel_assessments"
                " SET status='STALE', stale_reason=%s, invalidated_at=now()"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND entity_id=%s AND status<>'STALE'"
                " RETURNING id",
                (stale_reason, principal.tenant_id, principal.owner_user_id, principal.workspace_id, entity_id),
            ).fetchall()
        return [str(r["id"]) for r in rows]

    def save_radar_outcome(
        self,
        principal: Principal,
        *,
        plan_id: str,
        goal_revision: int,
        status: str,
        plan_payload: dict[str, Any],
        outcome_payload: dict[str, Any],
    ) -> dict[str, Any]:
        with self.db.tx(tenant=principal.tenant_id) as c:
            c.execute(
                "INSERT INTO agent.intel_radar_plans"
                " (tenant_id, id, owner_user_id, workspace_id, goal_revision, plan_revision, status, plan_json, outcome_json)"
                " VALUES (%s,%s,%s,%s,%s,1,%s,%s,%s)"
                " ON CONFLICT (tenant_id, id) DO UPDATE SET"
                "   status=EXCLUDED.status, outcome_json=EXCLUDED.outcome_json, updated_at=now()"
                " WHERE agent.intel_radar_plans.owner_user_id=EXCLUDED.owner_user_id"
                "   AND agent.intel_radar_plans.workspace_id=EXCLUDED.workspace_id",
                (
                    principal.tenant_id,
                    plan_id,
                    principal.owner_user_id,
                    principal.workspace_id,
                    goal_revision,
                    status,
                    Jsonb(plan_payload),
                    Jsonb(outcome_payload),
                ),
            )
        return {
            "planId": plan_id,
            "goalRevision": goal_revision,
            "status": status,
            "plan": plan_payload,
            "outcome": outcome_payload,
        }

    def get_radar_outcome(self, principal: Principal, plan_id: str) -> dict[str, Any] | None:
        with self.db.tx(tenant=principal.tenant_id) as c:
            row = c.execute(
                "SELECT id, goal_revision, status, plan_json, outcome_json, updated_at"
                " FROM agent.intel_radar_plans"
                " WHERE tenant_id=%s AND id=%s AND owner_user_id=%s AND workspace_id=%s",
                (principal.tenant_id, plan_id, principal.owner_user_id, principal.workspace_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "planId": str(row["id"]),
            "goalRevision": int(row["goal_revision"]),
            "status": row["status"],
            "plan": row["plan_json"],
            "outcome": row["outcome_json"],
            "updatedAt": row["updated_at"].isoformat(),
        }
