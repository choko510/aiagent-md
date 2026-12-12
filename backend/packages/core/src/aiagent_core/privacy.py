"""CAMP-K Phase K2 Backend Privacy Engine (SPEC-GAP-0105, R16-01..R16-05).

Implements:
- R16-01: Privacy Job Authority Closure (live DB RBAC, active user/membership check,
          bound single-use expiring confirm tokens, admin audit trail, legal-hold lock)
- R16-02: Durable Multi-Store Erasure (`privacy_erasure_steps`, `privacy_erasure_tombstones`,
          post-commit blob unlink with resume/retry, strict verified completion)
- R16-03: Authoritative Privacy Data Inventory (`PRIVACY_DATA_INVENTORY`) aligned 1:1 with PG tables
- R16-04: Async & Streaming DSAR Export (bounded batching -> gzip JSONL artifact, cancel, download,
          output quota, ResourceGovernor admission, restart recovery)
- R16-05: Opt-in Retention Scheduler & Legal Hold (expiry, cascade/strict scope propagation,
          durable `privacy_retention_cursors`, production worker maintenance tick)
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import psycopg
from aiagent_domain import uuid7
from aiagent_domain.canonical import sha256_bytes

from . import audit, metrics
from .db import Database, Row
from .resources import ResourceExhaustedError, ResourceGovernor

SubjectType = Literal["user", "workspace", "tenant"]
PrivacyJobKind = Literal["dsar_export", "erasure", "retention_gc"]
PrivacyJobStatus = Literal[
    "previewed",
    "queued",
    "running",
    "partial",
    "retryable",
    "completed",
    "blocked_legal_hold",
    "cancelled",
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
ErasureMode = Literal["delete", "anonymize", "retain_with_justification"]
ExportMode = Literal[
    "stream_jsonl", "metadata_redacted", "excluded_binary", "excluded_derived_index", "excluded_compliance_log"
]
ScopePropagation = Literal["cascade", "strict"]
StorageKind = Literal["postgres", "blob_store", "tombstone_log", "audit_log"]

VALID_SUBJECT_TYPES: frozenset[str] = frozenset({"user", "workspace", "tenant"})
VALID_JOB_KINDS: frozenset[str] = frozenset({"dsar_export", "erasure", "retention_gc"})
VALID_JOB_STATUSES: frozenset[str] = frozenset(
    {
        "previewed",
        "queued",
        "running",
        "partial",
        "retryable",
        "completed",
        "blocked_legal_hold",
        "cancelled",
        "failed",
    }
)
VALID_RETENTION_CATEGORIES: frozenset[str] = frozenset(
    {"messages", "runs", "domain_events", "artifacts", "memories", "audit_logs", "privacy_jobs"}
)
VALID_SCOPE_PROPAGATIONS: frozenset[str] = frozenset({"cascade", "strict"})
PRIVACY_ADMIN_ROLES: frozenset[str] = frozenset({"admin", "owner", "compliance", "system"})

MAX_RETENTION_DAYS = 3650
MIN_RETENTION_DAYS = 1
MAX_GC_BATCH_LIMIT = 10_000
DEFAULT_GC_BATCH_LIMIT = 500
DEFAULT_CONFIRM_TTL_SECONDS = 900  # 15 minutes
DEFAULT_DSAR_BATCH_SIZE = 200
DEFAULT_DSAR_MAX_OUTPUT_BYTES = 50 * 1024 * 1024  # 50 MiB
DEFAULT_DSAR_ARTIFACT_TTL_HOURS = 24
DEFAULT_INLINE_BUNDLE_MAX_BYTES = 512 * 1024  # 512 KiB compat cap
DEFAULT_LEASE_SECONDS = 300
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


class PrivacyForbiddenError(PrivacyError):
    """Caller lacks live DB authorization for the requested privacy resource or action."""

    def __init__(self, code: str, message: str, *, detail: dict[str, Any] | None = None) -> None:
        super().__init__(code, message, http_status=403, detail=detail)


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
# R16-03 — Authoritative Privacy Data Inventory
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
    export_mode: ExportMode
    erasure_mode: ErasureMode
    retention_supported: bool
    legal_hold_supported: bool
    restore_reappearance_prevention: bool
    implemented_tables: tuple[str, ...]
    secret_redaction_rule: str
    description: str

    def to_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        raw["exportMode"] = self.export_mode
        raw["erasureMode"] = self.erasure_mode
        raw["retentionSupported"] = self.retention_supported
        raw["legalHoldSupported"] = self.legal_hold_supported
        raw["restoreReappearancePrevention"] = self.restore_reappearance_prevention
        raw["implementedTables"] = list(self.implemented_tables)
        raw["implemented_tables"] = list(self.implemented_tables)
        return raw


PRIVACY_DATA_INVENTORY: tuple[PrivacyStoreDescriptor, ...] = (
    PrivacyStoreDescriptor(
        store_id="pg_workspaces",
        storage_kind="postgres",
        location="agent.workspaces",
        category="identity",
        retention_class="identity_metadata",
        exportable=True,
        erasable=False,
        export_mode="stream_jsonl",
        erasure_mode="retain_with_justification",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=False,
        implemented_tables=("agent.workspaces", "agent.tenant_memberships", "agent.users"),
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Tenant-scoped workspace ownership and membership identity metadata (retained for FK integrity and access audit).",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_ui_messages",
        storage_kind="postgres",
        location="agent.ui_messages",
        category="messages",
        retention_class="user_content",
        exportable=True,
        erasable=True,
        export_mode="stream_jsonl",
        erasure_mode="delete",
        retention_supported=True,
        legal_hold_supported=True,
        restore_reappearance_prevention=True,
        implemented_tables=("agent.ui_messages", "agent.ui_spaces", "agent.ui_channels", "agent.ui_threads"),
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="User and assistant chat messages stored in UI spaces, channels, and threads.",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_ui_notes",
        storage_kind="postgres",
        location="agent.ui_notes",
        category="messages",
        retention_class="user_content",
        exportable=True,
        erasable=True,
        export_mode="stream_jsonl",
        erasure_mode="delete",
        retention_supported=True,
        legal_hold_supported=True,
        restore_reappearance_prevention=True,
        implemented_tables=("agent.ui_notes",),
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
        export_mode="stream_jsonl",
        erasure_mode="retain_with_justification",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=False,
        implemented_tables=("agent.tasks",),
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Task lifecycle metadata owned by a user within a workspace (retained for billing/audit reconciliation).",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_task_goal_revisions",
        storage_kind="postgres",
        location="agent.task_goal_revisions",
        category="runs",
        retention_class="append_only_execution",
        exportable=True,
        erasable=False,
        export_mode="stream_jsonl",
        erasure_mode="retain_with_justification",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=False,
        implemented_tables=("agent.task_goal_revisions",),
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Append-only task goal prompt revisions (immutable execution ledger).",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_runs",
        storage_kind="postgres",
        location="agent.runs",
        category="runs",
        retention_class="execution_trace",
        exportable=True,
        erasable=False,
        export_mode="stream_jsonl",
        erasure_mode="retain_with_justification",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=False,
        implemented_tables=("agent.runs", "agent.run_checkpoints", "agent.run_stream_chunks"),
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Execution run state, checkpoints, usage counters, and stream chunks (append-only audit trace).",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_persistent_goals",
        storage_kind="postgres",
        location="agent.persistent_goals",
        category="runs",
        retention_class="goal_execution",
        exportable=True,
        erasable=False,
        export_mode="stream_jsonl",
        erasure_mode="retain_with_justification",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=False,
        implemented_tables=(
            "agent.persistent_goals",
            "agent.persistent_goal_events",
            "agent.persistent_goal_settlements",
        ),
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Persistent autonomous goal definitions, dispatch events, and cost settlement records.",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_intel_evidence",
        storage_kind="postgres",
        location="agent.intel_assessments",
        category="runs",
        retention_class="evidence_ledger",
        exportable=True,
        erasable=False,
        export_mode="stream_jsonl",
        erasure_mode="retain_with_justification",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=False,
        implemented_tables=(
            "agent.intel_assessments",
            "agent.intel_source_records",
            "agent.intel_reliability_receipts",
        ),
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Intelligence assessments, source evidence records, and reliability receipts.",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_domain_events",
        storage_kind="postgres",
        location="agent.domain_events",
        category="domain_events",
        retention_class="append_only_event",
        exportable=True,
        erasable=False,
        export_mode="stream_jsonl",
        erasure_mode="retain_with_justification",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=False,
        implemented_tables=("agent.domain_events",),
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Append-only domain event stream scoped to tenant and owner (retained for event-sourcing integrity).",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_web_extraction_artifacts",
        storage_kind="postgres",
        location="agent.web_extraction_artifacts",
        category="artifacts",
        retention_class="extracted_content",
        exportable=True,
        erasable=True,
        export_mode="stream_jsonl",
        erasure_mode="delete",
        retention_supported=True,
        legal_hold_supported=True,
        restore_reappearance_prevention=True,
        implemented_tables=("agent.web_extraction_artifacts", "agent.web_extraction_jobs"),
        secret_redaction_rule="omit_raw_bytes_and_scrub_urls",  # noqa: S106
        description="Fetched web extraction snapshots and extraction job records owned by the subject.",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_generated_artifacts",
        storage_kind="postgres",
        location="agent.generated_artifacts",
        category="artifacts",
        retention_class="generated_artifact",
        exportable=True,
        erasable=True,
        export_mode="stream_jsonl",
        erasure_mode="anonymize",
        retention_supported=True,
        legal_hold_supported=True,
        restore_reappearance_prevention=True,
        implemented_tables=("agent.generated_artifacts", "agent.generated_artifact_jobs"),
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Generated document and media artifact metadata (revoked/tombstoned on erasure).",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_mmi_artifacts",
        storage_kind="postgres",
        location="agent.mmi_artifacts",
        category="artifacts",
        retention_class="uploaded_and_asr_artifact",
        exportable=True,
        erasable=True,
        export_mode="stream_jsonl",
        erasure_mode="anonymize",
        retention_supported=True,
        legal_hold_supported=True,
        restore_reappearance_prevention=True,
        implemented_tables=(
            "agent.mmi_artifacts",
            "agent.mmi_parse_jobs",
            "agent.mmi_upload_sessions",
            "agent.mmi_upload_chunks",
        ),
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Multimodal user upload and audio/video ASR intermediate ingestion records (revoked on erasure).",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_memory_records",
        storage_kind="postgres",
        location="agent.memory_records",
        category="memories",
        retention_class="memory_durable",
        exportable=True,
        erasable=True,
        export_mode="stream_jsonl",
        erasure_mode="anonymize",
        retention_supported=True,
        legal_hold_supported=True,
        restore_reappearance_prevention=True,
        implemented_tables=(
            "agent.memory_records",
            "agent.memory_record_revisions",
            "agent.memory_consents",
            "agent.memory_consent_revisions",
            "agent.feedback_learning_entries",
        ),
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Durable user memory records, consent ledgers, and feedback learning entries (revoked on erasure).",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_memory_semantic_vectors",
        storage_kind="postgres",
        location="agent.memory_semantic_vectors",
        category="memories",
        retention_class="memory_derived_embedding",
        exportable=False,
        erasable=True,
        export_mode="excluded_derived_index",
        erasure_mode="delete",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=True,
        implemented_tables=(
            "agent.memory_semantic_vectors",
            "agent.memory_index_jobs",
            "agent.memory_index_cursors",
            "agent.memory_extraction_executions",
        ),
        secret_redaction_rule="exclude_derived_embedding_vectors",  # noqa: S106
        description="Mem0 derived semantic embedding vectors and index cursors (deleted directly when permitted or purged via delete index jobs and cursor invalidation during erasure).",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_connector_credentials",
        storage_kind="postgres",
        location="agent.connector_connections",
        category="connectors",
        retention_class="connector_credential_metadata",
        exportable=True,
        erasable=False,
        export_mode="metadata_redacted",
        erasure_mode="retain_with_justification",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=True,
        implemented_tables=(
            "agent.connector_connections",
            "agent.connector_credential_refs",
            "agent.connector_oauth_states",
            "agent.connector_manifests",
            "agent.connector_control_nonces",
        ),
        secret_redaction_rule="metadata_only_never_export_secrets_or_nonces",  # noqa: S106
        description="Connector connection and X-connector credential reference metadata (secrets never exported; revoked out-of-band).",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_browser_sessions",
        storage_kind="postgres",
        location="agent.browser_sessions",
        category="browser",
        retention_class="browser_automation_state",
        exportable=True,
        erasable=False,
        export_mode="metadata_redacted",
        erasure_mode="retain_with_justification",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=True,
        implemented_tables=(
            "agent.browser_sessions",
            "agent.learned_browser_actions",
            "agent.web_sessions",
        ),
        secret_redaction_rule="omit_cookies_csrf_and_session_hashes",  # noqa: S106
        description="Browser automation sessions, learned browser actions, and web session metadata (session tokens scrubbed).",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_event_subscriptions_and_watches",
        storage_kind="postgres",
        location="agent.event_subscriptions",
        category="automation",
        retention_class="subscription_and_watch",
        exportable=True,
        erasable=False,
        export_mode="stream_jsonl",
        erasure_mode="retain_with_justification",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=True,
        implemented_tables=(
            "agent.event_subscriptions",
            "agent.automation_watches",
            "agent.automation_watch_slots",
            "agent.watch_change_baselines",
            "agent.watch_change_decisions",
            "agent.automation_campaigns",
        ),
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Event subscriptions, scheduled watches, change baselines, and automation campaign definitions.",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_devices",
        storage_kind="postgres",
        location="agent.device_identities",
        category="devices",
        retention_class="device_identity_and_consent",
        exportable=True,
        erasable=False,
        export_mode="metadata_redacted",
        erasure_mode="retain_with_justification",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=True,
        implemented_tables=(
            "agent.device_identities",
            "agent.device_consents",
            "agent.device_pairing_requests",
            "agent.device_connection_sessions",
            "agent.device_dispatches",
        ),
        secret_redaction_rule="omit_pairing_tokens_and_session_digests",  # noqa: S106
        description="Paired device identities, capability consents, pairing requests, and dispatch records.",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_notifications_and_outbox",
        storage_kind="postgres",
        location="agent.notification_bindings",
        category="notifications",
        retention_class="delivery_and_outbox",
        exportable=True,
        erasable=False,
        export_mode="metadata_redacted",
        erasure_mode="retain_with_justification",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=False,
        implemented_tables=(
            "agent.notification_bindings",
            "agent.notification_intents",
            "agent.notification_attempts",
            "agent.notification_digest_queue",
            "agent.outbox_messages",
        ),
        secret_redaction_rule="scrub_keys_and_tokens",  # noqa: S106
        description="Notification channel bindings, delivery intents, digest queues, and transactional outbox messages.",
    ),
    PrivacyStoreDescriptor(
        store_id="blob_store_artifacts",
        storage_kind="blob_store",
        location="blob_root/<tenant_id>/<subject_id>/*",
        category="artifacts",
        retention_class="binary_blob",
        exportable=False,
        erasable=True,
        export_mode="excluded_binary",
        erasure_mode="delete",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=True,
        implemented_tables=(),
        secret_redaction_rule="exclude_binary_payloads_from_dsar_json",  # noqa: S106
        description="Filesystem blob directories for uploaded and generated binary artifacts (durable step-tracked deletion).",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_privacy_erasure_tombstones",
        storage_kind="tombstone_log",
        location="agent.privacy_erasure_tombstones",
        category="privacy_jobs",
        retention_class="restore_reappearance_prevention",
        exportable=True,
        erasable=False,
        export_mode="stream_jsonl",
        erasure_mode="retain_with_justification",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=True,
        implemented_tables=("agent.privacy_erasure_tombstones",),
        secret_redaction_rule="tombstone_receipt_digest_only",  # noqa: S106
        description="Durable PostgreSQL erasure tombstone ledger preventing erased subject data from reappearing after backup/restore.",
    ),
    PrivacyStoreDescriptor(
        store_id="memory_tombstone_log",
        storage_kind="tombstone_log",
        location="AIAGENT_MEMORY_TOMBSTONE_LOG",
        category="memories",
        retention_class="compliance_tombstone",
        exportable=False,
        erasable=False,
        export_mode="excluded_compliance_log",
        erasure_mode="retain_with_justification",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=True,
        implemented_tables=(),
        secret_redaction_rule="hmac_sealed_id_only",  # noqa: S106
        description="Append-only HMAC-sealed external memory tombstone log for backup/restore reconciliation.",
    ),
    PrivacyStoreDescriptor(
        store_id="pg_audit_records",
        storage_kind="audit_log",
        location="agent.audit_records",
        category="audit_logs",
        retention_class="compliance_audit",
        exportable=True,
        erasable=False,
        export_mode="stream_jsonl",
        erasure_mode="retain_with_justification",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=False,
        implemented_tables=("agent.audit_records",),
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
        export_mode="stream_jsonl",
        erasure_mode="retain_with_justification",
        retention_supported=False,
        legal_hold_supported=True,
        restore_reappearance_prevention=False,
        implemented_tables=(
            "agent.privacy_jobs",
            "agent.privacy_erasure_steps",
            "agent.privacy_legal_holds",
            "agent.privacy_retention_policies",
            "agent.privacy_retention_cursors",
        ),
        secret_redaction_rule="strip_confirm_token_sha256",  # noqa: S106
        description="Durable DSAR export, erasure step plans, legal holds, retention policies, and cursor state.",
    ),
)


DSAR_EXPORT_STORE_KEYS: dict[str, str] = {
    "pg_workspaces": "workspaces",
    "pg_ui_messages": "messages",
    "pg_ui_notes": "notes",
    "pg_tasks": "tasks",
    "pg_task_goal_revisions": "task_goal_revisions",
    "pg_runs": "runs",
    "pg_persistent_goals": "persistent_goals",
    "pg_intel_evidence": "intel_evidence",
    "pg_domain_events": "domain_events",
    "pg_web_extraction_artifacts": "web_extraction_artifacts",
    "pg_generated_artifacts": "generated_artifacts",
    "pg_mmi_artifacts": "mmi_artifacts",
    "pg_memory_records": "memory_records",
    "pg_connector_credentials": "connector_credentials",
    "pg_browser_sessions": "browser_sessions",
    "pg_event_subscriptions_and_watches": "event_subscriptions_and_watches",
    "pg_devices": "devices",
    "pg_notifications_and_outbox": "notifications_and_outbox",
    "pg_privacy_erasure_tombstones": "privacy_erasure_tombstones",
    "pg_audit_records": "audit_records",
    "pg_privacy_jobs": "privacy_jobs",
}

ERASABLE_STORE_IDS: frozenset[str] = frozenset(
    {
        "pg_ui_messages",
        "pg_ui_notes",
        "pg_web_extraction_artifacts",
        "pg_generated_artifacts",
        "pg_mmi_artifacts",
        "pg_memory_records",
        "pg_memory_semantic_vectors",
        "blob_store_artifacts",
    }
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
    re.compile(r"-----BEGIN [A-Z0-9 ]+ PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]+ PRIVATE KEY-----"),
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
        out = pattern.sub(rf"\1{_REDACTED}\3", out) if idx in (8, 9) else pattern.sub(_REDACTED, out)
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
# Helpers & Serializers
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


def _validate_optional_uuid(value: str | None, field_name: str) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return _validate_uuid(value, field_name)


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


def _validate_scope_propagation(propagation: str) -> ScopePropagation:
    if propagation not in VALID_SCOPE_PROPAGATIONS:
        raise PrivacyValidationError(
            "INVALID_SCOPE_PROPAGATION",
            f"scope_propagation must be one of {sorted(VALID_SCOPE_PROPAGATIONS)}",
        )
    return propagation  # type: ignore[return-value]


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _iso(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.isoformat()
    return str(val)


def compute_confirm_token_hash(
    confirm_token: str,
    *,
    job_id: str,
    tenant_id: str,
    subject_type: str,
    subject_id: str,
    actor_user_id: str,
    workspace_id: str | None,
    expires_at: datetime,
) -> str:
    """Bind erasure confirmation token hash to (job_id, tenant, subject, actor, workspace, expires_at)."""
    exp_utc = _ensure_utc(expires_at).replace(microsecond=0).isoformat()
    payload = "|".join(
        [
            confirm_token,
            str(job_id),
            str(tenant_id),
            str(subject_type),
            str(subject_id),
            str(actor_user_id),
            str(workspace_id or ""),
            exp_utc,
        ]
    )
    return sha256_bytes(payload.encode("utf-8"))


def _default_export_root(blob_root: Path | None) -> Path:
    if blob_root is not None:
        return blob_root.resolve() / "_privacy_exports"
    env_root = os.environ.get("AIAGENT_PRIVACY_EXPORT_ROOT", "").strip()
    if env_root:
        return Path(env_root).resolve()
    return (Path(tempfile.gettempdir()) / "aiagent-privacy-exports").resolve()


def _serialize_hold(row: Row, *, now: datetime | None = None) -> dict[str, Any]:
    effective_now = _ensure_utc(now)
    released_at = row.get("released_at")
    expires_at = row.get("expires_at")
    is_expired = expires_at is not None and _ensure_utc(expires_at) <= effective_now
    active = released_at is None and not is_expired
    return {
        "id": str(row["id"]),
        "tenantId": str(row["tenant_id"]),
        "subjectType": str(row["subject_type"]),
        "subjectId": str(row["subject_id"]),
        "reason": str(row["reason"]),
        "placedBy": str(row["placed_by"]),
        "placedAt": _iso(row["placed_at"]),
        "expiresAt": _iso(expires_at),
        "scopePropagation": str(row.get("scope_propagation") or "cascade"),
        "releasedAt": _iso(released_at),
        "releasedBy": str(row["released_by"]) if row.get("released_by") is not None else None,
        "expired": is_expired,
        "active": active,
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


def _serialize_step(row: Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "tenantId": str(row["tenant_id"]),
        "jobId": str(row["job_id"]),
        "storeId": str(row["store_id"]),
        "storeKind": str(row["store_kind"]),
        "status": str(row["status"]),
        "attemptCount": int(row["attempt_count"]),
        "maxAttempts": int(row["max_attempts"]),
        "leaseOwner": row.get("lease_owner"),
        "leaseExpiresAt": _iso(row.get("lease_expires_at")),
        "deletedCount": int(row["deleted_count"]),
        "verifiedCount": int(row["verified_count"]),
        "lastError": row.get("last_error"),
        "updatedAt": _iso(row.get("updated_at")),
    }


def _serialize_job(row: Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "tenantId": str(row["tenant_id"]),
        "workspaceId": str(row["workspace_id"]) if row.get("workspace_id") is not None else None,
        "kind": str(row["kind"]),
        "subjectType": str(row["subject_type"]),
        "subjectId": str(row["subject_id"]),
        "status": str(row["status"]),
        "preview": dict(row.get("preview_json") or {}),
        "receipt": dict(row.get("receipt_json") or {}),
        "progress": dict(row.get("progress_json") or {}),
        "artifactSha256": row.get("artifact_sha256"),
        "artifactBytes": int(row["artifact_bytes"]) if row.get("artifact_bytes") is not None else None,
        "artifactExpiresAt": _iso(row.get("artifact_expires_at")),
        "confirmTokenExpiresAt": _iso(row.get("confirm_token_expires_at")),
        "cancelRequestedAt": _iso(row.get("cancel_requested_at")),
        "errorCode": row.get("error_code"),
        "createdBy": str(row["created_by"]),
        "createdAt": _iso(row["created_at"]),
        "startedAt": _iso(row.get("started_at")),
        "completedAt": _iso(row.get("completed_at")),
    }


_JOB_SELECT_COLS = """
    id, tenant_id, workspace_id, kind, subject_type, subject_id, status,
    confirm_token_expires_at, preview_json, receipt_json, progress_json,
    artifact_path, artifact_sha256, artifact_bytes, artifact_expires_at,
    lease_owner, lease_expires_at, cancel_requested_at,
    error_code, created_by, created_at, started_at, completed_at
