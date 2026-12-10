"""X-P08: PostgreSQL-backed X Credential Broker Adapter & Production Vault Key Guard.

Wraps `PostgresConnectorStore` (`agent.connector_credential_refs` + `agent.connector_connections`)
and `CredentialVaultCrypto` so X `session_ref` credentials and connection records survive
process restarts, share state across workers, and fail closed in production when vault keys
are missing (never minting silent ephemeral keys in production).
"""

from __future__ import annotations

import hmac
import threading
from datetime import UTC, datetime
from typing import Any, cast

from aiagent_core import config
from aiagent_domain import uuid7

from aiagent_connectors.contracts import (
    ConnectionRecord,
    ConnectorError,
    ConnectorScope,
    CredentialAccessError,
    CredentialRefMetadata,
    ScopeViolationError,
    utc_now_iso,
)
from aiagent_connectors.credentials import CredentialVaultCrypto, SecretMaterial
from aiagent_connectors.store import ConnectorStore
from aiagent_connectors.x_v2.contracts import XErrorCode, XProviderError, XProviderId

X_CREDENTIAL_ORIGIN = "https://x.com"
X_OFFICIAL_API_ORIGIN = "https://api.x.com"
UNOFFICIAL_X_PROVIDERS: frozenset[str] = frozenset({"twifork", "twscrape"})
SHARED_SESSION_PROVIDER_SCOPE = "x_unofficial_shared"
SHARED_SESSION_PROVIDERS: frozenset[str] = frozenset({"twifork", "twscrape", "x_unofficial_shared"})

_META_PREFIX_ACCT_ID = "x_acct_id:"
_META_PREFIX_ACCT_USER = "x_acct_user:"
_META_PREFIX_SESS_MODE = "x_sess_mode:"
_META_PREFIX_PURPOSE = "x_purpose:"


def _sanitize_meta_value(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = "".join(ch for ch in str(value).strip() if ch not in "\r\n\t ")
    return cleaned or None


def encode_x_connection_scopes(
    base_scopes: tuple[str, ...],
    *,
    connected_account_id: str | None = None,
    connected_username: str | None = None,
    session_mode: str | None = None,
    purpose: str | None = None,
) -> tuple[str, ...]:
    """Attach non-sensitive verified X account metadata tags to connection granted_scopes (R19-01)."""
    out: list[str] = [
        s
        for s in base_scopes
        if not s.startswith(
            (_META_PREFIX_ACCT_ID, _META_PREFIX_ACCT_USER, _META_PREFIX_SESS_MODE, _META_PREFIX_PURPOSE)
        )
    ]
    aid = _sanitize_meta_value(connected_account_id)
    if aid:
        out.append(f"{_META_PREFIX_ACCT_ID}{aid}")
    uname = _sanitize_meta_value(connected_username)
    if uname:
        out.append(f"{_META_PREFIX_ACCT_USER}{uname}")
    smode = _sanitize_meta_value(session_mode)
    if smode:
        out.append(f"{_META_PREFIX_SESS_MODE}{smode}")
    purp = _sanitize_meta_value(purpose)
    if purp:
        out.append(f"{_META_PREFIX_PURPOSE}{purp}")
    return tuple(out)


def decode_x_connection_metadata(granted_scopes: tuple[str, ...] | list[str]) -> dict[str, str | None]:
    """Extract verified X account metadata tags from connection granted_scopes (R19-01)."""
    meta: dict[str, str | None] = {
        "connected_account_id": None,
        "connected_username": None,
        "session_mode": None,
        "purpose": None,
    }
    for s in granted_scopes:
        if not isinstance(s, str):
            continue
        if s.startswith(_META_PREFIX_ACCT_ID):
            meta["connected_account_id"] = s[len(_META_PREFIX_ACCT_ID) :] or None
        elif s.startswith(_META_PREFIX_ACCT_USER):
            meta["connected_username"] = s[len(_META_PREFIX_ACCT_USER) :] or None
        elif s.startswith(_META_PREFIX_SESS_MODE):
            meta["session_mode"] = s[len(_META_PREFIX_SESS_MODE) :] or None
        elif s.startswith(_META_PREFIX_PURPOSE):
            meta["purpose"] = s[len(_META_PREFIX_PURPOSE) :] or None
    return meta


OFFICIAL_API_PROVIDERS: frozenset[str] = frozenset({"official_x_api"})


def require_production_vault_crypto(*, allow_none_in_dev: bool = False) -> CredentialVaultCrypto | None:
    """Resolve `CredentialVaultCrypto` from env/file; fail closed in production when missing.

    Never mints an ephemeral random key outside `AIAGENT_PROFILE=test`.
    """
    prof = config.profile()
    try:
        crypto = CredentialVaultCrypto.from_env(allow_ephemeral_test_key=(prof == "test"))
    except Exception as exc:
        raise XProviderError(
            XErrorCode.BLOCKED_POLICY,
            f"CONNECTOR_VAULT_KEY_INVALID: {exc}",
        ) from exc
    if crypto is None:
        if prof == "production" or not allow_none_in_dev:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                "CONNECTOR_VAULT_KEY_MISSING",
            )
        return None
    return crypto


