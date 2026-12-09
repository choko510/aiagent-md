"""Environment-based configuration with file-mounted secrets and production fail-closed checks.

Secrets are read from `<NAME>_FILE` (Docker/systemd credentials) in production. Inline secret env vars are accepted
only in the development profile. Secret values are wrapped in `Secret` so they never appear in repr/logs.

Deployment modes (ADR-043):
- `docker` (default): Docker-first standard production deployment with real-environment Docker isolation attestation.
- `kvm` (legacy): Legacy two-VM KVM/QEMU isolation profile (ADR-018), retained for migration compatibility.

Attestation key separation & runtime admission (R1-05, R2-01, R2-03, R2-08):
- Runtime services verify attestations using `AIAGENT_ATTESTATION_VERIFY_KEY_FILE` (read-only Ed25519 public key or
  HMAC verification key), falling back to `AIAGENT_ATTESTATION_HMAC_KEY_FILE`.
- Operator tooling signs attestations using `AIAGENT_ATTESTATION_SIGNING_KEY_FILE` (or `AIAGENT_ATTESTATION_HMAC_KEY_FILE`).
- Supports atomic directory mounts (`AIAGENT_ATTESTATION_DIR/isolation.json`) alongside legacy
  `AIAGENT_ISOLATION_ATTESTATION_FILE` so host-side `os.replace()` is immediately visible inside containers.
- Untrusted Sandbox/Browser/Task admission requires `FULL_RUNTIME_VERIFIED` (never `BOOTSTRAP_PROBE`,
  `CONTROL_INITIALIZATION`, `REVOKED`, or `EXPIRED`).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from . import docker_attestation


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Secret:
    _value: str = field(repr=False)

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(***)"

    __str__ = __repr__


PROFILES = ("production", "development", "test")
DEPLOYMENT_MODES = ("docker", "kvm")


def profile(env: Mapping[str, str] | None = None) -> str:
    e = env if env is not None else os.environ
    p = e.get("AIAGENT_PROFILE", "production")
    if p not in PROFILES:
        raise ConfigError(f"unknown AIAGENT_PROFILE {p!r}")
    return p


def deployment_mode(env: Mapping[str, str] | None = None) -> str:
    e = env if env is not None else os.environ
    m = e.get("AIAGENT_DEPLOYMENT_MODE", "docker").strip().lower() or "docker"
    if m not in DEPLOYMENT_MODES:
        raise ConfigError(f"unknown AIAGENT_DEPLOYMENT_MODE {m!r}; expected one of {DEPLOYMENT_MODES}")
    return m


def require_secret(name: str) -> str:
    s = secret(name)
    assert s is not None
    return s.reveal()


def env(name: str, default: str | None = None) -> str:
    v = os.environ.get(name, default)
    if v is None:
        raise ConfigError(f"missing required setting {name}")
    return v


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    if not raw.isascii() or not raw.lstrip("-").isdigit():
        raise ConfigError(f"{name} must be an integer")
    return int(raw)


def secret(name: str, *, required: bool = True) -> Secret | None:
    """Read a secret: `<name>_FILE` first; inline `<name>` only outside production."""
    path = os.environ.get(f"{name}_FILE")
    if path:
        p = Path(path)
        try:
            value = p.read_text(encoding="utf-8").strip()
        except OSError as e:
            raise ConfigError(f"cannot read secret file for {name}") from e
        if not value:
            raise ConfigError(f"secret file for {name} is empty")
        return Secret(value)
    inline = os.environ.get(name)
    if inline:
        if profile() == "production":
            raise ConfigError(f"{name} must be provided via {name}_FILE in production")
        return Secret(inline)
    if required:
        raise ConfigError(f"missing secret {name} (set {name}_FILE)")
    return None


def require_production_safety(component: str, checks: dict[str, bool]) -> None:
    """Fail closed at start-up when a production safety feature is missing.

    `checks` maps a human readable requirement to whether it is satisfied. In development/test the missing items
    are only reported by the caller; this function raises only in production.
    """
    missing = [k for k, ok in checks.items() if not ok]
    if missing and profile() == "production":
        raise ConfigError(f"{component}: production safety requirements not met: {', '.join(missing)}")


def resolve_attestation_file_path(env: Mapping[str, str] | None = None) -> str:
    """Resolve the active isolation attestation file path.

    Prefers `<AIAGENT_ATTESTATION_DIR>/isolation.json` when present (atomic directory mount so
    host-side `os.replace()` is immediately visible inside running containers), falling back to
    `AIAGENT_ISOLATION_ATTESTATION_FILE` and `/etc/aiagent/isolation.json`.
    """
    e = env if env is not None else os.environ
    att_dir = e.get("AIAGENT_ATTESTATION_DIR", "").strip()
    if att_dir:
        candidate = Path(att_dir) / "isolation.json"
        if candidate.is_file():
            return str(candidate)
    explicit = e.get("AIAGENT_ISOLATION_ATTESTATION_FILE", "").strip()
    if explicit:
        p = Path(explicit)
        if p.is_dir():
            return str(p / "isolation.json")
        return explicit
    if att_dir:
        return str(Path(att_dir) / "isolation.json")
    default_dir_file = Path("/run/aiagent/attestation/isolation.json")
    if default_dir_file.is_file():
        return str(default_dir_file)
    return "/etc/aiagent/isolation.json"


def isolation_attestation(env: Mapping[str, str] | None = None) -> dict[str, object]:
    """Read the live verified isolation attestation file from disk (never cached)."""
    import json

    path = resolve_attestation_file_path(env)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


REQUIRED_ATTESTATION = (
    "trusted_control_vm",
    "untrusted_execution_vm_separate_kernel",
    "egress_only_via_sentinel",
    "no_docker_socket",
)

REQUIRED_DOCKER_ATTESTATION = docker_attestation.REQUIRED_DOCKER_ATTESTATION


def _is_valid_legacy_kvm_attestation(att: dict[str, object]) -> bool:
    if not att or not all(att.get(k) is True for k in REQUIRED_ATTESTATION):
        return False
    exp_raw = att.get("expiresAt") if "expiresAt" in att else att.get("expires_at")
    if exp_raw is not None:
        if not isinstance(exp_raw, str) or not exp_raw.strip():
            return False
        try:
            exp_dt = datetime.fromisoformat(exp_raw.strip().replace("Z", "+00:00"))
        except ValueError:
            return False
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=UTC)
        if exp_dt <= datetime.now(UTC):
            return False
    return True


def verify_isolation_attestation(
    env: Mapping[str, str] | None = None,
    *,
    require_signature: bool = True,
    expected_phase: str | None = None,
    require_full_runtime: bool = False,
    now: datetime | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Verify the isolation attestation file against mode, signature, expiry, phase, revocation, and bindings."""
    e = env if env is not None else os.environ
    att = isolation_attestation(e)
    if not att:
        return False, ("attestation_missing",)
    explicit_mode = e.get("AIAGENT_DEPLOYMENT_MODE", "").strip().lower()
    mode = deployment_mode(e)
    att_mode = str(att.get("mode") or "").strip().lower()
    if mode == "kvm" or (
        not explicit_mode and (att_mode == "kvm" or (not att_mode and any(k in att for k in REQUIRED_ATTESTATION)))
    ):
        missing = [k for k in REQUIRED_ATTESTATION if att.get(k) is not True]
        if missing:
            return False, tuple(missing)
        if not _is_valid_legacy_kvm_attestation(att):
            return False, ("attestation_expired",)
        return True, ()

    verify_key = docker_attestation.load_attestation_verify_key(e)
    expected_identity = e.get("AIAGENT_DEPLOYMENT_IDENTITY", "").strip() or None
    expected_project = e.get("AIAGENT_COMPOSE_PROJECT", "").strip() or None
    expected_compose_sha = e.get("AIAGENT_EFFECTIVE_COMPOSE_SHA256", "").strip() or None
    ok, failures = docker_attestation.validate_docker_attestation(
        att,
        now=now,
        hmac_key=verify_key,
        require_signature=require_signature,
        expected_deployment_identity=expected_identity,
        expected_compose_project=expected_project,
        expected_effective_compose_sha256=expected_compose_sha,
        expected_phase=expected_phase,
    )
    if ok and require_full_runtime:
        raw_phase = att.get("attestationPhase")
        canonical = (
            docker_attestation.normalize_attestation_phase(str(raw_phase))
            if raw_phase is not None
            else docker_attestation.AttestationPhase.FULL_RUNTIME_VERIFIED
        )
        if canonical != docker_attestation.AttestationPhase.FULL_RUNTIME_VERIFIED:
            return False, ("attestation_phase_insufficient_for_untrusted",)
    return ok, failures


