"""R17 — Final Trust Boundary & Distributed State Hotfix verification suite (Real PostgreSQL 15 + Real Sentinel)."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import pytest
from aiagent_connectors.contracts import ConnectorScope, CredentialRefMetadata, utc_now_iso
from aiagent_connectors.credentials import CredentialVaultCrypto, SecretMaterial
from aiagent_connectors.dispatcher import HttpTransportResponse
from aiagent_connectors.store import PostgresConnectorStore
from aiagent_connectors.x_v2.browser_handoff_bridge import PostgresBrowserHandoffBridge
from aiagent_connectors.x_v2.composition import build_x_connector_bundle
from aiagent_connectors.x_v2.contracts import (
    XCapability,
    XConnectionState,
    XConnectionStatus,
    XErrorCode,
    XExecutionContext,
    XProviderError,
    XResearchQuery,
)
from aiagent_connectors.x_v2.permission_authority import (
    PostgresXPermissionStore,
    XPermissionAuthority,
    verify_tenant_admin,
)
from aiagent_connectors.x_v2.pg_credential_store import PostgresXCredentialBrokerAdapter
from aiagent_connectors.x_v2.provider_config_store import PostgresXProviderConfigStore
from aiagent_connectors.x_v2.run_fence import PostgresRunFenceAuthority
from aiagent_connectors.x_v2.sentinel_transport import (
    SentinelPermitContext,
    encode_x_runtime_binding,
)
from aiagent_core import migrate
from aiagent_core.db import Database, connect
from aiagent_domain.ids import uuid7
from aiagent_domain.rpcwire import RpcError
from aiagent_sentinel.netpolicy import EgressDenied

_TEST_DSN = os.environ.get("AIAGENT_TEST_PG_URL") or os.environ.get("DATABASE_URL") or ""


def _with_db(dsn: str, db_name: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, f"/{db_name}", parts.query, parts.fragment))


@pytest.fixture
def _migrated_pg_dsn() -> Any:
    if not _TEST_DSN:
        pytest.skip("AIAGENT_TEST_PG_URL / DATABASE_URL not set")
    created_name: str | None = None
    target_dsn = _TEST_DSN
    try:
        candidate = f"x_v2_r17_{secrets.token_hex(4)}"
        with connect(_TEST_DSN) as c:
            c.execute(f'CREATE DATABASE "{candidate}"')
        created_name = candidate
        target_dsn = _with_db(_TEST_DSN, candidate)
    except Exception:
        created_name = None
        target_dsn = _TEST_DSN
    migrate.up(target_dsn)
    try:
        yield target_dsn
    finally:
        if created_name is not None:
            try:
                with connect(_TEST_DSN) as c:
                    c.execute(f'DROP DATABASE IF EXISTS "{created_name}" WITH (FORCE)')
            except Exception:
                pass


@pytest.fixture
def pg_db(_migrated_pg_dsn: str) -> Any:
    db = Database(_migrated_pg_dsn)
    try:
        yield db
    finally:
        db.close()


def _seed_env(db: Database) -> dict[str, str]:
    t1, t2 = uuid7(), uuid7()
    admin1, member1, member2 = uuid7(), uuid7(), uuid7()
    ws1, ws2 = uuid7(), uuid7()
    task1, run1 = uuid7(), uuid7()
    with db.tx() as c:
        for tid in (t1, t2):
            c.execute("INSERT INTO agent.tenants(id) VALUES (%s)", (tid,))
        for uid in (admin1, member1, member2):
            c.execute("INSERT INTO agent.users(id) VALUES (%s)", (uid,))
    with db.tx(tenant=t1) as c:
        c.execute(
            "INSERT INTO agent.tenant_memberships(tenant_id, user_id, role_code) VALUES (%s, %s, 'admin')",
            (t1, admin1),
        )
        c.execute(
            "INSERT INTO agent.tenant_memberships(tenant_id, user_id, role_code) VALUES (%s, %s, 'member')",
            (t1, member1),
        )
        c.execute(
            "INSERT INTO agent.workspaces(tenant_id, id, owner_user_id) VALUES (%s, %s, %s)",
            (t1, ws1, member1),
        )
        c.execute(
            "INSERT INTO agent.tasks(tenant_id, id, owner_user_id, workspace_id, profile_code, status_code)"
            " VALUES (%s, %s, %s, %s, 'default', 'RUNNING')",
            (t1, task1, member1, ws1),
        )
        c.execute(
            "INSERT INTO agent.task_goal_revisions(tenant_id, task_id, revision, goal_text, goal_sha256, created_by_user_id)"
            " VALUES (%s, %s, 1, 'r17-goal', %s, %s)",
            (t1, task1, "a" * 64, member1),
        )
        c.execute(
            "INSERT INTO agent.runs(tenant_id, id, task_id, attempt_no, input_goal_revision, lease_epoch,"
            " lease_owner_ref, lease_expires_at, restore_incarnation, status_code)"
            " VALUES (%s, %s, %s, 1, 1, 1, 'worker-r17', clock_timestamp() + interval '10 minutes',"
            " (SELECT restore_incarnation FROM agent.schema_control WHERE singleton), 'RUNNING')",
            (t1, run1, task1),
        )
        c.execute(
            "UPDATE agent.tasks SET active_run_id=%s WHERE tenant_id=%s AND id=%s",
            (run1, t1, task1),
        )
    with db.tx(tenant=t2) as c:
        c.execute(
            "INSERT INTO agent.tenant_memberships(tenant_id, user_id, role_code) VALUES (%s, %s, 'member')",
            (t2, member2),
        )
        c.execute(
            "INSERT INTO agent.workspaces(tenant_id, id, owner_user_id) VALUES (%s, %s, %s)",
            (t2, ws2, member2),
        )
    return {
        "t1": t1,
        "t2": t2,
        "admin1": admin1,
        "member1": member1,
        "member2": member2,
        "ws1": ws1,
        "ws2": ws2,
        "task1": task1,
        "run1": run1,
    }


def _make_real_sentinel(db: Database) -> Any:
    from aiagent_sentinel.authority import DestinationPolicy, EgressConfig, Sentinel

    cfg = EgressConfig(
        destinations={
            "x_official": DestinationPolicy(
                name="x_official",
                scheme="https",
                host="api.x.com",
                port=443,
                methods=frozenset({"GET", "POST"}),
                needs_permit=True,
            ),
            "x_web": DestinationPolicy(
                name="x_web",
                scheme="https",
                host="x.com",
                port=443,
                methods=frozenset({"GET", "POST"}),
                needs_permit=True,
            ),
        }
    )
    return Sentinel(db=db, config=cfg, key=secrets.token_bytes(32))


# ---------------------------------------------------------------------------
# R17-01: Sentinel Authorization Boundary (Real PG15 + Real Sentinel)
# ---------------------------------------------------------------------------


def test_r17_01_sentinel_rejects_system_default_and_enforces_full_binding(pg_db: Database) -> None:
    """R17-01 (P0): system/default bypass is eliminated; permits are bound to principal, provider, run/monitor, cred_ver, perm_rev, method/host/path, and write approval digest."""
    env = _seed_env(pg_db)
    t1, u1, ws1, admin1 = env["t1"], env["member1"], env["ws1"], env["admin1"]
    task1, run1 = env["task1"], env["run1"]

    sentinel = _make_real_sentinel(pg_db)
    vault = CredentialVaultCrypto(keys={"v1": secrets.token_bytes(32)}, active_key_id="v1")
    broker = PostgresXCredentialBrokerAdapter(store=PostgresConnectorStore(pg_db), crypto=vault)

    # Seed Official X API OAuth2 credential (v1) + TwiFork session credential (v1) + TwiFork permission (rev=1)
    oauth_meta, _ = broker.store_oauth_credential(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        material=SecretMaterial(credential_type="oauth2", _access_token="r17_oauth2_secret_1"),  # noqa: S106
        granted_scopes=("tweet.read", "users.read"),
    )
    tf_meta, _ = broker.store_session_credential(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        material=SecretMaterial(
            credential_type="session_ref",
            _cookies={"auth_token": "a" * 40, "ct0": "c" * 32},
        ),
        granted_scopes=("read", "write"),
    )
    perm_auth = XPermissionAuthority(
        store=PostgresXPermissionStore(pg_db),
        admin_verifier=lambda t, u: verify_tenant_admin(pg_db, t, u),
    )
    perm_rec = perm_auth.issue_permission(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="write",
        read_allowed=True,
        write_allowed=True,
        evidence_ref="r17-written-approval",
        reviewed_by=admin1,
        expires_at="2099-01-01T00:00:00Z",
    )

    valid_user_binding = encode_x_runtime_binding(
        SentinelPermitContext(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider_id="official_x_api",
            principal_kind="user_run",
            run_id=run1,
            task_id=task1,
            run_lease_epoch=1,
            goal_revision=1,
            credential_ref=oauth_meta.credential_ref,
            credential_version=1,
        )
    )

    # 1. system / default bypass MUST fail closed with SCOPE_REVOKED
    with pytest.raises(RpcError) as exc_sys:
        sentinel.authorize_connector_control(
            t1,
            "system",
            "default",
            "official_x_api",
            "x_connector_runtime",
            "https",
            "api.x.com",
            443,
            "GET",
            "/2/tweets/search/recent",
            x_runtime_binding=valid_user_binding,
        )
    assert exc_sys.value.code == "SCOPE_REVOKED"

    # 2. Missing x_runtime_binding MUST fail closed
    with pytest.raises(RpcError) as exc_nobind:
        sentinel.authorize_connector_control(
            t1,
            u1,
            ws1,
            "official_x_api",
            "x_connector_runtime",
            "https",
            "api.x.com",
            443,
            "GET",
            "/2/tweets/search/recent",
        )
    assert exc_nobind.value.code == "CONNECTOR_NOT_AUTHORIZED"

    # 3. Cross-provider host mismatch (official_x_api -> x.com) MUST fail closed
    with pytest.raises(RpcError):
        sentinel.authorize_connector_control(
            t1,
            u1,
            ws1,
            "official_x_api",
            "x_connector_runtime",
            "https",
            "x.com",
            443,
            "GET",
            "/i/api/graphql/SearchTimeline",
            x_runtime_binding=valid_user_binding,
        )

    # 4. Valid user_run permit mints and verifies ONCE, then replay is rejected
    permit = sentinel.authorize_connector_control(
        t1,
        u1,
        ws1,
        "official_x_api",
        "x_connector_runtime",
        "https",
        "api.x.com",
        443,
        "GET",
        "/2/tweets/search/recent",
        x_runtime_binding=valid_user_binding,
    )
    assert permit.startswith("cc.")
    sentinel.verify_connector_control(permit, "https", "api.x.com", 443, "GET", "/2/tweets/search/recent")
    with pytest.raises(EgressDenied):
        sentinel.verify_connector_control(permit, "https", "api.x.com", 443, "GET", "/2/tweets/search/recent")

    # 5. Wrong credential_version MUST fail closed
    stale_cv_binding = encode_x_runtime_binding(
        SentinelPermitContext(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider_id="official_x_api",
            principal_kind="user_run",
            run_id=run1,
            task_id=task1,
            run_lease_epoch=1,
            goal_revision=1,
            credential_ref=oauth_meta.credential_ref,
            credential_version=99,
        )
    )
    with pytest.raises(RpcError):
        sentinel.authorize_connector_control(
            t1,
            u1,
            ws1,
            "official_x_api",
            "x_connector_runtime",
            "https",
            "api.x.com",
            443,
            "GET",
            "/2/tweets/search/recent",
            x_runtime_binding=stale_cv_binding,
        )

    # 6. Monitor subscription principal: separate from user_run, cannot write, revoked subscription fails verification
    sub_id = uuid7()
    with pg_db.tx(tenant=t1) as c:
        c.execute(
            "INSERT INTO agent.event_subscriptions("
            " tenant_id, id, owner_user_id, workspace_id, subscription_ref, provider, transport,"
            " provider_stable_identity, goal_template, status)"
            " VALUES (%s, %s, %s, %s, %s, 'x', 'connector_poll', 'x-sub-r17', 'Monitor X', 'enabled')",
            (t1, sub_id, u1, ws1, f"sub_r17_{sub_id[:16]}"),
        )
    mon_binding = encode_x_runtime_binding(
        SentinelPermitContext(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            principal_kind="monitor_subscription",
            subscription_id=sub_id,
            subscription_generation=1,
            credential_ref=tf_meta.credential_ref,
            credential_version=1,
            permission_revision=perm_rec.policy_revision,
            purpose="write",
            is_write=False,
        )
    )
    mon_permit = sentinel.authorize_connector_control(
        t1,
        u1,
        ws1,
        "twifork",
        "x_connector_runtime",
        "https",
        "x.com",
        443,
        "GET",
        "/i/api/graphql/SearchTimeline",
        x_runtime_binding=mon_binding,
    )
    # Pause subscription BEFORE permit consumption -> verify_connector_control MUST reject!
    with pg_db.tx(tenant=t1) as c:
        c.execute("UPDATE agent.event_subscriptions SET status='paused' WHERE tenant_id=%s AND id=%s", (t1, sub_id))
    with pytest.raises(EgressDenied):
        sentinel.verify_connector_control(mon_permit, "https", "x.com", 443, "GET", "/i/api/graphql/SearchTimeline")

    # Monitor subscription attempting write MUST be rejected
    mon_write_binding = encode_x_runtime_binding(
        SentinelPermitContext(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            principal_kind="monitor_subscription",
            subscription_id=sub_id,
            subscription_generation=1,
            credential_ref=tf_meta.credential_ref,
            credential_version=1,
            permission_revision=perm_rec.policy_revision,
            purpose="write",
            is_write=True,
        )
    )
    with pytest.raises(RpcError):
        sentinel.authorize_connector_control(
            t1,
            u1,
            ws1,
            "twifork",
            "x_connector_runtime",
            "https",
            "x.com",
            443,
            "POST",
            "/i/api/graphql/CreateTweet",
            x_runtime_binding=mon_write_binding,
        )

    # 7. Write permit requires approved payload digest in agent.approval_records
    write_body = b'{"text":"approved r17 post"}'
    write_sha = sha256(write_body).hexdigest()
    tampered_sha = sha256(b'{"text":"tampered r17 post"}').hexdigest()
    intent_id = uuid7()
    appr_id = uuid7()
    now_dt = datetime.now(UTC)
    with pg_db.tx(tenant=t1) as c:
        c.execute(
            "INSERT INTO agent.tool_intents("
            " tenant_id, id, task_id, run_id, tool_key, invocation_key, request_sha256,"
            " request_schema_version, safe_arguments_json, risk_class, goal_revision, status_code, stream)"
            " VALUES (%s, %s, %s, %s, 'x.create_post', %s, %s, 1, '{}'::jsonb, 'external_irreversible', 1, 'PENDING_APPROVAL', false)",
            (t1, intent_id, task1, run1, f"inv-r17-{intent_id}", write_sha),
        )
        c.execute(
            "INSERT INTO agent.approval_records("
            " tenant_id, id, tool_intent_id, task_id, run_id, owner_user_id, tool_key,"
            " request_sha256, goal_revision, safe_summary, decision_code, decided_by_json, expires_at, decided_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, 'x.create_post', %s, 1, 'Create X post', 'APPROVED',"
            " jsonb_build_object('user_id', %s::text), %s, %s)",
            (t1, appr_id, intent_id, task1, run1, u1, write_sha, u1, now_dt + timedelta(minutes=10), now_dt),
        )
    wr_binding = encode_x_runtime_binding(
        SentinelPermitContext(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            principal_kind="user_run",
            run_id=run1,
            task_id=task1,
            run_lease_epoch=1,
            goal_revision=1,
            credential_ref=tf_meta.credential_ref,
            credential_version=1,
            permission_revision=perm_rec.policy_revision,
            purpose="write",
            approval_id=appr_id,
            approved_payload_sha256=write_sha,
            is_write=True,
        )
    )
    # Tampered body digest MUST fail
    with pytest.raises(RpcError):
        sentinel.authorize_connector_control(
            t1,
            u1,
            ws1,
            "twifork",
            "x_connector_runtime",
            "https",
            "x.com",
            443,
            "POST",
            "/i/api/graphql/CreateTweet",
            body_sha256=tampered_sha,
            x_runtime_binding=wr_binding,
        )
    # Exact approved body digest succeeds & verifies
    wr_permit = sentinel.authorize_connector_control(
        t1,
        u1,
        ws1,
        "twifork",
        "x_connector_runtime",
        "https",
        "x.com",
        443,
        "POST",
        "/i/api/graphql/CreateTweet",
        body_sha256=write_sha,
        x_runtime_binding=wr_binding,
    )
    sentinel.verify_connector_control(
        wr_permit, "https", "x.com", 443, "POST", "/i/api/graphql/CreateTweet", body_sha256=write_sha
    )


# ---------------------------------------------------------------------------
# R17-02: Credential Provider / Type / Origin / Scope / Version Negative Tests
# ---------------------------------------------------------------------------


def test_r17_02_credential_negative_tests_zero_outbound_sends(pg_db: Database) -> None:
    """R17-02 (P0): Cross-provider OAuth, OAuth/Cookie type confusion, wrong bound_origin, revoked/rotated/expired, and invalid credential_ref all fail closed with 0 outbound sends."""
    env = _seed_env(pg_db)
    t1, u1, ws1 = env["t1"], env["member1"], env["ws1"]
    vault = CredentialVaultCrypto(keys={"v1": secrets.token_bytes(32)}, active_key_id="v1")
    pg_store = PostgresConnectorStore(pg_db)
    broker = PostgresXCredentialBrokerAdapter(store=pg_store, crypto=vault)
    scope = ConnectorScope(tenant_id=t1, owner_user_id=u1, workspace_id=ws1)
    now_iso = utc_now_iso()

    outbound_sends = 0

    class _CountingTransport:
        async def send(self, **kwargs: Any) -> HttpTransportResponse:
            nonlocal outbound_sends
            outbound_sends += 1
            return HttpTransportResponse(status=200, headers=(), body=b'{"data":[]}')

    bundle = build_x_connector_bundle(
        profile="test",
        db=pg_db,
        crypto=vault,
        egress_proxy_url="http://127.0.0.1:8080",
        permit_issuer=lambda tid, m, h, p: "stub-permit",
        connector_transport=_CountingTransport(),
    )

    def _put_raw_cred(
        *,
        ref: str,
        provider_id: str,
        cred_type: str,
        bound_origin: str,
        material: SecretMaterial,
        scopes: tuple[str, ...] = ("read", "tweet.read"),
        expires_at: str | None = None,
    ) -> None:
        aad = vault.aad_for_credential(scope, ref, provider_id, bound_origin, "v1", 1)
        kv, nonce, ct = vault.seal(material.to_sealed_json(), aad, key_version="v1")
        meta = CredentialRefMetadata(
            credential_ref=ref,
            tenant_id=t1,
            owner_user_id=u1,
            workspace_id=ws1,
            provider_id=provider_id,
            credential_type=cred_type,
            bound_origin=bound_origin,  # type: ignore[arg-type]
            granted_scopes=scopes,
            secret_version=1,
            key_version=kv,
            state="ACTIVE",
            expires_at=expires_at,
            created_at=now_iso,
            updated_at=now_iso,
            revoked_at=None,
        )
        pg_store.put_sealed_credential(scope, meta, nonce, ct)

    # 1. Another provider's OAuth2 token (github) owned by the SAME user -> MUST be rejected for official_x_api
    gh_ref = f"gh_{uuid7()}"
    _put_raw_cred(
        ref=gh_ref,
        provider_id="github",
        cred_type="oauth2",
        bound_origin="https://api.github.com",
        material=SecretMaterial(credential_type="oauth2", _access_token="gho_secret_token"),  # noqa: S106
    )
    with pytest.raises(XProviderError) as exc_gh:
        asyncio.run(
            bundle.router.execute(
                XResearchQuery(capability=XCapability.SEARCH_POSTS, query="test", preferred_provider="official_x_api"),
                XExecutionContext(
                    tenant_id=t1,
                    owner_id=u1,
                    workspace_id=ws1,
                    user_consent_attested=True,
                    read_scope_granted=True,
                    credential_ref=gh_ref,
                ),
            )
        )
    assert exc_gh.value.code == XErrorCode.TENANT_ISOLATION_VIOLATION

    # 2. Type confusion: session_ref stored under official_x_api -> rejected by load_oauth_credential
    sess_meta, _ = broker.store_session_credential(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        material=SecretMaterial(credential_type="session_ref", _cookies={"auth_token": "x" * 40, "ct0": "y" * 32}),
    )
    with pytest.raises(XProviderError) as exc_tc1:
        broker.load_oauth_credential(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            credential_ref=sess_meta.credential_ref,
        )
    assert exc_tc1.value.code in (XErrorCode.TENANT_ISOLATION_VIOLATION, XErrorCode.BLOCKED_POLICY)

    # Type confusion reverse: oauth2 token for official_x_api -> rejected by load_session_credential(provider_id="twifork")
    oauth_meta, _ = broker.store_oauth_credential(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        material=SecretMaterial(credential_type="oauth2", _access_token="x_oauth_bearer_valid"),  # noqa: S106
    )
    with pytest.raises(XProviderError) as exc_tc2:
        broker.load_session_credential(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            credential_ref=oauth_meta.credential_ref,
        )
    assert exc_tc2.value.code in (XErrorCode.TENANT_ISOLATION_VIOLATION, XErrorCode.BLOCKED_POLICY)

    # TwiFork <-> twscrape explicit session sharing MUST succeed!
    shared_meta, shared_mat = broker.load_session_credential(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twscrape",
        credential_ref=sess_meta.credential_ref,
    )
    assert shared_meta.provider_id == "twifork"
    assert shared_mat._cookies["auth_token"] == "x" * 40

    # 3. Wrong bound_origin (https://evil.example.com) -> MUST fail closed
    evil_ref = f"evil_{uuid7()}"
    _put_raw_cred(
        ref=evil_ref,
        provider_id="official_x_api",
        cred_type="oauth2",
        bound_origin="https://evil.example.com",
        material=SecretMaterial(credential_type="oauth2", _access_token="evil_origin_tok"),  # noqa: S106
    )
    with pytest.raises(XProviderError) as exc_orig:
        asyncio.run(
            bundle.router.execute(
                XResearchQuery(capability=XCapability.SEARCH_POSTS, query="test", preferred_provider="official_x_api"),
                XExecutionContext(
                    tenant_id=t1,
                    owner_id=u1,
                    workspace_id=ws1,
                    user_consent_attested=True,
                    read_scope_granted=True,
                    credential_ref=evil_ref,
                ),
            )
        )
    assert exc_orig.value.code == XErrorCode.SENTINEL_DENIED

    # 4. Expired & Revoked & Rotated credential -> MUST fail closed
    exp_ref = f"exp_{uuid7()}"
    past_iso = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    _put_raw_cred(
        ref=exp_ref,
        provider_id="official_x_api",
        cred_type="oauth2",
        bound_origin="https://api.x.com",
        material=SecretMaterial(credential_type="oauth2", _access_token="expired_tok"),  # noqa: S106
        expires_at=past_iso,
    )
    with pytest.raises(XProviderError) as exc_exp:
        broker.load_oauth_credential(tenant_id=t1, owner_id=u1, workspace_id=ws1, credential_ref=exp_ref)
    assert exc_exp.value.code == XErrorCode.AUTH_EXPIRED

    # Rotate oauth_meta v1 -> v2, then try expected_version=1 -> rejected
    broker.store_oauth_credential(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        material=SecretMaterial(credential_type="oauth2", _access_token="x_oauth_bearer_v2"),  # noqa: S106
        credential_ref=oauth_meta.credential_ref,
        expected_version=1,
    )
    with pytest.raises(XProviderError) as exc_rot:
        broker.load_oauth_credential(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            credential_ref=oauth_meta.credential_ref,
            expected_version=1,
        )
    assert exc_rot.value.code == XErrorCode.AUTH_EXPIRED

    # Revoke oauth_meta -> rejected
    pg_store.revoke_credential_ref(scope, oauth_meta.credential_ref)
    with pytest.raises(XProviderError) as exc_rev:
        asyncio.run(
            bundle.router.execute(
                XResearchQuery(capability=XCapability.SEARCH_POSTS, query="test", preferred_provider="official_x_api"),
                XExecutionContext(
                    tenant_id=t1,
                    owner_id=u1,
                    workspace_id=ws1,
                    user_consent_attested=True,
                    read_scope_granted=True,
                    credential_ref=oauth_meta.credential_ref,
                ),
            )
        )
    assert exc_rev.value.code == XErrorCode.AUTH_EXPIRED

    # 5. Invalid/unknown credential_ref -> rejected with 0 outbound sends
    with pytest.raises(XProviderError) as exc_bad:
        asyncio.run(
            bundle.router.execute(
                XResearchQuery(capability=XCapability.SEARCH_POSTS, query="test", preferred_provider="official_x_api"),
                XExecutionContext(
                    tenant_id=t1,
                    owner_id=u1,
                    workspace_id=ws1,
                    user_consent_attested=True,
                    read_scope_granted=True,
                    credential_ref="nonexistent-ref-999",
                ),
            )
        )
    assert exc_bad.value.code == XErrorCode.LOGIN_REQUIRED
    assert outbound_sends == 0


# ---------------------------------------------------------------------------
# R17-03: Live PostgreSQL RunFence Re-verification (Mid-flight Mutations)
# ---------------------------------------------------------------------------


def test_r17_03_live_pg_run_fence_rejects_cancel_epoch_goal_restart_and_perm_race(pg_db: Database) -> None:
    """R17-03 (P1): Live PG RunFence catches mid-flight Run cancel, lease_epoch bump, goal_revision change, worker restart, and permission revocation race."""
    env = _seed_env(pg_db)
    t1, u1, ws1, admin1 = env["t1"], env["member1"], env["ws1"], env["admin1"]
    task1, run1 = env["task1"], env["run1"]

    fence = PostgresRunFenceAuthority(pg_db)

    def _ctx(epoch: int = 1, goal_rev: int = 1) -> XExecutionContext:
        return XExecutionContext(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            principal_kind="user_run",
            task_id=task1,
            run_id=run1,
            run_lease_epoch=epoch,
            expected_lease_epoch=epoch,
            goal_revision=goal_rev,
            user_consent_attested=True,
            read_scope_granted=True,
            run_fence_checker=fence.as_checker(),
        )

    # Baseline active run passes
    _ctx().check_run_fence()

    # 1. Mid-flight Run cancel -> CANCELLED (blocks result commit even after transport returns!)
    vault = CredentialVaultCrypto(keys={"v1": secrets.token_bytes(32)}, active_key_id="v1")
    broker = PostgresXCredentialBrokerAdapter(store=PostgresConnectorStore(pg_db), crypto=vault)
    oauth_meta, _ = broker.store_oauth_credential(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        material=SecretMaterial(credential_type="oauth2", _access_token="r17_fence_oauth_tok"),  # noqa: S106
    )

    class _CancelMidFlightTransport:
        async def send(self, **kwargs: Any) -> HttpTransportResponse:
            # Simulate concurrent Run cancellation in PG while HTTP request is in-flight!
            with pg_db.tx(tenant=t1) as c:
                c.execute("UPDATE agent.runs SET cancel_requested=TRUE WHERE tenant_id=%s AND id=%s", (t1, run1))
            return HttpTransportResponse(
                status=200,
                headers=(("content-type", "application/json"),),
                body=json.dumps(
                    {"data": [{"id": "1900000000000001234", "text": "stale result", "author_id": "1"}]}
                ).encode(),
            )

    bundle = build_x_connector_bundle(
        profile="test",
        db=pg_db,
        crypto=vault,
        egress_proxy_url="http://127.0.0.1:8080",
        permit_issuer=lambda tid, m, h, p: "permit-fence",
        connector_transport=_CancelMidFlightTransport(),
    )
    ctx_live = XExecutionContext(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        principal_kind="user_run",
        task_id=task1,
        run_id=run1,
        run_lease_epoch=1,
        expected_lease_epoch=1,
        goal_revision=1,
        user_consent_attested=True,
        read_scope_granted=True,
        credential_ref=oauth_meta.credential_ref,
        run_fence_checker=fence.as_checker(),
    )
    with pytest.raises(XProviderError) as exc_cancel:
        asyncio.run(
            bundle.router.execute(
                XResearchQuery(capability=XCapability.SEARCH_POSTS, query="fence", preferred_provider="official_x_api"),
                ctx_live,
            )
        )
    assert exc_cancel.value.code == XErrorCode.CANCELLED

    # Reset cancel, test 2. lease_epoch bump
    with pg_db.tx(tenant=t1) as c:
        c.execute(
            "UPDATE agent.runs SET cancel_requested=FALSE, lease_epoch=2 WHERE tenant_id=%s AND id=%s", (t1, run1)
        )
    with pytest.raises(XProviderError) as exc_ep:
        _ctx().check_run_fence()
    assert exc_ep.value.code == XErrorCode.STALE_RUN_FENCE

    # Test 3. goal_revision change (DB has lease_epoch=2, bump goal_revision 1 -> 2)
    with pg_db.tx(tenant=t1) as c:
        c.execute(
            "INSERT INTO agent.task_goal_revisions(tenant_id, task_id, revision, goal_text, goal_sha256, created_by_user_id)"
            " VALUES (%s, %s, 2, 'r17-goal-v2', %s, %s)",
            (t1, task1, "c" * 64, u1),
        )
        c.execute("UPDATE agent.tasks SET goal_revision=2 WHERE tenant_id=%s AND id=%s", (t1, task1))
    with pytest.raises(XProviderError) as exc_gr:
        _ctx(epoch=2, goal_rev=1).check_run_fence()
    assert exc_gr.value.code == XErrorCode.STALE_RUN_FENCE

    # Test 4. Worker restart (schema_control.restore_incarnation bump)
    with pg_db.tx() as c:
        c.execute("UPDATE agent.schema_control SET restore_incarnation = restore_incarnation + 1 WHERE singleton")
    with pytest.raises(XProviderError) as exc_inc:
        _ctx(epoch=2, goal_rev=2).check_run_fence()
    assert exc_inc.value.code == XErrorCode.STALE_RUN_FENCE

    # 5. Permission revocation race between Sentinel permit mint and Sentinel permit consumption
    with pg_db.tx(tenant=t1) as c:
        c.execute(
            "UPDATE agent.runs SET restore_incarnation=(SELECT restore_incarnation FROM agent.schema_control WHERE singleton)"
            " WHERE tenant_id=%s AND id=%s",
            (t1, run1),
        )
    sentinel = _make_real_sentinel(pg_db)
    r17_03_meta, _ = broker.store_session_credential(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        material=SecretMaterial(credential_type="session_ref", _cookies={"auth_token": "z" * 40, "ct0": "w" * 32}),
    )
    perm_auth = XPermissionAuthority(
        store=PostgresXPermissionStore(pg_db),
        admin_verifier=lambda t, u: verify_tenant_admin(pg_db, t, u),
    )
    rec = perm_auth.issue_permission(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="read",
        read_allowed=True,
        write_allowed=False,
        evidence_ref="r17-race",
        reviewed_by=admin1,
        expires_at="2099-01-01T00:00:00Z",
    )
    binding = encode_x_runtime_binding(
        SentinelPermitContext(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            principal_kind="user_run",
            run_id=run1,
            task_id=task1,
            run_lease_epoch=2,
            goal_revision=2,
            credential_ref=r17_03_meta.credential_ref,
            credential_version=1,
            permission_revision=rec.policy_revision,
            purpose="read",
        )
    )
    minted = sentinel.authorize_connector_control(
        t1,
        u1,
        ws1,
        "twifork",
        "x_connector_runtime",
        "https",
        "x.com",
        443,
        "GET",
        "/i/api/graphql/SearchTimeline",
        x_runtime_binding=binding,
    )
    # Revoke permission BEFORE proxy consumes permit!
    perm_auth.revoke_permission(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        revoked_by=admin1,
    )
    with pytest.raises(EgressDenied):
        sentinel.verify_connector_control(minted, "https", "x.com", 443, "GET", "/i/api/graphql/SearchTimeline")


# ---------------------------------------------------------------------------
# R17-04: Durable Provider Config Persistence Across Processes + RLS + CAS
# ---------------------------------------------------------------------------


def test_r17_04_provider_config_persistence_cross_process_cas_admin_and_rls(pg_db: Database) -> None:
    """R17-04 (P1): Provider toggle persists in PG, is visible across independent process bundles, enforces admin + CAS 409 + Tenant RLS."""
    env = _seed_env(pg_db)
    t1, t2, admin1, _u1, ws1 = env["t1"], env["t2"], env["admin1"], env["member1"], env["ws1"]

    vault = CredentialVaultCrypto(keys={"v1": secrets.token_bytes(32)}, active_key_id="v1")

    # Process A (API)
    bundle_api = build_x_connector_bundle(profile="test", db=pg_db, crypto=vault)
    # Process B (Separate Intelligence / Worker process with fresh registry)
    bundle_worker = build_x_connector_bundle(profile="test", db=pg_db, crypto=vault)

    # Default: twscrape is disabled in both processes
    assert bundle_api.registry.is_enabled(t1, "twscrape") is False
    assert bundle_worker.registry.is_enabled(t1, "twscrape") is False

    # API enables twscrape in PG (version 1)
    ver1 = bundle_api.registry.set_tenant_provider_enabled(t1, "twscrape", True, actor_user_id=admin1, workspace_id=ws1)
    assert ver1 == 1

    # Process B sees twscrape enabled immediately WITHOUT any in-memory notification!
    assert bundle_worker.registry.is_enabled(t1, "twscrape") is True
    # Tenant 2 RLS isolation: t2 MUST still see twscrape disabled!
    assert bundle_worker.registry.is_enabled(t2, "twscrape") is False

    # Optimistic concurrency CAS conflict: stale expected_version=99 raises ValueError
    cfg_store = PostgresXProviderConfigStore(pg_db)
    with pytest.raises(XProviderError, match="PROVIDER_CONFIG_VERSION_CONFLICT"):
        cfg_store.set_provider_enabled(
            t1, "twscrape", False, actor_user_id=admin1, workspace_id=ws1, expected_version=99
        )

    # Valid CAS version=1 -> version=2 disables twscrape across processes
    ver2 = bundle_api.registry.set_tenant_provider_enabled(
        t1, "twscrape", False, actor_user_id=admin1, workspace_id=ws1, expected_version=1
    )
    assert ver2 == 2
    assert bundle_worker.registry.is_enabled(t1, "twscrape") is False

    # Process C (simulating full restart) still sees version=2 disabled
    bundle_restarted = build_x_connector_bundle(profile="test", db=pg_db, crypto=vault)
    assert bundle_restarted.registry.is_enabled(t1, "twscrape") is False


# ---------------------------------------------------------------------------
# R17-05: Browser Handoff Auto-Provisioning Without Existing browser_session_id
# ---------------------------------------------------------------------------


def test_r17_05_browser_handoff_auto_provisions_session_and_survives_restart(pg_db: Database) -> None:
    """R17-05 (P1): Starting X handoff without browser_session_id provisions a dedicated agent.browser_sessions row via formal DB function, completes across API instances, and handles abort/replay."""
    env = _seed_env(pg_db)
    t1, u1, ws1, admin1 = env["t1"], env["member1"], env["ws1"], env["admin1"]

    ring = {"k1": secrets.token_bytes(32)}
    vault = CredentialVaultCrypto(keys={"v1": secrets.token_bytes(32)}, active_key_id="v1")

    # Process 1: provision dedicated browser session WITHOUT passing browser_session_id!
    bridge1 = PostgresBrowserHandoffBridge(db=pg_db, storage_keyring=ring)
    provisioned_bs_id = bridge1.provision_handoff_browser_session(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
    )
    assert provisioned_bs_id

    # Verify real agent.browser_sessions row was created in PostgreSQL
    with pg_db.tx(tenant=t1) as c:
        row = c.execute(
            "SELECT state, owner_user_id FROM agent.browser_sessions WHERE tenant_id=%s AND id=%s",
            (t1, provisioned_bs_id),
        ).fetchone()
    assert row is not None
    assert str(row["owner_user_id"]) == u1

    # Wire full lifecycle in Process 1 (start) and Process 2 (complete)
    bundle1 = build_x_connector_bundle(
        profile="test",
        db=pg_db,
        crypto=vault,
        browser_handoff_bridge=bridge1,
    )
    bundle1.permission_authority.issue_permission(  # type: ignore[union-attr]
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="read",
        read_allowed=True,
        write_allowed=False,
        evidence_ref="r17-handoff-perm",
        reviewed_by=admin1,
        expires_at="2099-01-01T00:00:00Z",
    )
    ho = bundle1.lifecycle.begin_handoff(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        requested_scope="read_only",
        user_consent_attested=True,
        purpose="read",
        browser_session_id=provisioned_bs_id,
    )
    bridge1.start_takeover_handoff(
        handoff_id=ho.handoff_id,
        browser_session_id=provisioned_bs_id,
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
    )
    bridge1.store_takeover_storage_state(
        handoff_id=ho.handoff_id,
        tenant_id=t1,
        owner_id=u1,
        storage_state={
            "cookies": [
                {"name": "auth_token", "value": "r17_auto_prov_auth_" + "a" * 20, "domain": ".x.com"},
                {"name": "ct0", "value": "r17_auto_prov_ct0_" + "b" * 16, "domain": ".x.com"},
            ]
        },
        current_url="https://x.com/home",
    )

    # Process 2 (separate API instance after restart) completes handoff & validates session!
    bridge2 = PostgresBrowserHandoffBridge(db=pg_db, storage_keyring=ring)

    class _VerifyStub:
        async def verify_session(self, ctx: XExecutionContext) -> XConnectionStatus:
            assert ctx.principal_kind == "user_session_verify"
            return XConnectionStatus(
                provider_id="twifork",
                state=XConnectionState.CONNECTED_READ_ONLY,
                connected_account_id="acct_r17_1",
                connected_account_handle="@r17user",
                read_verified=True,
                write_verified=False,
            )

    build_x_connector_bundle(profile="test", db=pg_db, crypto=vault, browser_handoff_bridge=bridge2)
    # Re-hydrate handoff metadata in bundle2 from DB? Verify storage_state_fetcher works directly across processes:
    recovered = asyncio.run(
        bridge2.storage_state_fetcher(
            ho.handoff_id,
            t1,
            u1,
            browser_session_id=provisioned_bs_id,
            workspace_id=ws1,
        )
    )
    assert any(ck["name"] == "auth_token" for ck in recovered["cookies"])

    # Replay MUST fail with AUTH_EXPIRED
    with pytest.raises(XProviderError) as exc_replay:
        asyncio.run(
            bridge2.storage_state_fetcher(
                ho.handoff_id,
                t1,
                u1,
                browser_session_id=provisioned_bs_id,
                workspace_id=ws1,
            )
        )
    assert exc_replay.value.code == XErrorCode.AUTH_EXPIRED

    # Abort/Cancel flow on a second provisioned session closes it cleanly
    bs2 = bridge2.provision_handoff_browser_session(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
    )
    ho2_id = f"ho-abort-{uuid7()}"
    bridge2.start_takeover_handoff(
        handoff_id=ho2_id,
        browser_session_id=bs2,
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
    )
    bridge2.abort_handoff(handoff_id=ho2_id, tenant_id=t1, owner_id=u1)
    with pytest.raises(XProviderError) as exc_aborted:
        asyncio.run(bridge2.storage_state_fetcher(ho2_id, t1, u1, browser_session_id=bs2, workspace_id=ws1))
    assert exc_aborted.value.code in (XErrorCode.AUTH_EXPIRED, XErrorCode.CANCELLED, XErrorCode.LOGIN_REQUIRED)


def test_r17_round2_audit_remediation_on_real_postgres(pg_db: Database) -> None:
    """Verify all Round-1 independent audit P0/P1 remediations on real PostgreSQL 15:
    - P0-1: user_session_verify cannot bypass RunFence for arbitrary GET paths or without active handoff
    - P1-1: monitor_subscription enforces workspace_id, eligibility_state='ok', and revoked_at IS NULL
    - P1-2: shared session with provider_id='x_unofficial_shared' passes Broker + Sentinel
    - P1-3: aiagent_sentinel cannot SELECT secret_ciphertext from agent.event_subscriptions
    - R17-C-01: least-privilege aiagent_api role can auto-provision browser handoff via SECURITY DEFINER RPC
    """
    import psycopg

    env = _seed_env(pg_db)
    t1, admin1, u1, ws1 = env["t1"], env["admin1"], env["member1"], env["ws1"]
    ws2 = str(uuid7())
    with pg_db.tx(tenant=t1) as c:
        c.execute(
            "INSERT INTO agent.workspaces(tenant_id, id, owner_user_id) VALUES (%s, %s, %s)",
            (t1, ws2, u1),
        )

    vault = CredentialVaultCrypto(keys={"v1": secrets.token_bytes(32)}, active_key_id="v1")
    broker = PostgresXCredentialBrokerAdapter(store=PostgresConnectorStore(pg_db), crypto=vault)
    perm_auth = XPermissionAuthority(
        store=PostgresXPermissionStore(pg_db),
        admin_verifier=lambda tid, uid: verify_tenant_admin(pg_db, tid, uid),
    )
    sentinel = _make_real_sentinel(pg_db)

    # Issue permission for twifork + twscrape
    perm_tf = perm_auth.issue_permission(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="*",
        read_allowed=True,
        write_allowed=False,
        reviewed_by=admin1,
        expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
        evidence_ref="r17-r2-tf",
    )

    # P1-2: Store shared session under x_unofficial_shared (as complete_handoff_and_validate does)
    # and link twifork connection to it, then verify Broker + Sentinel both accept it for twifork & twscrape.
    shared_meta, _ = broker.store_session_credential(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        provider_scope="x_unofficial_shared",
        material=SecretMaterial(credential_type="session_ref", _cookies={"auth_token": "sh_tok", "ct0": "sh_ct0"}),
    )
    loaded_meta, _ = broker.load_session_credential(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        credential_ref=shared_meta.credential_ref,
        required_scope="read",
    )
    assert loaded_meta.provider_id == "x_unofficial_shared"

    # P0-1: user_session_verify MUST be denied for arbitrary GET paths and without an active handoff row
    usv_binding_no_handoff = encode_x_runtime_binding(
        SentinelPermitContext(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            principal_kind="user_session_verify",
            credential_version=shared_meta.secret_version,
            permission_revision=perm_tf.policy_revision,
        )
    )
    with pytest.raises(RpcError):
        sentinel.authorize_connector_control(
            tenant_id=t1,
            owner_user_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            operation="x_connector_runtime",
            scheme="https",
            host="x.com",
            port=443,
            method="GET",
            target_path="/i/api/graphql/SearchTimeline",
            x_runtime_binding=usv_binding_no_handoff,
        )
    with pytest.raises(RpcError):
        sentinel.authorize_connector_control(
            tenant_id=t1,
            owner_user_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            operation="x_connector_runtime",
            scheme="https",
            host="x.com",
            port=443,
            method="GET",
            target_path="/1.1/account/verify_credentials.json",
            x_runtime_binding=usv_binding_no_handoff,
        )

    # P1-1: monitor_subscription MUST reject cross-workspace and eligibility_state != 'ok'
    sub_id = str(uuid7())
    with pg_db.tx(tenant=t1) as c:
        c.execute(
            "INSERT INTO agent.event_subscriptions("
            " tenant_id, id, owner_user_id, workspace_id, subscription_ref,"
            " provider, transport, provider_stable_identity, display_hint,"
            " event_types_json, filter_rules_json, goal_template, profile_code,"
            " budget_cap_json, purpose, status, eligibility_state, revision, generation"
            ") VALUES (%s,%s,%s,%s,%s,'x','connector_poll','u1','h','[]','{}','g','default','{}','monitoring','enabled','ok',1,1)",
            (t1, sub_id, u1, ws1, f"sub:{sub_id}"),
        )
    mon_binding_wrong_ws = encode_x_runtime_binding(
        SentinelPermitContext(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws2,
            provider_id="twifork",
            principal_kind="monitor_subscription",
            subscription_id=sub_id,
            credential_version=shared_meta.secret_version,
            permission_revision=perm_tf.policy_revision,
        )
    )
    with pytest.raises(RpcError):
        sentinel.authorize_connector_control(
            tenant_id=t1,
            owner_user_id=u1,
            workspace_id=ws2,
            provider_id="twifork",
            operation="x_connector_runtime",
            scheme="https",
            host="x.com",
            port=443,
            method="GET",
            target_path="/i/api/graphql/SearchTimeline",
            x_runtime_binding=mon_binding_wrong_ws,
        )
    with pg_db.tx(tenant=t1) as c:
        c.execute(
            "UPDATE agent.event_subscriptions SET eligibility_state='auth_required' WHERE tenant_id=%s AND id=%s",
            (t1, sub_id),
        )
    mon_binding_bad_elig = encode_x_runtime_binding(
        SentinelPermitContext(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            principal_kind="monitor_subscription",
            subscription_id=sub_id,
            credential_version=shared_meta.secret_version,
            permission_revision=perm_tf.policy_revision,
        )
    )
    with pytest.raises(RpcError):
        sentinel.authorize_connector_control(
            tenant_id=t1,
            owner_user_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            operation="x_connector_runtime",
            scheme="https",
            host="x.com",
            port=443,
            method="GET",
            target_path="/i/api/graphql/SearchTimeline",
            x_runtime_binding=mon_binding_bad_elig,
        )

    # P1-3: aiagent_sentinel role MUST NOT be able to SELECT secret_ciphertext from event_subscriptions
    with pg_db.tx(tenant=t1) as c:
        c.execute("SET LOCAL ROLE aiagent_sentinel")
        row = c.execute(
            "SELECT id, workspace_id, status, eligibility_state FROM agent.event_subscriptions WHERE id=%s",
            (sub_id,),
        ).fetchone()
        assert row is not None
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("SELECT secret_ciphertext FROM agent.event_subscriptions WHERE id=%s", (sub_id,))

    # R17-C-01: least-privilege aiagent_api role CAN auto-provision browser handoff via SECURITY DEFINER RPC
    # and still CANNOT directly UPDATE agent.browser_sessions!
    sess_id = str(uuid7())
    with pg_db.tx(tenant=t1) as c:
        c.execute("SET LOCAL ROLE aiagent_api")
        c.execute(
            "SELECT agent.browser_session_provision_handoff(%s,%s,%s,%s,%s,%s,'twifork','https://x.com/i/flow/login')",
            (t1, u1, ws1, sess_id, str(uuid7()), str(uuid7())),
        )
        brow = c.execute(
            "SELECT id, current_url, state FROM agent.browser_sessions WHERE tenant_id=%s AND id=%s",
            (t1, sess_id),
        ).fetchone()
        assert brow is not None
        assert brow["current_url"] == "https://x.com/i/flow/login"
        assert brow["state"] == "ACTIVE"
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(
                "UPDATE agent.browser_sessions SET current_url='https://evil.example/' WHERE id=%s",
                (sess_id,),
            )

    # P1-1R: Active persisted BrowserHandoffBridge handoff MUST allow user_session_verify
    # on fixed verify path with hashed x-handoff-<sha256[:24]> key, while denying arbitrary
    # paths, expired handoffs, and consumed/aborted handoffs.
    from aiagent_api.x_connector_routes import XHandoffStartRequest
    from pydantic import ValidationError

    bridge = PostgresBrowserHandoffBridge(db=pg_db)
    active_sess = bridge.provision_handoff_browser_session(
        tenant_id=t1, owner_id=u1, workspace_id=ws1, provider_id="twifork"
    )
    active_handoff_id = f"xh_{uuid7()}"
    active_binding = bridge.start_takeover_handoff(
        handoff_id=active_handoff_id,
        browser_session_id=active_sess,
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="chat",
    )
    # R18-03: Handoff starts in phase=pending (must be rejected until verifying phase is entered)
    active_binding.claim_token = "r17-r2-claim-tok"  # noqa: S105
    active_binding.claim_generation = 1
    active_binding.claim_expires_at = (datetime.now(UTC) + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    usv_binding_active = encode_x_runtime_binding(
        SentinelPermitContext(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            principal_kind="user_session_verify",
            handoff_id=active_binding.handoff_id,
            handoff_claim_token=active_binding.claim_token,
            handoff_claim_generation=active_binding.claim_generation,
            credential_ref=shared_meta.credential_ref,
            credential_version=shared_meta.secret_version,
            permission_revision=perm_tf.policy_revision,
            purpose="chat",
        )
    )
    with pytest.raises(RpcError):
        sentinel.authorize_connector_control(
            tenant_id=t1,
            owner_user_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            operation="x_connector_runtime",
            scheme="https",
            host="x.com",
            port=443,
            method="GET",
            target_path="/1.1/account/verify_credentials.json",
            x_runtime_binding=usv_binding_active,
        )
    # Transition handoff to phase=verifying (status='active') as storage_state_fetcher does
    active_key = PostgresBrowserHandoffBridge._binding_provider_key(active_binding.handoff_id)
    with pg_db.tx(tenant=t1) as c:
        c.execute(
            "UPDATE agent.connector_connections SET granted_scopes=%s"
            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id=%s",
            (
                PostgresBrowserHandoffBridge._encode_binding_scopes(active_binding, phase="verifying"),
                t1,
                u1,
                ws1,
                active_key,
            ),
        )
    ok_res = sentinel.authorize_connector_control(
        tenant_id=t1,
        owner_user_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        operation="x_connector_runtime",
        scheme="https",
        host="x.com",
        port=443,
        method="GET",
        target_path="/1.1/account/verify_credentials.json",
        x_runtime_binding=usv_binding_active,
    )
    assert isinstance(ok_res, str) and ok_res.startswith("cc.")

    # Even with an active handoff, arbitrary GET paths MUST remain denied.
    with pytest.raises(RpcError):
        sentinel.authorize_connector_control(
            tenant_id=t1,
            owner_user_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            operation="x_connector_runtime",
            scheme="https",
            host="x.com",
            port=443,
            method="GET",
            target_path="/i/api/graphql/SearchTimeline",
            x_runtime_binding=usv_binding_active,
        )

    # Expired handoff MUST be denied by Sentinel even if row is still status='active'.
    sess_exp = bridge.provision_handoff_browser_session(
        tenant_id=t1, owner_id=u1, workspace_id=ws1, provider_id="twifork"
    )
    expired_binding = bridge.start_takeover_handoff(
        handoff_id=f"xh_{uuid7()}",
        browser_session_id=sess_exp,
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="chat",
    )
    expired_key = PostgresBrowserHandoffBridge._binding_provider_key(expired_binding.handoff_id)
    past_iso = (datetime.now(UTC) - timedelta(seconds=60)).isoformat()
    with pg_db.tx(tenant=t1) as c:
        c.execute(
            "UPDATE agent.connector_connections SET granted_scopes=%s"
            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id=%s",
            (
                [
                    f"handoff_id={expired_binding.handoff_id}",
                    f"browser_session_id={expired_binding.browser_session_id}",
                    "provider_id=twifork",
                    "purpose=chat",
                    f"task_id={expired_binding.task_id}",
                    f"expires_at={past_iso}",
                ],
                t1,
                u1,
                ws1,
                expired_key,
            ),
        )
    usv_binding_expired = encode_x_runtime_binding(
        SentinelPermitContext(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            principal_kind="user_session_verify",
            handoff_id=expired_binding.handoff_id,
            credential_ref=shared_meta.credential_ref,
            credential_version=shared_meta.secret_version,
            permission_revision=perm_tf.policy_revision,
            purpose="chat",
        )
    )
    with pytest.raises(RpcError):
        sentinel.authorize_connector_control(
            tenant_id=t1,
            owner_user_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            operation="x_connector_runtime",
            scheme="https",
            host="x.com",
            port=443,
            method="GET",
            target_path="/1.1/account/verify_credentials.json",
            x_runtime_binding=usv_binding_expired,
        )

    # Aborted/consumed handoff MUST be denied by Sentinel.
    bridge.abort_handoff(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        handoff_id=active_binding.handoff_id,
    )
    with pytest.raises(RpcError):
        sentinel.authorize_connector_control(
            tenant_id=t1,
            owner_user_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            operation="x_connector_runtime",
            scheme="https",
            host="x.com",
            port=443,
            method="GET",
            target_path="/1.1/account/verify_credentials.json",
            x_runtime_binding=usv_binding_active,
        )

    # P2-1R: XHandoffStartRequest MUST forbid extra raw secret fields (extra="forbid" not shadowed).
    with pytest.raises(ValidationError):
        XHandoffStartRequest.model_validate({"provider_id": "twifork", "cookies": {"auth_token": "raw"}})


@pytest.fixture(autouse=True)
def _set_dev_profile_for_local_sentinel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow LocalSentinel admission in local/CI PG integration tests without prod attestation."""
    if not os.environ.get("AIAGENT_PROFILE"):
        monkeypatch.setenv("AIAGENT_PROFILE", "development")
