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


def test_r1_05_attestation_binding_fields_and_mismatch_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    containers = _make_healthy_containers()
    key = secrets.token_bytes(32)
    compose_sha = docker_attestation.compute_effective_compose_sha256('{"services":{"api":{}}}')
    att = docker_attestation.evaluate_container_posture(
        containers,
        internal_networks={"aiagent_db", "aiagent_rpc", "aiagent_sandbox_rpc"},
        direct_egress_blocked=True,
        rpc_authenticated=True,
        landlock_enforced=True,
        cgroup_enforced=True,
        workspace_isolated=True,
        deployment_identity="deploy-id-001",
        docker_context="desktop-linux",
        compose_project="aiagent-prod",
        effective_compose_sha256=compose_sha,
        attestation_phase="bootstrap-probe",
    )
    signed = docker_attestation.sign_docker_attestation(att, key)
    assert signed["deploymentIdentity"] == "deploy-id-001"
    assert signed["dockerContext"] == "desktop-linux"
    assert signed["composeProject"] == "aiagent-prod"
    assert signed["effectiveComposeSha256"] == compose_sha
    assert signed["attestationPhase"] == "bootstrap-probe"
    assert len(signed["networkSecurityConfigSha256"]) == 64
    assert "api" in signed["containerIdentities"] and "cell" in signed["containerIdentities"]

    ok, failures = docker_attestation.validate_docker_attestation(
        signed,
        hmac_key=key,
        expected_deployment_identity="deploy-id-001",
        expected_compose_project="aiagent-prod",
        expected_effective_compose_sha256=compose_sha,
        expected_phase="bootstrap-probe",
    )
    assert ok is True and failures == ()

    ok_bad, fail_bad = docker_attestation.validate_docker_attestation(
        signed,
        hmac_key=key,
        expected_deployment_identity="other-id",
        expected_compose_project="other-proj",
        expected_effective_compose_sha256="deadbeef",
        expected_phase="full-runtime",
    )
    assert ok_bad is False
    assert "deployment_identity_mismatch" in fail_bad
    assert "compose_project_mismatch" in fail_bad
    assert "effective_compose_sha256_mismatch" in fail_bad
    assert "attestation_phase_mismatch" in fail_bad

    # Verify config.verify_isolation_attestation enforces bindings
    att_file = tmp_path / "isolation.json"
    att_file.write_text(json.dumps(signed), encoding="utf-8")
    key_file = tmp_path / "verify.key"
    key_file.write_text(key.hex(), encoding="utf-8")
    env_ok = {
        "AIAGENT_PROFILE": "production",
        "AIAGENT_DEPLOYMENT_MODE": "docker",
        "AIAGENT_ISOLATION_ATTESTATION_FILE": str(att_file),
        "AIAGENT_ATTESTATION_VERIFY_KEY_FILE": str(key_file),
        "AIAGENT_DEPLOYMENT_IDENTITY": "deploy-id-001",
        "AIAGENT_COMPOSE_PROJECT": "aiagent-prod",
    }
    v_ok, v_fail = config.verify_isolation_attestation(env_ok)
    assert v_ok is True and v_fail == ()

    env_wrong = {**env_ok, "AIAGENT_DEPLOYMENT_IDENTITY": "wrong-id"}
    v_bad, v_bad_fail = config.verify_isolation_attestation(env_wrong)
    assert v_bad is False and "deployment_identity_mismatch" in v_bad_fail


def test_r1_05_key_separation_ed25519_and_verify_key_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    sign_file = tmp_path / "sign.pem"
    verify_file = tmp_path / "verify.pem"
    sign_file.write_bytes(priv_pem)
    verify_file.write_bytes(pub_pem)

    att = docker_attestation.evaluate_container_posture(
        _make_healthy_containers(),
        internal_networks={"aiagent_db", "aiagent_rpc", "aiagent_sandbox_rpc"},
        direct_egress_blocked=True,
        rpc_authenticated=True,
        landlock_enforced=True,
        cgroup_enforced=True,
        workspace_isolated=True,
    )
    signed = docker_attestation.sign_docker_attestation(att, priv_pem)
    assert signed["signature"].startswith("ed25519:")

    att_file = tmp_path / "isolation.json"
    att_file.write_text(json.dumps(signed), encoding="utf-8")

    # Runtime service only has read-only AIAGENT_ATTESTATION_VERIFY_KEY_FILE (public key)
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_DEPLOYMENT_MODE", "docker")
    monkeypatch.setenv("AIAGENT_ISOLATION_ATTESTATION_FILE", str(att_file))
    monkeypatch.setenv("AIAGENT_ATTESTATION_VERIFY_KEY_FILE", str(verify_file))
    monkeypatch.delenv("AIAGENT_ATTESTATION_HMAC_KEY_FILE", raising=False)
    config.require_isolation("api")

    # Tampered payload fails closed with Ed25519 public key
    tampered = dict(signed)
    tampered["composeProject"] = "tampered"
    att_file.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(config.ConfigError, match="signature_invalid"):
        config.require_isolation("api")


