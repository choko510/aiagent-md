"""R17-06 Strengthened Product E2E Suite on Real PostgreSQL + Real Sentinel.

Verifies all R17-06 product entry points with ONLY the external X HTTP boundary
replaced by controlled fixtures:
1. TwiFork Chat search via ConnectorToolExecutor + real PG RunFence + real Sentinel
2. Cross-process Provider config toggle via API (Admin 200 / Member 403 / Stale 409)
   reflected immediately in a separate IntelligenceToolExecutor running twscrape Deep Research
3. Official X API authenticated read via real PG Credential Broker + real Sentinel permit
4. Browser Handoff start WITHOUT browser_session_id (auto-provisions agent.browser_sessions),
   rejects raw cookie payload (422), and aborts cleanly via API
5. Credential revocation stops subsequent outbound calls with 0 external sends
6. Live RunFence lease_epoch update rejects outbound send and result commit
7. Stopped monitor subscription produces 0 new tasks
8. Controlled write Approval -> Effect Ledger -> UNKNOWN prevents duplicate send
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote_plus, urlsplit, urlunsplit

import httpx
import pytest
from aiagent_api.x_connector_routes import register_x_connector_routes
from aiagent_connectors.credentials import CredentialVaultCrypto, SecretMaterial
from aiagent_connectors.dispatcher import HttpTransportResponse
from aiagent_connectors.x_v2.composition import build_x_connector_bundle
from aiagent_connectors.x_v2.contracts import (
    XErrorCode,
    XExecutionContext,
    XProviderError,
)
from aiagent_connectors.x_v2.sentinel_transport import encode_x_runtime_binding
from aiagent_connectors.x_v2.write_controller import (
    XWriteAction,
    XWritePolicyConfig,
    XWriteRequest,
)
from aiagent_core import migrate
from aiagent_core.commands import Scope
from aiagent_core.db import Database as DB
from aiagent_core.db import connect
from aiagent_event_ingestion.x_v2_monitor import XAutonomousMonitorService
from aiagent_gateways.connector_executor import ConnectorToolExecutor
from aiagent_gateways.executors import ExecutorFailed
from aiagent_gateways.intelligence_executor import IntelligenceToolExecutor
from aiagent_intelligence.store import InMemoryIntelligenceStore
from aiagent_sentinel.authority import DestinationPolicy as Destination
from aiagent_sentinel.authority import EgressConfig
from aiagent_sentinel.authority import Sentinel as Authority
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

DATABASE_URL = os.environ.get("AIAGENT_TEST_PG_URL") or os.environ.get("DATABASE_URL") or ""
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="DATABASE_URL not set; skipping real PG15 R17-06 E2E suite")


def _with_db(dsn: str, db_name: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, f"/{db_name}", parts.query, parts.fragment))


@pytest.fixture
def _migrated_dsn() -> Any:
    created_name: str | None = None
    target_dsn = DATABASE_URL
    try:
        candidate = f"x_v2_r17_e2e_{secrets.token_hex(4)}"
        with connect(DATABASE_URL) as c:
            c.execute(f'CREATE DATABASE "{candidate}"')
        created_name = candidate
        target_dsn = _with_db(DATABASE_URL, candidate)
    except Exception:
        created_name = None
        target_dsn = DATABASE_URL
    migrate.up(target_dsn)
    try:
        yield target_dsn
    finally:
        if created_name is not None:
            try:
                with connect(DATABASE_URL) as c:
                    c.execute(f'DROP DATABASE IF EXISTS "{created_name}" WITH (FORCE)')
            except Exception:
                pass


def _new_uuid7() -> str:
    from aiagent_domain.ids import uuid7

    return str(uuid7())


def _make_vault() -> CredentialVaultCrypto:
    return CredentialVaultCrypto(keys={"v1": secrets.token_bytes(32)}, active_key_id="v1")


def _sentinel_dsn(base_dsn: str) -> str:
    if "://" not in base_dsn:
        return base_dsn
    scheme, rest = base_dsn.split("://", 1)
    if "@" in rest:
        _, host_part = rest.split("@", 1)
    else:
        host_part = rest
    return f"{scheme}://aiagent_sentinel:aiagent_sentinel_dev@{host_part}"


def _make_sentinel_authority(db: DB) -> Authority:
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


def _seed_tenant_users_and_run(db: DB) -> dict[str, str]:
    tenant_id = _new_uuid7()
    admin_id = _new_uuid7()
    user_id = _new_uuid7()
    admin_ws = _new_uuid7()
    user_ws = _new_uuid7()
    task_id = _new_uuid7()
    run_id = _new_uuid7()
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
            "INSERT INTO agent.workspaces(tenant_id, id, owner_user_id) VALUES (%s, %s, %s)",
            (tenant_id, admin_ws, admin_id),
        )
        c.execute(
            "INSERT INTO agent.workspaces(tenant_id, id, owner_user_id) VALUES (%s, %s, %s)",
            (tenant_id, user_ws, user_id),
        )
        c.execute(
            "INSERT INTO agent.tasks(tenant_id, id, owner_user_id, workspace_id, profile_code, status_code)"
            " VALUES (%s, %s, %s, %s, 'default', 'RUNNING')",
            (tenant_id, task_id, user_id, user_ws),
        )
        c.execute(
            "INSERT INTO agent.task_goal_revisions(tenant_id, task_id, revision, goal_text, goal_sha256, created_by_user_id)"
            " VALUES (%s, %s, 1, 'Run X research', %s, %s)",
            (tenant_id, task_id, "b" * 64, user_id),
        )
        c.execute(
            "INSERT INTO agent.runs(tenant_id, id, task_id, attempt_no, input_goal_revision, lease_epoch,"
            " lease_owner_ref, lease_expires_at, restore_incarnation, status_code)"
            " VALUES (%s, %s, %s, 1, 1, 1, 'worker-r17', clock_timestamp() + interval '10 minutes',"
            " (SELECT restore_incarnation FROM agent.schema_control WHERE singleton), 'RUNNING')",
            (tenant_id, run_id, task_id),
        )
        c.execute(
            "UPDATE agent.tasks SET active_run_id=%s WHERE tenant_id=%s AND id=%s",
            (run_id, tenant_id, task_id),
        )
    return {
        "tenant_id": tenant_id,
        "admin_id": admin_id,
        "user_id": user_id,
        "admin_ws": admin_ws,
        "user_ws": user_ws,
        "task_id": task_id,
        "run_id": run_id,
    }


def _make_sentinel_permit_issuer(sentinel: Authority) -> Any:
    def _issue(
        tenant_id: str,
        method: str,
        host: str,
        path: str,
        permit_ctx: Any = None,
        body_sha256: str | None = None,
    ) -> str:
        assert permit_ctx is not None, "R17 requires explicit SentinelPermitContext"
        empty_sha = hashlib.sha256(b"").hexdigest()
        return sentinel.authorize_connector_control(
            tenant_id=tenant_id,
            owner_user_id=permit_ctx.owner_id,
            workspace_id=permit_ctx.workspace_id,
            provider_id=permit_ctx.provider_id,
            operation="x_connector_runtime",
            scheme="https",
            host=host,
            port=443,
            method=method,
            target_path=path,
            body_sha256=body_sha256 or permit_ctx.approved_payload_sha256 or empty_sha,
            x_runtime_binding=encode_x_runtime_binding(permit_ctx),
        )

    return _issue


class _SentinelVerifyingOfficialTransport:
    """External X API boundary fixture that verifies every Sentinel permit via real Authority."""

    def __init__(self, sentinel: Authority, calls: list[dict[str, Any]]) -> None:
        self._sentinel = sentinel
        self._calls = calls

    async def send(
        self,
        *,
        method: str,
        target_url: str,
        host_header: str,
        headers: dict[str, str],
        body: bytes | None,
        permit: str,
        timeout_s: float,
        max_response_bytes: int,
        expected_origin: str,
        allow_insecure_for_tests: bool = False,
    ) -> HttpTransportResponse:
        from urllib.parse import urlsplit

        parts = urlsplit(target_url)
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        body_sha = hashlib.sha256(body or b"").hexdigest()
        # Real Sentinel permit verification & single-use nonce burn in PostgreSQL!
        self._sentinel.verify_connector_control(
            token=permit,
            scheme="https",
            host=parts.hostname or host_header,
            port=443,
            method=method,
            target_path=path,
            body_sha256=body_sha,
        )
        self._calls.append({"method": method, "url": target_url, "auth": headers.get("Authorization")})
        return HttpTransportResponse(
            status=200,
            headers=(("content-type", "application/json"),),
            body=json.dumps(
                {
                    "data": [
                        {
                            "id": "1900000000000007701",
                            "text": "Official X API v2 R17 verified post",
                            "author_id": "888888",
                            "created_at": "2026-12-10T04:00:00Z",
                            "public_metrics": {
                                "like_count": 15,
                                "retweet_count": 3,
                                "reply_count": 1,
                                "quote_count": 0,
                            },
                        }
                    ],
                    "meta": {"result_count": 1},
                }
            ).encode("utf-8"),
        )


def _make_verifying_unofficial_client_factory(
    sentinel: Authority,
    permit_issuer: Any,
    calls: list[dict[str, Any]],
    *,
    provider_label: str,
) -> Any:
    """Fake TwiFork external client that runs pre_send_validator and verifies real Sentinel permit."""

    def _build_client(
        ctx: Any,
        cookies: dict[str, str],
        *,
        pre_send_validator: Any = None,
        permit_ctx: Any = None,
    ) -> Any:
        assert "auth_token" in cookies and "ct0" in cookies

        class _FakeHttp:
            async def aclose(self) -> None:
                return None

        class _FakeClient:
            http = _FakeHttp()

            async def search_tweet(self, query: str, product: str = "Latest", count: int = 20, **_kw: Any) -> list[Any]:
                path = f"/i/api/graphql/SearchTimeline?q={quote_plus(query)}"
                req = httpx.Request("GET", f"https://x.com{path}")
                if pre_send_validator is not None:
                    pre_send_validator(req)
                permit = permit_issuer(ctx.tenant_id, "GET", "x.com", path, permit_ctx)
                sentinel.verify_connector_control(
                    token=permit,
                    scheme="https",
                    host="x.com",
                    port=443,
                    method="GET",
                    target_path=path,
                )
                calls.append({"provider": provider_label, "query": query})

                class _Tweet:
                    id = f"1900000000000009{len(calls)}"
                    text = f"[{provider_label}] verified post for {query}"
                    created_at = "2026-12-10T04:00:00Z"
                    favorite_count = 11
                    retweet_count = 2
                    reply_count = 1
                    quote_count = 0

                    class user:
                        id = "42001"
                        screen_name = f"{provider_label}_author"
                        name = f"{provider_label} Author"

                return [_Tweet()]

        return _FakeClient()

    return _build_client


def test_r17_06_full_product_e2e_on_real_postgres_and_sentinel(
    monkeypatch: pytest.MonkeyPatch,
    _migrated_dsn: str,
) -> None:
    """R17-06: End-to-end verification across all 3 providers, cross-process API toggle, handoff, revocation, RunFence, monitor stop, and write UNKNOWN."""
    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.setenv("AIAGENT_CONNECTORS_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_INTELLIGENCE_ENABLED", "1")
    db = DB(_migrated_dsn)
    sentinel = _make_sentinel_authority(db)
    try:
        _run_r17_06_e2e(monkeypatch, db, sentinel)
    finally:
        db.close()


def _run_r17_06_e2e(monkeypatch: pytest.MonkeyPatch, db: DB, sentinel: Authority) -> None:
    seed = _seed_tenant_users_and_run(db)
    tenant_id = seed["tenant_id"]
    admin_id = seed["admin_id"]
    user_id = seed["user_id"]
    admin_ws = seed["admin_ws"]
    user_ws = seed["user_ws"]
    task_id = seed["task_id"]
    run_id = seed["run_id"]

    vault = _make_vault()
    permit_issuer = _make_sentinel_permit_issuer(sentinel)
    official_calls: list[dict[str, Any]] = []
    twifork_calls: list[dict[str, Any]] = []
    twscrape_calls: list[dict[str, Any]] = []

    # Process A: API + Tool Gateway bundle
    bundle_api = build_x_connector_bundle(
        db=db,
        profile="test",
        crypto=vault,
        egress_proxy_url="http://127.0.0.1:8080",
        permit_issuer=permit_issuer,
        connector_transport=_SentinelVerifyingOfficialTransport(sentinel, official_calls),
    )
    # Process B: Separate Intelligence Executor bundle sharing ONLY PostgreSQL
    bundle_intel = build_x_connector_bundle(
        db=db,
        profile="test",
        crypto=vault,
        egress_proxy_url="http://127.0.0.1:8080",
        permit_issuer=permit_issuer,
        connector_transport=_SentinelVerifyingOfficialTransport(sentinel, official_calls),
    )

    # Wire controlled external X boundary fixtures on TwiFork (Process A) and twscrape (Process B)
    twifork_adapter = bundle_api.registry.get("twifork")
    twscrape_adapter_b = bundle_intel.registry.get("twscrape")
    assert twifork_adapter is not None and twscrape_adapter_b is not None
    monkeypatch.setattr(
        twifork_adapter,
        "_build_client",
        _make_verifying_unofficial_client_factory(sentinel, permit_issuer, twifork_calls, provider_label="twifork"),
    )

    def _twscrape_api_factory(pool: Any) -> Any:
        acct = pool.account
        client = acct.make_client()

        class _FakeTwscrapeApi:
            async def search(self, query: str, limit: int = 20, **_kw: Any) -> Any:
                # Invoke real Sentinel permit issuance + verification via the pool's Sentinel transport
                permit = permit_issuer(
                    tenant_id,
                    "GET",
                    "x.com",
                    f"/i/api/graphql/SearchTimeline?q={quote_plus(query)}",
                    client._client._transport._permit_ctx,
                )
                sentinel.verify_connector_control(
                    token=permit,
                    scheme="https",
                    host="x.com",
                    port=443,
                    method="GET",
                    target_path=f"/i/api/graphql/SearchTimeline?q={quote_plus(query)}",
                )
                twscrape_calls.append({"provider": "twscrape", "query": query})

                class _User:
                    id = 55001
                    username = "twscrape_researcher"
                    displayname = "Twscrape Researcher"

                class _Tweet:
                    id = 1900000000000009901
                    rawContent = f"[twscrape] deep research post for {query}"
                    date = datetime(2026, 12, 10, 4, 0, 0, tzinfo=UTC)
                    user = _User()
                    likeCount = 21
                    retweetCount = 4
                    replyCount = 2
                    quoteCount = 1
                    viewCount = 120
                    bookmarkCount = 3
                    lang = "en"
                    inReplyToTweetId = None
                    quotedTweet = None
                    retweetedTweet = None
                    media = None
                    url = "https://x.com/twscrape_researcher/status/1900000000000009901"

                yield _Tweet()

        return _FakeTwscrapeApi()

    monkeypatch.setattr(twscrape_adapter_b, "_api_factory", _twscrape_api_factory)

    # Issue durable permissions for twifork + twscrape (with workspace_id)
    perm_tf = bundle_api.permission_authority.issue_permission(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=user_ws,
        provider_id="twifork",
        purpose="*",
        read_allowed=True,
        write_allowed=False,
        reviewed_by=admin_id,
        expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
        evidence_ref="r17-e2e-tf-001",
    )
    bundle_api.permission_authority.issue_permission(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=user_ws,
        provider_id="twscrape",
        purpose="*",
        read_allowed=True,
        write_allowed=False,
        reviewed_by=admin_id,
        expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
        evidence_ref="r17-e2e-ts-001",
    )
    bundle_api.permission_authority.issue_permission(
        tenant_id=tenant_id,
        owner_id=admin_id,
        workspace_id=admin_ws,
        provider_id="twscrape",
        purpose="*",
        read_allowed=True,
        write_allowed=False,
        reviewed_by=admin_id,
        expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
        evidence_ref="r17-e2e-ts-admin-001",
    )

    # Seed real encrypted credentials in PostgreSQL (Session for twifork/twscrape, OAuth2 for official_x_api)
    pg_store = bundle_api.credential_broker
    sess_ref, _ = pg_store.store_session_credential(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=user_ws,
        provider_id="twifork",
        material=SecretMaterial(
            credential_type="session_ref",
            _cookies={"auth_token": "tok_e2e_tf", "ct0": "ct0_e2e_tf"},
        ),
        connected_account_id="90001001",
        connected_username="r17_e2e_user",
    )
    oauth_ref, _ = pg_store.store_oauth_credential(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=user_ws,
        material=SecretMaterial(
            credential_type="oauth2",
            _access_token="oauth_e2e_bearer_real",  # noqa: S106
        ),
        granted_scopes=("tweet.read", "users.read"),
    )
    assert sess_ref.secret_version == 1
    assert oauth_ref.secret_version == 1

    # ── 1. TwiFork Chat Search via ConnectorToolExecutor + Real PG RunFence + Real Sentinel ──
    executor = ConnectorToolExecutor(db=db, x_tool_dispatcher=bundle_api.tool_dispatcher)
    executor.context["eff-r17-twifork"] = {
        "tenant_id": tenant_id,
        "owner_user_id": user_id,
        "workspace_id": user_ws,
        "task_id": task_id,
        "run_id": run_id,
        "lease_epoch": 1,
        "goal_revision": 1,
        "worker_ref": "worker-r17",
        "restore_incarnation": 1,
        "credential_ref": sess_ref.credential_ref,
    }
    twifork_res = asyncio.run(
        executor.execute(
            "eff-r17-twifork",
            {
                "providerId": "x_v2",
                "operationId": "x.search",
                "arguments": {
                    "query": "aiagent-r17",
                    "max_posts": 5,
                    "preferred_provider": "twifork",
                    "credential_ref": sess_ref.credential_ref,
                    "user_consent_attested": True,
                },
                "credentialRef": sess_ref.credential_ref,
            },
            permit=None,
        )
    )
    assert twifork_res["operation_id"] == "x.search"
    assert len(twifork_calls) == 1

    # ── 2. Cross-Process API Provider Config Toggle -> Separate Process twscrape Deep Research ──
    app = FastAPI()

    def _scope_dep(x_role: str = Header(default="member")) -> Scope:
        if x_role == "admin":
            return Scope(tenant_id=tenant_id, user_id=admin_id, workspace_id=admin_ws)
        if x_role == "member":
            return Scope(tenant_id=tenant_id, user_id=user_id, workspace_id=user_ws)
        raise HTTPException(status_code=401, detail="unauthorized")

    register_x_connector_routes(
        app,
        scope_dep=_scope_dep,
        registry=bundle_api.registry,
        lifecycle=bundle_api.lifecycle,
        permission_authority=bundle_api.permission_authority,
        monitor_service=bundle_api.monitor_service,
        get_db=lambda: db,
    )
    client = TestClient(app)

    # Non-admin toggle -> 403
    r_denied = client.post(
        "/v1/connectors/x/providers/twscrape/toggle",
        headers={"x-role": "member"},
        json={"enabled": True},
    )
    assert r_denied.status_code == 403

    # Admin enables twscrape in Process A -> persisted in PostgreSQL
    r_enable = client.post(
        "/v1/connectors/x/providers/twscrape/toggle",
        headers={"x-role": "admin"},
        json={"enabled": True},
    )
    assert r_enable.status_code == 200
    assert r_enable.json()["enabled"] is True

    # Optimistic concurrency conflict with stale version -> 409
    r_conflict = client.post(
        "/v1/connectors/x/providers/twscrape/toggle",
        headers={"x-role": "admin"},
        json={"enabled": False, "expected_version": 0},
    )
    assert r_conflict.status_code == 409

    # Process B (separate IntelligenceToolExecutor) sees twscrape enabled immediately from PostgreSQL!
    assert bundle_intel.registry.is_enabled(tenant_id, "twscrape") is True
    intel_exec = IntelligenceToolExecutor(
        db=db,
        store=InMemoryIntelligenceStore(),
        x_router=bundle_intel.router,
    )
    intel_exec.context["eff-r17-intel"] = {
        "tenant_id": tenant_id,
        "owner_user_id": user_id,
        "workspace_id": user_ws,
        "task_id": task_id,
        "run_id": run_id,
        "lease_epoch": 1,
        "goal_revision": 1,
        "worker_ref": "worker-r17",
        "restore_incarnation": 1,
        "credential_ref": sess_ref.credential_ref,
    }
    dr_res = asyncio.run(
        intel_exec.execute(
            "eff-r17-intel",
            {
                "action": "x_deep_research",
                "xQuery": "aiagent-deep-r17",
                "xProvider": "twscrape",
                "credentialRef": sess_ref.credential_ref,
                "userConsentAttested": True,
            },
            permit=None,
        )
    )
    assert dr_res["action"] == "x_deep_research"
    assert "twscrape" in dr_res["result"]["providers_used"]
    assert len(twscrape_calls) >= 1

    # ── 3. Official X API Authenticated Read via Real PG Credential Broker + Real Sentinel ──
    executor.context["eff-r17-official"] = {
        "tenant_id": tenant_id,
        "owner_user_id": user_id,
        "workspace_id": user_ws,
        "task_id": task_id,
        "run_id": run_id,
        "lease_epoch": 1,
        "goal_revision": 1,
        "worker_ref": "worker-r17",
        "restore_incarnation": 1,
        "credential_ref": oauth_ref.credential_ref,
    }
    official_res = asyncio.run(
        executor.execute(
            "eff-r17-official",
            {
                "providerId": "x_v2",
                "operationId": "x.search",
                "arguments": {
                    "query": "official-r17",
                    "max_posts": 5,
                    "preferred_provider": "official_x_api",
                    "credential_ref": oauth_ref.credential_ref,
                },
                "credentialRef": oauth_ref.credential_ref,
            },
            permit=None,
        )
    )
    assert official_res["operation_id"] == "x.search"
    assert len(official_calls) == 1
    assert official_calls[0]["auth"] == "Bearer oauth_e2e_bearer_real"

    # ── 4. Browser Handoff Start WITHOUT browser_session_id -> Auto-Provisions -> Rejects Raw Cookie -> Abort ──
    r_start = client.post(
        "/v1/connectors/x/handoff/start",
        headers={"x-role": "admin"},
        json={"provider_id": "twscrape", "user_consent_attested": True},
    )
    assert r_start.status_code == 200, r_start.text
    start_body = r_start.json()
    handoff_id = start_body["handoff_id"]
    auto_bsid = start_body["browser_session_id"]
    assert auto_bsid
    # Raw cookie submission MUST be rejected (422 extra=forbid)
    r_raw = client.post(
        "/v1/connectors/x/handoff/complete",
        headers={"x-role": "admin"},
        json={"handoff_id": handoff_id, "cookies": {"auth_token": "steal"}},
    )
    assert r_raw.status_code == 422
    # Abort cleanly
    r_abort = client.post(
        "/v1/connectors/x/handoff/abort",
        headers={"x-role": "admin"},
        params={"handoff_id": handoff_id},
    )
    assert r_abort.status_code == 200
    assert r_abort.json()["aborted"] is True

    # ── 5. Credential Revocation -> Immediate Stop (0 Outbound Sends) ──
    pg_store.revoke_session_credential(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=user_ws,
        provider_id="official_x_api",
        credential_ref=oauth_ref.credential_ref,
    )
    before_rev = len(official_calls)
    with pytest.raises((XProviderError, ExecutorFailed)):
        asyncio.run(
            executor.execute(
                "eff-r17-official",
                {
                    "providerId": "x_v2",
                    "operationId": "x.search",
                    "arguments": {
                        "query": "after-revoke",
                        "max_posts": 5,
                        "preferred_provider": "official_x_api",
                        "credential_ref": oauth_ref.credential_ref,
                    },
                    "credentialRef": oauth_ref.credential_ref,
                },
                permit=None,
            )
        )
    assert len(official_calls) == before_rev

    # ── 6. Live RunFence Lease Epoch Update Rejects Send AND Result Commit ──
    with db.tx() as c:
        c.execute(
            "UPDATE agent.runs SET lease_epoch=2 WHERE tenant_id=%s AND id=%s",
            (tenant_id, run_id),
        )
    before_fence = len(twifork_calls)
    stale_ctx = XExecutionContext(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=user_ws,
        task_id=task_id,
        run_id=run_id,
        run_lease_epoch=1,
        expected_lease_epoch=1,
        expected_goal_revision=1,
        purpose="chat",
        provider_id="twifork",
        credential_ref=sess_ref.credential_ref,
        permission_id=perm_tf.permission_id,
        permission_revision=perm_tf.policy_revision,
        user_consent_attested=True,
    )
    with pytest.raises((XProviderError, ExecutorFailed)):
        asyncio.run(
            executor.execute(
                "eff-r17-twifork",
                {
                    "providerId": "x_v2",
                    "operationId": "x.search",
                    "arguments": {
                        "query": "stale-epoch",
                        "max_posts": 5,
                        "preferred_provider": "twifork",
                        "credential_ref": sess_ref.credential_ref,
                        "user_consent_attested": True,
                    },
                    "credentialRef": sess_ref.credential_ref,
                },
                permit=None,
            )
        )
    assert len(twifork_calls) == before_fence
    # Direct commit-time check also fails closed
    assert bundle_api.run_fence_authority is not None
    with pytest.raises(XProviderError) as fence_exc:
        bundle_api.run_fence_authority.verify(stale_ctx)
    assert fence_exc.value.code == XErrorCode.STALE_RUN_FENCE

    # ── 7. Stopped Monitor Subscription Produces 0 New Tasks & 0 Outbound Polls ──
    spawned_tasks: list[dict[str, Any]] = []
    from aiagent_event_ingestion.x_v2_pg_store import PostgresXMonitorStore

    mon_svc = XAutonomousMonitorService(
        router=bundle_api.router,
        store=PostgresXMonitorStore(db, tenant_id=tenant_id),
        task_dispatcher=lambda payload: spawned_tasks.append(payload) or f"task-{len(spawned_tasks)}",
    )
    sub = mon_svc.start_subscription(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=user_ws,
        monitor_kind="keyword_watch",
        transport="x_twifork_poll",
        query="r17-watch",
        purpose="monitoring",
        interval_s=60.0,
    )
    mon_svc.stop_subscription(sub.subscription_id, reason="user_stopped_r17")
    before_mon = len(twifork_calls)
    poll_outcome = asyncio.run(
        mon_svc.poll_once(
            sub.subscription_id,
            worker_id="worker-r17-e2e",
            ctx=XExecutionContext(
                tenant_id=tenant_id,
                owner_id=user_id,
                workspace_id=user_ws,
                subscription_id=sub.subscription_id,
                purpose="monitoring",
                provider_id="twifork",
                credential_ref=sess_ref.credential_ref,
                permission_id=perm_tf.permission_id,
                permission_revision=perm_tf.policy_revision,
                user_consent_attested=True,
            ),
        )
    )
    assert poll_outcome.polled is False
    assert len(poll_outcome.tasks_dispatched) == 0
    assert len(spawned_tasks) == 0
    assert len(twifork_calls) == before_mon

    # ── 8. Controlled Write Approval -> Effect Ledger -> UNKNOWN Prevents Duplicate Send ──
    from aiagent_connectors.x_v2.write_controller import XControlledWriteController, XWriteApproval

    # Default bundle write controller is fail-closed (writes_enabled=False)
    assert bundle_api.write_controller.policy.writes_enabled is False

    # Explicit owner-approved write policy with real PG RunFence checker
    wctrl = XControlledWriteController(
        policy=XWritePolicyConfig(
            writes_enabled=True,
            owner_approved_operations=frozenset({XWriteAction.CREATE_POST}),
        ),
        ledger=bundle_api.write_controller.ledger,
    )
    wctx = XExecutionContext(
        tenant_id=tenant_id,
        owner_id=user_id,
        workspace_id=user_ws,
        principal_kind="user_run",
        task_id=task_id,
        run_id=run_id,
        run_lease_epoch=2,  # matches updated DB lease_epoch=2
        expected_lease_epoch=2,
        goal_revision=1,
        worker_ref="worker-r17",
        written_permission_attested=True,
        user_consent_attested=True,
        read_scope_granted=True,
        write_scope_granted=True,
        run_fence_checker=bundle_api.run_fence_authority.as_checker(),
    )
    wreq = XWriteRequest(
        action=XWriteAction.CREATE_POST,
        provider_id="twifork",
        text="R17 idempotent write test",
        idempotency_key="r17-idem-write-001",
    )
    preview = wctrl.prepare_preview(wreq, wctx)
    now_dt = datetime.now(UTC)
    approval = XWriteApproval(
        approval_id=str(uuid.uuid4()),
        tenant_id=tenant_id,
        owner_id=user_id,
        approved_by=user_id,
        payload_hash=preview.payload_hash,
        approved_at=now_dt.isoformat(),
        expires_at=(now_dt + timedelta(minutes=5)).isoformat(),
        run_lease_epoch=2,
    )
    send_attempts = 0

    async def _flaky_transport(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal send_attempts
        send_attempts += 1
        raise TimeoutError("simulated network timeout after wire send")

    with pytest.raises(XProviderError) as unk_exc:
        asyncio.run(wctrl.execute_approved_write(wreq, approval, wctx, executor=_flaky_transport))
    assert unk_exc.value.code == XErrorCode.UNKNOWN_EFFECT
    assert send_attempts == 1, f"exc={unk_exc.value.message}"
    entry = wctrl.ledger.get(tenant_id, "r17-idem-write-001")
    assert entry is not None and entry.state == "UNKNOWN"

    # Retrying the same idempotency_key MUST NOT execute transport_fn a second time!
    with pytest.raises(XProviderError) as retry_exc:
        asyncio.run(wctrl.execute_approved_write(wreq, approval, wctx, executor=_flaky_transport))
    assert retry_exc.value.code == XErrorCode.UNKNOWN_EFFECT
    assert send_attempts == 1
