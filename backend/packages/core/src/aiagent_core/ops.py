"""Operator lifecycle CLI & deployment orchestration (W4-AI-01: DEP-01..DEP-07).

Provides secret-free host/dependency diagnostics (`doctor`), read-only execution planning (`plan`),
idempotent installation/bootstrap (`install`), fail-closed start/graceful stop (`start`/`stop`),
aggregated readiness & feature status (`status`), forward-only schema upgrades (`upgrade`),
and manifest-verified backup/quarantined restore (`backup`/`restore`).

Security invariants:
- Never exposes secrets in stdout, JSON reports, audit logs, or subprocess CLI argv.
- Never overwrites or deletes existing VMs, disks, secrets, or tenants by name collision.
- Never labels development single-host deployments as production-safe.
- Enforces production fail-closed checks (KVM isolation attestation, _FILE secrets, real model provider).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import tempfile
import urllib.error
import urllib.request
import uuid as _uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from . import config, docker_attestation, platform_doctor

try:
    from aiagent_domain import uuid7
except ImportError:  # pragma: no cover - bare-host operator CLI without pydantic venv

    def uuid7() -> str:
        return str(_uuid.uuid4())


try:
    from psycopg import sql

    from . import admin, memory_tombstones, migrate
    from .db import connect
except ImportError:  # pragma: no cover - bare-host operator CLI without psycopg venv
    sql = None  # type: ignore[assignment]
    admin = None  # type: ignore[assignment]
    memory_tombstones = None  # type: ignore[assignment]
    migrate = None  # type: ignore[assignment]
    connect = None  # type: ignore[assignment]

APP_VERSION = "0.3.0"
DEFAULT_DRAIN_SECONDS = 30
DEFAULT_SETUP_TOKEN_TTL_SECONDS = 900
DEFAULT_MIN_DISK_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
_TRUTHY = frozenset({"1", "true", "yes", "on"})

_SECRET_SUBSTRINGS = (
    "aiag_",
    "sk-ant-",
    "sk-proj-",
    "-----BEGIN ",
)

_SENSITIVE_DSN_RE = re.compile(r"postgres(?:ql)?://[^:\s/]+:[^@\s/]+@", re.IGNORECASE)

REQUIRED_PROD_SECRET_FILES = (
    "pg_superuser_password",
    "migrate_dsn",
    "api_dsn",
    "runtime_dsn",
    "checkpointer_dsn",
    "model_gateway_dsn",
    "tool_gateway_dsn",
    "relay_dsn",
    "sentinel_dsn",
    "login_passwords.env",
    "model_gateway_rpc_keys",
    "api_model_rpc_key",
    "api_tool_rpc_key",
    "api_sentinel_rpc_key",
    "tool_gateway_rpc_keys",
    "sentinel_rpc_keys",
    "runtime_model_rpc_key",
    "runtime_tool_rpc_key",
    "tool_sentinel_client_key",
    "sentinel_permit_key",
    "sandbox_rpc_key",
    "sandbox_grant_key",
    "context_artifact_keys",
    "browser_storage_keys",
    "notification_secret_keys",
    "memory_tombstone_hmac_key",
    "preview_capability_key",
    "preview_attestation_key",
    "egress_model_token",
    "egress_static_tokens",
)

OPTIONAL_PROVIDER_SECRET_FILES = (
    "anthropic_api_key",
    "openai_api_key",
    "gemini_api_key",
    "openai_compat_api_key",
)

DEFAULT_SERVICE_HEALTH_TARGETS: tuple[tuple[str, str], ...] = (
    ("api", "http://127.0.0.1:8080"),
    ("model_gateway", "http://127.0.0.1:9101"),
    ("tool_gateway", "http://127.0.0.1:9102"),
    ("sentinel", "http://127.0.0.1:9103"),
    ("runtime", "http://127.0.0.1:9104"),
    ("relay", "http://127.0.0.1:9105"),
)


VALID_DEPLOYMENT_MODES: tuple[str, ...] = ("docker", "kvm")
VALID_RESOURCE_PROFILES: tuple[str, ...] = ("core-2g", "standard-4g", "expanded-8g")
BOOTSTRAP_STATES: tuple[str, ...] = (
    "UNINITIALIZED",
    "PRECHECK",
    "IMAGES_VERIFIED",
    "SECRETS_READY",
    "ISOLATION_PROBE_RUNNING",
    "ISOLATION_VERIFIED",
    "DATABASE_READY",
    "CONTROL_SERVICES_STARTING",
    "READY",
)
CONTROL_PLANE_SERVICES: tuple[str, ...] = (
    "sentinel",
    "model-gateway",
    "tool-gateway",
    "runtime",
    "relay",
    "api",
    "edge",
)
BOOTSTRAP_REQUIRED_IMAGES: tuple[str, ...] = (
    "migrate",
    "api",
    "runtime",
    "gateways",
    "sentinel",
    "cell",
)

BootstrapRunner = Callable[[list[str], dict[str, str] | None, int], subprocess.CompletedProcess[str]]


class OpsError(RuntimeError):
    """Fail-closed operator error (safe to surface without secret leakage)."""


@dataclass(frozen=True, slots=True)
class DeploymentState:
    """Persisted deployment state (`deploy/compose/.aiagent-deploy.json`) for operator lifecycle consistency (R1-08)."""

    deploymentIdentity: str
    deploymentMode: str = "docker"
    resourceProfile: str = "standard-4g"
    composeProject: str = "aiagent"
    composeOverlays: tuple[str, ...] = ("compose.standard-4g.yaml",)
    dockerContext: str = "default"
    imagePrefix: str = "aiagent"
    imageTag: str = "dev"
    port: int = 8080
    dataVolume: str = "pgdata"
    isolationAttestationPath: str = "./isolation.json"
    bootstrapState: str = "UNINITIALIZED"
    updatedAt: str = ""
    profile: str = "production"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schemaVersion": "1.0",
            "deploymentIdentity": self.deploymentIdentity,
            "deploymentMode": self.deploymentMode,
            "resourceProfile": self.resourceProfile,
            "composeProject": self.composeProject,
            "composeOverlays": list(self.composeOverlays),
            "dockerContext": self.dockerContext,
            "imagePrefix": self.imagePrefix,
            "imageTag": self.imageTag,
            "port": int(self.port),
            "dataVolume": self.dataVolume,
            "isolationAttestationPath": self.isolationAttestationPath,
            "bootstrapState": self.bootstrapState,
            "updatedAt": self.updatedAt or datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "profile": self.profile,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DeploymentState:
        mode = str(data.get("deploymentMode") or "docker").strip().lower()
        if mode not in VALID_DEPLOYMENT_MODES:
            raise OpsError(f"invalid deploymentMode in state file: {mode!r}")
        res_prof = str(data.get("resourceProfile") or "standard-4g").strip().lower()
        if res_prof not in VALID_RESOURCE_PROFILES:
            raise OpsError(f"invalid resourceProfile in state file: {res_prof!r}")
        boot_state = str(data.get("bootstrapState") or "UNINITIALIZED").strip().upper()
        if boot_state not in BOOTSTRAP_STATES:
            raise OpsError(f"invalid bootstrapState in state file: {boot_state!r}")
        prof = str(data.get("profile") or "production").strip().lower()
        if prof not in ("production", "development", "test"):
            prof = "production"
        overlays_raw = data.get("composeOverlays")
        overlays = (
            tuple(str(x) for x in overlays_raw if str(x).strip())
            if isinstance(overlays_raw, list)
            else resolve_compose_overlays(profile=prof, deployment_mode=mode, resource_profile=res_prof)
        )
        return cls(
            deploymentIdentity=str(data.get("deploymentIdentity") or uuid7()),
            deploymentMode=mode,
            resourceProfile=res_prof,
            composeProject=str(data.get("composeProject") or "aiagent").strip() or "aiagent",
            composeOverlays=overlays,
            dockerContext=str(data.get("dockerContext") or "default").strip() or "default",
            imagePrefix=str(data.get("imagePrefix") or "aiagent").strip() or "aiagent",
            imageTag=str(data.get("imageTag") or "dev").strip() or "dev",
            port=int(data.get("port") or 8080),
            dataVolume=str(data.get("dataVolume") or "pgdata").strip() or "pgdata",
            isolationAttestationPath=str(
                data.get("isolationAttestationPath")
                or ("/etc/aiagent/isolation.json" if mode == "kvm" else "./isolation.json")
            ),
            bootstrapState=boot_state,
            updatedAt=str(data.get("updatedAt") or ""),
            profile=prof,
        )


def resolve_compose_overlays(
    *,
    profile: str = "production",
    deployment_mode: str = "docker",
    resource_profile: str = "standard-4g",
) -> tuple[str, ...]:
    """Derive canonical Compose overlay filenames for a given profile, mode, and resource tier."""
    if deployment_mode == "kvm":
        return ("compose.kvm-legacy.yaml",)
    if profile != "production":
        return ("compose.dev.yaml",)
    if resource_profile not in VALID_RESOURCE_PROFILES:
        raise OpsError(f"invalid resource profile {resource_profile!r}; expected one of {VALID_RESOURCE_PROFILES}")
    return (f"compose.{resource_profile}.yaml",)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> Path:
    assert_secret_free_payload(payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


def load_deployment_state(path: Path) -> DeploymentState | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OpsError(f"corrupted deployment state file {path}: {type(exc).__name__}") from exc
    if not isinstance(raw, dict):
        raise OpsError(f"invalid deployment state format in {path}")
    return DeploymentState.from_dict(raw)


def save_deployment_state(path: Path, state: DeploymentState) -> Path:
    stamped = replace(state, updatedAt=datetime.now(UTC).isoformat().replace("+00:00", "Z"))
    return _atomic_write_json(path, stamped.to_dict())


def load_bootstrap_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"state": "UNINITIALIZED", "history": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"state": "UNINITIALIZED", "history": []}
    return raw if isinstance(raw, dict) else {"state": "UNINITIALIZED", "history": []}


def save_bootstrap_state(path: Path, record: dict[str, Any]) -> Path:
    return _atomic_write_json(path, record)


@dataclass(frozen=True, slots=True)
class DeployPaths:
    repo_root: Path
    compose_file: Path
    compose_dev_file: Path
    secrets_dir: Path
    egress_file: Path
    egress_dev_file: Path
    isolation_file: Path
    web_dist_dir: Path
    audit_log_file: Path
    deploy_state_file: Path | None = None
    bootstrap_state_file: Path | None = None

    @property
    def effective_deploy_state_file(self) -> Path:
        return self.deploy_state_file or (self.compose_file.parent / ".aiagent-deploy.json")

    @property
    def effective_bootstrap_state_file(self) -> Path:
        return self.bootstrap_state_file or (self.compose_file.parent / ".aiagent-bootstrap.json")

    @classmethod
    def from_repo(
        cls,
        repo_root: Path,
        *,
        secrets_dir: Path | None = None,
        isolation_file: Path | None = None,
        web_dist_dir: Path | None = None,
        audit_log_file: Path | None = None,
        deploy_state_file: Path | None = None,
        bootstrap_state_file: Path | None = None,
    ) -> DeployPaths:
        root = repo_root.resolve()
        compose_dir = root / "deploy" / "compose"
        sec_dir = (secrets_dir or (compose_dir / "secrets")).resolve()
        state_file = (deploy_state_file or (compose_dir / ".aiagent-deploy.json")).resolve()
        boot_file = (bootstrap_state_file or (compose_dir / ".aiagent-bootstrap.json")).resolve()

        iso_env = os.environ.get("AIAGENT_ISOLATION_ATTESTATION_FILE", "").strip()
        if isolation_file is not None:
            iso = isolation_file.resolve()
        elif iso_env:
            iso = Path(iso_env).resolve()
        else:
            saved = load_deployment_state(state_file) if state_file.is_file() else None
            if saved is not None and saved.isolationAttestationPath:
                cand = Path(saved.isolationAttestationPath)
                iso = cand.resolve() if cand.is_absolute() else (compose_dir / cand).resolve()
            else:
                iso = Path("/etc/aiagent/isolation.json").resolve()
        dist = (web_dist_dir or (root / "web" / "dist")).resolve()
        audit = (audit_log_file or (compose_dir / ".ops-audit.jsonl")).resolve()
        return cls(
            repo_root=root,
            compose_file=compose_dir / "compose.yaml",
            compose_dev_file=compose_dir / "compose.dev.yaml",
            secrets_dir=sec_dir,
            egress_file=compose_dir / "egress.json",
            egress_dev_file=compose_dir / "egress.dev.json",
            isolation_file=iso,
            web_dist_dir=dist,
            audit_log_file=audit,
            deploy_state_file=state_file,
            bootstrap_state_file=boot_file,
        )


def resolve_profile(explicit: str | None = None) -> str:
    raw = (explicit if explicit is not None else os.environ.get("AIAGENT_PROFILE", "development")).strip().lower()
    if raw not in ("development", "production", "test"):
        raise OpsError(f"unknown deployment profile {raw!r}; expected 'development' or 'production'")
    return raw


def environment_label(profile: str, *, deployment_mode: str | None = None) -> str:
    mode = (deployment_mode or config.deployment_mode()).strip().lower()
    if profile == "production":
        if mode == "kvm":
            return "production (Legacy two-VM KVM isolation profile)"
        return "production (Docker-first self-hosting; real Docker isolation attestation required)"
    if profile == "test":
        return "test (automated test harness, NOT production)"
    return "development (single-host Docker, NOT equivalent to production safety)"


def _truthy(env: dict[str, str], name: str, default: str = "0") -> bool:
    return env.get(name, default).strip().lower() in _TRUTHY


def redact_dsn(dsn: str) -> str:
    """Return a secret-free representation of a PostgreSQL DSN."""
    try:
        u = urlsplit(dsn)
        host = u.hostname or ""
        port = f":{u.port}" if u.port else ""
        user = u.username or ""
        netloc = f"{user}@{host}{port}" if user else f"{host}{port}"
        return urlunsplit((u.scheme, netloc, u.path, "", ""))
    except ValueError:
        return "<invalid-dsn>"


def assert_secret_free_payload(payload: Any, *, forbidden_values: tuple[str, ...] = ()) -> None:
    """Ensure serialized manifests/status outputs contain no plaintext secrets or DSN credentials."""
    raw = json.dumps(payload, ensure_ascii=False, default=str)
    if _SENSITIVE_DSN_RE.search(raw):
        raise OpsError("secret-leak guard triggered: DSN password detected in output")
    for marker in _SECRET_SUBSTRINGS:
        if marker in raw:
            raise OpsError(f"secret-leak guard triggered: marker {marker!r} detected in output")
    for val in forbidden_values:
        if val and len(val) >= 8 and val in raw:
            raise OpsError("secret-leak guard triggered: secret material detected in output")


def _record_ops_audit(paths: DeployPaths, action: str, detail: dict[str, Any]) -> None:
    assert_secret_free_payload(detail)
    entry = {
        "ts": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "action": action,
        "operator": os.environ.get("AIAGENT_OPERATOR", os.environ.get("USER", os.environ.get("USERNAME", "operator"))),
        "detail": detail,
    }
    paths.audit_log_file.parent.mkdir(parents=True, exist_ok=True)
    with paths.audit_log_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")


def _run_cmd(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    merged_env = {**os.environ, **(env or {})}
    return subprocess.run(  # noqa: S603
        argv,
        cwd=str(cwd) if cwd else None,
        env=merged_env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _pg_env_from_dsn(dsn: str) -> dict[str, str]:
    u = urlsplit(dsn)
    if u.scheme not in ("postgresql", "postgres") or not u.hostname:
        raise OpsError("invalid PostgreSQL DSN")
    env: dict[str, str] = {
        "PGHOST": u.hostname,
        "PGPORT": str(u.port or 5432),
        "PGDATABASE": u.path.lstrip("/") or "postgres",
    }
    if u.username:
        env["PGUSER"] = u.username
    if u.password:
        env["PGPASSWORD"] = u.password
    return env


def _read_isolation_attestation(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def verify_attestation_file(path: Path, *, secrets_dir: Path | None = None) -> dict[str, Any]:
    data = _read_isolation_attestation(path)
    att_mode = str(data.get("mode") or "").strip().lower()
    if att_mode == "docker":
        verify_key = docker_attestation.load_attestation_verify_key()
        if verify_key is None and secrets_dir is not None:
            for candidate_name in ("attestation_verify_key", "attestation_hmac_key"):
                cand = secrets_dir / candidate_name
                if cand.is_file():
                    verify_key = docker_attestation._read_key_file(str(cand))
                    if verify_key is not None:
                        break
        ok, failures = docker_attestation.validate_docker_attestation(data, hmac_key=verify_key)
        checks = {k: (k not in failures) for k in docker_attestation.REQUIRED_DOCKER_ATTESTATION}
        for f in failures:
            if f not in checks:
                checks[f] = False
        status = "VERIFIED" if ok else ("MISSING" if not path.exists() else "INCOMPLETE")
        return {
            "status": status,
            "mode": "docker",
            "path": str(path),
            "complete": ok,
            "checks": checks,
            "verifiedAt": data.get("verifiedAt") or data.get("verified_at"),
            "expiresAt": data.get("expiresAt"),
            "verifier": data.get("verifier"),
            "attestationPhase": data.get("attestationPhase"),
            "deploymentIdentity": data.get("deploymentIdentity"),
        }
    checks = {k: data.get(k) is True for k in config.REQUIRED_ATTESTATION}
    complete = bool(data) and all(checks.values())
    status = "VERIFIED" if complete else ("MISSING" if not path.exists() else "INCOMPLETE")
    return {
        "status": status,
        "mode": "kvm" if data else config.deployment_mode(),
        "path": str(path),
        "complete": complete,
        "checks": checks,
        "verifiedAt": data.get("verified_at") or data.get("verifiedAt"),
        "verifier": data.get("verifier"),
    }


def _check_secret_file(path: Path) -> tuple[bool, str]:
    if not path.is_file():
        return False, "missing"
    try:
        content = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return False, f"unreadable:{type(exc).__name__}"
    if not content:
        return False, "empty"
    return True, "present"


def _configured_providers(paths: DeployPaths, env: dict[str, str]) -> dict[str, Any]:
    """Detect provider configuration without revealing keys or importing optional SDKs."""
    configured: list[str] = []
    for name, env_var, sec_name in (
        ("anthropic", "AIAGENT_ANTHROPIC_API_KEY", "anthropic_api_key"),
        ("openai", "AIAGENT_OPENAI_API_KEY", "openai_api_key"),
        ("gemini", "AIAGENT_GEMINI_API_KEY", "gemini_api_key"),
        ("openai_compat", "AIAGENT_OPENAI_COMPAT_API_KEY", "openai_compat_api_key"),
    ):
        file_env = env.get(f"{env_var}_FILE", "").strip()
        candidate = Path(file_env) if file_env else (paths.secrets_dir / sec_name)
        ok, _ = _check_secret_file(candidate)
        if ok or env.get(env_var, "").strip():
            configured.append(name)
    if env.get("AIAGENT_OPENAI_COMPAT_URL", "").strip() and "openai_compat" not in configured:
        configured.append("openai_compat")
    return {
        "configuredProviders": configured,
        "realProviderConfigured": len(configured) > 0,
        "fakeFallbackAllowed": resolve_profile(env.get("AIAGENT_PROFILE")) != "production",
        "egressModelProxyConfigured": bool(env.get("AIAGENT_EGRESS_PROXY_MODEL", "").strip()),
    }


def evaluate_features(
    profile: str,
    env: dict[str, str] | None = None,
    *,
    paths: DeployPaths | None = None,
) -> list[dict[str, Any]]:
    """Compute secret-free feature flag & wiring states (W4-C10, DEP-07).

    Does NOT import disabled SDKs or perform network calls. Display never grants authority.
    """
    eff_env = env if env is not None else dict(os.environ)
    is_prod = profile == "production"
    results: list[dict[str, Any]] = []

    def add(
        name: str,
        *,
        enabled: bool,
        state: str,
        reason: str,
        production_allowed: bool,
        env_flag: str,
    ) -> None:
        results.append(
            {
                "feature": name,
                "envFlag": env_flag,
                "enabled": enabled,
                "state": state,
                "reason": reason,
                "productionAllowed": production_allowed,
                "authorizesExecution": False,
            }
        )

    sem_ok, sem_reason = config.semantic_memory_availability_decision(profile=profile, env=eff_env)
    sem_state = "READY_CONDITIONAL_PRODUCTION" if (sem_ok and is_prod) else ("READY_DEV" if sem_ok else "DISABLED")
    add(
        "semantic_memory",
        enabled=sem_ok,
        state=sem_state,
        reason=sem_reason,
        production_allowed=(sem_ok and is_prod),
        env_flag="AIAGENT_MEMORY_SEMANTIC_ENABLED",
    )

    auto_ok, auto_reason = config.semantic_autosave_availability_decision(profile=profile, env=eff_env)
    add(
        "semantic_autosave",
        enabled=auto_ok,
        state="READY_DEV" if auto_ok else "DISABLED",
        reason=auto_reason,
        production_allowed=False,
        env_flag="AIAGENT_MEMORY_AUTOSAVE_ENABLED",
    )

    watch_flag = _truthy(eff_env, "AIAGENT_WATCH_AUTO_DISPATCH_ENABLED")
    if not watch_flag:
        add(
            "watch_auto_dispatch",
            enabled=False,
            state="DISABLED",
            reason="WATCH_AUTO_DISPATCH_DISABLED",
            production_allowed=False,
            env_flag="AIAGENT_WATCH_AUTO_DISPATCH_ENABLED",
        )
    elif is_prod:
        add(
            "watch_auto_dispatch",
            enabled=False,
            state="DISABLED",
            reason="WATCH_AUTO_DISPATCH_PRODUCTION_DISABLED",
            production_allowed=False,
            env_flag="AIAGENT_WATCH_AUTO_DISPATCH_ENABLED",
        )
    else:
        add(
            "watch_auto_dispatch",
            enabled=True,
            state="READY_DEV",
            reason="OK",
            production_allowed=False,
            env_flag="AIAGENT_WATCH_AUTO_DISPATCH_ENABLED",
        )

    ev_enabled = _truthy(eff_env, "AIAGENT_EVENT_INGESTION_ENABLED")
    ev_worker = _truthy(eff_env, "AIAGENT_EVENT_INGESTION_AUTO_WORKER")
    if not ev_enabled:
        add(
            "event_ingestion",
            enabled=False,
            state="DISABLED",
            reason="EVENT_INGESTION_DISABLED",
            production_allowed=False,
            env_flag="AIAGENT_EVENT_INGESTION_ENABLED",
        )
    elif is_prod:
        add(
            "event_ingestion",
            enabled=False,
            state="DISABLED",
            reason="EVENT_INGESTION_PRODUCTION_DISABLED",
            production_allowed=False,
            env_flag="AIAGENT_EVENT_INGESTION_ENABLED",
        )
    elif not ev_worker:
        add(
            "event_ingestion",
            enabled=True,
            state="READY_DEV",
            reason="EVENT_INGESTION_API_ONLY_WORKER_OFF",
            production_allowed=False,
            env_flag="AIAGENT_EVENT_INGESTION_ENABLED",
        )
    else:
        add(
            "event_ingestion",
            enabled=True,
            state="READY_DEV",
            reason="OK",
            production_allowed=False,
            env_flag="AIAGENT_EVENT_INGESTION_ENABLED",
        )

    mcp_on = eff_env.get("AIAGENT_MCP_ENABLED", "").strip() == "1"
    mcp_adapter_on = eff_env.get("MCP_ADAPTER_ENABLED", "").strip() == "1"
    if not mcp_on:
        add(
            "mcp_adapter",
            enabled=False,
            state="DISABLED",
            reason="MCP_DISABLED",
            production_allowed=True,
            env_flag="AIAGENT_MCP_ENABLED",
        )
    elif not mcp_adapter_on:
        add(
            "mcp_adapter",
            enabled=False,
            state="UNWIRED",
            reason="MCP_ADAPTER_ENABLED_REQUIRED",
            production_allowed=True,
            env_flag="AIAGENT_MCP_ENABLED",
        )
    else:
        add(
            "mcp_adapter",
            enabled=True,
            state="READY_FOR_ACTIVATION" if is_prod else "READY_DEV",
            reason="OK",
            production_allowed=True,
            env_flag="AIAGENT_MCP_ENABLED",
        )

    skill_on = eff_env.get("AIAGENT_SKILL_LIFECYCLE_ENABLED", "1").strip().lower() in _TRUTHY
    add(
        "skill_lifecycle",
        enabled=skill_on,
        state=("READY_FOR_ACTIVATION" if is_prod else "READY_DEV") if skill_on else "DISABLED",
        reason="OK" if skill_on else "SKILL_LIFECYCLE_DISABLED",
        production_allowed=True,
        env_flag="AIAGENT_SKILL_LIFECYCLE_ENABLED",
    )

    browser_hosts = eff_env.get("AIAGENT_BROWSER_ALLOWED_WEB_HOSTS", "").strip()
    sandbox_ep = eff_env.get("AIAGENT_SANDBOX_ENDPOINT", "").strip()
    if not sandbox_ep:
        add(
            "browser_sandbox",
            enabled=False,
            state="UNWIRED",
            reason="SANDBOX_ENDPOINT_UNSET",
            production_allowed=True,
            env_flag="AIAGENT_SANDBOX_ENDPOINT",
        )
    elif is_prod and not browser_hosts:
        add(
            "browser_sandbox",
            enabled=True,
            state="DISABLED",
            reason="BROWSER_ALLOWED_WEB_HOSTS_EMPTY",
            production_allowed=True,
            env_flag="AIAGENT_BROWSER_ALLOWED_WEB_HOSTS",
        )
    else:
        add(
            "browser_sandbox",
            enabled=True,
            state="READY_FOR_ACTIVATION" if is_prod else "READY_DEV",
            reason="OK",
            production_allowed=True,
            env_flag="AIAGENT_SANDBOX_ENDPOINT",
        )

    dev_enabled = _truthy(eff_env, "AIAGENT_DEVICE_ENABLED")
    add(
        "device_relay",
        enabled=dev_enabled and not is_prod,
        state="DISABLED" if (not dev_enabled or is_prod) else "READY_DEV",
        reason="DEVICE_PRODUCTION_DISABLED"
        if (dev_enabled and is_prod)
        else ("OK" if dev_enabled else "DEVICE_DISABLED"),
        production_allowed=False,
        env_flag="AIAGENT_DEVICE_ENABLED",
    )

    if paths is not None:
        web_ready = (paths.web_dist_dir / "index.html").is_file()
        add(
            "web_console_dist",
            enabled=web_ready,
            state=("READY_FOR_ACTIVATION" if is_prod else "READY_DEV") if web_ready else "UNWIRED",
            reason="OK" if web_ready else "WEB_DIST_NOT_BUILT",
            production_allowed=True,
            env_flag="AIAGENT_WEB_DIST_DIR",
        )

    return results


def verify_production_preflight(
    paths: DeployPaths,
    *,
    env: dict[str, str] | None = None,
    owner_dsn: str | None = None,
) -> dict[str, Any]:
    """Fail-closed validation for production start-up (DEP-02, DEP-T03)."""
    eff_env = env if env is not None else dict(os.environ)
    failures: list[str] = []

    att = verify_attestation_file(paths.isolation_file)
    if not att["complete"]:
        missing_att = [k for k, ok in att["checks"].items() if not ok]
        failures.append(f"isolation attestation invalid ({att['status']}): {', '.join(missing_att)}")

    missing_secrets: list[str] = []
    for name in REQUIRED_PROD_SECRET_FILES:
        ok, status = _check_secret_file(paths.secrets_dir / name)
        if not ok:
            missing_secrets.append(f"{name}({status})")
    if missing_secrets:
        failures.append(f"required secret files unavailable: {', '.join(missing_secrets)}")

    if not paths.egress_file.is_file():
        failures.append(f"egress configuration missing: {paths.egress_file}")
    else:
        try:
            egress_cfg = json.loads(paths.egress_file.read_text(encoding="utf-8"))
            dests = egress_cfg.get("destinations") if isinstance(egress_cfg, dict) else None
            if not isinstance(dests, dict) or not dests:
                failures.append("egress configuration has no destinations")
        except (OSError, ValueError) as exc:
            failures.append(f"egress configuration unreadable: {type(exc).__name__}")

    prov = _configured_providers(paths, {**eff_env, "AIAGENT_PROFILE": "production"})
    if not prov["realProviderConfigured"]:
        failures.append("no real model provider API key configured (FakeModel-only is blocked in production)")

    if owner_dsn:
        try:
            with connect(owner_dsn) as c:
                migrate.check_compatible(c, writer=True)
        except Exception as exc:
            failures.append(f"database schema readiness failed: {type(exc).__name__}")

    if failures:
        raise OpsError("production preflight failed (fail-closed): " + "; ".join(failures))
    return {"ok": True, "attestation": att, "providers": prov}


def _check_port_available(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex((host, port)) != 0


def _kvm_device_exists() -> bool:
    return Path("/dev/kvm").exists()


def _read_cpu_virtualization() -> tuple[bool, str]:
    cpuinfo = Path("/proc/cpuinfo")
    if not cpuinfo.is_file():
        return False, "procfs unavailable (non-Linux host)"
    try:
        text = cpuinfo.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, f"unreadable:{type(exc).__name__}"
    has_vmx = " vmx" in text or "\tvmx" in text
    has_svm = " svm" in text or "\tsvm" in text
    if has_vmx or has_svm:
        return True, "vmx" if has_vmx else "svm"
    return False, "neither vmx nor svm found in /proc/cpuinfo"


def doctor(
    paths: DeployPaths,
    *,
    profile: str = "development",
    owner_dsn: str | None = None,
    min_disk_bytes: int = DEFAULT_MIN_DISK_BYTES,
    check_ports: tuple[int, ...] = (8080,),
) -> dict[str, Any]:
    """Inspect OS, arch, KVM/virtualization, disk, ports, toolchains, secrets, and DB readiness."""
    prof = resolve_profile(profile)
    is_prod = prof == "production"
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, severity: str, detail: str, remediation: str = "") -> None:
        checks.append(
            {
                "name": name,
                "ok": ok,
                "severity": severity,
                "detail": detail,
                "remediation": remediation,
            }
        )

    sys_name = platform.system()
    arch = platform.machine().lower()
    add(
        "os_linux",
        sys_name == "Linux",
        "error" if is_prod else "warn",
        f"system={sys_name} release={platform.release()}",
        "Ubuntu Server 24.04 LTS (Linux) is required for KVM/Cell isolation.",
    )
    add(
        "cpu_arch",
        arch in ("x86_64", "amd64", "aarch64", "arm64"),
        "error" if is_prod else "warn",
        f"arch={arch}",
        "Use x86_64/amd64 or arm64 host.",
    )

    if sys_name == "Linux":
        virt_ok, virt_detail = _read_cpu_virtualization()
        add(
            "cpu_virtualization",
            virt_ok,
            "error" if is_prod else "warn",
            virt_detail,
            "Enable Intel VT-x / AMD-V in BIOS/UEFI.",
        )
        kvm_exists = _kvm_device_exists()
        add(
            "kvm_device",
            kvm_exists,
            "error" if is_prod else "warn",
            "/dev/kvm present" if kvm_exists else "/dev/kvm missing (BLOCKED_HOST_UNAVAILABLE)",
            "Install qemu-kvm and ensure /dev/kvm is accessible.",
        )
    else:
        add(
            "kvm_device",
            False,
            "error" if is_prod else "warn",
            f"KVM unavailable on {sys_name} (BLOCKED_HOST_UNAVAILABLE)",
            "Run production deployment on Ubuntu Server with KVM.",
        )

    usage = shutil.disk_usage(paths.repo_root)
    add(
        "disk_free",
        usage.free >= min_disk_bytes,
        "error",
        f"free_bytes={usage.free} required_min_bytes={min_disk_bytes}",
        "Free disk space on deployment volume.",
    )

    for port in check_ports:
        free = _check_port_available("127.0.0.1", port)
        add(
            f"port_{port}_free",
            free,
            "warn",
            f"127.0.0.1:{port} {'available' if free else 'in use (service may already be running)'}",
            f"Stop conflicting listener on 127.0.0.1:{port} before fresh start.",
        )

    for tool, req_prod in (("docker", True), ("python3", True), ("virsh", True), ("qemu-img", True), ("nft", True)):
        found = shutil.which(tool)
        if tool == "python3" and not found:
            found = shutil.which("python")
        sev = "error" if (is_prod and req_prod) else "warn"
        add(f"tool_{tool}", found is not None, sev, found or "not found", f"Install {tool}.")

    if shutil.which("docker"):
        comp = _run_cmd(["docker", "compose", "version"], timeout=10)
        add(
            "docker_compose_v2",
            comp.returncode == 0,
            "error" if is_prod else "warn",
            comp.stdout.strip() or comp.stderr.strip() or "unavailable",
            "Install docker-compose-v2.",
        )

    att = verify_attestation_file(paths.isolation_file)
    add(
        "isolation_attestation",
        att["complete"] if is_prod else True,
        "error" if is_prod else "info",
        f"status={att['status']} path={att['path']}",
        "Run deploy/kvm/verify-topology.sh inside the Trusted Control VM.",
    )

    if owner_dsn:
        try:
            with connect(owner_dsn) as c:
                statuses = migrate.status(owner_dsn)
                pending = [v for v, _, st in statuses if st == "pending"]
                mismatch = [v for v, _, st in statuses if st == "CHECKSUM_MISMATCH"]
                compat_ok = True
                compat_detail = "ok"
                try:
                    migrate.check_compatible(c, writer=True)
                except Exception as exc:
                    compat_ok = False
                    compat_detail = str(exc)
                add(
                    "database_migrations",
                    not mismatch and not pending and compat_ok,
                    "error" if mismatch else "warn",
                    f"pending={len(pending)} mismatch={len(mismatch)} compat={compat_detail}",
                    "Run `aiagent-ops upgrade` before starting services.",
                )
        except Exception as exc:
            add(
                "database_connectivity",
                False,
                "error",
                f"failed: {type(exc).__name__}",
                "Verify PostgreSQL is running and DSN is valid.",
            )

    ok = not any(c["severity"] == "error" and not c["ok"] for c in checks)
    report = {
        "kind": "ops_doctor",
        "profile": prof,
        "environmentLabel": environment_label(prof),
        "isProduction": is_prod,
        "ok": ok,
        "checks": checks,
        "features": evaluate_features(prof, paths=paths),
    }
    assert_secret_free_payload(report)
    return report


def plan(
    paths: DeployPaths,
    *,
    profile: str = "development",
    owner_dsn: str | None = None,
) -> dict[str, Any]:
    """Read-only execution plan. Makes zero filesystem, database, or container changes."""
    prof = resolve_profile(profile)
    is_prod = prof == "production"

    secrets_present = (paths.secrets_dir / "migrate_dsn").is_file()
    web_built = (paths.web_dist_dir / "index.html").is_file()
    att = verify_attestation_file(paths.isolation_file)

    pending_migrations: list[int] | None = None
    db_initialized = False
    existing_tenants: int | None = None
    if owner_dsn:
        try:
            statuses = migrate.status(owner_dsn)
            pending_migrations = [v for v, _, st in statuses if st == "pending"]
            db_initialized = not pending_migrations
            with connect(owner_dsn) as c:
                if c.execute("SELECT to_regclass('agent.tenants') AS t").fetchone()["t"] is not None:  # type: ignore[index]
                    row = c.execute("SELECT count(*) AS n FROM agent.tenants").fetchone()
                    existing_tenants = int(row["n"]) if row is not None else 0
                else:
                    existing_tenants = 0
        except Exception:
            db_initialized = False
            pending_migrations = None
            existing_tenants = None

    steps: list[dict[str, Any]] = []
    if is_prod:
        steps.append(
            {
                "step": "provision_kvm_2vm",
                "action": "verify_no_collision_and_provision" if not att["complete"] else "already_attested",
                "command": "sudo bash deploy/kvm/provision.sh",
                "note": "Refuses to overwrite existing aiagent-control / aiagent-exec VMs or disks.",
            }
        )
        steps.append(
            {
                "step": "verify_topology",
                "action": "required_before_start" if not att["complete"] else "verified",
                "command": "sudo bash deploy/kvm/verify-topology.sh",
            }
        )
    steps.extend(
        [
            {
                "step": "generate_secrets",
                "action": "skip_existing_immutable" if secrets_present else "create_secret_files",
                "secretsDir": str(paths.secrets_dir),
            },
            {
                "step": "build_web_dist",
                "action": "already_built" if web_built else "npm_ci_and_build",
                "webDistDir": str(paths.web_dist_dir),
            },
            {
                "step": "migrate_database",
                "action": (
                    "noop_up_to_date"
                    if db_initialized
                    else (
                        f"apply_{len(pending_migrations)}_migrations"
                        if pending_migrations is not None
                        else "check_and_apply_pending"
                    )
                ),
                "pendingCount": len(pending_migrations) if pending_migrations is not None else None,
            },
            {
                "step": "bootstrap_initial_tenant",
                "action": (
                    "skip_existing_tenant"
                    if (existing_tenants is not None and existing_tenants > 0)
                    else (
                        "create_initial_admin_and_short_token" if existing_tenants == 0 else "check_and_create_if_empty"
                    )
                ),
                "existingTenants": existing_tenants,
            },
        ]
    )

    compose_files = [str(paths.compose_file)] if is_prod else [str(paths.compose_file), str(paths.compose_dev_file)]
    out = {
        "kind": "ops_plan",
        "readOnly": True,
        "profile": prof,
        "environmentLabel": environment_label(prof),
        "isProduction": is_prod,
        "composeFiles": compose_files,
        "attestation": att,
        "secretsInitialized": secrets_present,
        "webDistBuilt": web_built,
        "existingTenants": existing_tenants,
        "steps": steps,
        "features": evaluate_features(prof, paths=paths),
    }
    assert_secret_free_payload(out)
    return out


def _compose_files_for(
    paths: DeployPaths,
    profile: str,
    *,
    state: DeploymentState | None = None,
) -> tuple[Path, ...]:
    files: list[Path] = [paths.compose_file]
    compose_dir = paths.compose_file.parent
    if state is not None and state.composeOverlays:
        for overlay in state.composeOverlays:
            p = Path(overlay)
            files.append(p if p.is_absolute() else (compose_dir / p))
    elif profile != "production":
        files.append(paths.compose_dev_file)
    return tuple(files)


def _compose_env_for(
    paths: DeployPaths,
    profile: str,
    *,
    state: DeploymentState | None = None,
    extra_env: dict[str, str] | None = None,
) -> dict[str, str]:
    eff_env = dict(os.environ)
    if state is not None:
        eff_env["AIAGENT_DEPLOYMENT_MODE"] = state.deploymentMode
        eff_env["AIAGENT_RESOURCE_PROFILE"] = state.resourceProfile
        eff_env["AIAGENT_IMAGE_PREFIX"] = state.imagePrefix
        eff_env["TAG"] = state.imageTag
        eff_env["AIAGENT_PORT"] = str(state.port)
        eff_env["AIAGENT_DEPLOYMENT_IDENTITY"] = state.deploymentIdentity
        eff_env["AIAGENT_COMPOSE_PROJECT"] = state.composeProject
        iso_path = Path(state.isolationAttestationPath)
        eff_iso = iso_path if iso_path.is_absolute() else (paths.compose_file.parent / iso_path).resolve()
        eff_env["AIAGENT_ISOLATION_HOST_FILE"] = str(eff_iso)
    eff_env["AIAGENT_PROFILE"] = profile
    if extra_env:
        eff_env.update(extra_env)
    return eff_env


def _compose_cmd(
    paths: DeployPaths,
    profile: str,
    project: str,
    *args: str,
    state: DeploymentState | None = None,
    docker_bin: str = "docker",
) -> list[str]:
    eff_project = project or (state.composeProject if state is not None else "aiagent")
    cmd = [docker_bin]
    if state is not None and state.dockerContext and state.dockerContext != "default":
        cmd.extend(["--context", state.dockerContext])
    cmd.extend(["compose", "-p", eff_project])
    for cf in _compose_files_for(paths, profile, state=state):
        cmd.extend(["-f", str(cf)])
    cmd.extend(args)
    return cmd


def _resolve_signing_and_verify_keys(
    paths: DeployPaths,
    env: dict[str, str] | None = None,
) -> tuple[bytes | None, bytes | None]:
    sign_key = docker_attestation.load_attestation_signing_key(env)
    if sign_key is None:
        for fname in ("attestation_signing_key", "attestation_hmac_key"):
            cand = paths.secrets_dir / fname
            if cand.is_file():
                sign_key = docker_attestation._read_key_file(str(cand))
                if sign_key is not None:
                    break
    verify_key = docker_attestation.load_attestation_verify_key(env)
    if verify_key is None:
        for fname in ("attestation_verify_key", "attestation_hmac_key"):
            cand = paths.secrets_dir / fname
            if cand.is_file():
                verify_key = docker_attestation._read_key_file(str(cand))
                if verify_key is not None:
                    break
    if verify_key is None and sign_key is not None and not docker_attestation._is_pem_key(sign_key):
        verify_key = sign_key
    return sign_key, verify_key


def run_docker_attest(
    paths: DeployPaths,
    *,
    project: str = "aiagent",
    compose_files: tuple[Path, ...] | None = None,
    target: Path | None = None,
    phase: str = "full-runtime",
    state: DeploymentState | None = None,
    ttl_seconds: int = docker_attestation.DEFAULT_ATTESTATION_TTL_SECONDS,
    docker_bin: str | None = None,
    runner: docker_attestation.CommandRunner | None = None,
    probe_fn: Callable[..., dict[str, Any]] | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Execute Docker isolation attestation (bootstrap-probe or full-runtime) with atomic fail-closed writes (R1-03, R1-05)."""
    if phase not in docker_attestation.VALID_ATTESTATION_PHASES:
        raise OpsError(
            f"invalid attestation phase {phase!r}; expected one of {docker_attestation.VALID_ATTESTATION_PHASES}"
        )

    eff_target = target or paths.isolation_file
    if eff_target.is_dir():
        raise OpsError(
            f"attestation path {eff_target} is a directory (remove it before running bootstrap or docker-attest)"
        )

    eff_files = compose_files or _compose_files_for(paths, state.profile if state else "production", state=state)
    eff_project = state.composeProject if state is not None and not project else project
    docker_ctx = state.dockerContext if state is not None else "default"
    deploy_id = state.deploymentIdentity if state is not None else ""
    cmd_runner = runner or docker_attestation._default_runner
    sign_key, verify_key = _resolve_signing_and_verify_keys(paths, env)

    try:
        effective_sha, cfg_containers, cfg_internal_nets = docker_attestation.inspect_effective_compose_config(
            eff_project,
            compose_files=eff_files,
            docker_bin=docker_bin,
            docker_context=docker_ctx,
            runner=cmd_runner,
        )
        live_containers, live_internal_nets = docker_attestation.inspect_running_compose_project(
            eff_project,
            compose_files=eff_files,
            docker_bin=docker_bin,
            docker_context=docker_ctx,
            runner=cmd_runner,
        )
    except Exception as exc:
        failure_info = docker_attestation.handle_attestation_failure(eff_target, verify_key=verify_key)
        return {
            "kind": "ops_docker_attest",
            "ok": False,
            "phase": phase,
            "failures": [f"inspection_failed:{type(exc).__name__}"],
            "error": str(exc),
            "path": str(eff_target),
            **failure_info,
        }

    if phase == "bootstrap-probe":
        live_by_svc = {c.service: c for c in live_containers}
        cfg_by_svc = {c.service: c for c in cfg_containers}
        merged: list[docker_attestation.ContainerInspection] = []
        for svc in docker_attestation.CONTROL_SERVICES:
            if svc in live_by_svc:
                merged.append(live_by_svc[svc])
            elif svc in cfg_by_svc:
                merged.append(cfg_by_svc[svc])
        for svc in docker_attestation.UNTRUSTED_SERVICES:
            if svc in live_by_svc:
                merged.append(live_by_svc[svc])
        if "edge" in live_by_svc:
            merged.append(live_by_svc["edge"])
        elif "edge" in cfg_by_svc:
            merged.append(cfg_by_svc["edge"])
        eval_containers = merged
        # Require live inspected internal networks for running cell container; config networks cover unstarted services.
        eval_internal_nets = live_internal_nets if live_internal_nets else set()
        if live_internal_nets:
            eval_internal_nets = live_internal_nets | cfg_internal_nets
    else:
        eval_containers = live_containers
        eval_internal_nets = live_internal_nets

    if probe_fn is not None:
        probes = probe_fn(
            eff_project,
            containers=eval_containers,
            internal_networks=eval_internal_nets,
            compose_files=eff_files,
            docker_bin=docker_bin,
            docker_context=docker_ctx,
            phase=phase,
        )
    else:
        probes = docker_attestation.probe_live_compose_isolation(
            eff_project,
            containers=eval_containers,
            internal_networks=eval_internal_nets,
            compose_files=eff_files,
            docker_bin=docker_bin,
            docker_context=docker_ctx,
            runner=cmd_runner,
            run_live_rpc_probe=(phase == "full-runtime"),
        )

    att = docker_attestation.evaluate_container_posture(
        eval_containers,
        internal_networks=eval_internal_nets,
        direct_egress_blocked=bool(probes.get("direct_egress_blocked")),
        rpc_authenticated=bool(probes.get("rpc_authenticated")),
        landlock_enforced=bool(probes.get("landlock_enforced")),
        cgroup_enforced=bool(probes.get("cgroup_enforced")),
        workspace_isolated=bool(probes.get("workspace_isolated")),
        ttl_seconds=ttl_seconds,
        deployment_identity=deploy_id,
        docker_context=docker_ctx,
        compose_project=eff_project,
        effective_compose_sha256=effective_sha,
        attestation_phase=phase,
        probe_details=probes.get("details") if isinstance(probes.get("details"), dict) else None,
    )

    if sign_key is not None:
        att = docker_attestation.sign_docker_attestation(att, sign_key)

    if verify_key is None:
        failure_info = docker_attestation.handle_attestation_failure(eff_target, verify_key=None)
        return {
            "kind": "ops_docker_attest",
            "ok": False,
            "phase": phase,
            "failures": ["attestation_hmac_key_missing"],
            "path": str(eff_target),
            **failure_info,
        }

    ok, failures = docker_attestation.write_attestation_atomically(eff_target, att, verify_key=verify_key)
    if not ok:
        failure_info = docker_attestation.handle_attestation_failure(eff_target, verify_key=verify_key)
        return {
            "kind": "ops_docker_attest",
            "ok": False,
            "phase": phase,
            "failures": list(failures),
            "path": str(eff_target),
            **failure_info,
        }

    result = {
        "kind": "ops_docker_attest",
        "ok": True,
        "phase": phase,
        "failures": [],
        "path": str(eff_target),
        "deploymentIdentity": deploy_id,
        "composeProject": eff_project,
        "dockerContext": docker_ctx,
        "effectiveComposeSha256": effective_sha,
        "verifiedAt": att["verifiedAt"],
        "expiresAt": att["expiresAt"],
    }
    _record_ops_audit(paths, "docker_attest", result)
    assert_secret_free_payload(result)
    return result


