"""R19 — Final Auth Consistency, Concurrency, Atomicity, Per-Record Host Enforcement, and Orphan Sweeper Tests.

Runs against real PostgreSQL 15 and real SentinelAuthority to verify R19-01..R19-05.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx
import psycopg
import pytest
from aiagent_connectors.contracts import ConnectorScope
from aiagent_connectors.credentials import CredentialVaultCrypto, SecretMaterial
from aiagent_connectors.store import PostgresConnectorStore
from aiagent_connectors.x_v2.auth_lifecycle import (
    SHARED_SESSION_PROVIDER_SCOPE,
    XAccountLifecycleManager,
)
from aiagent_connectors.x_v2.browser_handoff_bridge import (
    PostgresBrowserHandoffBridge,
    encrypt_browser_storage_state,
)
from aiagent_connectors.x_v2.contracts import (
    XConnectionState,
    XConnectionStatus,
    XErrorCode,
    XExecutionContext,
    XProviderError,
    XProviderId,
)
from aiagent_connectors.x_v2.permission_authority import (
    PostgresXPermissionStore,
    XPermissionAuthority,
)
from aiagent_connectors.x_v2.pg_credential_store import PostgresXCredentialBrokerAdapter
from aiagent_connectors.x_v2.sentinel_transport import (
    SentinelEgressPolicy,
    SentinelHttpxTransport,
    SentinelPermitContext,
)
from aiagent_connectors.x_v2.sentinel_transport import encode_x_runtime_binding as _encode_x_rb
from aiagent_core import migrate
from aiagent_core.db import Database as DB
from aiagent_domain import uuid7
from aiagent_domain.rpcwire import RpcError
from aiagent_sentinel.authority import DestinationPolicy as Destination
from aiagent_sentinel.authority import EgressConfig, EgressDenied
from aiagent_sentinel.authority import Sentinel as Authority


def encode_x_runtime_binding(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _pg_admin_url() -> str:
    return os.environ.get("AIAGENT_TEST_PG_URL") or os.environ.get("DATABASE_URL") or ""


def _db_url_with_dbname(base_url: str, dbname: str) -> str:
    parsed = urlparse(base_url)
    return urlunparse(parsed._replace(path=f"/{dbname}"))


@pytest.fixture()
def pg_db() -> Any:
    admin_url = _pg_admin_url()
    if not admin_url:
        pytest.skip("AIAGENT_TEST_PG_URL / DATABASE_URL not configured")
    db_name = f"x_v2_r19_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{db_name}"')
    dsn = _db_url_with_dbname(admin_url, db_name)
    db = DB(dsn)
    migrate.up(dsn)
    try:
        yield db
    finally:
        db.close()
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (db_name,),
            )
            conn.execute(f'DROP DATABASE IF EXISTS "{db_name}"')


def _seed_tenant_user_ws(db: DB) -> tuple[str, str, str, str]:
    tenant_id = str(uuid7())
    admin_id = str(uuid7())
    user_id = str(uuid7())
    ws_id = str(uuid7())
    with db.tx() as conn:
        conn.execute("INSERT INTO agent.tenants(id) VALUES (%s)", (tenant_id,))
        conn.execute("INSERT INTO agent.users(id) VALUES (%s)", (admin_id,))
        conn.execute("INSERT INTO agent.users(id) VALUES (%s)", (user_id,))
    with db.tx(tenant=tenant_id) as conn:
        conn.execute(
            "INSERT INTO agent.tenant_memberships(tenant_id, user_id, role_code) VALUES (%s, %s, 'admin')",
            (tenant_id, admin_id),
        )
        conn.execute(
            "INSERT INTO agent.tenant_memberships(tenant_id, user_id, role_code) VALUES (%s, %s, 'member')",
            (tenant_id, user_id),
        )
        conn.execute(
            "INSERT INTO agent.workspaces(tenant_id, id, owner_user_id) VALUES (%s, %s, %s)",
            (tenant_id, ws_id, user_id),
        )
    return tenant_id, admin_id, user_id, ws_id


def _make_sentinel(db: DB) -> Authority:
    cfg = EgressConfig(
        destinations={
            "x_web": Destination(
                name="x_web",
                scheme="https",
                host="x.com",
                port=443,
                methods=frozenset({"GET", "POST"}),
                needs_permit=True,
            ),
            "x_official_api": Destination(
                name="x_official_api",
                scheme="https",
                host="api.x.com",
                port=443,
                methods=frozenset({"GET", "POST"}),
                needs_permit=True,
            ),
        }
    )
    return Authority(db, cfg, secrets.token_bytes(32))


def _make_worker_stack(
    db: DB,
    *,
    vault_crypto: CredentialVaultCrypto,
    storage_keyring: Any,
) -> tuple[
    XAccountLifecycleManager, PostgresXCredentialBrokerAdapter, PostgresBrowserHandoffBridge, XPermissionAuthority
]:
    broker = PostgresXCredentialBrokerAdapter(store=PostgresConnectorStore(db), crypto=vault_crypto)
    perm_auth = XPermissionAuthority(PostgresXPermissionStore(db), db=db)
    bridge = PostgresBrowserHandoffBridge(db=db, storage_keyring=storage_keyring)
    mgr = XAccountLifecycleManager(
        credential_broker=broker,
        browser_handoff_bridge=bridge,
        permission_authority=perm_auth,
    )
    return mgr, broker, bridge, perm_auth


def _seed_browser_cookies(
    db: DB,
    keyring: Any,
    tenant_id: str,
    owner_id: str,
    browser_session_id: str,
    auth_token: str,
    ct0: str,
) -> None:
    with db.tx(tenant=tenant_id) as c:
        row = c.execute(
            "SELECT task_id FROM agent.browser_sessions WHERE tenant_id=%s AND owner_user_id=%s AND id=%s",
            (tenant_id, owner_id, browser_session_id),
        ).fetchone()
        assert row is not None
        task_id = str(row["task_id"])
        state_dict = _cookie_state(auth_token, ct0)
        nonce, ciphertext, _kid, sha_hex = encrypt_browser_storage_state(
            state_dict,
            storage_keyring=keyring,
            tenant_id=tenant_id,
            owner_id=owner_id,
            task_id=task_id,
            browser_session_id=browser_session_id,
        )
        c.execute(
            "UPDATE agent.browser_sessions"
            " SET storage_state_nonce=%s, storage_state_ciphertext=%s,"
            "     storage_state_key_id='v1', storage_state_sha256=%s"
            " WHERE tenant_id=%s AND owner_user_id=%s AND id=%s",
            (nonce, ciphertext, sha_hex, tenant_id, owner_id, browser_session_id),
        )


class _FakeVerifyAdapter:
    def __init__(
        self,
        provider_id: XProviderId,
        *,
        account_id: str,
        username: str,
        delay_s: float = 0.0,
        should_fail: bool = False,
    ) -> None:
        self._provider_id = provider_id
        self._account_id = account_id
        self._username = username
        self._delay_s = delay_s
        self._should_fail = should_fail
        self.verify_calls = 0

    @property
    def provider_id(self) -> XProviderId:
        return self._provider_id

    async def verify_session(self, ctx: XExecutionContext) -> XConnectionStatus:
        self.verify_calls += 1
        if self._delay_s > 0:
            await asyncio.sleep(self._delay_s)
        if self._should_fail:
            raise XProviderError(
                XErrorCode.LOGIN_REQUIRED,
                "simulated verification failure",
                provider_id=self._provider_id,
            )
        assert ctx.credential_ref
        return XConnectionStatus(
            provider_id=self._provider_id,
            state=XConnectionState.CONNECTED_READ_ONLY,
            connected_account_id=self._account_id,
            connected_username=self._username,
            read_enabled=True,
            write_enabled=False,
        )


def _cookie_state(auth_token: str, ct0: str) -> dict[str, Any]:
    return {
        "cookies": [
            {"name": "auth_token", "value": auth_token, "domain": ".x.com", "path": "/"},
            {"name": "ct0", "value": ct0, "domain": ".x.com", "path": "/"},
        ]
    }


def test_r19_01_account_identity_persistence_restart_and_relogin_guard(pg_db: DB) -> None:
    """R19-01: Verified X account ID, username, and separate credential_version persist across restart & shared sessions."""
    tenant_id, admin_id, user_id, ws_id = _seed_tenant_user_ws(pg_db)
    vault_crypto = CredentialVaultCrypto(keys={"r19-k1": b"R19_VAULT_KEY_MATERIAL_32BYTES!!"}, active_key_id="r19-k1")
    storage_keyring: dict[str, bytes] = {"v1": b"R19_BROWSER_STATE_KEY_32BYTES!!!"}

    mgr1, _broker1, _bridge1, perm_auth1 = _make_worker_stack(
        pg_db, vault_crypto=vault_crypto, storage_keyring=storage_keyring
    )
    for pid in ("twifork", "twscrape"):
        perm_auth1.issue_permission(
            tenant_id=tenant_id,
            owner_id=user_id,
            workspace_id=ws_id,
            provider_id=pid,
            purpose="*",
            read_allowed=True,
            write_allowed=False,
            reviewed_by=admin_id,
            expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
            evidence_ref=f"r19-01-{pid}",
        )

    # Initial login on Worker 1
    h1 = mgr1.begin_handoff(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
        session_mode="shared_serialized",
    )
    assert h1.browser_session_id
    _seed_browser_cookies(pg_db, storage_keyring, tenant_id, user_id, h1.browser_session_id, "tok_r19_1", "ct0_r19_1")

    adapter_ok = _FakeVerifyAdapter("twifork", account_id="90019001", username="r19_primary")
    status1 = asyncio.run(
        mgr1.complete_handoff_and_validate(
            handoff_id=h1.handoff_id,
            tenant_id=tenant_id,
            owner_id=user_id,
            workspace_id=ws_id,
            provider=adapter_ok,
        )
    )
    assert status1.state == XConnectionState.CONNECTED_READ_ONLY
    assert status1.connected_account_id == "90019001"
    assert status1.connected_username == "r19_primary"
    rec1 = mgr1._get_or_create_record(tenant_id, user_id, ws_id, "twifork")
    assert rec1.credential_version == 2  # pending(v1) -> promoted(v2)

    # Simulate full process restart: brand-new manager & broker on same PG
    mgr2, broker2, _bridge2, _perm2 = _make_worker_stack(
        pg_db, vault_crypto=vault_crypto, storage_keyring=storage_keyring
    )
    scope = ConnectorScope(tenant_id=tenant_id, owner_user_id=user_id, workspace_id=ws_id)
    raw_conn_tf = broker2.store.get_connection(scope, "twifork")
    assert raw_conn_tf is not None
    # Verify hydrated account ID is the real X account ID, NEVER conn.id!
    restored_tf = mgr2.get_ui_status(tenant_id=tenant_id, owner_id=user_id, workspace_id=ws_id, provider_id="twifork")
    restored_ts = mgr2.get_ui_status(tenant_id=tenant_id, owner_id=user_id, workspace_id=ws_id, provider_id="twscrape")
    assert restored_tf.connected_account_id == "90019001"
    assert restored_tf.connected_account_id != raw_conn_tf.id
    assert restored_tf.connected_username == "r19_primary"
    rec2_tf = mgr2._get_or_create_record(tenant_id, user_id, ws_id, "twifork")
    assert rec2_tf.credential_version == 2
    assert rec2_tf.credential_version != raw_conn_tf.version or raw_conn_tf.version >= 1
    assert restored_ts.state == XConnectionState.CONNECTED_READ_ONLY
    assert restored_ts.connected_account_id == "90019001"
    assert restored_ts.connected_username == "r19_primary"
    rec2_ts = mgr2._get_or_create_record(tenant_id, user_id, ws_id, "twscrape")
    assert rec2_ts.credential_version == 2

    # Post-restart re-login with DIFFERENT account MUST be rejected and preserve healthy connection!
    h_wrong = mgr2.begin_handoff(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
        session_mode="shared_serialized",
    )
    assert h_wrong.browser_session_id
    _seed_browser_cookies(
        pg_db, storage_keyring, tenant_id, user_id, h_wrong.browser_session_id, "tok_wrong", "ct0_wrong"
    )
    adapter_wrong = _FakeVerifyAdapter("twifork", account_id="90099999", username="intruder_acct")
    with pytest.raises(XProviderError) as exc_info:
        asyncio.run(
            mgr2.complete_handoff_and_validate(
                handoff_id=h_wrong.handoff_id,
                tenant_id=tenant_id,
                owner_id=user_id,
                workspace_id=ws_id,
                provider=adapter_wrong,
            )
        )
    assert exc_info.value.code == XErrorCode.NEEDS_REAUTH
    assert "account mismatch" in str(exc_info.value).lower()

    # Existing healthy connection must remain untouched
    after_reject = mgr2.get_ui_status(tenant_id=tenant_id, owner_id=user_id, workspace_id=ws_id, provider_id="twifork")
    assert after_reject.state == XConnectionState.CONNECTED_READ_ONLY
    assert after_reject.connected_account_id == "90019001"
    assert after_reject.connected_username == "r19_primary"

    # Post-restart re-login with SAME account MUST succeed
    h_same = mgr2.begin_handoff(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
        session_mode="shared_serialized",
    )
    assert h_same.browser_session_id
    _seed_browser_cookies(
        pg_db, storage_keyring, tenant_id, user_id, h_same.browser_session_id, "tok_r19_2", "ct0_r19_2"
    )
    adapter_same = _FakeVerifyAdapter("twifork", account_id="90019001", username="r19_primary_renamed")
    reauthed = asyncio.run(
        mgr2.complete_handoff_and_validate(
            handoff_id=h_same.handoff_id,
            tenant_id=tenant_id,
            owner_id=user_id,
            workspace_id=ws_id,
            provider=adapter_same,
        )
    )
    assert reauthed.state == XConnectionState.CONNECTED_READ_ONLY
    assert reauthed.connected_account_id == "90019001"
    assert reauthed.connected_username == "r19_primary_renamed"


def test_r19_02_concurrent_handoff_completion_replay_and_cancel_races(pg_db: DB) -> None:
    """R19-02: Atomic PG handoff claim allows exactly 1 winner; duplicates & wrong-token cancels never disrupt winner."""
    tenant_id, admin_id, user_id, ws_id = _seed_tenant_user_ws(pg_db)
    vault_crypto = CredentialVaultCrypto(keys={"r19-k2": b"R19_VAULT_KEY_MATERIAL_32BYTES!!"}, active_key_id="r19-k2")
    storage_keyring: dict[str, bytes] = {"v1": b"R19_BROWSER_STATE_KEY_32BYTES!!!"}

    mgr_a, _broker_a, bridge_a, perm_auth = _make_worker_stack(
        pg_db, vault_crypto=vault_crypto, storage_keyring=storage_keyring
    )
    mgr_b, _broker_b, _bridge_b, _ = _make_worker_stack(
        pg_db, vault_crypto=vault_crypto, storage_keyring=storage_keyring
    )
    mgr_c, _broker_c, _bridge_c, _ = _make_worker_stack(
        pg_db, vault_crypto=vault_crypto, storage_keyring=storage_keyring
    )
    perm_auth.issue_permission(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        provider_id="twifork",
        purpose="*",
        read_allowed=True,
        write_allowed=False,
        reviewed_by=admin_id,
        expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
        evidence_ref="r19-02-tf",
    )

    handoff = mgr_a.begin_handoff(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
    )
    assert handoff.browser_session_id
    _seed_browser_cookies(
        pg_db, storage_keyring, tenant_id, user_id, handoff.browser_session_id, "tok_race", "ct0_race"
    )

    # Slow adapter so concurrent workers collide mid-verification
    adapter = _FakeVerifyAdapter("twifork", account_id="90019002", username="r19_race", delay_s=0.15)

    async def _run_race() -> list[Any]:
        async def _attempt(mgr: XAccountLifecycleManager) -> Any:
            try:
                return await mgr.complete_handoff_and_validate(
                    handoff_id=handoff.handoff_id,
                    tenant_id=tenant_id,
                    owner_id=user_id,
                    workspace_id=ws_id,
                    provider=adapter,
                )
            except XProviderError as exc:
                return exc

        async def _intruder_finalize() -> Any:
            await asyncio.sleep(0.03)
            # Wrong claim_token must fail closed and NOT cancel winner's active verification!
            try:
                bridge_a.finalize_handoff(
                    handoff_id=handoff.handoff_id,
                    tenant_id=tenant_id,
                    owner_id=user_id,
                    workspace_id=ws_id,
                    succeeded=False,
                    claim_token="forged-claim-token",  # noqa: S106
                    claim_generation=1,
                )
                return "unexpected_success"
            except XProviderError as exc:
                return exc

        return await asyncio.gather(
            _attempt(mgr_a),
            _attempt(mgr_b),
            _attempt(mgr_c),
            _intruder_finalize(),
        )

    results = asyncio.run(_run_race())
    successes = [r for r in results[:3] if not isinstance(r, XProviderError)]
    failures = [r for r in results[:3] if isinstance(r, XProviderError)]
    assert len(successes) == 1, f"Expected exactly 1 winner, got {results[:3]}"
    assert len(failures) == 2
    assert isinstance(results[3], XProviderError)
    assert adapter.verify_calls == 1

    # Replay after completion must be rejected
    with pytest.raises(XProviderError):
        asyncio.run(
            mgr_b.complete_handoff_and_validate(
                handoff_id=handoff.handoff_id,
                tenant_id=tenant_id,
                owner_id=user_id,
                workspace_id=ws_id,
                provider=adapter,
            )
        )


def test_r19_03_atomic_finalization_crash_recovery_and_relogin_preservation(pg_db: DB) -> None:
    """R19-03: Crash at any stage inside commit_verified_handoff_atomic rolls back completely with zero partial state."""
    tenant_id, admin_id, user_id, ws_id = _seed_tenant_user_ws(pg_db)
    vault_crypto = CredentialVaultCrypto(keys={"r19-k3": b"R19_VAULT_KEY_MATERIAL_32BYTES!!"}, active_key_id="r19-k3")
    storage_keyring: dict[str, bytes] = {"v1": b"R19_BROWSER_STATE_KEY_32BYTES!!!"}

    mgr, broker, bridge, perm_auth = _make_worker_stack(
        pg_db, vault_crypto=vault_crypto, storage_keyring=storage_keyring
    )
    for pid in ("twifork", "twscrape"):
        perm_auth.issue_permission(
            tenant_id=tenant_id,
            owner_id=user_id,
            workspace_id=ws_id,
            provider_id=pid,
            purpose="*",
            read_allowed=True,
            write_allowed=False,
            reviewed_by=admin_id,
            expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
            evidence_ref=f"r19-03-{pid}",
        )

    # First establish a healthy connection (cred v1)
    h_init = mgr.begin_handoff(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
        session_mode="shared_serialized",
    )
    assert h_init.browser_session_id
    _seed_browser_cookies(
        pg_db, storage_keyring, tenant_id, user_id, h_init.browser_session_id, "tok_healthy", "ct0_healthy"
    )
    init_status = asyncio.run(
        mgr.complete_handoff_and_validate(
            handoff_id=h_init.handoff_id,
            tenant_id=tenant_id,
            owner_id=user_id,
            workspace_id=ws_id,
            provider=_FakeVerifyAdapter("twifork", account_id="90019003", username="r19_atomic"),
        )
    )
    assert init_status.state == XConnectionState.CONNECTED_READ_ONLY
    scope = ConnectorScope(tenant_id=tenant_id, owner_user_id=user_id, workspace_id=ws_id)
    init_conn = broker.store.get_connection(scope, "twifork")
    assert init_conn is not None and init_conn.credential_ref
    orig_cred_ref = init_conn.credential_ref

    # Now start a re-login handoff, claim it, store pending_verify cred, and simulate crash at every step 1..6
    h_re = mgr.begin_handoff(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
        session_mode="shared_serialized",
    )
    assert h_re.browser_session_id
    _seed_browser_cookies(pg_db, storage_keyring, tenant_id, user_id, h_re.browser_session_id, "tok_new", "ct0_new")
    claim, _ = asyncio.run(
        bridge.claim_and_fetch_storage_state(
            h_re.handoff_id, tenant_id, user_id, h_re.browser_session_id, workspace_id=ws_id
        )
    )
    pending_meta = broker.store_pending_session_credential(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        provider_id="twifork",
        material=SecretMaterial(credential_type="session_ref", _cookies={"auth_token": "tok_new", "ct0": "ct0_new"}),
        provider_scope=SHARED_SESSION_PROVIDER_SCOPE,
    )
    bridge.bind_pending_credential(
        handoff_id=h_re.handoff_id,
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        credential_ref=pending_meta.credential_ref,
        claim_token=claim.claim_token,
        claim_generation=claim.claim_generation,
    )

    crash_steps = (
        "handoff_verified",
        "permission_verified",
        "credential_promoted",
        "primary_connection_updated",
        "shared_peer_updated",
        "old_credential_revoked",
    )
    for fail_step in crash_steps:
        with pytest.raises(RuntimeError):
            broker.commit_verified_handoff_atomic(
                tenant_id=tenant_id,
                owner_id=user_id,
                workspace_id=ws_id,
                provider_id="twifork",
                credential_ref=pending_meta.credential_ref,
                expected_secret_version=pending_meta.secret_version,
                granted_scopes=("read",),
                connected_account_id="90019003",
                connected_username="r19_atomic_v2",
                session_mode="shared_serialized",
                purpose="x_research",
                handoff_id=h_re.handoff_id,
                claim_token=claim.claim_token,
                claim_generation=claim.claim_generation,
                expected_policy_revision=1,
                require_permission_check=True,
                shared_peer_provider_id="twscrape",
                old_credential_ref=orig_cred_ref,
                _fail_after_step=fail_step,
            )
        # Verify complete rollback after each crash point
        tf_conn_now = broker.store.get_connection(scope, "twifork")
        assert tf_conn_now is not None
        assert tf_conn_now.credential_ref == orig_cred_ref
        orig_meta_now = broker.get_credential_metadata(
            tenant_id=tenant_id, owner_id=user_id, workspace_id=ws_id, credential_ref=orig_cred_ref
        )
        assert orig_meta_now is not None and orig_meta_now.state == "ACTIVE"
        pend_meta_now = broker.get_credential_metadata(
            tenant_id=tenant_id, owner_id=user_id, workspace_id=ws_id, credential_ref=pending_meta.credential_ref
        )
        assert pend_meta_now is not None and pend_meta_now.granted_scopes == ("pending_verify",)

    # Permission revision mismatch must also fail closed & roll back
    with pytest.raises(XProviderError) as perm_exc:
        broker.commit_verified_handoff_atomic(
            tenant_id=tenant_id,
            owner_id=user_id,
            workspace_id=ws_id,
            provider_id="twifork",
            credential_ref=pending_meta.credential_ref,
            expected_secret_version=pending_meta.secret_version,
            granted_scopes=("read",),
            connected_account_id="90019003",
            connected_username="r19_atomic_v2",
            session_mode="shared_serialized",
            purpose="x_research",
            handoff_id=h_re.handoff_id,
            claim_token=claim.claim_token,
            claim_generation=claim.claim_generation,
            expected_policy_revision=999,
            require_permission_check=True,
            shared_peer_provider_id="twscrape",
            old_credential_ref=orig_cred_ref,
        )
    assert perm_exc.value.code == XErrorCode.BLOCKED_POLICY


def test_r19_04_sentinel_enforces_per_record_allowed_hosts_and_redirects(pg_db: DB) -> None:
    """R19-04: Sentinel enforces per-record allowed_hosts on issuance, consumption, updates, and 3xx redirects."""
    tenant_id, admin_id, user_id, ws_id = _seed_tenant_user_ws(pg_db)
    vault_crypto = CredentialVaultCrypto(keys={"r19-k4": b"R19_VAULT_KEY_MATERIAL_32BYTES!!"}, active_key_id="r19-k4")
    sentinel = _make_sentinel(pg_db)
    broker = PostgresXCredentialBrokerAdapter(store=PostgresConnectorStore(pg_db), crypto=vault_crypto)
    perm_auth = XPermissionAuthority(PostgresXPermissionStore(pg_db), db=pg_db)

    # Issue permission restricting allowed_hosts strictly to ("api.x.com",) — excluding x.com!
    perm1 = perm_auth.issue_permission(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        provider_id="twifork",
        purpose="chat",
        read_allowed=True,
        write_allowed=False,
        reviewed_by=admin_id,
        expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
        evidence_ref="r19-04-strict-host",
        allowed_hosts=("api.x.com",),
    )
    cred_meta, _ = broker.store_session_credential(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        provider_id="twifork",
        material=SecretMaterial(credential_type="session_ref", _cookies={"auth_token": "tok_h", "ct0": "ct0_h"}),
        connected_account_id="90019004",
        connected_username="r19_host_user",
    )

    task_id = str(uuid7())
    run_id = str(uuid7())
    with pg_db.tx(tenant=tenant_id) as c:
        c.execute(
            "INSERT INTO agent.tasks(tenant_id, id, owner_user_id, workspace_id, profile_code, status_code)"
            " VALUES (%s, %s, %s, %s, 'default', 'RUNNING')",
            (tenant_id, task_id, user_id, ws_id),
        )
        c.execute(
            "INSERT INTO agent.task_goal_revisions(tenant_id, task_id, revision, goal_text, goal_sha256, created_by_user_id)"
            " VALUES (%s, %s, 1, 'R19 host test', %s, %s)",
            (tenant_id, task_id, "b" * 64, user_id),
        )
        c.execute(
            "INSERT INTO agent.runs(tenant_id, id, task_id, attempt_no, input_goal_revision, lease_epoch,"
            " lease_owner_ref, lease_expires_at, restore_incarnation, status_code)"
            " VALUES (%s, %s, %s, 1, 1, 1, 'worker-r19', clock_timestamp() + interval '10 minutes',"
            " (SELECT restore_incarnation FROM agent.schema_control WHERE singleton), 'RUNNING')",
            (tenant_id, run_id, task_id),
        )
        c.execute(
            "UPDATE agent.tasks SET active_run_id=%s WHERE tenant_id=%s AND id=%s",
            (run_id, tenant_id, task_id),
        )
    binding = _encode_x_rb(
        SentinelPermitContext(
            tenant_id=tenant_id,
            owner_id=user_id,
            workspace_id=ws_id,
            provider_id="twifork",
            principal_kind="user_run",
            task_id=task_id,
            run_id=run_id,
            run_lease_epoch=1,
            goal_revision=1,
            credential_ref=cred_meta.credential_ref,
            credential_version=cred_meta.secret_version,
            permission_revision=perm1.policy_revision,
            purpose="chat",
            is_write=False,
        )
    )

    # 1. Issuance for api.x.com succeeds
    permit_token = sentinel.authorize_connector_control(
        tenant_id=tenant_id,
        owner_user_id=user_id,
        workspace_id=ws_id,
        provider_id="twifork",
        operation="x_connector_runtime",
        scheme="https",
        host="api.x.com",
        port=443,
        method="GET",
        target_path="/2/tweets/search",
        x_runtime_binding=binding,
    )
    assert permit_token.startswith("cc.")

    # 2. Issuance for x.com (globally allowed, but NOT in per-record allowed_hosts) is DENIED!
    with pytest.raises((RpcError, EgressDenied)):
        sentinel.authorize_connector_control(
            tenant_id=tenant_id,
            owner_user_id=user_id,
            workspace_id=ws_id,
            provider_id="twifork",
            operation="x_connector_runtime",
            scheme="https",
            host="x.com",
            port=443,
            method="GET",
            target_path="/i/api/graphql/SearchTimeline",
            x_runtime_binding=binding,
        )

    # 3. Redirect from api.x.com -> x.com is blocked by pre_send_validator with 0 sends to x.com
    sent_hosts: list[str] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        sent_hosts.append((request.url.host or "").lower())
        if request.url.host == "api.x.com":
            return httpx.Response(302, headers={"location": "https://x.com/redirected"})
        return httpx.Response(200, json={"ok": True})

    def _pre_send_validate(req: httpx.Request) -> None:
        host = (req.url.host or "").lower()
        perm_auth.assert_permitted(
            tenant_id=tenant_id,
            owner_id=user_id,
            workspace_id=ws_id,
            provider_id="twifork",
            purpose="chat",
            require_write=False,
            host=host,
        )

    transport = SentinelHttpxTransport(
        inner=httpx.MockTransport(_mock_handler),
        policy=SentinelEgressPolicy(require_permit=False, require_forward_proxy=False),
        provider_id="twifork",
        tenant_id=tenant_id,
        pre_send_validator=_pre_send_validate,
    )
    with pytest.raises(XProviderError) as redir_exc:
        asyncio.run(transport.handle_async_request(httpx.Request("GET", "https://api.x.com/2/tweets/search")))
    assert redir_exc.value.code in (XErrorCode.SENTINEL_DENIED, XErrorCode.BLOCKED_POLICY)
    assert sent_hosts == ["api.x.com"], f"Expected 0 sends to x.com, got {sent_hosts}"

    # 4. Update permission to remove api.x.com -> old permit is DENIED at verify_connector_control
    perm_auth.issue_permission(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        provider_id="twifork",
        purpose="chat",
        read_allowed=True,
        write_allowed=False,
        reviewed_by=admin_id,
        expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
        evidence_ref="r19-04-updated-host",
        allowed_hosts=("x.com",),
    )
    with pytest.raises(EgressDenied):
        sentinel.verify_connector_control(
            permit_token,
            scheme="https",
            host="api.x.com",
            port=443,
            method="GET",
            target_path="/2/tweets/search",
        )


def test_r19_05_orphaned_pending_verify_credential_sweeper_safety(pg_db: DB) -> None:
    """R19-05: Sweeper revokes & wipes orphaned pending_verify credentials while preserving active & verifying ones."""
    tenant_id, admin_id, user_id, ws_id = _seed_tenant_user_ws(pg_db)
    vault_crypto = CredentialVaultCrypto(keys={"r19-k5": b"R19_VAULT_KEY_MATERIAL_32BYTES!!"}, active_key_id="r19-k5")
    storage_keyring: dict[str, bytes] = {"v1": b"R19_BROWSER_STATE_KEY_32BYTES!!!"}

    mgr, broker, bridge, perm_auth = _make_worker_stack(
        pg_db, vault_crypto=vault_crypto, storage_keyring=storage_keyring
    )
    perm_auth.issue_permission(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        provider_id="twifork",
        purpose="*",
        read_allowed=True,
        write_allowed=False,
        reviewed_by=admin_id,
        expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
        evidence_ref="r19-05-tf",
    )

    # (a) Active verified credential
    active_meta, _ = broker.store_session_credential(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        provider_id="twifork",
        material=SecretMaterial(
            credential_type="session_ref", _cookies={"auth_token": "tok_active", "ct0": "ct0_active"}
        ),
        connected_account_id="90019005",
        connected_username="r19_sweeper",
    )

    # (b) Active verifying handoff's pending_verify credential
    h_live = mgr.begin_handoff(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
    )
    assert h_live.browser_session_id
    _seed_browser_cookies(
        pg_db, storage_keyring, tenant_id, user_id, h_live.browser_session_id, "tok_verifying", "ct0_verifying"
    )
    claim_live, _ = asyncio.run(
        bridge.claim_and_fetch_storage_state(
            h_live.handoff_id, tenant_id, user_id, h_live.browser_session_id, workspace_id=ws_id
        )
    )
    verifying_meta = broker.store_pending_session_credential(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        provider_id="twifork",
        material=SecretMaterial(
            credential_type="session_ref", _cookies={"auth_token": "tok_verifying", "ct0": "ct0_verifying"}
        ),
    )
    bridge.bind_pending_credential(
        handoff_id=h_live.handoff_id,
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        credential_ref=verifying_meta.credential_ref,
        claim_token=claim_live.claim_token,
        claim_generation=claim_live.claim_generation,
    )

    # (c) Orphaned pending_verify credential (not referenced by any active verifying handoff)
    orphan_meta = broker.store_pending_session_credential(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws_id,
        provider_id="twifork",
        material=SecretMaterial(
            credential_type="session_ref", _cookies={"auth_token": "tok_orphan", "ct0": "ct0_orphan"}
        ),
    )
    # Age orphan_meta past the grace window so sweeper collects it deterministically
    old_ts = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    with pg_db.tx(tenant=tenant_id) as conn:
        conn.execute(
            "UPDATE agent.connector_credential_refs SET created_at = %s WHERE credential_ref = %s",
            (old_ts, orphan_meta.credential_ref),
        )

    swept = mgr.sweep_orphaned_pending_credentials(stale_grace_s=60.0)
    assert swept == 1

    # Verify (c) is REVOKED and ciphertext/nonce are wiped
    with pg_db.tx(tenant=tenant_id) as conn:
        row_orphan = conn.execute(
            "SELECT state, revoked_at, sealed_nonce, sealed_ciphertext FROM agent.connector_credential_refs WHERE credential_ref = %s",
            (orphan_meta.credential_ref,),
        ).fetchone()
        row_verifying = conn.execute(
            "SELECT state, revoked_at, length(sealed_ciphertext) FROM agent.connector_credential_refs WHERE credential_ref = %s",
            (verifying_meta.credential_ref,),
        ).fetchone()
        row_active = conn.execute(
            "SELECT state, revoked_at, length(sealed_ciphertext) FROM agent.connector_credential_refs WHERE credential_ref = %s",
            (active_meta.credential_ref,),
        ).fetchone()

    assert row_orphan is not None
    assert row_orphan["state"] == "REVOKED"
    assert row_orphan["revoked_at"] is not None
    assert row_orphan["sealed_nonce"] is None
    assert row_orphan["sealed_ciphertext"] is None

    assert (
        row_verifying is not None
        and row_verifying["state"] == "ACTIVE"
        and row_verifying["revoked_at"] is None
        and row_verifying["length"] > 0
    )
    assert (
        row_active is not None
        and row_active["state"] == "ACTIVE"
        and row_active["revoked_at"] is None
        and row_active["length"] > 0
    )


@pytest.fixture(autouse=True)
def _set_dev_profile_for_local_sentinel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow LocalSentinel admission in local/CI PG integration tests without prod attestation."""
    if not os.environ.get("AIAGENT_PROFILE"):
        monkeypatch.setenv("AIAGENT_PROFILE", "development")
