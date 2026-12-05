#!/usr/bin/env python3
"""Ubuntu Server Operator CLI wrapper for aiagent-md (`aiagent_core.ops`).

Resolves the backend workspace packages (or backend/.venv interpreter) and delegates
to `aiagent_core.ops.main`. Never passes secrets via CLI arguments.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def main(argv: list[str] | None = None) -> int:
    root = _repo_root()
    args = list(sys.argv[1:] if argv is None else argv)

    # Prefer the locked backend venv if running outside it.
    venv_py_candidates = (
        root / "backend" / ".venv" / "bin" / "python",
        root / "backend" / ".venv" / "Scripts" / "python.exe",
    )
    current_exe = Path(sys.executable).resolve()
    for vpy in venv_py_candidates:
        if vpy.is_file() and vpy.resolve() != current_exe:
            env = dict(os.environ)
            pkg_paths = [
                str((p / "src").resolve())
                for p in sorted((root / "backend" / "packages").iterdir())
                if (p / "src").is_dir()
            ]
            existing_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = os.pathsep.join(pkg_paths + ([existing_pp] if existing_pp else []))
            proc = subprocess.run(  # noqa: S603
                [str(vpy), "-m", "aiagent_core.ops", "--repo-root", str(root), *args],
                env=env,
                check=False,
            )
            return int(proc.returncode)

    pkg_dir = root / "backend" / "packages"
    if pkg_dir.is_dir():
        for p in sorted(pkg_dir.iterdir()):
            src = p / "src"
            if src.is_dir() and str(src) not in sys.path:
                sys.path.insert(0, str(src))

    from aiagent_core.ops import main as ops_main

    return int(ops_main(["--repo-root", str(root), *args]))


if __name__ == "__main__":
    raise SystemExit(main())
