"""Wave 6 Gate tests: DEV-15..DEV-19 Advanced Software Factory (BE-45..BE-49)."""

from __future__ import annotations

import pytest

from aiagent_development.advanced_factory import (
    CloudEnvironmentTemplateRegistry,
    CrossRepoCoordinator,
    ParallelPatchTournament,
    PatchCandidate,
    PerformanceRegressionGuard,
    RepoChangePlan,
    ReviewPreferenceLearner,
)


def test_dev15_parallel_patch_tournament_isolation_winner_and_all_fail_stop() -> None:
    t = ParallelPatchTournament()
    cleaned: list[str] = []

    out = t.run(
        base_sha="abc123",
        candidates=[
            PatchCandidate(
                "c1",
                "abc123",
                "/wt/1",
                tests_passed=True,
                security_passed=True,
                performance_score=0.8,
                maintainability_score=0.9,
            ),
            PatchCandidate(
                "c2",
                "abc123",
                "/wt/2",
                tests_passed=True,
                security_passed=True,
                performance_score=0.7,
                maintainability_score=0.7,
            ),
            PatchCandidate(
                "c3",
                "abc123",
                "/wt/3",
                tests_passed=False,
                security_passed=True,
                performance_score=1.0,
                maintainability_score=1.0,
            ),
        ],
        cleanup_worktree=cleaned.append,
    )
    assert out.winner_id == "c1" and out.all_failed is False
    assert set(cleaned) == {"/wt/2", "/wt/3"}

    # All-fail safe stop
    all_fail = t.run(
        base_sha="abc123",
        candidates=[
            PatchCandidate(
                "c1",
                "abc123",
                "/wt/a",
                tests_passed=True,
                security_passed=False,
                performance_score=1.0,
                maintainability_score=1.0,
            ),
        ],
    )
    assert all_fail.winner_id is None and all_fail.all_failed is True

    # Mismatched Base SHA rejected
    with pytest.raises(ValueError, match="base_sha mismatch"):
        t.run(
            base_sha="abc123",
            candidates=[PatchCandidate("c1", "stale999", "/wt/a", True, True, 1.0, 1.0)],
        )


def test_dev16_cross_repo_acl_dag_order_and_per_repo_approval() -> None:
    coord = CrossRepoCoordinator(allowed_repos=frozenset({"repo-core", "repo-api"}))
    with pytest.raises(PermissionError, match="ACL"):
        coord.plan_integration([RepoChangePlan("repo-other", "1.0.0", approved=True)])

    plan = coord.plan_integration(
        [
            RepoChangePlan("repo-api", "2.0.0", depends_on_repos=("repo-core",), approved=False),
            RepoChangePlan("repo-core", "2.0.0", approved=True),
        ]
    )
    assert plan.ordered_repos == ("repo-core", "repo-api")
    assert plan.unapproved_repos == ("repo-api",)
    assert plan.ready_to_integrate is False


def test_dev17_review_preference_learning_never_weakens_mandatory_gates() -> None:
    learner = ReviewPreferenceLearner()
    with pytest.raises(PermissionError, match="mandatory quality gate"):
        learner.record_preference(
            pref_id="p-bad", repo_id="r1", rule="skip security_scan on hotfix", provenance_pr="PR#1"
        )

    ok = learner.record_preference(
        pref_id="p-1", repo_id="r1", rule="prefer dataclasses over dict", provenance_pr="PR#2"
    )
    assert len(learner.active_for_repo("r1")) == 1
    learner.revoke(ok.pref_id)
    assert learner.active_for_repo("r1") == []


def test_dev18_cloud_env_templates_digest_cache_acl_and_revoke() -> None:
    reg = CloudEnvironmentTemplateRegistry(max_templates_per_tenant=2)
    t1 = reg.register(tenant_id="t1", owner_id="u1", dependency_lock_bytes=b"lock-v1", build_recipe=["uv sync"])
    t1_cached = reg.register(tenant_id="t1", owner_id="u1", dependency_lock_bytes=b"lock-v1", build_recipe=["uv sync"])
    assert t1.template_id == t1_cached.template_id

    with pytest.raises(PermissionError, match="unauthorized"):
        reg.resolve(template_id=t1.template_id, tenant_id="t2")

    reg.revoke_and_gc(template_id=t1.template_id, tenant_id="t1")
    with pytest.raises(PermissionError, match="unavailable"):
        reg.resolve(template_id=t1.template_id, tenant_id="t1")


def test_dev19_performance_regression_guard_variance_and_quality_preservation() -> None:
    guard = PerformanceRegressionGuard(max_regression_pct=10.0, z_threshold=2.0)

    # Statistically significant regression caught
    reg = guard.evaluate(
        baseline_ms=[100.0, 101.0, 99.0], candidate_ms=[125.0, 126.0, 124.0], quality_tests_passed=True
    )
    assert reg.passed is False and reg.delta_pct > 10.0

    # Faster but broken quality rejected
    bad_q = guard.evaluate(baseline_ms=[100.0, 101.0], candidate_ms=[50.0, 51.0], quality_tests_passed=False)
    assert bad_q.passed is False and bad_q.quality_preserved is False

    # Genuine improvement passes
    good = guard.evaluate(baseline_ms=[100.0, 101.0, 99.0], candidate_ms=[95.0, 96.0, 94.0], quality_tests_passed=True)
    assert good.passed is True
