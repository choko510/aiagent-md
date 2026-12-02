"""Connector Framework storage port (In-Memory & PostgreSQL with tenant/owner/workspace isolation).

Stores ONLY manifest metadata, connection status, opaque credential_ref metadata,
AEAD-encrypted sealed credential ciphertexts (never plaintext secrets!), and
single-use hashed OAuth PKCE state records.
"""

from __future__ import annotations

import threading
from datetime import datetime
from typing import Any, Literal, Protocol

from aiagent_core.db import Database
from aiagent_domain import uuid7
from psycopg.types.json import Jsonb

from .contracts import (
    ConnectionRecord,
    ConnectorError,
    ConnectorManifest,
    ConnectorScope,
    CredentialAccessError,
    CredentialRefMetadata,
    LifecycleStage,
    ManifestLifecycleRecord,
    ScopeViolationError,
    parse_iso_datetime,
    utc_now_iso,
)


class ConnectorStore(Protocol):
    def upsert_staged_manifest(
        self, scope: ConnectorScope, manifest: ConnectorManifest, *, now_iso: str | None = None
    ) -> ManifestLifecycleRecord: ...

    def get_manifest_record(
        self, scope: ConnectorScope, provider_id: str, *, version: str | None = None
    ) -> tuple[ConnectorManifest, ManifestLifecycleRecord] | None: ...

    def list_manifest_records(
        self, scope: ConnectorScope
    ) -> list[tuple[ConnectorManifest, ManifestLifecycleRecord]]: ...

    def transition_manifest_stage(
        self,
        scope: ConnectorScope,
        provider_id: str,
        version: str,
        *,
        from_stages: frozenset[LifecycleStage],
        to_stage: LifecycleStage,
        expected_digest: str,
        expected_revision: int | None = None,
        tos_approved: bool | None = None,
        reviewed_by: str | None = None,
        now_iso: str | None = None,
    ) -> ManifestLifecycleRecord: ...

    def revoke_manifest(
        self,
        scope: ConnectorScope,
        provider_id: str,
        *,
        version: str | None = None,
        quarantine: bool = False,
        now_iso: str | None = None,
    ) -> int: ...

    def upsert_connection(self, scope: ConnectorScope, conn: ConnectionRecord) -> ConnectionRecord: ...

    def get_connection(self, scope: ConnectorScope, provider_id: str) -> ConnectionRecord | None: ...

    def list_connections(self, scope: ConnectorScope) -> list[ConnectionRecord]: ...

    def update_connection_health(
        self,
        scope: ConnectorScope,
        provider_id: str,
        *,
        status: str | None = None,
        last_error_code: str | None = None,
        last_health_at: str | None = None,
        last_observed_at: str | None = None,
    ) -> ConnectionRecord | None: ...

    def put_sealed_credential(
        self,
        scope: ConnectorScope,
        meta: CredentialRefMetadata,
        sealed_nonce: bytes | None,
        sealed_ciphertext: bytes | None,
    ) -> CredentialRefMetadata: ...

    def get_sealed_credential(
        self, scope: ConnectorScope, credential_ref: str
    ) -> tuple[CredentialRefMetadata, bytes | None, bytes | None] | None: ...

    def cas_rotate_sealed_credential(
        self,
        scope: ConnectorScope,
        credential_ref: str,
        *,
        expected_version: int,
        new_meta: CredentialRefMetadata,
        sealed_nonce: bytes | None,
        sealed_ciphertext: bytes | None,
    ) -> CredentialRefMetadata: ...

    def revoke_credential_ref(
        self, scope: ConnectorScope, credential_ref: str, *, now_iso: str | None = None
    ) -> CredentialRefMetadata | None: ...

    def claim_refresh_slot(
        self,
        scope: ConnectorScope,
        credential_ref: str,
        *,
        expected_version: int,
        now_iso: str | None = None,
    ) -> tuple[str, CredentialRefMetadata, bytes | None, bytes | None]: ...

    def cas_set_credential_state(
        self,
        scope: ConnectorScope,
        credential_ref: str,
        *,
        expected_version: int,
        expected_states: frozenset[str],
        target_state: Literal["ACTIVE", "AUTH_REQUIRED"],
        bump_version: bool = True,
        now_iso: str | None = None,
    ) -> CredentialRefMetadata | None: ...

    def save_oauth_state(
        self,
        scope: ConnectorScope,
        *,
        state_token_sha256: str,
        provider_id: str,
        redirect_uri: str,
        requested_scopes: tuple[str, ...],
        code_challenge: str,
        code_challenge_method: str,
        sealed_verifier_nonce: bytes,
        sealed_verifier_ciphertext: bytes,
        key_version: str,
        expires_at: str,
        now_iso: str | None = None,
    ) -> None: ...

    def consume_oauth_state(
        self,
        scope: ConnectorScope,
        *,
        provider_id: str,
        state_token_sha256: str,
        now_iso: str | None = None,
    ) -> dict[str, Any] | None: ...


