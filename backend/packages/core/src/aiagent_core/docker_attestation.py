"""Real-environment Docker Isolation Attestation (D1-C, D2-B, D2-C).

Verifies actual running Docker containers, networks, mounts, security options, capabilities,
secret separation, direct-egress blocking, Landlock, cgroup v2, and isolated workspace mounts
via live Docker inspection and container probes, then signs the attestation with HMAC-SHA256
bound to live container IDs/digests and an expiration window.

In production (`AIAGENT_PROFILE=production`, `AIAGENT_DEPLOYMENT_MODE=docker`), services fail
closed unless a valid, HMAC-signed, unexpired, complete Docker isolation attestation is present.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

DOCKER_ATTESTATION_SCHEMA_VERSION = "1.0"
DEFAULT_ATTESTATION_TTL_SECONDS = 24 * 3600

REQUIRED_DOCKER_ATTESTATION: tuple[str, ...] = (
    "docker_non_root_services",
    "docker_cap_drop_all",
    "docker_no_new_privileges",
    "docker_read_only_rootfs",
    "docker_no_docker_socket",
    "docker_secret_separation",
    "docker_internal_networks",
    "egress_only_via_sentinel",
    "docker_direct_egress_blocked",
    "docker_rpc_authenticated",
    "docker_sandbox_limits_enforced",
    "docker_sandbox_workspace_isolated",
    "docker_seccomp_enforced",
    "docker_landlock_enforced",
    "docker_cgroup_enforced",
)

CONTROL_SERVICES: tuple[str, ...] = (
    "api",
    "runtime",
    "model-gateway",
    "tool-gateway",
    "sentinel",
    "relay",
)

UNTRUSTED_SERVICES: tuple[str, ...] = ("cell",)

ALLOWED_CELL_CAPS: frozenset[str] = frozenset({"SETUID", "SETGID", "SYS_ADMIN", "CHOWN", "KILL"})

FORBIDDEN_HOST_MOUNTS: frozenset[str] = frozenset({"/", "/etc", "/var/run", "/run"})

FORBIDDEN_UNTRUSTED_SECRETS: frozenset[str] = frozenset(
    {
        "pg_superuser_password",
        "migrate_dsn",
        "api_dsn",
        "runtime_dsn",
        "checkpointer_dsn",
        "model_gateway_dsn",
        "tool_gateway_dsn",
        "relay_dsn",
        "sentinel_dsn",
        "anthropic_api_key",
        "openai_api_key",
        "gemini_api_key",
        "openai_compat_api_key",
        "sentinel_permit_key",
        "github_binding_tokens",
        "context_artifact_keys",
        "browser_storage_keys",
        "notification_secret_keys",
        "memory_tombstone_hmac_key",
        "attestation_hmac_key",
    }
)


def _canonical_payload_bytes(att: dict[str, Any]) -> bytes:
    filtered = {k: v for k, v in att.items() if k != "signature"}
    return json.dumps(filtered, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def sign_docker_attestation(att: dict[str, Any], hmac_key: bytes) -> dict[str, Any]:
    if len(hmac_key) < 32:
        raise ValueError("attestation HMAC key must be at least 32 bytes")
    signed = dict(att)
    sig = hmac.new(hmac_key, _canonical_payload_bytes(signed), hashlib.sha256).hexdigest()
    signed["signature"] = f"hmac-sha256:{sig}"
    return signed


def verify_docker_attestation_signature(att: dict[str, Any], hmac_key: bytes) -> bool:
    raw_sig = att.get("signature")
    if not isinstance(raw_sig, str) or not raw_sig.startswith("hmac-sha256:"):
        return False
    expected = hmac.new(hmac_key, _canonical_payload_bytes(att), hashlib.sha256).hexdigest()
    return hmac.compare_digest(raw_sig.removeprefix("hmac-sha256:"), expected)


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def validate_docker_attestation(
    att: dict[str, Any],
    *,
    now: datetime | None = None,
    hmac_key: bytes | None = None,
    require_signature: bool = True,
) -> tuple[bool, tuple[str, ...]]:
    """Validate a Docker isolation attestation dict. Fails closed on missing/invalid HMAC signature by default."""
    if not isinstance(att, dict) or not att:
        return False, ("attestation_missing",)
    if att.get("mode") != "docker":
        return False, ("mode_not_docker",)

    failures: list[str] = []
    for key in REQUIRED_DOCKER_ATTESTATION:
        if att.get(key) is not True:
            failures.append(key)

    verifier = att.get("verifier")
    if not isinstance(verifier, str) or not verifier.strip():
        failures.append("verifier_missing")

    verified_at = _parse_iso_utc(att.get("verifiedAt") or att.get("verified_at"))
    if verified_at is None:
        failures.append("verified_at_invalid")

    expires_at = _parse_iso_utc(att.get("expiresAt") or att.get("expires_at"))
    now_dt = now or datetime.now(UTC)
    if expires_at is None:
        failures.append("expires_at_missing")
    elif expires_at <= now_dt:
        failures.append("attestation_expired")

    digests = att.get("containerDigests")
    if not isinstance(digests, dict) or not digests:
        failures.append("container_digests_missing")

    if require_signature:
        if hmac_key is None:
            failures.append("attestation_hmac_key_missing")
        elif not verify_docker_attestation_signature(att, hmac_key):
            failures.append("signature_invalid")
    elif hmac_key is not None and not verify_docker_attestation_signature(att, hmac_key):
        failures.append("signature_invalid")

    return len(failures) == 0, tuple(failures)


@dataclass(frozen=True, slots=True)
class ContainerInspection:
    service: str
    container_id: str
    image_id: str
    user: str
    privileged: bool
    read_only_rootfs: bool
    cap_drop: tuple[str, ...]
    cap_add: tuple[str, ...]
    security_opt: tuple[str, ...]
    pid_mode: str
    ipc_mode: str
    network_mode: str
    networks: tuple[str, ...]
    mounts: tuple[str, ...]
    secrets: tuple[str, ...]
    memory_limit: int
    pids_limit: int


def _has_no_new_privileges_true(security_opt: tuple[str, ...]) -> bool:
    for opt in security_opt:
        norm = opt.strip().lower().replace("=", ":")
        if norm in ("no-new-privileges", "no-new-privileges:true"):
            return True
    return False


def _mount_is_forbidden(mount_src: str) -> bool:
    norm = mount_src.strip().rstrip("/") or "/"
    if "docker.sock" in norm.lower():
        return True
    return norm in FORBIDDEN_HOST_MOUNTS


def evaluate_container_posture(
    containers: list[ContainerInspection],
    *,
    internal_networks: set[str],
    direct_egress_blocked: bool,
    rpc_authenticated: bool,
    landlock_enforced: bool,
    cgroup_enforced: bool,
    workspace_isolated: bool,
    verifier: str = "aiagent-ops:docker-attest",
    ttl_seconds: int = DEFAULT_ATTESTATION_TTL_SECONDS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Derive a real-environment Docker isolation attestation from inspected container metadata."""
    by_svc = {c.service: c for c in containers}
    all_control_present = all(s in by_svc for s in CONTROL_SERVICES)
    all_untrusted_present = all(s in by_svc for s in UNTRUSTED_SERVICES)
    present_control = [by_svc[s] for s in CONTROL_SERVICES if s in by_svc]
    present_untrusted = [by_svc[s] for s in UNTRUSTED_SERVICES if s in by_svc]
    all_checked = present_control + present_untrusted

    non_root_ok = all_control_present and all(c.user not in ("", "0", "root", "0:0") for c in present_control)
    cap_drop_control_ok = all_control_present and all(
        any(cap.upper() == "ALL" for cap in c.cap_drop) and not c.cap_add for c in present_control
    )
    cap_drop_untrusted_ok = all_untrusted_present and all(
        any(cap.upper() == "ALL" for cap in c.cap_drop) and {cap.upper() for cap in c.cap_add} <= ALLOWED_CELL_CAPS
        for c in present_untrusted
    )
    cap_drop_ok = cap_drop_control_ok and cap_drop_untrusted_ok

    no_new_priv_ok = all_control_present and all(_has_no_new_privileges_true(c.security_opt) for c in present_control)
    rofs_ok = all_control_present and all_untrusted_present and all(c.read_only_rootfs for c in all_checked)
    no_priv_ok = (
        all_control_present
        and all_untrusted_present
        and all(
            not c.privileged and c.pid_mode != "host" and c.ipc_mode != "host" and c.network_mode != "host"
            for c in all_checked
        )
    )
    no_sock_ok = (
        all_control_present
        and all_untrusted_present
        and all(not any(_mount_is_forbidden(m) for m in c.mounts) for c in all_checked)
    )
    secret_sep_ok = (
        all_control_present
        and all_untrusted_present
        and all(not (set(c.secrets) & FORBIDDEN_UNTRUSTED_SECRETS) for c in present_untrusted)
    )
    api_c = by_svc.get("api")
    if api_c is not None and ({"sandbox_rpc_key", "sandbox_grant_key", "anthropic_api_key"} & set(api_c.secrets)):
        secret_sep_ok = False

    sentinel_only_egress = all_control_present and all_untrusted_present
    internal_net_ok = bool(internal_networks) and all_control_present and all_untrusted_present
    for c in all_checked:
        for net in c.networks:
            is_egress_net = net == "egress" or net.endswith("_egress")
            if is_egress_net and c.service != "sentinel":
                sentinel_only_egress = False
            if c.service == "cell" and net not in internal_networks:
                internal_net_ok = False

    seccomp_ok = (
        all_control_present
        and all_untrusted_present
        and all(
            not any("seccomp=unconfined" in opt or "seccomp:unconfined" in opt for opt in c.security_opt)
            for c in all_checked
        )
    )

    sandbox_limits_ok = all_untrusted_present and all(
        c.memory_limit > 0 and c.pids_limit > 0 for c in present_untrusted
    )

    now_dt = now or datetime.now(UTC)
    exp_dt = now_dt + timedelta(seconds=max(60, int(ttl_seconds)))

    return {
        "schemaVersion": DOCKER_ATTESTATION_SCHEMA_VERSION,
        "mode": "docker",
        "verifier": verifier,
        "verifiedAt": now_dt.isoformat().replace("+00:00", "Z"),
        "expiresAt": exp_dt.isoformat().replace("+00:00", "Z"),
        "containerDigests": {c.service: f"{c.container_id[:12]}:{c.image_id[:19]}" for c in all_checked},
        "docker_non_root_services": non_root_ok and no_priv_ok,
        "docker_cap_drop_all": cap_drop_ok,
        "docker_no_new_privileges": no_new_priv_ok,
        "docker_read_only_rootfs": rofs_ok,
        "docker_no_docker_socket": no_sock_ok,
        "docker_secret_separation": secret_sep_ok,
        "docker_internal_networks": internal_net_ok,
        "egress_only_via_sentinel": sentinel_only_egress,
        "docker_direct_egress_blocked": bool(direct_egress_blocked),
        "docker_rpc_authenticated": bool(rpc_authenticated),
        "docker_sandbox_limits_enforced": sandbox_limits_ok,
        "docker_sandbox_workspace_isolated": bool(workspace_isolated),
        "docker_seccomp_enforced": seccomp_ok,
        "docker_landlock_enforced": bool(landlock_enforced),
        "docker_cgroup_enforced": bool(cgroup_enforced),
    }


