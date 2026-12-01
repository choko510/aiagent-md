"""Orchestration service for isolated artifact generation, inspection, versioning, and owner-scoped delivery."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from aiagent_domain import uuid7
from aiagent_domain.canonical import canonical_json, sha256_hex

from .contracts import (
    MIME_TYPES,
    ArtifactGenError,
    GenerationLimits,
    GenerationRequestV1,
    RevisionRequestV1,
    apply_partial_revision,
    assert_safe_artifact_id,
    extract_referenced_image_ids,
    sanitize_filename,
    validate_plan,
)
from .store import (
    AdmittedImageResolver,
    ArtifactGenBlobStore,
    ArtifactGenStore,
    CompositeAdmittedImageResolver,
    GeneratedArtifactRecord,
    Principal,
    utc_future_iso,
    utc_now_iso,
)
from .worker import ArtifactWorker, SubprocessArtifactWorker


def artifact_ref_dict(rec: GeneratedArtifactRecord) -> dict[str, Any]:
    """Build safe public ArtifactRef without exposing storage keys or filesystem paths."""
    return {
        "artifactId": rec.id,
        "versionGroupId": rec.version_group_id,
        "version": rec.version_number,
        "parentArtifactId": rec.parent_artifact_id,
        "format": rec.format,
        "mimeType": rec.mime_type,
        "fileName": rec.file_name,
        "byteSize": rec.byte_length,
        "sha256": rec.content_sha256,
        "renderer": rec.renderer,
        "rendererVersion": rec.renderer_version,
        "fontStatus": rec.font_status,
        "status": rec.status,
        "metadataEncrypted": False,
        "warnings": list(rec.manifest.get("warnings") or []),
        "formulasEvaluated": bool(rec.manifest.get("formulasEvaluated", False)),
        "taskId": rec.task_id,
        "runId": rec.run_id,
        "createdAt": rec.created_at,
        "expiresAt": rec.expires_at,
        "revokedAt": rec.revoked_at,
        "downloadUrl": f"/v1/artifacts/generated/{rec.id}/download",
        "inspectUrl": f"/v1/artifacts/generated/{rec.id}",
    }


class ArtifactGenerationService:
    """Owner-fenced service coordinating validation, isolated rendering, inspection, encryption, and versioning."""

    def __init__(
        self,
        *,
        store: ArtifactGenStore,
        blobs: ArtifactGenBlobStore,
        worker: ArtifactWorker | None = None,
        image_resolver: AdmittedImageResolver | None = None,
        limits: GenerationLimits | None = None,
        retention_days: int = 14,
        isolation_note: str = "isolated subprocess worker",
    ) -> None:
        self.store = store
        self.blobs = blobs
        self.worker: ArtifactWorker = worker if worker is not None else SubprocessArtifactWorker()
        self.image_resolver: AdmittedImageResolver = (
            image_resolver
            if image_resolver is not None
            else CompositeAdmittedImageResolver(artgen_store=store, artgen_blobs=blobs)
        )
        self.limits = limits or GenerationLimits()
        self.retention_days = retention_days
        self.isolation_note = isolation_note

    def _require_live_artifact(self, principal: Principal, artifact_id: str) -> GeneratedArtifactRecord:
        safe_id = assert_safe_artifact_id(artifact_id, field_name="artifactId")
        rec = self.store.get_artifact(principal, safe_id)
        if rec is None:
            raise ArtifactGenError("ARTIFACT_NOT_FOUND", "artifact not found", http_status=404)
        if rec.status == "revoked" or rec.revoked_at is not None:
            raise ArtifactGenError("ARTIFACT_REVOKED", "artifact has been revoked", http_status=410)
        if rec.expires_at <= utc_now_iso():
            raise ArtifactGenError("ARTIFACT_EXPIRED", "artifact retention expired", http_status=410)
        return rec

    def generate(
        self,
        principal: Principal,
        request: GenerationRequestV1,
        *,
        cancel_event: threading.Event | None = None,
        pre_commit_fence: Callable[[], None] | None = None,
        commit_tx_fence: Callable[[Any], None] | None = None,
    ) -> dict[str, Any]:
        typed_plan = validate_plan(request.format, request.plan)
        req_digest = sha256_hex(
            canonical_json(
                {
                    "format": request.format,
                    "fileName": request.fileName,
                    "parentArtifactId": request.parentArtifactId,
                    "plan": typed_plan.model_dump(mode="json"),
                }
            )
        )

        parent_rec: GeneratedArtifactRecord | None = None
        if request.parentArtifactId is not None:
            parent_rec = self.store.get_artifact(principal, request.parentArtifactId)
            if parent_rec is None:
                raise ArtifactGenError("PARENT_NOT_FOUND", "parent artifact not found", http_status=404)
            if parent_rec.status == "revoked" or parent_rec.revoked_at is not None:
                raise ArtifactGenError("ARTIFACT_REVOKED", "parent artifact is revoked", http_status=410)
            if parent_rec.expires_at <= utc_now_iso():
                raise ArtifactGenError("ARTIFACT_EXPIRED", "parent artifact is expired", http_status=410)
            if parent_rec.format != request.format:
                raise ArtifactGenError("INVALID_REQUEST", "revision format must match parent artifact format")

        image_ids = extract_referenced_image_ids(typed_plan)
        images: dict[str, bytes] = {}
        for img_id in image_ids:
            img_bytes = self.image_resolver.resolve_image_bytes(principal, img_id)
            if len(img_bytes) > self.limits.max_image_bytes:
                raise ArtifactGenError(
                    "MAX_INPUT", f"embedded image exceeds max_image_bytes: {img_id}", http_status=413
                )
            images[img_id] = img_bytes

        new_job_id = str(uuid7())
        job, created = self.store.create_job(
            principal,
            job_id=new_job_id,
            fmt=request.format,
            parent_artifact_id=request.parentArtifactId,
            idempotency_key=request.idempotencyKey,
            task_id=request.taskId,
            run_id=request.runId,
            request_digest=req_digest,
        )
        if not created:
            if job.status == "done" and job.artifact_id is not None:
                existing_art = self._require_live_artifact(principal, job.artifact_id)
                return {
                    "jobId": job.id,
                    "status": "done",
                    "artifact": artifact_ref_dict(existing_art),
                    "manifest": existing_art.manifest,
                    "inspection": existing_art.inspection,
                }
            if job.status == "running":
                raise ArtifactGenError(
                    "JOB_IN_PROGRESS",
                    "idempotent job is currently running",
                    http_status=409,
                    retryable=True,
                )
            raise ArtifactGenError(
                job.error_code or "GENERATION_FAILED",
                f"idempotent job already settled with status={job.status}",
                http_status=409,
            )

        job_id = job.id
        timeout_s = request.timeoutSeconds if request.timeoutSeconds is not None else self.limits.wall_timeout_seconds
        try:
            worker_res = self.worker.execute(
                fmt=request.format,
                plan_dict=typed_plan.model_dump(mode="json"),
                images=images,
                parent_artifact_id=request.parentArtifactId,
                limits=self.limits,
                timeout_seconds=timeout_s,
                cancel_event=cancel_event,
            )
        except ArtifactGenError as exc:
            job_status = (
                "cancelled"
                if exc.code == "CANCELLED"
                else ("timed_out" if exc.code == "GENERATION_TIMEOUT" else "failed")
            )
            self.store.finish_job_failed(principal, job_id, status=job_status, error_code=exc.code)
            raise
        except Exception as exc:
            self.store.finish_job_failed(principal, job_id, status="failed", error_code="WORKER_CRASH")
            raise ArtifactGenError("WORKER_CRASH", f"unexpected worker error: {exc}", http_status=500) from exc

        if cancel_event is not None and cancel_event.is_set():
            self.store.finish_job_failed(principal, job_id, status="cancelled", error_code="CANCELLED")
            raise ArtifactGenError("CANCELLED", "generation cancelled before commit", http_status=409)

        if pre_commit_fence is not None:
            try:
                pre_commit_fence()
            except ArtifactGenError as exc:
                self.store.finish_job_failed(principal, job_id, status="cancelled", error_code=exc.code)
                raise
            except Exception as exc:
                self.store.finish_job_failed(principal, job_id, status="cancelled", error_code="FENCE_REJECTED")
                raise ArtifactGenError("FENCE_REJECTED", f"pre-commit fence rejected: {exc}", http_status=409) from exc

        artifact_id = str(uuid7())
        version_group_id = parent_rec.version_group_id if parent_rec is not None else artifact_id
        version_number = None if parent_rec is not None else 1

        storage_key, sha256_hex_val, byte_len = self.blobs.put_blob(principal, artifact_id, worker_res.content)
        manifest_dict = worker_res.manifest.to_dict()
        inspection_dict = worker_res.inspection.to_dict()
        try:
            rec = self.store.commit_artifact(
                principal,
                job_id=job_id,
                artifact_id=artifact_id,
                version_group_id=version_group_id,
                version_number=version_number,
                parent_artifact_id=request.parentArtifactId,
                fmt=request.format,
                mime_type=MIME_TYPES[request.format],
                file_name=request.fileName,
                byte_length=byte_len,
                content_sha256=sha256_hex_val,
                storage_key=storage_key,
                renderer=worker_res.manifest.renderer,
                renderer_version=worker_res.manifest.renderer_version,
                font_status=worker_res.manifest.font_status,
                manifest=manifest_dict,
                inspection=inspection_dict,
                plan=typed_plan.model_dump(mode="json"),
                expires_at=utc_future_iso(self.retention_days),
                task_id=request.taskId,
                run_id=request.runId,
                tx_fence=commit_tx_fence,
            )
        except Exception as commit_exc:
            checked_job = None
            query_ok = False
            try:
                checked_job = self.store.get_job(principal, job_id)
                query_ok = True
            except Exception:
                checked_job = None
            if (
                query_ok
                and checked_job is not None
                and checked_job.status == "done"
                and checked_job.artifact_id is not None
            ):
                live_art = self._require_live_artifact(principal, checked_job.artifact_id)
                return {
                    "jobId": job_id,
                    "status": "done",
                    "artifact": artifact_ref_dict(live_art),
                    "manifest": live_art.manifest,
                    "inspection": live_art.inspection,
                }
            if (
                isinstance(commit_exc, ArtifactGenError)
                and query_ok
                and checked_job is not None
                and checked_job.status == "running"
            ):
                self.blobs.delete_blob(principal, storage_key)
                fail_status = (
                    "cancelled"
                    if commit_exc.code in {"CANCELLED", "FENCED", "SCOPE_REVOKED", "GOAL_STALE", "PAUSED"}
                    else "failed"
                )
                self.store.finish_job_failed(principal, job_id, status=fail_status, error_code=commit_exc.code)
                raise
            # Uncertain DB/network commit outcome (or non-ArtifactGenError): preserve blob and never mark job failed.
            raise ArtifactGenError(
                "COMMIT_OUTCOME_UNKNOWN",
                "artifact commit outcome uncertain; blob preserved",
                http_status=503,
                retryable=True,
            ) from commit_exc

        return {
            "jobId": job_id,
            "status": "done",
            "artifact": artifact_ref_dict(rec),
            "manifest": rec.manifest,
            "inspection": rec.inspection,
        }

    def revise(
        self,
        principal: Principal,
        parent_artifact_id: str,
        revision: RevisionRequestV1,
        *,
        cancel_event: threading.Event | None = None,
        commit_tx_fence: Callable[[Any], None] | None = None,
    ) -> dict[str, Any]:
        safe_parent_id = assert_safe_artifact_id(parent_artifact_id, field_name="parentArtifactId")
        parent = self.store.get_artifact(principal, safe_parent_id)
        if parent is None:
            raise ArtifactGenError("PARENT_NOT_FOUND", "parent artifact not found", http_status=404)
        if parent.status == "revoked" or parent.revoked_at is not None:
            raise ArtifactGenError("ARTIFACT_REVOKED", "parent artifact is revoked", http_status=410)
        if parent.expires_at <= utc_now_iso():
            raise ArtifactGenError("ARTIFACT_EXPIRED", "parent artifact is expired", http_status=410)

        revised_plan = apply_partial_revision(parent.format, parent.plan, revision)
        next_file_name = (
            sanitize_filename(revision.fileName, parent.format) if revision.fileName is not None else parent.file_name
        )
        req = GenerationRequestV1(
            format=parent.format,
            fileName=next_file_name,
            plan=revised_plan,
            parentArtifactId=parent.id,
            idempotencyKey=revision.idempotencyKey,
            taskId=parent.task_id,
            runId=parent.run_id,
            timeoutSeconds=revision.timeoutSeconds,
        )
        out = self.generate(principal, req, cancel_event=cancel_event, commit_tx_fence=commit_tx_fence)
        out["reviseMode"] = "plan_regeneration"
        return out

    def list_artifacts(self, principal: Principal, *, limit: int = 50) -> list[dict[str, Any]]:
        now_iso = utc_now_iso()
        items = [r for r in self.store.list_artifacts(principal, limit=limit) if r.expires_at > now_iso]
        return [artifact_ref_dict(r) for r in items]

    def get_artifact(self, principal: Principal, artifact_id: str) -> dict[str, Any]:
        rec = self._require_live_artifact(principal, artifact_id)
        versions = [
            artifact_ref_dict(v)
            for v in self.store.list_versions(principal, rec.version_group_id)
            if v.status != "revoked"
        ]
        return {
            "artifact": artifact_ref_dict(rec),
            "manifest": rec.manifest,
            "inspection": rec.inspection,
            "versions": versions,
        }

    def inspect_artifact(
        self,
        principal: Principal,
        artifact_id: str,
        *,
        preview_mode: str = "auto",
    ) -> dict[str, Any]:
        rec = self._require_live_artifact(principal, artifact_id)
        inspection = dict(rec.inspection)
        if preview_mode == "visual" and not inspection.get("visualPreviewAvailable", False):
            return {
                "artifact": artifact_ref_dict(rec),
                "inspection": inspection,
                "preview": {
                    "available": False,
                    "kind": "unavailable",
                    "reason": inspection.get("visualPreviewReason") or "PREVIEW_UNAVAILABLE",
                },
            }
        preview: dict[str, Any] = {
            "available": bool(inspection.get("previewAvailable", False)),
            "kind": inspection.get("previewKind", "unavailable"),
            "reason": inspection.get("previewReason"),
        }
        if rec.format == "html":
            raw = self.blobs.read_blob(principal, rec.id, rec.storage_key, rec.content_sha256)
            preview["html"] = raw.decode("utf-8")
        elif rec.format in {"png", "svg"}:
            preview["downloadUrl"] = f"/v1/artifacts/generated/{rec.id}/download"
        elif inspection.get("structuredPreview") is not None:
            preview["structured"] = inspection["structuredPreview"]
        return {
            "artifact": artifact_ref_dict(rec),
            "inspection": inspection,
            "preview": preview,
        }

    def download_artifact(self, principal: Principal, artifact_id: str) -> tuple[GeneratedArtifactRecord, bytes]:
        rec = self._require_live_artifact(principal, artifact_id)
        data = self.blobs.read_blob(principal, rec.id, rec.storage_key, rec.content_sha256)
        return rec, data

    def revoke_artifact(self, principal: Principal, artifact_id: str) -> dict[str, Any]:
        safe_id = assert_safe_artifact_id(artifact_id, field_name="artifactId")
        rec = self.store.revoke_artifact(principal, safe_id)
        if rec is None:
            raise ArtifactGenError("ARTIFACT_NOT_FOUND", "artifact not found", http_status=404)
        self.blobs.delete_blob(principal, rec.storage_key)
        return {"artifact": artifact_ref_dict(rec)}

    def get_job(self, principal: Principal, job_id: str) -> dict[str, Any]:
        safe_id = assert_safe_artifact_id(job_id, field_name="jobId")
        job = self.store.get_job(principal, safe_id)
        if job is None:
            raise ArtifactGenError("ARTIFACT_NOT_FOUND", "generation job not found", http_status=404)
        return {
            "jobId": job.id,
            "format": job.format,
            "parentArtifactId": job.parent_artifact_id,
            "status": job.status,
            "artifactId": job.artifact_id,
            "errorCode": job.error_code,
            "createdAt": job.created_at,
            "updatedAt": job.updated_at,
        }
