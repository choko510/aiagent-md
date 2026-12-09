"""Wave 8 Gate tests: Security Preflight, Host Resource Governor, Fault Injection, Restore Incarnation, and Observability (BE-55..59)."""

from __future__ import annotations

from aiagent_core.recovery_observability import (
    CostLatencyRecord,
    ObservabilityCostTracer,
    RestoreIncarnationFence,
    evaluate_production_preflight,
)
from aiagent_core.resource_governor import (
    AdmissionAction,
    HostResourceGovernor,
    HostTelemetry,
    ResourceLimits,
)


def test_be55_production_preflight_fail_closed_without_kvm_or_sentinel() -> None:
    rep = evaluate_production_preflight(
        profile="production",
        kvm_attested=False,
        sentinel_reachable=True,
        rls_enabled=True,
        production_hard_off_intact=True,
    )
    assert rep.passed is False and "kvm_isolation_attestation" in rep.missing_requirements

    rep_ok = evaluate_production_preflight(
        profile="production",
        kvm_attested=True,
        sentinel_reachable=True,
        rls_enabled=True,
        production_hard_off_intact=True,
    )
    assert rep_ok.passed is True


def test_be56_resource_governor_admission_backpressure_leak_oom_and_idle_shutdown() -> None:
    gov = HostResourceGovernor(
        ResourceLimits(
            max_ram_mb=4096,
            ram_high_watermark_pct=85.0,
            max_cpu_pct=90.0,
            max_queue_depth=10,
            max_open_fds=500,
            max_worker_rss_mb=512,
            leak_monotonic_samples=4,
            idle_shutdown_seconds=120.0,
        )
    )
    assert gov.admit(HostTelemetry(used_ram_mb=1024, cpu_pct=20.0, queue_depth=2, open_fds=100)).allowed is True
    assert (
        gov.admit(HostTelemetry(used_ram_mb=3600, cpu_pct=20.0, queue_depth=2, open_fds=100)).action
        == AdmissionAction.REJECT_MEMORY_PRESSURE
    )
    assert (
        gov.admit(HostTelemetry(used_ram_mb=1024, cpu_pct=20.0, queue_depth=10, open_fds=100)).action
        == AdmissionAction.REJECT_QUEUE_FULL
    )

    # Monotonic leak detection triggers recycle on 4th strictly increasing sample
    assert gov.record_worker_sample(worker_id="w-leak", rss_mb=100, now_epoch=10.0) is False
    assert gov.record_worker_sample(worker_id="w-leak", rss_mb=140, now_epoch=20.0) is False
    assert gov.record_worker_sample(worker_id="w-leak", rss_mb=180, now_epoch=30.0) is False
    assert gov.record_worker_sample(worker_id="w-leak", rss_mb=220, now_epoch=40.0) is True

    # Idle shutdown detection
    assert gov.idle_workers_to_shutdown(now_epoch=200.0) == ["w-leak"]

    # Drain mode blocks all admissions
    gov.enter_drain()
    assert (
        gov.admit(HostTelemetry(used_ram_mb=512, cpu_pct=5.0, queue_depth=0, open_fds=20)).action
        == AdmissionAction.REJECT_DRAINING
    )


def test_be57_58_59_restore_incarnation_fence_duplicate_revocation_and_observability() -> None:
    fence = RestoreIncarnationFence(incarnation=1)
    ok, _ = fence.admit_mutation(worker_incarnation=1, lease_id="L1", idempotency_key="op-1")
    assert ok is True

    # Duplicate delivery rejected
    dup_ok, dup_reason = fence.admit_mutation(worker_incarnation=1, lease_id="L1", idempotency_key="op-1")
    assert dup_ok is False and "duplicate" in dup_reason

    # Revoked lease rejected
    fence.revoke_lease("L1")
    rev_ok, rev_reason = fence.admit_mutation(worker_incarnation=1, lease_id="L1", idempotency_key="op-2")
    assert rev_ok is False and "revoked" in rev_reason

    # Backup/restore bumps incarnation and rejects stale pre-restore worker
    new_inc = fence.bump_incarnation_on_restore()
    assert new_inc == 2
    stale_ok, stale_reason = fence.admit_mutation(worker_incarnation=1, lease_id="L2", idempotency_key="op-3")
    assert stale_ok is False and "stale incarnation" in stale_reason

    # Observability tracer
    tracer = ObservabilityCostTracer()
    tracer.record(
        CostLatencyRecord(
            "t1",
            llm_calls=2,
            input_tokens=500,
            output_tokens=200,
            cached_tokens=300,
            cost_micro_usd=120,
            latency_ms=80.0,
        )
    )
    tracer.record(
        CostLatencyRecord(
            "t2",
            llm_calls=1,
            input_tokens=300,
            output_tokens=100,
            cached_tokens=250,
            cost_micro_usd=50,
            latency_ms=40.0,
        )
    )
    summary = tracer.summary()
    assert summary["count"] == 2 and summary["total_llm_calls"] == 3 and summary["total_cost_micro_usd"] == 170
