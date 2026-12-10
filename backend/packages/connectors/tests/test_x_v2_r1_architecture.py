"""R1 unit tests: Unified X Provider architecture, contracts, router, circuit breaker, and Sentinel transport."""

from __future__ import annotations

import httpx
import pytest
from aiagent_connectors.x_v2 import (
    OfficialXApiV2Provider,
    SentinelEgressPolicy,
    SentinelHttpxTransport,
    XCapability,
    XCapabilityHealth,
    XConnectionState,
    XConnectionStatus,
    XCoverageReport,
    XErrorCode,
    XExecutionContext,
    XPostObservation,
    XProviderError,
    XProviderRegistry,
    XProviderRouter,
    XPublicMetrics,
    XQueryResult,
    XReferencedPost,
    XResearchQuery,
    dedupe_posts_preserving_relations,
    filter_posts_utc_half_open,
    is_valid_x_snowflake_id,
)


class _StubProvider:
    def __init__(
        self,
        provider_id: str,
        *,
        caps: frozenset[XCapability],
        requires_written_permission: bool = True,
        exc: XProviderError | None = None,
    ) -> None:
        self._provider_id = provider_id
        self._caps = caps
        self._req_perm = requires_written_permission
        self._exc = exc
        self.calls = 0

    @property
    def provider_id(self):  # type: ignore[no-untyped-def]
        return self._provider_id

    @property
    def provider_version(self) -> str:
        return "1.0.0-stub"

    @property
    def requires_written_permission(self) -> bool:
        return self._req_perm

    def supported_capabilities(self) -> frozenset[XCapability]:
        return self._caps

    async def verify_session(self, ctx: XExecutionContext) -> XConnectionStatus:
        return XConnectionStatus(provider_id=self._provider_id, state=XConnectionState.CONNECTED_READ_ONLY)

    async def execute(self, query: XResearchQuery, ctx: XExecutionContext) -> XQueryResult:
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        post = XPostObservation(
            post_id="1900000000000000001",  # > 2^53
            author_user_id="9007199254740993",  # 2^53 + 1
            text="hello",
            created_at="2026-12-10T01:00:00Z",
            retrieved_at="2026-12-10T02:00:00Z",
            source_url="https://x.com/i/web/status/1900000000000000001",
            provider_id=self._provider_id,
            provider_version="1.0.0-stub",
        )
        return XQueryResult(
            posts=(post,),
            coverage=XCoverageReport(
                complete=True,
                partial=False,
                returned_count=1,
                pages_read=1,
                provider_id=self._provider_id,
                provider_version="1.0.0-stub",
                source_query_kind="stub",
            ),
        )


def test_snowflake_id_preserves_gt_2_53_and_rejects_invalid() -> None:
    assert is_valid_x_snowflake_id("1900000000000000001")
    assert is_valid_x_snowflake_id("9007199254740993")
    assert not is_valid_x_snowflake_id("0")
    assert not is_valid_x_snowflake_id("abc")
    assert not is_valid_x_snowflake_id("")
    # Missing metrics remain None (never fabricated as 0)
    m = XPublicMetrics()
    assert m.like_count is None
    assert m.view_count is None


def test_dedupe_preserves_relations_and_distinct_same_text_posts() -> None:
    p1 = XPostObservation(
        post_id="1900000000000000001",
        author_user_id="12345",
        text="same text",
        retrieved_at="2026-12-10T00:00:00Z",
        source_url="https://x.com/i/web/status/1900000000000000001",
        referenced_posts=(XReferencedPost(relation="quoted", post_id="1800000000000000001"),),
        provider_id="twifork",
        provider_version="2.5.0",
    )
    p1_dup = p1.model_copy(
        update={"referenced_posts": (XReferencedPost(relation="replied_to", post_id="1800000000000000002"),)}
    )
    p2_same_text = p1.model_copy(
        update={
            "post_id": "1900000000000000002",
            "source_url": "https://x.com/i/web/status/1900000000000000002",
        }
    )
    deduped, count = dedupe_posts_preserving_relations([p1, p1_dup, p2_same_text])
    assert count == 1
    assert len(deduped) == 2
    assert len(deduped[0].referenced_posts) == 2


def test_utc_half_open_interval_filter() -> None:
    base = XPostObservation(
        post_id="1900000000000000001",
        author_user_id="12345",
        created_at="2026-12-10T00:00:00Z",
        retrieved_at="2026-12-10T01:00:00Z",
        source_url="https://x.com/i/web/status/1900000000000000001",
        provider_id="twifork",
        provider_version="2.5.0",
    )
    at_end = base.model_copy(update={"post_id": "1900000000000000002", "created_at": "2026-12-10T02:00:00Z"})
    before_start = base.model_copy(update={"post_id": "1900000000000000003", "created_at": "2026-12-09T23:59:59Z"})
    missing_ts = base.model_copy(update={"post_id": "1900000000000000004", "created_at": None})

    kept, dropped = filter_posts_utc_half_open(
        [base, at_end, before_start, missing_ts],
        start_time="2026-12-10T00:00:00Z",
        end_time="2026-12-10T02:00:00Z",
    )
    assert dropped == 2
    assert [p.post_id for p in kept] == ["1900000000000000001", "1900000000000000004"]


