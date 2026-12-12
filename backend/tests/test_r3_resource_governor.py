"""Comprehensive R3 tests for SPEC-GAP-0106: ResourceGovernor real-time admission,
stale pressure refresh, FD/CPU/queue/concurrency backpressure, lease safety,
low-memory tiers (2G/4G/8G/16G), Kanaria/ASR compatibility, and HostResourceGovernor unification.
"""

from __future__ import annotations

import dataclasses
import threading
import warnings

import pytest
from aiagent_core.resource_governor import (
    AdmissionAction,
    HostResourceGovernor,
    HostTelemetry,
    ResourceLimits,
)
from aiagent_core.resources import (
    RESOURCE_PROFILES,
    CgroupMemoryEvents,
    CgroupSnapshot,
    ProcessResourceSnapshot,
    ResourceExhaustedError,
    ResourceGovernor,
    ResourceSnapshot,
    active_resource_profile,
    active_resource_profile_name,
    check_profile_feasibility,
    db_pool_max_size,
)
from aiagent_multimodal.asr.admission import AsrAdmissionController
from aiagent_multimodal.asr.config import AsrConfig, AsrResourcePreset


def _make_snapshot(
    *,
    mem_ratio: float = 0.25,
    total_bytes: int = 4 * 1024**3,
    oom: int = 0,
    oom_kill: int = 0,
    open_fds: int = 32,
    fd_limit: int = 1024,
    cpu_pct: float | None = None,
    cpu_usage_usec: int | None = None,
    cpu_quota_us: int | None = 100_000,
    cpu_period_us: int | None = 100_000,
    rss_bytes: int = 64 * 1024**2,
) -> ResourceSnapshot:
    used = int(total_bytes * mem_ratio)
    return ResourceSnapshot(
        captured_at_epoch=1796515200.0,
        cgroup=CgroupSnapshot(
            available=True,
            version="v2",
            memory_current_bytes=used,
            memory_max_bytes=total_bytes,
            memory_events=CgroupMemoryEvents(oom=oom, oom_kill=oom_kill),
            cpu_usage_usec=cpu_usage_usec,
            cpu_quota_us=cpu_quota_us,
            cpu_period_us=cpu_period_us,
        ),
        process=ProcessResourceSnapshot(
            pid=12345,
            rss_bytes=rss_bytes,
            open_fds=open_fds,
            fd_limit=fd_limit,
            threads=4,
        ),
        host_mem_total_bytes=total_bytes,
        host_mem_available_bytes=max(0, total_bytes - used),
        memory_source="cgroup_v2",
        observed_ram_limit_bytes=total_bytes,
        cpu_pct=cpu_pct,
    )


