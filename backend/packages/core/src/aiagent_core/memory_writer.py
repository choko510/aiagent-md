"""Task-scoped Memory writer. Authenticated Scope must be supplied by trusted API code.

No HTTP or agent Tool is exposed. Text remains in separately encrypted artifacts;
only references, consent, expiry and revision are stored here.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import psycopg
from aiagent_domain import uuid7
from aiagent_domain.ids import is_uuid7

from . import config, control
from .audit import record_audit
from .commands import CommandError, Scope, _idem_begin, _idem_end
from .db import Database, Row

ALLOWED_UPDATE_FIELDS = frozenset({"recipient", "expires_at"})

_RECIPIENT = re.compile(r"\A[a-zA-Z0-9_.:-]{1,256}\Z")


def _bind(c: psycopg.Connection[Row], tenant: str, owner: str, task: str) -> None:
    c.execute(
        "SELECT set_config('aiagent.memory_tenant',%s,true), set_config('aiagent.memory_owner',%s,true),"
        " set_config('aiagent.memory_task',%s,true)",
        (tenant, owner, task),
    )


def _restore_ready(c: psycopg.Connection[Row]) -> bool:
    row = c.execute("SELECT restore_incarnation, dispatch_paused FROM agent.schema_control").fetchone()
    if row is None:
        return False
    if row["restore_incarnation"] == 1:
        return not row["dispatch_paused"]
    return (
        c.execute(
            "SELECT 1 FROM agent.memory_restore_state WHERE restore_incarnation=%s",
            (row["restore_incarnation"],),
        ).fetchone()
        is not None
    )


def _owner_scope(c: psycopg.Connection[Row], scope: Scope, task_id: str, *, allow_revocation: bool = False) -> None:
    # A restored database may contain old consent/tombstone state. Reads stay
    # closed until a reconciliation row exists for the current incarnation;
    # user revocation is always allowed so data can be withdrawn after a restore.
    if not allow_revocation and not _restore_ready(c):
        raise CommandError("MEMORY_RESTORE_RECONCILIATION_REQUIRED", 409)
    if not is_uuid7(task_id) or not control.scope_active(c, scope.tenant_id, scope.user_id, scope.workspace_id):
        raise CommandError("MEMORY_SCOPE_DENIED", 404)
    task = c.execute(
        "SELECT id FROM agent.tasks WHERE tenant_id=%s AND id=%s AND owner_user_id=%s AND workspace_id=%s",
        (scope.tenant_id, task_id, scope.user_id, scope.workspace_id),
    ).fetchone()
    if task is None:
        raise CommandError("MEMORY_SCOPE_DENIED", 404)
    _bind(c, scope.tenant_id, scope.user_id, task_id)


def _cover_tombstone(c: psycopg.Connection[Row], event: Any) -> None:
    """Record, inside the same transaction, that this external generation is applied.

    The Model Gateway denies new Memory egress while the external log holds a
    revocation generation beyond this watermark, so an append whose database
    transaction failed can never be mistaken for an applied revocation. Commits
    may arrive out of order; the watermark never regresses.
    """
    c.execute(
        "UPDATE agent.memory_tombstone_coverage SET covered_revocation_generation=%s, chain_head=%s,"
        " updated_at=now() WHERE singleton AND covered_revocation_generation <= %s",
        (int(event.generation), str(event.chain_head), int(event.generation)),
    )


def _tombstone_for(tombstone_log: Any) -> Any:
    """Resolve the external log: an explicit argument wins, else the environment.

    Every revocation path must use the same log the Gateway verifies, otherwise a
    revocation committed to PostgreSQL leaves an uncovered external generation and
    egress stays denied. Outside the test profile a missing log is still a hard
    error, not an implicit "skip the append".
    """
    if tombstone_log is not None:
        return tombstone_log
    from .memory_tombstones import TombstoneError, log_from_env

    try:
        return log_from_env(require_initialized=False)
    except (TombstoneError, config.ConfigError):
        if config.profile() == "test":
            return None
        raise


def _lock_epoch(c: psycopg.Connection[Row], scope: Scope, task_id: str) -> int:
    c.execute(
        "INSERT INTO agent.memory_scope_epochs(tenant_id,owner_user_id,task_id) VALUES (%s,%s,%s)"
        " ON CONFLICT DO NOTHING",
        (scope.tenant_id, scope.user_id, task_id),
    )
    row = c.execute(
        "SELECT source_epoch FROM agent.memory_scope_epochs WHERE tenant_id=%s AND owner_user_id=%s AND task_id=%s FOR UPDATE",
        (scope.tenant_id, scope.user_id, task_id),
    ).fetchone()
    if row is None:
        raise CommandError("MEMORY_SCOPE_DENIED", 404)
    return int(row["source_epoch"])


def _insert_revision(
    c: psycopg.Connection[Row],
    scope: Scope,
    task_id: str,
    memory_id: str,
    *,
    revision: int,
    change_kind: str,
    recipient: str,
    consent_basis: str,
    expires_at: datetime,
) -> None:
    c.execute(
        "INSERT INTO agent.memory_record_revisions(tenant_id,owner_user_id,task_id,memory_id,revision,change_kind,"
        " recipient,consent_basis,expires_at,actor_user_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            scope.tenant_id,
            scope.user_id,
            task_id,
            memory_id,
            revision,
            change_kind,
            recipient,
            consent_basis,
            expires_at,
            scope.user_id,
        ),
    )


def _epoch(c: psycopg.Connection[Row], scope: Scope, task_id: str) -> int:
    row = c.execute(
        "SELECT source_epoch FROM agent.memory_scope_epochs WHERE tenant_id=%s AND owner_user_id=%s AND task_id=%s",
        (scope.tenant_id, scope.user_id, task_id),
    ).fetchone()
    assert row is not None
    return int(row["source_epoch"])


def _enqueue_index_job(
    c: psycopg.Connection[Row],
    scope: Scope,
    *,
    task_id: str,
    memory_id: str,
    job_kind: str,
    target_revision: int,
    target_source_epoch: int,
) -> str | None:
    """Enqueue a durable semantic index job inside the same TX ONLY when semantic memory is enabled."""
    if not config.semantic_memory_availability_decision(profile=config.profile())[0]:
        return None
    sc_row = c.execute("SELECT restore_incarnation FROM agent.schema_control WHERE singleton").fetchone()
    if sc_row is None:
        return None
    restore_incarnation = int(sc_row["restore_incarnation"])
    _, model_version, _ = config.configured_embedding_provider_and_model()
    if job_kind == "delete":
        # Mark older pending upserts/reindexes for this memory stale immediately in the same TX.
        c.execute(
            "UPDATE agent.memory_index_jobs"
            " SET status='rejected_stale', last_error_code='SUPERSEDED_BY_DELETE',"
            "     completed_at=now(), updated_at=now()"
            " WHERE tenant_id=%s AND owner_user_id=%s AND task_id=%s AND memory_id=%s"
            "   AND job_kind IN ('upsert','reindex') AND status='pending' AND target_revision < %s",
            (scope.tenant_id, scope.user_id, task_id, memory_id, target_revision),
        )
    job_id = uuid7()
    dedupe_key = f"{job_kind}:{memory_id}:{target_revision}:{target_source_epoch}:{restore_incarnation}:{model_version}"
    cur = c.execute(
        "INSERT INTO agent.memory_index_jobs(tenant_id, id, owner_user_id, task_id, memory_id, job_kind,"
        " target_revision, target_source_epoch, restore_incarnation, embedding_model_version, dedupe_key)"
        " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (tenant_id, dedupe_key) DO NOTHING",
        (
            scope.tenant_id,
            job_id,
            scope.user_id,
            task_id,
            memory_id,
            job_kind,
            target_revision,
            target_source_epoch,
            restore_incarnation,
            model_version,
            dedupe_key[:256],
        ),
    )
    return str(job_id) if cur.rowcount == 1 else None


def create_memory(
    db: Database,
    scope: Scope,
    *,
    task_id: str,
    source_ref: str,
    projection_ref: str,
    recipient: str,
    observed_at: datetime,
    expires_at: datetime,
    consent_basis: str,
    idempotency_key: str,
) -> tuple[str, int]:
    """Persist user-authorized references only; never auto-approve model-generated memory."""
    memory_id, epoch, _created = create_memory_with_status(
        db,
        scope,
        task_id=task_id,
        source_ref=source_ref,
        projection_ref=projection_ref,
        recipient=recipient,
        observed_at=observed_at,
        expires_at=expires_at,
        consent_basis=consent_basis,
        idempotency_key=idempotency_key,
    )
    return memory_id, epoch


def create_memory_with_status(
    db: Database,
    scope: Scope,
    *,
    task_id: str,
    source_ref: str,
    projection_ref: str,
    recipient: str,
    observed_at: datetime,
    expires_at: datetime,
    consent_basis: str,
    idempotency_key: str,
) -> tuple[str, int, bool]:
    """Persist user-authorized references only and report whether a new row was created."""
    if (
        not is_uuid7(source_ref)
        or not is_uuid7(projection_ref)
        or not _RECIPIENT.fullmatch(recipient)
        or consent_basis not in {"user_explicit", "approved_setting", "reviewed_import"}
        or observed_at.tzinfo is None
        or observed_at.utcoffset() is None
        or expires_at.tzinfo is None
        or expires_at.utcoffset() is None
        or not 8 <= len(idempotency_key) <= 200
        or not idempotency_key.isascii()
    ):
        raise CommandError("INVALID_MEMORY", 422)
    with db.tx(tenant=scope.tenant_id) as c:
        _owner_scope(c, scope, task_id)
        prior = _idem_begin(
            c,
            scope,
            "memory.create",
            idempotency_key,
            {
                "task": task_id,
                "source": source_ref,
                "projection": projection_ref,
                "recipient": recipient,
                "observed": observed_at.isoformat(),
                "expires": expires_at.isoformat(),
                "consent": consent_basis,
            },
        )
        if prior is not None:
            return str(prior["response_json"]["memory_id"]), int(prior["response_json"]["epoch"]), False
        _lock_epoch(c, scope, task_id)
        for artifact_id in (source_ref, projection_ref):
            row = c.execute(
                "SELECT agent.memory_artifact_usable(%s,%s,%s,%s) AS ok",
                (scope.tenant_id, scope.user_id, task_id, artifact_id),
            ).fetchone()
            if row is None or not row["ok"]:
                raise CommandError("MEMORY_SOURCE_UNAVAILABLE", 404)
        memory_id = uuid7()
        row = c.execute(
            "INSERT INTO agent.memory_records(tenant_id,owner_user_id,task_id,id,source_artifact_id,"
            "projection_artifact_id,recipient,consent_basis,observed_at,expires_at)"
            " SELECT %s,%s,%s,%s,%s,%s,%s,%s,%s,%s WHERE %s > clock_timestamp() RETURNING id",
            (
                scope.tenant_id,
                scope.user_id,
                task_id,
                memory_id,
                source_ref,
                projection_ref,
                recipient,
                consent_basis,
                observed_at,
                expires_at,
                expires_at,
            ),
        ).fetchone()
        if row is None:
            raise CommandError("MEMORY_EXPIRED", 422)
        _insert_revision(
            c,
            scope,
            task_id,
            str(memory_id),
            revision=1,
            change_kind="created",
            recipient=recipient,
            consent_basis=consent_basis,
            expires_at=expires_at,
        )
        record_audit(
            c,
            tenant_id=scope.tenant_id,
            action_code="memory.created",
            target_type="memory",
            subject_ref=scope.user_id,
            target_ref=str(memory_id),
            detail={"taskId": task_id, "revision": 1, "consentBasis": consent_basis, "recipient": recipient},
        )
        epoch = _epoch(c, scope, task_id)
        _enqueue_index_job(
            c,
            scope,
            task_id=task_id,
            memory_id=str(memory_id),
            job_kind="upsert",
            target_revision=1,
            target_source_epoch=epoch,
        )
        _idem_end(c, scope, "memory.create", idempotency_key, {"memory_id": memory_id, "epoch": epoch})
    return memory_id, epoch, True


def revoke_memory(
    db: Database,
    scope: Scope,
    *,
    task_id: str,
    memory_id: str,
    tombstone_log: Any = None,
) -> int:
    """Tombstone and advance epoch atomically; repeated revocation is a no-op.

    The external tombstone log is appended *before* the database commit so a PITR
    restore cannot resurrect the record. Over-revocation (log append, rollback) is
    safe and reconciled later.
    """
    if not is_uuid7(memory_id):
        raise CommandError("MEMORY_SCOPE_DENIED", 404)
    tombstone_log = _tombstone_for(tombstone_log)
    if tombstone_log is None:
        # Without the external append-only record a PITR restore could resurrect
        # this revocation, so production refuses to revoke.
        raise CommandError("MEMORY_TOMBSTONE_UNAVAILABLE", 503)
    with db.tx(tenant=scope.tenant_id) as c:
        _owner_scope(c, scope, task_id, allow_revocation=True)
        epoch = _lock_epoch(c, scope, task_id)
        row = c.execute(
            "UPDATE agent.memory_records SET revoked_at=clock_timestamp(), revision=revision+1, updated_at=now()"
            " WHERE tenant_id=%s AND owner_user_id=%s AND task_id=%s AND id=%s AND revoked_at IS NULL"
            " RETURNING id,revision,recipient,consent_basis,expires_at",
            (scope.tenant_id, scope.user_id, task_id, memory_id),
        ).fetchone()
        if row is not None:
            if tombstone_log is not None:
                _cover_tombstone(
                    c,
                    tombstone_log.append(
                        kind="revoked",
                        tenant_id=scope.tenant_id,
                        owner_id=scope.user_id,
                        task_id=task_id,
                        memory_id=memory_id,
                        revision=int(row["revision"]),
                        recorded_at=datetime.now(UTC).isoformat(),
                    ),
                )
            _insert_revision(
                c,
                scope,
                task_id,
                memory_id,
                revision=int(row["revision"]),
                change_kind="revoked",
                recipient=str(row["recipient"]),
                consent_basis=str(row["consent_basis"]),
                expires_at=row["expires_at"],
            )
            record_audit(
                c,
                tenant_id=scope.tenant_id,
                action_code="memory.revoked",
                target_type="memory",
                subject_ref=scope.user_id,
                target_ref=memory_id,
                detail={"taskId": task_id, "revision": int(row["revision"])},
            )
            new_epoch = _epoch(c, scope, task_id)
            _enqueue_index_job(
                c,
                scope,
                task_id=task_id,
                memory_id=memory_id,
                job_kind="delete",
                target_revision=int(row["revision"]),
                target_source_epoch=new_epoch,
            )
            return new_epoch
        row = c.execute(
            "SELECT id FROM agent.memory_records WHERE tenant_id=%s AND owner_user_id=%s AND task_id=%s AND id=%s",
            (scope.tenant_id, scope.user_id, task_id, memory_id),
        ).fetchone()
        if row is None:
            raise CommandError("MEMORY_SCOPE_DENIED", 404)
        return epoch


def update_memory(
    db: Database,
    scope: Scope,
    *,
    task_id: str,
    memory_id: str,
    recipient: str | None = None,
    expires_at: datetime | None = None,
    expected_revision: int,
    tombstone_log: Any = None,
) -> int:
    """Update only recipient/expiry of an active Memory row; identity and content refs never change."""
    if (
        not is_uuid7(memory_id)
        or (recipient is None and expires_at is None)
        or (recipient is not None and not _RECIPIENT.fullmatch(recipient))
        or (expires_at is not None and (expires_at.tzinfo is None or expires_at.utcoffset() is None))
        or not isinstance(expected_revision, int)
        or expected_revision < 1
    ):
        raise CommandError("INVALID_MEMORY", 422)
    tombstone_log = _tombstone_for(tombstone_log)
    if tombstone_log is None:
        # Update tombstones are treated as conservative revocations on PITR replay,
        # so metadata updates require the same external authority as revocations.
        raise CommandError("MEMORY_TOMBSTONE_UNAVAILABLE", 503)
    with db.tx(tenant=scope.tenant_id) as c:
        _owner_scope(c, scope, task_id)
        _lock_epoch(c, scope, task_id)
        current = c.execute(
            "SELECT revision,recipient,consent_basis,expires_at FROM agent.memory_records WHERE tenant_id=%s"
            " AND owner_user_id=%s AND task_id=%s AND id=%s AND revoked_at IS NULL FOR UPDATE",
            (scope.tenant_id, scope.user_id, task_id, memory_id),
        ).fetchone()
        if current is None:
            raise CommandError("MEMORY_SCOPE_DENIED", 404)
        if int(current["revision"]) != expected_revision:
            raise CommandError("MEMORY_REVISION_CONFLICT", 409)
        new_recipient = recipient if recipient is not None else str(current["recipient"])
        new_expiry = expires_at if expires_at is not None else current["expires_at"]
        revision = int(current["revision"]) + 1
        updated = c.execute(
            "UPDATE agent.memory_records SET recipient=%s, expires_at=%s, revision=%s, updated_at=now()"
            " WHERE tenant_id=%s AND owner_user_id=%s AND task_id=%s AND id=%s AND (%s)::timestamptz > clock_timestamp()"
            " RETURNING revision",
            (new_recipient, new_expiry, revision, scope.tenant_id, scope.user_id, task_id, memory_id, new_expiry),
        ).fetchone()
        if updated is None:
            raise CommandError("MEMORY_EXPIRED", 422)
        _cover_tombstone(
            c,
            tombstone_log.append(
                kind="updated",
                tenant_id=scope.tenant_id,
                owner_id=scope.user_id,
                task_id=task_id,
                memory_id=memory_id,
                revision=revision,
                recorded_at=datetime.now(UTC).isoformat(),
            ),
        )
        _insert_revision(
            c,
            scope,
            task_id,
            memory_id,
            revision=revision,
            change_kind="updated",
            recipient=new_recipient,
            consent_basis=str(current["consent_basis"]),
            expires_at=new_expiry,
        )
        record_audit(
            c,
            tenant_id=scope.tenant_id,
            action_code="memory.updated",
            target_type="memory",
            subject_ref=scope.user_id,
            target_ref=memory_id,
            detail={"taskId": task_id, "revision": revision},
        )
        new_epoch = _epoch(c, scope, task_id)
        _enqueue_index_job(
            c,
            scope,
            task_id=task_id,
            memory_id=memory_id,
            job_kind="upsert",
            target_revision=revision,
            target_source_epoch=new_epoch,
        )
        return revision


def list_memories(db: Database, scope: Scope, *, task_id: str) -> list[dict[str, Any]]:
    """Owner-scoped metadata list; never returns Memory plaintext (that stays in the Gateway)."""
    if not is_uuid7(task_id):
        raise CommandError("MEMORY_SCOPE_DENIED", 404)
    with db.tx(tenant=scope.tenant_id) as c:
        _owner_scope(c, scope, task_id)
        rows = c.execute(
            "SELECT id,recipient,consent_basis,observed_at,expires_at,revision,revoked_at,source_artifact_id,"
            " projection_artifact_id FROM agent.memory_records WHERE tenant_id=%s AND owner_user_id=%s AND task_id=%s"
            " ORDER BY created_at DESC, id",
            (scope.tenant_id, scope.user_id, task_id),
        ).fetchall()
    return [
        {
            "id": r["id"],
            "recipient": r["recipient"],
            "consentBasis": r["consent_basis"],
            "observedAt": r["observed_at"].isoformat(),
            "expiresAt": r["expires_at"].isoformat(),
            "revision": int(r["revision"]),
            "revoked": r["revoked_at"] is not None,
            "sourceArtifactRef": r["source_artifact_id"],
            "projectionArtifactRef": r["projection_artifact_id"],
        }
        for r in rows
    ]


def memory_revisions(db: Database, scope: Scope, *, task_id: str, memory_id: str) -> list[dict[str, Any]]:
    if not is_uuid7(task_id) or not is_uuid7(memory_id):
        raise CommandError("MEMORY_SCOPE_DENIED", 404)
    with db.tx(tenant=scope.tenant_id) as c:
        _owner_scope(c, scope, task_id)
        owned = c.execute(
            "SELECT 1 FROM agent.memory_records WHERE tenant_id=%s AND owner_user_id=%s AND task_id=%s AND id=%s",
            (scope.tenant_id, scope.user_id, task_id, memory_id),
        ).fetchone()
        if owned is None:
            raise CommandError("MEMORY_SCOPE_DENIED", 404)
        rows = c.execute(
            "SELECT revision,change_kind,recipient,consent_basis,expires_at,actor_user_id,recorded_at"
            " FROM agent.memory_record_revisions WHERE tenant_id=%s AND owner_user_id=%s AND task_id=%s"
            " AND memory_id=%s ORDER BY revision",
            (scope.tenant_id, scope.user_id, task_id, memory_id),
        ).fetchall()
    return [
        {
            "revision": int(r["revision"]),
            "changeKind": r["change_kind"],
            "recipient": r["recipient"],
            "consentBasis": r["consent_basis"],
            "expiresAt": r["expires_at"].isoformat(),
            "actorUserId": r["actor_user_id"],
            "recordedAt": r["recorded_at"].isoformat(),
        }
        for r in rows
    ]


def grant_memory_consent(db: Database, scope: Scope, *, recipient: str, consent_basis: str = "user_explicit") -> int:
    """Durable owner grant for one recipient with immutable revision history."""
    if not _RECIPIENT.fullmatch(recipient) or consent_basis not in {
        "user_explicit",
        "approved_setting",
        "reviewed_import",
    }:
        raise CommandError("INVALID_MEMORY", 422)
    with db.tx(tenant=scope.tenant_id) as c:
        if not control.scope_active(c, scope.tenant_id, scope.user_id, scope.workspace_id):
            raise CommandError("MEMORY_SCOPE_DENIED", 404)
        if not _restore_ready(c):
            raise CommandError("MEMORY_RESTORE_RECONCILIATION_REQUIRED", 409)
        row = c.execute(
            "INSERT INTO agent.memory_consents(tenant_id,owner_user_id,recipient,consent_basis)"
            " VALUES (%s,%s,%s,%s) ON CONFLICT (tenant_id,owner_user_id,recipient) DO UPDATE"
            " SET consent_basis=excluded.consent_basis, revoked_at=NULL, granted_at=now(),"
            " record_version=agent.memory_consents.record_version + 1 RETURNING record_version",
            (scope.tenant_id, scope.user_id, recipient, consent_basis),
        ).fetchone()
        assert row is not None
        revision = int(row["record_version"])
        c.execute(
            "INSERT INTO agent.memory_consent_revisions(tenant_id,owner_user_id,recipient,revision,change_kind,"
            " consent_basis,actor_user_id) VALUES (%s,%s,%s,%s,'granted',%s,%s)",
            (scope.tenant_id, scope.user_id, recipient, revision, consent_basis, scope.user_id),
        )
        record_audit(
            c,
            tenant_id=scope.tenant_id,
            action_code="memory.consent_granted",
            target_type="memory_consent",
            subject_ref=scope.user_id,
            target_ref=recipient,
            detail={"consentBasis": consent_basis, "revision": revision},
        )
        return revision


def revoke_memory_consent(db: Database, scope: Scope, *, recipient: str, tombstone_log: Any = None) -> int:
    """Withdraw one recipient grant, persisting the tombstone before the DB update."""
    if not _RECIPIENT.fullmatch(recipient):
        raise CommandError("INVALID_MEMORY", 422)
    tombstone_log = _tombstone_for(tombstone_log)
    if tombstone_log is None:
        # A consent withdrawal is a revocation: without the external record a PITR
        # restore could resurrect the grant.
        raise CommandError("MEMORY_TOMBSTONE_UNAVAILABLE", 503)
    with db.tx(tenant=scope.tenant_id) as c:
        if not control.scope_active(c, scope.tenant_id, scope.user_id, scope.workspace_id):
            raise CommandError("MEMORY_SCOPE_DENIED", 404)
        row = c.execute(
            "SELECT record_version,consent_basis,revoked_at FROM agent.memory_consents"
            " WHERE tenant_id=%s AND owner_user_id=%s AND recipient=%s FOR UPDATE",
            (scope.tenant_id, scope.user_id, recipient),
        ).fetchone()
        if row is None or row["revoked_at"] is not None:
            raise CommandError("MEMORY_CONSENT_NOT_FOUND", 404)
        revision = int(row["record_version"]) + 1
        if tombstone_log is not None:
            _cover_tombstone(
                c,
                tombstone_log.append(
                    kind="consent_revoked",
                    tenant_id=scope.tenant_id,
                    owner_id=scope.user_id,
                    task_id="__owner_consent__",
                    memory_id=recipient,
                    revision=revision,
                    recorded_at=datetime.now(UTC).isoformat(),
                ),
            )
        c.execute(
            "UPDATE agent.memory_consents SET revoked_at=now(), record_version=%s"
            " WHERE tenant_id=%s AND owner_user_id=%s AND recipient=%s",
            (revision, scope.tenant_id, scope.user_id, recipient),
        )
        c.execute(
            "INSERT INTO agent.memory_consent_revisions(tenant_id,owner_user_id,recipient,revision,change_kind,"
            " consent_basis,actor_user_id) VALUES (%s,%s,%s,%s,'revoked',%s,%s)",
            (scope.tenant_id, scope.user_id, recipient, revision, row["consent_basis"], scope.user_id),
        )
        if recipient == "managed_mem0":
            c.execute(
                "SELECT agent.memory_extract_purge_owner_facts(%s::uuid, %s::uuid)",
                (scope.tenant_id, scope.user_id),
            )
        record_audit(
            c,
            tenant_id=scope.tenant_id,
            action_code="memory.consent_revoked",
            target_type="memory_consent",
            subject_ref=scope.user_id,
            target_ref=recipient,
            detail={"revision": revision},
        )
        return revision


def memory_consents(db: Database, scope: Scope) -> list[dict[str, Any]]:
    with db.tx(tenant=scope.tenant_id) as c:
        if not control.scope_active(c, scope.tenant_id, scope.user_id, scope.workspace_id):
            raise CommandError("MEMORY_SCOPE_DENIED", 404)
        if not _restore_ready(c):
            raise CommandError("MEMORY_RESTORE_RECONCILIATION_REQUIRED", 409)
        rows = c.execute(
            "SELECT recipient,consent_basis,revoked_at,record_version,granted_at FROM agent.memory_consents"
            " WHERE tenant_id=%s AND owner_user_id=%s ORDER BY recipient",
            (scope.tenant_id, scope.user_id),
        ).fetchall()
    return [
        {
            "recipient": r["recipient"],
            "consentBasis": r["consent_basis"],
            "granted": r["revoked_at"] is None,
            "recordVersion": int(r["record_version"]),
            "grantedAt": r["granted_at"].isoformat(),
        }
        for r in rows
    ]


def memory_consent_revisions(db: Database, scope: Scope, *, recipient: str) -> list[dict[str, Any]]:
    if not _RECIPIENT.fullmatch(recipient):
        raise CommandError("INVALID_MEMORY", 422)
    with db.tx(tenant=scope.tenant_id) as c:
        if not control.scope_active(c, scope.tenant_id, scope.user_id, scope.workspace_id):
            raise CommandError("MEMORY_SCOPE_DENIED", 404)
        if not _restore_ready(c):
            raise CommandError("MEMORY_RESTORE_RECONCILIATION_REQUIRED", 409)
        rows = c.execute(
            "SELECT revision,change_kind,consent_basis,actor_user_id,recorded_at"
            " FROM agent.memory_consent_revisions WHERE tenant_id=%s AND owner_user_id=%s AND recipient=%s"
            " ORDER BY revision",
            (scope.tenant_id, scope.user_id, recipient),
        ).fetchall()
    return [
        {
            "revision": int(r["revision"]),
            "changeKind": r["change_kind"],
            "consentBasis": r["consent_basis"],
            "actorUserId": r["actor_user_id"],
            "recordedAt": r["recorded_at"].isoformat(),
        }
        for r in rows
    ]


def set_context_policy(
    db: Database,
    scope: Scope,
    *,
    task_id: str,
    recipient: str,
    model: str,
    enabled: bool,
    semantic_verifier_mode: str = "HEURISTIC",
    expected_record_version: int | None = None,
) -> int:
    """Owner-authored switch for the Context path. This is the only way to enable it."""
    if (
        not is_uuid7(task_id)
        or not _RECIPIENT.fullmatch(recipient)
        or not 1 <= len(model) <= 128
        or not isinstance(enabled, bool)
        or semantic_verifier_mode not in ("HEURISTIC", "LLM_GATED")
    ):
        raise CommandError("INVALID_CONTEXT_POLICY", 422)
    with db.tx(tenant=scope.tenant_id) as c:
        _owner_scope(c, scope, task_id, allow_revocation=True)
        if enabled and not _restore_ready(c):
            raise CommandError("MEMORY_RESTORE_RECONCILIATION_REQUIRED", 409)
        current = c.execute(
            "SELECT record_version, recipient, model, enabled FROM agent.task_context_policies"
            " WHERE tenant_id=%s AND task_id=%s FOR UPDATE",
            (scope.tenant_id, task_id),
        ).fetchone()
        if current is None:
            if expected_record_version not in (None, 0):
                raise CommandError("CONTEXT_POLICY_CONFLICT", 409)
            c.execute(
                "INSERT INTO agent.task_context_policies(tenant_id,task_id,owner_user_id,recipient,model,enabled,semantic_verifier_mode)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (scope.tenant_id, task_id, scope.user_id, recipient, model, enabled, semantic_verifier_mode),
            )
            version = 1
        else:
            if expected_record_version is not None and int(current["record_version"]) != expected_record_version:
                raise CommandError("CONTEXT_POLICY_CONFLICT", 409)
            c.execute(
                "UPDATE agent.task_context_policies SET recipient=%s, model=%s, enabled=%s, semantic_verifier_mode=%s,"
                " record_version=record_version+1, updated_at=now() WHERE tenant_id=%s AND task_id=%s",
                (recipient, model, enabled, semantic_verifier_mode, scope.tenant_id, task_id),
            )
            version = int(current["record_version"]) + 1
        if enabled:
            _lock_epoch(c, scope, task_id)
        record_audit(
            c,
            tenant_id=scope.tenant_id,
            action_code="context.policy_set",
            target_type="task",
            subject_ref=scope.user_id,
            target_ref=task_id,
            detail={
                "recipient": recipient,
                "model": model,
                "enabled": enabled,
                "semanticVerifierMode": semantic_verifier_mode,
                "recordVersion": version,
            },
        )
        return version


def context_policy(db: Database, scope: Scope, *, task_id: str) -> dict[str, Any] | None:
    if not is_uuid7(task_id):
        raise CommandError("MEMORY_SCOPE_DENIED", 404)
    with db.tx(tenant=scope.tenant_id) as c:
        _owner_scope(c, scope, task_id, allow_revocation=True)
        row = c.execute(
            "SELECT recipient,model,enabled,semantic_verifier_mode,record_version,updated_at FROM agent.task_context_policies"
            " WHERE tenant_id=%s AND task_id=%s AND owner_user_id=%s",
            (scope.tenant_id, task_id, scope.user_id),
        ).fetchone()
    if row is None:
        return None
    return {
        "recipient": row["recipient"],
        "model": row["model"],
        "enabled": bool(row["enabled"]),
        "semanticVerifierMode": str(row.get("semantic_verifier_mode") or "HEURISTIC"),
        "recordVersion": int(row["record_version"]),
        "updatedAt": row["updated_at"].isoformat(),
    }


def semantic_index_status(db: Database, scope: Scope, *, task_id: str | None = None) -> dict[str, Any]:
    """Owner-scoped semantic index status & policy metadata (never returns plaintext or vectors)."""
    if task_id is not None and not is_uuid7(task_id):
        raise CommandError("MEMORY_SCOPE_DENIED", 404)
    eff_profile = config.profile()
    sem_enabled, sem_reason = config.semantic_memory_availability_decision(profile=eff_profile)
    autosave_enabled, _ = config.semantic_autosave_availability_decision(profile=eff_profile)
    provider, model_version, dims = config.configured_embedding_provider_and_model()

    with db.tx(tenant=scope.tenant_id) as c:
        if not control.scope_active(c, scope.tenant_id, scope.user_id, scope.workspace_id):
            raise CommandError("MEMORY_SCOPE_DENIED", 404)
        c.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", (scope.user_id,))
        if task_id is not None:
            _owner_scope(c, scope, task_id, allow_revocation=True)

        pgvec_row = c.execute("SELECT agent.pgvector_available() AS ok").fetchone()
        pgvector_available = bool(pgvec_row and pgvec_row["ok"])

        consent_row = c.execute(
            "SELECT revoked_at FROM agent.memory_consents WHERE tenant_id=%s AND owner_user_id=%s AND recipient=%s",
            (scope.tenant_id, scope.user_id, provider),
        ).fetchone()
        consent_granted = consent_row is not None and consent_row["revoked_at"] is None

        task_filter = " AND task_id=%s" if task_id is not None else ""
        params: tuple[Any, ...] = (
            (scope.tenant_id, scope.user_id, task_id) if task_id is not None else (scope.tenant_id, scope.user_id)
        )
        job_rows = c.execute(
            f"SELECT status, count(*) AS n FROM agent.memory_index_jobs"
            f" WHERE tenant_id=%s AND owner_user_id=%s{task_filter} GROUP BY status",
            params,
        ).fetchall()
        counts = {"pending": 0, "processing": 0, "succeeded": 0, "rejected_stale": 0, "failed": 0, "dead_letter": 0}
        for jr in job_rows:
            st = str(jr["status"])
            if st in counts:
                counts[st] = int(jr["n"])

        cursor_row = None
        if task_id is not None:
            cursor_row = c.execute(
                "SELECT status, last_indexed_source_epoch, restore_incarnation,"
                " rebuild_requested_at, last_rebuilt_at, last_error_code"
                " FROM agent.memory_index_cursors"
                " WHERE tenant_id=%s AND owner_user_id=%s AND task_id=%s AND embedding_model_version=%s",
                (scope.tenant_id, scope.user_id, task_id, model_version),
            ).fetchone()
        else:
            cursor_row = c.execute(
                "SELECT status, last_indexed_source_epoch, restore_incarnation,"
                " rebuild_requested_at, last_rebuilt_at, last_error_code"
                " FROM agent.memory_index_cursors"
                " WHERE tenant_id=%s AND owner_user_id=%s AND embedding_model_version=%s"
                " ORDER BY updated_at DESC LIMIT 1",
                (scope.tenant_id, scope.user_id, model_version),
            ).fetchone()

        latest_receipt = c.execute(
            f"SELECT outcome, reason_code, recorded_at FROM agent.memory_index_receipts"
            f" WHERE tenant_id=%s AND owner_user_id=%s{task_filter} ORDER BY recorded_at DESC LIMIT 1",
            params,
        ).fetchone()

        indexed_row = c.execute(
            f"SELECT count(*) AS n FROM ("
            f"  SELECT DISTINCT ON (memory_id) memory_id, outcome"
            f"    FROM agent.memory_index_receipts"
            f"   WHERE tenant_id=%s AND owner_user_id=%s{task_filter} AND embedding_model_version=%s"
            f"   ORDER BY memory_id, recorded_at DESC"
            f") sub WHERE sub.outcome = 'indexed'",
            (*params, model_version),
        ).fetchone()
        indexed_count = int(indexed_row["n"]) if indexed_row is not None else 0

        other_cursors = c.execute(
            f"SELECT DISTINCT embedding_model_version FROM agent.memory_index_cursors"
            f" WHERE tenant_id=%s AND owner_user_id=%s{task_filter} AND embedding_model_version <> %s"
            f" ORDER BY embedding_model_version",
            (*params, model_version),
        ).fetchall()
        previous_model_versions = [str(r["embedding_model_version"]) for r in other_cursors]

    return {
        "schemaVersion": "1.0",
        "semanticEnabled": sem_enabled,
        "autoSaveEnabled": autosave_enabled,
        "availabilityReason": sem_reason,
        "profile": eff_profile,
        "productionGate": "hard_off" if eff_profile == "production" else "flag_gated",
        "pgvectorAvailable": pgvector_available,
        "retrievalMode": "pgvector_semantic" if (sem_enabled and pgvector_available) else "keyword_fallback",
        "workerWiredInModelGateway": sem_enabled,
        "externalBackgroundEmbeddingEnabled": False,
        "externalBackgroundEmbeddingPolicy": "refused_local_or_fake_only",
        "provider": provider,
        "embeddingModelVersion": model_version,
        "embeddingDimensions": dims,
        "previousModelVersions": previous_model_versions,
        "reindexRequired": bool(sem_enabled and previous_model_versions and indexed_count == 0),
        "consentGranted": consent_granted,
        "cursor": (
            {
                "status": str(cursor_row["status"]),
                "lastIndexedSourceEpoch": int(cursor_row["last_indexed_source_epoch"]),
                "restoreIncarnation": int(cursor_row["restore_incarnation"]),
                "rebuildRequestedAt": (
                    cursor_row["rebuild_requested_at"].isoformat() if cursor_row["rebuild_requested_at"] else None
                ),
                "lastRebuiltAt": cursor_row["last_rebuilt_at"].isoformat() if cursor_row["last_rebuilt_at"] else None,
                "lastErrorCode": cursor_row["last_error_code"],
            }
            if cursor_row is not None
            else None
        ),
        "jobs": {
            "pending": counts["pending"],
            "processing": counts["processing"],
            "succeeded": counts["succeeded"],
            "rejectedStale": counts["rejected_stale"],
            "failed": counts["failed"],
            "deadLetter": counts["dead_letter"],
        },
        "indexedVectorCount": indexed_count,
        "latestReceipt": (
            {
                "outcome": str(latest_receipt["outcome"]),
                "reasonCode": latest_receipt["reason_code"],
                "recordedAt": latest_receipt["recorded_at"].isoformat(),
            }
            if latest_receipt is not None
            else None
        ),
    }


def request_semantic_reindex(db: Database, scope: Scope, *, task_id: str | None = None) -> dict[str, Any]:
    """Enqueue bounded reindex jobs ONLY for canonical active non-revoked/non-expired records."""
    allowed, reason = config.semantic_memory_availability_decision(profile=config.profile())
    if not allowed:
        raise CommandError(reason, 409)
    if task_id is not None and not is_uuid7(task_id):
        raise CommandError("MEMORY_SCOPE_DENIED", 404)
    _, model_version, _ = config.configured_embedding_provider_and_model()
    enqueued = 0

    with db.tx(tenant=scope.tenant_id) as c:
        if not _restore_ready(c):
            raise CommandError("MEMORY_RESTORE_RECONCILIATION_REQUIRED", 409)
        if not control.scope_active(c, scope.tenant_id, scope.user_id, scope.workspace_id):
            raise CommandError("MEMORY_SCOPE_DENIED", 404)
        c.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", (scope.user_id,))
        sc_row = c.execute("SELECT restore_incarnation FROM agent.schema_control WHERE singleton").fetchone()
        assert sc_row is not None
        restore_incarnation = int(sc_row["restore_incarnation"])

        if task_id is not None:
            _owner_scope(c, scope, task_id)
            task_ids = [task_id]
        else:
            task_rows = c.execute(
                "SELECT id FROM agent.tasks WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s",
                (scope.tenant_id, scope.user_id, scope.workspace_id),
            ).fetchall()
            task_ids = [str(r["id"]) for r in task_rows]

        for tid in task_ids:
            _bind(c, scope.tenant_id, scope.user_id, tid)
            ep_row = c.execute(
                "SELECT source_epoch FROM agent.memory_scope_epochs"
                " WHERE tenant_id=%s AND owner_user_id=%s AND task_id=%s",
                (scope.tenant_id, scope.user_id, tid),
            ).fetchone()
            if ep_row is None:
                continue
            cur_epoch = int(ep_row["source_epoch"])
            active_rows = c.execute(
                "SELECT id, revision FROM agent.memory_records"
                " WHERE tenant_id=%s AND owner_user_id=%s AND task_id=%s"
                "   AND revoked_at IS NULL AND expires_at > clock_timestamp()"
                " ORDER BY created_at DESC, id LIMIT 500",
                (scope.tenant_id, scope.user_id, tid),
            ).fetchall()
            if not active_rows:
                continue
            c.execute(
                "INSERT INTO agent.memory_index_cursors(tenant_id, owner_user_id, task_id, embedding_model_version,"
                " restore_incarnation, rebuild_requested_at, status, updated_at)"
                " VALUES (%s,%s,%s,%s,%s,now(),'rebuilding',now())"
                " ON CONFLICT (tenant_id, owner_user_id, task_id, embedding_model_version) DO UPDATE"
                " SET rebuild_requested_at=now(), restore_incarnation=excluded.restore_incarnation,"
                "     status='rebuilding', last_error_code=NULL, updated_at=now()",
                (scope.tenant_id, scope.user_id, tid, model_version, restore_incarnation),
            )
            for mr in active_rows:
                job_id = _enqueue_index_job(
                    c,
                    scope,
                    task_id=tid,
                    memory_id=str(mr["id"]),
                    job_kind="reindex",
                    target_revision=int(mr["revision"]),
                    target_source_epoch=cur_epoch,
                )
                if job_id is not None:
                    enqueued += 1
            record_audit(
                c,
                tenant_id=scope.tenant_id,
                action_code="memory.semantic_reindex_requested",
                target_type="task",
                subject_ref=scope.user_id,
                target_ref=tid,
                detail={"enqueued": enqueued, "modelVersion": model_version},
            )

    return {
        "schemaVersion": "1.0",
        "enqueued": enqueued,
        "status": "rebuilding" if enqueued > 0 else "idle",
        "embeddingModelVersion": model_version,
    }


def persist_candidates_to_canonical_memory(
    db: Database,
    scope: Scope,
    *,
    task_id: str,
    recipient: str,
    candidates: list[Any],
    ingest_put_fn: Any,
    consent_basis: str = "approved_setting",
    retention_days: int = 365,
    tombstone_log: Any = None,
) -> list[dict[str, Any]]:
    """Canonical A-01 bridge: encrypts extracted Mem0 facts via ingest_put_fn and persists into agent.memory_records + agent.memory_index_jobs."""
    from datetime import timedelta
    from hashlib import sha256

    now = datetime.now(UTC)
    expires = now + timedelta(days=max(1, int(retention_days)))
    persisted: list[dict[str, Any]] = []
    for cand in candidates:
        if getattr(cand, "rejection_reason", None) is not None:
            continue
        op = getattr(cand, "proposed_op", None)
        if op is not None and str(getattr(op, "value", op)).upper() == "NOOP":
            continue
        if not bool(getattr(cand, "consent_granted", False)):
            continue
        text = f"{getattr(cand, 'key', '')}: {getattr(cand, 'value', '')}".strip()
        if not text:
            continue
        digest = getattr(cand, "content_hash", "") or sha256(text.encode("utf-8")).hexdigest()[:24]
        art_id = str(ingest_put_fn(text, task_id, f"mem0:{digest}"))
        mem_id, epoch, created = create_memory_with_status(
            db,
            scope,
            task_id=task_id,
            source_ref=art_id,
            projection_ref=art_id,
            recipient=recipient,
            observed_at=now,
            expires_at=expires,
            consent_basis=consent_basis,
            idempotency_key=f"mem0:{task_id}:{digest}"[:200],
        )
        if created and tombstone_log is not None and hasattr(tombstone_log, "append_created"):
            tombstone_log.append_created(
                tenant_id=scope.tenant_id,
                owner_user_id=scope.user_id,
                task_id=task_id,
                memory_id=mem_id,
            )
        persisted.append(
            {
                "memoryId": mem_id,
                "artifactId": art_id,
                "epoch": epoch,
                "created": created,
                "key": str(getattr(cand, "key", "")),
            }
        )
    return persisted
