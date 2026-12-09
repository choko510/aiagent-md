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


def test_r1_03_gen_secrets_upgrade_safe_and_preserves_existing_bytes(tmp_path: Path) -> None:
    import subprocess

    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "deploy" / "scripts" / "gen-secrets.sh"
    sec_dir = tmp_path / "secrets"

    env = {**os.environ, "AIAGENT_SECRETS_DIR": str(sec_dir), "AIAGENT_GEN_SECRETS_ALLOW_NON_ROOT": "1"}
    r1 = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, check=False)
    assert r1.returncode == 0, r1.stderr
    assert (sec_dir / "attestation_hmac_key").is_file()
    assert (sec_dir / "migrate_dsn").is_file()

    # Record existing secret bytes & simulate older install missing attestation_hmac_key
    (sec_dir / "anthropic_api_key").write_text("sk-ant-test-preserve-me", encoding="utf-8")
    before = {p.name: p.read_bytes() for p in sec_dir.iterdir() if p.is_file()}
    (sec_dir / "attestation_hmac_key").unlink()

    # Re-run gen-secrets.sh: must succeed, recreate missing attestation_hmac_key, preserve all others byte-for-byte
    r2 = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, check=False)
    assert r2.returncode == 0, r2.stderr
    assert (sec_dir / "attestation_hmac_key").is_file()
    assert len((sec_dir / "attestation_hmac_key").read_text(encoding="utf-8").strip()) == 64

    for name, orig_bytes in before.items():
        if name == "attestation_hmac_key":
            continue
        assert (sec_dir / name).read_bytes() == orig_bytes, f"secret {name} was unexpectedly modified!"


def _make_mock_compose_config_json() -> str:
    services: dict[str, object] = {}
    for svc in docker_attestation.CONTROL_SERVICES:
        sec_list = [f"{svc}_dsn"]
        if svc == "api":
            sec_list = ["api_dsn", "api_model_rpc_key"]
        elif svc == "model-gateway":
            sec_list = ["model_gateway_dsn", "model_gateway_rpc_keys"]
        elif svc == "tool-gateway":
            sec_list = ["tool_gateway_dsn", "tool_gateway_rpc_keys"]
        services[svc] = {
            "image": f"aiagent/{svc}:dev",
            "user": "10001:10001",
            "read_only": True,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "networks": {"db": {}, "rpc": {}, "egress": {}} if svc == "sentinel" else {"db": {}, "rpc": {}},
            "secrets": [{"source": s} for s in sec_list],
        }
    services["cell"] = {
        "image": "aiagent/cell:dev",
        "user": "0:0",
        "read_only": True,
        "cap_drop": ["ALL"],
        "cap_add": ["SETUID", "SETGID", "SYS_ADMIN", "CHOWN", "KILL"],
        "security_opt": ["seccomp=../docker/seccomp-cell.json"],
        "networks": {"sandbox-rpc": {}},
        "secrets": [{"source": "sandbox_rpc_key"}, {"source": "sandbox_grant_key"}],
        "deploy": {"resources": {"limits": {"memory": "768m", "pids": 256}}},
    }
    return json.dumps(
        {
            "services": services,
            "networks": {
                "db": {"internal": True},
                "rpc": {"internal": True},
                "sandbox-rpc": {"internal": True},
                "egress": {"internal": False},
            },
        }
    )


def _make_docker_inspect_json(services: tuple[str, ...]) -> str:
    items = []
    for svc in services:
        is_cell = svc == "cell"
        secrets_list = (
            ["sandbox_rpc_key", "sandbox_grant_key"]
            if is_cell
            else (
                ["api_dsn", "api_model_rpc_key"]
                if svc == "api"
                else (
                    ["model_gateway_dsn", "model_gateway_rpc_keys"]
                    if svc == "model-gateway"
                    else (["tool_gateway_dsn", "tool_gateway_rpc_keys"] if svc == "tool-gateway" else [f"{svc}_dsn"])
                )
            )
        )
        nets = (
            {"aiagent_sandbox_rpc": {}}
            if is_cell
            else (
                {"aiagent_db": {}, "aiagent_rpc": {}, "aiagent_egress": {}}
                if svc == "sentinel"
                else {"aiagent_db": {}, "aiagent_rpc": {}}
            )
        )
        items.append(
            {
                "Id": f"{svc}-abcdef1234567890",
                "Image": f"sha256:{svc}0001234567890",
                "Config": {
                    "User": "0:0" if is_cell else "10001:10001",
                    "Labels": {"com.docker.compose.service": svc},
                },
                "HostConfig": {
                    "Privileged": False,
                    "ReadonlyRootfs": True,
                    "CapDrop": ["ALL"],
                    "CapAdd": ["SETUID", "SETGID", "SYS_ADMIN", "CHOWN", "KILL"] if is_cell else [],
                    "SecurityOpt": ["seccomp=../docker/seccomp-cell.json"] if is_cell else ["no-new-privileges:true"],
                    "PidMode": "",
                    "IpcMode": "",
                    "NetworkMode": "aiagent_sandbox_rpc" if is_cell else "aiagent_rpc",
                    "Memory": 768 * 1024 * 1024,
                    "PidsLimit": 256,
                },
                "NetworkSettings": {"Networks": nets},
                "Mounts": [{"Source": f"/secrets/{s}", "Destination": f"/run/secrets/{s}"} for s in secrets_list],
            }
        )
    return json.dumps(items)


