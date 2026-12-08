"""D3 & D6 Optimization, Resource Profile, On-Demand Browser, Lazy Memory & Compose Integrity Tests."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from aiagent_browser.lifecycle_manager import BrowserCapacityError, OnDemandBrowserManager
from aiagent_core import resources
from aiagent_memory.lazy_runtime import BoundedMemoryCache, ExtractionDeduplicator, LazyResource

REPO_ROOT = Path(__file__).resolve().parents[2]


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

    cache = BoundedMemoryCache(max_entries=2)
    cache.put("t1", "q1", ["a"])
    cache.put("t1", "q2", ["b"])
    cache.put("t2", "q3", ["c"])  # evicts t1/q1
    assert cache.get("t1", "q1") is None
    assert cache.get("t1", "q2") == ["b"]
    assert cache.invalidate_tenant("t1") == 1
    assert cache.get("t1", "q2") is None

    dedup = ExtractionDeduplicator(max_digests=4)
    assert dedup.should_extract("t1", "c1", "   ") is False
    assert dedup.should_extract("t1", "c1", "user prefers dark mode") is True
    assert dedup.should_extract("t1", "c1", "user prefers dark mode") is False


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
    assert "AIAGENT_MEMORY_SEMANTIC_ENABLED: \"0\"" not in core_2g
    assert "AIAGENT_BROWSER_LIVE_OBSERVE_ENABLED: \"0\"" not in core_2g
    assert "AIAGENT_WATCH_AUTO_DISPATCH_ENABLED: \"0\"" not in core_2g
    assert "AIAGENT_EVENT_INGESTION_AUTO_WORKER: \"0\"" not in core_2g
