"""Shared owner/tenant-scoped artifact read/storage port wrapping existing DB + encrypted blob stores.

This module intentionally does NOT create a third source of truth or new storage backend;
it provides a unified, owner-fenced read/verify/GC/backup-check facade over:
  - generated artifacts (`agent.generated_artifacts` + `ArtifactGenBlobStore`)
  - admitted multimodal ingestion artifacts (`agent.mmi_artifacts` + `QuarantineBlobStore`)
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from aiagent_domain import is_uuid7

from .contracts import ArtifactGenError, assert_safe_artifact_id

if TYPE_CHECKING:
    from .store import ArtifactGenBlobStore, ArtifactGenStore, GeneratedArtifactRecord, Principal


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class VerifiedLocator:
    """Provenance locator verified against an owner-scoped, non-revoked, hash-matched artifact."""

    kind: str
    artifact_id: str
    source_sha256: str
    locator: dict[str, Any]
    verification_state: str
    verifier_version: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "artifactId": self.artifact_id,
            "sourceSha256": self.source_sha256,
            "locator": dict(self.locator),
            "verificationState": self.verification_state,
            "verifierVersion": self.verifier_version,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class ScopedArtifactRef:
    """Unified owner/tenant-scoped artifact projection without exposing host paths or storage keys."""

    source_store: Literal["generated", "mmi"]
    artifact_id: str
    tenant_id: str
    owner_user_id: str
    workspace_id: str
    format: str
    mime_type: str
    file_name: str
    byte_length: int
    content_sha256: str
    status: str
    created_at: str
    expires_at: str
    retention_expires_at: str | None
    revoked_at: str | None
    metadata_encrypted: bool
    key_version: str | None
    parent_artifact_id: str | None = None
    version_group_id: str | None = None
    version_number: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "sourceStore": self.source_store,
            "artifactId": self.artifact_id,
            "format": self.format,
            "mimeType": self.mime_type,
            "fileName": self.file_name,
            "byteSize": self.byte_length,
            "sha256": self.content_sha256,
            "status": self.status,
            "createdAt": self.created_at,
            "expiresAt": self.expires_at,
            "retentionExpiresAt": self.retention_expires_at,
            "revokedAt": self.revoked_at,
            "metadataEncrypted": self.metadata_encrypted,
            "keyVersion": self.key_version,
            "parentArtifactId": self.parent_artifact_id,
            "versionGroupId": self.version_group_id,
            "version": self.version_number,
        }


@dataclass(frozen=True, slots=True)
class BackupInventoryReport:
    """Operator-only backup/restore consistency report without exposing plaintext secrets or host paths."""

    checked_count: int
    verified_count: int
    missing_blob_count: int
    mismatched_count: int
    key_versions_seen: tuple[str, ...]
    missing_artifact_ids: tuple[str, ...]
    mismatched_artifact_ids: tuple[str, ...]


class ScopedArtifactReadPort:
    """Enforces tenant/owner/workspace, active DB scope, TTL/retention, revocation, and SHA-256 on every read."""

    def __init__(
        self,
        *,
        artgen_store: ArtifactGenStore | None = None,
        artgen_blobs: ArtifactGenBlobStore | None = None,
        db: Any = None,
        mmi_blob_root: Path | None = None,
        mmi_profile: str | None = None,
    ) -> None:
        self._artgen_store = artgen_store
        self._artgen_blobs = artgen_blobs
        self._db = db
        self._mmi_blob_root = mmi_blob_root
        self._mmi_profile = mmi_profile

    def _assert_active_db_scope(self, principal: Principal) -> None:
        if self._db is None:
            return
        from aiagent_core import control

        with self._db.tx(tenant=principal.tenant_id) as c:
            if not control.scope_active(c, principal.tenant_id, principal.owner_user_id, principal.workspace_id):
                raise ArtifactGenError("SCOPE_REVOKED", "owner scope revoked", http_status=403)

    @staticmethod
    def _from_artgen_record(rec: GeneratedArtifactRecord) -> ScopedArtifactRef:
        return ScopedArtifactRef(
            source_store="generated",
            artifact_id=rec.id,
            tenant_id=rec.tenant_id,
            owner_user_id=rec.owner_user_id,
            workspace_id=rec.workspace_id,
            format=rec.format,
            mime_type=rec.mime_type,
            file_name=rec.file_name,
            byte_length=rec.byte_length,
            content_sha256=rec.content_sha256,
            status=rec.status,
            created_at=rec.created_at,
            expires_at=rec.expires_at,
            retention_expires_at=rec.retention_expires_at or rec.expires_at,
            revoked_at=rec.revoked_at,
            metadata_encrypted=rec.metadata_encrypted,
            key_version=rec.key_version,
            parent_artifact_id=rec.parent_artifact_id,
            version_group_id=rec.version_group_id,
            version_number=rec.version_number,
        )

    def _resolve_mmi(
        self,
        principal: Principal,
        artifact_id: str,
    ) -> tuple[ScopedArtifactRef, Any] | None:
        if self._db is None:
            return None
        from aiagent_multimodal.store import PostgresStore as MmiPostgresStore
        from aiagent_multimodal.store import Principal as MmiPrincipal

        mmi_p = MmiPrincipal(principal.tenant_id, principal.owner_user_id, principal.workspace_id)
        mmi_art = MmiPostgresStore(self._db).get_artifact(mmi_p, artifact_id)
        if mmi_art is None:
            return None
        ref = ScopedArtifactRef(
            source_store="mmi",
            artifact_id=mmi_art.id,
            tenant_id=mmi_art.principal.tenant_id,
            owner_user_id=mmi_art.principal.owner_user_id,
            workspace_id=mmi_art.principal.workspace_id,
            format=mmi_art.detected_format,
            mime_type=mmi_art.declared_media_type,
            file_name=mmi_art.original_filename,
            byte_length=mmi_art.byte_length,
            content_sha256=mmi_art.content_sha256,
            status=mmi_art.quarantine_state,
            created_at=mmi_art.created_at,
            expires_at=mmi_art.expires_at,
            retention_expires_at=getattr(mmi_art, "retention_expires_at", None) or mmi_art.expires_at,
            revoked_at=mmi_art.revoked_at,
            metadata_encrypted=bool(getattr(mmi_art, "metadata_encrypted", False)),
            key_version=getattr(mmi_art, "key_version", None),
        )
        return ref, mmi_art

    def _check_live(
        self,
        ref: ScopedArtifactRef,
        *,
        expected_sha256: str | None = None,
        allow_quarantined: bool = False,
    ) -> None:
        now_iso = _utc_now_iso()
        if ref.revoked_at is not None or ref.status == "revoked":
            raise ArtifactGenError("ARTIFACT_REVOKED", "artifact has been revoked", http_status=410)
        if ref.expires_at <= now_iso or (ref.retention_expires_at is not None and ref.retention_expires_at <= now_iso):
            raise ArtifactGenError("ARTIFACT_EXPIRED", "artifact retention expired", http_status=410)
        if ref.source_store == "mmi" and not allow_quarantined and ref.status != "admitted":
            raise ArtifactGenError("POLICY_DENIED", "multimodal artifact is not admitted", http_status=403)
        if ref.source_store == "generated" and ref.status != "verified":
            raise ArtifactGenError("POLICY_DENIED", "generated artifact is not verified", http_status=409)
        if expected_sha256 is not None and ref.content_sha256 != expected_sha256:
            raise ArtifactGenError("VERIFICATION_FAILED", "artifact digest mismatch", http_status=409)

    def resolve_ref(
        self,
        principal: Principal,
        artifact_id: str,
        *,
        source: Literal["auto", "generated", "mmi"] = "auto",
        expected_sha256: str | None = None,
    ) -> ScopedArtifactRef:
        safe_id = assert_safe_artifact_id(artifact_id, field_name="artifactId")
        self._assert_active_db_scope(principal)
        if source in {"auto", "generated"} and self._artgen_store is not None:
            rec = self._artgen_store.get_artifact(principal, safe_id)
            if rec is not None:
                ref = self._from_artgen_record(rec)
                self._check_live(ref, expected_sha256=expected_sha256)
                return ref
        if source in {"auto", "mmi"}:
            mmi_res = self._resolve_mmi(principal, safe_id)
            if mmi_res is not None:
                ref, _ = mmi_res
                self._check_live(ref, expected_sha256=expected_sha256)
                return ref
        raise ArtifactGenError("ARTIFACT_NOT_FOUND", "artifact not found", http_status=404)

    def resolve_parent_ref(
        self,
        principal: Principal,
        parent_artifact_id: str,
        *,
        expected_format: str | None = None,
        expected_sha256: str | None = None,
    ) -> ScopedArtifactRef:
        safe_id = assert_safe_artifact_id(parent_artifact_id, field_name="parentArtifactId")
        self._assert_active_db_scope(principal)
        if self._artgen_store is None:
            raise ArtifactGenError("PARENT_NOT_FOUND", "parent artifact store unavailable", http_status=404)
        rec = self._artgen_store.get_artifact(principal, safe_id)
        if rec is None:
            raise ArtifactGenError("PARENT_NOT_FOUND", "parent artifact not found", http_status=404)
        ref = self._from_artgen_record(rec)
        self._check_live(ref, expected_sha256=expected_sha256)
        if expected_format is not None and ref.format != expected_format:
            raise ArtifactGenError("INVALID_REQUEST", "revision format must match parent artifact format")
        return ref

    def read_bytes(
        self,
        principal: Principal,
        artifact_id: str,
        *,
        source: Literal["auto", "generated", "mmi"] = "auto",
        expected_sha256: str | None = None,
    ) -> tuple[ScopedArtifactRef, bytes]:
        safe_id = assert_safe_artifact_id(artifact_id, field_name="artifactId")
        self._assert_active_db_scope(principal)
        if source in {"auto", "generated"} and self._artgen_store is not None and self._artgen_blobs is not None:
            rec = self._artgen_store.get_artifact(principal, safe_id)
            if rec is not None:
                ref = self._from_artgen_record(rec)
                self._check_live(ref, expected_sha256=expected_sha256)
                data = self._artgen_blobs.read_blob(principal, rec.id, rec.storage_key, rec.content_sha256)
                return ref, data
        if source in {"auto", "mmi"} and self._db is not None and self._mmi_blob_root is not None:
            mmi_res = self._resolve_mmi(principal, safe_id)
            if mmi_res is not None:
                ref, mmi_art = mmi_res
                self._check_live(ref, expected_sha256=expected_sha256)
                from aiagent_multimodal.blobstore import QuarantineBlobStore, load_key_ring_from_env

                keyring = load_key_ring_from_env(profile=self._mmi_profile)
                qstore = QuarantineBlobStore(
                    self._mmi_blob_root,
                    max_file_bytes=20 * 1024 * 1024,
                    encryption_keys=keyring[0] if keyring is not None else None,
                    active_key_id=keyring[1] if keyring is not None else None,
                )
                data = qstore.read(mmi_art.storage_key, mmi_art.content_sha256, mmi_art.byte_length)
                return ref, data
        raise ArtifactGenError("ARTIFACT_NOT_FOUND", "artifact not found", http_status=404)

    def read_image_bytes(
        self,
        principal: Principal,
        artifact_id: str,
        *,
        expected_sha256: str | None = None,
    ) -> tuple[ScopedArtifactRef, bytes]:
        try:
            ref, data = self.read_bytes(principal, artifact_id, expected_sha256=expected_sha256)
        except ArtifactGenError as exc:
            if exc.code in {"ARTIFACT_NOT_FOUND", "ARTIFACT_REVOKED", "ARTIFACT_EXPIRED", "POLICY_DENIED"}:
                raise ArtifactGenError(
                    "IMAGE_NOT_FOUND", f"admitted image artifact unavailable: {artifact_id}", http_status=404
                ) from exc
            raise
        allowed_formats = {"png"} if ref.source_store == "generated" else {"png", "jpeg", "webp"}
        if ref.format not in allowed_formats:
            raise ArtifactGenError(
                "IMAGE_NOT_FOUND", f"admitted image artifact unavailable: {artifact_id}", http_status=404
            )
        return ref, data

    def verify_locator(self, principal: Principal, locator: VerifiedLocator) -> VerifiedLocator:
        """Re-resolve the referenced artifact under current owner scope and verify digest match."""
        ref = self.resolve_ref(principal, locator.artifact_id, expected_sha256=locator.source_sha256)
        return VerifiedLocator(
            kind=locator.kind,
            artifact_id=ref.artifact_id,
            source_sha256=ref.content_sha256,
            locator=dict(locator.locator),
            verification_state=locator.verification_state,
            verifier_version=locator.verifier_version,
            reason="re-resolved against live owner-scoped artifact",
        )

    def purge_expired_artgen(self, principal: Principal) -> int:
        """Enforce TTL in DB first, then delete blobs only after DB confirms revocation."""
        if self._artgen_store is None or self._artgen_blobs is None:
            return 0
        purge_fn = getattr(self._artgen_store, "purge_expired", None)
        if not callable(purge_fn):
            return 0
        keys = purge_fn(principal)
        for key in keys:
            self._artgen_blobs.delete_blob(principal, key)
        return len(keys)

    def gc_orphan_artgen_blobs(self, tenant_id: str | None = None, *, grace_seconds: int = 3600) -> int:
        """Delete unreferenced artgen blobs ONLY after DB check confirms no artifact or active/unknown job owns them."""
        if self._artgen_store is None or self._artgen_blobs is None:
            return 0
        if tenant_id is not None and not is_uuid7(tenant_id):
            raise ArtifactGenError("INVALID_REQUEST", "invalid tenant_id for orphan GC")
        ref_fn = getattr(self._artgen_store, "referenced_storage_keys", None)
        if not callable(ref_fn):
            return 0
        referenced_keys, active_job_tenants = ref_fn(tenant_id=tenant_id)
        return self._artgen_blobs.gc_orphan_blobs(
            referenced_storage_keys=referenced_keys,
            active_tenant_ids=active_job_tenants,
            grace_seconds=grace_seconds,
        )

    def verify_backup_inventory(self, principal: Principal, *, limit: int = 500) -> BackupInventoryReport:
        """Verify DB artifact records match encrypted/plain blobs on disk without leaking secrets or paths."""
        if self._artgen_store is None or self._artgen_blobs is None:
            return BackupInventoryReport(0, 0, 0, 0, (), (), ())
        records = self._artgen_store.list_artifacts(principal, limit=limit)
        verified = 0
        missing: list[str] = []
        mismatched: list[str] = []
        key_versions: set[str] = set()
        for rec in records:
            if rec.key_version:
                key_versions.add(rec.key_version)
            try:
                raw = self._artgen_blobs.read_blob(principal, rec.id, rec.storage_key, rec.content_sha256)
            except ArtifactGenError as exc:
                if exc.code == "ARTIFACT_NOT_FOUND":
                    missing.append(rec.id)
                else:
                    mismatched.append(rec.id)
                continue
            if len(raw) != rec.byte_length or hashlib.sha256(raw).hexdigest() != rec.content_sha256:
                mismatched.append(rec.id)
            else:
                verified += 1
        return BackupInventoryReport(
            checked_count=len(records),
            verified_count=verified,
            missing_blob_count=len(missing),
            mismatched_count=len(mismatched),
            key_versions_seen=tuple(sorted(key_versions)),
            missing_artifact_ids=tuple(missing),
            mismatched_artifact_ids=tuple(mismatched),
        )
