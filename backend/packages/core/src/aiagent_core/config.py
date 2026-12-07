"""Environment-based configuration with file-mounted secrets and production fail-closed checks.

Secrets are read from `<NAME>_FILE` (Docker/systemd credentials) in production. Inline secret env vars are accepted
only in the development profile. Secret values are wrapped in `Secret` so they never appear in repr/logs.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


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


def profile() -> str:
    p = os.environ.get("AIAGENT_PROFILE", "production")
    if p not in PROFILES:
        raise ConfigError(f"unknown AIAGENT_PROFILE {p!r}")
    return p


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


def isolation_attestation() -> dict[str, object]:
    """Provisioning (deploy/kvm) writes this file inside the Trusted Control VM after verifying the topology:
    Trusted Control VM / Untrusted Execution VM on separate guest kernels, egress only via Sentinel, no Docker socket.
    Its absence in production means the safety boundary is not established, so services refuse to start."""
    import json

    path = os.environ.get("AIAGENT_ISOLATION_ATTESTATION_FILE", "/etc/aiagent/isolation.json")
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


def require_isolation(component: str) -> None:
    att = isolation_attestation()
    require_production_safety(
        component, {f"isolation attestation: {k}": att.get(k) is True for k in REQUIRED_ATTESTATION}
    )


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
    import json
    from datetime import UTC, datetime

    e = env if env is not None else os.environ
    att_path = e.get("AIAGENT_ISOLATION_ATTESTATION_FILE", "").strip()
    if not att_path or not os.path.isfile(att_path):
        return False
    try:
        with open(att_path, encoding="utf-8") as f:
            att = json.load(f)
    except (OSError, ValueError):
        return False
    if not isinstance(att, dict):
        return False
    if not att:
        return False
    if not all(att.get(k) is True for k in REQUIRED_ATTESTATION):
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


def verify_mem0_production_preconditions(env: dict[str, str] | None = None) -> tuple[bool, tuple[str, ...]]:
    """Derives Mem0 production activation preconditions from server environment & canonical attestation (R5-1/R6-A)."""
    e = env if env is not None else os.environ
    missing: list[str] = []
    if e.get("AIAGENT_MEMORY_PRODUCTION_OPT_IN", "0").strip().lower() not in _TRUTHY:
        missing.append("operator_opt_in")
    if not _is_valid_isolation_attestation(env):
        missing.append("kvm_isolation_attestation")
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
