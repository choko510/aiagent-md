"""CAMP-K Phase K2 Backend Privacy Engine (SPEC-GAP-0105, R9–R12).

Implements:
- R9:  Authoritative Privacy Data Inventory (`PRIVACY_DATA_INVENTORY`)
- R10: Tenant-isolated, secret-scrubbed DSAR Streaming Export (`create_dsar_export`)
- R11: Durable Two-Step Multi-Store Erasure with Legal Hold enforcement (`preview_erasure`, `confirm_erasure`)
- R12: Legal Hold lifecycle, Retention Policies, and Bounded Global Retention GC (`run_retention_gc`)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import uuid
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import psycopg
from aiagent_domain import uuid7
from aiagent_domain.canonical import sha256_bytes

from . import metrics
from .db import Database, Row
from .resources import ResourceExhaustedError, ResourceGovernor

SubjectType = Literal["user", "workspace", "tenant"]
PrivacyJobKind = Literal["dsar_export", "erasure", "retention_gc"]
PrivacyJobStatus = Literal[
    "previewed",
    "queued",
    "running",
    "completed",
    "blocked_legal_hold",
    "failed",
]
RetentionCategory = Literal[
    "messages",
    "runs",
    "domain_events",
    "artifacts",
    "memories",
    "audit_logs",
    "privacy_jobs",
]
ErasureMode = Literal["delete", "tombstone", "retain_redacted", "none"]
StorageKind = Literal["postgres", "blob_store", "tombstone_log", "audit_log"]

VALID_SUBJECT_TYPES: frozenset[str] = frozenset({"user", "workspace", "tenant"})
VALID_JOB_KINDS: frozenset[str] = frozenset({"dsar_export", "erasure", "retention_gc"})
VALID_JOB_STATUSES: frozenset[str] = frozenset(
    {"previewed", "queued", "running", "completed", "blocked_legal_hold", "failed"}
)
VALID_RETENTION_CATEGORIES: frozenset[str] = frozenset(
    {"messages", "runs", "domain_events", "artifacts", "memories", "audit_logs", "privacy_jobs"}
)

MAX_RETENTION_DAYS = 3650
MIN_RETENTION_DAYS = 1
MAX_GC_BATCH_LIMIT = 10_000
DEFAULT_GC_BATCH_LIMIT = 500
_STREAM_FETCH_SIZE = 200
_REDACTED = "[REDACTED]"


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class PrivacyError(Exception):
    """Base error raised by the Privacy Engine."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        http_status: int = 400,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.detail = detail or {}


class PrivacyValidationError(PrivacyError):
    """Input validation or confirmation token verification error."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        http_status: int = 400,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, http_status=http_status, detail=detail)


class PrivacyNotFoundError(PrivacyError):
    """Requested privacy record was not found in the caller's tenant."""

    def __init__(self, code: str, message: str, *, detail: dict[str, Any] | None = None) -> None:
        super().__init__(code, message, http_status=404, detail=detail)


class PrivacyConflictError(PrivacyError):
    """State conflict on a privacy job or legal hold."""

    def __init__(self, code: str, message: str, *, detail: dict[str, Any] | None = None) -> None:
        super().__init__(code, message, http_status=409, detail=detail)


class PrivacyLegalHoldBlockedError(PrivacyConflictError):
    """Operation blocked by an active legal hold."""

    def __init__(self, message: str, *, holds: list[dict[str, Any]]) -> None:
        super().__init__(
            "LEGAL_HOLD_ACTIVE",
            message,
            detail={"activeLegalHolds": holds},
        )
        self.holds = holds


# ---------------------------------------------------------------------------
# R9 — Privacy Data Inventory
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PrivacyStoreDescriptor:
    """Authoritative descriptor for a personal-data-bearing store."""

    store_id: str
    storage_kind: StorageKind
    location: str
    category: str
    retention_class: str
    exportable: bool
    erasable: bool
    erasure_mode: ErasureMode
    secret_redaction_rule: str
    description: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


PRIVACY_DATA_INVENTORY: tuple[PrivacyStoreDescriptor, ...] = (
    PrivacyStoreDescriptor(
        store_id="pg_workspaces",
        storage_kind="postgres",
        location="agent.workspaces",
        category="identity",
        retention_class="identity_metadata",
        exportable=True,
        erasable=False,
        erasure_mode="none",
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Tenant-scoped workspace ownership records.",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_ui_messages",
        storage_kind="postgres",
        location="agent.ui_messages",
        category="messages",
        retention_class="user_content",
        exportable=True,
        erasable=True,
        erasure_mode="delete",
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="User and assistant chat messages stored in UI spaces and threads.",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_ui_notes",
        storage_kind="postgres",
        location="agent.ui_notes",
        category="messages",
        retention_class="user_content",
        exportable=True,
        erasable=True,
        erasure_mode="delete",
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="User-authored notes scoped to personal chats, spaces, channels, or threads.",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_tasks",
        storage_kind="postgres",
        location="agent.tasks",
        category="runs",
        retention_class="execution_metadata",
        exportable=True,
        erasable=False,
        erasure_mode="retain_redacted",
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Task lifecycle records owned by a user within a workspace.",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_task_goal_revisions",
        storage_kind="postgres",
        location="agent.task_goal_revisions",
        category="runs",
        retention_class="append_only_execution",
        exportable=True,
        erasable=False,
        erasure_mode="retain_redacted",
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Append-only task goal prompt revisions.",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_runs",
        storage_kind="postgres",
        location="agent.runs",
        category="runs",
        retention_class="execution_trace",
        exportable=True,
        erasable=False,
        erasure_mode="retain_redacted",
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Execution run state, usage counters, and terminal results.",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_domain_events",
        storage_kind="postgres",
        location="agent.domain_events",
        category="domain_events",
        retention_class="append_only_event",
        exportable=True,
        erasable=False,
        erasure_mode="retain_redacted",
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Append-only domain event stream scoped to tenant and owner.",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_web_extraction_artifacts",
        storage_kind="postgres",
        location="agent.web_extraction_artifacts",
        category="artifacts",
        retention_class="extracted_content",
        exportable=True,
        erasable=True,
        erasure_mode="delete",
        secret_redaction_rule="omit_raw_bytes_and_scrub_urls",  # noqa: S106
        description="Fetched web extraction snapshots owned by the subject.",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_generated_artifacts",
        storage_kind="postgres",
        location="agent.generated_artifacts",
        category="artifacts",
        retention_class="generated_artifact",
        exportable=True,
        erasable=True,
        erasure_mode="tombstone",
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Generated document and media artifact metadata (revoked on erasure).",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_mmi_artifacts",
        storage_kind="postgres",
        location="agent.mmi_artifacts",
        category="artifacts",
        retention_class="uploaded_artifact",
        exportable=True,
        erasable=True,
        erasure_mode="tombstone",
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Multimodal user upload artifact metadata (revoked on erasure).",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_memory_records",
        storage_kind="postgres",
        location="agent.memory_records",
        category="memories",
        retention_class="memory_durable",
        exportable=True,
        erasable=True,
        erasure_mode="tombstone",
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Durable user memory records (tombstoned via revocation revision).",
    ),
    PrivacyStoreDescriptor(
        store_id="blob_store_artifacts",
        storage_kind="blob_store",
        location="blob_root/<tenant_id>/<subject_id>/*",
        category="artifacts",
        retention_class="binary_blob",
        exportable=False,
        erasable=True,
        erasure_mode="delete",
        secret_redaction_rule="exclude_binary_payloads_from_dsar_json",  # noqa: S106
        description="Filesystem blob directories for uploaded and generated artifacts.",
    ),
    PrivacyStoreDescriptor(
        store_id="memory_tombstone_log",
        storage_kind="tombstone_log",
        location="AIAGENT_MEMORY_TOMBSTONE_LOG",
        category="memories",
        retention_class="compliance_tombstone",
        exportable=False,
        erasable=False,
        erasure_mode="none",
        secret_redaction_rule="hmac_sealed_id_only",  # noqa: S106
        description="Append-only HMAC-sealed external memory tombstone log for restore reconciliation.",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_audit_records",
        storage_kind="audit_log",
        location="agent.audit_records",
        category="audit_logs",
        retention_class="compliance_audit",
        exportable=True,
        erasable=False,
        erasure_mode="retain_redacted",
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Security and administrative audit log entries (redacted on export, retained for compliance).",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_privacy_jobs",
        storage_kind="postgres",
        location="agent.privacy_jobs",
        category="privacy_jobs",
        retention_class="privacy_lifecycle",
        exportable=True,
        erasable=False,
        erasure_mode="none",
        secret_redaction_rule="strip_confirm_token_sha256",  # noqa: S106
        description="Durable DSAR export, erasure, and retention GC job receipts.",
    ),
)


def get_privacy_inventory() -> list[dict[str, Any]]:
    """Return the authoritative Privacy Data Inventory as JSON-serializable dicts."""
    return [entry.to_dict() for entry in PRIVACY_DATA_INVENTORY]


# ---------------------------------------------------------------------------
# Secret Scrubbing
# ---------------------------------------------------------------------------

