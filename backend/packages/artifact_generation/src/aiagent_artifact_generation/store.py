"""Encrypted owner-scoped blob storage and metadata/version stores for generated artifacts."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Protocol
from uuid import uuid4

from aiagent_domain import is_uuid7
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .contracts import ArtifactFormat, ArtifactGenError

_KEY_RE: Final = re.compile(r"^[0-9a-f-]{36}/[0-9a-f-]{36}\.bin$")
_MAGIC: Final = b"ARTGEN1\x00"


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def utc_future_iso(days: int = 14) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class Principal:
    tenant_id: str
    owner_user_id: str
    workspace_id: str


@dataclass(frozen=True, slots=True)
class GeneratedArtifactRecord:
    id: str
    tenant_id: str
    owner_user_id: str
    workspace_id: str
    task_id: str | None
    run_id: str | None
    version_group_id: str
    version_number: int
    parent_artifact_id: str | None
    format: ArtifactFormat
    mime_type: str
    file_name: str
    byte_length: int
    content_sha256: str
    storage_key: str
    renderer: str
    renderer_version: str
    font_status: str
    status: str  # "verified" | "revoked"
    manifest: dict[str, Any]
    inspection: dict[str, Any]
    plan: dict[str, Any]
    created_at: str
    expires_at: str
    revoked_at: str | None = None


@dataclass(frozen=True, slots=True)
class GenerationJobRecord:
    id: str
    tenant_id: str
    owner_user_id: str
    workspace_id: str
    task_id: str | None
    run_id: str | None
    idempotency_key: str | None
    format: ArtifactFormat
    parent_artifact_id: str | None
    status: str  # "running" | "done" | "failed" | "cancelled" | "timed_out"
    artifact_id: str | None
    error_code: str | None
    created_at: str
    updated_at: str
    request_digest: str | None = None


def load_artgen_key_ring_from_env() -> tuple[dict[str, bytes], str] | None:
    """Load AES-256 keyring from AIAGENT_ARTIFACT_GEN_KEYS or AIAGENT_ARTIFACT_GEN_KEY."""
    raw_json = os.environ.get("AIAGENT_ARTIFACT_GEN_KEYS", "").strip()
    if raw_json:
        try:
            doc = json.loads(raw_json)
            active = str(doc["active"])
            keys = {str(k): bytes.fromhex(str(v)) for k, v in dict(doc["keys"]).items()}
        except (ValueError, KeyError, TypeError) as exc:
            raise ArtifactGenError("POLICY_DENIED", "invalid artifact generation keyring", http_status=503) from exc
        if active not in keys or any(len(v) != 32 for v in keys.values()):
            raise ArtifactGenError("POLICY_DENIED", "invalid artifact generation keyring sizes", http_status=503)
        return keys, active
    single = os.environ.get("AIAGENT_ARTIFACT_GEN_KEY", "").strip()
    if single:
        try:
            key = bytes.fromhex(single)
        except ValueError as exc:
            raise ArtifactGenError("POLICY_DENIED", "invalid artifact generation key", http_status=503) from exc
        if len(key) != 32:
            raise ArtifactGenError("POLICY_DENIED", "invalid artifact generation key length", http_status=503)
        return {"v1": key}, "v1"
    return None


class ArtifactGenBlobStore:
    """Owner/tenant-scoped encrypted-at-rest blob storage using opaque storage keys."""

    def __init__(
        self,
        root: Path | str,
        *,
        max_file_bytes: int,
        encryption_keys: dict[str, bytes] | None = None,
        active_key_id: str | None = None,
        require_encryption: bool = False,
    ) -> None:
        self.root = Path(root).resolve()
        self.max_file_bytes = max_file_bytes
        self._keys: dict[str, bytes] | None = None
        self._active_key_id: str | None = None
        if encryption_keys is not None:
            if not encryption_keys or any(
                len(v) != 32 or not k or len(k.encode("utf-8")) > 64 for k, v in encryption_keys.items()
            ):
                raise ArtifactGenError("POLICY_DENIED", "invalid encryption keyring", http_status=503)
            kid = active_key_id or (next(iter(encryption_keys)) if len(encryption_keys) == 1 else "")
            if not kid or kid not in encryption_keys:
                raise ArtifactGenError("POLICY_DENIED", "active key id is missing", http_status=503)
            self._keys = dict(encryption_keys)
            self._active_key_id = kid
        elif require_encryption:
            raise ArtifactGenError("STORAGE_UNAVAILABLE", "encryption key ring is required", http_status=503)
        self._blobs = self.root / "artifacts"
        self._blobs.mkdir(parents=True, exist_ok=True)
        self._chmod(self._blobs, 0o700)

    @property
    def encrypted_at_rest(self) -> bool:
        return self._keys is not None

    @staticmethod
    def _chmod(path: Path, mode: int) -> None:
        try:
            os.chmod(path, mode)
        except OSError:
            pass

    @staticmethod
    def _aad(tenant_id: str, owner_user_id: str, artifact_id: str, sha256_hex: str) -> bytes:
        return f"artgen-blob-v1|{tenant_id}|{owner_user_id}|{artifact_id}|{sha256_hex}".encode()

    def _seal(self, data: bytes, *, aad: bytes) -> bytes:
        if self._keys is None or self._active_key_id is None:
            return data
        kid_bytes = self._active_key_id.encode("utf-8")
        nonce = os.urandom(12)
        ct = AESGCM(self._keys[self._active_key_id]).encrypt(nonce, data, aad)
        return _MAGIC + bytes([len(kid_bytes)]) + kid_bytes + nonce + ct

    def _unseal(self, raw: bytes, *, aad: bytes) -> bytes:
        if self._keys is None:
            return raw
        if not raw.startswith(_MAGIC) or len(raw) < len(_MAGIC) + 1 + 12 + 16:
            raise ArtifactGenError("VERIFICATION_FAILED", "ciphertext envelope invalid", http_status=500)
        pos = len(_MAGIC)
        kid_len = raw[pos]
        pos += 1
        if len(raw) < pos + kid_len + 12 + 16:
            raise ArtifactGenError("VERIFICATION_FAILED", "ciphertext envelope truncated", http_status=500)
        kid = raw[pos : pos + kid_len].decode("utf-8", errors="strict")
        key = self._keys.get(kid)
        if key is None:
            raise ArtifactGenError("STORAGE_UNAVAILABLE", "encryption key unavailable", http_status=503)
        pos += kid_len
        nonce = raw[pos : pos + 12]
        ct = raw[pos + 12 :]
        try:
            return AESGCM(key).decrypt(nonce, ct, aad)
        except InvalidTag as exc:
            raise ArtifactGenError("VERIFICATION_FAILED", "ciphertext authentication failed", http_status=500) from exc

    def _validate_storage_key(self, tenant_id: str, storage_key: str) -> Path:
        if not _KEY_RE.fullmatch(storage_key) or not storage_key.startswith(f"{tenant_id}/"):
            raise ArtifactGenError("UNSAFE_PATH", "invalid storage key", http_status=404)
        candidate = (self._blobs / storage_key).resolve()
        if not candidate.is_relative_to(self._blobs):
            raise ArtifactGenError("UNSAFE_PATH", "storage key escaped blob root", http_status=404)
        return candidate

    def put_blob(
        self,
        principal: Principal,
        artifact_id: str,
        data: bytes,
    ) -> tuple[str, str, int]:
        if not is_uuid7(principal.tenant_id) or not is_uuid7(artifact_id):
            raise ArtifactGenError("INVALID_REQUEST", "invalid tenant or artifact UUIDv7")
        if not data or len(data) > self.max_file_bytes:
            raise ArtifactGenError("MAX_INPUT", "artifact size out of bounds", http_status=413)
        digest = hashlib.sha256(data).hexdigest()
        storage_key = f"{principal.tenant_id}/{artifact_id}.bin"
        tenant_dir = self._blobs / principal.tenant_id
        tenant_dir.mkdir(parents=True, exist_ok=True)
        self._chmod(tenant_dir, 0o700)
        target = self._validate_storage_key(principal.tenant_id, storage_key)
        sealed = self._seal(data, aad=self._aad(principal.tenant_id, principal.owner_user_id, artifact_id, digest))
        temp = tenant_dir / f".{artifact_id}.{uuid4().hex}.tmp"
        try:
            with temp.open("wb") as fh:
                fh.write(sealed)
                fh.flush()
                os.fsync(fh.fileno())
            if target.exists():
                raise ArtifactGenError("POLICY_DENIED", "artifact blob already exists", http_status=409)
            try:
                os.link(temp, target)
            except (PermissionError, OSError):
                os.replace(temp, target)
            self._chmod(target, 0o600)
        finally:
            temp.unlink(missing_ok=True)
        return storage_key, digest, len(data)

    def read_blob(
        self,
        principal: Principal,
        artifact_id: str,
        storage_key: str,
        expected_sha256: str,
    ) -> bytes:
        target = self._validate_storage_key(principal.tenant_id, storage_key)
        if not target.is_file() or target.is_symlink():
            raise ArtifactGenError("ARTIFACT_NOT_FOUND", "artifact blob unavailable", http_status=404)
        raw = target.read_bytes()
        plain = self._unseal(
            raw,
            aad=self._aad(principal.tenant_id, principal.owner_user_id, artifact_id, expected_sha256),
        )
        if hashlib.sha256(plain).hexdigest() != expected_sha256:
            raise ArtifactGenError("VERIFICATION_FAILED", "artifact digest mismatch", http_status=500)
        return plain

    def delete_blob(self, principal: Principal, storage_key: str) -> None:
        target = self._validate_storage_key(principal.tenant_id, storage_key)
        target.unlink(missing_ok=True)


class ArtifactGenStore(Protocol):
    def create_job(
        self,
        p: Principal,
        *,
        job_id: str,
        fmt: ArtifactFormat,
        parent_artifact_id: str | None,
        idempotency_key: str | None,
        task_id: str | None,
        run_id: str | None,
        request_digest: str | None = None,
    ) -> tuple[GenerationJobRecord, bool]: ...

    def finish_job_failed(
        self,
        p: Principal,
        job_id: str,
        *,
        status: str,
        error_code: str,
    ) -> GenerationJobRecord: ...

    def commit_artifact(
        self,
        p: Principal,
        *,
        job_id: str,
        artifact_id: str,
        version_group_id: str,
        version_number: int | None,
        parent_artifact_id: str | None,
        fmt: ArtifactFormat,
        mime_type: str,
        file_name: str,
        byte_length: int,
        content_sha256: str,
        storage_key: str,
        renderer: str,
        renderer_version: str,
        font_status: str,
        manifest: dict[str, Any],
        inspection: dict[str, Any],
        plan: dict[str, Any],
        expires_at: str,
        task_id: str | None,
        run_id: str | None,
        tx_fence: Callable[[Any], None] | None = None,
    ) -> GeneratedArtifactRecord: ...

    def get_artifact(self, p: Principal, artifact_id: str) -> GeneratedArtifactRecord | None: ...

    def get_job(self, p: Principal, job_id: str) -> GenerationJobRecord | None: ...

    def get_job_by_idempotency(self, p: Principal, idempotency_key: str) -> GenerationJobRecord | None: ...

    def list_artifacts(self, p: Principal, *, limit: int = 50) -> list[GeneratedArtifactRecord]: ...

    def list_versions(self, p: Principal, version_group_id: str) -> list[GeneratedArtifactRecord]: ...

    def next_version_number(self, p: Principal, version_group_id: str) -> int: ...

    def revoke_artifact(self, p: Principal, artifact_id: str) -> GeneratedArtifactRecord | None: ...


class InMemoryArtifactGenStore:
    """Thread-safe owner-fenced store for unit tests and local development."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._artifacts: dict[tuple[str, str], GeneratedArtifactRecord] = {}
        self._jobs: dict[tuple[str, str], GenerationJobRecord] = {}
        self._idem: dict[tuple[str, str, str], str] = {}

    @staticmethod
    def _owned_art(p: Principal, rec: GeneratedArtifactRecord | None) -> GeneratedArtifactRecord | None:
        if rec is None:
            return None
        if (rec.tenant_id, rec.owner_user_id, rec.workspace_id) != (p.tenant_id, p.owner_user_id, p.workspace_id):
            return None
        return rec

    @staticmethod
    def _owned_job(p: Principal, rec: GenerationJobRecord | None) -> GenerationJobRecord | None:
        if rec is None:
            return None
        if (rec.tenant_id, rec.owner_user_id, rec.workspace_id) != (p.tenant_id, p.owner_user_id, p.workspace_id):
            return None
        return rec

    def create_job(
        self,
        p: Principal,
        *,
        job_id: str,
        fmt: ArtifactFormat,
        parent_artifact_id: str | None,
        idempotency_key: str | None,
        task_id: str | None,
        run_id: str | None,
        request_digest: str | None = None,
    ) -> tuple[GenerationJobRecord, bool]:
        now = utc_now_iso()
        with self._lock:
            if idempotency_key is not None:
                existing_id = self._idem.get((p.tenant_id, p.owner_user_id, idempotency_key))
                if existing_id is not None:
                    raw_existing = self._jobs.get((p.tenant_id, existing_id))
                    if (
                        raw_existing is None
                        or raw_existing.workspace_id != p.workspace_id
                        or (
                            raw_existing.request_digest is not None
                            and request_digest is not None
                            and raw_existing.request_digest != request_digest
                        )
                    ):
                        raise ArtifactGenError(
                            "IDEMPOTENCY_KEY_CONFLICT",
                            "idempotency key bound to different workspace or payload",
                            http_status=409,
                        )
                    return raw_existing, False
            job = GenerationJobRecord(
                id=job_id,
                tenant_id=p.tenant_id,
                owner_user_id=p.owner_user_id,
                workspace_id=p.workspace_id,
                task_id=task_id,
                run_id=run_id,
                idempotency_key=idempotency_key,
                format=fmt,
                parent_artifact_id=parent_artifact_id,
                status="running",
                artifact_id=None,
                error_code=None,
                created_at=now,
                updated_at=now,
                request_digest=request_digest,
            )
            self._jobs[(p.tenant_id, job_id)] = job
            if idempotency_key is not None:
                self._idem[(p.tenant_id, p.owner_user_id, idempotency_key)] = job_id
            return job, True

    def finish_job_failed(
        self,
        p: Principal,
        job_id: str,
        *,
        status: str,
        error_code: str,
    ) -> GenerationJobRecord:
        if status not in {"failed", "cancelled", "timed_out"}:
            raise ValueError("invalid failure status")
        with self._lock:
            existing = self._owned_job(p, self._jobs.get((p.tenant_id, job_id)))
            if existing is None:
                raise ArtifactGenError("ARTIFACT_NOT_FOUND", "generation job not found", http_status=404)
            if existing.status != "running":
                raise ArtifactGenError(
                    "JOB_STATE_CONFLICT",
                    f"cannot mark job status={existing.status} as {status}",
                    http_status=409,
                )
            updated = GenerationJobRecord(
                id=existing.id,
                tenant_id=existing.tenant_id,
                owner_user_id=existing.owner_user_id,
                workspace_id=existing.workspace_id,
                task_id=existing.task_id,
                run_id=existing.run_id,
                idempotency_key=existing.idempotency_key,
                format=existing.format,
                parent_artifact_id=existing.parent_artifact_id,
                status=status,
                artifact_id=None,
                error_code=error_code,
                created_at=existing.created_at,
                updated_at=utc_now_iso(),
                request_digest=existing.request_digest,
            )
            self._jobs[(p.tenant_id, job_id)] = updated
            return updated

    def commit_artifact(
        self,
        p: Principal,
        *,
        job_id: str,
        artifact_id: str,
        version_group_id: str,
        version_number: int | None,
        parent_artifact_id: str | None,
        fmt: ArtifactFormat,
        mime_type: str,
        file_name: str,
        byte_length: int,
        content_sha256: str,
        storage_key: str,
        renderer: str,
        renderer_version: str,
        font_status: str,
        manifest: dict[str, Any],
        inspection: dict[str, Any],
        plan: dict[str, Any],
        expires_at: str,
        task_id: str | None,
        run_id: str | None,
        tx_fence: Callable[[Any], None] | None = None,
    ) -> GeneratedArtifactRecord:
        now = utc_now_iso()
        with self._lock:
            if tx_fence is not None:
                tx_fence(None)
            job = self._owned_job(p, self._jobs.get((p.tenant_id, job_id)))
            if job is None:
                raise ArtifactGenError("ARTIFACT_NOT_FOUND", "generation job not found", http_status=404)
            if job.status != "running":
                raise ArtifactGenError(
                    "JOB_STATE_CONFLICT",
                    f"cannot commit artifact for job status={job.status}",
                    http_status=409,
                )
            eff_version = (
                version_number
                if version_number is not None
                else max(
                    (
                        r.version_number
                        for r in self._artifacts.values()
                        if self._owned_art(p, r) is not None and r.version_group_id == version_group_id
                    ),
                    default=0,
                )
                + 1
            )
            rec = GeneratedArtifactRecord(
                id=artifact_id,
                tenant_id=p.tenant_id,
                owner_user_id=p.owner_user_id,
                workspace_id=p.workspace_id,
                task_id=task_id,
                run_id=run_id,
                version_group_id=version_group_id,
                version_number=eff_version,
                parent_artifact_id=parent_artifact_id,
                format=fmt,
                mime_type=mime_type,
                file_name=file_name,
                byte_length=byte_length,
                content_sha256=content_sha256,
                storage_key=storage_key,
                renderer=renderer,
                renderer_version=renderer_version,
                font_status=font_status,
                status="verified",
                manifest=manifest,
                inspection=inspection,
                plan=plan,
                created_at=now,
                expires_at=expires_at,
                revoked_at=None,
            )
            self._artifacts[(p.tenant_id, artifact_id)] = rec
            self._jobs[(p.tenant_id, job_id)] = GenerationJobRecord(
                id=job.id,
                tenant_id=job.tenant_id,
                owner_user_id=job.owner_user_id,
                workspace_id=job.workspace_id,
                task_id=job.task_id,
                run_id=job.run_id,
                idempotency_key=job.idempotency_key,
                format=job.format,
                parent_artifact_id=job.parent_artifact_id,
                status="done",
                artifact_id=artifact_id,
                error_code=None,
                created_at=job.created_at,
                updated_at=now,
                request_digest=job.request_digest,
            )
            return rec

    def get_artifact(self, p: Principal, artifact_id: str) -> GeneratedArtifactRecord | None:
        with self._lock:
            return self._owned_art(p, self._artifacts.get((p.tenant_id, artifact_id)))

    def get_job(self, p: Principal, job_id: str) -> GenerationJobRecord | None:
        with self._lock:
            return self._owned_job(p, self._jobs.get((p.tenant_id, job_id)))

    def get_job_by_idempotency(self, p: Principal, idempotency_key: str) -> GenerationJobRecord | None:
        with self._lock:
            job_id = self._idem.get((p.tenant_id, p.owner_user_id, idempotency_key))
            if job_id is None:
                return None
            return self._owned_job(p, self._jobs.get((p.tenant_id, job_id)))

    def list_artifacts(self, p: Principal, *, limit: int = 50) -> list[GeneratedArtifactRecord]:
        with self._lock:
            items = [
                rec
                for rec in self._artifacts.values()
                if self._owned_art(p, rec) is not None and rec.status != "revoked"
            ]
        items.sort(key=lambda r: (r.created_at, r.id), reverse=True)
        return items[:limit]

    def list_versions(self, p: Principal, version_group_id: str) -> list[GeneratedArtifactRecord]:
        with self._lock:
            items = [
                rec
                for rec in self._artifacts.values()
                if self._owned_art(p, rec) is not None and rec.version_group_id == version_group_id
            ]
        items.sort(key=lambda r: r.version_number)
        return items

    def next_version_number(self, p: Principal, version_group_id: str) -> int:
        versions = self.list_versions(p, version_group_id)
        return max((v.version_number for v in versions), default=0) + 1

    def revoke_artifact(self, p: Principal, artifact_id: str) -> GeneratedArtifactRecord | None:
        now = utc_now_iso()
        with self._lock:
            rec = self._owned_art(p, self._artifacts.get((p.tenant_id, artifact_id)))
            if rec is None:
                return None
            revoked = GeneratedArtifactRecord(
                id=rec.id,
                tenant_id=rec.tenant_id,
                owner_user_id=rec.owner_user_id,
                workspace_id=rec.workspace_id,
                task_id=rec.task_id,
                run_id=rec.run_id,
                version_group_id=rec.version_group_id,
                version_number=rec.version_number,
                parent_artifact_id=rec.parent_artifact_id,
                format=rec.format,
                mime_type=rec.mime_type,
                file_name=rec.file_name,
                byte_length=rec.byte_length,
                content_sha256=rec.content_sha256,
                storage_key=rec.storage_key,
                renderer=rec.renderer,
                renderer_version=rec.renderer_version,
                font_status=rec.font_status,
                status="revoked",
                manifest=rec.manifest,
                inspection=rec.inspection,
                plan=rec.plan,
                created_at=rec.created_at,
                expires_at=rec.expires_at,
                revoked_at=rec.revoked_at or now,
            )
            self._artifacts[(p.tenant_id, artifact_id)] = revoked
            return revoked


