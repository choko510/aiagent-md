"""W4-DEV-P1-01 End-to-End & Security tests for the normal Autonomous Development product execution path.

Exercises the complete normal-startup chain on real PostgreSQL 16 + authenticated ModelGateway RPC +
normal RuntimeWorker (`build_from_env`) + `IsolatedGitCommitWorker` + isolated test execution:
  Web UI API (`create_app(dbs['api'])`, ZERO test-only dispatcher injection)
    -> `POST /v1/development/cycles` (API DB role ONLY; atomic Task/Run + QueuePort + REQUESTED cycle)
    -> `RuntimeWorker` (`aiagent_runtime.worker.build_from_env`)
       -> `QueuePort.dequeue('run')` -> `control.claim_run` -> heartbeat -> `DeepAgentsRuntime.run_segment`
       -> `DevelopmentCycleRunner.run_cycle_segment` -> `AutonomousDevelopmentOrchestrator`
       -> Authenticated `RpcClient.stream('model.complete')` -> `ModelGateway` (11 calls)
       -> `IsolatedGitCommitWorker` (isolated temp index `git apply --cached`, ZERO Trusted FS writes)
       -> Isolated test execution against committed SHA with signed `ExecutionEvidence`
       -> `CODE_READY` persisted in PostgreSQL -> `RuntimeWorker._finish` -> `WAITING_APPROVAL`
    -> UI projection (`GET /v1/development/cycles/{cycle_id}`, `GET /v1/tasks/{task_id}`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from aiagent_api.app import create_app
from aiagent_core import admin, control
from aiagent_core.db import Database
from aiagent_core.relay import OutboxRelay
from aiagent_development.contracts import (
    CommitEvidence,
    Cycle,
    ExecutionEvidence,
    ExecutionRequest,
    InvalidPath,
    PatchArtifact,
    Phase,
    ProjectScope,
    ReviewVerdict,
    RunFence,
)
from aiagent_development.git_commit_worker import IsolatedGitCommitWorker
from aiagent_development.model_driver import (
    DevelopmentExecutionBoundary,
    build_development_runner_from_env,
    build_model_gateway_reviewers,
    generate_patch_via_model_gateway,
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
from aiagent_gateways.providers import FakeModelProvider, ProviderEvent
from aiagent_gateways.servers import build_model_server
from aiagent_runtime.worker import build_from_env as build_runtime_worker_from_env
from conftest import PG, PgEnv, drop_database, make_database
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


class _IsolatedLocalGitAdapter(GitProviderPort):
    """Isolated Git provider backed strictly by `IsolatedGitCommitWorker` (zero Trusted FS writes)."""

    def __init__(self, repo_root: Path, branch: str, db_owner: Database) -> None:
        git_bin = shutil.which("git")
        assert git_bin is not None
        self._repo = repo_root.resolve()
        self._git = Path(git_bin).resolve()
        self._branch = branch
        self._worker = IsolatedGitCommitWorker(self._repo, self._git, branch)
        self._db_owner = db_owner
        self._binding_id: str | None = None
        self._binding_generation: int = 0
        self._staged_patches: dict[str, bytes] = {}
        self.last_error: str | None = None

    def head(self, scope: ProjectScope) -> str:
        del scope
        return self._worker.head()

    def prepare_patch(
        self,
        scope: ProjectScope,
        run: RunFence,
        parent_sha: str,
        files: Mapping[str, str],
    ) -> PatchArtifact:
        """Build a canonical Git diff in a temporary isolated index (never touching working tree)."""
        with tempfile.TemporaryDirectory(prefix="git-stage-") as home:
            index = str(Path(home) / "index")
            env = {
                "PATH": os.defpath,
                "HOME": home,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_INDEX_FILE": index,
                "GIT_TERMINAL_PROMPT": "0",
                "LC_ALL": "C",
            }

            def _run(*args: str, data: bytes = b"") -> bytes:
                res = subprocess.run(
                    [str(self._git), "-C", str(self._repo), *args],
                    input=data,
                    capture_output=True,
                    env=env,
                    check=True,
                )
                return res.stdout

            _run("read-tree", parent_sha)
            paths: list[str] = []
            for rel, content in sorted(files.items()):
                blob_sha = _run("hash-object", "-w", "--stdin", data=content.encode("utf-8")).decode("ascii").strip()
                _run("update-index", "--add", "--cacheinfo", f"100644,{blob_sha},{rel}")
                paths.append(rel)
            canonical_diff = _run(
                "diff",
                "--cached",
                "--binary",
                "--full-index",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                parent_sha,
                "--",
            )

        artifact_id = uuid7()
        self._staged_patches[artifact_id] = canonical_diff
        return PatchArtifact(
            artifact_ref=artifact_id,
            diff_sha256=sha256_bytes(canonical_diff),
            paths=tuple(paths),
            parent_sha=parent_sha,
            workspace_revision=scope.workspace_revision,
            run=run,
        )

    def read_commit_diff(self, scope: ProjectScope, parent_sha: str, commit_sha: str) -> str:
        del scope
        with tempfile.TemporaryDirectory(prefix="git-diff-") as home:
            env = {
                "PATH": os.defpath,
                "HOME": home,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
                "LC_ALL": "C",
            }
            res = subprocess.run(
                [
                    str(self._git),
                    "-C",
                    str(self._repo),
                    "-c",
                    "core.hooksPath=/dev/null",
                    "diff",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--no-renames",
                    "--unified=3",
                    parent_sha,
                    commit_sha,
                    "--",
                ],
                capture_output=True,
                env=env,
                check=True,
            )
            return res.stdout.decode("utf-8")

    def commit_patch(
        self,
        scope: ProjectScope,
        patch: PatchArtifact,
        expected_head_sha: str,
        intent_ref: str,
        message: str,
    ) -> CommitEvidence:
        try:
            return self._commit_patch_inner(scope, patch, expected_head_sha, intent_ref, message)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            raise

    def _commit_patch_inner(
        self,
        scope: ProjectScope,
        patch: PatchArtifact,
        expected_head_sha: str,
        intent_ref: str,
        message: str,
    ) -> CommitEvidence:
        from psycopg.types.json import Jsonb

        patch_bytes = self._staged_patches.pop(patch.artifact_ref)
        new_sha = self._worker.commit(
            expected_head_sha,
            patch_bytes,
            patch.diff_sha256,
            patch.paths,
            message,
        )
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


class _IsolatedCheckoutCellAdapter(SandboxExecutionPort):
    """Exports the committed SHA into an isolated temp directory and runs real tests (never Trusted FS)."""

    def __init__(self, repo_root: Path) -> None:
        self._repo = repo_root.resolve()
        self.executed: list[tuple[str, str, int]] = []

    def execute(self, request: ExecutionRequest) -> ExecutionEvidence:
        target_sha = request.target_commit_sha or request.project.base_sha
        with tempfile.TemporaryDirectory(prefix="cell-exec-") as cell_dir:
            archive = subprocess.run(
                ["git", "-C", str(self._repo), "archive", target_sha],
                capture_output=True,
                check=True,
            )
            subprocess.run(
                ["tar", "-x", "-C", cell_dir],
                input=archive.stdout,
                check=True,
            )
            argv = [sys.executable if a == "python3" else a for a in request.argv]
            if request.kind == "build":
                argv = [sys.executable, "-m", "py_compile", "calc.py"]
            proc = subprocess.run(
                argv,
                cwd=cell_dir,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        self.executed.append((request.kind, target_sha, proc.returncode))
        receipt_digest = sha256_hex(
            {
                "intent": request.intent_ref,
                "sha": target_sha,
                "exit": proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
            }
        )
        return ExecutionEvidence(
            intent_ref=request.intent_ref,
            run=request.run,
            kind=request.kind,
            exit_code=proc.returncode,
            executed=True,
            artifact_sha256=receipt_digest,
            toolchain_digest=request.toolchain_digest,
            stdout=proc.stdout[:512],
            stderr=proc.stderr[:512],
            source_commit_sha=target_sha,
            test_id=request.test_id,
            receipt_ref=f"cell-receipt:{receipt_digest[:16]}",
            timed_out=False,
            truncated=False,
            snapshot_revision=request.snapshot_revision,
        )


class _FencedGatewayAuth(GatewayAuthorizationPort):
    def __init__(self) -> None:
        self.authorized: list[tuple[str, str]] = []

    def require_operation(
        self,
        scope: ProjectScope,
        run: RunFence,
        operation: str,
        target_sha: str,
        intent_ref: str,
    ) -> None:
        del scope, run, target_sha
        self.authorized.append((operation, intent_ref))


class _RealReviewAttestation(ReviewAttestationPort):
    def verify_verdict(self, scope: ProjectScope, cycle: Cycle, verdict: ReviewVerdict) -> None:
        del scope
        if cycle.commit is None or verdict.target_sha != cycle.commit.commit_sha:
            raise AssertionError("verdict target_sha mismatch")


class _DevCycleFakeProvider(FakeModelProvider):
    """FakeModelProvider that returns realistic JSON for Proposal, Builder (Round 1 unsafe -> Round 2 clean), and Review."""

    name = "fake"

    def __init__(self) -> None:
        super().__init__()
        self.stages_called: list[str] = []

    async def stream(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        **kwargs: Any,
    ) -> AsyncIterator[ProviderEvent]:
        del model, system, tools, kwargs
        user_text = ""
        for m in reversed(messages):
            if m.get("kind") == "user":
                user_text = str(m.get("content") or "")
                break
        req = json.loads(user_text)
        stage = str(req.get("stage") or "")
        self.stages_called.append(stage)

        if stage == "proposal":
            role = str(req.get("role") or "architect")
            reply = json.dumps(
                {
                    "summary": f"{role}: implement safe multiply() with unit tests",
                    "approach": "Add multiply(a, b) to calc.py and unit test in tests/test_calc.py",
                    "risks": ["ensure no dynamic eval"],
                }
            )
        elif stage == "build":
            reply = json.dumps(
                {
                    "summary": "Round 1 implementation with unsafe eval (must be caught by Security Reviewer)",
                    "files": {
                        "calc.py": (
                            "def add(a: float, b: float) -> float:\n"
                            "    return a + b\n\n"
                            "def multiply(a: float, b: float) -> float:\n"
                            '    return float(eval(f"{a} * {b}"))\n'
                        ),
                        "tests/test_calc.py": (
                            "import unittest\nfrom calc import add, multiply\n\n"
                            "class TestCalc(unittest.TestCase):\n"
                            "    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n"
                            "    def test_multiply(self):\n        self.assertEqual(multiply(3, 4), 12)\n"
                        ),
                    },
                }
            )
        elif stage == "repair":
            reply = json.dumps(
                {
                    "summary": "Round 2 repair removing eval()",
                    "files": {
                        "calc.py": (
                            "def add(a: float, b: float) -> float:\n"
                            "    return a + b\n\n"
                            "def multiply(a: float, b: float) -> float:\n"
                            "    return a * b\n"
                        ),
                    },
                }
            )
        elif stage == "review":
            diff_text = str(req.get("diff") or "")
            role = str(req.get("role") or "")
            if role == "security" and any(
                ln.startswith("+") and not ln.startswith("+++") and "eval(" in ln for ln in diff_text.splitlines()
            ):
                reply = json.dumps({"findings": [{"finding_id": "sec-model-eval-detected", "severity": "P1"}]})
            else:
                reply = json.dumps({"findings": []})
        else:
            reply = json.dumps({"findings": []})

        yield ProviderEvent("text", text=reply)
        yield ProviderEvent("usage", usage={"input_tokens": 40, "output_tokens": 30})
        yield ProviderEvent("stop", text="end_turn")


# ------------------------------------------------------------------ Non-PG Security Unit Tests


def test_dev_p1_01_patch_rejects_traversal_git_admin_and_symlink(tmp_path: Path) -> None:
    """Model-specified unsafe paths (traversal, absolute, .git, symlink) must fail closed without writing to disk."""
    repo = tmp_path / "repo"
    base_sha = _init_sample_repo(repo)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (repo / "link.py").symlink_to(outside)

    claim = control.Claim(
        tenant_id=uuid7(),
        task_id=uuid7(),
        run_id=uuid7(),
        owner_user_id=uuid7(),
        goal_revision=1,
        lease_epoch=1,
        restore_incarnation=1,
        worker_ref="unit-test",
    )
    scope = ProjectScope(
        tenant_id=claim.tenant_id,
        owner_user_id=claim.owner_user_id,
        project_id=uuid7(),
        workspace_id=uuid7(),
        repository="acme/calc",
        branch="feat/autonomous",
        base_sha=base_sha,
        workspace_revision="1",
    )
    run_fence = RunFence(
        task_id=claim.task_id,
        run_id=claim.run_id,
        goal_revision=1,
        lease_epoch=1,
        restore_incarnation=1,
        worker_ref="unit-test",
    )
    cycle = Cycle(
        cycle_id=uuid7(),
        scope=scope,
        run=run_fence,
        phase=Phase.EXECUTING,
        change_request_ref="cr:1",
    )

    class _FixedBuilderGw:
        def __init__(self, path_key: str) -> None:
            self._path_key = path_key

        def complete(self, req: Any) -> dict[str, Any]:
            del req
            return {"message": {"kind": "assistant", "content": json.dumps({"files": {self._path_key: "pwned"}})}}

    preparer_called = False

    def _never_called(*_args: Any) -> PatchArtifact:
        nonlocal preparer_called
        preparer_called = True
        raise AssertionError("patch_preparer must not be called for unsafe paths")

    for bad_path in ("../outside.txt", "/etc/passwd", ".git/config", ".GIT/HEAD", "link.py", "a\\b.py"):
        with pytest.raises(InvalidPath):
            generate_patch_via_model_gateway(
                model_gateway=_FixedBuilderGw(bad_path),
                claim=claim,
                model="fake-gateway",
                goal="test",
                repo_root=repo.resolve(),
                cycle=cycle,
                is_repair=False,
                patch_preparer=_never_called,
            )
    assert not preparer_called
    assert outside.read_text(encoding="utf-8") == "secret"


def test_dev_p1_01_reviewer_fails_closed_on_diff_error_empty_diff_malformed_json_and_unsafe_diff() -> None:
    """Reviewers must fail closed on diff fetch error, empty diff, malformed model JSON, and unsafe eval()."""
    claim = control.Claim(
        tenant_id=uuid7(),
        task_id=uuid7(),
        run_id=uuid7(),
        owner_user_id=uuid7(),
        goal_revision=1,
        lease_epoch=1,
        restore_incarnation=1,
        worker_ref="unit-test",
    )
    scope = ProjectScope(
        tenant_id=claim.tenant_id,
        owner_user_id=claim.owner_user_id,
        project_id=uuid7(),
        workspace_id=uuid7(),
        repository="acme/calc",
        branch="feat/autonomous",
        base_sha="a" * 40,
        workspace_revision="1",
    )
    run_fence = RunFence(
        task_id=claim.task_id,
        run_id=claim.run_id,
        goal_revision=1,
        lease_epoch=1,
        restore_incarnation=1,
        worker_ref="unit-test",
    )
    cycle = Cycle(
        cycle_id=uuid7(),
        scope=scope,
        run=run_fence,
        phase=Phase.COMMITTED,
        change_request_ref="cr:1",
        commit=CommitEvidence(
            commit_sha="b" * 40,
            parent_sha="a" * 40,
            artifact_ref=uuid7(),
            diff_sha256="c" * 64,
            receipt_ref="git:1",
        ),
    )

    class _StaticGw:
        def __init__(self, reply: str) -> None:
            self._reply = reply

        def complete(self, req: Any) -> dict[str, Any]:
            del req
            return {"message": {"kind": "assistant", "content": self._reply}}

    # 1. Diff reader raises -> fail closed (P0 diff-unavailable)
    def _boom(_s: ProjectScope, _p: str, _c: str) -> str:
        raise RuntimeError("git provider unreachable")

    revs_err = build_model_gateway_reviewers(
        model_gateway=_StaticGw('{"findings": []}'),
        claim=claim,
        model="fake-gateway",
        diff_reader=_boom,
        required_tests=(),
    )
    for spec in revs_err:
        verdict = spec.evaluator(cycle)
        assert not verdict.passed
        assert any(f.severity == "P0" and "diff-unavailable" in f.finding_id for f in verdict.findings)

    # 2. Empty diff -> fail closed (P0 diff-unavailable)
    revs_empty = build_model_gateway_reviewers(
        model_gateway=_StaticGw('{"findings": []}'),
        claim=claim,
        model="fake-gateway",
        diff_reader=lambda _s, _p, _c: "   \n",
        required_tests=(),
    )
    assert not revs_empty[0].evaluator(cycle).passed

    # 3. Malformed non-JSON model response -> fail closed (P1 malformed-review)
    clean_diff = "+++ b/calc.py\n@@ -1,1 +1,2 @@\n+def ok(): return 1\n"
    revs_malformed = build_model_gateway_reviewers(
        model_gateway=_StaticGw("LGTM! Looks great!"),
        claim=claim,
        model="fake-gateway",
        diff_reader=lambda _s, _p, _c: clean_diff,
        required_tests=(),
    )
    for spec in revs_malformed:
        verdict = spec.evaluator(cycle)
        assert not verdict.passed
        assert any(f.severity == "P1" and "malformed-review" in f.finding_id for f in verdict.findings)

    # 4. Unsafe eval() in diff even when model returns {"findings": []} -> Security Reviewer fails closed (P1)
    unsafe_diff = "+++ b/calc.py\n@@ -1,1 +1,2 @@\n+def bad(x): return eval(x)\n"
    revs_unsafe = build_model_gateway_reviewers(
        model_gateway=_StaticGw('{"findings": []}'),
        claim=claim,
        model="fake-gateway",
        diff_reader=lambda _s, _p, _c: unsafe_diff,
        required_tests=(),
    )
    sec_spec = next(s for s in revs_unsafe if s.role == "security")
    sec_verdict = sec_spec.evaluator(cycle)
    assert not sec_verdict.passed
    assert any(f.severity == "P1" and "unsafe_eval" in f.finding_id for f in sec_verdict.findings)


def test_dev_p1_01_production_hard_off_on_runner_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Normal startup factory must return None when AIAGENT_PROFILE=production."""
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    assert build_development_runner_from_env(None, None) is None  # type: ignore[arg-type]


