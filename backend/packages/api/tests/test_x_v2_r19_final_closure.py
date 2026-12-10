"""R19-Final Closure Tests on Real PostgreSQL 15:
- R19-F02: Rust UI <-> /v1/connectors/x/* API contract parity (including backward-compatible /handoff/abort)
- R19-F03: Managed Browser Takeover Handoff E2E (browser_session_id binding, substitution denial, official_x_api OAuth separation)
- R19-F04: Permission revocation/revision/abort concurrency races against commit_verified_handoff_atomic()
- R19-F05: Same-owner cross-workspace monitor isolation negative tests
- R19-F06: Fail-closed required handoff/claim/permission bindings & production raw storage_state block
"""

from __future__ import annotations

import asyncio
import os
import secrets
import threading
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from aiagent_api.x_connector_routes import create_x_connector_router
from aiagent_connectors.credentials import CredentialVaultCrypto, SecretMaterial
from aiagent_connectors.store import PostgresConnectorStore
from aiagent_connectors.x_v2.auth_lifecycle import XAccountLifecycleManager
from aiagent_connectors.x_v2.browser_handoff_bridge import (
    PostgresBrowserHandoffBridge,
    encrypt_browser_storage_state,
)
from aiagent_connectors.x_v2.contracts import (
    XCapability,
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
from aiagent_connectors.x_v2.port import XProviderRegistry, XProviderRouter
from aiagent_connectors.x_v2.sentinel_transport import (
    SentinelPermitContext,
    encode_x_runtime_binding,
)
from aiagent_core import migrate
from aiagent_core.commands import Scope
from aiagent_core.db import Database as DB
from aiagent_domain import uuid7
from aiagent_domain.rpcwire import RpcError
from aiagent_event_ingestion.x_v2_monitor import InMemoryXMonitorStateStore, XAutonomousMonitorService
from aiagent_sentinel.authority import DestinationPolicy as Destination
from aiagent_sentinel.authority import EgressConfig
from aiagent_sentinel.authority import Sentinel as Authority
from fastapi import FastAPI
from fastapi.testclient import TestClient

PG_URL_BASE = os.environ.get("AIAGENT_TEST_PG_URL") or os.environ.get("DATABASE_URL")


def _create_isolated_pg_db() -> tuple[str, str]:
    if not PG_URL_BASE:
        pytest.skip("AIAGENT_TEST_PG_URL / DATABASE_URL not configured")
    db_name = f"x_v2_r19f_{uuid.uuid4().hex[:8]}"
    parsed = urlparse(PG_URL_BASE)
    admin_url = urlunparse(parsed._replace(path="/postgres"))
    target_url = urlunparse(parsed._replace(path=f"/{db_name}"))
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{db_name}"')
    return db_name, target_url


def _drop_isolated_pg_db(db_name: str) -> None:
    if not PG_URL_BASE:
        return
    parsed = urlparse(PG_URL_BASE)
    admin_url = urlunparse(parsed._replace(path="/postgres"))
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
            (db_name,),
        )
        conn.execute(f'DROP DATABASE IF EXISTS "{db_name}"')


@pytest.fixture
def pg_db() -> Any:
    db_name, target_url = _create_isolated_pg_db()
    db: DB | None = None
    try:
        db = DB(target_url)
        migrate.up(target_url)
        yield db
    finally:
        if db is not None:
            db.close()
        _drop_isolated_pg_db(db_name)


def _seed_tenant_user_two_workspaces(db: DB) -> tuple[str, str, str, str, str]:
    tenant_id = str(uuid7())
    admin_id = str(uuid7())
    user_id = str(uuid7())
    ws1 = str(uuid7())
    ws2 = str(uuid7())
    with db.tx() as c:
        c.execute("INSERT INTO agent.tenants(id) VALUES (%s)", (tenant_id,))
        c.execute("INSERT INTO agent.users(id) VALUES (%s)", (admin_id,))
        c.execute("INSERT INTO agent.users(id) VALUES (%s)", (user_id,))
    with db.tx(tenant=tenant_id) as c:
        c.execute(
            "INSERT INTO agent.tenant_memberships(tenant_id, user_id, role_code) VALUES (%s, %s, 'admin')",
            (tenant_id, admin_id),
        )
        c.execute(
            "INSERT INTO agent.tenant_memberships(tenant_id, user_id, role_code) VALUES (%s, %s, 'member')",
            (tenant_id, user_id),
        )
        c.execute(
            "INSERT INTO agent.workspaces(tenant_id, id, owner_user_id) VALUES (%s, %s, %s)", (tenant_id, ws1, user_id)
        )
        c.execute(
            "INSERT INTO agent.workspaces(tenant_id, id, owner_user_id) VALUES (%s, %s, %s)", (tenant_id, ws2, user_id)
        )
    return tenant_id, admin_id, user_id, ws1, ws2