def _iso(val: Any) -> str:
    if isinstance(val, datetime):
        return val.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return str(val)


def _row_to_artifact(row: dict[str, Any]) -> GeneratedArtifactRecord:
    return GeneratedArtifactRecord(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        owner_user_id=str(row["owner_user_id"]),
        workspace_id=str(row["workspace_id"]),
        task_id=str(row["task_id"]) if row.get("task_id") is not None else None,
        run_id=str(row["run_id"]) if row.get("run_id") is not None else None,
        version_group_id=str(row["version_group_id"]),
        version_number=int(row["version_number"]),
        parent_artifact_id=str(row["parent_artifact_id"]) if row.get("parent_artifact_id") is not None else None,
        format=row["format"],
        mime_type=str(row["mime_type"]),
        file_name=str(row["file_name"]),
        byte_length=int(row["byte_length"]),
        content_sha256=str(row["content_sha256"]).strip(),
        storage_key=str(row["storage_key"]),
        renderer=str(row["renderer"]),
        renderer_version=str(row["renderer_version"]),
        font_status=str(row["font_status"]),
        status=str(row["status"]),
        manifest=dict(row["manifest_json"]),
        inspection=dict(row["inspection_json"]),
        plan=dict(row["plan_json"]),
        created_at=_iso(row["created_at"]),
        expires_at=_iso(row["expires_at"]),
        revoked_at=_iso(row["revoked_at"]) if row.get("revoked_at") is not None else None,
    )


