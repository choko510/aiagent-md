"""Wave 4 Real Chromium Web Performance Benchmark & Comparison Screenshot Capture.

Runs 5 real trials in headless Chromium against the built `web/dist/?ui=v8`
served by FastAPI (`create_app` + `InMemoryUiSpacesStore` + `InMemoryUiCustomizationStore`),
measuring P01 (cold load / FCP / auth-gate), P02 (memory: CDP JSHeap + OS process tree),
P03 (3s idle CPU %), P09 (Vite asset & gzip breakdown), P11 (10,000 variable-height
messages virtual scroll p95 & rendered DOM nodes + anchor preservation), and P12 (50+ updates/sec
streaming jank & coalesced commits/sec), plus 4 comparison screenshots.
"""

from __future__ import annotations

import asyncio
import ctypes
import datetime as dt
import gzip
import json
import os
import platform
import secrets
import socket
import statistics
import sys
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Any

import uvicorn

os.environ.setdefault("AIAGENT_PROFILE", "test")

from aiagent_api.app import create_app
from aiagent_api.ui_customization_routes import InMemoryUiCustomizationStore
from aiagent_api.ui_spaces_routes import InMemoryUiSpacesStore
from aiagent_core.commands import Scope
from aiagent_domain.canonical import sha256_bytes
from fastapi import FastAPI
from playwright.async_api import async_playwright

TRIALS = 5
REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_DIST_DIR = REPO_ROOT / "web" / "dist"
EVIDENCE_DIR = REPO_ROOT / "docs" / "08-interfaces" / "ui-implementation-progress" / "evidence" / "wave4"
SCREENSHOTS_DIR = EVIDENCE_DIR / "screenshots"
OUTPUT_JSON = EVIDENCE_DIR / "bench_web_wave4.json"
DASHBOARD_FIXTURE = REPO_ROOT / "ui-shared" / "fixtures" / "ir-v1" / "valid_usage_dashboard.json"

_CHROMIUM_EXE_NAMES = frozenset(
    {"chrome.exe", "chromium.exe", "chrome-headless-shell.exe", "headless_shell.exe", "chrome", "chromium"}
)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def _summarize(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"raw": [], "median": 0.0, "min": 0.0, "max": 0.0}
    return {
        "raw": [round(v, 3) for v in values],
        "median": round(statistics.median(values), 3),
        "min": round(min(values), 3),
        "max": round(max(values), 3),
    }


def collect_build_assets(dist_dir: Path) -> dict[str, Any]:
    """Measure exact raw and gzip sizes of the Vite production bundle (P09)."""
    assert (dist_dir / "index.html").is_file(), f"Missing built web bundle at {dist_dir}"
    files: list[dict[str, Any]] = []
    js_raw = 0
    js_gzip = 0
    css_raw = 0
    css_gzip = 0
    total_raw = 0
    total_gzip = 0
    key_chunks: dict[str, dict[str, Any]] = {}

    for path in sorted(dist_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(dist_dir).as_posix()
        data = path.read_bytes()
        raw_len = len(data)
        gz_len = len(gzip.compress(data, compresslevel=9))
        total_raw += raw_len
        total_gzip += gz_len
        ext = path.suffix.lower()
        if ext == ".js":
            js_raw += raw_len
            js_gzip += gz_len
        elif ext == ".css":
            css_raw += raw_len
            css_gzip += gz_len

        entry = {
            "path": rel,
            "bytes": raw_len,
            "kb": round(raw_len / 1024.0, 2),
            "gzipBytes": gz_len,
            "gzipKb": round(gz_len / 1024.0, 2),
        }
        files.append(entry)

        name = path.name
        for prefix in ("SpacesV8App", "index", "V8ShellScaffold", "v8"):
            if (name.startswith(f"{prefix}-") or name == f"{prefix}.js") and ext in (".js", ".css"):
                key_chunks[f"{prefix}{ext}"] = entry

    return {
        "distDir": str(dist_dir),
        "assetCount": len(files),
        "jsTotalBytes": js_raw,
        "jsTotalKb": round(js_raw / 1024.0, 2),
        "jsTotalGzipBytes": js_gzip,
        "jsTotalGzipKb": round(js_gzip / 1024.0, 2),
        "cssTotalBytes": css_raw,
        "cssTotalKb": round(css_raw / 1024.0, 2),
        "cssTotalGzipBytes": css_gzip,
        "cssTotalGzipKb": round(css_gzip / 1024.0, 2),
        "totalBytes": total_raw,
        "totalKb": round(total_raw / 1024.0, 2),
        "totalGzipBytes": total_gzip,
        "totalGzipKb": round(total_gzip / 1024.0, 2),
        "keyChunks": key_chunks,
        "files": files,
    }


# ---------------------------------------------------------------------------
# OS Process Tree Inspection (psutil if available, else Win32 ctypes / /proc)
# ---------------------------------------------------------------------------

if sys.platform == "win32":
    _TH32CS_SNAPPROCESS = 0x00000002
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _PROCESS_VM_READ = 0x0010

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    class _PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _psapi = ctypes.WinDLL("psapi", use_last_error=True)

    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS_EX),
        wintypes.DWORD,
    ]
    _psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    def _win32_snapshot_processes() -> dict[int, tuple[int, str]]:
        snap = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if snap == wintypes.HANDLE(-1).value:
            return {}
        procs: dict[int, tuple[int, str]] = {}
        try:
            pe = _PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = _kernel32.Process32FirstW(snap, ctypes.byref(pe))
            while ok:
                procs[int(pe.th32ProcessID)] = (int(pe.th32ParentProcessID), str(pe.szExeFile).lower())
                ok = _kernel32.Process32NextW(snap, ctypes.byref(pe))
        finally:
            _kernel32.CloseHandle(snap)
        return procs

    def _win32_proc_mem_and_cpu(pid: int) -> tuple[int, int, float] | None:
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_VM_READ, False, pid)
        if not handle:
            handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            pmc = _PROCESS_MEMORY_COUNTERS_EX()
            pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS_EX)
            ws = 0
            priv = 0
            if _psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                ws = int(pmc.WorkingSetSize)
                priv = int(pmc.PrivateUsage)
            c_t = wintypes.FILETIME()
            e_t = wintypes.FILETIME()
            k_t = wintypes.FILETIME()
            u_t = wintypes.FILETIME()
            cpu_s = 0.0
            if _kernel32.GetProcessTimes(
                handle, ctypes.byref(c_t), ctypes.byref(e_t), ctypes.byref(k_t), ctypes.byref(u_t)
            ):
                k_val = (k_t.dwHighDateTime << 32) | k_t.dwLowDateTime
                u_val = (u_t.dwHighDateTime << 32) | u_t.dwLowDateTime
                cpu_s = (k_val + u_val) * 1e-7
            return ws, priv, cpu_s
        finally:
            _kernel32.CloseHandle(handle)


