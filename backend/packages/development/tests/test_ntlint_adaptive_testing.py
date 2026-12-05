"""Optional semantic evidence must never replace required adaptive checks."""

from dataclasses import replace

import pytest

from aiagent_development.adaptive_testing import AdaptiveTestingGate, AdaptiveTestPlan
from aiagent_development.contracts import ExecutionEvidence, ProjectScope, RunFence, TaskPlan
from aiagent_development.ntlint_report import NtlintReport

SHA = "a" * 40


@pytest.mark.parametrize(
    "case",
    ["complete", "stale", "incomplete", "unavailable", "error", "mandatory_failure", "missing_sha", "impacted_failure"],
)
def test_optional_diagnostic_preserves_order_and_mandatory_gate(case):
    scope = ProjectScope("tenant", "owner", "project", "workspace", "org/repo", "main", SHA, "1")
    run = RunFence("task", "run", 1, 1, 0)
    plan = TaskPlan("plan", "change", ("security-test",), 1)
    adaptive = AdaptiveTestPlan(("src/app.py",), ("tests/test_app.py",), (), False, ())
    events = []
    report = NtlintReport(SHA, 0, "REVIEW_REQUIRED", (), 1, 0, 0, 0, 10, 0.0)

    class Sandbox:
        def execute(self, request):
            events.append(request.test_id)
            return ExecutionEvidence(
                intent_ref=request.intent_ref,
                run=request.run,
                kind=request.kind,
                exit_code=(
                    1
                    if (case, request.test_id)
                    in {("mandatory_failure", "security-test"), ("impacted_failure", "tests/test_app.py")}
                    else 0
                ),
                executed=True,
                artifact_sha256="b" * 64,
                toolchain_digest=request.toolchain_digest,
                stdout="",
                stderr="",
                source_commit_sha=request.target_commit_sha,
                test_id=request.test_id,
                receipt_ref="signed-fixture",
                timed_out=False,
                truncated=False,
            )

    def diagnostic(checked_scope, checked_run, commit):
        assert (checked_scope, checked_run, commit) == (scope, run, SHA)
        events.append("semantic")
        if case == "error":
            raise RuntimeError("synthetic diagnostic failure")
        if case == "unavailable":
            return None
        if case == "stale":
            return replace(report, source_sha="c" * 40)
        if case == "incomplete":
            return replace(report, status="INCOMPLETE")
        return report

    gate = AdaptiveTestingGate(Sandbox(), receipt_verifier=lambda _req, _ev: True, semantic_diagnostic=diagnostic)
    result = gate.run_gate(
        scope=scope,
        run=run,
        plan=plan,
        adaptive_plan=adaptive,
        toolchain_digest="b" * 64,
        intent_prefix="cycle",
        target_commit_sha=None if case == "missing_sha" else SHA,
    )
    if case in ("missing_sha", "impacted_failure"):
        assert events == ["tests/test_app.py", "security-test"]
    else:
        assert events == ["tests/test_app.py", "semantic", "security-test"]
    assert result.impacted_status == ("FAILED" if case == "impacted_failure" else "PASSED")
    assert result.mandatory_status == ("FAILED" if case == "mandatory_failure" else "PASSED")
    assert result.overall_passed == (case not in ("mandatory_failure", "impacted_failure"))
    assert (
        result.semantic_status
        == {
            "complete": "COMPLETE",
            "stale": "INCOMPLETE",
            "incomplete": "INCOMPLETE",
            "unavailable": "UNAVAILABLE",
            "error": "UNAVAILABLE",
            "mandatory_failure": "COMPLETE",
            "missing_sha": "UNAVAILABLE",
            "impacted_failure": "NOT_RUN",
        }[case]
    )
    assert result.semantic_report == (report if case in ("complete", "mandatory_failure") else None)