@pytest.mark.asyncio
async def test_router_blocks_without_written_permission_and_never_falls_back_on_429() -> None:
    reg = XProviderRegistry()
    tf = _StubProvider(
        "twifork",
        caps=frozenset({XCapability.SEARCH_POSTS}),
        exc=XProviderError(XErrorCode.RATE_LIMITED, "429", provider_id="twifork", http_status=429),
    )
    ts = _StubProvider("twscrape", caps=frozenset({XCapability.SEARCH_POSTS}))
    reg.register(tf, enabled_by_default=True)
    reg.register(ts, enabled_by_default=True)
    router = XProviderRouter(reg)

    # 1. Fail-closed without written permission
    ctx_no_perm = XExecutionContext(
        tenant_id="t1",
        owner_id="u1",
        written_permission_attested=False,
        user_consent_attested=True,
        read_scope_granted=True,
    )
    with pytest.raises(XProviderError) as err:
        await router.execute(XResearchQuery(capability=XCapability.SEARCH_POSTS, query="ai"), ctx_no_perm)
    assert err.value.code == XErrorCode.BLOCKED_POLICY
    assert tf.calls == 0 and ts.calls == 0

    # 2. 429 MUST NOT fall back to twscrape
    ctx_ok = XExecutionContext(
        tenant_id="t1",
        owner_id="u1",
        written_permission_attested=True,
        user_consent_attested=True,
        read_scope_granted=True,
    )
    with pytest.raises(XProviderError) as err2:
        await router.execute(XResearchQuery(capability=XCapability.SEARCH_POSTS, query="ai", purpose="chat"), ctx_ok)
    assert err2.value.code == XErrorCode.RATE_LIMITED
    assert tf.calls == 1
    assert ts.calls == 0


@pytest.mark.asyncio
async def test_router_purpose_selection_and_allowed_sdk_failover() -> None:
    reg = XProviderRegistry()
    tf = _StubProvider("twifork", caps=frozenset({XCapability.SEARCH_POSTS}))
    ts = _StubProvider(
        "twscrape",
        caps=frozenset({XCapability.SEARCH_POSTS}),
        exc=XProviderError(XErrorCode.PROVIDER_CHANGED, "gql drift", provider_id="twscrape"),
    )
    reg.register(tf, enabled_by_default=True)
    reg.register(ts, enabled_by_default=True)
    router = XProviderRouter(reg)
    ctx = XExecutionContext(
        tenant_id="t1",
        owner_id="u1",
        written_permission_attested=True,
        user_consent_attested=True,
        read_scope_granted=True,
    )
    # Deep research tries twscrape first; PROVIDER_CHANGED allows failover to twifork
    res = await router.execute(
        XResearchQuery(capability=XCapability.SEARCH_POSTS, query="ai", purpose="deep_research"), ctx
    )
    assert ts.calls == 1
    assert tf.calls == 1
    assert res.coverage.provider_id == "twifork"
    assert (
        reg.circuit_breaker.health_map("twscrape", frozenset({XCapability.SEARCH_POSTS}))["search_posts"]
        == XCapabilityHealth.PROVIDER_CHANGED
    )


@pytest.mark.asyncio
async def test_official_x_api_backward_compatibility() -> None:
    async def fake_fetch(query: XResearchQuery, ctx: XExecutionContext) -> dict:
        return {
            "data": [
                {
                    "id": "1900000000000000099",
                    "author_id": "9007199254740999",
                    "text": "official api tweet",
                    "created_at": "2026-12-10T01:00:00Z",
                    "public_metrics": {"like_count": 7},
                }
            ],
            "meta": {"next_token": "tok_2"},
        }

    provider = OfficialXApiV2Provider(transport_fetch=fake_fetch)
    ctx = XExecutionContext(
        tenant_id="t1",
        owner_id="u1",
        user_consent_attested=True,
        read_scope_granted=True,
        credential_ref="cred_oauth_1",
    )
    res = await provider.execute(XResearchQuery(capability=XCapability.SEARCH_POSTS, query="test"), ctx)
    assert len(res.posts) == 1
    assert res.posts[0].post_id == "1900000000000000099"
    assert res.posts[0].metrics.like_count == 7
    assert res.posts[0].metrics.view_count is None
    assert res.coverage.partial is True
    assert res.coverage.next_cursor == "tok_2"
    assert len(res.evidence_refs) == 1


@pytest.mark.asyncio
async def test_sentinel_httpx_transport_blocks_disallowed_hosts_and_redirects() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/redirect-evil":
            return httpx.Response(302, headers={"location": "https://evil.example.com/steal"})
        return httpx.Response(200, json={"ok": True})

    policy = SentinelEgressPolicy(permit_verifier=lambda t, m, h, p: True)
    transport = SentinelHttpxTransport(httpx.MockTransport(handler), policy, provider_id="twifork", tenant_id="t1")
    async with httpx.AsyncClient(transport=transport) as client:
        ok = await client.get("https://api.x.com/graphql/test")
        assert ok.status_code == 200

        with pytest.raises(XProviderError) as err1:
            await client.get("https://evil.example.com/exfil")
        assert err1.value.code == XErrorCode.SENTINEL_DENIED

        with pytest.raises(XProviderError) as err2:
            await client.get("https://127.0.0.1/admin")
        assert err2.value.code == XErrorCode.SENTINEL_DENIED

        with pytest.raises(XProviderError) as err3:
            await client.get("https://x.com/redirect-evil")
        assert err3.value.code == XErrorCode.SENTINEL_DENIED
