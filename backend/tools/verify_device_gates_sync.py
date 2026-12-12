"""Verify byte-for-byte identity between canonical `device_gateway/gates.py` and `aiagent_gateways/device_gates.py`.

Architectural rationale for the mirrored distribution boundary:
- `backend/device_gateway/` is an intentionally isolated standalone slice with its own pinned lockfile
  (`backend/device_gateway/requirements-test.lock`) executed via `uv run --isolated --no-project` without
  installing `aiagent-gateways` (which depends on 16 workspace/heavy packages including Playwright).
- `backend/packages/gateways/` (`aiagent-gateways`) is built into Docker runtime images via
  `deploy/docker/Dockerfile` (`COPY backend/packages ./packages` + `uv export --locked --no-dev`), where
  `backend/device_gateway/` is outside the Docker build context and wheel.
- Git symlinks are incompatible with Windows CI runners (`core.symlinks=false`).

Therefore, the two files MUST remain byte-for-byte identical. This script fails closed on any drift and is
enforced in both `.github/workflows/backend.yml` and `.github/workflows/ai06-device-windows.yml`.
"""

from __future__ import annotations

import difflib
import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CANONICAL = ROOT / "backend" / "device_gateway" / "gates.py"
MIRROR = ROOT / "backend" / "packages" / "gateways" / "src" / "aiagent_gateways" / "device_gates.py"


def verify_sync() -> int:
    if not CANONICAL.is_file():
        print(f"ERROR: canonical gates file missing: {CANONICAL}", file=sys.stderr)
        return 1
    if not MIRROR.is_file():
        print(f"ERROR: packaged mirror file missing: {MIRROR}", file=sys.stderr)
        return 1

    canonical_bytes = CANONICAL.read_bytes()
    mirror_bytes = MIRROR.read_bytes()
    canonical_sha = hashlib.sha256(canonical_bytes).hexdigest()
    mirror_sha = hashlib.sha256(mirror_bytes).hexdigest()

    if canonical_bytes != mirror_bytes:
        print(
            "ERROR: device_gates mirror drift detected!\n"
            f"  canonical ({CANONICAL.relative_to(ROOT)}): sha256={canonical_sha} ({len(canonical_bytes)} bytes)\n"
            f"  mirror    ({MIRROR.relative_to(ROOT)}): sha256={mirror_sha} ({len(mirror_bytes)} bytes)\n"
            "Both files must remain byte-for-byte identical across the standalone/Docker boundary.",
            file=sys.stderr,
        )
        diff = difflib.unified_diff(
            canonical_bytes.decode("utf-8", errors="replace").splitlines(keepends=True),
            mirror_bytes.decode("utf-8", errors="replace").splitlines(keepends=True),
            fromfile=str(CANONICAL.relative_to(ROOT)),
            tofile=str(MIRROR.relative_to(ROOT)),
        )
        for idx, line in enumerate(diff):
            if idx >= 80:
                print("... (diff truncated)", file=sys.stderr)
                break
            sys.stderr.write(line)
        return 1

    print(f"OK: device_gates sync verified (sha256={canonical_sha}, {len(canonical_bytes)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(verify_sync())
