"""Application service for upload, quarantine, parse jobs and grounded retrieval."""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from aiagent_core.evidence import (
    CanonicalEvidenceStore,
    CanonicalEvidenceV1,
    CanonicalObservationV1,
)

from .blobstore import QuarantineBlobStore
from .context import grounded_answer, retrieve
from .contracts import MmiCandidate, MmiRequestV1, canonical_parse_key
from .detection import Detection
from .errors import MmiError
from .ids import uuid7
from .limits import MmiLimits
from .parser_registry import parser_build_digest
from .parsers.audio_video import AUDIO_VIDEO_FORMATS
from .parsers.base import Document
from .pipeline import AsrWorkerOnlyParserExecutor, ParserExecutor, Pipeline, citations_from_outcome
from .store import ArtifactRecord, JobRecord, Principal, Store, UploadSession

_SHA = re.compile(r"^[0-9a-f]{64}$")
_CHUNK_MAX = 1 << 20
_ASR_UPLOAD_EXTENSIONS = frozenset(f".{fmt}" for fmt in AUDIO_VIDEO_FORMATS)
_ASR_ALLOWED_GENERIC_MIMES = frozenset(
    {
        "",
        "application/octet-stream",
        "binary/octet-stream",
        "application/unknown",
        "unknown",
        "application/ogg",
        "application/mp4",
    }
)
_ASR_ONLY_DENIED_MSG = (
    "MMI_PRODUCTION_NON_ASR_DISABLED: only isolated ASR audio/video ingestion is enabled in production"
)


def _validate_asr_only_upload_declaration(original_filename: str, declared_media_type: str) -> None:
    display_name = safe_display_name(original_filename)
    dot = display_name.rfind(".")
    ext = display_name[dot:].lower() if dot > 0 else ""
    if ext and ext not in _ASR_UPLOAD_EXTENSIONS:
        raise MmiError("POLICY_DENIED", _ASR_ONLY_DENIED_MSG, http_status=403)
    mime = declared_media_type.split(";", 1)[0].strip().lower()
    if mime and not (mime.startswith("audio/") or mime.startswith("video/") or mime in _ASR_ALLOWED_GENERIC_MIMES):
        raise MmiError("POLICY_DENIED", _ASR_ONLY_DENIED_MSG, http_status=403)


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _plus(seconds: int) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def _deadline_seconds(value: str) -> float:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        return 0.0
    return (parsed - datetime.now(UTC)).total_seconds()


def _deadline_elapsed(value: str) -> bool:
    return _deadline_seconds(value) <= 0.0


def safe_display_name(raw: str) -> str:
    name = unicodedata.normalize("NFKC", raw or "upload").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable() and ch not in "\x00\r\n")
    name = name.strip().strip(".") or "upload"
    return name[:255]


@dataclass(frozen=True, slots=True)
class ServiceConfig:
    upload_ttl_seconds: int = 3600
    artifact_ttl_seconds: int = 7 * 24 * 3600
    job_ttl_seconds: int = 24 * 3600
    lease_seconds: int = 120
    chunk_bytes: int = 1 << 20