def _seed_browser_cookies(
    db: DB,
    storage_keyring: dict[str, bytes],
    tenant_id: str,
    user_id: str,
    browser_session_id: str,
    auth_token: str,
    ct0: str,
) -> None:
    with db.tx(tenant=tenant_id) as c:
        row = c.execute(
            "SELECT task_id FROM agent.browser_sessions WHERE tenant_id=%s AND id=%s",
            (tenant_id, browser_session_id),
        ).fetchone()
        assert row is not None
        task_id = str(row["task_id"])
    state = {
        "cookies": [
            {"name": "auth_token", "value": auth_token, "domain": ".x.com", "path": "/"},
            {"name": "ct0", "value": ct0, "domain": ".x.com", "path": "/"},
        ]
    }
    nonce, ct, key_id, sha_hex = encrypt_browser_storage_state(
        state,
        storage_keyring=storage_keyring,
        tenant_id=tenant_id,
        owner_id=user_id,
        task_id=task_id,
        browser_session_id=browser_session_id,
    )
    with db.tx(tenant=tenant_id) as c:
        c.execute(
            "UPDATE agent.browser_sessions"
            " SET storage_state_nonce=%s, storage_state_ciphertext=%s,"
            "     storage_state_key_id=%s, storage_state_sha256=%s, updated_at=now()"
            " WHERE tenant_id=%s AND id=%s",
            (nonce, ct, key_id, sha_hex, tenant_id, browser_session_id),
        )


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


class _SentinelVerifyingFakeProvider:
    """Fake X provider that exercises real Sentinel user_session_verify authorization before returning verified identity."""

    def __init__(
        self,
        provider_id: XProviderId,
        *,
        sentinel: Authority,
        account_id: str,
        username: str,
    ) -> None:
        self._provider_id = provider_id
        self._sentinel = sentinel
        self._account_id = account_id
        self._username = username
        self.last_verify_ctx: XExecutionContext | None = None

    @property
    def provider_id(self) -> XProviderId:
        return self._provider_id

    def supported_capabilities(self) -> frozenset[XCapability]:
        return frozenset({XCapability.SEARCH_POSTS})

    async def verify_session(self, ctx: XExecutionContext) -> XConnectionStatus:
        self.last_verify_ctx = ctx
        binding = encode_x_runtime_binding(
            SentinelPermitContext(
                tenant_id=ctx.tenant_id,
                owner_id=ctx.owner_id,
                workspace_id=ctx.workspace_id,
                provider_id=self._provider_id,
                principal_kind="user_session_verify",
                handoff_id=ctx.handoff_id,
                handoff_claim_token=ctx.handoff_claim_token,
                handoff_claim_generation=ctx.handoff_claim_generation,
                credential_ref=ctx.credential_ref,
                credential_version=1,
                permission_revision=ctx.permission_revision,
                purpose=ctx.purpose,
                is_write=False,
            )
        )
        token = self._sentinel.authorize_connector_control(
            tenant_id=ctx.tenant_id,
            owner_user_id=ctx.owner_id,
            workspace_id=ctx.workspace_id,
            provider_id=self._provider_id,
            operation="x_connector_runtime",
            scheme="https",
            host="x.com",
            port=443,
            method="GET",
            target_path="/1.1/account/verify_credentials.json",
            x_runtime_binding=binding,
        )
        assert token.startswith("cc.")
        return XConnectionStatus(
            provider_id=self._provider_id,
            state=XConnectionState.CONNECTED_READ_ONLY,
            read_enabled=True,
            write_enabled=False,
            connected_account_id=self._account_id,
            connected_username=self._username,
        )


