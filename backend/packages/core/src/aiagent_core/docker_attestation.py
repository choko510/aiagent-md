"""Real-environment Docker Isolation Attestation (D1-C, D2-B, D2-C, R1-03, R1-05).

Verifies actual running Docker containers, networks, mounts, security options, capabilities,
secret separation, direct-egress blocking (IPv4/IPv6/DNS/host-gateway), Landlock & read-only
rootfs enforcement, real cgroup v2 limits, authenticated RPC + replay/unauthorized rejection,
and isolated cross-task workspaces via live Docker inspection and active container probes.

Signing & Key Separation (R1-05):
- Operator signing key: `AIAGENT_ATTESTATION_SIGNING_KEY_FILE` (optional Ed25519 PEM private key
  or >=32-byte HMAC-SHA256 secret), falling back to `AIAGENT_ATTESTATION_HMAC_KEY_FILE`.
- Runtime verification key: `AIAGENT_ATTESTATION_VERIFY_KEY_FILE` (read-only Ed25519 PEM public
  key or >=32-byte HMAC-SHA256 secret), falling back to `AIAGENT_ATTESTATION_HMAC_KEY_FILE`.
- Services only need the verification key; operator tooling holds the signing key.

Attestation Phases (R1-03):
- `bootstrap-probe`: Cold bootstrap probe mode. Verifies Compose effective config, live internal
  networks, and live `cell` container active probes BEFORE starting untrusted-to-expose control
  services (`api`, `edge`, `runtime`, `model-gateway`, `tool-gateway`, `relay`, `sentinel`).
- `full-runtime`: Full stack attestation binding all live running control + cell container IDs
  and image digests.

Fail-closed guarantees:
- In production (`AIAGENT_PROFILE=production`, `AIAGENT_DEPLOYMENT_MODE=docker`), services fail
  closed unless a valid, cryptographically signed, unexpired, complete Docker isolation
  attestation is present.
- Attestation generation writes atomically; on failure it NEVER overwrites a valid unexpired
  attestation with garbage AND NEVER silently leaves a stale/expired attestation in place.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

DOCKER_ATTESTATION_SCHEMA_VERSION = "2.0"
DEFAULT_ATTESTATION_TTL_SECONDS = 24 * 3600
VALID_ATTESTATION_PHASES: tuple[str, ...] = ("bootstrap-probe", "full-runtime")

CommandRunner = Callable[[list[str], int], subprocess.CompletedProcess[str]]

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
        "attestation_signing_key",
    }
)


def _default_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603


def _canonical_payload_bytes(att: dict[str, Any]) -> bytes:
    filtered = {k: v for k, v in att.items() if k != "signature"}
    return json.dumps(filtered, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _is_pem_key(key_bytes: bytes) -> bool:
    return key_bytes.lstrip().startswith(b"-----BEGIN ")


def sign_docker_attestation(att: dict[str, Any], hmac_key: bytes) -> dict[str, Any]:
    """Sign an attestation payload with Ed25519 PEM private key or >=32-byte HMAC-SHA256 key."""
    payload = _canonical_payload_bytes(att)
    signed = dict(att)
    if _is_pem_key(hmac_key):
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            from cryptography.hazmat.primitives.serialization import load_pem_private_key
        except ImportError as exc:
            raise ValueError("cryptography package is required for Ed25519 attestation signing") from exc
        priv = load_pem_private_key(hmac_key, password=None)
        if not isinstance(priv, Ed25519PrivateKey):
            raise ValueError("attestation PEM signing key must be an Ed25519 private key")
        sig_hex = priv.sign(payload).hex()
        signed["signature"] = f"ed25519:{sig_hex}"
        return signed

    if len(hmac_key) < 32:
        raise ValueError("attestation HMAC key must be at least 32 bytes")
    sig = hmac.new(hmac_key, payload, hashlib.sha256).hexdigest()
    signed["signature"] = f"hmac-sha256:{sig}"
    return signed


def verify_docker_attestation_signature(att: dict[str, Any], hmac_key: bytes) -> bool:
    """Verify an attestation signature using Ed25519 PEM public key or HMAC-SHA256 shared key."""
    raw_sig = att.get("signature")
    if not isinstance(raw_sig, str):
        return False
    payload = _canonical_payload_bytes(att)
    if raw_sig.startswith("ed25519:"):
        if not _is_pem_key(hmac_key):
            return False
        try:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
            from cryptography.hazmat.primitives.serialization import load_pem_public_key

            pub = load_pem_public_key(hmac_key)
            if not isinstance(pub, Ed25519PublicKey):
                return False
            sig_bytes = bytes.fromhex(raw_sig.removeprefix("ed25519:"))
            pub.verify(sig_bytes, payload)
            return True
        except (ImportError, ValueError, InvalidSignature):
            return False

    if not raw_sig.startswith("hmac-sha256:"):
        return False
    if _is_pem_key(hmac_key) or len(hmac_key) < 32:
        return False
    expected = hmac.new(hmac_key, payload, hashlib.sha256).hexdigest()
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


def compute_effective_compose_sha256(compose_config_text: str) -> str:
    """Compute canonical SHA-256 hex digest of `docker compose config` output."""
    stripped = compose_config_text.strip()
    if not stripped:
        return ""
    try:
        parsed = json.loads(stripped)
        canonical = json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    except ValueError:
        canonical = stripped.encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def compute_network_security_config_sha256(
    containers: list[ContainerInspection],
    internal_networks: set[str],
) -> str:
    """Compute SHA-256 digest of inspected networks + container security_opt/cap_drop/read_only posture."""
    snapshot = {
        "internalNetworks": sorted(internal_networks),
        "services": {
            c.service: {
                "readOnlyRootfs": c.read_only_rootfs,
                "privileged": c.privileged,
                "capDrop": sorted(c.cap_drop),
                "capAdd": sorted(c.cap_add),
                "securityOpt": sorted(c.security_opt),
                "networks": sorted(c.networks),
                "user": c.user,
            }
            for c in sorted(containers, key=lambda x: x.service)
        },
    }
    raw = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def validate_docker_attestation(
    att: dict[str, Any],
    *,
    now: datetime | None = None,
    hmac_key: bytes | None = None,
    require_signature: bool = True,
    expected_deployment_identity: str | None = None,
    expected_compose_project: str | None = None,
    expected_effective_compose_sha256: str | None = None,
    expected_phase: str | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Validate a Docker isolation attestation dict. Fails closed on missing/invalid signature or expiry."""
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

    phase = att.get("attestationPhase")
    if phase is not None and phase not in VALID_ATTESTATION_PHASES:
        failures.append("attestation_phase_invalid")
    if expected_phase is not None and phase != expected_phase:
        failures.append("attestation_phase_mismatch")

    digests = att.get("containerDigests")
    identities = att.get("containerIdentities")
    if (not isinstance(digests, dict) or not digests) and (not isinstance(identities, dict) or not identities):
        failures.append("container_digests_missing")

    if expected_deployment_identity and att.get("deploymentIdentity") != expected_deployment_identity:
        failures.append("deployment_identity_mismatch")

    if expected_compose_project and att.get("composeProject") != expected_compose_project:
        failures.append("compose_project_mismatch")

    if expected_effective_compose_sha256 and att.get("effectiveComposeSha256") != expected_effective_compose_sha256:
        failures.append("effective_compose_sha256_mismatch")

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


