"""R2 unit & integration tests for TwiForkProvider (twifork==2.5.0 / twikit) with SentinelHttpxTransport."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import twikit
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
from aiagent_connectors.x_v2.sentinel_transport import (
    SentinelEgressPolicy,
    SentinelHttpxTransport,
)
from aiagent_connectors.x_v2.twifork_adapter import (
    TWIFORK_VERSION,
    TwiForkProvider,
    classify_twifork_error,
)
from aiagent_core.logging import redact as redact_core_secrets
from twikit import errors as twikit_errors
from twikit.tweet import Tweet
from twikit.user import User
from twikit.utils import Result
from twikit.x_client_transaction import ClientTransaction

VALID_COOKIES: dict[str, str] = {
    "auth_token": "secret_auth_token_value_999",
    "ct0": "secret_ct0_csrf_value_888",
}


def _make_ctx(
    *,
    tenant_id: str = "tenant-r2",
    write_scope_granted: bool = False,
    cancel_event: asyncio.Event | None = None,
    run_lease_epoch: int | None = 1,
    expected_lease_epoch: int | None = 1,
) -> XExecutionContext:
    return XExecutionContext(
        tenant_id=tenant_id,
        owner_id="owner-1",
        written_permission_attested=True,
        user_consent_attested=True,
        read_scope_granted=True,
        write_scope_granted=write_scope_granted,
        cancel_event=cancel_event,
        run_lease_epoch=run_lease_epoch,
        expected_lease_epoch=expected_lease_epoch,
    )


def _make_policy(*, allow_permit: bool = True, require_permit: bool = True) -> SentinelEgressPolicy:
    return SentinelEgressPolicy(
        require_permit=require_permit,
        permit_verifier=(lambda t, m, h, p: allow_permit) if require_permit else None,
    )


def _make_user_data(
    *,
    user_id: str = "9007199254740993",
    screen_name: str = "alice_dev",
    name: str = "Alice",
) -> dict[str, Any]:
    return {
        "rest_id": user_id,
        "is_blue_verified": True,
        "legacy": {
            "screen_name": screen_name,
            "name": name,
            "description": "X connector engineer",
            "created_at": "Wed Oct 10 20:19:24 +0000 2018",
            "followers_count": 1200,
            "friends_count": 300,
            "statuses_count": 450,
            "verified": False,
            "protected": False,
            "profile_image_url_https": "https://pbs.twimg.com/profile_images/1/avatar.jpg",
        },
    }


def _make_tweet_obj(
    client: twikit.Client,
    *,
    post_id: str = "1900000000000000001",
    user_id: str = "9007199254740993",
    screen_name: str = "alice_dev",
    text: str = "truncated...",
    note_full_text: str | None = "Full untruncated post body from note_tweet",
    created_at: str = "Thu Dec 10 01:00:00 +0000 2026",
    view_count: str | None = "42000",
    omit_counts: bool = False,
    in_reply_to: str | None = None,
    in_reply_to_user_id: str | None = None,
    quoted_id: str | None = None,
    retweeted_id: str | None = None,
    media_entries: list[dict[str, Any]] | None = None,
) -> Tweet:
    legacy: dict[str, Any] = {
        "full_text": text,
        "created_at": created_at,
        "conversation_id_str": post_id,
        "user_id_str": user_id,
        "lang": "en",
    }
    if not omit_counts:
        legacy["reply_count"] = 3
        legacy["retweet_count"] = 5
        legacy["favorite_count"] = 17
        legacy["quote_count"] = 2
        legacy["bookmark_count"] = 4
    if in_reply_to:
        legacy["in_reply_to_status_id_str"] = in_reply_to
    if in_reply_to_user_id:
        legacy["in_reply_to_user_id_str"] = in_reply_to_user_id
    if quoted_id:
        legacy["quoted_status_id_str"] = quoted_id
    if retweeted_id:
        legacy["retweeted_status_result"] = {
            "result": {
                "rest_id": retweeted_id,
                "core": {"user_results": {"result": _make_user_data(user_id="9007199254740995", screen_name="orig")}},
                "legacy": {
                    "full_text": "Original retweeted text",
                    "created_at": created_at,
                    "user_id_str": "9007199254740995",
                    "reply_count": 1,
                    "retweet_count": 2,
                    "favorite_count": 3,
                    "lang": "en",
                },
            }
        }
    if media_entries is not None:
        legacy["extended_entities"] = {"media": media_entries}

    data: dict[str, Any] = {
        "rest_id": post_id,
        "legacy": legacy,
    }
    if view_count is not None:
        data["views"] = {"count": view_count, "state": "EnabledWithCount"}
    else:
        data["views"] = {"state": "Enabled"}
    if note_full_text is not None:
        data["note_tweet"] = {"note_tweet_results": {"result": {"text": note_full_text}}}

    user = User(client, _make_user_data(user_id=user_id, screen_name=screen_name))
    return Tweet(client, data, user)


def _patch_client_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ClientTransaction, "is_inited", lambda self: True)
    monkeypatch.setattr(ClientTransaction, "generate_transaction_id", lambda self, **kwargs: "mock-tx-id")


def test_provider_port_contract_and_forbidden_features_defaults() -> None:
    policy = _make_policy()
    provider = TwiForkProvider(
        cookie_provider=lambda ctx: VALID_COOKIES,
        egress_policy=policy,
        inner_transport_factory=lambda: httpx.MockTransport(lambda req: httpx.Response(200, json={})),
    )

    assert isinstance(provider, XProviderPort)
    assert provider.provider_id == "twifork"
    assert provider.provider_version == TWIFORK_VERSION
    assert provider.requires_written_permission is True

    caps = provider.supported_capabilities()
    for required_cap in (
        XCapability.SESSION_VERIFY,
        XCapability.SEARCH_POSTS,
        XCapability.GET_POST,
        XCapability.GET_USER,
        XCapability.SEARCH_USERS,
        XCapability.GET_USER_TIMELINE,
        XCapability.GET_REPLIES,
        XCapability.GET_QUOTES,
        XCapability.GET_TRENDS,
        XCapability.GET_HOME_TIMELINE,
        XCapability.GET_BOOKMARKS,
        XCapability.GET_LISTS,
        XCapability.GET_COMMUNITIES,
        XCapability.GET_NOTIFICATIONS,
    ):
        assert required_cap in caps

    # Write capabilities MUST be disabled by default.
    assert caps.isdisjoint(WRITE_CAPABILITIES)

    # Verify real twikit.Client construction invariants.
    client = provider._build_client(_make_ctx(), VALID_COOKIES)
    assert isinstance(client, twikit.Client)
    assert client.language == "ja"
    assert client._impersonate is None
    assert client._curl_session is None
    assert client.captcha_solver is None
    assert isinstance(client.http._transport, SentinelHttpxTransport)
    assert client.get_cookies()["auth_token"] == VALID_COOKIES["auth_token"]
    assert client.get_cookies()["ct0"] == VALID_COOKIES["ct0"]


@pytest.mark.asyncio
async def test_verify_session_valid_expired_and_missing_cookies(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_client_transaction(monkeypatch)

    # 1. Missing cookies -> LOGIN_REQUIRED (no HTTP call)
    policy_missing = _make_policy()
    provider_missing = TwiForkProvider(
        cookie_provider=lambda ctx: {},
        egress_policy=policy_missing,
        inner_transport_factory=lambda: httpx.MockTransport(lambda req: httpx.Response(500)),
    )
    status_missing = await provider_missing.verify_session(_make_ctx())
    assert status_missing.state == XConnectionState.LOGIN_REQUIRED
    assert status_missing.reason_code == XErrorCode.LOGIN_REQUIRED.value
    assert len(policy_missing.audit_log) == 0

    # 2. Valid session via real twikit.Client + SentinelHttpxTransport + httpx.MockTransport
    def valid_handler(request: httpx.Request) -> httpx.Response:
        if "settings.json" in request.url.path:
            return httpx.Response(200, json={"screen_name": "alice_dev"})
        if "UserByScreenName" in request.url.path:
            return httpx.Response(200, json={"data": {"user": {"result": _make_user_data()}}})
        if "UserByRestId" in request.url.path:
            return httpx.Response(200, json={"data": {"user": {"result": _make_user_data()}}})
        return httpx.Response(404, json={"errors": [{"message": "unexpected path"}]})

    policy_ok = _make_policy()
    provider_ok = TwiForkProvider(
        cookie_provider=lambda ctx: VALID_COOKIES,
        egress_policy=policy_ok,
        inner_transport_factory=lambda: httpx.MockTransport(valid_handler),
    )
    status_ok = await provider_ok.verify_session(_make_ctx())
    assert status_ok.state == XConnectionState.CONNECTED_READ_ONLY
    assert status_ok.connected_account_id == "9007199254740993"
    assert status_ok.connected_username == "alice_dev"
    assert status_ok.read_enabled is True
    assert status_ok.write_enabled is False
    assert len(policy_ok.audit_log) >= 2
    assert all(rec.allowed for rec in policy_ok.audit_log)

    # 3. Expired session (401 Unauthorized) -> NEEDS_REAUTH
    def expired_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"errors": [{"code": 32, "message": "Could not authenticate you."}]})

    provider_expired = TwiForkProvider(
        cookie_provider=lambda ctx: VALID_COOKIES,
        egress_policy=_make_policy(),
        inner_transport_factory=lambda: httpx.MockTransport(expired_handler),
    )
    status_expired = await provider_expired.verify_session(_make_ctx())
    assert status_expired.state == XConnectionState.NEEDS_REAUTH
    assert status_expired.reason_code == XErrorCode.AUTH_EXPIRED.value


@pytest.mark.asyncio
async def test_sentinel_blocks_disallowed_host_and_missing_permit(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_client_transaction(monkeypatch)

    # 1. Missing/rejected permit blocks real twikit.Client request at Sentinel transport layer
    denied_policy = _make_policy(allow_permit=False)
    provider_denied = TwiForkProvider(
        cookie_provider=lambda ctx: VALID_COOKIES,
        egress_policy=denied_policy,
        inner_transport_factory=lambda: httpx.MockTransport(lambda req: httpx.Response(200, json={})),
    )
    with pytest.raises(XProviderError) as err:
        await provider_denied.verify_session(_make_ctx())
    assert err.value.code == XErrorCode.SENTINEL_DENIED
    assert any(not rec.allowed and rec.reason == "permit_rejected" for rec in denied_policy.audit_log)

    # 2. Disallowed host is blocked at Sentinel transport layer on the constructed client
    allow_policy = _make_policy(allow_permit=True)
    provider_ok = TwiForkProvider(
        cookie_provider=lambda ctx: VALID_COOKIES,
        egress_policy=allow_policy,
        inner_transport_factory=lambda: httpx.MockTransport(lambda req: httpx.Response(200, json={})),
    )
    client = provider_ok._build_client(_make_ctx(), VALID_COOKIES)
    try:
        with pytest.raises(XProviderError) as host_err:
            await client.http.get("https://evil.example.com/exfiltrate")
        assert host_err.value.code == XErrorCode.SENTINEL_DENIED
        assert any(rec.reason == "host_not_allowed:evil.example.com" for rec in allow_policy.audit_log)
    finally:
        await client.http.aclose()


@pytest.mark.asyncio
async def test_all_read_capabilities_and_normalization(monkeypatch: pytest.MonkeyPatch) -> None:
    policy = _make_policy()
    closed_count = 0
    captured_calls: dict[str, Any] = {}

    class _TrackingMockTransport(httpx.MockTransport):
        async def aclose(self) -> None:
            nonlocal closed_count
            closed_count += 1
            await super().aclose()

    provider = TwiForkProvider(
        cookie_provider=lambda ctx: VALID_COOKIES,
        egress_policy=policy,
        inner_transport_factory=lambda: _TrackingMockTransport(lambda req: httpx.Response(200, json={})),
    )

    sample_client = twikit.Client(language="ja", impersonate=None, captcha_solver=None)

    # Tweet with >2^53 IDs, note full_text, string view_count, reply/quote/repost edges, and media missing original_info
    rich_tweet = _make_tweet_obj(
        sample_client,
        post_id="1900000000000000101",
        user_id="9007199254740993",
        text="short truncated",
        note_full_text="Complete untruncated note tweet text",
        view_count="98765",
        in_reply_to="1900000000000000050",
        in_reply_to_user_id="9007199254740994",
        quoted_id="1900000000000000060",
        retweeted_id="1900000000000000070",
        media_entries=[
            {
                "id_str": "1900000000000000900",
                "type": "photo",
                "media_url_https": "https://pbs.twimg.com/media/sample.jpg",
                "url": "https://t.co/abc",
                "original_info": None,  # Deliberately None to verify safe width/height handling!
                "ext_alt_text": "Diagram alt text",
            }
        ],
    )
    missing_metrics_tweet = _make_tweet_obj(
        sample_client,
        post_id="1900000000000000102",
        user_id="9007199254740993",
        text="No metrics tweet",
        note_full_text=None,
        view_count=None,
        omit_counts=True,
    )
    reply_tweet = _make_tweet_obj(
        sample_client,
        post_id="1900000000000000103",
        user_id="9007199254740996",
        text="A reply",
        note_full_text=None,
        in_reply_to="1900000000000000101",
    )
    rich_tweet.replies = Result([reply_tweet], None, None)

    sample_user = User(sample_client, _make_user_data(user_id="9007199254740993", screen_name="alice_dev"))

    async def fake_search_tweet(self: Any, q: str, product: str, count: int = 20, cursor: str | None = None) -> Any:
        captured_calls["search_tweet"] = (q, product, count, cursor)
        return Result([rich_tweet, missing_metrics_tweet], None, None)

    async def fake_get_tweet_by_id(self: Any, tweet_id: str, cursor: str | None = None) -> Any:
        captured_calls["get_tweet_by_id"] = (tweet_id, cursor)
        return rich_tweet

    async def fake_get_user_by_id(self: Any, user_id: str) -> Any:
        captured_calls["get_user_by_id"] = user_id
        return sample_user

    async def fake_get_user_by_screen_name(self: Any, screen_name: str) -> Any:
        captured_calls["get_user_by_screen_name"] = screen_name
        return sample_user

    async def fake_search_user(self: Any, q: str, count: int = 20, cursor: str | None = None) -> Any:
        captured_calls["search_user"] = (q, count, cursor)
        return Result([sample_user], None, None)

    async def fake_get_user_tweets(
        self: Any, user_id: str, tweet_type: str, count: int = 40, cursor: str | None = None
    ) -> Any:
        captured_calls["get_user_tweets"] = (user_id, tweet_type, count, cursor)
        return Result([rich_tweet], None, None)

    async def fake_get_trends(
        self: Any,
        category: str,
        count: int = 20,
        retry: bool | int = True,
        additional_request_params: dict[str, Any] | None = None,
    ) -> list[Any]:
        captured_calls["get_trends"] = (category, count, retry)
        return [SimpleNamespace(name="#AI", tweets_count="12.5K posts", domain_context="Technology")]

    async def fake_get_latest_timeline(self: Any, count: int = 20, cursor: str | None = None) -> Any:
        captured_calls["get_latest_timeline"] = (count, cursor)
        return Result([missing_metrics_tweet], None, None)

    async def fake_get_bookmarks(self: Any, count: int = 20, cursor: str | None = None) -> Any:
        captured_calls["get_bookmarks"] = (count, cursor)
        return Result([missing_metrics_tweet], None, None)

    async def fake_get_lists(self: Any, count: int = 100, cursor: str | None = None) -> Any:
        captured_calls["get_lists"] = (count, cursor)
        return Result([SimpleNamespace(id="1900000000000000555", name="Core AI")], None, None)

    async def fake_get_communities_timeline(self: Any, count: int = 20, cursor: str | None = None) -> Any:
        captured_calls["get_communities_timeline"] = (count, cursor)
        return Result([missing_metrics_tweet], None, None)

    async def fake_get_notifications(
        self: Any, type: str, count: int = 40, cursor: str | None = None
    ) -> Any:
        captured_calls["get_notifications"] = (type, count, cursor)
        notif = SimpleNamespace(id="n1", tweet=reply_tweet, from_user=sample_user, message="replied")
        return Result([notif], None, None)

    monkeypatch.setattr(twikit.Client, "search_tweet", fake_search_tweet)
    monkeypatch.setattr(twikit.Client, "get_tweet_by_id", fake_get_tweet_by_id)
    monkeypatch.setattr(twikit.Client, "get_user_by_id", fake_get_user_by_id)
    monkeypatch.setattr(twikit.Client, "get_user_by_screen_name", fake_get_user_by_screen_name)
    monkeypatch.setattr(twikit.Client, "search_user", fake_search_user)
    monkeypatch.setattr(twikit.Client, "get_user_tweets", fake_get_user_tweets)
    monkeypatch.setattr(twikit.Client, "get_trends", fake_get_trends)
    monkeypatch.setattr(twikit.Client, "get_latest_timeline", fake_get_latest_timeline)
    monkeypatch.setattr(twikit.Client, "get_bookmarks", fake_get_bookmarks)
    monkeypatch.setattr(twikit.Client, "get_lists", fake_get_lists)
    monkeypatch.setattr(twikit.Client, "get_communities_timeline", fake_get_communities_timeline)
    monkeypatch.setattr(twikit.Client, "get_notifications", fake_get_notifications)

    ctx = _make_ctx()

    # 1. search_posts + normalization checks
    res_search = await provider.execute(
        XResearchQuery(capability=XCapability.SEARCH_POSTS, query="ai agents"), ctx
    )
    assert len(res_search.posts) == 2
    p_rich, p_missing = res_search.posts
    assert p_rich.post_id == "1900000000000000101"
    assert p_rich.author_user_id == "9007199254740993"
    assert p_rich.text == "Complete untruncated note tweet text"
    assert p_rich.metrics.view_count == 98765
    assert p_rich.metrics.like_count == 17
    assert {r.relation for r in p_rich.referenced_posts} == {"replied_to", "quoted", "reposted"}
    assert len(p_rich.media) == 1
    assert p_rich.media[0].media_type == "photo"
    assert p_rich.media[0].width is None
    assert p_rich.media[0].height is None
    assert p_rich.media[0].alt_text == "Diagram alt text"
    assert len(res_search.evidence_refs) == 2

    # Missing metrics remain None (never fabricated as 0) and are recorded in missing_fields
    assert p_missing.metrics.like_count is None
    assert p_missing.metrics.reply_count is None
    assert p_missing.metrics.repost_count is None
    assert p_missing.metrics.view_count is None
    assert "metrics.view_count" in p_missing.missing_fields
    assert "metrics.like_count" in p_missing.missing_fields

    # 2. get_post
    res_post = await provider.execute(
        XResearchQuery(capability=XCapability.GET_POST, post_id="1900000000000000101"), ctx
    )
    assert len(res_post.posts) == 1
    assert res_post.posts[0].post_id == "1900000000000000101"

    # 3. get_user (by username & by id)
    res_user = await provider.execute(
        XResearchQuery(capability=XCapability.GET_USER, username="@alice_dev"), ctx
    )
    assert len(res_user.users) == 1
    assert res_user.users[0].user_id == "9007199254740993"
    assert captured_calls["get_user_by_screen_name"] == "alice_dev"

    res_user_id = await provider.execute(
        XResearchQuery(capability=XCapability.GET_USER, user_id="9007199254740993"), ctx
    )
    assert res_user_id.users[0].username == "alice_dev"
    assert captured_calls["get_user_by_id"] == "9007199254740993"

    # 4. search_users
    res_susers = await provider.execute(
        XResearchQuery(capability=XCapability.SEARCH_USERS, query="alice"), ctx
    )
    assert len(res_susers.users) == 1

    # 5. get_user_timeline
    res_tl = await provider.execute(
        XResearchQuery(capability=XCapability.GET_USER_TIMELINE, username="alice_dev"), ctx
    )
    assert len(res_tl.posts) == 1
    assert captured_calls["get_user_tweets"][0] == "9007199254740993"

    # 6. get_replies
    res_replies = await provider.execute(
        XResearchQuery(capability=XCapability.GET_REPLIES, post_id="1900000000000000101"), ctx
    )
    assert [p.post_id for p in res_replies.posts] == ["1900000000000000103"]

    # 7. get_quotes (emulated via search_tweet with quoted_tweet_id:{post_id})
    res_quotes = await provider.execute(
        XResearchQuery(capability=XCapability.GET_QUOTES, post_id="1900000000000000101"), ctx
    )
    assert captured_calls["search_tweet"][0] == "quoted_tweet_id:1900000000000000101"
    assert captured_calls["search_tweet"][1] == "Latest"
    assert res_quotes.coverage.source_query_kind == "twifork_quotes_search_emulated"

    # 8. get_trends (MUST pass retry=False!)
    res_trends = await provider.execute(
        XResearchQuery(capability=XCapability.GET_TRENDS, query="news"), ctx
    )
    assert captured_calls["get_trends"] == ("news", 20, False)
    assert len(res_trends.trends) == 1
    assert res_trends.trends[0].name == "#AI"
    assert res_trends.trends[0].post_volume == 12500

    # 9. get_home_timeline
    res_home = await provider.execute(
        XResearchQuery(capability=XCapability.GET_HOME_TIMELINE, product="Latest"), ctx
    )
    assert len(res_home.posts) == 1

    # 10. get_bookmarks
    res_bm = await provider.execute(XResearchQuery(capability=XCapability.GET_BOOKMARKS), ctx)
    assert len(res_bm.posts) == 1

    # 11. get_lists
    res_lists = await provider.execute(XResearchQuery(capability=XCapability.GET_LISTS), ctx)
    assert res_lists.coverage.returned_count == 1
    assert "list:1900000000000000555:Core AI" in res_lists.warnings

    # 12. get_communities
    res_comm = await provider.execute(XResearchQuery(capability=XCapability.GET_COMMUNITIES), ctx)
    assert len(res_comm.posts) == 1

    # 13. get_notifications
    res_notif = await provider.execute(
        XResearchQuery(capability=XCapability.GET_NOTIFICATIONS, query="Mentions"), ctx
    )
    assert captured_calls["get_notifications"][0] == "Mentions"
    assert len(res_notif.posts) == 1
    assert len(res_notif.users) == 1

    # Ensure client.http.aclose() was called for every execute()
    assert closed_count == 14
    await sample_client.http.aclose()


@pytest.mark.asyncio
async def test_pagination_loop_detection_mid_error_and_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = TwiForkProvider(
        cookie_provider=lambda ctx: VALID_COOKIES,
        egress_policy=_make_policy(),
        inner_transport_factory=lambda: httpx.MockTransport(lambda req: httpx.Response(200, json={})),
    )
    sample_client = twikit.Client(language="ja", impersonate=None, captcha_solver=None)
    t1 = _make_tweet_obj(sample_client, post_id="1900000000000000201", note_full_text="Page 1")
    t2 = _make_tweet_obj(sample_client, post_id="1900000000000000202", note_full_text="Page 2")
    t3 = _make_tweet_obj(sample_client, post_id="1900000000000000203", note_full_text="Page 3")

    # 1. Multi-page pagination bounded by max_pages
    async def fetch_p3() -> Result[Tweet]:
        return Result([t3], None, "cursor_4")

    async def fetch_p2() -> Result[Tweet]:
        return Result([t2], fetch_p3, "cursor_3")

    async def fake_search_multi(self: Any, *args: Any, **kwargs: Any) -> Result[Tweet]:
        return Result([t1], fetch_p2, "cursor_2")

    monkeypatch.setattr(twikit.Client, "search_tweet", fake_search_multi)
    res_multi = await provider.execute(
        XResearchQuery(
            capability=XCapability.SEARCH_POSTS,
            query="multi",
            budget=XQueryBudget(max_pages=2, max_posts=10),
        ),
        _make_ctx(),
    )
    assert [p.post_id for p in res_multi.posts] == ["1900000000000000201", "1900000000000000202"]
    assert res_multi.coverage.pages_read == 2
    assert res_multi.coverage.partial is True
    assert res_multi.coverage.truncated_reason == "max_pages_reached"
    assert res_multi.coverage.next_cursor == "cursor_3"

    # 2. Cursor loop detection
    async def fetch_loop() -> Result[Tweet]:
        return Result([t2], fetch_loop, "cursor_loop")

    async def fake_search_loop(self: Any, *args: Any, **kwargs: Any) -> Result[Tweet]:
        return Result([t1], fetch_loop, "cursor_loop")

    monkeypatch.setattr(twikit.Client, "search_tweet", fake_search_loop)
    res_loop = await provider.execute(
        XResearchQuery(
            capability=XCapability.SEARCH_POSTS,
            query="loop",
            budget=XQueryBudget(max_pages=5, max_posts=10),
        ),
        _make_ctx(),
    )
    assert res_loop.coverage.partial is True
    assert res_loop.coverage.truncated_reason == "cursor_loop_detected"
    assert "cursor_loop_detected" in res_loop.warnings

    # 3. Upstream failure mid-pagination attaches partial_result to XProviderError
    async def fetch_p2_rate_limited() -> Result[Tweet]:
        raise twikit_errors.TooManyRequests(
            f"rate limited with auth_token={VALID_COOKIES['auth_token']}",
            headers={"x-rate-limit-reset": "1799999999"},
        )

    async def fake_search_mid_fail(self: Any, *args: Any, **kwargs: Any) -> Result[Tweet]:
        return Result([t1], fetch_p2_rate_limited, "cursor_2")

    monkeypatch.setattr(twikit.Client, "search_tweet", fake_search_mid_fail)
    with pytest.raises(XProviderError) as mid_err:
        await provider.execute(
            XResearchQuery(
                capability=XCapability.SEARCH_POSTS,
                query="midfail",
                budget=XQueryBudget(max_pages=3, max_posts=10),
            ),
            _make_ctx(),
        )
    assert mid_err.value.code == XErrorCode.RATE_LIMITED
    assert mid_err.value.rate_limit_reset == 1799999999
    assert VALID_COOKIES["auth_token"] not in mid_err.value.message
    assert mid_err.value.partial_result is not None
    assert len(mid_err.value.partial_result.posts) == 1
    assert mid_err.value.partial_result.coverage.partial is True

    # 4. Mid-pagination cancellation returns partial XQueryResult with truncated_reason="cancelled"
    cancel_ev = asyncio.Event()

    async def fake_search_cancel_after_p1(self: Any, *args: Any, **kwargs: Any) -> Result[Tweet]:
        cancel_ev.set()
        return Result([t1], fetch_p2, "cursor_2")

    monkeypatch.setattr(twikit.Client, "search_tweet", fake_search_cancel_after_p1)
    res_cancelled = await provider.execute(
        XResearchQuery(
            capability=XCapability.SEARCH_POSTS,
            query="cancel",
            budget=XQueryBudget(max_pages=3, max_posts=10),
        ),
        _make_ctx(cancel_event=cancel_ev),
    )
    assert len(res_cancelled.posts) == 1
    assert res_cancelled.coverage.partial is True
    assert res_cancelled.coverage.truncated_reason == "cancelled"
    await sample_client.http.aclose()


def test_error_classification_and_cookie_redaction() -> None:
    cases: list[tuple[BaseException, XErrorCode, int | None]] = [
        (twikit_errors.Unauthorized("401 bad token"), XErrorCode.AUTH_EXPIRED, 401),
        (twikit_errors.Forbidden("403 forbidden"), XErrorCode.FORBIDDEN, 403),
        (
            twikit_errors.TooManyRequests("429", headers={"x-rate-limit-reset": "1800000123"}),
            XErrorCode.RATE_LIMITED,
            429,
        ),
        (twikit_errors.AccountSuspended("suspended"), XErrorCode.ACCOUNT_SUSPENDED, 403),
        (twikit_errors.AccountLocked("locked"), XErrorCode.ACCOUNT_LOCKED, 403),
        (twikit_errors.UnlockUnavailable("unlock unavailable", "captcha_disabled"), XErrorCode.ACCOUNT_LOCKED, 403),
        (twikit_errors.InvalidSession("invalid session"), XErrorCode.NEEDS_REAUTH, 401),
        (twikit_errors.NotFound("not found"), XErrorCode.NOT_FOUND, 404),
        (twikit_errors.TweetNotAvailable("gone"), XErrorCode.NOT_FOUND, 404),
        (twikit_errors.UserNotFound("no user"), XErrorCode.NOT_FOUND, 404),
        (twikit_errors.ServerError("503"), XErrorCode.UPSTREAM_ERROR, 500),
        (json.JSONDecodeError("bad json", "{", 0), XErrorCode.PARSE_ERROR, None),
        (KeyError("legacy"), XErrorCode.PROVIDER_CHANGED, None),
        (TypeError("unexpected none"), XErrorCode.PROVIDER_CHANGED, None),
    ]
    for exc, expected_code, expected_status in cases:
        mapped = classify_twifork_error(exc, capability=XCapability.SEARCH_POSTS, cookies=VALID_COOKIES)
        assert mapped.code == expected_code
        assert mapped.http_status == expected_status
        assert mapped.provider_id == "twifork"
        if isinstance(exc, twikit_errors.TooManyRequests):
            assert mapped.rate_limit_reset == 1800000123

    # Verify cookie values are NEVER exposed in error messages
    leaky = twikit_errors.Unauthorized(
        f"auth failed auth_token={VALID_COOKIES['auth_token']} ct0={VALID_COOKIES['ct0']}"
    )
    sanitized = classify_twifork_error(leaky, cookies=VALID_COOKIES)
    assert VALID_COOKIES["auth_token"] not in sanitized.message
    assert VALID_COOKIES["ct0"] not in sanitized.message
    assert "[REDACTED]" in sanitized.message


@pytest.mark.asyncio
async def test_write_helper_gated_by_enable_write_capabilities(monkeypatch: pytest.MonkeyPatch) -> None:
    provider_ro = TwiForkProvider(
        cookie_provider=lambda ctx: VALID_COOKIES,
        egress_policy=_make_policy(),
        inner_transport_factory=lambda: httpx.MockTransport(lambda req: httpx.Response(200, json={})),
    )
    with pytest.raises(XProviderError) as err_ro:
        await provider_ro.execute_write(
            XCapability.WRITE_CREATE_POST,
            {"text": "hello"},
            _make_ctx(write_scope_granted=True),
        )
    assert err_ro.value.code == XErrorCode.BLOCKED_POLICY

    provider_rw = TwiForkProvider(
        cookie_provider=lambda ctx: VALID_COOKIES,
        egress_policy=_make_policy(),
        inner_transport_factory=lambda: httpx.MockTransport(lambda req: httpx.Response(200, json={})),
        enable_write_capabilities=True,
    )
    assert XCapability.WRITE_CREATE_POST in provider_rw.supported_capabilities()

    async def fake_create_tweet(self: Any, text: str = "", **kwargs: Any) -> Any:
        return SimpleNamespace(id="1900000000000000999")

    monkeypatch.setattr(twikit.Client, "create_tweet", fake_create_tweet)
    res = await provider_rw.execute_write(
        XCapability.WRITE_CREATE_POST,
        {"text": "approved post"},
        _make_ctx(write_scope_granted=True),
    )
    assert res == {"post_id": "1900000000000000999", "capability": "write_create_post"}

@pytest.mark.asyncio
async def test_p1_2_twifork_registers_cookies_with_core_secret_redactor() -> None:
    unique_auth = "twifork_auth_secret_p1_2_xyz987"
    unique_ct0 = "twifork_ct0_secret_p1_2_abc654"
    provider = TwiForkProvider(
        cookie_provider=lambda ctx: {"auth_token": unique_auth, "ct0": unique_ct0},
        egress_policy=_make_policy(),
        inner_transport_factory=lambda: httpx.MockTransport(lambda req: httpx.Response(200, json={})),
    )
    cookies = await provider._load_cookies(_make_ctx(), capability=XCapability.SEARCH_POSTS)
    assert cookies["auth_token"] == unique_auth
    redacted = redact_core_secrets(f"leak auth={unique_auth} ct0={unique_ct0}")
    assert unique_auth not in redacted
    assert unique_ct0 not in redacted


@pytest.mark.asyncio
async def test_p1_5_p1_6_p2_5_twifork_cancelled_generic_errors_write_attestation_and_verify_fence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. P1-5: CancelledError -> CANCELLED
    cancelled = classify_twifork_error(asyncio.CancelledError(), capability=XCapability.SEARCH_POSTS)
    assert cancelled.code == XErrorCode.CANCELLED

    # 2. P1-5: Generic TwitterException inspects message for 403 / 429 / challenge / captcha
    assert (
        classify_twifork_error(twikit_errors.TwitterException("status 403 forbidden by WAF")).code
        == XErrorCode.FORBIDDEN
    )
    assert (
        classify_twifork_error(twikit_errors.TwitterException("HTTP 429 rate limit hit")).code
        == XErrorCode.RATE_LIMITED
    )
    assert (
        classify_twifork_error(twikit_errors.TwitterException("Cloudflare captcha challenge required")).code
        == XErrorCode.CHALLENGE_OR_CAPTCHA
    )

    # 3. P1-6: execute_write enforces written_permission_attested and user_consent_attested
    provider_rw = TwiForkProvider(
        cookie_provider=lambda ctx: VALID_COOKIES,
        egress_policy=_make_policy(),
        inner_transport_factory=lambda: httpx.MockTransport(lambda req: httpx.Response(200, json={})),
        enable_write_capabilities=True,
    )
    ctx_no_perm = XExecutionContext(
        tenant_id="tenant-r2",
        owner_id="owner-1",
        written_permission_attested=False,
        user_consent_attested=True,
        read_scope_granted=True,
        write_scope_granted=True,
    )
    with pytest.raises(XProviderError) as err_perm:
        await provider_rw.execute_write(XCapability.WRITE_CREATE_POST, {"text": "hi"}, ctx_no_perm)
    assert err_perm.value.code == XErrorCode.BLOCKED_POLICY

    ctx_no_consent = XExecutionContext(
        tenant_id="tenant-r2",
        owner_id="owner-1",
        written_permission_attested=True,
        user_consent_attested=False,
        read_scope_granted=True,
        write_scope_granted=True,
    )
    with pytest.raises(XProviderError) as err_consent:
        await provider_rw.execute_write(XCapability.WRITE_CREATE_POST, {"text": "hi"}, ctx_no_consent)
    assert err_consent.value.code == XErrorCode.BLOCKED_POLICY

    # 4. P2-5: Post-request run fence check in verify_session
    fence_calls = 0

    class _PostStaleCtx(XExecutionContext):
        def check_run_fence(self) -> None:
            nonlocal fence_calls
            fence_calls += 1
            if fence_calls >= 2:
                raise XProviderError(XErrorCode.STALE_RUN_FENCE, "lease superseded mid-verify")

    async def fake_user(self: Any) -> Any:
        return SimpleNamespace(id="9007199254740993", screen_name="alice_dev")

    monkeypatch.setattr(twikit.Client, "user", fake_user)
    post_stale_ctx = _PostStaleCtx(
        tenant_id="tenant-r2",
        owner_id="owner-1",
        written_permission_attested=True,
        user_consent_attested=True,
        read_scope_granted=True,
    )
    with pytest.raises(XProviderError) as err_fence:
        await provider_rw.verify_session(post_stale_ctx)
    assert err_fence.value.code == XErrorCode.STALE_RUN_FENCE
    assert fence_calls == 2
