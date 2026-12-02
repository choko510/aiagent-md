"""Upload, artifact and parse-job metadata stores.

Two implementations share one Protocol: an in-memory store for unit tests and
local development, and a PostgreSQL store used by the API. Every method takes
the authenticated principal and applies the owner predicate in the store, not
only in the route. Lease completion is a CAS on (lease_owner, lease_epoch), so
a stale worker cannot overwrite a newer attempt.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, cast

from .errors import MmiError


@dataclass(frozen=True, slots=True)
class Principal:
    tenant_id: str
    owner_user_id: str
    workspace_id: str


@dataclass(frozen=True, slots=True)
class UploadSession:
    id: str
    principal: Principal
    original_filename: str
    declared_media_type: str
    expected_bytes: int
    content_sha256: str
    idempotency_key: str
    received_bytes: int
    chunk_count: int
    state: str
    artifact_id: str | None
    created_at: str
    expires_at: str


@dataclass(frozen=True, slots=True)
class ArtifactRecord:
    id: str
    principal: Principal
    original_filename: str
    declared_media_type: str
    detected_format: str
    content_sha256: str
    byte_length: int
    storage_key: str
    quarantine_state: str
    created_at: str
    expires_at: str
    revoked_at: str | None
    metadata_encrypted: bool = False
    key_version: str | None = None
    retention_expires_at: str | None = None


@dataclass(frozen=True, slots=True)
class JobRecord:
    id: str
    principal: Principal
    artifact_id: str
    parse_key: str
    request_sha256: str
    request: dict[str, Any]
    status: str
    lease_owner: str | None
    lease_epoch: int
    lease_expires_at: str | None
    outcome: dict[str, Any] | None
    document: dict[str, Any] | None
    error_code: str | None
    attempts: int
    created_at: str
    updated_at: str
    expires_at: str
    metadata_encrypted: bool = False
    key_version: str | None = None
    verification_version: str | None = None
    verification_summary: dict[str, Any] | None = None


class ChunkTxn(Protocol):
    """One serialized chunk slot. FS publish, DB append and cleanup happen under this lock."""

    def get(self) -> tuple[int, str] | None: ...

    def append(self, *, byte_length: int, chunk_sha256: str) -> UploadSession: ...


class Store(Protocol):
    def create_upload(
        self,
        principal: Principal,
        *,
        upload_id: str,
        original_filename: str,
        declared_media_type: str,
        expected_bytes: int,
        content_sha256: str,
        idempotency_key: str,
        expires_at: str,
    ) -> UploadSession: ...

    def get_upload(self, principal: Principal, upload_id: str) -> UploadSession | None: ...

    def get_chunk(self, principal: Principal, upload_id: str, index: int) -> tuple[int, str] | None: ...

    def chunk_transaction(
        self, principal: Principal, upload_id: str, index: int
    ) -> AbstractContextManager[ChunkTxn]: ...

    def append_chunk(
        self, principal: Principal, *, upload_id: str, index: int, byte_length: int, chunk_sha256: str
    ) -> UploadSession: ...

    def complete_upload(
        self,
        principal: Principal,
        *,
        upload_id: str,
        artifact_id: str,
        detected_format: str,
        storage_key: str,
        content_sha256: str,
        byte_length: int,
        expires_at: str,
        metadata_encrypted: bool = False,
        key_version: str | None = None,
        retention_expires_at: str | None = None,
    ) -> ArtifactRecord: ...

    def admit_artifact(self, principal: Principal, artifact_id: str) -> ArtifactRecord: ...

    def get_artifact(self, principal: Principal, artifact_id: str) -> ArtifactRecord | None: ...

    def revoke_artifact(self, principal: Principal, artifact_id: str) -> ArtifactRecord: ...

    def create_job(
        self,
        principal: Principal,
        *,
        job_id: str,
        artifact_id: str,
        parse_key: str,
        request_sha256: str,
        request: dict[str, Any],
        expires_at: str,
    ) -> JobRecord: ...

    def get_job(self, principal: Principal, job_id: str) -> JobRecord | None: ...

    def latest_job(self, principal: Principal, artifact_id: str) -> JobRecord | None: ...

    def claim_job(
        self,
        principal: Principal,
        job_id: str,
        *,
        lease_owner: str,
        lease_seconds: int,
        max_parallel_per_owner: int | None = None,
    ) -> JobRecord: ...

    def finish_job(
        self,
        principal: Principal,
        job_id: str,
        *,
        lease_owner: str,
        lease_epoch: int,
        outcome: dict[str, Any] | None,
        document: dict[str, Any] | None,
        error_code: str | None,
        metadata_encrypted: bool = False,
        key_version: str | None = None,
        verification_version: str | None = None,
        verification_summary: dict[str, Any] | None = None,
    ) -> bool: ...

    def cancel_job(self, principal: Principal, job_id: str) -> JobRecord: ...

    def count_active_jobs(self, principal: Principal) -> int: ...

    def purge_expired(self, principal: Principal) -> tuple[str, ...]: ...

    def referenced_storage_keys(self, *, tenant_id: str | None = None) -> tuple[set[str], set[str]]: ...


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _plus(seconds: int) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return str(value.astimezone(UTC).isoformat().replace("+00:00", "Z"))
    return str(value)


class InMemoryStore:
    """Thread-safe test store. Not durable; the API never uses it in production."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._uploads: dict[tuple[str, str], UploadSession] = {}
        self._chunks: dict[tuple[str, str], list[tuple[int, int, str]]] = {}
        self._chunk_locks: dict[tuple[str, str, int], threading.RLock] = {}
        self._artifacts: dict[tuple[str, str], ArtifactRecord] = {}
        self._jobs: dict[tuple[str, str], JobRecord] = {}

    def create_upload(
        self,
        principal: Principal,
        *,
        upload_id: str,
        original_filename: str,
        declared_media_type: str,
        expected_bytes: int,
        content_sha256: str,
        idempotency_key: str,
        expires_at: str,
    ) -> UploadSession:
        with self._lock:
            for (tenant, _), existing in self._uploads.items():
                if (
                    tenant == principal.tenant_id
                    and existing.principal.owner_user_id == principal.owner_user_id
                    and existing.idempotency_key == idempotency_key
                ):
                    if (
                        existing.expected_bytes != expected_bytes
                        or existing.content_sha256 != content_sha256
                        or existing.original_filename != original_filename
                    ):
                        raise MmiError("POLICY_DENIED", "idempotency key was reused with different input")
                    return existing
            session = UploadSession(
                upload_id,
                principal,
                original_filename,
                declared_media_type,
                expected_bytes,
                content_sha256,
                idempotency_key,
                0,
                0,
                "open",
                None,
                _now(),
                expires_at,
            )
            self._uploads[(principal.tenant_id, upload_id)] = session
            self._chunks[(principal.tenant_id, upload_id)] = []
            return session

    def get_upload(self, principal: Principal, upload_id: str) -> UploadSession | None:
        with self._lock:
            item = self._uploads.get((principal.tenant_id, upload_id))
            return item if item and item.principal.owner_user_id == principal.owner_user_id else None

    def get_chunk(self, principal: Principal, upload_id: str, index: int) -> tuple[int, str] | None:
        with self._lock:
            item = self.get_upload(principal, upload_id)
            if item is None:
                return None
            for chunk in self._chunks.get((principal.tenant_id, upload_id), []):
                if chunk[0] == index:
                    return chunk[1], chunk[2]
            return None

    @contextmanager
    def chunk_transaction(self, principal: Principal, upload_id: str, index: int) -> Iterator[ChunkTxn]:
        key = (principal.tenant_id, upload_id, index)
        with self._lock:
            lock = self._chunk_locks.setdefault(key, threading.RLock())
        with lock:
            yield _MemoryChunkTxn(self, principal, upload_id, index)

    def append_chunk(
        self, principal: Principal, *, upload_id: str, index: int, byte_length: int, chunk_sha256: str
    ) -> UploadSession:
        with self._lock:
            item = self.get_upload(principal, upload_id)
            if item is None or item.state != "open" or item.expires_at < _now():
                raise MmiError("POLICY_DENIED", "upload is not open")
            chunks = self._chunks[(principal.tenant_id, upload_id)]
            existing = next((c for c in chunks if c[0] == index), None)
            if existing is not None:
                if existing[1] != byte_length or existing[2] != chunk_sha256:
                    raise MmiError("CHUNK_CONFLICT", "chunk replay differs from the accepted chunk")
                return item
            if index != len(chunks):
                raise MmiError("POLICY_DENIED", "chunks must be sent in order")
            if index > 65535 or item.received_bytes + byte_length > item.expected_bytes:
                raise MmiError("MAX_INPUT", "upload exceeds declared size")
            chunks.append((index, byte_length, chunk_sha256))
            updated = UploadSession(
                item.id,
                item.principal,
                item.original_filename,
                item.declared_media_type,
                item.expected_bytes,
                item.content_sha256,
                item.idempotency_key,
                item.received_bytes + byte_length,
                len(chunks),
                item.state,
                item.artifact_id,
                item.created_at,
                item.expires_at,
            )
            self._uploads[(principal.tenant_id, upload_id)] = updated
            return updated

    def complete_upload(
        self,
        principal: Principal,
        *,
        upload_id: str,
        artifact_id: str,
        detected_format: str,
        storage_key: str,
        content_sha256: str,
        byte_length: int,
        expires_at: str,
        metadata_encrypted: bool = False,
        key_version: str | None = None,
        retention_expires_at: str | None = None,
    ) -> ArtifactRecord:
        with self._lock:
            item = self.get_upload(principal, upload_id)
            if item is None:
                raise MmiError("POLICY_DENIED", "upload not found")
            if item.state == "completed" and item.artifact_id:
                existing = self._artifacts.get((principal.tenant_id, item.artifact_id))
                if existing is None:
                    raise MmiError("POLICY_DENIED", "artifact not found")
                return existing
            if item.state != "open":
                raise MmiError("POLICY_DENIED", "upload is not open")
            if item.received_bytes != item.expected_bytes or content_sha256 != item.content_sha256:
                raise MmiError("SOURCE_MISMATCH", "upload digest or length mismatch")
            artifact = ArtifactRecord(
                artifact_id,
                principal,
                item.original_filename,
                item.declared_media_type,
                detected_format,
                content_sha256,
                byte_length,
                storage_key,
                "quarantined",
                _now(),
                expires_at,
                None,
                metadata_encrypted,
                key_version,
                retention_expires_at or expires_at,
            )
            self._artifacts[(principal.tenant_id, artifact_id)] = artifact
            completed = UploadSession(
                item.id,
                item.principal,
                item.original_filename,
                item.declared_media_type,
                item.expected_bytes,
                item.content_sha256,
                item.idempotency_key,
                item.received_bytes,
                item.chunk_count,
                "completed",
                artifact_id,
                item.created_at,
                item.expires_at,
            )
            self._uploads[(principal.tenant_id, upload_id)] = completed
            return artifact

    def admit_artifact(self, principal: Principal, artifact_id: str) -> ArtifactRecord:
        with self._lock:
            item = self.get_artifact(principal, artifact_id)
            if item is None:
                raise MmiError("POLICY_DENIED", "artifact not found")
            if item.quarantine_state == "revoked":
                raise MmiError("OWNER_REVOKED", "artifact revoked")
            updated = ArtifactRecord(
                item.id,
                item.principal,
                item.original_filename,
                item.declared_media_type,
                item.detected_format,
                item.content_sha256,
                item.byte_length,
                item.storage_key,
                "admitted",
                item.created_at,
                item.expires_at,
                item.revoked_at,
                item.metadata_encrypted,
                item.key_version,
                item.retention_expires_at,
            )
            self._artifacts[(principal.tenant_id, artifact_id)] = updated
            return updated

    def get_artifact(self, principal: Principal, artifact_id: str) -> ArtifactRecord | None:
        with self._lock:
            item = self._artifacts.get((principal.tenant_id, artifact_id))
            return item if item and item.principal.owner_user_id == principal.owner_user_id else None

    def revoke_artifact(self, principal: Principal, artifact_id: str) -> ArtifactRecord:
        with self._lock:
            item = self.get_artifact(principal, artifact_id)
            if item is None:
                raise MmiError("POLICY_DENIED", "artifact not found")
            revoked_at = _now()
            updated = ArtifactRecord(
                item.id,
                item.principal,
                item.original_filename,
                item.declared_media_type,
                item.detected_format,
                item.content_sha256,
                item.byte_length,
                item.storage_key,
                "revoked",
                item.created_at,
                item.expires_at,
                revoked_at,
                item.metadata_encrypted,
                item.key_version,
                item.retention_expires_at,
            )
            self._artifacts[(principal.tenant_id, artifact_id)] = updated
            for key, job in list(self._jobs.items()):
                if key[0] != principal.tenant_id or job.artifact_id != artifact_id:
                    continue
                self._jobs[key] = JobRecord(
                    job.id,
                    job.principal,
                    job.artifact_id,
                    job.parse_key,
                    job.request_sha256,
                    job.request,
                    "cancelled",
                    job.lease_owner,
                    job.lease_epoch,
                    job.lease_expires_at,
                    None,
                    None,
                    "OWNER_REVOKED",
                    job.attempts,
                    job.created_at,
                    revoked_at,
                    job.expires_at,
                )
            return updated

    def create_job(
        self,
        principal: Principal,
        *,
        job_id: str,
        artifact_id: str,
        parse_key: str,
        request_sha256: str,
        request: dict[str, Any],
        expires_at: str,
    ) -> JobRecord:
        with self._lock:
            for (tenant, _), existing in self._jobs.items():
                if (
                    tenant == principal.tenant_id
                    and existing.principal.owner_user_id == principal.owner_user_id
                    and existing.parse_key == parse_key
                ):
                    return existing
            artifact = self.get_artifact(principal, artifact_id)
            if artifact is None or artifact.quarantine_state != "admitted":
                raise MmiError("QUARANTINED", "artifact is not admitted")
            job = JobRecord(
                job_id,
                principal,
                artifact_id,
                parse_key,
                request_sha256,
                request,
                "queued",
                None,
                0,
                None,
                None,
                None,
                None,
                0,
                _now(),
                _now(),
                expires_at,
            )
            self._jobs[(principal.tenant_id, job_id)] = job
            return job

    def get_job(self, principal: Principal, job_id: str) -> JobRecord | None:
        with self._lock:
            item = self._jobs.get((principal.tenant_id, job_id))
            return item if item and item.principal.owner_user_id == principal.owner_user_id else None

    def latest_job(self, principal: Principal, artifact_id: str) -> JobRecord | None:
        with self._lock:
            matches = [
                item
                for item in self._jobs.values()
                if item.principal.tenant_id == principal.tenant_id
                and item.principal.owner_user_id == principal.owner_user_id
                and item.artifact_id == artifact_id
            ]
            return max(matches, key=lambda item: item.updated_at) if matches else None

    def claim_job(
        self,
        principal: Principal,
        job_id: str,
        *,
        lease_owner: str,
        lease_seconds: int,
        max_parallel_per_owner: int | None = None,
    ) -> JobRecord:
        with self._lock:
            if max_parallel_per_owner is not None and self.count_active_jobs(principal) >= max_parallel_per_owner:
                raise MmiError(
                    "RATE_LIMITED",
                    "concurrent parse limit per owner exceeded",
                    retryable=True,
                    http_status=429,
                )
            job = self.get_job(principal, job_id)
            if job is None:
                raise MmiError("POLICY_DENIED", "job not found")
            if job.status == "cancelled":
                raise MmiError("CANCELLED", "job cancelled")
            if job.expires_at <= _now():
                raise MmiError("POLICY_DENIED", "job expired")
            lease_live = job.status == "leased" and (job.lease_expires_at or "") > _now()
            if lease_live or job.status not in ("queued", "failed", "leased"):
                raise MmiError("STALE_LEASE", "job is not claimable")
            if job.attempts >= 3:
                raise MmiError("STALE_LEASE", "job attempt limit reached")
            claimed = JobRecord(
                job.id,
                job.principal,
                job.artifact_id,
                job.parse_key,
                job.request_sha256,
                job.request,
                "leased",
                lease_owner,
                job.lease_epoch + 1,
                _plus(lease_seconds),
                job.outcome,
                job.document,
                job.error_code,
                job.attempts + 1,
                job.created_at,
                _now(),
                job.expires_at,
            )
            self._jobs[(principal.tenant_id, job_id)] = claimed
            return claimed

    def finish_job(
        self,
        principal: Principal,
        job_id: str,
        *,
        lease_owner: str,
        lease_epoch: int,
        outcome: dict[str, Any] | None,
        document: dict[str, Any] | None,
        error_code: str | None,
        metadata_encrypted: bool = False,
        key_version: str | None = None,
        verification_version: str | None = None,
        verification_summary: dict[str, Any] | None = None,
    ) -> bool:
        with self._lock:
            job = self.get_job(principal, job_id)
            if (
                job is None
                or job.status != "leased"
                or job.lease_owner != lease_owner
                or job.lease_epoch != lease_epoch
                or (job.lease_expires_at or "") <= _now()
                or job.expires_at <= _now()
            ):
                return False
            artifact = self.get_artifact(principal, job.artifact_id)
            if artifact is None or artifact.quarantine_state != "admitted" or artifact.expires_at <= _now():
                return False
            status = "succeeded" if outcome is not None else "failed"
            finished = JobRecord(
                job.id,
                job.principal,
                job.artifact_id,
                job.parse_key,
                job.request_sha256,
                job.request,
                status,
                job.lease_owner,
                job.lease_epoch,
                job.lease_expires_at,
                outcome,
                document,
                error_code,
                job.attempts,
                job.created_at,
                _now(),
                job.expires_at,
                metadata_encrypted,
                key_version,
                verification_version,
                verification_summary,
            )
            self._jobs[(principal.tenant_id, job_id)] = finished
            return True

    def cancel_job(self, principal: Principal, job_id: str) -> JobRecord:
        with self._lock:
            job = self.get_job(principal, job_id)
            if job is None:
                raise MmiError("POLICY_DENIED", "job not found")
            if job.status == "succeeded":
                return job
            cancelled = JobRecord(
                job.id,
                job.principal,
                job.artifact_id,
                job.parse_key,
                job.request_sha256,
                job.request,
                "cancelled",
                job.lease_owner,
                job.lease_epoch,
                job.lease_expires_at,
                None,
                None,
                "CANCELLED",
                job.attempts,
                job.created_at,
                _now(),
                job.expires_at,
            )
            self._jobs[(principal.tenant_id, job_id)] = cancelled
            return cancelled

    def count_active_jobs(self, principal: Principal) -> int:
        with self._lock:
            now = _now()
            return sum(
                1
                for item in self._jobs.values()
                if item.principal.tenant_id == principal.tenant_id
                and item.principal.owner_user_id == principal.owner_user_id
                and item.status == "leased"
                and (item.lease_expires_at or "") > now
            )

    def purge_expired(self, principal: Principal) -> tuple[str, ...]:
        with self._lock:
            now = _now()
            purged: list[str] = []
            for key, art in list(self._artifacts.items()):
                if (
                    key[0] == principal.tenant_id
                    and art.principal.owner_user_id == principal.owner_user_id
                    and art.principal.workspace_id == principal.workspace_id
                    and (art.expires_at <= now or art.quarantine_state == "revoked")
                ):
                    if art.quarantine_state != "revoked":
                        self._artifacts[key] = ArtifactRecord(
                            art.id,
                            art.principal,
                            art.original_filename,
                            art.declared_media_type,
                            art.detected_format,
                            art.content_sha256,
                            art.byte_length,
                            art.storage_key,
                            "revoked",
                            art.created_at,
                            art.expires_at,
                            now,
                            art.metadata_encrypted,
                            art.key_version,
                            art.retention_expires_at,
                        )
                    purged.append(art.storage_key)
                    for jkey, job in list(self._jobs.items()):
                        if jkey[0] == principal.tenant_id and job.artifact_id == art.id and job.status != "cancelled":
                            self._jobs[jkey] = JobRecord(
                                job.id,
                                job.principal,
                                job.artifact_id,
                                job.parse_key,
                                job.request_sha256,
                                job.request,
                                "cancelled",
                                job.lease_owner,
                                job.lease_epoch,
                                job.lease_expires_at,
                                None,
                                None,
                                "EXPIRED",
                                job.attempts,
                                job.created_at,
                                now,
                                job.expires_at,
                                False,
                                None,
                                job.verification_version,
                                job.verification_summary,
                            )
            return tuple(purged)

    def referenced_storage_keys(self, *, tenant_id: str | None = None) -> tuple[set[str], set[str]]:
        """Return (active_artifact_storage_keys, active_open_upload_ids) for DB-first orphan GC."""
        with self._lock:
            now = _now()
            storage_keys: set[str] = set()
            for (t, _aid), art in self._artifacts.items():
                if tenant_id is not None and t != tenant_id:
                    continue
                if art.quarantine_state != "revoked" and art.expires_at > now:
                    storage_keys.add(art.storage_key)
            upload_ids: set[str] = set()
            for (t, uid), up in self._uploads.items():
                if tenant_id is not None and t != tenant_id:
                    continue
                if up.state == "open" and up.expires_at > now:
                    upload_ids.add(uid)
            return storage_keys, upload_ids