def cold_bootstrap(
    paths: DeployPaths,
    *,
    deployment_mode: str = "docker",
    resource_profile: str = "standard-4g",
    profile: str = "production",
    project: str = "aiagent",
    docker_context: str = "default",
    image_prefix: str = "aiagent",
    image_tag: str = "dev",
    port: int = 8080,
    build_local: bool = False,
    dry_run: bool = False,
    no_start: bool = False,
    min_disk_bytes: int = DEFAULT_MIN_DISK_BYTES,
    runner: BootstrapRunner | None = None,
    attest_fn: Callable[..., dict[str, Any]] | None = None,
    readyz_probe_fn: Callable[[str], tuple[int | None, dict[str, Any] | None, str | None]] | None = None,
) -> dict[str, Any]:
    """Non-circular Cold Bootstrap state machine (R1-03, R1-08).

    States:
      UNINITIALIZED -> PRECHECK -> IMAGES_VERIFIED -> SECRETS_READY ->
      ISOLATION_PROBE_RUNNING -> ISOLATION_VERIFIED -> DATABASE_READY ->
      CONTROL_SERVICES_STARTING -> READY
    """
    mode = deployment_mode.strip().lower()
    if mode not in VALID_DEPLOYMENT_MODES:
        raise OpsError(f"invalid deployment_mode {mode!r}; expected one of {VALID_DEPLOYMENT_MODES}")
    res_prof = resource_profile.strip().lower()
    if res_prof not in VALID_RESOURCE_PROFILES:
        raise OpsError(f"invalid resource_profile {res_prof!r}; expected one of {VALID_RESOURCE_PROFILES}")
    prof = resolve_profile(profile)
    overlays = resolve_compose_overlays(profile=prof, deployment_mode=mode, resource_profile=res_prof)

    existing_state = load_deployment_state(paths.effective_deploy_state_file)
    deploy_id = existing_state.deploymentIdentity if existing_state is not None else uuid7()
    iso_rel = "/etc/aiagent/isolation.json" if mode == "kvm" else "./isolation.json"
    iso_target = Path(iso_rel) if Path(iso_rel).is_absolute() else (paths.compose_file.parent / iso_rel).resolve()
    if paths.isolation_file != Path("/etc/aiagent/isolation.json").resolve() and mode == "docker":
        iso_target = paths.isolation_file
        iso_rel = str(iso_target)

    state = DeploymentState(
        deploymentIdentity=deploy_id,
        deploymentMode=mode,
        resourceProfile=res_prof,
        composeProject=project,
        composeOverlays=overlays,
        dockerContext=docker_context or "default",
        imagePrefix=image_prefix,
        imageTag=image_tag,
        port=port,
        dataVolume=existing_state.dataVolume if existing_state else "pgdata",
        isolationAttestationPath=iso_rel,
        bootstrapState="UNINITIALIZED",
        profile=prof,
    )

    if dry_run:
        return {
            "kind": "ops_bootstrap",
            "dryRun": True,
            "ok": True,
            "state": "UNINITIALIZED",
            "plannedStates": list(BOOTSTRAP_STATES),
            "deploymentState": state.to_dict(),
            "composeFiles": [str(p) for p in _compose_files_for(paths, prof, state=state)],
        }

    history: list[dict[str, Any]] = []

    def transition(new_state: str, detail: dict[str, Any] | None = None) -> None:
        nonlocal state
        assert new_state in BOOTSTRAP_STATES
        state = replace(state, bootstrapState=new_state)
        ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        history.append({"state": new_state, "ts": ts, "detail": detail or {}})
        save_deployment_state(paths.effective_deploy_state_file, state)
        save_bootstrap_state(
            paths.effective_bootstrap_state_file,
            {
                "schemaVersion": "1.0",
                "deploymentIdentity": state.deploymentIdentity,
                "state": new_state,
                "updatedAt": ts,
                "history": history,
            },
        )

    def exec_cmd(
        cmd: list[str], env: dict[str, str] | None = None, timeout: int = 120
    ) -> subprocess.CompletedProcess[str]:
        if runner is not None:
            return runner(cmd, env, timeout)
        return _run_cmd(cmd, cwd=paths.repo_root, env=env, timeout=timeout)

    eff_env = _compose_env_for(paths, prof, state=state)
    compose_files = _compose_files_for(paths, prof, state=state)

    # 1. PRECHECK
    if iso_target.is_dir():
        raise OpsError(f"PRECHECK failed: {iso_target} is a directory; remove it and retry")
    docker_ver = exec_cmd(["docker", "compose", "version"], eff_env, 15)
    if docker_ver.returncode != 0:
        raise OpsError(f"PRECHECK failed: docker compose v2 unavailable: {docker_ver.stderr.strip()}")
    usage = shutil.disk_usage(paths.repo_root)
    if usage.free < min_disk_bytes:
        raise OpsError(f"PRECHECK failed: insufficient free disk ({usage.free} < {min_disk_bytes})")
    if not paths.egress_file.is_file():
        example_egress = paths.compose_file.parent / "egress.json.example"
        if example_egress.is_file():
            shutil.copy2(example_egress, paths.egress_file)
    transition("PRECHECK", {"diskFreeBytes": usage.free, "composeVersion": docker_ver.stdout.strip()})

    # 2. IMAGES_VERIFIED
    if build_local:
        build_script = paths.repo_root / "deploy" / "docker" / "build.sh"
        sh_bin = shutil.which("sh") or shutil.which("bash") or "sh"
        bld_cmd = [sh_bin, str(build_script)]
        if prof != "production":
            bld_cmd.append("--dev")
        bld_res = exec_cmd(bld_cmd, eff_env, 900)
        if bld_res.returncode != 0:
            raise OpsError(f"IMAGES_VERIFIED failed: local build failed: {bld_res.stderr.strip()[-400:]}")
        img_detail: dict[str, Any] = {"mode": "build_local"}
    else:
        missing_imgs: list[str] = []
        for svc_img in BOOTSTRAP_REQUIRED_IMAGES:
            full_ref = f"{image_prefix}/{svc_img}:{image_tag}"
            insp = exec_cmd(["docker", "image", "inspect", full_ref], eff_env, 20)
            if insp.returncode != 0:
                missing_imgs.append(full_ref)
        if missing_imgs:
            pull_cmd = _compose_cmd(paths, prof, project, "pull", state=state)
            pull_res = exec_cmd(pull_cmd, eff_env, 600)
            if pull_res.returncode != 0:
                raise OpsError(
                    f"IMAGES_VERIFIED failed: missing local images ({', '.join(missing_imgs)}) and pull failed: "
                    f"{pull_res.stderr.strip()[-400:]}"
                )
        img_detail = {"mode": "verified_or_pulled", "pulledCount": len(missing_imgs)}
    transition("IMAGES_VERIFIED", img_detail)

    # 3. SECRETS_READY (upgrade-safe, per-file idempotent)
    gen_script = paths.repo_root / "deploy" / "scripts" / "gen-secrets.sh"
    if gen_script.is_file():
        sh_bin = shutil.which("sh") or shutil.which("bash") or "sh"
        sec_env = {**eff_env, "AIAGENT_SECRETS_DIR": str(paths.secrets_dir)}
        sec_res = exec_cmd([sh_bin, str(gen_script)], sec_env, 60)
        if sec_res.returncode != 0:
            raise OpsError(
                f"SECRETS_READY failed: gen-secrets.sh exited {sec_res.returncode}: {sec_res.stderr.strip()}"
            )
    if mode == "docker":
        sign_key, verify_key = _resolve_signing_and_verify_keys(paths, eff_env)
        if sign_key is None or verify_key is None:
            raise OpsError("SECRETS_READY failed: attestation_hmac_key (or signing/verify key pair) missing")
    transition("SECRETS_READY", {"secretsDir": str(paths.secrets_dir)})

    # 4. ISOLATION_PROBE_RUNNING (probe-only: start ONLY cell + networks, NEVER control APIs)
    transition("ISOLATION_PROBE_RUNNING", {"mode": mode, "phase": "bootstrap-probe"})
    if mode == "docker":
        probe_up = _compose_cmd(paths, prof, project, "up", "-d", "--no-deps", "cell", state=state)
        up_res = exec_cmd(probe_up, eff_env, 120)
        if up_res.returncode != 0:
            raise OpsError(
                f"ISOLATION_PROBE_RUNNING failed: could not start probe cell: {up_res.stderr.strip()[-400:]}"
            )

        if attest_fn is not None:
            att_res = attest_fn(
                paths,
                project=project,
                compose_files=compose_files,
                target=iso_target,
                phase="bootstrap-probe",
                state=state,
                env=eff_env,
            )
        else:
            att_res = run_docker_attest(
                paths,
                project=project,
                compose_files=compose_files,
                target=iso_target,
                phase="bootstrap-probe",
                state=state,
                docker_bin="docker" if runner is not None else None,
                runner=(lambda c, t: exec_cmd(c, eff_env, t)),
                env=eff_env,
            )
        if not att_res.get("ok"):
            raise OpsError(
                f"ISOLATION_PROBE_RUNNING failed (fail-closed): bootstrap-probe attestation failed: "
                f"{', '.join(att_res.get('failures') or [])}"
            )

    # 5. ISOLATION_VERIFIED (strict fail-closed verification via config.verify_isolation_attestation)
    verify_env = {
        **eff_env,
        "AIAGENT_ISOLATION_ATTESTATION_FILE": str(iso_target),
        "AIAGENT_DEPLOYMENT_MODE": mode,
        "AIAGENT_DEPLOYMENT_IDENTITY": state.deploymentIdentity,
        "AIAGENT_COMPOSE_PROJECT": state.composeProject,
    }
    if not verify_env.get("AIAGENT_ATTESTATION_VERIFY_KEY_FILE") and not verify_env.get(
        "AIAGENT_ATTESTATION_HMAC_KEY_FILE"
    ):
        key_cand = paths.secrets_dir / "attestation_hmac_key"
        if key_cand.is_file():
            verify_env["AIAGENT_ATTESTATION_HMAC_KEY_FILE"] = str(key_cand)
    iso_ok, iso_failures = config.verify_isolation_attestation(verify_env, require_signature=True)
    if not iso_ok:
        raise OpsError(f"ISOLATION_VERIFIED failed (fail-closed): {', '.join(iso_failures)}")
    transition(
        "ISOLATION_VERIFIED",
        {"isolationFile": str(iso_target), "phase": "bootstrap-probe" if mode == "docker" else "kvm"},
    )

    if no_start:
        result = {
            "kind": "ops_bootstrap",
            "ok": True,
            "state": state.bootstrapState,
            "noStart": True,
            "deploymentState": state.to_dict(),
            "history": history,
        }
        _record_ops_audit(paths, "bootstrap", result)
        assert_secret_free_payload(result)
        return result

    # 6. DATABASE_READY (start postgres + run migrate)
    pg_up = _compose_cmd(paths, prof, project, "up", "-d", "--wait", "postgres", state=state)
    pg_res = exec_cmd(pg_up, eff_env, 180)
    if pg_res.returncode != 0:
        raise OpsError(f"DATABASE_READY failed: postgres failed to become healthy: {pg_res.stderr.strip()[-400:]}")
    mig_up = _compose_cmd(paths, prof, project, "up", "--exit-code-from", "migrate", "migrate", state=state)
    mig_res = exec_cmd(mig_up, eff_env, 180)
    if mig_res.returncode != 0:
        raise OpsError(f"DATABASE_READY failed: migrate exited {mig_res.returncode}: {mig_res.stderr.strip()[-400:]}")
    transition("DATABASE_READY", {"postgres": "healthy", "migrate": "completed"})

    # 7. CONTROL_SERVICES_STARTING
    transition("CONTROL_SERVICES_STARTING", {"services": list(CONTROL_PLANE_SERVICES)})
    ctrl_up = _compose_cmd(paths, prof, project, "up", "-d", *CONTROL_PLANE_SERVICES, state=state)
    ctrl_res = exec_cmd(ctrl_up, eff_env, 240)
    if ctrl_res.returncode != 0:
        raise OpsError(f"CONTROL_SERVICES_STARTING failed: {ctrl_res.stderr.strip()[-400:]}")

    full_att_res: dict[str, Any] | None = None
    if mode == "docker":
        if attest_fn is not None:
            full_att_res = attest_fn(
                paths,
                project=project,
                compose_files=compose_files,
                target=iso_target,
                phase="full-runtime",
                state=state,
                env=eff_env,
            )
        else:
            full_att_res = run_docker_attest(
                paths,
                project=project,
                compose_files=compose_files,
                target=iso_target,
                phase="full-runtime",
                state=state,
                docker_bin="docker" if runner is not None else None,
                runner=(lambda c, t: exec_cmd(c, eff_env, t)),
                env=eff_env,
            )
        if not full_att_res.get("ok"):
            raise OpsError(
                f"CONTROL_SERVICES_STARTING failed (fail-closed): full-runtime attestation failed: "
                f"{', '.join(full_att_res.get('failures') or [])}"
            )

    # 8. READY
    ready_url = f"http://127.0.0.1:{port}/readyz"
    probe_http = readyz_probe_fn or _probe_http_json
    r_code, r_body, r_err = probe_http(ready_url)
    prov = _configured_providers(paths, eff_env)
    next_steps: list[str] = []
    if not prov["realProviderConfigured"]:
        next_steps.append(
            f"Populate an LLM API key file (e.g. {paths.secrets_dir / 'anthropic_api_key'}) and restart model-gateway."
        )
    if r_code != 200:
        next_steps.append(f"Verify stack readiness at {ready_url} (last status={r_code}, err={r_err}).")
    transition(
        "READY",
        {
            "readyzStatus": r_code,
            "readyzReady": bool(r_body and r_body.get("ready") is True),
            "realProviderConfigured": prov["realProviderConfigured"],
        },
    )
    result = {
        "kind": "ops_bootstrap",
        "ok": True,
        "state": state.bootstrapState,
        "deploymentState": state.to_dict(),
        "readyzUrl": ready_url,
        "readyzStatus": r_code,
        "realProviderConfigured": prov["realProviderConfigured"],
        "nextSteps": next_steps,
        "fullRuntimeAttestation": full_att_res,
        "history": history,
    }
    _record_ops_audit(paths, "bootstrap", result)
    assert_secret_free_payload(result)
    return result


