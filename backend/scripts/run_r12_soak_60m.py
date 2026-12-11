#!/usr/bin/env python3
"""R12-06 60-Minute Integrated Soak Test Runner.

Runs a controlled, continuous integrated soak test completely isolated from
production Cloudflare Tunnel (loopback 127.0.0.1 ephemeral ports + ephemeral
PG15 database) exercising:
  - Real PostgreSQL 15 + Real FastAPI backend serving compiled Rust/WASM bundle
  - Real Playwright Chromium session(s) on `/rust-web`
  - HTTP API connect/reconnect & auth session continuity
  - Real SSE streaming (`/v1/tasks/{task_id}/events/stream`) connect, event
    receipt, disconnect & reconnect with Last-Event-ID resumption
  - Real WebSocket relay/session (`/v1/soak/ws/relay`) connect, heartbeat &
    message roundtrip, disconnect & reconnect
  - Real local Unix-socket IPC/Bridge subprocess health & roundtrip loop

Usage:
    cd backend
    uv run python scripts/run_r12_soak_60m.py \
        --duration-minutes 60 \
        --output-json /tmp/r12-soak-60m.json
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

try:
    from fastapi import WebSocket as _FastApiWebSocket
except ImportError:  # pragma: no cover - allows `--help` without backend venv
    _FastApiWebSocket = Any  # type: ignore[misc, assignment]
from urllib.parse import urlsplit, urlunsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_TESTS_DIR = REPO_ROOT / "backend" / "tests"
if str(BACKEND_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_TESTS_DIR))


def _iso_utc() -> str:
    return datetime.now(UTC).isoformat()


def _with_db(url: str, dbname: str, user: str | None = None, password: str | None = None) -> str:
    parsed = urlsplit(url)
    netloc = parsed.netloc
    if user is not None:
        host = netloc.rsplit("@", 1)[-1]
        netloc = f"{user}:{password}@{host}"
    return urlunsplit((parsed.scheme, netloc, "/" + dbname, parsed.query, parsed.fragment))


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 2)


def _latency_summary(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "p50": 0.0, "p95": 0.0, "max": 0.0}
    return {
        "count": len(values),
        "p50": _percentile(values, 50.0),
        "p95": _percentile(values, 95.0),
        "max": round(max(values), 2),
    }


def _git_head_sha() -> str:
    try:
        git_bin = shutil.which("git") or "/usr/bin/git"
        return subprocess.check_output(  # noqa: S603
            [git_bin, "rev-parse", "HEAD"],
            cwd=str(REPO_ROOT),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
    except Exception:
        return "unknown"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_rust_web_dist(cli_dir: str | None) -> Path:
    if cli_dir:
        return Path(cli_dir).resolve()
    env_dir = os.environ.get("AIAGENT_RUST_WEB_DIST_DIR")
    if env_dir:
        return Path(env_dir).resolve()
    return (REPO_ROOT / "client" / "dist" / "rust-web").resolve()


def _resolve_chromium_executable() -> str | None:
    for candidate in ("/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"):
        if Path(candidate).is_file():
            return candidate
    return shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")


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
            {
                "model": "fake-gateway-fast",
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


# ---------------------------------------------------------------------------
# Linux /proc process tree telemetry (zero external psutil dependency)
# ---------------------------------------------------------------------------


def _read_single_proc_metrics(pid: int) -> dict[str, int] | None:
    proc_dir = Path(f"/proc/{pid}")
    try:
        status_text = (proc_dir / "status").read_text(encoding="utf-8")
    except Exception:
        return None
    rss_kb = 0
    threads = 0
    for line in status_text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                rss_kb = int(parts[1])
        elif line.startswith("Threads:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                threads = int(parts[1])
    fd_count = 0
    try:
        fd_count = sum(1 for _ in (proc_dir / "fd").iterdir())
    except Exception:
        fd_count = 0
    return {"rss_kb": rss_kb, "fd_count": fd_count, "thread_count": threads}


def _read_proc_cmdline(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


def _build_ppid_map() -> dict[int, list[int]]:
    children_map: dict[int, list[int]] = {}
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return children_map
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat_text = (entry / "stat").read_text(encoding="utf-8")
            rparen = stat_text.rfind(")")
            if rparen == -1:
                continue
            fields = stat_text[rparen + 2 :].split()
            if len(fields) >= 2:
                ppid = int(fields[1])
                children_map.setdefault(ppid, []).append(pid)
        except (OSError, ValueError):
            continue
    return children_map


def _collect_descendants(root_pid: int, children_map: dict[int, list[int]]) -> set[int]:
    visited: set[int] = set()
    stack = [root_pid]
    while stack:
        cur = stack.pop()
        if cur in visited:
            continue
        visited.add(cur)
        for child in children_map.get(cur, ()):
            if child not in visited:
                stack.append(child)
    return visited


def _sample_process_groups(root_pid: int, ipc_pid: int | None) -> dict[str, dict[str, int]]:
    children_map = _build_ppid_map()
    all_pids = _collect_descendants(root_pid, children_map)
    ipc_pids = _collect_descendants(ipc_pid, children_map) if ipc_pid else set()

    groups: dict[str, dict[str, int]] = {
        "backend": {"rss_kb": 0, "fd_count": 0, "thread_count": 0, "proc_count": 0},
        "chromium": {"rss_kb": 0, "fd_count": 0, "thread_count": 0, "proc_count": 0},
        "ipc_bridge": {"rss_kb": 0, "fd_count": 0, "thread_count": 0, "proc_count": 0},
    }

    for pid in all_pids:
        metrics = _read_single_proc_metrics(pid)
        if metrics is None:
            continue
        if pid in ipc_pids:
            bucket = "ipc_bridge"
        else:
            cmd = _read_proc_cmdline(pid).lower()
            bucket = "chromium" if any(tok in cmd for tok in ("chromium", "chrome", "headless_shell")) else "backend"
        g = groups[bucket]
        g["rss_kb"] += metrics["rss_kb"]
        g["fd_count"] += metrics["fd_count"]
        g["thread_count"] += metrics["thread_count"]
        g["proc_count"] += 1

    return groups


def _linear_slope_per_hour(points: list[tuple[float, float]]) -> float:
    """Ordinary least-squares slope in units-per-hour for (elapsed_s, value) pairs."""
    if len(points) < 2:
        return 0.0
    xs = [p[0] / 3600.0 for p in points]
    ys = [p[1] for p in points]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom <= 1e-12:
        return 0.0
    numer = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True))
    return round(numer / denom, 3)


def _summarize_series(samples: list[dict[str, Any]], group: str, field: str) -> dict[str, Any]:
    points: list[tuple[float, float]] = []
    for s in samples:
        grp = s.get("processes", {}).get(group, {})
        val = grp.get(field)
        elapsed_s = s.get("elapsed_s")
        if val is not None and elapsed_s is not None:
            points.append((float(elapsed_s), float(val)))
    if not points:
        return {"initial": 0, "peak": 0, "final": 0, "delta": 0, "slope_per_hour": 0.0}
    vals = [p[1] for p in points]
    return {
        "initial": round(vals[0], 2),
        "peak": round(max(vals), 2),
        "final": round(vals[-1], 2),
        "delta": round(vals[-1] - vals[0], 2),
        "slope_per_hour": _linear_slope_per_hour(points),
    }


# ---------------------------------------------------------------------------
# Local Unix-socket IPC/Bridge subprocess (real cross-process IPC loop)
# ---------------------------------------------------------------------------

_IPC_BRIDGE_SERVER_SCRIPT = r"""
import json
import os
import signal
import socket
import sys
import time