class _MemoryChunkTxn:
    def __init__(self, store: InMemoryStore, principal: Principal, upload_id: str, index: int) -> None:
        self._store = store
        self._principal = principal
        self._upload_id = upload_id
        self._index = index

    def get(self) -> tuple[int, str] | None:
        return self._store.get_chunk(self._principal, self._upload_id, self._index)

    def append(self, *, byte_length: int, chunk_sha256: str) -> UploadSession:
        return self._store.append_chunk(
            self._principal,
            upload_id=self._upload_id,
            index=self._index,
            byte_length=byte_length,
            chunk_sha256=chunk_sha256,
        )


def _advisory_lock(c: Any, key: str) -> None:
    try:
        c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
    except Exception as exc:
        if type(exc).__name__ == "LockNotAvailable":
            raise MmiError("STALE_LEASE", "lock wait timed out", retryable=True, http_status=503) from None
        raise


def _assert_pg_scope(c: Any, principal: Principal) -> None:
    row = c.execute(
        "SELECT agent.scope_active(%s, %s, %s) AS ok",
        (principal.tenant_id, principal.owner_user_id, principal.workspace_id),
    ).fetchone()
    if row is None or not bool(row["ok"]):
        raise MmiError("POLICY_DENIED", "workspace or owner scope is inactive")


