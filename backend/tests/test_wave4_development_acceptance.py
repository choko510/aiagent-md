"""Wave 4 AI-10 Autonomous Development / Endless Run Acceptance Tests (DEV-T01..DEV-T05).

Verifies DEV-01..DEV-08 over real local Git repositories, isolated subprocess command
execution, canonical DevelopmentWorkflow / MultiReviewerRunner / CampaignController,
ResourceGovernor drain protection, Preview verification, and production Git hard-off.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from aiagent_automation.campaign import (
    CampaignController,
    CampaignPlan,
    CampaignState,
    FakeClock,
    Rejected,
    ResultState,
    StopPolicy,
)
from aiagent_automation.campaign import (
    Phase as CampaignPhase,
)
from aiagent_automation.store import SqliteHarnessStore
from aiagent_core.resources import (
    RESOURCE_PROFILES,
    CgroupSnapshot,
    ProcessResourceSnapshot,
    ResourceGovernor,
    ResourceSnapshot,
)
from aiagent_development.browser_debugger import DebugReport
from aiagent_development.contracts import (
    CommitEvidence,
    Cycle,
    EffectUnknown,
    ExecutionEvidence,
    ExecutionRequest,
    InvalidEvidence,
    PatchArtifact,
    Phase,
    ProjectScope,
    ReviewFinding,
    ReviewVerdict,
    RunFence,
    ScopeDenied,
    StaleReference,
    StateConflict,
)
from aiagent_development.factory import ReviewerCheckSpec
from aiagent_development.orchestrator import (
    AutonomousDevelopmentOrchestrator,
    BoundedWorkScheduler,
    DevelopmentRunConfig,
    ExpertAdvisorAdvice,
    ProposalRecord,
    assert_adaptive_tests_do_not_replace_required,
    assert_demo_approval_not_push_authority,
    prepare_push_preflight,
    synthesize_proposals,
    verify_preview_observation,
)
from aiagent_development.workflow import DevelopmentWorkflow
from aiagent_domain import sha256_hex

_TOOLCHAIN_DIGEST = "a" * 64


# ---------------------------------------------------------------------------
# Local real-Git & isolated-cell test harness (no mock success for Git/tests)
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_mini_app_repo(tmp_path: Path, branch: str = "feat/mini-calc") -> tuple[Path, Path, str]:
    """Create a real local bare remote + working repo with a tiny Python app."""
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare")

    work = tmp_path / "mini-app"
    work.mkdir()
    _git(work, "init")
    _git(work, "config", "user.name", "Wave4 Tester")
    _git(work, "config", "user.email", "wave4@example.invalid")
    _git(work, "checkout", "-b", branch)

    (work / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (work / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\n\n"
        "class TestCalc(unittest.TestCase):\n"
        "    def test_add(self) -> None:\n"
        "        self.assertEqual(add(2, 3), 5)\n\n"
        "if __name__ == '__main__':\n"
        "    unittest.main()\n",
        encoding="utf-8",
    )
    _git(work, "add", "calc.py", "test_calc.py")
    _git(work, "commit", "-m", "initial mini app")
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "-u", "origin", branch)
    base_sha = _git(work, "rev-parse", "HEAD")
    return work, bare, base_sha


class _InMemoryCycleStore:
    def __init__(self) -> None:
        self._cycles: dict[tuple[str, str], Cycle] = {}
        self._diffs: set[tuple[str, str]] = set()

    def create(self, cycle: Cycle) -> None:
        key = (cycle.scope.tenant_id, cycle.cycle_id)
        if key in self._cycles:
            raise StateConflict("cycle exists")
        self._cycles[key] = cycle

    def load(self, scope: ProjectScope, cycle_id: str) -> Cycle:
        c = self._cycles.get((scope.tenant_id, cycle_id))
        if c is None or c.scope.owner_user_id != scope.owner_user_id:
            raise ScopeDenied("cycle not found or wrong owner")
        return c

    def save(self, old: Cycle, updated: Cycle) -> None:
        key = (old.scope.tenant_id, old.cycle_id)
        cur = self._cycles.get(key)
        if cur is None or cur.version != old.version:
            raise StateConflict("CAS conflict")
        self._cycles[key] = updated

    def save_with_diff_claim(self, old: Cycle, updated: Cycle, diff_sha256: str) -> None:
        dkey = (old.scope.tenant_id, diff_sha256)
        if dkey in self._diffs:
            raise StateConflict("duplicate diff claim")
        self.save(old, updated)
        self._diffs.add(dkey)


class _StrictRunAuthority:
    def __init__(self, expected_run: RunFence) -> None:
        self._expected = expected_run

    def assert_current(self, scope: ProjectScope, run: RunFence) -> None:
        if run != self._expected:
            raise ScopeDenied("stale run fence")


class _StrictWorkspacePort:
    def __init__(self, expected_scope: ProjectScope) -> None:
        self._expected = expected_scope

    def assert_scope(self, scope: ProjectScope) -> None:
        if (scope.tenant_id, scope.owner_user_id, scope.workspace_id) != (
            self._expected.tenant_id,
            self._expected.owner_user_id,
            self._expected.workspace_id,
        ):
            raise ScopeDenied("workspace scope mismatch")


class _StrictReviewAttestation:
    def assert_verified(self, scope: ProjectScope, builder_run: RunFence, verdict: ReviewVerdict) -> None:
        if verdict.reviewer_task_id == builder_run.task_id:
            raise ScopeDenied("builder cannot self-review")


class _GatedGateway:
    def __init__(self, *, allow_push: bool = False, allow_pr: bool = False) -> None:
        self.allow_push = allow_push
        self.allow_pr = allow_pr
        self.ops: list[tuple[str, str, str]] = []

    def require_operation(
        self, scope: ProjectScope, run: RunFence, operation: str, target_sha: str, intent_ref: str
    ) -> None:
        if operation == "git.push" and not self.allow_push:
            raise ScopeDenied("UNAPPROVED_EXTERNAL_PUSH")
        if operation == "git.pull_request.create" and not self.allow_pr:
            raise ScopeDenied("UNAPPROVED_EXTERNAL_PR")
        self.ops.append((operation, target_sha, intent_ref))


class _RealLocalSubprocessCell:
    """Executes real commands in the local isolated repo directory and issues signed receipts."""

    def __init__(self, repo_root: Path) -> None:
        self._repo_root = repo_root
        self.executed_commands: list[tuple[str, tuple[str, ...]]] = []

    def execute(self, request: ExecutionRequest) -> ExecutionEvidence:
        self.executed_commands.append((request.kind, request.argv))
        proc = subprocess.run(
            list(request.argv),
            cwd=self._repo_root,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        head_sha = _git(self._repo_root, "rev-parse", "HEAD")
        body = f"{proc.stdout}\n{proc.stderr}".encode()
        digest = hashlib.sha256(body).hexdigest()
        return ExecutionEvidence(
            intent_ref=request.intent_ref,
            run=request.run,
            kind=request.kind,
            exit_code=proc.returncode,
            executed=True,
            artifact_sha256=digest,
            toolchain_digest=request.toolchain_digest,
            stdout=proc.stdout[:1024],
            stderr=proc.stderr[:1024],
            source_commit_sha=head_sha,
            test_id=request.test_id,
            receipt_ref=f"cell-receipt:{digest[:16]}",
            timed_out=False,
            truncated=False,
            snapshot_revision=request.snapshot_revision,
        )


class _RealLocalGitProvider:
    """Commits real file edits onto the local Git repository and supports bare-repo fixture push."""

    def __init__(self, repo_root: Path, *, inject_unknown_on_commit: bool = False) -> None:
        self._repo_root = repo_root
        self.inject_unknown_on_commit = inject_unknown_on_commit
        self.pending_patches: dict[str, dict[str, str]] = {}
        self.committed_by_intent: dict[str, CommitEvidence] = {}
        self.push_calls: int = 0

    def stage_file_edits(self, artifact_ref: str, files: dict[str, str]) -> PatchArtifact:
        raise NotImplementedError

    def head(self, scope: ProjectScope) -> str:
        return _git(self._repo_root, "rev-parse", "HEAD")

    def commit_patch(
        self,
        scope: ProjectScope,
        patch: PatchArtifact,
        expected_parent_sha: str,
        intent_ref: str,
        message: str,
    ) -> CommitEvidence:
        if self.head(scope) != expected_parent_sha:
            raise StaleReference("HEAD moved")
        edits = self.pending_patches[patch.artifact_ref]
        for rel_path, content in edits.items():
            target = self._repo_root / rel_path
            target.write_text(content, encoding="utf-8")
            _git(self._repo_root, "add", rel_path)
        _git(self._repo_root, "commit", "-m", message)
        new_sha = _git(self._repo_root, "rev-parse", "HEAD")
        ev = CommitEvidence(
            parent_sha=expected_parent_sha,
            commit_sha=new_sha,
            diff_sha256=patch.diff_sha256,
            artifact_ref=patch.artifact_ref,
            receipt_ref=f"git-commit:{new_sha[:16]}",
        )
        self.committed_by_intent[intent_ref] = ev
        if self.inject_unknown_on_commit:
            raise EffectUnknown("simulated SIGKILL / response lost after commit")
        return ev

    def recover_commit(
        self, scope: ProjectScope, cycle_id: str, patch: PatchArtifact, intent_ref: str
    ) -> CommitEvidence | None:
        return self.committed_by_intent.get(intent_ref)

    def push(self, scope: ProjectScope, head_sha: str, intent_ref: str) -> str:
        self.push_calls += 1
        _git(self._repo_root, "push", "origin", scope.branch)
        return f"git-push-fixture:{head_sha[:16]}"

    def create_pr(self, scope: ProjectScope, head_sha: str, intent_ref: str) -> str:
        return f"fixture-pr:{scope.repository}:{scope.branch}:{head_sha[:12]}"


def _make_proposals() -> tuple[ProposalRecord, ProposalRecord, ProposalRecord]:
    return (
        ProposalRecord("prop-1", "architect", "Add safe division helper", "Pure function with ZeroDivisionError guard"),
        ProposalRecord("prop-2", "security", "Validate integer inputs", "Explicit type check and zero check"),
        ProposalRecord("prop-3", "qa", "Add unit tests for divide", "Cover normal and zero-division cases"),
    )


def _make_pressure_governor(usage_ratio: float) -> ResourceGovernor:
    prof = RESOURCE_PROFILES["development-core-2g"]
    limit_bytes = 2 * 1024 * 1024 * 1024
    current_bytes = int(limit_bytes * usage_ratio)

    def _snap() -> ResourceSnapshot:
        return ResourceSnapshot(
            captured_at_epoch=time.time(),
            cgroup=CgroupSnapshot(
                available=True,
                version="v2",
                memory_current_bytes=current_bytes,
                memory_max_bytes=limit_bytes,
                pids_current=4,
                pids_max=128,
            ),
            process=ProcessResourceSnapshot(pid=1, rss_bytes=current_bytes // 4, open_fds=16, child_processes=0),
            host_mem_total_bytes=8 * 1024 * 1024 * 1024,
            host_mem_available_bytes=4 * 1024 * 1024 * 1024,
            memory_source="cgroup_v2",
            observed_ram_limit_bytes=limit_bytes,
        )

    gov = ResourceGovernor(prof, snapshot_provider=_snap)
    for _ in range(prof.sustained_samples + 1):
        gov.evaluate()
    return gov


# ---------------------------------------------------------------------------
# DEV-T01: Real local Git repo -> isolated Cell build/test -> 3-role review ->
#          P1 repair -> re-test on new SHA -> diff/receipt -> awaiting push approval
# ---------------------------------------------------------------------------


def test_dev_t01_end_to_end_local_git_cell_review_repair_and_awaiting_approval(tmp_path: Path) -> None:
    repo_root, _bare, base_sha = _init_mini_app_repo(tmp_path)
    scope = ProjectScope(
        tenant_id="t-w4",
        owner_user_id="owner-1",
        project_id="proj-mini-calc",
        workspace_id="ws-1",
        repository="org/mini-calc",
        branch="feat/mini-calc",
        base_sha=base_sha,
        workspace_revision="1",
    )
    run = RunFence(task_id="task-builder-1", run_id="run-1", goal_revision=1, lease_epoch=1, restore_incarnation=0)
    cfg = DevelopmentRunConfig(
        project_id="proj-mini-calc",
        workspace_id="ws-1",
        repository="org/mini-calc",
        branch="feat/mini-calc",
        base_sha=base_sha,
        goal="Add safe divide(a, b) with zero guard and unit tests",
        constraints=("No external network", "Preserve add()"),
        max_cost_micro_usd=2_000_000,
        max_repairs=2,
        max_concurrent_tasks=3,
    )

    store = _InMemoryCycleStore()
    cell = _RealLocalSubprocessCell(repo_root)
    git_prov = _RealLocalGitProvider(repo_root)
    gw = _GatedGateway(allow_push=False, allow_pr=False)
    wf = DevelopmentWorkflow(
        runs=_StrictRunAuthority(run),
        reviewers=_StrictReviewAttestation(),
        workspaces=_StrictWorkspacePort(scope),
        gateway=gw,
        sandbox=cell,
        git=git_prov,
        store=store,
    )

    # Expert advisor must NEVER grant execution authority
    with pytest.raises(ScopeDenied):
        ExpertAdvisorAdvice("adv-bad", "security", ("Use guard",), grants_authority=True)
    advisor = ExpertAdvisorAdvice("adv-1", "security", ("Reject divisor == 0 explicitly",))

    # Proposal synthesis requires exactly 3 independent proposals
    with pytest.raises(InvalidEvidence):
        synthesize_proposals(_make_proposals()[:2], selected_strategy="s", required_tests=("unit-calc",))

    def _build_requests(c: Cycle) -> tuple[ExecutionRequest, ...]:
        assert c.plan is not None
        return (
            ExecutionRequest(
                project=scope,
                run=run,
                plan_ref=c.plan.plan_ref,
                kind="build",
                argv=(sys.executable, "-m", "py_compile", "calc.py"),
                toolchain_digest=_TOOLCHAIN_DIGEST,
                intent_ref=f"build:r{c.round_number}",
            ),
        )

    def _build_patch(c: Cycle) -> PatchArtifact:
        # Round 1: intentionally missing zero-division ValueError (triggers security P1)
        code = (
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def divide(a: int, b: int) -> float:\n    return a / b\n"
        )
        tests = (
            "import unittest\nfrom calc import add, divide\n\n"
            "class TestCalc(unittest.TestCase):\n"
            "    def test_add(self) -> None:\n        self.assertEqual(add(2, 3), 5)\n"
            "    def test_divide(self) -> None:\n        self.assertEqual(divide(10, 2), 5.0)\n\n"
            "if __name__ == '__main__':\n    unittest.main()\n"
        )
        art_ref = f"patch:r{c.round_number}:v1"
        git_prov.pending_patches[art_ref] = {"calc.py": code, "test_calc.py": tests}
        return PatchArtifact(
            artifact_ref=art_ref,
            diff_sha256=sha256_hex({"code": code, "tests": tests}),
            paths=("calc.py", "test_calc.py"),
            parent_sha=c.commit.commit_sha if c.commit else scope.base_sha,
            workspace_revision=scope.workspace_revision,
            run=run,
        )

    def _repair_patch(c: Cycle) -> PatchArtifact:
        # Round 2: fixes P1 finding with explicit ZeroDivision guard + unit test
        code = (
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def divide(a: int, b: int) -> float:\n"
            "    if b == 0:\n        raise ValueError('divisor must be non-zero')\n"
            "    return a / b\n"
        )
        tests = (
            "import unittest\nfrom calc import add, divide\n\n"
            "class TestCalc(unittest.TestCase):\n"
            "    def test_add(self) -> None:\n        self.assertEqual(add(2, 3), 5)\n"
            "    def test_divide(self) -> None:\n        self.assertEqual(divide(10, 2), 5.0)\n"
            "    def test_divide_zero(self) -> None:\n"
            "        with self.assertRaises(ValueError):\n            divide(10, 0)\n\n"
            "if __name__ == '__main__':\n    unittest.main()\n"
        )
        art_ref = f"patch:r{c.round_number}:v2"
        git_prov.pending_patches[art_ref] = {"calc.py": code, "test_calc.py": tests}
        return PatchArtifact(
            artifact_ref=art_ref,
            diff_sha256=sha256_hex({"code": code, "tests": tests}),
            paths=("calc.py", "test_calc.py"),
            parent_sha=c.commit.commit_sha if c.commit else scope.base_sha,
            workspace_revision=scope.workspace_revision,
            run=run,
        )

    def _test_requests(c: Cycle) -> tuple[ExecutionRequest, ...]:
        assert c.plan is not None and c.commit is not None
        return (
            ExecutionRequest(
                project=scope,
                run=run,
                plan_ref=c.plan.plan_ref,
                kind="test",
                argv=(sys.executable, "-m", "unittest", "test_calc.py"),
                toolchain_digest=_TOOLCHAIN_DIGEST,
                intent_ref=f"test:r{c.round_number}",
                test_id="unit-calc",
                target_commit_sha=c.commit.commit_sha,
            ),
        )

    def _review_security(c: Cycle) -> ReviewVerdict:
        assert c.commit is not None
        has_guard = "divisor must be non-zero" in (repo_root / "calc.py").read_text(encoding="utf-8")
        findings = () if has_guard else (ReviewFinding("SEC-P1-01", "P1", "OPEN"),)
        return ReviewVerdict(
            reviewer_task_id="task-rev-sec",
            reviewer_role="security",
            target_sha=c.commit.commit_sha,
            passed=has_guard,
            evidence_ref=f"rev-sec-r{c.round_number}",
            findings=findings,
        )

    reviewers = (
        ReviewerCheckSpec(
            "functional",
            "task-rev-func",
            lambda c: ReviewVerdict(
                "task-rev-func", "functional", c.commit.commit_sha, True, f"rev-func-r{c.round_number}", ()
            ),  # type: ignore[union-attr]
        ),
        ReviewerCheckSpec("security", "task-rev-sec", _review_security),
        ReviewerCheckSpec(
            "ui-e2e",
            "task-rev-ui",
            lambda c: ReviewVerdict(
                "task-rev-ui", "ui-e2e", c.commit.commit_sha, True, f"rev-ui-r{c.round_number}", ()
            ),  # type: ignore[union-attr]
        ),
    )

    orch = AutonomousDevelopmentOrchestrator(workflow=wf, reviewer_specs=reviewers)
    outcome = orch.run_cycle(
        cycle_id="cyc-t01",
        config_spec=cfg,
        scope=scope,
        run=run,
        change_request_ref="cr:mini-calc-divide",
        proposals=_make_proposals(),
        selected_strategy="Implement guarded divide() with full unittest coverage",
        required_tests=("unit-calc",),
        repo_root=repo_root,
        build_requests=_build_requests,
        build_patch=_build_patch,
        test_requests=_test_requests,
        repair_patch=_repair_patch,
        advisor=advisor,
        cost_tracker=lambda: 250_000,
    )

    assert outcome.final_status == "AWAITING_PUSH_APPROVAL"
    assert outcome.cycle.phase == Phase.CODE_READY
    assert outcome.cycle.round_number == 2  # Round 1 failed P1 security -> Round 2 repaired & passed
    assert outcome.cycle.commit is not None
    assert outcome.cycle.commit.commit_sha != base_sha
    assert len(outcome.cycle.tests) == 1
    assert outcome.cycle.tests[0].executed is True
    assert outcome.cycle.tests[0].exit_code == 0
    assert outcome.cycle.tests[0].source_commit_sha == outcome.cycle.commit.commit_sha
    assert len(outcome.cycle.reviews) == 3
    assert {r.reviewer_role for r in outcome.cycle.reviews} == {"functional", "security", "ui-e2e"}
    assert all(r.passed and r.target_sha == outcome.cycle.commit.commit_sha for r in outcome.cycle.reviews)
    assert outcome.preflight is not None
    assert outcome.preflight.approval_required is True
    assert outcome.preflight.credential_mode == "LOCAL_FIXTURE"
    assert outcome.preflight.head_sha == outcome.cycle.commit.commit_sha
    assert git_prov.push_calls == 0  # NEVER pushed without explicit approval
    assert any(ev.kind == "PUSH_PREFLIGHT_READY" for ev in outcome.events)

    # Adaptive tests must never substitute required tests (DEV-03)
    with pytest.raises(InvalidEvidence):
        assert_adaptive_tests_do_not_replace_required(
            required_tests=("unit-calc",),
            executed_required_test_ids=(),
            adaptive_test_ids=("unit-calc",),
        )


# ---------------------------------------------------------------------------
# DEV-T02: Preview observation/verification, demo version mismatch, cross-owner,
#          private-network forbidden, unapproved external push rejected
# ---------------------------------------------------------------------------


def test_dev_t02_preview_verification_and_authority_boundaries(tmp_path: Path) -> None:
    repo_root, _bare, base_sha = _init_mini_app_repo(tmp_path)
    demo_digest = "b" * 64
    stale_digest = "c" * 64
    good_report = DebugReport(
        commit_sha=base_sha,
        source_url_redacted="http://127.0.0.1:4173/demo",
        console_errors=(),
        network_errors=(),
        layout_issues=(),
        status="VERIFIED",
    )

    verified = verify_preview_observation(
        cycle_id="cyc-t02",
        expected_commit_sha=base_sha,
        expected_owner_user_id="owner-1",
        actual_owner_user_id="owner-1",
        attested_port=4173,
        expected_demo_digest=demo_digest,
        approved_demo_digest=demo_digest,
        report=good_report,
    )
    assert verified.passed is True

    # Console error detected -> passed is False
    bad_console = DebugReport(
        commit_sha=base_sha,
        source_url_redacted="http://127.0.0.1:4173/demo",
        console_errors=("Uncaught TypeError: x is undefined",),
        network_errors=(),
        layout_issues=(),
        status="OPEN",
    )
    failed_obs = verify_preview_observation(
        cycle_id="cyc-t02",
        expected_commit_sha=base_sha,
        expected_owner_user_id="owner-1",
        actual_owner_user_id="owner-1",
        attested_port=4173,
        expected_demo_digest=demo_digest,
        approved_demo_digest=demo_digest,
        report=bad_console,
    )
    assert failed_obs.passed is False

    # Demo version/hash mismatch -> rejected
    with pytest.raises(StaleReference, match="DEMO_VERSION_DIGEST_MISMATCH"):
        verify_preview_observation(
            cycle_id="cyc-t02",
            expected_commit_sha=base_sha,
            expected_owner_user_id="owner-1",
            actual_owner_user_id="owner-1",
            attested_port=4173,
            expected_demo_digest=demo_digest,
            approved_demo_digest=stale_digest,
            report=good_report,
        )

    # Cross-owner access -> rejected
    with pytest.raises(ScopeDenied, match="PREVIEW_OWNER_MISMATCH"):
        verify_preview_observation(
            cycle_id="cyc-t02",
            expected_commit_sha=base_sha,
            expected_owner_user_id="owner-1",
            actual_owner_user_id="owner-2",
            attested_port=4173,
            expected_demo_digest=demo_digest,
            approved_demo_digest=demo_digest,
            report=good_report,
        )

    # Private network / non-attested port -> rejected (DEV-04)
    private_net_report = DebugReport(
        commit_sha=base_sha,
        source_url_redacted="http://192.168.1.50:4173/admin",
        console_errors=(),
        network_errors=(),
        layout_issues=(),
        status="VERIFIED",
    )
    with pytest.raises(ScopeDenied, match="PREVIEW_PRIVATE_NETWORK_FORBIDDEN"):
        verify_preview_observation(
            cycle_id="cyc-t02",
            expected_commit_sha=base_sha,
            expected_owner_user_id="owner-1",
            actual_owner_user_id="owner-1",
            attested_port=4173,
            expected_demo_digest=demo_digest,
            approved_demo_digest=demo_digest,
            report=private_net_report,
        )

    # Demo approval MUST NOT authorize Git push or deploy
    for op in ("git.push", "git.pull_request.create", "deploy"):
        with pytest.raises(ScopeDenied, match="DEMO_APPROVAL_CANNOT_AUTHORIZE"):
            assert_demo_approval_not_push_authority(approval_kind="DEMO_APPROVAL", target_operation=op)

    # Unapproved external push via workflow is rejected
    scope = ProjectScope("t-w4", "owner-1", "proj-2", "ws-1", "org/mini-calc", "feat/mini-calc", base_sha, "1")
    run = RunFence("task-2", "run-2", 1, 1, 0)
    store = _InMemoryCycleStore()
    gw = _GatedGateway(allow_push=False)
    git_prov = _RealLocalGitProvider(repo_root)
    wf = DevelopmentWorkflow(
        runs=_StrictRunAuthority(run),
        reviewers=_StrictReviewAttestation(),
        workspaces=_StrictWorkspacePort(scope),
        gateway=gw,
        sandbox=_RealLocalSubprocessCell(repo_root),
        git=git_prov,
        store=store,
    )
    # Build minimal CODE_READY cycle via orchestrator, then assert unapproved push raises ScopeDenied
    cfg = DevelopmentRunConfig("proj-2", "ws-1", "org/mini-calc", "feat/mini-calc", base_sha, "noop change")
    orch = AutonomousDevelopmentOrchestrator(
        workflow=wf,
        reviewer_specs=(
            ReviewerCheckSpec(
                "functional", "r-f", lambda c: ReviewVerdict("r-f", "functional", c.commit.commit_sha, True, "rf", ())
            ),  # type: ignore[union-attr]
            ReviewerCheckSpec(
                "security", "r-s", lambda c: ReviewVerdict("r-s", "security", c.commit.commit_sha, True, "rs", ())
            ),  # type: ignore[union-attr]
            ReviewerCheckSpec(
                "ui-e2e", "r-u", lambda c: ReviewVerdict("r-u", "ui-e2e", c.commit.commit_sha, True, "ru", ())
            ),  # type: ignore[union-attr]
        ),
    )

    def _patch(c: Cycle) -> PatchArtifact:
        txt = "def add(a: int, b: int) -> int:\n    return int(a) + int(b)\n"
        git_prov.pending_patches["p-t02"] = {"calc.py": txt}
        return PatchArtifact("p-t02", sha256_hex({"txt": txt}), ("calc.py",), base_sha, "1", run)

    orch.run_cycle(
        cycle_id="cyc-push-deny",
        config_spec=cfg,
        scope=scope,
        run=run,
        change_request_ref="cr:t02",
        proposals=_make_proposals(),
        selected_strategy="tighten int add",
        required_tests=("unit-calc",),
        repo_root=repo_root,
        build_requests=lambda c: (
            ExecutionRequest(
                scope,
                run,
                c.plan.plan_ref,
                "build",
                (sys.executable, "-m", "py_compile", "calc.py"),
                _TOOLCHAIN_DIGEST,
                "b1",
            ),  # type: ignore[union-attr]
        ),
        build_patch=_patch,
        test_requests=lambda c: (
            ExecutionRequest(
                scope,
                run,
                c.plan.plan_ref,
                "test",
                (sys.executable, "-m", "unittest", "test_calc.py"),
                _TOOLCHAIN_DIGEST,
                "t1",
                test_id="unit-calc",
                target_commit_sha=c.commit.commit_sha,
            ),  # type: ignore[union-attr]
        ),
    )
    with pytest.raises(ScopeDenied, match="UNAPPROVED_EXTERNAL_PUSH"):
        wf.push(scope, "cyc-push-deny", intent_ref="push-1")
    assert git_prov.push_calls == 0


# ---------------------------------------------------------------------------
# DEV-T03: SIGKILL / Stop / Budget Exceeded / UNKNOWN recovery without double execution
# ---------------------------------------------------------------------------


def test_dev_t03_stop_budget_exceeded_and_unknown_commit_reconciliation(tmp_path: Path) -> None:
    repo_root, _bare, base_sha = _init_mini_app_repo(tmp_path)
    scope = ProjectScope("t-w4", "owner-1", "proj-3", "ws-1", "org/mini-calc", "feat/mini-calc", base_sha, "1")
    run = RunFence("task-3", "run-3", 1, 1, 0)
    store = _InMemoryCycleStore()
    gw = _GatedGateway()
    cell = _RealLocalSubprocessCell(repo_root)
    git_prov = _RealLocalGitProvider(repo_root, inject_unknown_on_commit=True)
    wf = DevelopmentWorkflow(
        runs=_StrictRunAuthority(run),
        reviewers=_StrictReviewAttestation(),
        workspaces=_StrictWorkspacePort(scope),
        gateway=gw,
        sandbox=cell,
        git=git_prov,
        store=store,
    )
    reviewers = (
        ReviewerCheckSpec(
            "functional", "r-f", lambda c: ReviewVerdict("r-f", "functional", c.commit.commit_sha, True, "rf", ())
        ),  # type: ignore[union-attr]
        ReviewerCheckSpec(
            "security", "r-s", lambda c: ReviewVerdict("r-s", "security", c.commit.commit_sha, True, "rs", ())
        ),  # type: ignore[union-attr]
        ReviewerCheckSpec(
            "ui-e2e", "r-u", lambda c: ReviewVerdict("r-u", "ui-e2e", c.commit.commit_sha, True, "ru", ())
        ),  # type: ignore[union-attr]
    )
    orch = AutonomousDevelopmentOrchestrator(workflow=wf, reviewer_specs=reviewers)

    # 1) Budget exceeded -> BLOCKED immediately, zero sandbox commands executed
    cfg_budget = DevelopmentRunConfig(
        "proj-3", "ws-1", "org/mini-calc", "feat/mini-calc", base_sha, "budget test", max_cost_micro_usd=100
    )
    out_budget = orch.run_cycle(
        cycle_id="cyc-budget",
        config_spec=cfg_budget,
        scope=scope,
        run=run,
        change_request_ref="cr:budget",
        proposals=_make_proposals(),
        selected_strategy="s",
        required_tests=("unit-calc",),
        repo_root=repo_root,
        build_requests=lambda c: (),
        build_patch=lambda c: PatchArtifact("p", "d" * 64, ("calc.py",), base_sha, "1", run),
        test_requests=lambda c: (),
        cost_tracker=lambda: 150,
    )
    assert out_budget.final_status == "BLOCKED"
    assert out_budget.cycle.phase == Phase.BLOCKED
    assert len(cell.executed_commands) == 0

    # 2) Explicit stop request -> BLOCKED immediately
    out_stop = orch.run_cycle(
        cycle_id="cyc-stop",
        config_spec=cfg_budget,
        scope=scope,
        run=run,
        change_request_ref="cr:stop",
        proposals=_make_proposals(),
        selected_strategy="s",
        required_tests=("unit-calc",),
        repo_root=repo_root,
        build_requests=lambda c: (),
        build_patch=lambda c: PatchArtifact("p", "e" * 64, ("calc.py",), base_sha, "1", run),
        test_requests=lambda c: (),
        stop_requested=lambda: True,
    )
    assert out_stop.final_status == "BLOCKED"
    assert out_stop.cycle.phase == Phase.BLOCKED

    # 3) SIGKILL / response lost during git.commit -> UNKNOWN_EXTERNAL_EFFECT -> no blind retry -> reconcile recovers
    wf.create("cyc-unk", scope, run, "cr:unk")
    from aiagent_development.contracts import TaskPlan

    wf.plan(scope, "cyc-unk", TaskPlan("plan-unk", "cr:unk", ("unit-calc",), 1))
    wf.execute(
        scope,
        "cyc-unk",
        ExecutionRequest(
            scope, run, "plan-unk", "build", (sys.executable, "-m", "py_compile", "calc.py"), _TOOLCHAIN_DIGEST, "b-unk"
        ),
    )
    txt = "def add(a: int, b: int) -> int:\n    return a + b + 0\n"
    git_prov.pending_patches["patch-unk"] = {"calc.py": txt}
    patch = PatchArtifact("patch-unk", sha256_hex({"txt": txt}), ("calc.py",), base_sha, "1", run)
    wf.submit_patch(scope, "cyc-unk", patch, repo_root)

    with pytest.raises(EffectUnknown):
        wf.commit(scope, "cyc-unk", message="sigkill commit", intent_ref="commit-unk-1")

    loaded = store.load(scope, "cyc-unk")
    assert loaded.phase == Phase.UNKNOWN_EXTERNAL_EFFECT
    # Blind retry MUST be rejected
    with pytest.raises(StateConflict):
        wf.commit(scope, "cyc-unk", message="sigkill commit retry", intent_ref="commit-unk-1")
    # Reconcile recovers the single real commit without creating a second commit
    before_count = int(_git(repo_root, "rev-list", "--count", "HEAD"))
    recovered = wf.reconcile_commit(scope, "cyc-unk")
    after_count = int(_git(repo_root, "rev-list", "--count", "HEAD"))
    assert recovered.phase == Phase.COMMITTED
    assert recovered.commit is not None
    assert before_count == after_count  # Zero duplicate commits


# ---------------------------------------------------------------------------
# DEV-T04: Bounded Campaign independent tasks, parking, stop, distinct SHA count,
#          dedup, and ResourceGovernor memory pressure drain protection
# ---------------------------------------------------------------------------


class _AcceptAllVerifier:
    def passes(self, *, campaign_id: str, cycle_id: str, evidence_refs: list[str], quality_gate_ref: str) -> bool:
        return bool(evidence_refs and quality_gate_ref)


class _RecordingQueue:
    def __init__(self) -> None:
        self.dispatched: list[tuple[str, str, int]] = []

    def request_run(
        self, *, tenant_id: str, campaign_id: str, cycle_id: str, dedupe_key: str, control_version: int
    ) -> bool:
        self.dispatched.append((cycle_id, dedupe_key, control_version))
        return True


def test_dev_t04_bounded_campaign_parallel_park_dedup_and_pressure_drain(tmp_path: Path) -> None:
    clock = FakeClock(datetime(2026, 12, 6, 10, 0, tzinfo=UTC))
    store = SqliteHarnessStore(tmp_path / "campaign.sqlite3")
    queue = _RecordingQueue()
    draining_gov = _make_pressure_governor(0.90)  # DRAINING

    policy = StopPolicy(
        max_cycles=5,
        deadline_utc=(clock.now() + timedelta(hours=2)).isoformat(),
        max_cost_micro_usd=5_000,
        max_tokens=50_000,
        max_tool_calls=50,
        target_count=2,
        max_concurrent_cycles=3,
        daily_cost_limit_micro_usd=3_000,
    )
    plan = CampaignPlan(
        campaign_id="camp-w4",
        tenant_id="t-w4",
        goal_revision="1",
        policy=policy,
        cost_per_cycle=500,
        tokens_per_cycle=5_000,
        tools_per_cycle=5,
        goal_text="Deliver 2 independent verified features",
    )

    # Under DRAINING memory pressure, dispatch_pending must hold safely without corrupting outbox
    ctrl_draining = CampaignController(store, clock, queue, _AcceptAllVerifier(), resource_governor=draining_gov)
    ctrl_draining.create(plan, "feat-1")
    assert ctrl_draining.dispatch_pending("camp-w4") == 0
    assert len(queue.dispatched) == 0
    assert store.read("camp-w4").state == CampaignState.ACTIVE

    # Once pressure clears (NORMAL), dispatch proceeds cleanly
    normal_gov = _make_pressure_governor(0.20)
    ctrl = CampaignController(store, clock, queue, _AcceptAllVerifier(), resource_governor=normal_gov)
    assert ctrl.dispatch_pending("camp-w4") == 1
    assert len(queue.dispatched) == 1

    # Park feat-1 (awaiting user decision) and run independent feat-2 & feat-3
    ctrl.park_cycle("camp-w4", "camp-w4:1", reason="WAITING_USER_DESIGN_CHOICE", expected_control_version=1)
    c2 = ctrl.reserve_parallel_cycle("camp-w4", "feat-2", expected_control_version=1)
    c3 = ctrl.reserve_parallel_cycle("camp-w4", "feat-3", expected_control_version=1)
    assert c2 == "camp-w4:2" and c3 == "camp-w4:3"
    assert ctrl.dispatch_pending("camp-w4") == 2

    # Parked cycle cannot be admitted until unparked
    with pytest.raises(Rejected, match="CYCLE_PARKED"):
        ctrl.admit_cycle("camp-w4", "camp-w4:1", expected_control_version=1)

    # Complete feat-2 with verified SHA-1
    sha_1 = "1" * 40
    sha_2 = "2" * 40
    ctrl.admit_cycle("camp-w4", "camp-w4:2", 1)
    ctrl.advance("camp-w4", "camp-w4:2", CampaignPhase.PLAN, CampaignPhase.EXECUTE, 1)
    ctrl.advance("camp-w4", "camp-w4:2", CampaignPhase.EXECUTE, CampaignPhase.VERIFY, 1)
    res2 = ctrl.complete_cycle(
        "camp-w4",
        "camp-w4:2",
        claimed_success=True,
        evidence_refs=["ev-2"],
        quality_gate_ref="gate-2",
        cost_micro_usd=400,
        tokens=2_000,
        tools=3,
        next_work_item_id="feat-4",
        expected_control_version=1,
        verified_commit_sha=sha_1,
    )
    assert res2 == ResultState.VERIFIED
    assert ctrl.view("camp-w4")["completedCount"] == 1

    # Duplicate commit SHA on feat-3 MUST NOT double-count towards target_count=2
    ctrl.admit_cycle("camp-w4", "camp-w4:3", 1)
    ctrl.advance("camp-w4", "camp-w4:3", CampaignPhase.PLAN, CampaignPhase.EXECUTE, 1)
    ctrl.advance("camp-w4", "camp-w4:3", CampaignPhase.EXECUTE, CampaignPhase.VERIFY, 1)
    res3 = ctrl.complete_cycle(
        "camp-w4",
        "camp-w4:3",
        claimed_success=True,
        evidence_refs=["ev-3"],
        quality_gate_ref="gate-3",
        cost_micro_usd=400,
        tokens=2_000,
        tools=3,
        next_work_item_id=None,
        expected_control_version=1,
        verified_commit_sha=sha_1,  # same SHA as feat-2!
    )
    assert res3 == ResultState.VERIFIED
    assert ctrl.view("camp-w4")["completedCount"] == 1  # Deduplicated!

    # Complete feat-4 with distinct SHA-2 -> reaches target_count=2 -> TARGET_REACHED
    ctrl.control("camp-w4", "RESUME", expected_control_version=1)
    ver = store.read("camp-w4").control_version
    ctrl.admit_cycle("camp-w4", "camp-w4:4", ver)
    ctrl.advance("camp-w4", "camp-w4:4", CampaignPhase.PLAN, CampaignPhase.EXECUTE, ver)
    ctrl.advance("camp-w4", "camp-w4:4", CampaignPhase.EXECUTE, CampaignPhase.VERIFY, ver)
    ctrl.complete_cycle(
        "camp-w4",
        "camp-w4:4",
        claimed_success=True,
        evidence_refs=["ev-4"],
        quality_gate_ref="gate-4",
        cost_micro_usd=400,
        tokens=2_000,
        tools=3,
        expected_control_version=ver,
        verified_commit_sha=sha_2,
    )
    view = ctrl.view("camp-w4")
    assert view["completedCount"] == 2
    assert view["state"] == str(CampaignState.TARGET_REACHED)

    # Scheduler also respects bounded concurrency=3 and parking
    sched = BoundedWorkScheduler(max_concurrent=3, resource_governor=normal_gov)
    sched.submit("w1")
    sched.submit("w2", depends_on=("w1",))
    sched.submit("w3")
    sched.submit("w4")
    sched.park("w1", reason="AWAITING_APPROVAL")
    claimed = sched.claim_next_ready()
    assert claimed == ["w3", "w4"]  # w2 stays queued (depends on parked w1), independent w3/w4 run


# ---------------------------------------------------------------------------
# DEV-T05: Fixture vs live GitHub PR boundary, production Git hard-off and
#          protected branch rejection, independent of optional offline diagnostics
# ---------------------------------------------------------------------------


def test_dev_t05_production_git_hard_off_and_fixture_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root, _bare, base_sha = _init_mini_app_repo(tmp_path, branch="feat/disposable-target")
    scope = ProjectScope("t-w4", "owner-1", "proj-5", "ws-1", "org/mini-calc", "feat/disposable-target", base_sha, "1")
    run = RunFence("task-5", "run-5", 1, 1, 0)
    commit_sha = "f" * 40
    patch = PatchArtifact("p-5", "a" * 64, ("calc.py",), base_sha, "1", run)
    commit = CommitEvidence(base_sha, commit_sha, "a" * 64, "p-5", "rcpt-5")
    cycle = Cycle("cyc-5", scope, run, Phase.CODE_READY, "cr:5", patch=patch, commit=commit)

    # 1) No live GitHub credential -> explicitly LOCAL_FIXTURE, pr_verified_live=False
    monkeypatch.delenv("AIAGENT_LIVE_GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    pf_fixture = prepare_push_preflight(scope=scope, cycle=cycle)
    assert pf_fixture.credential_mode == "LOCAL_FIXTURE"
    assert pf_fixture.pr_verified_live is False
    assert pf_fixture.approval_required is True

    # 2) User-approved disposable target + live credential -> LIVE_USER_APPROVED (still approval_required=True)
    pf_live = prepare_push_preflight(
        scope=scope,
        cycle=cycle,
        has_live_github_credential=True,
        user_approved_disposable_target=True,
    )
    assert pf_live.credential_mode == "LIVE_USER_APPROVED"
    assert pf_live.approval_required is True

    # 3) Protected branch (main) -> ALWAYS rejected
    main_scope = ProjectScope("t-w4", "owner-1", "proj-5", "ws-1", "org/mini-calc", "main", base_sha, "1")
    with pytest.raises(ScopeDenied, match="PROTECTED_BRANCH_PUSH_FORBIDDEN"):
        prepare_push_preflight(scope=main_scope, cycle=cycle)

    # 4) Production Git hard-off -> ALWAYS rejected without separate approval
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    with pytest.raises(ScopeDenied, match="PRODUCTION_GIT_HARD_OFF"):
        prepare_push_preflight(scope=scope, cycle=cycle)

    # ToolGateway also enforces production Git hard-off
    from aiagent_gateways.tool_gateway import ToolGateway

    with pytest.raises(ValueError, match="Git commit requires verified production isolation"):
        ToolGateway(db=None, executors={}, sentinel=None, development_git_enabled=True)  # type: ignore[arg-type]

    # The development-only ntlint runtime stays unavailable in production,
    # independently of the Git credential and push preflight checks above.
    from aiagent_core.config import ConfigError
    from aiagent_gateways.ntlint_configured_runtime import configured_ntlint_runtime

    monkeypatch.delenv("AIAGENT_NTLINT_DRY_RUN_ENABLED", raising=False)
    assert configured_ntlint_runtime(None) is None
    monkeypatch.setenv("AIAGENT_NTLINT_DRY_RUN_ENABLED", "1")
    with pytest.raises(ConfigError, match="unavailable in production"):
        configured_ntlint_runtime(None)