def test_r1_03_cold_bootstrap_state_machine_non_circular_lifecycle(tmp_path: Path) -> None:
    import subprocess

    compose_dir = tmp_path / "deploy" / "compose"
    compose_dir.mkdir(parents=True)
    (compose_dir / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (compose_dir / "compose.core-2g.yaml").write_text("services: {}\n", encoding="utf-8")
    (compose_dir / "egress.json.example").write_text('{"destinations":{"api":{}}}\n', encoding="utf-8")
    sec_dir = compose_dir / "secrets"
    sec_dir.mkdir()
    key = secrets.token_bytes(32)
    (sec_dir / "attestation_hmac_key").write_text(key.hex(), encoding="utf-8")

    paths = ops.DeployPaths.from_repo(
        tmp_path,
        secrets_dir=sec_dir,
        isolation_file=compose_dir / "isolation.json",
    )

    commands_seen: list[list[str]] = []
    started_services: list[str] = []

    def mock_runner(cmd: list[str], env: dict[str, str] | None, timeout: int) -> subprocess.CompletedProcess[str]:
        commands_seen.append(cmd)
        if cmd[:3] == ["docker", "compose", "version"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="Docker Compose version v2.29.0\n", stderr="")
        if cmd[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        if "config" in cmd and "--format" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=_make_mock_compose_config_json(), stderr="")
        if "up" in cmd and "--no-deps" in cmd and "cell" in cmd:
            # Verify NO control service has been started yet AND isolation.json does not exist yet!
            assert not started_services
            assert not (compose_dir / "isolation.json").exists()
            started_services.append("cell")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "up" in cmd and "postgres" in cmd:
            # Verify signed bootstrap-probe isolation.json ALREADY exists before DB/control services start!
            assert (compose_dir / "isolation.json").is_file()
            iso_data = json.loads((compose_dir / "isolation.json").read_text(encoding="utf-8"))
            assert iso_data["attestationPhase"] == "bootstrap-probe"
            started_services.append("postgres")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "up" in cmd and "migrate" in cmd:
            started_services.append("migrate")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "up" in cmd and "sentinel" in cmd:
            started_services.extend(ops.CONTROL_PLANE_SERVICES)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "ps" in cmd and "-q" in cmd:
            ids = [f"{s}-id" for s in started_services if s not in ("postgres", "migrate", "edge")]
            return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(ids) + "\n", stderr="")
        if len(cmd) >= 2 and cmd[1] == "inspect":
            svcs = tuple(s for s in started_services if s not in ("postgres", "migrate", "edge"))
            return subprocess.CompletedProcess(cmd, 0, stdout=_make_docker_inspect_json(svcs), stderr="")
        if len(cmd) >= 3 and cmd[1] == "network" and cmd[2] == "inspect":
            nets = [
                {"Name": "aiagent_db", "Internal": True},
                {"Name": "aiagent_rpc", "Internal": True},
                {"Name": "aiagent_sandbox_rpc", "Internal": True},
                {"Name": "aiagent_egress", "Internal": False},
            ]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(nets), stderr="")
        if "exec" in cmd and "cell" in cmd:
            script = cmd[-1]
            if "rofs_denied" in script:
                out = json.dumps({"rofs_denied": True, "landlock": True, "lsm": "landlock"})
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
                out = json.dumps(
                    {"ws_dir": True, "no_sock": True, "cross_task_ok": True, "leaked_secrets": [], "ok": True}
                )
            elif "unauth_rejected" in script:
                out = json.dumps({"unauth_rejected": True})
            else:
                out = "{}"
            return subprocess.CompletedProcess(cmd, 0, stdout=out + "\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    res = ops.cold_bootstrap(
        paths,
        deployment_mode="docker",
        resource_profile="core-2g",
        project="aiagent-test",
        port=8099,
        min_disk_bytes=1,
        runner=mock_runner,
        readyz_probe_fn=lambda url: (200, {"ready": True}, None),
    )
    assert res["ok"] is True
    assert res["state"] == "READY"
    history_states = [h["state"] for h in res["history"]]
    assert history_states == [
        "PRECHECK",
        "IMAGES_VERIFIED",
        "SECRETS_READY",
        "ISOLATION_PROBE_RUNNING",
        "ISOLATION_VERIFIED",
        "DATABASE_READY",
        "CONTROL_SERVICES_STARTING",
        "READY",
    ]
    # Final isolation.json was upgraded to full-runtime
    final_iso = json.loads((compose_dir / "isolation.json").read_text(encoding="utf-8"))
    assert final_iso["attestationPhase"] == "full-runtime"
    assert final_iso["composeProject"] == "aiagent-test"
    assert final_iso["deploymentIdentity"] == res["deploymentState"]["deploymentIdentity"]

    # State files persisted
    saved = ops.load_deployment_state(paths.effective_deploy_state_file)
    assert saved is not None
    assert saved.bootstrapState == "READY"
    assert saved.resourceProfile == "core-2g"
    assert saved.composeOverlays == ("compose.core-2g.yaml",)
    boot_state = ops.load_bootstrap_state(paths.effective_bootstrap_state_file)
    assert boot_state["state"] == "READY"