def _append_chunk_row(
    c: Any, principal: Principal, upload_id: str, index: int, byte_length: int, chunk_sha256: str
) -> UploadSession:
    _assert_pg_scope(c, principal)
    row = c.execute(
        "SELECT * FROM agent.mmi_upload_sessions WHERE tenant_id=%s AND id=%s AND owner_user_id=%s"
        " AND workspace_id=%s AND expires_at > clock_timestamp() FOR UPDATE",
        (principal.tenant_id, upload_id, principal.owner_user_id, principal.workspace_id),
    ).fetchone()
    if row is None or row["state"] != "open":
        raise MmiError("POLICY_DENIED", "upload is not open")
    existing = c.execute(
        "SELECT byte_length, chunk_sha256 FROM agent.mmi_upload_chunks"
        " WHERE tenant_id=%s AND upload_id=%s AND chunk_index=%s",
        (principal.tenant_id, upload_id, index),
    ).fetchone()
    if existing is not None:
        if int(existing["byte_length"]) != byte_length or str(existing["chunk_sha256"]) != chunk_sha256:
            raise MmiError("CHUNK_CONFLICT", "chunk replay differs from the accepted chunk")
        count = c.execute(
            "SELECT count(*) AS n FROM agent.mmi_upload_chunks WHERE tenant_id=%s AND upload_id=%s",
            (principal.tenant_id, upload_id),
        ).fetchone()["n"]
        return _upload({**row, "chunk_count": count})
    count = c.execute(
        "SELECT count(*) AS n FROM agent.mmi_upload_chunks WHERE tenant_id=%s AND upload_id=%s",
        (principal.tenant_id, upload_id),
    ).fetchone()["n"]
    if index != count:
        raise MmiError("POLICY_DENIED", "chunks must be sent in order")
    if row["received_bytes"] + byte_length > row["expected_bytes"]:
        raise MmiError("MAX_INPUT", "upload exceeds declared size")
    c.execute(
        "INSERT INTO agent.mmi_upload_chunks(tenant_id,upload_id,chunk_index,byte_length,"
        "chunk_sha256) VALUES (%s,%s,%s,%s,%s)",
        (principal.tenant_id, upload_id, index, byte_length, chunk_sha256),
    )
    row = c.execute(
        "UPDATE agent.mmi_upload_sessions SET received_bytes=received_bytes+%s WHERE"
        " tenant_id=%s AND id=%s RETURNING *, %s AS chunk_count",
        (byte_length, principal.tenant_id, upload_id, count + 1),
    ).fetchone()
    return _upload(row)


