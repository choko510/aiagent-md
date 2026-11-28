"""PostgreSQL-backed authority for the MCP adapter slice.

This is deliberately a standalone schema/bootstrap, not a numbered migration: migration
numbering is owned by the integration PR. Tests apply it to a disposable database and
exercise run tombstones, config epochs, pins and policy CAS with the real PostgreSQL row
locks, RLS policies and restart semantics.

It is opt-in for an admitted Run through `ToolGateway.submit_mcp` and the executor's
`admission` argument; production registration, migration numbering and the dynamic model
tool surface remain integration work.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from aiagent_core.db import Database
from aiagent_mcp_adapter.canonical import digest
from aiagent_mcp_adapter.contracts import RegistrySnapshot, ToolEntry, ToolRef, utc_now
from aiagent_mcp_adapter.errors import ErrorCode, McpError
from aiagent_mcp_adapter.registry_snapshot import RunPin, SnapshotKey, _entry_for
from psycopg.types.json import Jsonb

_DDL = Path(__file__).with_name("mcp_authority.sql").read_text(encoding="utf-8")


@dataclass(frozen=True)
class RunAdmission:
    tenant_id: str
    owner_user_id: str
    workspace_id: str
    task_id: str
    run_id: str
    lease_epoch: int
    goal_revision: int

    @classmethod
    def from_claim(cls, claim: Any, workspace_id: str) -> RunAdmission:
        return cls(
            tenant_id=claim.tenant_id,
            owner_user_id=claim.owner_user_id,
            workspace_id=workspace_id,
            task_id=claim.task_id,
            run_id=claim.run_id,
            lease_epoch=claim.lease_epoch,
            goal_revision=claim.goal_revision,
        )


def apply_schema(db: Database) -> None:
    """Apply the standalone fixture schema. A production bootstrap must use the migration runner."""
    with db.conn() as c:
        c.execute(_DDL)


class PostgresMcpAuthority:
    """Durable registry authority with run-wide tombstones and monotonic config epochs."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ---------------------------------------------------------------- run admission
    def admit_run(self, admission: RunAdmission) -> None:
        with self.db.tx(admission.tenant_id) as c:
            row = c.execute(
                "SELECT * FROM agent.mcp_run_authority WHERE run_id=%s FOR UPDATE",
                (admission.run_id,),
            ).fetchone()
            if row is None:
                c.execute(
                    "INSERT INTO agent.mcp_run_authority(run_id,tenant_id,owner_user_id,workspace_id,task_id,"
                    "lease_epoch,goal_revision,restore_incarnation,state) VALUES"
                    " (%s,%s,%s,%s,%s,%s,%s,%s,'ACTIVE')",
                    (
                        admission.run_id,
                        admission.tenant_id,
                        admission.owner_user_id,
                        admission.workspace_id,
                        admission.task_id,
                        admission.lease_epoch,
                        admission.goal_revision,
                        _restore_incarnation(c),
                    ),
                )
                return
            _assert_scope(row, admission)
            current_restore = _restore_incarnation(c)
            if int(row["restore_incarnation"]) != current_restore:
                c.execute(
                    "UPDATE agent.mcp_run_authority SET state='REVOKED', revoked_reason='restore_incarnation_changed',"
                    " restore_incarnation=%s, revision=revision+1, updated_at=clock_timestamp() WHERE run_id=%s",
                    (current_restore, admission.run_id),
                )
                c.execute(
                    "UPDATE agent.mcp_run_pins SET revoked=true WHERE run_id=%s AND revoked=false",
                    (admission.run_id,),
                )
                raise McpError(ErrorCode.POLICY_DENIED, "restore_incarnation_changed")
            if row["state"] != "ACTIVE":
                raise McpError(ErrorCode.POLICY_DENIED, f"run_{str(row['state']).lower()}")
            if admission.lease_epoch < int(row["lease_epoch"]) or admission.goal_revision < int(row["goal_revision"]):
                raise McpError(ErrorCode.BINDING_MISMATCH, "stale_run_admission")
            c.execute(
                "UPDATE agent.mcp_run_authority SET lease_epoch=%s, goal_revision=%s, revision=revision+1,"
                " updated_at=clock_timestamp() WHERE run_id=%s",
                (admission.lease_epoch, admission.goal_revision, admission.run_id),
            )

    def revoke_run(self, admission: RunAdmission, reason: str) -> None:
        """Stop the run for every current and future provider. Idempotent and irreversible."""
        with self.db.tx(admission.tenant_id) as c:
            row = c.execute(
                "SELECT * FROM agent.mcp_run_authority WHERE run_id=%s FOR UPDATE",
                (admission.run_id,),
            ).fetchone()
            if row is None:
                c.execute(
                    "INSERT INTO agent.mcp_run_authority(run_id,tenant_id,owner_user_id,workspace_id,task_id,"
                    "lease_epoch,goal_revision,restore_incarnation,state,revoked_reason)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'REVOKED',%s)",
                    (
                        admission.run_id,
                        admission.tenant_id,
                        admission.owner_user_id,
                        admission.workspace_id,
                        admission.task_id,
                        admission.lease_epoch,
                        admission.goal_revision,
                        _restore_incarnation(c),
                        reason[:500],
                    ),
                )
            else:
                _assert_scope(row, admission)
                c.execute(
                    "UPDATE agent.mcp_run_authority SET state='REVOKED', revoked_reason=%s,"
                    " revision=revision+1, updated_at=clock_timestamp() WHERE run_id=%s",
                    (reason[:500], admission.run_id),
                )
            c.execute(
                "UPDATE agent.mcp_run_pins SET revoked=true WHERE run_id=%s AND revoked=false",
                (admission.run_id,),
            )

    # ---------------------------------------------------------------- provider snapshots
    def publish(self, key: SnapshotKey, snapshot: RegistrySnapshot, *, expected_generation: int) -> RegistrySnapshot:
        if (snapshot.tenant_id, snapshot.owner_user_id, snapshot.provider_id) != (
            key.tenant_id,
            key.owner_user_id,
            key.provider_id,
        ):
            raise McpError(ErrorCode.BINDING_MISMATCH, "snapshot_scope_mismatch")
        if snapshot.is_expired():
            raise McpError(ErrorCode.SNAPSHOT_EXPIRED, "cannot_publish_expired_snapshot")
        with self.db.tx(key.tenant_id) as c:
            row = c.execute(
                "SELECT * FROM agent.mcp_provider_state WHERE tenant_id=%s AND owner_user_id=%s"
                " AND provider_id=%s FOR UPDATE",
                (key.tenant_id, key.owner_user_id, key.provider_id),
            ).fetchone()
            if row is not None and bool(row["revoked"]):
                raise McpError(ErrorCode.POLICY_DENIED, "provider_revoked")
            if row is None:
                if expected_generation != 0 or snapshot.generation != 1:
                    raise McpError(ErrorCode.BINDING_MISMATCH, "generation_cas_failed")
            else:
                if int(row["generation"]) != expected_generation:
                    raise McpError(ErrorCode.BINDING_MISMATCH, "generation_cas_failed")
                if snapshot.generation != int(row["generation"]) + 1:
                    raise McpError(ErrorCode.BINDING_MISMATCH, "generation_not_monotonic")
                if snapshot.invalidation_epoch != int(row["invalidation_epoch"]):
                    raise McpError(ErrorCode.BINDING_MISMATCH, "stale_scan_invalidation_epoch")
                if snapshot.config_epoch < int(row["config_epoch"]):
                    raise McpError(ErrorCode.BINDING_MISMATCH, "stale_config_epoch")
                changed = (
                    snapshot.surface_digest != row["surface_digest"]
                    or snapshot.endpoint_fingerprint != row["endpoint_fingerprint"]
                    or snapshot.credential_version != int(row["credential_version"])
                    or snapshot.policy_revision != int(row["policy_revision"])
                    or snapshot.protocol_revision != row["protocol_revision"]
                )
                if changed and snapshot.config_epoch <= int(row["config_epoch"]):
                    raise McpError(ErrorCode.BINDING_MISMATCH, "config_epoch_not_advanced")
                if changed or snapshot.config_epoch > int(row["config_epoch"]):
                    c.execute(
                        "UPDATE agent.mcp_run_pins SET revoked=true WHERE tenant_id=%s AND owner_user_id=%s"
                        " AND provider_id=%s AND revoked=false",
                        (key.tenant_id, key.owner_user_id, key.provider_id),
                    )
            c.execute(
                "INSERT INTO agent.mcp_snapshot_history(tenant_id,owner_user_id,provider_id,generation,snapshot)"
                " VALUES (%s,%s,%s,%s,%s)",
                (
                    key.tenant_id,
                    key.owner_user_id,
                    key.provider_id,
                    snapshot.generation,
                    Jsonb(snapshot.model_dump(mode="json")),
                ),
            )
            c.execute(
                "INSERT INTO agent.mcp_provider_state(tenant_id,owner_user_id,provider_id,generation,"
                "config_epoch,invalidation_epoch,surface_digest,endpoint_fingerprint,credential_version,"
                "policy_revision,protocol_revision,snapshot,expires_at,revoked) VALUES"
                " (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,false)"
                " ON CONFLICT (tenant_id,owner_user_id,provider_id) DO UPDATE SET"
                " generation=EXCLUDED.generation, config_epoch=EXCLUDED.config_epoch,"
                " invalidation_epoch=EXCLUDED.invalidation_epoch, surface_digest=EXCLUDED.surface_digest,"
                " endpoint_fingerprint=EXCLUDED.endpoint_fingerprint,"
                " credential_version=EXCLUDED.credential_version, policy_revision=EXCLUDED.policy_revision,"
                " protocol_revision=EXCLUDED.protocol_revision, snapshot=EXCLUDED.snapshot,"
                " expires_at=EXCLUDED.expires_at, revoked=false, updated_at=clock_timestamp()",
                (
                    key.tenant_id,
                    key.owner_user_id,
                    key.provider_id,
                    snapshot.generation,
                    snapshot.config_epoch,
                    snapshot.invalidation_epoch,
                    snapshot.surface_digest,
                    snapshot.endpoint_fingerprint,
                    snapshot.credential_version,
                    snapshot.policy_revision,
                    snapshot.protocol_revision,
                    Jsonb(snapshot.model_dump(mode="json")),
                    snapshot.expires_at,
                ),
            )
            return snapshot.model_copy(deep=True)

    def current(self, key: SnapshotKey, *, now: datetime | None = None) -> RegistrySnapshot | None:
        with self.db.tx(key.tenant_id) as c:
            row = c.execute(
                "SELECT snapshot FROM agent.mcp_provider_state WHERE tenant_id=%s AND owner_user_id=%s"
                " AND provider_id=%s",
                (key.tenant_id, key.owner_user_id, key.provider_id),
            ).fetchone()
        if row is None:
            return None
        snap = _snapshot(row["snapshot"])
        if snap.is_expired(now):
            return None
        return snap

    def provider_state(self, key: SnapshotKey) -> dict[str, Any] | None:
        with self.db.tx(key.tenant_id) as c:
            return c.execute(
                "SELECT * FROM agent.mcp_provider_state WHERE tenant_id=%s AND owner_user_id=%s AND provider_id=%s",
                (key.tenant_id, key.owner_user_id, key.provider_id),
            ).fetchone()

    def resolve(self, ref: ToolRef, *, now: datetime | None = None) -> ToolEntry:
        key = SnapshotKey(ref.tenant_id, ref.owner_user_id, ref.provider_id)
        with self.db.tx(key.tenant_id) as c:
            row = c.execute(
                "SELECT * FROM agent.mcp_provider_state WHERE tenant_id=%s AND owner_user_id=%s AND provider_id=%s",
                (key.tenant_id, key.owner_user_id, key.provider_id),
            ).fetchone()
        return _resolve_row(row, ref, now)

    # ---------------------------------------------------------------- pins
    def pin_run(
        self,
        admission: RunAdmission,
        snapshot: RegistrySnapshot,
        *,
        ttl_s: float = 600.0,
        now: datetime | None = None,
    ) -> RunPin:
        moment = now or utc_now()
        key = SnapshotKey(snapshot.tenant_id, snapshot.owner_user_id, snapshot.provider_id)
        with self.db.tx(admission.tenant_id) as c:
            run = c.execute(
                "SELECT * FROM agent.mcp_run_authority WHERE run_id=%s FOR UPDATE",
                (admission.run_id,),
            ).fetchone()
            _assert_admitted(run, admission, _restore_incarnation(c))
            provider = c.execute(
                "SELECT * FROM agent.mcp_provider_state WHERE tenant_id=%s AND owner_user_id=%s"
                " AND provider_id=%s FOR UPDATE",
                (key.tenant_id, key.owner_user_id, key.provider_id),
            ).fetchone()
            if provider is None or bool(provider["revoked"]):
                raise McpError(ErrorCode.SNAPSHOT_EXPIRED, "pinned_snapshot_missing")
            _assert_snapshot_current(provider, snapshot, moment)
            existing = c.execute(
                "SELECT * FROM agent.mcp_run_pins WHERE run_id=%s AND tenant_id=%s"
                " AND owner_user_id=%s AND provider_id=%s FOR UPDATE",
                (admission.run_id, key.tenant_id, key.owner_user_id, key.provider_id),
            ).fetchone()
            if existing is not None:
                if bool(existing["revoked"]):
                    raise McpError(ErrorCode.POLICY_DENIED, "run_revoked")
                if (
                    int(existing["generation"]) != snapshot.generation
                    or existing["surface_digest"] != snapshot.surface_digest
                    or existing["endpoint_fingerprint"] != snapshot.endpoint_fingerprint
                    or int(existing["config_epoch"]) != snapshot.config_epoch
                ):
                    raise McpError(ErrorCode.BINDING_MISMATCH, "run_pin_immutable")
                if moment >= existing["expires_at"]:
                    raise McpError(ErrorCode.SNAPSHOT_EXPIRED, "run_pin_expired")
                return _pin(existing)
            expires = moment + timedelta(seconds=ttl_s)
            c.execute(
                "INSERT INTO agent.mcp_run_pins(run_id,tenant_id,owner_user_id,provider_id,generation,"
                "surface_digest,policy_revision,credential_version,endpoint_fingerprint,config_epoch,"
                "invalidation_epoch,pinned_at,expires_at) VALUES"
                " (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    admission.run_id,
                    key.tenant_id,
                    key.owner_user_id,
                    key.provider_id,
                    snapshot.generation,
                    snapshot.surface_digest,
                    snapshot.policy_revision,
                    snapshot.credential_version,
                    snapshot.endpoint_fingerprint,
                    snapshot.config_epoch,
                    snapshot.invalidation_epoch,
                    moment,
                    expires,
                ),
            )
            return RunPin(
                run_id=admission.run_id,
                key=key,
                generation=snapshot.generation,
                surface_digest=snapshot.surface_digest,
                policy_revision=snapshot.policy_revision,
                credential_version=snapshot.credential_version,
                pinned_at=moment,
                expires_at=expires,
                endpoint_fingerprint=snapshot.endpoint_fingerprint,
                invalidation_epoch=snapshot.invalidation_epoch,
                config_epoch=snapshot.config_epoch,
            )

    def resolve_pinned(
        self,
        admission: RunAdmission,
        ref: ToolRef,
        *,
        now: datetime | None = None,
    ) -> ToolEntry:
        moment = now or utc_now()
        key = SnapshotKey(ref.tenant_id, ref.owner_user_id, ref.provider_id)
        with self.db.tx(admission.tenant_id) as c:
            run = c.execute(
                "SELECT * FROM agent.mcp_run_authority WHERE run_id=%s FOR UPDATE",
                (admission.run_id,),
            ).fetchone()
            _assert_admitted(run, admission, _restore_incarnation(c))
            pin = c.execute(
                "SELECT * FROM agent.mcp_run_pins WHERE run_id=%s AND tenant_id=%s"
                " AND owner_user_id=%s AND provider_id=%s",
                (admission.run_id, key.tenant_id, key.owner_user_id, key.provider_id),
            ).fetchone()
            if pin is None:
                raise McpError(ErrorCode.BINDING_MISMATCH, "run_not_pinned")
            if bool(pin["revoked"]):
                raise McpError(ErrorCode.POLICY_DENIED, "run_revoked")
            if moment >= pin["expires_at"]:
                raise McpError(ErrorCode.SNAPSHOT_EXPIRED, "run_pin_expired")
            if ref.generation != int(pin["generation"]):
                raise McpError(ErrorCode.STALE_TOOL_REF, "generation_mismatch")
            provider = c.execute(
                "SELECT * FROM agent.mcp_provider_state WHERE tenant_id=%s AND owner_user_id=%s AND provider_id=%s",
                (key.tenant_id, key.owner_user_id, key.provider_id),
            ).fetchone()
            if provider is None or bool(provider["revoked"]):
                raise McpError(ErrorCode.SNAPSHOT_EXPIRED, "pinned_snapshot_missing")
            if int(provider["config_epoch"]) != int(pin["config_epoch"]):
                raise McpError(ErrorCode.POLICY_DENIED, "config_epoch_changed")
            if int(provider["invalidation_epoch"]) != int(pin["invalidation_epoch"]):
                raise McpError(ErrorCode.POLICY_DENIED, "pin_invalidated_epoch")
            if provider["surface_digest"] != pin["surface_digest"]:
                raise McpError(ErrorCode.STALE_TOOL_REF, "surface_changed_since_pin")
            if provider["endpoint_fingerprint"] != pin["endpoint_fingerprint"]:
                raise McpError(ErrorCode.STALE_TOOL_REF, "endpoint_changed_since_pin")
            history = c.execute(
                "SELECT snapshot FROM agent.mcp_snapshot_history WHERE tenant_id=%s AND owner_user_id=%s"
                " AND provider_id=%s AND generation=%s",
                (key.tenant_id, key.owner_user_id, key.provider_id, pin["generation"]),
            ).fetchone()
            if history is None:
                raise McpError(ErrorCode.SNAPSHOT_EXPIRED, "pinned_snapshot_missing")
            pinned_snap = _snapshot(history["snapshot"])
            current_snap = _snapshot(provider["snapshot"])
            pinned_entry = _entry_for(pinned_snap, ref)
            current_entry = _entry_for(current_snap, ref)
            if (
                current_entry.tool_id != pinned_entry.tool_id
                or current_entry.source_name != pinned_entry.source_name
                or current_entry.descriptor_revision != pinned_entry.descriptor_revision
                or current_entry.schema_digest() != pinned_entry.schema_digest()
            ):
                raise McpError(ErrorCode.STALE_TOOL_REF, "tool_removed_or_changed")
            return pinned_entry

    # ---------------------------------------------------------------- revocation
    def invalidate_pins(self, key: SnapshotKey) -> int:
        with self.db.tx(key.tenant_id) as c:
            row = c.execute(
                "SELECT * FROM agent.mcp_provider_state WHERE tenant_id=%s AND owner_user_id=%s"
                " AND provider_id=%s FOR UPDATE",
                (key.tenant_id, key.owner_user_id, key.provider_id),
            ).fetchone()
            if row is None:
                raise McpError(ErrorCode.SNAPSHOT_EXPIRED, "provider_missing")
            nxt = int(row["invalidation_epoch"]) + 1
            c.execute(
                "UPDATE agent.mcp_provider_state SET invalidation_epoch=%s, updated_at=clock_timestamp()"
                " WHERE tenant_id=%s AND owner_user_id=%s AND provider_id=%s",
                (nxt, key.tenant_id, key.owner_user_id, key.provider_id),
            )
            cur = c.execute(
                "UPDATE agent.mcp_run_pins SET revoked=true WHERE tenant_id=%s AND owner_user_id=%s"
                " AND provider_id=%s AND revoked=false",
                (key.tenant_id, key.owner_user_id, key.provider_id),
            )
            return cur.rowcount

    def revoke_provider(self, key: SnapshotKey) -> None:
        with self.db.tx(key.tenant_id) as c:
            c.execute(
                "UPDATE agent.mcp_provider_state SET revoked=true, invalidation_epoch=invalidation_epoch+1,"
                " updated_at=clock_timestamp() WHERE tenant_id=%s AND owner_user_id=%s AND provider_id=%s",
                (key.tenant_id, key.owner_user_id, key.provider_id),
            )
            c.execute(
                "UPDATE agent.mcp_run_pins SET revoked=true WHERE tenant_id=%s AND owner_user_id=%s AND provider_id=%s",
                (key.tenant_id, key.owner_user_id, key.provider_id),
            )

    def unrevoke_provider(self, key: SnapshotKey) -> None:
        with self.db.tx(key.tenant_id) as c:
            c.execute(
                "UPDATE agent.mcp_provider_state SET revoked=false, invalidation_epoch=invalidation_epoch+1,"
                " updated_at=clock_timestamp() WHERE tenant_id=%s AND owner_user_id=%s AND provider_id=%s",
                (key.tenant_id, key.owner_user_id, key.provider_id),
            )

    # ---------------------------------------------------------------- policy CAS
    def policy_state(self, key: SnapshotKey) -> tuple[int, str]:
        with self.db.tx(key.tenant_id) as c:
            row = c.execute(
                "SELECT revision,digest FROM agent.mcp_policy_state WHERE tenant_id=%s"
                " AND owner_user_id=%s AND provider_id=%s",
                (key.tenant_id, key.owner_user_id, key.provider_id),
            ).fetchone()
        return (int(row["revision"]), str(row["digest"])) if row else (0, "")

    def install_policy_record(
        self,
        key: SnapshotKey,
        record: Mapping[str, Any],
        *,
        expected_revision: int,
        expected_digest: str,
    ) -> tuple[int, str]:
        """Append one server-digested policy record with a compare-and-swap on the provider set."""
        payload = {k: v for k, v in record.items() if k != "record_digest"}
        record_digest = digest(payload)
        body = {**payload, "record_digest": record_digest}
        tool_name = str(payload.get("tool_name", ""))
        if not tool_name:
            raise McpError(ErrorCode.POLICY_DENIED, "policy_tool_name_required")
        next_revision = expected_revision + 1
        with self.db.tx(key.tenant_id) as c:
            state = c.execute(
                "SELECT * FROM agent.mcp_policy_state WHERE tenant_id=%s AND owner_user_id=%s"
                " AND provider_id=%s FOR UPDATE",
                (key.tenant_id, key.owner_user_id, key.provider_id),
            ).fetchone()
            current_revision = int(state["revision"]) if state else 0
            current_digest = str(state["digest"]) if state else ""
            if current_revision != expected_revision or current_digest != expected_digest:
                raise McpError(ErrorCode.BINDING_MISMATCH, "policy_cas_conflict")
            if int(payload.get("policy_revision", 0)) != next_revision:
                raise McpError(ErrorCode.POLICY_DENIED, "policy_revision_mismatch")
            c.execute(
                "INSERT INTO agent.mcp_policy_records(tenant_id,owner_user_id,provider_id,tool_name,"
                " revision,digest,record) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (
                    key.tenant_id,
                    key.owner_user_id,
                    key.provider_id,
                    tool_name,
                    next_revision,
                    record_digest,
                    Jsonb(body),
                ),
            )
            rows = c.execute(
                "SELECT DISTINCT ON (tool_name) tool_name,digest FROM agent.mcp_policy_records"
                " WHERE tenant_id=%s AND owner_user_id=%s AND provider_id=%s"
                " ORDER BY tool_name,revision DESC",
                (key.tenant_id, key.owner_user_id, key.provider_id),
            ).fetchall()
            state_digest = _policy_set_digest(key.provider_id, next_revision, [str(row["digest"]) for row in rows])
            c.execute(
                "INSERT INTO agent.mcp_policy_state(tenant_id,owner_user_id,provider_id,revision,digest)"
                " VALUES (%s,%s,%s,%s,%s) ON CONFLICT (tenant_id,owner_user_id,provider_id) DO UPDATE"
                " SET revision=EXCLUDED.revision, digest=EXCLUDED.digest, updated_at=clock_timestamp()",
                (key.tenant_id, key.owner_user_id, key.provider_id, next_revision, state_digest),
            )
            return next_revision, state_digest