def test_dev_p1_01_isolated_git_adapter_commits_without_touching_working_tree(tmp_path: Path) -> None:
    """Verify _IsolatedLocalGitAdapter.prepare_patch + IsolatedGitCommitWorker.commit never write to Trusted FS."""
    repo = tmp_path / "repo"
    base_sha = _init_sample_repo(repo)
    orig = (repo / "calc.py").read_text(encoding="utf-8")
    adapter = _IsolatedLocalGitAdapter(repo, "feat/autonomous", None)  # type: ignore[arg-type]
    scope = ProjectScope(
        tenant_id=uuid7(),
        owner_user_id=uuid7(),
        project_id=uuid7(),
        workspace_id=uuid7(),
        repository="acme/calc",
        branch="feat/autonomous",
        base_sha=base_sha,
        workspace_revision="1",
    )
    run_fence = RunFence(
        task_id=uuid7(),
        run_id=uuid7(),
        goal_revision=1,
        lease_epoch=1,
        restore_incarnation=1,
        worker_ref="unit",
    )
    patch = adapter.prepare_patch(
        scope,
        run_fence,
        base_sha,
        {
            "calc.py": "def add(a: float, b: float) -> float:\n    return a + b\n\ndef multiply(a: float, b: float) -> float:\n    return a * b\n",
            "tests/test_calc.py": "import unittest\nfrom calc import add, multiply\n\nclass TestCalc(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n    def test_multiply(self):\n        self.assertEqual(multiply(3, 4), 12)\n",
        },
    )
    patch_bytes = adapter._staged_patches.pop(patch.artifact_ref)
    new_sha = adapter._worker.commit(base_sha, patch_bytes, patch.diff_sha256, patch.paths, "unit commit")
    assert new_sha != base_sha
    assert adapter.head(scope) == new_sha
    assert (repo / "calc.py").read_text(encoding="utf-8") == orig
    diff_txt = adapter.read_commit_diff(scope, base_sha, new_sha)
    assert "def multiply" in diff_txt