class _PgChunkTxn:
    def __init__(self, c: Any, principal: Principal, upload_id: str, index: int) -> None:
        self._c = c
        self._principal = principal
        self._upload_id = upload_id
        self._index = index

    def get(self) -> tuple[int, str] | None:
        row = self._c.execute(
            "SELECT c.byte_length, c.chunk_sha256 FROM agent.mmi_upload_chunks c"
            " JOIN agent.mmi_upload_sessions s ON s.tenant_id=c.tenant_id AND s.id=c.upload_id"
            " WHERE c.tenant_id=%s AND c.upload_id=%s AND c.chunk_index=%s AND s.owner_user_id=%s",
            (self._principal.tenant_id, self._upload_id, self._index, self._principal.owner_user_id),
        ).fetchone()
        return (int(row["byte_length"]), str(row["chunk_sha256"])) if row else None

    def append(self, *, byte_length: int, chunk_sha256: str) -> UploadSession:
        return _append_chunk_row(self._c, self._principal, self._upload_id, self._index, byte_length, chunk_sha256)


class PostgresStore:
    """PostgreSQL metadata store. Raw bytes stay in the quarantine blob store."""

    def __init__(self, db: Any) -> None:
        self.db = db

    def _one(self, principal: Principal, sql: str, args: tuple[Any, ...]) -> dict[str, Any] | None:
        with self.db.tx(principal.tenant_id) as c:
            row = c.execute(sql, args).fetchone()
            return cast(dict[str, Any] | None, row)

    def create_upload(
        self,
        principal: Principal,
        *,
        upload_id: str,
        original_filename: str,
        declared_media_type: str,
        expected_bytes: int,
        content_sha256: str,
        idempotency_key: str,
        expires_at: str,
    ) -> UploadSession:
        with self.db.tx(principal.tenant_id) as c:
            _assert_pg_scope(c, principal)
            row = c.execute(
                "INSERT INTO agent.mmi_upload_sessions(tenant_id,id,owner_user_id,workspace_id,"
                "original_filename,declared_media_type,expected_bytes,content_sha256,idempotency_key,"
                "expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (tenant_id,"
                "owner_user_id,idempotency_key) DO NOTHING RETURNING *, 0 AS chunk_count",
                (
                    principal.tenant_id,
                    upload_id,
                    principal.owner_user_id,
                    principal.workspace_id,
                    original_filename,
                    declared_media_type,
                    expected_bytes,
                    content_sha256,
                    idempotency_key,
                    expires_at,
                ),
            ).fetchone()
            if row is None:
                row = c.execute(
                    "SELECT s.*, (SELECT count(*) FROM agent.mmi_upload_chunks c"
                    " WHERE c.tenant_id=s.tenant_id AND c.upload_id=s.id) AS chunk_count"
                    " FROM agent.mmi_upload_sessions s WHERE s.tenant_id=%s AND s.owner_user_id=%s"
                    " AND s.idempotency_key=%s FOR UPDATE OF s",
                    (principal.tenant_id, principal.owner_user_id, idempotency_key),
                ).fetchone()
                if row is None:
                    raise MmiError("POLICY_DENIED", "upload not found")
                if (
                    row["expected_bytes"] != expected_bytes
                    or row["content_sha256"] != content_sha256
                    or row["original_filename"] != original_filename
                ):
                    raise MmiError("POLICY_DENIED", "idempotency key was reused with different input")
            return _upload(row)

    def get_upload(self, principal: Principal, upload_id: str) -> UploadSession | None:
        row = self._one(
            principal,
            "SELECT s.*, (SELECT count(*) FROM agent.mmi_upload_chunks c"
            " WHERE c.tenant_id=s.tenant_id AND c.upload_id=s.id) AS chunk_count"
            " FROM agent.mmi_upload_sessions s WHERE s.tenant_id=%s AND s.id=%s AND s.owner_user_id=%s"
            " AND s.workspace_id=%s AND agent.scope_active(s.tenant_id, s.owner_user_id, s.workspace_id)",
            (principal.tenant_id, upload_id, principal.owner_user_id, principal.workspace_id),
        )
        return _upload(row) if row else None

    def get_chunk(self, principal: Principal, upload_id: str, index: int) -> tuple[int, str] | None:
        row = self._one(
            principal,
            "SELECT c.byte_length, c.chunk_sha256 FROM agent.mmi_upload_chunks c"
            " JOIN agent.mmi_upload_sessions s ON s.tenant_id=c.tenant_id AND s.id=c.upload_id"
            " WHERE c.tenant_id=%s AND c.upload_id=%s AND c.chunk_index=%s AND s.owner_user_id=%s",
            (principal.tenant_id, upload_id, index, principal.owner_user_id),
        )
        return (int(row["byte_length"]), str(row["chunk_sha256"])) if row else None

    @contextmanager
    def chunk_transaction(self, principal: Principal, upload_id: str, index: int) -> Iterator[ChunkTxn]:
        key = f"{principal.tenant_id}:{upload_id}:{index}"
        with self.db.tx(principal.tenant_id) as c:
            c.execute("SET LOCAL lock_timeout = '5s'")
            _advisory_lock(c, key)
            yield _PgChunkTxn(c, principal, upload_id, index)

    def append_chunk(
        self, principal: Principal, *, upload_id: str, index: int, byte_length: int, chunk_sha256: str
    ) -> UploadSession:
        # Direct Store callers must walk the same serialization point as the service. Otherwise
        # they could bypass the FS-publish reservation and race a coordinated writer.
        with self.chunk_transaction(principal, upload_id, index) as chunk:
            return chunk.append(byte_length=byte_length, chunk_sha256=chunk_sha256)

    def complete_upload(
        self,
        principal: Principal,
        *,
        upload_id: str,
        artifact_id: str,
        detected_format: str,
        storage_key: str,
        content_sha256: str,
        byte_length: int,
        expires_at: str,
        metadata_encrypted: bool = False,
        key_version: str | None = None,
        retention_expires_at: str | None = None,
    ) -> ArtifactRecord:
        key = f"finalize:{principal.tenant_id}:{upload_id}"
        with self.db.tx(principal.tenant_id) as c:
            _assert_pg_scope(c, principal)
            c.execute("SET LOCAL lock_timeout = '5s'")
            # Cross-process finalize fence. The second finalizer waits, then observes the
            # completed session and returns the first artifact instead of creating a second one.
            _advisory_lock(c, key)
            session = c.execute(
                "SELECT * FROM agent.mmi_upload_sessions WHERE tenant_id=%s AND id=%s AND owner_user_id=%s"
                " AND workspace_id=%s FOR UPDATE",
                (principal.tenant_id, upload_id, principal.owner_user_id, principal.workspace_id),
            ).fetchone()
            if session is None:
                raise MmiError("POLICY_DENIED", "upload not found")
            if session["state"] == "completed" and session["artifact_id"]:
                row = c.execute(
                    "SELECT * FROM agent.mmi_artifacts WHERE tenant_id=%s AND id=%s AND owner_user_id=%s",
                    (principal.tenant_id, session["artifact_id"], principal.owner_user_id),
                ).fetchone()
                if row is None:
                    raise MmiError("POLICY_DENIED", "artifact not found")
                artifact = _artifact(row)
                if artifact.quarantine_state == "revoked" or artifact.expires_at <= _now():
                    raise MmiError("POLICY_DENIED", "artifact revoked or expired")
                return artifact
            if session["state"] != "open":
                raise MmiError("POLICY_DENIED", "upload is not open")
            if session["received_bytes"] != session["expected_bytes"] or content_sha256 != session["content_sha256"]:
                raise MmiError("SOURCE_MISMATCH", "upload digest or length mismatch")
            c.execute(
                "INSERT INTO agent.mmi_artifacts(tenant_id,id,owner_user_id,workspace_id,"
                "original_filename,declared_media_type,detected_format,content_sha256,byte_length,"
                "storage_key,quarantine_state,expires_at,metadata_encrypted,key_version,retention_expires_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'quarantined',%s,%s,%s,%s)",
                (
                    principal.tenant_id,
                    artifact_id,
                    principal.owner_user_id,
                    principal.workspace_id,
                    session["original_filename"],
                    session["declared_media_type"],
                    detected_format,
                    content_sha256,
                    byte_length,
                    storage_key,
                    expires_at,
                    metadata_encrypted,
                    key_version,
                    retention_expires_at or expires_at,
                ),
            )
            c.execute(
                "UPDATE agent.mmi_upload_sessions SET state='completed', artifact_id=%s WHERE tenant_id=%s AND id=%s",
                (artifact_id, principal.tenant_id, upload_id),
            )
            row = c.execute(
                "SELECT * FROM agent.mmi_artifacts WHERE tenant_id=%s AND id=%s",
                (principal.tenant_id, artifact_id),
            ).fetchone()
            return _artifact(row)

    def admit_artifact(self, principal: Principal, artifact_id: str) -> ArtifactRecord:
        with self.db.tx(principal.tenant_id) as c:
            _assert_pg_scope(c, principal)
            row = c.execute(
                "UPDATE agent.mmi_artifacts SET quarantine_state='admitted' WHERE tenant_id=%s AND id=%s"
                " AND owner_user_id=%s AND workspace_id=%s AND quarantine_state='quarantined' RETURNING *",
                (principal.tenant_id, artifact_id, principal.owner_user_id, principal.workspace_id),
            ).fetchone()
            if row is None:
                row = c.execute(
                    "SELECT * FROM agent.mmi_artifacts WHERE tenant_id=%s AND id=%s AND owner_user_id=%s"
                    " AND workspace_id=%s",
                    (principal.tenant_id, artifact_id, principal.owner_user_id, principal.workspace_id),
                ).fetchone()
                if row is None:
                    raise MmiError("POLICY_DENIED", "artifact not found")
                if row["quarantine_state"] == "revoked":
                    raise MmiError("OWNER_REVOKED", "artifact revoked")
            return _artifact(row)

    def get_artifact(self, principal: Principal, artifact_id: str) -> ArtifactRecord | None:
        row = self._one(
            principal,
            "SELECT * FROM agent.mmi_artifacts WHERE tenant_id=%s AND id=%s AND owner_user_id=%s"
            " AND workspace_id=%s AND agent.scope_active(tenant_id, owner_user_id, workspace_id)",
            (principal.tenant_id, artifact_id, principal.owner_user_id, principal.workspace_id),
        )
        return _artifact(row) if row else None

    def revoke_artifact(self, principal: Principal, artifact_id: str) -> ArtifactRecord:
        with self.db.tx(principal.tenant_id) as c:
            row = c.execute(
                "UPDATE agent.mmi_artifacts SET quarantine_state='revoked', revoked_at=now() WHERE"
                " tenant_id=%s AND id=%s AND owner_user_id=%s RETURNING *",
                (principal.tenant_id, artifact_id, principal.owner_user_id),
            ).fetchone()
            if row is None:
                raise MmiError("POLICY_DENIED", "artifact not found")
            # Revocation fences every derived projection and any still-running lease. A worker
            # returning afterwards cannot commit because finish_job also checks the live artifact.
            c.execute(
                "UPDATE agent.mmi_parse_jobs SET status='cancelled', outcome_json=NULL,"
                " document_json=NULL, error_code='OWNER_REVOKED', updated_at=now()"
                " WHERE tenant_id=%s AND artifact_id=%s AND owner_user_id=%s",
                (principal.tenant_id, artifact_id, principal.owner_user_id),
            )
            return _artifact(row)

    def create_job(
        self,
        principal: Principal,
        *,
        job_id: str,
        artifact_id: str,
        parse_key: str,
        request_sha256: str,
        request: dict[str, Any],
        expires_at: str,
    ) -> JobRecord:
        from psycopg.types.json import Jsonb

        with self.db.tx(principal.tenant_id) as c:
            _assert_pg_scope(c, principal)
            artifact = c.execute(
                "SELECT quarantine_state FROM agent.mmi_artifacts WHERE tenant_id=%s AND id=%s"
                " AND owner_user_id=%s AND workspace_id=%s",
                (principal.tenant_id, artifact_id, principal.owner_user_id, principal.workspace_id),
            ).fetchone()
            if artifact is None or artifact["quarantine_state"] != "admitted":
                raise MmiError("QUARANTINED", "artifact is not admitted")
            row = c.execute(
                "INSERT INTO agent.mmi_parse_jobs(tenant_id,id,owner_user_id,workspace_id,artifact_id,"
                "parse_key,request_sha256,request_json,expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT (tenant_id,owner_user_id,parse_key) DO NOTHING RETURNING *",
                (
                    principal.tenant_id,
                    job_id,
                    principal.owner_user_id,
                    principal.workspace_id,
                    artifact_id,
                    parse_key,
                    request_sha256,
                    Jsonb(request),
                    expires_at,
                ),
            ).fetchone()
            if row is None:
                row = c.execute(
                    "SELECT * FROM agent.mmi_parse_jobs WHERE tenant_id=%s AND owner_user_id=%s AND parse_key=%s",
                    (principal.tenant_id, principal.owner_user_id, parse_key),
                ).fetchone()
                if row is None:
                    raise MmiError("POLICY_DENIED", "job not found")
            return _job(row)

    def get_job(self, principal: Principal, job_id: str) -> JobRecord | None:
        row = self._one(
            principal,
            "SELECT * FROM agent.mmi_parse_jobs WHERE tenant_id=%s AND id=%s AND owner_user_id=%s"
            " AND workspace_id=%s AND agent.scope_active(tenant_id, owner_user_id, workspace_id)",
            (principal.tenant_id, job_id, principal.owner_user_id, principal.workspace_id),
        )
        return _job(row) if row else None

    def latest_job(self, principal: Principal, artifact_id: str) -> JobRecord | None:
        row = self._one(
            principal,
            "SELECT * FROM agent.mmi_parse_jobs WHERE tenant_id=%s AND owner_user_id=%s"
            " AND workspace_id=%s AND artifact_id=%s"
            " AND agent.scope_active(tenant_id, owner_user_id, workspace_id)"
            " ORDER BY updated_at DESC LIMIT 1",
            (principal.tenant_id, principal.owner_user_id, principal.workspace_id, artifact_id),
        )
        return _job(row) if row else None

    def claim_job(
        self,
        principal: Principal,
        job_id: str,
        *,
        lease_owner: str,
        lease_seconds: int,
        max_parallel_per_owner: int | None = None,
    ) -> JobRecord:
        with self.db.tx(principal.tenant_id) as c:
            _assert_pg_scope(c, principal)
            if max_parallel_per_owner is not None:
                c.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"mmi-owner:{principal.tenant_id}:{principal.owner_user_id}",),
                )
                cnt = c.execute(
                    "SELECT count(*) AS n FROM agent.mmi_parse_jobs"
                    " WHERE tenant_id=%s AND owner_user_id=%s"
                    " AND status='leased' AND lease_expires_at > clock_timestamp()",
                    (principal.tenant_id, principal.owner_user_id),
                ).fetchone()
                if cnt is not None and int(cnt["n"]) >= max_parallel_per_owner:
                    raise MmiError(
                        "RATE_LIMITED",
                        "concurrent parse limit per owner exceeded",
                        retryable=True,
                        http_status=429,
                    )
            row = c.execute(
                "UPDATE agent.mmi_parse_jobs SET status='leased', lease_owner=%s,"
                " lease_epoch=lease_epoch+1, lease_expires_at=clock_timestamp()+(%s || ' seconds')::interval,"
                " attempts=attempts+1, updated_at=clock_timestamp() WHERE tenant_id=%s AND id=%s AND owner_user_id=%s"
                " AND workspace_id=%s AND expires_at>clock_timestamp() AND attempts<3 AND (status IN ('queued','failed')"
                " OR (status='leased' AND lease_expires_at<=clock_timestamp()))"
                " AND EXISTS (SELECT 1 FROM agent.mmi_artifacts a WHERE a.tenant_id=agent.mmi_parse_jobs.tenant_id"
                " AND a.id=agent.mmi_parse_jobs.artifact_id AND a.owner_user_id=agent.mmi_parse_jobs.owner_user_id"
                " AND a.workspace_id=agent.mmi_parse_jobs.workspace_id"
                " AND a.quarantine_state='admitted' AND a.expires_at>clock_timestamp()) RETURNING *",
                (
                    lease_owner,
                    str(lease_seconds),
                    principal.tenant_id,
                    job_id,
                    principal.owner_user_id,
                    principal.workspace_id,
                ),
            ).fetchone()
            if row is None:
                current = c.execute(
                    "SELECT status FROM agent.mmi_parse_jobs WHERE tenant_id=%s AND id=%s AND owner_user_id=%s",
                    (principal.tenant_id, job_id, principal.owner_user_id),
                ).fetchone()
                if current and current["status"] == "cancelled":
                    raise MmiError("CANCELLED", "job cancelled")
                raise MmiError("STALE_LEASE", "job is not claimable")
            return _job(row)

    def finish_job(
        self,
        principal: Principal,
        job_id: str,
        *,
        lease_owner: str,
        lease_epoch: int,
        outcome: dict[str, Any] | None,
        document: dict[str, Any] | None,
        error_code: str | None,
        metadata_encrypted: bool = False,
        key_version: str | None = None,
        verification_version: str | None = None,
        verification_summary: dict[str, Any] | None = None,
    ) -> bool:
        from psycopg.types.json import Jsonb

        with self.db.tx(principal.tenant_id) as c:
            row = c.execute(
                "UPDATE agent.mmi_parse_jobs AS j SET status=%s, outcome_json=%s, document_json=%s, error_code=%s,"
                " metadata_encrypted=%s, key_version=%s, verification_version=%s, verification_summary_json=%s,"
                " updated_at=now() WHERE j.tenant_id=%s AND j.id=%s AND j.owner_user_id=%s AND j.workspace_id=%s"
                " AND j.status='leased' AND j.lease_owner=%s AND j.lease_epoch=%s AND j.lease_expires_at>now()"
                " AND j.expires_at>now() AND agent.scope_active(j.tenant_id, j.owner_user_id, j.workspace_id)"
                " AND EXISTS (SELECT 1 FROM agent.mmi_artifacts a WHERE a.tenant_id=j.tenant_id"
                " AND a.id=j.artifact_id AND a.owner_user_id=j.owner_user_id AND a.workspace_id=j.workspace_id"
                " AND a.quarantine_state='admitted' AND a.expires_at>now()) RETURNING j.id",
                (
                    "succeeded" if outcome is not None else "failed",
                    Jsonb(outcome) if outcome is not None else None,
                    Jsonb(document) if document is not None else None,
                    error_code,
                    bool(metadata_encrypted and (outcome is not None or document is not None)),
                    key_version,
                    verification_version,
                    Jsonb(verification_summary) if verification_summary is not None else None,
                    principal.tenant_id,
                    job_id,
                    principal.owner_user_id,
                    principal.workspace_id,
                    lease_owner,
                    lease_epoch,
                ),
            ).fetchone()
            return row is not None

    def cancel_job(self, principal: Principal, job_id: str) -> JobRecord:
        with self.db.tx(principal.tenant_id) as c:
            row = c.execute(
                "UPDATE agent.mmi_parse_jobs SET status='cancelled', error_code='CANCELLED',"
                " updated_at=now() WHERE tenant_id=%s AND id=%s AND owner_user_id=%s"
                " AND status<>'succeeded' RETURNING *",
                (principal.tenant_id, job_id, principal.owner_user_id),
            ).fetchone()
            if row is None:
                row = c.execute(
                    "SELECT * FROM agent.mmi_parse_jobs WHERE tenant_id=%s AND id=%s AND owner_user_id=%s",
                    (principal.tenant_id, job_id, principal.owner_user_id),
                ).fetchone()
                if row is None:
                    raise MmiError("POLICY_DENIED", "job not found")
            return _job(row)

    def count_active_jobs(self, principal: Principal) -> int:
        row = self._one(
            principal,
            "SELECT count(*) AS n FROM agent.mmi_parse_jobs"
            " WHERE tenant_id=%s AND owner_user_id=%s"
            " AND status='leased' AND lease_expires_at > clock_timestamp()",
            (principal.tenant_id, principal.owner_user_id),
        )
        return int(row["n"]) if row is not None else 0

    def purge_expired(self, principal: Principal) -> tuple[str, ...]:
        with self.db.tx(principal.tenant_id) as c:
            rows = c.execute(
                "UPDATE agent.mmi_artifacts SET quarantine_state='revoked',"
                " revoked_at=coalesce(revoked_at, clock_timestamp())"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " AND (expires_at <= clock_timestamp() OR quarantine_state='revoked')"
                " RETURNING id, storage_key",
                (principal.tenant_id, principal.owner_user_id, principal.workspace_id),
            ).fetchall()
            expired_ids = [str(r["id"]) for r in rows]
            if expired_ids:
                c.execute(
                    "UPDATE agent.mmi_parse_jobs SET status='cancelled', outcome_json=NULL,"
                    " document_json=NULL, metadata_encrypted=false, key_version=NULL,"
                    " error_code=coalesce(error_code, 'EXPIRED'), updated_at=clock_timestamp()"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND artifact_id = ANY(%s) AND status<>'cancelled'",
                    (principal.tenant_id, principal.owner_user_id, principal.workspace_id, expired_ids),
                )
            return tuple(str(r["storage_key"]) for r in rows)

    def referenced_storage_keys(self, *, tenant_id: str | None = None) -> tuple[set[str], set[str]]:
        if tenant_id is None:
            # Querying across tenants is only allowed from a system/admin connection; refuse ambiguous cross-tenant query.
            raise MmiError("POLICY_DENIED", "tenant_id required for referenced_storage_keys in PostgresStore")
        with self.db.tx(tenant_id) as c:
            art_rows = c.execute(
                "SELECT storage_key FROM agent.mmi_artifacts"
                " WHERE tenant_id=%s AND quarantine_state<>'revoked' AND expires_at>clock_timestamp()",
                (tenant_id,),
            ).fetchall()
            up_rows = c.execute(
                "SELECT id FROM agent.mmi_upload_sessions"
                " WHERE tenant_id=%s AND state='open' AND expires_at>clock_timestamp()",
                (tenant_id,),
            ).fetchall()
            return (
                {str(r["storage_key"]) for r in art_rows},
                {str(r["id"]) for r in up_rows},
            )


