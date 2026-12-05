"""Trusted adapter to the canonical, signature-verified command receipt store."""

from __future__ import annotations

import time

from aiagent_development.ntlint_dry_run import NtlintDryRunEstimate
from aiagent_development.ntlint_recipe import NtlintDryRunRecipe, validate_ntlint_dry_run_recipe

from .execution_lifecycle import ExecutionLifecycle


class CommandReceiptReader:
    """Bind receipt lookup to one Gateway lifecycle and a protected verifier key."""

    def __init__(self, lifecycle: ExecutionLifecycle, receipt_key: bytes, *, timeout_seconds: float = 5.0) -> None:
        if len(receipt_key) < 32 or not 0 < timeout_seconds <= 30:
            raise ValueError("invalid command receipt reader configuration")
        self._lifecycle, self._key, self._timeout = lifecycle, receipt_key, timeout_seconds

    def __call__(self, execution_id: str, receipt_id: str) -> tuple[dict[str, object], str]:
        return self._lifecycle.fetch_command_receipt(
            execution_id, receipt_id, self._key, deadline=time.monotonic() + self._timeout
        )

    def preflight(self, workspace: str, revision: int, commit: str) -> None:
        self._lifecycle.check_snapshot_target(workspace, revision, commit, deadline=time.monotonic() + self._timeout)


class NtlintDryRunReceiptReader:
    """Read advisory estimates only; this is not a test-gate receipt reader."""

    def __init__(
        self,
        lifecycle: ExecutionLifecycle,
        receipt_key: bytes,
        recipe: NtlintDryRunRecipe,
        *,
        timeout_seconds: float = 5.0,
    ) -> None:
        if len(receipt_key) < 32 or not 0 < timeout_seconds <= 30:
            raise ValueError("invalid ntlint dry-run reader configuration")
        validate_ntlint_dry_run_recipe(recipe)
        self._lifecycle, self._key, self._recipe, self._timeout = lifecycle, receipt_key, recipe, timeout_seconds

    def read(self, execution_id: str, receipt_id: str) -> tuple[NtlintDryRunEstimate, str]:
        payload, digest = self._lifecycle.fetch_command_receipt(
            execution_id, receipt_id, self._key, deadline=time.monotonic() + self._timeout, ntlint_dry_run=self._recipe
        )
        estimate = payload.get("ntlint_dry_run")
        if not isinstance(estimate, dict):
            raise ValueError("ntlint dry-run estimate unavailable")
        return NtlintDryRunEstimate(**estimate), digest