def test_r1_03_cold_bootstrap_no_start_dry_run_and_fail_closed(tmp_path: Path) -> None:
    import subprocess

    compose_dir = tmp_path / "deploy" / "compose"
    compose_dir.mkdir(parents=True)
    (compose_dir / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (compose_dir / "compose.standard-4g.yaml").write_text("services: {}\n", encoding="utf-8")
    sec_dir = compose_dir / "secrets"
    sec_dir.mkdir()
    (sec_dir / "attestation_hmac_key").write_text(secrets.token_bytes(32).hex(), encoding="utf-8")

    paths = ops.DeployPaths.from_repo(tmp_path, secrets_dir=sec_dir, isolation_file=compose_dir / "isolation.json")

    # Dry-run returns planned states without writing state files
    dry = ops.cold_bootstrap(paths, dry_run=True)
    assert dry["dryRun"] is True and dry["plannedStates"] == list(ops.BOOTSTRAP_STATES)
    assert not paths.effective_deploy_state_file.exists()

    # Fail-closed when bootstrap-probe attestation fails: never starts postgres or control services
    started: list[str] = []

    def failing_probe_runner(
        cmd: list[str], env: dict[str, str] | None, timeout: int
    ) -> subprocess.CompletedProcess[str]:
        if "up" in cmd:
            started.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="Docker Compose version v2.29.0\n", stderr="")

    with pytest.raises(ops.OpsError, match="bootstrap-probe attestation failed"):
        ops.cold_bootstrap(
            paths,
            min_disk_bytes=1,
            runner=failing_probe_runner,
            attest_fn=lambda *a, **kw: {"ok": False, "failures": ["docker_direct_egress_blocked"]},
        )
    assert len(started) == 1 and "cell" in started[0]
    assert not any("postgres" in s or "api" in s for s in started)


def test_r1_08_deployment_state_prevents_profile_and_tier_drift(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    compose_dir = tmp_path / "deploy" / "compose"
    compose_dir.mkdir(parents=True)
    (compose_dir / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (compose_dir / "compose.core-2g.yaml").write_text("services: {}\n", encoding="utf-8")
    (compose_dir / "compose.kvm-legacy.yaml").write_text("services: {}\n", encoding="utf-8")

    state = ops.DeploymentState(
        deploymentIdentity="dep-prod-core2g",
        deploymentMode="docker",
        resourceProfile="core-2g",
        composeProject="prod-alpha",
        composeOverlays=("compose.core-2g.yaml",),
        dockerContext="prod-ctx",
        imagePrefix="ghcr.io/example/aiagent",
        imageTag="v1.2.3",
        port=9090,
        dataVolume="pgdata",
        isolationAttestationPath="./isolation.json",
        bootstrapState="READY",
        profile="production",
    )
    ops.save_deployment_state(compose_dir / ".aiagent-deploy.json", state)

    # Running restart, docker-attest, uninstall WITHOUT --profile or --project must stay locked on production + core-2g!
    for subcmd in (["restart", "--dry-run"], ["docker-attest", "--dry-run"], ["uninstall", "--dry-run"]):
        rc = ops.main(["--repo-root", str(tmp_path), *subcmd, "--json"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["project"] == "prod-alpha"
        assert any("compose.core-2g.yaml" in cf for cf in payload["composeFiles"])
        assert not any("compose.dev.yaml" in cf for cf in payload["composeFiles"])
        if "profile" in payload:
            assert payload["profile"] == "production"

    # DeployPaths.from_repo automatically picks up persisted isolationAttestationPath
    paths = ops.DeployPaths.from_repo(tmp_path)
    assert paths.isolation_file == (compose_dir / "isolation.json").resolve()

    # Legacy KVM mode compatibility
    kvm_overlays = ops.resolve_compose_overlays(
        profile="production", deployment_mode="kvm", resource_profile="standard-4g"
    )
    assert kvm_overlays == ("compose.kvm-legacy.yaml",)
    kvm_state = ops.DeploymentState(
        deploymentIdentity="dep-kvm-legacy",
        deploymentMode="kvm",
        resourceProfile="standard-4g",
        composeProject="aiagent-kvm",
        composeOverlays=kvm_overlays,
        isolationAttestationPath="/etc/aiagent/isolation.json",
        profile="production",
    )
    cmd = ops._compose_cmd(paths, "production", "aiagent-kvm", "up", "-d", state=kvm_state)
    assert any("compose.kvm-legacy.yaml" in arg for arg in cmd)
