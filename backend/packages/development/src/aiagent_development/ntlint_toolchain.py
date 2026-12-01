"""Measure the local read-only ntlint Cell toolchain; not VM attestation."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from aiagent_domain import sha256_hex

from .code_intelligence.indexer_recipe import _check_readonly_directory, _measure_readonly_file
from .ntlint_recipe import NTLINT_VERSION

_NODE = Path("/usr/local/bin/node")
_ROOT = Path("/usr/local/lib/aiagent-ntlint")


def measure_ntlint_toolchain() -> str:
    """Hash Node and every regular package file on a read-only filesystem.

    Image, kernel and shared library attestation remain separate requirements.
    Symlinks and writable mounts are rejected; runtime installation is forbidden.
    """
    _check_readonly_directory(_NODE.parent)
    _check_readonly_directory(_ROOT)
    node_sha, _ = _measure_readonly_file(_NODE, 256 * 1024 * 1024, executable=True)
    files: list[dict[str, object]] = []
    total = 0

    def fail(error: OSError) -> None:
        raise error

    for directory, names, filenames in os.walk(_ROOT, followlinks=False, onerror=fail):
        names.sort()
        filenames.sort()
        base = Path(directory)
        if not os.statvfs(base).f_flag & os.ST_RDONLY:
            raise ValueError("ntlint toolchain is writable")
        if any(not stat.S_ISDIR(os.lstat(base / name).st_mode) for name in names):
            raise ValueError("invalid ntlint toolchain directory")
        for name in filenames:
            path = base / name
            digest, size = _measure_readonly_file(path, 128 * 1024 * 1024)
            total += size
            if len(files) >= 10000 or total > 256 * 1024 * 1024:
                raise ValueError("ntlint toolchain measurement limit")
            files.append({"path": path.relative_to(_ROOT).as_posix(), "sha256": digest, "size": size})
    if not {"node_modules/noul-testlint/dist/main.mjs", "scan-runner.mjs"}.issubset(
        {str(item["path"]) for item in files}
    ):
        raise ValueError("ntlint package missing")
    package_fd = os.open(_ROOT / "node_modules/noul-testlint/package.json", os.O_RDONLY | os.O_NOFOLLOW)
    try:
        data = os.read(package_fd, 65537)
        package = json.loads(data)
        if (
            len(data) > 65536
            or not isinstance(package, dict)
            or package.get("name") != "noul-testlint"
            or package.get("version") != NTLINT_VERSION
        ):
            raise ValueError("ntlint package version mismatch")
    finally:
        os.close(package_fd)
    return sha256_hex(
        {"version": "ntlint-toolchain-v1", "ntlint_version": NTLINT_VERSION, "node": node_sha, "files": files}
    )
