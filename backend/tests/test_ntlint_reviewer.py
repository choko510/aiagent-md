"""Optional reviewer hints never replace independent review or required tests."""

from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from aiagent_development.adaptive_testing import AdaptiveTestingGate, AdaptiveTestPlan
from aiagent_development.contracts import (
    CommitEvidence,
    Cycle,
    ExecutionEvidence,
    ExecutionRequest,
    PatchArtifact,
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


@pytest.mark.parametrize("adaptive_fails", [False, True])
def test_bounded_development_workflow_loads_ntlint_after_required_tests(tmp_path: Path, adaptive_fails: bool) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    git("init", "-b", "main")
    git("config", "user.name", "ntlint fixture")
    git("config", "user.email", "fixture@example.invalid")
    (repo / "src.py").write_text("value = 1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD")

    scope = ProjectScope("tenant", "owner", "project", "workspace", "example/repo", "main", base, "1")
    run = RunFence("builder", "run", 1, 1, 1)
    authority = MockAuthority(scope, run)
    git_port = MockGitProvider(scope, authority)
    workflow_order = []

    class TrackingSandbox(MockSandbox):
        def execute(self, request):
            evidence = super().execute(request)
            if request.intent_ref == "required-unit-test":
                assert evidence.executed and evidence.exit_code == 0 and evidence.test_id == "unit"
                workflow_order.append("required-test-execution-complete")
            return evidence

    store, sandbox = MemoryCycleStore(), TrackingSandbox()
    sandbox.source_sha = base
    workflow = DevelopmentWorkflow(
        runs=authority,
        reviewers=authority,
        workspaces=authority,
        gateway=authority,
        sandbox=sandbox,
        git=git_port,
        store=store,
    )
    report_observed, loader_calls, adaptive_observed = [], [], []

    def loader(loaded_scope, loaded_run, target_sha):
        assert loaded_scope == scope and loaded_run == run
        workflow_order.append("ntlint-artifact")
        loader_calls.append(target_sha)
        return replace(sample_report(), source_sha=target_sha)

    def verdict(cycle, report, role):
        report_observed.append((role, report.source_sha))
        return ReviewVerdict(f"task-{role}", role, cycle.commit.commit_sha, True, f"{role}-receipt")

    specs = tuple(
        ReviewerCheckSpec(
            role,
            f"task-{role}",
            lambda cycle, r=role: ReviewVerdict(f"task-{r}", r, cycle.commit.commit_sha, True, f"{r}-receipt"),
            lambda cycle, hint, r=role: verdict(cycle, hint, r),
        )
        for role in ("functional", "security", "ui-e2e")
    )
    runner = MultiReviewerRunner(workflow, specs, ntlint_loader=loader)

    class AdaptiveSandbox:
        def execute(self, request):
            return ExecutionEvidence(
                request.intent_ref,
                request.run,
                request.kind,
                0,
                True,
                DIGEST,
                request.toolchain_digest,
                "",
                "",
                request.target_commit_sha,
                request.test_id,
                "adaptive-receipt",
                False,
                False,
            )

    def adaptive_diagnostic(loaded_scope, loaded_run, target_sha):
        if adaptive_fails:
            raise RuntimeError("optional fixture unavailable")
        return loader(loaded_scope, loaded_run, target_sha)

    adaptive_gate = AdaptiveTestingGate(
        AdaptiveSandbox(), receipt_verifier=lambda _request, _evidence: True, semantic_diagnostic=adaptive_diagnostic
    )

    def build_requests(cycle):
        return (
            ExecutionRequest(
                scope, run, cycle.plan.plan_ref, "build", ("python", "-m", "compileall"), DIGEST, "build-1"
            ),
        )

    def build_patch(cycle):
        return PatchArtifact("patch-artifact", DIGEST, ("src.py",), base, scope.workspace_revision, run)

    def test_requests(cycle):
        assert cycle.commit is not None
        sandbox.source_sha = cycle.commit.commit_sha
        intent = "required-unit-test"
        sandbox.results[intent] = (True, 0, "unit")
        return (
            ExecutionRequest(
                scope,
                run,
                cycle.plan.plan_ref,
                "test",
                ("pytest", "-q", "tests/test_unit.py"),
                DIGEST,
                intent,
                test_id="unit",
                target_commit_sha=cycle.commit.commit_sha,
            ),
        )

    result = runner.run_bounded_factory(
        cycle_id="bounded-cycle",
        scope=scope,
        run=run,
        change_request_ref="change-request",
        plan=TaskPlan("plan", "change-request", ("unit",), 1),
        repo_root=repo,
        build_requests=build_requests,
        build_patch=build_patch,
        test_requests=test_requests,
        adaptive_gate=adaptive_gate,
        adaptive_plan_builder=lambda cycle: AdaptiveTestPlan(
            ("src.py",), ("tests/test_fast.py",), (), False, (), target_commit_sha=cycle.commit.commit_sha
        ),
        adaptive_toolchain_digest=DIGEST,
        adaptive_result_observer=lambda _cycle, result: adaptive_observed.append(result),
        max_repairs=0,
    )
    assert result.phase == Phase.CODE_READY and len(result.tests) == 1 and result.tests[0].test_id == "unit"
    assert loader_calls == [result.commit.commit_sha] * (1 if adaptive_fails else 2)
    assert len(adaptive_observed) == 1
    assert adaptive_observed[0].semantic_status == ("UNAVAILABLE" if adaptive_fails else "COMPLETE")
    assert adaptive_observed[0].mandatory_status == "SKIPPED" and not adaptive_observed[0].overall_passed
    assert report_observed == [(role, result.commit.commit_sha) for role in ("functional", "security", "ui-e2e")]
    assert workflow_order.index("required-test-execution-complete") < workflow_order.index("ntlint-artifact")
