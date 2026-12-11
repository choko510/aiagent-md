"""X-P03: Trusted Admin Permission Authority for unofficial X providers.

Separates server-side administrator-attested written permission (`XPermissionRecord`)
from per-user consent booleans. Unofficial X providers (`twifork`, `twscrape`) MUST
NEVER execute or begin browser handoff on the strength of a caller-supplied
`written_permission_attested` boolean alone when a `XPermissionAuthority` is active.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Protocol

from aiagent_domain import uuid7
from aiagent_domain.canonical import sha256_hex
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from aiagent_connectors.x_v2.contracts import (
    XErrorCode,
    XProviderError,
    XProviderId,
    parse_utc_iso,
)

DEFAULT_ALLOWED_X_HOSTS: tuple[str, ...] = (
    "x.com",
    "api.x.com",
    "twitter.com",
    "api.twitter.com",
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _manifest_provider_key(provider_id: XProviderId) -> str:
    return f"x_perm_{provider_id}"


class XPermissionRecord(BaseModel):
    """Immutable server-side admin-issued written permission record for X access."""

    model_config = ConfigDict(frozen=True)

    permission_id: str
    tenant_id: str
    owner_id: str
    workspace_id: str = "default"
    provider_id: XProviderId
    allowed_hosts: tuple[str, ...] = Field(default=DEFAULT_ALLOWED_X_HOSTS)
    purpose: str
    read_allowed: bool = True
    write_allowed: bool = False
    evidence_ref: str
    reviewed_by: str
    reviewed_at: str
    expires_at: str
    revoked_at: str | None = None
    policy_revision: int = Field(default=1, ge=1)


def verify_tenant_admin(db: Any, tenant_id: str, user_id: str) -> bool:
    """Return True iff `user_id` holds an active `role_code='admin'` membership in `tenant_id`."""
    if not tenant_id or not user_id:
        return False
    with db.tx(tenant=tenant_id) as c:
        row = c.execute(
            "SELECT 1 FROM agent.tenant_memberships m"
            " JOIN agent.tenants t ON t.id = m.tenant_id"
            " JOIN agent.users u ON u.id = m.user_id"
            " WHERE m.tenant_id = %s AND m.user_id = %s"
            " AND m.role_code = 'admin'"
            " AND m.disabled_at IS NULL AND t.disabled_at IS NULL AND u.disabled_at IS NULL",
            (tenant_id, user_id),
        ).fetchone()
    return row is not None


class XPermissionStore(Protocol):
    """Persistence port for admin-issued `XPermissionRecord` objects."""

    def save_permission(self, record: XPermissionRecord) -> XPermissionRecord: ...

    def get_permission(
        self,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        provider_id: XProviderId,
    ) -> XPermissionRecord | None: ...

    def revoke_permission(
        self,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        provider_id: XProviderId,
        *,
        revoked_at: str,
        revoked_by: str,
    ) -> XPermissionRecord | None: ...


class InMemoryXPermissionStore:
    """Thread-safe in-memory `XPermissionStore` for unit tests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[tuple[str, str, str, XProviderId], XPermissionRecord] = {}

    def save_permission(self, record: XPermissionRecord) -> XPermissionRecord:
        key = (record.tenant_id, record.owner_id, record.workspace_id, record.provider_id)
        with self._lock:
            self._records[key] = record
        return record

    def get_permission(
        self,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        provider_id: XProviderId,
    ) -> XPermissionRecord | None:
        key = (tenant_id, owner_id, workspace_id, provider_id)
        with self._lock:
            return self._records.get(key)

    def revoke_permission(
        self,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        provider_id: XProviderId,
        *,
        revoked_at: str,
        revoked_by: str,
    ) -> XPermissionRecord | None:
        del revoked_by
        key = (tenant_id, owner_id, workspace_id, provider_id)
        with self._lock:
            existing = self._records.get(key)
            if existing is None:
                return None
            revoked = existing.model_copy(update={"revoked_at": revoked_at})
            self._records[key] = revoked
            return revoked


