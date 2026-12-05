"""PostgreSQL integration tests for W4-AI-02 Resource Governance (RES-T01..RES-T04)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from aiagent_api.app import create_app
from aiagent_core import admin, config, control, relay_main
from aiagent_core.db import Database
from aiagent_core.queue import QueuePort
from aiagent_core.relay import OutboxRelay
from aiagent_core.resources import (
    RESOURCE_PROFILES,
    ResourceGovernor,
    collect_resource_snapshot,
)
from aiagent_gateways.executors import ExecutorUnknown
from aiagent_gateways.tool_gateway import ToolGateway
from aiagent_runtime.adapter import SegmentOutcome
from aiagent_runtime.worker import RuntimeWorker
from conftest import PG, PgEnv, drop_database, make_database
from fastapi.testclient import TestClient
from helpers import auth, q, run_of, state, submit

pytestmark = pytest.mark.pg


@pytest.fixture(scope="module")
def res_pg() -> Iterator[PgEnv]:
    if not PG:
        pytest.skip("AIAGENT_TEST_PG_URL not set")
    env = make_database("aiagent_res")
    yield env
    drop_database(env.name)


@pytest.fixture(scope="module")
def res_dbs(res_pg: PgEnv) -> Iterator[dict[str, Database]]:
    out = {k: res_pg.db(k, max_size=8) for k in res_pg.dsn}
    out["owner"] = Database(res_pg.owner, max_size=4)
    yield out
    for d in out.values():
        d.close()


@pytest.fixture()
def res_tenant(res_pg: PgEnv) -> dict[str, str]:
    return admin.provision_tenant(res_pg.owner)


class _StubSegmentRuntime:
    """Fast deterministic segment runtime driving real DB Checkpoint HEAD commits without external LLM calls."""

    def __init__(self, model_db: Database) -> None:
        self.model_db = model_db

    async def run_segment(self, claim: control.Claim, profile: str, *, on_delta: Any = None) -> SegmentOutcome:
        del profile, on_delta
        text = f"ok:{claim.run_id[:8]}"
        with self.model_db.tx() as c:
            control.append_head(
                c,
                claim,
                "assistant",
                {"kind": "assistant", "content": text, "tool_calls": []},
                writer="model_gateway",
                stream="main",
            )
        return SegmentOutcome("FINAL", text=text)


def _write_cg(
    root: Path, *, pct: float, total_bytes: int = 1000 * 1024 * 1024, oom: int = 0
) -> tuple[Path, Path, Path]:
    cg = root / "cg" / "aiagent" / "runtime"
    cg.mkdir(parents=True, exist_ok=True)
    (cg / "memory.current").write_text(f"{int(total_bytes * pct)}\n", encoding="utf-8")
    (cg / "memory.max").write_text(f"{total_bytes}\n", encoding="utf-8")
    (cg / "memory.events").write_text(f"oom {oom}\noom_kill {oom}\nhigh 0\n", encoding="utf-8")
    (cg / "memory.stat").write_text("anon 1024\nfile 1024\nkernel 512\n", encoding="utf-8")
    proc_cg = root / "proc_self_cg"
    proc_cg.write_text("0::/aiagent/runtime\n", encoding="utf-8")
    proc_root = root / "proc"
    (proc_root / "self" / "fd").mkdir(parents=True, exist_ok=True)
    (proc_root / "meminfo").write_text("MemTotal: 2097152 kB\nMemAvailable: 1048576 kB\n", encoding="utf-8")
    (proc_root / "self" / "status").write_text("VmRSS: 65536 kB\nThreads: 2\n", encoding="utf-8")
    (proc_root / "self" / "smaps_rollup").write_text("Pss: 49152 kB\n", encoding="utf-8")
    return root / "cg", proc_root, proc_cg


# --------------------------------------------------------------------------- RES-T01
def test_res_t01_20_tasks_vertical_and_resources_projection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    res_pg: PgEnv,
    res_dbs: dict[str, Database],
    res_tenant: dict[str, str],
) -> None:
    del res_pg
    monkeypatch.setenv("AIAGENT_RESOURCE_PROFILE", "development-core-2g")
    cg_root, proc_root, proc_cg = _write_cg(tmp_path, pct=0.15, total_bytes=2048 * 1024 * 1024)
    gov = ResourceGovernor(
        RESOURCE_PROFILES["development-core-2g"],
        snapshot_provider=lambda: collect_resource_snapshot(
            role="runtime", cgroup_root=cg_root, proc_root=proc_root, proc_cgroup_path=proc_cg
        ),
    )
    app = create_app(res_dbs["api"], resource_governor=gov)
    with TestClient(app) as client:
        # Unauthenticated projection request must fail closed.
        assert client.get("/v1/resources").status_code == 401

        headers = auth(res_tenant)
        task_ids = [submit(client, res_tenant, f"res-t01 task {i}") for i in range(20)]

        relay = OutboxRelay(res_dbs["relay"], "res-t01-relay")
        while relay.run_once() > 0:
            pass

        rt = _StubSegmentRuntime(res_dbs["model_gateway"])
        worker = RuntimeWorker(
            res_dbs["runtime"],
            rt,  # type: ignore[arg-type]
            worker_id="res-t01-w1",
            concurrency=1,
            governor=gov,
        )
        stopping = asyncio.Event()
        done = asyncio.run(worker.run(stopping, max_jobs=20, idle_exit=True))
        assert done == 20

        for tid in task_ids:
            st = state(client, res_tenant, tid)
            assert st["state"] == "SUCCEEDED", st

        res = client.get("/v1/resources", headers=headers)
        assert res.status_code == 200
        proj = res.json()
        assert proj["resourceProfile"] == "development-core-2g"
        assert proj["pools"]["dbPoolMax"] == 4
        assert proj["admission"]["run"]["active"] == 0
        assert proj["leakMonitor"]["jobsProcessed"] == 20
        assert proj["leakMonitor"]["suspected"] is False


# --------------------------------------------------------------------------- RES-T02
def test_res_t02_synthetic_cgroup_pressure_drain_and_recovery(
    tmp_path: Path,
    res_pg: PgEnv,
    res_dbs: dict[str, Database],
    res_tenant: dict[str, str],
) -> None:
    del res_pg
    prof = RESOURCE_PROFILES["development-core-2g"]
    cg_drain, proc_drain, proc_cg_drain = _write_cg(tmp_path / "drain", pct=0.88)
    cg_emerg, proc_emerg, proc_cg_emerg = _write_cg(tmp_path / "emerg", pct=0.96, oom=1)
    cg_ok, proc_ok, proc_cg_ok = _write_cg(tmp_path / "ok", pct=0.35)
    mode = {"cur": "ok"}

    def snap_provider() -> Any:
        if mode["cur"] == "drain":
            return collect_resource_snapshot(cgroup_root=cg_drain, proc_root=proc_drain, proc_self_cgroup=proc_cg_drain)
        if mode["cur"] == "emerg":
            return collect_resource_snapshot(cgroup_root=cg_emerg, proc_root=proc_emerg, proc_self_cgroup=proc_cg_emerg)
        return collect_resource_snapshot(cgroup_root=cg_ok, proc_root=proc_ok, proc_self_cgroup=proc_cg_ok)

    gov = ResourceGovernor(prof, snapshot_provider=snap_provider)
    app = create_app(res_dbs["api"], resource_governor=gov)
    with TestClient(app) as client:
        headers = auth(res_tenant)

        # Create a baseline task and a queued task before pressure hits.
        existing_tid = submit(client, res_tenant, "pre-pressure task")
        pending_tid = submit(client, res_tenant, "queued-for-next-worker")
        relay = OutboxRelay(res_dbs["relay"], "res-t02-relay")
        while relay.run_once() > 0:
            pass

        # Drive synthetic cgroup pressure to 88% sustained -> DRAINING.
        mode["cur"] = "drain"
        for _ in range(3):
            dec = gov.evaluate()
        assert dec.pressure_level == "DRAINING"

        # New task submission is rejected with 429 RESOURCE_EXHAUSTED + Retry-After.
        rejected = client.post(
            "/v1/tasks",
            headers=headers,
            json={"schemaVersion": "1.0", "goal": "blocked under drain"},
        )
        assert rejected.status_code == 429
        assert rejected.json()["error"] == "RESOURCE_EXHAUSTED"
        assert int(rejected.headers["Retry-After"]) >= 1

        # Control-plane status and cancel for existing tasks remain available!
        assert client.get(f"/v1/tasks/{existing_tid}", headers=headers).status_code == 200
        cancel_resp = client.post(f"/v1/tasks/{existing_tid}/cancel", headers=headers)
        assert cancel_resp.status_code in (200, 409)

        # Worker observing DRAINING stops claiming and leaves durable jobs for recovery worker.
        w1 = RuntimeWorker(
            res_dbs["runtime"],
            _StubSegmentRuntime(res_dbs["model_gateway"]),  # type: ignore[arg-type]
            worker_id="res-t02-w1",
            concurrency=1,
            governor=gov,
        )
        processed_under_pressure = asyncio.run(w1.run(asyncio.Event(), idle_exit=True))
        assert processed_under_pressure == 0
        assert gov.can_claim()[0] is False

        # EMERGENCY_STOP (96% / OOM) makes /readyz return 503 and triggers immediate worker recycle.
        mode["cur"] = "emerg"
        gov.evaluate()
        ready_resp = client.get("/readyz")
        assert ready_resp.status_code == 503
        assert ready_resp.json()["ready"] is False
        w1_emerg = RuntimeWorker(
            res_dbs["runtime"],
            _StubSegmentRuntime(res_dbs["model_gateway"]),  # type: ignore[arg-type]
            worker_id="res-t02-w1-emerg",
            concurrency=1,
            governor=gov,
        )
        assert asyncio.run(w1_emerg.run(asyncio.Event(), idle_exit=True)) == 0
        assert w1_emerg.recycle_reason == "PRESSURE_EMERGENCY_STOP"

        # Fresh replacement worker with healthy governor recovers and finishes the durable job (and settles cancelled one).
        gov_healthy = ResourceGovernor(
            prof,
            snapshot_provider=lambda: collect_resource_snapshot(
                cgroup_root=cg_ok, proc_root=proc_ok, proc_self_cgroup=proc_cg_ok
            ),
        )
        w2 = RuntimeWorker(
            res_dbs["runtime"],
            _StubSegmentRuntime(res_dbs["model_gateway"]),  # type: ignore[arg-type]
            worker_id="res-t02-w2",
            concurrency=1,
            governor=gov_healthy,
        )
        recovered = asyncio.run(w2.run(asyncio.Event(), idle_exit=True))
        assert recovered >= 1
        assert state(client, res_tenant, pending_tid)["state"] == "SUCCEEDED"


# --------------------------------------------------------------------------- RES-T03
def test_res_t03_worker_kill_stale_claim_refused_and_unknown_not_resent(
    res_pg: PgEnv,
    res_dbs: dict[str, Database],
    res_tenant: dict[str, str],
) -> None:
    app = create_app(res_dbs["api"])
    with TestClient(app) as client:
        tid = submit(client, res_tenant, "res-t03 crash recovery")
        relay = OutboxRelay(res_dbs["relay"], "res-t03-relay")
        while relay.run_once() > 0:
            pass

        queue = QueuePort(res_dbs["runtime"])
        job1 = queue.dequeue("run", "res-t03-dead-worker")
        assert job1 is not None
        p = job1.pointer()
        stale_claim = control.claim_run(
            res_dbs["runtime"],
            p.tenant_id,
            p.run_id,
            "res-t03-dead-worker",
            lease_s=0.1,
            expected_incarnation=p.restore_incarnation,
        )
        control.mark_running(res_dbs["runtime"], stale_claim)

        # Simulate worker crash & lease expiration by expiring DB leases directly.
        q(
            res_pg.owner,
            "UPDATE agent.runs SET lease_expires_at = now() - interval '2 seconds' WHERE id=%s RETURNING 1",
            (p.run_id,),
        )
        q(
            res_pg.owner,
            "UPDATE queue.jobs SET locked_until = now() - interval '2 seconds' WHERE id=%s RETURNING 1",
            (job1.id,),
        )

        # Replacement worker reclaims with newer lease_epoch / attempt_fence.
        job2 = queue.dequeue("run", "res-t03-recovery-worker")
        assert job2 is not None and job2.attempt_fence > job1.attempt_fence
        fresh_claim = control.claim_run(
            res_dbs["runtime"],
            p.tenant_id,
            p.run_id,
            "res-t03-recovery-worker",
            lease_s=30.0,
            expected_incarnation=p.restore_incarnation,
        )
        assert fresh_claim.lease_epoch > stale_claim.lease_epoch

        # Stale worker's late finish and ACK are fenced out.
        with pytest.raises(control.FencedOut):
            control.finish_segment(res_dbs["runtime"], stale_claim, "SUCCEEDED", result_text="stale-should-fail")
        assert queue.ack(job1, "DONE") is False

        # Unknown external effect on an irreversible tool is never auto-retried by ToolGateway.
        class UnknownOnceExecutor:
            def __init__(self) -> None:
                self.calls = 0

            def destination(self) -> None:
                return None

            async def execute(self, effect_key: str, args: dict[str, Any], permit: str | None) -> dict[str, Any]:
                self.calls += 1
                raise ExecutorUnknown("worker_killed_mid_send")

            async def query(self, effect_key: str, permit: str | None = None) -> None:
                return None

        ex = UnknownOnceExecutor()
        gw = ToolGateway(res_dbs["tool_gateway"], {"http_message": ex})
        with res_dbs["model_gateway"].tx() as c:
            control.append_head(
                c,
                fresh_claim,
                "assistant",
                {
                    "kind": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "tc-msg-1", "name": "send_message", "args": {"to": "alice", "body": "hello"}}
                    ],
                },
                writer="model_gateway",
                stream="main",
            )
        control.mark_running(res_dbs["runtime"], fresh_claim)
        pending = asyncio.run(gw.submit(fresh_claim, "tc-msg-1", "send_message", {"to": "alice", "body": "hello"}))
        assert pending["status"] == "PENDING_APPROVAL"
        st_ap = state(client, res_tenant, tid)
        apr = st_ap["approvals"][0]
        assert (
            client.post(
                f"/v1/approvals/{apr['id']}/decision",
                headers=auth(res_tenant),
                json={
                    "schemaVersion": "1.0",
                    "decision": "APPROVED",
                    "requestSha256": apr["requestSha256"],
                    "expectedRecordVersion": apr["recordVersion"],
                },
            ).status_code
            == 200
        )
        unknown_res = asyncio.run(gw.submit(fresh_claim, "tc-msg-1", "send_message", {"to": "alice", "body": "hello"}))
        assert unknown_res["status"] == "UNKNOWN"
        assert ex.calls == 1
        # A subsequent duplicate submit must NOT re-execute the irreversible side effect.
        retry_res = asyncio.run(gw.submit(fresh_claim, "tc-msg-1", "send_message", {"to": "alice", "body": "hello"}))
        assert retry_res["status"] == "UNKNOWN"
        assert ex.calls == 1

        res_finish = control.finish_segment(
            res_dbs["runtime"], fresh_claim, "WAITING_RECONCILIATION", error_code="UNKNOWN_EFFECT"
        )
        assert res_finish == "WAITING_RECONCILIATION"
        assert queue.ack(job2, "WAITING_RECONCILIATION") is True
        assert state(client, res_tenant, tid)["run"]["state"] == "WAITING_RECONCILIATION"
        assert run_of(res_pg.owner, tid)["lease_epoch"] == fresh_claim.lease_epoch
        gw.close()


# --------------------------------------------------------------------------- RES-T04
def test_res_t04_core_2g_disables_optional_runners_and_keeps_production_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    res_dbs: dict[str, Database],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.setenv("AIAGENT_RESOURCE_PROFILE", "development-core-2g")
    monkeypatch.setenv("AIAGENT_WATCH_AUTO_DISPATCH_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_EVENT_INGESTION_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_EVENT_INGESTION_AUTO_WORKER", "1")

    watch_runner, event_sup = relay_main._build_optional_runners(res_dbs["relay"], "owner-2g")
    assert watch_runner is None
    assert event_sup is None

    # Production safety gate stays fail-closed even when resource profile is development-core-2g.
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_ISOLATION_ATTESTATION_FILE", str(tmp_path / "missing.json"))
    with pytest.raises(config.ConfigError, match="isolation attestation"):
        config.require_isolation("runtime_worker")