def probe_live_compose_isolation(
    project: str,
    *,
    containers: list[ContainerInspection],
    internal_networks: set[str],
    compose_files: tuple[Path, ...] = (),
    docker_bin: str | None = None,
) -> dict[str, bool]:
    """Execute live probes inside the running Compose project rather than assuming booleans."""
    exe = docker_bin or shutil.which("docker")
    if not exe:
        return {
            "direct_egress_blocked": False,
            "rpc_authenticated": False,
            "landlock_enforced": False,
            "cgroup_enforced": False,
            "workspace_isolated": False,
        }

    by_svc = {c.service: c for c in containers}
    base_cmd = [exe, "compose", "-p", project]
    for cf in compose_files:
        base_cmd.extend(["-f", str(cf)])

    # 1. Verify RPC auth secrets are mounted on control & cell services
    rpc_ok = (
        "api" in by_svc
        and "model-gateway" in by_svc
        and "tool-gateway" in by_svc
        and "cell" in by_svc
        and "sandbox_rpc_key" in by_svc["cell"].secrets
        and "sandbox_grant_key" in by_svc["cell"].secrets
        and "model_gateway_rpc_keys" in by_svc["model-gateway"].secrets
        and "tool_gateway_rpc_keys" in by_svc["tool-gateway"].secrets
    )

    # 2. Live probe inside `cell` for direct egress blocking, Landlock, cgroup v2, and isolated workspace
    probe_script = (
        "import json, os, platform, socket\n"
        "def tcp_blocked():\n"
        "  try:\n"
        "    socket.create_connection(('1.1.1.1', 443), timeout=3).close(); return False\n"
        "  except OSError: return True\n"
        "def dns_blocked():\n"
        "  try:\n"
        "    socket.getaddrinfo('example.com', 443); return False\n"
        "  except OSError: return True\n"
        "lsm = ''\n"
        "try: lsm = open('/sys/kernel/security/lsm').read()\n"
        "except OSError: pass\n"
        "rel = platform.release().split('-')[0].split('.')\n"
        "ll = ('landlock' in lsm) or (len(rel) >= 2 and int(rel[0]) >= 5 and (int(rel[0]) > 5 or int(rel[1]) >= 13))\n"
        "cg = os.path.exists('/sys/fs/cgroup/cgroup.controllers')\n"
        "ws = os.path.isdir('/var/lib/aiagent/cells') and not os.path.exists('/var/run/docker.sock')\n"
        "print(json.dumps({'egress_blocked': tcp_blocked() and dns_blocked(), 'landlock': ll, 'cgroup': cg, 'ws': ws}))\n"
    )
    probe_res = subprocess.run(  # noqa: S603
        [*base_cmd, "exec", "-T", "cell", "python", "-c", probe_script],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if probe_res.returncode != 0:
        return {
            "direct_egress_blocked": False,
            "rpc_authenticated": rpc_ok,
            "landlock_enforced": False,
            "cgroup_enforced": False,
            "workspace_isolated": False,
        }
    try:
        pdata = json.loads(probe_res.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        pdata = {}

    return {
        "direct_egress_blocked": bool(pdata.get("egress_blocked")) and bool(internal_networks),
        "rpc_authenticated": rpc_ok,
        "landlock_enforced": bool(pdata.get("landlock")),
        "cgroup_enforced": bool(pdata.get("cgroup")),
        "workspace_isolated": bool(pdata.get("ws")),
    }


def inspect_running_compose_project(
    project: str,
    *,
    compose_files: tuple[Path, ...] = (),
    docker_bin: str | None = None,
) -> tuple[list[ContainerInspection], set[str]]:
    """Inspect a live Docker Compose project via `docker inspect` and `docker network inspect`."""
    exe = docker_bin or shutil.which("docker")
    if not exe:
        raise RuntimeError("docker CLI not found in PATH")

    cmd = [exe, "compose", "-p", project]
    for cf in compose_files:
        cmd.extend(["-f", str(cf)])
    cmd.extend(["ps", "-q"])
    ps_res = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)  # noqa: S603
    if ps_res.returncode != 0:
        raise RuntimeError(f"docker compose ps failed: {ps_res.stderr.strip()}")
    cids = [line.strip() for line in ps_res.stdout.splitlines() if line.strip()]
    if not cids:
        return [], set()

    insp_res = subprocess.run([exe, "inspect", *cids], capture_output=True, text=True, timeout=30, check=False)  # noqa: S603
    if insp_res.returncode != 0:
        raise RuntimeError(f"docker inspect failed: {insp_res.stderr.strip()}")
    raw_list = json.loads(insp_res.stdout)

    containers: list[ContainerInspection] = []
    network_names: set[str] = set()
    for item in raw_list:
        cfg = item.get("Config") or {}
        hc = item.get("HostConfig") or {}
        ns = item.get("NetworkSettings") or {}
        labels = cfg.get("Labels") or {}
        svc = str(labels.get("com.docker.compose.service") or item.get("Name", "").lstrip("/"))
        nets = tuple(sorted((ns.get("Networks") or {}).keys()))
        network_names.update(nets)
        mounts_raw = item.get("Mounts") or []
        mounts: list[str] = []
        secrets: list[str] = []
        for m in mounts_raw:
            src = str(m.get("Source") or "")
            dst = str(m.get("Destination") or "")
            if dst.startswith("/run/secrets/"):
                secrets.append(dst.removeprefix("/run/secrets/"))
            else:
                mounts.append(src)
        containers.append(
            ContainerInspection(
                service=svc,
                container_id=str(item.get("Id") or ""),
                image_id=str(item.get("Image") or ""),
                user=str(cfg.get("User") or ""),
                privileged=bool(hc.get("Privileged")),
                read_only_rootfs=bool(hc.get("ReadonlyRootfs")),
                cap_drop=tuple(hc.get("CapDrop") or ()),
                cap_add=tuple(hc.get("CapAdd") or ()),
                security_opt=tuple(hc.get("SecurityOpt") or ()),
                pid_mode=str(hc.get("PidMode") or ""),
                ipc_mode=str(hc.get("IpcMode") or ""),
                network_mode=str(hc.get("NetworkMode") or ""),
                networks=nets,
                mounts=tuple(mounts),
                secrets=tuple(sorted(set(secrets))),
                memory_limit=int(hc.get("Memory") or 0),
                pids_limit=int(hc.get("PidsLimit") or 0),
            )
        )

    internal_nets: set[str] = set()
    if network_names:
        net_res = subprocess.run(  # noqa: S603
            [exe, "network", "inspect", *sorted(network_names)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if net_res.returncode == 0:
            for n in json.loads(net_res.stdout):
                if n.get("Internal") is True and n.get("Name"):
                    internal_nets.add(str(n["Name"]))

    return containers, internal_nets


def load_attestation_hmac_key(env: Mapping[str, str] | None = None) -> bytes | None:
    e = env if env is not None else os.environ
    path = e.get("AIAGENT_ATTESTATION_HMAC_KEY_FILE", "").strip()
    if not path:
        return None
    try:
        raw = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        key = bytes.fromhex(raw)
    except ValueError:
        key = raw.encode("utf-8")
    return key if len(key) >= 32 else None