# --------------------------------------------------------------------------- 1. Automatic stale refresh without /readyz
def test_admit_refreshes_stale_snapshot_without_readyz() -> None:
    calls = {"count": 0}
    state = {"snap": _make_snapshot(mem_ratio=0.25)}

    def provider() -> ResourceSnapshot:
        calls["count"] += 1
        return state["snap"]

    prof = dataclasses.replace(
        RESOURCE_PROFILES["development-4g"],
        sustained_samples=1,
        cooldown_s=5.0,
    )
    gov = ResourceGovernor(prof, snapshot_provider=provider, decision_max_age_s=1.0)

    # First admit() triggers initial snapshot evaluation without any /readyz call.
    lease1 = gov.admit("run", owner_key="u1", task_id="t1", run_id="r1", lease_epoch=1, now=100.0)
    assert calls["count"] == 1
    assert gov.release(lease1, run_id="r1", lease_epoch=1) is True

    # Within max_age_s=1.0s, admit() uses cached decision without re-polling snapshot_provider.
    state["snap"] = _make_snapshot(mem_ratio=0.92)
    lease2 = gov.admit("run", owner_key="u1", task_id="t2", run_id="r2", lease_epoch=1, now=100.5)
    assert calls["count"] == 1
    assert gov.release(lease2, run_id="r2", lease_epoch=1) is True

    # Once max_age_s has elapsed (t=101.5 > 100.0 + 1.0), admit() refreshes automatically and rejects!
    with pytest.raises(ResourceExhaustedError) as exc_info:
        gov.admit("run", owner_key="u1", task_id="t3", run_id="r3", lease_epoch=1, now=101.5)
    assert calls["count"] == 2
    assert exc_info.value.http_status == 429
    assert exc_info.value.pressure_level == "DRAINING"

    # When memory drops and cooldown passes, admit() refreshes and recovers automatically.
    state["snap"] = _make_snapshot(mem_ratio=0.30)
    # Step 1: DRAINING -> SOFT_PRESSURE (allows light 'run' class immediately)
    lease3 = gov.admit("run", owner_key="u1", task_id="t4", run_id="r4", lease_epoch=1, now=107.0)
    assert calls["count"] == 3
    assert gov.release(lease3, run_id="r4", lease_epoch=1) is True

    # Step 2: SOFT_PRESSURE -> NORMAL after another cooldown -> heavy 'browser' allowed again.
    lease4 = gov.admit("browser", owner_key="u1", task_id="t5", run_id="r5", lease_epoch=1, now=113.0)
    assert calls["count"] == 4
    assert gov.release(lease4, run_id="r5", lease_epoch=1) is True


def test_admit_triggers_emergency_stop_503_on_oom_without_readyz() -> None:
    state = {"snap": _make_snapshot(mem_ratio=0.40, oom=0)}
    prof = dataclasses.replace(RESOURCE_PROFILES["development-4g"], sustained_samples=3, cooldown_s=10.0)
    gov = ResourceGovernor(prof, snapshot_provider=lambda: state["snap"], decision_max_age_s=0.5)

    # Initial healthy call establishes oom baseline=0.
    lease = gov.admit("run", owner_key="u1", task_id="t1", run_id="r1", lease_epoch=1, now=10.0)
    gov.release(lease)

    # OOM event increments; next stale admit() immediately rejects with 503 EMERGENCY_STOP.
    state["snap"] = _make_snapshot(mem_ratio=0.60, oom=1)
    with pytest.raises(ResourceExhaustedError) as exc_info:
        gov.admit("run", owner_key="u1", task_id="t2", run_id="r2", lease_epoch=1, now=11.0)
    assert exc_info.value.http_status == 503
    assert exc_info.value.pressure_level == "EMERGENCY_STOP"


# --------------------------------------------------------------------------- 2. FD / CPU / Queue / Concurrency backpressure + recovery
def test_fd_pressure_rejects_and_recovers() -> None:
    state = {"snap": _make_snapshot(open_fds=900, fd_limit=1000)}
    prof = dataclasses.replace(RESOURCE_PROFILES["development-4g"], fd_pressure_ratio=0.85)
    gov = ResourceGovernor(prof, snapshot_provider=lambda: state["snap"], decision_max_age_s=0.0)

    with pytest.raises(ResourceExhaustedError) as exc_info:
        gov.admit("run", owner_key="u1", task_id="t1", run_id="r1", lease_epoch=1, now=10.0)
    assert exc_info.value.http_status == 429
    assert exc_info.value.reason == "FD_LIMIT_PRESSURE"

    # Drop open FDs below threshold -> recovers deterministically.
    state["snap"] = _make_snapshot(open_fds=200, fd_limit=1000)
    lease = gov.admit("run", owner_key="u1", task_id="t2", run_id="r2", lease_epoch=1, now=11.0)
    assert gov.release(lease) is True