@dataclass(frozen=True)
class UntrustedAdmissionDecision:
    """Structured runtime admission audit record (contains zero secret material)."""

    allowed: bool
    service_name: str
    profile: str
    deployment_mode: str
    attestation_phase: str | None = None
    canonical_phase: str | None = None
    failure_reason: str | None = None
    failures: tuple[str, ...] = field(default_factory=tuple)
    revoked_reason: str | None = None
    deployment_identity: str | None = None
    checked_at: str = ""

    def to_audit_record(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "serviceName": self.service_name,
            "profile": self.profile,
            "deploymentMode": self.deployment_mode,
            "attestationPhase": self.attestation_phase,
            "canonicalPhase": self.canonical_phase,
            "failureReason": self.failure_reason,
            "failures": list(self.failures),
            "revokedReason": self.revoked_reason,
            "deploymentIdentity": self.deployment_identity,
            "checkedAt": self.checked_at,
        }


def check_untrusted_admission_allowed(
    service_name: str,
    *,
    env: Mapping[str, str] | None = None,
    require_full_runtime: bool = True,
    now: datetime | None = None,
) -> UntrustedAdmissionDecision:
    """Check whether live attestation permits untrusted Sandbox/Browser/Task admission (R2-01, R2-03).

    - In `production` + `docker`:
      - Fails closed immediately on missing, unsigned, tampered, expired, drifted, or `REVOKED` attestation.
      - When `require_full_runtime=True` (default for untrusted Sandbox/Browser/Task admission), requires
        `FULL_RUNTIME_VERIFIED`; rejects `BOOTSTRAP_PROBE` and `CONTROL_INITIALIZATION`.
      - When `require_full_runtime=False` (bootstrap/control initialization only), permits `BOOTSTRAP_PROBE`
        and `CONTROL_INITIALIZATION` while still rejecting `REVOKED`, `EXPIRED`, invalid signature, or drift.
    - Emits a structured `UntrustedAdmissionDecision` audit record with zero secret material.
    """
    e = env if env is not None else os.environ
    eff_profile = profile(e)
    eff_mode = deployment_mode(e)
    now_dt = now or datetime.now(UTC)
    checked_at = now_dt.isoformat().replace("+00:00", "Z")

    att = isolation_attestation(e)
    raw_phase = str(att.get("attestationPhase")) if isinstance(att.get("attestationPhase"), str) else None
    canonical = docker_attestation.normalize_attestation_phase(raw_phase) if raw_phase is not None else None
    deploy_id = (
        str(att.get("deploymentIdentity"))
        if isinstance(att.get("deploymentIdentity"), str) and att.get("deploymentIdentity")
        else None
    )
    revoked_reason = (
        str(att.get("revokedReason"))
        if isinstance(att.get("revokedReason"), str) and att.get("revokedReason")
        else None
    )

    if eff_profile != "production":
        return UntrustedAdmissionDecision(
            allowed=True,
            service_name=service_name,
            profile=eff_profile,
            deployment_mode=eff_mode,
            attestation_phase=raw_phase,
            canonical_phase=canonical.value if canonical else None,
            deployment_identity=deploy_id,
            checked_at=checked_at,
        )

    ok, failures = verify_isolation_attestation(
        e,
        require_signature=True,
        require_full_runtime=require_full_runtime,
        now=now_dt,
    )
    if ok:
        return UntrustedAdmissionDecision(
            allowed=True,
            service_name=service_name,
            profile=eff_profile,
            deployment_mode=eff_mode,
            attestation_phase=raw_phase,
            canonical_phase=canonical.value if canonical else None,
            deployment_identity=deploy_id,
            checked_at=checked_at,
        )

    failure_reason = (
        revoked_reason
        if (canonical == docker_attestation.AttestationPhase.REVOKED and revoked_reason)
        else docker_attestation.classify_attestation_failures(failures).value
    )
    return UntrustedAdmissionDecision(
        allowed=False,
        service_name=service_name,
        profile=eff_profile,
        deployment_mode=eff_mode,
        attestation_phase=raw_phase,
        canonical_phase=canonical.value if canonical else None,
        failure_reason=failure_reason,
        failures=failures,
        revoked_reason=revoked_reason,
        deployment_identity=deploy_id,
        checked_at=checked_at,
    )


