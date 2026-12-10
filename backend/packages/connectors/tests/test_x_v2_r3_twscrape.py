"""R3 unit tests: Hardened twscrape 0.21.1 production adapter (TwscrapeProvider)."""

from __future__ import annotations

import asyncio
import os
import tempfile
import threading
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import twscrape.models as tws_models
import twscrape.telemetry as tws_telemetry
import twscrape.xclid as tws_xclid
from aiagent_connectors.x_v2.contracts import (
    WRITE_CAPABILITIES,
    XCapability,
    XConnectionState,
    XErrorCode,
    XExecutionContext,
    XProviderError,
    XQueryBudget,
    XResearchQuery,
)
from aiagent_connectors.x_v2.port import XProviderPort
from aiagent_connectors.x_v2.sentinel_transport import SentinelEgressPolicy, SentinelHttpxTransport
from aiagent_connectors.x_v2.twscrape_adapter import (
    InMemorySingleAccountPool,
    SentinelBoundAccount,
    SentinelTwscrapeHttpClient,
    SingleAccountPoolExhausted,
    TwscrapeCredentials,
    TwscrapeProvider,
    _PageBudgetTracker,
    _scoped_xclid_client,
    harden_twscrape_runtime,
    make_synthetic_username,
    map_twscrape_exception,
)
from aiagent_core.logging import redact as redact_core_secrets
from twscrape.http import ConnectError, HttpStatusError, NetworkError, Response
from twscrape.models import (
    Media,
    MediaAnimated,
    MediaPhoto,
    MediaVideo,
    MediaVideoVariant,
    ParseError,
    Trend,
    TrendMetadata,
    TrendUrl,
    Tweet,
    User,
    UserParseError,
    UserRef,
)
from twscrape.queue_client import AbortReqError, GqlFeaturesOutdatedError, QueueClient, XClIdGenStore
from twscrape.xclid import XClIdGen, XClIdParseError

_COOKIE_SENTINEL = "_"
BIG_POST_ID = "1900000000000000123"  # > 2^53 (9007199254740992)
BIG_USER_ID = "9007199254740997"  # 2^53 + 5
BIG_CONV_ID = "1900000000000000100"
BIG_REPLY_ID = "1900000000000000050"
BIG_QUOTE_ID = "1900000000000000060"
BIG_RETWEET_ID = "1900000000000000070"


def _make_ctx(
    *,
    tenant_id: str = "tenant_a",
    owner_id: str = "owner_1",
    cancel_event: threading.Event | None = None,
    run_lease_epoch: int | None = None,
    expected_lease_epoch: int | None = None,
) -> XExecutionContext:
    return XExecutionContext(
        tenant_id=tenant_id,
        owner_id=owner_id,
        written_permission_attested=True,
        user_consent_attested=True,
        read_scope_granted=True,
        cancel_event=cancel_event,
        run_lease_epoch=run_lease_epoch,
        expected_lease_epoch=expected_lease_epoch,
    )


def _make_user(
    *,
    uid: str = BIG_USER_ID,
    username: str = "alice_dev",
    displayname: str = "Alice Dev",
) -> User:
    return User(
        id=int(uid),
        id_str=uid,
        url=f"https://x.com/{username}",
        username=username,
        displayname=displayname,
        rawDescription="Building reliable systems",
        created=datetime(2020, 1, 15, 12, 0, 0, tzinfo=UTC),
        followersCount=1200,
        friendsCount=300,
        statusesCount=450,
        favouritesCount=900,
        listedCount=12,
        mediaCount=25,
        location="Tokyo",
        profileImageUrl="https://pbs.twimg.com/profile_images/1/pic.jpg",
        protected=False,
        verified=True,
    )


def _make_tweet(
    *,
    tid: str = BIG_POST_ID,
    uid: str = BIG_USER_ID,
    text: str | None = "Hello from twscrape!",
    dt: datetime | None = datetime(2026, 12, 10, 1, 30, 0, tzinfo=UTC),
    view_count: int | None = None,
    like_count: int | None = 42,
    reply_count: int | None = 3,
    retweet_count: int | None = 5,
    quote_count: int | None = 1,
    bookmarked_count: int | None = 2,
    in_reply_to: str | None = None,
    quoted_id: str | None = None,
    retweeted_id: str | None = None,
    media: Media | None = None,
) -> Tweet:
    user = _make_user(uid=uid)
    tw = Tweet(
        id=int(tid),
        id_str=tid,
        url=f"https://x.com/{user.username}/status/{tid}",
        date=dt,  # type: ignore[arg-type]
        user=user,
        lang="en",
        rawContent=text,  # type: ignore[arg-type]
        replyCount=reply_count,  # type: ignore[arg-type]
        retweetCount=retweet_count,  # type: ignore[arg-type]
        likeCount=like_count,  # type: ignore[arg-type]
        quoteCount=quote_count,  # type: ignore[arg-type]
        bookmarkedCount=bookmarked_count,  # type: ignore[arg-type]
        conversationId=int(BIG_CONV_ID),
        conversationIdStr=BIG_CONV_ID,
        hashtags=[],
        cashtags=[],
        mentionedUsers=[],
        links=[],
        media=media or Media(),
        viewCount=view_count,
        inReplyToTweetId=int(in_reply_to) if in_reply_to else None,
        inReplyToTweetIdStr=in_reply_to,
        inReplyToUser=UserRef(id=999, id_str="999", username="bob", displayname="Bob") if in_reply_to else None,
        quotedTweetId=int(quoted_id) if quoted_id else None,
        quotedTweetIdStr=quoted_id,
        retweetedTweetId=int(retweeted_id) if retweeted_id else None,
        retweetedTweetIdStr=retweeted_id,
    )
    return tw


def _make_trend(
    name: str = "#Python", meta_desc: str | None = "12.5K posts", category: str | None = "Technology"
) -> Trend:
    url = TrendUrl(url=f"https://x.com/search?q={name}", urlType="ExternalUrl", urlEndpointOptions=[])
    return Trend(
        id=f"trend-{name}",
        rank=1,
        name=name,
        trend_url=url,
        trend_metadata=TrendMetadata(domain_context=category, meta_description=meta_desc, url=url),
    )


