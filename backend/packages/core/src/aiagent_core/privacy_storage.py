"""Canonical Shared Storage Root Resolver & Expired DSAR Artifact GC (CAMP-K R17-02).

Ensures `api` and `runtime` (worker) processes resolve the exact same persistent shared
storage directory for DSAR export artifacts and privacy blobs, fail closed in production
when storage is unset or points to ephemeral container-local `/tmp`, and safely garbage-
collect expired DSAR export artifacts with strict path-traversal containment checks.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from . import config
from .db import Database

CANONICAL_PRIVACY_STORAGE_ENV_VARS: tuple[str, ...] = (
    "AIAGENT_PRIVACY_STORAGE_DIR",
    "AIAGENT_MULTIMODAL_BLOB_DIR",
    "AIAGENT_BLOB_DIR",
    "AIAGENT_PRIVACY_BLOB_ROOT",
    "AIAGENT_MMI_BLOB_ROOT",
)

DEFAULT_COMPOSE_PRIVACY_STORAGE_DIR = "/var/lib/aiagent/privacy-storage"
EXPORT_SUBDIR_NAME = "_privacy_exports"


class PrivacyStorageUnconfiguredError(config.ConfigError):
    """Raised when production privacy shared storage is unset or points to ephemeral temp space."""


def _ensure_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _ephemeral_temp_roots() -> tuple[Path, ...]:
    candidates = [
        Path("/tmp"),  # noqa: S108
        Path("/var/tmp"),  # noqa: S108
        Path("/dev/shm"),  # noqa: S108
        Path(tempfile.gettempdir()),
    ]
    roots: list[Path] = []
    seen: set[str] = set()
    for cand in candidates:
        for variant in (Path(os.path.abspath(str(cand))), cand.resolve()):
            key = str(variant)
            if key not in seen:
                seen.add(key)
                roots.append(variant)
    return tuple(roots)


def is_ephemeral_temp_path(path: Path | str) -> bool:
    """Return True if `path` is equal to or nested inside an ephemeral temp directory (`/tmp`, etc.)."""
    raw = Path(path).expanduser()
    lexical = Path(os.path.abspath(str(raw)))
    resolved = raw.resolve()
    for root in _ephemeral_temp_roots():
        for candidate in (lexical, resolved):
            if candidate == root:
                return True
            try:
                candidate.relative_to(root)
                return True
            except ValueError:
                continue
    return False


def resolve_privacy_storage_root(
    env: Mapping[str, str] | None = None,
    *,
    profile: str | None = None,
    fallback_blob_root: Path | str | None = None,
    strict: bool = False,
) -> Path | None:
    """Resolve the canonical persistent shared privacy/blob storage root.

    Precedence:
      1. `AIAGENT_PRIVACY_STORAGE_DIR`
      2. `AIAGENT_MULTIMODAL_BLOB_DIR`
      3. `AIAGENT_BLOB_DIR`
      4. `AIAGENT_PRIVACY_BLOB_ROOT` (legacy compatibility)
      5. `AIAGENT_MMI_BLOB_ROOT` (legacy compatibility)
      6. `fallback_blob_root`

    Fail-closed production invariant:
      In `production` profile, this function NEVER falls back to container-local `/tmp` or
      `tempfile.gettempdir()`. If the resolved directory is unset or points inside an ephemeral
      temp directory, it returns `None` (or raises `PrivacyStorageUnconfiguredError` when
      `strict=True`).
    """
    e = env if env is not None else os.environ
    eff_profile = (profile if profile is not None else config.profile(e)).strip().lower()

    selected_raw: str | None = None
    selected_source: str | None = None
    for var_name in CANONICAL_PRIVACY_STORAGE_ENV_VARS:
        val = str(e.get(var_name, "") or "").strip()
        if val:
            selected_raw = val
            selected_source = var_name
            break

    if selected_raw is None and fallback_blob_root is not None:
        fb_str = str(fallback_blob_root).strip()
        if fb_str:
            selected_raw = fb_str
            selected_source = "fallback_blob_root"

    if selected_raw is None:
        if eff_profile == "production" and strict:
            raise PrivacyStorageUnconfiguredError(
                "Privacy shared storage directory is not configured in production; "
                "set AIAGENT_PRIVACY_STORAGE_DIR (or AIAGENT_MULTIMODAL_BLOB_DIR / AIAGENT_BLOB_DIR) "
                "to a persistent shared non-/tmp mount."
            )
        return None

    candidate = Path(selected_raw).expanduser()
    resolved = candidate.resolve()

    if eff_profile == "production" and is_ephemeral_temp_path(candidate):
        if strict:
            raise PrivacyStorageUnconfiguredError(
                f"Privacy shared storage ({selected_source}={selected_raw!r}) points to ephemeral "
                "temporary storage, which is prohibited in production."
            )
        return None

    return resolved


def require_privacy_storage_root(
    env: Mapping[str, str] | None = None,
    *,
    profile: str | None = None,
    fallback_blob_root: Path | str | None = None,
) -> Path:
    """Resolve the canonical privacy storage root and raise `PrivacyStorageUnconfiguredError` if missing/invalid."""
    resolved = resolve_privacy_storage_root(
        env=env,
        profile=profile,
        fallback_blob_root=fallback_blob_root,
        strict=True,
    )
    if resolved is None:
        raise PrivacyStorageUnconfiguredError(
            "Privacy shared storage directory is not configured; "
            "set AIAGENT_PRIVACY_STORAGE_DIR (or AIAGENT_MULTIMODAL_BLOB_DIR / AIAGENT_BLOB_DIR)."
        )
    return resolved


def _is_valid_uuid(raw: str) -> bool:
    try:
        uuid.UUID(raw)
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def _discover_tenant_ids(db: Database, export_root: Path) -> list[str]:
    tenants: list[str] = []
    seen: set[str] = set()

    if export_root.is_dir():
        with contextlib.suppress(OSError):
            for entry in sorted(export_root.iterdir(), key=lambda p: p.name):
                if entry.is_dir() and _is_valid_uuid(entry.name):
                    tid = str(uuid.UUID(entry.name))
                    if tid not in seen:
                        seen.add(tid)
                        tenants.append(tid)

    with contextlib.suppress(Exception), db.conn() as conn:
        rows = conn.execute("SELECT id::text AS tenant_id FROM agent.tenants ORDER BY id ASC").fetchall()
        for row in rows:
            tid_raw = str(row.get("tenant_id") or "").strip()
            if _is_valid_uuid(tid_raw):
                tid = str(uuid.UUID(tid_raw))
                if tid not in seen:
                    seen.add(tid)
                    tenants.append(tid)

    return tenants


def _is_contained_regular_artifact(raw_path: Path, *, export_root: Path, tenant_dir: Path) -> Path | None:
    """Verify `raw_path` is strictly contained within `export_root / tenant_id` without symlink escape."""
    if raw_path.is_symlink():
        return None
    try:
        resolved = raw_path.resolve()
        resolved.relative_to(export_root)
        resolved.relative_to(tenant_dir)
    except (OSError, ValueError):
        return None
    if resolved in {export_root, tenant_dir}:
        return None
    return resolved


def gc_expired_privacy_exports(
    db: Database,
    storage_root: Path | str | None,
    *,
    now: datetime | None = None,
    max_jobs_per_tenant: int = 200,
) -> dict[str, int]:
    """Safely garbage-collect expired DSAR export artifacts under `storage_root`.

    - Scans tenant-scoped expired `dsar_export` jobs (`artifact_expires_at <= now`,
      `artifact_path IS NOT NULL`) inside FORCE-RLS tenant transactions.
    - Enforces strict path-traversal containment under `<storage_root>/_privacy_exports/<tenant_id>/`
      and rejects symlinks or paths outside the export root.
    - Unlinks expired artifact files cleanly and records GC metadata on `agent.privacy_jobs`
      while preserving `status = 'completed'` and `artifact_expires_at` so subsequent downloads
      continue returning HTTP 410 `DSAR_ARTIFACT_EXPIRED`.
    - Never deletes active/unexpired artifacts.
    """
    stats: dict[str, int] = {
        "tenantsScanned": 0,
        "expiredJobsFound": 0,
        "filesDeleted": 0,
        "alreadyMissing": 0,
        "jobsUpdated": 0,
        "rejectedTraversal": 0,
        "errors": 0,
    }
    if storage_root is None:
        return stats

    effective_now = _ensure_utc(now)
    export_root = (Path(storage_root).expanduser().resolve() / EXPORT_SUBDIR_NAME).resolve()
    tenant_ids = _discover_tenant_ids(db, export_root)
    limit = max(1, min(int(max_jobs_per_tenant), 1000))

    for tid in tenant_ids:
        stats["tenantsScanned"] += 1
        tenant_dir = (export_root / tid).resolve()
        try:
            with db.tx(tenant=tid) as conn:
                rows = conn.execute(
                    """
                    SELECT id::text AS job_id,
                           artifact_path,
                           artifact_expires_at
                    FROM agent.privacy_jobs
                    WHERE tenant_id = %s::uuid
                      AND kind = 'dsar_export'
                      AND artifact_expires_at IS NOT NULL
                      AND artifact_expires_at <= %s
                      AND artifact_path IS NOT NULL
                    ORDER BY artifact_expires_at ASC
                    LIMIT %s
                    FOR UPDATE SKIP LOCKED
                    """,
                    (tid, effective_now, limit),
                ).fetchall()

                for row in rows:
                    stats["expiredJobsFound"] += 1
                    job_id = str(row["job_id"])
                    raw_path_str = str(row.get("artifact_path") or "").strip()
                    if not raw_path_str:
                        continue

                    raw_path = Path(raw_path_str)
                    safe_path = _is_contained_regular_artifact(
                        raw_path,
                        export_root=export_root,
                        tenant_dir=tenant_dir,
                    )
                    if safe_path is None:
                        stats["rejectedTraversal"] += 1
                        gc_meta = {
                            "artifactGcRejectedTraversalAt": effective_now.isoformat(),
                            "artifactGcRemovedFile": False,
                        }
                        conn.execute(
                            """
                            UPDATE agent.privacy_jobs
                            SET artifact_path = NULL,
                                receipt_json = COALESCE(receipt_json, '{}'::jsonb) || %s::jsonb
                            WHERE tenant_id = %s::uuid AND id = %s::uuid
                            """,
                            (json.dumps(gc_meta), tid, job_id),
                        )
                        stats["jobsUpdated"] += 1
                        continue

                    removed_file = False
                    if safe_path.exists() and safe_path.is_file():
                        safe_path.unlink(missing_ok=True)
                        removed_file = True
                        stats["filesDeleted"] += 1
                    else:
                        stats["alreadyMissing"] += 1

                    gc_meta = {
                        "artifactGarbageCollectedAt": effective_now.isoformat(),
                        "artifactGcRemovedFile": removed_file,
                    }
                    conn.execute(
                        """
                        UPDATE agent.privacy_jobs
                        SET artifact_path = NULL,
                            receipt_json = COALESCE(receipt_json, '{}'::jsonb) || %s::jsonb
                        WHERE tenant_id = %s::uuid AND id = %s::uuid
                        """,
                        (json.dumps(gc_meta), tid, job_id),
                    )
                    stats["jobsUpdated"] += 1
        except Exception:
            stats["errors"] += 1

    return stats