def _snapshot_chromium_pids() -> dict[int, tuple[int, str]]:
    try:
        import psutil  # type: ignore[import-not-found]

        out: dict[int, tuple[int, str]] = {}
        for p in psutil.process_iter(["pid", "ppid", "name"]):
            info = p.info
            name = str(info.get("name") or "").lower()
            if name in _CHROMIUM_EXE_NAMES:
                out[int(info["pid"])] = (int(info.get("ppid") or 0), name)
        return out
    except ImportError:
        pass

    if sys.platform == "win32":
        return {pid: meta for pid, meta in _win32_snapshot_processes().items() if meta[1] in _CHROMIUM_EXE_NAMES}

    out = {}
    proc_dir = Path("/proc")
    if proc_dir.is_dir():
        for entry in proc_dir.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat_txt = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
                rparen = stat_txt.rfind(")")
                comm = stat_txt[stat_txt.find("(") + 1 : rparen].lower()
                if comm in _CHROMIUM_EXE_NAMES or "chrom" in comm:
                    rest = stat_txt[rparen + 2 :].split()
                    ppid = int(rest[1])
                    out[int(entry.name)] = (ppid, comm)
            except OSError:
                continue
    return out


def _expand_pid_tree(seed_pids: set[int], all_procs: dict[int, tuple[int, str]]) -> set[int]:
    tree = set(seed_pids)
    changed = True
    while changed:
        changed = False
        for pid, (ppid, _) in all_procs.items():
            if ppid in tree and pid not in tree:
                tree.add(pid)
                changed = True
    return tree


def _sample_process_tree_stats(pids: set[int]) -> dict[str, Any]:
    if not pids:
        return {"method": "unavailable", "processCount": 0, "workingSetMib": 0.0, "privateMib": 0.0, "cpuSeconds": 0.0}

    try:
        import psutil  # type: ignore[import-not-found]

        uss_total = 0
        rss_total = 0
        cpu_total = 0.0
        alive = 0
        for pid in pids:
            try:
                p = psutil.Process(pid)
                mem = p.memory_full_info()
                uss_total += int(getattr(mem, "uss", mem.rss))
                rss_total += int(mem.rss)
                ct = p.cpu_times()
                cpu_total += float(ct.user + ct.system)
                alive += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return {
            "method": "psutil_uss_rss",
            "processCount": alive,
            "workingSetMib": rss_total / (1024.0 * 1024.0),
            "privateMib": uss_total / (1024.0 * 1024.0),
            "cpuSeconds": cpu_total,
        }
    except ImportError:
        pass

    if sys.platform == "win32":
        ws_total = 0
        priv_total = 0
        cpu_total = 0.0
        alive = 0
        for pid in pids:
            res = _win32_proc_mem_and_cpu(pid)
            if res is None:
                continue
            ws, priv, cpu_s = res
            ws_total += ws
            priv_total += priv
            cpu_total += cpu_s
            alive += 1
        return {
            "method": "win32_psapi_private_usage_and_working_set",
            "processCount": alive,
            "workingSetMib": ws_total / (1024.0 * 1024.0),
            "privateMib": priv_total / (1024.0 * 1024.0),
            "cpuSeconds": cpu_total,
        }

    rss_kb = 0
    priv_kb = 0
    cpu_total = 0.0
    alive = 0
    clk_tck = float(os.sysconf("SC_CLK_TCK")) if hasattr(os, "sysconf") else 100.0
    for pid in pids:
        smaps = Path(f"/proc/{pid}/smaps_rollup")
        stat_p = Path(f"/proc/{pid}/stat")
        if not stat_p.is_file():
            continue
        alive += 1
        try:
            if smaps.is_file():
                for ln in smaps.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if ln.startswith("Rss:"):
                        rss_kb += int(ln.split()[1])
                    elif ln.startswith(("Private_Clean:", "Private_Dirty:")):
                        priv_kb += int(ln.split()[1])
            st = stat_p.read_text(encoding="utf-8", errors="ignore")
            rparen = st.rfind(")")
            fields = st[rparen + 2 :].split()
            cpu_total += (int(fields[11]) + int(fields[12])) / clk_tck
        except (OSError, ValueError, IndexError):
            continue
    return {
        "method": "linux_procfs_smaps_rollup",
        "processCount": alive,
        "workingSetMib": rss_kb / 1024.0,
        "privateMib": priv_kb / 1024.0,
        "cpuSeconds": cpu_total,
    }