def _upload(row: dict[str, Any]) -> UploadSession:
    return UploadSession(
        row["id"],
        Principal(row["tenant_id"], row["owner_user_id"], row["workspace_id"]),
        row["original_filename"],
        row["declared_media_type"],
        row["expected_bytes"],
        row["content_sha256"],
        row["idempotency_key"],
        row["received_bytes"],
        int(row.get("chunk_count") or 0),
        row["state"],
        row.get("artifact_id"),
        _iso(row["created_at"]) or "",
        _iso(row["expires_at"]) or "",
    )


def _artifact(row: dict[str, Any]) -> ArtifactRecord:
    return ArtifactRecord(
        row["id"],
        Principal(row["tenant_id"], row["owner_user_id"], row["workspace_id"]),
        row["original_filename"],
        row["declared_media_type"],
        row["detected_format"],
        row["content_sha256"],
        row["byte_length"],
        row["storage_key"],
        row["quarantine_state"],
        _iso(row["created_at"]) or "",
        _iso(row["expires_at"]) or "",
        _iso(row.get("revoked_at")),
        bool(row.get("metadata_encrypted", False)),
        row.get("key_version"),
        _iso(row.get("retention_expires_at")),
    )


def _job(row: dict[str, Any]) -> JobRecord:
    return JobRecord(
        row["id"],
        Principal(row["tenant_id"], row["owner_user_id"], row["workspace_id"]),
        row["artifact_id"],
        row["parse_key"],
        row["request_sha256"],
        dict(row["request_json"]),
        row["status"],
        row.get("lease_owner"),
        row["lease_epoch"],
        _iso(row.get("lease_expires_at")),
        row.get("outcome_json"),
        row.get("document_json"),
        row.get("error_code"),
        row["attempts"],
        _iso(row["created_at"]) or "",
        _iso(row["updated_at"]) or "",
        _iso(row["expires_at"]) or "",
        bool(row.get("metadata_encrypted", False)),
        row.get("key_version"),
        row.get("verification_version"),
        row.get("verification_summary_json"),
    )
