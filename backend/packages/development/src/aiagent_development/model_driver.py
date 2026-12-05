"""Canonical ModelGateway + PostgresCycleStore + AutonomousDevelopmentOrchestrator execution driver.

Bridges the normal product execution path:
  Web UI / Natural Language Task
    -> Durable Task / Run (agent.tasks, agent.runs)
    -> AutonomousDevelopmentOrchestrator
    -> ModelGateway (3 independent proposals, Builder, Repair, 3 independent Reviewers)
    -> DevelopmentWorkflow (PostgresCycleStore, PostgresWorkspacePort, PostgresRunAuthority)
    -> Execution Cell (ToolGatewaySandboxAdapter / SandboxExecutionPort) & GitProviderPort
    -> CODE_READY / AWAITING_PUSH_APPROVAL persisted in PostgreSQL for UI projection.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from aiagent_core import commands, config, control
from aiagent_core.db import Database
from aiagent_domain import uuid7
from aiagent_domain.canonical import sha256_bytes, sha256_hex

from .contracts import (
    Cycle,
    ExecutionRequest,
    PatchArtifact,
    ProjectScope,
    ReviewFinding,
    ReviewVerdict,
    RunFence,
    ScopeDenied,
)
from .factory import ReviewerCheckSpec
from .orchestrator import (
    AutonomousDevelopmentOrchestrator,
    DevelopmentRunConfig,
    DevelopmentRunOutcome,
    ProposalRecord,
)
from .pg_store import PostgresCycleStore, PostgresRunAuthority, PostgresWorkspacePort
from .ports import (
    GatewayAuthorizationPort,
    GitProviderPort,
    ReviewAttestationPort,
    SandboxExecutionPort,
)
from .workflow import DevelopmentWorkflow

_UNSAFE_SECURITY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("unsafe_eval", re.compile(r"\beval\s*\(")),
    ("unsafe_exec", re.compile(r"\bexec\s*\(")),
    ("unsafe_shell_true", re.compile(r"shell\s*=\s*True")),
    ("unsafe_os_system", re.compile(r"\bos\.system\s*\(")),
)

_MODEL_CALL_PROPOSAL_ROLES: tuple[tuple[str, str], ...] = (
    ("architect", "Focus on clean modular interfaces, clear error handling, and minimal blast radius."),
    ("pragmatist", "Focus on small, testable, maintainable changes that fit the existing codebase."),
    ("security", "Focus on input validation, fail-closed boundaries, and zero unsafe dynamic execution."),
)

_REVIEW_ROLES: tuple[str, ...] = ("functional", "security", "ui-e2e")


@dataclass(frozen=True, slots=True)
class AutonomousTaskDispatchResult:
    """Result of executing an autonomous development task through the canonical product path."""

    task_id: str
    run_id: str
    outcome: DevelopmentRunOutcome


def _invoke_model_gateway_sync(
    model_gateway: Any,
    claim: control.Claim,
    *,
    model: str,
    system: str,
    user_prompt: str,
    stream: str = "main",
) -> str:
    """Invoke ModelGateway.complete(SealedModelRequest) synchronously from a worker thread."""
    from aiagent_gateways.model_gateway import SealedModelRequest  # noqa: PLC0415

    wire_payload: dict[str, Any] = {
        "claim": claim.to_wire(),
        "stream": stream,
        "system": system,
        "model": model,
        "messages": [{"kind": "user", "content": user_prompt}],
        "tools": [],
    }
    req = SealedModelRequest.from_wire(wire_payload)

    async def _call() -> dict[str, Any]:
        if hasattr(model_gateway, "complete"):
            res = model_gateway.complete(req)
            if asyncio.iscoroutine(res):
                return dict(await res)
            return dict(res)
        if hasattr(model_gateway, "call"):
            res = await model_gateway.call("model.complete", wire_payload)
            return dict(res)
        raise RuntimeError("MODEL_GATEWAY_UNWIRED")

    result = asyncio.run(_call())
    msg = result.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("content"), str):
        return str(msg["content"])
    text = result.get("text")
    if isinstance(text, str):
        return text
    content = result.get("content")
    if isinstance(content, str):
        return content
    return json.dumps(result, ensure_ascii=False)


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    """Best-effort strict JSON object extraction from a model response."""
    stripped = raw.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped).strip()
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(stripped[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


def _read_git_show_diff(repo_root: Path, commit_sha: str) -> str:
    """Read the real committed diff for `commit_sha` (never trusting self-reported summaries)."""
    git_bin = shutil.which("git")
    if not git_bin:
        return ""
    proc = subprocess.run(  # noqa: S603
        [git_bin, "-C", str(repo_root), "show", "--no-ext-diff", "--unified=3", "--format=", commit_sha],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    return proc.stdout if proc.returncode == 0 else ""


def _added_lines_from_diff(diff_text: str) -> list[tuple[str, int, str]]:
    """Extract (file_path, approx_line_no, line_text) for added lines in a unified diff."""
    out: list[tuple[str, int, str]] = []
    cur_file = ""
    cur_line = 0
    for raw in diff_text.splitlines():
        if raw.startswith("+++ b/"):
            cur_file = raw[6:].strip()
        elif raw.startswith("@@ "):
            m = re.search(r"\+(\d+)", raw)
            cur_line = int(m.group(1)) if m else 1
        elif raw.startswith("+") and not raw.startswith("+++"):
            out.append((cur_file, cur_line, raw[1:]))
            cur_line += 1
        elif not raw.startswith("-"):
            cur_line += 1
    return out


def generate_proposals_via_model_gateway(
    *,
    model_gateway: Any,
    claim: control.Claim,
    model: str,
    goal: str,
    repository: str,
    branch: str,
) -> tuple[ProposalRecord, ProposalRecord, ProposalRecord]:
    """Generate 3 independent development proposals through ModelGateway."""
    records: list[ProposalRecord] = []
    for idx, (role, guidance) in enumerate(_MODEL_CALL_PROPOSAL_ROLES, start=1):
        raw = _invoke_model_gateway_sync(
            model_gateway,
            claim,
            model=model,
            system=f"You are an independent {role} proposer. {guidance} Return JSON with summary, approach, risks.",
            user_prompt=json.dumps(
                {"stage": "proposal", "role": role, "repository": repository, "branch": branch, "goal": goal},
                ensure_ascii=False,
            ),
        )
        obj = _extract_json_object(raw) or {}
        summary = str(obj.get("summary") or raw.strip()[:240] or f"{role} proposal for {goal}")
        approach = str(obj.get("approach") or summary)
        raw_risks = obj.get("risks")
        risks = (
            tuple(str(r) for r in raw_risks if str(r).strip()) if isinstance(raw_risks, list) else ("review_required",)
        )
        records.append(
            ProposalRecord(
                proposal_id=f"proposal-{idx}-{role}",
                author_role=role,
                summary=summary,
                approach=approach,
                risks=risks,
            )
        )
    return (records[0], records[1], records[2])


def generate_patch_via_model_gateway(
    *,
    model_gateway: Any,
    claim: control.Claim,
    model: str,
    goal: str,
    repo_root: Path,
    cycle: Cycle,
    is_repair: bool,
) -> PatchArtifact:
    """Invoke ModelGateway as Builder/Repairer and materialize a real PatchArtifact against `repo_root`."""
    open_findings: list[dict[str, Any]] = []
    if is_repair and cycle.commit is not None:
        for rev in cycle.reviews:
            if rev.target_sha != cycle.commit.commit_sha:
                continue
            for f in rev.findings:
                if f.severity in ("P0", "P1") and f.status in ("OPEN", "UNVERIFIED"):
                    open_findings.append(
                        {
                            "role": rev.reviewer_role,
                            "finding_id": f.finding_id,
                            "severity": f.severity,
                            "status": f.status,
                        }
                    )

    payload = {
        "stage": "repair" if is_repair else "build",
        "round": cycle.round_number,
        "goal": goal,
        "openFindings": open_findings,
    }
    raw = _invoke_model_gateway_sync(
        model_gateway,
        claim,
        model=model,
        system=(
            "You are the Builder in an isolated development workflow. "
            'Return JSON: {"files": {"relative/path.py": "file content"}, "summary": "..."}.'
        ),
        user_prompt=json.dumps(payload, ensure_ascii=False),
    )
    obj = _extract_json_object(raw)
    if obj is None or not isinstance(obj.get("files"), dict) or not obj["files"]:
        raise ValueError("BUILDER_PATCH_EMPTY_OR_INVALID_JSON")

    changed_files: list[str] = []
    canonical_parts: list[str] = []
    resolved_root = repo_root.resolve()
    for rel_path, content in sorted(obj["files"].items()):
        rel = str(rel_path).replace("\\", "/").lstrip("/")
        if not rel or ".." in Path(rel).parts or Path(rel).is_absolute():
            raise ScopeDenied(f"unsafe patch path: {rel_path}")
        dest = (resolved_root / rel).resolve()
        if not str(dest).startswith(str(resolved_root)):
            raise ScopeDenied(f"patch escapes repository root: {rel_path}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(str(content), encoding="utf-8")
        changed_files.append(rel)
        canonical_parts.append(f"--- {rel}\n{content}\n")

    diff_bytes = "".join(canonical_parts).encode("utf-8")
    tag = "repair" if is_repair else "build"
    parent_sha = cycle.commit.commit_sha if cycle.commit is not None else cycle.scope.base_sha
    return PatchArtifact(
        artifact_ref=f"patch:{cycle.cycle_id}:{tag}:r{cycle.round_number}",
        diff_sha256=sha256_bytes(diff_bytes),
        paths=tuple(changed_files),
        parent_sha=parent_sha,
        workspace_revision=cycle.scope.workspace_revision,
        run=cycle.run,
    )


def build_model_gateway_reviewers(
    *,
    model_gateway: Any,
    claim: control.Claim,
    model: str,
    repo_root: Path,
    required_tests: Sequence[str],
) -> tuple[ReviewerCheckSpec, ...]:
    """Build 3 independent Reviewers backed by ModelGateway + real git diff + real test evidence."""
    specs: list[ReviewerCheckSpec] = []
    req_set = set(required_tests)

    for role in _REVIEW_ROLES:
        reviewer_task_id = f"rev-{role}-{claim.task_id[:12]}"

        def _make_evaluator(rev_role: str, rev_tid: str) -> Callable[[Cycle], ReviewVerdict]:
            def _evaluate(cycle: Cycle) -> ReviewVerdict:
                commit_sha = cycle.commit.commit_sha if cycle.commit is not None else cycle.scope.base_sha
                if cycle.commit is None:
                    return ReviewVerdict(
                        reviewer_task_id=rev_tid,
                        reviewer_role=rev_role,
                        target_sha=commit_sha,
                        passed=False,
                        evidence_ref=f"review:{rev_role}:no-commit",
                        findings=(
                            ReviewFinding(
                                finding_id=f"{rev_role}-no-commit",
                                severity="P0",
                                status="OPEN",
                            ),
                        ),
                    )
                diff_text = _read_git_show_diff(repo_root, commit_sha)
                tests_for_sha = [t for t in cycle.tests if t.source_commit_sha == commit_sha]
                findings: list[ReviewFinding] = []

                # Deterministic non-bypassable ground-truth checks per role:
                if rev_role == "functional":
                    passed_ids = {t.test_id for t in tests_for_sha if t.exit_code == 0 and t.test_id}
                    missing = sorted(req_set - passed_ids)
                    failed = [t for t in tests_for_sha if t.exit_code != 0]
                    if missing:
                        findings.append(
                            ReviewFinding(
                                finding_id=f"func-missing-tests-{commit_sha[:8]}",
                                severity="P1",
                                status="OPEN",
                            )
                        )
                    for ft in failed:
                        findings.append(
                            ReviewFinding(
                                finding_id=f"func-failed-{ft.test_id or ft.intent_ref}",
                                severity="P1",
                                status="OPEN",
                            )
                        )
                elif rev_role == "security":
                    for _fpath, line_no, line_txt in _added_lines_from_diff(diff_text):
                        for pat_name, pat in _UNSAFE_SECURITY_PATTERNS:
                            if pat.search(line_txt):
                                findings.append(
                                    ReviewFinding(
                                        finding_id=f"sec-{pat_name}-{commit_sha[:8]}-{line_no}",
                                        severity="P1",
                                        status="OPEN",
                                    )
                                )

                # Independent ModelGateway review grounded in the actual diff & test results:
                raw = _invoke_model_gateway_sync(
                    model_gateway,
                    claim,
                    model=model,
                    system=(
                        f"You are an independent {rev_role} code reviewer. "
                        "Inspect the actual git diff and test evidence. "
                        'Return JSON: {"findings": [{"finding_id": "...", "severity": "P0|P1|P2"}]} '
                        'or {"findings": []}.'
                    ),
                    user_prompt=json.dumps(
                        {
                            "stage": "review",
                            "role": rev_role,
                            "commitSha": commit_sha,
                            "round": cycle.round_number,
                            "diff": diff_text[:8000],
                            "tests": [
                                {"id": t.test_id, "exitCode": t.exit_code, "sha": t.source_commit_sha}
                                for t in tests_for_sha
                            ],
                        },
                        ensure_ascii=False,
                    ),
                )
                obj = _extract_json_object(raw) or {}
                existing_ids = {f.finding_id for f in findings}
                for idx, item in enumerate(obj.get("findings") or []):
                    if not isinstance(item, dict):
                        continue
                    sev = str(item.get("severity") or "P2").upper()
                    if sev not in ("P0", "P1", "P2", "P3"):
                        sev = "P2"
                    fid = str(item.get("finding_id") or f"{rev_role}-mgw-{commit_sha[:8]}-{idx}")
                    if fid in existing_ids:
                        continue
                    existing_ids.add(fid)
                    findings.append(ReviewFinding(finding_id=fid, severity=sev, status="OPEN"))
                has_blocking = any(f.severity in ("P0", "P1") and f.status in ("OPEN", "UNVERIFIED") for f in findings)
                return ReviewVerdict(
                    reviewer_task_id=rev_tid,
                    reviewer_role=rev_role,
                    target_sha=commit_sha,
                    passed=not has_blocking,
                    evidence_ref=f"review:{rev_role}:{commit_sha[:12]}:r{cycle.round_number}",
                    findings=tuple(findings),
                )

            return _evaluate

        specs.append(
            ReviewerCheckSpec(
                role=role,
                reviewer_task_id=reviewer_task_id,
                evaluator=_make_evaluator(role, reviewer_task_id),
            )
        )
    return tuple(specs)


def run_autonomous_development_task(
    *,
    db_api: Database,
    db_runtime: Database,
    db_dev: Database,
    scope: ProjectScope,
    goal: str,
    model: str,
    model_gateway: Any,
    git_port: GitProviderPort,
    sandbox_port: SandboxExecutionPort,
    review_attestation: ReviewAttestationPort,
    gateway_auth: GatewayAuthorizationPort,
    repo_root: Path,
    required_tests: Sequence[str] = ("unit-tests",),
    build_argv: Sequence[str] = ("python3", "-m", "py_compile"),
    test_argv: Sequence[str] = ("python3", "-m", "unittest", "discover", "-s", "tests"),
    toolchain_digest: str | None = None,
    max_repairs: int = 2,
    max_cost_micro_usd: int = 500_000,
    deadline_seconds: int = 900,
    resource_governor: Any | None = None,
    worker_ref: str = "dev-orchestrator-worker",
    cycle_id: str | None = None,
    claim_override: control.Claim | None = None,
    sandbox_port_factory: Callable[[control.Claim], SandboxExecutionPort] | None = None,
) -> AutonomousTaskDispatchResult:
    """Execute the full normal Autonomous Development path over durable PG Task/Run, ModelGateway, and Cell."""
    if config.profile() == "production":
        raise ScopeDenied("PRODUCTION_DEVELOPMENT_DISABLED")

    if claim_override is not None:
        claim = claim_override
        task_id = claim.task_id
        run_id = claim.run_id
    else:
        submitted = commands.submit_task(
            db_api,
            commands.Scope(scope.tenant_id, scope.owner_user_id, scope.workspace_id),
            goal,
            model=model,
        )
        task_id = str(submitted["taskId"])
        run_id = str(submitted["runId"])
        claim = control.claim_run(db_runtime, scope.tenant_id, run_id, worker_ref)

    run_fence = RunFence(
        task_id=claim.task_id,
        run_id=claim.run_id,
        goal_revision=claim.goal_revision,
        lease_epoch=claim.lease_epoch,
        restore_incarnation=claim.restore_incarnation,
        worker_ref=claim.worker_ref,
    )
    eff_sandbox = sandbox_port_factory(claim) if sandbox_port_factory is not None else sandbox_port

    workflow = DevelopmentWorkflow(
        runs=PostgresRunAuthority(db_dev),
        reviewers=review_attestation,
        workspaces=PostgresWorkspacePort(db_dev),
        gateway=gateway_auth,
        sandbox=eff_sandbox,
        git=git_port,
        store=PostgresCycleStore(db_dev),
    )
    reviewers = build_model_gateway_reviewers(
        model_gateway=model_gateway,
        claim=claim,
        model=model,
        repo_root=repo_root,
        required_tests=required_tests,
    )
    orchestrator = AutonomousDevelopmentOrchestrator(
        workflow=workflow,
        reviewer_specs=reviewers,
        resource_governor=resource_governor,
    )

    proposals = generate_proposals_via_model_gateway(
        model_gateway=model_gateway,
        claim=claim,
        model=model,
        goal=goal,
        repository=scope.repository,
        branch=scope.branch,
    )

    eff_cycle_id = cycle_id or uuid7()
    deadline_utc = (datetime.now(UTC) + timedelta(seconds=max(30, deadline_seconds))).isoformat().replace("+00:00", "Z")
    run_cfg = DevelopmentRunConfig(
        project_id=scope.project_id,
        workspace_id=scope.workspace_id,
        repository=scope.repository,
        branch=scope.branch,
        base_sha=scope.base_sha,
        goal=goal,
        max_cost_micro_usd=max_cost_micro_usd,
        deadline_utc=deadline_utc,
        max_repairs=max_repairs,
    )
    req_test_tuple = tuple(required_tests)
    build_cmd = tuple(build_argv)
    test_cmd = tuple(test_argv)
    tc_digest = toolchain_digest or sha256_hex({"build": list(build_cmd), "test": list(test_cmd)})

    def _build_requests(c: Cycle) -> tuple[ExecutionRequest, ...]:
        sha = c.commit.commit_sha if c.commit is not None else scope.base_sha
        plan_ref = c.plan.plan_ref if c.plan is not None else f"plan:{c.cycle_id}"
        return (
            ExecutionRequest(
                project=scope,
                run=run_fence,
                plan_ref=plan_ref,
                kind="build",
                argv=build_cmd,
                toolchain_digest=tc_digest,
                intent_ref=f"build:{c.cycle_id}:r{c.round_number}",
                target_commit_sha=sha,
                snapshot_revision=(int(scope.workspace_revision) if scope.workspace_revision.isdecimal() else 1)
                + max(0, c.round_number - 1),
            ),
        )

    def _test_requests(c: Cycle) -> tuple[ExecutionRequest, ...]:
        sha = c.commit.commit_sha if c.commit is not None else scope.base_sha
        plan_ref = c.plan.plan_ref if c.plan is not None else f"plan:{c.cycle_id}"
        return tuple(
            ExecutionRequest(
                project=scope,
                run=run_fence,
                plan_ref=plan_ref,
                kind="test",
                argv=test_cmd,
                toolchain_digest=tc_digest,
                intent_ref=f"test:{c.cycle_id}:r{c.round_number}:{tid}",
                test_id=tid,
                target_commit_sha=sha,
                snapshot_revision=(int(scope.workspace_revision) if scope.workspace_revision.isdecimal() else 1)
                + max(1, c.round_number),
            )
            for tid in req_test_tuple
        )

    outcome = orchestrator.run_cycle(
        cycle_id=eff_cycle_id,
        config_spec=run_cfg,
        scope=scope,
        run=run_fence,
        change_request_ref=f"task:{task_id}:{sha256_hex(goal)[:12]}",
        proposals=proposals,
        selected_strategy=f"synthesized:{proposals[0].author_role}+{proposals[2].author_role}",
        required_tests=req_test_tuple,
        repo_root=repo_root,
        build_requests=_build_requests,
        build_patch=lambda c: generate_patch_via_model_gateway(
            model_gateway=model_gateway,
            claim=claim,
            model=model,
            goal=goal,
            repo_root=repo_root,
            cycle=c,
            is_repair=False,
        ),
        test_requests=_test_requests,
        repair_patch=lambda c: generate_patch_via_model_gateway(
            model_gateway=model_gateway,
            claim=claim,
            model=model,
            goal=goal,
            repo_root=repo_root,
            cycle=c,
            is_repair=True,
        ),
    )
    return AutonomousTaskDispatchResult(task_id=task_id, run_id=run_id, outcome=outcome)