def _ensure_dev_secrets(paths: DeployPaths) -> dict[str, Any]:
    """Idempotently generate development secret files without rotating existing ones."""
    if (paths.secrets_dir / "migrate_dsn").is_file():
        return {"action": "kept_existing", "secretsDir": str(paths.secrets_dir)}
    script = paths.repo_root / "deploy" / "scripts" / "gen-secrets.sh"
    if not script.is_file():
        raise OpsError(f"gen-secrets.sh not found at {script}")
    sh = shutil.which("sh") or shutil.which("bash")
    if not sh:
        raise OpsError("POSIX shell (sh/bash) required to run gen-secrets.sh")
    res = _run_cmd([sh, str(script)], cwd=paths.repo_root, timeout=60)
    if res.returncode not in (0, 2):
        raise OpsError(f"gen-secrets.sh failed (rc={res.returncode}): {res.stderr.strip()}")
    return {"action": "generated" if res.returncode == 0 else "kept_existing", "secretsDir": str(paths.secrets_dir)}


def install(
    paths: DeployPaths,
    *,
    profile: str = "development",
    ack: bool = False,
    owner_dsn: str | None = None,
    build_web: bool = False,
    build_images: bool = False,
    setup_token_ttl_seconds: int = DEFAULT_SETUP_TOKEN_TTL_SECONDS,
    token_out_file: Path | None = None,
    tombstone_log_path: Path | None = None,
    tombstone_hmac_key_hex: str | None = None,
) -> dict[str, Any]:
    """Perform explicit, idempotent installation & initial setup (DEP-01, DEP-02, DEP-03)."""
    if not ack:
        raise OpsError("install requires explicit acknowledgement (--yes)")
    prof = resolve_profile(profile)
    is_prod = prof == "production"

    if is_prod:
        doc = doctor(paths, profile="production", owner_dsn=owner_dsn)
        if not doc["ok"]:
            failed = [c["name"] for c in doc["checks"] if c["severity"] == "error" and not c["ok"]]
            raise OpsError(f"production install blocked by doctor checks: {', '.join(failed)}")
        verify_production_preflight(paths, owner_dsn=owner_dsn)

    steps: dict[str, Any] = {}
    if not is_prod:
        steps["secrets"] = _ensure_dev_secrets(paths)
    else:
        steps["secrets"] = {"action": "verified_existing", "secretsDir": str(paths.secrets_dir)}

    if build_web:
        npm = shutil.which("npm")
        if not npm:
            raise OpsError("npm is required to build web/dist")
        web_dir = paths.repo_root / "web"
        if not (web_dir / "node_modules").is_dir():
            ci_res = _run_cmd([npm, "--prefix", str(web_dir), "ci"], cwd=paths.repo_root, timeout=300)
            if ci_res.returncode != 0:
                raise OpsError(f"npm ci failed: {ci_res.stderr.strip()[-500:]}")
        bld_res = _run_cmd([npm, "--prefix", str(web_dir), "run", "build"], cwd=paths.repo_root, timeout=300)
        if bld_res.returncode != 0:
            raise OpsError(f"npm run build failed: {bld_res.stderr.strip()[-500:]}")
        steps["webDist"] = {"built": True, "path": str(paths.web_dist_dir)}
    else:
        steps["webDist"] = {
            "built": (paths.web_dist_dir / "index.html").is_file(),
            "path": str(paths.web_dist_dir),
        }

    if build_images:
        sh = shutil.which("sh") or shutil.which("bash")
        if not sh:
            raise OpsError("POSIX shell required to run deploy/docker/build.sh")
        args = [sh, str(paths.repo_root / "deploy" / "docker" / "build.sh")]
        if not is_prod:
            args.append("--dev")
        img_res = _run_cmd(args, cwd=paths.repo_root, timeout=900)
        if img_res.returncode != 0:
            raise OpsError(f"docker build failed: {img_res.stderr.strip()[-500:]}")
        steps["images"] = {"built": True}

    issued_token: str | None = None
    if owner_dsn:
        applied = migrate.up(owner_dsn)
        with connect(owner_dsn) as c:
            migrate.check_compatible(c, writer=True)
        pw_env_file = paths.secrets_dir / "login_passwords.env"
        logins_created: list[str] = []
        if pw_env_file.is_file():
            passwords = _parse_login_passwords_env(pw_env_file)
            logins_created = list(admin.create_logins(owner_dsn, passwords).values())
        if tombstone_log_path is not None and tombstone_hmac_key_hex is not None:
            tlog = memory_tombstones.TombstoneLog(
                tombstone_log_path,
                integrity_key=bytes.fromhex(tombstone_hmac_key_hex),
            )
            if not tombstone_log_path.exists():
                tlog.initialize()
        boot = admin.bootstrap_initial_tenant(owner_dsn, token_ttl_seconds=setup_token_ttl_seconds)
        issued_token = boot.pop("token", None)
        if issued_token and token_out_file is not None:
            token_out_file.parent.mkdir(parents=True, exist_ok=True)
            token_out_file.write_text(issued_token + "\n", encoding="utf-8")
            try:
                os.chmod(token_out_file, 0o600)
            except OSError:
                pass
        steps["database"] = {
            "appliedMigrations": applied,
            "loginsConfigured": len(logins_created),
            "bootstrap": boot,
            "tokenWrittenToFile": str(token_out_file) if (issued_token and token_out_file) else None,
        }

    audit_detail = {
        "profile": prof,
        "environmentLabel": environment_label(prof),
        "isProduction": is_prod,
        "steps": steps,
    }
    _record_ops_audit(paths, "install", audit_detail)
    result = {"kind": "ops_install", "ok": True, **audit_detail}
    assert_secret_free_payload(result, forbidden_values=(issued_token,) if issued_token else ())
    # Return the one-time token in a separate non-logged field only when not persisted to file.
    if issued_token and token_out_file is None:
        result["_oneTimeSetupToken"] = issued_token
    return result


