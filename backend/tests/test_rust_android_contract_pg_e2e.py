"""Real PostgreSQL 15 + FastAPI + Queue + Runtime Worker + Fake Model Provider contract test
for `client-app-android` (`AndroidAppSession` + `AndroidTransportWorker` + streaming SAF upload).

Strictly distinct from Android Emulator / Device GUI E2E (which remains PARKED_EXTERNAL on Linux).
Gated on `AIAGENT_ANDROID_HARNESS_BIN` (not generic `CI`).
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from aiagent_api.app import create_app
from aiagent_core import admin
from aiagent_core.db import Database
from aiagent_multimodal.pipeline import InProcessParserExecutor
from conftest import PgEnv
from stack import Stack

pytestmark = pytest.mark.pg


def _model_catalog(_tenant_id: str) -> dict[str, Any]:
    return {
        "schemaVersion": "1.0",
        "gatewayConnected": True,
        "profile": "test",
        "catalogRevision": "1",
        "models": [
            {
                "model": "fake-gateway",
                "enabled": True,
                "revision": "1",
                "status": "READY_DEV",
                "reason": "OK",
                "selectable": True,
                "externalRecipient": False,
                "capabilities": None,
                "rate": {"configured": False},
            },
        ],
    }


def _start_uvicorn_thread(app: Any) -> tuple[int, uvicorn.Server, threading.Thread, socket.socket]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = int(sock.getsockname()[1])
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(cfg)
    th = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    th.start()
    deadline = time.time() + 10.0
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn failed to start within 10s"
    return port, server, th, sock


def _resolve_harness_bin() -> Path | None:
    env_bin = os.environ.get("AIAGENT_ANDROID_HARNESS_BIN")
    if env_bin:
        return Path(env_bin)
    target_dir = os.environ.get("CARGO_TARGET_DIR")
    if target_dir:
        cand = Path(target_dir) / "debug" / "examples" / "android_product_contract_harness"
        if cand.is_file():
            return cand
    repo_root = Path(__file__).resolve().parents[2]
    cand = repo_root / "client-ui-rs" / "target" / "debug" / "examples" / "android_product_contract_harness"
    return cand if cand.is_file() else None


def test_pg_rust_android_product_contract_harness(
    stack: Stack,
    pg: PgEnv,
    dbs: dict[str, Database],
    tmp_path: Path,
) -> None:
    """Runs `android_product_contract_harness` against real PostgreSQL 15 + FastAPI + Worker."""
    harness_bin = _resolve_harness_bin()
    if harness_bin is None or not harness_bin.is_file():
        if os.environ.get("AIAGENT_ANDROID_HARNESS_BIN"):
            pytest.fail(f"AIAGENT_ANDROID_HARNESS_BIN not found: {harness_bin}")
        pytest.skip("android_product_contract_harness binary not built; build client-app-android example first")

    t1 = admin.provision_tenant(pg.owner)
    old_env = {
        k: os.environ.get(k)
        for k in (
            "AIAGENT_MODEL_GATEWAY_ENDPOINT",
            "AIAGENT_API_MODEL_RPC_KEY",
            "AIAGENT_MEMORY_TOMBSTONE_LOG",
            "AIAGENT_MEMORY_TOMBSTONE_HMAC_KEY",
        )
    }
    os.environ["AIAGENT_MODEL_GATEWAY_ENDPOINT"] = f"tcp:127.0.0.1:{stack.ports['model']}"
    os.environ["AIAGENT_API_MODEL_RPC_KEY"] = stack.keys["api_model"]
    os.environ.update(stack.tombstone_env())

    app = create_app(
        dbs["api"],
        multimodal_blob_root=tmp_path / "mmi-blobs",
        multimodal_executor=InProcessParserExecutor(),
        model_catalog_provider=_model_catalog,
    )
    port, srv, th, sock = _start_uvicorn_thread(app)
    try:
        run_env = os.environ.copy()
        run_env["AIAGENT_LIVE_BACKEND_ORIGIN"] = f"http://127.0.0.1:{port}"
        run_env["AIAGENT_LIVE_ACCESS_TOKEN"] = t1["token"]
        stop_worker = threading.Event()

        def _pump_worker() -> None:
            while not stop_worker.is_set():
                stack.worker(AIAGENT_RESOURCE_PROFILE="standard-8g")
                stop_worker.wait(0.25)

        worker_th = threading.Thread(target=_pump_worker, daemon=True)
        worker_th.start()
        try:
            proc = subprocess.run(
                [str(harness_bin)],
                env=run_env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        finally:
            stop_worker.set()
            worker_th.join(timeout=10)
        assert proc.returncode == 0, (
            f"android_product_contract_harness failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        result = json.loads(proc.stdout)
        assert result["allFlowsPassed"] is True
        assert result["androidDeviceGuiE2eStatus"] == "PARKED_EXTERNAL"
        assert result["flows"]["canonicalModelsFetched"] is True
        assert result["flows"]["messageSentAndAssistantReplyPersisted"] is True
        assert result["flows"]["streamingSafAttachmentUploadAndCleanup"] is True
        assert result["flows"]["logoutIdentityRotationAndFailClosed"] is True

        out_path = os.environ.get("AIAGENT_R8_ANDROID_OUT")
        if out_path:
            Path(out_path).write_text(
                json.dumps(result, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        sock.close()
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
