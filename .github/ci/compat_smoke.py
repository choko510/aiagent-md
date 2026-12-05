"""Lower-bound compatibility checks; do not start production services."""

import compileall
import importlib
import sys
from pathlib import Path

if sys.version_info[:2] != (3, 12):
    raise SystemExit("Expected Python 3.12")
packages = Path(__file__).resolve().parents[2] / "backend" / "packages"
sources = sorted(packages.glob("*/src"))
if not sources:
    raise SystemExit("No workspace source directories")
for source in sources:
    if not compileall.compile_dir(source, quiet=1):
        raise SystemExit(f"Failed to compile {source}")
    for init in sorted(source.glob("*/__init__.py")):
        importlib.import_module(init.parent.name)
for module in ("aiagent_api.app", "aiagent_runtime.worker",
               "aiagent_gateways.servers", "aiagent_sentinel.main"):
    importlib.import_module(module)
print("Python 3.12 source compilation and workspace import smoke passed")