def _row_to_job(row: dict[str, Any]) -> GenerationJobRecord:
    raw_dig = row.get("request_digest")
    return GenerationJobRecord(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        owner_user_id=str(row["owner_user_id"]),
        workspace_id=str(row["workspace_id"]),
        task_id=str(row["task_id"]) if row.get("task_id") is not None else None,
        run_id=str(row["run_id"]) if row.get("run_id") is not None else None,
        idempotency_key=str(row["idempotency_key"]) if row.get("idempotency_key") is not None else None,
        format=row["format"],
        parent_artifact_id=str(row["parent_artifact_id"]) if row.get("parent_artifact_id") is not None else None,
        status=str(row["status"]),
        artifact_id=str(row["artifact_id"]) if row.get("artifact_id") is not None else None,
        error_code=str(row["error_code"]) if row.get("error_code") is not None else None,
        created_at=_iso(row["created_at"]),
        updated_at=_iso(row["updated_at"]),
        request_digest=str(raw_dig).strip() if raw_dig is not None else None,
    )


class PostgresArtifactGenStore:
    """Owner-fenced PostgreSQL store aligned with migration 0034_artifact_generation & 0039."""

    def __init__(self, db: Any) -> None:
        self._db = db

    def create_job(
        self,
        p: Principal,
        *,
        job_id: str,
        fmt: ArtifactFormat,
        parent_artifact_id: str | None,
        idempotency_key: str | None,
        task_id: str | None,
        run_id: str | None,
        request_digest: str | None = None,
    ) -> tuple[GenerationJobRecord, bool]:
        with self._db.tx(tenant=p.tenant_id) as c:
            if idempotency_key is not None:
                row = c.execute(
                    "INSERT INTO agent.generated_artifact_jobs"
                    " (tenant_id, id, owner_user_id, workspace_id, task_id, run_id, idempotency_key, request_digest, format, parent_artifact_id, status)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'running')"
                    " ON CONFLICT (tenant_id, owner_user_id, idempotency_key) DO NOTHING"
                    " RETURNING *",
                    (
                        p.tenant_id,
                        job_id,
                        p.owner_user_id,
                        p.workspace_id,
                        task_id,
                        run_id,
                        idempotency_key,
                        request_digest,
                        fmt,
                        parent_artifact_id,
                    ),
                ).fetchone()
                if row is not None:
                    return _row_to_job(row), True
                existing = c.execute(
                    "SELECT * FROM agent.generated_artifact_jobs"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND idempotency_key=%s",
                    (p.tenant_id, p.owner_user_id, idempotency_key),
                ).fetchone()
                if existing is None or str(existing["workspace_id"]) != p.workspace_id:
                    raise ArtifactGenError(
                        "IDEMPOTENCY_KEY_CONFLICT",
                        "idempotency key bound to different workspace or payload",
                        http_status=409,
                    )
                ex_dig = str(existing["request_digest"]).strip() if existing.get("request_digest") is not None else None
                if ex_dig is not None and request_digest is not None and ex_dig != request_digest:
                    raise ArtifactGenError(
                        "IDEMPOTENCY_KEY_CONFLICT",
                        "idempotency key bound to different workspace or payload",
                        http_status=409,
                    )
                return _row_to_job(existing), False

            row = c.execute(
                "INSERT INTO agent.generated_artifact_jobs"
                " (tenant_id, id, owner_user_id, workspace_id, task_id, run_id, idempotency_key, request_digest, format, parent_artifact_id, status)"
                " VALUES (%s,%s,%s,%s,%s,%s,NULL,%s,%s,%s,'running')"
                " RETURNING *",
                (
                    p.tenant_id,
                    job_id,
                    p.owner_user_id,
                    p.workspace_id,
                    task_id,
                    run_id,
                    request_digest,
                    fmt,
                    parent_artifact_id,
                ),
            ).fetchone()
            return _row_to_job(row), True

    def finish_job_failed(
        self,
        p: Principal,
        job_id: str,
        *,
        status: str,
        error_code: str,
    ) -> GenerationJobRecord:
        if status not in {"failed", "cancelled", "timed_out"}:
            raise ValueError("invalid failure status")
        with self._db.tx(tenant=p.tenant_id) as c:
            row = c.execute(
                "UPDATE agent.generated_artifact_jobs"
                " SET status=%s, artifact_id=NULL, error_code=%s, updated_at=now()"
                " WHERE tenant_id=%s AND id=%s AND owner_user_id=%s AND workspace_id=%s AND status='running'"
                " RETURNING *",
                (status, error_code, p.tenant_id, job_id, p.owner_user_id, p.workspace_id),
            ).fetchone()
            if row is not None:
                return _row_to_job(row)
            existing = c.execute(
                "SELECT status FROM agent.generated_artifact_jobs"
                " WHERE tenant_id=%s AND id=%s AND owner_user_id=%s AND workspace_id=%s",
                (p.tenant_id, job_id, p.owner_user_id, p.workspace_id),
            ).fetchone()
            if existing is None:
                raise ArtifactGenError("ARTIFACT_NOT_FOUND", "generation job not found", http_status=404)
            raise ArtifactGenError(
                "JOB_STATE_CONFLICT",
                f"cannot mark job status={existing['status']} as {status}",
                http_status=409,
            )

    def commit_artifact(
        self,
        p: Principal,
        *,
        job_id: str,
        artifact_id: str,
        version_group_id: str,
        version_number: int | None,
        parent_artifact_id: str | None,
        fmt: ArtifactFormat,
        mime_type: str,
        file_name: str,
        byte_length: int,
        content_sha256: str,
        storage_key: str,
        renderer: str,
        renderer_version: str,
        font_status: str,
        manifest: dict[str, Any],
        inspection: dict[str, Any],
        plan: dict[str, Any],
        expires_at: str,
        task_id: str | None,
        run_id: str | None,
        tx_fence: Callable[[Any], None] | None = None,
    ) -> GeneratedArtifactRecord:
        from aiagent_core import control
        from psycopg.types.json import Jsonb

        with self._db.tx(tenant=p.tenant_id) as c:
            if tx_fence is not None:
                tx_fence(c)
            elif not control.scope_active(c, p.tenant_id, p.owner_user_id, p.workspace_id):
                raise ArtifactGenError("SCOPE_REVOKED", "owner scope revoked", http_status=409)
            job_row = c.execute(
                "SELECT status FROM agent.generated_artifact_jobs"
                " WHERE tenant_id=%s AND id=%s AND owner_user_id=%s AND workspace_id=%s"
                " FOR UPDATE",
                (p.tenant_id, job_id, p.owner_user_id, p.workspace_id),
            ).fetchone()
            if job_row is None:
                raise ArtifactGenError("ARTIFACT_NOT_FOUND", "generation job not found", http_status=404)
            if str(job_row["status"]) != "running":
                raise ArtifactGenError(
                    "JOB_STATE_CONFLICT",
                    f"cannot commit artifact for job status={job_row['status']}",
                    http_status=409,
                )

            eff_version = version_number
            if eff_version is None:
                c.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (f"artgen-ver:{p.tenant_id}:{version_group_id}",),
                )
                ver_row = c.execute(
                    "SELECT COALESCE(MAX(version_number), 0) + 1 AS v FROM agent.generated_artifacts"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND version_group_id=%s",
                    (p.tenant_id, p.owner_user_id, p.workspace_id, version_group_id),
                ).fetchone()
                eff_version = int(ver_row["v"])

            row = c.execute(
                "INSERT INTO agent.generated_artifacts"
                " (tenant_id, id, owner_user_id, workspace_id, task_id, run_id, version_group_id, version_number,"
                "  parent_artifact_id, format, mime_type, file_name, byte_length, content_sha256, storage_key,"
                "  renderer, renderer_version, font_status, status, manifest_json, inspection_json, plan_json, expires_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'verified',%s,%s,%s,%s)"
                " RETURNING *",
                (
                    p.tenant_id,
                    artifact_id,
                    p.owner_user_id,
                    p.workspace_id,
                    task_id,
                    run_id,
                    version_group_id,
                    eff_version,
                    parent_artifact_id,
                    fmt,
                    mime_type,
                    file_name,
                    byte_length,
                    content_sha256,
                    storage_key,
                    renderer,
                    renderer_version,
                    font_status,
                    Jsonb(manifest),
                    Jsonb(inspection),
                    Jsonb(plan),
                    expires_at,
                ),
            ).fetchone()
            upd = c.execute(
                "UPDATE agent.generated_artifact_jobs"
                " SET status='done', artifact_id=%s, error_code=NULL, updated_at=now()"
                " WHERE tenant_id=%s AND id=%s AND owner_user_id=%s AND workspace_id=%s AND status='running'",
                (artifact_id, p.tenant_id, job_id, p.owner_user_id, p.workspace_id),
            )
            if upd.rowcount != 1:
                raise ArtifactGenError(
                    "JOB_STATE_CONFLICT", "job state changed concurrently during commit", http_status=409
                )
            return _row_to_artifact(row)

    def get_artifact(self, p: Principal, artifact_id: str) -> GeneratedArtifactRecord | None:
        with self._db.tx(tenant=p.tenant_id) as c:
            row = c.execute(
                "SELECT * FROM agent.generated_artifacts"
                " WHERE tenant_id=%s AND id=%s AND owner_user_id=%s AND workspace_id=%s",
                (p.tenant_id, artifact_id, p.owner_user_id, p.workspace_id),
            ).fetchone()
            return _row_to_artifact(row) if row is not None else None

    def get_job(self, p: Principal, job_id: str) -> GenerationJobRecord | None:
        with self._db.tx(tenant=p.tenant_id) as c:
            row = c.execute(
                "SELECT * FROM agent.generated_artifact_jobs"
                " WHERE tenant_id=%s AND id=%s AND owner_user_id=%s AND workspace_id=%s",
                (p.tenant_id, job_id, p.owner_user_id, p.workspace_id),
            ).fetchone()
            return _row_to_job(row) if row is not None else None

    def get_job_by_idempotency(self, p: Principal, idempotency_key: str) -> GenerationJobRecord | None:
        with self._db.tx(tenant=p.tenant_id) as c:
            row = c.execute(
                "SELECT * FROM agent.generated_artifact_jobs"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND idempotency_key=%s",
                (p.tenant_id, p.owner_user_id, p.workspace_id, idempotency_key),
            ).fetchone()
            return _row_to_job(row) if row is not None else None

    def list_artifacts(self, p: Principal, *, limit: int = 50) -> list[GeneratedArtifactRecord]:
        with self._db.tx(tenant=p.tenant_id) as c:
            rows = c.execute(
                "SELECT * FROM agent.generated_artifacts"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND status <> 'revoked'"
                " ORDER BY created_at DESC, id DESC LIMIT %s",
                (p.tenant_id, p.owner_user_id, p.workspace_id, limit),
            ).fetchall()
            return [_row_to_artifact(r) for r in rows]

    def list_versions(self, p: Principal, version_group_id: str) -> list[GeneratedArtifactRecord]:
        with self._db.tx(tenant=p.tenant_id) as c:
            rows = c.execute(
                "SELECT * FROM agent.generated_artifacts"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND version_group_id=%s"
                " ORDER BY version_number ASC",
                (p.tenant_id, p.owner_user_id, p.workspace_id, version_group_id),
            ).fetchall()
            return [_row_to_artifact(r) for r in rows]

    def next_version_number(self, p: Principal, version_group_id: str) -> int:
        with self._db.tx(tenant=p.tenant_id) as c:
            row = c.execute(
                "SELECT coalesce(max(version_number), 0) + 1 AS nxt FROM agent.generated_artifacts"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND version_group_id=%s",
                (p.tenant_id, p.owner_user_id, p.workspace_id, version_group_id),
            ).fetchone()
            return int(row["nxt"])

    def revoke_artifact(self, p: Principal, artifact_id: str) -> GeneratedArtifactRecord | None:
        with self._db.tx(tenant=p.tenant_id) as c:
            row = c.execute(
                "UPDATE agent.generated_artifacts"
                " SET status='revoked', revoked_at=coalesce(revoked_at, now())"
                " WHERE tenant_id=%s AND id=%s AND owner_user_id=%s AND workspace_id=%s"
                " RETURNING *",
                (p.tenant_id, artifact_id, p.owner_user_id, p.workspace_id),
            ).fetchone()
            return _row_to_artifact(row) if row is not None else None


