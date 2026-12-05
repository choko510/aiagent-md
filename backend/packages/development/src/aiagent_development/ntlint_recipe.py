"""Fixed offline ntlint dry-run recipe for a brokered source projection.

Construction is not authorization, image attestation, or execution. Only a
trusted Cell integration may use the recipe after verifying the snapshot,
recipe and complete toolchain against the existing execution authority.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal

from aiagent_domain import sha256_hex

from .code_intelligence.projection import ProjectionManifest, projection_manifest_digest
from .contracts import InvalidEvidence, InvalidPath
from .ntlint_limits import MAX_NTLINT_ARGV, MAX_NTLINT_FILES
from .paths import safe_relative_path

NTLINT_VERSION = "0.1.1"
_NODE = "/usr/local/bin/node"
_CLI = "/usr/local/lib/aiagent-ntlint/node_modules/noul-testlint/dist/main.mjs"
_EXTENSIONS = frozenset({".py", ".rs", ".go", ".ts", ".mts", ".cts", ".tsx", ".js", ".mjs", ".cjs", ".jsx"})
_MAX_FILE_BYTES = 1024 * 1024
_MAX_SOURCE_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class NtlintDryRunRecipe:
    """An offline argv and manifest commitment, not an execution grant."""

    argv: tuple[str, ...]
    manifest_sha256: str
    recipe_sha256: str


def validate_ntlint_dry_run_recipe(recipe: NtlintDryRunRecipe) -> None:
    """Reject forged recipes before a trusted consumer selects the CLI."""
    if not isinstance(recipe, NtlintDryRunRecipe) or not isinstance(recipe.argv, tuple):
        raise InvalidEvidence("invalid ntlint dry-run recipe")
    argv = recipe.argv
    if (
        not 10 <= len(argv) <= MAX_NTLINT_ARGV
        or argv[:4] != (_NODE, "--openssl-config=/dev/null", _CLI, "check")
        or argv[-5] != "--dry-run"
        or argv[-4] != "--arm"
        or argv[-3] not in ("bare", "file")
        or argv[-2:] != ("--cache", "none")
        or not isinstance(recipe.manifest_sha256, str)
        or len(recipe.manifest_sha256) != 64
        or any(ch not in "0123456789abcdef" for ch in recipe.manifest_sha256)
    ):
        raise InvalidEvidence("invalid ntlint dry-run recipe")
    paths = argv[4:-5]
    try:
        if (
            any(
                safe_relative_path(path) != path
                or path.startswith("-")
                or PurePosixPath(path).suffix not in _EXTENSIONS
                for path in paths
            )
            or len(set(paths)) != len(paths)
            or any(len(item.encode("utf-8")) > 4096 for item in argv)
            or sum(len(item.encode("utf-8")) for item in argv) > 32768
        ):
            raise InvalidEvidence("invalid ntlint dry-run recipe")
    except (InvalidPath, UnicodeError, TypeError) as exc:
        raise InvalidEvidence("invalid ntlint dry-run recipe") from exc
    expected = sha256_hex(
        {
            "version": "ntlint-dry-run-v1",
            "tool_version": NTLINT_VERSION,
            "argv": argv,
            "manifest": recipe.manifest_sha256,
        }
    )
    if recipe.recipe_sha256 != expected:
        raise InvalidEvidence("invalid ntlint dry-run recipe")


def ntlint_dry_run_recipe(
    manifest: ProjectionManifest, paths: tuple[str, ...], *, arm: Literal["bare", "file"]
) -> NtlintDryRunRecipe:
    """Construct a bounded fixed CLI recipe over explicit projected files only.

    The source broker must authenticate and stage exactly this manifest. The
    Cell must use it as read-only cwd, scrub its environment, block network,
    enforce runtime limits and verify the full image and toolchain. The cost
    estimate is rounded and must never be used as a hard spending limit.
    """
    if arm not in ("bare", "file") or not isinstance(paths, tuple) or not 1 <= len(paths) <= MAX_NTLINT_FILES:
        raise InvalidEvidence("invalid ntlint dry-run scope")
    if len(manifest.files) > 10000 or type(manifest.total_bytes) is not int:
        raise InvalidEvidence("invalid ntlint projection")
    files = {item.path: item for item in manifest.files}
    if (
        len(files) != len(manifest.files)
        or any(type(item.size) is not int or item.size < 0 for item in manifest.files)
        or sum(item.size for item in manifest.files) != manifest.total_bytes
        or manifest.total_bytes > _MAX_SOURCE_BYTES
    ):
        raise InvalidEvidence("invalid ntlint projection")
    try:
        selected = tuple(safe_relative_path(path) for path in paths)
    except InvalidPath as exc:
        raise InvalidEvidence("invalid ntlint dry-run path") from exc
    if (
        len(set(selected)) != len(selected)
        or any(path.startswith("-") or PurePosixPath(path).suffix not in _EXTENSIONS for path in selected)
        or any(path not in files or files[path].size > _MAX_FILE_BYTES for path in selected)
    ):
        raise InvalidEvidence("ntlint dry-run path outside projection or limit")
    return ntlint_dry_run_recipe_for_snapshot(projection_manifest_digest(manifest), selected, arm=arm)


def ntlint_dry_run_recipe_for_snapshot(
    manifest_sha256: str, paths: tuple[str, ...], *, arm: Literal["bare", "file"]
) -> NtlintDryRunRecipe:
    """Build the fixed offline command from a pinned manifest digest and paths.

    This data constructor does not prove that the files belong to the snapshot.
    The authenticated Source Broker must perform that check immediately before
    execution. It exists for operator pre-approval, before a Run has emitted the
    matching immutable tool proposal.
    """
    if (
        not isinstance(manifest_sha256, str)
        or len(manifest_sha256) != 64
        or any(ch not in "0123456789abcdef" for ch in manifest_sha256)
        or not isinstance(paths, tuple)
        or not 1 <= len(paths) <= MAX_NTLINT_FILES
        or arm not in ("bare", "file")
    ):
        raise InvalidEvidence("invalid ntlint dry-run scope")
    try:
        selected = tuple(safe_relative_path(path) for path in paths)
    except (InvalidPath, TypeError) as exc:
        raise InvalidEvidence("invalid ntlint dry-run path") from exc
    if len(set(selected)) != len(selected) or any(
        path.startswith("-") or PurePosixPath(path).suffix not in _EXTENSIONS for path in selected
    ):
        raise InvalidEvidence("invalid ntlint dry-run path")
    # Arguments are separate argv entries. No shell and no runtime package fetch.
    argv = (_NODE, "--openssl-config=/dev/null", _CLI, "check", *selected, "--dry-run", "--arm", arm, "--cache", "none")
    try:
        if (
            any(len(item.encode("utf-8")) > 4096 for item in argv)
            or sum(len(item.encode("utf-8")) for item in argv) > 32768
        ):
            raise InvalidEvidence("ntlint dry-run argv limit exceeded")
    except UnicodeEncodeError as exc:
        raise InvalidEvidence("invalid ntlint dry-run path encoding") from exc
    recipe_sha = sha256_hex(
        {"version": "ntlint-dry-run-v1", "tool_version": NTLINT_VERSION, "argv": argv, "manifest": manifest_sha256}
    )
    recipe = NtlintDryRunRecipe(argv, manifest_sha256, recipe_sha)
    validate_ntlint_dry_run_recipe(recipe)
    return recipe