sock_path = sys.argv[1]
if os.path.exists(sock_path):
    os.unlink(sock_path)

srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(sock_path)
os.chmod(sock_path, 0o600)
srv.listen(16)
srv.settimeout(0.5)

running = True

def _stop(_sig, _frame):
    global running
    running = False

signal.signal(signal.SIGTERM, _stop)
signal.signal(signal.SIGINT, _stop)

started_at = time.monotonic()
handled = 0

try:
    while running:
        try:
            conn, _ = srv.accept()
        except TimeoutError:
            continue
        except OSError:
            break
        with conn:
            conn.settimeout(5.0)
            buf = b""
            while running:
                try:
                    chunk = conn.recv(4096)
                except TimeoutError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    handled += 1
                    try:
                        req = json.loads(line.decode("utf-8"))
                        op = req.get("op")
                        if op == "health":
                            resp = {
                                "ok": True,
                                "op": "health",
                                "pid": os.getpid(),
                                "uptime_s": round(time.monotonic() - started_at, 2),
                                "handled": handled,
                            }
                        elif op == "roundtrip":
                            resp = {
                                "ok": True,
                                "op": "roundtrip",
                                "seq": req.get("seq"),
                                "nonce": req.get("nonce"),
                                "pid": os.getpid(),
                            }
                        else:
                            resp = {"ok": False, "error": f"unknown_op:{op}"}
                    except Exception as exc:
                        resp = {"ok": False, "error": str(exc)}
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
finally:
    srv.close()
    if os.path.exists(sock_path):
        try:
            os.unlink(sock_path)
        except OSError:
            pass