# ---------------------------------------------------------------------------
# Minimal In-Memory FastAPI App for Spaces V8 + Customization Studio
# ---------------------------------------------------------------------------


class _BenchAuthDb:
    """In-memory DB stub backing cookie/token auth for Wave 4 Chromium benchmarking."""

    def __init__(self) -> None:
        self.tokens: dict[bytes, dict[str, str]] = {}
        self.sessions: dict[bytes, dict[str, Any]] = {}

    def register_token(self, api_secret: str, *, tenant_id: str, user_id: str, workspace_id: str) -> None:
        self.tokens[sha256_bytes(api_secret.encode("utf-8"))] = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "workspace_id": workspace_id,
        }

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        if "resolve_api_token" in sql and params:
            return self.tokens.get(params[0])
        if "create_web_session" in sql and len(params) >= 5:
            token_sha, _sess_id, sess_sha, csrf_tok, ttl_s = params[:5]
            tok_row = self.tokens.get(token_sha)
            if tok_row is None:
                return None
            expires_at = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=int(ttl_s))
            rec = {
                "tenant_id": tok_row["tenant_id"],
                "user_id": tok_row["user_id"],
                "workspace_id": tok_row["workspace_id"],
                "csrf_token": csrf_tok,
                "expires_at": expires_at,
            }
            self.sessions[sess_sha] = rec
            return rec
        if "resolve_web_session" in sql and params:
            rec = self.sessions.get(params[0])
            if rec is None:
                return None
            if rec["expires_at"] <= dt.datetime.now(dt.UTC):
                self.sessions.pop(params[0], None)
                return None
            return rec
        if "revoke_web_session" in sql and params:
            self.sessions.pop(params[0], None)
            return {"revoke_web_session": True}
        return None

    @contextmanager
    def tx(self, tenant: str | None = None):
        del tenant

        class _Cur:
            def execute(self, sql: str, params: Any = None):
                del sql, params
                return self

            def fetchall(self) -> list[dict[str, Any]]:
                return []

            def fetchone(self) -> dict[str, Any] | None:
                return None

        yield _Cur()

    def close(self) -> None:
        return None


def _start_uvicorn_thread(app: FastAPI) -> tuple[int, uvicorn.Server, threading.Thread, socket.socket]:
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
    assert server.started, "uvicorn bench server failed to start"
    return port, server, th, sock


def _build_bench_env(dist_dir: Path) -> tuple[FastAPI, InMemoryUiSpacesStore, InMemoryUiCustomizationStore, Scope, str]:
    db = _BenchAuthDb()
    spaces_store = InMemoryUiSpacesStore()
    studio_store = InMemoryUiCustomizationStore()

    owner_secret = f"aiag_wave4_bench_{secrets.token_hex(8)}"
    scope_a = Scope(
        "019a4bc3-4d5e-7abc-8def-123456789001",
        "019a4bc3-4d5e-7abc-8def-123456789002",
        "019a4bc3-4d5e-7abc-8def-123456789003",
    )
    db.register_token(
        owner_secret,
        tenant_id=scope_a.tenant_id,
        user_id=scope_a.user_id,
        workspace_id=scope_a.workspace_id,
    )

    app = create_app(
        db,  # type: ignore[arg-type]
        web_dist_dir=dist_dir,
        ui_spaces_store=spaces_store,
        ui_customization_store=studio_store,
        model_catalog_provider=lambda _tid: {
            "schemaVersion": "1.0",
            "gatewayConnected": True,
            "profile": "development",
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
                }
            ],
        },
    )
    return app, spaces_store, studio_store, scope_a, owner_secret