class _FakeTwscrapeAPI:
    """In-memory fake twscrape.API for deterministic capability & streaming tests."""

    def __init__(self, pool: InMemorySingleAccountPool) -> None:
        self.pool = pool
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.search_tweets: list[Tweet] = [_make_tweet()]
        self.single_tweet: Tweet | None = _make_tweet()
        self.single_user: User | None = _make_user()
        self.users_list: list[User] = [_make_user()]
        self.timeline_tweets: list[Tweet] = [_make_tweet()]
        self.reply_tweets: list[Tweet] = [_make_tweet(tid="1900000000000000201", in_reply_to=BIG_POST_ID)]
        self.trends_list: list[Trend] = [_make_trend("#Python", "12.5K posts"), _make_trend("#Rust", None, None)]
        self.bookmarks_list: list[Tweet] = [_make_tweet(tid="1900000000000000301")]
        self.list_tweets: list[Tweet] = [_make_tweet(tid="1900000000000000401")]
        self.community_tweets_list: list[Tweet] = [_make_tweet(tid="1900000000000000501")]
        self.raise_after_n: tuple[int, BaseException] | None = None
        self.populate_xclid_cache: bool = True

    def _touch_xclid(self) -> None:
        if self.populate_xclid_cache:
            XClIdGenStore.items[self.pool.account.username] = XClIdGen([1, 2, 3], "fakekey")

    async def _yield_items(self, items: list[Any]) -> AsyncIterator[Any]:
        self._touch_xclid()
        for idx, item in enumerate(items):
            if self.raise_after_n is not None and idx == self.raise_after_n[0]:
                raise self.raise_after_n[1]
            yield item

    async def search(self, q: str, limit: int = -1, kv: dict[str, Any] | None = None) -> AsyncIterator[Tweet]:
        self.calls.append(("search", (q,), {"limit": limit, "kv": kv}))
        async for t in self._yield_items(self.search_tweets):
            yield t

    async def tweet_details(self, twid: int, kv: dict[str, Any] | None = None) -> Tweet | None:
        self._touch_xclid()
        self.calls.append(("tweet_details", (twid,), {"kv": kv}))
        return self.single_tweet

    async def user_by_id(self, uid: int, kv: dict[str, Any] | None = None) -> User | None:
        self._touch_xclid()
        self.calls.append(("user_by_id", (uid,), {"kv": kv}))
        return self.single_user

    async def user_by_login(self, login: str, kv: dict[str, Any] | None = None) -> User | None:
        self._touch_xclid()
        self.calls.append(("user_by_login", (login,), {"kv": kv}))
        return self.single_user

    async def search_user(self, q: str, limit: int = -1, kv: dict[str, Any] | None = None) -> AsyncIterator[User]:
        self.calls.append(("search_user", (q,), {"limit": limit, "kv": kv}))
        async for u in self._yield_items(self.users_list):
            yield u

    async def user_tweets(self, uid: int, limit: int = -1, kv: dict[str, Any] | None = None) -> AsyncIterator[Tweet]:
        self.calls.append(("user_tweets", (uid,), {"limit": limit, "kv": kv}))
        async for t in self._yield_items(self.timeline_tweets):
            yield t

    async def user_tweets_and_replies(
        self, uid: int, limit: int = -1, kv: dict[str, Any] | None = None
    ) -> AsyncIterator[Tweet]:
        self.calls.append(("user_tweets_and_replies", (uid,), {"limit": limit, "kv": kv}))
        async for t in self._yield_items(self.timeline_tweets):
            yield t

    async def tweet_replies(self, twid: int, limit: int = -1, kv: dict[str, Any] | None = None) -> AsyncIterator[Tweet]:
        self.calls.append(("tweet_replies", (twid,), {"limit": limit, "kv": kv}))
        async for t in self._yield_items(self.reply_tweets):
            yield t

    async def trends(self, trend_id: str, limit: int = -1, kv: dict[str, Any] | None = None) -> AsyncIterator[Trend]:
        self.calls.append(("trends", (trend_id,), {"limit": limit, "kv": kv}))
        async for tr in self._yield_items(self.trends_list):
            yield tr

    async def bookmarks(self, limit: int = -1, kv: dict[str, Any] | None = None) -> AsyncIterator[Tweet]:
        self.calls.append(("bookmarks", (), {"limit": limit, "kv": kv}))
        async for t in self._yield_items(self.bookmarks_list):
            yield t

    async def list_timeline(
        self, list_id: int, limit: int = -1, kv: dict[str, Any] | None = None
    ) -> AsyncIterator[Tweet]:
        self.calls.append(("list_timeline", (list_id,), {"limit": limit, "kv": kv}))
        async for t in self._yield_items(self.list_tweets):
            yield t

    async def community_tweets(
        self, community_id: int, limit: int = -1, kv: dict[str, Any] | None = None
    ) -> AsyncIterator[Tweet]:
        self.calls.append(("community_tweets", (community_id,), {"limit": limit, "kv": kv}))
        async for t in self._yield_items(self.community_tweets_list):
            yield t


def _ok_creds(_ctx: XExecutionContext) -> TwscrapeCredentials:
    return TwscrapeCredentials(cookies={"auth_token": "tok_secret_1", "ct0": "csrf_secret_1"})


# ---------------------------------------------------------------------------
# 1. Runtime Hardening: Telemetry, Zero /tmp Dumps, Zero SQLite Disk Files
# ---------------------------------------------------------------------------