def _parse_login_passwords_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        prefix = "AIAGENT_LOGIN_"
        suffix = "_PASSWORD"
        if k.startswith(prefix) and k.endswith(suffix):
            short = k[len(prefix) : -len(suffix)].lower()
            if short in admin.GROUPS and v:
                out[short] = v
    return out


def start_services(
    paths: DeployPaths,
    *,
    profile: str | None = None,
    project: str | None = None,
    owner_dsn: str | None = None,
    wait: bool = True,
    env: dict[str, str] | None = None,
    state: DeploymentState | None = None,
) -> dict[str, Any]:
    """Start compose stack after enforcing fail-closed production preflight (DEP-02, DEP-07, R1-08)."""
    eff_state = state if state is not None else load_deployment_state(paths.effective_deploy_state_file)
    prof = resolve_profile(profile if profile is not None else (eff_state.profile if eff_state else "development"))
    eff_project = project if project is not None else (eff_state.composeProject if eff_state else "aiagent")
    is_prod = prof == "production"
    eff_env = _compose_env_for(paths, prof, state=eff_state, extra_env=env)

    if is_prod:
        verify_production_preflight(paths, env=eff_env, owner_dsn=owner_dsn)
        # Ensure production hard-offs are never overridden via compose env (R6-A A-05: semantic_memory is conditional on opt-in + verified preconditions).
        sem_ok, _ = config.semantic_memory_availability_decision(profile=prof, env=eff_env)
        if not sem_ok:
            eff_env["AIAGENT_MEMORY_SEMANTIC_ENABLED"] = "0"
        auto_ok, _ = config.semantic_autosave_availability_decision(profile=prof, env=eff_env)
        if not auto_ok:
            eff_env["AIAGENT_MEMORY_AUTOSAVE_ENABLED"] = "0"
        for hard_off in (
            "AIAGENT_WATCH_AUTO_DISPATCH_ENABLED",
            "AIAGENT_EVENT_INGESTION_ENABLED",
            "AIAGENT_EVENT_INGESTION_AUTO_WORKER",
            "AIAGENT_DEVICE_ENABLED",
        ):
            eff_env[hard_off] = "0"

    vol_name = eff_env.get("AIAGENT_MEMORY_TOMBSTONE_VOLUME", "aiagent-memory-tombstones")
    _run_cmd(["docker", "volume", "create", vol_name], env=eff_env, timeout=30)

    args = ["up", "-d"]
    if wait:
        args.append("--wait")
    cmd = _compose_cmd(paths, prof, eff_project, *args, state=eff_state)
    res = _run_cmd(cmd, cwd=paths.repo_root, env=eff_env, timeout=300)
    if res.returncode != 0:
        raise OpsError(f"compose start failed (rc={res.returncode}): {res.stderr.strip()[-600:]}")
    report = {
        "kind": "ops_start",
        "ok": True,
        "profile": prof,
        "environmentLabel": environment_label(prof, deployment_mode=eff_state.deploymentMode if eff_state else None),
        "isProduction": is_prod,
        "project": eff_project,
        "resourceProfile": eff_state.resourceProfile if eff_state else None,
        "deploymentMode": eff_state.deploymentMode if eff_state else config.deployment_mode(eff_env),
        "composeFiles": [str(p) for p in _compose_files_for(paths, prof, state=eff_state)],
        "features": evaluate_features(prof, eff_env, paths=paths),
    }
    _record_ops_audit(paths, "start", report)
    return report