def _policy_set_digest(provider_id: str, revision: int, record_digests: list[str]) -> str:
    return digest(
        {
            "provider_id": provider_id,
            "revision": revision,
            "records": sorted(record_digests),
        }
    )


def _restore_incarnation(c: Any) -> int:
    row = c.execute("SELECT restore_incarnation FROM agent.schema_control WHERE singleton").fetchone()
    return int(row["restore_incarnation"]) if row is not None else 0


def _snapshot(raw: Any) -> RegistrySnapshot:
    if isinstance(raw, RegistrySnapshot):
        return raw
    if isinstance(raw, str):
        return RegistrySnapshot.model_validate_json(raw)
    return RegistrySnapshot.model_validate(raw)


def _assert_scope(row: Mapping[str, Any], admission: RunAdmission) -> None:
    if (
        str(row["tenant_id"]) != admission.tenant_id
        or str(row["owner_user_id"]) != admission.owner_user_id
        or str(row["workspace_id"]) != admission.workspace_id
        or str(row["task_id"]) != admission.task_id
    ):
        raise McpError(ErrorCode.BINDING_MISMATCH, "run_scope_mismatch")


def _assert_admitted(row: Mapping[str, Any] | None, admission: RunAdmission, restore_incarnation: int) -> None:
    if row is None:
        raise McpError(ErrorCode.BINDING_MISMATCH, "run_not_admitted")
    _assert_scope(row, admission)
    if row["state"] != "ACTIVE":
        raise McpError(ErrorCode.POLICY_DENIED, f"run_{str(row['state']).lower()}")
    if int(row["lease_epoch"]) != admission.lease_epoch or int(row["goal_revision"]) != admission.goal_revision:
        raise McpError(ErrorCode.BINDING_MISMATCH, "run_lease_mismatch")
    if int(row["restore_incarnation"]) != restore_incarnation:
        raise McpError(ErrorCode.POLICY_DENIED, "restore_incarnation_changed")