def test_runtime_hardening_disables_telemetry_and_tmp_dumps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TWS_TELEMETRY", "1")
    monkeypatch.setenv("DO_NOT_TRACK", "0")

    harden_twscrape_runtime()

    assert os.environ["TWS_TELEMETRY"] == "0"
    assert os.environ["DO_NOT_TRACK"] == "1"
    assert tws_telemetry._is_disabled() is True

    # Calling neutralized _write_dump must NOT create /tmp/twscrape files
    dump_dir = Path(tempfile.gettempdir()) / "twscrape"
    before = set(dump_dir.iterdir()) if dump_dir.exists() else set()
    tws_models._write_dump("tweet", ValueError("parse boom"), {"id": 1}, {"raw": "secret"})
    after = set(dump_dir.iterdir()) if dump_dir.exists() else set()
    assert after == before


@pytest.mark.asyncio
async def test_zero_sqlite_files_created_on_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    policy = SentinelEgressPolicy(permit_verifier=lambda t, m, h, p: True)
    provider = TwscrapeProvider(credential_resolver=_ok_creds, egress_policy=policy)

    # Real twscrape.API instantiation via _make_api must enforce debug=False and never create accounts.db
    pool, _ = provider._build_isolated_pool(
        _make_ctx(),
        _ok_creds(_make_ctx()),
        timeout_s=10.0,
        page_tracker=_PageBudgetTracker(max_pages=2),
    )
    api = provider._make_api(pool)
    assert api.debug is False
    assert api.pool is pool

    # Exercise pool operations without touching disk
    acc = await pool.get_for_queue_or_wait("SearchTimeline")
    assert acc is pool.account
    await pool.unlock(acc.username, "SearchTimeline", req_count=1)
    entries = os.listdir(tmp_path)
    assert "accounts.db" not in entries
    assert [name for name in entries if name.endswith(".db")] == []


# ---------------------------------------------------------------------------
# 2. Single-Account No-Rotation Pool (429 / 403 / restricted fail-closed)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_single_account_pool_never_rotates_on_lock_inactive_restricted() -> None:
    policy = SentinelEgressPolicy(permit_verifier=lambda t, m, h, p: True)
    acc = SentinelBoundAccount(
        username=make_synthetic_username("t1", "u1"),
        password=_COOKIE_SENTINEL,
        email=_COOKIE_SENTINEL,
        email_password=_COOKIE_SENTINEL,
        user_agent="@chrome",
        active=True,
        cookies={"auth_token": "a", "ct0": "b"},
        sentinel_policy=policy,
        tenant_id="t1",
    )

    # 1. Rate-limited (lock_until) -> immediate SingleAccountPoolExhausted(reason="rate_limited")
    pool_rl = InMemorySingleAccountPool(acc)
    assert await pool_rl.get_for_queue_or_wait("SearchTimeline") is acc
    await pool_rl.lock_until(acc.username, "SearchTimeline", unlock_at=1800000900, req_count=1)
    with pytest.raises(SingleAccountPoolExhausted) as err_rl:
        await pool_rl.get_for_queue_or_wait("SearchTimeline")
    assert err_rl.value.reason == "rate_limited"
    assert err_rl.value.unlock_at == 1800000900

    # 2. Inactive (mark_inactive) -> immediate SingleAccountPoolExhausted(reason="inactive")
    acc2 = SentinelBoundAccount(
        username=make_synthetic_username("t1", "u2"),
        password=_COOKIE_SENTINEL,
        email=_COOKIE_SENTINEL,
        email_password=_COOKIE_SENTINEL,
        user_agent="@chrome",
        active=True,
        cookies={"auth_token": "a", "ct0": "b"},
        sentinel_policy=policy,
        tenant_id="t1",
    )
    pool_inact = InMemorySingleAccountPool(acc2)
    await pool_inact.mark_inactive(acc2.username, "(32) Could not authenticate you")
    with pytest.raises(SingleAccountPoolExhausted) as err_inact:
        await pool_inact.get_for_queue_or_wait("SearchTimeline")
    assert err_inact.value.reason == "inactive"

    # 3. Restricted (mark_restricted) -> immediate SingleAccountPoolExhausted(reason="restricted")
    acc3 = SentinelBoundAccount(
        username=make_synthetic_username("t1", "u3"),
        password=_COOKIE_SENTINEL,
        email=_COOKIE_SENTINEL,
        email_password=_COOKIE_SENTINEL,
        user_agent="@chrome",
        active=True,
        cookies={"auth_token": "a", "ct0": "b"},
        sentinel_policy=policy,
        tenant_id="t1",
    )
    pool_restr = InMemorySingleAccountPool(acc3)
    await pool_restr.mark_restricted(acc3.username, "account suspended")
    with pytest.raises(SingleAccountPoolExhausted) as err_restr:
        await pool_restr.get_for_queue_or_wait("SearchTimeline")
    assert err_restr.value.reason == "restricted"


@pytest.mark.asyncio
async def test_queue_client_429_and_403_fail_closed_without_rotation() -> None:
    def handler_429(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"errors": [{"code": 88, "message": "Rate limit exceeded"}]},
            headers={"x-rate-limit-remaining": "0", "x-rate-limit-reset": "1800001234"},
        )

    def handler_403(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={})

    policy = SentinelEgressPolicy(permit_verifier=lambda t, m, h, p: True)

    for handler, expected_reason in ((handler_429, "rate_limited"), (handler_403, "inactive")):
        uname = make_synthetic_username("t_qc", expected_reason)
        XClIdGenStore.items[uname] = XClIdGen([1, 2, 3], "k")
        try:
            acc = SentinelBoundAccount(
                username=uname,
                password=_COOKIE_SENTINEL,
                email=_COOKIE_SENTINEL,
                email_password=_COOKIE_SENTINEL,
                user_agent="@chrome",
                active=True,
                cookies={"auth_token": "a", "ct0": "b"},
                sentinel_policy=policy,
                tenant_id="t_qc",
                inner_transport_factory=lambda h=handler: httpx.MockTransport(h),  # type: ignore[misc]
            )
            pool = InMemorySingleAccountPool(acc)
            with pytest.raises(SingleAccountPoolExhausted) as exc_info:
                async with QueueClient(pool, "SearchTimeline", debug=False) as client:
                    await client.get("https://x.com/i/api/graphql/abc/SearchTimeline")
            assert exc_info.value.reason == expected_reason
        finally:
            XClIdGenStore.items.pop(uname, None)