def stop_services(
    paths: DeployPaths,
    *,
    profile: str | None = None,
    project: str | None = None,
    drain_seconds: int = DEFAULT_DRAIN_SECONDS,
    state: DeploymentState | None = None,
) -> dict[str, Any]:
    """Graceful drain & stop without removing persistent volumes (DEP-06, R1-08)."""
    if drain_seconds < 1 or drain_seconds > 600:
        raise OpsError("drain_seconds must be between 1 and 600")
    eff_state = state if state is not None else load_deployment_state(paths.effective_deploy_state_file)
    prof = resolve_profile(profile if profile is not None else (eff_state.profile if eff_state else "development"))
    eff_project = project if project is not None else (eff_state.composeProject if eff_state else "aiagent")
    cmd = _compose_cmd(paths, prof, eff_project, "stop", "-t", str(drain_seconds), state=eff_state)
    res = _run_cmd(
        cmd, cwd=paths.repo_root, env=_compose_env_for(paths, prof, state=eff_state), timeout=drain_seconds + 60
    )
    if res.returncode != 0:
        raise OpsError(f"compose stop failed (rc={res.returncode}): {res.stderr.strip()[-500:]}")
    report = {
        "kind": "ops_stop",
        "ok": True,
        "profile": prof,
        "project": eff_project,
        "resourceProfile": eff_state.resourceProfile if eff_state else None,
        "drainSeconds": drain_seconds,
        "volumesPreserved": True,
    }
    _record_ops_audit(paths, "stop", report)
    return report


