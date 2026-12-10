"""Tests for R6: X Connector 2.0 Autonomous Monitoring & Event Integration."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aiagent_connectors.credentials import CredentialVaultCrypto
from aiagent_connectors.x_v2.auth_lifecycle import (
    MonitoringStopEvent,
    XAccountLifecycleManager,
)
from aiagent_connectors.x_v2.contracts import (
    XCapability,
    XConnectionState,
    XConnectionStatus,
    XCoverageReport,
    XErrorCode,
    XExecutionContext,
    XPostObservation,
    XProviderError,
    XProviderId,
    XQueryResult,
    XReferencedPost,
    XResearchQuery,
)
from aiagent_connectors.x_v2.port import XProviderRegistry, XProviderRouter
from aiagent_event_ingestion.adapters import XConnectorPollAdapter
from aiagent_event_ingestion.contracts import CursorState, EventValidationError, Subscription
from aiagent_event_ingestion.x_v2_monitor import (
    InMemoryXMonitorStateStore,
    XAutonomousMonitorService,
    XMonitorNotification,
    XMonitorTaskRequest,
    XProviderReadClient,
    validate_monitor_transport,
)

# ---------------------------------------------------------------------------
# Test Doubles
# ---------------------------------------------------------------------------


class FakeXProvider:
    """Controllable XProviderPort implementation for monitoring tests."""

    def __init__(
        self,
        provider_id: XProviderId = "twifork",
        *,
        handler: Callable[[XResearchQuery, XExecutionContext], XQueryResult | Awaitable[XQueryResult]] | None = None,
    ) -> None:
        self._provider_id = provider_id
        self._handler = handler
        self.received_queries: list[XResearchQuery] = []

    @property
    def provider_id(self) -> XProviderId:
        return self._provider_id

    @property
    def provider_version(self) -> str:
        return "test-2.0.0"

    @property
    def requires_written_permission(self) -> bool:
        return self._provider_id in {"twifork", "twscrape"}

    def supported_capabilities(self) -> frozenset[XCapability]:
        return frozenset(
            {
                XCapability.SESSION_VERIFY,
                XCapability.SEARCH_POSTS,
                XCapability.GET_USER_TIMELINE,
                XCapability.GET_REPLIES,
                XCapability.GET_POST,
            }
        )

    async def verify_session(self, ctx: XExecutionContext) -> XConnectionStatus:
        del ctx
        return XConnectionStatus(
            provider_id=self._provider_id,
            state=XConnectionState.CONNECTED_READ_ONLY,
            connected_account_id="999000111",
            connected_username="verified_user",
            read_enabled=True,
            write_enabled=False,
        )

    async def execute(self, query: XResearchQuery, ctx: XExecutionContext) -> XQueryResult:
        self.received_queries.append(query)
        if self._handler is None:
            return _make_result((), provider_id=self._provider_id)
        out = self._handler(query, ctx)
        if asyncio.iscoroutine(out) or isinstance(out, Awaitable):
            return await out
        return out


def _make_ctx(
    *,
    tenant_id: str = "tenant-1",
    owner_id: str = "owner-1",
    workspace_id: str = "default",
    run_id: str = "run-1",
    run_lease_epoch: int = 1,
    expected_lease_epoch: int = 1,
) -> XExecutionContext:
    return XExecutionContext(
        tenant_id=tenant_id,
        owner_id=owner_id,
        workspace_id=workspace_id,
        run_id=run_id,
        run_lease_epoch=run_lease_epoch,
        expected_lease_epoch=expected_lease_epoch,
        written_permission_attested=True,
        written_permission_ref="perm-ref-1",
        user_consent_attested=True,
        read_scope_granted=True,
        write_scope_granted=False,
        credential_ref="cred-ref-1",
    )


def _make_post(
    post_id: str,
    author_user_id: str,
    text: str,
    *,
    author_username: str | None = "alice",
    created_at: str = "2026-12-10T10:00:00Z",
    conversation_id: str | None = None,
    referenced_posts: tuple[XReferencedPost, ...] = (),
    provider_id: XProviderId = "twifork",
) -> XPostObservation:
    return XPostObservation(
        post_id=post_id,
        author_user_id=author_user_id,
        author_username=author_username,
        text=text,
        created_at=created_at,
        retrieved_at="2026-12-10T10:01:00Z",
        source_url=f"https://x.com/i/status/{post_id}",
        conversation_id=conversation_id,
        referenced_posts=referenced_posts,
        provider_id=provider_id,
        provider_version="test-2.0.0",
    )


def _make_result(
    posts: tuple[XPostObservation, ...],
    *,
    provider_id: XProviderId = "twifork",
    complete: bool = True,
    partial: bool = False,
    next_cursor: str | None = None,
    truncated_reason: str | None = None,
) -> XQueryResult:
    return XQueryResult(
        posts=posts,
        coverage=XCoverageReport(
            complete=complete,
            partial=partial,
            returned_count=len(posts),
            pages_read=1,
            next_cursor=next_cursor,
            truncated_reason=truncated_reason,
            provider_id=provider_id,
            provider_version="test-2.0.0",
            source_query_kind="test_poll",
        ),
    )


def _make_router(*providers: FakeXProvider) -> XProviderRouter:
    registry = XProviderRegistry()
    for p in providers:
        registry.register(p, enabled_by_default=True)
    return XProviderRouter(registry)


# ---------------------------------------------------------------------------
# 1. Explicit Polling Transports (Never Disguised as Streaming)
# ---------------------------------------------------------------------------


def test_rejects_filtered_stream_and_connector_stream_transports() -> None:
    for forbidden in ("x_filtered_stream", "connector_stream", "unknown_transport"):
        with pytest.raises(XProviderError) as exc_info:
            validate_monitor_transport(forbidden)
        assert exc_info.value.code == XErrorCode.UNSUPPORTED_TRANSPORT

    provider = FakeXProvider("twifork")
    router = _make_router(provider)

    with pytest.raises(XProviderError) as exc_client:
        XProviderReadClient(router, _make_ctx(), transport="x_filtered_stream")
    assert exc_client.value.code == XErrorCode.UNSUPPORTED_TRANSPORT

    service = XAutonomousMonitorService(router=router)
    with pytest.raises(XProviderError) as exc_sub:
        service.start_subscription(
            tenant_id="tenant-1",
            owner_id="owner-1",
            monitor_kind="keyword_watch",
            transport="x_filtered_stream",
            query="aiagent",
        )
    assert exc_sub.value.code == XErrorCode.UNSUPPORTED_TRANSPORT

    for valid in ("x_twifork_poll", "x_twscrape_poll", "x_official_poll"):
        assert validate_monitor_transport(valid) == valid


# ---------------------------------------------------------------------------
# 2. All 4 Monitor Kinds Firing Agent Tasks & Notifications
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_all_four_monitor_kinds_dispatch_tasks_and_notifications() -> None:
    now = datetime(2026, 12, 10, 10, 5, 0, tzinfo=UTC)
    tasks_received: list[XMonitorTaskRequest] = []
    notifs_received: list[XMonitorNotification] = []

    def handler(query: XResearchQuery, _ctx: XExecutionContext) -> XQueryResult:
        assert query.purpose == "monitoring"
        if query.capability == XCapability.GET_USER_TIMELINE:
            return _make_result((_make_post("1002", "424242", "Release v2 is live!"),))
        if query.capability == XCapability.GET_REPLIES:
            reply_post = _make_post(
                "2002",
                "777777",
                "Awesome update!",
                conversation_id="2000",
                referenced_posts=(XReferencedPost(relation="replied_to", post_id="2000"),),
            )
            return _make_result((reply_post,))
        if query.query == "incident_keyword":
            return _make_result((_make_post("3001", "888888", "Seeing incident_keyword in us-east"),))
        # topic_spike: 3 unique authors within window
        return _make_result(
            (
                _make_post("4001", "111", "topic_x trending #1", created_at="2026-12-10T10:01:00Z"),
                _make_post("4002", "222", "topic_x trending #2", created_at="2026-12-10T10:02:00Z"),
                _make_post("4003", "333", "topic_x trending #3", created_at="2026-12-10T10:03:00Z"),
            )
        )

    provider = FakeXProvider("twifork", handler=handler)
    service = XAutonomousMonitorService(
        router=_make_router(provider),
        task_dispatcher=tasks_received.append,
        notification_emitter=notifs_received.append,
        clock=lambda: now,
    )
    ctx = _make_ctx()

    sub_kw = service.start_subscription(
        tenant_id="tenant-1",
        owner_id="owner-1",
        monitor_kind="keyword_watch",
        transport="x_twifork_poll",
        query="incident_keyword",
        interval_s=60.0,
    )
    sub_acct = service.start_subscription(
        tenant_id="tenant-1",
        owner_id="owner-1",
        monitor_kind="account_posts",
        transport="x_twifork_poll",
        target_user_id="424242",
        interval_s=60.0,
    )
    sub_rep = service.start_subscription(
        tenant_id="tenant-1",
        owner_id="owner-1",
        monitor_kind="post_replies",
        transport="x_twifork_poll",
        target_post_id="2000",
        interval_s=60.0,
    )
    sub_spike = service.start_subscription(
        tenant_id="tenant-1",
        owner_id="owner-1",
        monitor_kind="topic_spike",
        transport="x_twifork_poll",
        query="topic_x",
        spike_window_s=900.0,
        spike_author_threshold=3,
        interval_s=60.0,
    )

    out_kw = await service.poll_once(sub_kw.subscription_id, ctx, now=now)
    out_acct = await service.poll_once(sub_acct.subscription_id, ctx, now=now)
    out_rep = await service.poll_once(sub_rep.subscription_id, ctx, now=now)
    out_spike = await service.poll_once(sub_spike.subscription_id, ctx, now=now)

    for outcome in (out_kw, out_acct, out_rep, out_spike):
        assert outcome.polled is True
        assert outcome.acquired_lease is True
        assert outcome.is_realtime_stream is False
        assert outcome.delivery_mode == "polling"
        assert len(outcome.tasks_dispatched) == 1
        assert len(outcome.notifications_emitted) == 1
        assert outcome.events[0].is_realtime_stream is False
        assert outcome.events[0].delivery_mode == "polling"
        status = service.get_status(outcome.subscription_id)
        assert status.is_realtime_stream is False
        assert status.delivery_mode == "polling"

    assert len(tasks_received) == 4
    assert len(notifs_received) == 4
    assert out_spike.events[0].metadata["uniqueAuthorCount"] == 3


# ---------------------------------------------------------------------------
# 3. Stable User ID Check (Handle Rename / Reassignment Protection)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_account_posts_stable_user_id_blocks_handle_reassignment_mismatch() -> None:
    tasks_received: list[XMonitorTaskRequest] = []
    # Post claims the old @handle "official_brand" but belongs to a DIFFERENT numeric user_id!
    impostor_post = _make_post(
        "5001",
        "9999999",
        "Fake announcement from reassigned handle",
        author_username="official_brand",
    )
    provider = FakeXProvider("twifork", handler=lambda _q, _c: _make_result((impostor_post,)))
    service = XAutonomousMonitorService(
        router=_make_router(provider),
        task_dispatcher=tasks_received.append,
    )

    # Rejects @handle at subscription creation time.
    with pytest.raises(EventValidationError):
        service.start_subscription(
            tenant_id="tenant-1",
            owner_id="owner-1",
            monitor_kind="account_posts",
            target_user_id="@official_brand",
        )

    sub = service.start_subscription(
        tenant_id="tenant-1",
        owner_id="owner-1",
        monitor_kind="account_posts",
        target_user_id="1234567",
        display_hint="@official_brand",
    )
    outcome = await service.poll_once(sub.subscription_id, _make_ctx())
    assert outcome.posts_fetched == 1
    assert outcome.posts_dropped_identity_mismatch == 1
    assert len(outcome.tasks_dispatched) == 0
    assert len(outcome.notifications_emitted) == 0
    assert len(tasks_received) == 0


# ---------------------------------------------------------------------------
# 4. Cursor Persistence Across Restart + Gap Recording (Delayed & Partial)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cursor_persistence_across_restart_and_gap_recording() -> None:
    t0 = datetime(2026, 12, 10, 10, 0, 0, tzinfo=UTC)
    t1_delayed = t0 + timedelta(seconds=300)  # > 2 * 60s interval -> POLL_DELAYED gap
    t2_partial = t1_delayed + timedelta(seconds=60)

    call_idx = 0

    def handler(_query: XResearchQuery, _ctx: XExecutionContext) -> XQueryResult:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            return _make_result((_make_post("100", "42", "post 100"), _make_post("101", "42", "post 101")))
        if call_idx == 2:
            # Includes already-seen 101 plus new 102 after worker restart + delay
            return _make_result((_make_post("101", "42", "post 101"), _make_post("102", "42", "post 102")))
        # Call 3: partial/truncated page with pagination cursor
        return _make_result(
            (_make_post("103", "42", "post 103"),),
            complete=False,
            partial=True,
            next_cursor="cursor_page_2",
            truncated_reason="max_posts_reached",
        )

    provider = FakeXProvider("twifork", handler=handler)
    router = _make_router(provider)
    dispatched: list[XMonitorTaskRequest] = []

    store1 = InMemoryXMonitorStateStore(clock=lambda: t0)
    service1 = XAutonomousMonitorService(
        router=router,
        store=store1,
        task_dispatcher=dispatched.append,
        clock=lambda: t0,
    )
    sub = service1.start_subscription(
        tenant_id="tenant-1",
        owner_id="owner-1",
        monitor_kind="account_posts",
        target_user_id="42",
        interval_s=60.0,
    )
    out1 = await service1.poll_once(sub.subscription_id, _make_ctx(), now=t0)
    assert [t.event.post_id for t in out1.tasks_dispatched] == ["100", "101"]
    assert out1.cursor.latest_seen_post_id == "101"

    # Simulate process restart via JSON snapshot -> brand new store & service instance.
    snapshot = store1.snapshot_json()
    store2 = InMemoryXMonitorStateStore.from_snapshot_json(snapshot, clock=lambda: t1_delayed)
    service2 = XAutonomousMonitorService(
        router=router,
        store=store2,
        task_dispatcher=dispatched.append,
        clock=lambda: t1_delayed,
    )

    out2 = await service2.poll_once(sub.subscription_id, _make_ctx(), now=t1_delayed)
    assert [t.event.post_id for t in out2.tasks_dispatched] == ["102"]
    assert out2.duplicates_skipped == 1
    assert out2.cursor.latest_seen_post_id == "102"
    assert any(g.reason == "POLL_DELAYED" and g.actual_delay_s == 300.0 for g in out2.cursor.gap_records)

    out3 = await service2.poll_once(sub.subscription_id, _make_ctx(), now=t2_partial)
    assert [t.event.post_id for t in out3.tasks_dispatched] == ["103"]
    assert out3.cursor.pagination_cursor == "cursor_page_2"
    # Durable watermark is preserved on partial page (still 102 until complete).
    assert out3.cursor.latest_seen_post_id == "102"
    assert any(g.reason == "max_posts_reached" for g in out3.cursor.gap_records)


# ---------------------------------------------------------------------------
# 5. Deduplication on Poll + Replay + Multi-Page Overlap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deduplication_across_poll_multipage_overlap_and_replay() -> None:
    pages = [
        _make_result(
            (_make_post("7001", "55", "alpha"), _make_post("7002", "55", "beta")),
            complete=False,
            partial=True,
            next_cursor="page2",
        ),
        # Multi-page overlap repeats 7002 and adds 7003
        _make_result(
            (_make_post("7002", "55", "beta"), _make_post("7003", "55", "gamma")),
            complete=True,
            partial=False,
        ),
        # Replay repeats 7001, 7002, 7003
        _make_result(
            (
                _make_post("7001", "55", "alpha"),
                _make_post("7002", "55", "beta"),
                _make_post("7003", "55", "gamma"),
            ),
            complete=True,
            partial=False,
        ),
    ]
    idx = 0

    def handler(_q: XResearchQuery, _c: XExecutionContext) -> XQueryResult:
        nonlocal idx
        res = pages[idx]
        idx += 1
        return res

    dispatched: list[XMonitorTaskRequest] = []
    service = XAutonomousMonitorService(
        router=_make_router(FakeXProvider("twifork", handler=handler)),
        task_dispatcher=dispatched.append,
    )
    sub = service.start_subscription(
        tenant_id="tenant-1",
        owner_id="owner-1",
        monitor_kind="keyword_watch",
        query="overlap_test",
    )

    out1 = await service.poll_once(sub.subscription_id, _make_ctx())
    out2 = await service.poll_once(sub.subscription_id, _make_ctx())
    out3 = await service.poll_once(sub.subscription_id, _make_ctx())

    assert [t.event.post_id for t in out1.tasks_dispatched] == ["7001", "7002"]
    assert [t.event.post_id for t in out2.tasks_dispatched] == ["7003"]
    assert out2.duplicates_skipped == 1
    assert out3.tasks_dispatched == []
    assert out3.duplicates_skipped == 3
    assert [t.event.post_id for t in dispatched] == ["7001", "7002", "7003"]


# ---------------------------------------------------------------------------
# 6. Multi-Worker Contention Control
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_worker_contention_only_one_acquires_lease_and_dispatches() -> None:
    fetch_started = asyncio.Event()
    release_fetch = asyncio.Event()

    async def slow_handler(_q: XResearchQuery, _c: XExecutionContext) -> XQueryResult:
        fetch_started.set()
        await release_fetch.wait()
        return _make_result((_make_post("8001", "99", "concurrent event"),))

    dispatched: list[XMonitorTaskRequest] = []
    service = XAutonomousMonitorService(
        router=_make_router(FakeXProvider("twifork", handler=slow_handler)),
        task_dispatcher=dispatched.append,
    )
    sub = service.start_subscription(
        tenant_id="tenant-1",
        owner_id="owner-1",
        monitor_kind="keyword_watch",
        query="race",
    )

    task_w1 = asyncio.create_task(service.poll_once(sub.subscription_id, _make_ctx(), worker_id="worker-1"))
    await fetch_started.wait()

    # Worker 2 polls while worker 1 holds the atomic lease.
    out_w2 = await service.poll_once(sub.subscription_id, _make_ctx(), worker_id="worker-2")
    release_fetch.set()
    out_w1 = await task_w1

    assert out_w1.acquired_lease is True
    assert len(out_w1.tasks_dispatched) == 1
    assert out_w2.acquired_lease is False
    assert out_w2.skipped_reason == "LEASE_HELD"
    assert len(out_w2.tasks_dispatched) == 0
    assert len(dispatched) == 1


# ---------------------------------------------------------------------------
# 7. Stop / Pause / Stale RunFence / Generation Change During In-Flight Poll
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation_kind", ["stop", "pause", "generation_bump", "stale_run_fence"])
async def test_in_flight_stop_pause_generation_or_stale_fence_fires_zero_tasks(mutation_kind: str) -> None:
    in_flight = asyncio.Event()
    proceed = asyncio.Event()
    current_epoch: dict[str, int] = {"run-1": 5}

    async def slow_handler(_q: XResearchQuery, _c: XExecutionContext) -> XQueryResult:
        in_flight.set()
        await proceed.wait()
        return _make_result((_make_post("9001", "77", "should never dispatch"),))

    dispatched: list[XMonitorTaskRequest] = []
    notifications: list[XMonitorNotification] = []
    service = XAutonomousMonitorService(
        router=_make_router(FakeXProvider("twifork", handler=slow_handler)),
        task_dispatcher=dispatched.append,
        notification_emitter=notifications.append,
        run_fence_epoch_provider=lambda run_id: current_epoch.get(run_id or ""),
    )
    sub = service.start_subscription(
        tenant_id="tenant-1",
        owner_id="owner-1",
        monitor_kind="keyword_watch",
        query="fence_test",
    )

    ctx = _make_ctx(run_id="run-1", run_lease_epoch=5, expected_lease_epoch=5)
    poll_task = asyncio.create_task(service.poll_once(sub.subscription_id, ctx))
    await in_flight.wait()

    if mutation_kind == "stop":
        service.stop_subscription(sub.subscription_id, reason="user_cancelled")
    elif mutation_kind == "pause":
        service.pause_subscription(sub.subscription_id, reason="user_paused")
    elif mutation_kind == "generation_bump":
        service.pause_subscription(sub.subscription_id)
        service.resume_subscription(sub.subscription_id)
    elif mutation_kind == "stale_run_fence":
        current_epoch["run-1"] = 6  # Lease epoch advanced while poll was in-flight!

    proceed.set()
    outcome = await poll_task

    assert len(outcome.tasks_dispatched) == 0
    assert len(outcome.notifications_emitted) == 0
    assert len(dispatched) == 0
    assert len(notifications) == 0
    assert outcome.skipped_reason is not None
    if mutation_kind == "stale_run_fence":
        assert outcome.skipped_reason == "STALE_RUN_FENCE"
    elif mutation_kind == "generation_bump":
        assert outcome.skipped_reason == "GENERATION_CHANGED"


# ---------------------------------------------------------------------------
# 8. R4 MonitoringStopEvent Coupling (Auth Expiry & Disconnect/Revoke)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_lifecycle_monitoring_stop_halts_polls_on_auth_expiry_and_revoke() -> None:
    crypto = CredentialVaultCrypto(keys={"k1": b"\x01" * 32}, active_key_id="k1")
    lifecycle = XAccountLifecycleManager(crypto=crypto)

    dispatched: list[XMonitorTaskRequest] = []
    provider_twifork = FakeXProvider(
        "twifork",
        handler=lambda _q, _c: _make_result((_make_post("6001", "111", "should not fire"),)),
    )
    provider_official = FakeXProvider(
        "official_x_api",
        handler=lambda _q, _c: _make_result(
            (_make_post("6002", "222", "other provider still active", provider_id="official_x_api"),),
            provider_id="official_x_api",
        ),
    )
    service = XAutonomousMonitorService(
        router=_make_router(provider_twifork, provider_official),
        task_dispatcher=dispatched.append,
    )
    service.attach_lifecycle_manager(lifecycle)

    # Start twifork subscription + an unrelated official_x_api subscription.
    sub_twifork = service.start_subscription(
        tenant_id="tenant-1",
        owner_id="owner-1",
        monitor_kind="keyword_watch",
        transport="x_twifork_poll",
        query="alpha",
    )
    sub_official = service.start_subscription(
        tenant_id="tenant-1",
        owner_id="owner-1",
        monitor_kind="keyword_watch",
        transport="x_official_poll",
        query="beta",
    )

    # Establish connected twifork account via R4 lifecycle manager.
    handoff = lifecycle.begin_handoff(
        "tenant-1",
        "owner-1",
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
    )
    await lifecycle.complete_handoff_and_validate(
        handoff_id=handoff.handoff_id,
        tenant_id="tenant-1",
        owner_id="owner-1",
        provider=provider_twifork,
        storage_state={
            "cookies": [
                {"name": "auth_token", "value": "tok_secret_1", "domain": ".x.com"},
                {"name": "ct0", "value": "ct0_secret_1", "domain": ".x.com"},
            ]
        },
    )

    # 1. Auth expiry emits MonitoringStopEvent(NEEDS_REAUTH) -> pauses twifork sub.
    await lifecycle.mark_auth_expired("tenant-1", "owner-1", "twifork", reason="session_401")
    assert service.get_subscription(sub_twifork.subscription_id).status == "paused"
    out_after_expiry = await service.poll_once(sub_twifork.subscription_id, _make_ctx())
    assert out_after_expiry.polled is False
    assert out_after_expiry.tasks_dispatched == []

    # Unrelated provider subscription remains active and polls normally.
    out_other = await service.poll_once(sub_official.subscription_id, _make_ctx())
    assert out_other.polled is True
    assert len(out_other.tasks_dispatched) == 1

    # 2. Disconnect/revoke emits MonitoringStopEvent(REVOKED) -> permanently stops twifork sub.
    await lifecycle.disconnect_and_revoke("tenant-1", "owner-1", "twifork", reason="user_disconnected")
    assert service.get_subscription(sub_twifork.subscription_id).status == "stopped"
    assert any(ev.new_state == XConnectionState.REVOKED for ev in service.received_stop_events)
    out_after_revoke = await service.poll_once(sub_twifork.subscription_id, _make_ctx())
    assert out_after_revoke.polled is False
    assert out_after_revoke.tasks_dispatched == []

    # Direct MonitoringStopEvent handling also works standalone.
    direct_stopped = service.handle_monitoring_stop(
        MonitoringStopEvent(
            tenant_id="tenant-1",
            owner_id="owner-1",
            workspace_id="default",
            provider_id="official_x_api",
            connected_account_id="999000111",
            reason="manual_revoke",
            new_state=XConnectionState.REVOKED,
            occurred_at="2026-12-10T10:10:00Z",
        )
    )
    assert direct_stopped == [sub_official.subscription_id]
    assert service.get_subscription(sub_official.subscription_id).status == "stopped"


# ---------------------------------------------------------------------------
# 9. Integration Test with Existing XConnectorPollAdapter via XProviderReadClient
# ---------------------------------------------------------------------------


def test_integration_with_existing_x_connector_poll_adapter() -> None:
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    posts = (
        _make_post("10001", "55555", "First timeline post", created_at="2026-12-10T11:50:00Z"),
        _make_post(
            "10002",
            "55555",
            "Quote post",
            created_at="2026-12-10T11:55:00Z",
            referenced_posts=(XReferencedPost(relation="quoted", post_id="9000"),),
        ),
    )
    provider = FakeXProvider("twifork", handler=lambda _q, _c: _make_result(posts))
    router = _make_router(provider)
    read_client = XProviderReadClient(router, _make_ctx(), transport="x_twifork_poll")
    assert read_client.is_realtime_stream is False
    assert read_client.delivery_mode == "polling"

    adapter = XConnectorPollAdapter(client=read_client, authenticated=True)
    sub = Subscription(
        subscription_id="sub-x-1",
        subscription_ref="ref-x-1",
        tenant_id="tenant-1",
        owner_user_id="owner-1",
        workspace_id="default",
        provider="x",
        transport="connector_poll",
        provider_stable_identity="55555",
        event_types=["post_created"],
        goal_template="Summarize new posts from account 55555",
        status="enabled",
        created_at=now,
        updated_at=now,
    )

    result1 = adapter.poll(sub, CursorState(), now=now)
    assert result1.coverage == "complete"
    assert result1.error_code is None
    assert [ev.native_event_id for ev in result1.events] == ["10001", "10002"]
    assert result1.events[1].post_kind == "quote"
    assert result1.next_cursor.since_id == "10002"
    assert len(provider.received_queries) == 1
    assert provider.received_queries[0].purpose == "monitoring"
    assert provider.received_queries[0].capability == XCapability.GET_USER_TIMELINE
    assert provider.received_queries[0].user_id == "55555"

    # Second poll with since_id="10002" filters out already-seen posts cleanly.
    result2 = adapter.poll(sub, result1.next_cursor, now=now + timedelta(seconds=60))
    assert result2.coverage == "complete"
    assert result2.events == []
    assert result2.next_cursor.since_id == "10002"


def test_read_client_maps_provider_auth_and_rate_limit_errors_for_poll_adapter() -> None:
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    sub = Subscription(
        subscription_id="sub-x-err",
        subscription_ref="ref-x-err",
        tenant_id="tenant-1",
        owner_user_id="owner-1",
        workspace_id="default",
        provider="x",
        transport="connector_poll",
        provider_stable_identity="55555",
        event_types=["post_created"],
        goal_template="Summarize new posts",
        status="enabled",
        created_at=now,
        updated_at=now,
    )

    def raise_auth(_q: XResearchQuery, _c: XExecutionContext) -> Any:
        raise XProviderError(XErrorCode.AUTH_EXPIRED, "cookie expired", provider_id="twifork")

    auth_client = XProviderReadClient(_make_router(FakeXProvider("twifork", handler=raise_auth)), _make_ctx())
    auth_res = XConnectorPollAdapter(client=auth_client, authenticated=True).poll(sub, CursorState(), now=now)
    assert auth_res.error_code == "AUTH_REQUIRED"
    assert auth_res.coverage == "unknown"

    def raise_rate(_q: XResearchQuery, _c: XExecutionContext) -> Any:
        raise XProviderError(XErrorCode.RATE_LIMITED, "429", provider_id="twifork", rate_limit_reset=120)

    rate_client = XProviderReadClient(_make_router(FakeXProvider("twifork", handler=raise_rate)), _make_ctx())
    rate_res = XConnectorPollAdapter(client=rate_client, authenticated=True).poll(sub, CursorState(), now=now)
    assert rate_res.error_code == "RATE_LIMITED"
    assert rate_res.retry_after_seconds == 120
    assert rate_res.coverage == "partial"


@pytest.mark.asyncio
async def test_poll_once_rejects_cross_tenant_context() -> None:
    """Regression for P2-2: poll_once must reject mismatched tenant_id or owner_id."""
    router = _make_router(FakeXProvider("twifork"))
    svc = XAutonomousMonitorService(router=router, store=InMemoryXMonitorStateStore())
    sub = svc.start_subscription(
        tenant_id="tenant-a",
        owner_id="owner-a",
        transport="x_twifork_poll",
        monitor_kind="keyword_watch",
        query="aiagent",
        purpose="monitoring",
        interval_s=60.0,
    )
    wrong_ctx = _make_ctx(tenant_id="tenant-b", owner_id="owner-a")
    with pytest.raises(XProviderError) as err:
        await svc.poll_once(sub.subscription_id, ctx=wrong_ctx, worker_id="w1")
    assert err.value.code == XErrorCode.TENANT_ISOLATION_VIOLATION