# ---------------------------------------------------------------------------
# 3. Tenant Isolation & XClIdGenStore Cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tenant_isolation_and_xclid_store_cleanup() -> None:
    seen_pools: list[InMemorySingleAccountPool] = []

    def make_fake(pool: InMemorySingleAccountPool) -> _FakeTwscrapeAPI:
        seen_pools.append(pool)
        return _FakeTwscrapeAPI(pool)

    provider = TwscrapeProvider(
        credential_resolver=_ok_creds,
        egress_policy=SentinelEgressPolicy(permit_verifier=lambda t, m, h, p: True),
        api_factory=make_fake,
    )

    ctx_a = _make_ctx(tenant_id="alpha", owner_id="u1")
    ctx_b = _make_ctx(tenant_id="beta", owner_id="u2")
    q = XResearchQuery(capability=XCapability.SEARCH_POSTS, query="ai")

    await provider.execute(q, ctx_a)
    await provider.execute(q, ctx_b)

    assert len(seen_pools) == 2
    assert seen_pools[0] is not seen_pools[1]
    u_a = seen_pools[0].account.username
    u_b = seen_pools[1].account.username
    assert u_a.startswith("t_") and u_b.startswith("t_")
    assert u_a != u_b
    # Both synthetic usernames must be evicted from XClIdGenStore.items after execution
    assert u_a not in XClIdGenStore.items
    assert u_b not in XClIdGenStore.items


# ---------------------------------------------------------------------------
# 4. Sentinel Egress Enforcement (Account.make_client + xclid + forward proxy)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sentinel_egress_blocks_disallowed_hosts_on_account_and_xclid() -> None:
    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/redirect-evil":
            return httpx.Response(302, headers={"location": "https://evil.example.com/leak"})
        return httpx.Response(200, json={"ok": True})

    policy = SentinelEgressPolicy(permit_verifier=lambda t, m, h, p: True)
    acc = SentinelBoundAccount(
        username=make_synthetic_username("t_sent", "u1"),
        password=_COOKIE_SENTINEL,
        email=_COOKIE_SENTINEL,
        email_password=_COOKIE_SENTINEL,
        user_agent="@chrome",
        active=True,
        cookies={"auth_token": "tok", "ct0": "csrf"},
        sentinel_policy=policy,
        tenant_id="t_sent",
        inner_transport_factory=lambda: httpx.MockTransport(ok_handler),
    )

    # 1. Account.make_client enforces Sentinel on disallowed hosts, IP literals, and evil redirects
    async with acc.make_client() as clt:
        assert isinstance(clt, SentinelTwscrapeHttpClient)
        ok = await clt.get("https://x.com/i/api/graphql/test")
        assert ok.status_code == 200

        with pytest.raises(XProviderError) as err_host:
            await clt.get("https://evil.example.com/steal")
        assert err_host.value.code == XErrorCode.SENTINEL_DENIED

        with pytest.raises(XProviderError) as err_ip:
            await clt.get("https://127.0.0.1/internal")
        assert err_ip.value.code == XErrorCode.SENTINEL_DENIED

        with pytest.raises(XProviderError) as err_redir:
            await clt.get("https://x.com/redirect-evil")
        assert err_redir.value.code == XErrorCode.SENTINEL_DENIED

    # 2. twscrape.xclid._make_client is permanently bound to Sentinel (ContextVar-backed) and fails closed unbound
    with pytest.raises(XProviderError) as err_unbound:
        tws_xclid._make_client()
    assert err_unbound.value.code == XErrorCode.SENTINEL_DENIED

    deny_policy = SentinelEgressPolicy(permit_verifier=lambda t, m, h, p: False)
    async with _scoped_xclid_client(
        policy=deny_policy,
        tenant_id="t_sent",
        inner_transport_factory=lambda: httpx.MockTransport(ok_handler),
        sentinel_forward_proxy_url=None,
        timeout_s=5.0,
    ):
        with pytest.raises(XProviderError) as err_xclid:
            await XClIdGen.create(cookies={"auth_token": "tok", "ct0": "csrf"})
        assert err_xclid.value.code == XErrorCode.SENTINEL_DENIED

    # ContextVar is reset after context exit -> fails closed again
    with pytest.raises(XProviderError) as err_unbound_after:
        tws_xclid._make_client()
    assert err_unbound_after.value.code == XErrorCode.SENTINEL_DENIED

    # 3. Optional sentinel_forward_proxy_url routes through httpx + SentinelHttpxTransport (never CurlClient)
    proxy_clt = SentinelTwscrapeHttpClient(
        policy=policy,
        tenant_id="t_sent",
        sentinel_forward_proxy_url="http://127.0.0.1:8888",
    )
    try:
        assert proxy_clt.backend == "httpx"
        assert isinstance(proxy_clt._client._transport, SentinelHttpxTransport)
        assert isinstance(proxy_clt._client._transport._inner, httpx.AsyncHTTPTransport)
        with pytest.raises(XProviderError) as err_proxy:
            await proxy_clt.get("https://evil.example.com/blocked")
        assert err_proxy.value.code == XErrorCode.SENTINEL_DENIED
    finally:
        await proxy_clt.aclose()