def _probe_http_json(url: str, *, timeout: float = 2.5) -> tuple[int | None, dict[str, Any] | None, str | None]:
    # Never route local/internal health probes through an HTTP_PROXY.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, method="GET")  # noqa: S310
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                data = json.loads(raw)
            except ValueError:
                data = None
            return int(resp.status), data if isinstance(data, dict) else None, None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        return int(exc.code), data if isinstance(data, dict) else None, f"HTTP_{exc.code}"
    except Exception as exc:
        return None, None, type(exc).__name__


def probe_service_health(targets: tuple[tuple[str, str], ...] = DEFAULT_SERVICE_HEALTH_TARGETS) -> dict[str, Any]:
    """Probe /healthz and /readyz on configured services and aggregate dependency/resource/provider checks."""
    services: dict[str, Any] = {}
    checked_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    for name, base_url in targets:
        base = base_url.rstrip("/")
        h_code, _h_body, h_err = _probe_http_json(f"{base}/healthz")
        r_code, r_body, r_err = _probe_http_json(f"{base}/readyz")
        ready = r_code == 200 and bool(r_body and r_body.get("ready") is True)
        alive = h_code == 200
        if h_code is None and r_code is None:
            state = "UNREACHABLE"
        elif ready:
            state = "READY"
        else:
            state = "DEGRADED"
        services[name] = {
            "state": state,
            "alive": alive,
            "ready": ready,
            "healthStatus": h_code,
            "readyStatus": r_code,
            "checks": r_body.get("checks", {}) if isinstance(r_body, dict) else {},
            "error": r_err or h_err,
            "lastHealthAt": checked_at,
        }
    return services