def _assert_snapshot_current(provider: Mapping[str, Any], snapshot: RegistrySnapshot, now: datetime) -> None:
    if (
        int(provider["generation"]) != snapshot.generation
        or provider["surface_digest"] != snapshot.surface_digest
        or provider["endpoint_fingerprint"] != snapshot.endpoint_fingerprint
        or int(provider["credential_version"]) != snapshot.credential_version
        or int(provider["policy_revision"]) != snapshot.policy_revision
        or int(provider["config_epoch"]) != snapshot.config_epoch
        or int(provider["invalidation_epoch"]) != snapshot.invalidation_epoch
    ):
        raise McpError(ErrorCode.SNAPSHOT_EXPIRED, "run_pin_requires_current_snapshot")
    if now >= provider["expires_at"] or snapshot.is_expired(now):
        raise McpError(ErrorCode.SNAPSHOT_EXPIRED, "snapshot_expired")


def _resolve_row(row: Mapping[str, Any] | None, ref: ToolRef, now: datetime | None) -> ToolEntry:
    if row is None:
        raise McpError(ErrorCode.SNAPSHOT_EXPIRED, "snapshot_missing_or_expired")
    if bool(row["revoked"]):
        raise McpError(ErrorCode.POLICY_DENIED, "provider_revoked")
    snap = _snapshot(row["snapshot"])
    moment = now or utc_now()
    if snap.is_expired(moment) or int(row["generation"]) != ref.generation:
        raise McpError(ErrorCode.SNAPSHOT_EXPIRED, "snapshot_missing_or_expired")
    if int(row["invalidation_epoch"]) != snap.invalidation_epoch:
        raise McpError(ErrorCode.POLICY_DENIED, "pin_invalidated_epoch")
    return _entry_for(snap, ref)


def _pin(row: Mapping[str, Any]) -> RunPin:
    return RunPin(
        run_id=str(row["run_id"]),
        key=SnapshotKey(str(row["tenant_id"]), str(row["owner_user_id"]), str(row["provider_id"])),
        generation=int(row["generation"]),
        surface_digest=str(row["surface_digest"]),
        policy_revision=int(row["policy_revision"]),
        credential_version=int(row["credential_version"]),
        pinned_at=row["pinned_at"],
        expires_at=row["expires_at"],
        endpoint_fingerprint=str(row["endpoint_fingerprint"]),
        invalidation_epoch=int(row["invalidation_epoch"]),
        config_epoch=int(row["config_epoch"]),
        revoked=bool(row["revoked"]),
    )