def test_cpu_pressure_explicit_and_cgroup_delta_rejects_and_recovers() -> None:
    # A) Explicit cpu_pct
    state = {"snap": _make_snapshot(cpu_pct=94.5)}
    prof = dataclasses.replace(RESOURCE_PROFILES["standard-8g"], max_cpu_pct=90.0)
    gov = ResourceGovernor(prof, snapshot_provider=lambda: state["snap"], decision_max_age_s=0.0)

    with pytest.raises(ResourceExhaustedError) as exc_info:
        gov.admit("run", owner_key="u1", task_id="t1", run_id="r1", lease_epoch=1, now=10.0)
    assert exc_info.value.http_status == 429
    assert exc_info.value.reason == "CPU_PRESSURE_LIMIT"

    state["snap"] = _make_snapshot(cpu_pct=35.0)
    lease = gov.admit("run", owner_key="u1", task_id="t2", run_id="r2", lease_epoch=1, now=11.0)
    assert gov.release(lease) is True

    # B) Cgroup v2 cpu_usage_usec delta (1 core quota: 100ms/100ms)
    cg_state = {"snap": _make_snapshot(cpu_usage_usec=1_000_000, cpu_quota_us=100_000, cpu_period_us=100_000)}
    gov_cg = ResourceGovernor(prof, snapshot_provider=lambda: cg_state["snap"], decision_max_age_s=0.0)
    l1 = gov_cg.admit("run", owner_key="u1", task_id="t1", run_id="r1", lease_epoch=1, now=10.0)
    gov_cg.release(l1)

    # +950_000 usec over 1.0s on 1 core = 95% CPU >= 90% -> reject
    cg_state["snap"] = _make_snapshot(cpu_usage_usec=1_950_000, cpu_quota_us=100_000, cpu_period_us=100_000)
    with pytest.raises(ResourceExhaustedError, match="CPU_PRESSURE_LIMIT"):
        gov_cg.admit("run", owner_key="u1", task_id="t2", run_id="r2", lease_epoch=1, now=11.0)

    # +200_000 usec over 1.0s = 20% CPU -> recover
    cg_state["snap"] = _make_snapshot(cpu_usage_usec=2_150_000, cpu_quota_us=100_000, cpu_period_us=100_000)
    l2 = gov_cg.admit("run", owner_key="u1", task_id="t3", run_id="r3", lease_epoch=1, now=12.0)
    assert gov_cg.release(l2) is True


def test_queue_depth_and_concurrency_backpressure_and_recovery() -> None:
    gov = ResourceGovernor(
        RESOURCE_PROFILES["development-4g"],
        snapshot_provider=lambda: _make_snapshot(mem_ratio=0.20),
        decision_max_age_s=1.0,
    )
    # development-4g run: max_concurrency=2, max_per_owner=1, max_queue_depth=8
    gov.set_queue_depth("run", 8)
    with pytest.raises(ResourceExhaustedError, match="QUEUE_DEPTH_LIMIT:run"):
        gov.admit("run", owner_key="u1", task_id="t1", run_id="r1", lease_epoch=1, now=10.0)

    assert gov.increment_queue("run", -3) == 5
    assert gov.queue_depth("run") == 5
    l1 = gov.admit("run", owner_key="u1", task_id="t1", run_id="r1", lease_epoch=1, now=10.0)
    l2 = gov.admit("run", owner_key="u2", task_id="t2", run_id="r2", lease_epoch=1, now=10.0)
    with pytest.raises(ResourceExhaustedError, match="CLASS_CONCURRENCY_LIMIT:run"):
        gov.admit("run", owner_key="u3", task_id="t3", run_id="r3", lease_epoch=1, now=10.0)

    gov.release(l1)
    l3 = gov.admit("run", owner_key="u3", task_id="t3", run_id="r3", lease_epoch=1, now=10.0)
    gov.release(l2)
    gov.release(l3)
    assert gov.active_leases("run", now=10.0) == 0


