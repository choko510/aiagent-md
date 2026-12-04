"""Validate encrypted ntlint report Artifacts against scoped execution evidence.

The caller must rehydrate the binding and descriptor from canonical execution
authority. No Provider, scan runner, approval or production attestation is
created here. The ordinary Source Broker currently refuses scan recipes.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, cast

from aiagent_core import config, control
from aiagent_development.code_intelligence.indexer_recipe import approved_recipe_digest
from aiagent_development.code_intelligence.projection import ProjectionManifest, projection_manifest_digest
from aiagent_development.contracts import InvalidEvidence, ProjectScope, RunFence
from aiagent_development.ntlint_recipe import NTLINT_VERSION
from aiagent_development.ntlint_report import NtlintReport, parse_ntlint_jsonl
from aiagent_development.ntlint_scan_recipe import NtlintScanRecipe, ntlint_scan_recipe
from aiagent_development.workspace_authority import PreparedExecution
from aiagent_domain import canonical_json, sha256_hex
from aiagent_sandbox.command_authority import command_template_digest
from aiagent_sandbox.command_receipt import verify_command_receipt

from .execution_artifacts import ExecutionArtifactError, PostgresExecutionArtifactStore
from .execution_lifecycle import ExecutionLifecycle


@dataclass(frozen=True, slots=True)
class NtlintArtifactEvidence:
    """Scoped provenance for a diagnostic, never a review or test verdict."""

    report: NtlintReport
    artifact_id: str
    artifact_sha256: str
    execution_id: str
    attempt_id: str
    receipt_sha256: str
    receipt_proof_sha256: str
    tool_version: str
    provider: str
    toolchain_sha256: str
    image_digest: str
    manifest_sha256: str
    selected_paths: tuple[str, ...]


class NtlintArtifactVerifier:
    """Test/development-only content verifier for the existing encrypted store."""

    def __init__(
        self,
        claim: control.Claim,
        prepared: PreparedExecution,
        manifest: ProjectionManifest,
        binding: dict[str, Any],
        descriptor: dict[str, Any],
        recipe: NtlintScanRecipe,
        receipt_key: bytes,
        *,
        max_input_tokens: int,
        max_cost_micro_usd: int,
    ) -> None:
        if (
            config.profile() == "production"
            or not isinstance(receipt_key, bytes)
            or len(receipt_key) < 32
            or type(max_input_tokens) is not int
            or not 1 <= max_input_tokens <= 10_000_000
            or type(max_cost_micro_usd) is not int
            or not 0 <= max_cost_micro_usd <= 1_000_000_000
        ):
            raise ExecutionArtifactError("NTLINT_VALIDATION_UNAVAILABLE")
        self._claim, self._prepared, self._manifest = claim, prepared, manifest
        self._binding, self._descriptor, self._recipe, self._key = (
            deepcopy(binding),
            deepcopy(descriptor),
            recipe,
            receipt_key,
        )
        self._max_input_tokens, self._max_cost_micro_usd = max_input_tokens, max_cost_micro_usd

    def parse(
        self, claim: control.Claim, execution_id: str, content: bytes, *, rehydrated: bool = False
    ) -> NtlintReport:
        """Return sanitized candidates only after checking exact execution and signed output."""
        try:
            if config.profile() == "production":
                raise ValueError("unavailable")
            prepared, manifest, binding, descriptor, recipe = (
                self._prepared,
                self._manifest,
                self._binding,
                self._descriptor,
                self._recipe,
            )
            argv = recipe.argv
            arm = argv[-3]
            if arm not in ("bare", "file"):
                raise ValueError("arm")
            expected_recipe = ntlint_scan_recipe(manifest, tuple(argv[4:-4]), arm=cast(Literal["bare", "file"], arm))
            request_sha = sha256_hex({"tool": "sandbox_exec", "args": {"argv": list(argv), "cwdRelative": "."}})
            approved = approved_recipe_digest(
                kind="static-check",
                test_id=None,
                plan_sha256=binding["plan_sha256"],
                request_sha256=request_sha,
                template_sha256=command_template_digest(descriptor),
                toolchain_sha256=prepared.toolchain_sha256,
                image_digest=prepared.image_digest,
            )
            expected = {
                "execution": prepared.id,
                "attempt": prepared.attempt_id,
                "intent": prepared.intent_id,
                "snapshot": prepared.snapshot_id,
                "recipe_id": prepared.recipe_id,
                "commit": prepared.commit,
                "tree": prepared.tree,
                "workspace_revision": prepared.revision,
                "manifest_sha256": prepared.manifest_sha256,
                "source_sha256": prepared.source_sha256,
                "repository_binding": manifest.identity.binding_id,
                "test_id": None,
                "toolchain_sha256": prepared.toolchain_sha256,
                "image_digest": prepared.image_digest,
                "recipe_sha256": prepared.recipe_sha256,
                "request_sha256": request_sha,
                "tenant": claim.tenant_id,
                "owner": claim.owner_user_id,
                "task": claim.task_id,
                "run": claim.run_id,
                "goal_revision": claim.goal_revision,
                "lease_epoch": claim.lease_epoch,
                "worker_ref": claim.worker_ref,
                "restore_incarnation": claim.restore_incarnation,
            }
            if (
                claim != self._claim
                or execution_id != prepared.id
                or recipe != expected_recipe
                or sha256_hex(binding) != prepared.binding_sha256
                or any(binding.get(key) != value for key, value in expected.items())
                or manifest.identity.tenant_id != claim.tenant_id
                or manifest.identity.owner_id != claim.owner_user_id
                or manifest.identity.commit != prepared.commit
                or manifest.tree != prepared.tree
                or manifest.identity.revision != str(prepared.revision)
                or projection_manifest_digest(manifest) != prepared.manifest_sha256
                or descriptor != {"kind": "static-check", "test_id": None, "argv": list(argv), "cwdRelative": "."}
                or approved != prepared.recipe_sha256
                or not isinstance(content, bytes)
                or not 1 <= len(content) <= 2_000_000
            ):
                raise ValueError("scope")
            packed = json.loads(content)
            if (
                not isinstance(packed, dict)
                or set(packed) != {"version", "receipt", "proof", "stdout"}
                or type(packed["version"]) is not int
                or packed["version"] != 1
                or any(type(packed[k]) is not str for k in ("receipt", "proof", "stdout"))
                or canonical_json(packed).encode("utf-8") != content
            ):
                raise ValueError("envelope")
            output = packed["stdout"]
            receipt = verify_command_receipt(
                self._key,
                packed["receipt"].encode("utf-8"),
                packed["proof"].encode("ascii"),
                binding,
                descriptor,
                max_age_seconds=None if rehydrated else 120,
            )
            if (
                receipt["timed_out"] is not False
                or receipt["truncated"] is not False
                or not hmac.compare_digest(hashlib.sha256(output.encode("utf-8")).hexdigest(), receipt["stdout_sha256"])
            ):
                raise ValueError("output")
            report = parse_ntlint_jsonl(
                output,
                exit_code=receipt["exit_code"],
                source_sha=prepared.commit,
                expected_sha=manifest.identity.commit,
                allowed_paths=tuple(argv[4:-4]),
            )
            if not report.complete:
                raise ValueError("incomplete")
            summary = json.loads(output.splitlines()[-1], parse_float=Decimal, parse_int=Decimal)
            # This exact scan recipe uses --cache none. A completed nonempty
            # scan cannot have come entirely from cache or from no requests;
            # the guarded Provider also rejects zero-token responses.
            if summary["cached"] != 0 or summary["requests"] < 1 or report.input_tokens < 1:
                raise ValueError("inconsistent scan usage")
            if report.input_tokens > self._max_input_tokens or summary["usd"] * 1_000_000 > self._max_cost_micro_usd:
                raise ValueError("budget exceeded")
            return report
        except (IndexError, KeyError, RecursionError, TypeError, ValueError, UnicodeError, InvalidEvidence) as exc:
            raise ExecutionArtifactError("NTLINT_ARTIFACT_INVALID") from exc

    def verify(self, claim: control.Claim, execution_id: str, content: bytes) -> str:
        self.parse(claim, execution_id, content)
        # Coverage is partial because candidate calibration and selected input
        # cannot establish that the repository or its tests are correct.
        return "PARTIAL"


class NtlintArtifactLoader:
    """Retrieve a scoped encrypted report for optional independent review."""

    def __init__(
        self,
        claim: control.Claim,
        prepared: PreparedExecution,
        lifecycle: ExecutionLifecycle,
        store: PostgresExecutionArtifactStore,
        verifier: NtlintArtifactVerifier,
        *,
        timeout_seconds: float = 5.0,
    ) -> None:
        if not 0 < timeout_seconds <= 30:
            raise ValueError("invalid ntlint Artifact timeout")
        self._claim, self._prepared, self._lifecycle, self._store, self._verifier = (
            claim,
            prepared,
            lifecycle,
            store,
            verifier,
        )
        self._timeout = timeout_seconds

    def __call__(self, scope: ProjectScope, run: RunFence, target_sha: str) -> NtlintReport:
        return self.load_evidence(scope, run, target_sha).report

    def load_evidence(self, scope: ProjectScope, run: RunFence, target_sha: str) -> NtlintArtifactEvidence:
        import time

        claim, prepared = self._claim, self._prepared
        # A cycle retains its base revision after commit. Its promoted snapshot
        # is newer; same-revision is valid only when reviewing the base itself.
        revision = scope.workspace_revision
        valid_revision = (
            revision.isascii()
            and revision.isdecimal()
            and 1 <= len(revision) <= 19
            and str(int(revision)) == revision
            and int(revision) >= 1
            and (
                prepared.revision >= int(revision)
                if scope.base_sha == target_sha
                else prepared.revision > int(revision)
            )
        )
        if (
            scope.tenant_id != claim.tenant_id
            or scope.owner_user_id != claim.owner_user_id
            or not valid_revision
            or target_sha != prepared.commit
            or (run.task_id, run.run_id, run.goal_revision, run.lease_epoch, run.restore_incarnation, run.worker_ref)
            != (
                claim.task_id,
                claim.run_id,
                claim.goal_revision,
                claim.lease_epoch,
                claim.restore_incarnation,
                claim.worker_ref,
            )
            or self._verifier._binding.get("workspace") != scope.workspace_id
        ):
            raise ExecutionArtifactError("NTLINT_SCOPE_INVALID")
        deadline = time.monotonic() + self._timeout
        self._lifecycle.check_snapshot_target(scope.workspace_id, prepared.revision, target_sha, deadline=deadline)
        ref, content = self._store.fetch(prepared.id, deadline=deadline)
        if ref.execution_id != prepared.id:
            raise ExecutionArtifactError("NTLINT_SCOPE_INVALID")
        report = self._verifier.parse(claim, prepared.id, content, rehydrated=True)
        self._lifecycle.check_snapshot_target(scope.workspace_id, prepared.revision, target_sha, deadline=deadline)
        packed = json.loads(content)
        return NtlintArtifactEvidence(
            report=report,
            artifact_id=ref.id,
            artifact_sha256=ref.sha256,
            execution_id=prepared.id,
            attempt_id=prepared.attempt_id,
            receipt_sha256=hashlib.sha256(packed["receipt"].encode("utf-8")).hexdigest(),
            receipt_proof_sha256=hashlib.sha256(packed["proof"].encode("ascii")).hexdigest(),
            tool_version=NTLINT_VERSION,
            provider=self._verifier._recipe.provider,
            toolchain_sha256=prepared.toolchain_sha256,
            image_digest=prepared.image_digest,
            manifest_sha256=prepared.manifest_sha256,
            selected_paths=tuple(self._verifier._recipe.argv[4:-4]),
        )
