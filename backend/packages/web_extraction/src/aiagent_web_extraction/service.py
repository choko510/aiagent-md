"""Owner-scoped Web Extraction service, bounded artifact store, and fail-closed availability gate."""

from __future__ import annotations

import os
import sys
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Literal

from aiagent_domain import uuid7

from .contracts import (
    DEFAULT_LIMITS,
    ExpectedFieldSpec,
    ExtractionLimits,
    ExtractRequest,
    ExtractResult,
    ResponseArtifact,
    SelectorQuery,
    WebExtractionError,
    utc_now_iso,
)
from .worker import SubprocessWebExtractionWorker

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def web_extraction_availability_decision(
    *,
    profile: str | None = None,
    enabled: bool | None = None,
    isolated_attested: bool | None = None,
) -> tuple[bool, str]:
    """Fail-closed availability policy shared across API, Gateways, and Executors."""
    eff_profile = (profile if profile is not None else os.environ.get("AIAGENT_PROFILE", "development")).strip().lower()
    if enabled is None:
        enabled = os.environ.get("AIAGENT_WEB_EXTRACTION_ENABLED", "0").strip().lower() in _TRUTHY
    if not enabled:
        return False, "WEB_EXTRACTION_DISABLED"
    if eff_profile == "production":
        if isolated_attested is None:
            isolated_attested = (
                os.environ.get("AIAGENT_WEB_EXTRACTION_ISOLATED_ATTESTED", "0").strip().lower() in _TRUTHY
            )
        if not isolated_attested or not sys.platform.startswith("linux"):
            return False, "WEB_EXTRACTION_PRODUCTION_DISABLED"
    return True, "OK"


@dataclass(frozen=True, slots=True)
class OwnerPrincipal:
    tenant_id: str
    owner_user_id: str
    workspace_id: str

    def __post_init__(self) -> None:
        for name in ("tenant_id", "owner_user_id", "workspace_id"):
            val = getattr(self, name)
            if not isinstance(val, str) or not val.strip() or len(val) > 128:
                raise WebExtractionError("INVALID_REQUEST", f"invalid {name}")


@dataclass(frozen=True, slots=True)
class StoredWebArtifact:
    artifact_id: str
    owner: OwnerPrincipal
    artifact: ResponseArtifact
    created_at: str

    def metadata_dict(self) -> dict[str, Any]:
        return {
            "artifactId": self.artifact_id,
            "sourceDigest": self.artifact.source_digest,
            "baseUrl": self.artifact.base_url,
            "statusCode": self.artifact.status_code,
            "contentType": self.artifact.content_type,
            "byteLength": len(self.artifact.content_bytes),
            "fetchedAt": self.artifact.fetched_at,
            "sourceKind": self.artifact.source_kind,
            "createdAt": self.created_at,
        }


@dataclass(slots=True)
class ExtractionJob:
    job_id: str
    owner: OwnerPrincipal
    artifact_id: str
    status: Literal["PENDING", "RUNNING", "SUCCEEDED", "CANCELLED", "FAILED"]
    created_at: str
    updated_at: str
    cancel_event: threading.Event
    result: ExtractResult | None = None
    error_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "jobId": self.job_id,
            "artifactId": self.artifact_id,
            "status": self.status,
            "errorCode": self.error_code,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
        }
        if self.result is not None and self.status == "SUCCEEDED":
            out["result"] = self.result.to_dict()
        return out