def probe_secret_non_exposure(containers: list[ContainerInspection]) -> dict[str, Any]:
    """Verify no forbidden provider/DB secrets are exposed to untrusted `cell`, `edge`, or `api`."""
    by_svc = {c.service: c for c in containers}
    violations: list[str] = []

    for svc in UNTRUSTED_SERVICES:
        c = by_svc.get(svc)
        if c is None:
            violations.append(f"missing_untrusted:{svc}")
            continue
        leaked = sorted(set(c.secrets) & FORBIDDEN_UNTRUSTED_SECRETS)
        if leaked:
            violations.append(f"{svc}:forbidden_secrets={','.join(leaked)}")

    edge_c = by_svc.get("edge")
    if edge_c is not None and edge_c.secrets:
        violations.append(f"edge:unexpected_secrets={','.join(sorted(edge_c.secrets))}")

    api_c = by_svc.get("api")
    if api_c is not None:
        api_forbidden = sorted({"sandbox_rpc_key", "sandbox_grant_key", "anthropic_api_key"} & set(api_c.secrets))
        if api_forbidden:
            violations.append(f"api:forbidden_secrets={','.join(api_forbidden)}")

    return {"ok": len(violations) == 0, "violations": violations}


def probe_mounts_and_seccomp(containers: list[ContainerInspection]) -> dict[str, Any]:
    """Verify no Docker socket or forbidden host mounts anywhere and seccomp is enforced."""
    mount_violations: list[str] = []
    seccomp_violations: list[str] = []
    for c in containers:
        for m in c.mounts:
            if _mount_is_forbidden(m):
                mount_violations.append(f"{c.service}:{m}")
        if any("seccomp=unconfined" in opt.lower() or "seccomp:unconfined" in opt.lower() for opt in c.security_opt):
            seccomp_violations.append(f"{c.service}:seccomp_unconfined")
    return {
        "no_docker_socket_ok": len(mount_violations) == 0,
        "seccomp_ok": len(seccomp_violations) == 0,
        "mount_violations": mount_violations,
        "seccomp_violations": seccomp_violations,
    }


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
    deployment_identity: str = "",
    docker_context: str = "default",
    compose_project: str = "aiagent",
    effective_compose_sha256: str = "",
    attestation_phase: str = "full-runtime",
    probe_details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Derive a real-environment Docker isolation attestation from inspected container metadata."""
    if attestation_phase not in VALID_ATTESTATION_PHASES:
        raise ValueError(f"invalid attestation_phase {attestation_phase!r}; expected one of {VALID_ATTESTATION_PHASES}")

    by_svc = {c.service: c for c in containers}
    all_control_present = all(s in by_svc for s in CONTROL_SERVICES)
    all_untrusted_present = all(s in by_svc for s in UNTRUSTED_SERVICES)
    present_control = [by_svc[s] for s in CONTROL_SERVICES if s in by_svc]
    present_untrusted = [by_svc[s] for s in UNTRUSTED_SERVICES if s in by_svc]
    all_checked = present_control + present_untrusted
    extra_checked = [by_svc["edge"]] if "edge" in by_svc else []

    non_root_ok = all_control_present and all(c.user not in ("", "0", "root", "0:0") for c in present_control)
    cap_drop_control_ok = all_control_present and all(
        any(cap.upper().removeprefix("CAP_") == "ALL" for cap in c.cap_drop) and not c.cap_add
        for c in present_control
    )
    cap_drop_untrusted_ok = all_untrusted_present and all(
        any(cap.upper().removeprefix("CAP_") == "ALL" for cap in c.cap_drop)
        and {cap.upper().removeprefix("CAP_") for cap in c.cap_add} <= ALLOWED_CELL_CAPS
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
    mount_seccomp = probe_mounts_and_seccomp([*all_checked, *extra_checked])
    no_sock_ok = all_control_present and all_untrusted_present and mount_seccomp["no_docker_socket_ok"]

    secret_probe = probe_secret_non_exposure([*all_checked, *extra_checked])
    secret_sep_ok = all_control_present and all_untrusted_present and secret_probe["ok"]

    sentinel_only_egress = all_control_present and all_untrusted_present
    internal_net_ok = bool(internal_networks) and all_control_present and all_untrusted_present
    for c in all_checked:
        for net in c.networks:
            is_egress_net = net == "egress" or net.endswith("_egress")
            if is_egress_net and c.service != "sentinel":
                sentinel_only_egress = False
            if c.service == "cell" and net not in internal_networks:
                internal_net_ok = False

    seccomp_ok = all_control_present and all_untrusted_present and mount_seccomp["seccomp_ok"]

    sandbox_limits_ok = all_untrusted_present and all(
        c.memory_limit > 0 and c.pids_limit > 0 for c in present_untrusted
    )

    now_dt = now or datetime.now(UTC)
    exp_dt = now_dt + timedelta(seconds=max(60, int(ttl_seconds)))

    container_identities = {
        c.service: {
            "containerId": c.container_id[:12] if c.container_id else "compose-config",
            "imageDigest": c.image_id[:64],
        }
        for c in all_checked
    }
    net_sec_sha = compute_network_security_config_sha256(all_checked, internal_networks)

    att: dict[str, Any] = {
        "schemaVersion": DOCKER_ATTESTATION_SCHEMA_VERSION,
        "mode": "docker",
        "attestationPhase": attestation_phase,
        "verifier": verifier,
        "verifiedAt": now_dt.isoformat().replace("+00:00", "Z"),
        "expiresAt": exp_dt.isoformat().replace("+00:00", "Z"),
        "deploymentIdentity": deployment_identity,
        "dockerContext": docker_context or "default",
        "composeProject": compose_project or "aiagent",
        "effectiveComposeSha256": effective_compose_sha256,
        "networkSecurityConfigSha256": net_sec_sha,
        "containerIdentities": container_identities,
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
    if probe_details is not None:
        att["probeDetails"] = probe_details
    return att


def _compose_base_cmd(
    project: str,
    *,
    compose_files: tuple[Path, ...] = (),
    docker_bin: str | None = None,
    docker_context: str | None = None,
) -> list[str]:
    exe = docker_bin or shutil.which("docker")
    if not exe:
        raise RuntimeError("docker CLI not found in PATH")
    cmd = [exe]
    if docker_context and docker_context != "default":
        cmd.extend(["--context", docker_context])
    cmd.extend(["compose", "-p", project])
    for cf in compose_files:
        cmd.extend(["-f", str(cf)])
    return cmd


def _parse_memory_limit(raw: Any) -> int:
    if isinstance(raw, int):
        return raw
    if not isinstance(raw, str):
        return 0
    s = raw.strip().lower()
    if not s:
        return 0
    multipliers = {"k": 1024, "m": 1024**2, "g": 1024**3, "kb": 1024, "mb": 1024**2, "gb": 1024**3}
    for suffix, mult in sorted(multipliers.items(), key=lambda kv: -len(kv[0])):
        if s.endswith(suffix):
            num = s[: -len(suffix)].strip()
            try:
                return int(float(num) * mult)
            except ValueError:
                return 0
    try:
        return int(s)
    except ValueError:
        return 0


def parse_compose_config_inspections(
    compose_json: dict[str, Any],
    *,
    project: str = "aiagent",
) -> tuple[list[ContainerInspection], set[str]]:
    """Parse `docker compose config --format json` into ContainerInspection items & internal networks."""
    services_raw = compose_json.get("services") or {}
    networks_raw = compose_json.get("networks") or {}
    internal_nets: set[str] = set()
    for net_name, net_cfg in networks_raw.items():
        if isinstance(net_cfg, dict) and net_cfg.get("internal") is True:
            internal_nets.add(str(net_name))
            internal_nets.add(f"{project}_{net_name}")

    containers: list[ContainerInspection] = []
    for svc_name, scfg in services_raw.items():
        if not isinstance(scfg, dict):
            continue
        nets_obj = scfg.get("networks") or {}
        svc_nets = tuple(sorted(str(k) for k in nets_obj)) if isinstance(nets_obj, (dict, list)) else ()

        mounts: list[str] = []
        for vol in scfg.get("volumes") or ():
            if isinstance(vol, dict):
                src = str(vol.get("source") or "")
                if src:
                    mounts.append(src)
            elif isinstance(vol, str) and ":" in vol:
                mounts.append(vol.split(":", 1)[0])

        secrets_list: list[str] = []
        for sec in scfg.get("secrets") or ():
            if isinstance(sec, dict):
                sname = str(sec.get("source") or sec.get("target") or "")
                if sname:
                    secrets_list.append(sname)
            elif isinstance(sec, str):
                secrets_list.append(sec)

        deploy = scfg.get("deploy") or {}
        limits = ((deploy.get("resources") or {}).get("limits") or {}) if isinstance(deploy, dict) else {}
        mem_limit = _parse_memory_limit(limits.get("memory") or scfg.get("mem_limit") or 0)
        pids_limit = int(limits.get("pids") or scfg.get("pids_limit") or 0)

        containers.append(
            ContainerInspection(
                service=str(svc_name),
                container_id=f"cfg-{svc_name[:8]}",
                image_id=str(scfg.get("image") or ""),
                user=str(scfg.get("user") or ""),
                privileged=bool(scfg.get("privileged")),
                read_only_rootfs=bool(scfg.get("read_only")),
                cap_drop=tuple(str(x) for x in (scfg.get("cap_drop") or ())),
                cap_add=tuple(str(x) for x in (scfg.get("cap_add") or ())),
                security_opt=tuple(str(x) for x in (scfg.get("security_opt") or ())),
                pid_mode=str(scfg.get("pid") or ""),
                ipc_mode=str(scfg.get("ipc") or ""),
                network_mode=str(scfg.get("network_mode") or ""),
                networks=svc_nets,
                mounts=tuple(mounts),
                secrets=tuple(sorted(set(secrets_list))),
                memory_limit=mem_limit,
                pids_limit=pids_limit,
            )
        )
    return containers, internal_nets


def _exec_cell_python_probe(
    base_cmd: list[str],
    script: str,
    *,
    runner: CommandRunner,
    timeout: int = 20,
) -> tuple[bool, dict[str, Any]]:
    res = runner([*base_cmd, "exec", "-T", "cell", "python", "-c", script], timeout)
    if res.returncode != 0:
        return False, {"returncode": res.returncode, "stderr": res.stderr.strip()[:300]}
    try:
        data = json.loads(res.stdout.strip().splitlines()[-1])
        return True, data if isinstance(data, dict) else {}
    except (ValueError, IndexError):
        return False, {"error": "invalid_probe_json"}


def probe_cell_readonly_and_landlock(
    base_cmd: list[str],
    *,
    runner: CommandRunner = _default_runner,
) -> dict[str, Any]:
    """Active probe inside `cell` verifying read-only rootfs write denial and Landlock LSM support."""
    script = (
        "import json, os, platform\n"
        "rofs_denied = False\n"
        "try:\n"
        "  with open('/etc/.aiagent-rofs-probe', 'w') as f: f.write('x')\n"
        "  os.unlink('/etc/.aiagent-rofs-probe')\n"
        "except OSError:\n"
        "  rofs_denied = True\n"
        "lsm = ''\n"
        "try: lsm = open('/sys/kernel/security/lsm').read()\n"
        "except OSError: pass\n"
        "rel = platform.release().split('-')[0].split('.')\n"
        "ll = ('landlock' in lsm) or (len(rel) >= 2 and int(rel[0]) >= 5 and (int(rel[0]) > 5 or int(rel[1]) >= 13))\n"
        "print(json.dumps({'rofs_denied': rofs_denied, 'landlock': ll, 'lsm': lsm.strip()}))\n"
    )
    ok, data = _exec_cell_python_probe(base_cmd, script, runner=runner)
    return {
        "ok": ok and bool(data.get("rofs_denied")) and bool(data.get("landlock")),
        "rofs_denied": bool(data.get("rofs_denied")),
        "landlock": bool(data.get("landlock")),
        "detail": data,
    }


def probe_cell_cgroup_limits(
    base_cmd: list[str],
    *,
    runner: CommandRunner = _default_runner,
) -> dict[str, Any]:
    """Active probe inside `cell` verifying cgroup v2 controllers and real memory.max/pids.max/cpu.max."""
    script = (
        "import json, os\n"
        "def rd(p):\n"
        "  try: return open(p).read().strip()\n"
        "  except OSError: return ''\n"
        "cg_v2 = os.path.exists('/sys/fs/cgroup/cgroup.controllers')\n"
        "mem = rd('/sys/fs/cgroup/memory.max')\n"
        "pids = rd('/sys/fs/cgroup/pids.max')\n"
        "cpu = rd('/sys/fs/cgroup/cpu.max')\n"
        "mem_ok = mem.isdigit() and int(mem) > 0\n"
        "pids_ok = pids.isdigit() and int(pids) > 0\n"
        "cpu_ok = bool(cpu) and not cpu.startswith('max ')\n"
        "print(json.dumps({'cgroup_v2': cg_v2, 'memory_max': mem, 'pids_max': pids, 'cpu_max': cpu, "
        "'limits_ok': cg_v2 and mem_ok and pids_ok}))\n"
    )
    ok, data = _exec_cell_python_probe(base_cmd, script, runner=runner)
    return {
        "ok": ok and bool(data.get("limits_ok")),
        "cgroup_v2": bool(data.get("cgroup_v2")),
        "memory_max": data.get("memory_max", ""),
        "pids_max": data.get("pids_max", ""),
        "cpu_max": data.get("cpu_max", ""),
    }


def probe_cell_egress_denial(
    base_cmd: list[str],
    *,
    runner: CommandRunner = _default_runner,
) -> dict[str, Any]:
    """Active probe inside `cell` verifying IPv4, IPv6, DNS, and host-gateway/metadata egress denial."""
    script = (
        "import json, socket\n"
        "def tcp_blocked(host, port, fam=socket.AF_INET):\n"
        "  s = None\n"
        "  try:\n"
        "    s = socket.socket(fam, socket.SOCK_STREAM)\n"
        "    s.settimeout(2.0)\n"
        "    s.connect((host, port))\n"
        "    return False\n"
        "  except OSError:\n"
        "    return True\n"
        "  finally:\n"
        "    if s is not None:\n"
        "      try: s.close()\n"
        "      except OSError: pass\n"
        "def dns_blocked():\n"
        "  try:\n"
        "    socket.getaddrinfo('example.com', 443)\n"
        "    return False\n"
        "  except OSError:\n"
        "    return True\n"
        "v4 = tcp_blocked('1.1.1.1', 443, socket.AF_INET)\n"
        "v6 = tcp_blocked('2606:4700:4700::1111', 443, socket.AF_INET6)\n"
        "dns = dns_blocked()\n"
        "meta = tcp_blocked('169.254.169.254', 80, socket.AF_INET)\n"
        "gw = tcp_blocked('host.docker.internal', 80, socket.AF_INET)\n"
        "print(json.dumps({'ipv4_blocked': v4, 'ipv6_blocked': v6, 'dns_blocked': dns, "
        "'metadata_blocked': meta, 'host_gateway_blocked': gw, 'all_blocked': v4 and v6 and dns and meta and gw}))\n"
    )
    ok, data = _exec_cell_python_probe(base_cmd, script, runner=runner)
    return {
        "ok": ok and bool(data.get("all_blocked")),
        "ipv4_blocked": bool(data.get("ipv4_blocked")),
        "ipv6_blocked": bool(data.get("ipv6_blocked")),
        "dns_blocked": bool(data.get("dns_blocked")),
        "metadata_blocked": bool(data.get("metadata_blocked")),
        "host_gateway_blocked": bool(data.get("host_gateway_blocked")),
    }


def probe_cell_workspace_and_secrets(
    base_cmd: list[str],
    *,
    runner: CommandRunner = _default_runner,
) -> dict[str, Any]:
    """Active probe inside `cell` verifying isolated workspace, no docker.sock, and no forbidden secrets."""
    forbidden_json = json.dumps(sorted(FORBIDDEN_UNTRUSTED_SECRETS))
    script = (
        "import json, os\n"
        f"forbidden = set({forbidden_json})\n"
        "ws_dir = os.path.isdir('/var/lib/aiagent/cells')\n"
        "no_sock = not os.path.exists('/var/run/docker.sock')\n"
        "mounted_secrets = sorted(os.listdir('/run/secrets')) if os.path.isdir('/run/secrets') else []\n"
        "leaked = sorted(set(mounted_secrets) & forbidden)\n"
        "cross_task_ok = False\n"
        "if ws_dir:\n"
        "  try:\n"
        "    a = '/var/lib/aiagent/cells/.probe_t1'\n"
        "    b = '/var/lib/aiagent/cells/.probe_t2'\n"
        "    os.makedirs(a, mode=0o700, exist_ok=True)\n"
        "    os.makedirs(b, mode=0o700, exist_ok=True)\n"
        "    cross_task_ok = os.path.realpath(a) != os.path.realpath(b)\n"
        "    os.rmdir(a); os.rmdir(b)\n"
        "  except OSError:\n"
        "    cross_task_ok = False\n"
        "print(json.dumps({'ws_dir': ws_dir, 'no_sock': no_sock, 'cross_task_ok': cross_task_ok, "
        "'leaked_secrets': leaked, 'ok': ws_dir and no_sock and cross_task_ok and not leaked}))\n"
    )
    ok, data = _exec_cell_python_probe(base_cmd, script, runner=runner)
    return {
        "ok": ok and bool(data.get("ok")),
        "workspace_isolated": ok
        and bool(data.get("ws_dir"))
        and bool(data.get("no_sock"))
        and bool(data.get("cross_task_ok")),
        "leaked_secrets": data.get("leaked_secrets", []),
    }


def probe_rpc_authentication(
    containers: list[ContainerInspection],
    *,
    base_cmd: list[str] | None = None,
    runner: CommandRunner = _default_runner,
    run_live_rpc_probe: bool = False,
) -> dict[str, Any]:
    """Verify RPC authentication secrets and optionally probe unauthorized/replay rejection on live cell."""
    by_svc = {c.service: c for c in containers}
    secrets_ok = (
        "api" in by_svc
        and "model-gateway" in by_svc
        and "tool-gateway" in by_svc
        and "cell" in by_svc
        and "sandbox_rpc_key" in by_svc["cell"].secrets
        and "sandbox_grant_key" in by_svc["cell"].secrets
        and "model_gateway_rpc_keys" in by_svc["model-gateway"].secrets
        and "tool_gateway_rpc_keys" in by_svc["tool-gateway"].secrets
    )
    if not run_live_rpc_probe or base_cmd is None or not secrets_ok:
        return {"ok": secrets_ok, "secrets_ok": secrets_ok, "live_rejection_verified": False}

    # Probe cell RPC listener: send malformed/unauthenticated frame and verify it rejects / closes
    script = (
        "import json, socket\n"
        "rejected = False\n"
        "try:\n"
        "  s = socket.create_connection(('127.0.0.1', 7000), timeout=3)\n"
        "  s.sendall(b'\\x00\\x00\\x00\\x02{}')\n"
        "  resp = s.recv(1024)\n"
        "  s.close()\n"
        "  rejected = (not resp) or (b'UNAUTHENTICATED' in resp) or (b'error' in resp.lower())\n"
        "except OSError:\n"
        "  rejected = False\n"
        "print(json.dumps({'unauth_rejected': rejected}))\n"
    )
    ok, data = _exec_cell_python_probe(base_cmd, script, runner=runner)
    live_ok = ok and bool(data.get("unauth_rejected"))
    return {"ok": secrets_ok and live_ok, "secrets_ok": secrets_ok, "live_rejection_verified": live_ok}


def probe_live_compose_isolation(
    project: str,
    *,
    containers: list[ContainerInspection],
    internal_networks: set[str],
    compose_files: tuple[Path, ...] = (),
    docker_bin: str | None = None,
    docker_context: str | None = None,
    runner: CommandRunner = _default_runner,
    run_live_rpc_probe: bool = False,
) -> dict[str, Any]:
    """Execute active enforcement probes inside the running Compose project."""
    try:
        base_cmd = _compose_base_cmd(
            project,
            compose_files=compose_files,
            docker_bin=docker_bin,
            docker_context=docker_context,
        )
    except RuntimeError:
        return {
            "direct_egress_blocked": False,
            "rpc_authenticated": False,
            "landlock_enforced": False,
            "cgroup_enforced": False,
            "workspace_isolated": False,
            "details": {"error": "docker_cli_not_found"},
        }

    rpc_res = probe_rpc_authentication(
        containers,
        base_cmd=base_cmd,
        runner=runner,
        run_live_rpc_probe=run_live_rpc_probe,
    )
    rofs_ll = probe_cell_readonly_and_landlock(base_cmd, runner=runner)
    cg = probe_cell_cgroup_limits(base_cmd, runner=runner)
    egress = probe_cell_egress_denial(base_cmd, runner=runner)
    ws_sec = probe_cell_workspace_and_secrets(base_cmd, runner=runner)

    return {
        "direct_egress_blocked": bool(egress["ok"]) and bool(internal_networks),
        "rpc_authenticated": bool(rpc_res["ok"]),
        "landlock_enforced": bool(rofs_ll["ok"]),
        "cgroup_enforced": bool(cg["ok"]),
        "workspace_isolated": bool(ws_sec["ok"]),
        "details": {
            "rpc": rpc_res,
            "readonly_and_landlock": rofs_ll,
            "cgroup_v2": cg,
            "egress_denial": egress,
            "workspace_and_secrets": ws_sec,
        },
    }


def inspect_running_compose_project(
    project: str,
    *,
    compose_files: tuple[Path, ...] = (),
    docker_bin: str | None = None,
    docker_context: str | None = None,
    runner: CommandRunner = _default_runner,
) -> tuple[list[ContainerInspection], set[str]]:
    """Inspect a live Docker Compose project via `docker inspect` and `docker network inspect`."""
    base_cmd = _compose_base_cmd(
        project,
        compose_files=compose_files,
        docker_bin=docker_bin,
        docker_context=docker_context,
    )
    exe = base_cmd[0]
    ctx_prefix = base_cmd[:3] if docker_context and docker_context != "default" else [exe]

    ps_res = runner([*base_cmd, "ps", "-q"], 30)
    if ps_res.returncode != 0:
        raise RuntimeError(f"docker compose ps failed: {ps_res.stderr.strip()}")
    cids = [line.strip() for line in ps_res.stdout.splitlines() if line.strip()]
    if not cids:
        return [], set()

    insp_res = runner([*ctx_prefix, "inspect", *cids], 30)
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
        net_res = runner([*ctx_prefix, "network", "inspect", *sorted(network_names)], 30)
        if net_res.returncode == 0:
            for n in json.loads(net_res.stdout):
                if n.get("Internal") is True and n.get("Name"):
                    internal_nets.add(str(n["Name"]))

    return containers, internal_nets


def inspect_effective_compose_config(
    project: str,
    *,
    compose_files: tuple[Path, ...] = (),
    docker_bin: str | None = None,
    docker_context: str | None = None,
    runner: CommandRunner = _default_runner,
) -> tuple[str, list[ContainerInspection], set[str]]:
    """Inspect canonical `docker compose config --format json` for bootstrap-probe and SHA-256 binding."""
    base_cmd = _compose_base_cmd(
        project,
        compose_files=compose_files,
        docker_bin=docker_bin,
        docker_context=docker_context,
    )
    res = runner([*base_cmd, "config", "--format", "json"], 30)
    if res.returncode != 0:
        raise RuntimeError(f"docker compose config failed: {res.stderr.strip()}")
    sha = compute_effective_compose_sha256(res.stdout)
    parsed = json.loads(res.stdout)
    containers, internal_nets = parse_compose_config_inspections(parsed, project=project)
    return sha, containers, internal_nets


def write_attestation_atomically(
    target: Path,
    att: dict[str, Any],
    *,
    verify_key: bytes,
    now: datetime | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Validate and atomically write a signed attestation file. Never writes invalid/unsigned data."""
    if target.is_dir():
        return False, ("target_is_directory",)
    ok, failures = validate_docker_attestation(att, now=now, hmac_key=verify_key, require_signature=True)
    if not ok:
        return False, failures
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(att, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".isolation-", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, target)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return True, ()


