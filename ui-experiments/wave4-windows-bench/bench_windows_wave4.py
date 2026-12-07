#!/usr/bin/env python3
"""5-trial real Windows benchmark harness for `client-app-desktop.exe` (egui + glow).

Reuses Wave 0 measurement methodology (`psutil` USS / Private Commit / CPU%,
process wall cold-start + internal first_paint_ms, and 10k-message virtual scroll p95).
"""

from __future__ import annotations

import json
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psutil

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EXE = REPO_ROOT / "client-ui-rs" / "target" / "release" / "client-app-desktop.exe"
DEFAULT_OUT = (
    REPO_ROOT
    / "docs"
    / "08-interfaces"
    / "ui-implementation-progress"
    / "evidence"
    / "wave4"
    / "bench_windows_wave4.json"
)
TRIALS = 5


def summarize(values: list[float]) -> dict[str, object]:
    return {
        "n": len(values),
        "min": round(min(values), 3),
        "median": round(statistics.median(values), 3),
        "mean": round(statistics.mean(values), 3),
        "max": round(max(values), 3),
        "raw": [round(v, 3) for v in values],
    }


def collect_env_info() -> dict[str, str]:
    rustc_ver = "unknown"
    rustc_bin = shutil.which("rustc")
    if rustc_bin:
        try:
            rustc_ver = subprocess.check_output([rustc_bin, "--version"], text=True).strip()  # noqa: S603
        except Exception:
            pass
    return {
        "os": platform.platform(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "rustc": rustc_ver,
        "logical_cpus": str(psutil.cpu_count(logical=True) or 1),
        "physical_ram_mb": str(round(psutil.virtual_memory().total / (1024 * 1024))),
    }


def run_p01_idle(exe: Path, tmp_root: Path) -> dict[str, object]:
    trials: list[dict[str, float | int]] = []
    cpu_count = psutil.cpu_count(logical=True) or 1

    for idx in range(1, TRIALS + 1):
        theme_dir = tmp_root / f"p01_theme_{idx}"
        proc = subprocess.Popen(  # noqa: S603
            [
                str(exe),
                "--fixture",
                "100",
                "--idle-hold-secs",
                "3.8",
                "--theme-dir",
                str(theme_dir),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        p = psutil.Process(proc.pid)
        time.sleep(1.6)
        p.cpu_percent(interval=None)
        time.sleep(1.5)
        raw_cpu = p.cpu_percent(interval=None)
        mem = p.memory_full_info()
        uss_mib = mem.uss / (1024 * 1024)
        priv_mib = getattr(mem, "private", mem.vms) / (1024 * 1024)
        proc.wait(timeout=15)
        if proc.returncode != 0:
            raise RuntimeError(f"P01 trial {idx} exited with {proc.returncode}")

        trials.append(
            {
                "trial": idx,
                "idle_ram_uss_mib": round(uss_mib, 3),
                "private_commit_mib": round(priv_mib, 3),
                "idle_cpu_1core_pct": round(raw_cpu, 3),
                "idle_cpu_pct": round(raw_cpu / cpu_count, 3),
            }
        )

    return {
        "renderer": "glow",
        "fixture_count": 100,
        "trials": trials,
        "idle_ram_uss_mib": summarize([float(t["idle_ram_uss_mib"]) for t in trials]),
        "private_commit_mib": summarize([float(t["private_commit_mib"]) for t in trials]),
        "idle_cpu_pct": summarize([float(t["idle_cpu_pct"]) for t in trials]),
        "idle_cpu_1core_pct": summarize([float(t["idle_cpu_1core_pct"]) for t in trials]),
    }


def run_p02_launch(exe: Path, tmp_root: Path) -> dict[str, object]:
    trials: list[dict[str, object]] = []
    for idx in range(1, TRIALS + 1):
        out_json = tmp_root / f"p02_trial_{idx}.json"
        theme_dir = tmp_root / f"p02_theme_{idx}"
        t0 = time.perf_counter()
        res = subprocess.run(  # noqa: S603
            [
                str(exe),
                "--fixture",
                "100",
                "--bench-launch",
                str(out_json),
                "--theme-dir",
                str(theme_dir),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        wall_ms = (time.perf_counter() - t0) * 1000.0
        if res.returncode != 0:
            raise RuntimeError(f"P02 trial {idx} failed ({res.returncode}): {res.stderr}")
        report = json.loads(out_json.read_text(encoding="utf-8"))
        first_paint_ms = float(report["first_interactive_ms"])
        trials.append(
            {
                "trial": idx,
                "cold_start_ms": round(wall_ms, 3),
                "first_paint_ms": round(first_paint_ms, 3),
                "safe_start_source": report.get("safe_start_source"),
                "proportional_jp_font": report.get("proportional_jp_font"),
                "monospace_font": report.get("monospace_font"),
            }
        )

    return {
        "renderer": "glow",
        "note": "N=5 (<100); reporting median/min/max and raw 5-trial values (p95 not computed).",
        "trials": trials,
        "cold_start_ms": summarize([float(t["cold_start_ms"]) for t in trials]),
        "first_paint_ms": summarize([float(t["first_paint_ms"]) for t in trials]),
    }


def run_p03_scroll_10k(exe: Path, tmp_root: Path) -> dict[str, object]:
    trials: list[dict[str, object]] = []
    for idx in range(1, TRIALS + 1):
        out_json = tmp_root / f"p03_trial_{idx}.json"
        theme_dir = tmp_root / f"p03_theme_{idx}"
        res = subprocess.run(  # noqa: S603
            [
                str(exe),
                "--bench-scroll",
                str(out_json),
                "--theme-dir",
                str(theme_dir),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if res.returncode != 0:
            raise RuntimeError(f"P03 trial {idx} failed ({res.returncode}): {res.stderr}")
        report = json.loads(out_json.read_text(encoding="utf-8"))
        trials.append(
            {
                "trial": idx,
                "fixture_count": report["fixture_count"],
                "frame_count": report["frame_count"],
                "scroll_10k_p95_ms": round(float(report["frame_interval_p95_ms"]), 3),
                "update_cpu_p95_ms": round(float(report["update_cpu_p95_ms"]), 3),
                "frame_interval_max_ms": round(float(report["frame_interval_max_ms"]), 3),
                "max_visible_items": report["max_visible_items"],
                "scroll_anchor_preserved": bool(report["scroll_anchor_preserved"]),
            }
        )

    return {
        "renderer": "glow",
        "fixture_count": 10000,
        "trials": trials,
        "scroll_10k_p95_ms": summarize([float(t["scroll_10k_p95_ms"]) for t in trials]),
        "update_cpu_p95_ms": summarize([float(t["update_cpu_p95_ms"]) for t in trials]),
        "frame_interval_max_ms": summarize([float(t["frame_interval_max_ms"]) for t in trials]),
        "max_visible_items_max": max(int(t["max_visible_items"]) for t in trials),
        "scroll_anchor_preserved_all": all(bool(t["scroll_anchor_preserved"]) for t in trials),
    }


def main() -> int:
    exe = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_EXE
    out_path = Path(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_OUT
    if not exe.is_file():
        print(f"ERROR: executable not found: {exe}", file=sys.stderr)
        return 1

    size_bytes = exe.stat().st_size
    tmp_root = Path(tempfile.mkdtemp(prefix="wave4_win_bench_"))
    try:
        p01 = run_p01_idle(exe, tmp_root)
        p02 = run_p02_launch(exe, tmp_root)
        p03 = run_p03_scroll_10k(exe, tmp_root)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    payload = {
        "schemaVersion": "1.0",
        "measuredAtUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "target": "client-app-desktop.exe",
        "renderer": "glow",
        "experimentalStatus": "EXPERIMENTAL (Windows Native Preview)",
        "environment": collect_env_info(),
        "p11_binary": {
            "binary_size_bytes": size_bytes,
            "binary_size_mb": round(size_bytes / 1_000_000.0, 3),
            "binary_size_mib": round(size_bytes / (1024 * 1024), 3),
        },
        "p01": p01,
        "p02": p02,
        "p03_p05_p06": p03,
        "summary": {
            "cold_start_ms_median": p02["cold_start_ms"]["median"],
            "first_paint_ms_median": p02["first_paint_ms"]["median"],
            "idle_ram_uss_mib_median": p01["idle_ram_uss_mib"]["median"],
            "idle_cpu_pct_median": p01["idle_cpu_pct"]["median"],
            "scroll_10k_p95_ms_median": p03["scroll_10k_p95_ms"]["median"],
            "binary_size_mb": round(size_bytes / 1_000_000.0, 3),
        },
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"WROTE {out_path}")
    print(json.dumps(payload["summary"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