# --------------------------------------------------------------------------- 3. Lease safety on exceptions & crash expiry
def test_lease_context_manager_releases_on_exception_and_expired_leases_reclaimed() -> None:
    gov = ResourceGovernor(
        RESOURCE_PROFILES["development-core-2g"],
        snapshot_provider=lambda: _make_snapshot(mem_ratio=0.20),
        decision_max_age_s=5.0,
    )
    # development-core-2g run: max_concurrency=1
    with pytest.raises(RuntimeError, match="boom"):
        with gov.lease("run", owner_key="u1", task_id="t1", run_id="r1", lease_epoch=1, now=100.0) as ls:
            assert ls.resource_class == "run"
            assert gov.active_leases("run", now=100.0) == 1
            raise RuntimeError("boom")

    # Slot must be cleanly released despite the exception.
    assert gov.active_leases("run", now=100.0) == 0

    # Simulate crashed worker that never called release() -> TTL expires at 105.0.
    leaked = gov.admit("run", owner_key="u1", task_id="t2", run_id="r2", lease_epoch=1, deadline_s=5.0, now=100.0)
    assert gov.active_leases("run", now=102.0) == 1

    # Renewing with wrong run_id fails; valid renew extends TTL.
    assert gov.renew_lease(leaked, extend_s=4.0, run_id="wrong", lease_epoch=1, now=102.0) is None
    renewed = gov.renew_lease(leaked, extend_s=4.0, run_id="r2", lease_epoch=1, now=102.0)
    assert renewed is not None and renewed.expires_at == pytest.approx(106.0)

    # Still blocked at t=105.5, reclaimed automatically at t=106.5.
    with pytest.raises(ResourceExhaustedError, match="CLASS_CONCURRENCY_LIMIT:run"):
        gov.admit("run", owner_key="u2", task_id="t3", run_id="r3", lease_epoch=1, now=105.5)

    reclaimed = gov.admit("run", owner_key="u2", task_id="t3", run_id="r3", lease_epoch=1, now=106.5)
    assert reclaimed.owner_key == "u2"
    gov.release(reclaimed)


def test_thread_safe_concurrent_admit_and_release() -> None:
    gov = ResourceGovernor(
        RESOURCE_PROFILES["standard-8g"],
        snapshot_provider=lambda: _make_snapshot(mem_ratio=0.20),
        decision_max_age_s=0.1,
    )
    errors: list[Exception] = []
    admitted = {"count": 0}
    lock = threading.Lock()

    def worker(idx: int) -> None:
        try:
            for j in range(10):
                try:
                    with gov.lease(
                        "tool",
                        owner_key=f"u{idx}",
                        task_id=f"t{idx}-{j}",
                        run_id=f"r{idx}-{j}",
                        lease_epoch=1,
                    ):
                        with lock:
                            admitted["count"] += 1
                except ResourceExhaustedError:
                    pass
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors
    assert admitted["count"] > 0
    assert gov.active_leases() == 0


# --------------------------------------------------------------------------- 4. Low-memory tiers (4G/8G/16G) & Kanaria/ASR
@pytest.mark.parametrize(
    ("env_name", "canonical", "expected_ram_mib", "expected_api_pool"),
    [
        ("core-2g", "development-core-2g", 2048, 4),
        ("development-4g", "development-4g", 4096, 8),
        ("standard-4g", "development-4g", 4096, 8),
        ("standard-8g", "standard-8g", 8192, 16),
        ("expanded-8g", "standard-8g", 8192, 16),
        ("expanded-16g", "expanded-16g", 16384, 24),
        ("standard-16g", "expanded-16g", 16384, 24),
    ],
)
def test_memory_tiers_2g_4g_8g_16g_profiles_and_feasibility(
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
    canonical: str,
    expected_ram_mib: int,
    expected_api_pool: int,
) -> None:
    monkeypatch.setenv("AIAGENT_RESOURCE_PROFILE", env_name)
    assert active_resource_profile_name() == canonical
    prof = active_resource_profile()
    assert prof.total_ram_mib == expected_ram_mib
    assert db_pool_max_size("api") == expected_api_pool

    snap_fit = _make_snapshot(mem_ratio=0.25, total_bytes=expected_ram_mib * 1024 * 1024)
    feas = check_profile_feasibility(prof, snap_fit)
    assert feas.feasible is True
    assert feas.action == "ok"


