"""Advanced Software Factory capabilities DEV-15..DEV-19 (BE-45..BE-49)."""

from __future__ import annotations

import hashlib
import statistics
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field


# ---------------------------------------------------------------------------
# DEV-15 (BE-45): Parallel Patch Tournament
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PatchCandidate:
    candidate_id: str
    base_sha: str
    worktree_path: str
    tests_passed: bool
    security_passed: bool
    performance_score: float
    maintainability_score: float


@dataclass(frozen=True)
class TournamentOutcome:
    base_sha: str
    winner_id: str | None
    all_failed: bool
    cleaned_worktrees: tuple[str, ...]
    scores: dict[str, float]


class ParallelPatchTournament:
    """Evaluates isolated patch candidates from an identical base SHA using a common oracle."""

    def run(
        self,
        *,
        base_sha: str,
        candidates: list[PatchCandidate],
        cleanup_worktree: Callable[[str], None] | None = None,
    ) -> TournamentOutcome:
        seen_paths: set[str] = set()
        eligible: list[tuple[float, PatchCandidate]] = []
        scores: dict[str, float] = {}

        for cand in candidates:
            if cand.base_sha != base_sha:
                raise ValueError(f"candidate {cand.candidate_id!r} base_sha mismatch: {cand.base_sha} != {base_sha}")
            if cand.worktree_path in seen_paths:
                raise ValueError(f"worktree isolation violated: duplicate path {cand.worktree_path!r}")
            seen_paths.add(cand.worktree_path)

            if not cand.tests_passed or not cand.security_passed:
                scores[cand.candidate_id] = 0.0
                continue
            composite = round(0.5 * cand.performance_score + 0.5 * cand.maintainability_score, 6)
            scores[cand.candidate_id] = composite
            eligible.append((composite, cand))

        cleaned: list[str] = []
        if not eligible:
            for cand in candidates:
                if cleanup_worktree is not None:
                    cleanup_worktree(cand.worktree_path)
                cleaned.append(cand.worktree_path)
            return TournamentOutcome(
                base_sha=base_sha,
                winner_id=None,
                all_failed=True,
                cleaned_worktrees=tuple(cleaned),
                scores=scores,
            )

        eligible.sort(key=lambda item: (-item[0], item[1].candidate_id))
        winner = eligible[0][1]
        for cand in candidates:
            if cand.candidate_id != winner.candidate_id:
                if cleanup_worktree is not None:
                    cleanup_worktree(cand.worktree_path)
                cleaned.append(cand.worktree_path)

        return TournamentOutcome(
            base_sha=base_sha,
            winner_id=winner.candidate_id,
            all_failed=False,
            cleaned_worktrees=tuple(cleaned),
            scores=scores,
        )


# ---------------------------------------------------------------------------
# DEV-16 (BE-46): Cross-Repo Development
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class RepoChangePlan:
    repo_id: str
    target_version: str
    depends_on_repos: tuple[str, ...] = ()
    approved: bool = False


@dataclass(frozen=True)
class CrossRepoIntegrationPlan:
    ordered_repos: tuple[str, ...]
    unapproved_repos: tuple[str, ...]
    ready_to_integrate: bool


class CrossRepoCoordinator:
    """Enforces per-repo ACL, dependency DAG ordering, and per-repo approval before integration."""

    def __init__(self, *, allowed_repos: frozenset[str]) -> None:
        self._allowed = allowed_repos

    def plan_integration(self, changes: list[RepoChangePlan]) -> CrossRepoIntegrationPlan:
        by_repo = {c.repo_id: c for c in changes}
        for repo_id in by_repo:
            if repo_id not in self._allowed:
                raise PermissionError(f"repo {repo_id!r} outside project ACL")

        in_deg: dict[str, int] = {r: 0 for r in by_repo}
        adj: dict[str, list[str]] = {r: [] for r in by_repo}
        for r, ch in by_repo.items():
            for dep in ch.depends_on_repos:
                if dep not in by_repo:
                    raise ValueError(f"repo {r!r} depends on missing repo {dep!r}")
                adj[dep].append(r)
                in_deg[r] += 1

        q = deque(sorted(r for r, d in in_deg.items() if d == 0))
        order: list[str] = []
        while q:
            cur = q.popleft()
            order.append(cur)
            for nxt in sorted(adj[cur]):
                in_deg[nxt] -= 1
                if in_deg[nxt] == 0:
                    q.append(nxt)
        if len(order) != len(by_repo):
            raise ValueError("cross-repo dependency graph contains a cycle")

        unapproved = tuple(r for r in order if not by_repo[r].approved)
        return CrossRepoIntegrationPlan(
            ordered_repos=tuple(order),
            unapproved_repos=unapproved,
            ready_to_integrate=len(unapproved) == 0,
        )


# ---------------------------------------------------------------------------
# DEV-17 (BE-47): Review Preference Learning
# ---------------------------------------------------------------------------
MANDATORY_QUALITY_GATES: frozenset[str] = frozenset(
    {"unit_tests", "security_scan", "mypy", "ruff", "independent_review"}
)


@dataclass(frozen=True)
class ReviewPreference:
    pref_id: str
    repo_id: str
    rule: str
    provenance_pr: str
    active: bool = True


