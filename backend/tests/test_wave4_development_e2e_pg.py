"""W4-DEV-P1-01 End-to-End tests for the normal Autonomous Development product execution path.

Exercises the complete chain on real PostgreSQL 16 + real ModelGateway + real local Git + real unittest:
  Web UI API (`POST /v1/development/projects`, `POST /v1/development/cycles`)
    -> Durable Task / Run (`agent.tasks`, `agent.runs`)
    -> `run_autonomous_development_task` -> `AutonomousDevelopmentOrchestrator`
    -> `ModelGateway` (3 independent proposals -> Builder -> 3 independent Reviewers -> Repair -> Re-review)
    -> `DevelopmentWorkflow` (`PostgresCycleStore`, `PostgresWorkspacePort`, `PostgresRunAuthority`)
    -> Real local Git commit + real Python test execution with signed receipt
    -> `CODE_READY` / `AWAITING_PUSH_APPROVAL` persisted in PostgreSQL
    -> UI projection (`GET /v1/development/cycles/{cycle_id}`, `GET /v1/tasks/{task_id}`).
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from aiagent_api.app import create_app
from aiagent_core import admin, control
from aiagent_core.db import Database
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
)
from aiagent_development.model_driver import (
    build_model_gateway_reviewers,
    run_autonomous_development_task,
)
from aiagent_development.ports import (
    GatewayAuthorizationPort,
    GitProviderPort,
    ReviewAttestationPort,
    SandboxExecutionPort,
)
from aiagent_domain import uuid7
from aiagent_domain.canonical import sha256_bytes, sha256_hex
from aiagent_gateways.model_gateway import ModelGateway, Route
from aiagent_gateways.providers import Capability, FakeModelProvider, ProviderEvent
from fastapi.testclient import TestClient


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_sample_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "feat/autonomous")
    _git(repo, "config", "user.email", "dev-e2e@example.local")
    _git(repo, "config", "user.name", "Dev E2E")
    (repo / "calc.py").write_text("def add(a: float, b: float) -> float:\n    return a + b\n", encoding="utf-8")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\n\nclass TestCalc(unittest.TestCase):\n"
        "    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD")


class _LocalGitAuthority(GitProviderPort):
    """Real local Git commit adapter bound to repo_root + canonical PG receipt chain (no remote push)."""

    def __init__(self, repo_root: Path, db_owner: Database | None = None) -> None:
        self._repo = repo_root
        self._db_owner = db_owner
        self._binding_id: str | None = None
        self._binding_generation: int = 0

    def head(self, scope: ProjectScope) -> str:
        del scope
        return _git(self._repo, "rev-parse", "HEAD")

    def commit_patch(
        self,
        scope: ProjectScope,
        patch: PatchArtifact,
        expected_head_sha: str,
        intent_ref: str,
        message: str,
    ) -> CommitEvidence:
        cur = _git(self._repo, "rev-parse", "HEAD")
        if cur != expected_head_sha:
            raise AssertionError(f"base SHA mismatch: {cur} != {expected_head_sha}")
        _git(self._repo, "add", *patch.paths)
        _git(self._repo, "commit", "-m", message)
        new_sha = _git(self._repo, "rev-parse", "HEAD")
        if self._db_owner is None:
            return CommitEvidence(
                commit_sha=new_sha,
                parent_sha=expected_head_sha,
                artifact_ref=patch.artifact_ref,
                diff_sha256=patch.diff_sha256,
                receipt_ref=f"git-receipt:{new_sha[:12]}",
            )
        import hashlib
        import secrets

        from psycopg.types.json import Jsonb

        cycle_id = intent_ref.split(":")[1] if ":" in intent_ref else uuid7()
        intent_id = uuid7()
        attempt_id = uuid7()
        op_id = uuid7()
        receipt_id = uuid7()
        effect_key = f"git-commit:{cycle_id}:{patch.artifact_ref}"
        req_sha = sha256_hex({"intent": intent_ref, "patch": patch.artifact_ref, "sha": new_sha})
        body_bytes = json.dumps(
            {
                "commit": new_sha,
                "parent": expected_head_sha,
                "patch_id": patch.artifact_ref,
                "patch_sha256": patch.diff_sha256,
            },
            sort_keys=True,
        ).encode("utf-8")
        proof_bytes = secrets.token_bytes(64)
        body_sha = hashlib.sha256(body_bytes).hexdigest()
        proof_sha = hashlib.sha256(proof_bytes).hexdigest()
        receipt_ref = f"git:{receipt_id}"
        with self._db_owner.tx(tenant=scope.tenant_id) as c:
            if self._binding_id is None:
                self._binding_id = uuid7()
                self._binding_generation = 1
                c.execute(
                    "INSERT INTO agent.repository_bindings(tenant_id, id, owner_user_id, workspace_id,"
                    " repository_ref, approved_branch, approved_commit, workspace_revision, generation, approval_ref)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,1,'dev-e2e-approval')",
                    (
                        scope.tenant_id,
                        self._binding_id,
                        scope.owner_user_id,
                        scope.workspace_id,
                        scope.repository,
                        scope.branch,
                        expected_head_sha,
                        int(scope.workspace_revision) if scope.workspace_revision.isdecimal() else 1,
                    ),
                )
            else:
                self._binding_generation += 1
                c.execute(
                    "UPDATE agent.repository_bindings"
                    " SET approved_commit=%s, workspace_revision=workspace_revision+1, generation=generation+1"
                    " WHERE tenant_id=%s AND id=%s",
                    (expected_head_sha, scope.tenant_id, self._binding_id),
                )
            plan_row = c.execute(
                "SELECT cycle_json->'plan'->>'plan_ref' AS plan_ref FROM agent.dev_cycles WHERE tenant_id=%s AND id=%s",
                (scope.tenant_id, cycle_id),
            ).fetchone()
            plan_ref = str(plan_row["plan_ref"]) if plan_row and plan_row["plan_ref"] else "plan:e2e"
            nonce = secrets.token_bytes(12)
            ct = secrets.token_bytes(32)
            c.execute(
                "INSERT INTO agent.git_patch_artifacts(tenant_id, id, owner_user_id, workspace_id, binding_id,"
                " binding_generation, cycle_id, task_id, run_id, parent_sha, diff_sha256, paths, byte_length,"
                " key_id, nonce, ciphertext) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,16,'k1',%s,%s)",
                (
                    scope.tenant_id,
                    patch.artifact_ref,
                    scope.owner_user_id,
                    scope.workspace_id,
                    self._binding_id,
                    self._binding_generation,
                    cycle_id,
                    patch.run.task_id,
                    patch.run.run_id,
                    expected_head_sha,
                    patch.diff_sha256,
                    list(patch.paths),
                    nonce,
                    ct,
                ),
            )
            c.execute(
                "INSERT INTO agent.tool_intents(tenant_id, id, task_id, run_id, tool_key, invocation_key,"
                " request_sha256, safe_arguments_json, risk_class, goal_revision, status_code, stream)"
                " VALUES (%s,%s,%s,%s,'git.commit',%s,%s,%s,'external_irreversible',%s,'CONFIRMED','main')",
                (
                    scope.tenant_id,
                    intent_id,
                    patch.run.task_id,
                    patch.run.run_id,
                    intent_ref,
                    req_sha,
                    Jsonb({"patchId": patch.artifact_ref}),
                    patch.run.goal_revision,
                ),
            )
            c.execute(
                "INSERT INTO agent.tool_attempts(tenant_id, id, tool_intent_id, attempt_no, fence_token,"
                " worker_ref, run_lease_epoch, status_code) VALUES (%s,%s,%s,1,1,%s,%s,'CONFIRMED')",
                (scope.tenant_id, attempt_id, intent_id, patch.run.worker_ref, patch.run.lease_epoch),
            )
            c.execute(
                "INSERT INTO agent.approval_records(tenant_id, id, tool_intent_id, task_id, run_id, owner_user_id,"
                " tool_key, request_sha256, goal_revision, safe_summary, decision_code, expires_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,'git.commit',%s,%s,'dev e2e git commit','APPROVED',"
                " now() + interval '10 minutes')",
                (
                    scope.tenant_id,
                    uuid7(),
                    intent_id,
                    patch.run.task_id,
                    patch.run.run_id,
                    scope.owner_user_id,
                    req_sha,
                    patch.run.goal_revision,
                ),
            )
            c.execute(
                "INSERT INTO agent.side_effect_records(tenant_id, id, tool_intent_id, effect_key, request_sha256,"
                " outcome_code, attempt_fence, external_receipt_ref) VALUES (%s,%s,%s,%s,%s,'CONFIRMED',1,%s)",
                (scope.tenant_id, uuid7(), intent_id, effect_key, req_sha, receipt_ref),
            )
            c.execute(
                "INSERT INTO agent.git_operations(tenant_id, id, intent_id, attempt_id, effect_key, binding_id,"
                " binding_generation, patch_id, branch, parent_sha, patch_sha256, cycle_id, plan_ref,"
                " request_sha256, state) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'RECEIPT_PERSISTED')",
                (
                    scope.tenant_id,
                    op_id,
                    intent_id,
                    attempt_id,
                    effect_key,
                    self._binding_id,
                    self._binding_generation,
                    patch.artifact_ref,
                    scope.branch,
                    expected_head_sha,
                    patch.diff_sha256,
                    cycle_id,
                    plan_ref,
                    req_sha,
                ),
            )
            c.execute(
                "INSERT INTO agent.git_operation_receipts(tenant_id, operation_id, receipt_id, body, proof,"
                " body_sha256, proof_sha256) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (scope.tenant_id, op_id, receipt_id, body_bytes, proof_bytes, body_sha, proof_sha),
            )
        return CommitEvidence(
            commit_sha=new_sha,
            parent_sha=expected_head_sha,
            artifact_ref=patch.artifact_ref,
            diff_sha256=patch.diff_sha256,
            receipt_ref=receipt_ref,
            receipt_body_sha256=body_sha,
            receipt_proof_sha256=proof_sha,
        )

    def recover_commit(
        self, scope: ProjectScope, cycle_id: str, patch: PatchArtifact, intent_ref: str
    ) -> CommitEvidence:
        del cycle_id, intent_ref
        sha = _git(self._repo, "rev-parse", "HEAD")
        return CommitEvidence(
            parent_sha=_git(self._repo, "rev-parse", f"{sha}^"),
            commit_sha=sha,
            diff_sha256=patch.diff_sha256,
            artifact_ref=patch.artifact_ref,
            receipt_ref=f"git-receipt:{sha[:12]}",
        )

    def push(self, scope: ProjectScope, expected_head_sha: str, intent_ref: str) -> str:
        del scope, expected_head_sha, intent_ref
        raise AssertionError("unapproved push must never be called")


class _LocalReviewAttestation(ReviewAttestationPort):
    def assert_independent_reviewer(self, scope: ProjectScope, builder_run: RunFence, verdict: ReviewVerdict) -> None:
        del scope
        assert verdict.reviewer_task_id != builder_run.task_id


class _LocalGatewayAuth(GatewayAuthorizationPort):
    def authorize(
        self,
        scope: ProjectScope,
        run: RunFence,
        *,
        action: str,
        intent_ref: str,
        target_sha: str,
        diff_sha256: str | None = None,
    ) -> str:
        del scope, run, diff_sha256
        return f"gw-auth:{action}:{intent_ref}:{target_sha[:8]}"


class _LocalSubprocessCell(SandboxExecutionPort):
    """Real subprocess execution cell producing SHA-bound signed receipts."""

    def __init__(self, repo_root: Path) -> None:
        self._repo = repo_root

    def execute(self, request: ExecutionRequest) -> ExecutionEvidence:
        argv = [sys.executable if a == "python3" else a for a in request.argv]
        if request.kind == "build" and argv[-2:] == ["-m", "py_compile"]:
            argv = [*argv, "calc.py"]
        proc = subprocess.run(argv, cwd=str(self._repo), capture_output=True, text=True, check=False, timeout=20)
        out = (proc.stdout + proc.stderr).encode("utf-8")
        receipt = sha256_hex({"intent": request.intent_ref, "sha": request.target_commit_sha, "rc": proc.returncode})
        return ExecutionEvidence(
            intent_ref=request.intent_ref,
            run=request.run,
            kind=request.kind,
            exit_code=proc.returncode,
            executed=True,
            artifact_sha256=sha256_bytes(out),
            toolchain_digest=request.toolchain_digest,
            stdout=proc.stdout,
            stderr=proc.stderr,
            source_commit_sha=request.target_commit_sha,
            test_id=request.test_id,
            snapshot_revision=request.snapshot_revision,
            receipt_ref=f"cell-receipt:{receipt[:16]}",
            timed_out=False,
            truncated=False,
        )


class _AutonomousDevModelProvider(FakeModelProvider):
    """Deterministic ModelProvider running inside real ModelGateway for DEV-P1-01 verification.

    - Proposals: returns 3 distinct structured proposals.
    - Build (round 1): intentionally writes `eval(...)` to prove the Security Reviewer catches real defects.
    - Repair (round 2): replaces `eval(...)` with safe division and ZeroDivisionError guard.
    - Review: inspects the actual diff/test results passed in the prompt (never hardcoded PASS).
    """

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[dict[str, Any]] = []

    def capability(self, model: str) -> Capability:
        return super().capability(model)

    async def stream(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        stream: str = "main",
        max_output_tokens: int | None = None,
        thinking: dict[str, Any] | None = None,
    ) -> AsyncIterator[ProviderEvent]:
        del model, tools, stream, max_output_tokens, thinking
        user_raw = str(messages[0].get("content", "")) if messages else "{}"
        req = json.loads(user_raw)
        stage = req.get("stage")
        self.calls.append({"stage": stage, "role": req.get("role"), "round": req.get("round")})

        if stage == "proposal":
            role = req["role"]
            text = json.dumps(
                {
                    "summary": f"{role} plan for safe_divide",
                    "approach": f"Implement safe_divide cleanly from {role} perspective",
                    "risks": [f"{role}_edge_cases"],
                }
            )
        elif stage == "build":
            text = json.dumps(
                {
                    "summary": "Initial safe_divide implementation",
                    "files": {
                        "calc.py": (
                            "def add(a: float, b: float) -> float:\n"
                            "    return a + b\n\n"
                            "def safe_divide(a: float, b: float) -> float:\n"
                            "    if b == 0:\n"
                            "        raise ValueError('division by zero')\n"
                            "    return float(eval(f'{a}/{b}'))\n"
                        ),
                        "tests/test_calc.py": (
                            "import unittest\n"
                            "from calc import add, safe_divide\n\n"
                            "class TestCalc(unittest.TestCase):\n"
                            "    def test_add(self):\n"
                            "        self.assertEqual(add(1, 2), 3)\n\n"
                            "    def test_safe_divide(self):\n"
                            "        self.assertAlmostEqual(safe_divide(10, 2), 5.0)\n"
                            "        with self.assertRaises(ValueError):\n"
                            "            safe_divide(1, 0)\n"
                        ),
                    },
                }
            )
        elif stage == "repair":
            text = json.dumps(
                {
                    "summary": "Remove eval() and use direct floating-point division",
                    "files": {
                        "calc.py": (
                            "def add(a: float, b: float) -> float:\n"
                            "    return a + b\n\n"
                            "def safe_divide(a: float, b: float) -> float:\n"
                            "    if b == 0:\n"
                            "        raise ValueError('division by zero')\n"
                            "    return float(a) / float(b)\n"
                        ),
                    },
                }
            )
        elif stage == "review":
            role = req["role"]
            diff = str(req.get("diff") or "")
            tests = list(req.get("tests") or [])
            findings: list[dict[str, Any]] = []
            added = [ln for ln in diff.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
            if role == "security" and any("eval(" in ln for ln in added):
                findings.append(
                    {
                        "finding_id": "mgw-sec-eval",
                        "severity": "P1",
                        "summary": "Avoid eval() in safe_divide",
                        "file_path": "calc.py",
                        "line": 7,
                    }
                )
            if role == "functional" and any(int(t.get("exitCode", 1)) != 0 for t in tests):
                findings.append(
                    {
                        "finding_id": "mgw-func-test-fail",
                        "severity": "P1",
                        "summary": "Unit tests failed",
                    }
                )
            text = json.dumps({"findings": findings})
        else:
            text = json.dumps({"ok": True})

        yield ProviderEvent("text", text=text)
        chars = len(system) + len(user_raw)
        yield ProviderEvent("usage", usage={"input_tokens": chars // 4 + 1, "output_tokens": len(text) // 4 + 1})


def test_dev_p1_01_reviewer_blocks_unsafe_diff_even_if_model_returns_empty_findings(tmp_path: Path) -> None:
    """Non-PG unit guard: deterministic security reviewer rejects eval() in real git diff even if LLM says clean."""
    repo = tmp_path / "repo"
    base_sha = _init_sample_repo(repo)
    (repo / "calc.py").write_text("def bad(x):\n    return eval(x)\n", encoding="utf-8")
    _git(repo, "add", "calc.py")
    _git(repo, "commit", "-m", "add eval")
    bad_sha = _git(repo, "rev-parse", "HEAD")

    class _OptimisticGateway:
        def complete(self, _req: Any) -> dict[str, Any]:
            return {"text": json.dumps({"findings": []})}

    claim = control.Claim(
        tenant_id=uuid7(),
        owner_user_id=uuid7(),
        task_id=uuid7(),
        run_id=uuid7(),
        lease_epoch=1,
        goal_revision=1,
        worker_ref="w-unit",
        restore_incarnation=1,
    )
    reviewers = build_model_gateway_reviewers(
        model_gateway=_OptimisticGateway(),
        claim=claim,
        model="fake-gateway",
        repo_root=repo,
        required_tests=("unit-tests",),
    )
    sec_spec = next(r for r in reviewers if r.role == "security")
    scope = ProjectScope(
        tenant_id=claim.tenant_id,
        owner_user_id=claim.owner_user_id,
        workspace_id=uuid7(),
        project_id=uuid7(),
        repository="org/demo",
        branch="feat/autonomous",
        base_sha=base_sha,
        workspace_revision="1",
    )
    cycle = Cycle(
        cycle_id=uuid7(),
        scope=scope,
        run=RunFence(
            task_id=claim.task_id,
            run_id=claim.run_id,
            goal_revision=1,
            lease_epoch=1,
            restore_incarnation=1,
            worker_ref="w-unit",
        ),
        phase=Phase.REVIEWING,
        change_request_ref="cr:1",
        commit=CommitEvidence(
            parent_sha=base_sha,
            commit_sha=bad_sha,
            diff_sha256="a" * 64,
            artifact_ref="patch:bad",
            receipt_ref="r:1",
        ),
    )
    verdict = sec_spec.evaluator(cycle)
    assert verdict.passed is False
    assert any(f.severity == "P1" and "unsafe_eval" in f.finding_id for f in verdict.findings)


def test_dev_p1_01_normal_api_durable_task_model_gateway_pg_cycle_and_ui_projection(
    pg: Any,
    dbs: dict[str, Database],
    tenant: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """W4-DEV-P1-01: Full normal product execution path from Web API -> PG Task/Run -> ModelGateway -> PG Cycle -> UI."""
    monkeypatch.setenv("AIAGENT_PROFILE", "development")

    # 1. Fail-closed checks when dispatcher is unwired or profile is production
    app_unwired = create_app(dbs["api"])
    hdr = {"Authorization": f"Bearer {tenant['token']}"}
    with TestClient(app_unwired) as client:
        r_unwired = client.post(
            "/v1/development/cycles",
            headers=hdr,
            json={"projectId": uuid7(), "goal": "Add safe_divide"},
        )
        assert r_unwired.status_code == 503
        assert r_unwired.json()["detail"]["error"] == "DEVELOPMENT_DISPATCHER_UNWIRED"

        monkeypatch.setenv("AIAGENT_PROFILE", "production")
        r_prod = client.post(
            "/v1/development/cycles",
            headers=hdr,
            json={"projectId": uuid7(), "goal": "Add safe_divide"},
        )
        assert r_prod.status_code == 503
        assert r_prod.json()["detail"]["error"] == "PRODUCTION_DEVELOPMENT_DISABLED"
        monkeypatch.setenv("AIAGENT_PROFILE", "development")

    # 2. Prepare local Git repo + real ModelGateway (stateful FakeModelProvider)
    repo_root = tmp_path / "demo-app"
    base_sha = _init_sample_repo(repo_root)
    provider = _AutonomousDevModelProvider()
    mgw = ModelGateway(
        dbs["model_gateway"],
        {"fake": provider},
        {"fake-gateway": [Route("fake", "fake-dev-model")]},
    )

    def _dispatcher(
        *,
        scope: Any,
        project: dict[str, Any],
        goal: str,
        branch: str,
        base_sha: str,
        model: str,
        max_repairs: int,
    ) -> Any:
        proj_scope = ProjectScope(
            tenant_id=str(scope.tenant_id),
            owner_user_id=str(scope.user_id),
            workspace_id=str(scope.workspace_id),
            project_id=str(project["id"]),
            repository=str(project["repository"]),
            branch=branch,
            base_sha=base_sha or _git(repo_root, "rev-parse", "HEAD"),
            workspace_revision="1",
        )
        return run_autonomous_development_task(
            db_api=dbs["api"],
            db_runtime=dbs["runtime"],
            db_dev=dbs["owner"],
            scope=proj_scope,
            goal=goal,
            model=model,
            model_gateway=mgw,
            git_port=_LocalGitAuthority(repo_root, db_owner=dbs["owner"]),
            sandbox_port=_LocalSubprocessCell(repo_root),
            review_attestation=_LocalReviewAttestation(),
            gateway_auth=_LocalGatewayAuth(),
            repo_root=repo_root,
            max_repairs=max_repairs,
        )

    app = create_app(dbs["api"], dev_cycle_dispatcher=_dispatcher)
    other = admin.provision_tenant(pg.owner)
    hdr_other = {"Authorization": f"Bearer {other['token']}"}

    with TestClient(app) as client:
        # Step A: Create durable project via normal UI endpoint
        p_res = client.post(
            "/v1/development/projects",
            headers=hdr,
            json={
                "name": "Demo Calc App",
                "repository": "acme/demo-calc",
                "defaultBranch": "feat/autonomous",
                "framework": "python",
            },
        )
        assert p_res.status_code == 201, p_res.text
        project_id = p_res.json()["project"]["id"]

        # Step B: Start autonomous development cycle via normal UI endpoint
        c_res = client.post(
            "/v1/development/cycles",
            headers=hdr,
            json={
                "projectId": project_id,
                "goal": "Add safe_divide(a, b) with zero check and unit tests",
                "branch": "feat/autonomous",
                "baseSha": base_sha,
                "model": "fake-gateway",
            },
        )
        assert c_res.status_code == 201, c_res.text
        body = c_res.json()
        assert body["phase"] == "CODE_READY"
        assert body["status"] == "AWAITING_PUSH_APPROVAL"
        assert body["commitSha"] and body["commitSha"] != base_sha
        assert body["pushPreflight"]["approvalRequired"] is True
        assert body["pushPreflight"]["githubMode"] == "LOCAL_FIXTURE"

        task_id = body["taskId"]
        cycle_id = body["cycleId"]

        # Step C: Verify durable Task in PostgreSQL via normal UI endpoint
        t_res = client.get(f"/v1/tasks/{task_id}", headers=hdr)
        assert t_res.status_code == 200, t_res.text
        assert t_res.json()["id"] == task_id

        # Step D: Verify UI cycle projection reflects repaired commit, 3-role reviews, and approval-pending state
        ui_res = client.get(f"/v1/development/cycles/{cycle_id}", headers=hdr)
        assert ui_res.status_code == 200, ui_res.text
        ui = ui_res.json()
        assert ui["cycle"]["phase"] == "CODE_READY"
        assert ui["cycle"]["commitSha"] == body["commitSha"]
        assert ui["reviewSummary"]["allThreeRolesPresent"] is True
        assert ui["reviewSummary"]["openP0P1Count"] == 0
        assert ui["pushPreflight"]["approvalRequired"] is True

        # Step E: Cross-owner isolation preserved
        assert client.get(f"/v1/development/cycles/{cycle_id}", headers=hdr_other).status_code == 404

    # Step F: Prove ModelGateway actually executed proposals (3) + build (1) + review r1 (3) + repair (1) + review r2 (3)
    stages = [c["stage"] for c in provider.calls]
    assert stages.count("proposal") == 3
    assert stages.count("build") == 1
    assert stages.count("repair") == 1
    assert stages.count("review") == 6
    assert "eval(" not in (repo_root / "calc.py").read_text(encoding="utf-8")
