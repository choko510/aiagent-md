"""Strict performance verdict classification and browser/process telemetry helpers (R8-Final F3-04).

Verdict tiers (explicitly never relaxing formal 16.7ms 60Hz target to 50ms):
- FORMAL_PASS: All formal targets (including 16.7ms / 60Hz jitter-aware frame budget) AND functional/integrity checks pass.
- PROVISIONAL_PASS: All functional/integrity checks and CI regression guards pass, and 60Hz jitter-aware tolerance
  (<= 18.0ms p95) holds, but strict 16.7ms p95 or a non-critical formal secondary metric missed slightly in headless CI.
- REGRESSION_GUARD_PASS: All functional/integrity checks and CI regression guards (<= 50.0ms frame p95) pass,
  but formal 60Hz (<= 16.7ms / 18.0ms jitter-aware) target was NOT met.
- DEGRADED: Functional integrity failed or CI regression guard breached.
- NOT_RUN: Required formal duration or test profile was not executed.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

FORMAL_FRAME_P95_MAX_MS = 16.7
JITTER_AWARE_60HZ_FRAME_P95_MAX_MS = 18.0
CI_REGRESSION_GUARD_FRAME_P95_MAX_MS = 50.0

FORMAL_STREAMING_TARGET_HZ = 50.0
STRESS_STREAMING_TARGET_HZ = 100.0

VALID_VERDICTS: tuple[str, ...] = (
    "FORMAL_PASS",
    "PROVISIONAL_PASS",
    "REGRESSION_GUARD_PASS",
    "DEGRADED",
    "NOT_RUN",
)


def classify_frame_verdict(
    *,
    frame_p95_ms: float,
    functional_checks_passed: bool,
    extra_formal_checks_passed: bool = True,
    extra_regression_checks_passed: bool = True,
    not_run_reason: str | None = None,
) -> dict[str, Any]:
    """Return strict F3-04 verdict classification separating formal 16.7ms target from 50ms CI guard."""
    if not_run_reason:
        return {
            "verdict": "NOT_RUN",
            "reason": not_run_reason,
            "formalFrameTargetMs": FORMAL_FRAME_P95_MAX_MS,
            "jitterAware60HzMaxMs": JITTER_AWARE_60HZ_FRAME_P95_MAX_MS,
            "ciRegressionGuardMaxMs": CI_REGRESSION_GUARD_FRAME_P95_MAX_MS,
            "measuredFrameP95Ms": frame_p95_ms,
            "formalTargetPassed": False,
            "jitterAware60HzPassed": False,
            "ciRegressionGuardPassed": False,
            "functionalChecksPassed": functional_checks_passed,
        }

    formal_frame_ok = frame_p95_ms <= FORMAL_FRAME_P95_MAX_MS
    jitter_60hz_ok = frame_p95_ms <= JITTER_AWARE_60HZ_FRAME_P95_MAX_MS
    ci_guard_ok = frame_p95_ms <= CI_REGRESSION_GUARD_FRAME_P95_MAX_MS

    formal_passed = functional_checks_passed and formal_frame_ok and extra_formal_checks_passed
    provisional_passed = functional_checks_passed and jitter_60hz_ok and extra_regression_checks_passed
    regression_passed = functional_checks_passed and ci_guard_ok and extra_regression_checks_passed

    if formal_passed:
        verdict = "FORMAL_PASS"
        reason = f"Met strict formal <= {FORMAL_FRAME_P95_MAX_MS}ms frame p95 ({frame_p95_ms}ms) and all formal checks."
    elif provisional_passed:
        verdict = "PROVISIONAL_PASS"
        reason = (
            f"Met 60Hz jitter-aware <= {JITTER_AWARE_60HZ_FRAME_P95_MAX_MS}ms frame p95 ({frame_p95_ms}ms) "
            f"and all integrity/CI checks, but missed strict {FORMAL_FRAME_P95_MAX_MS}ms or secondary formal target."
        )
    elif regression_passed:
        verdict = "REGRESSION_GUARD_PASS"
        reason = (
            f"Met CI regression guard <= {CI_REGRESSION_GUARD_FRAME_P95_MAX_MS}ms frame p95 ({frame_p95_ms}ms) "
            f"and integrity checks, but exceeded formal 60Hz budget ({FORMAL_FRAME_P95_MAX_MS}ms)."
        )
    else:
        verdict = "DEGRADED"
        reason = (
            f"Failed functional/integrity checks ({functional_checks_passed}) or "
            f"exceeded CI regression guard <= {CI_REGRESSION_GUARD_FRAME_P95_MAX_MS}ms ({frame_p95_ms}ms)."
        )

    assert verdict in VALID_VERDICTS
    return {
        "verdict": verdict,
        "reason": reason,
        "formalFrameTargetMs": FORMAL_FRAME_P95_MAX_MS,
        "jitterAware60HzMaxMs": JITTER_AWARE_60HZ_FRAME_P95_MAX_MS,
        "ciRegressionGuardMaxMs": CI_REGRESSION_GUARD_FRAME_P95_MAX_MS,
        "measuredFrameP95Ms": frame_p95_ms,
        "formalTargetPassed": formal_passed,
        "jitterAware60HzPassed": jitter_60hz_ok,
        "ciRegressionGuardPassed": regression_passed,
        "functionalChecksPassed": functional_checks_passed,
    }


def read_chromium_rss_bytes() -> int | None:
    """Sum resident set size (VmRSS) across active chromium/chrome processes via /proc."""
    try:
        out = subprocess.check_output(
            ["ps", "-eo", "pid,comm,rss"],
            text=True,
            timeout=5,
        )
        total_kib = 0
        found = False
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 3 and ("chrom" in parts[1].lower() or "headless" in parts[1].lower()):
                total_kib += int(parts[2])
                found = True
        if found:
            return total_kib * 1024
    except Exception:
        pass
    try:
        status_path = Path("/proc/self/status")
        for line in status_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except Exception:
        return None
    return None