class MultimodalService:
    def __init__(
        self,
        *,
        store: Store,
        blobs: QuarantineBlobStore,
        executor: ParserExecutor | None,
        limits: MmiLimits | None = None,
        config: ServiceConfig | None = None,
        isolation_note: str = "",
        evidence_store: CanonicalEvidenceStore | None = None,
    ) -> None:
        self.store = store
        self.blobs = blobs
        self.limits = limits or MmiLimits()
        self.config = config or ServiceConfig()
        self.executor = executor
        self.pipeline = Pipeline(self.limits, executor) if executor is not None else None
        self.isolation_note = isolation_note
        if evidence_store is not None:
            self.evidence_store = evidence_store
        else:
            store_db = getattr(store, 'db', None)
            self.evidence_store = CanonicalEvidenceStore(db=store_db)
        self._complete_lock = threading.Lock()
        self._parse_slots = threading.BoundedSemaphore(max(1, int(self.limits.max_parallel_host)))
        self._cancel_lock = threading.Lock()
        self._job_cancels: dict[tuple[str, str], threading.Event] = {}

    # ------------------------------------------------------------------ upload
    def begin_upload(
        self,
        principal: Principal,
        *,
        original_filename: str,
        declared_media_type: str,
        expected_bytes: int,
        content_sha256: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        if expected_bytes < 1 or expected_bytes > self.limits.max_file_bytes:
            raise MmiError("MAX_INPUT", "declared size is outside the allowed range")
        if not _SHA.fullmatch(content_sha256):
            raise MmiError("MAX_INPUT", "contentSha256 must be lowercase hex SHA-256")
        if not idempotency_key or len(idempotency_key) > 256:
            raise MmiError("POLICY_DENIED", "idempotency key is required")
        if isinstance(self.executor, AsrWorkerOnlyParserExecutor):
            _validate_asr_only_upload_declaration(original_filename, declared_media_type)
        session = self.store.create_upload(
            principal,
            upload_id=uuid7(),
            original_filename=safe_display_name(original_filename),
            declared_media_type=declared_media_type[:128] or "application/octet-stream",
            expected_bytes=expected_bytes,
            content_sha256=content_sha256,
            idempotency_key=idempotency_key,
            expires_at=_plus(self.config.upload_ttl_seconds),
        )
        return {
            "uploadId": session.id,
            "chunkBytes": self.config.chunk_bytes,
            "expectedBytes": session.expected_bytes,
            "receivedBytes": session.received_bytes,
            "chunkCount": session.chunk_count,
            "state": session.state,
            "expiresAt": session.expires_at,
        }

    def put_chunk(
        self,
        principal: Principal,
        upload_id: str,
        index: int,
        data: bytes,
        claimed_sha256: str | None,
    ) -> dict[str, Any]:
        session = self.store.get_upload(principal, upload_id)
        if session is None:
            raise MmiError("POLICY_DENIED", "upload not found")
        if session.state != "open" or session.expires_at < _now():
            raise MmiError("POLICY_DENIED", "upload is not open")
        if not data or len(data) > min(self.config.chunk_bytes, _CHUNK_MAX):
            raise MmiError("MAX_INPUT", "chunk size is outside the allowed range")
        digest = hashlib.sha256(data).hexdigest()
        if claimed_sha256 is not None and claimed_sha256 != digest:
            raise MmiError("SOURCE_MISMATCH", "chunk digest mismatch")
        published = False
        try:
            # The DB transaction owns a per-(upload,index) lock for the whole FS-publish -> DB-append
            # sequence. Cleanup reacquires the same lock, so a concurrent accepted writer cannot be
            # unlinked between the DB check and the unlink (the previous TOCTOU bug).
            with self.store.chunk_transaction(principal, upload_id, index) as chunk:
                existing = chunk.get()
                if existing is not None and existing != (len(data), digest):
                    raise MmiError("CHUNK_CONFLICT", "chunk replay differs from the accepted chunk")
                if existing is None and session.received_bytes + len(data) > session.expected_bytes:
                    raise MmiError("MAX_INPUT", "upload exceeds declared size")
                self.blobs.put_chunk(principal.tenant_id, upload_id, index, data)
                published = True
                updated = chunk.append(byte_length=len(data), chunk_sha256=digest)
        except Exception:
            # FS-before-DB is intentional: a DB row must never claim bytes that are not durable.
            # If the DB did not accept this chunk, remove only the exact bytes we published so a
            # later request with different bytes is not permanently blocked by an orphan. The
            # cleanup transaction holds the same lock while it re-checks and unlinks.
            if published:
                try:
                    with self.store.chunk_transaction(principal, upload_id, index) as chunk:
                        if chunk.get() is None:
                            self.blobs.delete_chunk(principal.tenant_id, upload_id, index, digest)
                except Exception:
                    # DB unavailable: keep the bytes. An orphan is recoverable; deleting an accepted
                    # chunk because the confirming read failed is not.
                    pass
            raise
        return {
            "uploadId": upload_id,
            "receivedBytes": updated.received_bytes,
            "chunkCount": updated.chunk_count,
            "state": updated.state,
        }

    def complete_upload(self, principal: Principal, upload_id: str) -> dict[str, Any]:
        with self._complete_lock:
            return self._complete_upload_locked(principal, upload_id)

    def _complete_upload_locked(self, principal: Principal, upload_id: str) -> dict[str, Any]:
        session = self.store.get_upload(principal, upload_id)
        if session is None:
            raise MmiError("POLICY_DENIED", "upload not found")
        if session.state == "completed" and session.artifact_id:
            # A retry after a lost ACK must obey the same authorization as get_artifact. Returning
            # a revoked/expired projection here would reopen access through the completion path.
            # Do not delete staging here: a cross-process finalizer may still be reading it. Its
            # cleanup needs the durable FINALIZING reservation and reader grace period (R5-02).
            artifact = self.store.get_artifact(principal, session.artifact_id)
            if artifact is None or artifact.quarantine_state == "revoked" or artifact.expires_at < _now():
                raise MmiError("POLICY_DENIED", "artifact not found or expired")
            if artifact.quarantine_state == "quarantined":
                # Complete committed but admission did not. Re-running complete repairs it instead of
                # returning a quarantined artifact that no parse job can use.
                artifact = self.store.admit_artifact(principal, artifact.id)
            if artifact.quarantine_state != "admitted":
                raise MmiError("POLICY_DENIED", "artifact is not admitted")
            return _artifact_projection(artifact)
        if session.state != "open" or session.expires_at < _now():
            raise MmiError("POLICY_DENIED", "upload is not open")
        if session.received_bytes != session.expected_bytes:
            raise MmiError("MAX_INPUT", "upload is incomplete")
        artifact_id = uuid7()
        commit_attempted = False
        stored = self.blobs.finalize(
            principal.tenant_id,
            upload_id,
            artifact_id,
            expected_sha256=session.content_sha256,
            expected_bytes=session.expected_bytes,
            chunk_count=session.chunk_count,
        )
        try:
            raw = self.blobs.read(stored.storage_key, stored.sha256, stored.byte_length)
            asr_only = isinstance(self.executor, AsrWorkerOnlyParserExecutor)
            if asr_only:
                detection = _detect(raw, session, self.limits, asr_only=True)
                if detection.format not in AUDIO_VIDEO_FORMATS:
                    raise MmiError("POLICY_DENIED", _ASR_ONLY_DENIED_MSG, http_status=403)
            else:
                detection = (
                    self.pipeline.detect(
                        raw,
                        file_name=session.original_filename,
                        declared_mime=session.declared_media_type,
                    )
                    if self.pipeline is not None
                    else _detect(raw, session, self.limits)
                )
            # From this point the DB may have committed even if the client loses the ACK. Never
            # delete the final blob on an exception: an orphan is recoverable, a referenced blob is
            # not. A duplicate finalizer that loses the race gets the existing artifact and removes
            # only its own unreferenced final blob.
            commit_attempted = True
            artifact = self.store.complete_upload(
                principal,
                upload_id=upload_id,
                artifact_id=artifact_id,
                detected_format=detection.format,
                storage_key=stored.storage_key,
                content_sha256=stored.sha256,
                byte_length=stored.byte_length,
                expires_at=_plus(self.config.artifact_ttl_seconds),
                metadata_encrypted=self.blobs.encrypted_at_rest,
                key_version=self.blobs.active_key_id,
                retention_expires_at=_plus(self.config.artifact_ttl_seconds),
            )
            if artifact.storage_key != stored.storage_key:
                self.blobs.delete(stored.storage_key)
            # The artifact row now owns the final blob. Staging is no longer needed, but its
            # cleanup must happen only after this commit; finalize() deliberately retained it.
            self.blobs.cleanup_upload(principal.tenant_id, upload_id)
            artifact = self.store.admit_artifact(principal, artifact.id)
            return _artifact_projection(artifact)
        except Exception:
            # Before the DB call, keep staging so the same upload can be finalized again. Once the
            # DB call is attempted, keep the final blob even on exception because COMMIT may have
            # succeeded and the ACK may have been lost.
            if not commit_attempted:
                self.blobs.delete(stored.storage_key)
            raise

    def get_artifact(self, principal: Principal, artifact_id: str) -> dict[str, Any]:
        artifact = self.store.get_artifact(principal, artifact_id)
        if artifact is None:
            raise MmiError("POLICY_DENIED", "artifact not found")
        if artifact.expires_at < _now():
            self.purge_expired(principal)
            raise MmiError("POLICY_DENIED", "artifact expired")
        if artifact.quarantine_state != "admitted":
            raise MmiError("POLICY_DENIED", "artifact not found")
        return _artifact_projection(artifact)

    def revoke_artifact(self, principal: Principal, artifact_id: str) -> dict[str, Any]:
        with self._cancel_lock:
            for (tenant, _job_id), ev in self._job_cancels.items():
                if tenant == principal.tenant_id:
                    ev.set()
        artifact = self.store.revoke_artifact(principal, artifact_id)
        self.blobs.delete(artifact.storage_key)
        self.evidence_store.revoke_evidence(
            principal.tenant_id,
            source_artifact_id=artifact_id,
            reason="owner_revoked",
        )
        return _artifact_projection(artifact)

    def purge_expired(self, principal: Principal) -> int:
        purged_keys = self.store.purge_expired(principal)
        for key in purged_keys:
            self.blobs.delete(key)
        return len(purged_keys)

    def ops_gc_expired_staging(self, expired_pairs: set[tuple[str, str]]) -> int:
        """Ops maintenance path: remove only DB-confirmed expired upload staging directories."""
        return self.blobs.gc_stale_staging(
            max_age_seconds=self.config.upload_ttl_seconds,
            expired_pairs=expired_pairs,
        )

    def ops_gc_orphan_blobs(self, *, tenant_id: str, min_age_seconds: int = 300) -> int:
        """DB-first orphan GC: only deletes blob objects unreferenced by any active DB row/upload."""
        active_keys, active_uploads = self.store.referenced_storage_keys(tenant_id=tenant_id)
        return self.blobs.gc_orphan_blobs(
            referenced_storage_keys=active_keys,
            active_tenant_ids={tenant_id} if active_uploads else None,
            grace_seconds=min_age_seconds,
        )

    def ops_rotate_blob_key(self, principal: Principal, artifact_id: str) -> dict[str, Any]:
        """Re-encrypt an admitted artifact blob under the active encryption key."""
        artifact = self.store.get_artifact(principal, artifact_id)
        if artifact is None or artifact.quarantine_state == "revoked" or artifact.expires_at <= _now():
            raise MmiError("POLICY_DENIED", "artifact not found")
        new_key_id = self.blobs.rotate_blob_key(artifact.storage_key, artifact.content_sha256, artifact.byte_length)
        return {"artifactId": artifact.id, "keyVersion": new_key_id}

    # --------------------------------------------------------------- parse jobs
    def start_parse(
        self,
        principal: Principal,
        artifact_id: str,
        *,
        request: MmiRequestV1,
        idempotency_key: str,
    ) -> JobRecord:
        if self.pipeline is None:
            raise MmiError(
                "POLICY_DENIED",
                "isolated parser executor is not configured; in-process fallback is disabled",
            )
        artifact = self.store.get_artifact(principal, artifact_id)
        if artifact is None or artifact.quarantine_state != "admitted":
            raise MmiError("POLICY_DENIED", "artifact not found")
        if artifact.expires_at < _now():
            raise MmiError("POLICY_DENIED", "artifact expired")
        if request.source_artifact_id != artifact.id:
            raise MmiError("SOURCE_MISMATCH", "request source does not match artifact")
        if (
            isinstance(self.executor, AsrWorkerOnlyParserExecutor)
            and artifact.detected_format not in AUDIO_VIDEO_FORMATS
        ):
            raise MmiError(
                "POLICY_DENIED",
                "MMI_PRODUCTION_NON_ASR_DISABLED: only isolated ASR audio/video ingestion is enabled in production",
                http_status=403,
            )
        parse_key = canonical_parse_key(
            tenant_id=principal.tenant_id,
            owner_id=principal.owner_user_id,
            source_artifact_id=artifact.id,
            source_sha256=artifact.content_sha256,
            request=request,
            policy_revision="mmi/1",
            parser_build_digest=parser_build_digest(),
            visibility="private",
        )
        request_json = request.to_dict()
        request_sha = hashlib.sha256(
            __import__("json").dumps(request_json, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return self.store.create_job(
            principal,
            job_id=uuid7(),
            artifact_id=artifact.id,
            parse_key=parse_key,
            request_sha256=request_sha,
            request=request_json,
            expires_at=_plus(self.config.job_ttl_seconds),
        )

    def run_job(self, principal: Principal, job_id: str, *, lease_owner: str | None = None) -> JobRecord:
        if self.pipeline is None:
            raise MmiError("POLICY_DENIED", "isolated parser executor is unavailable")
        if self.store.count_active_jobs(principal) >= self.limits.max_parallel_per_owner:
            raise MmiError(
                "RATE_LIMITED",
                "concurrent parse limit per owner exceeded",
                retryable=True,
                http_status=429,
            )
        if not self._parse_slots.acquire(blocking=False):
            raise MmiError(
                "RATE_LIMITED",
                "parser host concurrency limit exceeded",
                retryable=True,
                http_status=429,
            )
        cancel_ev = threading.Event()
        key = (principal.tenant_id, job_id)
        try:
            owner = lease_owner or f"inprocess:{uuid7()}"
            job = self.store.claim_job(
                principal,
                job_id,
                lease_owner=owner,
                lease_seconds=self.config.lease_seconds,
                max_parallel_per_owner=self.limits.max_parallel_per_owner,
            )
            with self._cancel_lock:
                existing_ev = self._job_cancels.get(key)
                if existing_ev is not None:
                    cancel_ev = existing_ev
                else:
                    self._job_cancels[key] = cancel_ev
            artifact = self.store.get_artifact(principal, job.artifact_id)
            if artifact is None or artifact.quarantine_state != "admitted" or artifact.expires_at <= _now():
                if artifact is not None and artifact.expires_at <= _now():
                    self.purge_expired(principal)
                self.store.finish_job(
                    principal,
                    job.id,
                    lease_owner=owner,
                    lease_epoch=job.lease_epoch,
                    outcome=None,
                    document=None,
                    error_code="OWNER_REVOKED",
                )
                raise MmiError("OWNER_REVOKED", "artifact is no longer available")
            try:
                raw = self.blobs.read(artifact.storage_key, artifact.content_sha256, artifact.byte_length)
                request = MmiRequestV1.from_dict(job.request)
                remaining = _deadline_seconds(request.deadline_at)
                if remaining <= 0.0:
                    raise MmiError("PARSE_TIMEOUT", "request deadline elapsed before parsing", retryable=True)
                detection = self.pipeline.detect(
                    raw,
                    file_name=artifact.original_filename,
                    declared_mime=artifact.declared_media_type,
                )
                if detection.format != artifact.detected_format:
                    raise MmiError("MIME_MISMATCH", "format changed since quarantine admission")
                if (
                    isinstance(self.executor, AsrWorkerOnlyParserExecutor)
                    and detection.format not in AUDIO_VIDEO_FORMATS
                ):
                    raise MmiError(
                        "POLICY_DENIED",
                        "MMI_PRODUCTION_NON_ASR_DISABLED: only isolated ASR audio/video ingestion is enabled in production",
                        http_status=403,
                    )
                budget = min(float(self.limits.wall_clock_seconds), float(self.config.lease_seconds), remaining)
                deadline = time.monotonic() + max(0.001, budget)
                result = self.pipeline.process(
                    source_artifact_id=artifact.id,
                    source_sha256=artifact.content_sha256,
                    raw=raw,
                    request=request,
                    detection=detection,
                    run_ocr=request.allow_local_ocr,
                    deadline_monotonic=deadline,
                    cancel_event=cancel_ev,
                    tenant_id=principal.tenant_id,
                    user_id=principal.owner_user_id,
                    workspace_id=principal.workspace_id,
                )
                if _deadline_elapsed(request.deadline_at):
                    raise MmiError("PARSE_TIMEOUT", "request deadline elapsed before commit", retryable=True)
                outcome_with_prov = dict(result.outcome)
                outcome_with_prov["provenance"] = {
                    "profile": os.environ.get("AIAGENT_PROFILE", "production").strip().lower(),
                    "isolation": self.isolation_note or "unknown",
                    "sourceSha256": artifact.content_sha256,
                    "verifierVersion": "1.1.0",
                }
                verification_summary = {
                    "anchored": result.verification.anchored,
                    "unverified": result.verification.unverified,
                    "contradicted": result.verification.contradicted,
                    "warnings": list(result.verification.warnings),
                }
                doc_dict = result.document.to_dict()
                if self.blobs.encrypted_at_rest:
                    stored_outcome = self.blobs.seal_json(
                        principal.tenant_id, job.id, outcome_with_prov, purpose="outcome"
                    )
                    stored_document = self.blobs.seal_json(principal.tenant_id, job.id, doc_dict, purpose="document")
                    meta_encrypted = True
                    meta_key_version = self.blobs.active_key_id
                else:
                    stored_outcome = outcome_with_prov
                    stored_document = doc_dict
                    meta_encrypted = False
                    meta_key_version = None
                ok = self.store.finish_job(
                    principal,
                    job.id,
                    lease_owner=owner,
                    lease_epoch=job.lease_epoch,
                    outcome=stored_outcome,
                    document=stored_document,
                    error_code=None,
                    metadata_encrypted=meta_encrypted,
                    key_version=meta_key_version,
                    verification_version="1.1.0",
                    verification_summary=verification_summary,
                )
                if not ok:
                    raise MmiError("STALE_LEASE", "lease was lost before commit")
                project_parse_to_canonical_evidence(
                    self.evidence_store,
                    principal=principal,
                    artifact=artifact,
                    job_id=job.id,
                    document=result.document,
                    outcome=outcome_with_prov,
                )
                finished = self.store.get_job(principal, job.id)
                if finished is None:
                    raise MmiError("STALE_LEASE", "job disappeared")
                return finished
            except MmiError as exc:
                self.store.finish_job(
                    principal,
                    job.id,
                    lease_owner=owner,
                    lease_epoch=job.lease_epoch,
                    outcome=None,
                    document=None,
                    error_code=exc.code,
                )
                raise
            except Exception as exc:
                self.store.finish_job(
                    principal,
                    job.id,
                    lease_owner=owner,
                    lease_epoch=job.lease_epoch,
                    outcome=None,
                    document=None,
                    error_code="PARSER_CRASH",
                )
                raise MmiError("PARSER_CRASH", f"parser fault: {type(exc).__name__}") from exc
        finally:
            with self._cancel_lock:
                self._job_cancels.pop(key, None)
            self._parse_slots.release()

    def _unseal_job_dict(
        self, principal: Principal, job: JobRecord, payload: dict[str, Any] | None, *, purpose: str
    ) -> dict[str, Any] | None:
        if payload is None:
            return None
        if "__enc__" in payload or job.metadata_encrypted:
            return self.blobs.unseal_json(principal.tenant_id, job.id, payload, purpose=purpose)
        return payload

    def get_job(self, principal: Principal, job_id: str) -> dict[str, Any]:
        job = self.store.get_job(principal, job_id)
        if job is None:
            raise MmiError("POLICY_DENIED", "job not found")
        if job.expires_at <= _now():
            raise MmiError("POLICY_DENIED", "job expired")
        artifact = self.store.get_artifact(principal, job.artifact_id)
        if artifact is None or artifact.quarantine_state == "revoked" or artifact.expires_at <= _now():
            # Do not expose an outcome or citations derived from a revoked/expired source.
            if artifact is not None and artifact.expires_at <= _now():
                self.purge_expired(principal)
            raise MmiError("POLICY_DENIED", "job not found")
        unsealed_outcome = self._unseal_job_dict(principal, job, job.outcome, purpose="outcome")
        return _job_projection(job, artifact, outcome_override=unsealed_outcome)

    def cancel_job(self, principal: Principal, job_id: str) -> dict[str, Any]:
        with self._cancel_lock:
            ev = self._job_cancels.setdefault((principal.tenant_id, job_id), threading.Event())
            ev.set()
        job = self.store.cancel_job(principal, job_id)
        artifact = self.store.get_artifact(principal, job.artifact_id)
        unsealed_outcome = self._unseal_job_dict(principal, job, job.outcome, purpose="outcome")
        return _job_projection(job, artifact, outcome_override=unsealed_outcome)

    # ---------------------------------------------------------------- retrieval
    def retrieve(self, principal: Principal, artifact_id: str, query: str, *, limit: int = 8) -> dict[str, Any]:
        job, document = self._succeeded_document(principal, artifact_id)
        chunks = retrieve(document, query, limit=limit)
        return {
            "artifactId": artifact_id,
            "jobId": job.id,
            "query": query,
            "chunks": [chunk.to_dict() for chunk in chunks],
            "untrusted": True,
        }

    def ask(self, principal: Principal, artifact_id: str, question: str) -> dict[str, Any]:
        job, document = self._succeeded_document(principal, artifact_id)
        outcome = self._unseal_job_dict(principal, job, job.outcome, purpose="outcome") or {}
        candidates = [MmiCandidate.from_dict(c) for c in outcome.get("candidates", [])]
        answer = grounded_answer(question, candidates, document=document)
        answer["artifactId"] = artifact_id
        answer["jobId"] = job.id
        answer["contextChunks"] = [chunk.to_dict() for chunk in retrieve(document, question, limit=4)]
        return answer

    def _succeeded_document(self, principal: Principal, artifact_id: str) -> tuple[JobRecord, Document]:
        artifact = self.store.get_artifact(principal, artifact_id)
        if artifact is None or artifact.quarantine_state != "admitted" or artifact.expires_at <= _now():
            raise MmiError("POLICY_DENIED", "artifact not found")
        job = self.store.latest_job(principal, artifact_id)
        if (
            job is None
            or job.status != "succeeded"
            or job.document is None
            or job.outcome is None
            or job.expires_at <= _now()
        ):
            raise MmiError("POLICY_DENIED", "no succeeded parse job for artifact")
        raw_doc = self._unseal_job_dict(principal, job, job.document, purpose="document")
        if raw_doc is None:
            raise MmiError("PARSER_CRASH", "stored document projection is missing")
        try:
            document = Document.from_dict(raw_doc)
        except (KeyError, TypeError, ValueError) as exc:
            raise MmiError("PARSER_CRASH", "stored document projection is invalid") from exc
        return job, document

    def citations(self, principal: Principal, job_id: str) -> list[dict[str, Any]]:
        job = self.store.get_job(principal, job_id)
        if job is None or job.outcome is None or job.expires_at <= _now():
            return []
        artifact = self.store.get_artifact(principal, job.artifact_id)
        if artifact is None or artifact.quarantine_state != "admitted" or artifact.expires_at <= _now():
            return []
        outcome = self._unseal_job_dict(principal, job, job.outcome, purpose="outcome")
        if outcome is None:
            return []
        return citations_from_outcome(
            outcome, fmt=artifact.detected_format, artifact_id=artifact.id, sha=artifact.content_sha256
        )


def _detect(raw: bytes, session: UploadSession, limits: MmiLimits, *, asr_only: bool = False) -> Detection:
    from .detection import DeclaredInput, detect

    return detect(
        raw,
        DeclaredInput(file_name=session.original_filename, declared_mime=session.declared_media_type),
        limits,
        asr_only=asr_only,
    )


def _artifact_projection(artifact: ArtifactRecord) -> dict[str, Any]:
    return {
        "artifactId": artifact.id,
        "displayName": artifact.original_filename,
        "declaredMediaType": artifact.declared_media_type,
        "format": artifact.detected_format,
        "sha256": artifact.content_sha256,
        "byteLength": artifact.byte_length,
        "quarantineState": artifact.quarantine_state,
        "createdAt": artifact.created_at,
        "expiresAt": artifact.expires_at,
        "revokedAt": artifact.revoked_at,
        "metadataEncrypted": artifact.metadata_encrypted,
        "keyVersion": artifact.key_version,
        "retentionExpiresAt": artifact.retention_expires_at,
    }


def _job_projection(
    job: JobRecord,
    artifact: ArtifactRecord | None,
    *,
    outcome_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "jobId": job.id,
        "artifactId": job.artifact_id,
        "status": job.status,
        "attempts": job.attempts,
        "errorCode": job.error_code,
        "createdAt": job.created_at,
        "updatedAt": job.updated_at,
        "leaseEpoch": job.lease_epoch,
        "metadataEncrypted": job.metadata_encrypted,
        "keyVersion": job.key_version,
        "verificationVersion": job.verification_version,
        "verificationSummary": job.verification_summary,
    }
    outcome = outcome_override if outcome_override is not None else job.outcome
    if (
        outcome is not None
        and artifact is not None
        and artifact.quarantine_state == "admitted"
        and artifact.expires_at > _now()
        and job.expires_at > _now()
    ):
        payload["outcome"] = outcome
        payload["citations"] = citations_from_outcome(
            outcome, fmt=artifact.detected_format, artifact_id=artifact.id, sha=artifact.content_sha256
        )
    return payload


def _stable_canonical_id(prefix: str, *parts: str) -> str:
    h = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]
    return f"{prefix}_{h}"


def project_parse_to_canonical_evidence(
    evidence_store: CanonicalEvidenceStore,
    *,
    principal: Principal,
    artifact: ArtifactRecord,
    job_id: str,
    document: Document,
    outcome: dict[str, Any],
) -> tuple[list[str], list[str]]:
    """Project committed MMI parse outputs into CanonicalEvidenceStore without duplicating raw bytes."""
    source_kind = "audio_video" if artifact.detected_format in AUDIO_VIDEO_FORMATS else "mmi_artifact"
    parser_version = document.parser_revision or "aiagent-multimodal/1.0.0"
    ocr_meta = document.metadata.get("ocr") if isinstance(document.metadata.get("ocr"), dict) else {}
    quality_report = (
        document.metadata.get("qualityReport") if isinstance(document.metadata.get("qualityReport"), dict) else {}
    )
    quality_warnings = tuple(str(w) for w in (quality_report.get("warnings") or ()))
    now_iso = _now()

    observation_ids: list[str] = []
    evidence_ids: list[str] = []

    for idx, block in enumerate(document.blocks(), start=1):
        if block.extraction_method == "ocr":
            obs_type = "ocr_region"
        elif block.locator.kind == "media_time":
            obs_type = "audio_transcript"
        else:
            obs_type = "text_span"

        loc_dict = block.locator.to_dict()
        if obs_type == "ocr_region":
            if block.locator.normalized_bbox is not None:
                loc_dict["bbox"] = list(block.locator.normalized_bbox)
            if block.locator.source_width_px and block.locator.source_height_px:
                loc_dict["image_size"] = [block.locator.source_width_px, block.locator.source_height_px]
            if ocr_meta.get("transformId"):
                loc_dict["transform_id"] = ocr_meta["transformId"]
            if ocr_meta.get("transformMatrix"):
                loc_dict["transform_matrix"] = ocr_meta["transformMatrix"]
        elif block.locator.kind == "media_time":
            loc_dict["timestamp_ms"] = block.locator.start_ms
            loc_dict["segment_id"] = block.block_id
        elif block.locator.kind == "pdf":
            loc_dict["page"] = block.locator.page1

        if block.recognition_confidence_raw is not None:
            conf = max(0.0, min(1.0, float(block.recognition_confidence_raw) / 100.0))
        else:
            conf = 1.0 if block.extraction_method != "ocr" else 0.0

        flags = tuple(dict.fromkeys([*block.flags, *quality_warnings]))
        obs_id = _stable_canonical_id("obs", principal.tenant_id, job_id, "block", str(idx), block.block_id)
        obs = CanonicalObservationV1(
            observation_id=obs_id,
            tenant_id=principal.tenant_id,
            owner_id=principal.owner_user_id,
            workspace_id=principal.workspace_id,
            source_artifact_id=artifact.id,
            source_artifact_kind=source_kind,
            content_hash=artifact.content_sha256,
            parser_version=parser_version,
            observation_type=obs_type,
            payload_json={
                "blockId": block.block_id,
                "kind": block.kind,
                "text": block.text[:2000],
                "extractionMethod": block.extraction_method,
            },
            locator_json=loc_dict,
            confidence=conf,
            quality_flags_json=flags,
            provenance_json={
                "jobId": job_id,
                "format": artifact.detected_format,
                "buildDigest": document.build_digest,
                "metadataStripped": True,
            },
            observed_at=now_iso,
            retention_until=artifact.retention_expires_at or artifact.expires_at,
            created_at=now_iso,
        )
        evidence_store.record_observation(obs)
        observation_ids.append(obs_id)

        if obs_type == "ocr_region":
            # OCR regions are NEVER promoted to verified/anchored evidence.
            ev_status = "low_confidence" if (conf < 0.60 or "low_confidence" in flags) else "unverified"
            ev_id = _stable_canonical_id("evd", principal.tenant_id, job_id, "ocr", str(idx), block.block_id)
            ev = CanonicalEvidenceV1(
                evidence_id=ev_id,
                tenant_id=principal.tenant_id,
                owner_id=principal.owner_user_id,
                workspace_id=principal.workspace_id,
                observation_id=obs_id,
                source_artifact_id=artifact.id,
                claim_key=f"ocr:{block.block_id}",
                claim_summary=block.text[:500],
                normalized_value_json={"text": block.text[:500], "extractionMethod": "ocr"},
                verification_status=ev_status,
                confidence=conf,
                provenance_json={
                    "jobId": job_id,
                    "extractionMethod": "ocr",
                    "transformId": loc_dict.get("transform_id"),
                    "transformMatrix": loc_dict.get("transform_matrix"),
                },
                observed_at=now_iso,
                retention_until=artifact.retention_expires_at or artifact.expires_at,
                created_at=now_iso,
            )
            evidence_store.record_evidence(ev)
            evidence_ids.append(ev_id)

    for tidx, table in enumerate(document.tables(), start=1):
        obs_id = _stable_canonical_id("obs", principal.tenant_id, job_id, "table", str(tidx), table.table_id)
        obs = CanonicalObservationV1(
            observation_id=obs_id,
            tenant_id=principal.tenant_id,
            owner_id=principal.owner_user_id,
            workspace_id=principal.workspace_id,
            source_artifact_id=artifact.id,
            source_artifact_kind=source_kind,
            content_hash=artifact.content_sha256,
            parser_version=parser_version,
            observation_type="table",
            payload_json={
                "tableId": table.table_id,
                "rowCount": table.row_count,
                "columnCount": table.column_count,
                "headers": list(table.headers)[:64],
            },
            locator_json=table.locator.to_dict(),
            confidence=1.0,
            quality_flags_json=tuple(table.warnings),
            provenance_json={
                "jobId": job_id,
                "format": artifact.detected_format,
                "buildDigest": document.build_digest,
            },
            observed_at=now_iso,
            retention_until=artifact.retention_expires_at or artifact.expires_at,
            created_at=now_iso,
        )
        evidence_store.record_observation(obs)
        observation_ids.append(obs_id)

    for cidx, cand in enumerate(outcome.get("candidates") or (), start=1):
        if not isinstance(cand, dict):
            continue
        field_key = str(cand.get("fieldKey") or f"candidate_{cidx}")
        extraction_method = str(cand.get("extractionMethod") or "native")
        conditions = tuple(str(x) for x in (cand.get("conditions") or ()))
        raw_conf = cand.get("recognitionConfidenceRaw")
        if raw_conf is not None:
            conf = max(0.0, min(1.0, float(raw_conf) / 100.0))
        elif cand.get("verification") == "anchored":
            conf = 1.0
        else:
            conf = 0.5

        is_ocr = extraction_method == "ocr" or "ocr_unverified" in conditions
        if is_ocr:
            ev_status = "low_confidence" if (conf < 0.60 or "low_confidence" in conditions) else "unverified"
        elif cand.get("verification") == "anchored":
            ev_status = "verified"
        else:
            ev_status = "unverified"

        obs_id = _stable_canonical_id("obs", principal.tenant_id, job_id, "cand", str(cidx), field_key)
        cand_loc = dict(cand.get("locator") or {})
        if is_ocr and ocr_meta.get("transformMatrix"):
            cand_loc["transform_matrix"] = ocr_meta["transformMatrix"]
        obs = CanonicalObservationV1(
            observation_id=obs_id,
            tenant_id=principal.tenant_id,
            owner_id=principal.owner_user_id,
            workspace_id=principal.workspace_id,
            source_artifact_id=artifact.id,
            source_artifact_kind=source_kind,
            content_hash=artifact.content_sha256,
            parser_version=parser_version,
            observation_type="claim_candidate",
            payload_json={
                "fieldKey": field_key,
                "rawText": cand.get("rawText"),
                "valueState": cand.get("valueState"),
                "extractionMethod": extraction_method,
            },
            locator_json=cand_loc,
            confidence=conf,
            quality_flags_json=conditions,
            provenance_json=dict(cand.get("provenance") or {}),
            observed_at=now_iso,
            retention_until=artifact.retention_expires_at or artifact.expires_at,
            created_at=now_iso,
        )
        evidence_store.record_observation(obs)
        observation_ids.append(obs_id)

        ev_id = _stable_canonical_id("evd", principal.tenant_id, job_id, "cand", str(cidx), field_key)
        ev_prov = dict(cand.get("provenance") or {})
        ev_prov["jobId"] = job_id
        ev_prov["mmiVerification"] = cand.get("verification")
        if cand.get("verification") == "contradicted":
            ev_prov["contradicted"] = True
        ev = CanonicalEvidenceV1(
            evidence_id=ev_id,
            tenant_id=principal.tenant_id,
            owner_id=principal.owner_user_id,
            workspace_id=principal.workspace_id,
            observation_id=obs_id,
            source_artifact_id=artifact.id,
            claim_key=field_key,
            claim_summary=str(cand.get("rawText") or field_key)[:500],
            normalized_value_json=dict(cand.get("normalized") or {}),
            verification_status=ev_status,
            confidence=conf,
            provenance_json=ev_prov,
            observed_at=now_iso,
            retention_until=artifact.retention_expires_at or artifact.expires_at,
            created_at=now_iso,
        )
        evidence_store.record_evidence(ev)
        evidence_ids.append(ev_id)

    return observation_ids, evidence_ids