"""


def _ipc_roundtrip_sync(sock_path: Path, seq: int, timeout_s: float = 5.0) -> tuple[bool, float, str | None]:
    nonce = secrets.token_hex(8)
    t0 = time.perf_counter()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
            cli.settimeout(timeout_s)
            cli.connect(str(sock_path))

            # Health check
            cli.sendall((json.dumps({"op": "health"}) + "\n").encode("utf-8"))
            health_line = b""
            while b"\n" not in health_line:
                chunk = cli.recv(4096)
                if not chunk:
                    return False, (time.perf_counter() - t0) * 1000.0, "ipc_health_eof"
                health_line += chunk
            health_resp = json.loads(health_line.split(b"\n", 1)[0].decode("utf-8"))
            if not health_resp.get("ok"):
                return False, (time.perf_counter() - t0) * 1000.0, f"ipc_health_failed:{health_resp}"

            # Payload roundtrip
            cli.sendall((json.dumps({"op": "roundtrip", "seq": seq, "nonce": nonce}) + "\n").encode("utf-8"))
            rt_line = b""
            while b"\n" not in rt_line:
                chunk = cli.recv(4096)
                if not chunk:
                    return False, (time.perf_counter() - t0) * 1000.0, "ipc_roundtrip_eof"
                rt_line += chunk
            rt_resp = json.loads(rt_line.split(b"\n", 1)[0].decode("utf-8"))
            if not rt_resp.get("ok") or rt_resp.get("nonce") != nonce or rt_resp.get("seq") != seq:
                return False, (time.perf_counter() - t0) * 1000.0, f"ipc_roundtrip_mismatch:{rt_resp}"

        return True, round((time.perf_counter() - t0) * 1000.0, 2), None
    except Exception as exc:
        return False, round((time.perf_counter() - t0) * 1000.0, 2), str(exc)


# ---------------------------------------------------------------------------
# Browser helpers
# ---------------------------------------------------------------------------

BROWSER_METRICS_JS = """() => {
    const diagObj = window.__RUST_V8_DIAG__;
    let diag = {};
    let wasmBytes = null;
    if (diagObj) {
        try {
            if (typeof diagObj.statusJson === 'function') {
                diag = JSON.parse(diagObj.statusJson());
            }
        } catch (_) {}
        try {
            if (typeof diagObj.wasmMemoryBytes === 'function') {
                wasmBytes = diagObj.wasmMemoryBytes();
            }
        } catch (_) {}
    }
    const jsHeap = (performance && performance.memory) ? performance.memory.usedJSHeapSize : null;
    return {
        js_heap_used_bytes: jsHeap,
        wasm_memory_bytes: wasmBytes,
        dom_node_count: document.querySelectorAll('*').length,
        message_dom_count: document.querySelectorAll('#v8-message-list .v8-msg').length,
        sse_reconnect_count: diag.sseReconnectCount ?? null,
    };
}"""


async def _launch_browser(playwright_obj: Any) -> Any:
    launch_kwargs: dict[str, Any] = {
        "headless": True,
        "args": ["--no-sandbox", "--disable-dev-shm-usage", "--enable-precise-memory-info"],
    }
    if os.environ.get("AIAGENT_USE_SYSTEM_CHROMIUM") == "1":
        exe = _resolve_chromium_executable()
        if exe:
            launch_kwargs["executable_path"] = exe
        return await playwright_obj.chromium.launch(**launch_kwargs)

    try:
        return await playwright_obj.chromium.launch(**launch_kwargs)
    except Exception:
        exe = _resolve_chromium_executable()
        if not exe:
            raise
        launch_kwargs["executable_path"] = exe
        return await playwright_obj.chromium.launch(**launch_kwargs)


async def _ensure_chat_view(page: Any) -> None:
    ws_hidden = await page.locator("#v8-workspace").get_attribute("hidden")
    if ws_hidden is None:
        await page.locator("#btn-home").click()
        await page.wait_for_timeout(150)
    overlay_hidden = await page.locator("#v8-history-overlay").get_attribute("hidden")
    if overlay_hidden is None:
        await page.locator("#btn-home").click()
        await page.wait_for_timeout(150)
    await page.locator("#v8-input").wait_for(state="visible", timeout=10_000)


async def _start_fresh_chat(page: Any) -> None:
    await page.locator("#btn-home").click()
    await page.locator("#v8-history-overlay:not([hidden])").wait_for(timeout=5_000)
    await page.locator("#btn-new-chat").click()
    await page.locator("#v8-input").wait_for(state="visible", timeout=10_000)


# ---------------------------------------------------------------------------
# Main integrated soak runner
# ---------------------------------------------------------------------------


async def _run_soak(args: argparse.Namespace) -> dict[str, Any]:
    # Deferred runtime imports so `--help` works in any Python environment.
    import httpx
    import uvicorn
    import websockets
    from aiagent_api.app import create_app
    from aiagent_api.mcp_registry import PostgresMcpRegistryStore
    from aiagent_core import admin, migrate
    from aiagent_core.db import Database, connect
    from aiagent_gateways.mcp_authority import PostgresMcpAuthority
    from aiagent_multimodal.pipeline import InProcessParserExecutor
    from fastapi import WebSocketDisconnect
    from playwright.async_api import async_playwright
    from stack import Stack

    pg_url = args.pg_url or os.environ.get("AIAGENT_TEST_PG_URL")
    if not pg_url:
        raise RuntimeError("AIAGENT_TEST_PG_URL or --pg-url is required")

    rust_dist = _resolve_rust_web_dist(args.rust_web_dist_dir)
    wasm_path = rust_dist / "pkg" / "client_app_web_bg.wasm"
    if not (rust_dist / "index.html").is_file() or not wasm_path.is_file():
        raise RuntimeError(f"Rust/WASM dist bundle missing at {rust_dist}")

    target_duration_seconds = (
        float(args.duration_seconds) if args.duration_seconds is not None else float(args.duration_minutes) * 60.0
    )
    if target_duration_seconds <= 0:
        raise ValueError("Soak duration must be > 0")

    wasm_sha256 = _sha256_file(wasm_path)
    head_sha = _git_head_sha()
    started_at = _iso_utc()

    os.environ["AIAGENT_PROFILE"] = "test"
    os.environ["AIAGENT_EVENT_INGESTION_ENABLED"] = "1"
    os.environ["AIAGENT_SKILLS_ENABLED"] = "1"
    os.environ["AIAGENT_MARKETPLACE_ENABLED"] = "1"
    os.environ["AIAGENT_ARTIFACT_GEN_ENABLED"] = "1"

    db_name = f"aiagent_r12_soak_{secrets.token_hex(4)}"
    role_pw = "r12soak-" + secrets.token_hex(8)
    role_prefix = f"aiagent_r12_{secrets.token_hex(3)}_"
    with connect(pg_url) as conn:
        conn.execute(f'CREATE DATABASE "{db_name}"')

    owner_dsn = _with_db(pg_url, db_name)
    dbs: dict[str, Database] = {}
    stack: Stack | None = None
    server: uvicorn.Server | None = None
    thread: threading.Thread | None = None
    sock: socket.socket | None = None
    ipc_proc: subprocess.Popen[str] | None = None
    tmp_dir = Path(tempfile.mkdtemp(prefix="r12_soak_60m_"))
    ipc_sock_path = tmp_dir / "r12_ipc_bridge.sock"

    # Counters & telemetry
    connect_count = 0
    reconnect_count = 0
    sse_events_received = 0
    sse_reconnects = 0
    wss_messages_received = 0
    wss_reconnects = 0
    ipc_roundtrips = 0
    ipc_errors = 0
    iterations = 0
    chat_messages_sent = 0
    reloads_verified = 0
    chat_rotations = 0
    transient_reconnect_errors = 0

    pre_login_console_errors: list[dict[str, str]] = []
    post_login_console_errors: list[dict[str, str]] = []
    page_errors: list[dict[str, str]] = []
    http_5xx_events: list[dict[str, Any]] = []
    unhandled_failures: list[dict[str, Any]] = []
    action_latencies_ms: list[float] = []
    ipc_latencies_ms: list[float] = []
    ws_latencies_ms: list[float] = []
    samples: list[dict[str, Any]] = []
    failure_reasons: list[str] = []

    soak_t0 = time.monotonic()

    try:
        # 1. Provision isolated PG15 schema, roles, tenant, and backend runtime stack
        migrate.up(owner_dsn)
        logins = admin.create_logins(owner_dsn, {k: role_pw for k in admin.GROUPS}, prefix=role_prefix)
        dsns = {k: _with_db(pg_url, db_name, v, role_pw) for k, v in logins.items()}
        tenant = admin.provision_tenant(owner_dsn)
        token = str(tenant["token"])

        dbs = {k: Database(dsns[k], max_size=16) for k in dsns}
        dbs["owner"] = Database(owner_dsn, max_size=8)

        stack = Stack(dsns, tmp_dir / "stack", owner_dsn=owner_dsn).start_all()
        os.environ["AIAGENT_MODEL_GATEWAY_ENDPOINT"] = f"tcp:127.0.0.1:{stack.ports['model']}"
        os.environ["AIAGENT_API_MODEL_RPC_KEY"] = stack.keys["api_model"]
        os.environ["AIAGENT_ARTIFACT_GEN_BLOB_ROOT"] = str(tmp_dir / "art-blobs")
        os.environ.update(stack.tombstone_env())

        app = create_app(
            dbs["api"],
            rust_web_dist_dir=rust_dist,
            rust_web_enabled=True,
            multimodal_blob_root=tmp_dir / "mmi-blobs",
            multimodal_executor=InProcessParserExecutor(),
            model_catalog_provider=_model_catalog,
            mcp_registry_store=PostgresMcpRegistryStore(
                dbs["api"],
                authority=PostgresMcpAuthority(dbs["tool_gateway"]),
            ),
        )

        # Mount an authenticated loopback-only WebSocket relay route on the soak app
        # to exercise real ASGI WebSocket connect, heartbeat, payload echo & reconnect.
        ws_relay_secret = secrets.token_hex(24)

        @app.websocket("/v1/soak/ws/relay")
        async def _soak_ws_relay(websocket: _FastApiWebSocket) -> None:
            presented = (websocket.headers.get("x-soak-ws-token") or "").strip()
            has_session = bool(websocket.cookies.get("aiagent_session"))
            if presented != ws_relay_secret or not has_session:
                await websocket.close(code=1008, reason="UNAUTHORIZED")
                return
            await websocket.accept()
            await websocket.send_json({"type": "welcome", "ts": _iso_utc()})
            try:
                while True:
                    payload = await websocket.receive_json()
                    msg_type = payload.get("type")
                    if msg_type == "ping":
                        await websocket.send_json({"type": "pong", "seq": payload.get("seq"), "ts": _iso_utc()})
                    elif msg_type == "relay_echo":
                        await websocket.send_json(
                            {
                                "type": "relay_ack",
                                "seq": payload.get("seq"),
                                "nonce": payload.get("nonce"),
                                "ts": _iso_utc(),
                            }
                        )
                    elif msg_type == "close":
                        await websocket.close(code=1000, reason="CLIENT_CLOSE")
                        return
                    else:
                        await websocket.send_json({"type": "error", "code": "UNKNOWN_TYPE"})
            except WebSocketDisconnect:
                return

        # Start uvicorn on loopback ephemeral port (completely isolated from Cloudflare Tunnel)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        port = int(sock.getsockname()[1])
        cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(cfg)
        thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
        thread.start()
        srv_deadline = time.time() + 15.0
        while not server.started and time.time() < srv_deadline:  # noqa: ASYNC110
            await asyncio.sleep(0.05)
        if not server.started:
            raise RuntimeError("uvicorn failed to start within 15s")

        base_url = f"http://127.0.0.1:{port}"
        ws_url = f"ws://127.0.0.1:{port}/v1/soak/ws/relay"

        # 2. Start local Unix-socket IPC/Bridge worker subprocess
        ipc_script_path = tmp_dir / "ipc_bridge_worker.py"
        ipc_script_path.write_text(_IPC_BRIDGE_SERVER_SCRIPT, encoding="utf-8")
        ipc_proc = subprocess.Popen(  # noqa: ASYNC220, S603
            [sys.executable, str(ipc_script_path), str(ipc_sock_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        ipc_deadline = time.time() + 10.0
        while not ipc_sock_path.exists() and time.time() < ipc_deadline:
            if ipc_proc.poll() is not None:
                err_out = ipc_proc.stderr.read() if ipc_proc.stderr else ""
                raise RuntimeError(f"IPC bridge worker exited prematurely: {err_out}")
            await asyncio.sleep(0.05)
        if not ipc_sock_path.exists():
            raise RuntimeError("IPC bridge Unix socket did not appear within 10s")

        # 3. Establish authenticated HTTP API session
        async def _open_http_client() -> tuple[httpx.AsyncClient, str, str]:
            client = httpx.AsyncClient(base_url=base_url, timeout=20.0)
            r = await client.post("/v1/auth/session", json={"token": token})
            if r.status_code not in (200, 201):
                await client.aclose()
                raise RuntimeError(f"HTTP /v1/auth/session failed: {r.status_code} {r.text[:200]}")
            body = r.json()
            csrf = body.get("csrfToken") or client.cookies.get("aiagent_csrf") or ""
            session_cookie = client.cookies.get("aiagent_session") or ""
            if not csrf or not session_cookie:
                await client.aclose()
                raise RuntimeError("Missing CSRF token or aiagent_session cookie after login")
            return client, csrf, session_cookie

        http_client, csrf_token, session_cookie = await _open_http_client()
        connect_count += 1

        last_sse_event_id: str | None = None
        post_login_phase = False
        browser_sse_seen = False

        async with async_playwright() as p:
            browser = await _launch_browser(p)
            chromium_version = browser.version
            try:
                context = await browser.new_context(viewport={"width": 1280, "height": 900}, locale="ja-JP")
                page = await context.new_page()

                def _on_console(msg: Any) -> None:
                    if msg.type != "error":
                        return
                    entry = {"timestamp": _iso_utc(), "message": msg.text}
                    if post_login_phase:
                        post_login_console_errors.append(entry)
                    else:
                        pre_login_console_errors.append(entry)

                def _on_pageerror(err: Any) -> None:
                    page_errors.append({"timestamp": _iso_utc(), "message": str(err)})

                def _on_response(resp: Any) -> None:
                    nonlocal browser_sse_seen
                    if resp.status >= 500:
                        http_5xx_events.append(
                            {
                                "timestamp": _iso_utc(),
                                "status": resp.status,
                                "method": resp.request.method,
                                "url": resp.url,
                            }
                        )
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if "text/event-stream" in ctype:
                        browser_sse_seen = True

                page.on("console", _on_console)
                page.on("pageerror", _on_pageerror)
                page.on("response", _on_response)

                # Boot Rust/WASM UI on /rust-web/ (fallback to / if /rust-web/ redirects)
                resp = await page.goto(f"{base_url}/rust-web/", wait_until="networkidle", timeout=30_000)
                if resp is None or resp.status != 200:
                    resp = await page.goto(f"{base_url}/", wait_until="networkidle", timeout=30_000)
                if resp is None or resp.status != 200:
                    raise RuntimeError(f"Rust/WASM UI load failed: status={resp.status if resp else None}")
                await page.locator("#v8-login-form").wait_for(timeout=20_000)
                await page.wait_for_timeout(300)

                post_login_phase = True
                await page.locator("#v8-login-token").fill(token)
                await page.locator("#v8-login-form button[type='submit']").click()
                await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=20_000)
                connect_count += 1

                await page.wait_for_function(
                    """() => document.querySelectorAll('#v8-model-select option[value="fake-gateway"]').length > 0""",
                    timeout=10_000,
                )
                await page.locator("#v8-model-select").select_option("fake-gateway")
                await _start_fresh_chat(page)

                soak_t0 = time.monotonic()
                deadline = soak_t0 + target_duration_seconds
                sample_interval = float(args.sample_interval_seconds)
                last_sample_at = -sample_interval

                async def _record_sample(label: str = "periodic") -> None:
                    nonlocal last_sample_at
                    now_elapsed = round(time.monotonic() - soak_t0, 2)
                    browser_metrics = await page.evaluate(BROWSER_METRICS_JS)
                    proc_groups = _sample_process_groups(os.getpid(), ipc_proc.pid if ipc_proc else None)
                    snap = {
                        "timestamp": _iso_utc(),
                        "label": label,
                        "elapsed_s": now_elapsed,
                        "iterations": iterations,
                        "counters": {
                            "connect_count": connect_count,
                            "reconnect_count": reconnect_count,
                            "sse_events_received": sse_events_received,
                            "sse_reconnects": sse_reconnects,
                            "wss_messages_received": wss_messages_received,
                            "wss_reconnects": wss_reconnects,
                            "ipc_roundtrips": ipc_roundtrips,
                            "ipc_errors": ipc_errors,
                            "chat_messages_sent": chat_messages_sent,
                            "reloads_verified": reloads_verified,
                            "chat_rotations": chat_rotations,
                        },
                        "errors": {
                            "post_login_console_errors": len(post_login_console_errors),
                            "page_errors": len(page_errors),
                            "http_5xx": len(http_5xx_events),
                            "unhandled_failures": len(unhandled_failures),
                            "transient_reconnect_errors": transient_reconnect_errors,
                        },
                        "processes": proc_groups,
                        "browser": browser_metrics,
                    }
                    samples.append(snap)
                    last_sample_at = now_elapsed
                    print(
                        f"[R12-SOAK {label}] elapsed={now_elapsed:.1f}s/{target_duration_seconds:.0f}s "
                        f"iter={iterations} sse_ev={sse_events_received} sse_reconn={sse_reconnects} "
                        f"ws_msg={wss_messages_received} ws_reconn={wss_reconnects} ipc_rt={ipc_roundtrips} "
                        f"backend_rss_mb={proc_groups['backend']['rss_kb'] / 1024:.1f} "
                        f"chromium_rss_mb={proc_groups['chromium']['rss_kb'] / 1024:.1f} "
                        f"backend_fds={proc_groups['backend']['fd_count']} "
                        f"errors={len(post_login_console_errors) + len(page_errors) + len(http_5xx_events) + len(unhandled_failures) + ipc_errors}",
                        flush=True,
                    )

                async def _exercise_sse_cycle(cycle_idx: int) -> None:
                    nonlocal sse_events_received, sse_reconnects, last_sse_event_id, reconnect_count
                    # Submit a real task so /v1/tasks/{task_id}/events/stream emits domain_events SSE frames
                    r_task = await http_client.post(
                        "/v1/tasks",
                        json={
                            "schemaVersion": "1.0",
                            "goal": f"R12-06 SSE probe cycle={cycle_idx}",
                            "model": "fake-gateway",
                        },
                        headers={"X-CSRF-Token": csrf_token},
                    )
                    if r_task.status_code not in (200, 201):
                        raise RuntimeError(f"SSE probe task POST failed: {r_task.status_code} {r_task.text[:160]}")
                    task_id = r_task.json()["taskId"]

                    conn1_events = 0
                    cycle_last_id: str | None = None
                    # 1st connection: read initial event, then intentionally disconnect
                    async with http_client.stream(
                        "GET",
                        f"/v1/tasks/{task_id}/events/stream",
                        headers={"Accept": "text/event-stream"},
                        timeout=15.0,
                    ) as resp_stream:
                        if resp_stream.status_code != 200:
                            raise RuntimeError(f"SSE stream HTTP {resp_stream.status_code}")
                        async for raw_line in resp_stream.aiter_lines():
                            if raw_line.startswith("id:"):
                                val = raw_line[3:].strip()
                                if val:
                                    cycle_last_id = val
                                    last_sse_event_id = val
                            elif raw_line.startswith("data:"):
                                conn1_events += 1
                                sse_events_received += 1
                                if conn1_events >= 1:
                                    break

                    if cycle_last_id is None:
                        raise RuntimeError(f"SSE initial stream yielded no event id on cycle {cycle_idx}")
                    try:
                        baseline_event_id = int(cycle_last_id)
                    except ValueError as exc:
                        raise RuntimeError(
                            f"SSE initial stream yielded non-integer event id {cycle_last_id!r} on cycle {cycle_idx}"
                        ) from exc

                    # Emit a subsequent domain_event (run.state_changed) so Last-Event-ID resumption
                    # receives a strictly newer delivery_offset and the probe task terminates cleanly.
                    r_cancel = await http_client.post(
                        f"/v1/tasks/{task_id}/cancel",
                        headers={"X-CSRF-Token": csrf_token},
                    )
                    if r_cancel.status_code not in (200, 201):
                        raise RuntimeError(
                            f"SSE probe task cancel failed: {r_cancel.status_code} {r_cancel.text[:160]}"
                        )

                    # 2nd connection: reconnect with Last-Event-ID to verify resumable SSE stream
                    reconn_events = 0
                    reconn_event_ids: list[int] = []
                    reconn_headers: dict[str, str] = {
                        "Accept": "text/event-stream",
                        "Last-Event-ID": cycle_last_id,
                    }
                    async with http_client.stream(
                        "GET",
                        f"/v1/tasks/{task_id}/events/stream",
                        headers=reconn_headers,
                        timeout=15.0,
                    ) as resp_reconn:
                        if resp_reconn.status_code != 200:
                            raise RuntimeError(f"SSE reconnect HTTP {resp_reconn.status_code}")
                        async for raw_line in resp_reconn.aiter_lines():
                            if raw_line.startswith("id:"):
                                val = raw_line[3:].strip()
                                if val:
                                    last_sse_event_id = val
                                    if val.isdigit():
                                        reconn_event_ids.append(int(val))
                            elif raw_line.startswith("data:"):
                                reconn_events += 1
                                sse_events_received += 1
                                if reconn_events >= 1:
                                    break

                    if conn1_events == 0:
                        raise RuntimeError(f"SSE initial stream yielded 0 data events on cycle {cycle_idx}")
                    if reconn_events < 1:
                        raise RuntimeError(
                            f"SSE Last-Event-ID reconnect yielded {reconn_events} data events on cycle {cycle_idx} "
                            f"(last_id={cycle_last_id})"
                        )
                    if not any(eid > baseline_event_id for eid in reconn_event_ids):
                        raise RuntimeError(
                            f"SSE Last-Event-ID reconnect did not advance event id on cycle {cycle_idx} "
                            f"(baseline={baseline_event_id}, resumed_ids={reconn_event_ids})"
                        )
                    sse_reconnects += 1
                    reconnect_count += 1

                async def _exercise_ws_cycle(cycle_idx: int) -> None:
                    nonlocal wss_messages_received, wss_reconnects, connect_count, reconnect_count
                    ws_headers = {
                        "Cookie": f"aiagent_session={session_cookie}",
                        "X-Soak-Ws-Token": ws_relay_secret,
                    }
                    t_ws = time.perf_counter()
                    async with websockets.connect(
                        ws_url,
                        additional_headers=ws_headers,
                        open_timeout=10.0,
                        close_timeout=5.0,
                    ) as ws:
                        if cycle_idx == 1:
                            connect_count += 1
                        else:
                            wss_reconnects += 1
                            reconnect_count += 1

                        welcome = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
                        if welcome.get("type") != "welcome":
                            raise RuntimeError(f"Unexpected WS welcome: {welcome}")
                        wss_messages_received += 1

                        # Heartbeat ping/pong
                        await ws.send(json.dumps({"type": "ping", "seq": cycle_idx}))
                        pong = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
                        if pong.get("type") != "pong" or pong.get("seq") != cycle_idx:
                            raise RuntimeError(f"Unexpected WS pong: {pong}")
                        wss_messages_received += 1

                        # Relay payload echo roundtrip
                        nonce = secrets.token_hex(8)
                        await ws.send(json.dumps({"type": "relay_echo", "seq": cycle_idx, "nonce": nonce}))
                        ack = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
                        if ack.get("type") != "relay_ack" or ack.get("nonce") != nonce:
                            raise RuntimeError(f"Unexpected WS relay_ack: {ack}")
                        wss_messages_received += 1

                        # Clean disconnect
                        await ws.send(json.dumps({"type": "close"}))
                    ws_latencies_ms.append(round((time.perf_counter() - t_ws) * 1000.0, 2))

                # Initial start snapshot
                await _record_sample("start")

                console_subtabs = ("tasks", "memory", "events", "artifacts", "development")

                while True:
                    iterations += 1
                    cycle_t0 = time.perf_counter()

                    try:
                        # A. HTTP API session continuity & periodic HTTP client pool reconnect
                        if iterations > 1 and iterations % 3 == 0:
                            await http_client.aclose()
                            http_client, csrf_token, session_cookie = await _open_http_client()
                            reconnect_count += 1

                        r_ready = await http_client.get("/readyz")
                        r_sess = await http_client.get("/v1/auth/session")
                        if r_ready.status_code != 200 or r_sess.status_code != 200:
                            raise RuntimeError(
                                f"HTTP health/session check failed: readyz={r_ready.status_code}, session={r_sess.status_code}"
                            )

                        # B. Real SSE stream connect, event receipt, disconnect & Last-Event-ID reconnect
                        await _exercise_sse_cycle(iterations)

                        # C. Real WebSocket relay connect, heartbeat + payload roundtrip, disconnect & reconnect
                        await _exercise_ws_cycle(iterations)

                        # D. Real local Unix-socket IPC/Bridge health & roundtrip
                        ipc_ok, ipc_ms, ipc_err = await asyncio.to_thread(
                            _ipc_roundtrip_sync, ipc_sock_path, iterations
                        )
                        ipc_latencies_ms.append(ipc_ms)
                        if ipc_ok:
                            ipc_roundtrips += 1
                        else:
                            ipc_errors += 1
                            unhandled_failures.append(
                                {"timestamp": _iso_utc(), "phase": "ipc", "iteration": iterations, "error": ipc_err}
                            )

                        # E. Real Playwright Chromium Rust/WASM UI chat + SSE + workspace navigation
                        await _ensure_chat_view(page)
                        probe_tag = f"R12SOAK-{iterations:04d}-{secrets.token_hex(3)}"
                        prior_assistant_count = await page.locator(
                            "#v8-message-list .v8-msg[data-role='assistant']"
                        ).count()
                        await page.locator("#v8-input").fill(f"R12-06 integrated soak probe {probe_tag}")
                        async with page.expect_response(
                            lambda r: r.request.method == "POST" and "/messages" in r.url and r.status == 201,
                            timeout=15_000,
                        ):
                            await page.locator("#btn-send").click()
                        await page.wait_for_function(
                            """(tag) => Array.from(document.querySelectorAll("#v8-message-list .v8-msg[data-role='user']"))
                                .some(el => el.innerText.includes(tag))""",
                            arg=probe_tag,
                            timeout=15_000,
                        )
                        chat_messages_sent += 1

                        drive_res = await asyncio.to_thread(
                            stack.drive,
                            rounds=4,
                            AIAGENT_RESOURCE_PROFILE="standard-8g",
                        )
                        if not all(r.returncode == 0 for r in drive_res):
                            raise RuntimeError(f"Runtime worker drive failed: {drive_res[-1].stderr[-400:]}")
                        await page.wait_for_function(
                            """(prevCount) => {
                                const list = document.querySelectorAll("#v8-message-list .v8-msg[data-role='assistant']");
                                return list.length > prevCount && list[list.length - 1].innerText.trim().length > 0;
                            }""",
                            arg=prior_assistant_count,
                            timeout=25_000,
                        )

                        # Switch workspace tabs to exercise WASM state & DOM cleanup
                        await page.locator("#btn-nav-workspace").click()
                        await page.locator(".v8-workspace-hub").wait_for(state="visible", timeout=10_000)
                        await page.locator("button[data-workspace-tab='console']").click()
                        await page.locator("#v8-console-view").wait_for(timeout=10_000)
                        subtab = console_subtabs[(iterations - 1) % len(console_subtabs)]
                        await page.locator(f"button[data-console-subtab='{subtab}']").click()
                        await page.locator(f"#v8-console-view[data-subtab='{subtab}']").wait_for(timeout=10_000)
                        await _ensure_chat_view(page)

                        # Periodic page reload to verify browser session & PG15 persistence
                        if iterations == 1 or iterations % 4 == 0:
                            await page.reload(wait_until="networkidle", timeout=30_000)
                            await page.locator("#v8-shell-view:not([hidden])").wait_for(timeout=20_000)
                            await _ensure_chat_view(page)
                            await page.wait_for_function(
                                """(tag) => Array.from(document.querySelectorAll("#v8-message-list .v8-msg[data-role='user']"))
                                    .some(el => el.innerText.includes(tag))""",
                                arg=probe_tag,
                                timeout=15_000,
                            )
                            reloads_verified += 1
                            reconnect_count += 1
                            # Re-pin model selection after reload so subsequent sends stay deterministic
                            await page.wait_for_function(
                                """() => document.querySelectorAll('#v8-model-select option[value="fake-gateway"]').length > 0""",
                                timeout=10_000,
                            )
                            await page.locator("#v8-model-select").select_option("fake-gateway")
                            # Rotate to a fresh chat every 4 iterations so the active channel never
                            # exceeds the virtualized #v8-message-list viewport (~14-18 msgs) or
                            # backend default limit=50 page over a 60m+ soak.
                            if iterations % 4 == 0:
                                await _start_fresh_chat(page)
                                chat_rotations += 1

                        action_latencies_ms.append(round((time.perf_counter() - cycle_t0) * 1000.0, 2))
                    except Exception as exc:
                        unhandled_failures.append(
                            {
                                "timestamp": _iso_utc(),
                                "phase": "cycle",
                                "iteration": iterations,
                                "error": repr(exc),
                            }
                        )
                        if len(unhandled_failures) > 5:
                            break

                    elapsed_now = time.monotonic() - soak_t0
                    if elapsed_now - last_sample_at >= sample_interval:
                        await _record_sample("periodic")

                    if time.monotonic() >= deadline:
                        break

                    # Pace cycles slightly on long runs so CPU/DB aren't pegged unnecessarily
                    if target_duration_seconds >= 300.0:
                        remaining = deadline - time.monotonic()
                        if remaining > 1.0:
                            await asyncio.sleep(min(2.0, remaining))

                await _record_sample("end")
                await context.close()
            finally:
                await browser.close()

        await http_client.aclose()

        actual_duration = round(time.monotonic() - soak_t0, 2)

        # Resource leak analysis across backend, chromium, and ipc_bridge
        resource_summary = {
            "backend": {
                "rss_kb": _summarize_series(samples, "backend", "rss_kb"),
                "fd_count": _summarize_series(samples, "backend", "fd_count"),
                "thread_count": _summarize_series(samples, "backend", "thread_count"),
            },
            "chromium": {
                "rss_kb": _summarize_series(samples, "chromium", "rss_kb"),
                "fd_count": _summarize_series(samples, "chromium", "fd_count"),
                "thread_count": _summarize_series(samples, "chromium", "thread_count"),
            },
            "ipc_bridge": {
                "rss_kb": _summarize_series(samples, "ipc_bridge", "rss_kb"),
                "fd_count": _summarize_series(samples, "ipc_bridge", "fd_count"),
                "thread_count": _summarize_series(samples, "ipc_bridge", "thread_count"),
            },
        }

        total_error_count = (
            len(post_login_console_errors)
            + len(page_errors)
            + len(http_5xx_events)
            + len(unhandled_failures)
            + ipc_errors
        )

        # Pass/Fail evaluation
        min_required_duration = max(0.0, target_duration_seconds - 5.0)
        if actual_duration < min_required_duration:
            failure_reasons.append(f"duration_seconds={actual_duration} < required {min_required_duration}")
        if total_error_count > 0:
            failure_reasons.append(
                f"total_error_count={total_error_count} "
                f"(console={len(post_login_console_errors)}, page={len(page_errors)}, "
                f"http_5xx={len(http_5xx_events)}, unhandled={len(unhandled_failures)}, ipc={ipc_errors})"
            )
        if sse_events_received == 0 or (iterations > 1 and sse_reconnects == 0):
            failure_reasons.append(
                f"SSE coverage insufficient (events={sse_events_received}, reconnects={sse_reconnects})"
            )
        if wss_messages_received == 0 or (iterations > 1 and wss_reconnects == 0):
            failure_reasons.append(
                f"WS coverage insufficient (messages={wss_messages_received}, reconnects={wss_reconnects})"
            )
        if ipc_roundtrips == 0:
            failure_reasons.append("No IPC roundtrips completed")
        if chat_messages_sent == 0 or reloads_verified == 0:
            failure_reasons.append(
                f"Browser E2E coverage insufficient (chats={chat_messages_sent}, reloads={reloads_verified})"
            )
        if not browser_sse_seen:
            failure_reasons.append("No browser SSE text/event-stream response observed")

        # Leak guardrails (generous enough for warmup, strict against unbounded leaks)
        backend_rss_delta_kb = resource_summary["backend"]["rss_kb"]["delta"]
        chromium_rss_delta_kb = resource_summary["chromium"]["rss_kb"]["delta"]
        ipc_rss_delta_kb = resource_summary["ipc_bridge"]["rss_kb"]["delta"]
        backend_fd_delta = resource_summary["backend"]["fd_count"]["delta"]
        ipc_fd_delta = resource_summary["ipc_bridge"]["fd_count"]["delta"]
        backend_thread_delta = resource_summary["backend"]["thread_count"]["delta"]
        ipc_thread_delta = resource_summary["ipc_bridge"]["thread_count"]["delta"]

        leak_checks = {
            "backend_rss_delta_kb_le_262144": backend_rss_delta_kb <= 262_144,
            "chromium_rss_delta_kb_le_524288": chromium_rss_delta_kb <= 524_288,
            "ipc_rss_delta_kb_le_65536": ipc_rss_delta_kb <= 65_536,
            "backend_fd_delta_le_128": backend_fd_delta <= 128,
            "ipc_fd_delta_le_32": ipc_fd_delta <= 32,
            "backend_thread_delta_le_32": backend_thread_delta <= 32,
            "ipc_thread_delta_le_16": ipc_thread_delta <= 16,
        }
        for check_name, passed in leak_checks.items():
            if not passed:
                failure_reasons.append(f"leak_check_failed:{check_name}")

        verdict = "PASS" if not failure_reasons else "FAIL"
        return {
            "kind": "r12_06_integrated_soak_60m",
            "head_sha": head_sha,
            "wasm_sha256": wasm_sha256,
            "chromium_version": chromium_version,
            "started_at": started_at,
            "finished_at": _iso_utc(),
            "target_duration_minutes": round(target_duration_seconds / 60.0, 2),
            "target_duration_seconds": target_duration_seconds,
            "duration_seconds": actual_duration,
            "verdict": verdict,
            "failure_reasons": failure_reasons,
            "iterations": iterations,
            "counters": {
                "connect_count": connect_count,
                "reconnect_count": reconnect_count,
                "sse_events_received": sse_events_received,
                "sse_reconnects": sse_reconnects,
                "wss_messages_received": wss_messages_received,
                "wss_reconnects": wss_reconnects,
                "ipc_roundtrips": ipc_roundtrips,
                "ipc_errors": ipc_errors,
                "chat_messages_sent": chat_messages_sent,
                "reloads_verified": reloads_verified,
                "chat_rotations": chat_rotations,
            },
            "errors": {
                "total_error_count": total_error_count,
                "pre_login_console_errors_count": len(pre_login_console_errors),
                "post_login_console_errors_count": len(post_login_console_errors),
                "page_errors_count": len(page_errors),
                "http_5xx_count": len(http_5xx_events),
                "unhandled_failures_count": len(unhandled_failures),
                "transient_reconnect_errors_count": transient_reconnect_errors,
                "post_login_console_errors": post_login_console_errors[:50],
                "page_errors": page_errors[:50],
                "http_5xx_events": http_5xx_events[:50],
                "unhandled_failures": unhandled_failures[:50],
            },
            "latencies_ms": {
                "cycle": _latency_summary(action_latencies_ms),
                "ws_roundtrip": _latency_summary(ws_latencies_ms),
                "ipc_roundtrip": _latency_summary(ipc_latencies_ms),
            },
            "resources": resource_summary,
            "leak_checks": leak_checks,
            "samples": samples,
        }
    finally:
        if ipc_proc is not None:
            try:
                ipc_proc.terminate()
                ipc_proc.wait(timeout=5.0)
            except Exception:
                try:
                    ipc_proc.kill()
                except Exception:
                    pass
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=5.0)
        if sock is not None:
            sock.close()
        if stack is not None:
            stack.close()
        for db in dbs.values():
            try:
                db.close()
            except Exception:
                pass
        try:
            with connect(pg_url) as conn:
                conn.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
        except Exception:
            pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="R12-06 60-Minute Integrated Soak Test Runner (PG15 + FastAPI + Rust/WASM + Chromium + SSE/WS/IPC)"
    )
    parser.add_argument(
        "--duration-minutes",
        type=float,
        default=60.0,
        help="Target soak duration in minutes (default: 60)",
    )
    parser.add_argument(
        "--duration-seconds",
        type=float,
        default=None,
        help="Optional exact soak duration in seconds (overrides --duration-minutes when set)",
    )
    parser.add_argument(
        "--output-json",
        default=str(Path(tempfile.gettempdir()) / "r12-soak-60m.json"),
        help="Output path for structured JSON telemetry report (default: /tmp/r12-soak-60m.json)",
    )
    parser.add_argument(
        "--sample-interval-seconds",
        type=float,
        default=60.0,
        help="Telemetry sampling interval in seconds (default: 60)",
    )
    parser.add_argument(
        "--pg-url",
        default=None,
        help="PostgreSQL 15 superuser DSN (defaults to AIAGENT_TEST_PG_URL)",
    )
    parser.add_argument(
        "--rust-web-dist-dir",
        default=None,
        help="Path to compiled Rust/WASM dist dir (defaults to AIAGENT_RUST_WEB_DIST_DIR or client/dist/rust-web)",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    out_path = Path(args.output_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    report = asyncio.run(_run_soak(args))
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    c = report["counters"]
    e = report["errors"]
    print(
        f"R12_SOAK_60M_RESULT verdict={report['verdict']} duration_s={report['duration_seconds']} "
        f"iterations={report['iterations']} connects={c['connect_count']} reconnects={c['reconnect_count']} "
        f"sse_events={c['sse_events_received']} sse_reconnects={c['sse_reconnects']} "
        f"ws_msgs={c['wss_messages_received']} ws_reconnects={c['wss_reconnects']} "
        f"ipc_rt={c['ipc_roundtrips']} ipc_err={c['ipc_errors']} "
        f"total_errors={e['total_error_count']} output={out_path}"
    )
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
