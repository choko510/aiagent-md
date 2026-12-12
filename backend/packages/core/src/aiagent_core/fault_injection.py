"""Production-safe isolation for test-only fault injection (CAMP-K R1 / SPEC-GAP-0107).

Fault injection (`AIAGENT_FAULT` -> `os._exit(137)`) is strictly restricted to
`AIAGENT_PROFILE=test`. Outside `test` (including `production`, `development`,
or unset/unknown profiles), `validate_fault_injection_config()` raises
`ConfigError` at startup if `AIAGENT_FAULT` is configured, and `maybe_fault()`
is unconditionally fail-closed (no-op).
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from . import config


def _fault_points(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    e = env if env is not None else os.environ
    raw = e.get("AIAGENT_FAULT", "")
    return tuple(p.strip() for p in raw.split(",") if p.strip())


def is_fault_injection_allowed(env: Mapping[str, str] | None = None) -> bool:
    """Return True only when AIAGENT_PROFILE is explicitly 'test'."""
    try:
        return config.profile(env) == "test"
    except config.ConfigError:
        return False


def validate_fault_injection_config(env: Mapping[str, str] | None = None) -> None:
    """Fail startup loudly if AIAGENT_FAULT is set outside AIAGENT_PROFILE=test."""
    points = _fault_points(env)
    if not points:
        return
    if not is_fault_injection_allowed(env):
        try:
            eff_profile = config.profile(env)
        except config.ConfigError:
            eff_profile = (env if env is not None else os.environ).get("AIAGENT_PROFILE", "<invalid>")
        raise config.ConfigError(
            f"AIAGENT_FAULT is forbidden under AIAGENT_PROFILE={eff_profile!r} "
            "(allowed only when AIAGENT_PROFILE='test')"
        )


def maybe_fault(point: str, env: Mapping[str, str] | None = None) -> None:
    """Abruptly terminate (exit 137) at a named fault point ONLY in AIAGENT_PROFILE=test."""
    if not is_fault_injection_allowed(env):
        return
    if point in _fault_points(env):
        os._exit(137)