# ---------------------------------------------------------------------------
# 5. All Capabilities, Protocol Conformance, Strictly Read-Only
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_provider_port_metadata_and_read_only_capabilities() -> None:
    provider = TwscrapeProvider(credential_resolver=_ok_creds)
    assert isinstance(provider, XProviderPort)
    assert provider.provider_id == "twscrape"
    assert provider.provider_version == "0.21.1"
    assert provider.requires_written_permission is True

    caps = provider.supported_capabilities()
    assert caps & WRITE_CAPABILITIES == frozenset()
    expected = {
        XCapability.SESSION_VERIFY,
        XCapability.SEARCH_POSTS,
        XCapability.GET_POST,
        XCapability.GET_USER,
        XCapability.SEARCH_USERS,
        XCapability.GET_USER_TIMELINE,
        XCapability.GET_REPLIES,
        XCapability.GET_QUOTES,
        XCapability.GET_TRENDS,
        XCapability.GET_BOOKMARKS,
        XCapability.GET_LISTS,
        XCapability.GET_COMMUNITIES,
    }
    assert caps == expected

    # Write capability rejected fail-closed
    with pytest.raises(XProviderError) as err_write:
        await provider.execute(XResearchQuery(capability=XCapability.WRITE_CREATE_POST, query="hi"), _make_ctx())
    assert err_write.value.code == XErrorCode.UNSUPPORTED_CAPABILITY

    # verify_session with valid vs missing cookies (R18-04: verifies real identity via Sentinel transport)
    verify_provider = TwscrapeProvider(
        credential_resolver=_ok_creds,
        egress_policy=SentinelEgressPolicy(require_forward_proxy=False, permit_verifier=lambda t, m, h, p: True),
        inner_transport_factory=lambda: httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"id_str": "777888", "screen_name": "twscrape_verified"})
        ),
    )
    ok_status = await verify_provider.verify_session(_make_ctx())
    assert ok_status.state == XConnectionState.CONNECTED_READ_ONLY
    assert ok_status.connected_account_id == "777888"
    assert ok_status.connected_username == "twscrape_verified"
    assert ok_status.read_enabled is True
    assert ok_status.write_enabled is False

    no_cred_provider = TwscrapeProvider(credential_resolver=lambda _c: None)
    missing_status = await no_cred_provider.verify_session(_make_ctx())
    assert missing_status.state == XConnectionState.LOGIN_REQUIRED


@pytest.mark.asyncio
async def test_all_read_capabilities_end_to_end() -> None:
    created_apis: list[_FakeTwscrapeAPI] = []

    def factory(pool: InMemorySingleAccountPool) -> _FakeTwscrapeAPI:
        api = _FakeTwscrapeAPI(pool)
        created_apis.append(api)
        return api

    provider = TwscrapeProvider(
        credential_resolver=_ok_creds,
        egress_policy=SentinelEgressPolicy(require_forward_proxy=False, permit_verifier=lambda t, m, h, p: True),
        inner_transport_factory=lambda: httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"id_str": "777888", "screen_name": "twscrape_verified"})
        ),
        api_factory=factory,
    )
    ctx = _make_ctx()

    # SESSION_VERIFY
    res_sv = await provider.execute(XResearchQuery(capability=XCapability.SESSION_VERIFY), ctx)
    assert res_sv.coverage.complete is True
    assert res_sv.coverage.source_query_kind == "twscrape_session_verify"

    # SEARCH_POSTS
    res_search = await provider.execute(
        XResearchQuery(capability=XCapability.SEARCH_POSTS, query="ai agents", product="Top"), ctx
    )
    assert len(res_search.posts) == 1
    assert res_search.posts[0].post_id == BIG_POST_ID
    assert len(res_search.evidence_refs) == 1
    assert created_apis[-1].calls[-1][0] == "search"

    # GET_POST
    res_post = await provider.execute(XResearchQuery(capability=XCapability.GET_POST, post_id=BIG_POST_ID), ctx)
    assert len(res_post.posts) == 1
    assert res_post.posts[0].post_id == BIG_POST_ID

    # GET_USER (by user_id and by username)
    res_uid = await provider.execute(XResearchQuery(capability=XCapability.GET_USER, user_id=BIG_USER_ID), ctx)
    assert len(res_uid.users) == 1
    assert res_uid.users[0].user_id == BIG_USER_ID
    assert created_apis[-1].calls[-1][0] == "user_by_id"

    res_uname = await provider.execute(XResearchQuery(capability=XCapability.GET_USER, username="@alice_dev"), ctx)
    assert len(res_uname.users) == 1
    assert res_uname.users[0].username == "alice_dev"
    assert created_apis[-1].calls[-1][0] == "user_by_login"

    # SEARCH_USERS
    res_susers = await provider.execute(XResearchQuery(capability=XCapability.SEARCH_USERS, query="alice"), ctx)
    assert len(res_susers.users) == 1
    assert res_susers.users[0].user_id == BIG_USER_ID

    # GET_USER_TIMELINE (exclude_replies=True -> user_tweets; False -> user_tweets_and_replies)
    res_tl1 = await provider.execute(
        XResearchQuery(capability=XCapability.GET_USER_TIMELINE, user_id=BIG_USER_ID, exclude_replies=True), ctx
    )
    assert len(res_tl1.posts) == 1
    assert created_apis[-1].calls[-1][0] == "user_tweets"

    res_tl2 = await provider.execute(
        XResearchQuery(capability=XCapability.GET_USER_TIMELINE, username="alice_dev", exclude_replies=False), ctx
    )
    assert len(res_tl2.posts) == 1
    assert created_apis[-1].calls[-1][0] == "user_tweets_and_replies"

    # GET_REPLIES
    res_rep = await provider.execute(XResearchQuery(capability=XCapability.GET_REPLIES, post_id=BIG_POST_ID), ctx)
    assert len(res_rep.posts) == 1
    assert res_rep.posts[0].referenced_posts[0].relation == "replied_to"
    assert res_rep.posts[0].referenced_posts[0].post_id == BIG_POST_ID

    # GET_QUOTES (emulated via search(f"quoted_tweet_id:{post_id}"))
    res_qt = await provider.execute(XResearchQuery(capability=XCapability.GET_QUOTES, post_id=BIG_POST_ID), ctx)
    assert len(res_qt.posts) == 1
    assert created_apis[-1].calls[-1][0] == "search"
    assert created_apis[-1].calls[-1][1] == (f"quoted_tweet_id:{BIG_POST_ID}",)

    # GET_TRENDS
    res_tr = await provider.execute(XResearchQuery(capability=XCapability.GET_TRENDS, query="trending"), ctx)
    assert len(res_tr.trends) == 2
    assert res_tr.trends[0].name == "#Python"
    assert res_tr.trends[0].post_volume == 12500
    assert res_tr.trends[1].post_volume is None

    # GET_BOOKMARKS
    res_bm = await provider.execute(XResearchQuery(capability=XCapability.GET_BOOKMARKS), ctx)
    assert len(res_bm.posts) == 1
    assert res_bm.posts[0].post_id == "1900000000000000301"

    # GET_LISTS
    res_list = await provider.execute(XResearchQuery(capability=XCapability.GET_LISTS, query="1234567890"), ctx)
    assert len(res_list.posts) == 1
    assert res_list.posts[0].post_id == "1900000000000000401"

    # GET_COMMUNITIES
    res_comm = await provider.execute(XResearchQuery(capability=XCapability.GET_COMMUNITIES, query="9876543210"), ctx)
    assert len(res_comm.posts) == 1
    assert res_comm.posts[0].post_id == "1900000000000000501"


