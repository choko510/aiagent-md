"""PostgreSQL store for Skill lifecycle. RLS is set by Database.tx(tenant) on every access."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import psycopg
from aiagent_core.db import Database, Row
from aiagent_domain.ids import utc_instant

from .contracts import (
    DependencyPin,
    DesiredState,
    InstallationState,
    OperationReceipt,
    ReleaseState,
    RunSkillPin,
    ScanResult,
    SkillApproval,
    SkillInstallation,
    SkillRelease,
    TrustLevel,
)
from .errors import (
    ApprovalInvalid,
    IdempotencyKeyReused,
    InstallationConflict,
    LifecycleConflict,
    SkillNotFound,
    StaleRevision,
)
from .manifest import manifest_from_wire
from .scanner import restore_scan


def run_is_owned(
    db: Database,
    tenant_id: str,
    run_id: str,
    owner_user_id: str,
    *,
    workspace_id: str | None = None,
    task_id: str | None = None,
    worker_ref: str | None = None,
    lease_epoch: int | None = None,
    goal_revision: int | None = None,
    restore_incarnation: int | None = None,
    for_update: bool = False,
) -> bool:
    """A pin may only be created or read for an active, owned, fenced Run in an enabled tenant/user/workspace scope."""
    clauses = [
        "r.tenant_id=%s",
        "r.id=%s",
        "t.owner_user_id=%s",
        "r.status_code NOT IN ('SUCCEEDED','PARTIAL','FAILED','CANCELLED','CANCELLING','EXPIRED','BUDGET_EXHAUSTED','PAUSED')",
        "NOT r.cancel_requested",
        "NOT r.pause_requested",
        "(r.lease_expires_at IS NULL OR r.lease_expires_at > clock_timestamp())",
    ]
    params: list[Any] = [tenant_id, run_id, owner_user_id]
    if workspace_id is not None:
        clauses.append("t.workspace_id=%s")
        params.append(workspace_id)
    if task_id is not None:
        clauses.append("r.task_id=%s")
        params.append(task_id)
    if worker_ref is not None:
        clauses.append("r.lease_owner_ref=%s")
        params.append(worker_ref)
    if lease_epoch is not None:
        clauses.append("r.lease_epoch=%s")
        clauses.append("r.lease_expires_at > clock_timestamp()")
        params.append(lease_epoch)
    if goal_revision is not None:
        clauses.append("t.goal_revision=%s")
        params.append(goal_revision)
    if restore_incarnation is not None:
        clauses.append("r.restore_incarnation=%s")
        clauses.append(
            "r.restore_incarnation=(SELECT sc.restore_incarnation FROM agent.schema_control sc WHERE sc.singleton)"
        )
        params.append(restore_incarnation)
    lock_sql = " FOR UPDATE OF r" if for_update else ""
    sql = (
        "SELECT 1 FROM agent.runs AS r"
        " JOIN agent.tasks AS t ON t.tenant_id = r.tenant_id AND t.id = r.task_id"
        " JOIN agent.tenants AS ten ON ten.id = r.tenant_id AND ten.disabled_at IS NULL"
        " JOIN agent.tenant_memberships AS mem ON mem.tenant_id = r.tenant_id AND mem.user_id = t.owner_user_id AND mem.disabled_at IS NULL"
        " JOIN agent.users AS usr ON usr.id = mem.user_id AND usr.disabled_at IS NULL"
        " JOIN agent.workspaces AS ws ON ws.tenant_id = r.tenant_id AND ws.owner_user_id = mem.user_id AND ws.id = t.workspace_id AND ws.disabled_at IS NULL"
        f" WHERE {' AND '.join(clauses)}{lock_sql}"
    )
    active = _ACTIVE_CONNECTION.get()
    context = _reuse_active(active[1]) if active is not None and active[0] == tenant_id else db.tx(tenant_id)
    with context as conn:
        row = conn.execute(sql, tuple(params)).fetchone()
    return row is not None


@contextmanager
def _reuse_active(conn: psycopg.Connection[Any]) -> Iterator[psycopg.Connection[Any]]:
    """Reuse the transaction-owned connection so a pool of one cannot deadlock on itself."""
    yield conn


_ACTIVE_CONNECTION: ContextVar[tuple[str, psycopg.Connection[Any]] | None] = ContextVar(
    "skill_active_connection", default=None
)


def _instant(value: Any) -> str | None:
    if value is None:
        return None
    return utc_instant(value)


class PostgresSkillStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    @contextmanager
    def atomic(self, tenant_id: str) -> Iterator[None]:
        """Run a read-modify-write and its receipt in one transaction, serialized per tenant.

        The advisory lock makes idempotent retries race-safe: the second request waits, then observes the
        committed receipt instead of applying the operation twice.
        """
        active = _ACTIVE_CONNECTION.get()
        if active is not None:
            if active[0] != tenant_id:
                raise LifecycleConflict("nested Skill transaction changed tenant")
            yield
            return
        with self._tx(tenant_id) as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (tenant_id,))
            token = _ACTIVE_CONNECTION.set((tenant_id, conn))
            try:
                yield
            finally:
                _ACTIVE_CONNECTION.reset(token)

    @contextmanager
    def _tx(self, tenant_id: str) -> Iterator[psycopg.Connection[Any]]:
        active = _ACTIVE_CONNECTION.get()
        if active is not None:
            if active[0] != tenant_id:
                raise LifecycleConflict("Skill access crossed tenant boundaries")
            yield active[1]
            return
        with self.db.tx(tenant_id) as conn:
            yield conn

    def put_release(self, release: SkillRelease) -> None:
        if release.tenant_id is None:
            raise LifecycleConflict("release must be tenant-scoped")
        try:
            with self._tx(release.tenant_id) as conn:
                conn.execute(
                    """INSERT INTO agent.skill_releases
                       (id, tenant_id, owner_user_id, skill_name, version, content_digest, state, trust_level,
                        scan_digest, scan, manifest, publisher_id, publisher_handle, publisher_verified, signature_status,
                        source_kind, source_commit_sha, artifact_digest, created_at, validated_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (
                        release.id,
                        release.tenant_id,
                        release.owner_user_id,
                        release.manifest.name,
                        release.manifest.version,
                        release.content_digest,
                        release.state.value,
                        release.trust_level.value,
                        release.scan_digest,
                        json.dumps(release.scan.to_wire()) if release.scan is not None else json.dumps({}),
                        json.dumps(release.manifest.to_wire()),
                        release.manifest.publisher_id,
                        release.manifest.publisher_handle,
                        release.publisher_verified,
                        release.signature_status,
                        release.manifest.source.kind.value,
                        release.source_commit_sha,
                        release.artifact_digest,
                        release.created_at,
                        release.validated_at,
                    ),
                )
        except psycopg.errors.UniqueViolation as exc:
            raise LifecycleConflict("release already exists (immutable identity or digest)") from exc

    def get_release(self, tenant_id: str, release_id: str) -> SkillRelease:
        with self._tx(tenant_id) as conn:
            row = conn.execute(
                "SELECT * FROM agent.skill_releases WHERE tenant_id=%s AND id=%s", (tenant_id, release_id)
            ).fetchone()
        if row is None:
            raise SkillNotFound("release not found")
        return self._release(row)

    def find_release_by_digest(self, tenant_id: str, digest: str) -> SkillRelease | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute(
                "SELECT * FROM agent.skill_releases WHERE tenant_id=%s AND content_digest=%s ORDER BY created_at DESC LIMIT 1",
                (tenant_id, digest),
            ).fetchone()
        return self._release(row) if row is not None else None

    def list_releases(self, tenant_id: str) -> tuple[SkillRelease, ...]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute(
                "SELECT * FROM agent.skill_releases WHERE tenant_id=%s ORDER BY created_at DESC LIMIT 200",
                (tenant_id,),
            ).fetchall()
        return tuple(self._release(row) for row in rows)

    def revoke_release(self, tenant_id: str, release_id: str, now: str) -> None:
        with self._tx(tenant_id) as conn:
            cur = conn.execute(
                "UPDATE agent.skill_releases SET state=%s, revoked_at=COALESCE(revoked_at, %s) WHERE tenant_id=%s AND id=%s",
                (ReleaseState.REVOKED.value, now, tenant_id, release_id),
            )
        if cur.rowcount == 0:
            raise SkillNotFound("release not found")

    def put_installation(self, installation: SkillInstallation) -> None:
        try:
            with self._tx(installation.tenant_id) as conn:
                cur = conn.execute(
                    """INSERT INTO agent.skill_installations
                       (id, tenant_id, owner_user_id, skill_name, release_id, desired, effective, record_version,
                        activation_generation, revocation_epoch, policy_revision, approved_release_digest,
                        created_at, updated_at, revoked_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (tenant_id, id) DO UPDATE SET
                         release_id=EXCLUDED.release_id, desired=EXCLUDED.desired, effective=EXCLUDED.effective,
                         record_version=EXCLUDED.record_version, activation_generation=EXCLUDED.activation_generation,
                         revocation_epoch=EXCLUDED.revocation_epoch,
                         policy_revision=EXCLUDED.policy_revision, approved_release_digest=EXCLUDED.approved_release_digest,
                         updated_at=EXCLUDED.updated_at, revoked_at=EXCLUDED.revoked_at
                       WHERE agent.skill_installations.record_version = EXCLUDED.record_version - 1""",
                    (
                        installation.id,
                        installation.tenant_id,
                        installation.owner_user_id,
                        installation.skill_name,
                        installation.release_id,
                        installation.desired.value,
                        installation.effective.value,
                        installation.record_version,
                        installation.activation_generation,
                        installation.revocation_epoch,
                        installation.policy_revision,
                        installation.approved_release_digest,
                        installation.created_at,
                        installation.updated_at,
                        installation.revoked_at,
                    ),
                )
                if cur.rowcount != 1:
                    raise StaleRevision("installation record version changed concurrently")
        except psycopg.errors.UniqueViolation as exc:
            raise InstallationConflict("Skill is already installed in this owner scope") from exc

    def get_installation(self, tenant_id: str, installation_id: str) -> SkillInstallation:
        with self._tx(tenant_id) as conn:
            row = conn.execute(
                "SELECT * FROM agent.skill_installations WHERE tenant_id=%s AND id=%s", (tenant_id, installation_id)
            ).fetchone()
        if row is None:
            raise SkillNotFound("installation not found")
        return self._installation(row)

    def find_installation_by_name(self, tenant_id: str, owner_user_id: str, name: str) -> SkillInstallation | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute(
                """SELECT * FROM agent.skill_installations
                   WHERE tenant_id=%s AND owner_user_id=%s AND skill_name=%s AND effective<>%s LIMIT 1""",
                (tenant_id, owner_user_id, name, InstallationState.REMOVED.value),
            ).fetchone()
        return self._installation(row) if row is not None else None

    def list_installations(self, tenant_id: str, owner_user_id: str) -> tuple[SkillInstallation, ...]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute(
                "SELECT * FROM agent.skill_installations WHERE tenant_id=%s AND owner_user_id=%s ORDER BY created_at",
                (tenant_id, owner_user_id),
            ).fetchall()
        return tuple(self._installation(row) for row in rows)

    def add_history(self, tenant_id: str, installation_id: str, release_id: str) -> None:
        with self._tx(tenant_id) as conn:
            conn.execute(
                """INSERT INTO agent.skill_installation_history (tenant_id, installation_id, release_id)
                   VALUES (%s,%s,%s) ON CONFLICT DO NOTHING""",
                (tenant_id, installation_id, release_id),
            )

    def list_history(self, tenant_id: str, installation_id: str) -> tuple[str, ...]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute(
                "SELECT release_id FROM agent.skill_installation_history WHERE tenant_id=%s AND installation_id=%s ORDER BY replaced_at",
                (tenant_id, installation_id),
            ).fetchall()
        return tuple(str(row["release_id"]) for row in rows)

    def get_receipt(self, tenant_id: str, actor_user_id: str, request_id: str) -> OperationReceipt | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute(
                "SELECT * FROM agent.skill_receipts WHERE tenant_id=%s AND actor_user_id=%s AND request_id=%s",
                (tenant_id, actor_user_id, request_id),
            ).fetchone()
        return self._receipt(row) if row is not None else None

    def put_receipt(self, receipt: OperationReceipt) -> None:
        with self._tx(receipt.tenant_id) as conn:
            cur = conn.execute(
                """INSERT INTO agent.skill_receipts
                   (id, tenant_id, actor_user_id, request_id, payload_sha256, action, installation_id, release_id, result, created_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)
                   ON CONFLICT (tenant_id, actor_user_id, request_id) DO NOTHING""",
                (
                    receipt.id,
                    receipt.tenant_id,
                    receipt.actor_user_id,
                    receipt.request_id,
                    receipt.payload_sha256,
                    receipt.action,
                    receipt.installation_id,
                    receipt.release_id,
                    json.dumps(receipt.result),
                    receipt.created_at,
                ),
            )
            if cur.rowcount == 0:
                existing = conn.execute(
                    "SELECT payload_sha256, action FROM agent.skill_receipts WHERE tenant_id=%s AND actor_user_id=%s AND request_id=%s",
                    (receipt.tenant_id, receipt.actor_user_id, receipt.request_id),
                ).fetchone()
                if (
                    existing is None
                    or existing["payload_sha256"] != receipt.payload_sha256
                    or existing["action"] != receipt.action
                ):
                    raise IdempotencyKeyReused("Idempotency-Key was reused with a different payload")

    def put_pin(self, pin: RunSkillPin) -> None:
        with self._tx(pin.tenant_id) as conn:
            cur = conn.execute(
                """INSERT INTO agent.skill_run_pins
                   (tenant_id, run_id, installation_id, owner_user_id, release_id, content_digest, activation_generation,
                    revocation_epoch, policy_revision, capability_digest, dependency_digest, dependency_snapshot_digest,
                    dependency_snapshot, skill_surface_digest, created_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s) ON CONFLICT DO NOTHING""",
                (
                    pin.tenant_id,
                    pin.run_id,
                    pin.installation_id,
                    pin.owner_user_id,
                    pin.release_id,
                    pin.content_digest,
                    pin.activation_generation,
                    pin.revocation_epoch,
                    pin.policy_revision,
                    pin.capability_digest,
                    pin.dependency_digest,
                    pin.dependency_snapshot_digest,
                    json.dumps([dependency.to_wire() for dependency in pin.dependencies]),
                    pin.skill_surface_digest,
                    pin.created_at,
                ),
            )
            if cur.rowcount == 0:
                stored = conn.execute(
                    "SELECT * FROM agent.skill_run_pins WHERE tenant_id=%s AND run_id=%s AND installation_id=%s",
                    (pin.tenant_id, pin.run_id, pin.installation_id),
                ).fetchone()
                if stored is None or (
                    str(stored["owner_user_id"]),
                    str(stored["release_id"]),
                    str(stored["content_digest"]),
                    int(stored["activation_generation"]),
                    int(stored["revocation_epoch"]),
                    str(stored["policy_revision"]),
                    str(stored["capability_digest"]),
                    str(stored["dependency_digest"]),
                    str(stored["dependency_snapshot_digest"]),
                    str(stored["skill_surface_digest"]),
                ) != (
                    pin.owner_user_id,
                    pin.release_id,
                    pin.content_digest,
                    pin.activation_generation,
                    pin.revocation_epoch,
                    pin.policy_revision,
                    pin.capability_digest,
                    pin.dependency_digest,
                    pin.dependency_snapshot_digest,
                    pin.skill_surface_digest,
                ):
                    raise LifecycleConflict("run pin is immutable")

    def get_pin(self, tenant_id: str, run_id: str, installation_id: str) -> RunSkillPin | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute(
                "SELECT * FROM agent.skill_run_pins WHERE tenant_id=%s AND run_id=%s AND installation_id=%s",
                (tenant_id, run_id, installation_id),
            ).fetchone()
        if row is None:
            return None
        return RunSkillPin(
            tenant_id=str(row["tenant_id"]),
            run_id=str(row["run_id"]),
            installation_id=str(row["installation_id"]),
            owner_user_id=str(row["owner_user_id"]),
            release_id=str(row["release_id"]),
            content_digest=str(row["content_digest"]),
            activation_generation=int(row["activation_generation"]),
            revocation_epoch=int(row["revocation_epoch"]),
            policy_revision=str(row["policy_revision"]),
            capability_digest=str(row["capability_digest"]),
            dependency_digest=str(row["dependency_digest"]),
            skill_surface_digest=str(row["skill_surface_digest"]),
            created_at=_instant(row["created_at"]) or "",
            dependencies=tuple(
                DependencyPin(
                    skill_name=str(item["skillName"]),
                    release_id=str(item["releaseId"]),
                    content_digest=str(item["contentDigest"]),
                    installation_id=str(item["installationId"]),
                    activation_generation=int(item["activationGeneration"]),
                    version=str(item["version"]),
                )
                for item in (row["dependency_snapshot"] or [])
            ),
            dependency_snapshot_digest=str(row["dependency_snapshot_digest"]),
        )

    def put_approval(self, approval: SkillApproval, *, binding_digest: str) -> None:
        try:
            with self._tx(approval.tenant_id) as conn:
                conn.execute(
                    """INSERT INTO agent.skill_approvals
                       (id, tenant_id, owner_user_id, actor_user_id, action, release_id, content_digest,
                        publisher_id, capability_digest, policy_revision, scan_digest, request_id,
                        expected_installation_revision, installation_id, target_release_id, enable_after,
                        reenable, binding_digest, status, created_at, expires_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'APPROVED',%s,%s)""",
                    (
                        approval.id,
                        approval.tenant_id,
                        approval.owner_user_id,
                        approval.actor_user_id,
                        approval.action,
                        approval.release_id,
                        approval.content_digest,
                        approval.publisher_id,
                        approval.capability_digest,
                        approval.policy_revision,
                        approval.scan_digest,
                        approval.request_id,
                        approval.expected_installation_revision,
                        approval.installation_id,
                        approval.target_release_id,
                        approval.enable_after,
                        approval.reenable,
                        binding_digest,
                        approval.created_at,
                        approval.expires_at,
                    ),
                )
        except psycopg.errors.UniqueViolation as exc:
            raise ApprovalInvalid("review approval already exists") from exc

    def get_approval(self, tenant_id: str, approval_id: str) -> tuple[SkillApproval, str, str] | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute(
                "SELECT * FROM agent.skill_approvals WHERE tenant_id=%s AND id=%s",
                (tenant_id, approval_id),
            ).fetchone()
        if row is None:
            return None
        return self._approval(row), str(row["binding_digest"]), str(row["status"])

    def consume_approval(self, tenant_id: str, approval_id: str, *, request_id: str, now: str) -> None:
        del now
        with self._tx(tenant_id) as conn:
            cur = conn.execute(
                """UPDATE agent.skill_approvals
                   SET status='CONSUMED', consumed_at=clock_timestamp(), consumed_by_request_id=%s
                   WHERE tenant_id=%s AND id=%s AND status='APPROVED' AND expires_at > clock_timestamp()""",
                (request_id, tenant_id, approval_id),
            )
            if cur.rowcount != 1:
                raise ApprovalInvalid("review approval is missing, expired, or already consumed")

    def get_run_surface(self, tenant_id: str, run_id: str) -> dict[str, Any] | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute(
                "SELECT * FROM agent.skill_run_surfaces WHERE tenant_id=%s AND run_id=%s",
                (tenant_id, run_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "tenantId": str(row["tenant_id"]),
            "runId": str(row["run_id"]),
            "ownerUserId": str(row["owner_user_id"]),
            "workspaceId": str(row["workspace_id"]),
            "profileCode": str(row["profile_code"]),
            "surfaceDigest": str(row["surface_digest"]),
            "pinnedEntries": list(row["pinned_entries"]),
        }

    def save_run_surface(
        self,
        *,
        tenant_id: str,
        run_id: str,
        owner_user_id: str,
        workspace_id: str,
        profile_code: str,
        surface_digest: str,
        pinned_entries: list[dict[str, Any]],
    ) -> dict[str, Any]:
        with self._tx(tenant_id) as conn:
            conn.execute(
                """INSERT INTO agent.skill_run_surfaces
                   (tenant_id, run_id, owner_user_id, workspace_id, profile_code, surface_digest, pinned_entries)
                   VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb)
                   ON CONFLICT (tenant_id, run_id) DO NOTHING""",
                (
                    tenant_id,
                    run_id,
                    owner_user_id,
                    workspace_id,
                    profile_code,
                    surface_digest,
                    json.dumps(pinned_entries),
                ),
            )
        saved = self.get_run_surface(tenant_id, run_id)
        assert saved is not None
        return saved

    def record_audit(
        self,
        tenant_id: str,
        actor_user_id: str,
        action: str,
        *,
        installation_id: str | None,
        release_id: str | None,
        detail: dict[str, Any],
    ) -> None:
        with self._tx(tenant_id) as conn:
            conn.execute(
                """INSERT INTO agent.skill_audit_events
                   (tenant_id, actor_user_id, action, installation_id, release_id, detail)
                   VALUES (%s,%s,%s,%s,%s,%s::jsonb)""",
                (tenant_id, actor_user_id, action, installation_id, release_id, json.dumps(detail)),
            )

    @staticmethod
    def _release(row: Row) -> SkillRelease:
        return SkillRelease(
            id=str(row["id"]),
            manifest=manifest_from_wire(row["manifest"]),
            content_digest=str(row["content_digest"]),
            state=ReleaseState(row["state"]),
            trust_level=TrustLevel(row["trust_level"]),
            scan_digest=str(row["scan_digest"]),
            created_at=_instant(row["created_at"]) or "",
            validated_at=_instant(row["validated_at"]),
            publisher_verified=bool(row["publisher_verified"]),
            signature_status=str(row["signature_status"]),
            source_commit_sha=row["source_commit_sha"],
            artifact_digest=row["artifact_digest"],
            tenant_id=str(row["tenant_id"]),
            owner_user_id=str(row["owner_user_id"]),
            scan=PostgresSkillStore._scan(row, content_digest=str(row["content_digest"])),
        )

    @staticmethod
    def _scan(row: Row, *, content_digest: str) -> ScanResult | None:
        data = row.get("scan")
        if not isinstance(data, dict) or not data:
            return None
        manifest = manifest_from_wire(row["manifest"])
        expected = tuple((item.relative_path, item.sha256, item.byte_size) for item in manifest.files)
        return restore_scan(
            data,
            content_digest=content_digest,
            expected_digest=str(row["scan_digest"]),
            expected_files=expected,
        )

    @staticmethod
    def _installation(row: Row) -> SkillInstallation:
        return SkillInstallation(
            id=str(row["id"]),
            tenant_id=str(row["tenant_id"]),
            owner_user_id=str(row["owner_user_id"]),
            skill_name=str(row["skill_name"]),
            release_id=str(row["release_id"]),
            desired=DesiredState(row["desired"]),
            effective=InstallationState(row["effective"]),
            record_version=int(row["record_version"]),
            activation_generation=int(row["activation_generation"]),
            revocation_epoch=int(row["revocation_epoch"]),
            policy_revision=str(row["policy_revision"]),
            approved_release_digest=row["approved_release_digest"],
            created_at=_instant(row["created_at"]) or "",
            updated_at=_instant(row["updated_at"]) or "",
            revoked_at=_instant(row["revoked_at"]),
        )

    @staticmethod
    def _receipt(row: Row) -> OperationReceipt:
        return OperationReceipt(
            id=str(row["id"]),
            tenant_id=str(row["tenant_id"]),
            actor_user_id=str(row["actor_user_id"]),
            request_id=str(row["request_id"]),
            payload_sha256=str(row["payload_sha256"]),
            action=str(row["action"]),
            installation_id=str(row["installation_id"]) if row["installation_id"] else None,
            release_id=str(row["release_id"]) if row["release_id"] else None,
            result=dict(row["result"]),
            created_at=_instant(row["created_at"]) or "",
        )

    @staticmethod
    def _approval(row: Row) -> SkillApproval:
        return SkillApproval(
            id=str(row["id"]),
            tenant_id=str(row["tenant_id"]),
            owner_user_id=str(row["owner_user_id"]),
            actor_user_id=str(row["actor_user_id"]),
            action=str(row["action"]),
            release_id=str(row["release_id"]),
            content_digest=str(row["content_digest"]),
            publisher_id=str(row["publisher_id"]) if row["publisher_id"] is not None else None,
            capability_digest=str(row["capability_digest"]),
            policy_revision=str(row["policy_revision"]),
            scan_digest=str(row["scan_digest"]),
            request_id=str(row["request_id"]),
            expected_installation_revision=int(row["expected_installation_revision"]),
            expires_at=_instant(row["expires_at"]) or "",
            created_at=_instant(row["created_at"]) or "",
            installation_id=str(row["installation_id"]) if row["installation_id"] else None,
            target_release_id=str(row["target_release_id"]) if row["target_release_id"] else None,
            enable_after=bool(row["enable_after"]),
            reenable=bool(row["reenable"]),
        )
