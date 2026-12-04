"""Encrypted owner-scoped blob storage and metadata/version stores for generated artifacts."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time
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
from .storage_port import ScopedArtifactReadPort

_KEY_RE: Final = re.compile(r"^[0-9a-f-]{36}/[0-9a-f-]{36}\.bin$")
_MAGIC: Final = b"ARTGEN1\x00"
_META_ENC_TAG: Final = "artgen-meta-v1"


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
    metadata_encrypted: bool = False
    key_version: str | None = None
    retention_expires_at: str | None = None
    source_parent_sha256: str | None = None
    image_deps_sha256: dict[str, str] | None = None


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


def _read_secret_value(name: str, *, profile: str | None) -> str:
    try:
        from aiagent_core import config as core_config

        if os.environ.get(f"{name}_FILE"):
            sec = core_config.secret(name, required=False)
            return sec.reveal() if sec is not None else ""
        eff_profile = (profile if profile is not None else core_config.profile()).strip().lower()
        file_path = os.environ.get(f"{name}_FILE", "").strip()
        if eff_profile == "production":
            if not file_path and os.environ.get(name, "").strip():
                raise ArtifactGenError(
                    "POLICY_DENIED", f"{name} must be provided via {name}_FILE in production", http_status=503
                )
            sec = core_config.secret(name, required=False)
            return sec.reveal() if sec is not None else ""
        if file_path or os.environ.get("AIAGENT_PROFILE") is not None:
            sec = core_config.secret(name, required=False)
            return sec.reveal() if sec is not None else ""
        return os.environ.get(name, "").strip()
    except ImportError:
        file_path = os.environ.get(f"{name}_FILE", "").strip()
        if file_path:
            try:
                val = Path(file_path).read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise ArtifactGenError("POLICY_DENIED", f"cannot read secret file for {name}", http_status=503) from exc
            if not val:
                raise ArtifactGenError("POLICY_DENIED", f"secret file for {name} is empty", http_status=503) from None
            return val
        eff_profile = (profile if profile is not None else os.environ.get("AIAGENT_PROFILE", "production")).strip()
        inline = os.environ.get(name, "").strip()
        if inline and eff_profile == "production":
            raise ArtifactGenError(
                "POLICY_DENIED", f"{name} must be provided via {name}_FILE in production", http_status=503
            ) from None
        return inline
    except Exception as exc:
        raise ArtifactGenError("POLICY_DENIED", f"invalid secret configuration for {name}", http_status=503) from exc


def load_artgen_key_ring_from_env(*, profile: str | None = None) -> tuple[dict[str, bytes], str] | None:
    """Load AES-256 keyring from `<NAME>_FILE` or non-production env (`AIAGENT_ARTIFACT_GEN_KEYS` / `_KEY`)."""
    raw_json = _read_secret_value("AIAGENT_ARTIFACT_GEN_KEYS", profile=profile)
    if raw_json:
        try:
            doc = json.loads(raw_json)
            active = str(doc["active"])
            keys = {str(k): bytes.fromhex(str(v)) for k, v in dict(doc["keys"]).items()}
        except (ValueError, KeyError, TypeError) as exc:
            raise ArtifactGenError("POLICY_DENIED", "invalid artifact generation keyring", http_status=503) from exc
        if active not in keys or any(len(v) != 32 or not k or len(k.encode("utf-8")) > 64 for k, v in keys.items()):
            raise ArtifactGenError("POLICY_DENIED", "invalid artifact generation keyring sizes", http_status=503)
        return keys, active
    single = _read_secret_value("AIAGENT_ARTIFACT_GEN_KEY", profile=profile)
    if single:
        try:
            key = bytes.fromhex(single)
        except ValueError as exc:
            raise ArtifactGenError("POLICY_DENIED", "invalid artifact generation key", http_status=503) from exc
        if len(key) != 32:
            raise ArtifactGenError("POLICY_DENIED", "invalid artifact generation key length", http_status=503)
        version = os.environ.get("AIAGENT_ARTIFACT_GEN_KEY_VERSION", "v1").strip() or "v1"
        if len(version.encode("utf-8")) > 64:
            raise ArtifactGenError("POLICY_DENIED", "invalid artifact generation key version", http_status=503)
        return {version: key}, version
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

    @property
    def active_key_id(self) -> str | None:
        return self._active_key_id

    @staticmethod
    def _meta_aad(tenant_id: str, owner_user_id: str, artifact_id: str, sha256_hex: str, purpose: str) -> bytes:
        return f"artgen-meta-v1|{tenant_id}|{owner_user_id}|{artifact_id}|{sha256_hex}|{purpose}".encode()

    def seal_json(
        self,
        principal: Principal,
        artifact_id: str,
        sha256_hex: str,
        payload: dict[str, Any],
        *,
        purpose: str,
    ) -> dict[str, Any]:
        if self._keys is None or self._active_key_id is None:
            return payload
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        nonce = os.urandom(12)
        aad = self._meta_aad(principal.tenant_id, principal.owner_user_id, artifact_id, sha256_hex, purpose)
        ct = AESGCM(self._keys[self._active_key_id]).encrypt(nonce, raw, aad)
        return {
            "__enc__": _META_ENC_TAG,
            "kid": self._active_key_id,
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ct": base64.b64encode(ct).decode("ascii"),
        }

    def unseal_json(
        self,
        principal: Principal,
        artifact_id: str,
        sha256_hex: str,
        payload: dict[str, Any],
        *,
        purpose: str,
    ) -> dict[str, Any]:
        if payload.get("__enc__") != _META_ENC_TAG:
            return payload
        if self._keys is None:
            raise ArtifactGenError(
                "STORAGE_UNAVAILABLE", "encryption key ring required for encrypted metadata", http_status=503
            )
        kid = str(payload.get("kid") or "")
        key = self._keys.get(kid)
        if key is None:
            raise ArtifactGenError("STORAGE_UNAVAILABLE", "metadata encryption key unavailable", http_status=503)
        try:
            nonce = base64.b64decode(str(payload.get("nonce") or ""), validate=True)
            ct = base64.b64decode(str(payload.get("ct") or ""), validate=True)
            aad = self._meta_aad(principal.tenant_id, principal.owner_user_id, artifact_id, sha256_hex, purpose)
            raw = AESGCM(key).decrypt(nonce, ct, aad)
            decoded = json.loads(raw.decode("utf-8"))
        except (ValueError, InvalidTag, UnicodeDecodeError) as exc:
            raise ArtifactGenError(
                "VERIFICATION_FAILED", "metadata ciphertext authentication failed", http_status=500
            ) from exc
        if not isinstance(decoded, dict):
            raise ArtifactGenError("VERIFICATION_FAILED", "decrypted metadata payload is invalid", http_status=500)
        return decoded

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

    def blob_exists(self, principal: Principal, storage_key: str) -> bool:
        target = self._validate_storage_key(principal.tenant_id, storage_key)
        return target.is_file() and not target.is_symlink()

    def rotate_blob_key(
        self,
        principal: Principal,
        artifact_id: str,
        storage_key: str,
        expected_sha256: str,
    ) -> str | None:
        """Re-seal an existing blob with active_key_id after verifying tag and SHA-256."""
        if self._keys is None or self._active_key_id is None:
            return None
        target = self._validate_storage_key(principal.tenant_id, storage_key)
        plain = self.read_blob(principal, artifact_id, storage_key, expected_sha256)
        sealed = self._seal(
            plain, aad=self._aad(principal.tenant_id, principal.owner_user_id, artifact_id, expected_sha256)
        )
        tmp = target.parent / f".rotate-{artifact_id}.{uuid4().hex}.tmp"
        try:
            with tmp.open("wb") as fh:
                fh.write(sealed)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
            self._chmod(target, 0o600)
        finally:
            tmp.unlink(missing_ok=True)
        return self._active_key_id

    def gc_orphan_blobs(
        self,
        *,
        referenced_storage_keys: set[str],
        active_tenant_ids: set[str] | None = None,
        grace_seconds: int = 3600,
    ) -> int:
        """Remove unreferenced blobs only after DB check confirms no artifact or running/unknown job owns them."""
        cutoff = time.time() - max(0, grace_seconds)
        skip_tenants = active_tenant_ids or set()
        removed = 0
        for tenant_dir in self._blobs.iterdir():
            if not tenant_dir.is_dir():
                continue
            tenant_id = tenant_dir.name
            if tenant_id in skip_tenants or not is_uuid7(tenant_id):
                continue
            for blob_path in tenant_dir.iterdir():
                if not blob_path.is_file() or blob_path.is_symlink() or not blob_path.name.endswith(".bin"):
                    continue
                storage_key = f"{tenant_id}/{blob_path.name}"
                if not _KEY_RE.fullmatch(storage_key) or storage_key in referenced_storage_keys:
                    continue
                try:
                    if blob_path.stat().st_mtime <= cutoff:
                        blob_path.unlink(missing_ok=True)
                        if not blob_path.exists():
                            removed += 1
                except OSError:
                    continue
        return removed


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
        metadata_encrypted: bool = False,
        key_version: str | None = None,
        retention_expires_at: str | None = None,
        source_parent_sha256: str | None = None,
        image_deps_sha256: dict[str, str] | None = None,
    ) -> GeneratedArtifactRecord: ...

    def get_artifact(self, p: Principal, artifact_id: str) -> GeneratedArtifactRecord | None: ...

    def get_job(self, p: Principal, job_id: str) -> GenerationJobRecord | None: ...

    def get_job_by_idempotency(self, p: Principal, idempotency_key: str) -> GenerationJobRecord | None: ...

    def list_artifacts(self, p: Principal, *, limit: int = 50) -> list[GeneratedArtifactRecord]: ...

    def list_versions(self, p: Principal, version_group_id: str) -> list[GeneratedArtifactRecord]: ...

    def next_version_number(self, p: Principal, version_group_id: str) -> int: ...

    def revoke_artifact(self, p: Principal, artifact_id: str) -> GeneratedArtifactRecord | None: ...

    def purge_expired(self, p: Principal) -> tuple[str, ...]: ...

    def referenced_storage_keys(self, *, tenant_id: str | None = None) -> tuple[set[str], set[str]]: ...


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
                    # Legacy NULL digest where equality cannot be proven -> 409 conflict.
                    if (
                        raw_existing is None
                        or raw_existing.workspace_id != p.workspace_id
                        or raw_existing.request_digest is None
                        or request_digest is None
                        or raw_existing.request_digest != request_digest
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
        metadata_encrypted: bool = False,
        key_version: str | None = None,
        retention_expires_at: str | None = None,
        source_parent_sha256: str | None = None,
        image_deps_sha256: dict[str, str] | None = None,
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
            if parent_artifact_id is not None:
                parent_row = self._owned_art(p, self._artifacts.get((p.tenant_id, parent_artifact_id)))
                if parent_row is None:
                    raise ArtifactGenError("PARENT_NOT_FOUND", "parent artifact not found", http_status=404)
                if parent_row.status == "revoked" or parent_row.revoked_at is not None:
                    raise ArtifactGenError("ARTIFACT_REVOKED", "parent artifact is revoked", http_status=410)
                if parent_row.expires_at <= now:
                    raise ArtifactGenError("ARTIFACT_EXPIRED", "parent artifact is expired", http_status=410)
                if source_parent_sha256 is not None and parent_row.content_sha256 != source_parent_sha256:
                    raise ArtifactGenError("VERIFICATION_FAILED", "parent artifact digest changed", http_status=409)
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
                metadata_encrypted=metadata_encrypted,
                key_version=key_version,
                retention_expires_at=retention_expires_at or expires_at,
                source_parent_sha256=source_parent_sha256,
                image_deps_sha256=dict(image_deps_sha256) if image_deps_sha256 else None,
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
                metadata_encrypted=rec.metadata_encrypted,
                key_version=rec.key_version,
                retention_expires_at=rec.retention_expires_at,
                source_parent_sha256=rec.source_parent_sha256,
                image_deps_sha256=rec.image_deps_sha256,
            )
            self._artifacts[(p.tenant_id, artifact_id)] = revoked
            return revoked

    def purge_expired(self, p: Principal) -> tuple[str, ...]:
        now = utc_now_iso()
        purged: list[str] = []
        with self._lock:
            for key, rec in list(self._artifacts.items()):
                if self._owned_art(p, rec) is None:
                    continue
                eff_ret = rec.retention_expires_at or rec.expires_at
                if rec.expires_at <= now or eff_ret <= now or rec.status == "revoked":
                    if rec.status != "revoked":
                        self._artifacts[key] = GeneratedArtifactRecord(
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
                            metadata_encrypted=rec.metadata_encrypted,
                            key_version=rec.key_version,
                            retention_expires_at=rec.retention_expires_at,
                            source_parent_sha256=rec.source_parent_sha256,
                            image_deps_sha256=rec.image_deps_sha256,
                        )
                    purged.append(rec.storage_key)
        return tuple(purged)

    def referenced_storage_keys(self, *, tenant_id: str | None = None) -> tuple[set[str], set[str]]:
        with self._lock:
            keys = {
                rec.storage_key for rec in self._artifacts.values() if tenant_id is None or rec.tenant_id == tenant_id
            }
            active_tenants = {
                job.tenant_id
                for job in self._jobs.values()
                if job.status == "running" and (tenant_id is None or job.tenant_id == tenant_id)
            }
            return keys, active_tenants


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
        metadata_encrypted=bool(row.get("metadata_encrypted", False)),
        key_version=str(row["key_version"]) if row.get("key_version") is not None else None,
        retention_expires_at=(
            _iso(row["retention_expires_at"]) if row.get("retention_expires_at") is not None else None
        ),
        source_parent_sha256=(
            str(row["source_parent_sha256"]).strip() if row.get("source_parent_sha256") is not None else None
        ),
        image_deps_sha256=dict(row["image_deps_sha256"]) if row.get("image_deps_sha256") is not None else None,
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
        conflict = False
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
                if existing is None:
                    raise ArtifactGenError(
                        "IDEMPOTENCY_KEY_CONFLICT",
                        "idempotency key bound to different workspace or payload",
                        http_status=409,
                    )
                ex_dig = str(existing["request_digest"]).strip() if existing.get("request_digest") is not None else None
                # Legacy NULL digest where equality cannot be proven -> 409 conflict.
                if (
                    str(existing["workspace_id"]) != p.workspace_id
                    or ex_dig is None
                    or request_digest is None
                    or ex_dig != request_digest
                ):
                    c.execute(
                        "UPDATE agent.generated_artifact_jobs"
                        " SET idempotency_conflict_count = idempotency_conflict_count + 1, last_conflict_at = now()"
                        " WHERE tenant_id=%s AND id=%s",
                        (p.tenant_id, existing["id"]),
                    )
                    conflict = True
                else:
                    return _row_to_job(existing), False
            else:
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
        if conflict:
            raise ArtifactGenError(
                "IDEMPOTENCY_KEY_CONFLICT",
                "idempotency key bound to different workspace or payload",
                http_status=409,
            )
        raise ArtifactGenError("IDEMPOTENCY_KEY_CONFLICT", "idempotency key conflict", http_status=409)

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
        metadata_encrypted: bool = False,
        key_version: str | None = None,
        retention_expires_at: str | None = None,
        source_parent_sha256: str | None = None,
        image_deps_sha256: dict[str, str] | None = None,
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
            if parent_artifact_id is not None:
                parent_row = c.execute(
                    "SELECT status, revoked_at, expires_at, content_sha256 FROM agent.generated_artifacts"
                    " WHERE tenant_id=%s AND id=%s AND owner_user_id=%s AND workspace_id=%s"
                    " FOR SHARE",
                    (p.tenant_id, parent_artifact_id, p.owner_user_id, p.workspace_id),
                ).fetchone()
                if parent_row is None:
                    raise ArtifactGenError("PARENT_NOT_FOUND", "parent artifact not found", http_status=404)
                if str(parent_row["status"]) == "revoked" or parent_row["revoked_at"] is not None:
                    raise ArtifactGenError("ARTIFACT_REVOKED", "parent artifact is revoked", http_status=410)
                if _iso(parent_row["expires_at"]) <= utc_now_iso():
                    raise ArtifactGenError("ARTIFACT_EXPIRED", "parent artifact is expired", http_status=410)
                if (
                    source_parent_sha256 is not None
                    and str(parent_row["content_sha256"]).strip() != source_parent_sha256
                ):
                    raise ArtifactGenError("VERIFICATION_FAILED", "parent artifact digest changed", http_status=409)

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
                "  renderer, renderer_version, font_status, status, manifest_json, inspection_json, plan_json, expires_at,"
                "  metadata_encrypted, key_version, retention_expires_at, source_parent_sha256, image_deps_sha256)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'verified',%s,%s,%s,%s,%s,%s,%s,%s,%s)"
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
                    metadata_encrypted,
                    key_version,
                    retention_expires_at or expires_at,
                    source_parent_sha256,
                    Jsonb(image_deps_sha256 or {}),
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

    def purge_expired(self, p: Principal) -> tuple[str, ...]:
        with self._db.tx(tenant=p.tenant_id) as c:
            rows = c.execute(
                "UPDATE agent.generated_artifacts"
                " SET status='revoked', revoked_at=coalesce(revoked_at, clock_timestamp())"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " AND (expires_at <= clock_timestamp() OR coalesce(retention_expires_at, expires_at) <= clock_timestamp() OR status='revoked')"
                " RETURNING storage_key",
                (p.tenant_id, p.owner_user_id, p.workspace_id),
            ).fetchall()
            return tuple(str(r["storage_key"]) for r in rows)

    def referenced_storage_keys(self, *, tenant_id: str | None = None) -> tuple[set[str], set[str]]:
        if tenant_id is None:
            raise ArtifactGenError("INVALID_REQUEST", "tenant_id is required for PG storage reference lookup")
        with self._db.tx(tenant=tenant_id) as c:
            art_rows = c.execute(
                "SELECT storage_key FROM agent.generated_artifacts WHERE tenant_id=%s",
                (tenant_id,),
            ).fetchall()
            job_rows = c.execute(
                "SELECT DISTINCT tenant_id FROM agent.generated_artifact_jobs WHERE tenant_id=%s AND status='running'",
                (tenant_id,),
            ).fetchall()
            return (
                {str(r["storage_key"]) for r in art_rows},
                {str(r["tenant_id"]) for r in job_rows},
            )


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
    """Resolves owner-scoped image bytes via ScopedArtifactReadPort."""

    def __init__(
        self,
        *,
        artgen_store: ArtifactGenStore,
        artgen_blobs: ArtifactGenBlobStore,
        db: Any = None,
        mmi_blob_root: Path | None = None,
        mmi_profile: str | None = None,
    ) -> None:
        self._port = ScopedArtifactReadPort(
            artgen_store=artgen_store,
            artgen_blobs=artgen_blobs,
            db=db,
            mmi_blob_root=mmi_blob_root,
            mmi_profile=mmi_profile,
        )

    def resolve_image_bytes(self, principal: Principal, artifact_id: str) -> bytes:
        _, data = self._port.read_image_bytes(principal, artifact_id)
        return data
