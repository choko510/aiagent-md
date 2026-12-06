"""R1 PRODUCT_E2E & Real PostgreSQL Durability/Concurrency/RLS/Git-Worktree/Subprocess Acceptance Suite.

Classification: PRODUCT_E2E (exercises real FastAPI create_app(), Bearer Auth, PostgreSQL 0001..0053 + RLS,
restart durability, multi-worker atomic leases & fencing, real git worktree + pytest execution, and real child subprocesses).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from aiagent_api.app import create_app
from aiagent_api.system_status import build_preflight_and_cost_projection
from aiagent_artifact_generation.service import build_artifact_versioning_and_deckcraft
from aiagent_automation.persistent_goal import HeartbeatAction, PostgresPersistentGoalStore
from aiagent_browser.service import BrowserCompletionCapabilities
from aiagent_connectors.service import build_telegram_channel_adapter
from aiagent_core import admin
from aiagent_core.db import Database
from aiagent_core.resources import evaluate_host_admission
from aiagent_development.advanced_factory import PatchCandidate
from aiagent_development.orchestrator import AdvancedFactorySuite
from aiagent_gateways.device_dispatch import build_device_routing_and_handoff
from aiagent_intelligence.service import build_autonomous_discovery
from aiagent_runtime.worker import RuntimeCompletionHooks
from aiagent_skills.lifecycle import build_self_improvement_engine
from aiagent_web_extraction.service import probe_optional_browser_adapters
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


def test_product_e2e_feedback_learning_pg_restart_cas_undo_and_rls(pg: PgEnv) -> None:
    """R1-B PRODUCT_E2E: Authenticated API -> PostgreSQL -> Restart -> Resolve -> CAS -> Undo -> RLS Tenant Isolation."""
    t_a = admin.provision_tenant(pg.owner)
    t_b = admin.provision_tenant(pg.owner)

    # Process 1: write feedback via authenticated API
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

        # Stale CAS rejected with 409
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

    # Process 2 (simulated full process restart): brand-new create_app() + DB pool
    client2, db2 = _make_api_client(pg)
    try:
        # Tenant A resolves persisted feedback after restart
        r_res_a = client2.get("/v1/feedback-learning/resolve", headers=auth(t_a))
        assert r_res_a.status_code == 200, r_res_a.text
        assert r_res_a.json()["entries"]["response_currency"]["value"] == "JPY"

        # Tenant B (RLS isolation) sees 0 entries from Tenant A
        r_res_b = client2.get("/v1/feedback-learning/resolve", headers=auth(t_b))
        assert r_res_b.status_code == 200
        assert "response_currency" not in r_res_b.json()["entries"]

        # Undo revokes v1; subsequent resolve no longer returns it
        r_undo = client2.post(
            "/v1/feedback-learning/undo",
            headers=auth(t_a),
            json={
                "key": "response_currency",
                "scope": "user",
                "scope_id": t_a["userId"],
                "expected_version": 1,
            },
        )
        assert r_undo.status_code == 200
        assert r_undo.json()["restored"] is False

        r_after = client2.get("/v1/feedback-learning/resolve", headers=auth(t_a))
        assert "response_currency" not in r_after.json()["entries"]
    finally:
        client2.__exit__(None, None, None)
        db2.close()


def test_product_e2e_persistent_goal_pg_atomic_lease_fence_dedup_restart_and_cancel(pg: PgEnv) -> None:
    """R1-C PRODUCT_E2E: Durable Goal -> Restart -> Competing Workers -> Atomic Lease -> Dedup -> Fence -> Cancel."""
    t_a = admin.provision_tenant(pg.owner)

    # Process 1: create Goal via API
    client1, db1 = _make_api_client(pg)
    try:
        r_create = client1.post(
            "/v1/goals",
            headers=auth(t_a),
            json={"objective": "Monitor releases continuously", "budget_micro_usd": 1000, "priority": 80},
        )
        assert r_create.status_code == 200, r_create.text
        goal_id = r_create.json()["id"]
    finally:
        client1.__exit__(None, None, None)
        db1.close()

    # Process 2 (after API restart): Goal survives in PostgreSQL
    client2, db2 = _make_api_client(pg)
    try:
        r_get = client2.get(f"/v1/goals/{goal_id}", headers=auth(t_a))
        assert r_get.status_code == 200
        assert r_get.json()["objective"] == "Monitor releases continuously"

        # Worker A acquires atomic lease and dispatches 1 task with 0 LLM calls
        hb_a = client2.post(
            f"/v1/goals/{goal_id}/heartbeat",
            headers=auth(t_a),
            json={
                "worker_id": "worker-A",
                "state_fingerprint": "fp-1",
                "logical_event_key": "ev-unique-1",
                "reserve_micro_usd": 200,
                "lease_seconds": 60,
            },
        )
        assert hb_a.status_code == 200, hb_a.text
        d_a = hb_a.json()
        assert d_a["action"] == "dispatch_task" and d_a["llmCalls"] == 0 and d_a["taskId"]
        token_a = d_a["leaseToken"]

        # Competing Worker B cannot steal active lease -> 0 duplicate dispatches
        hb_b = client2.post(
            f"/v1/goals/{goal_id}/heartbeat",
            headers=auth(t_a),
            json={
                "worker_id": "worker-B",
                "state_fingerprint": "fp-1",
                "logical_event_key": "ev-unique-1",
                "lease_seconds": 60,
            },
        )
        assert hb_b.status_code == 200
        assert hb_b.json()["action"] == "noop_idle" and hb_b.json()["llmCalls"] == 0

        # Settle task via durable PostgreSQL store (fenced by token_a)
        rt_db = Database(pg.dsn["runtime"])
        try:
            with rt_db.tx() as conn:
                store = PostgresPersistentGoalStore(conn)
                assert store.settle_task(
                    tenant_id=t_a["tenantId"],
                    goal_id=goal_id,
                    lease_token=token_a,
                    released_reservation_micro_usd=200,
                    actual_spend_micro_usd=150,
                    progress_delta=0.4,
                )
                # Stale fence token (token_a - 1) cannot dispatch
                stale_dec = store.evaluate_and_dispatch(
                    tenant_id=t_a["tenantId"],
                    goal_id=goal_id,
                    worker_id="worker-A",
                    lease_token=token_a - 1,
                    state_fingerprint="fp-2",
                )
                assert stale_dec.action == HeartbeatAction.NOOP_IDLE and "stale" in stale_dec.reason
        finally:
            rt_db.close()

        # Replaying duplicate logical_event_key is blocked by PostgreSQL PK
        hb_dup = client2.post(
            f"/v1/goals/{goal_id}/heartbeat",
            headers=auth(t_a),
            json={"worker_id": "worker-A", "state_fingerprint": "fp-2", "logical_event_key": "ev-unique-1"},
        )
        assert hb_dup.json()["action"] == "skip_duplicate_event"

        # Idle heartbeat with unchanged fingerprint -> 0 LLM calls, 0 dispatches
        hb_idle = client2.post(
            f"/v1/goals/{goal_id}/heartbeat",
            headers=auth(t_a),
            json={"worker_id": "worker-A", "state_fingerprint": "fp-1"},
        )
        assert hb_idle.json()["action"] == "noop_idle" and hb_idle.json()["llmCalls"] == 0

        # Cancel goal -> no further tasks can ever be dispatched
        r_can = client2.post(f"/v1/goals/{goal_id}/cancel", headers=auth(t_a))
        assert r_can.status_code == 200 and r_can.json()["cancelled"] is True
        hb_post_stop = client2.post(
            f"/v1/goals/{goal_id}/heartbeat",
            headers=auth(t_a),
            json={"worker_id": "worker-A", "state_fingerprint": "fp-99", "logical_event_key": "ev-99"},
        )
        assert hb_post_stop.json()["action"] == "skip_stopped"
    finally:
        client2.__exit__(None, None, None)
        db2.close()


def test_product_e2e_notification_intelligence_pg_outbox_required_invariant(pg: PgEnv) -> None:
    """R1-C PRODUCT_E2E: Durable notification outbox/digest + zero loss on user_required alerts."""
    t_a = admin.provision_tenant(pg.owner)
    client, db = _make_api_client(pg)
    try:
        # User-required alert during quiet hours with learned_suppress_score=0.99 MUST deliver now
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
        assert r_req.status_code == 200 and r_req.json()["action"] == "deliver_now"

        # Non-required during quiet hours defers to digest; duplicate suppressed by PostgreSQL unique key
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


def test_product_e2e_real_git_worktree_parallel_patch_tournament(tmp_path: Path) -> None:
    """R1-E PRODUCT_E2E: Real git repo, real git worktrees from identical Base SHA, real pytest execution, winner & cleanup."""
    repo = tmp_path / "sample_repo"
    repo.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "r1",
        "GIT_AUTHOR_EMAIL": "r1@local",
        "GIT_COMMITTER_NAME": "r1",
        "GIT_COMMITTER_EMAIL": "r1@local",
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

    # Independent patches applied to isolated worktrees
    (wt1 / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n")
    (wt2 / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a * b\n")

    # Execute real pytest in each isolated worktree
    p1 = subprocess.run([sys.executable, "-m", "pytest", "-q", "test_calc.py"], cwd=wt1, capture_output=True, text=True)
    p2 = subprocess.run([sys.executable, "-m", "pytest", "-q", "test_calc.py"], cwd=wt2, capture_output=True, text=True)

    suite = AdvancedFactorySuite(allowed_repos=frozenset({"sample_repo"}))

    def _remove_wt(path: str) -> None:
        subprocess.run(["git", "worktree", "remove", "--force", path], cwd=repo, check=True, capture_output=True)

    outcome = suite.tournament.run(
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
    assert not wt2.exists()  # loser worktree genuinely removed by git worktree remove
    assert wt1.exists()


def test_product_e2e_real_subprocess_resource_governor_and_composition_roots() -> None:
    """R1-F / R1-A / R1-D PRODUCT_E2E: Real child process RSS measurement + canonical composition root wiring."""
    # Spawn real child subprocess allocating ~20MB and reporting its real RSS in MiB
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

    # Canonical aiagent_core.resources admission check
    allowed_ok, _ = evaluate_host_admission(
        used_ram_mb=real_rss_mb, cpu_pct=10.0, queue_depth=1, open_fds=32, max_ram_mb=4096
    )
    assert allowed_ok is True
    allowed_denied, reason = evaluate_host_admission(
        used_ram_mb=3800, cpu_pct=10.0, queue_depth=1, open_fds=32, max_ram_mb=4096
    )
    assert allowed_denied is False and "RAM" in reason

    # Canonical system_status fail-closed production preflight
    pf = build_preflight_and_cost_projection(
        profile="production", kvm_attested=False, sentinel_reachable=True, rls_enabled=True
    )
    assert pf["preflightPassed"] is False and "kvm_isolation_attestation" in pf["missingRequirements"]

    # Verify all remaining canonical composition-root entrypoints instantiate cleanly
    rt_hooks = RuntimeCompletionHooks(allowed_tools=frozenset({"search", "http_fetch"}))
    assert rt_hooks.result_verifier is not None
    br_caps = BrowserCompletionCapabilities(jev_enabled=False)
    assert br_caps.jev_adapter.enabled is False
    sk_eng, hook_disp = build_self_improvement_engine()
    assert sk_eng is not None and hook_disp is not None
    rad, ord_guard = build_autonomous_discovery()
    assert rad is not None and ord_guard is not None
    assert probe_optional_browser_adapters()["lightpanda"] == "DISABLED_BY_DEFAULT"
    assert build_telegram_channel_adapter(pairing_secret="0123456789abcdef") is not None
    assert build_artifact_versioning_and_deckcraft()["deckcraft"].verified is False
    router, handoff, roi_cls = build_device_routing_and_handoff()
    assert router is not None and handoff is not None and roi_cls is not None
