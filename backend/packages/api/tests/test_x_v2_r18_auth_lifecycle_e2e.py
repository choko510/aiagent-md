"""R18-02 / R18-03 / R18-04 / R18-05 / R18-06 End-to-End Authentication Lifecycle & Sentinel Hardening Tests.

Runs against real PostgreSQL 15 + real LocalSentinel + real build_x_connector_bundle
(only the external X HTTP boundary is mocked as a deterministic fixture).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import pytest
from aiagent_connectors.credentials import CredentialVaultCrypto, SecretMaterial
from aiagent_connectors.store import PostgresConnectorStore
from aiagent_connectors.x_v2.browser_handoff_bridge import (
    PostgresBrowserHandoffBridge,
    encrypt_browser_storage_state,
)
from aiagent_connectors.x_v2.composition import build_x_connector_bundle
from aiagent_connectors.x_v2.contracts import (
    XCapability,
    XConnectionState,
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
from aiagent_connectors.x_v2.sentinel_transport import (
    SentinelEgressPolicy,
    SentinelPermitContext,
    adapt_sentinel_permit_issuer,
    encode_x_runtime_binding,
)
from aiagent_core import migrate
from aiagent_core.db import Database, connect
from aiagent_domain import uuid7
from aiagent_domain.rpcwire import RpcError
from aiagent_sentinel.authority import DestinationPolicy, EgressConfig, Sentinel
from aiagent_sentinel.netpolicy import EgressDenied

_TEST_DSN = os.environ.get("AIAGENT_TEST_PG_URL") or os.environ.get("DATABASE_URL")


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
        candidate = f"x_v2_r18_{secrets.token_hex(4)}"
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


class _RoleScopedDatabase:
    """Wraps a real PG Database to enforce least-privilege role GRANTs & RLS via SET LOCAL ROLE."""

    def __init__(self, base: Database, role: str) -> None:
        self._base = base
        self._role = role

    @contextmanager
    def tx(self, tenant: str | None = None) -> Any:
        with self._base.tx(tenant=tenant) as conn:
            conn.execute(f"SET LOCAL ROLE {self._role}")
            yield conn

    @contextmanager
    def conn(self) -> Any:
        with self._base.tx() as conn:
            conn.execute(f"SET LOCAL ROLE {self._role}")
            yield conn


@pytest.fixture
def pg_db(_migrated_pg_dsn: str) -> Any:
    db = Database(_migrated_pg_dsn)
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def sentinel_db(pg_db: Database) -> Any:
    return _RoleScopedDatabase(pg_db, "aiagent_sentinel")


@pytest.fixture
def api_db(pg_db: Database) -> Any:
    return _RoleScopedDatabase(pg_db, "aiagent_api")


def _seed_env(db: Database) -> dict[str, str]:
    t1 = uuid7()
    admin1, member1 = uuid7(), uuid7()
    ws1 = uuid7()
    task1, run1 = uuid7(), uuid7()
    with db.tx() as c:
        c.execute("INSERT INTO agent.tenants(id) VALUES (%s)", (t1,))
        c.execute("INSERT INTO agent.users(id) VALUES (%s)", (admin1,))
        c.execute("INSERT INTO agent.users(id) VALUES (%s)", (member1,))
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
            " VALUES (%s, %s, 1, 'r18-goal', %s, %s)",
            (t1, task1, "a" * 64, member1),
        )
        c.execute(
            "INSERT INTO agent.runs(tenant_id, id, task_id, attempt_no, input_goal_revision, lease_epoch,"
            " lease_owner_ref, lease_expires_at, restore_incarnation, status_code)"
            " VALUES (%s, %s, %s, 1, 1, 1, 'worker-r18', clock_timestamp() + interval '10 minutes',"
            " (SELECT restore_incarnation FROM agent.schema_control WHERE singleton), 'RUNNING')",
            (t1, run1, task1),
        )
        c.execute(
            "UPDATE agent.tasks SET active_run_id=%s WHERE tenant_id=%s AND id=%s",
            (run1, t1, task1),
        )
    return {
        "t1": t1,
        "admin1": admin1,
        "member1": member1,
        "ws1": ws1,
        "task1": task1,
        "run1": run1,
    }


def _make_real_sentinel(db: Database) -> Sentinel:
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
    return Sentinel(db, cfg, secrets.token_bytes(32))


def _store_encrypted_browser_storage_state(
    db: Database,
    *,
    keyring: dict[str, bytes],
    tenant_id: str,
    owner_id: str,
    browser_session_id: str,
    auth_token: str,
    ct0: str,
) -> None:
    """Seal storage_state with real AES-256-GCM AAD matching browser_handoff_bridge."""
    with db.tx(tenant=tenant_id) as c:
        row = c.execute(
            "SELECT task_id FROM agent.browser_sessions WHERE tenant_id=%s AND owner_user_id=%s AND id=%s",
            (tenant_id, owner_id, browser_session_id),
        ).fetchone()
        assert row is not None
        task_id = str(row["task_id"])

        state_dict = {
            "cookies": [
                {
                    "name": "auth_token",
                    "value": auth_token,
                    "domain": ".x.com",
                    "path": "/",
                    "httpOnly": True,
                    "secure": True,
                },
                {
                    "name": "ct0",
                    "value": ct0,
                    "domain": ".x.com",
                    "path": "/",
                    "httpOnly": False,
                    "secure": True,
                },
            ],
            "origins": [],
        }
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


def _patch_client_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    from twikit.x_client_transaction import ClientTransaction

    async def _noop_init(self: Any, *args: Any, **kwargs: Any) -> None:
        self.home_page_response = object()
        self.key = "r18-key"
        self.key_bytes = b"r18"
        self.animation_key = "r18-anim"

    monkeypatch.setattr(ClientTransaction, "init", _noop_init)
    monkeypatch.setattr(ClientTransaction, "generate_transaction_id", lambda self, *a, **kw: "r18-tx-id")


def _install_sentinel_forward_proxy_fixture(
    monkeypatch: pytest.MonkeyPatch,
    sentinel: Sentinel,
    *,
    handler: Any,
    recorded_permits: list[tuple[str, str, str]],
) -> None:
    """Intercept forward-proxy egress boundary, enforce real LocalSentinel.verify_connector_control, and dispatch to X fixture."""
    from aiagent_connectors.x_v2 import sentinel_transport as st_mod
    from aiagent_core.egress_http import ForwardProxyResponse

    async def _fake_send_via_forward_proxy_raw(
        proxy_url: str,
        *,
        method: str,
        target_url: str,
        host_header: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        permit: str | None = None,
        timeout_s: float = 30.0,
        max_response_bytes: int = 10 * 1024 * 1024,
        **_extra: Any,
    ) -> ForwardProxyResponse:
        assert proxy_url.startswith("http://127.0.0.1:")
        eff_permit = permit or ""
        assert eff_permit.startswith("cc."), f"Missing Sentinel cc. permit on {method} {target_url}"
        parsed = urlsplit(target_url)
        host = parsed.hostname or host_header
        target_path = parsed.path or "/"
        if parsed.query:
            target_path = f"{target_path}?{parsed.query}"
        body_bytes = body or b""
        body_sha = hashlib.sha256(body_bytes).hexdigest()
        # Real Sentinel consumption check (burns nonce + re-verifies DB!)
        sentinel.verify_connector_control(
            eff_permit,
            parsed.scheme or "https",
            host,
            parsed.port or 443,
            method.upper(),
            target_path,
            body_sha256=body_sha,
        )
        recorded_permits.append((method.upper(), host, target_path))
        req = httpx.Request(method.upper(), target_url, headers=headers or {}, content=body_bytes)
        resp = handler(req)
        return ForwardProxyResponse(
            status=resp.status_code,
            headers=list(resp.headers.items()),
            body=resp.content,
        )

    monkeypatch.setattr(st_mod, "send_via_forward_proxy_raw", _fake_send_via_forward_proxy_raw)


def _twikit_user_by_screen_name_json(user_id: str, screen_name: str) -> dict[str, Any]:
    return {
        "data": {
            "user": {
                "result": {
                    "__typename": "User",
                    "id": f"VXNlcjo{user_id}",
                    "rest_id": user_id,
                    "legacy": {
                        "screen_name": screen_name,
                        "name": f"Display {screen_name}",
                        "created_at": "Mon Jan 01 00:00:00 +0000 2024",
                        "description": "Verified R18 account",
                        "followers_count": 120,
                        "friends_count": 42,
                        "statuses_count": 10,
                    },
                }
            }
        }
    }


def _twikit_search_timeline_json(post_id: str, text: str, author_id: str, screen_name: str) -> dict[str, Any]:
    return {
        "data": {
            "search_by_raw_query": {
                "search_timeline": {
                    "timeline": {
                        "instructions": [
                            {
                                "type": "TimelineAddEntries",
                                "entries": [
                                    {
                                        "entryId": f"tweet-{post_id}",
                                        "sortIndex": "1",
                                        "content": {
                                            "entryType": "TimelineTimelineItem",
                                            "itemContent": {
                                                "itemType": "TimelineTweet",
                                                "tweet_results": {
                                                    "result": {
                                                        "__typename": "Tweet",
                                                        "rest_id": post_id,
                                                        "core": {
                                                            "user_results": {
                                                                "result": {
                                                                    "__typename": "User",
                                                                    "rest_id": author_id,
                                                                    "legacy": {
                                                                        "screen_name": screen_name,
                                                                        "name": f"Display {screen_name}",
                                                                    },
                                                                }
                                                            }
                                                        },
                                                        "legacy": {
                                                            "id_str": post_id,
                                                            "full_text": text,
                                                            "created_at": "Wed Dec 09 12:00:00 +0000 2026",
                                                            "favorite_count": 5,
                                                            "retweet_count": 1,
                                                            "reply_count": 0,
                                                            "quote_count": 0,
                                                            "lang": "en",
                                                        },
                                                    }
                                                },
                                            },
                                        },
                                    }
                                ],
                            }
                        ]
                    }
                }
            }
        }
    }


def test_r18_06_full_happy_path_login_shared_session_and_restart_recovery(
    pg_db: Database,
    sentinel_db: Database,
    api_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R18-02/03/04/06: Real PG15 + Real LocalSentinel (least-privilege) E2E from unconnected -> handoff -> verify -> search -> twscrape -> restart -> disconnect."""
    _patch_client_transaction(monkeypatch)
    env = _seed_env(pg_db)
    t1, u1, ws1, admin1 = env["t1"], env["member1"], env["ws1"], env["admin1"]
    task1, run1 = env["task1"], env["run1"]

    sentinel = _make_real_sentinel(sentinel_db)
    vault = CredentialVaultCrypto(keys={"v1": secrets.token_bytes(32)}, active_key_id="v1")
    storage_keyring = {"v1": secrets.token_bytes(32)}
    recorded_permits: list[tuple[str, str, str]] = []
    isolation_checks: dict[str, bool] = {}

    auth_tok = "a" * 40
    ct0_tok = "c" * 32

    def _x_handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        # During the very first verify_session call, assert R18-03 isolation invariants in real PostgreSQL!
        if path.endswith("/account/verify_credentials.json") and not isolation_checks.get("checked"):
            isolation_checks["checked"] = True
            # 1. Handoff row in PG must be status='active' with phase=verifying & credential_ref=...
            with pg_db.tx(tenant=t1) as c:
                hrow = c.execute(
                    "SELECT status, granted_scopes FROM agent.connector_connections"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id LIKE 'x-handoff-%%'",
                    (t1, u1, ws1),
                ).fetchone()
                live_tf = c.execute(
                    "SELECT status FROM agent.connector_connections"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id='twifork'",
                    (t1, u1, ws1),
                ).fetchone()
            assert hrow is not None
            assert hrow["status"] == "active"
            assert "phase=verifying" in (hrow["granted_scopes"] or [])
            assert any(s.startswith("credential_ref=") for s in (hrow["granted_scopes"] or []))
            assert live_tf is None

            # 2. Pending credential must have granted_scopes=('pending_verify',) and be rejected for user_run!
            with pg_db.tx(tenant=t1) as c:
                crow = c.execute(
                    "SELECT credential_ref, secret_version, granted_scopes FROM agent.connector_credential_refs"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND state='ACTIVE'",
                    (t1, u1, ws1),
                ).fetchone()
            assert crow is not None
            assert "pending_verify" in (crow["granted_scopes"] or [])
            isolation_checks["pending_cred_ref"] = str(crow["credential_ref"])
            isolation_checks["pending_cred_ver"] = int(crow["secret_version"])

            unverified_run_binding = encode_x_runtime_binding(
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
                    credential_ref=str(crow["credential_ref"]),
                    credential_version=int(crow["secret_version"]),
                    permission_revision=1,
                    purpose="chat",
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
                    "GET",
                    "/i/api/graphql/SearchTimeline",
                    x_runtime_binding=unverified_run_binding,
                )
            isolation_checks["unverified_user_run_rejected"] = True

        if path.endswith("/account/settings.json"):
            return httpx.Response(200, json={"screen_name": "alice_x"})
        if "UserByScreenName" in path or "UserByRestId" in path:
            return httpx.Response(200, json=_twikit_user_by_screen_name_json("987654321", "alice_x"))
        if path.endswith("/account/verify_credentials.json"):
            return httpx.Response(200, json={"id_str": "987654321", "screen_name": "alice_x"})
        if "SearchTimeline" in path:
            return httpx.Response(
                200,
                json=_twikit_search_timeline_json("1900000000000000001", "R18 verified post", "987654321", "alice_x"),
            )
        return httpx.Response(404, json={"error": f"unexpected path {path}"})

    _install_sentinel_forward_proxy_fixture(
        monkeypatch, sentinel, handler=_x_handler, recorded_permits=recorded_permits
    )
    policy = SentinelEgressPolicy(
        require_permit=True,
        require_forward_proxy=True,
        egress_proxy_url="http://127.0.0.1:18080",
        permit_issuer=adapt_sentinel_permit_issuer(sentinel),
    )

    bundle = build_x_connector_bundle(
        profile="test",
        db=api_db,
        crypto=vault,
        egress_policy=policy,
        egress_proxy_url="http://127.0.0.1:18080",
        browser_handoff_bridge=PostgresBrowserHandoffBridge(db=api_db, storage_keyring=storage_keyring),
    )
    assert bundle.permission_authority is not None
    assert bundle.browser_handoff_bridge is not None
    assert bundle.run_fence_authority is not None

    # 0. Issue admin written permission for both twifork and twscrape
    perm_tf = bundle.permission_authority.issue_permission(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="chat",
        read_allowed=True,
        write_allowed=False,
        evidence_ref="r18-e2e-tf",
        reviewed_by=admin1,
        expires_at="2099-01-01T00:00:00Z",
    )
    perm_ts = bundle.permission_authority.issue_permission(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twscrape",
        purpose="chat",
        read_allowed=True,
        write_allowed=False,
        evidence_ref="r18-e2e-ts",
        reviewed_by=admin1,
        expires_at="2099-01-01T00:00:00Z",
    )

    # 1. Initially DISCONNECTED
    assert bundle.lifecycle.get_ui_status(t1, u1, "twifork", workspace_id=ws1).state == XConnectionState.DISCONNECTED

    # 2. Auto-provision browser session + start Human Handoff
    sess_id = bundle.browser_handoff_bridge.provision_handoff_browser_session(
        tenant_id=t1, owner_id=u1, workspace_id=ws1, provider_id="twifork", purpose="chat"
    )
    handoff = bundle.lifecycle.begin_handoff(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        browser_session_id=sess_id,
        written_permission_attested=True,
        user_consent_attested=True,
        purpose="chat",
    )
    assert (
        bundle.lifecycle.get_ui_status(t1, u1, "twifork", workspace_id=ws1).state == XConnectionState.WAITING_USER_LOGIN
    )

    # 3. User completes login in browser -> encrypted storage_state saved in PostgreSQL
    _store_encrypted_browser_storage_state(
        pg_db,
        keyring=storage_keyring,
        tenant_id=t1,
        owner_id=u1,
        browser_session_id=sess_id,
        auth_token=auth_tok,
        ct0=ct0_tok,
    )

    # 4. Complete handoff -> Credential Broker (pending_verify) -> Sentinel-proxied TwiFork verify_session -> atomic promotion!
    tf_provider = bundle.registry.get("twifork")
    status = asyncio.run(
        bundle.lifecycle.complete_handoff_and_validate(
            handoff_id=handoff.handoff_id,
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider=tf_provider,
            purpose="chat",
        )
    )
    assert status.state == XConnectionState.CONNECTED_READ_ONLY
    assert status.connected_account_id == "987654321"
    assert status.connected_username == "alice_x"
    assert isolation_checks.get("unverified_user_run_rejected") is True
    assert len(recorded_permits) >= 1  # verify_credentials.json through real Sentinel!

    # 5. Replay of completed handoff MUST fail closed
    with pytest.raises(XProviderError) as replay_exc:
        asyncio.run(
            bundle.lifecycle.complete_handoff_and_validate(
                handoff_id=handoff.handoff_id,
                tenant_id=t1,
                owner_id=u1,
                workspace_id=ws1,
                provider=tf_provider,
                purpose="chat",
            )
        )
    assert replay_exc.value.code in {XErrorCode.AUTH_EXPIRED, XErrorCode.LOGIN_REQUIRED}

    # 6. Immediate TwiFork search via real Sentinel succeeds with promoted v2 credential!
    run_ctx = XExecutionContext(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        principal_kind="user_run",
        task_id=task1,
        run_id=run1,
        run_lease_epoch=1,
        expected_lease_epoch=1,
        goal_revision=1,
        permission_revision=perm_tf.policy_revision,
        purpose="chat",
        written_permission_attested=True,
        user_consent_attested=True,
        read_scope_granted=True,
        run_fence_checker=bundle.run_fence_authority.as_checker(),
    )
    search_res = asyncio.run(
        tf_provider.execute(
            XResearchQuery(capability=XCapability.SEARCH_POSTS, query="r18", purpose="chat"),
            run_ctx,
        )
    )
    assert len(search_res.posts) == 1
    assert search_res.posts[0].post_id == "1900000000000000001"

    # 7. Single-login shared session: twscrape is already CONNECTED_READ_ONLY and verify_session works via real Sentinel!
    bundle.registry.set_tenant_provider_enabled(t1, "twscrape", True, actor_user_id=admin1)
    ts_status_cached = bundle.lifecycle.get_ui_status(t1, u1, "twscrape", workspace_id=ws1)
    assert ts_status_cached.state == XConnectionState.CONNECTED_READ_ONLY
    assert ts_status_cached.connected_account_id == "987654321"

    ts_provider = bundle.registry.get("twscrape")
    ts_verify = asyncio.run(
        ts_provider.verify_session(run_ctx.model_copy(update={"permission_revision": perm_ts.policy_revision}))
    )
    assert ts_verify.state == XConnectionState.CONNECTED_READ_ONLY
    assert ts_verify.connected_account_id == "987654321"
    assert ts_verify.connected_username == "alice_x"

    # 8. API restart recovery: rebuild brand-new bundle against same PG15 DB
    bundle_restarted = build_x_connector_bundle(
        profile="test",
        db=api_db,
        crypto=vault,
        egress_policy=policy,
        egress_proxy_url="http://127.0.0.1:18080",
        browser_handoff_bridge=PostgresBrowserHandoffBridge(db=api_db, storage_keyring=storage_keyring),
    )
    assert bundle_restarted.registry.is_enabled(t1, "twscrape") is True
    assert (
        bundle_restarted.lifecycle.get_ui_status(t1, u1, "twifork", workspace_id=ws1).state
        == XConnectionState.CONNECTED_READ_ONLY
    )
    search_after_restart = asyncio.run(
        bundle_restarted.registry.get("twifork").execute(
            XResearchQuery(capability=XCapability.SEARCH_POSTS, query="r18_restart", purpose="chat"),
            run_ctx,
        )
    )
    assert len(search_after_restart.posts) == 1

    # 9. Disconnect & revoke wipes credentials and blocks subsequent leases
    asyncio.run(bundle_restarted.lifecycle.disconnect_and_revoke(t1, u1, "twifork", workspace_id=ws1))
    assert (
        bundle_restarted.lifecycle.get_ui_status(t1, u1, "twifork", workspace_id=ws1).state == XConnectionState.REVOKED
    )
    with pytest.raises(XProviderError) as post_revoke_exc:
        asyncio.run(
            bundle_restarted.registry.get("twifork").execute(
                XResearchQuery(capability=XCapability.SEARCH_POSTS, query="after_revoke", purpose="chat"),
                run_ctx,
            )
        )
    assert post_revoke_exc.value.code in {XErrorCode.AUTH_EXPIRED, XErrorCode.LOGIN_REQUIRED}