def require_isolation(component: str, *, require_full_runtime: bool = False) -> None:
    att = isolation_attestation()
    explicit_mode = os.environ.get("AIAGENT_DEPLOYMENT_MODE", "").strip().lower()
    mode = deployment_mode()
    att_mode = str(att.get("mode") or "").strip().lower()
    # Strict mode binding (P0-2): when AIAGENT_DEPLOYMENT_MODE=docker is explicitly set,
    # NEVER downgrade to legacy KVM attestation.
    if mode == "kvm" or (
        not explicit_mode and (att_mode == "kvm" or (not att_mode and any(k in att for k in REQUIRED_ATTESTATION)))
    ):
        require_production_safety(
            component, {f"isolation attestation: {k}": att.get(k) is True for k in REQUIRED_ATTESTATION}
        )
        if profile() == "production" and not _is_valid_legacy_kvm_attestation(att):
            raise ConfigError(f"{component}: production safety requirements not met: isolation attestation expired")
        return

    ok, failures = verify_isolation_attestation(
        os.environ,
        require_signature=(profile() == "production"),
        require_full_runtime=require_full_runtime,
    )
    checks = {f"docker isolation attestation: {k}": (k not in failures) for k in REQUIRED_DOCKER_ATTESTATION}
    for f in failures:
        if f not in REQUIRED_DOCKER_ATTESTATION:
            checks[f"docker isolation attestation: {f}"] = False
    if not ok:
        require_production_safety(component, checks)


