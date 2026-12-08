"""R9-05 Actual 5-Service OS Subprocess E2E & R9-04 Concurrency/Recovery Acceptance Suite.

Launches all 5 real backend services as actual OS subprocesses under least-privilege PostgreSQL roles:
  1. aiagent_gateways.servers model
  2. aiagent_gateways.servers tool
  3. aiagent_core.relay_main
  4. aiagent_runtime.worker
  5. aiagent_api.app

Only the external OpenAI-compatible HTTP SSE endpoint is mocked locally so we can assert
exact HTTP payloads sent to the upstream model provider (including canonical memory injection
and post-revocation exclusion).
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from aiagent_core import admin, commands, config, memory_tombstones, memory_writer
from aiagent_core.commands import Scope
from aiagent_core.db import Database
from aiagent_core.queue import QueuePort
from aiagent_domain import uuid7
from aiagent_gateways.context_ingest import MemoryIngest
from aiagent_gateways.context_keys import KeyRing
from aiagent_gateways.memory_indexer import MemoryExtractionWorker
from aiagent_gateways.model_gateway import BackgroundExtractionUnknownError
from conftest import PG, PgEnv, drop_database, make_database

pytestmark = pytest.mark.pg


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _OpenAICompatFixture:
    """Minimal local OpenAI-compatible HTTP SSE server recording all received chat requests."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._port = _free_port()
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                with fixture._lock:
                    fixture.requests.append(payload)

                msgs = payload.get("messages") or []
                sys_texts = [str(m.get("content") or "") for m in msgs if m.get("role") == "system"]
                joined_sys = "\n".join(sys_texts)
                user_texts = [str(m.get("content") or "") for m in msgs if m.get("role") == "user"]
                joined_user = "\n".join(user_texts)

                is_mem0_extract = (
                    "Personal Information Organizer" in joined_sys
                    or '"facts"' in joined_sys
                    or "extract facts" in joined_sys.lower()
                )
                if is_mem0_extract:
                    if "Please remember" in joined_user:
                        reply = json.dumps({"facts": ["User prefers Osaka matcha green tea with zero sugar"]})
                    else:
                        reply = json.dumps({"facts": []})
                elif "Osaka matcha" in joined_user:
                    reply = "Noted your preference for Osaka matcha green tea with zero sugar."
                else:
                    reply = "Completed request successfully."

                chunks = [
                    {
                        "id": f"chatcmpl-{uuid7()}",
                        "object": "chat.completion.chunk",
                        "choices": [
                            {"index": 0, "delta": {"role": "assistant", "content": reply}, "finish_reason": None}
                        ],
                    },
                    {
                        "id": f"chatcmpl-{uuid7()}",
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 48, "completion_tokens": 24, "total_tokens": 72},
                    },
                ]
                body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
                encoded = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = ThreadingHTTPServer(("127.0.0.1", self._port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._port}/v1/chat/completions"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def snapshot_requests(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.requests)


def _wait_readyz(url: str, proc: subprocess.Popen[str], name: str, timeout_s: float = 25.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last_err = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            stderr = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"{name} exited early ({proc.returncode}): {stderr[-2000:]}")
        try:
            with urllib.request.urlopen(url, timeout=1.5) as resp:
                body = resp.read().decode("utf-8")
                if resp.status == 200:
                    data = json.loads(body)
                    if data.get("ready") is True:
                        return data
                    last_err = body
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')}"
        except Exception as exc:
            last_err = repr(exc)
        time.sleep(0.25)
    raise RuntimeError(f"Timed out waiting for {name} /readyz at {url}: {last_err}")


class _ActualFiveServiceCluster:
    """Manages all 5 real backend services as OS subprocesses."""

    def __init__(self, pg_env: PgEnv, llm_fixture: _OpenAICompatFixture, tmp_path: Path) -> None:
        self.pg_env = pg_env
        self.llm = llm_fixture
        self.tmp_path = tmp_path

        self.model_rpc_port = _free_port()
        self.model_health_port = _free_port()
        self.tool_rpc_port = _free_port()
        self.tool_health_port = _free_port()
        self.relay_health_port = _free_port()
        self.runtime_health_port = _free_port()
        self.api_port = _free_port()

        self.api_model_key = secrets.token_hex(32)
        self.runtime_model_key = secrets.token_hex(32)
        self.api_tool_key = secrets.token_hex(32)
        self.runtime_tool_key = secrets.token_hex(32)
        self.context_key_hex = secrets.token_hex(32)
        self.tombstone_hmac_hex = secrets.token_hex(32)
        self.tombstone_path = str(tmp_path / "r9_tombstones.log")
        memory_tombstones.TombstoneLog(
            self.tombstone_path, integrity_key=bytes.fromhex(self.tombstone_hmac_hex)
        ).initialize()

        self.procs: dict[str, subprocess.Popen[str]] = {}
        self.readyz: dict[str, dict[str, Any]] = {}

    @property
    def api_base_url(self) -> str:
        return f"http://127.0.0.1:{self.api_port}"

    def _base_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        env.update(
            {
                "AIAGENT_PROFILE": "development",
                "AIAGENT_MEMORY_SEMANTIC_ENABLED": "1",
                "AIAGENT_MEMORY_EXTRACTION_ENABLED": "1",
                "AIAGENT_MEMORY_AUTOSAVE_ENABLED": "1",
                "AIAGENT_MEMORY_EMBEDDING_PROVIDER": "fake",
                "AIAGENT_MEMORY_EMBEDDING_MODEL": "embed-v1",
                "AIAGENT_MEMORY_EMBEDDING_DIMS": "64",
                "AIAGENT_MEMORY_INDEX_POLL_S": "0.2",
                "AIAGENT_MEMORY_TOMBSTONE_LOG": self.tombstone_path,
                "AIAGENT_MEMORY_TOMBSTONE_HMAC_KEY": self.tombstone_hmac_hex,
                "AIAGENT_MODEL": "local-llm",
            }
        )
        return env

    def _spawn(self, name: str, module: str, args: list[str], extra_env: dict[str, str]) -> subprocess.Popen[str]:
        env = self._base_env()
        env.update(extra_env)
        proc = subprocess.Popen(
            [sys.executable, "-m", module, *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.procs[name] = proc
        return proc

    def _relay_env(self) -> dict[str, str]:
        return {
            "AIAGENT_RELAY_DSN": self.pg_env.dsn["relay"],
            "AIAGENT_HEALTH_PORT": str(self.relay_health_port),
            "AIAGENT_RELAY_INTERVAL_S": "0.5",
        }

    def start(self) -> None:
        routes_json = json.dumps(
            {
                "fake-gateway": [{"provider": "openai_compat", "model": "local-llm"}],
                "local-llm": [{"provider": "openai_compat", "model": "local-llm"}],
            }
        )
        rates_json = json.dumps(
            {
                "fake-gateway": {"inputMicroUsdPer1M": 100000, "outputMicroUsdPer1M": 200000},
                "local-llm": {"inputMicroUsdPer1M": 100000, "outputMicroUsdPer1M": 200000},
                "openai_compat:local-llm": {"inputMicroUsdPer1M": 100000, "outputMicroUsdPer1M": 200000},
            }
        )

        # 1. Model Gateway
        p_model = self._spawn(
            "model_gateway",
            "aiagent_gateways.servers",
            ["model"],
            {
                "AIAGENT_MODEL_GATEWAY_DSN": self.pg_env.dsn["model_gateway"],
                "AIAGENT_MODEL_GATEWAY_RPC_KEYS": f"api={self.api_model_key},runtime={self.runtime_model_key}",
                "AIAGENT_MODEL_GATEWAY_ENDPOINT": f"tcp:127.0.0.1:{self.model_rpc_port}",
                "AIAGENT_HEALTH_PORT": str(self.model_health_port),
                "AIAGENT_CONTEXT_ARTIFACT_KEY": self.context_key_hex,
                "AIAGENT_OPENAI_COMPAT_URL": self.llm.url,
                "AIAGENT_OPENAI_COMPAT_EXTERNAL": "0",
                "AIAGENT_OPENAI_COMPAT_MODELS": "local-llm",
                "AIAGENT_MODEL_ROUTES_JSON": routes_json,
                "AIAGENT_MODEL_RATES_JSON": rates_json,
            },
        )
        self.readyz["model_gateway"] = _wait_readyz(
            f"http://127.0.0.1:{self.model_health_port}/readyz", p_model, "model_gateway"
        )

        # 2. Tool Gateway
        p_tool = self._spawn(
            "tool_gateway",
            "aiagent_gateways.servers",
            ["tool"],
            {
                "AIAGENT_TOOL_GATEWAY_DSN": self.pg_env.dsn["tool_gateway"],
                "AIAGENT_TOOL_GATEWAY_RPC_KEYS": f"api={self.api_tool_key},runtime={self.runtime_tool_key}",
                "AIAGENT_TOOL_GATEWAY_ENDPOINT": f"tcp:127.0.0.1:{self.tool_rpc_port}",
                "AIAGENT_HEALTH_PORT": str(self.tool_health_port),
            },
        )
        self.readyz["tool_gateway"] = _wait_readyz(
            f"http://127.0.0.1:{self.tool_health_port}/readyz", p_tool, "tool_gateway"
        )

        # 3. Relay + Scheduler
        p_relay = self._spawn("relay", "aiagent_core.relay_main", [], self._relay_env())
        self.readyz["relay"] = _wait_readyz(f"http://127.0.0.1:{self.relay_health_port}/readyz", p_relay, "relay")

        # 4. Runtime Worker
        p_runtime = self._spawn(
            "runtime_worker",
            "aiagent_runtime.worker",
            [],
            {
                "AIAGENT_RUNTIME_DSN": self.pg_env.dsn["runtime"],
                "AIAGENT_CHECKPOINTER_DSN": self.pg_env.dsn["checkpointer"],
                "AIAGENT_MODEL_GATEWAY_ENDPOINT": f"tcp:127.0.0.1:{self.model_rpc_port}",
                "AIAGENT_TOOL_GATEWAY_ENDPOINT": f"tcp:127.0.0.1:{self.tool_rpc_port}",
                "AIAGENT_RUNTIME_MODEL_RPC_KEY": self.runtime_model_key,
                "AIAGENT_RUNTIME_TOOL_RPC_KEY": self.runtime_tool_key,
                "AIAGENT_HEALTH_PORT": str(self.runtime_health_port),
            },
        )
        self.readyz["runtime_worker"] = _wait_readyz(
            f"http://127.0.0.1:{self.runtime_health_port}/readyz", p_runtime, "runtime_worker"
        )

        # 5. API Server
        p_api = self._spawn(
            "api",
            "aiagent_api.app",
            [],
            {
                "AIAGENT_API_DSN": self.pg_env.dsn["api"],
                "AIAGENT_API_HOST": "127.0.0.1",
                "AIAGENT_API_PORT": str(self.api_port),
                "AIAGENT_MODEL_GATEWAY_ENDPOINT": f"tcp:127.0.0.1:{self.model_rpc_port}",
                "AIAGENT_API_MODEL_RPC_KEY": self.api_model_key,
                "AIAGENT_TOOL_GATEWAY_ENDPOINT": f"tcp:127.0.0.1:{self.tool_rpc_port}",
                "AIAGENT_API_TOOL_RPC_KEY": self.api_tool_key,
            },
        )
        self.readyz["api"] = _wait_readyz(f"http://127.0.0.1:{self.api_port}/readyz", p_api, "api")

    def restart_relay(self) -> dict[str, Any]:
        old = self.procs.pop("relay", None)
        if old is not None:
            old.terminate()
            try:
                old.wait(timeout=10)
            except subprocess.TimeoutExpired:
                old.kill()
                old.wait(timeout=5)
        p_relay = self._spawn("relay", "aiagent_core.relay_main", [], self._relay_env())
        res = _wait_readyz(f"http://127.0.0.1:{self.relay_health_port}/readyz", p_relay, "relay(restarted)")
        self.readyz["relay_restarted"] = res
        return res

    def stop(self) -> None:
        for proc in reversed(list(self.procs.values())):
            if proc.poll() is None:
                proc.terminate()
        for proc in reversed(list(self.procs.values())):
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        self.procs.clear()


@pytest.fixture(scope="module")
def r9_pg() -> Any:
    if not PG:
        pytest.skip("AIAGENT_TEST_PG_URL not set")
    env = make_database("aiagent_r9_e2e")
    yield env
    drop_database(env.name)


@pytest.fixture(scope="module")
def r9_cluster(r9_pg: PgEnv, tmp_path_factory: pytest.TempPathFactory) -> Any:
    llm = _OpenAICompatFixture()
    llm.start()
    cluster = _ActualFiveServiceCluster(r9_pg, llm, tmp_path_factory.mktemp("r9_cluster"))
    try:
        cluster.start()
        yield cluster
    finally:
        cluster.stop()
        llm.stop()


def _wait_until(predicate: Any, *, timeout_s: float = 25.0, interval_s: float = 0.25, desc: str = "condition") -> Any:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval_s)
    raise AssertionError(f"Timed out waiting for {desc} after {timeout_s}s")


def test_r9_e2e_a_actual_five_services_memory_lifecycle_and_revocation(
    r9_pg: PgEnv,
    r9_cluster: _ActualFiveServiceCluster,
) -> None:
    """PASS_PRODUCT_E2E: Full 5-service OS subprocess lifecycle (Consent -> Task A -> Relay -> Extraction -> pgvector -> Retrieve -> Task B injection -> Revoke -> Task C exclusion)."""
    # Verify all 5 services passed /readyz
    for svc in ("model_gateway", "tool_gateway", "relay", "runtime_worker", "api"):
        assert r9_cluster.readyz[svc]["ready"] is True

    ten = admin.provision_tenant(r9_pg.owner)
    headers = {"Authorization": f"Bearer {ten['token']}"}
    owner_db = Database(r9_pg.owner, max_size=4)
    try:
        with httpx.Client(base_url=r9_cluster.api_base_url, headers=headers, timeout=15.0) as client:
            # 1. Grant managed_mem0 and embedding provider consents
            r_consent = client.post("/v1/memory/consents/managed_mem0")
            assert r_consent.status_code == 201, r_consent.text
            r_emb_consent = client.post("/v1/memory/consents/fake")
            assert r_emb_consent.status_code == 201, r_emb_consent.text

            # 2. Task A via real API (never calling control.finish_segment() directly)
            r_task_a = client.post(
                "/v1/tasks",
                json={
                    "schemaVersion": "1.0",
                    "goal": "Please remember that I prefer Osaka matcha green tea with zero sugar.",
                    "profile": "default",
                },
            )
            assert r_task_a.status_code == 201, r_task_a.text
            task_a_id = r_task_a.json()["taskId"]

            # Wait for real RuntimeWorker to complete Task A
            def _task_a_done() -> Any:
                with owner_db.conn() as c:
                    row = c.execute(
                        "SELECT id::text, status_code FROM agent.runs WHERE tenant_id=%s::uuid AND task_id=%s::uuid",
                        (ten["tenantId"], task_a_id),
                    ).fetchone()
                    return row if (row and row["status_code"] == "SUCCEEDED") else None

            run_a = _wait_until(_task_a_done, timeout_s=30.0, desc="Task A SUCCEEDED by real RuntimeWorker")
            run_a_id = str(run_a["id"])

            with owner_db.conn() as c:
                pgv_row = c.execute("SELECT agent.pgvector_available() AS ok").fetchone()
                pgvector_avail = bool(pgv_row and pgv_row["ok"])

            # Wait for real OutboxRelay + MemoryExtractionWorker + MemoryIndexWorker to complete
            def _extraction_and_index_done() -> Any:
                with owner_db.conn() as c:
                    ex = c.execute(
                        "SELECT status, attempt_id::text FROM agent.memory_extraction_executions"
                        " WHERE tenant_id=%s::uuid AND task_id=%s::uuid AND run_id=%s::uuid",
                        (ten["tenantId"], task_a_id, run_a_id),
                    ).fetchone()
                    if not ex or ex["status"] != "COMPLETED":
                        return None
                    if pgvector_avail:
                        vec = c.execute(
                            "SELECT memory_id::text FROM agent.memory_semantic_vectors"
                            " WHERE tenant_id=%s::uuid AND task_id=%s::uuid AND embedding_vector IS NOT NULL",
                            (ten["tenantId"], task_a_id),
                        ).fetchone()
                        return (ex, str(vec["memory_id"])) if vec else None
                    mem = c.execute(
                        "SELECT id::text AS memory_id FROM agent.memory_records"
                        " WHERE tenant_id=%s::uuid AND task_id=%s::uuid",
                        (ten["tenantId"], task_a_id),
                    ).fetchone()
                    return (ex, str(mem["memory_id"])) if mem else None

            ex_row, memory_id = _wait_until(
                _extraction_and_index_done,
                timeout_s=30.0,
                desc="real MemoryExtractionWorker COMPLETED & canonical memory indexed",
            )
            assert ex_row["status"] == "COMPLETED"

            # Verify model_attempts & cost_usage_records for background extraction
            with owner_db.conn() as c:
                att = c.execute(
                    "SELECT stream, run_lease_epoch, status_code FROM agent.model_attempts"
                    " WHERE tenant_id=%s::uuid AND task_id=%s::uuid AND run_id=%s::uuid"
                    "   AND stream='background:memory_extract'",
                    (ten["tenantId"], task_a_id, run_a_id),
                ).fetchone()
                assert att is not None
                assert int(att["run_lease_epoch"]) == 0
                assert str(att["status_code"]) == "COMPLETED"

                cost = c.execute(
                    "SELECT metering_kind_code, usage_kind FROM agent.cost_usage_records"
                    " WHERE tenant_id=%s::uuid AND task_id=%s::uuid AND run_id=%s::uuid"
                    "   AND metering_kind_code='model_memory_extract_tokens'",
                    (ten["tenantId"], task_a_id, run_a_id),
                ).fetchone()
                assert cost is not None
                assert str(cost["usage_kind"]) in ("MEASURED", "ESTIMATED")

            # 3. Verify POST /v1/memory/managed/retrieve uses canonical_memory single authority
            r_ret = client.post(
                "/v1/memory/managed/retrieve",
                json={"query": "Osaka matcha green tea", "top_k": 5},
            )
            assert r_ret.status_code == 200, r_ret.text
            ret_body = r_ret.json()
            assert ret_body["authority"] == "canonical_memory"
            if pgvector_avail:
                assert ret_body["retrievalMode"] == "pgvector_semantic"
                assert ret_body["usedKeywordFallback"] is False
            else:
                assert ret_body["retrievalMode"] == "keyword_fallback"
                assert ret_body["usedKeywordFallback"] is True
            assert any("Osaka matcha" in str(it.get("text", "")) for it in ret_body["items"])

            # 4. Task B: verify real HTTP request to upstream LLM fixture includes extracted memory in system context
            reqs_before_b = len(r9_cluster.llm.snapshot_requests())
            r_task_b = client.post(
                "/v1/tasks",
                json={"schemaVersion": "1.0", "goal": "What Osaka matcha green tea do I prefer?", "profile": "default"},
            )
            assert r_task_b.status_code == 201, r_task_b.text
            task_b_id = r_task_b.json()["taskId"]

            def _task_b_done() -> bool:
                with owner_db.conn() as c:
                    row = c.execute(
                        "SELECT status_code FROM agent.runs WHERE tenant_id=%s::uuid AND task_id=%s::uuid",
                        (ten["tenantId"], task_b_id),
                    ).fetchone()
                    return bool(row and row["status_code"] == "SUCCEEDED")

            _wait_until(_task_b_done, timeout_s=30.0, desc="Task B SUCCEEDED")
            reqs_for_b = r9_cluster.llm.snapshot_requests()[reqs_before_b:]
            task_b_sys_prompts = [
                str(m.get("content") or "")
                for req in reqs_for_b
                for m in (req.get("messages") or [])
                if m.get("role") == "system" and "Personal Information Organizer" not in str(m.get("content") or "")
            ]
            assert any("Osaka matcha" in sp for sp in task_b_sys_prompts), (
                f"Extracted canonical memory missing from Task B upstream HTTP system prompt: {task_b_sys_prompts!r}"
            )

            # 5. Revoke memory via API
            r_rev = client.delete(f"/v1/tasks/{task_a_id}/memory/{memory_id}")
            assert r_rev.status_code == 200, r_rev.text

            def _revoked_in_vectors() -> bool:
                with owner_db.conn() as c:
                    row = c.execute(
                        "SELECT revoked_at FROM agent.memory_records WHERE tenant_id=%s::uuid AND id=%s::uuid",
                        (ten["tenantId"], memory_id),
                    ).fetchone()
                    return bool(row and row["revoked_at"] is not None)

            _wait_until(_revoked_in_vectors, timeout_s=15.0, desc="memory revoked in DB")

            # 6. Task C: verify revoked memory is EXCLUDED from upstream LLM HTTP system context
            reqs_before_c = len(r9_cluster.llm.snapshot_requests())
            r_task_c = client.post(
                "/v1/tasks",
                json={
                    "schemaVersion": "1.0",
                    "goal": "Tell me my Osaka matcha preference again.",
                    "profile": "default",
                },
            )
            assert r_task_c.status_code == 201, r_task_c.text
            task_c_id = r_task_c.json()["taskId"]

            def _task_c_done() -> bool:
                with owner_db.conn() as c:
                    row = c.execute(
                        "SELECT status_code FROM agent.runs WHERE tenant_id=%s::uuid AND task_id=%s::uuid",
                        (ten["tenantId"], task_c_id),
                    ).fetchone()
                    return bool(row and row["status_code"] == "SUCCEEDED")

            _wait_until(_task_c_done, timeout_s=30.0, desc="Task C SUCCEEDED")
            reqs_for_c = r9_cluster.llm.snapshot_requests()[reqs_before_c:]
            task_c_sys_prompts = [
                str(m.get("content") or "")
                for req in reqs_for_c
                for m in (req.get("messages") or [])
                if m.get("role") == "system" and "Personal Information Organizer" not in str(m.get("content") or "")
            ]
            assert task_c_sys_prompts, "Expected at least one upstream LLM call for Task C"
            assert all("Osaka matcha" not in sp for sp in task_c_sys_prompts), (
                f"Revoked memory leaked into Task C upstream HTTP system prompt: {task_c_sys_prompts!r}"
            )
    finally:
        owner_db.close()


def test_r9_e2e_b_actual_five_services_periodic_goal_restart_and_ledger(
    r9_pg: PgEnv,
    r9_cluster: _ActualFiveServiceCluster,
) -> None:
    """PASS_PRODUCT_E2E: Periodic cron goal across real Scheduler + RuntimeWorker + Cost Ledger + relay_main restart."""
    ten = admin.provision_tenant(r9_pg.owner)
    headers = {"Authorization": f"Bearer {ten['token']}"}
    owner_db = Database(r9_pg.owner, max_size=4)
    try:
        with httpx.Client(base_url=r9_cluster.api_base_url, headers=headers, timeout=15.0) as client:
            r_goal = client.post(
                "/v1/goals",
                json={
                    "objective": "Periodic status check for R9 E2E-B",
                    "goal_kind": "periodic",
                    "cron_expr": "*/5 * * * *",
                    "budget_micro_usd": 500000,
                },
            )
            assert r_goal.status_code in (200, 201), r_goal.text
            goal_id = r_goal.json()["id"]

            # Trigger Cycle 1 by making next_eval_at immediately due
            with owner_db.tx() as c:
                c.execute(
                    "UPDATE agent.persistent_goals SET next_eval_at = now() - interval '1 second'"
                    " WHERE tenant_id=%s::uuid AND id=%s::uuid",
                    (ten["tenantId"], goal_id),
                )

            def _cycle_done(target_cycles: int) -> Any:
                with owner_db.conn() as c:
                    row = c.execute(
                        "SELECT completed_cycles, active_task_id, next_eval_at, state, spent_micro_usd"
                        " FROM agent.persistent_goals WHERE tenant_id=%s::uuid AND id=%s::uuid",
                        (ten["tenantId"], goal_id),
                    ).fetchone()
                    if row and int(row["completed_cycles"]) >= target_cycles and row["active_task_id"] is None:
                        return row
                    return None

            g1 = _wait_until(lambda: _cycle_done(1), timeout_s=30.0, desc="Goal Cycle 1 completed")
            assert int(g1["completed_cycles"]) == 1
            assert g1["next_eval_at"] is not None
            assert g1["next_eval_at"] > datetime.now(UTC)

            # Stop and restart relay_main OS subprocess and verify /readyz returns 200
            restarted_ready = r9_cluster.restart_relay()
            assert restarted_ready["ready"] is True

            # Trigger Cycle 2 after relay_main restart
            with owner_db.tx() as c:
                c.execute(
                    "UPDATE agent.persistent_goals SET next_eval_at = now() - interval '1 second'"
                    " WHERE tenant_id=%s::uuid AND id=%s::uuid",
                    (ten["tenantId"], goal_id),
                )

            g2 = _wait_until(lambda: _cycle_done(2), timeout_s=30.0, desc="Goal Cycle 2 completed after relay restart")
            assert int(g2["completed_cycles"]) == 2
            assert g2["next_eval_at"] is not None
            assert g2["next_eval_at"] > datetime.now(UTC)

            # Verify 2 distinct tasks & cost ledger entries recorded
            with owner_db.conn() as c:
                tasks_cnt = c.execute(
                    "SELECT count(*) AS cnt FROM agent.tasks WHERE tenant_id=%s::uuid AND owner_user_id=%s::uuid",
                    (ten["tenantId"], ten["userId"]),
                ).fetchone()
                assert tasks_cnt is not None and int(tasks_cnt["cnt"]) >= 2
                cost_cnt = c.execute(
                    "SELECT count(*) AS cnt FROM agent.cost_usage_records WHERE tenant_id=%s::uuid",
                    (ten["tenantId"],),
                ).fetchone()
                assert cost_cnt is not None and int(cost_cnt["cnt"]) >= 2
    finally:
        owner_db.close()


def test_r9_04_concurrent_commit_reuse_extracted_and_unknown_park(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not PG:
        pytest.skip("AIAGENT_TEST_PG_URL not set")
    r9_pg = make_database("aiagent_r9_04")
    """PASS_SERVICE_INTEGRATION: 2-thread commit race (1 memory_records row), EXTRACTED 0-LLM reuse, and UNKNOWN park (0-LLM retry)."""
    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.setenv("AIAGENT_MEMORY_SEMANTIC_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MEMORY_EXTRACTION_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_MEMORY_AUTOSAVE_ENABLED", "1")

    ten = admin.provision_tenant(r9_pg.owner)
    owner_db = Database(r9_pg.owner, max_size=4)
    mgw_db = r9_pg.db("model_gateway", max_size=6)
    ring = KeyRing.single(secrets.token_bytes(32))
    ingest = MemoryIngest(mgw_db, ring, max_bytes=2_000_000)

    def _seed_succeeded_run(goal_text: str) -> tuple[str, str]:
        with owner_db.tx() as c:
            created = commands.create_task_tx(
                c,
                tenant_id=ten["tenantId"],
                owner_user_id=ten["userId"],
                workspace_id=ten["workspaceId"],
                goal=goal_text,
                profile="default",
                actor={"type": "user", "id": ten["userId"]},
            )
        tid = str(created["taskId"])
        rid = str(created["runId"])
        with owner_db.tx() as c:
            c.execute(
                "UPDATE agent.runs SET status_code='SUCCEEDED', result_text='Done' WHERE tenant_id=%s::uuid AND id=%s::uuid",
                (ten["tenantId"], rid),
            )
            c.execute(
                "UPDATE agent.tasks SET status_code='SUCCEEDED' WHERE tenant_id=%s::uuid AND id=%s::uuid",
                (ten["tenantId"], tid),
            )
        return tid, rid

    try:
        # Grant managed_mem0 consent
        memory_writer.grant_memory_consent(
            owner_db,
            Scope(ten["tenantId"], ten["userId"], ten["workspaceId"]),
            recipient="managed_mem0",
        )

        # (a) 2-thread concurrent barrier commit race -> strictly 1 memory_records row
        task_race, run_race = _seed_succeeded_run("Concurrent commit race test")
        now = datetime.now(UTC)
        expires = now + timedelta(days=365)
        _, model_version, _ = config.configured_embedding_provider_and_model()
        digest = "race_digest_0123456789"
        art1 = ingest.put_source(
            tenant_id=ten["tenantId"],
            owner_id=ten["userId"],
            workspace_id=ten["workspaceId"],
            task_id=task_race,
            source_ref=task_race,
            locator_ref="mem0:race1",
            observed_at=now.isoformat(),
            body=b"pref: concurrent fact",
        )
        art2 = ingest.put_source(
            tenant_id=ten["tenantId"],
            owner_id=ten["userId"],
            workspace_id=ten["workspaceId"],
            task_id=task_race,
            source_ref=task_race,
            locator_ref="mem0:race2",
            observed_at=now.isoformat(),
            body=b"pref: concurrent fact",
        )
        barrier = threading.Barrier(2)
        results: list[tuple[str, bool]] = []
        errors: list[BaseException] = []
        res_lock = threading.Lock()

        def _commit_worker(art_id: str) -> None:
            try:
                barrier.wait(timeout=10.0)
                with mgw_db.tx() as c:
                    row = c.execute(
                        "SELECT memory_id::text, created FROM agent.memory_extract_commit_canonical_idempotent("
                        "%s::uuid, %s::uuid, %s::uuid, %s::uuid, %s::uuid, 1, %s, %s::uuid, %s::uuid,"
                        " 'managed_mem0', 'approved_setting', %s, %s, %s, true)",
                        (
                            ten["tenantId"],
                            ten["userId"],
                            ten["workspaceId"],
                            task_race,
                            run_race,
                            digest,
                            str(uuid7()),
                            art_id,
                            now,
                            expires,
                            model_version,
                        ),
                    ).fetchone()
                assert row is not None
                with res_lock:
                    results.append((str(row["memory_id"]), bool(row["created"])))
            except BaseException as exc:
                with res_lock:
                    errors.append(exc)

        t1 = threading.Thread(target=_commit_worker, args=(art1,))
        t2 = threading.Thread(target=_commit_worker, args=(art2,))
        t1.start()
        t2.start()
        t1.join(timeout=15.0)
        t2.join(timeout=15.0)
        assert not errors, f"Concurrent commit errors: {errors!r}"
        assert len(results) == 2
        assert results[0][0] == results[1][0]
        assert sorted(r[1] for r in results) == [False, True]
        with owner_db.conn() as c:
            cnt = c.execute(
                "SELECT count(*) AS cnt FROM agent.memory_records WHERE tenant_id=%s::uuid AND task_id=%s::uuid",
                (ten["tenantId"], task_race),
            ).fetchone()
            assert cnt is not None and int(cnt["cnt"]) == 1

        # (b) EXTRACTED state recovery -> 0 LLM calls, commits canonical memory, transitions to COMPLETED
        task_reuse, run_reuse = _seed_succeeded_run("Reuse extracted facts test")
        with owner_db.tx() as c:
            inc = int(
                c.execute("SELECT restore_incarnation FROM agent.schema_control WHERE singleton").fetchone()[
                    "restore_incarnation"
                ]
            )  # type: ignore[index]
            c.execute(
                "INSERT INTO agent.memory_extraction_executions"
                "(tenant_id, task_id, run_id, source_revision, status, worker_id, restore_incarnation, facts_json)"
                " VALUES (%s::uuid, %s::uuid, %s::uuid, 1, 'EXTRACTED', 'dead-worker', %s,"
                ' \'[{"key":"drink.pref","value":"Kyoto sencha","kind":"preference","confidence":0.9,"entities":["sencha"]}]\'::jsonb)',
                (ten["tenantId"], task_reuse, run_reuse, inc),
            )
        q_owner = QueuePort(owner_db)
        q_owner.enqueue(
            "memory_extract",
            ten["tenantId"],
            f"r9-reuse:{run_reuse}",
            {
                "tenantId": ten["tenantId"],
                "ownerUserId": ten["userId"],
                "taskId": task_reuse,
                "runId": run_reuse,
                "restoreIncarnation": inc,
            },
        )
        llm_calls_reuse = 0

        def _counting_complete(sys_p: str, conv: str, **kw: Any) -> str:
            nonlocal llm_calls_reuse
            llm_calls_reuse += 1
            return '{"facts": []}'

        def _ingest_put(tid: str, oid: str, wid: str, task_id: str, text: str, loc: str) -> str:
            return ingest.put_source(
                tenant_id=tid,
                owner_id=oid,
                workspace_id=wid,
                task_id=task_id,
                source_ref=task_id,
                locator_ref=loc,
                observed_at=datetime.now(UTC).isoformat(),
                body=text.encode("utf-8"),
            )

        w_reuse = MemoryExtractionWorker(
            mgw_db,
            worker_id="r9-reuse-worker",
            complete_fn=_counting_complete,
            ingest_put_fn=_ingest_put,
        )
        saved = w_reuse.run_once()
        assert saved == 1
        assert llm_calls_reuse == 0
        with owner_db.conn() as c:
            st = c.execute(
                "SELECT status FROM agent.memory_extraction_executions"
                " WHERE tenant_id=%s::uuid AND task_id=%s::uuid AND run_id=%s::uuid",
                (ten["tenantId"], task_reuse, run_reuse),
            ).fetchone()
            assert st is not None and str(st["status"]) == "COMPLETED"

        # (c) BackgroundExtractionUnknownError -> parks UNKNOWN, subsequent retry makes 0 LLM calls
        task_unk, run_unk = _seed_succeeded_run("Unknown error park test")
        q_owner.enqueue(
            "memory_extract",
            ten["tenantId"],
            f"r9-unk-1:{run_unk}",
            {
                "tenantId": ten["tenantId"],
                "ownerUserId": ten["userId"],
                "taskId": task_unk,
                "runId": run_unk,
                "restoreIncarnation": inc,
            },
        )
        llm_calls_unk = 0

        def _raising_unknown(sys_p: str, conv: str, **kw: Any) -> str:
            nonlocal llm_calls_unk
            llm_calls_unk += 1
            raise BackgroundExtractionUnknownError("simulated mid-stream disconnect")

        w_unk = MemoryExtractionWorker(
            mgw_db,
            worker_id="r9-unk-worker",
            complete_fn=_raising_unknown,
            ingest_put_fn=_ingest_put,
        )
        assert w_unk.run_once() == 0
        assert llm_calls_unk == 1
        with owner_db.conn() as c:
            st_u = c.execute(
                "SELECT status FROM agent.memory_extraction_executions"
                " WHERE tenant_id=%s::uuid AND task_id=%s::uuid AND run_id=%s::uuid",
                (ten["tenantId"], task_unk, run_unk),
            ).fetchone()
            assert st_u is not None and str(st_u["status"]) == "UNKNOWN"

        # Re-enqueue duplicate job -> must PARK_UNKNOWN with 0 additional LLM calls
        q_owner.enqueue(
            "memory_extract",
            ten["tenantId"],
            f"r9-unk-2:{run_unk}",
            {
                "tenantId": ten["tenantId"],
                "ownerUserId": ten["userId"],
                "taskId": task_unk,
                "runId": run_unk,
                "restoreIncarnation": inc,
            },
        )
        assert w_unk.run_once() == 0
        assert llm_calls_unk == 1
    finally:
        mgw_db.close()
        owner_db.close()
        drop_database(r9_pg.name)
