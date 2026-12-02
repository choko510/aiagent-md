"""PostgreSQL-backed device connection store bound to `agent.device_*` (`0033` + `0041`).

Only trusts `public_key` persisted at pairing approval in `agent.device_identities`;
never accepts self-asserted public keys. Updates `online`, `connection_generation`,
and `last_seen_at` in `agent.device_identities` across WSS connect/heartbeat/disconnect.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from contextlib import contextmanager
from typing import Any

import psycopg
from nacl.bindings import crypto_core_ed25519_is_valid_point
from nacl.exceptions import BadSignatureError, CryptoError
from nacl.signing import VerifyKey
from psycopg.rows import dict_row

from .connections import (
    CHALLENGE_TTL_MS,
    HEARTBEAT_DOMAIN,
    INT64_MAX,
    SESSION_TTL_MS,
    Challenge,
    ConnectionChannel,
    ConnectionRejected,
    Session,
    connection_proof_bytes,
)


def _require_uuid(value: str) -> uuid.UUID:
    try:
        parsed = uuid.UUID(str(value))
    except (ValueError, TypeError) as exc:
        raise ConnectionRejected() from exc
    if parsed.int == 0:
        raise ConnectionRejected()
    return parsed


class AgentPostgresDeviceStore:
    """Production/integration store connecting `DeviceWss` to `agent.device_*` tables."""

    def __init__(self, dsn_or_db: str | Any, *, restore_incarnation: int = 0) -> None:
        if type(restore_incarnation) is not int or not 0 <= restore_incarnation <= INT64_MAX:
            raise ValueError("invalid restore incarnation")
        if not isinstance(dsn_or_db, str) and not hasattr(dsn_or_db, "tx"):
            raise ValueError("dsn_or_db must be a DSN string or Database instance")
        mixed_order = bytes([0x95]) + bytes([0x99]) * 31
        if crypto_core_ed25519_is_valid_point(bytes(32)) or crypto_core_ed25519_is_valid_point(mixed_order):
            raise RuntimeError("UNSAFE_ED25519_BACKEND")
        self._dsn = dsn_or_db if isinstance(dsn_or_db, str) else None
        self._db = None if isinstance(dsn_or_db, str) else dsn_or_db
        self._restore = restore_incarnation

    @contextmanager
    def _tx(self, tenant: str, owner: str) -> Any:
        _require_uuid(tenant)
        _require_uuid(owner)
        if self._db is not None:
            with self._db.tx(tenant=tenant) as conn:
                conn.execute("SELECT set_config('lock_timeout', '2s', true)")
                conn.execute("SELECT set_config('statement_timeout', '5s', true)")
                conn.execute("SELECT set_config('aiagent.tenant_id', %s, true)", (tenant,))
                conn.execute("SELECT set_config('aiagent.owner_id', %s, true)", (owner,))
                yield conn
        else:
            assert self._dsn is not None
            with (
                psycopg.connect(self._dsn, autocommit=True, row_factory=dict_row, connect_timeout=5) as conn,
                conn.transaction(),
            ):
                conn.execute("SELECT set_config('lock_timeout', '2s', true)")
                conn.execute("SELECT set_config('statement_timeout', '5s', true)")
                conn.execute("SELECT set_config('aiagent.tenant_id', %s, true)", (tenant,))
                conn.execute("SELECT set_config('aiagent.owner_id', %s, true)", (owner,))
                yield conn

    @staticmethod
    def _now_ms(conn: Any) -> int:
        row = conn.execute("SELECT floor(extract(epoch from clock_timestamp()) * 1000)::bigint AS n").fetchone()
        return int(row["n"])

    def challenge(
        self, tenant_hint: str, owner_hint: str, identity_id: uuid.UUID, channel: ConnectionChannel
    ) -> Challenge:
        if not channel._bind(tenant_hint, owner_hint, identity_id):
            raise ConnectionRejected()
        if not channel._consume_challenge_budget():
            raise ConnectionRejected()
        result: Challenge | None = None
        with self._tx(tenant_hint, owner_hint) as conn:
            identity = conn.execute(
                "SELECT * FROM agent.device_identities WHERE tenant_id=%s AND owner_user_id=%s AND id=%s FOR UPDATE",
                (tenant_hint, owner_hint, str(identity_id)),
            ).fetchone()
            if identity is not None and (identity["revoked"] or identity["emergency_stopped"]):
                conn.execute(
                    "UPDATE agent.device_connection_sessions SET valid=false, updated_at=now()"
                    " WHERE tenant_id=%s AND identity_id=%s AND valid=true",
                    (tenant_hint, str(identity_id)),
                )
            elif identity is not None:
                conn.execute(
                    "UPDATE agent.device_connection_sessions SET valid=false, updated_at=now()"
                    " WHERE tenant_id=%s AND identity_id=%s AND valid=true"
                    " AND (restore_incarnation <> %s OR revocation_generation <> %s)",
                    (
                        tenant_hint,
                        str(identity_id),
                        identity["authority_incarnation"],
                        identity["revocation_generation"],
                    ),
                )
            now = self._now_ms(conn)
            pub = bytes(identity["public_key"]) if identity is not None and identity["public_key"] is not None else b""
            bind = (
                bytes(identity["binding_digest"])
                if identity is not None and identity["binding_digest"] is not None
                else b""
            )
            if (
                identity is not None
                and channel._active(tenant_hint, owner_hint, identity_id)
                and not identity["revoked"]
                and not identity["emergency_stopped"]
                and len(pub) == 32
                and len(bind) == 32
                and crypto_core_ed25519_is_valid_point(pub)
                and int(identity["connection_generation"]) < INT64_MAX
                and int(identity["authority_incarnation"]) <= self._restore
            ):
                next_generation = int(identity["connection_generation"]) + 1
                pending = conn.execute(
                    "SELECT * FROM agent.device_connection_challenges"
                    " WHERE tenant_id=%s AND identity_id=%s AND channel_digest=%s FOR UPDATE",
                    (tenant_hint, str(identity_id), channel._digest),
                ).fetchone()
                if pending is not None and int(pending["issued_ms"]) > now:
                    result = None
                elif (
                    pending is not None
                    and not pending["used"]
                    and int(pending["expires_ms"]) > now
                    and int(pending["generation"]) == next_generation
                    and hmac.compare_digest(bytes(pending["channel_digest"]), channel._digest)
                    and int(pending["restore_incarnation"]) == self._restore
                    and int(pending["revocation_generation"]) == int(identity["revocation_generation"])
                ):
                    result = Challenge(
                        bytes(pending["nonce"]),
                        bytes(pending["channel_digest"]),
                        int(pending["generation"]),
                        int(pending["issued_ms"]),
                        int(pending["expires_ms"]),
                    )
                else:
                    conn.execute(
                        "DELETE FROM agent.device_connection_challenges"
                        " WHERE tenant_id=%s AND identity_id=%s AND expires_ms<=%s",
                        (tenant_hint, str(identity_id), now),
                    )
                    count = int(
                        conn.execute(
                            "SELECT count(*) AS n FROM agent.device_connection_challenges"
                            " WHERE tenant_id=%s AND identity_id=%s",
                            (tenant_hint, str(identity_id)),
                        ).fetchone()["n"]
                    )
                    if pending is None and count >= 64:
                        result = channel._overflow(
                            next_generation, self._restore, int(identity["revocation_generation"]), now
                        )
                        if result is None:
                            raise ConnectionRejected()
                        return result
                    nonce = secrets.token_bytes(32)
                    conn.execute(
                        "INSERT INTO agent.device_connection_challenges"
                        " (tenant_id, owner_user_id, identity_id, nonce, channel_digest, generation,"
                        "  issued_ms, expires_ms, restore_incarnation, revocation_generation, used)"
                        " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,false)"
                        " ON CONFLICT (tenant_id, identity_id, channel_digest) DO UPDATE SET"
                        "  nonce=excluded.nonce, generation=excluded.generation, channel_digest=excluded.channel_digest,"
                        "  issued_ms=excluded.issued_ms, expires_ms=excluded.expires_ms,"
                        "  restore_incarnation=excluded.restore_incarnation,"
                        "  revocation_generation=excluded.revocation_generation, used=false",
                        (
                            tenant_hint,
                            owner_hint,
                            str(identity_id),
                            nonce,
                            channel._digest,
                            next_generation,
                            now,
                            now + CHALLENGE_TTL_MS,
                            self._restore,
                            int(identity["revocation_generation"]),
                        ),
                    )
                    result = Challenge(nonce, channel._digest, next_generation, now, now + CHALLENGE_TTL_MS)
        if result is None:
            raise ConnectionRejected()
        return result

    def authenticate(
        self, tenant_hint: str, owner_hint: str, identity_id: uuid.UUID, channel: ConnectionChannel, signature: bytes
    ) -> Session:
        result: Session | None = None
        with self._tx(tenant_hint, owner_hint) as conn:
            identity = conn.execute(
                "SELECT * FROM agent.device_identities WHERE tenant_id=%s AND owner_user_id=%s AND id=%s FOR UPDATE",
                (tenant_hint, owner_hint, str(identity_id)),
            ).fetchone()
            challenge = conn.execute(
                "SELECT * FROM agent.device_connection_challenges"
                " WHERE tenant_id=%s AND identity_id=%s AND channel_digest=%s FOR UPDATE",
                (tenant_hint, str(identity_id), channel._digest),
            ).fetchone()
            if challenge is None:
                overflow = channel._get_overflow()
                if overflow is not None:
                    pending, restore, revocation = overflow
                    challenge = {
                        "nonce": pending.nonce,
                        "channel_digest": pending.channel_digest,
                        "generation": pending.generation,
                        "issued_ms": pending.issued_ms,
                        "expires_ms": pending.expires_ms,
                        "restore_incarnation": restore,
                        "revocation_generation": revocation,
                        "used": False,
                    }
            now = self._now_ms(conn)
            if (
                identity is not None
                and channel._active(tenant_hint, owner_hint, identity_id)
                and challenge is not None
                and not identity["revoked"]
                and not identity["emergency_stopped"]
                and int(identity["authority_incarnation"]) <= self._restore
                and not challenge["used"]
                and int(challenge["issued_ms"]) <= now
                and int(challenge["expires_ms"]) > now
                and int(challenge["generation"]) == int(identity["connection_generation"]) + 1
                and int(challenge["restore_incarnation"]) == self._restore
                and int(challenge["revocation_generation"]) == int(identity["revocation_generation"])
                and hmac.compare_digest(bytes(challenge["channel_digest"]), channel._digest)
            ):
                try:
                    if not isinstance(signature, bytes) or len(signature) != 64:
                        raise ConnectionRejected()
                    if identity["public_key"] is None or identity["binding_digest"] is None:
                        raise ConnectionRejected()
                    public = bytes(identity["public_key"])
                    binding = bytes(identity["binding_digest"])
                    if len(public) != 32 or len(binding) != 32 or not crypto_core_ed25519_is_valid_point(public):
                        raise ConnectionRejected()
                    message = connection_proof_bytes(
                        binding,
                        public,
                        bytes(challenge["nonce"]),
                        bytes(challenge["channel_digest"]),
                        int(challenge["generation"]),
                        int(challenge["issued_ms"]),
                        int(challenge["expires_ms"]),
                    )
                    VerifyKey(public).verify(message, signature)
                except (ValueError, BadSignatureError, CryptoError, ConnectionRejected):
                    pass
                else:
                    token = secrets.token_bytes(32)
                    conn.execute(
                        "DELETE FROM agent.device_connection_challenges WHERE tenant_id=%s AND identity_id=%s",
                        (tenant_hint, str(identity_id)),
                    )
                    conn.execute(
                        "UPDATE agent.device_identities"
                        " SET connection_generation=%s, authority_incarnation=%s,"
                        "     online=true, last_seen_at=now(), updated_at=now()"
                        " WHERE tenant_id=%s AND owner_user_id=%s AND id=%s",
                        (int(challenge["generation"]), self._restore, tenant_hint, owner_hint, str(identity_id)),
                    )
                    conn.execute(
                        "INSERT INTO agent.device_connection_sessions"
                        " (tenant_id, owner_user_id, identity_id, generation, token_digest, channel_digest,"
                        "  expires_ms, last_heartbeat_ms, restore_incarnation, revocation_generation, valid)"
                        " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,true)"
                        " ON CONFLICT (tenant_id, identity_id) DO UPDATE SET"
                        "  generation=excluded.generation, token_digest=excluded.token_digest,"
                        "  channel_digest=excluded.channel_digest, expires_ms=excluded.expires_ms,"
                        "  last_heartbeat_ms=excluded.last_heartbeat_ms, heartbeat_sequence=0,"
                        "  restore_incarnation=excluded.restore_incarnation,"
                        "  revocation_generation=excluded.revocation_generation, valid=true, updated_at=now()",
                        (
                            tenant_hint,
                            owner_hint,
                            str(identity_id),
                            int(challenge["generation"]),
                            hashlib.sha256(token).digest(),
                            channel._digest,
                            now + SESSION_TTL_MS,
                            now,
                            self._restore,
                            int(identity["revocation_generation"]),
                        ),
                    )
                    result = Session(token, int(challenge["generation"]), now + SESSION_TTL_MS)
        if result is None:
            raise ConnectionRejected()
        channel._clear_overflow()
        return result

    def signed_heartbeat(
        self,
        tenant: str,
        owner: str,
        identity_id: uuid.UUID,
        channel: ConnectionChannel,
        generation: int,
        token: bytes,
        sequence: int,
        signature: bytes,
    ) -> None:
        accepted = False
        with self._tx(tenant, owner) as conn:
            row = conn.execute(
                "SELECT i.revoked, i.emergency_stopped, i.revocation_generation AS current_revocation,"
                " i.connection_generation, i.authority_incarnation, i.public_key, i.binding_digest, s.*"
                " FROM agent.device_identities i"
                " JOIN agent.device_connection_sessions s"
                "  ON (i.tenant_id, i.owner_user_id, i.id) = (s.tenant_id, s.owner_user_id, s.identity_id)"
                " WHERE i.tenant_id=%s AND i.owner_user_id=%s AND i.id=%s FOR UPDATE OF i, s",
                (tenant, owner, str(identity_id)),
            ).fetchone()
            now = self._now_ms(conn)
            if (
                row is not None
                and channel._active(tenant, owner, identity_id)
                and type(generation) is int
                and type(sequence) is int
                and 0 < generation <= INT64_MAX
                and 0 < sequence <= INT64_MAX
                and isinstance(token, bytes)
                and len(token) == 32
                and isinstance(signature, bytes)
                and len(signature) == 64
                and row["valid"]
                and not row["revoked"]
                and not row["emergency_stopped"]
                and int(row["authority_incarnation"]) == self._restore
                and int(row["last_heartbeat_ms"]) <= now < int(row["expires_ms"])
                and int(row["generation"]) == generation == int(row["connection_generation"])
                and sequence == int(row["heartbeat_sequence"]) + 1
                and int(row["restore_incarnation"]) == self._restore
                and int(row["revocation_generation"]) == int(row["current_revocation"])
                and hmac.compare_digest(bytes(row["channel_digest"]), channel._digest)
                and hmac.compare_digest(hashlib.sha256(token).digest(), bytes(row["token_digest"]))
                and row["public_key"] is not None
                and row["binding_digest"] is not None
            ):
                pub = bytes(row["public_key"])
                bind = bytes(row["binding_digest"])
                message = (
                    HEARTBEAT_DOMAIN
                    + bind
                    + pub
                    + channel._digest
                    + generation.to_bytes(8, "big")
                    + sequence.to_bytes(8, "big")
                )
                try:
                    if len(pub) != 32 or not crypto_core_ed25519_is_valid_point(pub):
                        raise ConnectionRejected()
                    VerifyKey(pub).verify(message, signature)
                except (ValueError, BadSignatureError, CryptoError, ConnectionRejected):
                    pass
                else:
                    conn.execute(
                        "UPDATE agent.device_connection_sessions"
                        " SET last_heartbeat_ms=%s, heartbeat_sequence=%s, updated_at=now()"
                        " WHERE tenant_id=%s AND identity_id=%s",
                        (now, sequence, tenant, str(identity_id)),
                    )
                    conn.execute(
                        "UPDATE agent.device_identities"
                        " SET online=true, last_seen_at=now(), updated_at=now()"
                        " WHERE tenant_id=%s AND owner_user_id=%s AND id=%s",
                        (tenant, owner, str(identity_id)),
                    )
                    accepted = True
            elif row is not None and (
                row["revoked"]
                or row["emergency_stopped"]
                or int(row["restore_incarnation"]) != int(row["authority_incarnation"])
                or int(row["revocation_generation"]) != int(row["current_revocation"])
            ):
                conn.execute(
                    "UPDATE agent.device_connection_sessions SET valid=false, updated_at=now()"
                    " WHERE tenant_id=%s AND identity_id=%s AND valid=true",
                    (tenant, str(identity_id)),
                )
        if not accepted:
            raise ConnectionRejected()

    def disconnect(self, tenant_hint: str, owner_hint: str, identity_id: uuid.UUID, channel: ConnectionChannel) -> None:
        if not channel._close(tenant_hint, owner_hint, identity_id):
            raise ConnectionRejected()
        with self._tx(tenant_hint, owner_hint) as conn:
            identity = conn.execute(
                "SELECT id FROM agent.device_identities WHERE tenant_id=%s AND owner_user_id=%s AND id=%s FOR UPDATE",
                (tenant_hint, owner_hint, str(identity_id)),
            ).fetchone()
            if identity is None:
                return
            conn.execute(
                "UPDATE agent.device_connection_sessions SET valid=false, updated_at=now()"
                " WHERE tenant_id=%s AND identity_id=%s AND channel_digest=%s",
                (tenant_hint, str(identity_id), channel._digest),
            )
            conn.execute(
                "DELETE FROM agent.device_connection_challenges"
                " WHERE tenant_id=%s AND identity_id=%s AND channel_digest=%s",
                (tenant_hint, str(identity_id), channel._digest),
            )
            active = conn.execute(
                "SELECT 1 FROM agent.device_connection_sessions"
                " WHERE tenant_id=%s AND identity_id=%s AND valid=true LIMIT 1",
                (tenant_hint, str(identity_id)),
            ).fetchone()
            if active is None:
                conn.execute(
                    "UPDATE agent.device_identities SET online=false, updated_at=now()"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND id=%s",
                    (tenant_hint, owner_hint, str(identity_id)),
                )

    def device_id_for_identity(self, tenant: str, owner: str, identity_id: uuid.UUID) -> uuid.UUID | None:
        with self._tx(tenant, owner) as conn:
            row = conn.execute(
                "SELECT device_id FROM agent.device_identities WHERE tenant_id=%s AND owner_user_id=%s AND id=%s",
                (tenant, owner, str(identity_id)),
            ).fetchone()
            if row is None:
                return None
            raw = row["device_id"]
            return raw if isinstance(raw, uuid.UUID) else uuid.UUID(str(raw))

    def public_key_for_identity(self, tenant: str, owner: str, identity_id: uuid.UUID) -> bytes | None:
        """Return only the Ed25519 public key persisted in `agent.device_identities` at pairing approval."""
        with self._tx(tenant, owner) as conn:
            row = conn.execute(
                "SELECT public_key, revoked, emergency_stopped FROM agent.device_identities"
                " WHERE tenant_id=%s AND owner_user_id=%s AND id=%s",
                (tenant, owner, str(identity_id)),
            ).fetchone()
            if row is None or row["revoked"] or row["emergency_stopped"] or row["public_key"] is None:
                return None
            pub = bytes(row["public_key"])
            if len(pub) != 32 or not crypto_core_ed25519_is_valid_point(pub):
                return None
            return pub
