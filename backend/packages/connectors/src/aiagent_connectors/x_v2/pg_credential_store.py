"""X-P08: PostgreSQL-backed X Credential Broker Adapter & Production Vault Key Guard.

Wraps `PostgresConnectorStore` (`agent.connector_credential_refs` + `agent.connector_connections`)
and `CredentialVaultCrypto` so X `session_ref` credentials and connection records survive
process restarts, share state across workers, and fail closed in production when vault keys
are missing (never minting silent ephemeral keys in production).
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime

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

    def promote_verified_credential(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        provider_id: XProviderId,
        credential_ref: str,
        granted_scopes: tuple[str, ...] = ("read",),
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
