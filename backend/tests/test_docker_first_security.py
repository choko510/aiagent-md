"""D1 & D2 Security, Attestation, RPC Hardening, and Sandbox Lifecycle Tests (DOCK-01..05, SEC-01..10)."""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from aiagent_core import config, docker_attestation, recovery_observability, rpc
from aiagent_domain.rpcwire import RpcAuthError, RpcError
from aiagent_sandbox.docker_lifecycle import SandboxAdmissionError, SandboxLifecycleManager


def _make_healthy_containers() -> list[docker_attestation.ContainerInspection]:
    control = [
        docker_attestation.ContainerInspection(
            service=svc,
            container_id=f"{svc}-1234567890ab",
            image_id="sha256:abcdef1234567890",
            user="10001:10001",
            privileged=False,
            read_only_rootfs=True,
            cap_drop=("ALL",),
            cap_add=(),
            security_opt=("no-new-privileges:true",),
            pid_mode="",
            ipc_mode="",
            network_mode="aiagent_rpc",
            networks=("aiagent_db", "aiagent_rpc", "aiagent_egress")
            if svc == "sentinel"
            else ("aiagent_db", "aiagent_rpc"),
            mounts=("/etc/aiagent/isolation.json",),
            secrets=("api_dsn", "api_model_rpc_key") if svc == "api" else (f"{svc}_dsn",),
            memory_limit=512 * 1024 * 1024,
            pids_limit=256,
        )
        for svc in docker_attestation.CONTROL_SERVICES
    ]
    cell = docker_attestation.ContainerInspection(
        service="cell",
        container_id="cell-1234567890ab",
        image_id="sha256:cell001234567890",
        user="0:0",  # supervisor drops to 10002 per execution
        privileged=False,
        read_only_rootfs=True,
        cap_drop=("ALL",),
        cap_add=("SETUID", "SETGID", "SYS_ADMIN", "CHOWN", "KILL"),
        security_opt=("seccomp=/etc/aiagent/seccomp-cell.json",),
        pid_mode="",
        ipc_mode="",
        network_mode="aiagent_sandbox_rpc",
        networks=("aiagent_sandbox_rpc",),
        mounts=(),
        secrets=("sandbox_rpc_key", "sandbox_grant_key", "preview_capability_key"),
        memory_limit=512 * 1024 * 1024,
        pids_limit=256,
    )
    return [*control, cell]


def test_docker_attestation_valid_and_signed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    containers = _make_healthy_containers()
    att = docker_attestation.evaluate_container_posture(
        containers,
        internal_networks={"aiagent_db", "aiagent_rpc", "aiagent_sandbox_rpc"},
        direct_egress_blocked=True,
        rpc_authenticated=True,
        landlock_enforced=True,
        cgroup_enforced=True,
        workspace_isolated=True,
    )
    key = secrets.token_bytes(32)
    signed = docker_attestation.sign_docker_attestation(att, key)
    ok, failures = docker_attestation.validate_docker_attestation(signed, hmac_key=key)
    assert ok is True and failures == ()

    # Tampering breaks HMAC signature
    tampered = dict(signed)
    tampered["verifier"] = "fake-self-declared"
    ok_t, failures_t = docker_attestation.validate_docker_attestation(tampered, hmac_key=key)
    assert ok_t is False and "signature_invalid" in failures_t

    # Expired attestation fails closed
    expired = dict(signed)
    expired["expiresAt"] = (datetime.now(UTC) - timedelta(seconds=5)).isoformat().replace("+00:00", "Z")
    expired = docker_attestation.sign_docker_attestation(expired, key)
    ok_e, failures_e = docker_attestation.validate_docker_attestation(expired, hmac_key=key)
    assert ok_e is False and "attestation_expired" in failures_e

    # Integration with config.require_isolation in Docker production mode
    att_file = tmp_path / "isolation.json"
    att_file.write_text(json.dumps(signed), encoding="utf-8")
    key_file = tmp_path / "att.key"
    key_file.write_text(key.hex(), encoding="utf-8")
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_DEPLOYMENT_MODE", "docker")
    monkeypatch.setenv("AIAGENT_ISOLATION_ATTESTATION_FILE", str(att_file))
    monkeypatch.setenv("AIAGENT_ATTESTATION_HMAC_KEY_FILE", str(key_file))
    config.require_isolation("api")  # must not raise