def status(
    paths: DeployPaths,
    *,
    profile: str = "development",
    owner_dsn: str | None = None,
    service_targets: tuple[tuple[str, str], ...] = DEFAULT_SERVICE_HEALTH_TARGETS,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Secret-free aggregated system readiness, schema, attestation, dependency, and feature report (DEP-06)."""
    eff_env = env if env is not None else dict(os.environ)
    prof = resolve_profile(profile)
    is_prod = prof == "production"
    att = verify_attestation_file(paths.isolation_file)

    schema_info: dict[str, Any] = {
        "dbReachable": False,
        "appSchemaVersion": migrate.APP_SCHEMA_VERSION,
        "compatible": False,
    }
    queue_info: dict[str, Any] = {}
    if owner_dsn:
        try:
            with connect(owner_dsn) as c:
                ctrl = c.execute(
                    "SELECT schema_version, min_compatible_reader, min_compatible_writer,"
                    " restore_incarnation, dispatch_paused, changed_at FROM agent.schema_control WHERE singleton"
                ).fetchone()
                pending = [v for v, _, st in migrate.status(owner_dsn) if st == "pending"]
                compat_ok = True
                compat_reason = "ok"
                try:
                    migrate.check_compatible(c, writer=True)
                except Exception as exc:
                    compat_ok = False
                    compat_reason = str(exc)
                schema_info = {
                    "dbReachable": True,
                    "appSchemaVersion": migrate.APP_SCHEMA_VERSION,
                    "schemaVersion": int(ctrl["schema_version"]) if ctrl else None,
                    "minCompatibleReader": int(ctrl["min_compatible_reader"]) if ctrl else None,
                    "minCompatibleWriter": int(ctrl["min_compatible_writer"]) if ctrl else None,
                    "restoreIncarnation": int(ctrl["restore_incarnation"]) if ctrl else None,
                    "dispatchPaused": bool(ctrl["dispatch_paused"]) if ctrl else None,
                    "pendingMigrations": len(pending),
                    "compatible": compat_ok,
                    "compatibilityReason": compat_reason,
                }
                q_row = c.execute(
                    "SELECT paused, global_active_limit, per_tenant_active_limit FROM queue.queues WHERE name='run'"
                ).fetchone()
                job_counts = c.execute("SELECT status, count(*) AS n FROM queue.jobs GROUP BY status").fetchall()
                queue_info = {
                    "paused": bool(q_row["paused"]) if q_row else None,
                    "globalActiveLimit": int(q_row["global_active_limit"]) if q_row else None,
                    "perTenantActiveLimit": int(q_row["per_tenant_active_limit"]) if q_row else None,
                    "jobsByStatus": {str(r["status"]): int(r["n"]) for r in job_counts},
                }
        except Exception as exc:
            schema_info["error"] = type(exc).__name__

    svc_health = probe_service_health(service_targets)
    providers = _configured_providers(paths, {**eff_env, "AIAGENT_PROFILE": prof})
    mgw_checks = svc_health.get("model_gateway", {}).get("checks", {})
    rt_checks = svc_health.get("runtime", {}).get("checks", {})

    report = {
        "kind": "ops_status",
        "version": APP_VERSION,
        "profile": prof,
        "environmentLabel": environment_label(prof),
        "isProduction": is_prod,
        "attestation": att,
        "schema": schema_info,
        "services": svc_health,
        "dependencies": {
            "database": {
                "ready": bool(schema_info.get("dbReachable") and schema_info.get("compatible")),
                "reason": schema_info.get("error") or schema_info.get("compatibilityReason") or "UNCONFIGURED",
            },
            "providers": {
                **providers,
                "gatewayCheck": mgw_checks.get("providers", "unknown"),
            },
            "resources": {
                "runtimeCheck": rt_checks.get("resources", "unknown"),
                "queue": queue_info,
            },
        },
        "features": evaluate_features(prof, eff_env, paths=paths),
        "authorizesExecution": False,
        "note": "Status projection is secret-free and read-only; it never grants execution or production approval.",
    }
    assert_secret_free_payload(report)
    return report


def upgrade(
    paths: DeployPaths,
    owner_dsn: str,
    *,
    mode: str = "offline",
    dry_run: bool = False,
    migrations_dir: Path | None = None,
    passwords_env_file: Path | None = None,
) -> dict[str, Any]:
    """Forward-only schema upgrade with rolling/offline compatibility checks (DEP-04)."""
    if mode not in ("offline", "rolling"):
        raise OpsError("upgrade mode must be 'offline' or 'rolling'")
    mdir = migrations_dir or migrate.default_dir()
    statuses = migrate.status(owner_dsn, mdir)
    mismatches = [f"{v:04d}_{n}" for v, n, st in statuses if st == "CHECKSUM_MISMATCH"]
    if mismatches:
        raise OpsError(f"upgrade refused: checksum mismatch in applied migrations: {', '.join(mismatches)}")
    pending = [(v, n) for v, n, st in statuses if st == "pending"]

    with connect(owner_dsn) as c:
        has_ctrl = c.execute("SELECT to_regclass('agent.schema_control') AS t").fetchone()["t"] is not None  # type: ignore[index]
        ctrl = (
            c.execute(
                "SELECT schema_version, min_compatible_reader, min_compatible_writer, dispatch_paused"
                " FROM agent.schema_control WHERE singleton"
            ).fetchone()
            if has_ctrl
            else None
        )
        max_applied = c.execute("SELECT coalesce(max(version), 0) AS v FROM aiagent_meta.schema_migrations").fetchone()
        current_ver = int(max_applied["v"]) if max_applied else 0
        if current_ver > len(migrate.discover(mdir)):
            raise OpsError(
                f"upgrade refused: database has version {current_ver} unknown to this application (downgrade forbidden)"
            )
        if mode == "rolling":
            if ctrl is None or current_ver == 0:
                raise OpsError("rolling upgrade requires an already-initialized database; use mode='offline'")
            if int(ctrl["min_compatible_writer"]) > migrate.APP_SCHEMA_VERSION:
                raise OpsError("rolling upgrade refused: running schema is incompatible with this writer")

    if dry_run:
        plan_out = {
            "kind": "ops_upgrade",
            "dryRun": True,
            "mode": mode,
            "currentVersion": current_ver,
            "targetVersion": len(migrate.discover(mdir)),
            "pending": [f"{v:04d}_{n}" for v, n in pending],
            "readyToStartServices": False,
        }
        assert_secret_free_payload(plan_out)
        return plan_out

    try:
        applied = migrate.up(owner_dsn, mdir)
        with connect(owner_dsn) as c:
            migrate.check_compatible(c, writer=True)
        pw_path = passwords_env_file or (paths.secrets_dir / "login_passwords.env")
        logins: list[str] = []
        if pw_path.is_file():
            logins = list(admin.create_logins(owner_dsn, _parse_login_passwords_env(pw_path)).values())
    except Exception as exc:
        raise OpsError(
            f"upgrade failed ({type(exc).__name__}: {exc}); services MUST NOT start. "
            "Inspect failed migration transaction, keep services stopped, and fix before retrying."
        ) from exc

    out = {
        "kind": "ops_upgrade",
        "dryRun": False,
        "mode": mode,
        "applied": applied,
        "schemaVersion": len(migrate.discover(mdir)),
        "loginsUpdated": len(logins),
        "readyToStartServices": True,
    }
    _record_ops_audit(paths, "upgrade", out)
    assert_secret_free_payload(out)
    return out


# ------------------------------------------------------------------ Backup & Quarantined Restore (DEP-05)
_LOGICAL_SCHEMAS = ("agent", "queue", "lg_checkpoint")


def _encode_cell(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__type__": "bytes_b64", "b64": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, datetime):
        return {"__type__": "datetime_iso", "iso": value.isoformat()}
    if isinstance(value, (dict, list)):
        return {"__type__": "json_val", "val": value}
    return str(value)


def _decode_cell(value: Any, data_type: str = "") -> Any:
    if isinstance(value, dict) and "__type__" in value:
        kind = value["__type__"]
        if kind == "bytes_b64":
            return base64.b64decode(value["b64"])
        if kind == "datetime_iso":
            return datetime.fromisoformat(value["iso"])
        if kind == "json_val":
            inner = value["val"]
            if data_type == "ARRAY" and isinstance(inner, list):
                return inner
            return json.dumps(inner, ensure_ascii=False)
    if isinstance(value, list) and data_type == "ARRAY":
        return value
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return value


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _logical_dump_db(owner_dsn: str, out_file: Path) -> dict[str, Any]:
    """Transactionally consistent logical snapshot across agent/queue/lg_checkpoint schemas."""
    tables: dict[str, Any] = {}
    sequences: dict[str, tuple[int, bool]] = {}
    with connect(owner_dsn) as c:
        c.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        try:
            tbl_rows = c.execute(
                "SELECT table_schema, table_name FROM information_schema.tables"
                " WHERE table_schema = ANY(%s) AND table_type = 'BASE TABLE'"
                " ORDER BY table_schema, table_name",
                (list(_LOGICAL_SCHEMAS),),
            ).fetchall()
            for r in tbl_rows:
                schema_name = str(r["table_schema"])
                table_name = str(r["table_name"])
                fq = f"{schema_name}.{table_name}"
                cols_rows = c.execute(
                    "SELECT column_name, data_type FROM information_schema.columns"
                    " WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
                    (schema_name, table_name),
                ).fetchall()
                col_names = [str(cr["column_name"]) for cr in cols_rows]
                col_types = {str(cr["column_name"]): str(cr["data_type"]) for cr in cols_rows}
                rows = c.execute(
                    sql.SQL("SELECT * FROM {}.{}").format(sql.Identifier(schema_name), sql.Identifier(table_name))
                ).fetchall()
                encoded_rows = [[_encode_cell(row[col]) for col in col_names] for row in rows]
                tables[fq] = {"columns": col_names, "types": col_types, "rows": encoded_rows}

            seq_rows = c.execute(
                "SELECT sequence_schema, sequence_name FROM information_schema.sequences"
                " WHERE sequence_schema = ANY(%s) ORDER BY sequence_schema, sequence_name",
                (list(_LOGICAL_SCHEMAS),),
            ).fetchall()
            for sr in seq_rows:
                ss = str(sr["sequence_schema"])
                sn = str(sr["sequence_name"])
                sval = c.execute(
                    sql.SQL("SELECT last_value, is_called FROM {}.{}").format(sql.Identifier(ss), sql.Identifier(sn))
                ).fetchone()
                if sval is not None:
                    sequences[f"{ss}.{sn}"] = (int(sval["last_value"]), bool(sval["is_called"]))
        finally:
            c.execute("ROLLBACK")
    snapshot = {"format": "logical-json-v1", "tables": tables, "sequences": sequences}
    out_file.write_text(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return {"format": "logical-json-v1", "tableCount": len(tables), "sequenceCount": len(sequences)}


def _logical_restore_db(target_dsn: str, dump_file: Path) -> None:
    snapshot = json.loads(dump_file.read_text(encoding="utf-8"))
    if not isinstance(snapshot, dict) or snapshot.get("format") != "logical-json-v1":
        raise OpsError("unsupported logical dump format")
    migrate.up(target_dsn)
    tables: dict[str, Any] = snapshot["tables"]
    sequences: dict[str, Any] = snapshot.get("sequences", {})
    with connect(target_dsn) as c, c.transaction():
        c.execute("SET LOCAL session_replication_role = 'replica'")
        for fq in tables:
            schema_name, table_name = fq.split(".", 1)
            c.execute(
                sql.SQL("TRUNCATE TABLE {}.{} CASCADE").format(sql.Identifier(schema_name), sql.Identifier(table_name))
            )
        for fq, tdata in tables.items():
            schema_name, table_name = fq.split(".", 1)
            cols: list[str] = tdata["columns"]
            col_types: dict[str, str] = tdata.get("types", {})
            rows: list[list[Any]] = tdata["rows"]
            if not rows or not cols:
                continue
            col_idents = sql.SQL(", ").join(sql.Identifier(col) for col in cols)
            placeholders = sql.SQL(", ").join(sql.Placeholder() for _ in cols)
            stmt = sql.SQL("INSERT INTO {}.{} ({}) OVERRIDING SYSTEM VALUE VALUES ({})").format(
                sql.Identifier(schema_name),
                sql.Identifier(table_name),
                col_idents,
                placeholders,
            )
            for row in rows:
                c.execute(stmt, [_decode_cell(v, col_types.get(col, "")) for col, v in zip(cols, row, strict=True)])
        for s_fq, pair in sequences.items():
            ss, sn = s_fq.split(".", 1)
            last_val, is_called = int(pair[0]), bool(pair[1])
            c.execute("SELECT setval(%s, %s, %s)", (f"{ss}.{sn}", last_val, is_called))


def backup(
    paths: DeployPaths,
    owner_dsn: str,
    backup_dir: Path,
    *,
    artifact_dirs: dict[str, Path] | None = None,
    key_ref_files: dict[str, Path] | None = None,
    db_format: str = "auto",
) -> dict[str, Any]:
    """Create a manifest-verified, secret-free backup bundle (DB + encrypted artifacts + key references).

    Backup success is reported separately from restore verification (`restoreVerified=False`).
    """
    if db_format not in ("auto", "pg_custom", "logical"):
        raise OpsError("db_format must be 'auto', 'pg_custom', or 'logical'")
    if backup_dir.exists() and any(backup_dir.iterdir()):
        raise OpsError(f"backup target directory is not empty: {backup_dir}")
    backup_dir.mkdir(parents=True, exist_ok=True)

    with connect(owner_dsn) as c:
        ctrl = c.execute(
            "SELECT schema_version, min_compatible_reader, min_compatible_writer, restore_incarnation"
            " FROM agent.schema_control WHERE singleton"
        ).fetchone()
        if ctrl is None:
            raise OpsError("schema_control missing; cannot back up uninitialized database")
        pg_ver_row = c.execute("SELECT current_setting('server_version') AS v").fetchone()

    use_pg_dump = db_format == "pg_custom" or (db_format == "auto" and shutil.which("pg_dump") is not None)
    if use_pg_dump:
        pg_dump_bin = shutil.which("pg_dump")
        if not pg_dump_bin:
            raise OpsError("pg_dump binary not found")
        dump_name = "db.dump"
        dump_path = backup_dir / dump_name
        res = _run_cmd(
            [pg_dump_bin, "--format=custom", "--no-owner", "--no-privileges", "-f", str(dump_path)],
            env=_pg_env_from_dsn(owner_dsn),
            timeout=600,
        )
        if res.returncode != 0:
            raise OpsError(f"pg_dump failed (rc={res.returncode}): {res.stderr.strip()}")
        actual_format = "pg_custom"
    else:
        dump_name = "db.logical.json"
        dump_path = backup_dir / dump_name
        _logical_dump_db(owner_dsn, dump_path)
        actual_format = "logical-json-v1"

    artifacts_manifest: list[dict[str, Any]] = []
    art_root = backup_dir / "artifacts"
    for label, src_dir in sorted((artifact_dirs or {}).items()):
        if not src_dir.is_dir():
            continue
        for src_file in sorted(p for p in src_dir.rglob("*") if p.is_file()):
            rel = src_file.relative_to(src_dir).as_posix()
            dest = art_root / label / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dest)
            artifacts_manifest.append(
                {
                    "label": label,
                    "relativePath": rel,
                    "bundlePath": f"artifacts/{label}/{rel}",
                    "bytes": dest.stat().st_size,
                    "sha256": _sha256_file(dest),
                }
            )

    key_refs: dict[str, Any] = {}
    forbidden_secrets: list[str] = []
    for kname, kpath in sorted((key_ref_files or {}).items()):
        if kpath.is_file():
            raw_bytes = kpath.read_bytes()
            raw_text = raw_bytes.decode("utf-8", errors="ignore").strip()
            if raw_text:
                forbidden_secrets.append(raw_text)
            key_refs[kname] = {
                "present": True,
                "sha256Prefix": hashlib.sha256(raw_bytes).hexdigest()[:16],
            }
        else:
            key_refs[kname] = {"present": False}

    backup_id = uuid7()
    manifest: dict[str, Any] = {
        "schemaVersion": 1,
        "backupId": backup_id,
        "createdAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "dbVersion": str(pg_ver_row["v"]) if pg_ver_row else "unknown",
        "appSchemaVersion": int(ctrl["schema_version"]),
        "minCompatibleReader": int(ctrl["min_compatible_reader"]),
        "minCompatibleWriter": int(ctrl["min_compatible_writer"]),
        "restoreIncarnation": int(ctrl["restore_incarnation"]),
        "dbDumpFile": dump_name,
        "dbDumpFormat": actual_format,
        "dbDumpSha256": _sha256_file(dump_path),
        "artifacts": artifacts_manifest,
        "keyRefs": key_refs,
        "containsPlaintextSecrets": False,
        "state": "SEALED",
        "restoreVerified": False,
    }
    assert_secret_free_payload(manifest, forbidden_values=tuple(forbidden_secrets))

    manifest_path = backup_dir / "manifest.json"
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    manifest_path.write_bytes(manifest_bytes)
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    (backup_dir / "manifest.sha256").write_text(f"{manifest_sha}  manifest.json\n", encoding="utf-8")

    summary = {
        "kind": "ops_backup",
        "backupId": backup_id,
        "backupSucceeded": True,
        "restoreVerified": False,
        "backupDir": str(backup_dir),
        "manifestPath": str(manifest_path),
        "manifestSha256": manifest_sha,
        "dbDumpFormat": actual_format,
        "dbDumpSha256": manifest["dbDumpSha256"],
        "appSchemaVersion": manifest["appSchemaVersion"],
        "restoreIncarnation": manifest["restoreIncarnation"],
        "artifactCount": len(artifacts_manifest),
    }
    _record_ops_audit(paths, "backup", summary)
    return summary


def restore(
    paths: DeployPaths,
    backup_dir: Path,
    *,
    target_dsn: str,
    artifact_restore_dir: Path | None = None,
    ack_isolated_target: bool = False,
) -> dict[str, Any]:
    """Verify manifest integrity, restore into an isolated target DB, and force post-restore quarantine (DEP-05)."""
    if not ack_isolated_target:
        raise OpsError("restore refused: requires explicit isolated target confirmation (--ack-isolated-target)")

    manifest_path = backup_dir / "manifest.json"
    manifest_sha_path = backup_dir / "manifest.sha256"
    if not manifest_path.is_file() or not manifest_sha_path.is_file():
        raise OpsError("restore refused: manifest.json or manifest.sha256 missing")

    expected_manifest_sha = manifest_sha_path.read_text(encoding="utf-8").strip().split()[0]
    actual_manifest_sha = _sha256_file(manifest_path)
    if not hmac.compare_digest(expected_manifest_sha, actual_manifest_sha):
        raise OpsError("restore refused: manifest.sha256 mismatch (tampered or corrupted backup)")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("containsPlaintextSecrets") is not False:
        raise OpsError("restore refused: unexpected manifest plaintext secret flag")

    dump_path = backup_dir / str(manifest["dbDumpFile"])
    if not dump_path.is_file():
        raise OpsError(f"restore refused: missing DB dump file {dump_path.name}")
    if not hmac.compare_digest(_sha256_file(dump_path), str(manifest["dbDumpSha256"])):
        raise OpsError("restore refused: DB dump checksum mismatch")

    for item in manifest.get("artifacts", []):
        art_file = backup_dir / str(item["bundlePath"])
        if not art_file.is_file():
            raise OpsError(f"restore refused: missing artifact {item['bundlePath']}")
        if not hmac.compare_digest(_sha256_file(art_file), str(item["sha256"])):
            raise OpsError(f"restore refused: artifact checksum mismatch for {item['bundlePath']}")

    # Refuse restoring directly over a live non-empty database unless it is empty/freshly created.
    with connect(target_dsn) as c:
        has_agent = c.execute("SELECT to_regclass('agent.tenants') AS t").fetchone()["t"] is not None  # type: ignore[index]
        if has_agent:
            raise OpsError("restore refused: target database already contains schema; restore into a fresh isolated DB")

    if artifact_restore_dir is not None:
        if artifact_restore_dir.exists() and any(artifact_restore_dir.iterdir()):
            raise OpsError(f"restore refused: artifact target directory is not empty: {artifact_restore_dir}")
        artifact_restore_dir.mkdir(parents=True, exist_ok=True)
        for item in manifest.get("artifacts", []):
            src = backup_dir / str(item["bundlePath"])
            dest = artifact_restore_dir / str(item["label"]) / str(item["relativePath"])
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            if not hmac.compare_digest(_sha256_file(dest), str(item["sha256"])):
                raise OpsError(f"restore verification failed on restored artifact {item['relativePath']}")

    fmt = manifest.get("dbDumpFormat")
    if fmt == "pg_custom":
        pg_restore_bin = shutil.which("pg_restore")
        if not pg_restore_bin:
            raise OpsError("pg_restore binary not found for pg_custom dump")
        pg_env = _pg_env_from_dsn(target_dsn)
        res = _run_cmd(
            [
                pg_restore_bin,
                "--clean",
                "--if-exists",
                "--no-owner",
                "--no-privileges",
                "-d",
                pg_env["PGDATABASE"],
                str(dump_path),
            ],
            env=pg_env,
            timeout=600,
        )
        if res.returncode != 0:
            raise OpsError(f"pg_restore failed (rc={res.returncode}): {res.stderr.strip()}")
    elif fmt == "logical-json-v1":
        _logical_restore_db(target_dsn, dump_path)
    else:
        raise OpsError(f"unsupported backup dump format: {fmt!r}")

    quarantine = admin.quarantine_after_restore(target_dsn)
    with connect(target_dsn) as c:
        migrate.check_compatible(c, writer=True)
        unknown_effects = c.execute(
            "SELECT count(*) AS n FROM agent.side_effect_records WHERE outcome_code = 'UNKNOWN'"
        ).fetchone()
        unknown_cnt = int(unknown_effects["n"]) if unknown_effects else 0

    report = {
        "kind": "ops_restore",
        "backupId": manifest["backupId"],
        "restoreSucceeded": True,
        "quarantined": True,
        "dispatchPaused": True,
        "incarnation": quarantine["incarnation"],
        "quarantineDetails": quarantine,
        "unknownEffectsCount": unknown_cnt,
        "targetDatabase": redact_dsn(target_dsn),
        "nextStep": (
            "Reconcile UNKNOWN side effects and run `aiagent-admin memory-reconcile` before `aiagent-admin adopt-runs`."
        ),
    }
    _record_ops_audit(paths, "restore", report)
    assert_secret_free_payload(report)
    return report


def _default_repo_root() -> Path:
    here = Path(__file__).resolve()
    for p in here.parents:
        if (p / "deploy" / "compose" / "compose.yaml").is_file():
            return p
    return Path.cwd()


def _resolve_dsn(dsn_file: Path | None, *, required: bool = False) -> str | None:
    if dsn_file is not None:
        try:
            val = dsn_file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise OpsError(f"cannot read DSN file: {dsn_file}") from exc
        if not val:
            raise OpsError(f"DSN file is empty: {dsn_file}")
        return val
    try:
        sec = config.secret("AIAGENT_MIGRATE_DSN", required=required)
    except config.ConfigError as exc:
        raise OpsError(str(exc)) from exc
    return sec.reveal() if sec is not None else None


def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo-root", type=Path, default=argparse.SUPPRESS)
    common.add_argument("--secrets-dir", type=Path, default=argparse.SUPPRESS)
    common.add_argument("--isolation-file", type=Path, default=argparse.SUPPRESS)
    common.add_argument("--dsn-file", type=Path, default=argparse.SUPPRESS)
    common.add_argument("--profile", default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)

    ap = argparse.ArgumentParser(prog="aiagent-ops")
    ap.add_argument("--repo-root", type=Path, default=None)
    ap.add_argument("--secrets-dir", type=Path, default=None)
    ap.add_argument("--isolation-file", type=Path, default=None)
    ap.add_argument("--dsn-file", type=Path, default=None)
    ap.add_argument("--profile", default=None)
    ap.add_argument("--json", action="store_true", dest="as_json")

    sub = ap.add_subparsers(dest="cmd", required=True)

    p_doc = sub.add_parser("doctor", parents=[common])
    p_doc.add_argument("--min-disk-gb", type=float, default=2.0)

    sub.add_parser("plan", parents=[common])

    p_inst = sub.add_parser("install", parents=[common])
    p_inst.add_argument("--yes", action="store_true", help="Explicitly acknowledge host/DB changes")
    p_inst.add_argument("--build-web", action="store_true")
    p_inst.add_argument("--build-images", action="store_true")
    p_inst.add_argument("--setup-token-ttl", type=int, default=DEFAULT_SETUP_TOKEN_TTL_SECONDS)
    p_inst.add_argument("--token-out", type=Path, default=None)

    p_boot = sub.add_parser("bootstrap", parents=[common])
    p_boot.add_argument("--mode", choices=list(VALID_DEPLOYMENT_MODES), default="docker")
    p_boot.add_argument("--resource-profile", choices=list(VALID_RESOURCE_PROFILES), default="standard-4g")
    p_boot.add_argument("--project", default=None)
    p_boot.add_argument("--docker-context", default=None)
    p_boot.add_argument("--image-prefix", default="aiagent")
    p_boot.add_argument("--tag", default="dev")
    p_boot.add_argument("--port", type=int, default=8080)
    p_boot.add_argument("--build-local", action="store_true")
    p_boot.add_argument("--dry-run", action="store_true")
    p_boot.add_argument("--no-start", action="store_true")

    p_start = sub.add_parser("start", parents=[common])
    p_start.add_argument("--project", default=None)
    p_start.add_argument("--no-wait", action="store_true")

    p_stop = sub.add_parser("stop", parents=[common])
    p_stop.add_argument("--project", default=None)
    p_stop.add_argument("--drain-seconds", type=int, default=DEFAULT_DRAIN_SECONDS)

    sub.add_parser("status", parents=[common])

    p_upg = sub.add_parser("upgrade", parents=[common])
    p_upg.add_argument("--mode", choices=["offline", "rolling"], default="offline")
    p_upg.add_argument("--dry-run", action="store_true")

    p_bak = sub.add_parser("backup", parents=[common])
    p_bak.add_argument("--out-dir", type=Path, required=True)
    p_bak.add_argument("--db-format", choices=["auto", "pg_custom", "logical"], default="auto")
    p_bak.add_argument("--artifact-dir", action="append", default=[], metavar="LABEL=PATH")

    p_res = sub.add_parser("restore", parents=[common])
    p_res.add_argument("--backup-dir", type=Path, required=True)
    p_res.add_argument("--target-dsn-file", type=Path, default=None)
    p_res.add_argument("--artifact-restore-dir", type=Path, default=None)
    p_res.add_argument("--ack-isolated-target", action="store_true")

    sub.add_parser("quarantine-restore", parents=[common])
    sub.add_parser("adopt-runs", parents=[common])

    p_pdoc = sub.add_parser("platform-doctor", parents=[common])
    p_pdoc.add_argument("--port", type=int, default=None)
    p_pdoc.add_argument("--min-disk-gb", type=float, default=4.0)

    p_att = sub.add_parser("docker-attest", parents=[common])
    p_att.add_argument("--project", default=None)
    p_att.add_argument("--phase", choices=list(docker_attestation.VALID_ATTESTATION_PHASES), default="full-runtime")
    p_att.add_argument("--ttl-seconds", type=int, default=docker_attestation.DEFAULT_ATTESTATION_TTL_SECONDS)
    p_att.add_argument("--out", type=Path, default=None)
    p_att.add_argument("--dry-run", action="store_true")

    p_rst = sub.add_parser("restart", parents=[common])
    p_rst.add_argument("--project", default=None)
    p_rst.add_argument("--dry-run", action="store_true")

    p_logs = sub.add_parser("logs", parents=[common])
    p_logs.add_argument("--project", default=None)
    p_logs.add_argument("--service", default=None)
    p_logs.add_argument("--tail", type=int, default=100)

    p_upd = sub.add_parser("update", parents=[common])
    p_upd.add_argument("--mode", choices=["offline", "rolling"], default="offline")
    p_upd.add_argument("--dry-run", action="store_true")

    p_rep = sub.add_parser("repair", parents=[common])
    p_rep.add_argument("--dry-run", action="store_true")

    p_uni = sub.add_parser("uninstall", parents=[common])
    p_uni.add_argument("--project", default=None)
    p_uni.add_argument("--confirm", action="store_true")
    p_uni.add_argument("--purge-data", action="store_true")
    p_uni.add_argument("--dry-run", action="store_true")

    args = ap.parse_args(argv)
    root = args.repo_root or _default_repo_root()
    paths = DeployPaths.from_repo(
        root,
        secrets_dir=args.secrets_dir,
        isolation_file=args.isolation_file,
    )
    try:
        saved_state = load_deployment_state(paths.effective_deploy_state_file)
        if args.profile is not None:
            prof = resolve_profile(args.profile)
        elif saved_state is not None:
            prof = resolve_profile(saved_state.profile)
        else:
            prof = resolve_profile(None)

        eff_project = getattr(args, "project", None) or (
            saved_state.composeProject if saved_state is not None else "aiagent"
        )
        dsn = _resolve_dsn(args.dsn_file, required=False)
        out: dict[str, Any]
        exit_code = 0

        if args.cmd == "bootstrap":
            boot_prof = (
                resolve_profile(args.profile)
                if args.profile is not None
                else (saved_state.profile if saved_state else "production")
            )
            out = cold_bootstrap(
                paths,
                deployment_mode=args.mode,
                resource_profile=args.resource_profile,
                profile=boot_prof,
                project=args.project or (saved_state.composeProject if saved_state else "aiagent"),
                docker_context=args.docker_context or (saved_state.dockerContext if saved_state else "default"),
                image_prefix=args.image_prefix,
                image_tag=args.tag,
                port=args.port,
                build_local=bool(args.build_local),
                dry_run=bool(args.dry_run),
                no_start=bool(args.no_start),
            )
        elif args.cmd == "doctor":
            out = doctor(paths, profile=prof, owner_dsn=dsn, min_disk_bytes=int(args.min_disk_gb * (1024**3)))
            if saved_state is not None:
                out["deploymentState"] = saved_state.to_dict()
            if not out["ok"]:
                exit_code = 2
        elif args.cmd == "plan":
            out = plan(paths, profile=prof, owner_dsn=dsn)
            if saved_state is not None:
                out["deploymentState"] = saved_state.to_dict()
        elif args.cmd == "install":
            ack = bool(args.yes)
            if not ack and sys.stdin.isatty():
                reply = input(f"Proceed with install for profile '{prof}'? [yes/NO]: ").strip().lower()
                ack = reply == "yes"
            out = install(
                paths,
                profile=prof,
                ack=ack,
                owner_dsn=dsn,
                build_web=bool(args.build_web),
                build_images=bool(args.build_images),
                setup_token_ttl_seconds=args.setup_token_ttl,
                token_out_file=args.token_out,
            )
        elif args.cmd == "start":
            out = start_services(
                paths,
                profile=prof,
                project=eff_project,
                owner_dsn=dsn,
                wait=not args.no_wait,
                state=saved_state,
            )
        elif args.cmd == "stop":
            out = stop_services(
                paths,
                profile=prof,
                project=eff_project,
                drain_seconds=args.drain_seconds,
                state=saved_state,
            )
        elif args.cmd == "status":
            out = status(paths, profile=prof, owner_dsn=dsn)
            if saved_state is not None:
                out["deploymentState"] = saved_state.to_dict()
        elif args.cmd == "upgrade":
            req_dsn = dsn or _resolve_dsn(args.dsn_file, required=True)
            assert req_dsn is not None
            out = upgrade(paths, req_dsn, mode=args.mode, dry_run=bool(args.dry_run))
        elif args.cmd == "backup":
            req_dsn = dsn or _resolve_dsn(args.dsn_file, required=True)
            assert req_dsn is not None
            art_map: dict[str, Path] = {}
            for spec in args.artifact_dir:
                if "=" not in spec:
                    raise OpsError(f"invalid --artifact-dir {spec!r}; expected LABEL=PATH")
                lbl, pstr = spec.split("=", 1)
                art_map[lbl.strip()] = Path(pstr.strip())
            out = backup(paths, req_dsn, args.out_dir, artifact_dirs=art_map, db_format=args.db_format)
            if saved_state is not None:
                out["deploymentIdentity"] = saved_state.deploymentIdentity
        elif args.cmd == "restore":
            target_dsn = _resolve_dsn(args.target_dsn_file or args.dsn_file, required=True)
            assert target_dsn is not None
            out = restore(
                paths,
                args.backup_dir,
                target_dsn=target_dsn,
                artifact_restore_dir=args.artifact_restore_dir,
                ack_isolated_target=bool(args.ack_isolated_target),
            )
        elif args.cmd == "quarantine-restore":
            req_dsn = dsn or _resolve_dsn(args.dsn_file, required=True)
            assert req_dsn is not None
            out = {"kind": "ops_quarantine_restore", **admin.quarantine_after_restore(req_dsn)}
        elif args.cmd == "adopt-runs":
            req_dsn = dsn or _resolve_dsn(args.dsn_file, required=True)
            assert req_dsn is not None
            adopted = admin.adopt_runs_after_restore(req_dsn)
            out = {"kind": "ops_adopt_runs", "adoptedRuns": adopted, "dispatchPaused": False}
        elif args.cmd == "platform-doctor":
            eff_port = args.port if args.port is not None else (saved_state.port if saved_state else 8080)
            out = platform_doctor.run_platform_doctor(
                secrets_dir=paths.secrets_dir,
                port=eff_port,
                min_disk_gib=args.min_disk_gb,
            )
            if out["overallStatus"] in ("UNSUPPORTED", "BLOCKED_BY_ENVIRONMENT"):
                exit_code = 2
        elif args.cmd == "docker-attest":
            if args.dry_run:
                out = {
                    "kind": "ops_docker_attest",
                    "dryRun": True,
                    "phase": args.phase,
                    "project": eff_project,
                    "composeFiles": [str(p) for p in _compose_files_for(paths, prof, state=saved_state)],
                    "targetPath": str(args.out or paths.isolation_file),
                }
            else:
                out = run_docker_attest(
                    paths,
                    project=eff_project,
                    compose_files=_compose_files_for(paths, prof, state=saved_state),
                    target=args.out or paths.isolation_file,
                    phase=args.phase,
                    state=saved_state,
                    ttl_seconds=args.ttl_seconds,
                )
                if not out.get("ok"):
                    exit_code = 2
        elif args.cmd == "restart":
            if args.dry_run:
                out = {
                    "kind": "ops_restart",
                    "dryRun": True,
                    "profile": prof,
                    "project": eff_project,
                    "resourceProfile": saved_state.resourceProfile if saved_state else None,
                    "composeFiles": [str(p) for p in _compose_files_for(paths, prof, state=saved_state)],
                }
            else:
                stop_services(
                    paths, profile=prof, project=eff_project, drain_seconds=DEFAULT_DRAIN_SECONDS, state=saved_state
                )
                out = start_services(
                    paths, profile=prof, project=eff_project, owner_dsn=dsn, wait=True, state=saved_state
                )
        elif args.cmd == "logs":
            cmd = _compose_cmd(paths, prof, eff_project, "logs", f"--tail={args.tail}", state=saved_state)
            if args.service:
                cmd.append(args.service)
            res = _run_cmd(cmd, env=_compose_env_for(paths, prof, state=saved_state), timeout=30)
            redacted = _SENSITIVE_DSN_RE.sub("postgresql://<redacted>@", res.stdout[-8000:])
            for marker in _SECRET_SUBSTRINGS:
                redacted = redacted.replace(marker, "<redacted>")
            out = {"kind": "ops_logs", "returncode": res.returncode, "project": eff_project, "output": redacted}
            if res.returncode != 0:
                exit_code = 2
        elif args.cmd == "update":
            req_dsn = dsn or _resolve_dsn(args.dsn_file, required=True)
            assert req_dsn is not None
            out = upgrade(paths, req_dsn, mode=args.mode, dry_run=bool(args.dry_run))
            if saved_state is not None:
                out["deploymentState"] = saved_state.to_dict()
        elif args.cmd == "repair":
            pdoc = platform_doctor.run_platform_doctor(
                secrets_dir=paths.secrets_dir,
                port=saved_state.port if saved_state else 8080,
            )
            out = {
                "kind": "ops_repair",
                "dryRun": bool(args.dry_run),
                "platformStatus": pdoc["overallStatus"],
                "deploymentState": saved_state.to_dict() if saved_state else None,
                "remediations": [c["remediation"] for c in pdoc["checks"] if c.get("remediation")],
            }
        else:  # uninstall
            if not args.confirm and not args.dry_run:
                raise OpsError("uninstall requires --confirm (or --dry-run) to protect existing data")
            out = {
                "kind": "ops_uninstall",
                "dryRun": bool(args.dry_run),
                "profile": prof,
                "project": eff_project,
                "composeFiles": [str(p) for p in _compose_files_for(paths, prof, state=saved_state)],
                "purgeData": bool(args.purge_data),
                "dataProtected": not bool(args.purge_data),
            }
            if not args.dry_run:
                down_args = ["down", "-v"] if args.purge_data else ["down"]
                cmd = _compose_cmd(paths, prof, eff_project, *down_args, state=saved_state)
                res = _run_cmd(cmd, env=_compose_env_for(paths, prof, state=saved_state), timeout=60)
                out["returncode"] = res.returncode
                if res.returncode != 0:
                    exit_code = 2

        # Print one-time setup token separately to stdout without persisting to audit log.
        one_time = out.pop("_oneTimeSetupToken", None)
        if args.as_json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        if one_time:
            print(f"ONE-TIME SETUP TOKEN (shown once, short-lived): {one_time}")
        return exit_code
    except OpsError as exc:
        print(f"ops error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