"""

_HOLD_SELECT_COLS = """
    id, tenant_id, subject_type, subject_id, reason, placed_by,
    placed_at, expires_at, scope_propagation, released_at, released_by, metadata_json
"""


def _iter_paged(
    conn: psycopg.Connection[Row],
    sql: str,
    params: tuple[Any, ...],
    *,
    batch_size: int = DEFAULT_DSAR_BATCH_SIZE,
) -> Iterator[list[Row]]:
    """Yield bounded LIMIT/OFFSET pages from PostgreSQL without loading full result sets into memory."""
    offset = 0
    while True:
        rows = conn.execute(f"{sql} LIMIT %s OFFSET %s", (*params, batch_size, offset)).fetchall()
        if not rows:
            break
        yield rows
        if len(rows) < batch_size:
            break
        offset += len(rows)


def _can_query_table(conn: psycopg.Connection[Row], qualified_table: str, privilege: str = "SELECT") -> bool:
    """Return True if the active PostgreSQL role holds `privilege` on `qualified_table`."""
    row = conn.execute(
        "SELECT has_table_privilege(current_user, %s, %s) AS allowed",
        (qualified_table, privilege),
    ).fetchone()
    return bool(row and row["allowed"])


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

    for key in storage_keys:
        if not key or ".." in key or key.startswith("/"):
            continue
        _add_if_safe(resolved_root / key)

    tenant_dir = resolved_root / tenant_id
    if tenant_dir.exists() and tenant_dir.is_dir():
        if subject_type == "tenant" and subject_id == tenant_id:
            for p in tenant_dir.rglob("*"):
                _add_if_safe(p)
        else:
            subject_dir = tenant_dir / subject_id
            if subject_dir.exists() and subject_dir.is_dir():
                for p in subject_dir.rglob("*"):
                    _add_if_safe(p)
            for p in tenant_dir.rglob("*"):
                if p.is_file() and subject_id in p.relative_to(tenant_dir).as_posix():
                    _add_if_safe(p)

    return sorted(matched.values())


# ---------------------------------------------------------------------------
# PrivacyService
# ---------------------------------------------------------------------------


class PrivacyService:
    """Tenant-isolated Privacy Lifecycle service (R16-01..R16-05)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    # ------------------------------------------------------------------
    # Internal authority, locking & audit helpers
    # ------------------------------------------------------------------

    def _acquire_tenant_hold_lock(self, conn: psycopg.Connection[Row], tenant_id: str) -> None:
        """Transaction-scoped advisory lock serializing Legal Hold placement vs Erasure/Retention GC."""
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"privacy_hold:{tenant_id}",))

    def _verify_actor_authority(
        self,
        conn: psycopg.Connection[Row],
        tenant_id: str,
        actor_id: str,
        *,
        workspace_id: str | None = None,
        require_admin: bool = False,
        subject_type: str | None = None,
        subject_id: str | None = None,
        job_created_by: str | None = None,
        job_workspace_id: str | None = None,
        system_worker: bool = False,
    ) -> dict[str, Any]:
        """Re-verify live DB user/membership active state, role_code, owner, subject, and workspace."""
        if system_worker:
            return {"isAdmin": True, "roleCode": "system", "actorId": actor_id}

        row = conn.execute(
            """
            SELECT u.disabled_at AS user_disabled_at,
                   tm.role_code,
                   tm.disabled_at AS membership_disabled_at
            FROM agent.users u
            JOIN agent.tenant_memberships tm
              ON tm.user_id = u.id AND tm.tenant_id = %s
            WHERE u.id = %s
            """,
            (tenant_id, actor_id),
        ).fetchone()
        if row is None or row["user_disabled_at"] is not None or row["membership_disabled_at"] is not None:
            raise PrivacyForbiddenError(
                "ACTOR_DISABLED_OR_UNAUTHORIZED",
                "Caller is disabled or does not hold an active membership in this tenant",
            )

        role_code = str(row["role_code"]).strip().lower()
        is_admin = role_code in PRIVACY_ADMIN_ROLES

        if require_admin and not is_admin:
            raise PrivacyForbiddenError(
                "PRIVACY_ADMIN_REQUIRED",
                "Admin or compliance role required for this privacy operation",
            )

        if not is_admin:
            if subject_type is not None and (subject_type != "user" or str(subject_id) != actor_id):
                raise PrivacyForbiddenError(
                    "PRIVACY_SUBJECT_FORBIDDEN",
                    "Non-admin callers may only access their own user privacy lifecycle",
                )
            if job_created_by is not None and str(job_created_by) != actor_id:
                raise PrivacyForbiddenError(
                    "PRIVACY_JOB_FORBIDDEN",
                    "Caller is not authorized to access another user's privacy job",
                )
            if workspace_id is not None and job_workspace_id is not None and str(workspace_id) != str(job_workspace_id):
                raise PrivacyForbiddenError(
                    "PRIVACY_WORKSPACE_FORBIDDEN",
                    "Caller workspace does not match the privacy job workspace scope",
                )

        return {"isAdmin": is_admin, "roleCode": role_code, "actorId": actor_id}

    def _record_privacy_audit(
        self,
        conn: psycopg.Connection[Row],
        *,
        tenant_id: str,
        actor_id: str,
        action_code: str,
        target_type: str,
        target_ref: str,
        detail: dict[str, object] | None = None,
    ) -> str:
        """Persist redacted structured audit entry for privacy operations."""
        return audit.record_audit(
            conn,
            tenant_id=tenant_id,
            action_code=action_code,
            target_type=target_type,
            subject_ref=actor_id,
            target_ref=target_ref,
            detail=detail or {},
        )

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
        *,
        now: datetime | None = None,
        for_share: bool = False,
    ) -> list[dict[str, Any]]:
        """Find non-released, non-expired legal holds blocking `(subject_type, subject_id)` with scope propagation."""
        effective_now = _ensure_utc(now)
        lock_sql = " FOR SHARE" if for_share else ""
        rows = conn.execute(
            f"""
            SELECT {_HOLD_SELECT_COLS}
            FROM agent.privacy_legal_holds
            WHERE tenant_id = %s
              AND released_at IS NULL
              AND (expires_at IS NULL OR expires_at > %s)
              AND (
                  (subject_type = %s AND subject_id = %s)
                  OR (
                      scope_propagation = 'cascade'
                      AND subject_type = 'tenant'
                      AND subject_id = %s
                  )
                  OR (
                      scope_propagation = 'cascade'
                      AND %s = 'user'
                      AND subject_type = 'workspace'
                      AND subject_id IN (
                          SELECT id FROM agent.workspaces
                          WHERE tenant_id = %s AND owner_user_id = %s
                      )
                  )
              )
            ORDER BY placed_at ASC{lock_sql}
            """,
            (tenant_id, effective_now, subject_type, subject_id, tenant_id, subject_type, tenant_id, subject_id),
        ).fetchall()
        return [_serialize_hold(r, now=effective_now) for r in rows]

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
    # R16-03 — Inventory
    # ------------------------------------------------------------------

    def get_inventory(self) -> list[dict[str, Any]]:
        """Return the authoritative Privacy Data Inventory."""
        return get_privacy_inventory()

    # ------------------------------------------------------------------
    # R16-01 — Jobs Read API (Owner / Subject / Workspace / Live RBAC)
    # ------------------------------------------------------------------

    def list_jobs(
        self,
        tenant_id: str,
        *,
        actor_id: str | None = None,
        workspace_id: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        tid = _validate_uuid(tenant_id, "tenant_id")
        aid = _validate_optional_uuid(actor_id, "actor_id")
        wid = _validate_optional_uuid(workspace_id, "workspace_id")
        if kind is not None and kind not in VALID_JOB_KINDS:
            raise PrivacyValidationError("INVALID_JOB_KIND", f"kind must be one of {sorted(VALID_JOB_KINDS)}")
        if status is not None and status not in VALID_JOB_STATUSES:
            raise PrivacyValidationError("INVALID_JOB_STATUS", f"status must be one of {sorted(VALID_JOB_STATUSES)}")
        eff_limit = max(1, min(int(limit), 200))

        with self._db.tx(tenant=tid) as conn:
            is_admin = True
            if aid is not None:
                auth = self._verify_actor_authority(conn, tid, aid, workspace_id=wid)
                is_admin = bool(auth["isAdmin"])

            clauses = ["tenant_id = %s"]
            params: list[Any] = [tid]
            if not is_admin and aid is not None:
                clauses.append("created_by = %s")
                params.append(aid)
                clauses.append("subject_type = 'user'")
                clauses.append("subject_id = %s")
                params.append(aid)
                if wid is not None:
                    clauses.append("(workspace_id IS NULL OR workspace_id = %s)")
                    params.append(wid)
            if kind is not None:
                clauses.append("kind = %s")
                params.append(kind)
            if status is not None:
                clauses.append("status = %s")
                params.append(status)
            params.append(eff_limit)
            where = " AND ".join(clauses)
            rows = conn.execute(
                f"""
                SELECT {_JOB_SELECT_COLS}
                FROM agent.privacy_jobs
                WHERE {where}
                ORDER BY created_at DESC
                LIMIT %s
                """,
                tuple(params),
            ).fetchall()
        return [_serialize_job(r) for r in rows]

    def get_job(
        self,
        tenant_id: str,
        job_id: str,
        *,
        actor_id: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        tid = _validate_uuid(tenant_id, "tenant_id")
        jid = _validate_uuid(job_id, "job_id")
        aid = _validate_optional_uuid(actor_id, "actor_id")
        wid = _validate_optional_uuid(workspace_id, "workspace_id")
        with self._db.tx(tenant=tid) as conn:
            row = conn.execute(
                f"""
                SELECT {_JOB_SELECT_COLS}
                FROM agent.privacy_jobs
                WHERE tenant_id = %s AND id = %s
                """,
                (tid, jid),
            ).fetchone()
            if row is None:
                raise PrivacyNotFoundError("PRIVACY_JOB_NOT_FOUND", f"Privacy job {jid} not found")
            if aid is not None:
                self._verify_actor_authority(
                    conn,
                    tid,
                    aid,
                    workspace_id=wid,
                    subject_type=str(row["subject_type"]),
                    subject_id=str(row["subject_id"]),
                    job_created_by=str(row["created_by"]),
                    job_workspace_id=str(row["workspace_id"]) if row.get("workspace_id") is not None else None,
                )
            steps = conn.execute(
                """
                SELECT id, tenant_id, job_id, store_id, store_kind, status,
                       attempt_count, max_attempts, lease_owner, lease_expires_at,
                       deleted_count, verified_count, last_error, updated_at
                FROM agent.privacy_erasure_steps
                WHERE tenant_id = %s AND job_id = %s
                ORDER BY created_at ASC, store_id ASC
                """,
                (tid, jid),
            ).fetchall()
        job_dict = _serialize_job(row)
        if steps:
            job_dict["steps"] = [_serialize_step(s) for s in steps]
        return job_dict

    # ------------------------------------------------------------------
    # R16-04 — Async & Streaming DSAR Export
    # ------------------------------------------------------------------

    def enqueue_dsar_export(
        self,
        tenant_id: str,
        subject_type: str,
        subject_id: str,
        actor_id: str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a durable queued DSAR export job after live DB authority verification."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        stype = _validate_subject_type(subject_type)
        sid = _validate_uuid(subject_id, "subject_id")
        aid = _validate_uuid(actor_id, "actor_id")
        wid = _validate_optional_uuid(workspace_id, "workspace_id")
        if stype == "tenant" and sid != tid:
            raise PrivacyValidationError(
                "TENANT_SUBJECT_MISMATCH",
                "For subject_type='tenant', subject_id must match caller tenant_id",
            )

        job_id = uuid7()
        initial_progress = {"processedRecords": 0, "processedStores": 0, "bytesWritten": 0}
        with self._db.tx(tenant=tid) as conn:
            auth = self._verify_actor_authority(
                conn,
                tid,
                aid,
                workspace_id=wid,
                subject_type=stype,
                subject_id=sid,
            )
            row = conn.execute(
                f"""
                INSERT INTO agent.privacy_jobs (
                    id, tenant_id, workspace_id, kind, subject_type, subject_id, status,
                    preview_json, receipt_json, progress_json, created_by
                )
                VALUES (%s, %s, %s, 'dsar_export', %s, %s, 'queued',
                        '{{}}'::jsonb, '{{}}'::jsonb, %s::jsonb, %s)
                RETURNING {_JOB_SELECT_COLS}
                """,
                (job_id, tid, wid, stype, sid, json.dumps(initial_progress), aid),
            ).fetchone()
            assert row is not None
            self._record_privacy_audit(
                conn,
                tenant_id=tid,
                actor_id=aid,
                action_code="PRIVACY_DSAR_EXPORT_REQUESTED",
                target_type="privacy_job",
                target_ref=job_id,
                detail={
                    "jobKind": "dsar_export",
                    "subjectType": stype,
                    "subjectId": sid,
                    "actorRole": auth["roleCode"],
                },
            )
            job_dict = _serialize_job(row)
        metrics.record_privacy_job("dsar_export", "queued")
        return {
            "jobId": job_id,
            "status": "queued",
            "subjectType": stype,
            "subjectId": sid,
            "job": job_dict,
        }

    def _is_cancel_requested(self, tenant_id: str, job_id: str) -> bool:
        with self._db.tx(tenant=tenant_id) as conn:
            row = conn.execute(
                "SELECT cancel_requested_at, status FROM agent.privacy_jobs WHERE tenant_id = %s AND id = %s",
                (tenant_id, job_id),
            ).fetchone()
            if row is None:
                return True
            return row["cancel_requested_at"] is not None or str(row["status"]) == "cancelled"

    def _iter_dsar_store_batches(
        self,
        conn: psycopg.Connection[Row],
        tenant_id: str,
        subject_type: SubjectType,
        subject_id: str,
        job_id: str,
        *,
        batch_size: int = DEFAULT_DSAR_BATCH_SIZE,
    ) -> Iterator[tuple[str, list[dict[str, Any]]]]:
        """Yield `(store_key, scrubbed_rows_batch)` in bounded pages without full in-memory buffering."""
        # 1. Workspaces
        ws_pred, ws_extra = self._subject_predicate(
            subject_type, subject_id, user_col="owner_user_id", workspace_col="id"
        )
        for page in _iter_paged(
            conn,
            f"SELECT tenant_id, id, owner_user_id, created_at, disabled_at FROM agent.workspaces WHERE tenant_id = %s{ws_pred} ORDER BY created_at ASC, id ASC",
            (tenant_id, *ws_extra),
            batch_size=batch_size,
        ):
            yield "workspaces", [_scrub_secrets(dict(r)) for r in page]

        # 2. Tasks (collect only lightweight UUIDs for child FK scans)
        task_pred, task_extra = self._subject_predicate(subject_type, subject_id)
        task_refs: list[tuple[str, str]] = []
        for page in _iter_paged(
            conn,
            f"""
            SELECT tenant_id, id, owner_user_id, workspace_id, profile_code,
                   goal_revision, status_code, created_at, updated_at
            FROM agent.tasks
            WHERE tenant_id = %s{task_pred}
            ORDER BY created_at ASC, id ASC
            """,
            (tenant_id, *task_extra),
            batch_size=batch_size,
        ):
            for r in page:
                task_refs.append((str(r["id"]), str(r["owner_user_id"])))
            yield "tasks", [_scrub_secrets(dict(r)) for r in page]

        task_ids = [t[0] for t in task_refs]

        # 3. Task goal revisions & Runs (chunked by task_id batch)
        for i in range(0, len(task_ids), batch_size):
            tid_chunk = task_ids[i : i + batch_size]
            for page in _iter_paged(
                conn,
                """
                SELECT tenant_id, task_id, revision, goal_text, goal_sha256,
                       created_by_user_id, created_at
                FROM agent.task_goal_revisions
                WHERE tenant_id = %s AND task_id = ANY(%s::uuid[])
                ORDER BY created_at ASC, revision ASC
                """,
                (tenant_id, tid_chunk),
                batch_size=batch_size,
            ):
                yield "task_goal_revisions", [_scrub_secrets(dict(r)) for r in page]

            for page in _iter_paged(
                conn,
                """
                SELECT tenant_id, id, task_id, attempt_no, status_code,
                       tokens_used, model_calls, result_text, error_code,
                       started_at, ended_at, created_at, updated_at
                FROM agent.runs
                WHERE tenant_id = %s AND task_id = ANY(%s::uuid[])
                ORDER BY created_at ASC, id ASC
                """,
                (tenant_id, tid_chunk),
                batch_size=batch_size,
            ):
                yield "runs", [_scrub_secrets(dict(r)) for r in page]

        # 4. UI Messages & UI Notes (RLS requires aiagent.owner_user_id)
        owner_ids = self._resolve_owner_user_ids(conn, tenant_id, subject_type, subject_id)
        ws_filter = " AND workspace_id = %s" if subject_type == "workspace" else ""
        ws_args: tuple[Any, ...] = (subject_id,) if subject_type == "workspace" else ()
        for oid in owner_ids:
            conn.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", (oid,))
            for page in _iter_paged(
                conn,
                f"""
                SELECT id, space_id, channel_id, thread_id, tenant_id,
                       owner_user_id, workspace_id, role, content, task_id,
                       run_id, created_at
                FROM agent.ui_messages
                WHERE tenant_id = %s AND owner_user_id = %s{ws_filter}
                ORDER BY created_at ASC, id ASC
                """,
                (tenant_id, oid, *ws_args),
                batch_size=batch_size,
            ):
                yield "messages", [_scrub_secrets(dict(r)) for r in page]

            for page in _iter_paged(
                conn,
                f"""
                SELECT id, tenant_id, owner_user_id, workspace_id, scope_kind,
                       scope_id, title, body, share_scope, created_at, updated_at
                FROM agent.ui_notes
                WHERE tenant_id = %s AND owner_user_id = %s{ws_filter}
                ORDER BY created_at ASC, id ASC
                """,
                (tenant_id, oid, *ws_args),
                batch_size=batch_size,
            ):
                yield "notes", [_scrub_secrets(dict(r)) for r in page]
        conn.execute("SELECT set_config('aiagent.owner_user_id', '', true)")

        # 5. Domain events
        if subject_type == "user":
            ev_sql = """
                SELECT tenant_id, id, aggregate_type, aggregate_id, event_kind,
                       payload_json, actor_json, audience_code, owner_user_id,
                       task_id, run_id, occurred_at, committed_at
                FROM agent.domain_events
                WHERE tenant_id = %s AND owner_user_id = %s
                ORDER BY delivery_offset ASC
            """
            ev_params: tuple[Any, ...] = (tenant_id, subject_id)
        elif subject_type == "workspace":
            if task_ids:
                ev_sql = """
                    SELECT tenant_id, id, aggregate_type, aggregate_id, event_kind,
                           payload_json, actor_json, audience_code, owner_user_id,
                           task_id, run_id, occurred_at, committed_at
                    FROM agent.domain_events
                    WHERE tenant_id = %s AND task_id = ANY(%s::uuid[])
                    ORDER BY delivery_offset ASC
                """
                ev_params = (tenant_id, task_ids)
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
            ev_params = (tenant_id,)

        if ev_sql:
            for page in _iter_paged(conn, ev_sql, ev_params, batch_size=batch_size):
                yield "domain_events", [_scrub_secrets(dict(r)) for r in page]

        # 6. Web extraction, generated, and MMI artifacts
        art_pred, art_extra = self._subject_predicate(subject_type, subject_id)
        for page in _iter_paged(
            conn,
            f"""
            SELECT tenant_id, id, owner_user_id, workspace_id, provenance_kind,
                   source_kind, base_url, status_code, content_type,
                   source_digest, byte_length, fetched_at, created_at
            FROM agent.web_extraction_artifacts
            WHERE tenant_id = %s{art_pred}
            ORDER BY created_at ASC, id ASC
            """,
            (tenant_id, *art_extra),
            batch_size=batch_size,
        ):
            yield "web_extraction_artifacts", [_scrub_secrets(dict(r)) for r in page]

        for page in _iter_paged(
            conn,
            f"""
            SELECT tenant_id, id, owner_user_id, workspace_id, task_id, run_id,
                   format, mime_type, file_name, byte_length, content_sha256,
                   status, created_at, expires_at, revoked_at
            FROM agent.generated_artifacts
            WHERE tenant_id = %s{art_pred}
            ORDER BY created_at ASC, id ASC
            """,
            (tenant_id, *art_extra),
            batch_size=batch_size,
        ):
            yield "generated_artifacts", [_scrub_secrets(dict(r)) for r in page]

        for page in _iter_paged(
            conn,
            f"""
            SELECT tenant_id, id, owner_user_id, workspace_id, original_filename,
                   declared_media_type, detected_format, content_sha256,
                   byte_length, quarantine_state, created_at, expires_at, revoked_at
            FROM agent.mmi_artifacts
            WHERE tenant_id = %s{art_pred}
            ORDER BY created_at ASC, id ASC
            """,
            (tenant_id, *art_extra),
            batch_size=batch_size,
        ):
            yield "mmi_artifacts", [_scrub_secrets(dict(r)) for r in page]

        # 7. Memory records (RLS requires memory_tenant, memory_owner, memory_task)
        for t_id, o_id in task_refs:
            conn.execute("SELECT set_config('aiagent.memory_tenant', %s, true)", (tenant_id,))
            conn.execute("SELECT set_config('aiagent.memory_owner', %s, true)", (o_id,))
            conn.execute("SELECT set_config('aiagent.memory_task', %s, true)", (t_id,))
            for page in _iter_paged(
                conn,
                """
                SELECT tenant_id, owner_user_id, task_id, id, revision,
                       recipient, consent_basis, observed_at, expires_at,
                       revoked_at, created_at, updated_at
                FROM agent.memory_records
                WHERE tenant_id = %s AND owner_user_id = %s AND task_id = %s
                ORDER BY created_at ASC, id ASC
                """,
                (tenant_id, o_id, t_id),
                batch_size=batch_size,
            ):
                yield "memory_records", [_scrub_secrets(dict(r)) for r in page]

        # 8. Audit records
        if subject_type == "tenant":
            audit_sql = """
                SELECT tenant_id, id, subject_ref, action_code, target_type,
                       target_ref, redacted_detail_json, recorded_at
                FROM agent.audit_records
                WHERE tenant_id = %s
                ORDER BY recorded_at ASC, id ASC
            """
            audit_params: tuple[Any, ...] = (tenant_id,)
        else:
            audit_sql = """
                SELECT tenant_id, id, subject_ref, action_code, target_type,
                       target_ref, redacted_detail_json, recorded_at
                FROM agent.audit_records
                WHERE tenant_id = %s AND (subject_ref = %s OR target_ref = %s)
                ORDER BY recorded_at ASC, id ASC
            """
            audit_params = (tenant_id, subject_id, subject_id)
        for page in _iter_paged(conn, audit_sql, audit_params, batch_size=batch_size):
            yield "audit_records", [_scrub_secrets(dict(r)) for r in page]

        # 9. Legal holds, tombstones, & prior privacy jobs
        for page in _iter_paged(
            conn,
            f"""
            SELECT {_HOLD_SELECT_COLS}
            FROM agent.privacy_legal_holds
            WHERE tenant_id = %s AND (
                (subject_type = %s AND subject_id = %s)
                OR (subject_type = 'tenant' AND subject_id = %s)
            )
            ORDER BY placed_at ASC, id ASC
            """,
            (tenant_id, subject_type, subject_id, tenant_id),
            batch_size=batch_size,
        ):
            yield "legal_holds", [_scrub_secrets(_serialize_hold(r)) for r in page]

        for page in _iter_paged(
            conn,
            f"""
            SELECT {_JOB_SELECT_COLS}
            FROM agent.privacy_jobs
            WHERE tenant_id = %s AND id <> %s
              AND (subject_type = %s AND subject_id = %s)
            ORDER BY created_at ASC, id ASC
            """,
            (tenant_id, job_id, subject_type, subject_id),
            batch_size=batch_size,
        ):
            yield "privacy_jobs", [_scrub_secrets(_serialize_job(r)) for r in page]

        # 10. Erasure tombstones (pg_privacy_erasure_tombstones)
        if _can_query_table(conn, "agent.privacy_erasure_tombstones", "SELECT"):
            if subject_type == "tenant":
                tomb_sql = """
                    SELECT id, tenant_id, subject_type, subject_id, store_id,
                           erased_at, job_id, receipt_sha256
                    FROM agent.privacy_erasure_tombstones
                    WHERE tenant_id = %s
                    ORDER BY erased_at ASC, id ASC
                """
                tomb_params: tuple[Any, ...] = (tenant_id,)
            else:
                tomb_sql = """
                    SELECT id, tenant_id, subject_type, subject_id, store_id,
                           erased_at, job_id, receipt_sha256
                    FROM agent.privacy_erasure_tombstones
                    WHERE tenant_id = %s AND subject_type = %s AND subject_id = %s
                    ORDER BY erased_at ASC, id ASC
                """
                tomb_params = (tenant_id, subject_type, subject_id)
            for page in _iter_paged(conn, tomb_sql, tomb_params, batch_size=batch_size):
                yield "privacy_erasure_tombstones", [_scrub_secrets(dict(r)) for r in page]

        # 11. Persistent goals (pg_persistent_goals)
        if _can_query_table(conn, "agent.persistent_goals", "SELECT"):
            for page in _iter_paged(
                conn,
                f"""
                SELECT tenant_id, id, owner_user_id, workspace_id, objective,
                       constraints_json, budget_micro_usd, reserved_micro_usd,
                       spent_micro_usd, progress, revision, state, active_task_id,
                       goal_kind, target_cycles, completed_cycles, priority,
                       next_eval_at, deadline_at, created_at, updated_at
                FROM agent.persistent_goals
                WHERE tenant_id = %s{art_pred}
                ORDER BY created_at ASC, id ASC
                """,
                (tenant_id, *art_extra),
                batch_size=batch_size,
            ):
                yield "persistent_goals", [_scrub_secrets(dict(r)) for r in page]

        # 12. Intelligence assessments & evidence (pg_intel_evidence)
        if _can_query_table(conn, "agent.intel_assessments", "SELECT"):
            for page in _iter_paged(
                conn,
                f"""
                SELECT tenant_id, id, owner_user_id, workspace_id, kind, entity_id,
                       mapping_revision, input_digest, status, payload_json,
                       stale_reason, invalidated_at, created_at
                FROM agent.intel_assessments
                WHERE tenant_id = %s{art_pred}
                ORDER BY created_at ASC, id ASC
                """,
                (tenant_id, *art_extra),
                batch_size=batch_size,
            ):
                yield "intel_evidence", [_scrub_secrets(dict(r)) for r in page]

        # 13. Event subscriptions & automation watches (pg_event_subscriptions_and_watches; secrets excluded)
        if _can_query_table(conn, "agent.event_subscriptions", "SELECT"):
            for page in _iter_paged(
                conn,
                f"""
                SELECT tenant_id, id, owner_user_id, workspace_id, subscription_ref,
                       provider, transport, provider_stable_identity, display_hint,
                       event_types_json, filter_rules_json, goal_template, profile_code,
                       purpose, consent_ref, status, eligibility_state, revision,
                       generation, last_delivery_at, last_dispatch_at, last_error_code,
                       created_at, updated_at, revoked_at
                FROM agent.event_subscriptions
                WHERE tenant_id = %s{art_pred}
                ORDER BY created_at ASC, id ASC
                """,
                (tenant_id, *art_extra),
                batch_size=batch_size,
            ):
                yield (
                    "event_subscriptions_and_watches",
                    [_scrub_secrets({"record_kind": "event_subscription", **dict(r)}) for r in page],
                )

        if _can_query_table(conn, "agent.automation_watches", "SELECT"):
            for page in _iter_paged(
                conn,
                f"""
                SELECT tenant_id, watch_id, owner_user_id, workspace_id, revision,
                       max_occurrences, timezone_id, start_utc, active, target_url,
                       profile_code, auto_dispatch_enabled, created_at, updated_at
                FROM agent.automation_watches
                WHERE tenant_id = %s{art_pred}
                ORDER BY created_at ASC, watch_id ASC
                """,
                (tenant_id, *art_extra),
                batch_size=batch_size,
            ):
                yield (
                    "event_subscriptions_and_watches",
                    [_scrub_secrets({"record_kind": "automation_watch", **dict(r)}) for r in page],
                )

        # 14. Connector credentials metadata (pg_connector_credentials; metadata-only, NEVER secrets)
        if _can_query_table(conn, "agent.connector_connections", "SELECT"):
            for page in _iter_paged(
                conn,
                f"""
                SELECT tenant_id, id, owner_user_id, workspace_id, provider_id,
                       bound_origin, granted_scopes, status, enabled,
                       last_error_code, last_health_at, last_observed_at,
                       version, created_at, updated_at, revoked_at
                FROM agent.connector_connections
                WHERE tenant_id = %s{art_pred}
                ORDER BY created_at ASC, id ASC
                """,
                (tenant_id, *art_extra),
                batch_size=batch_size,
            ):
                yield (
                    "connector_credentials",
                    [_scrub_secrets({"record_kind": "connector_connection", **dict(r)}) for r in page],
                )

        if _can_query_table(conn, "agent.connector_credential_refs", "SELECT"):
            for page in _iter_paged(
                conn,
                f"""
                SELECT tenant_id, owner_user_id, workspace_id, provider_id,
                       bound_origin, granted_scopes, state,
                       expires_at, created_at, updated_at, revoked_at
                FROM agent.connector_credential_refs
                WHERE tenant_id = %s{art_pred}
                ORDER BY created_at ASC, provider_id ASC
                """,
                (tenant_id, *art_extra),
                batch_size=batch_size,
            ):
                yield (
                    "connector_credentials",
                    [_scrub_secrets({"record_kind": "connector_credential_ref", **dict(r)}) for r in page],
                )

        # 15. Browser sessions & learned actions (pg_browser_sessions; encrypted storage state excluded)
        if _can_query_table(conn, "agent.browser_sessions", "SELECT"):
            if subject_type == "user":
                bs_sql = """
                    SELECT tenant_id, id, owner_user_id, task_id, run_id, goal_revision,
                           mode, state, generation, current_url, takeover_reason,
                           created_at, updated_at, closed_at
                    FROM agent.browser_sessions
                    WHERE tenant_id = %s AND owner_user_id = %s
                    ORDER BY created_at ASC, id ASC
                """
                bs_params: tuple[Any, ...] = (tenant_id, subject_id)
            elif subject_type == "workspace":
                if task_ids:
                    bs_sql = """
                        SELECT tenant_id, id, owner_user_id, task_id, run_id, goal_revision,
                               mode, state, generation, current_url, takeover_reason,
                               created_at, updated_at, closed_at
                        FROM agent.browser_sessions
                        WHERE tenant_id = %s AND task_id = ANY(%s::uuid[])
                        ORDER BY created_at ASC, id ASC
                    """
                    bs_params = (tenant_id, task_ids)
                else:
                    bs_sql = ""
                    bs_params = ()
            else:
                bs_sql = """
                    SELECT tenant_id, id, owner_user_id, task_id, run_id, goal_revision,
                           mode, state, generation, current_url, takeover_reason,
                           created_at, updated_at, closed_at
                    FROM agent.browser_sessions
                    WHERE tenant_id = %s
                    ORDER BY created_at ASC, id ASC
                """
                bs_params = (tenant_id,)
            if bs_sql:
                for page in _iter_paged(conn, bs_sql, bs_params, batch_size=batch_size):
                    yield (
                        "browser_sessions",
                        [_scrub_secrets({"record_kind": "browser_session", **dict(r)}) for r in page],
                    )

        if _can_query_table(conn, "agent.learned_browser_actions", "SELECT"):
            for page in _iter_paged(
                conn,
                f"""
                SELECT tenant_id, id, owner_user_id, workspace_id, origin,
                       action_name, dom_fingerprint, active, expires_at,
                       created_at, updated_at
                FROM agent.learned_browser_actions
                WHERE tenant_id = %s{art_pred}
                ORDER BY created_at ASC, id ASC
                """,
                (tenant_id, *art_extra),
                batch_size=batch_size,
            ):
                yield (
                    "browser_sessions",
                    [_scrub_secrets({"record_kind": "learned_browser_action", **dict(r)}) for r in page],
                )

        # 16. Devices & consents (pg_devices; pairing tokens and public key digests excluded)
        if _can_query_table(conn, "agent.device_identities", "SELECT"):
            for page in _iter_paged(
                conn,
                f"""
                SELECT tenant_id, id, owner_user_id, workspace_id, device_id,
                       display_name, origin, online, paused, emergency_stopped,
                       revoked, last_seen_at, created_at, updated_at
                FROM agent.device_identities
                WHERE tenant_id = %s{art_pred}
                ORDER BY created_at ASC, id ASC
                """,
                (tenant_id, *art_extra),
                batch_size=batch_size,
            ):
                yield "devices", [_scrub_secrets({"record_kind": "device_identity", **dict(r)}) for r in page]

        if _can_query_table(conn, "agent.device_consents", "SELECT"):
            for page in _iter_paged(
                conn,
                f"""
                SELECT tenant_id, id, owner_user_id, workspace_id, device_id,
                       capability_kind, target_scope_json, granted, consent_version,
                       expires_at, revoked_at, updated_at
                FROM agent.device_consents
                WHERE tenant_id = %s{art_pred}
                ORDER BY updated_at ASC, id ASC
                """,
                (tenant_id, *art_extra),
                batch_size=batch_size,
            ):
                yield "devices", [_scrub_secrets({"record_kind": "device_consent", **dict(r)}) for r in page]

        # 17. Notifications & outbox metadata (pg_notifications_and_outbox; secrets excluded)
        if _can_query_table(conn, "agent.notification_bindings", "SELECT"):
            for page in _iter_paged(
                conn,
                f"""
                SELECT tenant_id, id, owner_user_id, workspace_id, channel, label,
                       destination_scheme, destination_host, destination_port,
                       redacted_target, binding_version, consent_granted,
                       consent_version, quiet_start_hour, quiet_end_hour,
                       timezone_id, opted_out_at, revoked_at, created_at, updated_at
                FROM agent.notification_bindings
                WHERE tenant_id = %s{art_pred}
                ORDER BY created_at ASC, id ASC
                """,
                (tenant_id, *art_extra),
                batch_size=batch_size,
            ):
                yield (
                    "notifications_and_outbox",
                    [_scrub_secrets({"record_kind": "notification_binding", **dict(r)}) for r in page],
                )

        if _can_query_table(conn, "agent.notification_digest_queue", "SELECT"):
            if subject_type == "user":
                nd_sql = """
                    SELECT tenant_id, id, owner_user_id, destination_id, intent,
                           title, body, user_required, action, priority,
                           suppression_reason, expires_at, created_at, flushed_at
                    FROM agent.notification_digest_queue
                    WHERE tenant_id = %s AND owner_user_id = %s
                    ORDER BY created_at ASC, id ASC
                """
                nd_params: tuple[Any, ...] = (tenant_id, subject_id)
            elif subject_type == "workspace":
                if owner_ids:
                    nd_sql = """
                        SELECT tenant_id, id, owner_user_id, destination_id, intent,
                               title, body, user_required, action, priority,
                               suppression_reason, expires_at, created_at, flushed_at
                        FROM agent.notification_digest_queue
                        WHERE tenant_id = %s AND owner_user_id = ANY(%s::uuid[])
                        ORDER BY created_at ASC, id ASC
                    """
                    nd_params = (tenant_id, owner_ids)
                else:
                    nd_sql = ""
                    nd_params = ()
            else:
                nd_sql = """
                    SELECT tenant_id, id, owner_user_id, destination_id, intent,
                           title, body, user_required, action, priority,
                           suppression_reason, expires_at, created_at, flushed_at
                    FROM agent.notification_digest_queue
                    WHERE tenant_id = %s
                    ORDER BY created_at ASC, id ASC
                """
                nd_params = (tenant_id,)
            if nd_sql:
                for page in _iter_paged(conn, nd_sql, nd_params, batch_size=batch_size):
                    yield (
                        "notifications_and_outbox",
                        [_scrub_secrets({"record_kind": "notification_digest_queue", **dict(r)}) for r in page],
                    )

    def execute_dsar_export_job(
        self,
        tenant_id: str,
        job_id: str,
        *,
        blob_root: Path | None = None,
        batch_size: int = DEFAULT_DSAR_BATCH_SIZE,
        max_output_bytes: int = DEFAULT_DSAR_MAX_OUTPUT_BYTES,
        artifact_ttl_hours: int = DEFAULT_DSAR_ARTIFACT_TTL_HOURS,
        lease_owner: str = "dsar-worker",
        resource_governor: ResourceGovernor | None = None,
        include_inline_bundle: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Execute a queued or lease-expired DSAR export job via bounded streaming gzip JSONL."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        jid = _validate_uuid(job_id, "job_id")
        eff_batch = max(1, min(int(batch_size), 2000))
        eff_max_bytes = max(256, int(max_output_bytes))
        effective_now = _ensure_utc(now)

        lease = None
        if resource_governor is not None:
            try:
                lease = resource_governor.admit(
                    "parser",
                    owner_key=f"{tid}:dsar_export",
                    task_id=jid,
                    run_id=jid,
                    lease_epoch=1,
                )
            except ResourceExhaustedError as exc:
                metrics.record_privacy_job("dsar_export", "deferred")
                return {
                    "jobId": jid,
                    "status": "queued",
                    "deferred": True,
                    "reason": exc.reason,
                    "retryAfterS": exc.retry_after_s,
                }

        try:
            # Claim job with row lock
            with self._db.tx(tenant=tid) as conn:
                row = conn.execute(
                    f"""
                    SELECT {_JOB_SELECT_COLS}
                    FROM agent.privacy_jobs
                    WHERE tenant_id = %s AND id = %s AND kind = 'dsar_export'
                    FOR UPDATE
                    """,
                    (tid, jid),
                ).fetchone()
                if row is None:
                    raise PrivacyNotFoundError("PRIVACY_JOB_NOT_FOUND", f"DSAR export job {jid} not found")
                cur_status = str(row["status"])
                if cur_status == "cancelled" or row.get("cancel_requested_at") is not None:
                    updated_c = conn.execute(
                        f"""
                        UPDATE agent.privacy_jobs
                        SET status = 'cancelled', completed_at = COALESCE(completed_at, now()),
                            lease_owner = NULL, lease_expires_at = NULL
                        WHERE tenant_id = %s AND id = %s
                        RETURNING {_JOB_SELECT_COLS}
                        """,
                        (tid, jid),
                    ).fetchone()
                    assert updated_c is not None
                    return {"jobId": jid, "status": "cancelled", "job": _serialize_job(updated_c)}
                if cur_status == "completed":
                    job_dict = _serialize_job(row)
                    receipt = dict(row.get("receipt_json") or {})
                    return {
                        "jobId": jid,
                        "status": "completed",
                        "job": job_dict,
                        "receipt": receipt,
                        "bundleSha256": receipt.get("bundleSha256") or row.get("artifact_sha256"),
                        "artifactPath": row.get("artifact_path"),
                        "artifactBytes": row.get("artifact_bytes"),
                        "artifactExpiresAt": _iso(row.get("artifact_expires_at")),
                    }
                if cur_status == "running":
                    lease_exp = row.get("lease_expires_at")
                    if lease_exp is not None and _ensure_utc(lease_exp) > effective_now:
                        raise PrivacyConflictError("DSAR_JOB_IN_PROGRESS", f"DSAR job {jid} is actively leased")
                elif cur_status != "queued":
                    raise PrivacyConflictError(
                        "DSAR_JOB_INVALID_STATE", f"Cannot execute DSAR job from status '{cur_status}'"
                    )

                stype = _validate_subject_type(str(row["subject_type"]))
                sid = str(row["subject_id"])
                aid = str(row["created_by"])
                lease_until = effective_now + timedelta(seconds=DEFAULT_LEASE_SECONDS)
                conn.execute(
                    """
                    UPDATE agent.privacy_jobs
                    SET status = 'running',
                        started_at = COALESCE(started_at, now()),
                        lease_owner = %s,
                        lease_expires_at = %s
                    WHERE tenant_id = %s AND id = %s
                    """,
                    (lease_owner, lease_until, tid, jid),
                )

            export_root = _default_export_root(blob_root)
            target_dir = export_root / tid
            target_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = target_dir / f"{jid}.jsonl.gz.tmp"
            final_path = target_dir / f"{jid}.jsonl.gz"

            record_counts: dict[str, int] = {store_key: 0 for store_key in DSAR_EXPORT_STORE_KEYS.values()}
            record_counts["legal_holds"] = 0
            seen_stores: set[str] = set()
            processed_records = 0
            uncompressed_bytes = 0
            stream_hasher = hashlib.sha256()
            cancelled = False

            try:
                with gzip.open(tmp_path, mode="wb", compresslevel=6) as gz_out:
                    header_line = (
                        _canonical_json(
                            {
                                "type": "header",
                                "exportVersion": "2.0",
                                "jobId": jid,
                                "tenantId": tid,
                                "subjectType": stype,
                                "subjectId": sid,
                                "generatedAt": effective_now.isoformat(),
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                    gz_out.write(header_line)
                    stream_hasher.update(header_line)
                    uncompressed_bytes += len(header_line)

                    with self._db.tx(tenant=tid) as read_conn:
                        for store_key, batch in self._iter_dsar_store_batches(
                            read_conn, tid, stype, sid, jid, batch_size=eff_batch
                        ):
                            if self._is_cancel_requested(tid, jid):
                                cancelled = True
                                break
                            seen_stores.add(store_key)
                            for rec in batch:
                                line = (
                                    _canonical_json({"type": "record", "store": store_key, "record": rec}) + "\n"
                                ).encode("utf-8")
                                uncompressed_bytes += len(line)
                                if uncompressed_bytes > eff_max_bytes:
                                    raise PrivacyError(
                                        "DSAR_OUTPUT_QUOTA_EXCEEDED",
                                        f"DSAR export exceeded max_output_bytes ({eff_max_bytes})",
                                        http_status=413,
                                        detail={"maxOutputBytes": eff_max_bytes, "bytesWritten": uncompressed_bytes},
                                    )
                                gz_out.write(line)
                                stream_hasher.update(line)
                                record_counts[store_key] = record_counts.get(store_key, 0) + 1
                                processed_records += 1

                            # Persist progress checkpoint
                            progress = {
                                "processedRecords": processed_records,
                                "processedStores": len(seen_stores),
                                "bytesWritten": uncompressed_bytes,
                            }
                            with self._db.tx(tenant=tid) as prog_conn:
                                prog_conn.execute(
                                    "UPDATE agent.privacy_jobs SET progress_json = %s::jsonb WHERE tenant_id = %s AND id = %s",
                                    (json.dumps(progress), tid, jid),
                                )

                if cancelled:
                    tmp_path.unlink(missing_ok=True)
                    with self._db.tx(tenant=tid) as conn:
                        updated_c = conn.execute(
                            f"""
                            UPDATE agent.privacy_jobs
                            SET status = 'cancelled',
                                lease_owner = NULL,
                                lease_expires_at = NULL,
                                completed_at = now()
                            WHERE tenant_id = %s AND id = %s
                            RETURNING {_JOB_SELECT_COLS}
                            """,
                            (tid, jid),
                        ).fetchone()
                        assert updated_c is not None
                    metrics.record_privacy_job("dsar_export", "cancelled")
                    return {"jobId": jid, "status": "cancelled", "job": _serialize_job(updated_c)}

                tmp_path.replace(final_path)
            except PrivacyError as exc:
                tmp_path.unlink(missing_ok=True)
                with self._db.tx(tenant=tid) as conn:
                    conn.execute(
                        """
                        UPDATE agent.privacy_jobs
                        SET status = 'failed',
                            error_code = %s,
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            completed_at = now()
                        WHERE tenant_id = %s AND id = %s
                        """,
                        (exc.code, tid, jid),
                    )
                metrics.record_privacy_job("dsar_export", "failed")
                raise

            # Compute compressed artifact digest & size
            art_hasher = hashlib.sha256()
            artifact_bytes = 0
            with final_path.open("rb") as f_in:
                while True:
                    chunk = f_in.read(65536)
                    if not chunk:
                        break
                    art_hasher.update(chunk)
                    artifact_bytes += len(chunk)
            artifact_sha256 = art_hasher.hexdigest()
            bundle_sha256 = stream_hasher.hexdigest()
            artifact_expires_at = effective_now + timedelta(hours=max(1, int(artifact_ttl_hours)))

            final_progress = {
                "processedRecords": processed_records,
                "processedStores": len(seen_stores),
                "bytesWritten": uncompressed_bytes,
                "compressedBytes": artifact_bytes,
            }
            receipt = {
                "jobId": jid,
                "kind": "dsar_export",
                "tenantId": tid,
                "subjectType": stype,
                "subjectId": sid,
                "actorId": aid,
                "recordCounts": record_counts,
                "totalRecords": processed_records,
                "bundleSha256": bundle_sha256,
                "artifactSha256": artifact_sha256,
                "artifactBytes": artifact_bytes,
                "uncompressedBytes": uncompressed_bytes,
                "artifactExpiresAt": artifact_expires_at.isoformat(),
                "exportedAt": effective_now.isoformat(),
            }

            with self._db.tx(tenant=tid) as conn:
                updated = conn.execute(
                    f"""
                    UPDATE agent.privacy_jobs
                    SET status = 'completed',
                        receipt_json = %s::jsonb,
                        progress_json = %s::jsonb,
                        artifact_path = %s,
                        artifact_sha256 = %s,
                        artifact_bytes = %s,
                        artifact_expires_at = %s,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        completed_at = now()
                    WHERE tenant_id = %s AND id = %s
                    RETURNING {_JOB_SELECT_COLS}
                    """,
                    (
                        json.dumps(receipt),
                        json.dumps(final_progress),
                        str(final_path),
                        artifact_sha256,
                        artifact_bytes,
                        artifact_expires_at,
                        tid,
                        jid,
                    ),
                ).fetchone()
                assert updated is not None
                job_dict = _serialize_job(updated)

            metrics.record_privacy_job("dsar_export", "completed")
            result: dict[str, Any] = {
                "jobId": jid,
                "status": "completed",
                "subjectType": stype,
                "subjectId": sid,
                "job": job_dict,
                "receipt": receipt,
                "progress": final_progress,
                "bundleSha256": bundle_sha256,
                "artifactSha256": artifact_sha256,
                "artifactBytes": artifact_bytes,
                "artifactExpiresAt": artifact_expires_at.isoformat(),
                "downloadPath": f"/v1/privacy/dsar/{jid}/download",
            }
            if include_inline_bundle and uncompressed_bytes <= DEFAULT_INLINE_BUNDLE_MAX_BYTES:
                hydrated: dict[str, list[dict[str, Any]]] = {k: [] for k in record_counts}
                with gzip.open(final_path, mode="rt", encoding="utf-8") as gz_in:
                    for raw_line in gz_in:
                        obj = json.loads(raw_line)
                        if obj.get("type") == "record":
                            hydrated.setdefault(str(obj["store"]), []).append(obj["record"])
                result["bundle"] = {
                    "exportVersion": "2.0",
                    "jobId": jid,
                    "tenantId": tid,
                    "subjectType": stype,
                    "subjectId": sid,
                    "generatedAt": effective_now.isoformat(),
                    "recordCounts": record_counts,
                    "records": hydrated,
                }
            return result
        finally:
            if resource_governor is not None and lease is not None:
                resource_governor.release(lease, run_id=jid, lease_epoch=1)

    def create_dsar_export(
        self,
        tenant_id: str,
        subject_type: str,
        subject_id: str,
        actor_id: str,
        *,
        workspace_id: str | None = None,
        blob_root: Path | None = None,
        async_mode: bool = False,
        batch_size: int = DEFAULT_DSAR_BATCH_SIZE,
        max_output_bytes: int = DEFAULT_DSAR_MAX_OUTPUT_BYTES,
        artifact_ttl_hours: int = DEFAULT_DSAR_ARTIFACT_TTL_HOURS,
        resource_governor: ResourceGovernor | None = None,
        include_inline_bundle: bool = True,
    ) -> dict[str, Any]:
        """Enqueue a durable DSAR export job; execute streaming export immediately unless async_mode=True."""
        enqueued = self.enqueue_dsar_export(
            tenant_id,
            subject_type,
            subject_id,
            actor_id,
            workspace_id=workspace_id,
        )
        if async_mode:
            return enqueued
        return self.execute_dsar_export_job(
            tenant_id,
            enqueued["jobId"],
            blob_root=blob_root,
            batch_size=batch_size,
            max_output_bytes=max_output_bytes,
            artifact_ttl_hours=artifact_ttl_hours,
            resource_governor=resource_governor,
            include_inline_bundle=include_inline_bundle,
        )

    def cancel_dsar_export(
        self,
        tenant_id: str,
        job_id: str,
        actor_id: str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Cancel a queued or running DSAR export job after live DB authority verification."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        jid = _validate_uuid(job_id, "job_id")
        aid = _validate_uuid(actor_id, "actor_id")
        wid = _validate_optional_uuid(workspace_id, "workspace_id")
        with self._db.tx(tenant=tid) as conn:
            row = conn.execute(
                f"""
                SELECT {_JOB_SELECT_COLS}
                FROM agent.privacy_jobs
                WHERE tenant_id = %s AND id = %s AND kind = 'dsar_export'
                FOR UPDATE
                """,
                (tid, jid),
            ).fetchone()
            if row is None:
                raise PrivacyNotFoundError("PRIVACY_JOB_NOT_FOUND", f"DSAR export job {jid} not found")
            self._verify_actor_authority(
                conn,
                tid,
                aid,
                workspace_id=wid,
                subject_type=str(row["subject_type"]),
                subject_id=str(row["subject_id"]),
                job_created_by=str(row["created_by"]),
                job_workspace_id=str(row["workspace_id"]) if row.get("workspace_id") is not None else None,
            )
            status = str(row["status"])
            if status in ("completed", "failed", "cancelled"):
                raise PrivacyConflictError("DSAR_JOB_ALREADY_TERMINAL", f"DSAR job {jid} is already '{status}'")
            if status == "queued":
                updated = conn.execute(
                    f"""
                    UPDATE agent.privacy_jobs
                    SET status = 'cancelled',
                        cancel_requested_at = now(),
                        completed_at = now(),
                        lease_owner = NULL,
                        lease_expires_at = NULL
                    WHERE tenant_id = %s AND id = %s
                    RETURNING {_JOB_SELECT_COLS}
                    """,
                    (tid, jid),
                ).fetchone()
            else:
                updated = conn.execute(
                    f"""
                    UPDATE agent.privacy_jobs
                    SET cancel_requested_at = COALESCE(cancel_requested_at, now())
                    WHERE tenant_id = %s AND id = %s
                    RETURNING {_JOB_SELECT_COLS}
                    """,
                    (tid, jid),
                ).fetchone()
            assert updated is not None
            self._record_privacy_audit(
                conn,
                tenant_id=tid,
                actor_id=aid,
                action_code="PRIVACY_DSAR_CANCELLED",
                target_type="privacy_job",
                target_ref=jid,
                detail={"previousStatus": status, "newStatus": str(updated["status"])},
            )
            job_dict = _serialize_job(updated)
        return {"jobId": jid, "status": job_dict["status"], "job": job_dict}

    def open_dsar_download(
        self,
        tenant_id: str,
        job_id: str,
        actor_id: str,
        *,
        workspace_id: str | None = None,
        blob_root: Path | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Authorize and validate a completed DSAR artifact for streaming download."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        jid = _validate_uuid(job_id, "job_id")
        aid = _validate_uuid(actor_id, "actor_id")
        wid = _validate_optional_uuid(workspace_id, "workspace_id")
        effective_now = _ensure_utc(now)

        with self._db.tx(tenant=tid) as conn:
            row = conn.execute(
                f"""
                SELECT {_JOB_SELECT_COLS}
                FROM agent.privacy_jobs
                WHERE tenant_id = %s AND id = %s AND kind = 'dsar_export'
                """,
                (tid, jid),
            ).fetchone()
            if row is None:
                raise PrivacyNotFoundError("PRIVACY_JOB_NOT_FOUND", f"DSAR export job {jid} not found")
            self._verify_actor_authority(
                conn,
                tid,
                aid,
                workspace_id=wid,
                subject_type=str(row["subject_type"]),
                subject_id=str(row["subject_id"]),
                job_created_by=str(row["created_by"]),
                job_workspace_id=str(row["workspace_id"]) if row.get("workspace_id") is not None else None,
            )

        if str(row["status"]) != "completed":
            raise PrivacyConflictError(
                "DSAR_ARTIFACT_NOT_READY",
                f"DSAR job {jid} is in status '{row['status']}', not completed",
            )
        exp = row.get("artifact_expires_at")
        if exp is not None and _ensure_utc(exp) <= effective_now:
            raise PrivacyError("DSAR_ARTIFACT_EXPIRED", "DSAR export artifact has expired", http_status=410)

        raw_path = row.get("artifact_path")
        if not raw_path:
            raise PrivacyNotFoundError("DSAR_ARTIFACT_MISSING", "DSAR export artifact path is missing")
        export_root = _default_export_root(blob_root)
        artifact_path = Path(str(raw_path)).resolve()
        try:
            artifact_path.relative_to(export_root)
        except ValueError as exc:
            raise PrivacyForbiddenError(
                "DSAR_ARTIFACT_PATH_INVALID", "DSAR artifact path is outside export root"
            ) from exc
        if not artifact_path.exists() or not artifact_path.is_file():
            raise PrivacyNotFoundError("DSAR_ARTIFACT_MISSING", "DSAR export artifact file not found on disk")

        return {
            "jobId": jid,
            "path": artifact_path,
            "filename": f"dsar-{jid}.jsonl.gz",
            "sha256": str(row.get("artifact_sha256") or ""),
            "bytes": int(row.get("artifact_bytes") or artifact_path.stat().st_size),
            "expiresAt": _iso(exp),
        }

    # ------------------------------------------------------------------
    # R16-01 & R16-02 — Durable Two-Step Multi-Store Erasure
    # ------------------------------------------------------------------

    def preview_erasure(
        self,
        tenant_id: str,
        subject_type: str,
        subject_id: str,
        actor_id: str,
        *,
        workspace_id: str | None = None,
        blob_root: Path | None = None,
        confirm_ttl_seconds: int = DEFAULT_CONFIRM_TTL_SECONDS,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Preview multi-store erasure, checking active legal holds and issuing a bound expiring confirm token."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        stype = _validate_subject_type(subject_type)
        sid = _validate_uuid(subject_id, "subject_id")
        aid = _validate_uuid(actor_id, "actor_id")
        wid = _validate_optional_uuid(workspace_id, "workspace_id")
        if stype == "tenant" and sid != tid:
            raise PrivacyValidationError(
                "TENANT_SUBJECT_MISMATCH",
                "For subject_type='tenant', subject_id must match caller tenant_id",
            )
        effective_now = _ensure_utc(now)
        ttl_s = max(1, int(confirm_ttl_seconds))
        expires_at = (effective_now + timedelta(seconds=ttl_s)).replace(microsecond=0)

        job_id = uuid7()
        with self._db.tx(tenant=tid) as conn:
            self._verify_actor_authority(
                conn,
                tid,
                aid,
                workspace_id=wid,
                subject_type=stype,
                subject_id=sid,
            )
            active_holds = self._find_active_legal_holds(conn, tid, stype, sid, now=effective_now)

            counts: dict[str, int] = {
                "ui_messages": 0,
                "ui_notes": 0,
                "web_extraction_artifacts": 0,
                "generated_artifacts": 0,
                "mmi_artifacts": 0,
                "memory_records": 0,
                "memory_semantic_vectors": 0,
            }
            storage_keys: list[str] = []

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
                if _can_query_table(conn, "agent.memory_semantic_vectors", "SELECT"):
                    vec_row = conn.execute(
                        """
                        SELECT count(*) AS cnt
                        FROM agent.memory_semantic_vectors
                        WHERE tenant_id = %s AND owner_user_id = %s AND task_id = %s
                        """,
                        (tid, o_id, t_id),
                    ).fetchone()
                    counts["memory_semantic_vectors"] += int(vec_row["cnt"]) if vec_row else 0
                elif _can_query_table(conn, "agent.memory_index_cursors", "SELECT"):
                    cur_row = conn.execute(
                        """
                        SELECT count(*) AS cnt
                        FROM agent.memory_index_cursors
                        WHERE tenant_id = %s AND owner_user_id = %s AND task_id = %s
                        """,
                        (tid, o_id, t_id),
                    ).fetchone()
                    counts["memory_semantic_vectors"] += int(cur_row["cnt"]) if cur_row else 0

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
                    f"""
                    INSERT INTO agent.privacy_jobs (
                        id, tenant_id, workspace_id, kind, subject_type, subject_id, status,
                        confirm_token_sha256, confirm_token_expires_at, preview_json, receipt_json,
                        error_code, created_by, completed_at
                    )
                    VALUES (%s, %s, %s, 'erasure', %s, %s, 'blocked_legal_hold', NULL, NULL,
                            %s::jsonb, %s::jsonb, 'LEGAL_HOLD_ACTIVE', %s, now())
                    RETURNING {_JOB_SELECT_COLS}
                    """,
                    (job_id, tid, wid, stype, sid, json.dumps(preview), json.dumps(receipt), aid),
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
                    "confirmTokenExpiresAt": None,
                    "job": job_dict,
                }

            confirm_token = "erasure_" + secrets.token_urlsafe(32)
            confirm_token_sha256 = compute_confirm_token_hash(
                confirm_token,
                job_id=job_id,
                tenant_id=tid,
                subject_type=stype,
                subject_id=sid,
                actor_user_id=aid,
                workspace_id=wid,
                expires_at=expires_at,
            )
            row = conn.execute(
                f"""
                INSERT INTO agent.privacy_jobs (
                    id, tenant_id, workspace_id, kind, subject_type, subject_id, status,
                    confirm_token_sha256, confirm_token_expires_at, preview_json, receipt_json, created_by
                )
                VALUES (%s, %s, %s, 'erasure', %s, %s, 'previewed', %s, %s, %s::jsonb, '{{}}'::jsonb, %s)
                RETURNING {_JOB_SELECT_COLS}
                """,
                (job_id, tid, wid, stype, sid, confirm_token_sha256, expires_at, json.dumps(preview), aid),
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
            "confirmTokenExpiresAt": expires_at.isoformat(),
            "job": job_dict,
        }

    def _upsert_erasure_step(
        self,
        conn: psycopg.Connection[Row],
        *,
        tenant_id: str,
        job_id: str,
        store_id: str,
        store_kind: StorageKind,
        status: str,
        attempt_count: int = 0,
        deleted_count: int = 0,
        verified_count: int = 0,
        last_error: str | None = None,
        metadata: dict[str, Any] | None = None,
        lease_owner: str | None = None,
        lease_expires_at: datetime | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO agent.privacy_erasure_steps (
                id, tenant_id, job_id, store_id, store_kind, status,
                attempt_count, lease_owner, lease_expires_at,
                deleted_count, verified_count, last_error, metadata_json, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, now())
            ON CONFLICT (job_id, store_id)
            DO UPDATE SET
                status = EXCLUDED.status,
                attempt_count = EXCLUDED.attempt_count,
                lease_owner = EXCLUDED.lease_owner,
                lease_expires_at = EXCLUDED.lease_expires_at,
                deleted_count = EXCLUDED.deleted_count,
                verified_count = EXCLUDED.verified_count,
                last_error = EXCLUDED.last_error,
                metadata_json = EXCLUDED.metadata_json,
                updated_at = now()
            """,
            (
                uuid7(),
                tenant_id,
                job_id,
                store_id,
                store_kind,
                status,
                attempt_count,
                lease_owner,
                lease_expires_at,
                deleted_count,
                verified_count,
                last_error,
                json.dumps(metadata or {}),
            ),
        )

    def _finish_erasure_steps(
        self,
        tenant_id: str,
        job_id: str,
        *,
        actor_id: str,
        blob_root: Path | None = None,
        lease_owner: str = "erasure-worker",
        now: datetime | None = None,
        blob_unlink_fn: Callable[[Path], None] | None = None,
    ) -> dict[str, Any]:
        """Execute remaining blob steps with lease/retry tracking, verify 0 remaining, write tombstones, and finalize."""
        effective_now = _ensure_utc(now)
        unlink_op: Callable[[Path], None] = blob_unlink_fn or (lambda p: p.unlink(missing_ok=True))

        # 1. Load job & claim any pending/retryable/expired-lease blob step
        pending_rel_blobs: list[str] = []
        blob_step_attempt = 0
        blob_step_max = 5
        blob_step_needs_run = False

        with self._db.tx(tenant=tenant_id) as conn:
            job_row = conn.execute(
                f"SELECT {_JOB_SELECT_COLS} FROM agent.privacy_jobs WHERE tenant_id = %s AND id = %s FOR UPDATE",
                (tenant_id, job_id),
            ).fetchone()
            if job_row is None:
                raise PrivacyNotFoundError("PRIVACY_JOB_NOT_FOUND", f"Erasure job {job_id} not found")
            if str(job_row["status"]) == "completed":
                receipt = dict(job_row.get("receipt_json") or {})
                steps = conn.execute(
                    """
                    SELECT id, tenant_id, job_id, store_id, store_kind, status,
                           attempt_count, max_attempts, lease_owner, lease_expires_at,
                           deleted_count, verified_count, last_error, updated_at
                    FROM agent.privacy_erasure_steps
                    WHERE tenant_id = %s AND job_id = %s
                    ORDER BY created_at ASC, store_id ASC
                    """,
                    (tenant_id, job_id),
                ).fetchall()
                return {
                    "jobId": job_id,
                    "status": "completed",
                    "subjectType": str(job_row["subject_type"]),
                    "subjectId": str(job_row["subject_id"]),
                    "blockedByLegalHold": False,
                    "activeLegalHolds": [],
                    "deletedCounts": dict(receipt.get("deletedCounts") or {}),
                    "deletedBlobs": list(receipt.get("deletedBlobs") or []),
                    "failedBlobs": list(receipt.get("failedBlobs") or []),
                    "receipt": receipt,
                    "receiptSha256": str(receipt.get("receiptSha256") or ""),
                    "steps": [_serialize_step(s) for s in steps],
                    "job": _serialize_job(job_row),
                }

            stype = _validate_subject_type(str(job_row["subject_type"]))
            sid = str(job_row["subject_id"])
            blob_step = conn.execute(
                """
                SELECT id, status, attempt_count, max_attempts, lease_expires_at, metadata_json, deleted_count
                FROM agent.privacy_erasure_steps
                WHERE tenant_id = %s AND job_id = %s AND store_id = 'blob_store_artifacts'
                FOR UPDATE
                """,
                (tenant_id, job_id),
            ).fetchone()
            if blob_step is not None and str(blob_step["status"]) != "completed":
                blob_step_needs_run = True
                blob_step_attempt = int(blob_step["attempt_count"]) + 1
                blob_step_max = int(blob_step["max_attempts"])
                meta = dict(blob_step.get("metadata_json") or {})
                pending_rel_blobs = [str(p) for p in (meta.get("pendingBlobs") or [])]
                lease_until = effective_now + timedelta(seconds=DEFAULT_LEASE_SECONDS)
                conn.execute(
                    """
                    UPDATE agent.privacy_erasure_steps
                    SET status = 'running',
                        attempt_count = %s,
                        lease_owner = %s,
                        lease_expires_at = %s,
                        updated_at = now()
                    WHERE tenant_id = %s AND id = %s
                    """,
                    (blob_step_attempt, lease_owner, lease_until, tenant_id, blob_step["id"]),
                )

        # 2. Execute blob unlinks outside DB transaction (post-commit) and verify 0 remaining
        deleted_blobs: list[str] = []
        failed_blobs: list[str] = []
        remaining_blobs: list[str] = []
        last_error: str | None = None

        if blob_step_needs_run:
            if blob_root is not None and pending_rel_blobs:
                resolved_root = blob_root.resolve()
                for rel in pending_rel_blobs:
                    candidate = (resolved_root / rel).resolve()
                    try:
                        candidate.relative_to(resolved_root)
                    except ValueError:
                        failed_blobs.append(rel)
                        last_error = f"BLOB_PATH_OUTSIDE_ROOT:{rel}"
                        continue
                    try:
                        if candidate.exists():
                            unlink_op(candidate)
                        if candidate.exists():
                            failed_blobs.append(rel)
                            remaining_blobs.append(rel)
                            last_error = f"BLOB_STILL_EXISTS:{rel}"
                        else:
                            deleted_blobs.append(rel)
                    except OSError as exc:
                        failed_blobs.append(rel)
                        remaining_blobs.append(rel)
                        last_error = f"{type(exc).__name__}: {exc}"
            elif pending_rel_blobs and blob_root is None:
                failed_blobs.extend(pending_rel_blobs)
                remaining_blobs.extend(pending_rel_blobs)
                last_error = "BLOB_ROOT_NOT_CONFIGURED"

        # 3. Persist blob step outcome and finalize ONLY when ALL steps are completed & verified_count == 0
        with self._db.tx(tenant=tenant_id) as conn:
            job_row = conn.execute(
                f"SELECT {_JOB_SELECT_COLS} FROM agent.privacy_jobs WHERE tenant_id = %s AND id = %s FOR UPDATE",
                (tenant_id, job_id),
            ).fetchone()
            assert job_row is not None
            stype = _validate_subject_type(str(job_row["subject_type"]))
            sid = str(job_row["subject_id"])

            if blob_step_needs_run:
                prev_row = conn.execute(
                    """
                    SELECT deleted_count, metadata_json
                    FROM agent.privacy_erasure_steps
                    WHERE tenant_id = %s AND job_id = %s AND store_id = 'blob_store_artifacts'
                    FOR UPDATE
                    """,
                    (tenant_id, job_id),
                ).fetchone()
                prev_meta = dict(prev_row.get("metadata_json") or {}) if prev_row else {}
                prev_deleted = list(prev_meta.get("deletedBlobs") or [])
                all_deleted_blobs = sorted(set(prev_deleted) | set(deleted_blobs))

                if failed_blobs or remaining_blobs:
                    next_step_status = "retryable" if blob_step_attempt < blob_step_max else "failed"
                    next_meta = {
                        "pendingBlobs": remaining_blobs,
                        "deletedBlobs": all_deleted_blobs,
                        "failedBlobs": failed_blobs,
                    }
                    conn.execute(
                        """
                        UPDATE agent.privacy_erasure_steps
                        SET status = %s,
                            deleted_count = %s,
                            verified_count = %s,
                            last_error = %s,
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            metadata_json = %s::jsonb,
                            updated_at = now()
                        WHERE tenant_id = %s AND job_id = %s AND store_id = 'blob_store_artifacts'
                        """,
                        (
                            next_step_status,
                            len(all_deleted_blobs),
                            len(remaining_blobs),
                            last_error,
                            json.dumps(next_meta),
                            tenant_id,
                            job_id,
                        ),
                    )
                else:
                    next_meta = {
                        "pendingBlobs": [],
                        "deletedBlobs": all_deleted_blobs,
                        "failedBlobs": [],
                    }
                    conn.execute(
                        """
                        UPDATE agent.privacy_erasure_steps
                        SET status = 'completed',
                            deleted_count = %s,
                            verified_count = 0,
                            last_error = NULL,
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            metadata_json = %s::jsonb,
                            updated_at = now()
                        WHERE tenant_id = %s AND job_id = %s AND store_id = 'blob_store_artifacts'
                        """,
                        (len(all_deleted_blobs), json.dumps(next_meta), tenant_id, job_id),
                    )

            step_rows = conn.execute(
                """
                SELECT id, tenant_id, job_id, store_id, store_kind, status,
                       attempt_count, max_attempts, lease_owner, lease_expires_at,
                       deleted_count, verified_count, last_error, metadata_json, updated_at
                FROM agent.privacy_erasure_steps
                WHERE tenant_id = %s AND job_id = %s
                ORDER BY created_at ASC, store_id ASC
                """,
                (tenant_id, job_id),
            ).fetchall()

            deleted_counts: dict[str, int] = {}
            all_deleted_blobs_final: list[str] = []
            all_failed_blobs_final: list[str] = []
            for sr in step_rows:
                sid_name = str(sr["store_id"])
                if sr["store_kind"] == "postgres":
                    short_key = sid_name.removeprefix("pg_")
                    deleted_counts[short_key] = int(sr["deleted_count"])
                elif sid_name == "blob_store_artifacts":
                    smeta = dict(sr.get("metadata_json") or {})
                    all_deleted_blobs_final = list(smeta.get("deletedBlobs") or [])
                    all_failed_blobs_final = list(smeta.get("failedBlobs") or [])

            all_completed = bool(step_rows) and all(
                str(sr["status"]) == "completed" and int(sr["verified_count"]) == 0 for sr in step_rows
            )
            any_failed_permanent = any(str(sr["status"]) == "failed" for sr in step_rows)

            if not all_completed:
                job_status = "failed" if any_failed_permanent else "partial"
                partial_receipt: dict[str, Any] = {
                    "jobId": job_id,
                    "kind": "erasure",
                    "tenantId": tenant_id,
                    "subjectType": stype,
                    "subjectId": sid,
                    "actorId": actor_id,
                    "partial": True,
                    "deletedCounts": deleted_counts,
                    "totalDeletedRows": sum(deleted_counts.values()),
                    "deletedBlobs": all_deleted_blobs_final,
                    "failedBlobs": all_failed_blobs_final,
                    "completedSteps": [str(sr["store_id"]) for sr in step_rows if str(sr["status"]) == "completed"],
                    "pendingSteps": [str(sr["store_id"]) for sr in step_rows if str(sr["status"]) != "completed"],
                }
                updated = conn.execute(
                    f"""
                    UPDATE agent.privacy_jobs
                    SET status = %s,
                        error_code = %s,
                        receipt_json = %s::jsonb,
                        lease_owner = NULL,
                        lease_expires_at = NULL
                    WHERE tenant_id = %s AND id = %s
                    RETURNING {_JOB_SELECT_COLS}
                    """,
                    (
                        job_status,
                        "BLOB_ERASURE_FAILED" if all_failed_blobs_final else "ERASURE_INCOMPLETE",
                        json.dumps(partial_receipt),
                        tenant_id,
                        job_id,
                    ),
                ).fetchone()
                assert updated is not None
                metrics.record_privacy_job("erasure", job_status)
                return {
                    "jobId": job_id,
                    "status": job_status,
                    "subjectType": stype,
                    "subjectId": sid,
                    "blockedByLegalHold": False,
                    "activeLegalHolds": [],
                    "deletedCounts": deleted_counts,
                    "deletedBlobs": all_deleted_blobs_final,
                    "failedBlobs": all_failed_blobs_final,
                    "receipt": partial_receipt,
                    "receiptSha256": None,
                    "steps": [_serialize_step(sr) for sr in step_rows],
                    "job": _serialize_job(updated),
                }

            # All target stores deleted and verified == 0 -> write immutable receipt + durable tombstones!
            receipt_core: dict[str, Any] = {
                "jobId": job_id,
                "kind": "erasure",
                "tenantId": tenant_id,
                "subjectType": stype,
                "subjectId": sid,
                "actorId": actor_id,
                "deletedCounts": deleted_counts,
                "totalDeletedRows": sum(deleted_counts.values()),
                "deletedBlobs": all_deleted_blobs_final,
                "failedBlobs": [],
                "verifiedStores": [str(sr["store_id"]) for sr in step_rows],
                "completedAt": effective_now.isoformat(),
            }
            receipt_sha256 = sha256_bytes(_canonical_json(receipt_core).encode("utf-8"))
            receipt = {**receipt_core, "receiptSha256": receipt_sha256}

            tombstone_count = 0
            for sr in step_rows:
                cur_ts = conn.execute(
                    """
                    INSERT INTO agent.privacy_erasure_tombstones (
                        id, tenant_id, subject_type, subject_id, store_id, erased_at, job_id, receipt_sha256
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (tenant_id, subject_type, subject_id, store_id, job_id) DO NOTHING
                    """,
                    (uuid7(), tenant_id, stype, sid, str(sr["store_id"]), effective_now, job_id, receipt_sha256),
                )
                tombstone_count += max(0, cur_ts.rowcount)

            updated = conn.execute(
                f"""
                UPDATE agent.privacy_jobs
                SET status = 'completed',
                    error_code = NULL,
                    receipt_json = %s::jsonb,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    completed_at = now()
                WHERE tenant_id = %s AND id = %s
                RETURNING {_JOB_SELECT_COLS}
                """,
                (json.dumps(receipt), tenant_id, job_id),
            ).fetchone()
            assert updated is not None
            self._record_privacy_audit(
                conn,
                tenant_id=tenant_id,
                actor_id=actor_id,
                action_code="PRIVACY_ERASURE_COMPLETED",
                target_type="privacy_job",
                target_ref=job_id,
                detail={
                    "subjectType": stype,
                    "subjectId": sid,
                    "totalDeletedRows": sum(deleted_counts.values()),
                    "deletedBlobCount": len(all_deleted_blobs_final),
                    "tombstoneCount": tombstone_count,
                },
            )
            job_dict = _serialize_job(updated)

        metrics.record_privacy_job("erasure", "completed")
        return {
            "jobId": job_id,
            "status": "completed",
            "subjectType": stype,
            "subjectId": sid,
            "blockedByLegalHold": False,
            "activeLegalHolds": [],
            "deletedCounts": deleted_counts,
            "deletedBlobs": all_deleted_blobs_final,
            "failedBlobs": [],
            "tombstoneCount": tombstone_count,
            "receipt": receipt,
            "receiptSha256": receipt_sha256,
            "steps": [_serialize_step(sr) for sr in step_rows],
            "job": job_dict,
        }

    def confirm_erasure(
        self,
        tenant_id: str,
        job_id: str,
        confirm_token: str,
        actor_id: str,
        *,
        workspace_id: str | None = None,
        blob_root: Path | None = None,
        lease_owner: str = "api-erasure",
        now: datetime | None = None,
        blob_unlink_fn: Callable[[Path], None] | None = None,
        fail_after_db_commit: bool = False,
    ) -> dict[str, Any]:
        """Confirm and execute a previewed erasure job with live RBAC, bound token check, legal-hold lock, and durable steps."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        jid = _validate_uuid(job_id, "job_id")
        aid = _validate_uuid(actor_id, "actor_id")
        wid = _validate_optional_uuid(workspace_id, "workspace_id")
        effective_now = _ensure_utc(now)

        if not isinstance(confirm_token, str) or not confirm_token.strip():
            raise PrivacyValidationError(
                "INVALID_CONFIRM_TOKEN",
                "confirm_token is required",
                http_status=403,
            )

        # Phase 1: Validate authority, bound token, legal holds, and execute DB store steps in one transaction.
        with self._db.tx(tenant=tid) as conn:
            self._acquire_tenant_hold_lock(conn, tid)
            row = conn.execute(
                f"""
                SELECT {_JOB_SELECT_COLS}, confirm_token_sha256
                FROM agent.privacy_jobs
                WHERE tenant_id = %s AND id = %s AND kind = 'erasure'
                FOR UPDATE
                """,
                (tid, jid),
            ).fetchone()
            if row is None:
                raise PrivacyNotFoundError("PRIVACY_JOB_NOT_FOUND", f"Erasure job {jid} not found")

            stype = _validate_subject_type(str(row["subject_type"]))
            sid = str(row["subject_id"])
            job_ws_id = str(row["workspace_id"]) if row.get("workspace_id") is not None else None

            # R16-01: Live DB re-verification of actor active state, role, owner, subject, workspace!
            auth = self._verify_actor_authority(
                conn,
                tid,
                aid,
                workspace_id=wid,
                subject_type=stype,
                subject_id=sid,
                job_created_by=str(row["created_by"]),
                job_workspace_id=job_ws_id,
            )
            # Confirmation token is bound to the preview actor; another user (even admin) cannot confirm someone else's token
            if str(row["created_by"]) != aid:
                raise PrivacyForbiddenError(
                    "ERASURE_ACTOR_MISMATCH",
                    "Erasure confirmation must be executed by the same actor who initiated the preview",
                )

            status = str(row["status"])
            if status == "blocked_legal_hold":
                holds = list((row.get("receipt_json") or {}).get("activeLegalHolds") or [])
                raise PrivacyLegalHoldBlockedError("Erasure job is blocked by an active legal hold", holds=holds)
            if status != "previewed":
                raise PrivacyConflictError(
                    "ERASURE_JOB_INVALID_STATE",
                    f"Erasure job {jid} cannot be confirmed from status '{status}'",
                )

            token_exp = row.get("confirm_token_expires_at")
            if token_exp is not None and effective_now > _ensure_utc(token_exp):
                raise PrivacyValidationError(
                    "CONFIRM_TOKEN_EXPIRED",
                    "Erasure confirmation token has expired",
                    http_status=403,
                )

            stored_hash = row.get("confirm_token_sha256")
            if not isinstance(stored_hash, str) or token_exp is None:
                raise PrivacyValidationError(
                    "INVALID_CONFIRM_TOKEN",
                    "Invalid erasure confirmation token",
                    http_status=403,
                )
            presented_hash = compute_confirm_token_hash(
                confirm_token,
                job_id=jid,
                tenant_id=tid,
                subject_type=stype,
                subject_id=sid,
                actor_user_id=aid,
                workspace_id=wid if wid is not None else job_ws_id,
                expires_at=_ensure_utc(token_exp),
            )
            if not hmac.compare_digest(stored_hash, presented_hash):
                raise PrivacyValidationError(
                    "INVALID_CONFIRM_TOKEN",
                    "Invalid erasure confirmation token",
                    http_status=403,
                )

            # Fail-closed legal hold re-check under tenant advisory lock + FOR SHARE
            active_holds = self._find_active_legal_holds(conn, tid, stype, sid, now=effective_now, for_share=True)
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
                    f"""
                    UPDATE agent.privacy_jobs
                    SET status = 'blocked_legal_hold',
                        confirm_token_sha256 = NULL,
                        error_code = 'LEGAL_HOLD_ACTIVE',
                        receipt_json = %s::jsonb,
                        completed_at = now()
                    WHERE tenant_id = %s AND id = %s
                    RETURNING {_JOB_SELECT_COLS}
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
                    "failedBlobs": [],
                    "receipt": blocked_receipt,
                    "job": job_dict,
                }

            # Transition previewed -> running and consume single-use token IMMEDIATELY
            lease_until = effective_now + timedelta(seconds=DEFAULT_LEASE_SECONDS)
            conn.execute(
                """
                UPDATE agent.privacy_jobs
                SET status = 'running',
                    confirm_token_sha256 = NULL,
                    started_at = COALESCE(started_at, now()),
                    lease_owner = %s,
                    lease_expires_at = %s
                WHERE tenant_id = %s AND id = %s
                """,
                (lease_owner, lease_until, tid, jid),
            )

            # Initialize durable erasure step plan
            storage_keys: list[str] = []
            owner_ids = self._resolve_owner_user_ids(conn, tid, stype, sid)
            ws_filter = " AND workspace_id = %s" if stype == "workspace" else ""
            ws_args: tuple[Any, ...] = (sid,) if stype == "workspace" else ()

            # Step 1: pg_ui_messages
            msg_del = 0
            msg_rem = 0
            for oid in owner_ids:
                conn.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", (oid,))
                cur_m = conn.execute(
                    f"DELETE FROM agent.ui_messages WHERE tenant_id = %s AND owner_user_id = %s{ws_filter}",
                    (tid, oid, *ws_args),
                )
                msg_del += max(0, cur_m.rowcount)
                vr = conn.execute(
                    f"SELECT count(*) AS cnt FROM agent.ui_messages WHERE tenant_id = %s AND owner_user_id = %s{ws_filter}",
                    (tid, oid, *ws_args),
                ).fetchone()
                msg_rem += int(vr["cnt"]) if vr else 0
            self._upsert_erasure_step(
                conn,
                tenant_id=tid,
                job_id=jid,
                store_id="pg_ui_messages",
                store_kind="postgres",
                status="completed" if msg_rem == 0 else "retryable",
                attempt_count=1,
                deleted_count=msg_del,
                verified_count=msg_rem,
            )

            # Step 2: pg_ui_notes
            note_del = 0
            note_rem = 0
            for oid in owner_ids:
                conn.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", (oid,))
                cur_n = conn.execute(
                    f"DELETE FROM agent.ui_notes WHERE tenant_id = %s AND owner_user_id = %s{ws_filter}",
                    (tid, oid, *ws_args),
                )
                note_del += max(0, cur_n.rowcount)
                vr = conn.execute(
                    f"SELECT count(*) AS cnt FROM agent.ui_notes WHERE tenant_id = %s AND owner_user_id = %s{ws_filter}",
                    (tid, oid, *ws_args),
                ).fetchone()
                note_rem += int(vr["cnt"]) if vr else 0
            self._upsert_erasure_step(
                conn,
                tenant_id=tid,
                job_id=jid,
                store_id="pg_ui_notes",
                store_kind="postgres",
                status="completed" if note_rem == 0 else "retryable",
                attempt_count=1,
                deleted_count=note_del,
                verified_count=note_rem,
            )

            # Step 3: pg_web_extraction_artifacts
            art_pred, art_extra = self._subject_predicate(stype, sid)
            cur_w = conn.execute(
                f"DELETE FROM agent.web_extraction_artifacts WHERE tenant_id = %s{art_pred}",
                (tid, *art_extra),
            )
            w_del = max(0, cur_w.rowcount)
            vr_w = conn.execute(
                f"SELECT count(*) AS cnt FROM agent.web_extraction_artifacts WHERE tenant_id = %s{art_pred}",
                (tid, *art_extra),
            ).fetchone()
            w_rem = int(vr_w["cnt"]) if vr_w else 0
            self._upsert_erasure_step(
                conn,
                tenant_id=tid,
                job_id=jid,
                store_id="pg_web_extraction_artifacts",
                store_kind="postgres",
                status="completed" if w_rem == 0 else "retryable",
                attempt_count=1,
                deleted_count=w_del,
                verified_count=w_rem,
            )

            # Step 4: pg_generated_artifacts
            gen_revoked = conn.execute(
                f"""
                UPDATE agent.generated_artifacts
                SET status = 'revoked', revoked_at = now()
                WHERE tenant_id = %s AND revoked_at IS NULL{art_pred}
                RETURNING storage_key
                """,
                (tid, *art_extra),
            ).fetchall()
            storage_keys.extend(str(r["storage_key"]) for r in gen_revoked if r.get("storage_key"))
            vr_g = conn.execute(
                f"SELECT count(*) AS cnt FROM agent.generated_artifacts WHERE tenant_id = %s AND revoked_at IS NULL{art_pred}",
                (tid, *art_extra),
            ).fetchone()
            g_rem = int(vr_g["cnt"]) if vr_g else 0
            self._upsert_erasure_step(
                conn,
                tenant_id=tid,
                job_id=jid,
                store_id="pg_generated_artifacts",
                store_kind="postgres",
                status="completed" if g_rem == 0 else "retryable",
                attempt_count=1,
                deleted_count=len(gen_revoked),
                verified_count=g_rem,
            )

            # Step 5: pg_mmi_artifacts
            mmi_revoked = conn.execute(
                f"""
                UPDATE agent.mmi_artifacts
                SET quarantine_state = 'revoked', revoked_at = now()
                WHERE tenant_id = %s AND revoked_at IS NULL{art_pred}
                RETURNING storage_key
                """,
                (tid, *art_extra),
            ).fetchall()
            storage_keys.extend(str(r["storage_key"]) for r in mmi_revoked if r.get("storage_key"))
            vr_mmi = conn.execute(
                f"SELECT count(*) AS cnt FROM agent.mmi_artifacts WHERE tenant_id = %s AND revoked_at IS NULL{art_pred}",
                (tid, *art_extra),
            ).fetchone()
            mmi_rem = int(vr_mmi["cnt"]) if vr_mmi else 0
            self._upsert_erasure_step(
                conn,
                tenant_id=tid,
                job_id=jid,
                store_id="pg_mmi_artifacts",
                store_kind="postgres",
                status="completed" if mmi_rem == 0 else "retryable",
                attempt_count=1,
                deleted_count=len(mmi_revoked),
                verified_count=mmi_rem,
            )

            # Step 6: pg_memory_records
            mem_del = 0
            mem_rem = 0
            revoked_memories: list[tuple[str, str, str, int]] = []
            task_rows = self._list_subject_tasks(conn, tid, stype, sid)
            for trow in task_rows:
                t_id = str(trow["id"])
                o_id = str(trow["owner_user_id"])
                conn.execute("SELECT set_config('aiagent.memory_tenant', %s, true)", (tid,))
                conn.execute("SELECT set_config('aiagent.memory_owner', %s, true)", (o_id,))
                conn.execute("SELECT set_config('aiagent.memory_task', %s, true)", (t_id,))
                rev_rows = conn.execute(
                    """
                    UPDATE agent.memory_records
                    SET revoked_at = now(),
                        revision = revision + 1,
                        updated_at = now()
                    WHERE tenant_id = %s AND owner_user_id = %s AND task_id = %s AND revoked_at IS NULL
                    RETURNING id, revision
                    """,
                    (tid, o_id, t_id),
                ).fetchall()
                mem_del += len(rev_rows)
                for rr in rev_rows:
                    revoked_memories.append((o_id, t_id, str(rr["id"]), int(rr["revision"])))
                vr_mem = conn.execute(
                    """
                    SELECT count(*) AS cnt FROM agent.memory_records
                    WHERE tenant_id = %s AND owner_user_id = %s AND task_id = %s AND revoked_at IS NULL
                    """,
                    (tid, o_id, t_id),
                ).fetchone()
                mem_rem += int(vr_mem["cnt"]) if vr_mem else 0
            self._upsert_erasure_step(
                conn,
                tenant_id=tid,
                job_id=jid,
                store_id="pg_memory_records",
                store_kind="postgres",
                status="completed" if mem_rem == 0 else "retryable",
                attempt_count=1,
                deleted_count=mem_del,
                verified_count=mem_rem,
            )

            # Step 7: pg_memory_semantic_vectors (direct DELETE when permitted; otherwise cancel pending jobs,
            # enqueue delete index jobs for revoked records, and invalidate index cursors under RLS)
            vec_del = 0
            vec_rem = 0
            can_direct_delete_vectors = _can_query_table(conn, "agent.memory_semantic_vectors", "DELETE")
            for trow in task_rows:
                t_id = str(trow["id"])
                o_id = str(trow["owner_user_id"])
                conn.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", (o_id,))
                conn.execute("SELECT set_config('aiagent.memory_owner', %s, true)", (o_id,))
                if can_direct_delete_vectors:
                    cur_vec = conn.execute(
                        """
                        DELETE FROM agent.memory_semantic_vectors
                        WHERE tenant_id = %s AND owner_user_id = %s AND task_id = %s
                        """,
                        (tid, o_id, t_id),
                    )
                    vec_del += max(0, cur_vec.rowcount)
                    if _can_query_table(conn, "agent.memory_index_cursors", "DELETE"):
                        cur_ic = conn.execute(
                            """
                            DELETE FROM agent.memory_index_cursors
                            WHERE tenant_id = %s AND owner_user_id = %s AND task_id = %s
                            """,
                            (tid, o_id, t_id),
                        )
                        vec_del += max(0, cur_ic.rowcount)
                    if _can_query_table(conn, "agent.memory_index_jobs", "DELETE"):
                        cur_ij = conn.execute(
                            """
                            DELETE FROM agent.memory_index_jobs
                            WHERE tenant_id = %s AND owner_user_id = %s AND task_id = %s
                            """,
                            (tid, o_id, t_id),
                        )
                        vec_del += max(0, cur_ij.rowcount)
                    vr_vec = conn.execute(
                        """
                        SELECT count(*) AS cnt FROM agent.memory_semantic_vectors
                        WHERE tenant_id = %s AND owner_user_id = %s AND task_id = %s
                        """,
                        (tid, o_id, t_id),
                    ).fetchone()
                    vec_rem += int(vr_vec["cnt"]) if vr_vec else 0
                else:
                    if _can_query_table(conn, "agent.memory_index_jobs", "UPDATE"):
                        cur_cancel = conn.execute(
                            """
                            UPDATE agent.memory_index_jobs
                            SET status = 'rejected_stale',
                                last_error_code = 'PRIVACY_ERASURE',
                                lease_owner = NULL,
                                lease_expires_at = NULL,
                                completed_at = now(),
                                updated_at = now()
                            WHERE tenant_id = %s AND owner_user_id = %s AND task_id = %s
                              AND job_kind IN ('upsert', 'reindex')
                              AND status IN ('pending', 'processing')
                            """,
                            (tid, o_id, t_id),
                        )
                        vec_del += max(0, cur_cancel.rowcount)
                    if _can_query_table(conn, "agent.memory_index_cursors", "UPDATE"):
                        cur_cur = conn.execute(
                            """
                            UPDATE agent.memory_index_cursors
                            SET rebuild_requested_at = now(),
                                status = 'degraded',
                                last_error_code = 'PRIVACY_ERASURE',
                                updated_at = now()
                            WHERE tenant_id = %s AND owner_user_id = %s AND task_id = %s
                              AND status <> 'degraded'
                            """,
                            (tid, o_id, t_id),
                        )
                        vec_del += max(0, cur_cur.rowcount)
            if (
                not can_direct_delete_vectors
                and revoked_memories
                and _can_query_table(conn, "agent.memory_index_jobs", "INSERT")
                and _can_query_table(conn, "agent.memory_scope_epochs", "SELECT")
            ):
                for o_id, t_id, mem_id, new_rev in revoked_memories:
                    conn.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", (o_id,))
                    conn.execute("SELECT set_config('aiagent.memory_owner', %s, true)", (o_id,))
                    ep_row = conn.execute(
                        """
                        SELECT source_epoch
                        FROM agent.memory_scope_epochs
                        WHERE tenant_id = %s AND owner_user_id = %s AND task_id = %s
                        """,
                        (tid, o_id, t_id),
                    ).fetchone()
                    if ep_row is not None:
                        cur_ins = conn.execute(
                            """
                            INSERT INTO agent.memory_index_jobs (
                                tenant_id, id, owner_user_id, task_id, memory_id,
                                job_kind, target_revision, target_source_epoch,
                                restore_incarnation, embedding_model_version,
                                status, dedupe_key
                            )
                            VALUES (%s, %s, %s, %s, %s, 'delete', %s, %s, 1, 'privacy-erasure', 'pending', %s)
                            ON CONFLICT (tenant_id, dedupe_key) DO NOTHING
                            """,
                            (
                                tid,
                                uuid7(),
                                o_id,
                                t_id,
                                mem_id,
                                max(1, new_rev),
                                max(1, int(ep_row["source_epoch"])),
                                f"privacy_erasure:{jid}:{mem_id}:{new_rev}",
                            ),
                        )
                        vec_del += max(0, cur_ins.rowcount)
            self._upsert_erasure_step(
                conn,
                tenant_id=tid,
                job_id=jid,
                store_id="pg_memory_semantic_vectors",
                store_kind="postgres",
                status="completed" if vec_rem == 0 else "retryable",
                attempt_count=1,
                deleted_count=vec_del,
                verified_count=vec_rem,
            )

            # Step 8: blob_store_artifacts (recorded as 'pending' for post-commit execution)
            pending_rel: list[str] = []
            if blob_root is not None:
                resolved_root = blob_root.resolve()
                for bp in _discover_subject_blobs(blob_root, tid, stype, sid, storage_keys):
                    try:
                        pending_rel.append(bp.relative_to(resolved_root).as_posix())
                    except ValueError:
                        continue
            self._upsert_erasure_step(
                conn,
                tenant_id=tid,
                job_id=jid,
                store_id="blob_store_artifacts",
                store_kind="blob_store",
                status="pending" if pending_rel else "completed",
                attempt_count=0 if pending_rel else 1,
                deleted_count=0,
                verified_count=len(pending_rel),
                metadata={"pendingBlobs": pending_rel, "deletedBlobs": [], "failedBlobs": []},
            )

            self._record_privacy_audit(
                conn,
                tenant_id=tid,
                actor_id=aid,
                action_code="PRIVACY_ERASURE_CONFIRMED",
                target_type="privacy_job",
                target_ref=jid,
                detail={
                    "subjectType": stype,
                    "subjectId": sid,
                    "actorRole": auth["roleCode"],
                    "pendingBlobCount": len(pending_rel),
                },
            )
            # Commit Transaction 1: DB rows erased, job status is STILL 'running' (NEVER 'completed')!

        if fail_after_db_commit:
            with self._db.tx(tenant=tid) as conn:
                conn.execute(
                    "UPDATE agent.privacy_jobs SET status = 'partial', error_code = 'WORKER_KILLED_AFTER_DB_COMMIT' WHERE tenant_id = %s AND id = %s",
                    (tid, jid),
                )
            raise RuntimeError("SIMULATED_WORKER_KILL_AFTER_DB_COMMIT")

        # Phase 2: Post-commit blob unlink + verification + tombstone + finalization
        return self._finish_erasure_steps(
            tid,
            jid,
            actor_id=aid,
            blob_root=blob_root,
            lease_owner=lease_owner,
            now=effective_now,
            blob_unlink_fn=blob_unlink_fn,
        )

    def resume_erasure_job(
        self,
        tenant_id: str,
        job_id: str,
        actor_id: str | None = None,
        *,
        workspace_id: str | None = None,
        blob_root: Path | None = None,
        lease_owner: str = "erasure-resumer",
        now: datetime | None = None,
        blob_unlink_fn: Callable[[Path], None] | None = None,
        system_worker: bool = False,
    ) -> dict[str, Any]:
        """Idempotently resume a partial, retryable, or lease-expired running erasure job."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        jid = _validate_uuid(job_id, "job_id")
        aid = _validate_optional_uuid(actor_id, "actor_id")
        wid = _validate_optional_uuid(workspace_id, "workspace_id")
        effective_now = _ensure_utc(now)

        with self._db.tx(tenant=tid) as conn:
            self._acquire_tenant_hold_lock(conn, tid)
            row = conn.execute(
                f"SELECT {_JOB_SELECT_COLS} FROM agent.privacy_jobs WHERE tenant_id = %s AND id = %s AND kind = 'erasure' FOR UPDATE",
                (tid, jid),
            ).fetchone()
            if row is None:
                raise PrivacyNotFoundError("PRIVACY_JOB_NOT_FOUND", f"Erasure job {jid} not found")
            effective_actor = aid or str(row["created_by"])
            if not system_worker:
                self._verify_actor_authority(
                    conn,
                    tid,
                    effective_actor,
                    workspace_id=wid,
                    subject_type=str(row["subject_type"]),
                    subject_id=str(row["subject_id"]),
                    job_created_by=str(row["created_by"]),
                    job_workspace_id=str(row["workspace_id"]) if row.get("workspace_id") is not None else None,
                )
            status = str(row["status"])
            if status == "completed":
                # Idempotent return of immutable receipt
                pass
            elif status not in ("partial", "retryable", "running"):
                raise PrivacyConflictError(
                    "ERASURE_JOB_NOT_RESUMABLE",
                    f"Erasure job {jid} cannot be resumed from status '{status}'",
                )

        return self._finish_erasure_steps(
            tid,
            jid,
            actor_id=effective_actor,
            blob_root=blob_root,
            lease_owner=lease_owner,
            now=effective_now,
            blob_unlink_fn=blob_unlink_fn,
        )

    # ------------------------------------------------------------------
    # R16-05 — Legal Hold Lifecycle (Expiry, Scope Propagation, Audit)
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
        expires_at: datetime | None = None,
        scope_propagation: str = "cascade",
    ) -> dict[str, Any]:
        """Place a new active legal hold on a user, workspace, or tenant."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        stype = _validate_subject_type(subject_type)
        sid = _validate_uuid(subject_id, "subject_id")
        aid = _validate_uuid(actor_id, "actor_id")
        prop = _validate_scope_propagation(scope_propagation)
        if stype == "tenant" and sid != tid:
            raise PrivacyValidationError(
                "TENANT_SUBJECT_MISMATCH",
                "For subject_type='tenant', subject_id must match caller tenant_id",
            )
        clean_reason = reason.strip() if isinstance(reason, str) else ""
        if not clean_reason:
            raise PrivacyValidationError("INVALID_REASON", "Legal hold reason must be non-empty")

        exp_utc = _ensure_utc(expires_at) if expires_at is not None else None
        hold_id = uuid7()
        meta_json = json.dumps(metadata or {})
        with self._db.tx(tenant=tid) as conn:
            self._acquire_tenant_hold_lock(conn, tid)
            row = conn.execute(
                f"""
                INSERT INTO agent.privacy_legal_holds (
                    id, tenant_id, subject_type, subject_id, reason, placed_by,
                    expires_at, scope_propagation, metadata_json
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                RETURNING {_HOLD_SELECT_COLS}
                """,
                (hold_id, tid, stype, sid, clean_reason, aid, exp_utc, prop, meta_json),
            ).fetchone()
            assert row is not None
            self._record_privacy_audit(
                conn,
                tenant_id=tid,
                actor_id=aid,
                action_code="PRIVACY_LEGAL_HOLD_PLACED",
                target_type="privacy_legal_hold",
                target_ref=hold_id,
                detail={
                    "subjectType": stype,
                    "subjectId": sid,
                    "scopePropagation": prop,
                    "hasExpiry": exp_utc is not None,
                },
            )
        return _serialize_hold(row)

    def release_legal_hold(
        self,
        tenant_id: str,
        hold_id: str,
        actor_id: str,
        *,
        require_admin_check: bool = False,
    ) -> dict[str, Any]:
        """Release an active legal hold and persist an admin audit trail record."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        hid = _validate_uuid(hold_id, "hold_id")
        aid = _validate_uuid(actor_id, "actor_id")
        with self._db.tx(tenant=tid) as conn:
            if require_admin_check:
                self._verify_actor_authority(conn, tid, aid, require_admin=True)
            self._acquire_tenant_hold_lock(conn, tid)
            existing = conn.execute(
                """
                SELECT id, subject_type, subject_id, released_at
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
                f"""
                UPDATE agent.privacy_legal_holds
                SET released_at = now(), released_by = %s
                WHERE tenant_id = %s AND id = %s
                RETURNING {_HOLD_SELECT_COLS}
                """,
                (aid, tid, hid),
            ).fetchone()
            assert row is not None
            self._record_privacy_audit(
                conn,
                tenant_id=tid,
                actor_id=aid,
                action_code="PRIVACY_LEGAL_HOLD_RELEASED",
                target_type="privacy_legal_hold",
                target_ref=hid,
                detail={
                    "subjectType": str(existing["subject_type"]),
                    "subjectId": str(existing["subject_id"]),
                },
            )
        return _serialize_hold(row)

    def list_legal_holds(
        self,
        tenant_id: str,
        *,
        active_only: bool = False,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """List legal holds for a tenant."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        effective_now = _ensure_utc(now)
        with self._db.tx(tenant=tid) as conn:
            if active_only:
                rows = conn.execute(
                    f"""
                    SELECT {_HOLD_SELECT_COLS}
                    FROM agent.privacy_legal_holds
                    WHERE tenant_id = %s
                      AND released_at IS NULL
                      AND (expires_at IS NULL OR expires_at > %s)
                    ORDER BY placed_at DESC
                    """,
                    (tid, effective_now),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT {_HOLD_SELECT_COLS}
                    FROM agent.privacy_legal_holds
                    WHERE tenant_id = %s
                    ORDER BY placed_at DESC
                    """,
                    (tid,),
                ).fetchall()
        return [_serialize_hold(r, now=effective_now) for r in rows]

    # ------------------------------------------------------------------
    # R16-05 — Retention Policies (Opt-In Safety)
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
        """Create or update an explicit opt-in tenant retention policy for a data category."""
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
            self._record_privacy_audit(
                conn,
                tenant_id=tid,
                actor_id=aid,
                action_code="PRIVACY_RETENTION_POLICY_UPSERTED",
                target_type="privacy_retention_policy",
                target_ref=str(row["id"]),
                detail={
                    "dataCategory": cat,
                    "retentionDays": retention_days,
                    "enabled": bool(enabled),
                },
            )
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
    # R16-05 — Bounded Global Retention GC with Durable Cursors
    # ------------------------------------------------------------------

    def _update_retention_cursor(
        self,
        conn: psycopg.Connection[Row],
        *,
        tenant_id: str,
        data_category: str,
        status: str,
        cursor_ts: datetime | None,
        lease_owner: str | None = None,
        lease_expires_at: datetime | None = None,
        last_error: str | None = None,
        increment_retry: bool = False,
    ) -> None:
        conn.execute(
            """
            INSERT INTO agent.privacy_retention_cursors (
                id, tenant_id, data_category, cursor_ts, lease_owner, lease_expires_at,
                retry_count, last_run_at, last_error, status, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, now(), %s, %s, now())
            ON CONFLICT (tenant_id, data_category)
            DO UPDATE SET
                cursor_ts = COALESCE(EXCLUDED.cursor_ts, agent.privacy_retention_cursors.cursor_ts),
                lease_owner = EXCLUDED.lease_owner,
                lease_expires_at = EXCLUDED.lease_expires_at,
                retry_count = CASE WHEN %s THEN agent.privacy_retention_cursors.retry_count + 1 ELSE 0 END,
                last_run_at = now(),
                last_error = EXCLUDED.last_error,
                status = EXCLUDED.status,
                updated_at = now()
            """,
            (
                uuid7(),
                tenant_id,
                data_category,
                cursor_ts,
                lease_owner,
                lease_expires_at,
                1 if increment_retry else 0,
                last_error,
                status,
                increment_retry,
            ),
        )

    def run_retention_gc(
        self,
        tenant_id: str,
        actor_id: str,
        *,
        batch_limit: int = DEFAULT_GC_BATCH_LIMIT,
        resource_governor: ResourceGovernor | None = None,
        now: datetime | None = None,
        lease_owner: str = "retention-gc",
    ) -> dict[str, Any]:
        """Run bounded opt-in retention GC respecting ResourceGovernor, legal holds (with expiry/cascade), and cursors."""
        tid = _validate_uuid(tenant_id, "tenant_id")
        aid = _validate_uuid(actor_id, "actor_id")
        if (
            not isinstance(batch_limit, int)
            or isinstance(batch_limit, bool)
            or batch_limit < 1
            or batch_limit > MAX_GC_BATCH_LIMIT
        ):
            raise PrivacyValidationError(
                "INVALID_BATCH_LIMIT",
                f"batch_limit must be an integer between 1 and {MAX_GC_BATCH_LIMIT}",
            )

        job_id = uuid7()
        effective_now = _ensure_utc(now)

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
                        f"""
                        INSERT INTO agent.privacy_jobs (
                            id, tenant_id, kind, subject_type, subject_id, status,
                            preview_json, receipt_json, error_code, created_by
                        )
                        VALUES (%s, %s, 'retention_gc', 'tenant', %s, 'queued',
                                '{{}}'::jsonb, %s::jsonb, %s, %s)
                        RETURNING {_JOB_SELECT_COLS}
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
                self._acquire_tenant_hold_lock(conn, tid)

                # 2. Check active non-expired legal holds in this tenant
                all_active_holds = conn.execute(
                    f"""
                    SELECT {_HOLD_SELECT_COLS}
                    FROM agent.privacy_legal_holds
                    WHERE tenant_id = %s
                      AND released_at IS NULL
                      AND (expires_at IS NULL OR expires_at > %s)
                    ORDER BY placed_at ASC
                    """,
                    (tid, effective_now),
                ).fetchall()
                serialized_holds = [_serialize_hold(h, now=effective_now) for h in all_active_holds]
                tenant_holds = [
                    h
                    for h in serialized_holds
                    if h["subjectType"] == "tenant"
                    and h["subjectId"] == tid
                    and h.get("scopePropagation", "cascade") == "cascade"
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
                        f"""
                        INSERT INTO agent.privacy_jobs (
                            id, tenant_id, kind, subject_type, subject_id, status,
                            preview_json, receipt_json, error_code, created_by, completed_at
                        )
                        VALUES (%s, %s, 'retention_gc', 'tenant', %s, 'blocked_legal_hold',
                                '{{}}'::jsonb, %s::jsonb, 'LEGAL_HOLD_ACTIVE', %s, now())
                        RETURNING {_JOB_SELECT_COLS}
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

                held_user_ids = sorted({h["subjectId"] for h in serialized_holds if h["subjectType"] == "user"})
                held_workspace_ids = sorted(
                    {h["subjectId"] for h in serialized_holds if h["subjectType"] == "workspace"}
                )

                # Opt-in safety: ONLY explicitly enabled policies are processed; default is zero deletion.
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
                    self._update_retention_cursor(
                        conn,
                        tenant_id=tid,
                        data_category=category,
                        status="completed",
                        cursor_ts=cutoff,
                        lease_owner=lease_owner,
                        lease_expires_at=None,
                    )

                total_deleted = sum(deleted_counts.values())
                receipt: dict[str, Any] = {
                    "jobId": job_id,
                    "kind": "retention_gc",
                    "tenantId": tid,
                    "actorId": aid,
                    "deferred": False,
                    "skippedLegalHold": False,
                    "enabledPolicyCount": len(policies),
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
                    f"""
                    INSERT INTO agent.privacy_jobs (
                        id, tenant_id, kind, subject_type, subject_id, status,
                        preview_json, receipt_json, created_by, started_at, completed_at
                    )
                    VALUES (%s, %s, 'retention_gc', 'tenant', %s, 'completed',
                            '{{}}'::jsonb, %s::jsonb, %s, now(), now())
                    RETURNING {_JOB_SELECT_COLS}
                    """,
                    (job_id, tid, tid, json.dumps(receipt), aid),
                ).fetchone()
                assert row is not None
                self._record_privacy_audit(
                    conn,
                    tenant_id=tid,
                    actor_id=aid,
                    action_code="PRIVACY_RETENTION_GC_RUN",
                    target_type="privacy_job",
                    target_ref=job_id,
                    detail={
                        "enabledPolicyCount": len(policies),
                        "totalDeleted": total_deleted,
                        "batchLimit": batch_limit,
                    },
                )
                job_dict = _serialize_job(row)

            metrics.record_privacy_job("retention_gc", "completed")
            return {
                "jobId": job_id,
                "status": "completed",
                "deferred": False,
                "skippedLegalHold": False,
                "enabledPolicyCount": len(policies),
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

    # ------------------------------------------------------------------
    # R16-05 — Worker Scheduled Maintenance Tick
    # ------------------------------------------------------------------

    def run_scheduled_maintenance(
        self,
        *,
        worker_id: str = "privacy-worker",
        blob_root: Path | None = None,
        resource_governor: ResourceGovernor | None = None,
        batch_limit: int = DEFAULT_GC_BATCH_LIMIT,
        max_items: int = 20,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Process queued/expired DSAR exports, partial/retryable erasures, and opt-in retention GC."""
        summary = {"dsarProcessed": 0, "erasureResumed": 0, "retentionGcRuns": 0, "errors": 0}
        with self._db.conn() as conn:
            work_items = conn.execute(
                "SELECT work_kind, tenant_id, job_id, data_category FROM agent.privacy_list_pending_work(%s)",
                (max(1, min(int(max_items), 200)),),
            ).fetchall()

        seen_gc_tenants: set[str] = set()
        for item in work_items:
            kind = str(item["work_kind"])
            tid = str(item["tenant_id"])
            jid = str(item["job_id"]) if item.get("job_id") is not None else None
            try:
                if kind == "dsar_export" and jid is not None:
                    res = self.execute_dsar_export_job(
                        tid,
                        jid,
                        blob_root=blob_root,
                        lease_owner=worker_id,
                        resource_governor=resource_governor,
                        include_inline_bundle=False,
                        now=now,
                    )
                    if not res.get("deferred"):
                        summary["dsarProcessed"] += 1
                elif kind == "erasure_resume" and jid is not None:
                    self.resume_erasure_job(
                        tid,
                        jid,
                        blob_root=blob_root,
                        lease_owner=worker_id,
                        now=now,
                        system_worker=True,
                    )
                    summary["erasureResumed"] += 1
                elif kind == "retention_gc" and tid not in seen_gc_tenants:
                    seen_gc_tenants.add(tid)
                    res_gc = self.run_retention_gc(
                        tid,
                        tid,
                        batch_limit=batch_limit,
                        resource_governor=resource_governor,
                        now=now,
                        lease_owner=worker_id,
                    )
                    if not res_gc.get("deferred"):
                        summary["retentionGcRuns"] += 1
            except Exception:
                summary["errors"] += 1
        return summary