_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _is_valid_http_endpoint(raw: str) -> bool:
    from urllib.parse import urlparse

    val = raw.strip()
    if not val:
        return False
    # Support canonical Compose RPC endpoint formats: tcp:host:port and unix:/path/to.sock (P1-02)
    if val.startswith("tcp:") and not val.startswith("tcp://"):
        body = val[4:]
        if ":" not in body:
            return False
        host, port_s = body.rsplit(":", 1)
        return bool(host.strip()) and port_s.isdigit() and 1 <= int(port_s) <= 65535
    if val.startswith("unix:"):
        return val[5:].startswith("/") and len(val[5:]) > 1
    parsed = urlparse(val)
    return parsed.scheme in ("http", "https", "tcp") and bool(parsed.netloc)


def _decode_key_bytes(raw: str) -> bytes | None:
    import base64

    val = raw.strip()
    if not val:
        return None
    if ":" in val and not val.endswith("="):
        # Support "key_id:key_material" format
        val = val.split(":", 1)[1].strip()
    # Try hex first (64 hex chars = 32 bytes)
    if len(val) >= 64 and all(ch in "0123456789abcdefABCDEF" for ch in val):
        try:
            return bytes.fromhex(val)
        except ValueError:
            pass
    # Try standard / urlsafe base64
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            padded = val + ("=" * (-len(val) % 4))
            decoded = decoder(padded.encode("ascii"))
            if len(decoded) >= 32:
                return decoded
        except (ValueError, UnicodeEncodeError):
            pass
    return None


def _has_valid_32byte_encryption_key(env: dict[str, str] | None = None) -> bool:
    e = env if env is not None else os.environ
    raw = e.get("AIAGENT_CONTEXT_ARTIFACT_KEY", "").strip()
    if raw:
        return _decode_key_bytes(raw) is not None
    keys_raw = e.get("AIAGENT_CONTEXT_ARTIFACT_KEYS", "").strip()
    if not keys_raw:
        keys_file = e.get("AIAGENT_CONTEXT_ARTIFACT_KEYS_FILE", "").strip()
        if keys_file and os.path.isfile(keys_file):
            try:
                keys_raw = Path(keys_file).read_text(encoding="utf-8").strip()
            except OSError:
                return False
    if not keys_raw:
        return False
    return any(_decode_key_bytes(part) is not None for part in keys_raw.split(",") if part.strip())


def _is_valid_isolation_attestation(env: dict[str, str] | None = None) -> bool:
    e = env if env is not None else os.environ
    att_path = resolve_attestation_file_path(e)
    if not att_path or not os.path.isfile(att_path):
        return False
    ok, _failures = verify_isolation_attestation(e, require_signature=True)
    return ok


def verify_mem0_production_preconditions(env: dict[str, str] | None = None) -> tuple[bool, tuple[str, ...]]:
    """Derives Mem0 production activation preconditions from server environment & canonical attestation (R5-1/R6-A/D1)."""
    e = env if env is not None else os.environ
    missing: list[str] = []
    if e.get("AIAGENT_MEMORY_PRODUCTION_OPT_IN", "0").strip().lower() not in _TRUTHY:
        missing.append("operator_opt_in")
    if not _is_valid_isolation_attestation(env):
        # Preserve legacy token name when in KVM mode; use isolation_attestation in Docker mode
        missing.append("kvm_isolation_attestation" if deployment_mode(e) == "kvm" else "isolation_attestation")
    if e.get("MEM0_TELEMETRY", "false").strip().lower() not in {"false", "0", "off", "no"}:
        missing.append("telemetry_disabled")
    if not _has_valid_32byte_encryption_key(env):
        missing.append("encryption_key_configured")
    if not _is_valid_http_endpoint(e.get("AIAGENT_SENTINEL_ENDPOINT", "")):
        missing.append("sentinel_egress_enabled")
    if not _is_valid_http_endpoint(e.get("AIAGENT_MODEL_GATEWAY_ENDPOINT", "")):
        missing.append("model_gateway_configured")
    budget_raw = e.get("AIAGENT_RUN_MAX_MICRO_USD", "").strip()
    try:
        budget_ok = int(budget_raw) > 0
    except ValueError:
        budget_ok = False
    if not budget_ok:
        missing.append("budget_cap_configured")
    return len(missing) == 0, tuple(missing)


