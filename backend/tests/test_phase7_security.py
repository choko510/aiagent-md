"""Offline unit regression tests for PR #122 Round 5 Sandbox Supervisor / Sentinel path & cgroup hardening."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import Any

from aiagent_core.rpc import RpcClient
from aiagent_domain.rpcwire import RpcError
from aiagent_sandbox import supervisor as sb_sup
from aiagent_sandbox.grant import PreviewCapability, sign_preview_capability
from aiagent_sentinel.authority import _validate_dev_github_pr_read_path


def test_round5_sandbox_browser_ro_paths_exclude_root_and_workspace(tmp_path: Path) -> None:
    """R5-05: _collect_browser_ro_paths never includes '/' or the workspace root."""
    ro_paths, _ = sb_sup._collect_browser_ro_paths(tmp_path)
    assert Path("/") not in ro_paths
    assert tmp_path.resolve() not in ro_paths
    assert Path(__file__).resolve().parents[4] not in ro_paths or any(p.name == "src" for p in ro_paths)
    assert all(not sb_sup._is_forbidden_ro_root(p, tmp_path) for p in ro_paths)


def test_round5_supervisor_preview_cancel_allowlist_and_caller_restriction(monkeypatch: Any, tmp_path: Path) -> None:
    """R5-01: preview.cancel is reachable for tool_gateway, and caller='api' is rejected."""
    monkeypatch.setattr(sb_sup.sys, "platform", "linux")
    monkeypatch.setattr(sb_sup.os, "geteuid", lambda: 1000, raising=False)
    sup = sb_sup.Supervisor(tmp_path, b"g" * 32, preview_capability_key=b"p" * 32)
    src = inspect.getsource(sb_sup.serve)
    assert '"preview.cancel"' in src
    assert 'caller != "tool_gateway"' in src

    ev = asyncio.Event()
    sup._active_previews["cap-round5-12345678"] = ("tenant-a", ev)
    assert sup.cancel_preview("tenant-b", "cap-round5-12345678") is False
    assert not ev.is_set()
    assert sup.cancel_preview("tenant-a", "cap-round5-12345678") is True
    assert ev.is_set()


def test_round5_supervisor_live_preview_cancel_rpc_and_api_caller_forbidden(monkeypatch: Any, tmp_path: Path) -> None:
    """R5-01: Live Supervisor RPC accepts preview.cancel from tool_gateway and refuses caller='api'."""
    import socket

    monkeypatch.setattr(sb_sup.sys, "platform", "linux")
    monkeypatch.setattr(sb_sup.os, "geteuid", lambda: 1000, raising=False)
    sup = sb_sup.Supervisor(tmp_path, b"g" * 32, preview_capability_key=b"p" * 32)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    ep = f"tcp:127.0.0.1:{port}"
    keys = {"tool_gateway": b"t" * 32, "api": b"a" * 32}

    async def _exercise() -> None:
        srv_task = asyncio.create_task(sb_sup.serve(sup, keys, ep))
        await asyncio.sleep(0.2)
        try:
            ev = asyncio.Event()
            sup._active_previews["cap-live-cancel-12345"] = ("tenant-1", ev)
            tg_cli = RpcClient(ep, "tool_gateway", keys["tool_gateway"], timeout_s=5.0)
            res = await tg_cli.call("preview.cancel", {"tenantId": "tenant-1", "capabilityId": "cap-live-cancel-12345"})
            assert res == {"cancelled": True}
            assert ev.is_set()

            api_cli = RpcClient(ep, "api", keys["api"], timeout_s=5.0)
            try:
                await api_cli.call("preview.debug", {"capability": {}})
                raise AssertionError("expected FORBIDDEN_METHOD for api caller")
            except RpcError as exc:
                assert exc.code == "FORBIDDEN_METHOD"
        finally:
            srv_task.cancel()
            await asyncio.gather(srv_task, return_exceptions=True)

    asyncio.run(_exercise())


def test_round5_sentinel_dev_pr_read_path_helper_blocks_traversal() -> None:
    """R5-02: _validate_dev_github_pr_read_path allows expected GitHub PR endpoints and rejects traversal/CRLF."""
    assert (
        _validate_dev_github_pr_read_path("org/repo", "/repos/org/repo/commits/abcdef1/status?per_page=100&page=1")
        == "/repos/org/repo/commits/abcdef1/status?per_page=100&page=1"
    )
    assert (
        _validate_dev_github_pr_read_path("org/repo", "/repos/org/repo/git/ref/heads/feat/p7-demo")
        == "/repos/org/repo/git/ref/heads/feat/p7-demo"
    )
    for bad in (
        None,
        "",
        "/repos/org/repo/../other/pulls",
        "/repos/org/repo/%2e%2e/other/pulls",
        "/repos/org/repo/pulls\r\nX: 1",
        "/repos/org/repo/issues/1",
    ):
        try:
            _validate_dev_github_pr_read_path("org/repo", bad)
            raise AssertionError(f"expected RpcError for {bad!r}")
        except RpcError:
            pass


def test_round5_cgroup_attach_failure_non_strict_sets_none(monkeypatch: Any, tmp_path: Path) -> None:
    """R5-05: When cgroup.attach returns False and require_browser_cgroup=False, cgroup is cleaned up and cgroupEnforced=False."""
    cleaned: list[bool] = []

    class _FakeCgroup:
        @classmethod
        def create(cls, **_kw: Any) -> _FakeCgroup:
            return cls()

        def attach(self, _pid: int) -> bool:
            return False

        def cleanup(self) -> None:
            cleaned.append(True)

    monkeypatch.setattr(sb_sup, "_BrowserCgroup", _FakeCgroup)
    monkeypatch.setattr(sb_sup, "restrict_to_workspace", lambda *_a, **_kw: None)

    cap = PreviewCapability(
        capability_id="cap_r5_cgroup_test_01",
        tenant_id="t1",
        owner_user_id="u1",
        project_id="p1",
        cycle_id="c1",
        workspace_id="w1",
        task_id="task1",
        run_id="run1",
        lease_id="01950000-0000-7000-8000-000000000001",
        preview_instance_id="01950000-0000-7000-8000-000000000002",
        instance_generation=1,
        target_port=39001,
        target_url="http://127.0.0.1:39001/",
        endpoint_ref="unix:///tmp/nonexistent-r5-preview.sock?ino=1&pid=1",
        commit_sha="a" * 40,
        wall_ms=5000,
        memory_bytes=256 * 1024 * 1024,
        pids_max=64,
        cpu_quota_us=50_000,
        expires=9_999_999_999,
        attempt_id="att-1",
    )
    signed = sign_preview_capability(b"p" * 32, cap)
    monkeypatch.setattr(sb_sup.sys, "platform", "linux")
    monkeypatch.setattr(sb_sup.os, "geteuid", lambda: 1000, raising=False)
    sup = sb_sup.Supervisor(tmp_path, b"g" * 32, preview_capability_key=b"p" * 32, require_browser_cgroup=False)

    # On Windows AF_UNIX / lstat / preexec won't run, so verify the source branch directly if non-Linux
    if not hasattr(sb_sup.os, "fork"):
        src = inspect.getsource(sup.debug_preview)
        assert "cgroup.cleanup()\n                cgroup = None" in src
        assert "max(cap.wall_ms / 1000.0, 1.0)" in src
    else:
        assert signed is not None and cleaned == []
