"""Orchestration service for isolated artifact generation, inspection, versioning, and owner-scoped delivery."""

from __future__ import annotations

import threading
from typing import Any

from aiagent_domain import uuid7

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
    ) -> dict[str, Any]:
        if request.idempotencyKey is not None:
            existing_job = self.store.get_job_by_idempotency(principal, request.idempotencyKey)
            if existing_job is not None:
                if existing_job.status == "done" and existing_job.artifact_id is not None:
                    existing_art = self._require_live_artifact(principal, existing_job.artifact_id)
                    return {
                        "jobId": existing_job.id,
                        "status": "done",
                        "artifact": artifact_ref_dict(existing_art),
                        "manifest": existing_art.manifest,
                        "inspection": existing_art.inspection,
                    }
                raise ArtifactGenError(
                    existing_job.error_code or "GENERATION_FAILED",
                    f"idempotent job already settled with status={existing_job.status}",
                    http_status=409,
                )

        typed_plan = validate_plan(request.format, request.plan)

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

        job_id = str(uuid7())
        self.store.create_job(
            principal,
            job_id=job_id,
            fmt=request.format,
            parent_artifact_id=request.parentArtifactId,
            idempotency_key=request.idempotencyKey,
            task_id=request.taskId,
            run_id=request.runId,
        )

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

        artifact_id = str(uuid7())
        version_group_id = parent_rec.version_group_id if parent_rec is not None else artifact_id
        version_number = self.store.next_version_number(principal, version_group_id) if parent_rec is not None else 1

        storage_key, sha256_hex, byte_len = self.blobs.put_blob(principal, artifact_id, worker_res.content)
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
                content_sha256=sha256_hex,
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
            )
        except Exception:
            self.blobs.delete_blob(principal, storage_key)
            self.store.finish_job_failed(principal, job_id, status="failed", error_code="STORAGE_COMMIT_FAILED")
            raise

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
        return self.generate(principal, req, cancel_event=cancel_event)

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