class InMemoryWebArtifactStore:
    """Bounded owner-scoped store for immutable ResponseArtifacts (404 on cross-owner access)."""

    def __init__(self, *, max_entries: int = 512) -> None:
        self._max_entries = max(1, max_entries)
        self._lock = threading.Lock()
        self._items: OrderedDict[str, StoredWebArtifact] = OrderedDict()

    def put(
        self,
        owner: OwnerPrincipal,
        artifact: ResponseArtifact,
        *,
        artifact_id: str | None = None,
    ) -> StoredWebArtifact:
        aid = artifact_id or artifact.artifact_id or uuid7()
        bound_art = (
            artifact
            if artifact.artifact_id == aid
            else ResponseArtifact(
                source_digest=artifact.source_digest,
                base_url=artifact.base_url,
                status_code=artifact.status_code,
                content_type=artifact.content_type,
                fetched_at=artifact.fetched_at,
                content_bytes=artifact.content_bytes,
                encoding=artifact.encoding,
                truncated=artifact.truncated,
                artifact_id=aid,
                source_kind=artifact.source_kind,
            )
        )
        stored = StoredWebArtifact(artifact_id=aid, owner=owner, artifact=bound_art, created_at=utc_now_iso())
        with self._lock:
            existing = self._items.get(aid)
            if existing is not None:
                if existing.owner != owner:
                    # Do not allow overwriting or probing another owner's artifact ID.
                    raise WebExtractionError("NOT_FOUND", "artifact not found", http_status=404)
                if existing.artifact.source_digest != bound_art.source_digest:
                    raise WebExtractionError(
                        "SOURCE_DIGEST_MISMATCH", "artifact ID already bound to different bytes", http_status=409
                    )
                self._items.move_to_end(aid)
                return existing
            self._items[aid] = stored
            while len(self._items) > self._max_entries:
                self._items.popitem(last=False)
        return stored

    def get(self, owner: OwnerPrincipal, artifact_id: str) -> StoredWebArtifact:
        with self._lock:
            item = self._items.get(artifact_id)
        if item is None or item.owner != owner:
            raise WebExtractionError("NOT_FOUND", "artifact not found", http_status=404)
        return item

    def list_for_owner(self, owner: OwnerPrincipal, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            items = [it.metadata_dict() for it in reversed(self._items.values()) if it.owner == owner]
        return items[: max(1, min(limit, 200))]


class WebExtractionService:
    """Orchestrates owner-scoped artifact lookup and isolated offline extraction jobs."""

    def __init__(
        self,
        *,
        store: InMemoryWebArtifactStore | None = None,
        worker: SubprocessWebExtractionWorker | None = None,
        limits: ExtractionLimits = DEFAULT_LIMITS,
    ) -> None:
        self.store = store or InMemoryWebArtifactStore()
        self.worker = worker or SubprocessWebExtractionWorker()
        self.limits = limits
        self._jobs_lock = threading.Lock()
        self._jobs: OrderedDict[str, ExtractionJob] = OrderedDict()

    def register_artifact(
        self,
        owner: OwnerPrincipal,
        artifact: ResponseArtifact,
        *,
        artifact_id: str | None = None,
    ) -> StoredWebArtifact:
        return self.store.put(owner, artifact, artifact_id=artifact_id)

    def get_artifact(self, owner: OwnerPrincipal, artifact_id: str) -> StoredWebArtifact:
        return self.store.get(owner, artifact_id)

    def list_artifacts(self, owner: OwnerPrincipal, *, limit: int = 50) -> list[dict[str, Any]]:
        return self.store.list_for_owner(owner, limit=limit)

    def create_job(self, owner: OwnerPrincipal, artifact_id: str) -> ExtractionJob:
        self.store.get(owner, artifact_id)
        now = utc_now_iso()
        job = ExtractionJob(
            job_id=uuid7(),
            owner=owner,
            artifact_id=artifact_id,
            status="PENDING",
            created_at=now,
            updated_at=now,
            cancel_event=threading.Event(),
        )
        with self._jobs_lock:
            self._jobs[job.job_id] = job
            while len(self._jobs) > 512:
                self._jobs.popitem(last=False)
        return job

    def get_job(self, owner: OwnerPrincipal, job_id: str) -> ExtractionJob:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if job is None or job.owner != owner:
            raise WebExtractionError("NOT_FOUND", "extraction job not found", http_status=404)
        return job

    def cancel_job(self, owner: OwnerPrincipal, job_id: str) -> ExtractionJob:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            if job is None or job.owner != owner:
                raise WebExtractionError("NOT_FOUND", "extraction job not found", http_status=404)
            job.cancel_event.set()
            if job.status in ("PENDING", "RUNNING"):
                job.status = "CANCELLED"
                job.error_code = "CANCELLED"
                job.result = None
                job.updated_at = utc_now_iso()
        return job

    def run_job(
        self,
        owner: OwnerPrincipal,
        job_id: str,
        *,
        expected_fields: tuple[ExpectedFieldSpec, ...] = (),
        selectors: tuple[SelectorQuery, ...] = (),
        locale_hint: str | None = None,
        timezone_hint: str | None = None,
        char_budget: int = 16_384,
        token_budget: int = 4_096,
        max_claims: int = 100,
    ) -> ExtractionJob:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            if job is None or job.owner != owner:
                raise WebExtractionError("NOT_FOUND", "extraction job not found", http_status=404)
            if job.status == "CANCELLED" or job.cancel_event.is_set():
                job.status = "CANCELLED"
                job.error_code = "CANCELLED"
                job.result = None
                job.updated_at = utc_now_iso()
                return job
            job.status = "RUNNING"
            job.updated_at = utc_now_iso()

        stored = self.store.get(owner, job.artifact_id)
        req = ExtractRequest(
            artifact=stored.artifact,
            expected_fields=expected_fields,
            selectors=selectors,
            locale_hint=locale_hint,
            timezone_hint=timezone_hint,
            char_budget=char_budget,
            token_budget=token_budget,
            max_claims=min(max_claims, self.limits.max_claims),
            limits=self.limits,
        )
        try:
            res = self.worker.execute(req, cancel_event=job.cancel_event, limits=self.limits)
        except WebExtractionError as exc:
            with self._jobs_lock:
                job.updated_at = utc_now_iso()
                if str(job.status) == "CANCELLED" or job.cancel_event.is_set() or exc.code == "CANCELLED":
                    job.status = "CANCELLED"
                    job.error_code = "CANCELLED"
                    job.result = None
                else:
                    job.status = "FAILED"
                    job.error_code = exc.code
                    job.result = None
            return job

        with self._jobs_lock:
            job.updated_at = utc_now_iso()
            # Cancelled jobs must NEVER transition to SUCCEEDED.
            if str(job.status) == "CANCELLED" or job.cancel_event.is_set():
                job.status = "CANCELLED"
                job.error_code = "CANCELLED"
                job.result = None
            else:
                job.status = "SUCCEEDED"
                job.error_code = None
                job.result = res
        return job

    def extract_artifact(
        self,
        owner: OwnerPrincipal,
        artifact_id: str,
        *,
        expected_fields: tuple[ExpectedFieldSpec, ...] = (),
        selectors: tuple[SelectorQuery, ...] = (),
        locale_hint: str | None = None,
        timezone_hint: str | None = None,
        char_budget: int = 16_384,
        token_budget: int = 4_096,
        max_claims: int = 100,
    ) -> ExtractResult:
        job = self.create_job(owner, artifact_id)
        finished = self.run_job(
            owner,
            job.job_id,
            expected_fields=expected_fields,
            selectors=selectors,
            locale_hint=locale_hint,
            timezone_hint=timezone_hint,
            char_budget=char_budget,
            token_budget=token_budget,
            max_claims=max_claims,
        )
        if finished.status != "SUCCEEDED" or finished.result is None:
            raise WebExtractionError(finished.error_code or "WORKER_CRASH", "extraction job did not succeed")
        return finished.result
