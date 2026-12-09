"""D3, D6 & R1 Optimization, Production Wiring, On-Demand Browser, Lazy Memory & Benchmark Tests."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from aiagent_browser.contracts import BrowserError
from aiagent_browser.lifecycle_manager import BrowserCapacityError, OnDemandBrowserManager
from aiagent_browser.worker import PlaywrightBrowserWorker
from aiagent_context.models import Scope
from aiagent_core import resources
from aiagent_memory.feedback_learning import FeedbackScope
from aiagent_memory.lazy_runtime import BoundedMemoryCache, ExtractionDeduplicator, LazyResource
from aiagent_memory.managed_mem0 import (
    HybridMemoryRetriever,
    ManagedMem0Extractor,
    MemoryPolicyMode,
    RetrievalItem,
    extract_from_conversation_via_gateway,
)
from aiagent_memory.mem0_adapter import InMemorySemanticVectorStore, Mem0SemanticAdapter
from aiagent_memory.retrieval import MemoryRecord
from aiagent_sandbox.docker_lifecycle import SandboxAdmissionError, SandboxLifecycleManager

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_tool_module(name: str, rel_path: str) -> Any:
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_canonical_docker_first_resource_profile_aliases(monkeypatch: pytest.MonkeyPatch) -> None:
    for alias, canonical in (
        ("core-2g", "development-core-2g"),
        ("standard-4g", "development-4g"),
        ("expanded-8g", "standard-8g"),
    ):
        monkeypatch.setenv("AIAGENT_RESOURCE_PROFILE", alias)
        assert resources.active_resource_profile_name() == canonical
        assert resources.db_pool_max_size("api") == resources.RESOURCE_PROFILES[canonical].db_pools["api"]


def test_on_demand_browser_manager_isolation_takeover_protection_and_idle_zero() -> None:
    launched: list[str] = []
    terminated: list[str] = []
    mgr = OnDemandBrowserManager(
        max_sessions=2,
        idle_timeout_s=60.0,
        launcher=lambda sid, _t, _u, _k: (launched.append(sid), 1000 + len(launched))[1],
        terminator=lambda h: terminated.append(h.session_id),
    )
    assert mgr.status()["idleZeroChromium"] is True

    h1 = mgr.acquire(session_id="s1", tenant_id="t1", user_id="u1", task_id="k1", now=100.0)
    h1_again = mgr.acquire(session_id="s1", tenant_id="t1", user_id="u1", task_id="k1", now=110.0)
    assert h1 is h1_again
    assert len(launched) == 1

    # Cross-tenant reuse denied
    with pytest.raises(PermissionError, match="cross-tenant"):
        mgr.acquire(session_id="s1", tenant_id="t2", user_id="u2", task_id="k2", now=120.0)

    # Second session succeeds; third fails closed with capacity error
    mgr.acquire(session_id="s2", tenant_id="t2", user_id="u2", task_id="k2", now=100.0)
    with pytest.raises(BrowserCapacityError):
        mgr.acquire(session_id="s3", tenant_id="t3", user_id="u3", task_id="k3", now=100.0)

    # Protect s1 with Human Takeover; idle reaper closes s2 only
    mgr.set_human_takeover("s1", True, now=110.0)
    reaped = mgr.reap_idle(now=250.0)
    assert reaped == ["s2"]
    assert terminated == ["s2"]
    assert mgr.status()["activeChromiumSessions"] == 1

    # End takeover -> idle reaper closes s1 -> returns to 0 Chromium at idle
    mgr.set_human_takeover("s1", False, now=250.0)
    reaped2 = mgr.reap_idle(now=400.0)
    assert reaped2 == ["s1"]
    assert mgr.status()["idleZeroChromium"] is True


def test_browser_worker_on_demand_wiring_idle_reap_and_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_BROWSER_IDLE_TIMEOUT_S", "45")
    monkeypatch.setenv("AIAGENT_BROWSER_MAX_SESSIONS", "2")

    class _FakePage:
        def __init__(self) -> None:
            self.url = "about:blank"
            self._closed = False

        def is_closed(self) -> bool:
            return self._closed

        async def close(self) -> None:
            self._closed = True

    class _FakeContext:
        def __init__(self) -> None:
            self.closed = False
            self.routes: list[str] = []

        async def route(self, pattern: str, _handler: Any) -> None:
            self.routes.append(pattern)

        async def new_page(self) -> _FakePage:
            return _FakePage()

        async def close(self) -> None:
            self.closed = True

    class _FakeBrowser:
        def __init__(self) -> None:
            self.connected = True
            self.contexts: list[_FakeContext] = []

        def is_connected(self) -> bool:
            return self.connected

        async def new_context(self, **_kwargs: Any) -> _FakeContext:
            ctx = _FakeContext()
            self.contexts.append(ctx)
            return ctx

        async def close(self) -> None:
            self.connected = False

    launches = 0

    async def _run() -> None:
        nonlocal launches
        worker = PlaywrightBrowserWorker()
        init_status = worker.lifecycle_status()
        assert init_status["idleZeroChromium"] is True
        assert init_status["browserProcessRunning"] is False
        assert init_status["idleTimeoutSeconds"] == 45.0
        assert init_status["maxSessions"] == 2

        async def _fake_browser_or_start() -> Any:
            nonlocal launches
            if worker._browser is not None and worker._browser.is_connected():
                return worker._browser
            launches += 1
            worker._browser = _FakeBrowser()  # type: ignore[assignment]
            return worker._browser

        monkeypatch.setattr(worker, "_browser_or_start", _fake_browser_or_start)

        # Lazy launch on first start()
        await worker.start("sess-1", tenant_id="t1", user_id="u1", task_id="k1")
        assert launches == 1
        assert worker.lifecycle_status()["browserProcessRunning"] is True
        assert worker.lifecycle_status()["activeChromiumSessions"] == 1

        # Second session allowed; third fails closed with BROWSER_CAPACITY_EXCEEDED
        await worker.start("sess-2", tenant_id="t2", user_id="u2", task_id="k2")
        with pytest.raises(BrowserError) as exc_info:
            await worker.start("sess-3", tenant_id="t3", user_id="u3", task_id="k3")
        assert exc_info.value.code == "BROWSER_CAPACITY_EXCEEDED"

        # Protect sess-1 with Human Takeover -> idle reap closes only sess-2
        worker.set_human_takeover("sess-1", True, now=100.0)
        worker._lifecycle.touch("sess-2", now=100.0)
        reaped = await worker.reap_idle_sessions(now=200.0)
        assert reaped == ["sess-2"]
        assert worker.lifecycle_status()["activeChromiumSessions"] == 1
        assert worker.lifecycle_status()["browserProcessRunning"] is True

        # End takeover, then reap sess-1 -> Chromium shuts down automatically
        worker.set_human_takeover("sess-1", False, now=200.0)
        reaped2 = await worker.reap_idle_sessions(now=300.0)
        assert reaped2 == ["sess-1"]
        end_status = worker.lifecycle_status()
        assert end_status["idleZeroChromium"] is True
        assert end_status["browserProcessRunning"] is False

    asyncio.run(_run())


def test_lazy_memory_cache_and_extraction_dedup() -> None:
    calls = 0

    def load() -> str:
        nonlocal calls
        calls += 1
        return "embedder-instance"

    lazy = LazyResource(load)
    assert not lazy.is_loaded and calls == 0
    assert lazy.get() == "embedder-instance"
    assert lazy.get() == "embedder-instance"
    assert lazy.is_loaded and calls == 1

    cache = BoundedMemoryCache(max_entries=2, ttl_seconds=30.0)
    cache.put("t1", "q1", ["a"], now=10.0)
    cache.put("t1", "q2", ["b"], now=10.0)
    cache.put("t2", "q3", ["c"], now=10.0)  # evicts t1/q1
    assert cache.get("t1", "q1", now=15.0) is None
    assert cache.get("t1", "q2", now=15.0) == ["b"]
    # TTL expiration
    assert cache.get("t1", "q2", now=45.0) is None
    assert cache.invalidate_tenant("t2") == 1
    assert cache.get("t2", "q3", now=15.0) is None

    dedup = ExtractionDeduplicator(max_digests=4, window_seconds=60.0)
    assert dedup.should_extract("t1", "c1", "   ", now=10.0) is False
    assert dedup.should_extract("t1", "c1", "user prefers dark mode", now=10.0) is True
    assert dedup.should_extract("t1", "c1", "user prefers dark mode", now=30.0) is False
    # After dedup window elapses, re-extraction is allowed
    assert dedup.should_extract("t1", "c1", "user prefers dark mode", now=75.0) is True


def test_mem0_adapter_lazy_init_bounded_cache_and_invalidation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_MEMORY_SEMANTIC_ENABLED", "1")

    class _CountingEmbedder:
        model_version = "test-embed-v1"
        dimensions = 4

        def __init__(self) -> None:
            self.calls = 0

        def embed(
            self,
            text: str,
            *,
            purpose: Any,
            tenant_id: str,
            owner_id: str,
            task_id: str,
            deadline_ms: int = 1500,
        ) -> tuple[float, ...]:
            del purpose, tenant_id, owner_id, task_id, deadline_ms
            self.calls += 1
            base = float(len(text) % 7 + 1)
            return (base, 1.0, 0.5, 0.25)

    embedder = _CountingEmbedder()
    store = InMemorySemanticVectorStore()
    adapter = Mem0SemanticAdapter(embedder, store, min_score=0.1, cache_max_entries=16, cache_ttl_seconds=60.0)

    # Genuinely deferred before first read/write
    assert adapter.runtime_stats()["vectorStoreBridgeLoaded"] is False

    now = datetime.now(UTC)
    rec = MemoryRecord(
        ref="mem-1",
        tenant_id="tenant-a",
        owner_id="user-1",
        scope_task_id="task-1",
        revision=1,
        text="prefer concise responses",
        source_refs=("task-1",),
        observed_at=now.isoformat(),
        expires_at=(now + timedelta(days=7)).isoformat(),
        status="active",
    )
    adapter.index_record(rec, task_id="task-1", source_epoch=1)
    assert adapter.runtime_stats()["vectorStoreBridgeLoaded"] is True
    assert embedder.calls == 1

    scope = Scope(tenant_id="tenant-a", owner_id="user-1", task_id="task-1", run_id="run-1")
    first = adapter.search_candidates(scope, "concise responses")
    assert len(first) == 1
    assert embedder.calls == 2

    # Second identical search hits BoundedMemoryCache (0 additional embedder calls)
    second = adapter.search_candidates(scope, "concise responses")
    assert second == first
    assert embedder.calls == 2
    assert adapter.runtime_stats()["retrievalCache"]["hits"] == 1

    # Delete invalidates tenant cache so deleted/tombstoned memory is NEVER served stale
    adapter.delete_record(tenant_id="tenant-a", memory_id="mem-1")
    after_delete = adapter.search_candidates(scope, "concise responses")
    assert after_delete == ()
    assert embedder.calls == 3


def test_managed_mem0_extraction_dedup_and_hybrid_cache_wiring() -> None:
    extractor = ManagedMem0Extractor(mode=MemoryPolicyMode.EXTRACT_CANDIDATES, dedup_window_seconds=120.0)
    gateway_calls = 0

    def _fake_gateway(_sys_prompt: str, user_text: str) -> str:
        nonlocal gateway_calls
        gateway_calls += 1
        return json.dumps({"facts": [f"fact:{user_text}"]})

    # First extraction calls gateway
    c1 = extract_from_conversation_via_gateway(
        extractor=extractor,
        conversation_text="User prefers concise Japanese summaries",
        model_gateway_complete=_fake_gateway,
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="w1",
        scope=FeedbackScope.USER,
        scope_id="conv-1",
        source_ref="task-1",
        source_revision=1,
        server_verified_consent=True,
        server_verified_trusted_source=True,
        existing_entries={},
        now=100.0,
    )
    assert len(c1) == 1
    assert gateway_calls == 1

    # Identical turn within dedup window skips LLM call completely
    c2 = extract_from_conversation_via_gateway(
        extractor=extractor,
        conversation_text="User prefers concise Japanese summaries",
        model_gateway_complete=_fake_gateway,
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="w1",
        scope=FeedbackScope.USER,
        scope_id="conv-1",
        source_ref="task-2",
        source_revision=2,
        server_verified_consent=True,
        server_verified_trusted_source=True,
        existing_entries={},
        now=150.0,
    )
    assert c2 == []
    assert gateway_calls == 1
    assert extractor.dedup_stats()["skippedDuplicates"] == 1

    # Distinct update is NOT dropped
    c3 = extract_from_conversation_via_gateway(
        extractor=extractor,
        conversation_text="User switched to English technical summaries",
        model_gateway_complete=_fake_gateway,
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="w1",
        scope=FeedbackScope.USER,
        scope_id="conv-1",
        source_ref="task-3",
        source_revision=3,
        server_verified_consent=True,
        server_verified_trusted_source=True,
        existing_entries={},
        now=160.0,
    )
    assert len(c3) == 1
    assert gateway_calls == 2

    # HybridMemoryRetriever caches per tenant and never serves revoked items stale
    from aiagent_memory.feedback_learning import FeedbackIntent

    retriever = HybridMemoryRetriever(cache_max_entries=16, cache_ttl_seconds=60.0)
    active_item = RetrievalItem(
        entry_id="e1",
        key="summary_lang",
        value="Japanese concise",
        scope=FeedbackScope.USER,
        intent=FeedbackIntent.PREFERENCE,
        version=1,
        score=0.0,
        explicit_preference=True,
        active=True,
        revoked=False,
    )
    r1, _ = retriever.retrieve(query="Japanese summary", canonical_items=[active_item], tenant_id="t1")
    r2, _ = retriever.retrieve(query="Japanese summary", canonical_items=[active_item], tenant_id="t1")
    assert len(r1) == 1 and r1 == r2
    assert retriever.cache_stats()["hits"] == 1

    revoked_item = RetrievalItem(
        entry_id="e1",
        key="summary_lang",
        value="Japanese concise",
        scope=FeedbackScope.USER,
        intent=FeedbackIntent.PREFERENCE,
        version=2,
        score=0.0,
        explicit_preference=True,
        active=False,
        revoked=True,
    )
    r3, _ = retriever.retrieve(query="Japanese summary", canonical_items=[revoked_item], tenant_id="t1")
    assert r3 == []


def test_sandbox_lifecycle_manager_env_lease_and_expired_reap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_SANDBOX_MAX_CONCURRENCY", "1")
    monkeypatch.setenv("AIAGENT_SANDBOX_ORPHAN_TTL_S", "120")

    mgr = SandboxLifecycleManager.from_env(tmp_path / "cells")
    assert mgr.max_concurrency == 1
    assert mgr.orphan_ttl_seconds == 120.0

    with mgr.execution_lease(
        execution_id="exec-1", tenant_id="t1", task_id="k1", wall_seconds=10.0, now=100.0
    ) as active:
        (active.workspace / ".tmp").mkdir(exist_ok=True)
        (active.workspace / ".tmp" / "scratch.txt").write_text("x", encoding="utf-8")
        assert mgr.stats_snapshot()["activeExecutions"] == 1
        with pytest.raises(SandboxAdmissionError) as exc_info:
            mgr.admit(execution_id="exec-2", tenant_id="t1", task_id="k2", wall_seconds=10.0, now=101.0)
        assert exc_info.value.code == "SANDBOX_BUSY"

    assert mgr.stats_snapshot()["idle"] is True
    assert not (tmp_path / "cells" / "t1" / "k1" / ".tmp").exists()

    # Leaked slot past deadline is reclaimed cleanly
    mgr.admit(execution_id="exec-leak", tenant_id="t1", task_id="k3", wall_seconds=5.0, now=200.0)
    reaped = mgr.reap_expired_executions(now=210.0)
    assert reaped == ["exec-leak"]
    assert mgr.stats_snapshot()["totalExpiredReaped"] == 1
    assert mgr.stats_snapshot()["idle"] is True


def test_in_process_microbenchmark_classification_and_no_fabricated_llm_fields() -> None:
    soak_mod = _load_tool_module("docker_soak_bench", "backend/tools/docker_soak_bench.py")
    report = soak_mod.run_benchmark(profile="core-2g", mode="smoke", burst_tasks=5)
    assert report["benchmarkKind"] == "in_process_microbenchmark"
    assert report["scope"] == "in_process_python_components_only"
    assert "idleLlmCalls" not in report["idle"]
    assert "idleLlmTokens" not in report["idle"]


def test_docker_compose_bench_parsers_and_zero_fabrication_invariants() -> None:
    bench = _load_tool_module("docker_compose_bench", "backend/tools/docker_compose_bench.py")

    assert bench.parse_human_bytes("128.5MiB") == int(round(128.5 * 1024 * 1024))
    assert bench.parse_human_bytes("2GB") == 2_000_000_000
    assert bench.parse_human_bytes("0B") == 0
    assert bench.parse_human_bytes("--") is None

    stat_line = json.dumps(
        {
            "ID": "abc123",
            "Name": "aiagent-bench-api-1",
            "CPUPerc": "3.45%",
            "MemUsage": "142.5MiB / 512MiB",
            "MemPerc": "27.83%",
            "NetIO": "12.4kB / 8.1kB",
            "BlockIO": "4.0MB / 1.5MB",
            "PIDs": "14",
        }
    )
    parsed_stat = bench.parse_docker_stats_line(stat_line)
    assert parsed_stat is not None
    assert parsed_stat["name"] == "aiagent-bench-api-1"
    assert parsed_stat["cpuPercent"] == 3.45
    assert parsed_stat["memUsedBytes"] == int(round(142.5 * 1024 * 1024))
    assert parsed_stat["memLimitBytes"] == 512 * 1024 * 1024
    assert parsed_stat["pids"] == 14

    cg = bench.parse_cgroup_memory_metrics("104857600\n", "125829120\n", "max\n")
    assert cg == {
        "memoryCurrentBytes": 104857600,
        "memoryPeakBytes": 125829120,
        "memoryMaxBytes": "unlimited",
    }
    assert bench.parse_cgroup_memory_metrics(None, "", None) == {
        "memoryCurrentBytes": None,
        "memoryPeakBytes": None,
        "memoryMaxBytes": None,
    }

    proc = bench.parse_proc_rss_pss("Rss: 20480 kB\nPss: 15360 kB\n", "VmRSS:\t20480 kB\n")
    assert proc == {"rssBytes": 20480 * 1024, "pssBytes": 15360 * 1024}
    assert bench.parse_proc_rss_pss(None, "VmRSS: 4096 kB\n") == {"rssBytes": 4096 * 1024, "pssBytes": None}

    pg = bench.parse_pg_stat_database_row("4|120|1|9800|15|4500\n")
    assert pg == {
        "activeConnections": 4,
        "xactCommit": 120,
        "xactRollback": 1,
        "tupFetched": 9800,
        "blksRead": 15,
        "blksHit": 4500,
    }

    # Zero-fabrication invariants for LLM usage, daemon RSS, and pgrep
    assert bench.parse_llm_usage_row("0|0|0\n", source="postgres.agent.model_usage_attempts") == {
        "source": "postgres.agent.model_usage_attempts",
        "executedCalls": 0,
        "inputTokens": 0,
        "outputTokens": 0,
        "totalTokens": 0,
    }
    unavail_llm = bench.parse_llm_usage_row(None, source="postgres.agent.model_usage_attempts")
    assert unavail_llm["executedCalls"] == bench.UNAVAILABLE
    assert unavail_llm["totalTokens"] == bench.UNAVAILABLE

    assert bench.parse_daemon_rss_kb("102400\n") == 102400 * 1024
    assert bench.parse_daemon_rss_kb("") == bench.UNAVAILABLE
    assert bench.parse_daemon_rss_kb(None) == bench.UNAVAILABLE

    assert bench.parse_pgrep_count("3\n", 0) == 3
    assert bench.parse_pgrep_count("", 1) == 0
    assert bench.parse_pgrep_count("", 127) == bench.UNAVAILABLE

    insp = bench.parse_docker_inspect_containers(
        json.dumps(
            [
                {
                    "Name": "/aiagent-bench-api-1",
                    "RestartCount": 0,
                    "State": {"Status": "running", "OOMKilled": False, "ExitCode": 0},
                    "Config": {
                        "Image": "aiagent-api:latest",
                        "Labels": {"com.docker.compose.service": "api"},
                    },
                }
            ]
        )
    )
    assert insp[0]["oomKilled"] is False
    assert insp[0]["service"] == "api"

    imgs = bench.parse_docker_image_inspect(
        json.dumps([{"Id": "sha256:123", "RepoTags": ["aiagent-api:latest"], "Size": 250_000_000}])
    )
    assert imgs[0]["sizeBytes"] == 250_000_000

    df_rows = bench.parse_docker_system_df(
        json.dumps({"Type": "Images", "TotalCount": "5", "Active": "5", "Size": "1.2GB", "Reclaimable": "0B"})
    )
    assert df_rows[0]["sizeBytes"] == 1_200_000_000

    report = bench.aggregate_profile_report(
        profile="core-2g",
        project="aiagent-bench",
        compose_files=["deploy/compose/compose.yaml", "deploy/compose/compose.core-2g.yaml"],
        startup_readyz_seconds=12.34,
        idle_baseline={"totalContainerMemUsedBytes": 600_000_000},
        active_workload={"totalContainerMemUsedBytes": 720_000_000},
        post_idle_reclaim={"totalContainerMemUsedBytes": 610_000_000},
        postgres_delta={"xactCommit": 42},
        llm_usage=unavail_llm,
        docker_daemon_rss_bytes=bench.UNAVAILABLE,
        disk_usage=df_rows,
        images=imgs,
        containers=insp,
    )
    assert report["benchmarkKind"] == "docker_compose_fullstack"
    assert report["dockerDaemonMemoryBytes"] == bench.UNAVAILABLE
    assert report["reliabilitySummary"] == {"anyOomKilled": False, "totalRestartCount": 0, "containerCount": 1}


class _ComposeLoader(yaml.SafeLoader):
    pass


_ComposeLoader.add_constructor("!reset", lambda loader, node: loader.construct_sequence(node))
_ComposeLoader.add_constructor("!override", lambda loader, node: loader.construct_sequence(node))


def test_production_compose_and_overlays_preserve_security_and_features() -> None:
    compose = yaml.load(
        (REPO_ROOT / "deploy" / "compose" / "compose.yaml").read_text(encoding="utf-8"),
        Loader=_ComposeLoader,
    )
    services = compose["services"]
    # Docker-first production includes cell on sandbox-rpc, uses pgvector, and has zero dev fakes
    assert "cell" in services
    assert "receiver" not in services
    assert "pgvector/pgvector:pg16" in str(services["postgres"]["image"])
    assert services["cell"]["networks"] == ["sandbox-rpc"]
    assert compose["networks"]["sandbox-rpc"]["internal"] is True
    assert compose["networks"]["db"]["internal"] is True
    assert compose["networks"]["rpc"]["internal"] is True
    # No seccomp=unconfined anywhere in production compose
    for svc_name, svc_cfg in services.items():
        assert svc_cfg.get("privileged") is not True, svc_name
        for opt in svc_cfg.get("security_opt", []):
            assert "seccomp=unconfined" not in str(opt), svc_name
        for vol in svc_cfg.get("volumes", []):
            assert "docker.sock" not in str(vol), svc_name

    # Core 2GB overlay must NOT disable Mem0, Browser Observe, Watch, or Event Ingestion
    core_2g = (REPO_ROOT / "deploy" / "compose" / "compose.core-2g.yaml").read_text(encoding="utf-8")
    assert 'AIAGENT_MEMORY_SEMANTIC_ENABLED: "0"' not in core_2g
    assert 'AIAGENT_BROWSER_LIVE_OBSERVE_ENABLED: "0"' not in core_2g
    assert 'AIAGENT_WATCH_AUTO_DISPATCH_ENABLED: "0"' not in core_2g
    assert 'AIAGENT_EVENT_INGESTION_AUTO_WORKER: "0"' not in core_2g
