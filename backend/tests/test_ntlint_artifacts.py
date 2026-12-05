"""Synthetic signed-report verification; this does not execute a Provider."""

from __future__ import annotations

import json
import time
from dataclasses import replace

import pytest
from aiagent_core.control import Claim
from aiagent_development.code_intelligence.indexer_recipe import approved_recipe_digest
from aiagent_development.code_intelligence.models import Coverage, Identity
from aiagent_development.code_intelligence.projection import (
    ProjectionFile,
    ProjectionManifest,
    projection_manifest_digest,
)
from aiagent_development.contracts import ProjectScope, RunFence
from aiagent_development.ntlint_scan_recipe import ntlint_scan_recipe
from aiagent_development.workspace_authority import PreparedExecution
from aiagent_domain import canonical_json, sha256_hex
from aiagent_gateways.execution_artifacts import ExecutionArtifactError
from aiagent_gateways.ntlint_artifacts import NtlintArtifactLoader, NtlintArtifactVerifier
from aiagent_sandbox.command_authority import command_template_digest
from aiagent_sandbox.command_receipt import sign_command_receipt
from aiagent_sandbox.grant import Grant
from aiagent_sandbox.ntlint_report_artifact import pack_ntlint_report_artifact


@pytest.fixture
def report_fixture(monkeypatch):
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    claim = Claim("tenant", "owner", "task", "run", 1, 1, "worker", 1)
    manifest = ProjectionManifest(
        Identity("tenant", "owner", "binding", "1", "a" * 40),
        "b" * 40,
        (ProjectionFile("test_sample.py", "c" * 40, "d" * 64, 20),),
        20,
        Coverage.PARTIAL,
        (),
        "ntlint-selected-v1",
    )
    recipe = ntlint_scan_recipe(manifest, ("test_sample.py",), arm="bare")
    descriptor = {"kind": "static-check", "test_id": None, "argv": list(recipe.argv), "cwdRelative": "."}
    request_sha = sha256_hex({"tool": "sandbox_exec", "args": {"argv": descriptor["argv"], "cwdRelative": "."}})
    approved = approved_recipe_digest(
        kind="static-check",
        test_id=None,
        plan_sha256="e" * 64,
        request_sha256=request_sha,
        template_sha256=command_template_digest(descriptor),
        toolchain_sha256="f" * 64,
        image_digest="sha256:" + "1" * 64,
    )
    binding = {
        "execution": "execution",
        "attempt": "attempt",
        "intent": "intent",
        "snapshot": "snapshot",
        "recipe_id": "recipe",
        "tenant": "tenant",
        "owner": "owner",
        "task": "task",
        "run": "run",
        "goal_revision": 1,
        "lease_epoch": 1,
        "worker_ref": "worker",
        "restore_incarnation": 1,
        "workspace": "workspace",
        "workspace_revision": 1,
        "repository_binding": "binding",
        "commit": "a" * 40,
        "tree": "b" * 40,
        "manifest_sha256": projection_manifest_digest(manifest),
        "source_sha256": "2" * 64,
        "test_id": None,
        "plan_sha256": "e" * 64,
        "request_sha256": request_sha,
        "toolchain_sha256": "f" * 64,
        "image_digest": "sha256:" + "1" * 64,
        "recipe_sha256": approved,
    }
    prepared = PreparedExecution(
        "execution",
        "attempt",
        "intent",
        "snapshot",
        "recipe",
        "a" * 40,
        "b" * 40,
        1,
        approved,
        "f" * 64,
        "sha256:" + "1" * 64,
        None,
        sha256_hex(binding),
        "2" * 64,
        projection_manifest_digest(manifest),
    )
    grant = Grant(
        "grant",
        "tenant",
        "task",
        "run",
        "intent",
        1,
        recipe.argv,
        ".",
        1000,
        1024,
        int(time.time()) + 30,
        attempt_id="attempt",
        attempt_binding_version=1,
        execution_binding_version=1,
        execution_id="execution",
        execution_binding_sha256=prepared.binding_sha256,
    )
    verifier = NtlintArtifactVerifier(
        claim,
        prepared,
        manifest,
        binding,
        descriptor,
        recipe,
        b"k" * 32,
        max_input_tokens=1000,
        max_cost_micro_usd=1000,
    )

    def artifact(*, file="test_sample.py", exit_code=0, complete=True, timed_out=False, verdicts=1, **usage):
        finding = {
            "type": "finding",
            "ruleId": "test-name-verifies-claim",
            "docs": None,
            "severity": "warning",
            "messageId": "candidate",
            "file": file,
            "line": 1,
            "endLine": 2,
            "subject": "untrusted",
            "subjectSource": "test",
            "value": 0.9,
            "at": 0.5,
            "margin": 1.8,
            "confidence": None,
        }
        summary = {
            "type": "summary",
            "verdicts": verdicts,
            "reported": int(verdicts != 0),
            "candidates": int(verdicts != 0),
            "unsure": 0,
            "missing": 0,
            "requests": 1,
            "inputTokens": 10,
            "usd": 0.000001,
            "cached": 0,
            "failures": 0,
            "complete": complete,
        }
        summary.update(usage)
        output = "\n".join(json.dumps(v) for v in ([finding] if verdicts else []) + [summary])
        result = {
            "status": "EXITED",
            "executionId": "execution",
            "attemptId": "attempt",
            "exitCode": exit_code,
            "timedOut": timed_out,
            "truncated": False,
            "stdout": output,
            "stderr": "secret-error",
        }
        body, proof = sign_command_receipt(b"k" * 32, grant, binding, descriptor, result)
        return pack_ntlint_report_artifact(body, proof, output)

    return claim, prepared, manifest, binding, descriptor, recipe, verifier, artifact


