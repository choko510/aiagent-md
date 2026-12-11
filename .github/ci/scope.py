"""CI scope policy. Missing/empty diffs never narrow the required gates."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import PurePosixPath

GROUPS = {
    "browser": ("browser",),
    "context_memory": ("context", "memory"),
    "development": ("development",),
    "automation": ("automation",),
}
# Domain is the declared local dependency of Development.
SMOKE_GROUPS = {**GROUPS, "development": ("development", "domain")}


def changed_paths(base: str) -> list[str] | None:
    if not base:
        return None
    try:
        raw = subprocess.check_output(
            ["git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD"]
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return [os.fsdecode(p) for p in raw.split(b"\0") if p]


def ci_change(path: str) -> bool:
    return path.startswith((".github/workflows/", ".github/ci/"))


def dependency_change(path: str) -> bool:
    name = PurePosixPath(path).name
    return path.startswith("backend/") and (
        name in {"pyproject.toml", "uv.lock", ".python-version"}
        or name.startswith("requirements")
        or name.endswith(".lock")
    )


def group_scope(event: str, paths: list[str] | None, *, smoke: bool = False) -> dict[str, bool]:
    groups = SMOKE_GROUPS if smoke else GROUPS
    all_groups = (
        event == "workflow_dispatch"
        or not paths
        or any(ci_change(p) or p in {"backend/pyproject.toml", "backend/uv.lock", "backend/.python-version"}
               for p in paths)
    )
    return {
        group: all_groups or any(
            p.startswith(tuple(f"backend/packages/{name}/" for name in packages))
            for p in paths or []
        )
        for group, packages in groups.items()
    }


def backend_scope(event: str, paths: list[str] | None) -> dict[str, object]:
    full = event != "pull_request" or not paths or not all(p.startswith("web/") for p in paths)
    dual = (
        event != "pull_request"
        or not paths
        or any(dependency_change(p) or ci_change(p) for p in paths)
    )
    versions = ["3.13", "3.12"] if dual else ["3.13"]
    return {
        "full": full,
        "python_versions": versions,
        "matrix": [{"python": v, "suite": s} for v in versions for s in ("core", "e2e")],
        "compat_smoke": full and not dual,
        "smoke_groups": [g for g, run in group_scope(event, paths, smoke=True).items() if run],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=("backend", "packages"))
    parser.add_argument("--base", default="")
    args = parser.parse_args()
    event = os.environ["GITHUB_EVENT_NAME"]
    paths = changed_paths(args.base) if event != "workflow_dispatch" else None
    if not paths:
        print("::warning::Missing or empty change scope; running conservative validation")
    result = backend_scope(event, paths) if args.kind == "backend" else group_scope(event, paths)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        for key, value in result.items():
            print(f"{key}={json.dumps(value)}", file=out)
    print(result)


if __name__ == "__main__":
    main()
