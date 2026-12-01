"""Bounded dry-run estimate transfer using the existing signed command receipt.

This is an opt-in development transport, not a provider or production adapter.
The original receipt authenticates the output hash and execution binding; the
Source Broker still enforces transfer integrity and live authority separately.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

from aiagent_development.contracts import InvalidEvidence
from aiagent_development.ntlint_dry_run import NtlintDryRunEstimate, parse_ntlint_dry_run
from aiagent_development.ntlint_recipe import NtlintDryRunRecipe, validate_ntlint_dry_run_recipe
from aiagent_domain import canonical_json

from .command_receipt import verify_command_receipt


def pack_ntlint_dry_run_receipt(body: bytes, output: str) -> bytes:
    """Pack only bounded output; the caller must use this solely for fixed dry-run."""
    if not isinstance(body, bytes) or not 1 <= len(body) <= 16384 or not isinstance(output, str) or len(output) > 1024:
        raise ValueError("invalid ntlint dry-run receipt")
    try:
        envelope = canonical_json({"version": 1, "receipt": body.decode("utf-8"), "stdout": output}).encode("utf-8")
        if len(envelope) > 16384:
            raise ValueError("invalid ntlint dry-run receipt")
        return envelope
    except UnicodeError as exc:
        raise ValueError("invalid ntlint dry-run receipt") from exc


def verify_ntlint_dry_run_receipt(
    key: bytes,
    envelope: bytes,
    proof: bytes,
    binding: dict[str, Any],
    descriptor: dict[str, Any],
    recipe: NtlintDryRunRecipe,
    *,
    max_age_seconds: int | None = 120,
) -> tuple[bytes, NtlintDryRunEstimate]:
    """Verify the existing receipt and exact recipe before exposing its estimate.

    The caller must still check current canonical Run, snapshot and receipt
    publication. This function does not attest the runtime image or its tools.
    """
    try:
        validate_ntlint_dry_run_recipe(recipe)
        if not isinstance(envelope, bytes) or not 1 <= len(envelope) <= 16384:
            raise ValueError("invalid envelope")
        packed = json.loads(envelope)
        if (
            not isinstance(packed, dict)
            or set(packed) != {"version", "receipt", "stdout"}
            or type(packed["version"]) is not int
            or packed["version"] != 1
            or type(packed["receipt"]) is not str
            or type(packed["stdout"]) is not str
            or canonical_json(packed).encode("utf-8") != envelope
            or descriptor.get("kind") != "static-check"
            or descriptor.get("test_id") is not None
            or descriptor.get("argv") != list(recipe.argv)
            or binding.get("manifest_sha256") != recipe.manifest_sha256
        ):
            raise ValueError("invalid envelope")
        body, output = packed["receipt"].encode("utf-8"), packed["stdout"]
        result = verify_command_receipt(key, body, proof, binding, descriptor, max_age_seconds=max_age_seconds)
        if not hmac.compare_digest(hashlib.sha256(output.encode("utf-8")).hexdigest(), result["stdout_sha256"]):
            raise ValueError("output digest mismatch")
        estimate = parse_ntlint_dry_run(
            output,
            exit_code=result["exit_code"],
            timed_out=result["timed_out"],
            truncated=result["truncated"],
            expected_files=len(recipe.argv) - 9,
        )
        return body, estimate
    except (KeyError, TypeError, ValueError, UnicodeError, InvalidEvidence) as exc:
        raise ValueError("ntlint dry-run receipt invalid") from exc