def test_docker_attestation_rejects_security_violations() -> None:
    base = _make_healthy_containers()
    internal = {"aiagent_db", "aiagent_rpc", "aiagent_sandbox_rpc"}

    # 1. Docker socket mounted on cell
    bad_sock = list(base)
    bad_sock[-1] = replace(bad_sock[-1], mounts=("/var/run/docker.sock",))
    att = docker_attestation.evaluate_container_posture(
        bad_sock,
        internal_networks=internal,
        direct_egress_blocked=True,
        rpc_authenticated=True,
        landlock_enforced=True,
        cgroup_enforced=True,
        workspace_isolated=True,
    )
    ok, failures = docker_attestation.validate_docker_attestation(att, require_signature=False)
    assert ok is False and "docker_no_docker_socket" in failures

    # 2. Unconfined seccomp on cell
    bad_seccomp = list(base)
    bad_seccomp[-1] = replace(bad_seccomp[-1], security_opt=("seccomp=unconfined",))
    att2 = docker_attestation.evaluate_container_posture(
        bad_seccomp,
        internal_networks=internal,
        direct_egress_blocked=True,
        rpc_authenticated=True,
        landlock_enforced=True,
        cgroup_enforced=True,
        workspace_isolated=True,
    )
    ok2, failures2 = docker_attestation.validate_docker_attestation(att2, require_signature=False)
    assert ok2 is False and "docker_seccomp_enforced" in failures2

    # 3. Forbidden DB/provider secret mounted into untrusted cell
    bad_sec = list(base)
    bad_sec[-1] = replace(bad_sec[-1], secrets=("sandbox_rpc_key", "anthropic_api_key"))
    att3 = docker_attestation.evaluate_container_posture(
        bad_sec,
        internal_networks=internal,
        direct_egress_blocked=True,
        rpc_authenticated=True,
        landlock_enforced=True,
        cgroup_enforced=True,
        workspace_isolated=True,
    )
    ok3, failures3 = docker_attestation.validate_docker_attestation(att3, require_signature=False)
    assert ok3 is False and "docker_secret_separation" in failures3

    # 4. Non-sentinel service attached to egress network
    bad_egress = list(base)
    bad_egress[0] = replace(bad_egress[0], networks=("aiagent_db", "aiagent_egress"))
    att4 = docker_attestation.evaluate_container_posture(
        bad_egress,
        internal_networks=internal,
        direct_egress_blocked=True,
        rpc_authenticated=True,
        landlock_enforced=True,
        cgroup_enforced=True,
        workspace_isolated=True,
    )
    ok4, failures4 = docker_attestation.validate_docker_attestation(att4, require_signature=False)
    assert ok4 is False and "egress_only_via_sentinel" in failures4


def test_production_preflight_supports_docker_and_legacy_kvm() -> None:
    rep_docker_fail = recovery_observability.evaluate_production_preflight(
        profile="production",
        deployment_mode="docker",
        docker_attested=False,
        sentinel_reachable=True,
        rls_enabled=True,
        production_hard_off_intact=True,
    )
    assert rep_docker_fail.passed is False and "docker_isolation_attestation" in rep_docker_fail.missing_requirements

    rep_docker_ok = recovery_observability.evaluate_production_preflight(
        profile="production",
        deployment_mode="docker",
        docker_attested=True,
        sentinel_reachable=True,
        rls_enabled=True,
        production_hard_off_intact=True,
    )
    assert rep_docker_ok.passed is True and rep_docker_ok.deployment_mode == "docker"


