"""Canonical Artifact / Observation / Evidence contracts and store (SPEC-GAP-0068, EVD-001..EVD-017).

Provides:
- CanonicalObservationV1: immutable, locator-anchored observation projected from an artifact without duplicating raw bytes.
- CanonicalEvidenceV1: claim-keyed evidence derived from a CanonicalObservationV1 with explicit verification status.
- EvidenceClaimEdgeV1: directed support/refutation/supersession/corroboration edges between evidence records.
- CanonicalEvidenceStore: unified PostgreSQL (Database or psycopg Connection) and thread-safe in-memory store,
  with verifier export (CAMP-A ResultVerifier) and external observation ingestion (CAMP-D Extraction Sink).
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Final

SOURCE_ARTIFACT_KINDS: Final[frozenset[str]] = frozenset(
    {
        "mmi_artifact",
        "generated_artifact",
        "web_extraction",
        "audio_video",
        "external_source",
        "tool_output",
        "connector_item",
    }
)

OBSERVATION_TYPES: Final[frozenset[str]] = frozenset(
    {
        "text_span",
        "table",
        "ocr_region",
        "audio_transcript",
        "video_keyframe",
        "claim_candidate",
        "structured_metric",
    }
)

VERIFICATION_STATUSES: Final[frozenset[str]] = frozenset(
    {
        "verified",
        "unverified",
        "low_confidence",
        "revoked",
        "superseded",
    }
)

CLAIM_RELATIONS: Final[frozenset[str]] = frozenset(
    {
        "supports",
        "refutes",
        "supersedes",
        "corroborates",
    }
)

_SHA256_RE: Final = re.compile(r"^[0-9a-f]{64}$")


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return str(value)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _clamp_confidence(value: float) -> float:
    fval = float(value)
    if fval < 0.0 or fval > 1.0:
        raise ValueError(f"confidence must be within 0.0..1.0, got {value!r}")
    return fval


def _validate_sha256(value: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise ValueError("content_hash must be 64 lowercase hex characters (SHA-256)")
    return value


def _ensure_json_obj(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, str):
        parsed = json.loads(value)
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    if isinstance(value, Mapping):
        return dict(value)
    return {}


def _ensure_json_list(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        parsed = json.loads(value)
        return tuple(str(x) for x in parsed) if isinstance(parsed, list) else ()
    if isinstance(value, (list, tuple)):
        return tuple(str(x) for x in value)
    return ()


@dataclass(frozen=True, slots=True)
class CanonicalObservationV1:
    observation_id: str
    tenant_id: str
    owner_id: str
    workspace_id: str
    source_artifact_id: str
    source_artifact_kind: str
    content_hash: str
    parser_version: str
    observation_type: str
    payload_json: Mapping[str, Any] = field(default_factory=dict)
    locator_json: Mapping[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    quality_flags_json: tuple[str, ...] = ()
    provenance_json: Mapping[str, Any] = field(default_factory=dict)
    observed_at: str = field(default_factory=_utc_now)
    fetched_at: str | None = None
    published_at: str | None = None
    valid_until: str | None = None
    revision_number: int = 1
    superseded_by_id: str | None = None
    revoked_at: str | None = None
    revocation_reason: str | None = None
    retention_until: str | None = None
    access_authority: str = "owner_private"
    created_at: str = field(default_factory=_utc_now)

    def __post_init__(self) -> None:
        if not self.observation_id or len(self.observation_id) > 128:
            raise ValueError("observation_id must be 1..128 characters")
        if self.source_artifact_kind not in SOURCE_ARTIFACT_KINDS:
            raise ValueError(f"unsupported source_artifact_kind: {self.source_artifact_kind}")
        if self.observation_type not in OBSERVATION_TYPES:
            raise ValueError(f"unsupported observation_type: {self.observation_type}")
        _validate_sha256(self.content_hash)
        _clamp_confidence(self.confidence)
        if not self.parser_version or len(self.parser_version) > 128:
            raise ValueError("parser_version must be 1..128 characters")
        if self.revision_number < 1:
            raise ValueError("revision_number must be >= 1")

    def to_dict(self) -> dict[str, Any]:
        return {
            "observationId": self.observation_id,
            "tenantId": self.tenant_id,
            "ownerId": self.owner_id,
            "workspaceId": self.workspace_id,
            "sourceArtifactId": self.source_artifact_id,
            "sourceArtifactKind": self.source_artifact_kind,
            "contentHash": self.content_hash,
            "parserVersion": self.parser_version,
            "observationType": self.observation_type,
            "payload": dict(self.payload_json),
            "locator": dict(self.locator_json),
            "confidence": float(self.confidence),
            "qualityFlags": list(self.quality_flags_json),
            "provenance": dict(self.provenance_json),
            "observedAt": self.observed_at,
            "fetchedAt": self.fetched_at,
            "publishedAt": self.published_at,
            "validUntil": self.valid_until,
            "revisionNumber": self.revision_number,
            "supersededById": self.superseded_by_id,
            "revokedAt": self.revoked_at,
            "revocationReason": self.revocation_reason,
            "retentionUntil": self.retention_until,
            "accessAuthority": self.access_authority,
            "createdAt": self.created_at,
        }

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> CanonicalObservationV1:
        return cls(
            observation_id=str(row["observation_id"]),
            tenant_id=str(row["tenant_id"]),
            owner_id=str(row["owner_id"]),
            workspace_id=str(row["workspace_id"]),
            source_artifact_id=str(row["source_artifact_id"]),
            source_artifact_kind=str(row["source_artifact_kind"]),
            content_hash=str(row["content_hash"]),
            parser_version=str(row["parser_version"]),
            observation_type=str(row["observation_type"]),
            payload_json=_ensure_json_obj(row.get("payload_json")),
            locator_json=_ensure_json_obj(row.get("locator_json")),
            confidence=float(row.get("confidence", 0.0)),
            quality_flags_json=_ensure_json_list(row.get("quality_flags_json")),
            provenance_json=_ensure_json_obj(row.get("provenance_json")),
            observed_at=_iso(row.get("observed_at")) or _utc_now(),
            fetched_at=_iso(row.get("fetched_at")),
            published_at=_iso(row.get("published_at")),
            valid_until=_iso(row.get("valid_until")),
            revision_number=int(row.get("revision_number", 1)),
            superseded_by_id=str(row["superseded_by_id"]) if row.get("superseded_by_id") is not None else None,
            revoked_at=_iso(row.get("revoked_at")),
            revocation_reason=str(row["revocation_reason"]) if row.get("revocation_reason") is not None else None,
            retention_until=_iso(row.get("retention_until")),
            access_authority=str(row.get("access_authority", "owner_private")),
            created_at=_iso(row.get("created_at")) or _utc_now(),
        )


@dataclass(frozen=True, slots=True)
class CanonicalEvidenceV1:
    evidence_id: str
    tenant_id: str
    owner_id: str
    workspace_id: str
    observation_id: str
    source_artifact_id: str
    claim_key: str
    claim_summary: str = ""
    normalized_value_json: Mapping[str, Any] = field(default_factory=dict)
    verification_status: str = "unverified"
    confidence: float = 0.0
    provenance_json: Mapping[str, Any] = field(default_factory=dict)
    observed_at: str = field(default_factory=_utc_now)
    valid_until: str | None = None
    revision_number: int = 1
    superseded_by_id: str | None = None
    revoked_at: str | None = None
    revocation_reason: str | None = None
    retention_until: str | None = None
    access_authority: str = "owner_private"
    created_at: str = field(default_factory=_utc_now)

    def __post_init__(self) -> None:
        if not self.evidence_id or len(self.evidence_id) > 128:
            raise ValueError("evidence_id must be 1..128 characters")
        if not self.claim_key or len(self.claim_key) > 256:
            raise ValueError("claim_key must be 1..256 characters")
        if self.verification_status not in VERIFICATION_STATUSES:
            raise ValueError(f"unsupported verification_status: {self.verification_status}")
        _clamp_confidence(self.confidence)
        if self.revision_number < 1:
            raise ValueError("revision_number must be >= 1")
        if (self.verification_status == "revoked") != (self.revoked_at is not None):
            raise ValueError("revoked verification_status requires revoked_at (and vice versa)")

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidenceId": self.evidence_id,
            "tenantId": self.tenant_id,
            "ownerId": self.owner_id,
            "workspaceId": self.workspace_id,
            "observationId": self.observation_id,
            "sourceArtifactId": self.source_artifact_id,
            "claimKey": self.claim_key,
            "claimSummary": self.claim_summary,
            "normalizedValue": dict(self.normalized_value_json),
            "verificationStatus": self.verification_status,
            "confidence": float(self.confidence),
            "provenance": dict(self.provenance_json),
            "observedAt": self.observed_at,
            "validUntil": self.valid_until,
            "revisionNumber": self.revision_number,
            "supersededById": self.superseded_by_id,
            "revokedAt": self.revoked_at,
            "revocationReason": self.revocation_reason,
            "retentionUntil": self.retention_until,
            "accessAuthority": self.access_authority,
            "createdAt": self.created_at,
        }

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> CanonicalEvidenceV1:
        return cls(
            evidence_id=str(row["evidence_id"]),
            tenant_id=str(row["tenant_id"]),
            owner_id=str(row["owner_id"]),
            workspace_id=str(row["workspace_id"]),
            observation_id=str(row["observation_id"]),
            source_artifact_id=str(row["source_artifact_id"]),
            claim_key=str(row["claim_key"]),
            claim_summary=str(row.get("claim_summary", "")),
            normalized_value_json=_ensure_json_obj(row.get("normalized_value_json")),
            verification_status=str(row.get("verification_status", "unverified")),
            confidence=float(row.get("confidence", 0.0)),
            provenance_json=_ensure_json_obj(row.get("provenance_json")),
            observed_at=_iso(row.get("observed_at")) or _utc_now(),
            valid_until=_iso(row.get("valid_until")),
            revision_number=int(row.get("revision_number", 1)),
            superseded_by_id=str(row["superseded_by_id"]) if row.get("superseded_by_id") is not None else None,
            revoked_at=_iso(row.get("revoked_at")),
            revocation_reason=str(row["revocation_reason"]) if row.get("revocation_reason") is not None else None,
            retention_until=_iso(row.get("retention_until")),
            access_authority=str(row.get("access_authority", "owner_private")),
            created_at=_iso(row.get("created_at")) or _utc_now(),
        )


@dataclass(frozen=True, slots=True)
class EvidenceClaimEdgeV1:
    edge_id: str
    tenant_id: str
    claim_key: str
    source_evidence_id: str
    target_evidence_id: str
    relation: str
    rationale: str = ""
    created_at: str = field(default_factory=_utc_now)

    def __post_init__(self) -> None:
        if not self.edge_id or len(self.edge_id) > 128:
            raise ValueError("edge_id must be 1..128 characters")
        if self.relation not in CLAIM_RELATIONS:
            raise ValueError(f"unsupported claim relation: {self.relation}")
        if self.source_evidence_id == self.target_evidence_id:
            raise ValueError("source_evidence_id and target_evidence_id must differ")

    def to_dict(self) -> dict[str, Any]:
        return {
            "edgeId": self.edge_id,
            "tenantId": self.tenant_id,
            "claimKey": self.claim_key,
            "sourceEvidenceId": self.source_evidence_id,
            "targetEvidenceId": self.target_evidence_id,
            "relation": self.relation,
            "rationale": self.rationale,
            "createdAt": self.created_at,
        }

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> EvidenceClaimEdgeV1:
        return cls(
            edge_id=str(row["edge_id"]),
            tenant_id=str(row["tenant_id"]),
            claim_key=str(row["claim_key"]),
            source_evidence_id=str(row["source_evidence_id"]),
            target_evidence_id=str(row["target_evidence_id"]),
            relation=str(row["relation"]),
            rationale=str(row.get("rationale", "")),
            created_at=_iso(row.get("created_at")) or _utc_now(),
        )


class CanonicalEvidenceStore:
    """Canonical Observation / Evidence / Claim-Edge store supporting PostgreSQL and in-memory execution."""

    def __init__(self, *, db: Any = None, conn: Any = None) -> None:
        if db is not None and conn is not None:
            raise ValueError("specify at most one of db or conn")
        self._db = db
        self._conn = conn
        self._lock = threading.RLock()
        self._observations: dict[tuple[str, str], CanonicalObservationV1] = {}
        self._evidence: dict[tuple[str, str], CanonicalEvidenceV1] = {}
        self._edges: dict[tuple[str, str], EvidenceClaimEdgeV1] = {}

    @property
    def is_postgres(self) -> bool:
        return self._db is not None or self._conn is not None

    @contextmanager
    def _pg(self, tenant_id: str) -> Iterator[Any]:
        if self._db is not None:
            with self._db.tx(tenant=tenant_id) as c:
                yield c
            return
        assert self._conn is not None
        with self._conn.transaction():
            self._conn.execute("SELECT set_config('aiagent.tenant_id', %s, true)", (tenant_id,))
            yield self._conn

    # ------------------------------------------------------------- observations
    def record_observation(self, obs: CanonicalObservationV1) -> CanonicalObservationV1:
        if not self.is_postgres:
            with self._lock:
                self._observations[(obs.tenant_id, obs.observation_id)] = obs
                return obs
        with self._pg(obs.tenant_id) as c:
            row = c.execute(
                """
                INSERT INTO agent.canonical_observations (
                    observation_id, tenant_id, owner_id, workspace_id,
                    source_artifact_id, source_artifact_kind, content_hash, parser_version,
                    observation_type, payload_json, locator_json, confidence,
                    quality_flags_json, provenance_json, observed_at, fetched_at,
                    published_at, valid_until, revision_number, superseded_by_id,
                    revoked_at, revocation_reason, retention_until, access_authority, created_at
                ) VALUES (
                    %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s::jsonb, %s::jsonb, %s,
                    %s::jsonb, %s::jsonb, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s, %s, %s
                )
                ON CONFLICT (tenant_id, observation_id) DO UPDATE SET
                    payload_json = EXCLUDED.payload_json,
                    locator_json = EXCLUDED.locator_json,
                    confidence = EXCLUDED.confidence,
                    quality_flags_json = EXCLUDED.quality_flags_json,
                    provenance_json = EXCLUDED.provenance_json,
                    revision_number = EXCLUDED.revision_number,
                    superseded_by_id = EXCLUDED.superseded_by_id,
                    revoked_at = EXCLUDED.revoked_at,
                    revocation_reason = EXCLUDED.revocation_reason
                RETURNING *
                """,
                (
                    obs.observation_id,
                    obs.tenant_id,
                    obs.owner_id,
                    obs.workspace_id,
                    obs.source_artifact_id,
                    obs.source_artifact_kind,
                    obs.content_hash,
                    obs.parser_version,
                    obs.observation_type,
                    json.dumps(dict(obs.payload_json), ensure_ascii=False),
                    json.dumps(dict(obs.locator_json), ensure_ascii=False),
                    float(obs.confidence),
                    json.dumps(list(obs.quality_flags_json), ensure_ascii=False),
                    json.dumps(dict(obs.provenance_json), ensure_ascii=False),
                    obs.observed_at,
                    obs.fetched_at,
                    obs.published_at,
                    obs.valid_until,
                    obs.revision_number,
                    obs.superseded_by_id,
                    obs.revoked_at,
                    obs.revocation_reason,
                    obs.retention_until,
                    obs.access_authority,
                    obs.created_at,
                ),
            ).fetchone()
            return CanonicalObservationV1.from_row(row) if row is not None else obs

    def get_observation(self, tenant_id: str, observation_id: str) -> CanonicalObservationV1 | None:
        if not self.is_postgres:
            with self._lock:
                return self._observations.get((tenant_id, observation_id))
        with self._pg(tenant_id) as c:
            row = c.execute(
                "SELECT * FROM agent.canonical_observations WHERE tenant_id=%s AND observation_id=%s",
                (tenant_id, observation_id),
            ).fetchone()
            return CanonicalObservationV1.from_row(row) if row is not None else None

    def list_observations_by_artifact(
        self,
        tenant_id: str,
        source_artifact_id: str,
        *,
        owner_id: str | None = None,
        include_revoked: bool = False,
    ) -> list[CanonicalObservationV1]:
        if not self.is_postgres:
            with self._lock:
                out = [
                    o
                    for (t, _), o in self._observations.items()
                    if t == tenant_id
                    and o.source_artifact_id == source_artifact_id
                    and (owner_id is None or o.owner_id == owner_id)
                    and (include_revoked or o.revoked_at is None)
                ]
                out.sort(key=lambda o: (o.created_at, o.observation_id))
                return out
        clauses = ["tenant_id=%s", "source_artifact_id=%s"]
        params: list[Any] = [tenant_id, source_artifact_id]
        if owner_id is not None:
            clauses.append("owner_id=%s")
            params.append(owner_id)
        if not include_revoked:
            clauses.append("revoked_at IS NULL")
        sql = f"SELECT * FROM agent.canonical_observations WHERE {' AND '.join(clauses)} ORDER BY created_at ASC, observation_id ASC"
        with self._pg(tenant_id) as c:
            return [CanonicalObservationV1.from_row(r) for r in c.execute(sql, params).fetchall()]

    # ----------------------------------------------------------------- evidence
    def record_evidence(self, ev: CanonicalEvidenceV1) -> CanonicalEvidenceV1:
        if not self.is_postgres:
            with self._lock:
                if (ev.tenant_id, ev.observation_id) not in self._observations:
                    raise KeyError(f"observation_id {ev.observation_id!r} not found in tenant {ev.tenant_id!r}")
                self._evidence[(ev.tenant_id, ev.evidence_id)] = ev
                return ev
        with self._pg(ev.tenant_id) as c:
            row = c.execute(
                """
                INSERT INTO agent.canonical_evidence (
                    evidence_id, tenant_id, owner_id, workspace_id,
                    observation_id, source_artifact_id, claim_key, claim_summary,
                    normalized_value_json, verification_status, confidence, provenance_json,
                    observed_at, valid_until, revision_number, superseded_by_id,
                    revoked_at, revocation_reason, retention_until, access_authority, created_at
                ) VALUES (
                    %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s::jsonb, %s, %s, %s::jsonb,
                    %s, %s, %s, %s,
                    %s, %s, %s, %s, %s
                )
                ON CONFLICT (tenant_id, evidence_id) DO UPDATE SET
                    claim_summary = EXCLUDED.claim_summary,
                    normalized_value_json = EXCLUDED.normalized_value_json,
                    verification_status = EXCLUDED.verification_status,
                    confidence = EXCLUDED.confidence,
                    provenance_json = EXCLUDED.provenance_json,
                    revision_number = EXCLUDED.revision_number,
                    superseded_by_id = EXCLUDED.superseded_by_id,
                    revoked_at = EXCLUDED.revoked_at,
                    revocation_reason = EXCLUDED.revocation_reason
                RETURNING *
                """,
                (
                    ev.evidence_id,
                    ev.tenant_id,
                    ev.owner_id,
                    ev.workspace_id,
                    ev.observation_id,
                    ev.source_artifact_id,
                    ev.claim_key,
                    ev.claim_summary,
                    json.dumps(dict(ev.normalized_value_json), ensure_ascii=False),
                    ev.verification_status,
                    float(ev.confidence),
                    json.dumps(dict(ev.provenance_json), ensure_ascii=False),
                    ev.observed_at,
                    ev.valid_until,
                    ev.revision_number,
                    ev.superseded_by_id,
                    ev.revoked_at,
                    ev.revocation_reason,
                    ev.retention_until,
                    ev.access_authority,
                    ev.created_at,
                ),
            ).fetchone()
            return CanonicalEvidenceV1.from_row(row) if row is not None else ev

    def get_evidence(self, tenant_id: str, evidence_id: str) -> CanonicalEvidenceV1 | None:
        if not self.is_postgres:
            with self._lock:
                return self._evidence.get((tenant_id, evidence_id))
        with self._pg(tenant_id) as c:
            row = c.execute(
                "SELECT * FROM agent.canonical_evidence WHERE tenant_id=%s AND evidence_id=%s",
                (tenant_id, evidence_id),
            ).fetchone()
            return CanonicalEvidenceV1.from_row(row) if row is not None else None

    def query_evidence_by_artifact(
        self,
        tenant_id: str,
        source_artifact_id: str,
        *,
        owner_id: str | None = None,
        include_revoked: bool = False,
    ) -> list[CanonicalEvidenceV1]:
        if not self.is_postgres:
            with self._lock:
                out = [
                    e
                    for (t, _), e in self._evidence.items()
                    if t == tenant_id
                    and e.source_artifact_id == source_artifact_id
                    and (owner_id is None or e.owner_id == owner_id)
                    and (include_revoked or e.verification_status != "revoked")
                ]
                out.sort(key=lambda e: (e.created_at, e.evidence_id))
                return out
        clauses = ["tenant_id=%s", "source_artifact_id=%s"]
        params: list[Any] = [tenant_id, source_artifact_id]
        if owner_id is not None:
            clauses.append("owner_id=%s")
            params.append(owner_id)
        if not include_revoked:
            clauses.append("verification_status <> 'revoked'")
        sql = f"SELECT * FROM agent.canonical_evidence WHERE {' AND '.join(clauses)} ORDER BY created_at ASC, evidence_id ASC"
        with self._pg(tenant_id) as c:
            return [CanonicalEvidenceV1.from_row(r) for r in c.execute(sql, params).fetchall()]

    def query_evidence_by_claim(
        self,
        tenant_id: str,
        claim_key: str,
        *,
        owner_id: str | None = None,
        include_revoked: bool = False,
    ) -> list[CanonicalEvidenceV1]:
        if not self.is_postgres:
            with self._lock:
                out = [
                    e
                    for (t, _), e in self._evidence.items()
                    if t == tenant_id
                    and e.claim_key == claim_key
                    and (owner_id is None or e.owner_id == owner_id)
                    and (include_revoked or e.verification_status != "revoked")
                ]
                out.sort(key=lambda e: (e.created_at, e.evidence_id))
                return out
        clauses = ["tenant_id=%s", "claim_key=%s"]
        params: list[Any] = [tenant_id, claim_key]
        if owner_id is not None:
            clauses.append("owner_id=%s")
            params.append(owner_id)
        if not include_revoked:
            clauses.append("verification_status <> 'revoked'")
        sql = f"SELECT * FROM agent.canonical_evidence WHERE {' AND '.join(clauses)} ORDER BY created_at ASC, evidence_id ASC"
        with self._pg(tenant_id) as c:
            return [CanonicalEvidenceV1.from_row(r) for r in c.execute(sql, params).fetchall()]

    # -------------------------------------------------------- claim relations
    def link_claim_relation(
        self,
        tenant_id: str,
        *,
        claim_key: str,
        source_evidence_id: str,
        target_evidence_id: str,
        relation: str,
        rationale: str = "",
        edge_id: str | None = None,
    ) -> EvidenceClaimEdgeV1:
        edge = EvidenceClaimEdgeV1(
            edge_id=edge_id or _new_id("edge"),
            tenant_id=tenant_id,
            claim_key=claim_key,
            source_evidence_id=source_evidence_id,
            target_evidence_id=target_evidence_id,
            relation=relation,
            rationale=rationale,
        )
        if not self.is_postgres:
            with self._lock:
                if (tenant_id, source_evidence_id) not in self._evidence:
                    raise KeyError(f"source_evidence_id {source_evidence_id!r} not found")
                target = self._evidence.get((tenant_id, target_evidence_id))
                if target is None:
                    raise KeyError(f"target_evidence_id {target_evidence_id!r} not found")
                self._edges[(tenant_id, edge.edge_id)] = edge
                if relation == "supersedes" and target.verification_status != "revoked":
                    self._evidence[(tenant_id, target_evidence_id)] = replace(
                        target,
                        verification_status="superseded",
                        superseded_by_id=source_evidence_id,
                    )
                return edge
        with self._pg(tenant_id) as c:
            row = c.execute(
                """
                INSERT INTO agent.canonical_evidence_claim_edges (
                    edge_id, tenant_id, claim_key, source_evidence_id,
                    target_evidence_id, relation, rationale, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    edge.edge_id,
                    edge.tenant_id,
                    edge.claim_key,
                    edge.source_evidence_id,
                    edge.target_evidence_id,
                    edge.relation,
                    edge.rationale,
                    edge.created_at,
                ),
            ).fetchone()
            if relation == "supersedes":
                c.execute(
                    """
                    UPDATE agent.canonical_evidence
                    SET verification_status = 'superseded', superseded_by_id = %s
                    WHERE tenant_id = %s AND evidence_id = %s AND verification_status <> 'revoked'
                    """,
                    (source_evidence_id, tenant_id, target_evidence_id),
                )
            return EvidenceClaimEdgeV1.from_row(row) if row is not None else edge

    def list_claim_edges(
        self,
        tenant_id: str,
        *,
        claim_key: str | None = None,
        evidence_id: str | None = None,
    ) -> list[EvidenceClaimEdgeV1]:
        if not self.is_postgres:
            with self._lock:
                out = [
                    e
                    for (t, _), e in self._edges.items()
                    if t == tenant_id
                    and (claim_key is None or e.claim_key == claim_key)
                    and (
                        evidence_id is None or evidence_id in (e.source_evidence_id, e.target_evidence_id)
                    )
                ]
                out.sort(key=lambda e: (e.created_at, e.edge_id))
                return out
        clauses = ["tenant_id=%s"]
        params: list[Any] = [tenant_id]
        if claim_key is not None:
            clauses.append("claim_key=%s")
            params.append(claim_key)
        if evidence_id is not None:
            clauses.append("(source_evidence_id=%s OR target_evidence_id=%s)")
            params.extend([evidence_id, evidence_id])
        sql = f"SELECT * FROM agent.canonical_evidence_claim_edges WHERE {' AND '.join(clauses)} ORDER BY created_at ASC, edge_id ASC"
        with self._pg(tenant_id) as c:
            return [EvidenceClaimEdgeV1.from_row(r) for r in c.execute(sql, params).fetchall()]

    # --------------------------------------------------------- contradictions
    def detect_contradictions(
        self,
        tenant_id: str,
        *,
        claim_key: str | None = None,
        source_artifact_id: str | None = None,
        owner_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Detect explicit refutations and normalized value conflicts among active evidence records."""
        if claim_key is not None:
            items = self.query_evidence_by_claim(tenant_id, claim_key, include_revoked=False)
        elif source_artifact_id is not None:
            items = self.query_evidence_by_artifact(tenant_id, source_artifact_id, include_revoked=False)
        else:
            items = self._list_all_evidence(tenant_id, include_revoked=False)

        active = [
            e for e in items
            if e.verification_status not in {"revoked", "superseded"}
            and (owner_id is None or e.owner_id == owner_id)
        ]
        active_by_id = {e.evidence_id: e for e in active}
        by_claim: dict[str, list[CanonicalEvidenceV1]] = {}
        for ev in active:
            by_claim.setdefault(ev.claim_key, []).append(ev)

        edges = self.list_claim_edges(tenant_id, claim_key=claim_key)
        contradictions: list[dict[str, Any]] = []

        for ckey, group in sorted(by_claim.items()):
            group_ids = {e.evidence_id for e in group}
            refute_edges = [
                ed
                for ed in edges
                if ed.relation == "refutes"
                and ed.claim_key == ckey
                and ed.source_evidence_id in active_by_id
                and ed.target_evidence_id in active_by_id
            ]
            support_edges = [
                ed
                for ed in edges
                if ed.relation in {"supports", "corroborates"}
                and ed.claim_key == ckey
                and ed.source_evidence_id in active_by_id
                and ed.target_evidence_id in active_by_id
            ]
            if refute_edges:
                involved = sorted(
                    {ed.source_evidence_id for ed in refute_edges} | {ed.target_evidence_id for ed in refute_edges}
                )
                contradictions.append(
                    {
                        "claimKey": ckey,
                        "kind": "explicit_refutation",
                        "evidenceIds": involved,
                        "refutingIds": sorted({ed.source_evidence_id for ed in refute_edges}),
                        "refutedIds": sorted({ed.target_evidence_id for ed in refute_edges}),
                        "supportingIds": sorted({ed.source_evidence_id for ed in support_edges}),
                        "edges": [ed.to_dict() for ed in refute_edges],
                    }
                )

            distinct_values: dict[str, list[str]] = {}
            for ev in group:
                if not ev.normalized_value_json:
                    continue
                canonical_val = json.dumps(dict(ev.normalized_value_json), sort_keys=True, ensure_ascii=False)
                distinct_values.setdefault(canonical_val, []).append(ev.evidence_id)
            if len(distinct_values) > 1:
                contradictions.append(
                    {
                        "claimKey": ckey,
                        "kind": "value_conflict",
                        "evidenceIds": sorted(group_ids),
                        "distinctValues": [json.loads(v) for v in sorted(distinct_values)],
                        "evidenceByValue": {k: sorted(v) for k, v in sorted(distinct_values.items())},
                        "supportingIds": sorted({ed.source_evidence_id for ed in support_edges}),
                        "refutingIds": sorted({ed.source_evidence_id for ed in refute_edges}),
                    }
                )

        return contradictions

    def _list_all_evidence(self, tenant_id: str, *, include_revoked: bool = False) -> list[CanonicalEvidenceV1]:
        if not self.is_postgres:
            with self._lock:
                out = [
                    e
                    for (t, _), e in self._evidence.items()
                    if t == tenant_id and (include_revoked or e.verification_status != "revoked")
                ]
                out.sort(key=lambda e: (e.created_at, e.evidence_id))
                return out
        clause = "tenant_id=%s" if include_revoked else "tenant_id=%s AND verification_status <> 'revoked'"
        with self._pg(tenant_id) as c:
            rows = c.execute(
                f"SELECT * FROM agent.canonical_evidence WHERE {clause} ORDER BY created_at ASC, evidence_id ASC",
                (tenant_id,),
            ).fetchall()
            return [CanonicalEvidenceV1.from_row(r) for r in rows]

    # ------------------------------------------------------------ revocation
    def revoke_evidence(
        self,
        tenant_id: str,
        *,
        evidence_id: str | None = None,
        source_artifact_id: str | None = None,
        reason: str = "owner_revoked",
    ) -> int:
        if evidence_id is None and source_artifact_id is None:
            raise ValueError("revoke_evidence requires evidence_id or source_artifact_id")
        now = _utc_now()
        if not self.is_postgres:
            with self._lock:
                count = 0
                for key, ev in list(self._evidence.items()):
                    if key[0] != tenant_id:
                        continue
                    if evidence_id is not None and ev.evidence_id != evidence_id:
                        continue
                    if source_artifact_id is not None and ev.source_artifact_id != source_artifact_id:
                        continue
                    if ev.verification_status != "revoked":
                        self._evidence[key] = replace(
                            ev,
                            verification_status="revoked",
                            revoked_at=now,
                            revocation_reason=reason,
                        )
                        count += 1
                if source_artifact_id is not None:
                    for okey, obs in list(self._observations.items()):
                        if okey[0] == tenant_id and obs.source_artifact_id == source_artifact_id and obs.revoked_at is None:
                            self._observations[okey] = replace(obs, revoked_at=now, revocation_reason=reason)
                return count
        with self._pg(tenant_id) as c:
            clauses = ["tenant_id=%s", "verification_status <> 'revoked'"]
            params: list[Any] = [now, reason, tenant_id]
            if evidence_id is not None:
                clauses.append("evidence_id=%s")
                params.append(evidence_id)
            if source_artifact_id is not None:
                clauses.append("source_artifact_id=%s")
                params.append(source_artifact_id)
            cur = c.execute(
                f"UPDATE agent.canonical_evidence SET verification_status='revoked', revoked_at=%s, revocation_reason=%s WHERE {' AND '.join(clauses)}",
                params,
            )
            if source_artifact_id is not None:
                c.execute(
                    "UPDATE agent.canonical_observations SET revoked_at=%s, revocation_reason=%s"
                    " WHERE tenant_id=%s AND source_artifact_id=%s AND revoked_at IS NULL",
                    (now, reason, tenant_id, source_artifact_id),
                )
            return int(cur.rowcount or 0)

    # ---------------------------------------------- CAMP-A / CAMP-D adapters
    def export_for_verifier(
        self,
        tenant_id: str,
        *,
        source_artifact_id: str | None = None,
        claim_key: str | None = None,
        owner_id: str | None = None,
    ) -> dict[str, Any]:
        """Export active canonical evidence + observation provenance for CAMP-A ResultVerifier."""
        if claim_key is not None:
            evidence_list = self.query_evidence_by_claim(tenant_id, claim_key, owner_id=owner_id, include_revoked=False)
        elif source_artifact_id is not None:
            evidence_list = self.query_evidence_by_artifact(
                tenant_id, source_artifact_id, owner_id=owner_id, include_revoked=False
            )
        else:
            evidence_list = [
                e
                for e in self._list_all_evidence(tenant_id, include_revoked=False)
                if owner_id is None or e.owner_id == owner_id
            ]

        active = [e for e in evidence_list if e.verification_status not in {"revoked", "superseded"}]
        records: list[dict[str, Any]] = []
        counts = {"verified": 0, "unverified": 0, "low_confidence": 0}
        for ev in active:
            if ev.verification_status in counts:
                counts[ev.verification_status] += 1
            obs = self.get_observation(tenant_id, ev.observation_id)
            records.append(
                {
                    "evidenceId": ev.evidence_id,
                    "observationId": ev.observation_id,
                    "sourceArtifactId": ev.source_artifact_id,
                    "claimKey": ev.claim_key,
                    "claimSummary": ev.claim_summary,
                    "normalizedValue": dict(ev.normalized_value_json),
                    "verificationStatus": ev.verification_status,
                    "confidence": float(ev.confidence),
                    "observedAt": ev.observed_at,
                    "provenance": dict(ev.provenance_json),
                    "observation": {
                        "observationType": obs.observation_type,
                        "sourceArtifactKind": obs.source_artifact_kind,
                        "contentHash": obs.content_hash,
                        "parserVersion": obs.parser_version,
                        "locator": dict(obs.locator_json),
                        "qualityFlags": list(obs.quality_flags_json),
                    }
                    if obs is not None
                    else None,
                }
            )

        contradictions = self.detect_contradictions(
            tenant_id,
            claim_key=claim_key,
            source_artifact_id=source_artifact_id,
            owner_id=owner_id,
        )
        return {
            "schema": "canonical.evidence.verifier_export/1",
            "tenantId": tenant_id,
            "sourceArtifactId": source_artifact_id,
            "claimKey": claim_key,
            "counts": {
                "total": len(records),
                "verified": counts["verified"],
                "unverified": counts["unverified"],
                "lowConfidence": counts["low_confidence"],
                "contradictions": len(contradictions),
            },
            "evidence": records,
            "contradictions": contradictions,
        }

    def ingest_external_observation(
        self,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        *,
        source_artifact_id: str,
        source_artifact_kind: str = "web_extraction",
        content_hash: str,
        parser_version: str,
        observation_type: str,
        payload: Mapping[str, Any],
        locator: Mapping[str, Any] | None = None,
        confidence: float = 0.5,
        quality_flags: Sequence[str] = (),
        provenance: Mapping[str, Any] | None = None,
        claim_key: str | None = None,
        claim_summary: str = "",
        normalized_value: Mapping[str, Any] | None = None,
        verification_status: str = "unverified",
        fetched_at: str | None = None,
        published_at: str | None = None,
        valid_until: str | None = None,
        retention_until: str | None = None,
        access_authority: str = "owner_private",
        observation_id: str | None = None,
        evidence_id: str | None = None,
    ) -> tuple[CanonicalObservationV1, CanonicalEvidenceV1 | None]:
        """Ingestion entry point for CAMP-D Extraction Sink and external artifact producers."""
        now = _utc_now()
        obs = CanonicalObservationV1(
            observation_id=observation_id or _new_id("obs"),
            tenant_id=tenant_id,
            owner_id=owner_id,
            workspace_id=workspace_id,
            source_artifact_id=source_artifact_id,
            source_artifact_kind=source_artifact_kind,
            content_hash=content_hash,
            parser_version=parser_version,
            observation_type=observation_type,
            payload_json=dict(payload),
            locator_json=dict(locator or {}),
            confidence=confidence,
            quality_flags_json=tuple(str(f) for f in quality_flags),
            provenance_json=dict(provenance or {}),
            observed_at=now,
            fetched_at=fetched_at,
            published_at=published_at,
            valid_until=valid_until,
            retention_until=retention_until,
            access_authority=access_authority,
            created_at=now,
        )
        saved_obs = self.record_observation(obs)
        if not claim_key:
            return saved_obs, None
        ev = CanonicalEvidenceV1(
            evidence_id=evidence_id or _new_id("evd"),
            tenant_id=tenant_id,
            owner_id=owner_id,
            workspace_id=workspace_id,
            observation_id=saved_obs.observation_id,
            source_artifact_id=source_artifact_id,
            claim_key=claim_key,
            claim_summary=claim_summary,
            normalized_value_json=dict(normalized_value or {}),
            verification_status=verification_status,
            confidence=confidence,
            provenance_json=dict(provenance or {}),
            observed_at=now,
            valid_until=valid_until,
            retention_until=retention_until,
            access_authority=access_authority,
            created_at=now,
        )
        saved_ev = self.record_evidence(ev)
        return saved_obs, saved_ev


__all__ = [
    "CLAIM_RELATIONS",
    "OBSERVATION_TYPES",
    "SOURCE_ARTIFACT_KINDS",
    "VERIFICATION_STATUSES",
    "CanonicalEvidenceStore",
    "CanonicalEvidenceV1",
    "CanonicalObservationV1",
    "EvidenceClaimEdgeV1",
]