class ReviewPreferenceLearner:
    """Learns repo-scoped review preferences without ever weakening mandatory quality gates."""

    def __init__(self) -> None:
        self._prefs: dict[str, ReviewPreference] = {}

    def record_preference(self, *, pref_id: str, repo_id: str, rule: str, provenance_pr: str) -> ReviewPreference:
        low = rule.lower()
        for gate in MANDATORY_QUALITY_GATES:
            if f"skip {gate}" in low or f"disable {gate}" in low or f"bypass {gate}" in low:
                raise PermissionError(f"review preference cannot weaken mandatory quality gate: {gate!r}")
        pref = ReviewPreference(pref_id=pref_id, repo_id=repo_id, rule=rule, provenance_pr=provenance_pr, active=True)
        self._prefs[pref_id] = pref
        return pref

    def revoke(self, pref_id: str) -> None:
        if pref_id in self._prefs:
            cur = self._prefs[pref_id]
            self._prefs[pref_id] = ReviewPreference(cur.pref_id, cur.repo_id, cur.rule, cur.provenance_pr, active=False)

    def active_for_repo(self, repo_id: str) -> list[ReviewPreference]:
        return [p for p in self._prefs.values() if p.repo_id == repo_id and p.active]


# ---------------------------------------------------------------------------
# DEV-18 (BE-48): Cloud Environment Templates
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CloudEnvTemplate:
    template_id: str
    tenant_id: str
    owner_id: str
    dependency_digest: str
    build_recipe: tuple[str, ...]
    revoked: bool = False


class CloudEnvironmentTemplateRegistry:
    """Immutable, digest-pinned environment template registry with tenant/owner ACL, quota, and GC."""

    def __init__(self, *, max_templates_per_tenant: int = 10) -> None:
        self._max_per_tenant = max_templates_per_tenant
        self._templates: dict[str, CloudEnvTemplate] = {}
        self._cache_by_digest: dict[tuple[str, str], str] = {}

    def register(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        dependency_lock_bytes: bytes,
        build_recipe: list[str],
    ) -> CloudEnvTemplate:
        digest = hashlib.sha256(dependency_lock_bytes).hexdigest()
        cached_id = self._cache_by_digest.get((tenant_id, digest))
        if cached_id and not self._templates[cached_id].revoked:
            return self._templates[cached_id]

        active_count = sum(1 for t in self._templates.values() if t.tenant_id == tenant_id and not t.revoked)
        if active_count >= self._max_per_tenant:
            raise ValueError(f"tenant {tenant_id!r} template quota exceeded ({self._max_per_tenant})")

        tid = f"envtpl-{digest[:12]}"
        tpl = CloudEnvTemplate(
            template_id=tid,
            tenant_id=tenant_id,
            owner_id=owner_id,
            dependency_digest=digest,
            build_recipe=tuple(build_recipe),
            revoked=False,
        )
        self._templates[tid] = tpl
        self._cache_by_digest[(tenant_id, digest)] = tid
        return tpl

    def resolve(self, *, template_id: str, tenant_id: str) -> CloudEnvTemplate:
        tpl = self._templates.get(template_id)
        if tpl is None or tpl.tenant_id != tenant_id or tpl.revoked:
            raise PermissionError(f"template {template_id!r} unavailable or unauthorized")
        return tpl

    def revoke_and_gc(self, *, template_id: str, tenant_id: str) -> None:
        tpl = self.resolve(template_id=template_id, tenant_id=tenant_id)
        self._templates[template_id] = CloudEnvTemplate(
            tpl.template_id, tpl.tenant_id, tpl.owner_id, tpl.dependency_digest, tpl.build_recipe, revoked=True
        )
        self._cache_by_digest.pop((tenant_id, tpl.dependency_digest), None)


# ---------------------------------------------------------------------------
# DEV-19 (BE-49): Performance Regression Guard
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BenchmarkComparison:
    passed: bool
    baseline_mean_ms: float
    candidate_mean_ms: float
    delta_pct: float
    quality_preserved: bool
    reasons: tuple[str, ...] = field(default_factory=tuple)


class PerformanceRegressionGuard:
    """Variance-aware benchmark regression guard that never trades quality for speed."""

    def __init__(self, *, max_regression_pct: float = 10.0, z_threshold: float = 2.0) -> None:
        self._max_reg_pct = max_regression_pct
        self._z = z_threshold

    def evaluate(
        self,
        *,
        baseline_ms: list[float],
        candidate_ms: list[float],
        quality_tests_passed: bool,
    ) -> BenchmarkComparison:
        if len(baseline_ms) < 2 or len(candidate_ms) < 2:
            raise ValueError("at least 2 samples required for variance-aware comparison")

        b_mean = statistics.fmean(baseline_ms)
        c_mean = statistics.fmean(candidate_ms)
        b_std = statistics.stdev(baseline_ms)
        delta_pct = ((c_mean - b_mean) / b_mean) * 100.0 if b_mean > 0 else 0.0

        reasons: list[str] = []
        if not quality_tests_passed:
            reasons.append("quality/correctness tests failed; speed improvement rejected")

        statistically_slower = (c_mean - b_mean) > (self._z * max(b_std, 1e-6))
        if delta_pct > self._max_reg_pct and statistically_slower:
            reasons.append(f"statistically significant latency regression: +{delta_pct:.2f}%")

        return BenchmarkComparison(
            passed=len(reasons) == 0,
            baseline_mean_ms=round(b_mean, 3),
            candidate_mean_ms=round(c_mean, 3),
            delta_pct=round(delta_pct, 2),
            quality_preserved=quality_tests_passed,
            reasons=tuple(reasons),
        )