@pytest.mark.asyncio
async def test_rpc_hardening_auth_limits_and_public_bind_rejection() -> None:
    key = secrets.token_bytes(32)
    # Public IP bind rejected
    pub_srv = rpc.RpcServer("pub", rpc.Endpoint("tcp:8.8.8.8:7199"), {"runtime": key})
    with pytest.raises(ValueError, match="public address"):
        await pub_srv.start()

    # Valid loopback server with tight frame size limit
    srv = rpc.RpcServer(
        "test-hardened",
        rpc.Endpoint("tcp:127.0.0.1:0"),
        {"runtime": key},
        max_request_bytes=1024,
        max_response_bytes=1024,
        max_connections=4,
    )

    async def echo(caller: str, body: dict) -> dict:
        return {"caller": caller, "ok": True, "size": len(body.get("payload", ""))}

    srv.register("ping", echo, {"runtime"})
    await srv.start()
    try:
        cli = rpc.RpcClient(f"tcp:127.0.0.1:{srv.port}", "runtime", key)
        res = await cli.call("ping", {"payload": "hello"})
        assert res == {"caller": "runtime", "ok": True, "size": 5}

        # Oversized request rejected
        with pytest.raises(RpcAuthError, match="FRAME_TOO_LARGE"):
            await cli.call("ping", {"payload": "x" * 2048})

        # Wrong key rejected
        bad_cli = rpc.RpcClient(f"tcp:127.0.0.1:{srv.port}", "runtime", secrets.token_bytes(32))
        with pytest.raises(RpcAuthError, match="UNAUTHENTICATED"):
            await bad_cli.call("ping", {"payload": "hi"})

        # Forbidden method rejected
        with pytest.raises(RpcError) as exc:
            await cli.call("admin.wipe", {})
        assert exc.value.code == "FORBIDDEN_METHOD"
    finally:
        await srv.close()


def test_sandbox_lifecycle_isolation_backpressure_and_orphan_cleanup(tmp_path: Path) -> None:
    mgr = SandboxLifecycleManager(tmp_path / "cells", max_concurrency=2, orphan_ttl_seconds=60.0)
    e1 = mgr.admit(execution_id="ex-1", tenant_id="tenant-a", task_id="task-1", wall_seconds=30.0)
    e2 = mgr.admit(execution_id="ex-2", tenant_id="tenant-b", task_id="task-2", wall_seconds=30.0)
    assert e1.workspace != e2.workspace
    assert e1.workspace.is_relative_to(tmp_path / "cells")

    # Concurrency limit fails closed
    with pytest.raises(SandboxAdmissionError) as exc_busy:
        mgr.admit(execution_id="ex-3", tenant_id="tenant-a", task_id="task-3", wall_seconds=30.0)
    assert exc_busy.value.code == "SANDBOX_BUSY"

    # Path traversal rejected
    with pytest.raises(SandboxAdmissionError) as exc_trav:
        mgr.workspace_for(tenant_id="../etc", task_id="passwd")
    assert exc_trav.value.code == "INVALID_IDENTIFIER"

    # Release e1 and age its workspace; orphan cleanup reaps e1 but never touches active e2
    mgr.release("ex-1")
    old_time = 1_000_000.0
    os.utime(e1.workspace, (old_time, old_time))
    os.utime(e2.workspace, (old_time, old_time))
    reaped = mgr.cleanup_orphan_workspaces(now_epoch=old_time + 300.0)
    assert reaped == ["tenant-a/task-1"]
    assert not e1.workspace.exists()
    assert e2.workspace.exists()

    mgr.release("ex-2")
    summary = mgr.health_summary()
    assert summary["idle"] is True and summary["totalAdmitted"] == 2 and summary["totalRejected"] == 1