_SENSITIVE_KEY_SUBSTRINGS: tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "authorization",
    "cookie",
    "credential",
    "bearer",
    "jwt",
    "session_key",
    "hmac",
    "passphrase",
    "csrf",
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    # PEM private keys
    re.compile(
        r"-----BEGIN [A-Z0-9 ]+ PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]+ PRIVATE KEY-----"
    ),
    # Platform API tokens
    re.compile(r"\baiag_[A-Za-z0-9_\-]{12,}\b"),
    # OpenAI / Anthropic / Stripe / Slack / GitHub style keys
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    # JWTs
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),
    # Bearer headers embedded in text
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{12,}"),
    # Database URLs with embedded passwords
    re.compile(r"(?i)(postgres(?:ql)?://[^/\s:@]+:)([^/\s@]+)(@)"),
    # Inline key=value / key: value secrets
    re.compile(
        r"(?i)(\b(?:password|passwd|api[_-]?key|secret|access[_-]?token|refresh[_-]?token|auth[_-]?token|client[_-]?secret)\s*[:=]\s*[\"']?)([^\s\"',;}{]+)([\"']?)"
    ),
)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(sub in lowered for sub in _SENSITIVE_KEY_SUBSTRINGS)


def _scrub_string(value: str) -> str:
    out = value
    for idx, pattern in enumerate(_SECRET_PATTERNS):
        if idx == 8:
            # postgres://user:PASS@ -> postgres://user:[REDACTED]@
            out = pattern.sub(rf"\1{_REDACTED}\3", out)
        elif idx == 9:
            # key=value -> key=[REDACTED]
            out = pattern.sub(rf"\1{_REDACTED}\3", out)
        else:
            out = pattern.sub(_REDACTED, out)
    return out


def _scrub_secrets(obj: Any) -> Any:
    """Recursively scrub secrets, tokens, API keys, and password hashes from any structure."""
    if obj is None or isinstance(obj, bool | int | float):
        return obj
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, uuid.UUID):
        return str(obj)
    if isinstance(obj, bytes | bytearray | memoryview):
        return _REDACTED
    if isinstance(obj, str):
        return _scrub_string(obj)
    if isinstance(obj, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            if _is_sensitive_key(key_str):
                cleaned[key_str] = _REDACTED
            else:
                cleaned[key_str] = _scrub_secrets(v)
        return cleaned
    if isinstance(obj, list | tuple | set):
        return [_scrub_secrets(item) for item in obj]
    return _scrub_string(str(obj))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)


