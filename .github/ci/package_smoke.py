"""Import the standalone package surface in fresh dependency-only environments.

Production-only adapters are exercised by the workspace integration suite instead.
Do not catch ImportError: an unexpected missing dependency must fail CI.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ROOT / "backend" / "packages"
TARGETS = {
    "browser": ("browser",),
    "context_memory": ("context", "memory"),
    "development": ("development",),
    "automation": ("automation",),
}
# These existing modules deliberately depend on the production integration
# graph or are executable workers with process-wide resource limits.
INTEGRATION_ONLY = {
    "aiagent_automation.pg_store",
    "aiagent_development.browser_debugger",
    "aiagent_development.factory",
    "aiagent_development.github_egress",
    "aiagent_development.orchestrator",
    "aiagent_development.pg_store",
    "aiagent_development.store",  # Phase 7 PostgreSQL persistence and review attestation
    "aiagent_development.workspace_authority",
    "aiagent_development.code_intelligence.scip_decode_worker",
}


def local_closure(target: str) -> list[Path]:
    projects = {}
    for path in PACKAGES.glob("*/pyproject.toml"):
        project = tomllib.loads(path.read_text(encoding="utf-8"))["project"]
        projects[project["name"]] = (path.parent, project.get("dependencies", []))
    seen = set()
    paths = []

    def visit(name: str) -> None:
        if name in seen:
            return
        seen.add(name)
        path, dependencies = projects[name]
        paths.append(path)
        for dependency in dependencies:
            match = re.match(r"[A-Za-z0-9_.-]+", dependency)
            if match and match[0] in projects:
                visit(match[0])

    visit("aiagent-" + target.replace("_", "-"))
    return paths


def modules(target: str) -> list[str]:
    src = PACKAGES / target / "src"
    result = []
    for path in sorted(src.rglob("*.py")):
        parts = list(path.relative_to(src).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        name = ".".join(parts)
        if name and name not in INTEGRATION_ONLY and parts[-1] != "__main__":
            result.append(name)
    if not result:
        raise RuntimeError(f"No standalone modules for {target}")
    return result


def run(target: str) -> None:
    with tempfile.TemporaryDirectory(prefix=f"ci-{target}-") as temp:
        env = {k: v for k, v in os.environ.items()
               if k not in {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"}}
        env.update(AIAGENT_PROFILE="test", AIAGENT_MEMORY_SEMANTIC_ENABLED="0", MEM0_TELEMETRY="false")
        python = Path(temp) / "venv/bin/python"
        subprocess.run(["uv", "venv", "--python", sys.executable, str(python.parent.parent)],
                       cwd=temp, env=env, check=True)
        subprocess.run(["uv", "pip", "install", "--python", str(python),
                        *map(str, local_closure(target))], cwd=temp, env=env, check=True)
        subprocess.run(["uv", "pip", "check", "--python", str(python)], cwd=temp, env=env, check=True)
        subprocess.run([str(python), "-I", "-c",
                        "import importlib, sys; "
                        "[importlib.import_module(name) for name in sys.argv[1:]]",
                        *modules(target)], cwd=temp, env=env, check=True, timeout=120)
        print(f"Standalone import smoke passed: {target}", flush=True)


if __name__ == "__main__":
    groups = json.loads(sys.argv[1])
    if not isinstance(groups, list) or any(group not in TARGETS for group in groups):
        raise ValueError("invalid smoke group selection")
    for group in groups:
        for target in TARGETS[group]:
            run(target)
            # Explicitly exercise production adapters in the locked workspace.
            # The SCIP executable worker is tested by its own subprocess fixtures;
            # importing it in this process would set process-wide resource limits.
            prefix = "aiagent_" + target + "."
            adapters = sorted(
                name for name in INTEGRATION_ONLY
                if name.startswith(prefix) and not name.endswith(".scip_decode_worker")
            )
            if adapters:
                subprocess.run(
                    [sys.executable, "-I", "-c",
                     "import importlib, sys; "
                     "[importlib.import_module(name) for name in sys.argv[1:]]",
                     *adapters],
                    cwd=ROOT / "backend",
                    check=True,
                    timeout=120,
                )
                print(f"Workspace adapter import smoke passed: {target}", flush=True)
