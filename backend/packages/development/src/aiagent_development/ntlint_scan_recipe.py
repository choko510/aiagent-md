"""Fixed upstream scan command identity, not an authorization or egress grant."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from aiagent_domain import sha256_hex

from .code_intelligence.projection import ProjectionManifest
from .contracts import InvalidEvidence
from .ntlint_recipe import NTLINT_VERSION, ntlint_dry_run_recipe


@dataclass(frozen=True, slots=True)
class NtlintScanRecipe:
    """A command commitment. It must not be executed without an approved provider bridge."""

    argv: tuple[str, ...]
    manifest_sha256: str
    recipe_sha256: str
    provider: str = "typesafe-systemone"


def ntlint_scan_recipe(
    manifest: ProjectionManifest, paths: tuple[str, ...], *, arm: Literal["bare", "file"]
) -> NtlintScanRecipe:
    """Bind the fixed upstream CLI to the exact selected source projection.

    This is data only: current Source Broker intentionally refuses scan recipes
    until disclosure approval, Credential Broker and Sentinel egress exist.
    """
    dry = ntlint_dry_run_recipe(manifest, paths, arm=arm)
    if manifest.policy != "ntlint-selected-v1" or set(paths) != {item.path for item in manifest.files}:
        raise InvalidEvidence("ntlint scan requires exact selected source")
    argv = (*dry.argv[:2], "/usr/local/lib/aiagent-ntlint/scan-runner.mjs", *dry.argv[3:-5], *dry.argv[-4:])
    digest = sha256_hex(
        {
            "version": "ntlint-scan-v1",
            "tool_version": NTLINT_VERSION,
            "provider": "typesafe-systemone",
            "argv": argv,
            "manifest": dry.manifest_sha256,
        }
    )
    return NtlintScanRecipe(argv, dry.manifest_sha256, digest)