def test_low_memory_4g_8g_and_kanaria_asr_admission_coexistence(monkeypatch: pytest.MonkeyPatch) -> None:
    # Low-resource Kanaria/ASR preset works alongside ResourceGovernor 4GB profile without conflict.
    monkeypatch.setenv("AIAGENT_RESOURCE_PROFILE", "development-4g")
    gov = ResourceGovernor(
        active_resource_profile(),
        snapshot_provider=lambda: _make_snapshot(mem_ratio=0.35, total_bytes=4096 * 1024**2),
        decision_max_age_s=1.0,
    )
    asr_cfg = AsrConfig().apply_preset(AsrResourcePreset.LOW_RESOURCE)
    asr_adm = AsrAdmissionController(config=asr_cfg)

    # Admit ASR transcription work under ResourceGovernor 'parser' class + AsrAdmissionController.
    with gov.lease("parser", owner_key="tenant-asr", task_id="asr-1", run_id="asr-run-1", lease_epoch=1) as ls:
        assert ls.resource_class == "parser"
        with asr_adm.job_slot(tenant_id="tenant-asr", user_id="user-asr"):
            snap = asr_adm.snapshot()
            assert snap["active_jobs"] == 1
    assert asr_adm.snapshot()["active_jobs"] == 0

    assert gov.active_leases("parser") == 0


# --------------------------------------------------------------------------- 5. HostResourceGovernor consolidation / deprecation
def test_host_resource_governor_deprecated_and_delegates_to_resource_governor() -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        host_gov = HostResourceGovernor(ResourceLimits(max_ram_mb=4096, ram_high_watermark_pct=85.0, max_cpu_pct=90.0))
    assert any(issubclass(w.category, DeprecationWarning) for w in caught)
    assert isinstance(host_gov.governor, ResourceGovernor)

    # Normal admission succeeds.
    ok = host_gov.admit(HostTelemetry(used_ram_mb=1024, cpu_pct=25.0, queue_depth=4, open_fds=64))
    assert ok.allowed is True
    assert ok.action == AdmissionAction.ALLOW

    # Memory, CPU, FD, queue, and drain rejections delegate cleanly.
    mem_rej = host_gov.admit(HostTelemetry(used_ram_mb=3800, cpu_pct=25.0, queue_depth=4, open_fds=64))
    assert mem_rej.allowed is False and mem_rej.action == AdmissionAction.REJECT_MEMORY_PRESSURE

    # Recovery after memory drops
    rec = host_gov.admit(HostTelemetry(used_ram_mb=1024, cpu_pct=25.0, queue_depth=4, open_fds=64))
    assert rec.allowed is True

    cpu_rej = host_gov.admit(HostTelemetry(used_ram_mb=1024, cpu_pct=95.0, queue_depth=4, open_fds=64))
    assert cpu_rej.allowed is False and cpu_rej.action == AdmissionAction.REJECT_CPU_PRESSURE

    fd_rej = host_gov.admit(HostTelemetry(used_ram_mb=1024, cpu_pct=25.0, queue_depth=4, open_fds=2048))
    assert fd_rej.allowed is False and fd_rej.action == AdmissionAction.REJECT_FD_LIMIT

    q_rej = host_gov.admit(HostTelemetry(used_ram_mb=1024, cpu_pct=25.0, queue_depth=200, open_fds=64))
    assert q_rej.allowed is False and q_rej.action == AdmissionAction.REJECT_QUEUE_FULL

    host_gov.enter_drain()
    assert host_gov.governor.is_draining is True
    dr_rej = host_gov.admit(HostTelemetry(used_ram_mb=512, cpu_pct=10.0, queue_depth=1, open_fds=16))
    assert dr_rej.allowed is False and dr_rej.action == AdmissionAction.REJECT_DRAINING
    host_gov.exit_drain()
    assert host_gov.admit(HostTelemetry(used_ram_mb=512, cpu_pct=10.0, queue_depth=1, open_fds=16)).allowed is True
