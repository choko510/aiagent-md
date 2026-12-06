"""Wave 3 Gate integration tests: Persistent Goal, Zero-LLM Idle Heartbeat, Autonomous Radar, and Notification Intelligence (BE-16..22)."""

from __future__ import annotations

from aiagent_automation.persistent_goal import (
    DeterministicHeartbeatLoop,
    GoalState,
    HeartbeatAction,
    PersistentGoal,
)
from aiagent_event_ingestion.notification_intelligence import (
    DeliveryAction,
    NotificationCandidate,
    NotificationIntelligenceEngine,
    NotificationIntent,
)
from aiagent_intelligence.autonomous_radar import (
    AutonomousDiscoveryPlanner,
    DiscoverySource,
    EventOrderingGuard,
)


def test_be16_17_22_persistent_goal_zero_llm_idle_dedup_budget_stop_and_restart_recovery() -> None:
    loop = DeterministicHeartbeatLoop()
    goal = PersistentGoal(
        goal_id="pg-1",
        tenant_id="t1",
        objective="Track GPU price drops",
        budget_micro_usd=500,
        next_eval_epoch=100.0,
    )

    # First material state change dispatches 1 task with 0 heartbeat LLM calls
    d1 = loop.evaluate_tick(
        goal=goal, worker_id="w1", now_epoch=100.0, state_fingerprint="fp-1", logical_event_key="ev-1"
    )
    assert d1.action == HeartbeatAction.DISPATCH_TASK and d1.llm_calls == 0 and d1.task_id is not None

    # Active task blocks overlapping dispatch
    d_overlap = loop.evaluate_tick(
        goal=goal, worker_id="w1", now_epoch=101.0, state_fingerprint="fp-2", logical_event_key="ev-2"
    )
    assert d_overlap.action == HeartbeatAction.SKIP_ACTIVE_TASK and d_overlap.llm_calls == 0

    loop.complete_task(goal, cost_micro_usd=250, progress_delta=0.4, next_eval_epoch=200.0)

    # Duplicate logical event generates 0 tasks
    d_dup = loop.evaluate_tick(
        goal=goal, worker_id="w1", now_epoch=200.0, state_fingerprint="fp-1", logical_event_key="ev-1"
    )
    assert d_dup.action == HeartbeatAction.SKIP_DUPLICATE_EVENT and d_dup.llm_calls == 0

    # Idle heartbeat (unchanged fingerprint) makes 0 LLM calls and 0 dispatches
    d_idle = loop.evaluate_tick(goal=goal, worker_id="w1", now_epoch=150.0, state_fingerprint="fp-1")
    assert d_idle.action == HeartbeatAction.NOOP_IDLE and d_idle.llm_calls == 0

    # Simulate process restart via snapshot recovery
    snap = goal.to_snapshot()
    recovered_goal = PersistentGoal.from_snapshot(snap)
    loop2 = DeterministicHeartbeatLoop()
    d2 = loop2.evaluate_tick(
        goal=recovered_goal, worker_id="w2", now_epoch=205.0, state_fingerprint="fp-2", logical_event_key="ev-2"
    )
    assert d2.action == HeartbeatAction.DISPATCH_TASK
    loop2.complete_task(recovered_goal, cost_micro_usd=250, progress_delta=0.4, next_eval_epoch=300.0)

    # Budget exhaustion prevents any further dispatch
    d_budget = loop2.evaluate_tick(
        goal=recovered_goal, worker_id="w2", now_epoch=305.0, state_fingerprint="fp-3", logical_event_key="ev-3"
    )
    assert d_budget.action == HeartbeatAction.SLEEP_BUDGET_EXHAUSTED
    assert recovered_goal.state == GoalState.SLEEPING_BUDGET

    # Stop / Cancel prevents unauthorized dispatches
    recovered_goal.revise(budget_micro_usd=2000)
    recovered_goal.cancel()
    d_stop = loop2.evaluate_tick(
        goal=recovered_goal, worker_id="w2", now_epoch=310.0, state_fingerprint="fp-4", logical_event_key="ev-4"
    )
    assert d_stop.action == HeartbeatAction.SKIP_STOPPED