def _seed_showcase_workspace(spaces_store: InMemoryUiSpacesStore, scope_a: Scope) -> dict[str, str]:
    """Populate realistic Japanese chats, spaces, channels, IR surfaces, threads, and notes for screenshots."""
    dashboard_ir = json.loads(DASHBOARD_FIXTURE.read_text(encoding="utf-8"))

    chat1 = spaces_store.create_chat(
        scope_a,
        title="Spaces V8 パフォーマンス分析",
        icon="⚡",
        accent=None,
        description="Wave 4 Chromium 実測ベンチマーク議論",
        pinned=True,
    )
    spaces_store.create_chat(
        scope_a,
        title="週末の京都旅行プラン",
        icon="🗾",
        accent=None,
        description="新幹線と宿の候補整理",
        pinned=False,
    )
    spaces_store.create_chat(
        scope_a,
        title="Python-first 契約チェック",
        icon="🐍",
        accent=None,
        description="JSON Schema / Pydantic 整合確認",
        pinned=False,
    )

    home_ch = str(chat1["defaultChannelId"])
    spaces_store.create_message(
        scope_a,
        channel_id=home_ch,
        thread_id=None,
        role="user",
        content="10,000件メッセージの仮想スクロールと 50/s ストリーミング結合キューを検証してください。",
        artifact_ids=[],
        ui_surface=None,
        idempotency_key="bench-home-m1",
    )
    spaces_store.create_message(
        scope_a,
        channel_id=home_ch,
        thread_id=None,
        role="assistant",
        content=(
            "## Wave 4 最適化適用済みサマリー\n"
            "- **FenwickOffsetTree**: O(log N) 可変高さオフセット管理と二分探索\n"
            "- **StreamCoalescingQueue**: `MAX_COALESCED_PENDING = 32` かつ `>= 16ms` rAF 結合\n\n"
            "```ts\nconst [start, end] = findVisibleRange(scrollTop, viewportHeight, overscan);\n```"
        ),
        artifact_ids=[],
        ui_surface=None,
        idempotency_key="bench-home-m2",
    )

    sp, main_ch = spaces_store.create_space(
        scope_a,
        name="Ops & Release Hub",
        icon="🚀",
        accent=None,
        description="Wave 4 UI リリース・監視スペース",
        pinned=True,
    )
    main_ch_id = str(main_ch["id"])
    spaces_store.create_channel(
        scope_a,
        str(sp["id"]),
        name="perf-benchmarks",
        description="Web / Desktop パフォーマンス計測ログ",
        origin_channel_id=None,
        origin_message_id=None,
        pinned=True,
    )
    spaces_store.create_channel(
        scope_a,
        str(sp["id"]),
        name="ui-customization",
        description="テーマ・ウィジェット承認レビュー",
        origin_channel_id=None,
        origin_message_id=None,
        pinned=False,
    )

    m1, _ = spaces_store.create_message(
        scope_a,
        channel_id=main_ch_id,
        thread_id=None,
        role="user",
        content="今月のモデル利用状況ダッシュボードと、仮想スクロールの設計レビュー結果を表示してください。",
        artifact_ids=[],
        ui_surface=None,
        idempotency_key="bench-space-m1",
    )
    spaces_store.create_message(
        scope_a,
        channel_id=main_ch_id,
        thread_id=None,
        role="assistant",
        content=(
            "了解しました。最新の **Canonical IR Surface** ダッシュボードとコード抜粋を提示します。\n"
            "- 描画ウィンドウ外メッセージは DOM からアンマウントし、メモリとレイアウト負荷を一定に保ちます。"
        ),
        artifact_ids=[],
        ui_surface=dashboard_ir,
        idempotency_key="bench-space-m2",
    )

    spaces_store.create_thread(
        scope_a,
        main_ch_id,
        title="ResizeObserver アンカー保持の検証",
        origin_message_id=str(m1["id"]),
    )
    spaces_store.create_note(
        scope_a,
        scope_kind="space",
        scope_id=str(sp["id"]),
        source_message_id=str(m1["id"]),
        title="Wave 4 リリース判定チェックリスト",
        body="- 10k scroll p95 <= 16.7ms 目標\n- 50/s coalescing <= 32\n- Wave 1/2/3 E2E 100% 維持",
        share_scope="space",
    )
    return {
        "chatId": str(chat1["id"]),
        "spaceId": str(sp["id"]),
        "mainChannelId": main_ch_id,
    }


async def _login_page(page: Any, base_url: str, secret: str) -> None:
    await page.goto(f"{base_url}/?ui=v8&v8Bench=1", wait_until="networkidle")
    await page.get_by_test_id("v8-auth-gate").wait_for(timeout=15000)
    await page.get_by_test_id("v8-login-token-input").fill(secret)
    await page.get_by_test_id("v8-login-submit-btn").click()
    await page.get_by_test_id("v8-auth-status-badge").get_by_text("AUTHENTICATED").wait_for(timeout=15000)