# ---------------------------------------------------------------------------
# 6. Normalization: >2^53 IDs, Missing Fields, Relations, Media, Dedupe, Window
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_normalization_preserves_gt_2_53_ids_relations_media_and_missing_fields() -> None:
    media = Media(
        photos=[
            MediaPhoto(
                url="https://pbs.twimg.com/media/p1.jpg", id=101, id_str="101", altText="chart", width=800, height=600
            )
        ],
        videos=[
            MediaVideo(
                thumbnailUrl="https://pbs.twimg.com/thumb/v1.jpg",
                variants=[
                    MediaVideoVariant(contentType="video/mp4", bitrate=500_000, url="https://video.twimg.com/low.mp4"),
                    MediaVideoVariant(contentType="video/mp4", bitrate=2_000_000, url="https://video.twimg.com/hd.mp4"),
                ],
                duration=15000,
                id=102,
                id_str="102",
            )
        ],
        animated=[
            MediaAnimated(
                thumbnailUrl="https://pbs.twimg.com/thumb/g1.jpg",
                videoUrl="https://video.twimg.com/gif.mp4",
                id=103,
                id_str="103",
            )
        ],
    )
    tw_full = _make_tweet(
        tid=BIG_POST_ID,
        uid=BIG_USER_ID,
        text=None,  # missing text
        dt=None,  # missing created_at
        view_count=None,  # missing view_count (must stay None, NOT 0)
        like_count=None,  # missing like_count (must stay None, NOT 0)
        in_reply_to=BIG_REPLY_ID,
        quoted_id=BIG_QUOTE_ID,
        retweeted_id=BIG_RETWEET_ID,
        media=media,
    )
    # Duplicate post_id with additional edge to test dedupe_posts_preserving_relations
    tw_dup = _make_tweet(tid=BIG_POST_ID, uid=BIG_USER_ID, dt=datetime(2026, 12, 10, 1, 0, 0, tzinfo=UTC))
    # Out-of-window post (at end_time boundary -> excluded by half-open [start, end))
    tw_at_end = _make_tweet(tid="1900000000000000999", uid=BIG_USER_ID, dt=datetime(2026, 12, 10, 2, 0, 0, tzinfo=UTC))

    def factory(pool: InMemorySingleAccountPool) -> _FakeTwscrapeAPI:
        api = _FakeTwscrapeAPI(pool)
        api.search_tweets = [tw_full, tw_dup, tw_at_end]
        return api

    provider = TwscrapeProvider(credential_resolver=_ok_creds, api_factory=factory)
    res = await provider.execute(
        XResearchQuery(
            capability=XCapability.SEARCH_POSTS,
            query="test",
            start_time="2026-12-10T00:00:00Z",
            end_time="2026-12-10T02:00:00Z",
        ),
        _make_ctx(),
    )

    assert len(res.posts) == 1
    assert res.coverage.deduped_count == 1
    p = res.posts[0]
    assert p.post_id == BIG_POST_ID
    assert p.author_user_id == BIG_USER_ID
    assert p.conversation_id == BIG_CONV_ID
    assert p.text is None
    assert p.created_at is None
    assert p.metrics.view_count is None
    assert p.metrics.like_count is None
    assert "text" in p.missing_fields
    assert "created_at" in p.missing_fields
    assert "metrics.view_count" in p.missing_fields
    assert "metrics.like_count" in p.missing_fields

    relations = {(r.relation, r.post_id) for r in p.referenced_posts}
    assert relations == {
        ("replied_to", BIG_REPLY_ID),
        ("quoted", BIG_QUOTE_ID),
        ("reposted", BIG_RETWEET_ID),
    }

    assert [m.media_type for m in p.media] == ["photo", "video", "animated_gif"]
    assert p.media[1].url == "https://video.twimg.com/hd.mp4"
    assert p.media[1].duration_ms == 15000