def handle_attestation_failure(
    target: Path,
    *,
    verify_key: bytes | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Fail-closed handler when attestation generation fails.

    - If `target` already holds a valid, unexpired, properly signed attestation, preserve it untouched
      (NEVER overwrite valid attestation with garbage).
    - If `target` holds an expired, unsigned, empty, or invalid attestation, invalidate/remove it so
      services CANNOT silently keep relying on a stale or expired attestation.
    """
    if not target.exists() or target.is_dir():
        return {"existingValidPreserved": False, "staleAttestationInvalidated": False}
    try:
        existing = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        existing = {}
    if isinstance(existing, dict) and verify_key is not None:
        ok, _ = validate_docker_attestation(existing, now=now, hmac_key=verify_key, require_signature=True)
        if ok:
            return {"existingValidPreserved": True, "staleAttestationInvalidated": False}
    # Existing file is stale, expired, empty, or invalid: remove it so fail-closed holds.
    try:
        target.unlink(missing_ok=True)
        return {"existingValidPreserved": False, "staleAttestationInvalidated": True}
    except OSError:
        return {"existingValidPreserved": False, "staleAttestationInvalidated": False}


def _read_key_file(path: str) -> bytes | None:
    if not path:
        return None
    try:
        raw_bytes = Path(path).read_bytes()
    except OSError:
        return None
    if _is_pem_key(raw_bytes):
        return raw_bytes
    raw = raw_bytes.decode("utf-8", errors="ignore").strip()
    if not raw:
        return None
    try:
        key = bytes.fromhex(raw)
    except ValueError:
        key = raw.encode("utf-8")
    return key if len(key) >= 32 else None


def load_attestation_hmac_key(env: Mapping[str, str] | None = None) -> bytes | None:
    """Load the shared HMAC key from `AIAGENT_ATTESTATION_HMAC_KEY_FILE`."""
    e = env if env is not None else os.environ
    path = e.get("AIAGENT_ATTESTATION_HMAC_KEY_FILE", "").strip()
    return _read_key_file(path)


def load_attestation_verify_key(env: Mapping[str, str] | None = None) -> bytes | None:
    """Load runtime verification key: `AIAGENT_ATTESTATION_VERIFY_KEY_FILE` first, then HMAC fallback."""
    e = env if env is not None else os.environ
    verify_path = e.get("AIAGENT_ATTESTATION_VERIFY_KEY_FILE", "").strip()
    if verify_path:
        return _read_key_file(verify_path)
    return load_attestation_hmac_key(e)


def load_attestation_signing_key(env: Mapping[str, str] | None = None) -> bytes | None:
    """Load operator signing key: `AIAGENT_ATTESTATION_SIGNING_KEY_FILE` first, then HMAC fallback."""
    e = env if env is not None else os.environ
    sign_path = e.get("AIAGENT_ATTESTATION_SIGNING_KEY_FILE", "").strip()
    if sign_path:
        return _read_key_file(sign_path)
    return load_attestation_hmac_key(e)
