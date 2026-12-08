"""D4 & D5 Platform Doctor, Operator CLI Lifecycle, and Installer Safety Tests (PLAT-05, OPS-01..08)."""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

import pytest
from aiagent_core import docker_attestation, ops, platform_doctor


def test_platform_doctor_returns_valid_schema_and_detects_world_readable_secrets(tmp_path: Path) -> None:
    sec_dir = tmp_path / "secrets"
    sec_dir.mkdir()
    bad_file = sec_dir / "api_dsn"
    bad_file.write_text("secret-value", encoding="utf-8")
    os.chmod(bad_file, 0o644)  # world-readable!

    rep = platform_doctor.run_platform_doctor(secrets_dir=sec_dir, port=59991, min_disk_gib=0.1)
    assert rep["schemaVersion"] == "1.0"
    assert rep["overallStatus"] in (
        "SUPPORTED",
        "SUPPORTED_WITH_LIMITATIONS",
        "UNSUPPORTED",
        "BLOCKED_BY_ENVIRONMENT",
        "NOT_VERIFIED",
    )
    by_name = {c["name"]: c for c in rep["checks"]}
    assert by_name["secret_permissions"]["status"] == "BLOCKED_BY_ENVIRONMENT"
    assert by_name["system_clock"]["status"] == "SUPPORTED"

    # Fix permissions -> secret_permissions becomes SUPPORTED
    os.chmod(bad_file, 0o440)
    rep2 = platform_doctor.run_platform_doctor(secrets_dir=sec_dir, port=59991, min_disk_gib=0.1)
    by_name2 = {c["name"]: c for c in rep2["checks"]}
    assert by_name2["secret_permissions"]["status"] == "SUPPORTED"


def test_ops_cli_new_docker_first_subcommands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # 1. platform-doctor --json
    rc = ops.main(
        ["platform-doctor", "--secrets-dir", str(tmp_path), "--port", "59992", "--min-disk-gb", "0.1", "--json"]
    )
    assert rc in (0, 2)  # 2 when docker CLI absent in sandbox
    payload = json.loads(capsys.readouterr().out)
    assert payload["schemaVersion"] == "1.0"

    # 2. docker-attest --dry-run
    rc_att = ops.main(["docker-attest", "--dry-run", "--json"])
    assert rc_att == 0
    att_out = json.loads(capsys.readouterr().out)
    assert att_out["kind"] == "ops_docker_attest" and att_out["dryRun"] is True

    # 3. restart --dry-run
    rc_rst = ops.main(["restart", "--dry-run", "--json"])
    assert rc_rst == 0
    assert json.loads(capsys.readouterr().out)["dryRun"] is True

    # 4. repair --dry-run
    rc_rep = ops.main(["repair", "--dry-run", "--json"])
    assert rc_rep == 0
    assert json.loads(capsys.readouterr().out)["kind"] == "ops_repair"

    # 5. uninstall without --confirm fails closed
    rc_uni_fail = ops.main(["uninstall", "--json"])
    assert rc_uni_fail == 2
    capsys.readouterr()

    # 6. uninstall --dry-run protects data by default
    rc_uni_dry = ops.main(["uninstall", "--dry-run", "--json"])
    assert rc_uni_dry == 0
    uni_out = json.loads(capsys.readouterr().out)
    assert uni_out["dataProtected"] is True and uni_out["purgeData"] is False


def test_ops_verify_attestation_file_supports_docker_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    containers = [
        docker_attestation.ContainerInspection(
            service=svc,
            container_id=f"{svc}-111111111111",
            image_id="sha256:1234567890abcdef",
            user="10001:10001" if svc != "cell" else "0:0",
            privileged=False,
            read_only_rootfs=True,
            cap_drop=("ALL",),
            cap_add=() if svc != "cell" else ("SETUID", "SETGID", "SYS_ADMIN", "CHOWN", "KILL"),
            security_opt=("no-new-privileges:true",) if svc != "cell" else ("seccomp=../docker/seccomp-cell.json",),
            pid_mode="",
            ipc_mode="",
            network_mode="aiagent_rpc",
            networks=("aiagent_db", "aiagent_rpc", "aiagent_egress")
            if svc == "sentinel"
            else (("aiagent_sandbox_rpc",) if svc == "cell" else ("aiagent_db", "aiagent_rpc")),
            mounts=(),
            secrets=("sandbox_rpc_key",) if svc == "cell" else (),
            memory_limit=512 * 1024 * 1024,
            pids_limit=256,
        )
        for svc in (*docker_attestation.CONTROL_SERVICES, "cell")
    ]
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
    att_file = tmp_path / "isolation.json"
    att_file.write_text(json.dumps(signed), encoding="utf-8")

    key_file = tmp_path / "att.key"
    key_file.write_text(key.hex(), encoding="utf-8")
    monkeypatch.setenv("AIAGENT_ATTESTATION_HMAC_KEY_FILE", str(key_file))
    res = ops.verify_attestation_file(att_file)
    assert res["status"] == "VERIFIED" and res["mode"] == "docker" and res["complete"] is True