def test_r1_05_active_enforcement_probes_with_injectable_runner() -> None:
    import subprocess

    containers = _make_healthy_containers()
    # Add required RPC secrets to model-gateway and tool-gateway for probe_rpc_authentication
    updated: list[docker_attestation.ContainerInspection] = []
    for c in containers:
        if c.service == "model-gateway":
            updated.append(replace(c, secrets=("model_gateway_dsn", "model_gateway_rpc_keys")))
        elif c.service == "tool-gateway":
            updated.append(replace(c, secrets=("tool_gateway_dsn", "tool_gateway_rpc_keys")))
        else:
            updated.append(c)

    def passing_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        script = cmd[-1]
        if "rofs_denied" in script:
            out = json.dumps({"rofs_denied": True, "landlock": True, "lsm": "lockdown,yama,landlock"})
        elif "memory_max" in script:
            out = json.dumps(
                {
                    "cgroup_v2": True,
                    "memory_max": "805306368",
                    "pids_max": "256",
                    "cpu_max": "100000 100000",
                    "limits_ok": True,
                }
            )
        elif "ipv6_blocked" in script:
            out = json.dumps(
                {
                    "ipv4_blocked": True,
                    "ipv6_blocked": True,
                    "dns_blocked": True,
                    "metadata_blocked": True,
                    "host_gateway_blocked": True,
                    "all_blocked": True,
                }
            )
        elif "cross_task_ok" in script:
            out = json.dumps({"ws_dir": True, "no_sock": True, "cross_task_ok": True, "leaked_secrets": [], "ok": True})
        elif "unauth_rejected" in script:
            out = json.dumps({"unauth_rejected": True})
        else:
            out = "{}"
        return subprocess.CompletedProcess(cmd, 0, stdout=out + "\n", stderr="")

    res = docker_attestation.probe_live_compose_isolation(
        "aiagent",
        containers=updated,
        internal_networks={"aiagent_sandbox_rpc"},
        docker_bin="docker",
        runner=passing_runner,
        run_live_rpc_probe=True,
    )
    assert res["direct_egress_blocked"] is True
    assert res["rpc_authenticated"] is True
    assert res["landlock_enforced"] is True
    assert res["cgroup_enforced"] is True
    assert res["workspace_isolated"] is True
    assert res["details"]["rpc"]["live_rejection_verified"] is True

    # Edge service carrying any secret must be caught by probe_secret_non_exposure
    edge_bad = replace(updated[0], service="edge", secrets=("api_dsn",))
    sec_check = docker_attestation.probe_secret_non_exposure([*updated, edge_bad])
    assert sec_check["ok"] is False and any("edge:" in v for v in sec_check["violations"])


def test_r1_05_atomic_write_and_fail_closed_failure_handler(tmp_path: Path) -> None:
    key = secrets.token_bytes(32)
    target = tmp_path / "isolation.json"
    att = docker_attestation.evaluate_container_posture(
        _make_healthy_containers(),
        internal_networks={"aiagent_db", "aiagent_rpc", "aiagent_sandbox_rpc"},
        direct_egress_blocked=True,
        rpc_authenticated=True,
        landlock_enforced=True,
        cgroup_enforced=True,
        workspace_isolated=True,
    )

    # Unsigned payload refused; file not created
    ok_u, fail_u = docker_attestation.write_attestation_atomically(target, att, verify_key=key)
    assert ok_u is False and "signature_invalid" in fail_u
    assert not target.exists()

    # Signed payload written atomically
    signed = docker_attestation.sign_docker_attestation(att, key)
    ok_s, fail_s = docker_attestation.write_attestation_atomically(target, signed, verify_key=key)
    assert ok_s is True and fail_s == ()
    assert target.is_file()

    # On failure, valid unexpired attestation is preserved untouched
    preserved = docker_attestation.handle_attestation_failure(target, verify_key=key)
    assert preserved["existingValidPreserved"] is True and preserved["staleAttestationInvalidated"] is False
    assert target.is_file()

    # Expired attestation is invalidated/removed on failure (never silently kept)
    expired = dict(signed)
    expired["expiresAt"] = (datetime.now(UTC) - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    expired = docker_attestation.sign_docker_attestation(expired, key)
    target.write_text(json.dumps(expired), encoding="utf-8")
    cleared = docker_attestation.handle_attestation_failure(target, verify_key=key)
    assert cleared["existingValidPreserved"] is False and cleared["staleAttestationInvalidated"] is True
    assert not target.exists()


def test_r1_05_recovery_observability_preflight_expiration_and_phase() -> None:
    rep = recovery_observability.evaluate_production_preflight(
        profile="production",
        deployment_mode="docker",
        docker_attested=True,
        attestation_expired=True,
        attestation_phase="bootstrap-probe",
        deployment_identity="dep-123",
        sentinel_reachable=True,
        rls_enabled=True,
        production_hard_off_intact=True,
    )
    assert rep.passed is False
    assert "docker_isolation_attestation_expired" in rep.missing_requirements
    assert rep.attestation_phase == "bootstrap-probe"
    assert rep.deployment_identity == "dep-123"