def test_p0_unsigned_attestation_and_kvm_downgrade_rejected_in_docker_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # P0-1: unsigned Docker attestation fails closed in production
    containers = _make_healthy_containers()
    att = docker_attestation.evaluate_container_posture(
        containers,
        internal_networks={"aiagent_db", "aiagent_rpc", "aiagent_sandbox_rpc"},
        direct_egress_blocked=True,
        rpc_authenticated=True,
        landlock_enforced=True,
        cgroup_enforced=True,
        workspace_isolated=True,
    )
    ok_unsigned, fail_unsigned = docker_attestation.validate_docker_attestation(
        att, hmac_key=None, require_signature=True
    )
    assert ok_unsigned is False and "attestation_hmac_key_missing" in fail_unsigned

    att_file = tmp_path / "isolation.json"
    att_file.write_text(json.dumps(att), encoding="utf-8")
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_DEPLOYMENT_MODE", "docker")
    monkeypatch.setenv("AIAGENT_ISOLATION_ATTESTATION_FILE", str(att_file))
    monkeypatch.delenv("AIAGENT_ATTESTATION_HMAC_KEY_FILE", raising=False)
    with pytest.raises(config.ConfigError, match="attestation_hmac_key_missing"):
        config.require_isolation("api")

    # P0-2: legacy 4-key KVM attestation MUST NOT satisfy AIAGENT_DEPLOYMENT_MODE=docker
    legacy_kvm = {k: True for k in config.REQUIRED_ATTESTATION}
    att_file.write_text(json.dumps(legacy_kvm), encoding="utf-8")
    with pytest.raises(config.ConfigError, match="mode_not_docker"):
        config.require_isolation("api")


def test_p1_strict_container_posture_checks() -> None:
    base = _make_healthy_containers()
    internal = {"aiagent_db", "aiagent_rpc", "aiagent_sandbox_rpc"}
    key = secrets.token_bytes(32)

    # no-new-privileges:false must fail
    bad_nnp = list(base)
    bad_nnp[0] = replace(bad_nnp[0], security_opt=("no-new-privileges:false",))
    att = docker_attestation.evaluate_container_posture(
        bad_nnp,
        internal_networks=internal,
        direct_egress_blocked=True,
        rpc_authenticated=True,
        landlock_enforced=True,
        cgroup_enforced=True,
        workspace_isolated=True,
    )
    ok, failures = docker_attestation.validate_docker_attestation(
        docker_attestation.sign_docker_attestation(att, key), hmac_key=key
    )
    assert ok is False and "docker_no_new_privileges" in failures

    # Extra cap_add on control service must fail
    bad_cap = list(base)
    bad_cap[0] = replace(bad_cap[0], cap_add=("NET_ADMIN",))
    att2 = docker_attestation.evaluate_container_posture(
        bad_cap,
        internal_networks=internal,
        direct_egress_blocked=True,
        rpc_authenticated=True,
        landlock_enforced=True,
        cgroup_enforced=True,
        workspace_isolated=True,
    )
    ok2, failures2 = docker_attestation.validate_docker_attestation(
        docker_attestation.sign_docker_attestation(att2, key), hmac_key=key
    )
    assert ok2 is False and "docker_cap_drop_all" in failures2

    # Missing mandatory control service (drop sentinel) must fail
    missing_svc = [c for c in base if c.service != "sentinel"]
    att3 = docker_attestation.evaluate_container_posture(
        missing_svc,
        internal_networks=internal,
        direct_egress_blocked=True,
        rpc_authenticated=True,
        landlock_enforced=True,
        cgroup_enforced=True,
        workspace_isolated=True,
    )
    ok3, failures3 = docker_attestation.validate_docker_attestation(
        docker_attestation.sign_docker_attestation(att3, key), hmac_key=key
    )
    assert ok3 is False and "docker_non_root_services" in failures3

    # /run host mount must fail
    bad_mnt = list(base)
    bad_mnt[-1] = replace(bad_mnt[-1], mounts=("/run/",))
    att4 = docker_attestation.evaluate_container_posture(
        bad_mnt,
        internal_networks=internal,
        direct_egress_blocked=True,
        rpc_authenticated=True,
        landlock_enforced=True,
        cgroup_enforced=True,
        workspace_isolated=True,
    )
    ok4, failures4 = docker_attestation.validate_docker_attestation(
        docker_attestation.sign_docker_attestation(att4, key), hmac_key=key
    )
    assert ok4 is False and "docker_no_docker_socket" in failures4