class PostgresXCredentialBrokerAdapter:
    """Durable X `session_ref` credential & connection store backed by `ConnectorStore`."""

    def __init__(
        self,
        *,
        store: ConnectorStore,
        crypto: CredentialVaultCrypto,
    ) -> None:
        self._store = store
        self._crypto = crypto
        self._lock = threading.Lock()
        # Tracks known credential_ref ownership locally to distinguish cross-tenant probes from missing refs.
        self._ref_owners: dict[str, tuple[str, str, str]] = {}

    @property
    def crypto(self) -> CredentialVaultCrypto:
        return self._crypto

    @property
    def store(self) -> ConnectorStore:
        return self._store

    def _scope(self, tenant_id: str, owner_id: str, workspace_id: str) -> ConnectorScope:
        return ConnectorScope(tenant_id=tenant_id, owner_user_id=owner_id, workspace_id=workspace_id)

    def store_pending_session_credential(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        provider_id: XProviderId,
        material: SecretMaterial,
        provider_scope: str | None = None,
        credential_ref: str | None = None,
        expires_at: str | None = None,
    ) -> CredentialRefMetadata:
        """Seal an unverified ('pending_verify') credential in Vault/PG without mutating live connector_connections."""
        if material.credential_type != "session_ref":
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"Expected session_ref SecretMaterial, got {material.credential_type!r}",
                provider_id=provider_id,
            )
        if provider_id not in UNOFFICIAL_X_PROVIDERS:
            raise XProviderError(
                XErrorCode.UNSUPPORTED_CAPABILITY,
                f"Session cookies are only supported for unofficial providers, not {provider_id!r}",
                provider_id=provider_id,
            )
        scope = self._scope(tenant_id, owner_id, workspace_id)
        eff_provider_scope = provider_scope or provider_id
        if eff_provider_scope not in {provider_id, SHARED_SESSION_PROVIDER_SCOPE} and not (
            provider_id in UNOFFICIAL_X_PROVIDERS and eff_provider_scope in UNOFFICIAL_X_PROVIDERS
        ):
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"Credential provider_scope {eff_provider_scope!r} is not permitted for {provider_id!r}",
                provider_id=provider_id,
            )
        ref = credential_ref or f"xcred_{uuid7()}"
        now_iso = utc_now_iso()
        secret_version = 1
        aad = self._crypto.aad_for_credential(
            scope,
            ref,
            eff_provider_scope,
            X_CREDENTIAL_ORIGIN,
            self._crypto.active_key_id,
            secret_version,
        )
        sealed_kv, nonce, ciphertext = self._crypto.seal(
            material.to_sealed_json(),
            aad,
        )
        meta = CredentialRefMetadata(
            credential_ref=ref,
            tenant_id=tenant_id,
            owner_user_id=owner_id,
            workspace_id=workspace_id,
            provider_id=eff_provider_scope,
            credential_type="session_ref",
            bound_origin=X_CREDENTIAL_ORIGIN,
            granted_scopes=("pending_verify",),
            secret_version=secret_version,
            key_version=sealed_kv,
            state="ACTIVE",
            expires_at=expires_at,
            created_at=now_iso,
            updated_at=now_iso,
            revoked_at=None,
        )
        stored_meta = self._store.put_sealed_credential(scope, meta, nonce, ciphertext)
        with self._lock:
            self._ref_owners[stored_meta.credential_ref] = (tenant_id, owner_id, workspace_id)
        return stored_meta

    def store_session_credential(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        provider_id: XProviderId,
        material: SecretMaterial,
        provider_scope: str | None = None,
        granted_scopes: tuple[str, ...] = ("read",),
        credential_ref: str | None = None,
        expected_version: int | None = None,
        expires_at: str | None = None,
        connected_account_id: str | None = None,
        connected_username: str | None = None,
        session_mode: str | None = None,
        purpose: str | None = None,
    ) -> tuple[CredentialRefMetadata, ConnectionRecord]:
        """Seal `SecretMaterial(credential_type='session_ref')` into Vault & upsert connection."""
        if material.credential_type != "session_ref":
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"Expected session_ref SecretMaterial, got {material.credential_type!r}",
                provider_id=provider_id,
            )

        scope = self._scope(tenant_id, owner_id, workspace_id)
        eff_provider_scope = provider_scope or provider_id
        now_iso = utc_now_iso()
        ref = credential_ref or f"xcred_{uuid7()}"
        key_version = self._crypto.active_key_id

        if expected_version is not None and credential_ref is not None:
            next_version = expected_version + 1
            aad = self._crypto.aad_for_credential(
                scope,
                ref,
                eff_provider_scope,
                X_CREDENTIAL_ORIGIN,
                key_version,
                next_version,
            )
            sealed_kv, nonce, ciphertext = self._crypto.seal(
                material.to_sealed_json(),
                aad,
                key_version=key_version,
            )
            new_meta = CredentialRefMetadata(
                credential_ref=ref,
                tenant_id=tenant_id,
                owner_user_id=owner_id,
                workspace_id=workspace_id,
                provider_id=eff_provider_scope,
                credential_type="session_ref",
                bound_origin=X_CREDENTIAL_ORIGIN,
                granted_scopes=granted_scopes,
                secret_version=next_version,
                key_version=sealed_kv,
                state="ACTIVE",
                expires_at=expires_at,
                created_at=now_iso,
                updated_at=now_iso,
                revoked_at=None,
            )
            try:
                stored_meta = self._store.cas_rotate_sealed_credential(
                    scope,
                    ref,
                    expected_version=expected_version,
                    new_meta=new_meta,
                    sealed_nonce=nonce,
                    sealed_ciphertext=ciphertext,
                )
            except ScopeViolationError as exc:
                raise XProviderError(
                    XErrorCode.TENANT_ISOLATION_VIOLATION,
                    "Credential rotation denied due to scope violation",
                    provider_id=provider_id,
                ) from exc
            except ConnectorError as exc:
                err_code = (
                    XErrorCode.AUTH_EXPIRED
                    if exc.code in {"AUTH_REVOKED", "CREDENTIAL_VERSION_CONFLICT"}
                    else XErrorCode.BLOCKED_POLICY
                )
                raise XProviderError(
                    err_code, f"Credential rotation failed: {exc.code}", provider_id=provider_id
                ) from exc
        else:
            secret_version = 1
            aad = self._crypto.aad_for_credential(
                scope,
                ref,
                eff_provider_scope,
                X_CREDENTIAL_ORIGIN,
                key_version,
                secret_version,
            )
            sealed_kv, nonce, ciphertext = self._crypto.seal(
                material.to_sealed_json(),
                aad,
                key_version=key_version,
            )
            meta = CredentialRefMetadata(
                credential_ref=ref,
                tenant_id=tenant_id,
                owner_user_id=owner_id,
                workspace_id=workspace_id,
                provider_id=eff_provider_scope,
                credential_type="session_ref",
                bound_origin=X_CREDENTIAL_ORIGIN,
                granted_scopes=granted_scopes,
                secret_version=secret_version,
                key_version=sealed_kv,
                state="ACTIVE",
                expires_at=expires_at,
                created_at=now_iso,
                updated_at=now_iso,
                revoked_at=None,
            )
            stored_meta = self._store.put_sealed_credential(scope, meta, nonce, ciphertext)

        with self._lock:
            self._ref_owners[stored_meta.credential_ref] = (tenant_id, owner_id, workspace_id)

        existing_conn = self._store.get_connection(scope, provider_id)
        conn_id = existing_conn.id if existing_conn is not None else str(uuid7())
        conn_rec = ConnectionRecord(
            id=conn_id,
            tenant_id=tenant_id,
            owner_user_id=owner_id,
            workspace_id=workspace_id,
            provider_id=provider_id,
            credential_ref=stored_meta.credential_ref,
            credential_type="session_ref",
            bound_origin=X_CREDENTIAL_ORIGIN,
            granted_scopes=encode_x_connection_scopes(
                granted_scopes,
                connected_account_id=connected_account_id,
                connected_username=connected_username,
                session_mode=session_mode,
                purpose=purpose,
            ),
            status="active",
            enabled=True,
            last_error_code=None,
            last_health_at=now_iso,
            last_observed_at=now_iso,
            version=(existing_conn.version + 1) if existing_conn is not None else 1,
            created_at=existing_conn.created_at if existing_conn is not None else now_iso,
            updated_at=now_iso,
            revoked_at=None,
        )
        stored_conn = self._store.upsert_connection(scope, conn_rec)
        return stored_meta, stored_conn

    def promote_verified_credential(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        provider_id: XProviderId,
        credential_ref: str,
        granted_scopes: tuple[str, ...] = ("read",),
        connected_account_id: str | None = None,
        connected_username: str | None = None,
        session_mode: str | None = None,
        purpose: str | None = None,
    ) -> tuple[CredentialRefMetadata, ConnectionRecord]:
        """Atomically promote an unverified ('pending_verify') credential to active verified scopes (R18-03)."""
        if "pending_verify" in granted_scopes or set(granted_scopes) not in ({"read"}, {"read", "write"}):
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"Invalid promoted scopes {granted_scopes!r} for verified X credential",
                provider_id=provider_id,
            )
        meta, mat = self.load_session_credential(
            tenant_id=tenant_id,
            owner_id=owner_id,
            workspace_id=workspace_id,
            provider_id=provider_id,
            credential_ref=credential_ref,
            required_scope="verify",
        )
        if "pending_verify" not in meta.granted_scopes:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"Credential {credential_ref!r} is not in pending_verify state",
                provider_id=provider_id,
            )
        return self.store_session_credential(
            tenant_id=tenant_id,
            owner_id=owner_id,
            workspace_id=workspace_id,
            provider_id=provider_id,
            material=mat,
            provider_scope=meta.provider_id,
            granted_scopes=granted_scopes,
            credential_ref=credential_ref,
            expected_version=meta.secret_version,
            expires_at=meta.expires_at,
            connected_account_id=connected_account_id,
            connected_username=connected_username,
            session_mode=session_mode,
            purpose=purpose,
        )

    def bind_shared_connection(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        provider_id: XProviderId,
        credential_ref: str,
        granted_scopes: tuple[str, ...] = ("read",),
        connected_account_id: str | None = None,
        connected_username: str | None = None,
        session_mode: str | None = None,
        purpose: str | None = None,
    ) -> ConnectionRecord:
        """Bind a peer unofficial provider (e.g. `twscrape`) to an existing shared `credential_ref`."""
        if provider_id not in SHARED_SESSION_PROVIDERS:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"Session sharing is only permitted for {sorted(SHARED_SESSION_PROVIDERS)}, not {provider_id!r}",
                provider_id=provider_id,
            )
        scope = self._scope(tenant_id, owner_id, workspace_id)
        now_iso = utc_now_iso()
        existing_conn = self._store.get_connection(scope, provider_id)
        conn_id = existing_conn.id if existing_conn is not None else str(uuid7())
        conn_rec = ConnectionRecord(
            id=conn_id,
            tenant_id=tenant_id,
            owner_user_id=owner_id,
            workspace_id=workspace_id,
            provider_id=provider_id,
            credential_ref=credential_ref,
            credential_type="session_ref",
            bound_origin=X_CREDENTIAL_ORIGIN,
            granted_scopes=encode_x_connection_scopes(
                granted_scopes,
                connected_account_id=connected_account_id,
                connected_username=connected_username,
                session_mode=session_mode,
                purpose=purpose,
            ),
            status="active",
            enabled=True,
            last_error_code=None,
            last_health_at=now_iso,
            last_observed_at=now_iso,
            version=(existing_conn.version + 1) if existing_conn is not None else 1,
            created_at=existing_conn.created_at if existing_conn is not None else now_iso,
            updated_at=now_iso,
            revoked_at=None,
        )
        return self._store.upsert_connection(scope, conn_rec)

    def load_session_credential(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        provider_id: XProviderId,
        credential_ref: str,
        expected_version: int | None = None,
        allowed_provider_scopes: frozenset[str] | None = None,
        required_scope: str | None = None,
    ) -> tuple[CredentialRefMetadata, SecretMaterial]:
        """Load and unseal `session_ref` credential enforcing tenant/owner/version/non-revoked checks."""
        with self._lock:
            known_owner = self._ref_owners.get(credential_ref)
        if known_owner is not None and known_owner != (tenant_id, owner_id, workspace_id):
            raise XProviderError(
                XErrorCode.TENANT_ISOLATION_VIOLATION,
                "Cross-tenant or cross-owner X credential access denied",
                provider_id=provider_id,
            )

        scope = self._scope(tenant_id, owner_id, workspace_id)
        loaded = self._store.get_sealed_credential(scope, credential_ref)
        if loaded is None:
            raise XProviderError(
                XErrorCode.TENANT_ISOLATION_VIOLATION if known_owner is not None else XErrorCode.LOGIN_REQUIRED,
                "Encrypted X credential not available for caller scope",
                provider_id=provider_id,
            )
        meta, nonce, ciphertext = loaded
        if meta.tenant_id != tenant_id or meta.owner_user_id != owner_id or meta.workspace_id != workspace_id:
            raise XProviderError(
                XErrorCode.TENANT_ISOLATION_VIOLATION,
                "Credential metadata scope mismatch",
                provider_id=provider_id,
            )
        # R17-02: Strict provider, credential_type, bound_origin, and scope binding.
        eff_allowed = allowed_provider_scopes if allowed_provider_scopes is not None else SHARED_SESSION_PROVIDERS
        if provider_id not in SHARED_SESSION_PROVIDERS or meta.provider_id not in eff_allowed:
            raise XProviderError(
                XErrorCode.TENANT_ISOLATION_VIOLATION,
                f"Credential provider_id {meta.provider_id!r} not permitted for session provider {provider_id!r}",
                provider_id=provider_id,
            )
        if meta.credential_type != "session_ref":
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"Credential type confusion denied: expected 'session_ref', got {meta.credential_type!r}",
                provider_id=provider_id,
            )
        if meta.bound_origin != X_CREDENTIAL_ORIGIN:
            raise XProviderError(
                XErrorCode.SENTINEL_DENIED,
                f"Credential bound_origin mismatch: expected {X_CREDENTIAL_ORIGIN!r}, got {meta.bound_origin!r}",
                provider_id=provider_id,
            )
        if "pending_verify" in meta.granted_scopes and required_scope != "verify":
            raise XProviderError(
                XErrorCode.LOGIN_REQUIRED,
                "Unverified X session credential cannot be used for normal read/write operations",
                provider_id=provider_id,
            )
        if required_scope == "verify":
            if not ({"pending_verify", "read", "read_write"} & set(meta.granted_scopes)):
                raise XProviderError(
                    XErrorCode.BLOCKED_POLICY,
                    "Credential missing required session scope 'verify'",
                    provider_id=provider_id,
                )
        elif (
            required_scope is not None
            and required_scope not in meta.granted_scopes
            and not (required_scope == "read" and "read_write" in meta.granted_scopes)
            and not (required_scope == "write" and "read_write" in meta.granted_scopes)
        ):
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"Credential missing required session scope {required_scope!r}",
                provider_id=provider_id,
            )
        conn_rec = self._store.get_connection(scope, provider_id)
        is_pending_verify = "pending_verify" in meta.granted_scopes and required_scope == "verify"
        if (
            not is_pending_verify
            and conn_rec is not None
            and ("pending_verify" in conn_rec.granted_scopes and required_scope != "verify")
        ):
            raise XProviderError(
                XErrorCode.LOGIN_REQUIRED,
                "Unverified X session connection cannot be used for normal read/write operations",
                provider_id=provider_id,
            )
        if (
            not is_pending_verify
            and conn_rec is not None
            and (conn_rec.status != "active" or not conn_rec.enabled or conn_rec.revoked_at is not None)
        ):
            raise XProviderError(
                XErrorCode.AUTH_EXPIRED,
                f"Connection record for {provider_id!r} is not active (status={conn_rec.status!r})",
                provider_id=provider_id,
            )
        if meta.state == "REVOKED" or nonce is None or ciphertext is None:
            raise XProviderError(
                XErrorCode.AUTH_EXPIRED,
                "X credential has been revoked and wiped",
                provider_id=provider_id,
            )
        if meta.state != "ACTIVE":
            raise XProviderError(
                XErrorCode.NEEDS_REAUTH,
                f"X credential is not active (state={meta.state})",
                provider_id=provider_id,
            )
        if expected_version is not None and meta.secret_version != expected_version:
            raise XProviderError(
                XErrorCode.AUTH_EXPIRED,
                f"Stale credential version (expected={expected_version}, current={meta.secret_version})",
                provider_id=provider_id,
            )
        if meta.expires_at is not None:
            exp_dt = datetime.fromisoformat(meta.expires_at.replace("Z", "+00:00")).astimezone(UTC)
            if datetime.now(UTC) >= exp_dt:
                raise XProviderError(
                    XErrorCode.AUTH_EXPIRED,
                    "X credential has expired",
                    provider_id=provider_id,
                )

        aad = self._crypto.aad_for_credential(
            scope,
            meta.credential_ref,
            meta.provider_id,
            meta.bound_origin,
            meta.key_version,
            meta.secret_version,
        )
        try:
            plaintext = self._crypto.unseal(meta.key_version, nonce, ciphertext, aad)
        except CredentialAccessError as exc:
            raise XProviderError(
                XErrorCode.TENANT_ISOLATION_VIOLATION,
                f"AEAD unseal failed: {exc.code}",
                provider_id=provider_id,
            ) from exc
        mat = SecretMaterial.from_sealed_json(plaintext)
        if mat.credential_type != "session_ref":
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"Unsealed credential type mismatch: expected 'session_ref', got {mat.credential_type!r}",
                provider_id=provider_id,
            )
        return meta, mat

    def store_oauth_credential(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        material: SecretMaterial,
        granted_scopes: tuple[str, ...] = ("tweet.read", "users.read"),
        credential_ref: str | None = None,
        expected_version: int | None = None,
        expires_at: str | None = None,
    ) -> tuple[CredentialRefMetadata, ConnectionRecord]:
        """Seal Official X API `oauth2` SecretMaterial bound to `official_x_api` and `https://api.x.com` (R17-02)."""
        if material.credential_type != "oauth2" or not (material._access_token or "").strip():
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                "Official X API requires SecretMaterial(credential_type='oauth2') with non-empty access_token",
                provider_id="official_x_api",
            )
        scope = self._scope(tenant_id, owner_id, workspace_id)
        now_iso = utc_now_iso()
        ref = credential_ref or f"xoauth_{uuid7()}"
        key_version = self._crypto.active_key_id

        if expected_version is not None and credential_ref is not None:
            next_version = expected_version + 1
            aad = self._crypto.aad_for_credential(
                scope, ref, "official_x_api", X_OFFICIAL_API_ORIGIN, key_version, next_version
            )
            sealed_kv, nonce, ciphertext = self._crypto.seal(material.to_sealed_json(), aad, key_version=key_version)
            new_meta = CredentialRefMetadata(
                credential_ref=ref,
                tenant_id=tenant_id,
                owner_user_id=owner_id,
                workspace_id=workspace_id,
                provider_id="official_x_api",
                credential_type="oauth2",
                bound_origin=X_OFFICIAL_API_ORIGIN,
                granted_scopes=granted_scopes,
                secret_version=next_version,
                key_version=sealed_kv,
                state="ACTIVE",
                expires_at=expires_at,
                created_at=now_iso,
                updated_at=now_iso,
                revoked_at=None,
            )
            stored_meta = self._store.cas_rotate_sealed_credential(
                scope,
                ref,
                expected_version=expected_version,
                new_meta=new_meta,
                sealed_nonce=nonce,
                sealed_ciphertext=ciphertext,
            )
        else:
            secret_version = 1
            aad = self._crypto.aad_for_credential(
                scope, ref, "official_x_api", X_OFFICIAL_API_ORIGIN, key_version, secret_version
            )
            sealed_kv, nonce, ciphertext = self._crypto.seal(material.to_sealed_json(), aad, key_version=key_version)
            meta = CredentialRefMetadata(
                credential_ref=ref,
                tenant_id=tenant_id,
                owner_user_id=owner_id,
                workspace_id=workspace_id,
                provider_id="official_x_api",
                credential_type="oauth2",
                bound_origin=X_OFFICIAL_API_ORIGIN,
                granted_scopes=granted_scopes,
                secret_version=secret_version,
                key_version=sealed_kv,
                state="ACTIVE",
                expires_at=expires_at,
                created_at=now_iso,
                updated_at=now_iso,
                revoked_at=None,
            )
            stored_meta = self._store.put_sealed_credential(scope, meta, nonce, ciphertext)

        with self._lock:
            self._ref_owners[stored_meta.credential_ref] = (tenant_id, owner_id, workspace_id)

        existing_conn = self._store.get_connection(scope, "official_x_api")
        conn_id = existing_conn.id if existing_conn is not None else str(uuid7())
        conn_rec = ConnectionRecord(
            id=conn_id,
            tenant_id=tenant_id,
            owner_user_id=owner_id,
            workspace_id=workspace_id,
            provider_id="official_x_api",
            credential_ref=stored_meta.credential_ref,
            credential_type="oauth2",
            bound_origin=X_OFFICIAL_API_ORIGIN,
            granted_scopes=granted_scopes,
            status="active",
            enabled=True,
            last_error_code=None,
            last_health_at=now_iso,
            last_observed_at=now_iso,
            version=(existing_conn.version + 1) if existing_conn is not None else 1,
            created_at=existing_conn.created_at if existing_conn is not None else now_iso,
            updated_at=now_iso,
            revoked_at=None,
        )
        stored_conn = self._store.upsert_connection(scope, conn_rec)
        return stored_meta, stored_conn

    def load_oauth_credential(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        credential_ref: str,
        expected_version: int | None = None,
        required_scope: str | None = None,
        expected_origin: str = X_OFFICIAL_API_ORIGIN,
    ) -> tuple[CredentialRefMetadata, SecretMaterial]:
        """Load and unseal Official X API `oauth2` token enforcing strict provider/type/origin/scope/version checks (R17-02)."""
        with self._lock:
            known_owner = self._ref_owners.get(credential_ref)
        if known_owner is not None and known_owner != (tenant_id, owner_id, workspace_id):
            raise XProviderError(
                XErrorCode.TENANT_ISOLATION_VIOLATION,
                "Cross-tenant or cross-owner Official X API credential access denied",
                provider_id="official_x_api",
            )
        scope = self._scope(tenant_id, owner_id, workspace_id)
        loaded = self._store.get_sealed_credential(scope, credential_ref)
        if loaded is None:
            raise XProviderError(
                XErrorCode.TENANT_ISOLATION_VIOLATION if known_owner is not None else XErrorCode.LOGIN_REQUIRED,
                "Encrypted Official X API OAuth2 credential not available for caller scope",
                provider_id="official_x_api",
            )
        meta, nonce, ciphertext = loaded
        if meta.tenant_id != tenant_id or meta.owner_user_id != owner_id or meta.workspace_id != workspace_id:
            raise XProviderError(
                XErrorCode.TENANT_ISOLATION_VIOLATION,
                "Official X API credential scope mismatch",
                provider_id="official_x_api",
            )
        if meta.provider_id != "official_x_api":
            raise XProviderError(
                XErrorCode.TENANT_ISOLATION_VIOLATION,
                f"Cross-provider credential rejected for official_x_api: got provider_id={meta.provider_id!r}",
                provider_id="official_x_api",
            )
        if meta.credential_type != "oauth2":
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"Credential type confusion denied for official_x_api: expected 'oauth2', got {meta.credential_type!r}",
                provider_id="official_x_api",
            )
        if meta.bound_origin != expected_origin or meta.bound_origin != X_OFFICIAL_API_ORIGIN:
            raise XProviderError(
                XErrorCode.SENTINEL_DENIED,
                f"Credential bound_origin mismatch for official_x_api: expected {expected_origin!r}, got {meta.bound_origin!r}",
                provider_id="official_x_api",
            )
        if (
            required_scope is not None
            and required_scope not in meta.granted_scopes
            and not (required_scope == "read" and "tweet.read" in meta.granted_scopes)
        ):
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"Official X API OAuth2 token missing required scope {required_scope!r}",
                provider_id="official_x_api",
            )
        if meta.state == "REVOKED" or nonce is None or ciphertext is None:
            raise XProviderError(
                XErrorCode.AUTH_EXPIRED,
                "Official X API OAuth2 credential has been revoked and wiped",
                provider_id="official_x_api",
            )
        if meta.state != "ACTIVE":
            raise XProviderError(
                XErrorCode.NEEDS_REAUTH,
                f"Official X API OAuth2 credential is not active (state={meta.state})",
                provider_id="official_x_api",
            )
        if expected_version is not None and meta.secret_version != expected_version:
            raise XProviderError(
                XErrorCode.AUTH_EXPIRED,
                f"Stale Official X API credential version (expected={expected_version}, current={meta.secret_version})",
                provider_id="official_x_api",
            )
        if meta.expires_at is not None:
            exp_dt = datetime.fromisoformat(meta.expires_at.replace("Z", "+00:00")).astimezone(UTC)
            if datetime.now(UTC) >= exp_dt:
                raise XProviderError(
                    XErrorCode.AUTH_EXPIRED,
                    "Official X API OAuth2 credential has expired",
                    provider_id="official_x_api",
                )
        conn_rec = self._store.get_connection(scope, "official_x_api")
        if conn_rec is not None and (
            conn_rec.status != "active" or not conn_rec.enabled or conn_rec.revoked_at is not None
        ):
            raise XProviderError(
                XErrorCode.AUTH_EXPIRED,
                f"Official X API connection is not active (status={conn_rec.status!r})",
                provider_id="official_x_api",
            )
        aad = self._crypto.aad_for_credential(
            scope, meta.credential_ref, meta.provider_id, meta.bound_origin, meta.key_version, meta.secret_version
        )
        try:
            plaintext = self._crypto.unseal(meta.key_version, nonce, ciphertext, aad)
        except CredentialAccessError as exc:
            raise XProviderError(
                XErrorCode.TENANT_ISOLATION_VIOLATION,
                f"AEAD unseal failed: {exc.code}",
                provider_id="official_x_api",
            ) from exc
        mat = SecretMaterial.from_sealed_json(plaintext)
        if mat.credential_type != "oauth2" or not (mat._access_token or "").strip():
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"Unsealed Official X API credential must be oauth2 with non-empty access_token, got {mat.credential_type!r}",
                provider_id="official_x_api",
            )
        return meta, mat

    def revoke_session_credential(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        provider_id: XProviderId,
        credential_ref: str | None = None,
        reason: str = "user_disconnected",
    ) -> ConnectionRecord | None:
        """Atomically wipe sealed ciphertext/nonce in Vault and mark connection `revoked`."""
        scope = self._scope(tenant_id, owner_id, workspace_id)
        existing_conn = self._store.get_connection(scope, provider_id)
        ref_to_revoke = credential_ref or (existing_conn.credential_ref if existing_conn is not None else None)
        if ref_to_revoke:
            self._store.revoke_credential_ref(scope, ref_to_revoke)

        if existing_conn is None:
            return None
        now_iso = utc_now_iso()
        revoked_conn = ConnectionRecord(
            id=existing_conn.id,
            tenant_id=tenant_id,
            owner_user_id=owner_id,
            workspace_id=workspace_id,
            provider_id=provider_id,
            credential_ref=None,
            credential_type=existing_conn.credential_type,
            bound_origin=existing_conn.bound_origin,
            granted_scopes=(),
            status="revoked",
            enabled=False,
            last_error_code=reason,
            last_health_at=now_iso,
            last_observed_at=existing_conn.last_observed_at,
            version=existing_conn.version + 1,
            created_at=existing_conn.created_at,
            updated_at=now_iso,
            revoked_at=now_iso,
        )
        return self._store.upsert_connection(scope, revoked_conn)

    def mark_connection_auth_required(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        provider_id: XProviderId,
        reason: str,
    ) -> ConnectionRecord | None:
        """Persist `auth_required` state on `agent.connector_connections`."""
        scope = self._scope(tenant_id, owner_id, workspace_id)
        return self._store.update_connection_health(
            scope,
            provider_id,
            status="auth_required",
            last_error_code=reason,
            last_health_at=utc_now_iso(),
        )

    def get_connection_record(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        provider_id: XProviderId,
    ) -> ConnectionRecord | None:
        """Read durable connection state from `agent.connector_connections`."""
        scope = self._scope(tenant_id, owner_id, workspace_id)
        return self._store.get_connection(scope, provider_id)

    def inspect_ciphertext(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        credential_ref: str,
    ) -> bytes | None:
        """Return sealed AEAD ciphertext bytes (never plaintext) for audit/testing."""
        scope = self._scope(tenant_id, owner_id, workspace_id)
        loaded = self._store.get_sealed_credential(scope, credential_ref)
        if loaded is None:
            return None
        _, _, ciphertext = loaded
        return ciphertext

    def get_credential_metadata(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        credential_ref: str,
    ) -> CredentialRefMetadata | None:
        """Read durable credential metadata (including secret_version) without exposing plaintext (R19-01)."""
        scope = self._scope(tenant_id, owner_id, workspace_id)
        loaded = self._store.get_sealed_credential(scope, credential_ref)
        if loaded is None:
            return None
        return loaded[0]

    def commit_verified_handoff_atomic(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        provider_id: XProviderId,
        credential_ref: str,
        expected_secret_version: int,
        granted_scopes: tuple[str, ...],
        connected_account_id: str,
        connected_username: str | None = None,
        session_mode: str = "shared_serialized",
        purpose: str = "x_research",
        handoff_id: str | None = None,
        claim_token: str | None = None,
        claim_generation: int | None = None,
        expected_policy_revision: int | None = None,
        require_permission_check: bool = False,
        shared_peer_provider_id: XProviderId | None = None,
        shared_peer_scopes: tuple[str, ...] = ("read",),
        old_credential_ref: str | None = None,
        _fail_after_step: str | None = None,
    ) -> tuple[CredentialRefMetadata, ConnectionRecord]:
        """Atomically finalize handoff, promote pending_verify credential, persist account identity,
        reflect shared peer, and revoke old credential in a single PostgreSQL transaction (R19-01/R19-03).
        """
        if "pending_verify" in granted_scopes or set(granted_scopes) not in ({"read"}, {"read", "write"}):
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"Invalid promoted scopes {granted_scopes!r} for verified X credential",
                provider_id=provider_id,
            )
        if not connected_account_id or not connected_account_id.strip():
            raise XProviderError(
                XErrorCode.NEEDS_REAUTH,
                "Verified connected_account_id is required for atomic commit",
                provider_id=provider_id,
            )

        db = getattr(self._store, "db", None)
        if db is None:
            promoted_meta, stored_conn = self.promote_verified_credential(
                tenant_id=tenant_id,
                owner_id=owner_id,
                workspace_id=workspace_id,
                provider_id=provider_id,
                credential_ref=credential_ref,
                granted_scopes=granted_scopes,
                connected_account_id=connected_account_id,
                connected_username=connected_username,
                session_mode=session_mode,
                purpose=purpose,
            )
            if shared_peer_provider_id is not None:
                self.bind_shared_connection(
                    tenant_id=tenant_id,
                    owner_id=owner_id,
                    workspace_id=workspace_id,
                    provider_id=shared_peer_provider_id,
                    credential_ref=credential_ref,
                    granted_scopes=shared_peer_scopes,
                    connected_account_id=connected_account_id,
                    connected_username=connected_username,
                    session_mode=session_mode,
                    purpose=purpose,
                )
            if old_credential_ref and old_credential_ref != credential_ref:
                self._store.revoke_credential_ref(self._scope(tenant_id, owner_id, workspace_id), old_credential_ref)
            return promoted_meta, stored_conn

        import hashlib as _hashlib

        scope = self._scope(tenant_id, owner_id, workspace_id)
        now_iso = utc_now_iso()
        grant_write = "write" in granted_scopes or "read_write" in granted_scopes

        if not tenant_id or not owner_id or not workspace_id or not credential_ref or expected_secret_version < 1:
            raise XProviderError(
                XErrorCode.AUTH_EXPIRED,
                "Missing required tenant, owner, workspace, credential_ref, or credential_version for atomic commit",
                provider_id=provider_id,
            )
        if (
            require_permission_check
            and provider_id in ("twifork", "twscrape")
            and (expected_policy_revision is None or int(expected_policy_revision) < 1)
        ):
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"Missing required permission_revision for {provider_id!r} atomic commit",
                provider_id=provider_id,
            )

        with db.tx(tenant=tenant_id) as c:
            # Step 1: Lock & re-verify Handoff ownership claim, expiry, and non-revoked status.
            handoff_row_id: str | None = None
            handoff_final_scopes: list[str] | None = None
            if handoff_id is not None:
                hkey = f"x-handoff-{_hashlib.sha256(handoff_id.encode('utf-8')).hexdigest()[:24]}"
                hrow = c.execute(
                    "SELECT id, owner_user_id, workspace_id, granted_scopes, status, enabled, revoked_at,"
                    "       clock_timestamp() AS now_ts"
                    " FROM agent.connector_connections"
                    " WHERE tenant_id=%s AND provider_id=%s FOR UPDATE",
                    (tenant_id, hkey),
                ).fetchone()
                if hrow is None:
                    raise XProviderError(
                        XErrorCode.AUTH_EXPIRED,
                        f"Handoff {handoff_id!r} not found before atomic commit",
                        provider_id=provider_id,
                    )
                if (
                    str(hrow["owner_user_id"]) != owner_id
                    or str(hrow["workspace_id"]) != workspace_id
                    or str(hrow["status"]) != "active"
                    or not bool(hrow["enabled"])
                    or hrow["revoked_at"] is not None
                ):
                    raise XProviderError(
                        XErrorCode.AUTH_EXPIRED,
                        f"Handoff {handoff_id!r} was aborted or revoked before commit",
                        provider_id=provider_id,
                    )
                raw_hscopes = list(hrow.get("granted_scopes") or ())
                hkv: dict[str, str] = {}
                for item in raw_hscopes:
                    if isinstance(item, str) and "=" in item:
                        k, v = item.split("=", 1)
                        hkv[k] = v
                if hkv.get("handoff_id") != handoff_id or hkv.get("phase") != "verifying":
                    raise XProviderError(
                        XErrorCode.AUTH_EXPIRED,
                        f"Handoff {handoff_id!r} is not in active verifying phase",
                        provider_id=provider_id,
                    )
                if hkv.get("provider_id") != provider_id:
                    raise XProviderError(
                        XErrorCode.AUTH_EXPIRED,
                        f"Handoff {handoff_id!r} provider_id mismatch before commit",
                        provider_id=provider_id,
                    )
                if hkv.get("credential_ref") != credential_ref:
                    raise XProviderError(
                        XErrorCode.AUTH_EXPIRED,
                        f"Handoff {handoff_id!r} missing or mismatched credential_ref before commit",
                        provider_id=provider_id,
                    )
                stored_tok = hkv.get("claim_token")
                if not stored_tok or not claim_token or not hmac.compare_digest(claim_token, stored_tok):
                    raise XProviderError(
                        XErrorCode.AUTH_EXPIRED,
                        f"Handoff {handoff_id!r} missing or mismatched claim_token before commit",
                        provider_id=provider_id,
                    )
                stored_gen = int(hkv["claim_generation"]) if hkv.get("claim_generation", "").isdigit() else 0
                if claim_generation is None or stored_gen < 1 or stored_gen != claim_generation:
                    raise XProviderError(
                        XErrorCode.AUTH_EXPIRED,
                        f"Handoff {handoff_id!r} missing or mismatched claim_generation before commit",
                        provider_id=provider_id,
                    )
                now_ts = hrow["now_ts"]
                now_utc = now_ts.astimezone(UTC) if now_ts.tzinfo is not None else now_ts.replace(tzinfo=UTC)
                for ts_key in ("expires_at", "claim_expires_at"):
                    ts_val = hkv.get(ts_key)
                    if not ts_val:
                        raise XProviderError(
                            XErrorCode.AUTH_EXPIRED,
                            f"Handoff {handoff_id!r} missing required {ts_key} before commit",
                            provider_id=provider_id,
                        )
                    try:
                        dt = datetime.fromisoformat(ts_val.replace("Z", "+00:00"))
                        dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
                    except ValueError:
                        raise XProviderError(
                            XErrorCode.AUTH_EXPIRED,
                            f"Handoff {handoff_id!r} has malformed {ts_key}",
                            provider_id=provider_id,
                        ) from None
                    if dt <= now_utc:
                        raise XProviderError(
                            XErrorCode.AUTH_EXPIRED,
                            f"Handoff {handoff_id!r} {ts_key} expired before commit",
                            provider_id=provider_id,
                        )
                handoff_row_id = str(hrow["id"])
                handoff_final_scopes = [
                    "phase=completed" if (isinstance(s, str) and s.startswith("phase=")) else s
                    for s in raw_hscopes
                    if not (isinstance(s, str) and s.startswith(("claim_token=", "claim_expires_at=")))
                ]

            if _fail_after_step == "handoff_verified":
                raise RuntimeError("simulated_crash_after_handoff_verified")

            # Step 2: Lock permission scope & re-verify Permission Record revision & status in the same transaction (R19-F04).
            if require_permission_check and provider_id in ("twifork", "twscrape"):
                from aiagent_connectors.x_v2.permission_authority import acquire_permission_xact_lock

                acquire_permission_xact_lock(c, tenant_id, owner_id, workspace_id, provider_id)
                prow = c.execute(
                    "SELECT stage, tos_approved, (compliance_expires_at > clock_timestamp()) AS compliance_fresh,"
                    "       activation_revision, manifest_json"
                    " FROM agent.connector_manifests"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id=%s"
                    " ORDER BY activation_revision DESC, created_at DESC LIMIT 1"
                    " FOR UPDATE",
                    (tenant_id, owner_id, workspace_id, f"x_perm_{provider_id}"),
                ).fetchone()
                if (
                    prow is None
                    or str(prow["stage"]) != "published"
                    or not bool(prow["tos_approved"])
                    or not bool(prow["compliance_fresh"])
                ):
                    raise XProviderError(
                        XErrorCode.BLOCKED_POLICY,
                        f"XPermissionRecord for {provider_id!r} is missing, revoked, or expired at commit",
                        provider_id=provider_id,
                    )
                if expected_policy_revision is not None and int(prow["activation_revision"]) != int(
                    expected_policy_revision
                ):
                    raise XProviderError(
                        XErrorCode.BLOCKED_POLICY,
                        f"XPermissionRecord revision changed before commit "
                        f"(expected={expected_policy_revision}, current={prow['activation_revision']})",
                        provider_id=provider_id,
                    )
                mj = prow.get("manifest_json")
                prec = mj.get("x_permission_record") if isinstance(mj, dict) else None
                if not isinstance(prec, dict) or not bool(prec.get("read_allowed", True)):
                    raise XProviderError(
                        XErrorCode.BLOCKED_POLICY,
                        f"XPermissionRecord does not allow read for {provider_id!r} at commit",
                        provider_id=provider_id,
                    )
                if grant_write and not bool(prec.get("write_allowed")):
                    raise XProviderError(
                        XErrorCode.BLOCKED_POLICY,
                        f"XPermissionRecord does not allow write for {provider_id!r} at commit",
                        provider_id=provider_id,
                    )

            if _fail_after_step == "permission_verified":
                raise RuntimeError("simulated_crash_after_permission_verified")

            # Step 3: Lock & promote pending_verify credential in agent.connector_credential_refs.
            crow = c.execute(
                "SELECT * FROM agent.connector_credential_refs"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND credential_ref=%s"
                " FOR UPDATE",
                (tenant_id, owner_id, workspace_id, credential_ref),
            ).fetchone()
            if crow is None:
                raise XProviderError(
                    XErrorCode.AUTH_EXPIRED,
                    f"Pending credential {credential_ref!r} not found at commit",
                    provider_id=provider_id,
                )
            cred_scopes = tuple(crow.get("granted_scopes") or ())
            if (
                str(crow["state"]) != "ACTIVE"
                or crow["revoked_at"] is not None
                or "pending_verify" not in cred_scopes
                or int(crow["secret_version"]) != int(expected_secret_version)
                or crow["sealed_nonce"] is None
                or crow["sealed_ciphertext"] is None
            ):
                raise XProviderError(
                    XErrorCode.AUTH_EXPIRED,
                    f"Pending credential {credential_ref!r} is revoked, stale, or not pending_verify",
                    provider_id=provider_id,
                )
            old_aad = self._crypto.aad_for_credential(
                scope,
                str(crow["credential_ref"]),
                str(crow["provider_id"]),
                str(crow["bound_origin"]),
                str(crow["key_version"]),
                int(crow["secret_version"]),
            )
            plaintext = self._crypto.unseal(
                str(crow["key_version"]),
                bytes(crow["sealed_nonce"]),
                bytes(crow["sealed_ciphertext"]),
                old_aad,
            )
            next_secret_version = int(crow["secret_version"]) + 1
            key_version = self._crypto.active_key_id
            new_aad = self._crypto.aad_for_credential(
                scope,
                str(crow["credential_ref"]),
                str(crow["provider_id"]),
                str(crow["bound_origin"]),
                key_version,
                next_secret_version,
            )
            sealed_kv, new_nonce, new_ciphertext = self._crypto.seal(plaintext, new_aad, key_version=key_version)
            updated_cred = c.execute(
                "UPDATE agent.connector_credential_refs"
                " SET granted_scopes=%s, secret_version=%s, key_version=%s, state='ACTIVE',"
                "     sealed_nonce=%s, sealed_ciphertext=%s, updated_at=clock_timestamp(), revoked_at=NULL"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND credential_ref=%s"
                "   AND secret_version=%s RETURNING *",
                (
                    list(granted_scopes),
                    next_secret_version,
                    sealed_kv,
                    new_nonce,
                    new_ciphertext,
                    tenant_id,
                    owner_id,
                    workspace_id,
                    credential_ref,
                    int(expected_secret_version),
                ),
            ).fetchone()
            if updated_cred is None:
                raise XProviderError(
                    XErrorCode.AUTH_EXPIRED,
                    f"CAS conflict promoting credential {credential_ref!r}",
                    provider_id=provider_id,
                )

            if _fail_after_step == "credential_promoted":
                raise RuntimeError("simulated_crash_after_credential_promoted")

            # Step 4: Upsert primary connector_connections row with verified account metadata.
            def _upsert_conn_in_tx(pid: XProviderId, base_scopes: tuple[str, ...]) -> ConnectionRecord:
                existing = c.execute(
                    "SELECT id, version, created_at FROM agent.connector_connections"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id=%s"
                    " FOR UPDATE",
                    (tenant_id, owner_id, workspace_id, pid),
                ).fetchone()
                conn_id = str(existing["id"]) if existing is not None else str(uuid7())
                next_ver = (int(existing["version"]) + 1) if existing is not None else 1
                enc_scopes = encode_x_connection_scopes(
                    base_scopes,
                    connected_account_id=connected_account_id,
                    connected_username=connected_username,
                    session_mode=session_mode,
                    purpose=purpose,
                )
                row_out = c.execute(
                    "INSERT INTO agent.connector_connections("
                    " tenant_id, id, owner_user_id, workspace_id, provider_id,"
                    " credential_ref, credential_type, bound_origin, granted_scopes,"
                    " status, enabled, last_error_code, last_health_at, last_observed_at, version"
                    ") VALUES (%s,%s,%s,%s,%s,%s,'session_ref',%s,%s,'active',TRUE,NULL,"
                    " clock_timestamp(),clock_timestamp(),%s)"
                    " ON CONFLICT (tenant_id, owner_user_id, workspace_id, provider_id) DO UPDATE SET"
                    " credential_ref=EXCLUDED.credential_ref, credential_type=EXCLUDED.credential_type,"
                    " bound_origin=EXCLUDED.bound_origin, granted_scopes=EXCLUDED.granted_scopes,"
                    " status='active', enabled=TRUE, last_error_code=NULL,"
                    " last_health_at=clock_timestamp(), last_observed_at=clock_timestamp(),"
                    " version=agent.connector_connections.version + 1, updated_at=clock_timestamp(), revoked_at=NULL"
                    " RETURNING *",
                    (
                        tenant_id,
                        conn_id,
                        owner_id,
                        workspace_id,
                        pid,
                        credential_ref,
                        X_CREDENTIAL_ORIGIN,
                        list(enc_scopes),
                        next_ver,
                    ),
                ).fetchone()
                assert row_out is not None
                return ConnectionRecord(
                    id=str(row_out["id"]),
                    tenant_id=str(row_out["tenant_id"]),
                    owner_user_id=str(row_out["owner_user_id"]),
                    workspace_id=str(row_out["workspace_id"]),
                    provider_id=str(row_out["provider_id"]),
                    credential_ref=str(row_out["credential_ref"]) if row_out["credential_ref"] else None,
                    credential_type=cast(Any, str(row_out["credential_type"])),
                    bound_origin=str(row_out["bound_origin"]),
                    granted_scopes=tuple(row_out["granted_scopes"] or ()),
                    status=cast(Any, str(row_out["status"])),
                    enabled=bool(row_out["enabled"]),
                    last_error_code=row_out["last_error_code"],
                    last_health_at=now_iso,
                    last_observed_at=now_iso,
                    version=int(row_out["version"]),
                    created_at=now_iso,
                    updated_at=now_iso,
                    revoked_at=None,
                )

            # Lock & upsert primary + shared peer rows in canonical sorted provider_id order (prevents AB-BA deadlock).
            upsert_targets: list[tuple[XProviderId, tuple[str, ...]]] = [(provider_id, granted_scopes)]
            if (
                shared_peer_provider_id is not None
                and shared_peer_provider_id in SHARED_SESSION_PROVIDERS
                and shared_peer_provider_id != provider_id
            ):
                upsert_targets.append((shared_peer_provider_id, shared_peer_scopes))
            upsert_targets.sort(key=lambda item: item[0])

            stored_conn_opt: ConnectionRecord | None = None
            for target_pid, target_scopes in upsert_targets:
                upserted = _upsert_conn_in_tx(target_pid, target_scopes)
                if target_pid == provider_id:
                    stored_conn_opt = upserted
                    if _fail_after_step == "primary_connection_updated":
                        raise RuntimeError("simulated_crash_after_primary_connection_updated")
            assert stored_conn_opt is not None
            stored_conn = stored_conn_opt

            if _fail_after_step == "shared_peer_updated":
                raise RuntimeError("simulated_crash_after_shared_peer_updated")

            # Step 6: Revoke & wipe old credential_ref in the exact same transaction.
            if old_credential_ref and old_credential_ref != credential_ref:
                c.execute(
                    "UPDATE agent.connector_credential_refs"
                    " SET state='REVOKED', revoked_at=clock_timestamp(),"
                    "     sealed_nonce=NULL, sealed_ciphertext=NULL,"
                    "     secret_version=secret_version+1, updated_at=clock_timestamp()"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND credential_ref=%s",
                    (tenant_id, owner_id, workspace_id, old_credential_ref),
                )

            if _fail_after_step == "old_credential_revoked":
                raise RuntimeError("simulated_crash_after_old_credential_revoked")

            # Step 7: Finalize handoff row in the exact same transaction.
            if handoff_row_id is not None and handoff_final_scopes is not None:
                cur = c.execute(
                    "UPDATE agent.connector_connections"
                    " SET status='disconnected', enabled=FALSE, granted_scopes=%s,"
                    "     updated_at=clock_timestamp(), version=version+1"
                    " WHERE tenant_id=%s AND id=%s AND status='active'",
                    (handoff_final_scopes, tenant_id, handoff_row_id),
                )
                if getattr(cur, "rowcount", 1) == 0:
                    raise XProviderError(
                        XErrorCode.AUTH_EXPIRED,
                        f"Handoff {handoff_id!r} lost active status during atomic commit",
                        provider_id=provider_id,
                    )

            promoted_meta = CredentialRefMetadata(
                credential_ref=str(updated_cred["credential_ref"]),
                tenant_id=str(updated_cred["tenant_id"]),
                owner_user_id=str(updated_cred["owner_user_id"]),
                workspace_id=str(updated_cred["workspace_id"]),
                provider_id=str(updated_cred["provider_id"]),
                credential_type=cast(Any, str(updated_cred["credential_type"])),
                bound_origin=str(updated_cred["bound_origin"]),
                granted_scopes=tuple(updated_cred["granted_scopes"] or ()),
                secret_version=int(updated_cred["secret_version"]),
                key_version=str(updated_cred["key_version"]),
                state="ACTIVE",
                expires_at=updated_cred["expires_at"].isoformat() if updated_cred.get("expires_at") else None,
                created_at=now_iso,
                updated_at=now_iso,
                revoked_at=None,
            )

        with self._lock:
            self._ref_owners[promoted_meta.credential_ref] = (tenant_id, owner_id, workspace_id)
        return promoted_meta, stored_conn

    def sweep_orphaned_pending_credentials(
        self,
        *,
        tenant_id: str | None = None,
        stale_grace_s: float = 30.0,
    ) -> int:
        """Safely revoke & wipe orphaned pending_verify credentials without racing live verifications (R19-05)."""
        db = getattr(self._store, "db", None)
        if db is None:
            return 0

        swept = 0
        tenant_ids: list[str] = []
        if tenant_id is not None:
            tenant_ids = [tenant_id]
        else:
            with db.tx() as c:
                rows = c.execute("SELECT id FROM agent.tenants WHERE disabled_at IS NULL").fetchall()
                tenant_ids = [str(r["id"]) for r in rows]

        for tid in tenant_ids:
            with db.tx(tenant=tid) as c:
                # 1. Expire stale active handoff rows whose expires_at or claim_expires_at has passed.
                hrows = c.execute(
                    "SELECT id, owner_user_id, workspace_id, granted_scopes, clock_timestamp() AS now_ts"
                    " FROM agent.connector_connections"
                    " WHERE tenant_id=%s AND provider_id LIKE 'x-handoff-%%' AND status='active'"
                    " FOR UPDATE SKIP LOCKED",
                    (tid,),
                ).fetchall()
                active_verifying_refs: set[tuple[str, str, str]] = set()
                for hr in hrows:
                    scopes = list(hr.get("granted_scopes") or ())
                    hkv: dict[str, str] = {}
                    for item in scopes:
                        if isinstance(item, str) and "=" in item:
                            k, v = item.split("=", 1)
                            hkv[k] = v
                    now_ts = hr["now_ts"]
                    now_utc = now_ts.astimezone(UTC) if now_ts.tzinfo is not None else now_ts.replace(tzinfo=UTC)
                    expired = False
                    for ts_key in ("expires_at", "claim_expires_at"):
                        ts_val = hkv.get(ts_key)
                        if ts_val:
                            try:
                                dt = datetime.fromisoformat(ts_val.replace("Z", "+00:00"))
                                dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
                                if dt <= now_utc:
                                    expired = True
                            except ValueError:
                                expired = True
                    if expired:
                        exp_scopes = [
                            "phase=expired" if (isinstance(s, str) and s.startswith("phase=")) else s for s in scopes
                        ]
                        c.execute(
                            "UPDATE agent.connector_connections"
                            " SET status='revoked', enabled=FALSE, revoked_at=COALESCE(revoked_at, clock_timestamp()),"
                            "     granted_scopes=%s, updated_at=clock_timestamp(), version=version+1"
                            " WHERE tenant_id=%s AND id=%s AND status='active'",
                            (exp_scopes, tid, hr["id"]),
                        )
                    elif hkv.get("phase") == "verifying" and hkv.get("credential_ref"):
                        active_verifying_refs.add(
                            (str(hr["owner_user_id"]), str(hr["workspace_id"]), str(hkv["credential_ref"]))
                        )

                # 2. Sweep pending_verify credentials not bound to any active unexpired verifying handoff.
                crows = c.execute(
                    "SELECT credential_ref, owner_user_id, workspace_id, created_at, clock_timestamp() AS now_ts"
                    " FROM agent.connector_credential_refs"
                    " WHERE tenant_id=%s AND state='ACTIVE' AND revoked_at IS NULL"
                    "   AND credential_type='session_ref' AND bound_origin=%s"
                    "   AND 'pending_verify' = ANY(granted_scopes)"
                    " FOR UPDATE SKIP LOCKED",
                    (tid, X_CREDENTIAL_ORIGIN),
                ).fetchall()
                for cr in crows:
                    cref = str(cr["credential_ref"])
                    owner = str(cr["owner_user_id"])
                    ws = str(cr["workspace_id"])
                    if (owner, ws, cref) in active_verifying_refs:
                        continue
                    created_ts = cr["created_at"]
                    now_ts = cr["now_ts"]
                    c_utc = (
                        created_ts.astimezone(UTC) if created_ts.tzinfo is not None else created_ts.replace(tzinfo=UTC)
                    )
                    n_utc = now_ts.astimezone(UTC) if now_ts.tzinfo is not None else now_ts.replace(tzinfo=UTC)
                    age_s = (n_utc - c_utc).total_seconds()
                    terminal_ref = c.execute(
                        "SELECT 1 FROM agent.connector_connections"
                        " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                        "   AND provider_id LIKE 'x-handoff-%%' AND status != 'active'"
                        "   AND %s = ANY(granted_scopes) LIMIT 1",
                        (tid, owner, ws, f"credential_ref={cref}"),
                    ).fetchone()
                    if terminal_ref is not None or age_s >= stale_grace_s:
                        cur = c.execute(
                            "UPDATE agent.connector_credential_refs"
                            " SET state='REVOKED', revoked_at=clock_timestamp(),"
                            "     sealed_nonce=NULL, sealed_ciphertext=NULL,"
                            "     secret_version=secret_version+1, updated_at=clock_timestamp()"
                            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                            "   AND credential_ref=%s AND state='ACTIVE'"
                            "   AND 'pending_verify' = ANY(granted_scopes)"
                            "   AND NOT EXISTS ("
                            "     SELECT 1 FROM agent.connector_connections h"
                            "     WHERE h.tenant_id = agent.connector_credential_refs.tenant_id"
                            "       AND h.owner_user_id = agent.connector_credential_refs.owner_user_id"
                            "       AND h.workspace_id = agent.connector_credential_refs.workspace_id"
                            "       AND h.provider_id LIKE 'x-handoff-%%'"
                            "       AND h.status = 'active'"
                            "       AND ('credential_ref=' || agent.connector_credential_refs.credential_ref) = ANY(h.granted_scopes)"
                            "   )",
                            (tid, owner, ws, cref),
                        )
                        if getattr(cur, "rowcount", 0) > 0:
                            swept += 1
        return swept