def test_r19_f02_and_f03_product_api_contracts_and_browser_takeover_e2e(
    pg_db: DB, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    """R19-F02 + R19-F03: Full FastAPI route contract parity, Browser Takeover E2E, substitution denial, and OAuth separation."""
    tenant_id, admin_id, user_id, ws1, _ws2 = _seed_tenant_user_two_workspaces(pg_db)
    vault_crypto = CredentialVaultCrypto(keys={"r19f-k1": b"R19F_VAULT_KEY_MATERIAL_32BYTE!!"}, active_key_id="r19f-k1")
    storage_keyring: dict[str, bytes] = {"v1": b"R19F_BROWSER_STATE_KEY_32BYTES!!"}

    broker = PostgresXCredentialBrokerAdapter(store=PostgresConnectorStore(pg_db), crypto=vault_crypto)
    bridge = PostgresBrowserHandoffBridge(db=pg_db, storage_keyring=storage_keyring)
    perm_auth = XPermissionAuthority(PostgresXPermissionStore(pg_db), db=pg_db)
    sentinel = _make_sentinel(pg_db)

    perm_auth.issue_permission(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="*",
        read_allowed=True,
        write_allowed=False,
        reviewed_by=admin_id,
        expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
        evidence_ref="r19-f02-f03-e2e",
    )

    lifecycle = XAccountLifecycleManager(
        credential_broker=broker,
        browser_handoff_bridge=bridge,
        permission_authority=perm_auth,
    )
    registry = XProviderRegistry()
    fake_tf = _SentinelVerifyingFakeProvider("twifork", sentinel=sentinel, account_id="91900001", username="r19f_user")
    registry.register(fake_tf)  # type: ignore[arg-type]
    monitor_service = XAutonomousMonitorService(router=XProviderRouter(registry), store=InMemoryXMonitorStateStore())

    current_scope = {"scope": Scope(tenant_id=tenant_id, user_id=user_id, workspace_id=ws1)}

    def _scope_dep() -> Scope:
        return current_scope["scope"]

    app = FastAPI()
    app.include_router(
        create_x_connector_router(
            registry=registry,
            lifecycle=lifecycle,
            scope_dep=_scope_dep,
            admin_verifier=lambda _t, _u: True,
            permission_authority=perm_auth,
            monitor_service=monitor_service,
        )
    )
    client = TestClient(app)

    # 1. GET /v1/connectors/x/status
    r_stat = client.get("/v1/connectors/x/status")
    assert r_stat.status_code == 200
    body_stat = r_stat.json()
    assert body_stat["ui_contract_version"] == "x-connector-ui-v2"
    assert len(body_stat["providers"]) == 3

    # 2. POST /v1/connectors/x/providers/twifork/toggle
    r_tog = client.post("/v1/connectors/x/providers/twifork/toggle", json={"enabled": True})
    assert r_tog.status_code == 200
    assert r_tog.json()["enabled"] is True

    # 3. R19-F03: official_x_api MUST be rejected on unofficial /handoff/start (uses OAuth instead)
    r_off = client.post(
        "/v1/connectors/x/handoff/start",
        json={"provider_id": "official_x_api", "user_consent_attested": True, "purpose": "chat"},
    )
    assert r_off.status_code == 400

    # 4. R19-F02: Backward-compatible /handoff/abort via JSON body (Rust client) AND query param (legacy)
    r_h1 = client.post(
        "/v1/connectors/x/handoff/start",
        json={"provider_id": "twifork", "user_consent_attested": True, "purpose": "chat"},
    )
    assert r_h1.status_code == 200
    h1 = r_h1.json()
    assert h1["browser_session_id"]
    assert h1["takeover_start_route"] == f"/v1/browser/sessions/{h1['browser_session_id']}/takeover/start"
    assert h1["expires_at"]
    assert h1["manual_cookie_paste_allowed"] is False

    # Conflicting query vs body handoff_id MUST be rejected (400)
    r_conflict = client.post(
        f"/v1/connectors/x/handoff/abort?handoff_id={h1['handoff_id']}",
        json={"handoff_id": "xh_other", "provider_id": "twifork"},
    )
    assert r_conflict.status_code == 400

    # Substituted browser_session_id on abort MUST be rejected (403)
    r_bad_bs = client.post(
        "/v1/connectors/x/handoff/abort",
        json={"handoff_id": h1["handoff_id"], "provider_id": "twifork", "browser_session_id": str(uuid7())},
    )
    assert r_bad_bs.status_code == 403

    # Rust client JSON body abort MUST succeed (200)
    r_ab_json = client.post(
        "/v1/connectors/x/handoff/abort",
        json={"handoff_id": h1["handoff_id"], "provider_id": "twifork", "browser_session_id": h1["browser_session_id"]},
    )
    assert r_ab_json.status_code == 200
    assert r_ab_json.json()["aborted"] is True

    # Legacy query param abort MUST also still work (200)
    r_h2 = client.post(
        "/v1/connectors/x/handoff/start",
        json={"provider_id": "twifork", "user_consent_attested": True, "purpose": "chat"},
    )
    assert r_h2.status_code == 200
    h2_id = r_h2.json()["handoff_id"]
    r_ab_q = client.post(f"/v1/connectors/x/handoff/abort?handoff_id={h2_id}")
    assert r_ab_q.status_code == 200
    assert r_ab_q.json()["aborted"] is True

    # 5. R19-F03: Managed Browser Takeover E2E (start -> encrypted storage_state -> substitution denial -> Sentinel verify -> connected)
    r_h3 = client.post(
        "/v1/connectors/x/handoff/start",
        json={"provider_id": "twifork", "user_consent_attested": True, "purpose": "chat"},
    )
    assert r_h3.status_code == 200
    h3 = r_h3.json()
    bsid3 = h3["browser_session_id"]
    _seed_browser_cookies(pg_db, storage_keyring, tenant_id, user_id, bsid3, "tok_f03_live", "ct0_f03_live")

    # Substituting another browser_session_id MUST be denied (403)
    r_sub_bs = client.post(
        "/v1/connectors/x/handoff/complete",
        json={"handoff_id": h3["handoff_id"], "browser_session_id": str(uuid7()), "provider_id": "twifork"},
    )
    assert r_sub_bs.status_code == 403

    # Substituting another provider_id MUST be denied (403)
    registry.register(
        _SentinelVerifyingFakeProvider("twscrape", sentinel=sentinel, account_id="91900001", username="r19f_user")
    )  # type: ignore[arg-type]
    r_sub_prov = client.post(
        "/v1/connectors/x/handoff/complete",
        json={"handoff_id": h3["handoff_id"], "browser_session_id": bsid3, "provider_id": "twscrape"},
    )
    assert r_sub_prov.status_code == 403

    # Valid completion with bound handoff_id + browser_session_id + provider_id succeeds through real Sentinel!
    r_comp = client.post(
        "/v1/connectors/x/handoff/complete",
        json={"handoff_id": h3["handoff_id"], "browser_session_id": bsid3, "provider_id": "twifork"},
    )
    assert r_comp.status_code == 200, r_comp.text
    comp_body = r_comp.json()
    assert comp_body["state"] == "CONNECTED_READ_ONLY"
    assert comp_body["connected_account_id"] == "91900001"
    assert comp_body["connected_username"] == "r19f_user"
    assert fake_tf.last_verify_ctx is not None
    assert fake_tf.last_verify_ctx.handoff_claim_token
    assert fake_tf.last_verify_ctx.handoff_claim_generation == 1

    # Status reflects verified account + promoted credential version
    r_stat2 = client.get("/v1/connectors/x/status")
    assert r_stat2.status_code == 200
    tf_entry = next(p for p in r_stat2.json()["providers"] if p["provider_id"] == "twifork")
    assert tf_entry["connection"]["connected_account_id"] == "91900001"
    assert tf_entry["connection"]["connected_username"] == "r19f_user"

    # 6. Disconnect revokes cleanly
    r_dis = client.post("/v1/connectors/x/disconnect", json={"provider_id": "twifork"})
    assert r_dis.status_code == 200
    assert r_dis.json()["state"] == "REVOKED"


def test_r19_f04_permission_race_and_concurrent_commit_safety_pg15(pg_db: DB) -> None:
    """R19-F04: Serialize permission revoke/revision update and handoff abort against commit_verified_handoff_atomic on real PG15."""
    tenant_id, admin_id, user_id, ws1, _ws2 = _seed_tenant_user_two_workspaces(pg_db)
    vault_crypto = CredentialVaultCrypto(keys={"r19f-k4": b"R19F_VAULT_KEY_MATERIAL_32BYTE!!"}, active_key_id="r19f-k4")
    storage_keyring: dict[str, bytes] = {"v1": b"R19F_BROWSER_STATE_KEY_32BYTES!!"}

    broker = PostgresXCredentialBrokerAdapter(store=PostgresConnectorStore(pg_db), crypto=vault_crypto)
    bridge = PostgresBrowserHandoffBridge(db=pg_db, storage_keyring=storage_keyring)
    perm_auth = XPermissionAuthority(PostgresXPermissionStore(pg_db), db=pg_db)

    perm1 = perm_auth.issue_permission(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="*",
        read_allowed=True,
        write_allowed=False,
        reviewed_by=admin_id,
        expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
        evidence_ref="r19-f04-rev1",
    )

    # Seed an existing healthy connection first (must never be destroyed by failed re-login races)
    healthy_meta, _ = broker.store_session_credential(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws1,
        provider_id="twifork",
        material=SecretMaterial(
            credential_type="session_ref", _cookies={"auth_token": "healthy_tok", "ct0": "healthy_ct0"}
        ),
        connected_account_id="91900004",
        connected_username="healthy_acct",
    )

    # Scenario A: Concurrent permission revocation vs atomic commit (barrier-synchronized)
    bs_a = bridge.provision_handoff_browser_session(
        tenant_id=tenant_id, owner_id=user_id, workspace_id=ws1, provider_id="twifork"
    )
    hid_a = f"xh_f04_a_{uuid7()}"
    bridge.start_takeover_handoff(
        handoff_id=hid_a,
        browser_session_id=bs_a,
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="chat",
    )
    _seed_browser_cookies(pg_db, storage_keyring, tenant_id, user_id, bs_a, "new_tok_a", "new_ct0_a")
    claim_a, _state_a = asyncio.run(
        bridge.claim_and_fetch_storage_state(hid_a, tenant_id, user_id, bs_a, workspace_id=ws1)
    )
    pending_a = broker.store_pending_session_credential(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws1,
        provider_id="twifork",
        material=SecretMaterial(
            credential_type="session_ref", _cookies={"auth_token": "new_tok_a", "ct0": "new_ct0_a"}
        ),
    )
    bridge.bind_pending_credential(
        handoff_id=hid_a,
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws1,
        credential_ref=pending_a.credential_ref,
        claim_token=claim_a.claim_token,
        claim_generation=claim_a.claim_generation,
    )

    barrier = threading.Barrier(2)
    commit_err: list[BaseException] = []
    revoke_ok: list[bool] = []

    def _run_commit() -> None:
        barrier.wait()
        try:
            broker.commit_verified_handoff_atomic(
                tenant_id=tenant_id,
                owner_id=user_id,
                workspace_id=ws1,
                provider_id="twifork",
                credential_ref=pending_a.credential_ref,
                expected_secret_version=pending_a.secret_version,
                granted_scopes=("read",),
                connected_account_id="91900004",
                connected_username="healthy_acct",
                session_mode="shared_serialized",
                purpose="chat",
                handoff_id=hid_a,
                claim_token=claim_a.claim_token,
                claim_generation=claim_a.claim_generation,
                expected_policy_revision=perm1.policy_revision,
                require_permission_check=True,
                old_credential_ref=healthy_meta.credential_ref,
            )
        except BaseException as exc:
            commit_err.append(exc)

    def _run_revoke() -> None:
        barrier.wait()
        rev = perm_auth.revoke_permission(tenant_id, user_id, "twifork", revoked_by=admin_id, workspace_id=ws1)
        revoke_ok.append(rev is not None)

    t1 = threading.Thread(target=_run_commit)
    t2 = threading.Thread(target=_run_revoke)
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)
    assert revoke_ok == [True]
    # Permission is definitely revoked after both complete; if revoke ran first, commit MUST have failed with BLOCKED_POLICY
    if commit_err:
        assert isinstance(commit_err[0], XProviderError)
        assert commit_err[0].code == XErrorCode.BLOCKED_POLICY
        # Healthy connection must still be intact!
        conn_now = broker.get_connection_record(
            tenant_id=tenant_id, owner_id=user_id, workspace_id=ws1, provider_id="twifork"
        )
        assert conn_now is not None
        assert conn_now.credential_ref == healthy_meta.credential_ref

    # Scenario B: Permission revision bumped (rev2 -> rev3) before commit MUST fail commit and preserve healthy connection
    perm2 = perm_auth.issue_permission(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="*",
        read_allowed=True,
        write_allowed=False,
        reviewed_by=admin_id,
        expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
        evidence_ref="r19-f04-rev2",
    )
    bs_b = bridge.provision_handoff_browser_session(
        tenant_id=tenant_id, owner_id=user_id, workspace_id=ws1, provider_id="twifork"
    )
    hid_b = f"xh_f04_b_{uuid7()}"
    bridge.start_takeover_handoff(
        handoff_id=hid_b,
        browser_session_id=bs_b,
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="chat",
    )
    _seed_browser_cookies(pg_db, storage_keyring, tenant_id, user_id, bs_b, "new_tok_b", "new_ct0_b")
    claim_b, _ = asyncio.run(bridge.claim_and_fetch_storage_state(hid_b, tenant_id, user_id, bs_b, workspace_id=ws1))
    pending_b = broker.store_pending_session_credential(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws1,
        provider_id="twifork",
        material=SecretMaterial(
            credential_type="session_ref", _cookies={"auth_token": "new_tok_b", "ct0": "new_ct0_b"}
        ),
    )
    bridge.bind_pending_credential(
        handoff_id=hid_b,
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws1,
        credential_ref=pending_b.credential_ref,
        claim_token=claim_b.claim_token,
        claim_generation=claim_b.claim_generation,
    )
    # Bump permission revision
    perm3 = perm_auth.issue_permission(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="*",
        read_allowed=True,
        write_allowed=False,
        reviewed_by=admin_id,
        expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
        evidence_ref="r19-f04-rev3",
    )
    assert perm3.policy_revision > perm2.policy_revision
    with pytest.raises(XProviderError) as rev_exc:
        broker.commit_verified_handoff_atomic(
            tenant_id=tenant_id,
            owner_id=user_id,
            workspace_id=ws1,
            provider_id="twifork",
            credential_ref=pending_b.credential_ref,
            expected_secret_version=pending_b.secret_version,
            granted_scopes=("read",),
            connected_account_id="91900004",
            connected_username="healthy_acct",
            session_mode="shared_serialized",
            purpose="chat",
            handoff_id=hid_b,
            claim_token=claim_b.claim_token,
            claim_generation=claim_b.claim_generation,
            expected_policy_revision=perm2.policy_revision,
            require_permission_check=True,
        )
    assert rev_exc.value.code == XErrorCode.BLOCKED_POLICY

    # Scenario C: Handoff abort before commit MUST fail commit with AUTH_EXPIRED
    bridge.abort_handoff(handoff_id=hid_b, tenant_id=tenant_id, owner_id=user_id, workspace_id=ws1)
    with pytest.raises(XProviderError) as ab_exc:
        broker.commit_verified_handoff_atomic(
            tenant_id=tenant_id,
            owner_id=user_id,
            workspace_id=ws1,
            provider_id="twifork",
            credential_ref=pending_b.credential_ref,
            expected_secret_version=pending_b.secret_version,
            granted_scopes=("read",),
            connected_account_id="91900004",
            connected_username="healthy_acct",
            session_mode="shared_serialized",
            purpose="chat",
            handoff_id=hid_b,
            claim_token=claim_b.claim_token,
            claim_generation=claim_b.claim_generation,
            expected_policy_revision=perm3.policy_revision,
            require_permission_check=True,
        )
    assert ab_exc.value.code == XErrorCode.AUTH_EXPIRED


