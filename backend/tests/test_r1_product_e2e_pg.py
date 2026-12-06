"""R1/R2 DB Integration, Real Git Worktree, and Real Subprocess Regression Suite.

Classification:
- test_db_integration_feedback_learning_pg_restart_cas_undo_and_rls: DB_INTEGRATION
- test_db_integration_notification_intelligence_pg_outbox_required_invariant: DB_INTEGRATION
- test_component_real_git_worktree_parallel_patch_tournament: COMPONENT (real git worktree + real pytest)
- test_component_real_subprocess_resource_governor_rss: COMPONENT (real child subprocess RSS)
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from aiagent_api.app import create_app
from aiagent_core import admin
from aiagent_core.db import Database
from aiagent_core.resource_governor import AdmissionAction, HostResourceGovernor, HostTelemetry, ResourceLimits
from aiagent_development.advanced_factory import ParallelPatchTournament, PatchCandidate
from conftest import PgEnv
from fastapi.testclient import TestClient
from helpers import auth

pytestmark = pytest.mark.pg


def _make_api_client(pg: PgEnv) -> tuple[TestClient, Database]:
    db = Database(pg.dsn["api"])
    app = create_app(db=db)
    client = TestClient(app)
    client.__enter__()
    return client, db


def test_db_integration_feedback_learning_pg_restart_cas_undo_and_rls(pg: PgEnv) -> None:
    """DB_INTEGRATION: Authenticated API -> PostgreSQL -> Restart -> Resolve -> CAS -> Undo -> RLS Tenant Isolation."""
    t_a = admin.provision_tenant(pg.owner)
    t_b = admin.provision_tenant(pg.owner)

    client1, db1 = _make_api_client(pg)
    try:
        r1 = client1.post(
            "/v1/feedback-learning",
            headers=auth(t_a),
            json={
                "key": "response_currency",
                "intent": "preference",
                "scope": "user",
                "scope_id": t_a["userId"],
                "value": "JPY",
                "expected_version": 0,
                "source_task_id": "task-1",
            },
        )
        assert r1.status_code == 200, r1.text
        assert r1.json()["version"] == 1

        r_cas = client1.post(
            "/v1/feedback-learning",
            headers=auth(t_a),
            json={
                "key": "response_currency",
                "intent": "preference",
                "scope": "user",
                "scope_id": t_a["userId"],
                "value": "EUR",
                "expected_version": 0,
            },
        )
        assert r_cas.status_code == 409
    finally:
        client1.__exit__(None, None, None)
        db1.close()

    client2, db2 = _make_api_client(pg)
    try:
        r_res_a = client2.get("/v1/feedback-learning/resolve", headers=auth(t_a))
        assert r_res_a.status_code == 200, r_res_a.text
        assert r_res_a.json()["entries"]["response_currency"]["value"] == "JPY"

        r_res_b = client2.get("/v1/feedback-learning/resolve", headers=auth(t_b))
        assert r_res_b.status_code == 200
        assert "response_currency" not in r_res_b.json()["entries"]

        r_undo = client2.post(
            "/v1/feedback-learning/undo",
            headers=auth(t_a),
            json={"key": "response_currency", "scope": "user", "scope_id": t_a["userId"], "expected_version": 1},
        )
        assert r_undo.status_code == 200 and r_undo.json()["restored"] is False

        r_after = client2.get("/v1/feedback-learning/resolve", headers=auth(t_a))
        assert "response_currency" not in r_after.json()["entries"]
    finally:
        client2.__exit__(None, None, None)
        db2.close()


def test_db_integration_notification_intelligence_pg_outbox_required_invariant(pg: PgEnv) -> None:
    """DB_INTEGRATION: Durable notification outbox/digest + zero loss on user_required alerts."""
    t_a = admin.provision_tenant(pg.owner)
    client, db = _make_api_client(pg)
    try:
        r_req = client.post(
            "/v1/notifications/evaluate",
            headers=auth(t_a),
            json={
                "notification_id": "n-req-1",
                "destination_id": "telegram:100",
                "dedup_key": "k-req-1",
                "intent": "opportunity",
                "title": "Urgent",
                "body": "Must deliver",
                "user_required": True,
                "local_hour": 2,
                "learned_suppress_score": 0.99,
            },
        )
        assert (
            r_req.status_code == 200 and r_req.json()["action"] == "deliver_now" and r_req.json()["delivered"] is False
        )

        payload = {
            "notification_id": "n-opt-1",
            "destination_id": "telegram:100",
            "dedup_key": "k-opt-1",
            "intent": "opportunity",
            "title": "Digest item",
            "body": "Low urgency",
            "user_required": False,
            "local_hour": 2,
        }
        r_opt1 = client.post("/v1/notifications/evaluate", headers=auth(t_a), json=payload)
        assert r_opt1.status_code == 200 and r_opt1.json()["action"] == "defer_digest"
        r_opt2 = client.post("/v1/notifications/evaluate", headers=auth(t_a), json=payload)
        assert r_opt2.status_code == 200 and r_opt2.json()["action"] == "suppress"
    finally:
        client.__exit__(None, None, None)
        db.close()


def test_component_real_git_worktree_parallel_patch_tournament(tmp_path: Path) -> None:
    """COMPONENT: Real git repo, real git worktrees from identical Base SHA, real pytest execution, winner & cleanup."""
    repo = tmp_path / "sample_repo"
    repo.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "r2",
        "GIT_AUTHOR_EMAIL": "r2@local",
        "GIT_COMMITTER_NAME": "r2",
        "GIT_COMMITTER_EMAIL": "r2@local",
    }
    subprocess.run(["git", "init"], cwd=repo, check=True, env=env, capture_output=True)
    (repo / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n")
    (repo / "test_calc.py").write_text("from calc import add\ndef test_add():\n    assert add(2, 3) == 5\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, env=env, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial buggy"], cwd=repo, check=True, env=env, capture_output=True)
    base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    wt1 = tmp_path / "wt_good"
    wt2 = tmp_path / "wt_bad"
    subprocess.run(
        ["git", "worktree", "add", "-b", "cand-good", str(wt1), base_sha], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "worktree", "add", "-b", "cand-bad", str(wt2), base_sha], cwd=repo, check=True, capture_output=True
    )

    (wt1 / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n")
    (wt2 / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a * b\n")

    p1 = subprocess.run([sys.executable, "-m", "pytest", "-q", "test_calc.py"], cwd=wt1, capture_output=True, text=True)
    p2 = subprocess.run([sys.executable, "-m", "pytest", "-q", "test_calc.py"], cwd=wt2, capture_output=True, text=True)

    def _remove_wt(path: str) -> None:
        subprocess.run(["git", "worktree", "remove", "--force", path], cwd=repo, check=True, capture_output=True)

    outcome = ParallelPatchTournament().run(
        base_sha=base_sha,
        candidates=[
            PatchCandidate(
                "cand-good",
                base_sha,
                str(wt1),
                tests_passed=(p1.returncode == 0),
                security_passed=True,
                performance_score=0.9,
                maintainability_score=0.9,
            ),
            PatchCandidate(
                "cand-bad",
                base_sha,
                str(wt2),
                tests_passed=(p2.returncode == 0),
                security_passed=True,
                performance_score=1.0,
                maintainability_score=1.0,
            ),
        ],
        cleanup_worktree=_remove_wt,
    )
    assert outcome.winner_id == "cand-good"
    assert not wt2.exists() and wt1.exists()


def test_component_real_subprocess_resource_governor_rss() -> None:
    """COMPONENT: Real child subprocess RSS measurement fed into HostResourceGovernor."""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import resource; buf = bytearray(20 * 1024 * 1024); print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024)",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    real_rss_mb = int(proc.stdout.strip())
    assert real_rss_mb >= 15
    gov = HostResourceGovernor(ResourceLimits(max_ram_mb=4096))
    assert gov.admit(HostTelemetry(used_ram_mb=real_rss_mb, cpu_pct=10.0, queue_depth=1, open_fds=32)).allowed is True
    assert (
        gov.admit(HostTelemetry(used_ram_mb=3800, cpu_pct=10.0, queue_depth=1, open_fds=32)).action
        == AdmissionAction.REJECT_MEMORY_PRESSURE
    )