def acquire_permission_xact_lock(
    cursor: Any,
    tenant_id: str,
    owner_id: str,
    workspace_id: str,
    provider_id: str,
) -> None:
    """Serialize permission mutations and atomic auth commits per (tenant, owner, workspace, provider) (R19-F04)."""
    if "psycopg" not in type(cursor).__module__ and not hasattr(cursor, "pgconn"):
        return
    lock_key = f"x_perm:{tenant_id}:{owner_id}:{workspace_id}:{provider_id}"
    cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_key,))


class PostgresXPermissionStore:
    """PostgreSQL-backed `XPermissionStore` using `agent.connector_manifests`."""

    def __init__(self, db: Any) -> None:
        self._db = db

    def save_permission(self, record: XPermissionRecord) -> XPermissionRecord:
        manifest_provider_id = _manifest_provider_key(record.provider_id)
        stage = "revoked" if record.revoked_at is not None else "published"
        with self._db.tx(tenant=record.tenant_id) as c:
            acquire_permission_xact_lock(c, record.tenant_id, record.owner_id, record.workspace_id, record.provider_id)
            # B-P2-1: Compute strictly monotonic activation_revision inside the advisory-locked transaction.
            max_row = c.execute(
                "SELECT COALESCE(MAX(activation_revision), 0) AS max_rev"
                " FROM agent.connector_manifests"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id=%s",
                (record.tenant_id, record.owner_id, record.workspace_id, manifest_provider_id),
            ).fetchone()
            max_rev = int(max_row["max_rev"]) if max_row is not None else 0
            eff_rev = max(record.policy_revision, max_rev + 1)
            eff_record = (
                record.model_copy(update={"policy_revision": eff_rev}) if eff_rev != record.policy_revision else record
            )
            version = f"1.0.{eff_record.policy_revision}"
            manifest_json: dict[str, Any] = {"x_permission_record": eff_record.model_dump(mode="json")}
            digest = sha256_hex(manifest_json)
            c.execute(
                "INSERT INTO agent.connector_manifests("
                " tenant_id, id, owner_user_id, workspace_id, provider_id, version,"
                " manifest_digest, manifest_json, stage, activation_revision, revocation_epoch,"
                " tos_approved, compliance_expires_at, reviewed_by, reviewed_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT (tenant_id, owner_user_id, workspace_id, provider_id, version) DO UPDATE SET"
                " manifest_digest=EXCLUDED.manifest_digest,"
                " manifest_json=EXCLUDED.manifest_json,"
                " stage=EXCLUDED.stage,"
                " activation_revision=EXCLUDED.activation_revision,"
                " revocation_epoch=EXCLUDED.revocation_epoch,"
                " tos_approved=EXCLUDED.tos_approved,"
                " compliance_expires_at=EXCLUDED.compliance_expires_at,"
                " reviewed_by=EXCLUDED.reviewed_by,"
                " reviewed_at=EXCLUDED.reviewed_at,"
                " updated_at=clock_timestamp()",
                (
                    eff_record.tenant_id,
                    eff_record.permission_id,
                    eff_record.owner_id,
                    eff_record.workspace_id,
                    manifest_provider_id,
                    version,
                    digest,
                    Jsonb(manifest_json),
                    stage,
                    eff_record.policy_revision,
                    1 if eff_record.revoked_at is not None else 0,
                    True,
                    eff_record.expires_at,
                    eff_record.reviewed_by,
                    eff_record.reviewed_at,
                ),
            )
        return eff_record

    def get_permission(
        self,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        provider_id: XProviderId,
    ) -> XPermissionRecord | None:
        manifest_provider_id = _manifest_provider_key(provider_id)
        with self._db.tx(tenant=tenant_id) as c:
            row = c.execute(
                "SELECT stage, manifest_json, compliance_expires_at"
                " FROM agent.connector_manifests"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id=%s"
                " ORDER BY activation_revision DESC, created_at DESC LIMIT 1",
                (tenant_id, owner_id, workspace_id, manifest_provider_id),
            ).fetchone()
        if row is None:
            return None
        mj = row.get("manifest_json")
        if not isinstance(mj, dict) or not isinstance(mj.get("x_permission_record"), dict):
            return None
        rec = XPermissionRecord.model_validate(mj["x_permission_record"])
        if str(row.get("stage") or "") == "revoked" and rec.revoked_at is None:
            return rec.model_copy(update={"revoked_at": _iso_utc(_utc_now())})
        return rec

    def revoke_permission(
        self,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        provider_id: XProviderId,
        *,
        revoked_at: str,
        revoked_by: str,
    ) -> XPermissionRecord | None:
        manifest_provider_id = _manifest_provider_key(provider_id)
        with self._db.tx(tenant=tenant_id) as c:
            acquire_permission_xact_lock(c, tenant_id, owner_id, workspace_id, provider_id)
            # B-P1-3: Read & lock the latest row INSIDE the advisory-locked transaction to eliminate TOCTOU.
            row = c.execute(
                "SELECT id, version, stage, manifest_json"
                " FROM agent.connector_manifests"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id=%s"
                " ORDER BY activation_revision DESC, created_at DESC LIMIT 1"
                " FOR UPDATE",
                (tenant_id, owner_id, workspace_id, manifest_provider_id),
            ).fetchone()
            if row is None:
                return None
            mj = row.get("manifest_json")
            if not isinstance(mj, dict) or not isinstance(mj.get("x_permission_record"), dict):
                return None
            existing = XPermissionRecord.model_validate(mj["x_permission_record"])
            revoked = existing.model_copy(update={"revoked_at": revoked_at})
            manifest_json: dict[str, Any] = {
                "x_permission_record": revoked.model_dump(mode="json"),
                "revoked_by": revoked_by,
            }
            digest = sha256_hex(manifest_json)
            c.execute(
                "UPDATE agent.connector_manifests"
                " SET stage='revoked', revocation_epoch=revocation_epoch+1,"
                " manifest_digest=%s, manifest_json=%s, updated_at=clock_timestamp()"
                " WHERE tenant_id=%s AND id=%s",
                (digest, Jsonb(manifest_json), tenant_id, row["id"]),
            )
        return revoked


