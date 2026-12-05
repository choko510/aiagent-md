"""Offline recipe validation; these checks do not attest a Cell or a grant."""

from __future__ import annotations

from dataclasses import replace

import pytest
from aiagent_domain.tools import TOOLS

from aiagent_development.code_intelligence.models import Coverage, Identity
from aiagent_development.code_intelligence.projection import ProjectionFile, ProjectionManifest
from aiagent_development.contracts import InvalidEvidence
from aiagent_development.ntlint_recipe import (
    ntlint_dry_run_recipe,
    ntlint_dry_run_recipe_for_snapshot,
    validate_ntlint_dry_run_recipe,
)
from aiagent_development.ntlint_scan_recipe import ntlint_scan_recipe


@pytest.fixture
def manifest() -> ProjectionManifest:
    return ProjectionManifest(
        Identity("tenant", "owner", "binding", "1", "a" * 40),
        "b" * 40,
        (ProjectionFile("tests/test_example.py", "c" * 40, "d" * 64, 42),),
        42,
        Coverage.PARTIAL,
        (),
    )


def test_recipe_is_offline_and_commits_to_scope(manifest: ProjectionManifest) -> None:
    recipe = ntlint_dry_run_recipe(manifest, ("tests/test_example.py",), arm="bare")
    validate_ntlint_dry_run_recipe(recipe)
    assert recipe.argv[1] == "--openssl-config=/dev/null"
    assert recipe.argv[3:] == ("check", "tests/test_example.py", "--dry-run", "--arm", "bare", "--cache", "none")
    assert recipe.recipe_sha256 != ntlint_dry_run_recipe(manifest, ("tests/test_example.py",), arm="file").recipe_sha256
    other = replace(manifest, identity=replace(manifest.identity, commit="e" * 40))
    assert recipe.recipe_sha256 != ntlint_dry_run_recipe(other, ("tests/test_example.py",), arm="bare").recipe_sha256
    for forged in (
        replace(recipe, argv=tuple(item for item in recipe.argv if item != "--dry-run")),
        replace(recipe, manifest_sha256="0" * 64),
        replace(recipe, recipe_sha256="0" * 64),
    ):
        with pytest.raises(InvalidEvidence):
            validate_ntlint_dry_run_recipe(forged)


def test_operator_recipe_constructor_is_fixed_and_bound_to_snapshot_digest() -> None:
    recipe = ntlint_dry_run_recipe_for_snapshot("f" * 64, ("tests/test_example.py",), arm="bare")
    validate_ntlint_dry_run_recipe(recipe)
    assert recipe.argv[3:] == ("check", "tests/test_example.py", "--dry-run", "--arm", "bare", "--cache", "none")
    assert recipe.manifest_sha256 == "f" * 64
    assert (
        recipe.recipe_sha256
        != ntlint_dry_run_recipe_for_snapshot("e" * 64, ("tests/test_example.py",), arm="bare").recipe_sha256
    )
    with pytest.raises(InvalidEvidence):
        ntlint_dry_run_recipe_for_snapshot("f" * 64, ("../private.py",), arm="bare")


@pytest.mark.parametrize(
    "paths",
    [(), ("../test.py",), ("--dry-run",), ("missing.py",), ("tests/test_example.py",) * 2, ("test.txt",)],
)
def test_rejects_paths_outside_exact_projection(manifest: ProjectionManifest, paths: tuple[str, ...]) -> None:
    with pytest.raises(InvalidEvidence):
        ntlint_dry_run_recipe(manifest, paths, arm="bare")


def test_rejects_wrong_arm_and_invalid_projection(manifest: ProjectionManifest) -> None:
    with pytest.raises(InvalidEvidence):
        ntlint_dry_run_recipe(manifest, ("tests/test_example.py",), arm="other")  # type: ignore[arg-type]
    with pytest.raises(InvalidEvidence):
        ntlint_dry_run_recipe(replace(manifest, total_bytes=0), ("tests/test_example.py",), arm="bare")
    large = replace(manifest.files[0], size=1024 * 1024 + 1)
    with pytest.raises(InvalidEvidence):
        ntlint_dry_run_recipe(replace(manifest, files=(large,), total_bytes=large.size), (large.path,), arm="bare")


def test_recipe_respects_command_authority_argv_limits(manifest: ProjectionManifest) -> None:
    files = tuple(replace(manifest.files[0], path=f"tests/test_{index:03}.py", size=0) for index in range(121))
    projected = replace(manifest, files=files, total_bytes=0)
    recipe = ntlint_dry_run_recipe(projected, tuple(item.path for item in files[:55]), arm="bare")
    assert len(recipe.argv) == 64
    assert len(recipe.argv) == TOOLS["sandbox_exec"].parameters["properties"]["argv"]["maxItems"]
    with pytest.raises(InvalidEvidence):
        ntlint_dry_run_recipe(projected, tuple(item.path for item in files[:56]), arm="bare")

    long_files = tuple(
        replace(item, path=f"tests/{index:03}" + "x" * 1000 + ".py") for index, item in enumerate(files[:40])
    )
    oversized = replace(manifest, files=long_files, total_bytes=0)
    with pytest.raises(InvalidEvidence, match="argv limit"):
        ntlint_dry_run_recipe(oversized, tuple(item.path for item in long_files), arm="bare")


def test_scan_recipe_requires_exact_selected_projection(manifest: ProjectionManifest) -> None:
    with pytest.raises(InvalidEvidence, match="exact selected"):
        ntlint_scan_recipe(manifest, ("tests/test_example.py",), arm="bare")
    selected = replace(manifest, policy="ntlint-selected-v1")
    recipe = ntlint_scan_recipe(selected, ("tests/test_example.py",), arm="bare")
    assert "--dry-run" not in recipe.argv and recipe.provider == "typesafe-systemone"
    assert recipe.recipe_sha256 != ntlint_dry_run_recipe(selected, ("tests/test_example.py",), arm="bare").recipe_sha256