def test_r19_f05_monitor_workspace_isolation_same_owner_negative_tests(pg_db: DB) -> None:
    """R19-F05: Same owner in workspace B cannot list, pause, resume, or stop a monitor created in workspace A."""
    tenant_id, admin_id, user_id, ws1, ws2 = _seed_tenant_user_two_workspaces(pg_db)
    perm_auth = XPermissionAuthority(PostgresXPermissionStore(pg_db), db=pg_db)
    for ws in (ws1, ws2):
        perm_auth.issue_permission(
            tenant_id=tenant_id,
            owner_id=user_id,
            workspace_id=ws,
            provider_id="twifork",
            purpose="*",
            read_allowed=True,
            write_allowed=False,
            reviewed_by=admin_id,
            expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
            evidence_ref=f"r19-f05-{ws[:8]}",
        )

    vault_crypto = CredentialVaultCrypto(keys={"r19f-k5": b"R19F_VAULT_KEY_MATERIAL_32BYTE!!"}, active_key_id="r19f-k5")
    lifecycle = XAccountLifecycleManager(crypto=vault_crypto, permission_authority=perm_auth)
    registry = XProviderRegistry()
    monitor_service = XAutonomousMonitorService(router=XProviderRouter(registry), store=InMemoryXMonitorStateStore())

    active_scope = {"scope": Scope(tenant_id=tenant_id, user_id=user_id, workspace_id=ws1)}

    app = FastAPI()
    app.include_router(
        create_x_connector_router(
            registry=registry,
            lifecycle=lifecycle,
            scope_dep=lambda: active_scope["scope"],
            admin_verifier=lambda _t, _u: True,
            permission_authority=perm_auth,
            monitor_service=monitor_service,
        )
    )
    client = TestClient(app)

    # Create monitor in ws1
    r_create = client.post(
        "/v1/connectors/x/monitors",
        json={
            "transport": "x_twifork_poll",
            "monitor_kind": "keyword_watch",
            "query": "ws1-secret-topic",
            "interval_s": 60.0,
            "user_consent_attested": True,
        },
    )
    assert r_create.status_code == 200
    sub_id = r_create.json()["subscription_id"]

    # Visible in ws1
    assert len(client.get("/v1/connectors/x/monitors").json()["monitors"]) == 1
    assert len(client.get("/v1/connectors/x/status").json()["monitors"]) == 1

    # Switch authenticated scope to SAME tenant & SAME owner, DIFFERENT workspace ws2!
    active_scope["scope"] = Scope(tenant_id=tenant_id, user_id=user_id, workspace_id=ws2)

    # Listing in ws2 MUST NOT return ws1's monitor
    assert client.get("/v1/connectors/x/monitors").json()["monitors"] == []
    assert client.get("/v1/connectors/x/status").json()["monitors"] == []

    # Pause, resume, stop on ws1's monitor from ws2 MUST ALL return 403 TENANT_ISOLATION_VIOLATION!
    for act in ("pause", "resume", "stop"):
        r_deny = client.post(f"/v1/connectors/x/monitors/{sub_id}/{act}")
        assert r_deny.status_code == 403, f"Expected 403 on {act}, got {r_deny.status_code}"
        assert r_deny.json()["detail"]["code"] == XErrorCode.TENANT_ISOLATION_VIOLATION.value

    # Switch back to ws1: monitor is still active and can be stopped cleanly by ws1
    active_scope["scope"] = Scope(tenant_id=tenant_id, user_id=user_id, workspace_id=ws1)
    assert monitor_service.get_subscription(sub_id).status == "active"
    r_stop = client.post(f"/v1/connectors/x/monitors/{sub_id}/stop")
    assert r_stop.status_code == 200
    assert r_stop.json()["stopped"] is True