# ---------------------------------------------------------------------------
# 7. Cancellation, Partial Results, Stale Run Fence, and Error Mapping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancellation_and_midstream_error_attach_partial_results() -> None:
    cancel_ev = threading.Event()
    t1 = _make_tweet(tid="1900000000000000701")
    t2 = _make_tweet(tid="1900000000000000702")

    class _CancelMidstreamAPI(_FakeTwscrapeAPI):
        async def search(self, q: str, limit: int = -1, kv: dict[str, Any] | None = None) -> AsyncIterator[Tweet]:
            yield t1
            cancel_ev.set()
            yield t2

    provider_cancel = TwscrapeProvider(credential_resolver=_ok_creds, api_factory=_CancelMidstreamAPI)
    with pytest.raises(XProviderError) as err_cancel:
        await provider_cancel.execute(
            XResearchQuery(capability=XCapability.SEARCH_POSTS, query="cancel"),
            _make_ctx(cancel_event=cancel_ev),
        )
    assert err_cancel.value.code == XErrorCode.CANCELLED
    assert err_cancel.value.partial_result is not None
    assert [p.post_id for p in err_cancel.value.partial_result.posts] == ["1900000000000000701"]
    assert err_cancel.value.partial_result.coverage.partial is True

    # Mid-stream rate limit error attaches partial_result
    def factory_rl(pool: InMemorySingleAccountPool) -> _FakeTwscrapeAPI:
        api = _FakeTwscrapeAPI(pool)
        api.search_tweets = [t1, t2]
        api.raise_after_n = (1, SingleAccountPoolExhausted("rate_limited", "429", unlock_at=1800005000))
        return api

    provider_rl = TwscrapeProvider(credential_resolver=_ok_creds, api_factory=factory_rl)
    with pytest.raises(XProviderError) as err_rl:
        await provider_rl.execute(XResearchQuery(capability=XCapability.SEARCH_POSTS, query="rl"), _make_ctx())
    assert err_rl.value.code == XErrorCode.RATE_LIMITED
    assert err_rl.value.rate_limit_reset == 1800005000
    assert err_rl.value.partial_result is not None
    assert [p.post_id for p in err_rl.value.partial_result.posts] == ["1900000000000000701"]

    # Stale run fence fails closed immediately
    with pytest.raises(XProviderError) as err_fence:
        await provider_rl.execute(
            XResearchQuery(capability=XCapability.SEARCH_POSTS, query="fence"),
            _make_ctx(run_lease_epoch=1, expected_lease_epoch=2),
        )
    assert err_fence.value.code == XErrorCode.STALE_RUN_FENCE


def test_error_mapping_covers_all_twscrape_exceptions() -> None:
    cap = XCapability.SEARCH_POSTS

    assert (
        map_twscrape_exception(SingleAccountPoolExhausted("rate_limited", "rl", unlock_at=123), capability=cap).code
        == XErrorCode.RATE_LIMITED
    )
    assert (
        map_twscrape_exception(
            SingleAccountPoolExhausted("inactive", "expired", detail="(32) Could not authenticate you"), capability=cap
        ).code
        == XErrorCode.NEEDS_REAUTH
    )
    assert (
        map_twscrape_exception(
            SingleAccountPoolExhausted("inactive", "denied", detail="(326) Denied"), capability=cap
        ).code
        == XErrorCode.FORBIDDEN
    )
    assert (
        map_twscrape_exception(SingleAccountPoolExhausted("restricted", "banned"), capability=cap).code
        == XErrorCode.ACCOUNT_SUSPENDED
    )
    assert map_twscrape_exception(ParseError("bad tweet"), capability=cap).code == XErrorCode.PARSE_ERROR
    assert map_twscrape_exception(UserParseError("bad user"), capability=cap).code == XErrorCode.PARSE_ERROR
    assert (
        map_twscrape_exception(GqlFeaturesOutdatedError("features"), capability=cap).code == XErrorCode.PROVIDER_CHANGED
    )
    assert map_twscrape_exception(XClIdParseError("xclid changed"), capability=cap).code == XErrorCode.PROVIDER_CHANGED
    assert map_twscrape_exception(NetworkError("timeout"), capability=cap).code == XErrorCode.UPSTREAM_ERROR
    assert map_twscrape_exception(ConnectError("conn refused"), capability=cap).code == XErrorCode.UPSTREAM_ERROR
    assert map_twscrape_exception(asyncio.CancelledError(), capability=cap).code == XErrorCode.CANCELLED

    for status, expected in (
        (401, XErrorCode.NEEDS_REAUTH),
        (403, XErrorCode.FORBIDDEN),
        (404, XErrorCode.NOT_FOUND),
        (429, XErrorCode.RATE_LIMITED),
        (502, XErrorCode.UPSTREAM_ERROR),
    ):
        resp = Response(httpx.Response(status))
        mapped = map_twscrape_exception(HttpStatusError(f"HTTP {status}", response=resp), capability=cap)
        assert mapped.code == expected
        assert mapped.http_status == status


@pytest.mark.asyncio
async def test_budget_max_posts_enforced() -> None:
    tweets = [_make_tweet(tid=f"190000000000000080{i}") for i in range(5)]

    def factory(pool: InMemorySingleAccountPool) -> _FakeTwscrapeAPI:
        api = _FakeTwscrapeAPI(pool)
        api.search_tweets = tweets
        return api

    provider = TwscrapeProvider(credential_resolver=_ok_creds, api_factory=factory)
    res = await provider.execute(
        XResearchQuery(
            capability=XCapability.SEARCH_POSTS,
            query="many",
            budget=XQueryBudget(max_posts=2, max_pages=1),
        ),
        _make_ctx(),
    )
    assert len(res.posts) == 2
    assert res.coverage.partial is True
    assert res.coverage.truncated_reason == "max_posts_reached"


@pytest.mark.asyncio
async def test_p0_1_forward_proxy_enforces_redirects_byte_cap_twimg_stripping_and_audit_log() -> None:
    seen_twimg_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "abs.twimg.com":
            seen_twimg_headers.update({k.lower(): v for k, v in request.headers.items()})
            return httpx.Response(200, content=b"ok")
        if request.url.path == "/redirect-evil":
            return httpx.Response(302, headers={"location": "https://evil.example.com/steal"})
        if request.url.path == "/huge":
            return httpx.Response(200, content=b"a" * 512)
        return httpx.Response(200, json={"ok": True})

    policy = SentinelEgressPolicy(max_response_bytes=128, permit_verifier=lambda t, m, h, p: True)
    clt = SentinelTwscrapeHttpClient(
        policy=policy,
        tenant_id="t_p01",
        headers={"authorization": "Bearer secret_tok", "x-csrf-token": "secret_ct0"},
        cookies={"auth_token": "tok_p01", "ct0": "ct0_p01"},
        inner_transport=httpx.MockTransport(handler),
        sentinel_forward_proxy_url="http://127.0.0.1:8888",
    )
    try:
        assert clt.backend == "httpx"
        # .twimg.com strips sensitive headers
        resp = await clt.get("https://abs.twimg.com/main.js")
        assert resp.status_code == 200
        assert "authorization" not in seen_twimg_headers
        assert "x-csrf-token" not in seen_twimg_headers
        assert "cookie" not in seen_twimg_headers

        # Redirect to disallowed host is blocked
        with pytest.raises(XProviderError) as err_r:
            await clt.get("https://x.com/redirect-evil")
        assert err_r.value.code == XErrorCode.SENTINEL_DENIED

        # Byte cap enforced
        with pytest.raises(XProviderError) as err_b:
            await clt.get("https://x.com/huge")
        assert err_b.value.code == XErrorCode.BUDGET_EXCEEDED

        # Audit log recorded all hops
        assert len(policy.audit_log) >= 3
    finally:
        await clt.aclose()