def test_signed_report_returns_only_scoped_candidates(report_fixture):
    claim, prepared, _, _, _, _, verifier, artifact = report_fixture
    result = verifier.parse(claim, prepared.id, artifact())
    assert result.status == "REVIEW_REQUIRED" and result.findings[0].file == "test_sample.py"
    assert not hasattr(result.findings[0], "subject")
    assert verifier.verify(claim, prepared.id, artifact()) == "PARTIAL"


def test_loader_accepts_promoted_snapshot_revision_but_still_revalidates_head(report_fixture):
    claim, prepared, _, _, _, _, verifier, _ = report_fixture

    class HeadChecked(Exception):
        pass

    class Lifecycle:
        def check_snapshot_target(self, workspace, revision, commit, *, deadline):
            assert (workspace, revision, commit) == ("workspace", 2, "a" * 40)
            raise HeadChecked

    scope = ProjectScope("tenant", "owner", "project", "workspace", "org/repo", "feature", "c" * 40, "1")
    run = RunFence("task", "run", 1, 1, 1, "worker")
    loader = NtlintArtifactLoader(claim, replace(prepared, revision=2), Lifecycle(), object(), verifier)
    with pytest.raises(HeadChecked):
        loader.load_evidence(scope, run, "a" * 40)
    with pytest.raises(ExecutionArtifactError, match="NTLINT_SCOPE_INVALID"):
        loader.load_evidence(replace(scope, workspace_revision="2"), run, "a" * 40)


def test_tampering_scope_timeout_and_incomplete_fail_closed(report_fixture):
    claim, prepared, _, _, _, _, verifier, artifact = report_fixture
    packed = json.loads(artifact())
    packed["stdout"] = packed["stdout"].replace("0.9", "0.8")
    for content in (
        canonical_json(packed).encode(),
        artifact(file="other.py"),
        artifact(exit_code=2, complete=False),
        artifact(timed_out=True),
        artifact(verdicts=0),
        b"{}",
    ):
        with pytest.raises(ExecutionArtifactError, match="NTLINT_ARTIFACT_INVALID"):
            verifier.parse(claim, prepared.id, content)
    with pytest.raises(ExecutionArtifactError):
        verifier.parse(replace(claim, owner_user_id="other"), prepared.id, artifact())
    with pytest.raises(ExecutionArtifactError):
        verifier.parse(claim, "other-execution", artifact())


def test_reported_budget_excess_is_rejected(report_fixture):
    claim, prepared, manifest, binding, descriptor, recipe, _, artifact = report_fixture
    for token_limit, cost_limit in ((9, 1000), (1000, 0)):
        verifier = NtlintArtifactVerifier(
            claim,
            prepared,
            manifest,
            binding,
            descriptor,
            recipe,
            b"k" * 32,
            max_input_tokens=token_limit,
            max_cost_micro_usd=cost_limit,
        )
        with pytest.raises(ExecutionArtifactError, match="NTLINT_ARTIFACT_INVALID"):
            verifier.parse(claim, prepared.id, artifact())


@pytest.mark.parametrize("usage", [{"cached": 1}, {"requests": 0}, {"inputTokens": 0}])
def test_no_cache_scan_requires_actual_reported_provider_usage(report_fixture, usage):
    claim, prepared, _, _, _, _, verifier, artifact = report_fixture
    with pytest.raises(ExecutionArtifactError, match="NTLINT_ARTIFACT_INVALID"):
        verifier.parse(claim, prepared.id, artifact(**usage))


def test_production_validation_stays_unavailable(report_fixture, monkeypatch):
    claim, prepared, manifest, binding, descriptor, recipe, _, _ = report_fixture
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    with pytest.raises(ExecutionArtifactError, match="NTLINT_VALIDATION_UNAVAILABLE"):
        NtlintArtifactVerifier(
            claim,
            prepared,
            manifest,
            binding,
            descriptor,
            recipe,
            b"k" * 32,
            max_input_tokens=1000,
            max_cost_micro_usd=1000,
        )