def test_r19_f06_fail_closed_required_bindings_and_prod_storage_state_block(pg_db: DB) -> None:
    """R19-F06: Fail closed when any required handoff/claim/permission binding is missing, and block raw storage_state in production."""
    tenant_id, admin_id, user_id, ws1, _ws2 = _seed_tenant_user_two_workspaces(pg_db)
    vault_crypto = CredentialVaultCrypto(keys={"r19f-k6": b"R19F_VAULT_KEY_MATERIAL_32BYTE!!"}, active_key_id="r19f-k6")
    storage_keyring: dict[str, bytes] = {"v1": b"R19F_BROWSER_STATE_KEY_32BYTES!!"}

    broker = PostgresXCredentialBrokerAdapter(store=PostgresConnectorStore(pg_db), crypto=vault_crypto)
    bridge = PostgresBrowserHandoffBridge(db=pg_db, storage_keyring=storage_keyring)
    perm_auth = XPermissionAuthority(PostgresXPermissionStore(pg_db), db=pg_db)
    sentinel = _make_sentinel(pg_db)

    perm = perm_auth.issue_permission(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="*",
        read_allowed=True,
        write_allowed=False,
        reviewed_by=admin_id,
        expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
        evidence_ref="r19-f06",
    )

    bs = bridge.provision_handoff_browser_session(
        tenant_id=tenant_id, owner_id=user_id, workspace_id=ws1, provider_id="twifork"
    )
    hid = f"xh_f06_{uuid7()}"
    bridge.start_takeover_handoff(
        handoff_id=hid,
        browser_session_id=bs,
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="chat",
    )
    _seed_browser_cookies(pg_db, storage_keyring, tenant_id, user_id, bs, "tok_f06", "ct0_f06")
    claim, _ = asyncio.run(bridge.claim_and_fetch_storage_state(hid, tenant_id, user_id, bs, workspace_id=ws1))
    pending = broker.store_pending_session_credential(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws1,
        provider_id="twifork",
        material=SecretMaterial(credential_type="session_ref", _cookies={"auth_token": "tok_f06", "ct0": "ct0_f06"}),
    )
    bridge.bind_pending_credential(
        handoff_id=hid,
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws1,
        credential_ref=pending.credential_ref,
        claim_token=claim.claim_token,
        claim_generation=claim.claim_generation,
    )

    # 1. Sentinel user_session_verify MUST reject missing/wrong claim_token or claim_generation
    for bad_ct, bad_cg in [
        (None, claim.claim_generation),
        ("forged-token", claim.claim_generation),
        (claim.claim_token, None),
        (claim.claim_token, claim.claim_generation + 1),
    ]:
        bad_binding = encode_x_runtime_binding(
            SentinelPermitContext(
                tenant_id=tenant_id,
                owner_id=user_id,
                workspace_id=ws1,
                provider_id="twifork",
                principal_kind="user_session_verify",
                handoff_id=hid,
                handoff_claim_token=bad_ct,
                handoff_claim_generation=bad_cg,
                credential_ref=pending.credential_ref,
                credential_version=pending.secret_version,
                permission_revision=perm.policy_revision,
                purpose="chat",
                is_write=False,
            )
        )
        with pytest.raises(RpcError):
            sentinel.authorize_connector_control(
                tenant_id=tenant_id,
                owner_user_id=user_id,
                workspace_id=ws1,
                provider_id="twifork",
                operation="x_connector_runtime",
                scheme="https",
                host="x.com",
                port=443,
                method="GET",
                target_path="/1.1/account/verify_credentials.json",
                x_runtime_binding=bad_binding,
            )

    # 2. commit_verified_handoff_atomic MUST reject None claim_token, None claim_generation, or None expected_policy_revision
    with pytest.raises(XProviderError):
        broker.commit_verified_handoff_atomic(
            tenant_id=tenant_id,
            owner_id=user_id,
            workspace_id=ws1,
            provider_id="twifork",
            credential_ref=pending.credential_ref,
            expected_secret_version=pending.secret_version,
            granted_scopes=("read",),
            connected_account_id="91900006",
            connected_username="f06_user",
            session_mode="shared_serialized",
            purpose="chat",
            handoff_id=hid,
            claim_token=None,
            claim_generation=claim.claim_generation,
            expected_policy_revision=perm.policy_revision,
            require_permission_check=True,
        )
    with pytest.raises(XProviderError):
        broker.commit_verified_handoff_atomic(
            tenant_id=tenant_id,
            owner_id=user_id,
            workspace_id=ws1,
            provider_id="twifork",
            credential_ref=pending.credential_ref,
            expected_secret_version=pending.secret_version,
            granted_scopes=("read",),
            connected_account_id="91900006",
            connected_username="f06_user",
            session_mode="shared_serialized",
            purpose="chat",
            handoff_id=hid,
            claim_token=claim.claim_token,
            claim_generation=claim.claim_generation,
            expected_policy_revision=None,
            require_permission_check=True,
        )

    # 3. Direct storage_state injection MUST be rejected when managed BrowserHandoffBridge is configured
    lifecycle = XAccountLifecycleManager(
        credential_broker=broker,
        browser_handoff_bridge=bridge,
        permission_authority=perm_auth,
    )
    h_prod = lifecycle.begin_handoff(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=ws1,
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
    )
    fake_tf = _SentinelVerifyingFakeProvider("twifork", sentinel=sentinel, account_id="91900006", username="f06_user")
    with pytest.raises(XProviderError) as ss_exc:
        asyncio.run(
            lifecycle.complete_handoff_and_validate(
                handoff_id=h_prod.handoff_id,
                tenant_id=tenant_id,
                owner_id=user_id,
                workspace_id=ws1,
                provider=fake_tf,  # type: ignore[arg-type]
                storage_state={"cookies": [{"name": "auth_token", "value": "injected", "domain": ".x.com"}]},
            )
        )
    assert ss_exc.value.code == XErrorCode.BLOCKED_POLICY
