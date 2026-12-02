"""Owner-scoped quarantine blob store with optional AES-256-GCM at-rest encryption.

The server never uses a client filename as a path. Storage keys are opaque
<tenant-uuid>/<artifact-uuid>.bin; every read re-validates the key, the tenant
prefix, AEAD authentication tag (when encrypted), and the SHA-256 digest.
Writes are atomic (temp + fsync + replace / link).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .errors import MmiError

_KEY: Final = re.compile(r"^[0-9a-f-]{36}/[0-9a-f-]{36}\.bin$")
_COPY: Final = 1 << 20
_MAGIC: Final = b"MMIENC1\x00"
_META_ENC_TAG: Final = "mmi-meta-v1"


@dataclass(frozen=True, slots=True)
class StoredBlob:
    storage_key: str
    sha256: str
    byte_length: int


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
                raise MmiError("POLICY_DENIED", f"{name} must be provided via {name}_FILE in production")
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
                raise MmiError("POLICY_DENIED", f"cannot read secret file for {name}") from exc
            if not val:
                raise MmiError("POLICY_DENIED", f"secret file for {name} is empty") from None
            return val
        eff_profile = (profile if profile is not None else os.environ.get("AIAGENT_PROFILE", "production")).strip()
        inline = os.environ.get(name, "").strip()
        if inline and eff_profile == "production":
            raise MmiError("POLICY_DENIED", f"{name} must be provided via {name}_FILE in production") from None
        return inline
    except Exception as exc:
        raise MmiError("POLICY_DENIED", f"invalid secret configuration for {name}: {exc}") from exc


def load_key_ring_from_env(*, profile: str | None = None) -> tuple[dict[str, bytes], str] | None:
    """Load AES-256 keyring from `<NAME>_FILE` or non-production env (`AIAGENT_MMI_ARTIFACT_KEYS` / `_KEY`)."""
    raw_json = _read_secret_value("AIAGENT_MMI_ARTIFACT_KEYS", profile=profile)
    if raw_json:
        try:
            doc = json.loads(raw_json)
            active = str(doc["active"])
            keys = {str(k): bytes.fromhex(str(v)) for k, v in dict(doc["keys"]).items()}
        except (ValueError, KeyError, TypeError) as exc:
            raise MmiError("POLICY_DENIED", "invalid MMI artifact keyring") from exc
        if active not in keys or any(len(v) != 32 or not k or len(k.encode("utf-8")) > 64 for k, v in keys.items()):
            raise MmiError("POLICY_DENIED", "invalid MMI artifact keyring sizes")
        return keys, active
    single = _read_secret_value("AIAGENT_MMI_ARTIFACT_KEY", profile=profile)
    if single:
        try:
            key = bytes.fromhex(single)
        except ValueError as exc:
            raise MmiError("POLICY_DENIED", "invalid MMI artifact key") from exc
        if len(key) != 32:
            raise MmiError("POLICY_DENIED", "invalid MMI artifact key length")
        version = os.environ.get("AIAGENT_MMI_ARTIFACT_KEY_VERSION", "v1").strip() or "v1"
        if len(version.encode("utf-8")) > 64:
            raise MmiError("POLICY_DENIED", "invalid MMI artifact key version")
        return {version: key}, version
    return None


class QuarantineBlobStore:
    """Filesystem quarantine. root must be owner-only writable on the host."""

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
                raise MmiError("POLICY_DENIED", "invalid quarantine encryption keyring")
            kid = active_key_id or (next(iter(encryption_keys)) if len(encryption_keys) == 1 else "")
            if not kid or kid not in encryption_keys:
                raise MmiError("POLICY_DENIED", "active quarantine key id is missing")
            self._keys = dict(encryption_keys)
            self._active_key_id = kid
        elif require_encryption:
            raise MmiError("POLICY_DENIED", "quarantine encryption key is required")
        self._stage = self.root / "staging"
        self._blobs = self.root / "quarantine"
        self._stage.mkdir(parents=True, exist_ok=True)
        self._blobs.mkdir(parents=True, exist_ok=True)
        self._chmod(self._stage, 0o700)
        self._chmod(self._blobs, 0o700)
        self._chunk_write_lock = threading.Lock()

    @property
    def encrypted_at_rest(self) -> bool:
        return self._keys is not None

    @property
    def active_key_id(self) -> str | None:
        return self._active_key_id

    @staticmethod
    def _meta_aad(tenant_id: str, object_id: str, purpose: str) -> bytes:
        return f"mmi-meta-v1|{tenant_id}|{object_id}|{purpose}".encode()

    def seal_json(self, tenant_id: str, object_id: str, payload: dict[str, Any], *, purpose: str) -> dict[str, Any]:
        if self._keys is None or self._active_key_id is None:
            return payload
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        nonce = os.urandom(12)
        aad = self._meta_aad(tenant_id, object_id, purpose)
        ct = AESGCM(self._keys[self._active_key_id]).encrypt(nonce, raw, aad)
        return {
            "__enc__": _META_ENC_TAG,
            "kid": self._active_key_id,
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ct": base64.b64encode(ct).decode("ascii"),
        }

    def unseal_json(self, tenant_id: str, object_id: str, payload: dict[str, Any], *, purpose: str) -> dict[str, Any]:
        if payload.get("__enc__") != _META_ENC_TAG:
            return payload
        if self._keys is None:
            raise MmiError("POLICY_DENIED", "quarantine encryption key ring is required to read encrypted metadata")
        kid = str(payload.get("kid") or "")
        key = self._keys.get(kid)
        if key is None:
            raise MmiError("SOURCE_MISMATCH", "unknown metadata encryption key")
        try:
            nonce = base64.b64decode(str(payload.get("nonce") or ""), validate=True)
            ct = base64.b64decode(str(payload.get("ct") or ""), validate=True)
            raw = AESGCM(key).decrypt(nonce, ct, self._meta_aad(tenant_id, object_id, purpose))
            decoded = json.loads(raw.decode("utf-8"))
        except (ValueError, InvalidTag, UnicodeDecodeError) as exc:
            raise MmiError("SOURCE_MISMATCH", "metadata ciphertext authentication failed") from exc
        if not isinstance(decoded, dict):
            raise MmiError("SOURCE_MISMATCH", "decrypted metadata payload is not an object")
        return decoded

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
            raise MmiError("SOURCE_MISMATCH", "quarantine ciphertext envelope invalid")
        pos = len(_MAGIC)
        kid_len = raw[pos]
        pos += 1
        if len(raw) < pos + kid_len + 12 + 16:
            raise MmiError("SOURCE_MISMATCH", "quarantine ciphertext truncated")
        try:
            kid = raw[pos : pos + kid_len].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MmiError("SOURCE_MISMATCH", "quarantine key id invalid") from exc
        key = self._keys.get(kid)
        if key is None:
            raise MmiError("SOURCE_MISMATCH", "unknown quarantine encryption key")
        pos += kid_len
        nonce = raw[pos : pos + 12]
        ct = raw[pos + 12 :]
        try:
            return AESGCM(key).decrypt(nonce, ct, aad)
        except InvalidTag as exc:
            raise MmiError("SOURCE_MISMATCH", "quarantine ciphertext authentication failed") from exc

    @staticmethod
    def _chmod(path: Path, mode: int) -> None:
        try:
            os.chmod(path, mode)
        except OSError:
            pass

    def _tenant_dir(self, base: Path, tenant_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f-]{36}", tenant_id):
            raise MmiError("POLICY_DENIED", "invalid tenant identifier")
        path = base / tenant_id
        path.mkdir(parents=True, exist_ok=True)
        self._chmod(path, 0o700)
        return path

    @staticmethod
    def _chunk_aad(tenant_id: str, upload_id: str, index: int) -> bytes:
        return f"mmi-chunk-v1|{tenant_id}|{upload_id}|{index}".encode()

    @staticmethod
    def _blob_aad(tenant_id: str, artifact_id: str, sha256_hex: str) -> bytes:
        return f"mmi-blob-v1|{tenant_id}|{artifact_id}|{sha256_hex}".encode()

    def put_chunk(self, tenant_id: str, upload_id: str, index: int, data: bytes) -> str:
        if index < 0 or index > 65535:
            raise MmiError("MAX_INPUT", "chunk index out of range")
        if not re.fullmatch(r"[0-9a-f-]{36}", upload_id):
            raise MmiError("POLICY_DENIED", "invalid upload identifier")
        if not data or len(data) > _COPY:
            raise MmiError("MAX_INPUT", "chunk length out of range")
        aad = self._chunk_aad(tenant_id, upload_id, index)
        chunk_dir = self._tenant_dir(self._stage, tenant_id) / upload_id
        chunk_dir.mkdir(parents=True, exist_ok=True)
        target = chunk_dir / f"{index:05d}.part"
        if target.exists():
            existing = self._unseal(target.read_bytes(), aad=aad)
            if existing != data:
                raise MmiError("POLICY_DENIED", "chunk replay differs")
            return hashlib.sha256(data).hexdigest()
        sealed = self._seal(data, aad=aad)
        temp = chunk_dir / f".{index:05d}.{uuid4().hex}.tmp"
        try:
            with temp.open("wb") as fh:
                fh.write(sealed)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.link(temp, target)
                self._chmod(target, 0o600)
            except FileExistsError:
                existing = self._unseal(target.read_bytes(), aad=aad)
                if existing != data:
                    raise MmiError("POLICY_DENIED", "chunk replay differs") from None
            except PermissionError:
                # Windows sandbox / restricted filesystems may deny hardlink creation.
                with self._chunk_write_lock:
                    if target.exists():
                        existing = self._unseal(target.read_bytes(), aad=aad)
                        if existing != data:
                            raise MmiError("POLICY_DENIED", "chunk replay differs") from None
                    else:
                        os.replace(temp, target)
                        self._chmod(target, 0o600)
        finally:
            temp.unlink(missing_ok=True)
        return hashlib.sha256(data).hexdigest()

    def delete_chunk(self, tenant_id: str, upload_id: str, index: int, expected_sha256: str) -> None:
        """Remove an uncommitted chunk only when it is still the exact bytes this writer published."""
        if not re.fullmatch(r"[0-9a-f-]{36}", tenant_id) or not re.fullmatch(r"[0-9a-f-]{36}", upload_id):
            return
        target = self._stage / tenant_id / upload_id / f"{index:05d}.part"
        try:
            plain = self._unseal(target.read_bytes(), aad=self._chunk_aad(tenant_id, upload_id, index))
            if hashlib.sha256(plain).hexdigest() != expected_sha256:
                return
            target.unlink(missing_ok=True)
        except (OSError, MmiError):
            return

    def finalize(
        self,
        tenant_id: str,
        upload_id: str,
        artifact_id: str,
        *,
        expected_sha256: str,
        expected_bytes: int,
        chunk_count: int,
    ) -> StoredBlob:
        if expected_bytes < 1 or expected_bytes > self.max_file_bytes:
            raise MmiError("MAX_INPUT", "artifact size out of range")
        chunk_dir = self._tenant_dir(self._stage, tenant_id) / upload_id
        if not chunk_dir.is_dir():
            raise MmiError("MAX_INPUT", "no uploaded chunks")
        final_tmp = self.root / f".final-{artifact_id}.tmp"
        h = hashlib.sha256()
        total = 0
        try:
            if self._keys is not None:
                plain_parts: list[bytes] = []
                for index in range(chunk_count):
                    part = chunk_dir / f"{index:05d}.part"
                    if not part.is_file():
                        raise MmiError("MAX_INPUT", "missing upload chunk")
                    block = self._unseal(part.read_bytes(), aad=self._chunk_aad(tenant_id, upload_id, index))
                    total += len(block)
                    if total > expected_bytes or total > self.max_file_bytes:
                        raise MmiError("MAX_INPUT", "upload exceeds declared size")
                    h.update(block)
                    plain_parts.append(block)
                if total != expected_bytes:
                    raise MmiError("MAX_INPUT", "upload length mismatch")
                digest = h.hexdigest()
                if digest != expected_sha256:
                    raise MmiError("SOURCE_MISMATCH", "upload digest mismatch")
                sealed = self._seal(b"".join(plain_parts), aad=self._blob_aad(tenant_id, artifact_id, digest))
                with final_tmp.open("wb") as out:
                    out.write(sealed)
                    out.flush()
                    os.fsync(out.fileno())
            else:
                with final_tmp.open("wb") as out:
                    for index in range(chunk_count):
                        part = chunk_dir / f"{index:05d}.part"
                        if not part.is_file():
                            raise MmiError("MAX_INPUT", "missing upload chunk")
                        with part.open("rb") as src:
                            while True:
                                block = src.read(_COPY)
                                if not block:
                                    break
                                total += len(block)
                                if total > expected_bytes or total > self.max_file_bytes:
                                    raise MmiError("MAX_INPUT", "upload exceeds declared size")
                                h.update(block)
                                out.write(block)
                    out.flush()
                    os.fsync(out.fileno())
                if total != expected_bytes:
                    raise MmiError("MAX_INPUT", "upload length mismatch")
                digest = h.hexdigest()
                if digest != expected_sha256:
                    raise MmiError("SOURCE_MISMATCH", "upload digest mismatch")
            dest_dir = self._tenant_dir(self._blobs, tenant_id)
            dest = dest_dir / f"{artifact_id}.bin"
            os.replace(final_tmp, dest)
            self._chmod(dest, 0o600)
            key = f"{tenant_id}/{artifact_id}.bin"
            if not _KEY.fullmatch(key):
                raise MmiError("POLICY_DENIED", "invalid storage key")
            return StoredBlob(key, digest, total)
        finally:
            if final_tmp.exists():
                final_tmp.unlink(missing_ok=True)

    def _resolve(self, storage_key: str) -> Path:
        if not _KEY.fullmatch(storage_key):
            raise MmiError("POLICY_DENIED", "invalid storage key")
        tenant, name = storage_key.split("/", 1)
        path = (self._blobs / tenant / name).resolve()
        root = (self._blobs / tenant).resolve()
        if path.parent != root or not path.is_file():
            raise MmiError("QUARANTINED", "artifact is not available")
        return path

    def read(self, storage_key: str, expected_sha256: str, expected_bytes: int) -> bytes:
        path = self._resolve(storage_key)
        raw = path.read_bytes()
        if self._keys is not None:
            tenant, fname = storage_key.split("/", 1)
            artifact_id = fname[:-4]
            data = self._unseal(raw, aad=self._blob_aad(tenant, artifact_id, expected_sha256))
        else:
            data = raw
        if len(data) != expected_bytes or len(data) > self.max_file_bytes:
            raise MmiError("SOURCE_MISMATCH", "artifact length changed")
        if hashlib.sha256(data).hexdigest() != expected_sha256:
            raise MmiError("SOURCE_MISMATCH", "artifact digest changed")
        return data

    def delete(self, storage_key: str) -> None:
        try:
            path = self._resolve(storage_key)
        except MmiError:
            return
        path.unlink(missing_ok=True)
        if path.exists():
            raise MmiError("STORAGE_DELETE_FAILED", "failed to remove artifact blob")

    def cleanup_upload(self, tenant_id: str, upload_id: str) -> None:
        """Remove staging after the metadata transaction committed."""
        if not re.fullmatch(r"[0-9a-f-]{36}", upload_id):
            return
        target = self._stage / tenant_id / upload_id
        shutil.rmtree(target, ignore_errors=False) if target.exists() else None

    def abort_upload(self, tenant_id: str, upload_id: str) -> None:
        self.cleanup_upload(tenant_id, upload_id)

    def gc_stale_staging(
        self,
        *,
        max_age_seconds: int = 3600,
        expired_pairs: set[tuple[str, str]] | None = None,
    ) -> int:
        """Remove strictly DB-confirmed abandoned staging directories; never wipe active tenant uploads by mtime."""
        if expired_pairs is None:
            return 0
        removed = 0
        for tenant_id, upload_id in expired_pairs:
            if not re.fullmatch(r"[0-9a-f-]{36}", upload_id):
                continue
            upload_dir = self._stage / tenant_id / upload_id
            if not upload_dir.is_dir():
                continue
            try:
                if upload_dir.stat().st_mtime <= (time.time() - max(0, max_age_seconds)):
                    shutil.rmtree(upload_dir)
                    if not upload_dir.exists():
                        removed += 1
            except OSError:
                continue
        return removed

    def rotate_blob_key(self, storage_key: str, expected_sha256: str, expected_bytes: int) -> str | None:
        """Re-encrypt an existing blob under active_key_id after verifying its tag and SHA-256."""
        if self._keys is None or self._active_key_id is None:
            return None
        path = self._resolve(storage_key)
        plain = self.read(storage_key, expected_sha256, expected_bytes)
        tenant, fname = storage_key.split("/", 1)
        artifact_id = fname[:-4]
        sealed = self._seal(plain, aad=self._blob_aad(tenant, artifact_id, expected_sha256))
        tmp = path.parent / f".rotate-{artifact_id}.{uuid4().hex}.tmp"
        try:
            with tmp.open("wb") as fh:
                fh.write(sealed)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            self._chmod(path, 0o600)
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
        """Remove unreferenced quarantine blobs only after DB verification and grace window."""
        cutoff = time.time() - max(0, grace_seconds)
        skip_tenants = active_tenant_ids or set()
        removed = 0
        for tenant_dir in self._blobs.iterdir():
            if not tenant_dir.is_dir():
                continue
            tenant_id = tenant_dir.name
            if tenant_id in skip_tenants or not re.fullmatch(r"[0-9a-f-]{36}", tenant_id):
                continue
            for blob_path in tenant_dir.iterdir():
                if not blob_path.is_file() or blob_path.is_symlink() or not blob_path.name.endswith(".bin"):
                    continue
                storage_key = f"{tenant_id}/{blob_path.name}"
                if not _KEY.fullmatch(storage_key) or storage_key in referenced_storage_keys:
                    continue
                try:
                    if blob_path.stat().st_mtime <= cutoff:
                        blob_path.unlink(missing_ok=True)
                        if not blob_path.exists():
                            removed += 1
                except OSError:
                    continue
        return removed
