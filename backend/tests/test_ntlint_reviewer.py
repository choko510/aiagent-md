"""Optional reviewer hints never replace independent review or required tests."""

from __future__ import annotations

from dataclasses import replace

import pytest
from aiagent_development.contracts import (
    CommitEvidence,
    Cycle,
    ExecutionEvidence,
    Phase,
    ProjectScope,
    ReviewVerdict,
    RunFence,
    TaskPlan,
)
from aiagent_development.factory import MultiReviewerRunner, ReviewerCheckSpec
from aiagent_development.mock import MemoryCycleStore, MockAuthority, MockGitProvider, MockSandbox
from aiagent_development.ntlint_report import NtlintFinding, NtlintReport
from aiagent_development.workflow import DevelopmentWorkflow

BASE, SHA, DIGEST = "a" * 40, "b" * 40, "c" * 64


def setup_cycle(*, tested: bool):
    scope = ProjectScope("tenant", "owner", "project", "workspace", "example/repo", "feat/test", BASE, "1")
    run = RunFence("builder", "run", 1, 1, 1)
    auth = MockAuthority(scope, run)
    git = MockGitProvider(scope, auth)
    git.heads[(scope.repository, scope.branch, scope.workspace_id)] = SHA
    store = MemoryCycleStore()
    tests = (
        (
            ExecutionEvidence(
                "intent", run, "test", 0, True, DIGEST, DIGEST, "", "", SHA, "unit", "receipt", False, False
            ),
        )
        if tested
        else ()
    )
    cycle = Cycle(
        "cycle",
        scope,
        run,
        Phase.COMMITTED,
        "change",
        plan=TaskPlan("plan", "change", ("unit",), 1),
        commit=CommitEvidence(BASE, SHA, DIGEST, "artifact", "commit-receipt"),
        tests=tests,
    )
    store.create(cycle)
    flow = DevelopmentWorkflow(
        runs=auth, reviewers=auth, workspaces=auth, gateway=auth, sandbox=MockSandbox(), git=git, store=store
    )
    return flow, scope, run


def sample_report() -> NtlintReport:
    finding = NtlintFinding("test-name-verifies-claim", "tests/test_a.py", 1, 2, "candidate", "warning", 0.8)
    return NtlintReport(SHA, 0, "REVIEW_REQUIRED", (finding,), 1, 0, 0, 0, 100, 0.001)


@pytest.mark.parametrize("tested", [False, True])
def test_verified_hint_is_optional_and_does_not_replace_gates(tested: bool) -> None:
    flow, scope, run = setup_cycle(tested=tested)
    observed = []

    def baseline(cycle, role):
        return ReviewVerdict(f"task-{role}", role, cycle.commit.commit_sha, True, f"review-{role}")

    def with_hint(cycle, report, role):
        observed.append((role, report.source_sha, report.findings[0].file))
        return baseline(cycle, role)

    specs = tuple(
        ReviewerCheckSpec(
            role, f"task-{role}", lambda c, r=role: baseline(c, r), lambda c, h, r=role: with_hint(c, h, r)
        )
        for role in ("functional", "security", "ui-e2e")
    )

    def loader(request_scope, request_run, target):
        assert (request_scope, request_run, target) == (scope, run, SHA)
        return sample_report()

    result = MultiReviewerRunner(flow, specs, ntlint_loader=loader).run_review_round(scope, "cycle")
    assert len(observed) == 3 and all(item[1] == SHA for item in observed)
    assert result.phase == (Phase.CODE_READY if tested else Phase.REVIEWING)
    assert len(result.reviews) == 3 and all(not verdict.findings for verdict in result.reviews)


@pytest.mark.parametrize("mode", ["stale", "incomplete", "unavailable"])
def test_stale_or_unavailable_hint_falls_back_to_independent_review(mode: str) -> None:
    flow, scope, _ = setup_cycle(tested=False)
    used = []

    def hint(cycle, report):
        used.append(report)
        return ReviewVerdict("task-functional", "functional", SHA, True, "review")

    specs = tuple(
        ReviewerCheckSpec(
            role, f"task-{role}", lambda c, r=role: ReviewVerdict(f"task-{r}", r, SHA, True, "review"), hint
        )
        for role in ("functional", "security", "ui-e2e")
    )

    def loader(_scope, _run, _sha):
        if mode == "unavailable":
            raise RuntimeError("fixture unavailable")
        return (
            replace(sample_report(), source_sha=BASE)
            if mode == "stale"
            else replace(sample_report(), status="INCOMPLETE")
        )

    result = MultiReviewerRunner(flow, specs, ntlint_loader=loader).run_review_round(scope, "cycle")
    assert not used and result.phase == Phase.REVIEWING and len(result.reviews) == 3