class InMemoryConnectorStore:
    """Thread-safe in-memory store strictly scoped by (tenant_id, owner_user_id, workspace_id)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._manifests: dict[tuple[str, str, str, str, str], tuple[ConnectorManifest, ManifestLifecycleRecord]] = {}
        self._connections: dict[tuple[str, str, str, str], ConnectionRecord] = {}
        self._credentials: dict[
            tuple[str, str, str, str], tuple[CredentialRefMetadata, bytes | None, bytes | None]
        ] = {}
        self._oauth_states: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    @staticmethod
    def _mkey(scope: ConnectorScope, provider_id: str, version: str) -> tuple[str, str, str, str, str]:
        return (scope.tenant_id, scope.owner_user_id, scope.workspace_id, provider_id, version)

    @staticmethod
    def _ckey(scope: ConnectorScope, provider_id: str) -> tuple[str, str, str, str]:
        return (scope.tenant_id, scope.owner_user_id, scope.workspace_id, provider_id)

    def upsert_staged_manifest(
        self, scope: ConnectorScope, manifest: ConnectorManifest, *, now_iso: str | None = None
    ) -> ManifestLifecycleRecord:
        ts = now_iso or utc_now_iso()
        key = self._mkey(scope, manifest.provider_id, manifest.version)
        with self._lock:
            existing = self._manifests.get(key)
            if existing is not None:
                _, prev = existing
                if prev.stage in ("revoked", "quarantined"):
                    raise ConnectorError("MANIFEST_REVOKED", "cannot restage revoked manifest", http_status=409)
                if prev.manifest_digest != manifest.release_digest:
                    raise ConnectorError(
                        "MANIFEST_DIGEST_CONFLICT", "version already staged with different digest", http_status=409
                    )
                return prev
            rec = ManifestLifecycleRecord(
                id=uuid7(),
                tenant_id=scope.tenant_id,
                owner_user_id=scope.owner_user_id,
                workspace_id=scope.workspace_id,
                provider_id=manifest.provider_id,
                version=manifest.version,
                manifest_digest=manifest.release_digest,
                stage="staged",
                activation_revision=0,
                revocation_epoch=0,
                tos_approved=manifest.compliance.tos_approved,
                compliance_expires_at=manifest.compliance.expires_at,
                created_at=ts,
                updated_at=ts,
            )
            self._manifests[key] = (manifest, rec)
            return rec

    def get_manifest_record(
        self, scope: ConnectorScope, provider_id: str, *, version: str | None = None
    ) -> tuple[ConnectorManifest, ManifestLifecycleRecord] | None:
        with self._lock:
            if version is not None:
                return self._manifests.get(self._mkey(scope, provider_id, version))
            matches = [
                pair
                for (t, u, w, p, _), pair in self._manifests.items()
                if (t, u, w, p) == (scope.tenant_id, scope.owner_user_id, scope.workspace_id, provider_id)
            ]
            if not matches:
                return None
            # Prefer published > activated > reviewed > staged, then highest activation_revision
            order = {
                "published": 4,
                "activated": 3,
                "reviewed": 2,
                "staged": 1,
                "disabled": 0,
                "revoked": -1,
                "quarantined": -2,
            }
            matches.sort(
                key=lambda pair: (order.get(pair[1].stage, -9), pair[1].activation_revision, pair[1].created_at),
                reverse=True,
            )
            return matches[0]

    def list_manifest_records(self, scope: ConnectorScope) -> list[tuple[ConnectorManifest, ManifestLifecycleRecord]]:
        with self._lock:
            out = [
                pair
                for (t, u, w, _, _), pair in self._manifests.items()
                if (t, u, w) == (scope.tenant_id, scope.owner_user_id, scope.workspace_id)
            ]
            out.sort(key=lambda pair: (pair[1].provider_id, pair[1].version))
            return out

    def transition_manifest_stage(
        self,
        scope: ConnectorScope,
        provider_id: str,
        version: str,
        *,
        from_stages: frozenset[LifecycleStage],
        to_stage: LifecycleStage,
        expected_digest: str,
        expected_revision: int | None = None,
        tos_approved: bool | None = None,
        reviewed_by: str | None = None,
        now_iso: str | None = None,
    ) -> ManifestLifecycleRecord:
        ts = now_iso or utc_now_iso()
        key = self._mkey(scope, provider_id, version)
        with self._lock:
            pair = self._manifests.get(key)
            if pair is None:
                raise ScopeViolationError("CONNECTOR_MANIFEST_NOT_FOUND", "manifest not found for scope")
            manifest, rec = pair
            if rec.manifest_digest != expected_digest:
                raise ConnectorError("MANIFEST_DIGEST_MISMATCH", "expected_digest mismatch", http_status=409)
            if rec.stage not in from_stages:
                raise ConnectorError(
                    "INVALID_MANIFEST_TRANSITION", f"cannot transition from {rec.stage} to {to_stage}", http_status=409
                )
            if expected_revision is not None and rec.activation_revision != expected_revision:
                raise ConnectorError("ACTIVATION_REVISION_CONFLICT", "expected_revision mismatch", http_status=409)
            next_rev = (
                rec.activation_revision + 1
                if to_stage in ("activated", "published", "disabled")
                else rec.activation_revision
            )
            updated = rec.model_copy(
                update={
                    "stage": to_stage,
                    "activation_revision": next_rev,
                    "tos_approved": rec.tos_approved if tos_approved is None else tos_approved,
                    "reviewed_by": reviewed_by if reviewed_by is not None else rec.reviewed_by,
                    "reviewed_at": ts if reviewed_by is not None else rec.reviewed_at,
                    "updated_at": ts,
                }
            )
            self._manifests[key] = (manifest, updated)
            return updated

    def revoke_manifest(
        self,
        scope: ConnectorScope,
        provider_id: str,
        *,
        version: str | None = None,
        quarantine: bool = False,
        now_iso: str | None = None,
    ) -> int:
        ts = now_iso or utc_now_iso()
        target_stage: LifecycleStage = "quarantined" if quarantine else "revoked"
        count = 0
        with self._lock:
            for k, (manifest, rec) in list(self._manifests.items()):
                if (rec.tenant_id, rec.owner_user_id, rec.workspace_id, rec.provider_id) != (
                    scope.tenant_id,
                    scope.owner_user_id,
                    scope.workspace_id,
                    provider_id,
                ):
                    continue
                if version is not None and rec.version != version:
                    continue
                self._manifests[k] = (
                    manifest,
                    rec.model_copy(
                        update={
                            "stage": target_stage,
                            "revocation_epoch": rec.revocation_epoch + 1,
                            "updated_at": ts,
                        }
                    ),
                )
                count += 1
        return count

    def upsert_connection(self, scope: ConnectorScope, conn: ConnectionRecord) -> ConnectionRecord:
        if (conn.tenant_id, conn.owner_user_id, conn.workspace_id) != (
            scope.tenant_id,
            scope.owner_user_id,
            scope.workspace_id,
        ):
            raise ScopeViolationError("CONNECTOR_SCOPE_MISMATCH")
        key = self._ckey(scope, conn.provider_id)
        with self._lock:
            self._connections[key] = conn
            return conn

    def get_connection(self, scope: ConnectorScope, provider_id: str) -> ConnectionRecord | None:
        with self._lock:
            return self._connections.get(self._ckey(scope, provider_id))

    def list_connections(self, scope: ConnectorScope) -> list[ConnectionRecord]:
        with self._lock:
            return [
                conn
                for (t, u, w, _), conn in sorted(self._connections.items())
                if (t, u, w) == (scope.tenant_id, scope.owner_user_id, scope.workspace_id)
            ]

    def update_connection_health(
        self,
        scope: ConnectorScope,
        provider_id: str,
        *,
        status: str | None = None,
        last_error_code: str | None = None,
        last_health_at: str | None = None,
        last_observed_at: str | None = None,
    ) -> ConnectionRecord | None:
        key = self._ckey(scope, provider_id)
        with self._lock:
            conn = self._connections.get(key)
            if conn is None:
                return None
            updates: dict[str, Any] = {"updated_at": utc_now_iso()}
            if status is not None:
                updates["status"] = status
            if last_error_code is not None or status == "active":
                updates["last_error_code"] = last_error_code
            if last_health_at is not None:
                updates["last_health_at"] = last_health_at
            if last_observed_at is not None:
                updates["last_observed_at"] = last_observed_at
            updated = conn.model_copy(update=updates)
            self._connections[key] = updated
            return updated

    def put_sealed_credential(
        self,
        scope: ConnectorScope,
        meta: CredentialRefMetadata,
        sealed_nonce: bytes | None,
        sealed_ciphertext: bytes | None,
    ) -> CredentialRefMetadata:
        if (meta.tenant_id, meta.owner_user_id, meta.workspace_id) != (
            scope.tenant_id,
            scope.owner_user_id,
            scope.workspace_id,
        ):
            raise ScopeViolationError("CREDENTIAL_SCOPE_MISMATCH")
        key = self._ckey(scope, meta.credential_ref)
        with self._lock:
            self._credentials[key] = (meta, sealed_nonce, sealed_ciphertext)
            return meta

    def get_sealed_credential(
        self, scope: ConnectorScope, credential_ref: str
    ) -> tuple[CredentialRefMetadata, bytes | None, bytes | None] | None:
        with self._lock:
            return self._credentials.get(self._ckey(scope, credential_ref))

    def cas_rotate_sealed_credential(
        self,
        scope: ConnectorScope,
        credential_ref: str,
        *,
        expected_version: int,
        new_meta: CredentialRefMetadata,
        sealed_nonce: bytes | None,
        sealed_ciphertext: bytes | None,
    ) -> CredentialRefMetadata:
        key = self._ckey(scope, credential_ref)
        with self._lock:
            existing = self._credentials.get(key)
            if existing is None:
                raise ScopeViolationError("CREDENTIAL_NOT_FOUND")
            old_meta, _, _ = existing
            if old_meta.state == "REVOKED":
                raise ConnectorError("AUTH_REVOKED", "cannot rotate revoked credential", http_status=401)
            if old_meta.secret_version != expected_version:
                raise ConnectorError("CREDENTIAL_VERSION_CONFLICT", "credential version mismatch", http_status=409)
            self._credentials[key] = (new_meta, sealed_nonce, sealed_ciphertext)
            return new_meta

    def revoke_credential_ref(
        self, scope: ConnectorScope, credential_ref: str, *, now_iso: str | None = None
    ) -> CredentialRefMetadata | None:
        ts = now_iso or utc_now_iso()
        key = self._ckey(scope, credential_ref)
        with self._lock:
            existing = self._credentials.get(key)
            if existing is None:
                return None
            meta, _, _ = existing
            revoked = meta.model_copy(
                update={
                    "state": "REVOKED",
                    "secret_version": meta.secret_version + 1,
                    "revoked_at": ts,
                    "updated_at": ts,
                }
            )
            self._credentials[key] = (revoked, None, None)
            return revoked

    def claim_refresh_slot(
        self,
        scope: ConnectorScope,
        credential_ref: str,
        *,
        expected_version: int,
        now_iso: str | None = None,
    ) -> tuple[str, CredentialRefMetadata, bytes | None, bytes | None]:
        ts = now_iso or utc_now_iso()
        key = self._ckey(scope, credential_ref)
        with self._lock:
            existing = self._credentials.get(key)
            if existing is None:
                raise CredentialAccessError("CREDENTIAL_NOT_FOUND", "credential unavailable", http_status=404)
            meta, nonce, ct = existing
            if meta.state == "REVOKED":
                raise CredentialAccessError("AUTH_REVOKED", "credential revoked", http_status=401)
            if meta.secret_version != expected_version:
                if meta.state == "ACTIVE":
                    return "ALREADY_ROTATED", meta, nonce, ct
                raise ConnectorError("CREDENTIAL_VERSION_CONFLICT", "credential version mismatch", http_status=409)
            if meta.state == "ROTATING":
                raise CredentialAccessError(
                    "REFRESH_IN_PROGRESS", "credential refresh already in progress", http_status=409
                )
            if meta.state != "ACTIVE":
                raise CredentialAccessError("AUTH_REQUIRED", "credential requires re-authentication", http_status=401)
            rotating = meta.model_copy(update={"state": "ROTATING", "updated_at": ts})
            self._credentials[key] = (rotating, nonce, ct)
            return "CLAIMED", rotating, nonce, ct

    def cas_set_credential_state(
        self,
        scope: ConnectorScope,
        credential_ref: str,
        *,
        expected_version: int,
        expected_states: frozenset[str],
        target_state: Literal["ACTIVE", "AUTH_REQUIRED"],
        bump_version: bool = True,
        now_iso: str | None = None,
    ) -> CredentialRefMetadata | None:
        ts = now_iso or utc_now_iso()
        key = self._ckey(scope, credential_ref)
        with self._lock:
            existing = self._credentials.get(key)
            if existing is None:
                return None
            meta, nonce, ct = existing
            if meta.state == "REVOKED" or meta.state not in expected_states or meta.secret_version != expected_version:
                return None
            next_ver = meta.secret_version + (1 if bump_version else 0)
            updated = meta.model_copy(update={"state": target_state, "secret_version": next_ver, "updated_at": ts})
            self._credentials[key] = (updated, nonce, ct)
            return updated

    def save_oauth_state(
        self,
        scope: ConnectorScope,
        *,
        state_token_sha256: str,
        provider_id: str,
        redirect_uri: str,
        requested_scopes: tuple[str, ...],
        code_challenge: str,
        code_challenge_method: str,
        sealed_verifier_nonce: bytes,
        sealed_verifier_ciphertext: bytes,
        key_version: str,
        expires_at: str,
        now_iso: str | None = None,
    ) -> None:
        ts = now_iso or utc_now_iso()
        key = (scope.tenant_id, scope.owner_user_id, scope.workspace_id, state_token_sha256)
        with self._lock:
            self._oauth_states[key] = {
                "tenant_id": scope.tenant_id,
                "owner_user_id": scope.owner_user_id,
                "workspace_id": scope.workspace_id,
                "provider_id": provider_id,
                "redirect_uri": redirect_uri,
                "requested_scopes": requested_scopes,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
                "sealed_verifier_nonce": sealed_verifier_nonce,
                "sealed_verifier_ciphertext": sealed_verifier_ciphertext,
                "key_version": key_version,
                "created_at": ts,
                "expires_at": expires_at,
                "consumed_at": None,
            }

    def consume_oauth_state(
        self,
        scope: ConnectorScope,
        *,
        provider_id: str,
        state_token_sha256: str,
        now_iso: str | None = None,
    ) -> dict[str, Any] | None:
        ts = now_iso or utc_now_iso()
        now_dt = parse_iso_datetime(ts, field_name="now_iso")
        key = (scope.tenant_id, scope.owner_user_id, scope.workspace_id, state_token_sha256)
        with self._lock:
            row = self._oauth_states.get(key)
            if row is None or row["provider_id"] != provider_id or row["consumed_at"] is not None:
                return None
            exp_dt = parse_iso_datetime(str(row["expires_at"]), field_name="expires_at")
            if now_dt >= exp_dt:
                return None
            row["consumed_at"] = ts
            return dict(row)


class PostgresConnectorStore:
    """PostgreSQL store using RLS + explicit (tenant_id, owner_user_id, workspace_id) predicates."""

    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def _dt_iso(val: Any) -> str:
        if isinstance(val, datetime):
            return val.isoformat().replace("+00:00", "Z")
        return str(val)

    def _row_to_manifest(self, row: dict[str, Any]) -> tuple[ConnectorManifest, ManifestLifecycleRecord]:
        manifest = ConnectorManifest.model_validate(dict(row["manifest_json"]))
        rec = ManifestLifecycleRecord(
            id=str(row["id"]),
            tenant_id=str(row["tenant_id"]),
            owner_user_id=str(row["owner_user_id"]),
            workspace_id=str(row["workspace_id"]),
            provider_id=str(row["provider_id"]),
            version=str(row["version"]),
            manifest_digest=str(row["manifest_digest"]),
            stage=row["stage"],
            activation_revision=int(row["activation_revision"]),
            revocation_epoch=int(row["revocation_epoch"]),
            tos_approved=bool(row["tos_approved"]),
            compliance_expires_at=self._dt_iso(row["compliance_expires_at"]),
            reviewed_by=str(row["reviewed_by"]) if row.get("reviewed_by") is not None else None,
            reviewed_at=self._dt_iso(row["reviewed_at"]) if row.get("reviewed_at") is not None else None,
            created_at=self._dt_iso(row["created_at"]),
            updated_at=self._dt_iso(row["updated_at"]),
        )
        return manifest, rec

    def _row_to_connection(self, row: dict[str, Any]) -> ConnectionRecord:
        return ConnectionRecord(
            id=str(row["id"]),
            tenant_id=str(row["tenant_id"]),
            owner_user_id=str(row["owner_user_id"]),
            workspace_id=str(row["workspace_id"]),
            provider_id=str(row["provider_id"]),
            credential_ref=str(row["credential_ref"]) if row.get("credential_ref") is not None else None,
            credential_type=row["credential_type"],
            bound_origin=str(row["bound_origin"]),
            granted_scopes=tuple(row.get("granted_scopes") or ()),
            status=row["status"],
            enabled=bool(row["enabled"]),
            last_error_code=str(row["last_error_code"]) if row.get("last_error_code") is not None else None,
            last_health_at=self._dt_iso(row["last_health_at"]) if row.get("last_health_at") is not None else None,
            last_observed_at=self._dt_iso(row["last_observed_at"]) if row.get("last_observed_at") is not None else None,
            version=int(row["version"]),
            created_at=self._dt_iso(row["created_at"]),
            updated_at=self._dt_iso(row["updated_at"]),
            revoked_at=self._dt_iso(row["revoked_at"]) if row.get("revoked_at") is not None else None,
        )

    def _row_to_cred_meta(self, row: dict[str, Any]) -> CredentialRefMetadata:
        return CredentialRefMetadata(
            credential_ref=str(row["credential_ref"]),
            tenant_id=str(row["tenant_id"]),
            owner_user_id=str(row["owner_user_id"]),
            workspace_id=str(row["workspace_id"]),
            provider_id=str(row["provider_id"]),
            credential_type=row["credential_type"],
            bound_origin=str(row["bound_origin"]),
            granted_scopes=tuple(row.get("granted_scopes") or ()),
            secret_version=int(row["secret_version"]),
            key_version=str(row["key_version"]),
            state=row["state"],
            expires_at=self._dt_iso(row["expires_at"]) if row.get("expires_at") is not None else None,
            created_at=self._dt_iso(row["created_at"]),
            updated_at=self._dt_iso(row["updated_at"]),
            revoked_at=self._dt_iso(row["revoked_at"]) if row.get("revoked_at") is not None else None,
        )

    def upsert_staged_manifest(
        self, scope: ConnectorScope, manifest: ConnectorManifest, *, now_iso: str | None = None
    ) -> ManifestLifecycleRecord:
        del now_iso
        rec_id = uuid7()
        with self.db.tx(tenant=scope.tenant_id) as c:
            row = c.execute(
                "SELECT * FROM agent.connector_manifests WHERE tenant_id=%s AND owner_user_id=%s"
                " AND workspace_id=%s AND provider_id=%s AND version=%s FOR UPDATE",
                (scope.tenant_id, scope.owner_user_id, scope.workspace_id, manifest.provider_id, manifest.version),
            ).fetchone()
            if row is not None:
                if row["stage"] in ("revoked", "quarantined"):
                    raise ConnectorError("MANIFEST_REVOKED", "cannot restage revoked manifest", http_status=409)
                if str(row["manifest_digest"]) != manifest.release_digest:
                    raise ConnectorError(
                        "MANIFEST_DIGEST_CONFLICT", "version already staged with different digest", http_status=409
                    )
                return self._row_to_manifest(row)[1]
            inserted = c.execute(
                "INSERT INTO agent.connector_manifests(tenant_id, id, owner_user_id, workspace_id, provider_id,"
                " version, manifest_digest, manifest_json, stage, activation_revision, revocation_epoch,"
                " tos_approved, compliance_expires_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'staged',0,0,%s,%s) RETURNING *",
                (
                    scope.tenant_id,
                    rec_id,
                    scope.owner_user_id,
                    scope.workspace_id,
                    manifest.provider_id,
                    manifest.version,
                    manifest.release_digest,
                    Jsonb(manifest.model_dump(mode="json")),
                    manifest.compliance.tos_approved,
                    manifest.compliance.expires_at,
                ),
            ).fetchone()
            assert inserted is not None
            return self._row_to_manifest(inserted)[1]

    def get_manifest_record(
        self, scope: ConnectorScope, provider_id: str, *, version: str | None = None
    ) -> tuple[ConnectorManifest, ManifestLifecycleRecord] | None:
        with self.db.tx(tenant=scope.tenant_id) as c:
            if version is not None:
                row = c.execute(
                    "SELECT * FROM agent.connector_manifests WHERE tenant_id=%s AND owner_user_id=%s"
                    " AND workspace_id=%s AND provider_id=%s AND version=%s",
                    (scope.tenant_id, scope.owner_user_id, scope.workspace_id, provider_id, version),
                ).fetchone()
                return self._row_to_manifest(row) if row is not None else None
            rows = c.execute(
                "SELECT * FROM agent.connector_manifests WHERE tenant_id=%s AND owner_user_id=%s"
                " AND workspace_id=%s AND provider_id=%s ORDER BY activation_revision DESC, created_at DESC",
                (scope.tenant_id, scope.owner_user_id, scope.workspace_id, provider_id),
            ).fetchall()
        if not rows:
            return None
        order = {
            "published": 4,
            "activated": 3,
            "reviewed": 2,
            "staged": 1,
            "disabled": 0,
            "revoked": -1,
            "quarantined": -2,
        }
        rows.sort(key=lambda r: (order.get(str(r["stage"]), -9), int(r["activation_revision"])), reverse=True)
        return self._row_to_manifest(rows[0])

    def list_manifest_records(self, scope: ConnectorScope) -> list[tuple[ConnectorManifest, ManifestLifecycleRecord]]:
        with self.db.tx(tenant=scope.tenant_id) as c:
            rows = c.execute(
                "SELECT * FROM agent.connector_manifests WHERE tenant_id=%s AND owner_user_id=%s"
                " AND workspace_id=%s ORDER BY provider_id, version",
                (scope.tenant_id, scope.owner_user_id, scope.workspace_id),
            ).fetchall()
        return [self._row_to_manifest(r) for r in rows]

    def transition_manifest_stage(
        self,
        scope: ConnectorScope,
        provider_id: str,
        version: str,
        *,
        from_stages: frozenset[LifecycleStage],
        to_stage: LifecycleStage,
        expected_digest: str,
        expected_revision: int | None = None,
        tos_approved: bool | None = None,
        reviewed_by: str | None = None,
        now_iso: str | None = None,
    ) -> ManifestLifecycleRecord:
        del now_iso
        with self.db.tx(tenant=scope.tenant_id) as c:
            row = c.execute(
                "SELECT * FROM agent.connector_manifests WHERE tenant_id=%s AND owner_user_id=%s"
                " AND workspace_id=%s AND provider_id=%s AND version=%s FOR UPDATE",
                (scope.tenant_id, scope.owner_user_id, scope.workspace_id, provider_id, version),
            ).fetchone()
            if row is None:
                raise ScopeViolationError("CONNECTOR_MANIFEST_NOT_FOUND")
            if str(row["manifest_digest"]) != expected_digest:
                raise ConnectorError("MANIFEST_DIGEST_MISMATCH", http_status=409)
            if row["stage"] not in from_stages:
                raise ConnectorError(
                    "INVALID_MANIFEST_TRANSITION",
                    f"cannot transition from {row['stage']} to {to_stage}",
                    http_status=409,
                )
            if expected_revision is not None and int(row["activation_revision"]) != expected_revision:
                raise ConnectorError("ACTIVATION_REVISION_CONFLICT", http_status=409)
            next_rev = int(row["activation_revision"]) + (
                1 if to_stage in ("activated", "published", "disabled") else 0
            )
            next_tos = bool(row["tos_approved"]) if tos_approved is None else tos_approved
            updated = c.execute(
                "UPDATE agent.connector_manifests SET stage=%s, activation_revision=%s, tos_approved=%s,"
                " reviewed_by=COALESCE(%s, reviewed_by),"
                " reviewed_at=CASE WHEN %s::text IS NOT NULL THEN clock_timestamp() ELSE reviewed_at END,"
                " updated_at=clock_timestamp()"
                " WHERE tenant_id=%s AND id=%s RETURNING *",
                (to_stage, next_rev, next_tos, reviewed_by, reviewed_by, scope.tenant_id, row["id"]),
            ).fetchone()
            assert updated is not None
            return self._row_to_manifest(updated)[1]

    def revoke_manifest(
        self,
        scope: ConnectorScope,
        provider_id: str,
        *,
        version: str | None = None,
        quarantine: bool = False,
        now_iso: str | None = None,
    ) -> int:
        del now_iso
        target_stage = "quarantined" if quarantine else "revoked"
        with self.db.tx(tenant=scope.tenant_id) as c:
            if version is not None:
                cur = c.execute(
                    "UPDATE agent.connector_manifests SET stage=%s, revocation_epoch=revocation_epoch+1,"
                    " updated_at=clock_timestamp() WHERE tenant_id=%s AND owner_user_id=%s"
                    " AND workspace_id=%s AND provider_id=%s AND version=%s",
                    (target_stage, scope.tenant_id, scope.owner_user_id, scope.workspace_id, provider_id, version),
                )
            else:
                cur = c.execute(
                    "UPDATE agent.connector_manifests SET stage=%s, revocation_epoch=revocation_epoch+1,"
                    " updated_at=clock_timestamp() WHERE tenant_id=%s AND owner_user_id=%s"
                    " AND workspace_id=%s AND provider_id=%s",
                    (target_stage, scope.tenant_id, scope.owner_user_id, scope.workspace_id, provider_id),
                )
            return cur.rowcount

    def upsert_connection(self, scope: ConnectorScope, conn: ConnectionRecord) -> ConnectionRecord:
        if (conn.tenant_id, conn.owner_user_id, conn.workspace_id) != (
            scope.tenant_id,
            scope.owner_user_id,
            scope.workspace_id,
        ):
            raise ScopeViolationError("CONNECTOR_SCOPE_MISMATCH")
        with self.db.tx(tenant=scope.tenant_id) as c:
            row = c.execute(
                "INSERT INTO agent.connector_connections(tenant_id, id, owner_user_id, workspace_id, provider_id,"
                " credential_ref, credential_type, bound_origin, granted_scopes, status, enabled, last_error_code,"
                " last_health_at, last_observed_at, version, revoked_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT (tenant_id, owner_user_id, workspace_id, provider_id) DO UPDATE SET"
                " credential_ref=EXCLUDED.credential_ref, credential_type=EXCLUDED.credential_type,"
                " bound_origin=EXCLUDED.bound_origin, granted_scopes=EXCLUDED.granted_scopes,"
                " status=EXCLUDED.status, enabled=EXCLUDED.enabled, last_error_code=EXCLUDED.last_error_code,"
                " last_health_at=EXCLUDED.last_health_at, last_observed_at=EXCLUDED.last_observed_at,"
                " version=agent.connector_connections.version+1, revoked_at=EXCLUDED.revoked_at,"
                " updated_at=clock_timestamp() RETURNING *",
                (
                    conn.tenant_id,
                    conn.id,
                    conn.owner_user_id,
                    conn.workspace_id,
                    conn.provider_id,
                    conn.credential_ref,
                    conn.credential_type,
                    conn.bound_origin,
                    list(conn.granted_scopes),
                    conn.status,
                    conn.enabled,
                    conn.last_error_code,
                    conn.last_health_at,
                    conn.last_observed_at,
                    conn.version,
                    conn.revoked_at,
                ),
            ).fetchone()
            assert row is not None
            return self._row_to_connection(row)

    def get_connection(self, scope: ConnectorScope, provider_id: str) -> ConnectionRecord | None:
        with self.db.tx(tenant=scope.tenant_id) as c:
            row = c.execute(
                "SELECT * FROM agent.connector_connections WHERE tenant_id=%s AND owner_user_id=%s"
                " AND workspace_id=%s AND provider_id=%s",
                (scope.tenant_id, scope.owner_user_id, scope.workspace_id, provider_id),
            ).fetchone()
        return self._row_to_connection(row) if row is not None else None

    def list_connections(self, scope: ConnectorScope) -> list[ConnectionRecord]:
        with self.db.tx(tenant=scope.tenant_id) as c:
            rows = c.execute(
                "SELECT * FROM agent.connector_connections WHERE tenant_id=%s AND owner_user_id=%s"
                " AND workspace_id=%s ORDER BY provider_id",
                (scope.tenant_id, scope.owner_user_id, scope.workspace_id),
            ).fetchall()
        return [self._row_to_connection(r) for r in rows]

    def update_connection_health(
        self,
        scope: ConnectorScope,
        provider_id: str,
        *,
        status: str | None = None,
        last_error_code: str | None = None,
        last_health_at: str | None = None,
        last_observed_at: str | None = None,
    ) -> ConnectionRecord | None:
        with self.db.tx(tenant=scope.tenant_id) as c:
            row = c.execute(
                "UPDATE agent.connector_connections SET"
                " status=COALESCE(%s, status),"
                " last_error_code=CASE WHEN %s::text='active' THEN NULL ELSE COALESCE(%s, last_error_code) END,"
                " last_health_at=COALESCE(%s, last_health_at),"
                " last_observed_at=COALESCE(%s, last_observed_at),"
                " updated_at=clock_timestamp()"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id=%s RETURNING *",
                (
                    status,
                    status,
                    last_error_code,
                    last_health_at,
                    last_observed_at,
                    scope.tenant_id,
                    scope.owner_user_id,
                    scope.workspace_id,
                    provider_id,
                ),
            ).fetchone()
        return self._row_to_connection(row) if row is not None else None

    def put_sealed_credential(
        self,
        scope: ConnectorScope,
        meta: CredentialRefMetadata,
        sealed_nonce: bytes | None,
        sealed_ciphertext: bytes | None,
    ) -> CredentialRefMetadata:
        if (meta.tenant_id, meta.owner_user_id, meta.workspace_id) != (
            scope.tenant_id,
            scope.owner_user_id,
            scope.workspace_id,
        ):
            raise ScopeViolationError("CREDENTIAL_SCOPE_MISMATCH")
        with self.db.tx(tenant=scope.tenant_id) as c:
            row = c.execute(
                "INSERT INTO agent.connector_credential_refs(tenant_id, credential_ref, owner_user_id,"
                " workspace_id, provider_id, credential_type, bound_origin, granted_scopes, secret_version,"
                " key_version, sealed_nonce, sealed_ciphertext, state, expires_at, revoked_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
                (
                    meta.tenant_id,
                    meta.credential_ref,
                    meta.owner_user_id,
                    meta.workspace_id,
                    meta.provider_id,
                    meta.credential_type,
                    meta.bound_origin,
                    list(meta.granted_scopes),
                    meta.secret_version,
                    meta.key_version,
                    sealed_nonce,
                    sealed_ciphertext,
                    meta.state,
                    meta.expires_at,
                    meta.revoked_at,
                ),
            ).fetchone()
            assert row is not None
            return self._row_to_cred_meta(row)

    def get_sealed_credential(
        self, scope: ConnectorScope, credential_ref: str
    ) -> tuple[CredentialRefMetadata, bytes | None, bytes | None] | None:
        with self.db.tx(tenant=scope.tenant_id) as c:
            row = c.execute(
                "SELECT * FROM agent.connector_credential_refs WHERE tenant_id=%s AND owner_user_id=%s"
                " AND workspace_id=%s AND credential_ref=%s",
                (scope.tenant_id, scope.owner_user_id, scope.workspace_id, credential_ref),
            ).fetchone()
        if row is None:
            return None
        nonce = bytes(row["sealed_nonce"]) if row.get("sealed_nonce") is not None else None
        cipher = bytes(row["sealed_ciphertext"]) if row.get("sealed_ciphertext") is not None else None
        return self._row_to_cred_meta(row), nonce, cipher

    def cas_rotate_sealed_credential(
        self,
        scope: ConnectorScope,
        credential_ref: str,
        *,
        expected_version: int,
        new_meta: CredentialRefMetadata,
        sealed_nonce: bytes | None,
        sealed_ciphertext: bytes | None,
    ) -> CredentialRefMetadata:
        with self.db.tx(tenant=scope.tenant_id) as c:
            existing = c.execute(
                "SELECT secret_version, state FROM agent.connector_credential_refs WHERE tenant_id=%s"
                " AND owner_user_id=%s AND workspace_id=%s AND credential_ref=%s FOR UPDATE",
                (scope.tenant_id, scope.owner_user_id, scope.workspace_id, credential_ref),
            ).fetchone()
            if existing is None:
                raise ScopeViolationError("CREDENTIAL_NOT_FOUND")
            if existing["state"] == "REVOKED":
                raise ConnectorError("AUTH_REVOKED", "cannot rotate revoked credential", http_status=401)
            if int(existing["secret_version"]) != expected_version:
                raise ConnectorError("CREDENTIAL_VERSION_CONFLICT", http_status=409)
            row = c.execute(
                "UPDATE agent.connector_credential_refs SET granted_scopes=%s, secret_version=%s,"
                " key_version=%s, sealed_nonce=%s, sealed_ciphertext=%s, state=%s, expires_at=%s,"
                " updated_at=clock_timestamp() WHERE tenant_id=%s AND owner_user_id=%s"
                " AND workspace_id=%s AND credential_ref=%s RETURNING *",
                (
                    list(new_meta.granted_scopes),
                    new_meta.secret_version,
                    new_meta.key_version,
                    sealed_nonce,
                    sealed_ciphertext,
                    new_meta.state,
                    new_meta.expires_at,
                    scope.tenant_id,
                    scope.owner_user_id,
                    scope.workspace_id,
                    credential_ref,
                ),
            ).fetchone()
            assert row is not None
            return self._row_to_cred_meta(row)

    def revoke_credential_ref(
        self, scope: ConnectorScope, credential_ref: str, *, now_iso: str | None = None
    ) -> CredentialRefMetadata | None:
        del now_iso
        with self.db.tx(tenant=scope.tenant_id) as c:
            row = c.execute(
                "UPDATE agent.connector_credential_refs SET state='REVOKED', secret_version=secret_version+1,"
                " sealed_nonce=NULL, sealed_ciphertext=NULL, revoked_at=clock_timestamp(), updated_at=clock_timestamp()"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND credential_ref=%s RETURNING *",
                (scope.tenant_id, scope.owner_user_id, scope.workspace_id, credential_ref),
            ).fetchone()
        return self._row_to_cred_meta(row) if row is not None else None

    def claim_refresh_slot(
        self,
        scope: ConnectorScope,
        credential_ref: str,
        *,
        expected_version: int,
        now_iso: str | None = None,
    ) -> tuple[str, CredentialRefMetadata, bytes | None, bytes | None]:
        del now_iso
        with self.db.tx(tenant=scope.tenant_id) as c:
            row = c.execute(
                "SELECT * FROM agent.connector_credential_refs WHERE tenant_id=%s AND owner_user_id=%s"
                " AND workspace_id=%s AND credential_ref=%s FOR UPDATE",
                (scope.tenant_id, scope.owner_user_id, scope.workspace_id, credential_ref),
            ).fetchone()
            if row is None:
                raise CredentialAccessError("CREDENTIAL_NOT_FOUND", "credential unavailable", http_status=404)
            meta = self._row_to_cred_meta(row)
            nonce = bytes(row["sealed_nonce"]) if row.get("sealed_nonce") is not None else None
            cipher = bytes(row["sealed_ciphertext"]) if row.get("sealed_ciphertext") is not None else None
            if meta.state == "REVOKED":
                raise CredentialAccessError("AUTH_REVOKED", "credential revoked", http_status=401)
            if meta.secret_version != expected_version:
                if meta.state == "ACTIVE":
                    return "ALREADY_ROTATED", meta, nonce, cipher
                raise ConnectorError("CREDENTIAL_VERSION_CONFLICT", "credential version mismatch", http_status=409)
            if meta.state == "ROTATING":
                raise CredentialAccessError(
                    "REFRESH_IN_PROGRESS", "credential refresh already in progress", http_status=409
                )
            if meta.state != "ACTIVE":
                raise CredentialAccessError("AUTH_REQUIRED", "credential requires re-authentication", http_status=401)
            updated = c.execute(
                "UPDATE agent.connector_credential_refs SET state='ROTATING', updated_at=clock_timestamp()"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND credential_ref=%s RETURNING *",
                (scope.tenant_id, scope.owner_user_id, scope.workspace_id, credential_ref),
            ).fetchone()
            assert updated is not None
            return "CLAIMED", self._row_to_cred_meta(updated), nonce, cipher

    def cas_set_credential_state(
        self,
        scope: ConnectorScope,
        credential_ref: str,
        *,
        expected_version: int,
        expected_states: frozenset[str],
        target_state: Literal["ACTIVE", "AUTH_REQUIRED"],
        bump_version: bool = True,
        now_iso: str | None = None,
    ) -> CredentialRefMetadata | None:
        del now_iso
        with self.db.tx(tenant=scope.tenant_id) as c:
            existing = c.execute(
                "SELECT secret_version, state FROM agent.connector_credential_refs WHERE tenant_id=%s"
                " AND owner_user_id=%s AND workspace_id=%s AND credential_ref=%s FOR UPDATE",
                (scope.tenant_id, scope.owner_user_id, scope.workspace_id, credential_ref),
            ).fetchone()
            if existing is None:
                return None
            if existing["state"] == "REVOKED" or existing["state"] not in expected_states:
                return None
            if int(existing["secret_version"]) != expected_version:
                return None
            next_ver = int(existing["secret_version"]) + (1 if bump_version else 0)
            row = c.execute(
                "UPDATE agent.connector_credential_refs SET state=%s, secret_version=%s, updated_at=clock_timestamp()"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND credential_ref=%s RETURNING *",
                (target_state, next_ver, scope.tenant_id, scope.owner_user_id, scope.workspace_id, credential_ref),
            ).fetchone()
            return self._row_to_cred_meta(row) if row is not None else None

    def save_oauth_state(
        self,
        scope: ConnectorScope,
        *,
        state_token_sha256: str,
        provider_id: str,
        redirect_uri: str,
        requested_scopes: tuple[str, ...],
        code_challenge: str,
        code_challenge_method: str,
        sealed_verifier_nonce: bytes,
        sealed_verifier_ciphertext: bytes,
        key_version: str,
        expires_at: str,
        now_iso: str | None = None,
    ) -> None:
        del now_iso
        with self.db.tx(tenant=scope.tenant_id) as c:
            c.execute(
                "INSERT INTO agent.connector_oauth_states(tenant_id, state_token_sha256, owner_user_id,"
                " workspace_id, provider_id, redirect_uri, requested_scopes, code_challenge,"
                " code_challenge_method, sealed_verifier_nonce, sealed_verifier_ciphertext, key_version, expires_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    scope.tenant_id,
                    state_token_sha256,
                    scope.owner_user_id,
                    scope.workspace_id,
                    provider_id,
                    redirect_uri,
                    list(requested_scopes),
                    code_challenge,
                    code_challenge_method,
                    sealed_verifier_nonce,
                    sealed_verifier_ciphertext,
                    key_version,
                    expires_at,
                ),
            )

    def consume_oauth_state(
        self,
        scope: ConnectorScope,
        *,
        provider_id: str,
        state_token_sha256: str,
        now_iso: str | None = None,
    ) -> dict[str, Any] | None:
        del now_iso
        with self.db.tx(tenant=scope.tenant_id) as c:
            row = c.execute(
                "UPDATE agent.connector_oauth_states SET consumed_at=clock_timestamp()"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id=%s"
                " AND state_token_sha256=%s AND consumed_at IS NULL AND expires_at > clock_timestamp() RETURNING *",
                (scope.tenant_id, scope.owner_user_id, scope.workspace_id, provider_id, state_token_sha256),
            ).fetchone()
        if row is None:
            return None
        return {
            "tenant_id": str(row["tenant_id"]),
            "owner_user_id": str(row["owner_user_id"]),
            "workspace_id": str(row["workspace_id"]),
            "provider_id": str(row["provider_id"]),
            "redirect_uri": str(row["redirect_uri"]),
            "requested_scopes": tuple(row.get("requested_scopes") or ()),
            "code_challenge": str(row["code_challenge"]),
            "code_challenge_method": str(row["code_challenge_method"]),
            "sealed_verifier_nonce": bytes(row["sealed_verifier_nonce"]),
            "sealed_verifier_ciphertext": bytes(row["sealed_verifier_ciphertext"]),
            "key_version": str(row["key_version"]),
            "expires_at": self._dt_iso(row["expires_at"]),
            "consumed_at": self._dt_iso(row["consumed_at"]),
        }