class XPermissionAuthority:
    """Server-side authority verifying admin-issued written permission for X providers."""

    def __init__(
        self,
        store: XPermissionStore,
        *,
        admin_verifier: Callable[[str, str], bool] | None = None,
        db: Any = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._store = store
        if admin_verifier is not None:
            self._admin_verifier = admin_verifier
        elif db is not None:
            self._admin_verifier = lambda tid, uid: verify_tenant_admin(db, tid, uid)
        else:
            # Fail closed unless an explicit admin verifier or DB is wired.
            self._admin_verifier = lambda _tid, _uid: False
        self._clock = clock

    @property
    def store(self) -> XPermissionStore:
        return self._store

    def _require_admin(self, tenant_id: str, actor_user_id: str, provider_id: XProviderId) -> None:
        if not self._admin_verifier(tenant_id, actor_user_id):
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                "Verified tenant admin role is required to manage X written permission records",
                provider_id=provider_id,
            )

    def issue_permission(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        provider_id: XProviderId,
        purpose: str,
        evidence_ref: str,
        reviewed_by: str,
        expires_at: str,
        workspace_id: str = "default",
        allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_X_HOSTS,
        read_allowed: bool = True,
        write_allowed: bool = False,
        policy_revision: int | None = None,
    ) -> XPermissionRecord:
        """Issue and persist an admin-reviewed `XPermissionRecord`."""
        self._require_admin(tenant_id, reviewed_by, provider_id)
        if not evidence_ref.strip():
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                "evidence_ref is required to issue an XPermissionRecord",
                provider_id=provider_id,
            )
        if not purpose.strip():
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                "purpose is required to issue an XPermissionRecord",
                provider_id=provider_id,
            )
        now = self._clock()
        exp_dt = parse_utc_iso(expires_at)
        if exp_dt is None or exp_dt <= now:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                "XPermissionRecord expires_at must be a valid future UTC timestamp",
                provider_id=provider_id,
            )

        existing = self._store.get_permission(tenant_id, owner_id, workspace_id, provider_id)
        next_rev = (
            policy_revision if policy_revision is not None else ((existing.policy_revision + 1) if existing else 1)
        )
        norm_hosts = tuple(h.strip().lower() for h in allowed_hosts if isinstance(h, str) and h.strip())
        if not norm_hosts or any(any(ch in h for ch in ("/", ":", " ", "@", "*", "?", "#")) for h in norm_hosts):
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                "XPermissionRecord allowed_hosts must contain at least one valid hostname",
                provider_id=provider_id,
            )
        record = XPermissionRecord(
            permission_id=str(uuid7()),
            tenant_id=tenant_id,
            owner_id=owner_id,
            workspace_id=workspace_id,
            provider_id=provider_id,
            allowed_hosts=norm_hosts,
            purpose=purpose.strip(),
            read_allowed=read_allowed,
            write_allowed=write_allowed,
            evidence_ref=evidence_ref.strip(),
            reviewed_by=reviewed_by.strip(),
            reviewed_at=_iso_utc(now),
            expires_at=_iso_utc(exp_dt),
            revoked_at=None,
            policy_revision=next_rev,
        )
        return self._store.save_permission(record)

    def revoke_permission(
        self,
        tenant_id: str,
        owner_id: str,
        provider_id: XProviderId,
        *,
        revoked_by: str,
        workspace_id: str = "default",
    ) -> XPermissionRecord | None:
        """Revoke an existing `XPermissionRecord` (requires verified tenant admin)."""
        self._require_admin(tenant_id, revoked_by, provider_id)
        return self._store.revoke_permission(
            tenant_id,
            owner_id,
            workspace_id,
            provider_id,
            revoked_at=_iso_utc(self._clock()),
            revoked_by=revoked_by,
        )

    def assert_permitted(
        self,
        tenant_id: str,
        owner_id: str,
        provider_id: XProviderId,
        *,
        purpose: str,
        workspace_id: str = "default",
        require_write: bool = False,
        expected_policy_revision: int | None = None,
        host: str | None = None,
    ) -> XPermissionRecord:
        """Fail-closed check requiring a valid, unexpired, unrevoked admin `XPermissionRecord`."""
        record = self._store.get_permission(tenant_id, owner_id, workspace_id, provider_id)
        if record is None:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"No admin-issued XPermissionRecord found for provider={provider_id}",
                provider_id=provider_id,
            )
        if (
            record.tenant_id != tenant_id
            or record.owner_id != owner_id
            or record.workspace_id != workspace_id
            or record.provider_id != provider_id
        ):
            raise XProviderError(
                XErrorCode.TENANT_ISOLATION_VIOLATION,
                "XPermissionRecord scope mismatch",
                provider_id=provider_id,
            )
        if record.revoked_at is not None:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"XPermissionRecord {record.permission_id} has been revoked",
                provider_id=provider_id,
            )
        now = self._clock()
        exp_dt = parse_utc_iso(record.expires_at)
        if exp_dt is None or exp_dt <= now:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"XPermissionRecord {record.permission_id} has expired",
                provider_id=provider_id,
            )
        if not record.read_allowed:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"XPermissionRecord {record.permission_id} does not permit read access",
                provider_id=provider_id,
            )
        if require_write and not record.write_allowed:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"XPermissionRecord {record.permission_id} does not permit write access",
                provider_id=provider_id,
            )
        if record.purpose not in {"*", purpose}:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"XPermissionRecord purpose mismatch (allowed={record.purpose!r}, requested={purpose!r})",
                provider_id=provider_id,
            )
        if expected_policy_revision is not None and record.policy_revision != expected_policy_revision:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"XPermissionRecord policy_revision mismatch "
                f"(current={record.policy_revision}, expected={expected_policy_revision})",
                provider_id=provider_id,
            )
        if host is not None:
            norm_req_host = host.strip().lower()
            allowed_set = {h.strip().lower() for h in record.allowed_hosts if isinstance(h, str) and h.strip()}
            if not allowed_set or not norm_req_host or norm_req_host not in allowed_set:
                raise XProviderError(
                    XErrorCode.SENTINEL_DENIED,
                    f"Host {host!r} is not permitted by XPermissionRecord {record.permission_id} allowed_hosts",
                    provider_id=provider_id,
                )
        return record