def semantic_memory_availability_decision(
    *,
    profile: str | None = None,
    enabled: bool | None = None,
    env: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Unified fail-closed gate for Mem0 semantic memory: default-off; conditional production activation via server preconditions (R6-A)."""
    e = env if env is not None else os.environ
    eff_profile = (profile if profile is not None else e.get("AIAGENT_PROFILE", "production")).strip().lower()
    if enabled is None:
        enabled = e.get("AIAGENT_MEMORY_SEMANTIC_ENABLED", "0").strip().lower() in _TRUTHY
    if not enabled:
        return False, "MEMORY_SEMANTIC_DISABLED"
    if eff_profile == "production":
        if e.get("AIAGENT_MEMORY_PRODUCTION_OPT_IN", "0").strip().lower() not in _TRUTHY:
            return False, "MEMORY_SEMANTIC_PRODUCTION_DISABLED"
        ok, _missing = verify_mem0_production_preconditions(env=env)
        if not ok:
            return False, "MEMORY_SEMANTIC_PRODUCTION_PRECONDITIONS_UNMET"
        return True, "OK_CONDITIONAL_PRODUCTION"
    return True, "OK"


def memory_extraction_availability_decision(
    *,
    profile: str | None = None,
    enabled: bool | None = None,
    env: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Independent per-feature gate for Managed Mem0 Candidate Extraction (R6-A)."""
    e = env if env is not None else os.environ
    sem_ok, sem_reason = semantic_memory_availability_decision(profile=profile, env=env)
    if not sem_ok:
        return False, sem_reason
    if enabled is None:
        enabled = e.get("AIAGENT_MEMORY_EXTRACTION_ENABLED", "0").strip().lower() in _TRUTHY
    if not enabled:
        return False, "MEMORY_EXTRACTION_DISABLED"
    return True, "OK"


def semantic_autosave_availability_decision(
    *,
    profile: str | None = None,
    enabled: bool | None = None,
    env: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Auto-save for semantic memory is default-off and hard-off in production (R6-A A-05)."""
    e = env if env is not None else os.environ
    sem_ok, sem_reason = semantic_memory_availability_decision(profile=profile, env=env)
    if not sem_ok:
        return False, sem_reason
    eff_profile = (profile if profile is not None else e.get("AIAGENT_PROFILE", "production")).strip().lower()
    if eff_profile == "production" and e.get("AIAGENT_MEMORY_AUTOSAVE_OPT_IN", "0").strip().lower() not in _TRUTHY:
        return False, "MEMORY_AUTOSAVE_PRODUCTION_DISABLED"
    if enabled is None:
        enabled = e.get("AIAGENT_MEMORY_AUTOSAVE_ENABLED", "0").strip().lower() in _TRUTHY
    if not enabled:
        return False, "MEMORY_AUTOSAVE_DISABLED"
    return True, "OK"


def configured_embedding_provider_and_model() -> tuple[str, str, int]:
    """Return (provider, model_version, dimensions) without importing mem0 or touching secrets."""
    provider = os.environ.get("AIAGENT_MEMORY_EMBEDDING_PROVIDER", "fake").strip().lower() or "fake"
    model = os.environ.get("AIAGENT_MEMORY_EMBEDDING_MODEL", "").strip()
    if not model:
        model = (
            "embed-v1"
            if provider == "fake"
            else ("text-embedding-3-small" if provider == "openai" else "text-embedding-004")
        )
    dims_raw = os.environ.get("AIAGENT_MEMORY_EMBEDDING_DIMS", "").strip()
    dims = int(dims_raw) if dims_raw.isdigit() and int(dims_raw) > 0 else (64 if provider == "fake" else 1536)
    version = f"{provider}:{model}:{dims}"
    return provider, version[:128], dims