def test_be18_19_20_autonomous_radar_discovery_ordering_and_watch_approval() -> None:
    planner = AutonomousDiscoveryPlanner(max_sources=2)
    planner.cache_evidence("https://cached.example", "ev-cached-1")
    plan = planner.build_plan(
        goal_id="pg-1",
        candidates=[
            DiscoverySource("s1", "https://a.example", 0.9, frozenset({"tech"})),
            DiscoverySource("s2", "https://a.example", 0.8, frozenset({"tech"})),  # duplicate URL
            DiscoverySource("s3", "https://spam.example", 0.95, frozenset({"spam"})),
            DiscoverySource("s4", "https://cached.example", 0.85, frozenset({"tech"})),
            DiscoverySource("s5", "https://b.example", 0.7, frozenset({"tech"})),
        ],
        excluded_tags=frozenset({"spam"}),
    )
    assert [s.source_id for s in plan.selected_sources] == ["s1", "s5"]
    assert plan.excluded_sources == ("s3",)
    assert plan.reused_evidence_ids == ("ev-cached-1",)
    assert planner.authorize_watch_modification(approved_by_human=False) is False
    assert planner.authorize_watch_modification(approved_by_human=True) is True

    guard = EventOrderingGuard()
    assert guard.accept(stream_id="st1", event_id="e1", sequence=10) is True
    assert guard.accept(stream_id="st1", event_id="e1", sequence=11) is False  # duplicate id
    assert guard.accept(stream_id="st1", event_id="e2", sequence=9) is False  # out-of-order
    assert guard.accept(stream_id="st1", event_id="e3", sequence=11) is True


def test_be21_notification_intelligence_required_invariant_quiet_hours_and_dest_isolation() -> None:
    eng = NotificationIntelligenceEngine(quiet_start_hour=23, quiet_end_hour=7, suppress_threshold=0.8)

    # User-required notification is NEVER suppressed even with learned_suppress_score=0.99 during quiet hours
    req = NotificationCandidate(
        notification_id="n-req",
        tenant_id="t1",
        destination_id="telegram:1",
        dedup_key="k-req",
        intent=NotificationIntent.OPPORTUNITY,
        title="Critical alert",
        body="Price target hit",
        created_epoch=100.0,
        user_required=True,
        learned_suppress_score=0.99,
    )
    d_req = eng.evaluate(req, now_epoch=100.0, local_hour=2)
    assert d_req.action == DeliveryAction.DELIVER_NOW and d_req.suppression_reason is None

    # Non-required during quiet hours goes to digest
    opt = NotificationCandidate(
        notification_id="n-opt",
        tenant_id="t1",
        destination_id="telegram:1",
        dedup_key="k-opt",
        intent=NotificationIntent.OPPORTUNITY,
        title="News",
        body="Summary",
        created_epoch=100.0,
    )
    d_opt = eng.evaluate(opt, now_epoch=100.0, local_hour=2)
    assert d_opt.action == DeliveryAction.DEFER_DIGEST
    assert len(eng.flush_digest(tenant_id="t1", destination_id="telegram:1")) == 1

    # Duplicate key suppressed on same destination, delivered on separate destination
    d_dup = eng.evaluate(opt, now_epoch=105.0, local_hour=12)
    assert d_dup.action == DeliveryAction.SUPPRESS and d_dup.suppression_reason == "duplicate_for_destination"

    opt_other_dest = NotificationCandidate(
        notification_id="n-opt-2",
        tenant_id="t1",
        destination_id="web:2",
        dedup_key="k-opt",
        intent=NotificationIntent.OPPORTUNITY,
        title="News",
        body="Summary",
        created_epoch=105.0,
    )
    assert eng.evaluate(opt_other_dest, now_epoch=105.0, local_hour=12).action == DeliveryAction.DELIVER_NOW
