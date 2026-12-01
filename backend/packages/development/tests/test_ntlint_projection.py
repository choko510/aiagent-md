"""Selected-file projection remains bound to a complete Git object proof."""

from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path

import pytest
from test_code_intelligence_projection import make_repo, open_reader

from aiagent_development.code_intelligence.git_proof import build_git_tree_proof, verify_git_tree_proof
from aiagent_development.code_intelligence.models import ReadError
from aiagent_development.code_intelligence.projection import prepare_projection, projection_manifest_digest
from aiagent_development.code_intelligence.projection_stream import ProjectionEncoder


def test_selected_languages_are_proved_and_other_files_excluded(tmp_path: Path) -> None:
    reader = open_reader(
        make_repo(
            tmp_path,
            {
                "a.py": b"def test_a(): assert True\n",
                "b.test.ts": b"test('b', () => {});\n",
                "c.rs": b"#[test] fn c() {}\n",
                "d_test.go": b"package x\n",
                "unselected.py": b"private\n",
                ".env": b"secret",
                "secret.js": b"secret",
            },
        )
    )
    paths = ("a.py", "b.test.ts", "c.rs", "d_test.go")
    manifest = prepare_projection(
        reader, reader.snapshot.identity, reader.tree, policy="ntlint-selected-v1", paths=paths
    )
    assert tuple(item.path for item in manifest.files) == paths
    proof = build_git_tree_proof(reader)
    check = verify_git_tree_proof(proof, manifest, reader.snapshot.identity, deadline=time.monotonic() + 10)
    assert check.projected_files == 4 and check.excluded_files == 3
    encoder = ProjectionEncoder(reader, manifest)
    wire = b"".join(encoder.chunks())
    assert encoder.receipt is not None and b"private" not in wire and b"secret" not in wire
    with pytest.raises(ReadError):
        b"".join(ProjectionEncoder(reader, replace(manifest, files=manifest.files[:-1])).chunks())
    with pytest.raises(ReadError):
        verify_git_tree_proof(
            proof, replace(manifest, policy="python-scip-v1"), reader.snapshot.identity, deadline=time.monotonic() + 10
        )
    assert projection_manifest_digest(manifest) != projection_manifest_digest(
        replace(manifest, policy="python-scip-v1")
    )


@pytest.mark.parametrize("paths", [("secret.js",), ("missing.py",), ("../a.py",), ("a.py", "a.py"), ()])
def test_invalid_or_sensitive_selection_is_rejected(tmp_path: Path, paths: tuple[str, ...]) -> None:
    reader = open_reader(make_repo(tmp_path, {"a.py": b"pass\n", "secret.js": b"x"}))
    with pytest.raises(ReadError):
        prepare_projection(reader, reader.snapshot.identity, reader.tree, policy="ntlint-selected-v1", paths=paths)