# ------------------------------------------------------------------ Full Normal-Startup PG16 E2E


@pytest.fixture(scope="module")
def dev_e2e_pg() -> Iterator[PgEnv]:
    """Isolated PG database so RuntimeWorker dequeues only this test's queued development cycle."""
    if not PG:
        pytest.skip("AIAGENT_TEST_PG_URL not set")
    env = make_database("aiagent_dev_e2e")
    yield env
    drop_database(env.name)


@pytest.mark.pg
def test_dev_p1_01_normal_startup_api_queue_runtime_worker_model_rpc_isolated_git_and_ui_projection(
    dev_e2e_pg: PgEnv,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full normal-startup E2E without test-only API dispatcher injection."""
    pg = dev_e2e_pg
    dbs: dict[str, Database] = {k: pg.db(k, max_size=8) for k in pg.dsn}
    dbs["owner"] = Database(pg.owner, max_size=4)
    tenant = admin.provision_tenant(pg.owner)
    try:
        _run_dev_e2e_pg(pg, dbs, tenant, tmp_path, monkeypatch)
    finally:
        for db in dbs.values():
            db.close()


def _run_dev_e2e_pg(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full normal-startup E2E without test-only API dispatcher injection."""
    monkeypatch.setenv("AIAGENT_PROFILE", "development")

    repo = tmp_path / "repo"
    base_sha = _init_sample_repo(repo)
    original_calc = (repo / "calc.py").read_text(encoding="utf-8")

    # 1. Start real ModelGateway authenticated RPC server backed by FakeModelProvider
    fake_provider = _DevCycleFakeProvider()
    model_gateway = ModelGateway(
        dbs["model_gateway"],
        {"fake": fake_provider},
        routes={"fake-gateway": [Route(provider="fake", provider_model="fake-gateway")]},
    )
    model_rpc_key = secrets.token_bytes(32)
    tool_rpc_key = secrets.token_bytes(32)
    model_server = build_model_server(
        dbs["model_gateway"],
        {"runtime": model_rpc_key},
        "tcp:127.0.0.1:0",
        model_gateway,
    )

    # 2. Normal API startup (`create_app(dbs['api'])` with ZERO test-only dispatcher injection!)
    app = create_app(dbs["api"])
    hdr = {"Authorization": f"Bearer {tenant['token']}"}

    with TestClient(app) as client:
        # Step A: Register development project via normal Web UI API
        proj_resp = client.post(
            "/v1/development/projects",
            json={
                "name": "Demo Calc App",
                "repository": "acme/calc-e2e",
                "defaultBranch": "feat/autonomous",
                "framework": "python",
                "preferences": {"requiredChecks": ["unit-tests"]},
            },
            headers=hdr,
        )
        assert proj_resp.status_code == 201, proj_resp.text
        project_id = proj_resp.json()["project"]["id"]

        # Step B: Start autonomous development cycle via normal Web UI API (API DB role ONLY -> QueuePort)
        start_resp = client.post(
            "/v1/development/cycles",
            json={
                "projectId": project_id,
                "goal": "Add a safe multiply(a, b) function to calc.py with unit tests",
                "branch": "feat/autonomous",
                "baseSha": base_sha,
                "model": "fake-gateway",
                "maxRepairs": 2,
            },
            headers=hdr,
        )
        assert start_resp.status_code == 201, start_resp.text
        queued = start_resp.json()
        assert queued["phase"] == "REQUESTED"
        assert queued["status"] == "QUEUED"
        task_id = queued["taskId"]
        run_id = queued["runId"]
        cycle_id = queued["cycleId"]

        # Step C: Execute via normal RuntimeWorker (`build_from_env`) + authenticated ModelGateway RPC
        git_adapter = _IsolatedLocalGitAdapter(repo, "feat/autonomous", dbs["owner"])
        cell_adapter = _IsolatedCheckoutCellAdapter(repo)
        gw_auth = _FencedGatewayAuth()

        def _boundary_factory(
            claim: control.Claim,
            scope: ProjectScope,
            dev_cycle: dict[str, Any],
        ) -> DevelopmentExecutionBoundary:
            del claim, scope, dev_cycle
            return DevelopmentExecutionBoundary(
                git_port=git_adapter,
                sandbox_port=cell_adapter,
                review_attestation=_RealReviewAttestation(),
                gateway_auth=gw_auth,
                patch_preparer=git_adapter.prepare_patch,
                diff_reader=git_adapter.read_commit_diff,
                repo_root=repo.resolve(),
                required_tests=("unit-tests",),
                build_argv=("python3", "-m", "py_compile"),
                test_argv=("python3", "-m", "unittest", "discover", "-s", "tests"),
                cycle_store_db=dbs["tool_gateway"],
            )

        async def _run_worker_once() -> tuple[int, Any]:
            await model_server.start()
            try:
                monkeypatch.setenv("AIAGENT_MODEL_GATEWAY_ENDPOINT", f"tcp:127.0.0.1:{model_server.port}")
                monkeypatch.setenv("AIAGENT_TOOL_GATEWAY_ENDPOINT", "tcp:127.0.0.1:1")
                monkeypatch.setenv("AIAGENT_RUNTIME_MODEL_RPC_KEY", model_rpc_key.hex())
                monkeypatch.setenv("AIAGENT_RUNTIME_TOOL_RPC_KEY", tool_rpc_key.hex())
                monkeypatch.setenv("AIAGENT_RUNTIME_DSN", pg.dsn["runtime"])
                monkeypatch.setenv("AIAGENT_CHECKPOINTER_DSN", pg.dsn["checkpointer"])
                monkeypatch.setenv("AIAGENT_MODEL", "fake-gateway")

                worker, worker_db, worker_rt = build_runtime_worker_from_env(dev_boundary_factory=_boundary_factory)
                handle_results: list[tuple[str, str]] = []
                orig_handle = worker.handle

                async def _tracked_handle(job: Any) -> str:
                    res = await orig_handle(job)
                    handle_results.append((str(job.id), str(res)))
                    return res

                worker.handle = _tracked_handle  # type: ignore[method-assign]
                await worker_rt.launch()
                try:
                    done = await worker.run(asyncio.Event(), max_jobs=1, idle_exit=True)
                    return done, {
                        "last_outcome": getattr(worker_rt.dev_runner, "last_outcome", None),
                        "dev_runner_wired": worker_rt.dev_runner is not None,
                        "handle_results": handle_results,
                    }
                finally:
                    await worker_rt.close()
                    worker_db.close()
            finally:
                await model_server.close()

        relayed = OutboxRelay(dbs["relay"], "dev-e2e-relay").run_once()
        assert relayed >= 1
        jobs_done, last_outcome = asyncio.run(_run_worker_once())
        assert jobs_done >= 1
        assert last_outcome["last_outcome"] is None, (
            f"DevelopmentCycleRunner failed: {last_outcome}, git_err={git_adapter.last_error}, stages={fake_provider.stages_called}"
        )
        assert fake_provider.stages_called, (
            f"No model calls; diag={last_outcome}, task={client.get(f'/v1/tasks/{task_id}', headers=hdr).json()}"
        )

        # Verify 11 authenticated ModelGateway RPC calls (3 proposals -> build -> 3 reviews -> repair -> 3 reviews)
        assert fake_provider.stages_called == [
            "proposal",
            "proposal",
            "proposal",
            "build",
            "review",
            "review",
            "review",
            "repair",
            "review",
            "review",
            "review",
        ]

        # Verify Trusted FS working tree was NEVER directly overwritten by model_driver.py
        assert (repo / "calc.py").read_text(encoding="utf-8") == original_calc

        # Verify IsolatedGitCommitWorker advanced refs/heads/feat/autonomous cleanly with repaired code
        final_head = git_adapter.head(
            ProjectScope(
                tenant_id=tenant["tenant_id"],
                owner_user_id=tenant["user_id"],
                project_id=project_id,
                workspace_id=tenant["workspace_id"],
                repository="acme/calc-e2e",
                branch="feat/autonomous",
                base_sha=base_sha,
                workspace_revision="1",
            )
        )
        assert final_head != base_sha
        committed_calc = _git(repo, "show", f"{final_head}:calc.py")
        assert "def multiply" in committed_calc
        assert "eval(" not in committed_calc

        # Verify real test execution ran inside isolated checkout and exited 0
        test_runs = [e for e in cell_adapter.executed if e[0] == "test"]
        assert len(test_runs) == 2
        assert test_runs[-1] == ("test", final_head, 0)

        # Step D: Verify UI projection endpoints reflect CODE_READY & WAITING_APPROVAL
        cyc_resp = client.get(f"/v1/development/cycles/{cycle_id}", headers=hdr)
        assert cyc_resp.status_code == 200, cyc_resp.text
        cyc = cyc_resp.json()["cycle"]
        assert cyc["phase"] == "CODE_READY"
        assert cyc["commitSha"] == final_head
        assert cyc["taskId"] == task_id
        assert cyc["runId"] == run_id
        assert len(cyc["reviews"]) == 6

        task_resp = client.get(f"/v1/tasks/{task_id}", headers=hdr)
        assert task_resp.status_code == 200, task_resp.text
        task_body = task_resp.json()
        assert task_body["id"] == task_id
        assert task_body["profile"] == "development"
        assert task_body["state"] == "WAITING_APPROVAL"
        assert task_body["runState"] == "WAITING_APPROVAL"

        # Step E: Verify production hard-off remains strictly enforced
        monkeypatch.setenv("AIAGENT_PROFILE", "production")
        prod_resp = client.post(
            "/v1/development/cycles",
            json={"projectId": project_id, "goal": "blocked in production"},
            headers=hdr,
        )
        assert prod_resp.status_code == 503
        assert prod_resp.json()["detail"]["error"] == "PRODUCTION_DEVELOPMENT_DISABLED"
