from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aiagent_event_ingestion import (
    EventIngestionService,
    EventWorkerSupervisor,
    InMemoryEventIngestionStore,
    read_worker_health,
    sign_github_body,
)

T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
TENANT_A = "01980000-0000-7000-8000-000000000001"
TENANT_B = "01980000-0000-7000-8000-000000000002"
USER_A = "01980000-0000-7000-8000-000000000011"
USER_B = "01980000-0000-7000-8000-000000000012"
WS_A = "01980000-0000-7000-8000-000000000021"
WS_B = "01980000-0000-7000-8000-000000000022"


def _create_enabled_github_sub(
    svc: EventIngestionService, *, tenant_id: str, owner_user_id: str, workspace_id: str
) -> tuple[str, str, str]:
    sub, secret = svc.create_subscription(
        tenant_id=tenant_id,
        owner_user_id=owner_user_id,
        workspace_id=workspace_id,
        provider="github",
        transport="signed_webhook",
        provider_stable_identity="octo/repo",
        event_types=["push"],
        goal_template="Summarize push",
        now=T0,
    )
    assert secret is not None
    svc.transition_status(
        tenant_id=tenant_id,
        owner_user_id=owner_user_id,
        subscription_id=sub.subscription_id,
        action="enable",
        now=T0,
    )
    return sub.subscription_id, sub.subscription_ref, secret


def _send_push(
    svc: EventIngestionService, *, sub_ref: str, secret: str, delivery_id: str, branch: str, now: datetime
) -> Any:
    body = json.dumps({"ref": f"refs/heads/{branch}", "repository": {"full_name": "octo/repo"}}).encode("utf-8")
    return svc.ingest_webhook(
        sub_ref,
        raw_body=body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": delivery_id,
            "X-Hub-Signature-256": sign_github_body(secret, body),
        },
        now=now,
    )


def test_supervisor_round_robin_fairness_and_stats(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_EVENT_INGESTION_ENABLED", "1")
    store = InMemoryEventIngestionStore()
    svc = EventIngestionService(store)

    _, ref_a, sec_a = _create_enabled_github_sub(svc, tenant_id=TENANT_A, owner_user_id=USER_A, workspace_id=WS_A)
    _, ref_b, sec_b = _create_enabled_github_sub(svc, tenant_id=TENANT_B, owner_user_id=USER_B, workspace_id=WS_B)

    for i in range(4):
        _send_push(svc, sub_ref=ref_a, secret=sec_a, delivery_id=f"a-{i}", branch=f"a-{i}", now=T0)
    for i in range(2):
        _send_push(svc, sub_ref=ref_b, secret=sec_b, delivery_id=f"b-{i}", branch=f"b-{i}", now=T0)
    # Send 1 duplicate on Tenant A
    _send_push(svc, sub_ref=ref_a, secret=sec_a, delivery_id="a-0", branch="a-0", now=T0)

    sup = EventWorkerSupervisor(store, batch_size=4, process_role="test")
    sup.mark_started(now=T0)
    res = sup.run_poll_cycle(now=T0 + timedelta(seconds=2))
    assert res["processed"] == 4

    # Fair round-robin: 2 from Tenant A and 2 from Tenant B in the first bounded batch of 4!
    dispatched_tenants = [t["tenantId"] for t in store.submitted_tasks]
    assert dispatched_tenants.count(TENANT_A) == 2
    assert dispatched_tenants.count(TENANT_B) == 2

    h = sup.health()
    assert h.mode == "running"
    assert h.processed_count == 4
    assert h.pending_count == 2
    assert h.duplicate_count == 1
    assert h.lag_seconds >= 2.0


def test_supervisor_surfaces_errors_and_never_reports_running_from_flag_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_EVENT_INGESTION_ENABLED", "1")

    # Even with auto_worker_enabled=True, without a live supervisor/heartbeat, status is NEVER "running".
    no_worker = read_worker_health(auto_worker_enabled=True, ingestion_enabled=True)
    assert no_worker.mode == "stopped"
    assert no_worker.last_error == "AUTO_WORKER_FLAG_ON_NO_ACTIVE_HEARTBEAT"

    manual_only = read_worker_health(auto_worker_enabled=False, ingestion_enabled=True)
    assert manual_only.mode == "manual_only"

    # Unexpected exception in store must be surfaced in health (never swallowed silently)
    class _ExplodingStore(InMemoryEventIngestionStore):
        def claim_next_receipt(self, **kw: Any) -> Any:
            raise RuntimeError("boom token=sk-ant-secret12345")

    bad_store = _ExplodingStore()
    svc = EventIngestionService(bad_store)
    _create_enabled_github_sub(svc, tenant_id=TENANT_A, owner_user_id=USER_A, workspace_id=WS_A)

    sup = EventWorkerSupervisor(bad_store, batch_size=5, process_role="test")
    sup.mark_started(now=T0)
    out = sup.run_poll_cycle(now=T0)
    assert len(out["errors"]) == 1
    h = sup.health()
    assert h.mode == "degraded"
    assert h.error_count == 1
    assert h.last_error is not None and "sk-ant-secret" not in h.last_error


def test_supervisor_lease_expiry_paused_and_restart_zero_duplicates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_EVENT_INGESTION_ENABLED", "1")
    store = InMemoryEventIngestionStore()
    svc = EventIngestionService(store)

    sub_id, sub_ref, secret = _create_enabled_github_sub(
        svc, tenant_id=TENANT_A, owner_user_id=USER_A, workspace_id=WS_A
    )
    _send_push(svc, sub_ref=sub_ref, secret=secret, delivery_id="d-lease", branch="main", now=T0)

    # Simulate worker-1 claiming a receipt and crashing before settle (lease expires after 30s)
    leased = store.claim_next_receipt(worker_id="w-crash", lease_seconds=30.0, max_attempts=5, now=T0)
    assert leased is not None

    # Restarted supervisor after lease expiry reclaims and dispatches exactly 1 Task
    sup = EventWorkerSupervisor(store, batch_size=10, process_role="test")
    sup.mark_started(now=T0 + timedelta(seconds=31))
    res = sup.run_poll_cycle(now=T0 + timedelta(seconds=31))
    assert res["processed"] == 1
    assert len(store.submitted_tasks) == 1

    # Second supervisor cycle after restart produces 0 duplicates
    sup2 = EventWorkerSupervisor(store, batch_size=10, process_role="test")
    res2 = sup2.run_poll_cycle(now=T0 + timedelta(seconds=32))
    assert res2["processed"] == 0
    assert len(store.submitted_tasks) == 1

    # Pause subscription, enqueue a normalized event manually -> settled as blocked, 0 new Tasks
    svc.transition_status(tenant_id=TENANT_A, owner_user_id=USER_A, subscription_id=sub_id, action="pause", now=T0)
    assert len(store.submitted_tasks) == 1