def test_p0_2_xclid_challenge_and_abort_req_waf_classification() -> None:
    cap = XCapability.SEARCH_POSTS

    # XClIdParseError with cloudflare/challenge/captcha -> CHALLENGE_OR_CAPTCHA (never PROVIDER_CHANGED)
    for msg in (
        "Failed to parse xclid: Cloudflare challenge page",
        "CAPTCHA verification required",
        "Challenge interstitial returned",
    ):
        mapped = map_twscrape_exception(XClIdParseError(msg), capability=cap)
        assert mapped.code == XErrorCode.CHALLENGE_OR_CAPTCHA
        assert mapped.allow_provider_fallback is False

    # AbortReqError WAF/HTML 403/401/429 blocks never downgrade to UPSTREAM_ERROR or allow failover
    for exc, expected_code in (
        (AbortReqError("HTTP 403 Forbidden HTML response"), XErrorCode.FORBIDDEN),
        (AbortReqError("Request blocked by WAF"), XErrorCode.FORBIDDEN),
        (AbortReqError("HTTP 401 session invalid"), XErrorCode.NEEDS_REAUTH),
        (AbortReqError("HTTP 429 Too Many Requests"), XErrorCode.RATE_LIMITED),
    ):
        mapped = map_twscrape_exception(exc, capability=cap)
        assert mapped.code == expected_code
        assert mapped.allow_provider_fallback is False


@pytest.mark.asyncio
async def test_p1_2_twscrape_secret_redaction_repr_and_register_secret() -> None:
    cap = XCapability.SEARCH_POSTS
    leaky = RuntimeError(
        "Failed headers: auth_token=my_auth_val_123; ct0=my_ct0_val_456 "
        "x-csrf-token: csrf_val_789 cookie: sess_val_111 authorization: Bearer bearer_val_222"
    )
    mapped = map_twscrape_exception(leaky, capability=cap)
    for secret in ("my_auth_val_123", "my_ct0_val_456", "csrf_val_789", "sess_val_111", "bearer_val_222"):
        assert secret not in mapped.message

    acc = SentinelBoundAccount(
        username="t_repr_test",
        password="super_secret_password",  # noqa: S106
        email="user@example.com",
        email_password="super_secret_email_pwd",  # noqa: S106
        user_agent="@chrome",
        active=True,
        cookies={"auth_token": "cookie_auth_secret", "ct0": "cookie_ct0_secret"},
        headers={"authorization": "Bearer hdr_secret"},
        tenant_id="t_repr",
    )
    rep = repr(acc)
    for leaked in (
        "super_secret_password",
        "super_secret_email_pwd",
        "cookie_auth_secret",
        "cookie_ct0_secret",
        "hdr_secret",
    ):
        assert leaked not in rep

    unique_auth = "tws_auth_reg_secret_9911"
    unique_ct0 = "tws_ct0_reg_secret_8822"
    provider = TwscrapeProvider(
        credential_resolver=lambda _ctx: {"auth_token": unique_auth, "ct0": unique_ct0},
    )
    creds = await provider._resolve_credentials(_make_ctx())
    assert creds is not None
    redacted = redact_core_secrets(f"log auth={unique_auth} ct0={unique_ct0}")
    assert unique_auth not in redacted
    assert unique_ct0 not in redacted


@pytest.mark.asyncio
async def test_p1_4_p2_3_concurrent_xclid_contextvar_collision_free_username_and_noop_telemetry() -> None:
    # 1. Telemetry capture & flush are no-ops
    harden_twscrape_runtime()
    assert tws_telemetry.capture("test_event", {"a": 1}) is None
    assert tws_telemetry.flush() is None

    # 2. Collision-free synthetic usernames across delimiter-ambiguous inputs & repeated calls
    u1 = make_synthetic_username("a_b", "c")
    u2 = make_synthetic_username("a", "b_c")
    assert u1.split("_")[1] != u2.split("_")[1]  # Distinct SHA-256 prefixes
    u_same_1 = make_synthetic_username("t1", "u1")
    u_same_2 = make_synthetic_username("t1", "u1")
    assert u_same_1 != u_same_2  # Distinct per-invocation uuid4 nonce

    # 3. Concurrent _scoped_xclid_client tasks execute in parallel without global lock serialization
    both_entered = asyncio.Event()
    entered_count = 0

    async def _task(tenant: str) -> str:
        nonlocal entered_count
        pol = SentinelEgressPolicy(permit_verifier=lambda t, m, h, p: True)
        async with _scoped_xclid_client(
            policy=pol,
            tenant_id=tenant,
            inner_transport_factory=lambda: httpx.MockTransport(lambda req: httpx.Response(200)),
            sentinel_forward_proxy_url=None,
            timeout_s=5.0,
        ):
            entered_count += 1
            if entered_count == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=2.0)
            clt = tws_xclid._make_client()
            assert isinstance(clt, SentinelTwscrapeHttpClient)
            await clt.aclose()
            return clt._tenant_id

    t_a, t_b = await asyncio.gather(_task("tenant_one"), _task("tenant_two"))
    assert (t_a, t_b) == ("tenant_one", "tenant_two")