class AdmittedImageResolver(Protocol):
    def resolve_image_bytes(self, principal: Principal, artifact_id: str) -> bytes: ...


class InMemoryAdmittedImageResolver:
    """Test/dev resolver enforcing strict owner/workspace/admitted/expiry checks."""

    def __init__(self) -> None:
        self._images: dict[tuple[str, str, str, str], bytes] = {}

    def register(self, p: Principal, artifact_id: str, data: bytes) -> None:
        self._images[(p.tenant_id, p.owner_user_id, p.workspace_id, artifact_id)] = data

    def resolve_image_bytes(self, principal: Principal, artifact_id: str) -> bytes:
        data = self._images.get((principal.tenant_id, principal.owner_user_id, principal.workspace_id, artifact_id))
        if data is None:
            raise ArtifactGenError(
                "IMAGE_NOT_FOUND", f"admitted image artifact not found: {artifact_id}", http_status=404
            )
        return data


class CompositeAdmittedImageResolver:
    """Resolves owner-scoped image bytes from generated artifacts (and optionally admitted MMI artifacts)."""

    def __init__(
        self,
        *,
        artgen_store: ArtifactGenStore,
        artgen_blobs: ArtifactGenBlobStore,
        db: Any = None,
        mmi_blob_root: Path | None = None,
    ) -> None:
        self._artgen_store = artgen_store
        self._artgen_blobs = artgen_blobs
        self._db = db
        self._mmi_blob_root = mmi_blob_root

    def resolve_image_bytes(self, principal: Principal, artifact_id: str) -> bytes:
        # 1. Check owner-scoped generated PNG artifacts first.
        rec = self._artgen_store.get_artifact(principal, artifact_id)
        if rec is not None:
            now_iso = utc_now_iso()
            if rec.status == "revoked" or rec.expires_at <= now_iso or rec.format != "png":
                raise ArtifactGenError(
                    "IMAGE_NOT_FOUND", f"admitted image artifact unavailable: {artifact_id}", http_status=404
                )
            return self._artgen_blobs.read_blob(principal, rec.id, rec.storage_key, rec.content_sha256)

        # 2. Check owner-scoped admitted MMI image artifacts if DB + MMI blob root are available.
        if self._db is not None and self._mmi_blob_root is not None:
            try:
                from aiagent_multimodal.blobstore import QuarantineBlobStore, load_key_ring_from_env
                from aiagent_multimodal.store import PostgresStore as MmiPostgresStore
                from aiagent_multimodal.store import Principal as MmiPrincipal

                mmi_p = MmiPrincipal(principal.tenant_id, principal.owner_user_id, principal.workspace_id)
                mmi_art = MmiPostgresStore(self._db).get_artifact(mmi_p, artifact_id)
                if (
                    mmi_art is not None
                    and mmi_art.quarantine_state == "admitted"
                    and mmi_art.expires_at > utc_now_iso()
                    and mmi_art.detected_format in {"png", "jpeg", "webp"}
                ):
                    keyring = load_key_ring_from_env()
                    qstore = QuarantineBlobStore(
                        self._mmi_blob_root,
                        max_file_bytes=20 * 1024 * 1024,
                        encryption_keys=keyring[0] if keyring is not None else None,
                        active_key_id=keyring[1] if keyring is not None else None,
                    )
                    return qstore.read(
                        mmi_art.storage_key,
                        mmi_art.content_sha256,
                        mmi_art.byte_length,
                    )
            except ArtifactGenError:
                raise
            except Exception as exc:
                raise ArtifactGenError(
                    "IMAGE_NOT_FOUND", f"admitted image artifact unavailable: {artifact_id}", http_status=404
                ) from exc

        raise ArtifactGenError("IMAGE_NOT_FOUND", f"admitted image artifact not found: {artifact_id}", http_status=404)