async def _run_benchmarks_and_screenshots() -> dict[str, Any]:
    assets = collect_build_assets(WEB_DIST_DIR)
    app, spaces_store, _studio_store, scope_a, owner_secret = _build_bench_env(WEB_DIST_DIR)
    port, srv, th, sock = _start_uvicorn_thread(app)
    base_url = f"http://127.0.0.1:{port}"
    cpu_count = os.cpu_count() or 1

    trials_data: list[dict[str, Any]] = []
    screenshot_files: list[dict[str, Any]] = []
    anchor_results: list[dict[str, Any]] = []

    try:
        async with async_playwright() as p:
            for trial_idx in range(1, TRIALS + 1):
                before_pids = set(_snapshot_chromium_pids().keys())
                t_launch = time.perf_counter()
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context(viewport={"width": 1440, "height": 900}, locale="ja-JP")
                page = await context.new_page()
                cdp = await context.new_cdp_session(page)
                await cdp.send("Performance.enable")

                # P01: Cold load / DOMContentLoaded / FCP / Auth-gate ready
                t_nav0 = time.perf_counter()
                await page.goto(f"{base_url}/?ui=v8&v8Bench=1", wait_until="load")
                await page.get_by_test_id("v8-auth-gate").wait_for(timeout=15000)
                auth_gate_ms = (time.perf_counter() - t_nav0) * 1000.0
                cold_total_ms = (time.perf_counter() - t_launch) * 1000.0

                nav_perf = await page.evaluate(
                    """() => {
                      const nav = performance.getEntriesByType('navigation')[0];
                      const paints = performance.getEntriesByType('paint');
                      const fp = paints.find(e => e.name === 'first-paint');
                      const fcp = paints.find(e => e.name === 'first-contentful-paint');
                      return {
                        domContentLoadedMs: nav ? nav.domContentLoadedEventEnd - nav.fetchStart : null,
                        loadEventMs: nav ? nav.loadEventEnd - nav.fetchStart : null,
                        firstPaintMs: fp ? fp.startTime : null,
                        fcpMs: fcp ? fcp.startTime : null,
                      };
                    }"""
                )

                # Authenticate to benchmark logged-in Workspace / MessageFeed
                await page.get_by_test_id("v8-login-token-input").fill(owner_secret)
                await page.get_by_test_id("v8-login-submit-btn").click()
                await page.get_by_test_id("v8-auth-status-badge").get_by_text("AUTHENTICATED").wait_for(timeout=15000)
                await page.wait_for_function("() => Boolean(window.__v8FeedBench)", timeout=10000)

                # Identify spawned Chromium process tree
                all_after = _snapshot_chromium_pids()
                new_seeds = set(all_after.keys()) - before_pids
                tree_pids = _expand_pid_tree(new_seeds, all_after)

                # P02: Idle memory (CDP JSHeap + OS process tree)
                await page.wait_for_timeout(400)
                cdp_metrics_raw = (await cdp.send("Performance.getMetrics")).get("metrics", [])
                cdp_map = {m["name"]: m["value"] for m in cdp_metrics_raw}
                os_mem_0 = _sample_process_tree_stats(tree_pids)

                # P03: Idle CPU % over 3 seconds
                t_cpu0 = time.perf_counter()
                await page.wait_for_timeout(3000)
                t_cpu1 = time.perf_counter()
                os_mem_1 = _sample_process_tree_stats(tree_pids)
                wall_s = max(0.1, t_cpu1 - t_cpu0)
                delta_cpu_s = max(0.0, os_mem_1["cpuSeconds"] - os_mem_0["cpuSeconds"])
                cpu_1core_pct = (delta_cpu_s / wall_s) * 100.0
                cpu_system_pct = cpu_1core_pct / cpu_count

                # P11: 10,000 variable-height messages scroll benchmark (150 frames)
                await page.evaluate("() => window.__v8FeedBench.loadSyntheticMessages(10000, { scrollTo: 'top' })")
                await page.wait_for_function(
                    "() => { const s = window.__v8FeedBench.getFeedState(); return s.virtualized && s.totalCount === 10000 && s.renderedDomCount > 0; }",
                    timeout=10000,
                )
                await page.wait_for_timeout(150)

                scroll_res = await page.evaluate(
                    """() => new Promise((resolve) => {
                      const feed = document.querySelector('[data-testid="v8-feed"]');
                      const maxScroll = Math.max(1000, feed.scrollHeight - feed.clientHeight);
                      const frames = 150;
                      const deltas = [];
                      const domCounts = [];
                      let i = 0;
                      let last = performance.now();
                      const step = (now) => {
                        deltas.push(now - last);
                        last = now;
                        const progress = i / frames;
                        const ratio = progress < 0.5 ? progress * 2 : (1 - progress) * 2;
                        feed.scrollTop = Math.floor(maxScroll * Math.min(1, Math.max(0, ratio)));
                        domCounts.push(document.querySelectorAll('.v8-msg').length);
                        i += 1;
                        if (i >= frames) {
                          const st = window.__v8FeedBench.getFeedState();
                          resolve({
                            frameDeltasMs: deltas.slice(1),
                            maxRenderedDomCount: Math.max(...domCounts),
                            minRenderedDomCount: Math.min(...domCounts),
                            medianRenderedDomCount: domCounts.slice().sort((a, b) => a - b)[Math.floor(domCounts.length / 2)],
                            totalHeightPx: st.totalHeight,
                            scrollHeightPx: st.scrollHeight,
                          });
                          return;
                        }
                        requestAnimationFrame(step);
                      };
                      requestAnimationFrame(step);
                    })"""
                )

                # Verify scroll anchor preservation when prepending historical messages
                anchor_check = await page.evaluate(
                    """() => new Promise((resolve) => {
                      const feed = document.querySelector('[data-testid="v8-feed"]');
                      feed.scrollTop = Math.floor(feed.scrollHeight * 0.45);
                      requestAnimationFrame(() => requestAnimationFrame(() => {
                        const feedRect = feed.getBoundingClientRect();
                        const msgs = Array.from(document.querySelectorAll('.v8-msg'));
                        const target = msgs.find(el => el.getBoundingClientRect().top >= feedRect.top) || msgs[0];
                        const targetTestId = target.getAttribute('data-testid');
                        const topBefore = target.getBoundingClientRect().top;
                        const countBefore = window.__v8FeedBench.getFeedState().totalCount;
                        window.__v8FeedBench.prependSyntheticMessages(25);
                        requestAnimationFrame(() => requestAnimationFrame(() => {
                          const afterEl = document.querySelector(`[data-testid="${targetTestId}"]`);
                          const topAfter = afterEl ? afterEl.getBoundingClientRect().top : null;
                          const countAfter = window.__v8FeedBench.getFeedState().totalCount;
                          resolve({
                            targetTestId,
                            countBefore,
                            countAfter,
                            topBefore,
                            topAfter,
                            anchorDriftPx: topAfter === null ? null : Math.abs(topAfter - topBefore),
                          });
                        }));
                      }));
                    })"""
                )
                anchor_results.append(anchor_check)

                # P12: 50+ updates/sec streaming jank & coalesced commits/sec
                await page.evaluate("() => window.__v8FeedBench.loadSyntheticMessages(120, { scrollTo: 'bottom' })")
                await page.wait_for_timeout(150)
                stream_res = await page.evaluate(
                    "() => window.__v8FeedBench.startStreamBench({ rateHz: 55, durationMs: 2000, distinctMessages: 1 })"
                )

                scroll_deltas = [float(x) for x in scroll_res["frameDeltasMs"]]
                stream_deltas = [float(x) for x in stream_res["frameDeltasMs"]]

                trials_data.append(
                    {
                        "trial": trial_idx,
                        "p01": {
                            "coldLaunchToAuthGateMs": round(cold_total_ms, 3),
                            "authGateReadyMs": round(auth_gate_ms, 3),
                            "domContentLoadedMs": round(float(nav_perf["domContentLoadedMs"] or 0.0), 3),
                            "loadEventMs": round(float(nav_perf["loadEventMs"] or 0.0), 3),
                            "firstPaintMs": round(float(nav_perf["firstPaintMs"] or 0.0), 3),
                            "fcpMs": round(float(nav_perf["fcpMs"] or 0.0), 3),
                        },
                        "p02": {
                            "cdpJsHeapUsedMib": round(float(cdp_map.get("JSHeapUsedSize", 0.0)) / (1024.0 * 1024.0), 3),
                            "cdpJsHeapTotalMib": round(
                                float(cdp_map.get("JSHeapTotalSize", 0.0)) / (1024.0 * 1024.0), 3
                            ),
                            "cdpDomNodes": int(cdp_map.get("Nodes", 0)),
                            "osMethod": os_mem_0["method"],
                            "osProcessCount": os_mem_0["processCount"],
                            "osWorkingSetMib": round(os_mem_0["workingSetMib"], 3),
                            "osPrivateMib": round(os_mem_0["privateMib"], 3),
                        },
                        "p03": {
                            "idleWindowSeconds": round(wall_s, 3),
                            "idleCpu1CorePct": round(cpu_1core_pct, 3),
                            "idleCpuSystemPct": round(cpu_system_pct, 3),
                        },
                        "p11": {
                            "totalMessages": 10000,
                            "frameCount": len(scroll_deltas),
                            "frameP50Ms": round(_percentile(scroll_deltas, 50.0), 3),
                            "frameP95Ms": round(_percentile(scroll_deltas, 95.0), 3),
                            "frameMaxMs": round(max(scroll_deltas) if scroll_deltas else 0.0, 3),
                            "maxRenderedDomNodes": int(scroll_res["maxRenderedDomCount"]),
                            "medianRenderedDomNodes": int(scroll_res["medianRenderedDomCount"]),
                            "totalHeightPx": round(float(scroll_res["totalHeightPx"]), 1),
                        },
                        "p12": {
                            "elapsedMs": round(float(stream_res["elapsedMs"]), 2),
                            "totalPushed": int(stream_res["stats"]["totalPushed"]),
                            "totalCoalesced": int(stream_res["stats"]["totalCoalesced"]),
                            "totalEvicted": int(stream_res["stats"]["totalEvicted"]),
                            "maxObservedLen": int(stream_res["stats"]["maxObservedLen"]),
                            "commitCount": int(stream_res["stats"]["commitCount"]),
                            "commitsPerSec": round(float(stream_res["commitsPerSec"]), 2),
                            "frameP50Ms": round(_percentile(stream_deltas, 50.0), 3),
                            "frameP95Ms": round(_percentile(stream_deltas, 95.0), 3),
                            "frameMaxMs": round(max(stream_deltas) if stream_deltas else 0.0, 3),
                            "droppedFramesOver33Ms": int(stream_res["droppedFrames"]),
                        },
                    }
                )

                await context.close()
                await browser.close()

            # -----------------------------------------------------------------
            # Capture 4 Comparison Screenshots (Desktop 1440x900 x3 + Mobile 390x844 x1)
            # -----------------------------------------------------------------
            SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
            seeded = _seed_showcase_workspace(spaces_store, scope_a)

            browser = await p.chromium.launch(headless=True)
            desktop_ctx = await browser.new_context(viewport={"width": 1440, "height": 900}, locale="ja-JP")
            d_page = await desktop_ctx.new_page()
            await _login_page(d_page, base_url, owner_secret)

            # 1) v8_desktop_home.png (Home mode + HomeFlyout pinned + Chat messages visible)
            await d_page.get_by_test_id("v8-rail-home").click()
            await d_page.get_by_test_id("v8-home-flyout").wait_for(timeout=10000)
            await d_page.get_by_test_id(f"v8-flyout-chat-{seeded['chatId']}").click()
            await d_page.get_by_test_id("v8-messages").wait_for(timeout=10000)
            # Re-open & pin HomeFlyout so both flyout list and chat conversation show clearly
            await d_page.get_by_test_id("v8-rail-home").click()
            await d_page.get_by_test_id("v8-home-flyout").wait_for(timeout=10000)
            await d_page.wait_for_timeout(250)
            home_shot = SCREENSHOTS_DIR / "v8_desktop_home.png"
            await d_page.screenshot(path=str(home_shot), full_page=False)
            screenshot_files.append({"file": home_shot.name, "bytes": home_shot.stat().st_size, "viewport": "1440x900"})

            # Close HomeFlyout before switching to Space
            await d_page.keyboard.press("Escape")
            await d_page.wait_for_timeout(200)

            # 2) v8_desktop_space_panel.png (Space mode + Channels + Messages + WorkspaceRightPanel open)
            await d_page.get_by_test_id(f"v8-rail-space-{seeded['spaceId']}").click()
            await d_page.get_by_test_id("v8-channels").wait_for(timeout=10000)
            await d_page.get_by_test_id("v8-messages").wait_for(timeout=10000)
            await d_page.get_by_test_id("v8-toggle-right-panel").click()
            await d_page.get_by_test_id("workspace-right-panel").wait_for(timeout=10000)
            await d_page.wait_for_timeout(250)
            space_shot = SCREENSHOTS_DIR / "v8_desktop_space_panel.png"
            await d_page.screenshot(path=str(space_shot), full_page=False)
            screenshot_files.append(
                {"file": space_shot.name, "bytes": space_shot.stat().st_size, "viewport": "1440x900"}
            )

            # 3) v8_desktop_studio_preview.png (CustomizationStudioModal + PreviewSandbox open)
            await d_page.get_by_test_id("v8-trusted-studio-btn").click()
            await d_page.get_by_test_id("v8-studio-modal").wait_for(timeout=10000)
            await d_page.get_by_test_id("v8-studio-kind").select_option("client-ui")
            await d_page.get_by_test_id("v8-studio-title").fill("Wave4 Telemetry Widget")
            await d_page.get_by_test_id("v8-studio-prompt").fill("Progress status widget with table for Wave 4 bench")
            await d_page.get_by_test_id("v8-studio-cap-emit_action_intent").check()
            await d_page.get_by_test_id("v8-studio-generate-btn").click()
            await d_page.get_by_test_id("v8-studio-repair-badge").get_by_text("PREVIEW_READY").wait_for(timeout=15000)
            await d_page.get_by_test_id("v8-studio-preview-sandbox").wait_for(timeout=10000)
            await d_page.wait_for_timeout(250)
            studio_shot = SCREENSHOTS_DIR / "v8_desktop_studio_preview.png"
            await d_page.screenshot(path=str(studio_shot), full_page=False)
            screenshot_files.append(
                {"file": studio_shot.name, "bytes": studio_shot.stat().st_size, "viewport": "1440x900"}
            )
            await desktop_ctx.close()

            # 4) v8_mobile_390x844.png (Mobile Space/Home view cleanly formatted)
            mobile_ctx = await browser.new_context(
                viewport={"width": 390, "height": 844},
                locale="ja-JP",
                is_mobile=True,
                has_touch=True,
            )
            m_page = await mobile_ctx.new_page()
            await _login_page(m_page, base_url, owner_secret)
            await m_page.get_by_test_id("v8-mobile-nav-toggle").click()
            await m_page.get_by_test_id(f"v8-rail-space-{seeded['spaceId']}").click()
            await m_page.get_by_test_id("v8-messages").wait_for(timeout=10000)
            await m_page.wait_for_timeout(250)
            mobile_overflow = await m_page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
            mobile_shot = SCREENSHOTS_DIR / "v8_mobile_390x844.png"
            await m_page.screenshot(path=str(mobile_shot), full_page=False)
            screenshot_files.append(
                {
                    "file": mobile_shot.name,
                    "bytes": mobile_shot.stat().st_size,
                    "viewport": "390x844",
                    "noHorizontalOverflow": bool(mobile_overflow),
                }
            )
            await mobile_ctx.close()
            await browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5.0)
        sock.close()

    summary = {
        "p01": {
            "coldLaunchToAuthGateMs": _summarize([t["p01"]["coldLaunchToAuthGateMs"] for t in trials_data]),
            "authGateReadyMs": _summarize([t["p01"]["authGateReadyMs"] for t in trials_data]),
            "domContentLoadedMs": _summarize([t["p01"]["domContentLoadedMs"] for t in trials_data]),
            "firstPaintMs": _summarize([t["p01"]["firstPaintMs"] for t in trials_data]),
            "fcpMs": _summarize([t["p01"]["fcpMs"] for t in trials_data]),
        },
        "p02": {
            "cdpJsHeapUsedMib": _summarize([t["p02"]["cdpJsHeapUsedMib"] for t in trials_data]),
            "cdpJsHeapTotalMib": _summarize([t["p02"]["cdpJsHeapTotalMib"] for t in trials_data]),
            "cdpDomNodes": _summarize([float(t["p02"]["cdpDomNodes"]) for t in trials_data]),
            "osPrivateMib": _summarize([t["p02"]["osPrivateMib"] for t in trials_data]),
            "osWorkingSetMib": _summarize([t["p02"]["osWorkingSetMib"] for t in trials_data]),
            "osMethod": trials_data[0]["p02"]["osMethod"] if trials_data else "unknown",
        },
        "p03": {
            "idleCpu1CorePct": _summarize([t["p03"]["idleCpu1CorePct"] for t in trials_data]),
            "idleCpuSystemPct": _summarize([t["p03"]["idleCpuSystemPct"] for t in trials_data]),
        },
        "p11": {
            "frameP95Ms": _summarize([t["p11"]["frameP95Ms"] for t in trials_data]),
            "frameP50Ms": _summarize([t["p11"]["frameP50Ms"] for t in trials_data]),
            "frameMaxMs": _summarize([t["p11"]["frameMaxMs"] for t in trials_data]),
            "maxRenderedDomNodes": _summarize([float(t["p11"]["maxRenderedDomNodes"]) for t in trials_data]),
            "anchorChecks": anchor_results,
        },
        "p12": {
            "frameP95Ms": _summarize([t["p12"]["frameP95Ms"] for t in trials_data]),
            "frameP50Ms": _summarize([t["p12"]["frameP50Ms"] for t in trials_data]),
            "droppedFramesOver33Ms": _summarize([float(t["p12"]["droppedFramesOver33Ms"]) for t in trials_data]),
            "commitsPerSec": _summarize([t["p12"]["commitsPerSec"] for t in trials_data]),
            "totalPushed": _summarize([float(t["p12"]["totalPushed"]) for t in trials_data]),
            "totalCoalesced": _summarize([float(t["p12"]["totalCoalesced"]) for t in trials_data]),
            "maxObservedLen": _summarize([float(t["p12"]["maxObservedLen"]) for t in trials_data]),
        },
    }

    report = {
        "schemaVersion": "1.0",
        "generatedAtUtc": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
        "environment": {
            "os": platform.platform(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "cpuCount": cpu_count,
            "trials": TRIALS,
            "headless": True,
            "backend": "FastAPI + InMemoryUiSpacesStore + InMemoryUiCustomizationStore",
        },
        "p09BuildAssets": assets,
        "summary": summary,
        "trials": trials_data,
        "screenshots": screenshot_files,
    }
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_JSON.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return report


def main() -> None:
    report = asyncio.run(_run_benchmarks_and_screenshots())
    compact = {
        "jsonPath": str(OUTPUT_JSON),
        "p09": {
            "jsTotalKb": report["p09BuildAssets"]["jsTotalKb"],
            "jsTotalGzipKb": report["p09BuildAssets"]["jsTotalGzipKb"],
            "cssTotalKb": report["p09BuildAssets"]["cssTotalKb"],
            "cssTotalGzipKb": report["p09BuildAssets"]["cssTotalGzipKb"],
            "keyChunks": {
                k: {"kb": v["kb"], "gzipKb": v["gzipKb"]} for k, v in report["p09BuildAssets"]["keyChunks"].items()
            },
        },
        "summary": report["summary"],
        "screenshots": report["screenshots"],
    }
    print(json.dumps(compact, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