def _validate_uuid(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PrivacyValidationError("INVALID_UUID", f"{field_name} must be a non-empty UUID string")
    try:
        parsed = uuid.UUID(value.strip())
    except ValueError as exc:
        raise PrivacyValidationError("INVALID_UUID", f"{field_name} must be a valid UUID") from exc
    return str(parsed)


def _validate_subject_type(subject_type: str) -> SubjectType:
    if subject_type not in VALID_SUBJECT_TYPES:
        raise PrivacyValidationError(
            "INVALID_SUBJECT_TYPE",
            f"subject_type must be one of {sorted(VALID_SUBJECT_TYPES)}",
        )
    return subject_type  # type: ignore[return-value]


def _validate_retention_category(category: str) -> RetentionCategory:
    if category not in VALID_RETENTION_CATEGORIES:
        raise PrivacyValidationError(
            "INVALID_DATA_CATEGORY",
            f"data_category must be one of {sorted(VALID_RETENTION_CATEGORIES)}",
        )
    return category  # type: ignore[return-value]


def _iso(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.isoformat()
    return str(val)


def _serialize_hold(row: Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "tenantId": str(row["tenant_id"]),
        "subjectType": str(row["subject_type"]),
        "subjectId": str(row["subject_id"]),
        "reason": str(row["reason"]),
        "placedBy": str(row["placed_by"]),
        "placedAt": _iso(row["placed_at"]),
        "releasedAt": _iso(row.get("released_at")),
        "releasedBy": str(row["released_by"]) if row.get("released_by") is not None else None,
        "active": row.get("released_at") is None,
        "metadata": dict(row.get("metadata_json") or {}),
    }


def _serialize_policy(row: Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "tenantId": str(row["tenant_id"]),
        "dataCategory": str(row["data_category"]),
        "retentionDays": int(row["retention_days"]),
        "enabled": bool(row["enabled"]),
        "updatedBy": str(row["updated_by"]),
        "updatedAt": _iso(row["updated_at"]),
    }


def _serialize_job(row: Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "tenantId": str(row["tenant_id"]),
        "kind": str(row["kind"]),
        "subjectType": str(row["subject_type"]),
        "subjectId": str(row["subject_id"]),
        "status": str(row["status"]),
        "preview": dict(row.get("preview_json") or {}),
        "receipt": dict(row.get("receipt_json") or {}),
        "errorCode": row.get("error_code"),
        "createdBy": str(row["created_by"]),
        "createdAt": _iso(row["created_at"]),
        "startedAt": _iso(row.get("started_at")),
        "completedAt": _iso(row.get("completed_at")),
    }


def _iter_cursor(
    conn: psycopg.Connection[Row],
    sql: str,
    params: tuple[Any, ...],
    *,
    fetch_size: int = _STREAM_FETCH_SIZE,
) -> Iterator[Row]:
    """Stream rows in bounded batches from PostgreSQL."""
    with conn.cursor() as cur:
        cur.execute(sql, params)
        while True:
            batch = cur.fetchmany(fetch_size)
            if not batch:
                break
            yield from batch


def _discover_subject_blobs(
    blob_root: Path | None,
    tenant_id: str,
    subject_type: SubjectType,
    subject_id: str,
    storage_keys: Iterable[str] = (),
) -> list[Path]:
    """Discover files under `blob_root` belonging to `(tenant_id, subject_id)` safely."""
    if blob_root is None:
        return []
    resolved_root = blob_root.resolve()
    if not resolved_root.exists() or not resolved_root.is_dir():
        return []

    matched: dict[Path, Path] = {}

    def _add_if_safe(candidate: Path) -> None:
        try:
            resolved = candidate.resolve()
            resolved.relative_to(resolved_root)
        except (OSError, ValueError):
            return
        if resolved.is_file():
            matched[resolved] = resolved

    # 1. Explicit storage keys referenced by PG artifact rows
    for key in storage_keys:
        if not key or ".." in key or key.startswith("/"):
            continue
        _add_if_safe(resolved_root / key)

    # 2. Tenant-scoped directory convention: <blob_root>/<tenant_id>/...
    tenant_dir = resolved_root / tenant_id
    if tenant_dir.exists() and tenant_dir.is_dir():
        if subject_type == "tenant" and subject_id == tenant_id:
            for p in tenant_dir.rglob("*"):
                _add_if_safe(p)
        else:
            # Direct subject directory: <blob_root>/<tenant_id>/<subject_id>/**
            subject_dir = tenant_dir / subject_id
            if subject_dir.exists() and subject_dir.is_dir():
                for p in subject_dir.rglob("*"):
                    _add_if_safe(p)
            # Files inside <blob_root>/<tenant_id> whose path contains subject_id
            for p in tenant_dir.rglob("*"):
                if p.is_file() and subject_id in p.relative_to(tenant_dir).as_posix():
                    _add_if_safe(p)

    return sorted(matched.values())


# ---------------------------------------------------------------------------
# PrivacyService
# ---------------------------------------------------------------------------


class PrivacyService:
    """Tenant-isolated Privacy Lifecycle service (R9–R12)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    # ------------------------------------------------------------------
    # Internal helpers (always executed inside db.tx(tenant=tenant_id))
    # ------------------------------------------------------------------

    def _resolve_owner_user_ids(
        self,
        conn: psycopg.Connection[Row],
        tenant_id: str,
        subject_type: SubjectType,
        subject_id: str,
    ) -> list[str]:
        if subject_type == "user":
            return [subject_id]
        if subject_type == "workspace":
            rows = conn.execute(
                "SELECT DISTINCT owner_user_id FROM agent.workspaces WHERE tenant_id = %s AND id = %s",
                (tenant_id, subject_id),
            ).fetchall()
            return [str(r["owner_user_id"]) for r in rows]
        rows = conn.execute(
            "SELECT DISTINCT user_id FROM agent.tenant_memberships WHERE tenant_id = %s ORDER BY user_id",
            (tenant_id,),
        ).fetchall()
        return [str(r["user_id"]) for r in rows]

    def _find_active_legal_holds(
        self,
        conn: psycopg.Connection[Row],
        tenant_id: str,
        subject_type: SubjectType,
        subject_id: str,
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT id, tenant_id, subject_type, subject_id, reason, placed_by,
                   placed_at, released_at, released_by, metadata_json
            FROM agent.privacy_legal_holds
            WHERE tenant_id = %s
              AND released_at IS NULL
              AND (
                  (subject_type = 'tenant' AND subject_id = %s)
                  OR (subject_type = %s AND subject_id = %s)
                  OR (
                      %s = 'user'
                      AND subject_type = 'workspace'
                      AND subject_id IN (
                          SELECT id FROM agent.workspaces
                          WHERE tenant_id = %s AND owner_user_id = %s
                      )
                  )
              )
            ORDER BY placed_at ASC
            """,
            (tenant_id, tenant_id, subject_type, subject_id, subject_type, tenant_id, subject_id),
        ).fetchall()
        return [_serialize_hold(r) for r in rows]

    def _subject_predicate(
        self,
        subject_type: SubjectType,
        subject_id: str,
        *,
        user_col: str | None = "owner_user_id",
        workspace_col: str | None = "workspace_id",
    ) -> tuple[str, tuple[Any, ...]]:
        if subject_type == "user" and user_col is not None:
            return f" AND {user_col} = %s", (subject_id,)
        if subject_type == "workspace" and workspace_col is not None:
            return f" AND {workspace_col} = %s", (subject_id,)
        return "", ()

    def _list_subject_tasks(
        self,
        conn: psycopg.Connection[Row],
        tenant_id: str,
        subject_type: SubjectType,
        subject_id: str,
    ) -> list[Row]:
        pred, extra = self._subject_predicate(subject_type, subject_id)
        return conn.execute(
            f"SELECT id, owner_user_id, workspace_id FROM agent.tasks WHERE tenant_id = %s{pred} ORDER BY created_at ASC",
            (tenant_id, *extra),
        ).fetchall()

    # ------------------------------------------------------------------
    # R9 — Inventory
    # ------------------------------------------------------------------

    def get_inventory(self) -> list[dict[str, Any]]:
        """Return the authoritative Privacy Data Inventory."""
        return get_privacy_inventory()

    # ------------------------------------------------------------------
    # Jobs read API
    # ------------------------------------------------------------------

    def list_jobs(
        self,
        tenant_id: str,
        *,
        kind: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        tid = _validate_uuid(tenant_id, "tenant_id")
        if kind is not None and kind not in VALID_JOB_KINDS:
            raise PrivacyValidationError("INVALID_JOB_KIND", f"kind must be one of {sorted(VALID_JOB_KINDS)}")
        if status is not None and status not in VALID_JOB_STATUSES:
            raise PrivacyValidationError(
                "INVALID_JOB_STATUS", f"status must be one of {sorted(VALID_JOB_STATUSES)}"
            )
        eff_limit = max(1, min(int(limit), 200))
        clauses = ["tenant_id = %s"]
        params: list[Any] = [tid]
        if kind is not None:
            clauses.append("kind = %s")
            params.append(kind)
        if status is not None:
            clauses.append("status = %s")
            params.append(status)
        params.append(eff_limit)
        where = " AND ".join(clauses)
        with self._db.tx(tenant=tid) as conn:
            rows = conn.execute(
                f"""
                SELECT id, tenant_id, kind, subject_type, subject_id, status,
                       preview_json, receipt_json, error_code, created_by,
                       created_at, started_at, completed_at
                FROM agent.privacy_jobs
                WHERE {where}
                ORDER BY created_at DESC
                LIMIT %s
                """,
                tuple(params),
            ).fetchall()
        return [_serialize_job(r) for r in rows]

    def get_job(self, tenant_id: str, job_id: str) -> dict[str, Any]:
        tid = _validate_uuid(tenant_id, "tenant_id")
        jid = _validate_uuid(job_id, "job_id")
        with self._db.tx(tenant=tid) as conn:
            row = conn.execute(
                """
                SELECT id, tenant_id, kind, subject_type, subject_id, status,
                       preview_json, receipt_json, error_code, created_by,
                       created_at, started_at, completed_at
                FROM agent.privacy_jobs
                WHERE tenant_id = %s AND id = %s
                """,
                (tid, jid),
            ).fetchone()
        if row is None:
            raise PrivacyNotFoundError("PRIVACY_JOB_NOT_FOUND", f"Privacy job {jid} not found")
        return _serialize_job(row)

    # ------------------------------------------------------------------
    # R10 — DSAR Streaming Export
    # ------------------------------------------------------------------

    def create_dsar_export(
        self,
        tenant_id: str,
        subject_type: str,
        subject_id: str,
        actor_id: str,
    ) -> dict[str, Any]:
        """Stream tenant-scoped subject records, scrub secrets, persist durable receipt, and return bundle."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        stype = _validate_subject_type(subject_type)
        sid = _validate_uuid(subject_id, "subject_id")
        aid = _validate_uuid(actor_id, "actor_id")
        if stype == "tenant" and sid != tid:
            raise PrivacyValidationError(
                "TENANT_SUBJECT_MISMATCH",
                "For subject_type='tenant', subject_id must match caller tenant_id",
            )

        job_id = uuid7()
        exported_at = datetime.now(UTC)

        with self._db.tx(tenant=tid) as conn:
            conn.execute(
                """
                INSERT INTO agent.privacy_jobs (
                    id, tenant_id, kind, subject_type, subject_id, status,
                    preview_json, receipt_json, created_by, started_at
                )
                VALUES (%s, %s, 'dsar_export', %s, %s, 'running', '{}'::jsonb, '{}'::jsonb, %s, now())
                """,
                (job_id, tid, stype, sid, aid),
            )

            records: dict[str, list[dict[str, Any]]] = {
                "workspaces": [],
                "tasks": [],
                "task_goal_revisions": [],
                "runs": [],
                "messages": [],
                "notes": [],
                "domain_events": [],
                "web_extraction_artifacts": [],
                "generated_artifacts": [],
                "mmi_artifacts": [],
                "memory_records": [],
                "audit_records": [],
                "legal_holds": [],
                "privacy_jobs": [],
            }

            # 1. Workspaces
            ws_pred, ws_extra = self._subject_predicate(
                stype, sid, user_col="owner_user_id", workspace_col="id"
            )
            for row in _iter_cursor(
                conn,
                f"SELECT tenant_id, id, owner_user_id, created_at, disabled_at FROM agent.workspaces WHERE tenant_id = %s{ws_pred} ORDER BY created_at ASC",
                (tid, *ws_extra),
            ):
                records["workspaces"].append(_scrub_secrets(dict(row)))

            # 2. Tasks
            task_pred, task_extra = self._subject_predicate(stype, sid)
            task_rows: list[Row] = []
            for row in _iter_cursor(
                conn,
                f"""
                SELECT tenant_id, id, owner_user_id, workspace_id, profile_code,
                       goal_revision, status_code, created_at, updated_at
                FROM agent.tasks
                WHERE tenant_id = %s{task_pred}
                ORDER BY created_at ASC
                """,
                (tid, *task_extra),
            ):
                task_rows.append(row)
                records["tasks"].append(_scrub_secrets(dict(row)))

            task_ids = [str(r["id"]) for r in task_rows]

            # 3. Task goal revisions & Runs (linked to subject's tasks)
            if task_ids:
                for row in _iter_cursor(
                    conn,
                    """
                    SELECT tenant_id, task_id, revision, goal_text, goal_sha256,
                           created_by_user_id, created_at
                    FROM agent.task_goal_revisions
                    WHERE tenant_id = %s AND task_id = ANY(%s::uuid[])
                    ORDER BY created_at ASC, revision ASC
                    """,
                    (tid, task_ids),
                ):
                    records["task_goal_revisions"].append(_scrub_secrets(dict(row)))

                for row in _iter_cursor(
                    conn,
                    """
                    SELECT tenant_id, id, task_id, attempt_no, status_code,
                           tokens_used, model_calls, result_text, error_code,
                           started_at, ended_at, created_at, updated_at
                    FROM agent.runs
                    WHERE tenant_id = %s AND task_id = ANY(%s::uuid[])
                    ORDER BY created_at ASC
                    """,
                    (tid, task_ids),
                ):
                    records["runs"].append(_scrub_secrets(dict(row)))

            # 4. UI Messages & UI Notes (RLS requires aiagent.owner_user_id)
            owner_ids = self._resolve_owner_user_ids(conn, tid, stype, sid)
            for oid in owner_ids:
                conn.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", (oid,))
                ws_filter = " AND workspace_id = %s" if stype == "workspace" else ""
                ws_args: tuple[Any, ...] = (sid,) if stype == "workspace" else ()
                for row in _iter_cursor(
                    conn,
                    f"""
                    SELECT id, space_id, channel_id, thread_id, tenant_id,
                           owner_user_id, workspace_id, role, content, task_id,
                           run_id, created_at
                    FROM agent.ui_messages
                    WHERE tenant_id = %s AND owner_user_id = %s{ws_filter}
                    ORDER BY created_at ASC
                    """,
                    (tid, oid, *ws_args),
                ):
                    records["messages"].append(_scrub_secrets(dict(row)))

                for row in _iter_cursor(
                    conn,
                    f"""
                    SELECT id, tenant_id, owner_user_id, workspace_id, scope_kind,
                           scope_id, title, body, share_scope, created_at, updated_at
                    FROM agent.ui_notes
                    WHERE tenant_id = %s AND owner_user_id = %s{ws_filter}
                    ORDER BY created_at ASC
                    """,
                    (tid, oid, *ws_args),
                ):
                    records["notes"].append(_scrub_secrets(dict(row)))

            # 5. Domain events
            if stype == "user":
                ev_sql = """
                    SELECT tenant_id, id, aggregate_type, aggregate_id, event_kind,
                           payload_json, actor_json, audience_code, owner_user_id,
                           task_id, run_id, occurred_at, committed_at
                    FROM agent.domain_events
                    WHERE tenant_id = %s AND owner_user_id = %s
                    ORDER BY delivery_offset ASC
                """
                ev_params: tuple[Any, ...] = (tid, sid)
            elif stype == "workspace":
                if task_ids:
                    ev_sql = """
                        SELECT tenant_id, id, aggregate_type, aggregate_id, event_kind,
                               payload_json, actor_json, audience_code, owner_user_id,
                               task_id, run_id, occurred_at, committed_at
                        FROM agent.domain_events
                        WHERE tenant_id = %s AND task_id = ANY(%s::uuid[])
                        ORDER BY delivery_offset ASC
                    """
                    ev_params = (tid, task_ids)
                else:
                    ev_sql = ""
                    ev_params = ()
            else:
                ev_sql = """
                    SELECT tenant_id, id, aggregate_type, aggregate_id, event_kind,
                           payload_json, actor_json, audience_code, owner_user_id,
                           task_id, run_id, occurred_at, committed_at
                    FROM agent.domain_events
                    WHERE tenant_id = %s
                    ORDER BY delivery_offset ASC
                """
                ev_params = (tid,)

            if ev_sql:
                for row in _iter_cursor(conn, ev_sql, ev_params):
                    records["domain_events"].append(_scrub_secrets(dict(row)))

            # 6. Web extraction, generated, and MMI artifacts
            art_pred, art_extra = self._subject_predicate(stype, sid)
            for row in _iter_cursor(
                conn,
                f"""
                SELECT tenant_id, id, owner_user_id, workspace_id, provenance_kind,
                       source_kind, base_url, status_code, content_type,
                       source_digest, byte_length, fetched_at, created_at
                FROM agent.web_extraction_artifacts
                WHERE tenant_id = %s{art_pred}
                ORDER BY created_at ASC
                """,
                (tid, *art_extra),
            ):
                records["web_extraction_artifacts"].append(_scrub_secrets(dict(row)))

            for row in _iter_cursor(
                conn,
                f"""
                SELECT tenant_id, id, owner_user_id, workspace_id, task_id, run_id,
                       format, mime_type, file_name, byte_length, content_sha256,
                       status, created_at, expires_at, revoked_at
                FROM agent.generated_artifacts
                WHERE tenant_id = %s{art_pred}
                ORDER BY created_at ASC
                """,
                (tid, *art_extra),
            ):
                records["generated_artifacts"].append(_scrub_secrets(dict(row)))

            for row in _iter_cursor(
                conn,
                f"""
                SELECT tenant_id, id, owner_user_id, workspace_id, original_filename,
                       declared_media_type, detected_format, content_sha256,
                       byte_length, quarantine_state, created_at, expires_at, revoked_at
                FROM agent.mmi_artifacts
                WHERE tenant_id = %s{art_pred}
                ORDER BY created_at ASC
                """,
                (tid, *art_extra),
            ):
                records["mmi_artifacts"].append(_scrub_secrets(dict(row)))

            # 7. Memory records (RLS requires memory_tenant, memory_owner, memory_task)
            for trow in task_rows:
                t_id = str(trow["id"])
                o_id = str(trow["owner_user_id"])
                conn.execute("SELECT set_config('aiagent.memory_tenant', %s, true)", (tid,))
                conn.execute("SELECT set_config('aiagent.memory_owner', %s, true)", (o_id,))
                conn.execute("SELECT set_config('aiagent.memory_task', %s, true)", (t_id,))
                for row in _iter_cursor(
                    conn,
                    """
                    SELECT tenant_id, owner_user_id, task_id, id, revision,
                           recipient, consent_basis, observed_at, expires_at,
                           revoked_at, created_at, updated_at
                    FROM agent.memory_records
                    WHERE tenant_id = %s AND owner_user_id = %s AND task_id = %s
                    ORDER BY created_at ASC
                    """,
                    (tid, o_id, t_id),
                ):
                    records["memory_records"].append(_scrub_secrets(dict(row)))

            # 8. Audit records
            if stype == "tenant":
                audit_sql = """
                    SELECT tenant_id, id, subject_ref, action_code, target_type,
                           target_ref, redacted_detail_json, recorded_at
                    FROM agent.audit_records
                    WHERE tenant_id = %s
                    ORDER BY recorded_at ASC
                """
                audit_params: tuple[Any, ...] = (tid,)
            else:
                audit_sql = """
                    SELECT tenant_id, id, subject_ref, action_code, target_type,
                           target_ref, redacted_detail_json, recorded_at
                    FROM agent.audit_records
                    WHERE tenant_id = %s AND (subject_ref = %s OR target_ref = %s)
                    ORDER BY recorded_at ASC
                """
                audit_params = (tid, sid, sid)
            for row in _iter_cursor(conn, audit_sql, audit_params):
                records["audit_records"].append(_scrub_secrets(dict(row)))

            # 9. Legal holds & prior privacy jobs for subject
            for row in _iter_cursor(
                conn,
                """
                SELECT id, tenant_id, subject_type, subject_id, reason, placed_by,
                       placed_at, released_at, released_by, metadata_json
                FROM agent.privacy_legal_holds
                WHERE tenant_id = %s AND (
                    (subject_type = %s AND subject_id = %s)
                    OR (subject_type = 'tenant' AND subject_id = %s)
                )
                ORDER BY placed_at ASC
                """,
                (tid, stype, sid, tid),
            ):
                records["legal_holds"].append(_scrub_secrets(_serialize_hold(row)))

            for row in _iter_cursor(
                conn,
                """
                SELECT id, tenant_id, kind, subject_type, subject_id, status,
                       preview_json, receipt_json, error_code, created_by,
                       created_at, started_at, completed_at
                FROM agent.privacy_jobs
                WHERE tenant_id = %s AND id <> %s
                  AND (subject_type = %s AND subject_id = %s)
                ORDER BY created_at ASC
                """,
                (tid, job_id, stype, sid),
            ):
                records["privacy_jobs"].append(_scrub_secrets(_serialize_job(row)))

            record_counts = {k: len(v) for k, v in records.items()}
            bundle: dict[str, Any] = {
                "exportVersion": "1.0",
                "jobId": job_id,
                "tenantId": tid,
                "subjectType": stype,
                "subjectId": sid,
                "generatedAt": exported_at.isoformat(),
                "recordCounts": record_counts,
                "records": records,
            }
            bundle_sha256 = sha256_bytes(_canonical_json(bundle).encode("utf-8"))
            receipt: dict[str, Any] = {
                "jobId": job_id,
                "kind": "dsar_export",
                "tenantId": tid,
                "subjectType": stype,
                "subjectId": sid,
                "actorId": aid,
                "recordCounts": record_counts,
                "totalRecords": sum(record_counts.values()),
                "bundleSha256": bundle_sha256,
                "exportedAt": exported_at.isoformat(),
            }

            updated = conn.execute(
                """
                UPDATE agent.privacy_jobs
                SET status = 'completed',
                    receipt_json = %s::jsonb,
                    completed_at = now()
                WHERE tenant_id = %s AND id = %s
                RETURNING id, tenant_id, kind, subject_type, subject_id, status,
                          preview_json, receipt_json, error_code, created_by,
                          created_at, started_at, completed_at
                """,
                (json.dumps(receipt), tid, job_id),
            ).fetchone()
            assert updated is not None
            job_dict = _serialize_job(updated)

        metrics.record_privacy_job("dsar_export", "completed")
        return {
            "jobId": job_id,
            "job": job_dict,
            "receipt": receipt,
            "bundle": bundle,
            "bundleSha256": bundle_sha256,
        }

    # ------------------------------------------------------------------
    # R11 — Durable Multi-Store Erasure (Two-Step Preview + Confirm)
    # ------------------------------------------------------------------

    def preview_erasure(
        self,
        tenant_id: str,
        subject_type: str,
        subject_id: str,
        actor_id: str,
        *,
        blob_root: Path | None = None,
    ) -> dict[str, Any]:
        """Preview multi-store erasure, checking active legal holds and issuing a single-use confirm token."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        stype = _validate_subject_type(subject_type)
        sid = _validate_uuid(subject_id, "subject_id")
        aid = _validate_uuid(actor_id, "actor_id")
        if stype == "tenant" and sid != tid:
            raise PrivacyValidationError(
                "TENANT_SUBJECT_MISMATCH",
                "For subject_type='tenant', subject_id must match caller tenant_id",
            )

        job_id = uuid7()
        with self._db.tx(tenant=tid) as conn:
            active_holds = self._find_active_legal_holds(conn, tid, stype, sid)

            counts: dict[str, int] = {
                "ui_messages": 0,
                "ui_notes": 0,
                "web_extraction_artifacts": 0,
                "generated_artifacts": 0,
                "mmi_artifacts": 0,
                "memory_records": 0,
            }
            storage_keys: list[str] = []

            # Count UI messages & notes (RLS requires aiagent.owner_user_id)
            owner_ids = self._resolve_owner_user_ids(conn, tid, stype, sid)
            ws_filter = " AND workspace_id = %s" if stype == "workspace" else ""
            ws_args: tuple[Any, ...] = (sid,) if stype == "workspace" else ()
            for oid in owner_ids:
                conn.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", (oid,))
                m_row = conn.execute(
                    f"SELECT count(*) AS cnt FROM agent.ui_messages WHERE tenant_id = %s AND owner_user_id = %s{ws_filter}",
                    (tid, oid, *ws_args),
                ).fetchone()
                counts["ui_messages"] += int(m_row["cnt"]) if m_row else 0

                n_row = conn.execute(
                    f"SELECT count(*) AS cnt FROM agent.ui_notes WHERE tenant_id = %s AND owner_user_id = %s{ws_filter}",
                    (tid, oid, *ws_args),
                ).fetchone()
                counts["ui_notes"] += int(n_row["cnt"]) if n_row else 0

            # Count artifacts
            art_pred, art_extra = self._subject_predicate(stype, sid)
            w_row = conn.execute(
                f"SELECT count(*) AS cnt FROM agent.web_extraction_artifacts WHERE tenant_id = %s{art_pred}",
                (tid, *art_extra),
            ).fetchone()
            counts["web_extraction_artifacts"] = int(w_row["cnt"]) if w_row else 0

            gen_rows = conn.execute(
                f"SELECT storage_key FROM agent.generated_artifacts WHERE tenant_id = %s AND revoked_at IS NULL{art_pred}",
                (tid, *art_extra),
            ).fetchall()
            counts["generated_artifacts"] = len(gen_rows)
            storage_keys.extend(str(r["storage_key"]) for r in gen_rows if r.get("storage_key"))

            mmi_rows = conn.execute(
                f"SELECT storage_key FROM agent.mmi_artifacts WHERE tenant_id = %s AND revoked_at IS NULL{art_pred}",
                (tid, *art_extra),
            ).fetchall()
            counts["mmi_artifacts"] = len(mmi_rows)
            storage_keys.extend(str(r["storage_key"]) for r in mmi_rows if r.get("storage_key"))

            # Count memory records
            task_rows = self._list_subject_tasks(conn, tid, stype, sid)
            for trow in task_rows:
                t_id = str(trow["id"])
                o_id = str(trow["owner_user_id"])
                conn.execute("SELECT set_config('aiagent.memory_tenant', %s, true)", (tid,))
                conn.execute("SELECT set_config('aiagent.memory_owner', %s, true)", (o_id,))
                conn.execute("SELECT set_config('aiagent.memory_task', %s, true)", (t_id,))
                mem_row = conn.execute(
                    """
                    SELECT count(*) AS cnt
                    FROM agent.memory_records
                    WHERE tenant_id = %s AND owner_user_id = %s AND task_id = %s AND revoked_at IS NULL
                    """,
                    (tid, o_id, t_id),
                ).fetchone()
                counts["memory_records"] += int(mem_row["cnt"]) if mem_row else 0

            blob_files = _discover_subject_blobs(blob_root, tid, stype, sid, storage_keys)
            blob_count = len(blob_files)
            preview: dict[str, Any] = {
                "subjectType": stype,
                "subjectId": sid,
                "matchingCounts": counts,
                "totalMatchingRows": sum(counts.values()),
                "matchingBlobCount": blob_count,
                "activeLegalHolds": active_holds,
            }

            if active_holds:
                receipt: dict[str, Any] = {
                    "blockedByLegalHold": True,
                    "activeLegalHolds": active_holds,
                }
                row = conn.execute(
                    """
                    INSERT INTO agent.privacy_jobs (
                        id, tenant_id, kind, subject_type, subject_id, status,
                        confirm_token_sha256, preview_json, receipt_json, error_code,
                        created_by, completed_at
                    )
                    VALUES (%s, %s, 'erasure', %s, %s, 'blocked_legal_hold', NULL,
                            %s::jsonb, %s::jsonb, 'LEGAL_HOLD_ACTIVE', %s, now())
                    RETURNING id, tenant_id, kind, subject_type, subject_id, status,
                              preview_json, receipt_json, error_code, created_by,
                              created_at, started_at, completed_at
                    """,
                    (job_id, tid, stype, sid, json.dumps(preview), json.dumps(receipt), aid),
                ).fetchone()
                assert row is not None
                job_dict = _serialize_job(row)
                metrics.record_privacy_job("erasure", "blocked_legal_hold")
                return {
                    "jobId": job_id,
                    "status": "blocked_legal_hold",
                    "blockedByLegalHold": True,
                    "activeLegalHolds": active_holds,
                    "preview": preview,
                    "confirmToken": None,
                    "job": job_dict,
                }

            confirm_token = "erasure_" + secrets.token_urlsafe(32)
            confirm_token_sha256 = sha256_bytes(confirm_token.encode("utf-8"))
            row = conn.execute(
                """
                INSERT INTO agent.privacy_jobs (
                    id, tenant_id, kind, subject_type, subject_id, status,
                    confirm_token_sha256, preview_json, receipt_json, created_by
                )
                VALUES (%s, %s, 'erasure', %s, %s, 'previewed', %s, %s::jsonb, '{}'::jsonb, %s)
                RETURNING id, tenant_id, kind, subject_type, subject_id, status,
                          preview_json, receipt_json, error_code, created_by,
                          created_at, started_at, completed_at
                """,
                (job_id, tid, stype, sid, confirm_token_sha256, json.dumps(preview), aid),
            ).fetchone()
            assert row is not None
            job_dict = _serialize_job(row)

        metrics.record_privacy_job("erasure", "previewed")
        return {
            "jobId": job_id,
            "status": "previewed",
            "blockedByLegalHold": False,
            "activeLegalHolds": [],
            "preview": preview,
            "confirmToken": confirm_token,
            "job": job_dict,
        }

    def confirm_erasure(
        self,
        tenant_id: str,
        job_id: str,
        confirm_token: str,
        actor_id: str,
        *,
        blob_root: Path | None = None,
    ) -> dict[str, Any]:
        """Confirm and execute a previewed erasure job with constant-time token check and legal-hold re-check."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        jid = _validate_uuid(job_id, "job_id")
        aid = _validate_uuid(actor_id, "actor_id")
        if not isinstance(confirm_token, str) or not confirm_token.strip():
            raise PrivacyValidationError(
                "INVALID_CONFIRM_TOKEN",
                "confirm_token is required",
                http_status=403,
            )

        with self._db.tx(tenant=tid) as conn:
            row = conn.execute(
                """
                SELECT id, tenant_id, kind, subject_type, subject_id, status,
                       confirm_token_sha256, preview_json, receipt_json, error_code,
                       created_by, created_at, started_at, completed_at
                FROM agent.privacy_jobs
                WHERE tenant_id = %s AND id = %s AND kind = 'erasure'
                FOR UPDATE
                """,
                (tid, jid),
            ).fetchone()
            if row is None:
                raise PrivacyNotFoundError("PRIVACY_JOB_NOT_FOUND", f"Erasure job {jid} not found")

            status = str(row["status"])
            if status == "blocked_legal_hold":
                holds = list((row.get("receipt_json") or {}).get("activeLegalHolds") or [])
                raise PrivacyLegalHoldBlockedError("Erasure job is blocked by an active legal hold", holds=holds)
            if status != "previewed":
                raise PrivacyConflictError(
                    "ERASURE_JOB_INVALID_STATE",
                    f"Erasure job {jid} cannot be confirmed from status '{status}'",
                )

            stored_hash = row.get("confirm_token_sha256")
            presented_hash = hashlib.sha256(confirm_token.encode("utf-8")).hexdigest()
            if not isinstance(stored_hash, str) or not hmac.compare_digest(stored_hash, presented_hash):
                raise PrivacyValidationError(
                    "INVALID_CONFIRM_TOKEN",
                    "Invalid erasure confirmation token",
                    http_status=403,
                )

            stype = _validate_subject_type(str(row["subject_type"]))
            sid = str(row["subject_id"])

            # Fail-closed legal hold re-check (covers holds placed between preview and confirm)
            active_holds = self._find_active_legal_holds(conn, tid, stype, sid)
            if active_holds:
                blocked_receipt: dict[str, Any] = {
                    "jobId": jid,
                    "kind": "erasure",
                    "tenantId": tid,
                    "subjectType": stype,
                    "subjectId": sid,
                    "blockedByLegalHold": True,
                    "activeLegalHolds": active_holds,
                }
                updated = conn.execute(
                    """
                    UPDATE agent.privacy_jobs
                    SET status = 'blocked_legal_hold',
                        confirm_token_sha256 = NULL,
                        error_code = 'LEGAL_HOLD_ACTIVE',
                        receipt_json = %s::jsonb,
                        completed_at = now()
                    WHERE tenant_id = %s AND id = %s
                    RETURNING id, tenant_id, kind, subject_type, subject_id, status,
                              preview_json, receipt_json, error_code, created_by,
                              created_at, started_at, completed_at
                    """,
                    (json.dumps(blocked_receipt), tid, jid),
                ).fetchone()
                assert updated is not None
                job_dict = _serialize_job(updated)
                metrics.record_privacy_job("erasure", "blocked_legal_hold")
                return {
                    "jobId": jid,
                    "status": "blocked_legal_hold",
                    "blockedByLegalHold": True,
                    "activeLegalHolds": active_holds,
                    "deletedCounts": {},
                    "deletedBlobs": [],
                    "receipt": blocked_receipt,
                    "job": job_dict,
                }

            deleted_counts: dict[str, int] = {
                "ui_messages": 0,
                "ui_notes": 0,
                "web_extraction_artifacts": 0,
                "generated_artifacts": 0,
                "mmi_artifacts": 0,
                "memory_records": 0,
            }
            storage_keys: list[str] = []

            # 1. Delete UI messages & notes (RLS requires aiagent.owner_user_id)
            owner_ids = self._resolve_owner_user_ids(conn, tid, stype, sid)
            ws_filter = " AND workspace_id = %s" if stype == "workspace" else ""
            ws_args: tuple[Any, ...] = (sid,) if stype == "workspace" else ()
            for oid in owner_ids:
                conn.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", (oid,))
                cur_m = conn.execute(
                    f"DELETE FROM agent.ui_messages WHERE tenant_id = %s AND owner_user_id = %s{ws_filter}",
                    (tid, oid, *ws_args),
                )
                deleted_counts["ui_messages"] += max(0, cur_m.rowcount)

                cur_n = conn.execute(
                    f"DELETE FROM agent.ui_notes WHERE tenant_id = %s AND owner_user_id = %s{ws_filter}",
                    (tid, oid, *ws_args),
                )
                deleted_counts["ui_notes"] += max(0, cur_n.rowcount)

            # 2. Delete web extraction artifacts & tombstone generated / MMI artifacts
            art_pred, art_extra = self._subject_predicate(stype, sid)
            cur_w = conn.execute(
                f"DELETE FROM agent.web_extraction_artifacts WHERE tenant_id = %s{art_pred}",
                (tid, *art_extra),
            )
            deleted_counts["web_extraction_artifacts"] = max(0, cur_w.rowcount)

            gen_revoked = conn.execute(
                f"""
                UPDATE agent.generated_artifacts
                SET status = 'revoked', revoked_at = now()
                WHERE tenant_id = %s AND revoked_at IS NULL{art_pred}
                RETURNING storage_key
                """,
                (tid, *art_extra),
            ).fetchall()
            deleted_counts["generated_artifacts"] = len(gen_revoked)
            storage_keys.extend(str(r["storage_key"]) for r in gen_revoked if r.get("storage_key"))

            mmi_revoked = conn.execute(
                f"""
                UPDATE agent.mmi_artifacts
                SET quarantine_state = 'revoked', revoked_at = now()
                WHERE tenant_id = %s AND revoked_at IS NULL{art_pred}
                RETURNING storage_key
                """,
                (tid, *art_extra),
            ).fetchall()
            deleted_counts["mmi_artifacts"] = len(mmi_revoked)
            storage_keys.extend(str(r["storage_key"]) for r in mmi_revoked if r.get("storage_key"))

            # 3. Tombstone memory records (incrementing revision per guard_memory_record trigger)
            task_rows = self._list_subject_tasks(conn, tid, stype, sid)
            for trow in task_rows:
                t_id = str(trow["id"])
                o_id = str(trow["owner_user_id"])
                conn.execute("SELECT set_config('aiagent.memory_tenant', %s, true)", (tid,))
                conn.execute("SELECT set_config('aiagent.memory_owner', %s, true)", (o_id,))
                conn.execute("SELECT set_config('aiagent.memory_task', %s, true)", (t_id,))
                cur_mem = conn.execute(
                    """
                    UPDATE agent.memory_records
                    SET revoked_at = now(),
                        revision = revision + 1,
                        updated_at = now()
                    WHERE tenant_id = %s AND owner_user_id = %s AND task_id = %s AND revoked_at IS NULL
                    """,
                    (tid, o_id, t_id),
                )
                deleted_counts["memory_records"] += max(0, cur_mem.rowcount)

            # 4. Collect matching blob files to unlink strictly AFTER PG commit (K2-REV-004)
            pending_blobs: list[tuple[Path, str]] = []
            if blob_root is not None:
                resolved_root = blob_root.resolve()
                for blob_path in _discover_subject_blobs(blob_root, tid, stype, sid, storage_keys):
                    try:
                        rel = blob_path.relative_to(resolved_root).as_posix()
                        pending_blobs.append((blob_path, rel))
                    except ValueError:
                        continue
            deleted_blobs: list[str] = []
            failed_blobs: list[str] = []

            completed_at = datetime.now(UTC)
            receipt_core: dict[str, Any] = {
                "jobId": jid,
                "kind": "erasure",
                "tenantId": tid,
                "subjectType": stype,
                "subjectId": sid,
                "actorId": aid,
                "deletedCounts": deleted_counts,
                "totalDeletedRows": sum(deleted_counts.values()),
                "deletedBlobs": deleted_blobs,
                "completedAt": completed_at.isoformat(),
            }
            receipt_sha256 = sha256_bytes(_canonical_json(receipt_core).encode("utf-8"))
            receipt: dict[str, Any] = {**receipt_core, "receiptSha256": receipt_sha256}

            updated = conn.execute(
                """
                UPDATE agent.privacy_jobs
                SET status = 'completed',
                    confirm_token_sha256 = NULL,
                    receipt_json = %s::jsonb,
                    started_at = COALESCE(started_at, now()),
                    completed_at = now()
                WHERE tenant_id = %s AND id = %s
                RETURNING id, tenant_id, kind, subject_type, subject_id, status,
                          preview_json, receipt_json, error_code, created_by,
                          created_at, started_at, completed_at
                """,
                (json.dumps(receipt), tid, jid),
            ).fetchone()
            assert updated is not None
            job_dict = _serialize_job(updated)

        # Post-commit blob unlink so DB rollback can never cause irreversible blob loss (K2-REV-004)
        if pending_blobs:
            for blob_path, rel in pending_blobs:
                try:
                    blob_path.unlink(missing_ok=True)
                    deleted_blobs.append(rel)
                except OSError:
                    failed_blobs.append(rel)
            receipt["deletedBlobs"] = deleted_blobs
            receipt["failedBlobs"] = failed_blobs
            receipt_core["deletedBlobs"] = deleted_blobs
            receipt_core["failedBlobs"] = failed_blobs
            receipt_sha256 = sha256_bytes(_canonical_json(receipt_core).encode("utf-8"))
            receipt["receiptSha256"] = receipt_sha256
            with self._db.tx(tenant=tid) as conn:
                updated_post = conn.execute(
                    """
                    UPDATE agent.privacy_jobs
                    SET receipt_json = %s::jsonb
                    WHERE tenant_id = %s AND id = %s
                    RETURNING id, tenant_id, kind, subject_type, subject_id, status,
                              preview_json, receipt_json, error_code, created_by,
                              created_at, started_at, completed_at
                    """,
                    (json.dumps(receipt), tid, jid),
                ).fetchone()
                if updated_post is not None:
                    job_dict = _serialize_job(updated_post)

        metrics.record_privacy_job("erasure", "completed")
        return {
            "jobId": jid,
            "status": "completed",
            "subjectType": stype,
            "subjectId": sid,
            "blockedByLegalHold": False,
            "activeLegalHolds": [],
            "deletedCounts": deleted_counts,
            "deletedBlobs": deleted_blobs,
            "failedBlobs": failed_blobs,
            "receipt": receipt,
            "receiptSha256": receipt_sha256,
            "job": job_dict,
        }

    # ------------------------------------------------------------------
    # R12 — Legal Hold Lifecycle
    # ------------------------------------------------------------------

    def place_legal_hold(
        self,
        tenant_id: str,
        subject_type: str,
        subject_id: str,
        reason: str,
        actor_id: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Place a new active legal hold on a user, workspace, or tenant."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        stype = _validate_subject_type(subject_type)
        sid = _validate_uuid(subject_id, "subject_id")
        aid = _validate_uuid(actor_id, "actor_id")
        if stype == "tenant" and sid != tid:
            raise PrivacyValidationError(
                "TENANT_SUBJECT_MISMATCH",
                "For subject_type='tenant', subject_id must match caller tenant_id",
            )
        clean_reason = reason.strip() if isinstance(reason, str) else ""
        if not clean_reason:
            raise PrivacyValidationError("INVALID_REASON", "Legal hold reason must be non-empty")

        hold_id = uuid7()
        meta_json = json.dumps(metadata or {})
        with self._db.tx(tenant=tid) as conn:
            row = conn.execute(
                """
                INSERT INTO agent.privacy_legal_holds (
                    id, tenant_id, subject_type, subject_id, reason, placed_by, metadata_json
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
                RETURNING id, tenant_id, subject_type, subject_id, reason, placed_by,
                          placed_at, released_at, released_by, metadata_json
                """,
                (hold_id, tid, stype, sid, clean_reason, aid, meta_json),
            ).fetchone()
            assert row is not None
        return _serialize_hold(row)

    def release_legal_hold(
        self,
        tenant_id: str,
        hold_id: str,
        actor_id: str,
    ) -> dict[str, Any]:
        """Release an active legal hold."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        hid = _validate_uuid(hold_id, "hold_id")
        aid = _validate_uuid(actor_id, "actor_id")
        with self._db.tx(tenant=tid) as conn:
            existing = conn.execute(
                """
                SELECT id, released_at
                FROM agent.privacy_legal_holds
                WHERE tenant_id = %s AND id = %s
                FOR UPDATE
                """,
                (tid, hid),
            ).fetchone()
            if existing is None:
                raise PrivacyNotFoundError("LEGAL_HOLD_NOT_FOUND", f"Legal hold {hid} not found")
            if existing["released_at"] is not None:
                raise PrivacyConflictError("LEGAL_HOLD_ALREADY_RELEASED", f"Legal hold {hid} is already released")
            row = conn.execute(
                """
                UPDATE agent.privacy_legal_holds
                SET released_at = now(), released_by = %s
                WHERE tenant_id = %s AND id = %s
                RETURNING id, tenant_id, subject_type, subject_id, reason, placed_by,
                          placed_at, released_at, released_by, metadata_json
                """,
                (aid, tid, hid),
            ).fetchone()
            assert row is not None
        return _serialize_hold(row)

    def list_legal_holds(
        self,
        tenant_id: str,
        *,
        active_only: bool = False,
    ) -> list[dict[str, Any]]:
        """List legal holds for a tenant."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        active_clause = " AND released_at IS NULL" if active_only else ""
        with self._db.tx(tenant=tid) as conn:
            rows = conn.execute(
                f"""
                SELECT id, tenant_id, subject_type, subject_id, reason, placed_by,
                       placed_at, released_at, released_by, metadata_json
                FROM agent.privacy_legal_holds
                WHERE tenant_id = %s{active_clause}
                ORDER BY placed_at DESC
                """,
                (tid,),
            ).fetchall()
        return [_serialize_hold(r) for r in rows]

    # ------------------------------------------------------------------
    # R12 — Retention Policies
    # ------------------------------------------------------------------

    def upsert_retention_policy(
        self,
        tenant_id: str,
        data_category: str,
        retention_days: int,
        actor_id: str,
        *,
        enabled: bool = True,
    ) -> dict[str, Any]:
        """Create or update a tenant retention policy for a data category."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        cat = _validate_retention_category(data_category)
        aid = _validate_uuid(actor_id, "actor_id")
        if not isinstance(retention_days, int) or isinstance(retention_days, bool):
            raise PrivacyValidationError("INVALID_RETENTION_DAYS", "retention_days must be an integer")
        if retention_days < MIN_RETENTION_DAYS or retention_days > MAX_RETENTION_DAYS:
            raise PrivacyValidationError(
                "INVALID_RETENTION_DAYS",
                f"retention_days must be between {MIN_RETENTION_DAYS} and {MAX_RETENTION_DAYS}",
            )

        policy_id = uuid7()
        with self._db.tx(tenant=tid) as conn:
            row = conn.execute(
                """
                INSERT INTO agent.privacy_retention_policies (
                    id, tenant_id, data_category, retention_days, enabled, updated_by, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (tenant_id, data_category)
                DO UPDATE SET
                    retention_days = EXCLUDED.retention_days,
                    enabled = EXCLUDED.enabled,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = now()
                RETURNING id, tenant_id, data_category, retention_days, enabled, updated_by, updated_at
                """,
                (policy_id, tid, cat, retention_days, bool(enabled), aid),
            ).fetchone()
            assert row is not None
        return _serialize_policy(row)

    def list_retention_policies(self, tenant_id: str) -> list[dict[str, Any]]:
        """List retention policies configured for a tenant."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        with self._db.tx(tenant=tid) as conn:
            rows = conn.execute(
                """
                SELECT id, tenant_id, data_category, retention_days, enabled, updated_by, updated_at
                FROM agent.privacy_retention_policies
                WHERE tenant_id = %s
                ORDER BY data_category ASC
                """,
                (tid,),
            ).fetchall()
        return [_serialize_policy(r) for r in rows]

    # ------------------------------------------------------------------
    # R12 — Bounded Global Retention GC
    # ------------------------------------------------------------------

    def run_retention_gc(
        self,
        tenant_id: str,
        actor_id: str,
        *,
        batch_limit: int = DEFAULT_GC_BATCH_LIMIT,
        resource_governor: ResourceGovernor | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Run bounded retention GC respecting ResourceGovernor backpressure and active legal holds."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        aid = _validate_uuid(actor_id, "actor_id")
        if not isinstance(batch_limit, int) or isinstance(batch_limit, bool) or batch_limit < 1 or batch_limit > MAX_GC_BATCH_LIMIT:
            raise PrivacyValidationError(
                "INVALID_BATCH_LIMIT",
                f"batch_limit must be an integer between 1 and {MAX_GC_BATCH_LIMIT}",
            )

        job_id = uuid7()
        effective_now = now if now is not None else datetime.now(UTC)
        if effective_now.tzinfo is None:
            effective_now = effective_now.replace(tzinfo=UTC)

        # 1. ResourceGovernor backpressure admission check
        lease = None
        if resource_governor is not None:
            try:
                lease = resource_governor.admit(
                    "parser",
                    owner_key=f"{tid}:retention_gc",
                    task_id=job_id,
                    run_id=job_id,
                    lease_epoch=1,
                )
            except ResourceExhaustedError as exc:
                deferred_receipt: dict[str, Any] = {
                    "jobId": job_id,
                    "kind": "retention_gc",
                    "tenantId": tid,
                    "deferred": True,
                    "reason": exc.reason,
                    "pressureLevel": exc.pressure_level,
                    "retryAfterS": exc.retry_after_s,
                    "batchLimit": batch_limit,
                    "deletedCounts": {},
                }
                with self._db.tx(tenant=tid) as conn:
                    row = conn.execute(
                        """
                        INSERT INTO agent.privacy_jobs (
                            id, tenant_id, kind, subject_type, subject_id, status,
                            preview_json, receipt_json, error_code, created_by
                        )
                        VALUES (%s, %s, 'retention_gc', 'tenant', %s, 'queued',
                                '{}'::jsonb, %s::jsonb, %s, %s)
                        RETURNING id, tenant_id, kind, subject_type, subject_id, status,
                                  preview_json, receipt_json, error_code, created_by,
                                  created_at, started_at, completed_at
                        """,
                        (job_id, tid, tid, json.dumps(deferred_receipt), exc.reason, aid),
                    ).fetchone()
                    assert row is not None
                    job_dict = _serialize_job(row)
                metrics.record_privacy_job("retention_gc", "deferred")
                return {
                    "jobId": job_id,
                    "status": "queued",
                    "deferred": True,
                    "reason": exc.reason,
                    "retryAfterS": exc.retry_after_s,
                    "skippedLegalHold": False,
                    "deletedCounts": {},
                    "totalDeleted": 0,
                    "receipt": deferred_receipt,
                    "job": job_dict,
                }

        try:
            with self._db.tx(tenant=tid) as conn:
                # 2. Check active legal holds in this tenant
                all_active_holds = conn.execute(
                    """
                    SELECT id, tenant_id, subject_type, subject_id, reason, placed_by,
                           placed_at, released_at, released_by, metadata_json
                    FROM agent.privacy_legal_holds
                    WHERE tenant_id = %s AND released_at IS NULL
                    ORDER BY placed_at ASC
                    """,
                    (tid,),
                ).fetchall()
                serialized_holds = [_serialize_hold(h) for h in all_active_holds]
                tenant_holds = [
                    h for h in serialized_holds if h["subjectType"] == "tenant" and h["subjectId"] == tid
                ]
                if tenant_holds:
                    hold_receipt: dict[str, Any] = {
                        "jobId": job_id,
                        "kind": "retention_gc",
                        "tenantId": tid,
                        "skippedLegalHold": True,
                        "activeLegalHolds": tenant_holds,
                        "deletedCounts": {},
                        "totalDeleted": 0,
                    }
                    row = conn.execute(
                        """
                        INSERT INTO agent.privacy_jobs (
                            id, tenant_id, kind, subject_type, subject_id, status,
                            preview_json, receipt_json, error_code, created_by, completed_at
                        )
                        VALUES (%s, %s, 'retention_gc', 'tenant', %s, 'blocked_legal_hold',
                                '{}'::jsonb, %s::jsonb, 'LEGAL_HOLD_ACTIVE', %s, now())
                        RETURNING id, tenant_id, kind, subject_type, subject_id, status,
                                  preview_json, receipt_json, error_code, created_by,
                                  created_at, started_at, completed_at
                        """,
                        (job_id, tid, tid, json.dumps(hold_receipt), aid),
                    ).fetchone()
                    assert row is not None
                    job_dict = _serialize_job(row)
                    metrics.record_privacy_job("retention_gc", "blocked_legal_hold")
                    return {
                        "jobId": job_id,
                        "status": "blocked_legal_hold",
                        "deferred": False,
                        "skippedLegalHold": True,
                        "activeLegalHolds": tenant_holds,
                        "deletedCounts": {},
                        "totalDeleted": 0,
                        "receipt": hold_receipt,
                        "job": job_dict,
                    }

                held_user_ids = sorted(
                    {h["subjectId"] for h in serialized_holds if h["subjectType"] == "user"}
                )
                held_workspace_ids = sorted(
                    {h["subjectId"] for h in serialized_holds if h["subjectType"] == "workspace"}
                )

                policies = conn.execute(
                    """
                    SELECT id, tenant_id, data_category, retention_days, enabled, updated_by, updated_at
                    FROM agent.privacy_retention_policies
                    WHERE tenant_id = %s AND enabled = true
                    ORDER BY data_category ASC
                    """,
                    (tid,),
                ).fetchall()

                deleted_counts: dict[str, int] = {}
                skipped_retained_categories: list[str] = []
                remaining = batch_limit
                truncated = False

                for pol in policies:
                    if remaining <= 0:
                        truncated = True
                        break
                    category = str(pol["data_category"])
                    days = int(pol["retention_days"])
                    cutoff = effective_now - timedelta(days=days)
                    cat_deleted = 0

                    if category == "messages":
                        owner_ids = self._resolve_owner_user_ids(conn, tid, "tenant", tid)
                        for oid in owner_ids:
                            if remaining <= 0:
                                truncated = True
                                break
                            if oid in held_user_ids:
                                continue
                            conn.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", (oid,))
                            cur_m = conn.execute(
                                """
                                DELETE FROM agent.ui_messages
                                WHERE ctid IN (
                                    SELECT ctid FROM agent.ui_messages
                                    WHERE tenant_id = %s
                                      AND owner_user_id = %s
                                      AND created_at < %s
                                      AND NOT (workspace_id = ANY(%s::uuid[]))
                                    ORDER BY created_at ASC
                                    LIMIT %s
                                )
                                """,
                                (tid, oid, cutoff, held_workspace_ids, remaining),
                            )
                            n_m = max(0, cur_m.rowcount)
                            cat_deleted += n_m
                            remaining -= n_m

                            if remaining > 0:
                                cur_n = conn.execute(
                                    """
                                    DELETE FROM agent.ui_notes
                                    WHERE ctid IN (
                                        SELECT ctid FROM agent.ui_notes
                                        WHERE tenant_id = %s
                                          AND owner_user_id = %s
                                          AND created_at < %s
                                          AND NOT (workspace_id = ANY(%s::uuid[]))
                                        ORDER BY created_at ASC
                                        LIMIT %s
                                    )
                                    """,
                                    (tid, oid, cutoff, held_workspace_ids, remaining),
                                )
                                n_n = max(0, cur_n.rowcount)
                                cat_deleted += n_n
                                remaining -= n_n

                    elif category == "artifacts":
                        cur_w = conn.execute(
                            """
                            DELETE FROM agent.web_extraction_artifacts
                            WHERE ctid IN (
                                SELECT ctid FROM agent.web_extraction_artifacts
                                WHERE tenant_id = %s
                                  AND created_at < %s
                                  AND NOT (owner_user_id = ANY(%s::uuid[]))
                                  AND NOT (workspace_id = ANY(%s::uuid[]))
                                ORDER BY created_at ASC
                                LIMIT %s
                            )
                            """,
                            (tid, cutoff, held_user_ids, held_workspace_ids, remaining),
                        )
                        n_w = max(0, cur_w.rowcount)
                        cat_deleted += n_w
                        remaining -= n_w

                        if remaining > 0:
                            cur_g = conn.execute(
                                """
                                UPDATE agent.generated_artifacts
                                SET status = 'revoked', revoked_at = now()
                                WHERE ctid IN (
                                    SELECT ctid FROM agent.generated_artifacts
                                    WHERE tenant_id = %s
                                      AND revoked_at IS NULL
                                      AND created_at < %s
                                      AND NOT (owner_user_id = ANY(%s::uuid[]))
                                      AND NOT (workspace_id = ANY(%s::uuid[]))
                                    ORDER BY created_at ASC
                                    LIMIT %s
                                )
                                """,
                                (tid, cutoff, held_user_ids, held_workspace_ids, remaining),
                            )
                            n_g = max(0, cur_g.rowcount)
                            cat_deleted += n_g
                            remaining -= n_g

                        if remaining > 0:
                            cur_mmi = conn.execute(
                                """
                                UPDATE agent.mmi_artifacts
                                SET quarantine_state = 'revoked', revoked_at = now()
                                WHERE ctid IN (
                                    SELECT ctid FROM agent.mmi_artifacts
                                    WHERE tenant_id = %s
                                      AND revoked_at IS NULL
                                      AND created_at < %s
                                      AND NOT (owner_user_id = ANY(%s::uuid[]))
                                      AND NOT (workspace_id = ANY(%s::uuid[]))
                                    ORDER BY created_at ASC
                                    LIMIT %s
                                )
                                """,
                                (tid, cutoff, held_user_ids, held_workspace_ids, remaining),
                            )
                            n_mmi = max(0, cur_mmi.rowcount)
                            cat_deleted += n_mmi
                            remaining -= n_mmi

                    elif category == "memories":
                        task_rows = self._list_subject_tasks(conn, tid, "tenant", tid)
                        for trow in task_rows:
                            if remaining <= 0:
                                truncated = True
                                break
                            o_id = str(trow["owner_user_id"])
                            w_id = str(trow["workspace_id"])
                            if o_id in held_user_ids or w_id in held_workspace_ids:
                                continue
                            t_id = str(trow["id"])
                            conn.execute("SELECT set_config('aiagent.memory_tenant', %s, true)", (tid,))
                            conn.execute("SELECT set_config('aiagent.memory_owner', %s, true)", (o_id,))
                            conn.execute("SELECT set_config('aiagent.memory_task', %s, true)", (t_id,))
                            cur_mem = conn.execute(
                                """
                                UPDATE agent.memory_records
                                SET revoked_at = now(),
                                    revision = revision + 1,
                                    updated_at = now()
                                WHERE ctid IN (
                                    SELECT ctid FROM agent.memory_records
                                    WHERE tenant_id = %s
                                      AND owner_user_id = %s
                                      AND task_id = %s
                                      AND revoked_at IS NULL
                                      AND created_at < %s
                                    ORDER BY created_at ASC
                                    LIMIT %s
                                )
                                """,
                                (tid, o_id, t_id, cutoff, remaining),
                            )
                            n_mem = max(0, cur_mem.rowcount)
                            cat_deleted += n_mem
                            remaining -= n_mem

                    if category not in ("messages", "artifacts", "memories"):
                        skipped_retained_categories.append(category)
                    deleted_counts[category] = cat_deleted

                total_deleted = sum(deleted_counts.values())
                receipt: dict[str, Any] = {
                    "jobId": job_id,
                    "kind": "retention_gc",
                    "tenantId": tid,
                    "actorId": aid,
                    "deferred": False,
                    "skippedLegalHold": False,
                    "heldUserIdsSkipped": held_user_ids,
                    "heldWorkspaceIdsSkipped": held_workspace_ids,
                    "batchLimit": batch_limit,
                    "truncatedByBatchLimit": truncated,
                    "deletedCounts": deleted_counts,
                    "skippedRetainedCategories": skipped_retained_categories,
                    "totalDeleted": total_deleted,
                    "executedAt": effective_now.isoformat(),
                }
                row = conn.execute(
                    """
                    INSERT INTO agent.privacy_jobs (
                        id, tenant_id, kind, subject_type, subject_id, status,
                        preview_json, receipt_json, created_by, started_at, completed_at
                    )
                    VALUES (%s, %s, 'retention_gc', 'tenant', %s, 'completed',
                            '{}'::jsonb, %s::jsonb, %s, now(), now())
                    RETURNING id, tenant_id, kind, subject_type, subject_id, status,
                              preview_json, receipt_json, error_code, created_by,
                              created_at, started_at, completed_at
                    """,
                    (job_id, tid, tid, json.dumps(receipt), aid),
                ).fetchone()
                assert row is not None
                job_dict = _serialize_job(row)

            metrics.record_privacy_job("retention_gc", "completed")
            return {
                "jobId": job_id,
                "status": "completed",
                "deferred": False,
                "skippedLegalHold": False,
                "heldUserIdsSkipped": held_user_ids,
                "heldWorkspaceIdsSkipped": held_workspace_ids,
                "batchLimit": batch_limit,
                "truncatedByBatchLimit": truncated,
                "deletedCounts": deleted_counts,
                "totalDeleted": total_deleted,
                "receipt": receipt,
                "job": job_dict,
            }
        finally:
            if resource_governor is not None and lease is not None:
                resource_governor.release(lease, run_id=job_id, lease_epoch=1)