def test_r18_03_04_negative_auth_failure_account_mismatch_and_twscrape_direct_verify(
    pg_db: Database,
    sentinel_db: Database,
    api_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R18-03/04: Auth failure, missing account ID, and account mismatch revoke credentials & fail closed."""
    env = _seed_env(pg_db)
    t1, u1, ws1, admin1 = env["t1"], env["member1"], env["ws1"], env["admin1"]
    sentinel = _make_real_sentinel(sentinel_db)
    vault = CredentialVaultCrypto(keys={"v1": secrets.token_bytes(32)}, active_key_id="v1")
    storage_keyring = {"v1": secrets.token_bytes(32)}
    recorded_permits: list[tuple[str, str, str]] = []
    mode = {"response": "401"}

    def _x_handler(req: httpx.Request) -> httpx.Response:
        if mode["response"] == "401":
            return httpx.Response(401, json={"errors": [{"code": 32, "message": "Unauthorized"}]})
        if mode["response"] == "no_id":
            return httpx.Response(200, json={"screen_name": "nameless"})
        if mode["response"] == "wrong_account":
            return httpx.Response(200, json={"id_str": "999999999", "screen_name": "other_user"})
        return httpx.Response(200, json={"id_str": "111222333", "screen_name": "bob_x"})

    _install_sentinel_forward_proxy_fixture(
        monkeypatch, sentinel, handler=_x_handler, recorded_permits=recorded_permits
    )
    policy = SentinelEgressPolicy(
        require_permit=True,
        require_forward_proxy=True,
        egress_proxy_url="http://127.0.0.1:18080",
        permit_issuer=adapt_sentinel_permit_issuer(sentinel),
    )
    bundle = build_x_connector_bundle(
        profile="test",
        db=api_db,
        crypto=vault,
        egress_policy=policy,
        egress_proxy_url="http://127.0.0.1:18080",
        browser_handoff_bridge=PostgresBrowserHandoffBridge(db=api_db, storage_keyring=storage_keyring),
    )
    assert bundle.permission_authority is not None
    assert bundle.browser_handoff_bridge is not None

    bundle.permission_authority.issue_permission(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twscrape",
        purpose="chat",
        read_allowed=True,
        write_allowed=False,
        evidence_ref="r18-ts-neg",
        reviewed_by=admin1,
        expires_at="2099-01-01T00:00:00Z",
    )
    ts_provider = bundle.registry.get("twscrape")

    # Case 1: HTTP 401 during twscrape verify_session -> credential revoked, handoff revoked, state=NEEDS_REAUTH
    s1 = bundle.browser_handoff_bridge.provision_handoff_browser_session(
        tenant_id=t1, owner_id=u1, workspace_id=ws1, provider_id="twscrape", purpose="chat"
    )
    h1 = bundle.lifecycle.begin_handoff(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twscrape",
        browser_session_id=s1,
        written_permission_attested=True,
        user_consent_attested=True,
        purpose="chat",
    )
    _store_encrypted_browser_storage_state(
        pg_db,
        keyring=storage_keyring,
        tenant_id=t1,
        owner_id=u1,
        browser_session_id=s1,
        auth_token="b" * 40,
        ct0="d" * 32,
    )
    with pytest.raises(XProviderError) as exc_401:
        asyncio.run(
            bundle.lifecycle.complete_handoff_and_validate(
                handoff_id=h1.handoff_id,
                tenant_id=t1,
                owner_id=u1,
                workspace_id=ws1,
                provider=ts_provider,
                purpose="chat",
            )
        )
    assert exc_401.value.code == XErrorCode.NEEDS_REAUTH
    with pg_db.tx(tenant=t1) as c:
        active_creds = c.execute(
            "SELECT COUNT(*) AS n FROM agent.connector_credential_refs"
            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND state='ACTIVE'",
            (t1, u1, ws1),
        ).fetchone()
        hrow = c.execute(
            "SELECT status FROM agent.connector_connections"
            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id=%s",
            (t1, u1, ws1, PostgresBrowserHandoffBridge._binding_provider_key(h1.handoff_id)),
        ).fetchone()
    assert active_creds is not None and int(active_creds["n"]) == 0
    assert hrow is not None and hrow["status"] == "revoked"

    # Case 2: Missing connected_account_id in response -> rejected (never fabricated!)
    mode["response"] = "no_id"
    s2 = bundle.browser_handoff_bridge.provision_handoff_browser_session(
        tenant_id=t1, owner_id=u1, workspace_id=ws1, provider_id="twscrape", purpose="chat"
    )
    h2 = bundle.lifecycle.begin_handoff(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twscrape",
        browser_session_id=s2,
        written_permission_attested=True,
        user_consent_attested=True,
        purpose="chat",
    )
    _store_encrypted_browser_storage_state(
        pg_db,
        keyring=storage_keyring,
        tenant_id=t1,
        owner_id=u1,
        browser_session_id=s2,
        auth_token="e" * 40,
        ct0="f" * 32,
    )
    with pytest.raises(XProviderError) as exc_noid:
        asyncio.run(
            bundle.lifecycle.complete_handoff_and_validate(
                handoff_id=h2.handoff_id,
                tenant_id=t1,
                owner_id=u1,
                workspace_id=ws1,
                provider=ts_provider,
                purpose="chat",
            )
        )
    assert exc_noid.value.code == XErrorCode.NEEDS_REAUTH
    with pg_db.tx(tenant=t1) as c:
        c2_creds = c.execute(
            "SELECT COUNT(*) AS n FROM agent.connector_credential_refs"
            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND state='ACTIVE'",
            (t1, u1, ws1),
        ).fetchone()
        c2_hrow = c.execute(
            "SELECT status, enabled FROM agent.connector_connections"
            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id=%s",
            (t1, u1, ws1, PostgresBrowserHandoffBridge._binding_provider_key(h2.handoff_id)),
        ).fetchone()
    assert c2_creds is not None and int(c2_creds["n"]) == 0
    assert c2_hrow is not None and c2_hrow["status"] == "revoked" and c2_hrow["enabled"] is False

    # Case 3: Re-login account mismatch -> rejected & credential revoked!
    mode["response"] = "wrong_account"
    s3 = bundle.browser_handoff_bridge.provision_handoff_browser_session(
        tenant_id=t1, owner_id=u1, workspace_id=ws1, provider_id="twscrape", purpose="chat"
    )
    h3 = bundle.lifecycle.begin_handoff(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twscrape",
        browser_session_id=s3,
        written_permission_attested=True,
        user_consent_attested=True,
        expected_account_id="111222333",
        purpose="chat",
    )
    _store_encrypted_browser_storage_state(
        pg_db,
        keyring=storage_keyring,
        tenant_id=t1,
        owner_id=u1,
        browser_session_id=s3,
        auth_token="g" * 40,
        ct0="h" * 32,
    )
    with pytest.raises(XProviderError) as exc_mismatch:
        asyncio.run(
            bundle.lifecycle.complete_handoff_and_validate(
                handoff_id=h3.handoff_id,
                tenant_id=t1,
                owner_id=u1,
                workspace_id=ws1,
                provider=ts_provider,
                expected_account_id="111222333",
                purpose="chat",
            )
        )
    assert exc_mismatch.value.code == XErrorCode.NEEDS_REAUTH
    with pg_db.tx(tenant=t1) as c:
        c3_creds = c.execute(
            "SELECT COUNT(*) AS n FROM agent.connector_credential_refs"
            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND state='ACTIVE'",
            (t1, u1, ws1),
        ).fetchone()
        c3_hrow = c.execute(
            "SELECT status, enabled FROM agent.connector_connections"
            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id=%s",
            (t1, u1, ws1, PostgresBrowserHandoffBridge._binding_provider_key(h3.handoff_id)),
        ).fetchone()
    assert c3_creds is not None and int(c3_creds["n"]) == 0
    assert c3_hrow is not None and c3_hrow["status"] == "revoked" and c3_hrow["enabled"] is False

    # Case 4: Valid direct twscrape login succeeds with real connected_account_id
    mode["response"] = "ok"
    s4 = bundle.browser_handoff_bridge.provision_handoff_browser_session(
        tenant_id=t1, owner_id=u1, workspace_id=ws1, provider_id="twscrape", purpose="chat"
    )
    h4 = bundle.lifecycle.begin_handoff(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twscrape",
        browser_session_id=s4,
        written_permission_attested=True,
        user_consent_attested=True,
        expected_account_id="111222333",
        purpose="chat",
    )
    _store_encrypted_browser_storage_state(
        pg_db,
        keyring=storage_keyring,
        tenant_id=t1,
        owner_id=u1,
        browser_session_id=s4,
        auth_token="i" * 40,
        ct0="j" * 32,
    )
    ok_ts = asyncio.run(
        bundle.lifecycle.complete_handoff_and_validate(
            handoff_id=h4.handoff_id,
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider=ts_provider,
            expected_account_id="111222333",
            purpose="chat",
        )
    )
    assert ok_ts.state == XConnectionState.CONNECTED_READ_ONLY
    assert ok_ts.connected_account_id == "111222333"
    assert ok_ts.connected_username == "bob_x"


def test_r18_05_sentinel_hardening_negative_matrix_on_real_postgres(
    pg_db: Database,
    sentinel_db: Database,
    api_db: Database,
) -> None:
    """R18-05: Exact credential_ref match, POST/write-path ignores is_write=False, purpose match, subscription generation & target provider, and nonce replay rejection."""
    env = _seed_env(pg_db)
    t1, u1, ws1, admin1 = env["t1"], env["member1"], env["ws1"], env["admin1"]
    task1, run1 = env["task1"], env["run1"]

    sentinel = _make_real_sentinel(sentinel_db)
    vault = CredentialVaultCrypto(keys={"v1": secrets.token_bytes(32)}, active_key_id="v1")
    broker = PostgresXCredentialBrokerAdapter(store=PostgresConnectorStore(api_db), crypto=vault)

    # Store cred_A (v1) then cred_B (v1) — connection points to cred_B, cred_A is another v1 credential!
    cred_a, _ = broker.store_session_credential(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        material=SecretMaterial(credential_type="session_ref", _cookies={"auth_token": "1" * 40, "ct0": "2" * 32}),
        granted_scopes=("read",),
    )
    cred_b, _ = broker.store_session_credential(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        material=SecretMaterial(credential_type="session_ref", _cookies={"auth_token": "3" * 40, "ct0": "4" * 32}),
        granted_scopes=("read",),
    )
    assert cred_a.secret_version == cred_b.secret_version == 1
    assert cred_a.credential_ref != cred_b.credential_ref

    perm_auth = XPermissionAuthority(
        store=PostgresXPermissionStore(api_db),
        admin_verifier=lambda t, u: verify_tenant_admin(api_db, t, u),
    )
    perm_rec = perm_auth.issue_permission(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="research",
        read_allowed=True,
        write_allowed=False,
        evidence_ref="r18-05-hardening",
        reviewed_by=admin1,
        expires_at="2099-01-01T00:00:00Z",
    )

    # 1. Another credential_ref with the SAME secret_version=1 MUST be rejected!
    wrong_cref_binding = encode_x_runtime_binding(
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
            credential_ref=cred_a.credential_ref,
            credential_version=1,
            permission_revision=perm_rec.policy_revision,
            purpose="research",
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
            "GET",
            "/i/api/graphql/SearchTimeline",
            x_runtime_binding=wrong_cref_binding,
        )

    # 2. Purpose mismatch ('chat' vs allowed 'research') MUST be rejected!
    wrong_purpose_binding = encode_x_runtime_binding(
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
            credential_ref=cred_b.credential_ref,
            credential_version=1,
            permission_revision=perm_rec.policy_revision,
            purpose="chat",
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
            "GET",
            "/i/api/graphql/SearchTimeline",
            x_runtime_binding=wrong_purpose_binding,
        )

    # 3. Caller sets is_write=False on POST or write mutation path -> MUST be rejected!
    sneaky_read_binding = encode_x_runtime_binding(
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
            credential_ref=cred_b.credential_ref,
            credential_version=1,
            permission_revision=perm_rec.policy_revision,
            purpose="research",
            is_write=False,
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
            "/i/api/graphql/abc/CreateTweet",
            x_runtime_binding=sneaky_read_binding,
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
            "GET",
            "/i/api/graphql/abc/CreateTweet",
            x_runtime_binding=sneaky_read_binding,
        )

    # Valid GET read with matching cred_b + purpose='research' succeeds!
    ok_permit = sentinel.authorize_connector_control(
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
        x_runtime_binding=sneaky_read_binding,
    )
    assert ok_permit.startswith("cc.")
    # Consumption burns nonce; second verify_connector_control with same permit MUST fail closed (replay)!
    sentinel.verify_connector_control(ok_permit, "https", "x.com", 443, "GET", "/i/api/graphql/SearchTimeline")
    with pytest.raises(EgressDenied):
        sentinel.verify_connector_control(ok_permit, "https", "x.com", 443, "GET", "/i/api/graphql/SearchTimeline")

    # 4. Monitor subscription: stale generation and wrong target provider MUST be rejected!
    sub_id = uuid7()
    with pg_db.tx(tenant=t1) as c:
        c.execute(
            "INSERT INTO agent.event_subscriptions("
            " tenant_id, id, owner_user_id, workspace_id, subscription_ref, provider, transport,"
            " provider_stable_identity, filter_rules_json, goal_template, purpose, status, eligibility_state, revision, generation"
            ") VALUES (%s,%s,%s,%s,%s,'x','connector_poll','x-sub-r18',%s,'Monitor X','research','enabled','ok',2,2)",
            (t1, sub_id, u1, ws1, f"sub_r18_{sub_id[:16]}", json.dumps({"x_monitor_v2": {"provider_id": "twifork"}})),
        )

    # Stale generation=1 vs DB generation=2 -> REJECTED
    stale_gen_binding = encode_x_runtime_binding(
        SentinelPermitContext(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            principal_kind="monitor_subscription",
            subscription_id=sub_id,
            subscription_generation=1,
            credential_ref=cred_b.credential_ref,
            credential_version=1,
            permission_revision=perm_rec.policy_revision,
            purpose="research",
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
            "GET",
            "/i/api/graphql/SearchTimeline",
            x_runtime_binding=stale_gen_binding,
        )

    # Wrong target provider (subscription bound to 'twifork', caller uses 'twscrape') -> REJECTED
    perm_ts = perm_auth.issue_permission(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twscrape",
        purpose="research",
        read_allowed=True,
        write_allowed=False,
        evidence_ref="r18-05-ts",
        reviewed_by=admin1,
        expires_at="2099-01-01T00:00:00Z",
    )
    wrong_prov_sub_binding = encode_x_runtime_binding(
        SentinelPermitContext(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider_id="twscrape",
            principal_kind="monitor_subscription",
            subscription_id=sub_id,
            subscription_generation=2,
            credential_ref=cred_b.credential_ref,
            credential_version=1,
            permission_revision=perm_ts.policy_revision,
            purpose="research",
        )
    )
    with pytest.raises(RpcError):
        sentinel.authorize_connector_control(
            t1,
            u1,
            ws1,
            "twscrape",
            "x_connector_runtime",
            "https",
            "x.com",
            443,
            "GET",
            "/i/api/graphql/SearchTimeline",
            x_runtime_binding=wrong_prov_sub_binding,
        )

    # Exact generation=2 + target provider='twifork' + purpose='research' -> ALLOWED
    ok_sub_binding = encode_x_runtime_binding(
        SentinelPermitContext(
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider_id="twifork",
            principal_kind="monitor_subscription",
            subscription_id=sub_id,
            subscription_generation=2,
            credential_ref=cred_b.credential_ref,
            credential_version=1,
            permission_revision=perm_rec.policy_revision,
            purpose="research",
        )
    )
    mon_ok = sentinel.authorize_connector_control(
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
        x_runtime_binding=ok_sub_binding,
    )
    assert mon_ok.startswith("cc.")


def test_r18_03_expired_handoff_relogin_preservation_and_cancellation(
    pg_db: Database,
    sentinel_db: Database,
    api_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R18-03: Expired handoff fails closed; failed/mismatched re-login preserves healthy connection; CancelledError revokes pending credential."""
    env = _seed_env(pg_db)
    t1, u1, ws1, admin1 = env["t1"], env["member1"], env["ws1"], env["admin1"]

    sentinel = _make_real_sentinel(sentinel_db)
    vault = CredentialVaultCrypto(keys={"v1": secrets.token_bytes(32)}, active_key_id="v1")
    storage_keyring = {"v1": secrets.token_bytes(32)}
    recorded_permits: list[tuple[str, str, str]] = []
    mode = {"response": "alice"}

    def _x_handler(req: httpx.Request) -> httpx.Response:
        if mode["response"] == "alice":
            return httpx.Response(200, json={"id_str": "987654321", "screen_name": "alice_x"})
        if mode["response"] == "wrong_account":
            return httpx.Response(200, json={"id_str": "999999999", "screen_name": "mallory_x"})
        return httpx.Response(500, json={"error": "unexpected"})

    _install_sentinel_forward_proxy_fixture(
        monkeypatch, sentinel, handler=_x_handler, recorded_permits=recorded_permits
    )
    policy = SentinelEgressPolicy(
        require_permit=True,
        require_forward_proxy=True,
        egress_proxy_url="http://127.0.0.1:18080",
        permit_issuer=adapt_sentinel_permit_issuer(sentinel),
    )
    bundle = build_x_connector_bundle(
        profile="test",
        db=api_db,
        crypto=vault,
        egress_policy=policy,
        egress_proxy_url="http://127.0.0.1:18080",
        browser_handoff_bridge=PostgresBrowserHandoffBridge(db=api_db, storage_keyring=storage_keyring),
    )
    assert bundle.permission_authority is not None
    assert bundle.browser_handoff_bridge is not None
    bundle.permission_authority.issue_permission(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="chat",
        read_allowed=True,
        write_allowed=False,
        evidence_ref="r18-03-edge",
        reviewed_by=admin1,
        expires_at="2099-01-01T00:00:00Z",
    )
    tf_provider = bundle.registry.get("twifork")

    # 1. Expired handoff MUST fail with AUTH_EXPIRED and mark binding revoked/disabled
    s_exp = bundle.browser_handoff_bridge.provision_handoff_browser_session(
        tenant_id=t1, owner_id=u1, workspace_id=ws1, provider_id="twifork", purpose="chat"
    )
    h_exp = bundle.lifecycle.begin_handoff(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        browser_session_id=s_exp,
        written_permission_attested=True,
        user_consent_attested=True,
        purpose="chat",
    )
    _store_encrypted_browser_storage_state(
        pg_db,
        keyring=storage_keyring,
        tenant_id=t1,
        owner_id=u1,
        browser_session_id=s_exp,
        auth_token="1" * 40,
        ct0="2" * 32,
    )
    with pg_db.tx(tenant=t1) as c:
        row_exp = c.execute(
            "SELECT granted_scopes FROM agent.connector_connections"
            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id=%s",
            (t1, u1, ws1, PostgresBrowserHandoffBridge._binding_provider_key(h_exp.handoff_id)),
        ).fetchone()
        assert row_exp is not None
        new_scopes = [
            "expires_at=2020-01-01T00:00:00Z" if s.startswith("expires_at=") else s
            for s in (row_exp["granted_scopes"] or [])
        ]
        c.execute(
            "UPDATE agent.connector_connections SET granted_scopes=%s"
            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id=%s",
            (new_scopes, t1, u1, ws1, PostgresBrowserHandoffBridge._binding_provider_key(h_exp.handoff_id)),
        )
    with pytest.raises(XProviderError) as exc_exp:
        asyncio.run(
            bundle.lifecycle.complete_handoff_and_validate(
                handoff_id=h_exp.handoff_id,
                tenant_id=t1,
                owner_id=u1,
                workspace_id=ws1,
                provider=tf_provider,
                purpose="chat",
            )
        )
    assert exc_exp.value.code == XErrorCode.AUTH_EXPIRED
    with pg_db.tx(tenant=t1) as c:
        exp_row = c.execute(
            "SELECT status, enabled FROM agent.connector_connections"
            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id=%s",
            (t1, u1, ws1, PostgresBrowserHandoffBridge._binding_provider_key(h_exp.handoff_id)),
        ).fetchone()
    assert exp_row is not None and exp_row["status"] == "revoked" and exp_row["enabled"] is False

    # 2. Establish healthy connection for alice_x (987654321)
    s_ok = bundle.browser_handoff_bridge.provision_handoff_browser_session(
        tenant_id=t1, owner_id=u1, workspace_id=ws1, provider_id="twifork", purpose="chat"
    )
    h_ok = bundle.lifecycle.begin_handoff(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        browser_session_id=s_ok,
        written_permission_attested=True,
        user_consent_attested=True,
        purpose="chat",
    )
    _store_encrypted_browser_storage_state(
        pg_db,
        keyring=storage_keyring,
        tenant_id=t1,
        owner_id=u1,
        browser_session_id=s_ok,
        auth_token="3" * 40,
        ct0="4" * 32,
    )
    ok_status = asyncio.run(
        bundle.lifecycle.complete_handoff_and_validate(
            handoff_id=h_ok.handoff_id,
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider=tf_provider,
            purpose="chat",
        )
    )
    assert ok_status.state == XConnectionState.CONNECTED_READ_ONLY
    assert ok_status.connected_account_id == "987654321"

    # 3. Re-login with mismatched account MUST fail AND preserve healthy connection (987654321)!
    mode["response"] = "wrong_account"
    s_re = bundle.browser_handoff_bridge.provision_handoff_browser_session(
        tenant_id=t1, owner_id=u1, workspace_id=ws1, provider_id="twifork", purpose="chat"
    )
    h_re = bundle.lifecycle.begin_handoff(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        browser_session_id=s_re,
        written_permission_attested=True,
        user_consent_attested=True,
        expected_account_id="987654321",
        purpose="chat",
    )
    _store_encrypted_browser_storage_state(
        pg_db,
        keyring=storage_keyring,
        tenant_id=t1,
        owner_id=u1,
        browser_session_id=s_re,
        auth_token="5" * 40,
        ct0="6" * 32,
    )
    with pytest.raises(XProviderError) as exc_re:
        asyncio.run(
            bundle.lifecycle.complete_handoff_and_validate(
                handoff_id=h_re.handoff_id,
                tenant_id=t1,
                owner_id=u1,
                workspace_id=ws1,
                provider=tf_provider,
                expected_account_id="987654321",
                purpose="chat",
            )
        )
    assert exc_re.value.code == XErrorCode.NEEDS_REAUTH
    preserved = bundle.lifecycle.get_ui_status(t1, u1, "twifork", workspace_id=ws1)
    assert preserved.state == XConnectionState.CONNECTED_READ_ONLY
    assert preserved.connected_account_id == "987654321"

    # 3b. Same mismatched re-login completed on a freshly restarted worker MUST also preserve healthy connection!
    s_re2 = bundle.browser_handoff_bridge.provision_handoff_browser_session(
        tenant_id=t1, owner_id=u1, workspace_id=ws1, provider_id="twifork", purpose="chat"
    )
    h_re2 = bundle.lifecycle.begin_handoff(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        browser_session_id=s_re2,
        written_permission_attested=True,
        user_consent_attested=True,
        expected_account_id="987654321",
        purpose="chat",
    )
    _store_encrypted_browser_storage_state(
        pg_db,
        keyring=storage_keyring,
        tenant_id=t1,
        owner_id=u1,
        browser_session_id=s_re2,
        auth_token="6" * 40,
        ct0="7" * 32,
    )
    bundle_worker2 = build_x_connector_bundle(
        profile="test",
        db=api_db,
        crypto=vault,
        egress_policy=policy,
        egress_proxy_url="http://127.0.0.1:18080",
        browser_handoff_bridge=PostgresBrowserHandoffBridge(db=api_db, storage_keyring=storage_keyring),
    )
    with pytest.raises(XProviderError) as exc_re2:
        asyncio.run(
            bundle_worker2.lifecycle.complete_handoff_and_validate(
                handoff_id=h_re2.handoff_id,
                tenant_id=t1,
                owner_id=u1,
                workspace_id=ws1,
                provider=bundle_worker2.registry.get("twifork"),
                expected_account_id="987654321",
                purpose="chat",
            )
        )
    assert exc_re2.value.code == XErrorCode.NEEDS_REAUTH
    preserved_w2 = bundle_worker2.lifecycle.get_ui_status(t1, u1, "twifork", workspace_id=ws1)
    assert preserved_w2.state == XConnectionState.CONNECTED_READ_ONLY
    assert preserved_w2.read_enabled is True

    # 4. CancelledError during verify_session revokes pending credential & handoff
    s_can = bundle.browser_handoff_bridge.provision_handoff_browser_session(
        tenant_id=t1, owner_id=u1, workspace_id=ws1, provider_id="twifork", purpose="chat"
    )
    h_can = bundle.lifecycle.begin_handoff(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        browser_session_id=s_can,
        written_permission_attested=True,
        user_consent_attested=True,
        purpose="chat",
    )
    _store_encrypted_browser_storage_state(
        pg_db,
        keyring=storage_keyring,
        tenant_id=t1,
        owner_id=u1,
        browser_session_id=s_can,
        auth_token="7" * 40,
        ct0="8" * 32,
    )

    async def _cancel_verify(_ctx: Any) -> Any:
        raise asyncio.CancelledError()

    monkeypatch.setattr(tf_provider, "verify_session", _cancel_verify)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            bundle.lifecycle.complete_handoff_and_validate(
                handoff_id=h_can.handoff_id,
                tenant_id=t1,
                owner_id=u1,
                workspace_id=ws1,
                provider=tf_provider,
                purpose="chat",
            )
        )
    with pg_db.tx(tenant=t1) as c:
        can_row = c.execute(
            "SELECT status, enabled FROM agent.connector_connections"
            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND provider_id=%s",
            (t1, u1, ws1, PostgresBrowserHandoffBridge._binding_provider_key(h_can.handoff_id)),
        ).fetchone()
        pending_active = c.execute(
            "SELECT COUNT(*) AS n FROM agent.connector_credential_refs"
            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
            " AND state='ACTIVE' AND 'pending_verify' = ANY(granted_scopes)",
            (t1, u1, ws1),
        ).fetchone()
    assert can_row is not None and can_row["status"] == "revoked" and can_row["enabled"] is False
    assert pending_active is not None and int(pending_active["n"]) == 0


@pytest.fixture(autouse=True)
def _set_dev_profile_for_local_sentinel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow LocalSentinel admission in local/CI PG integration tests without prod attestation."""
    if not os.environ.get("AIAGENT_PROFILE"):
        monkeypatch.setenv("AIAGENT_PROFILE", "development")
